"""P0b Owned research profiles, active asset-key bindings, rebind preview/confirm, and preferences."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import ipaddress
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from .db import (
    Audit,
    ProfileBinding,
    ProfilePreference,
    ResearchProfile,
    now,
    request_owner,
    uid,
)
from .manual_holdings import MARKET_HOST

INVALID_OWNERS = frozenset({None, '', '__no_owner__', '__anonymous__'})
ALLOWED_ASSET_TYPES = frozenset({'stock', 'etf', 'fund', 'crypto', 'other'})
ALLOWED_MARKETS = frozenset({'', 'US', 'HK', 'CN_SH', 'CN_SZ', 'JP', 'GB', 'MY', 'FUND_CN', 'CRYPTO'})

MAX_TAGS_PER_PROFILE = 20
MAX_TAG_LENGTH = 32
MAX_BOOKMARKS_PER_PROFILE = 20
MAX_BOOKMARK_TITLE = 80
MAX_BOOKMARK_NOTE = 160
MAX_EXTERNAL_IDS = 12
EXTERNAL_ID_KEY_RE = re.compile(r'^[a-z0-9_.-]{1,32}$')


def require_active_owner() -> str:
    """Fail closed when request_owner is missing or reserved."""
    owner = request_owner.get()
    if owner in INVALID_OWNERS or not isinstance(owner, str):
        raise HTTPException(403, '缺少有效的本地身份归属，拒绝访问研究数据。')
    return owner


def owner_fingerprint(owner: str) -> str:
    return hashlib.sha256(f'news-desk:{owner}'.encode('utf-8')).hexdigest()[:12]


def normalize_public_https_url(raw: str | None, *, allow_query: bool = False) -> str | None:
    """Validate that a URL is a clean public HTTPS link safe for manual browser opening."""
    if not raw or not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or len(url) > 450:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ch == '\\' for ch in url):
        return None
    if '#' in url:
        return None
    if not allow_query and '?' in url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != 'https':
        return None
    if parts.username is not None or parts.password is not None:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port not in (None, 443):
        return None
    host = (parts.hostname or '').rstrip('.').lower()
    if not host or not MARKET_HOST.fullmatch(host):
        return None
    if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal', '.lan', '.home.arpa')):
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    return url


def _clean_text(raw: str | None, *, max_len: int, field_label: str, required: bool = False) -> str:
    text = (raw or '').strip()
    if any(ord(ch) < 32 for ch in text):
        raise HTTPException(422, f'{field_label}包含非法控制字符。')
    if required and not text:
        raise HTTPException(422, f'{field_label}不能为空。')
    if len(text) > max_len:
        raise HTTPException(422, f'{field_label}长度不能超过 {max_len} 个字符。')
    return text


def validate_external_ids(raw: dict[str, str] | None) -> dict[str, str]:
    if not raw:
        return {}
    if len(raw) > MAX_EXTERNAL_IDS:
        raise HTTPException(422, f'外部标识最多保留 {MAX_EXTERNAL_IDS} 项。')
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k).strip().lower()
        val = str(v).strip()
        if not EXTERNAL_ID_KEY_RE.fullmatch(key):
            raise HTTPException(422, f'外部标识键名无效：{k}')
        if not val or len(val) > 80 or any(ord(ch) < 32 for ch in val):
            raise HTTPException(422, f'外部标识 {key} 的值格式无效或过长。')
        cleaned[key] = val
    return cleaned


def validate_tags(raw_tags: list[str] | None) -> list[str]:
    if not raw_tags:
        return []
    if len(raw_tags) > MAX_TAGS_PER_PROFILE:
        raise HTTPException(422, f'单个研究档案最多设置 {MAX_TAGS_PER_PROFILE} 个标签。')
    result: list[str] = []
    seen_lower: set[str] = set()
    for raw in raw_tags:
        tag = _clean_text(raw, max_len=MAX_TAG_LENGTH, field_label='标签', required=True)
        lowered = tag.lower()
        if lowered not in seen_lower:
            seen_lower.add(lowered)
            result.append(tag)
    if len(result) > MAX_TAGS_PER_PROFILE:
        raise HTTPException(422, f'单个研究档案最多设置 {MAX_TAGS_PER_PROFILE} 个标签。')
    return result


class BookmarkInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str | None = Field(default=None, max_length=36)
    title: str = Field(min_length=1, max_length=MAX_BOOKMARK_TITLE)
    url: str = Field(min_length=1, max_length=450)
    note: str = Field(default='', max_length=MAX_BOOKMARK_NOTE)


def validate_bookmarks(raw_bookmarks: list[BookmarkInput] | None) -> list[dict[str, str]]:
    if not raw_bookmarks:
        return []
    if len(raw_bookmarks) > MAX_BOOKMARKS_PER_PROFILE:
        raise HTTPException(422, f'单个研究档案最多保存 {MAX_BOOKMARKS_PER_PROFILE} 条个人书签。')
    result: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in raw_bookmarks:
        title = _clean_text(item.title, max_len=MAX_BOOKMARK_TITLE, field_label='书签标题', required=True)
        note = _clean_text(item.note, max_len=MAX_BOOKMARK_NOTE, field_label='书签说明', required=False)
        safe_url = normalize_public_https_url(item.url, allow_query=False)
        if not safe_url:
            raise HTTPException(
                422,
                f'书签「{title}」的网址无效：仅支持公开 HTTPS 网址，不含账号凭据、查询参数（?）、片段（#）、非默认端口或本地/IP 地址。',
            )
        if safe_url in seen_urls:
            continue
        seen_urls.add(safe_url)
        bm_id = (item.id or '').strip()
        if not bm_id or len(bm_id) > 36 or any(ord(ch) < 32 for ch in bm_id):
            bm_id = uid()
        result.append({
            'id': bm_id,
            'title': title,
            'url': safe_url,
            'note': note,
        })
    return result


class ProfileRowUpsertInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    client_row_id: str = Field(default='row-1', min_length=1, max_length=64)
    asset_key: str = Field(min_length=1, max_length=160)
    display_name: str = Field(min_length=1, max_length=160)
    asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] = 'other'
    market: str = Field(default='', max_length=30)
    currency: str = Field(default='', max_length=20)
    raw_symbol: str = Field(default='', max_length=40)
    canonical_code: str = Field(default='', max_length=60)
    provider_symbol: str = Field(default='', max_length=60)
    exchange: str = Field(default='', max_length=60)
    external_ids: dict[str, str] = Field(default_factory=dict)
    source: str = Field(default='manual', max_length=40)
    manual_name: bool = False
    profile_id: str | None = Field(default=None, max_length=36)
    expected_version: int | None = Field(default=None, ge=1)


class ProfileBatchUpsertRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    rows: list[ProfileRowUpsertInput] = Field(min_length=1, max_length=100)


class ProfilePatchInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=160)
    exchange: str | None = Field(default=None, max_length=60)
    canonical_code: str | None = Field(default=None, max_length=60)
    provider_symbol: str | None = Field(default=None, max_length=60)
    external_ids: dict[str, str] | None = None
    source: str = Field(default='manual', max_length=40)
    accept_suggestion_field: str | None = Field(default=None, max_length=40)
    dismiss_suggestion_field: str | None = Field(default=None, max_length=40)
    unlock_manual_name: bool = False


class ProfileRebindRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_asset_key: str = Field(min_length=1, max_length=160)
    version: int = Field(ge=1)
    confirm: bool = False
    preview_token: str | None = Field(default=None, max_length=64)
    reason: str = Field(default='rebind', max_length=200)


class ProfilePreferencesInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=1)
    tags: list[str] = Field(default_factory=list, max_length=MAX_TAGS_PER_PROFILE)
    bookmarks: list[BookmarkInput] = Field(default_factory=list, max_length=MAX_BOOKMARKS_PER_PROFILE)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _serialize_binding(b: ProfileBinding) -> dict[str, Any]:
    return {
        'id': b.id,
        'profile_id': b.profile_id,
        'asset_key': b.asset_key,
        'raw_symbol': b.raw_symbol,
        'is_active': bool(b.is_active),
        'effective_from': _iso(b.effective_from),
        'effective_to': _iso(b.effective_to),
        'reason': b.reason,
        'previous_asset_key': b.previous_asset_key,
    }


def serialize_profile(
    profile: ResearchProfile,
    *,
    active_binding: ProfileBinding | None,
    pref: ProfilePreference | None,
    live_asset_keys: set[str],
    binding_history: list[ProfileBinding] | None = None,
) -> dict[str, Any]:
    """Serialize an owned ResearchProfile.

    Strictly omits any valuation keys (value/price/quantity/cost/profit/weight/cash)
    so payloads can be embedded directly in /api/news/overview safely.
    """
    if active_binding is None:
        binding_status = 'unbound'
        binding_status_label = '未绑定持仓'
    elif active_binding.asset_key in live_asset_keys:
        binding_status = 'matched'
        binding_status_label = '已匹配当前持仓'
    else:
        binding_status = 'unmatched'
        binding_status_label = '当前无匹配'

    tags = list(pref.tags) if pref and isinstance(pref.tags, list) else []
    bookmarks = list(pref.bookmarks) if pref and isinstance(pref.bookmarks, list) else []
    data: dict[str, Any] = {
        'id': profile.id,
        'display_name': profile.display_name,
        'asset_type': profile.asset_type,
        'market': profile.market,
        'currency': profile.currency,
        'raw_symbol': profile.raw_symbol,
        'canonical_code': profile.canonical_code,
        'provider_symbol': profile.provider_symbol,
        'exchange': profile.exchange,
        'external_ids': dict(profile.external_ids or {}),
        'field_sources': dict(profile.field_sources or {}),
        'manual_locks': dict(profile.manual_locks or {}),
        'pending_suggestions': dict(profile.pending_suggestions or {}),
        'identity_status': profile.identity_status,
        'verified_at': _iso(profile.verified_at),
        'version': int(profile.version),
        'created_at': _iso(profile.created_at),
        'updated_at': _iso(profile.updated_at),
        'active_binding': _serialize_binding(active_binding) if active_binding else None,
        'binding_status': binding_status,
        'binding_status_label': binding_status_label,
        'tags': tags,
        'bookmarks': bookmarks,
    }
    if binding_history is not None:
        data['binding_history'] = [_serialize_binding(b) for b in binding_history]
    return data


def _load_owner_profile_maps(session, owner: str) -> tuple[
    dict[str, ResearchProfile],
    dict[str, list[ProfileBinding]],
    dict[str, ProfileBinding],
    dict[str, ProfilePreference],
]:
    profiles = {
        p.id: p
        for p in session.scalars(
            select(ResearchProfile)
            .where(ResearchProfile.owner_id == owner)
            .order_by(ResearchProfile.updated_at.desc(), ResearchProfile.id.asc())
        )
    }
    bindings = list(
        session.scalars(
            select(ProfileBinding)
            .where(ProfileBinding.owner_id == owner)
            .order_by(ProfileBinding.is_active.desc(), ProfileBinding.effective_from.desc(), ProfileBinding.id.desc())
        )
    )
    bindings_by_profile: dict[str, list[ProfileBinding]] = defaultdict(list)
    active_by_profile: dict[str, ProfileBinding] = {}
    for b in bindings:
        bindings_by_profile[b.profile_id].append(b)
        if b.is_active and b.profile_id not in active_by_profile:
            active_by_profile[b.profile_id] = b

    prefs = {
        pref.profile_id: pref
        for pref in session.scalars(select(ProfilePreference).where(ProfilePreference.owner_id == owner))
    }
    return profiles, bindings_by_profile, active_by_profile, prefs


def list_profiles_snapshot(
    session,
    live_assets_by_key: dict[str, dict[str, Any]],
    *,
    filter_keys: list[str] | None = None,
    include_history: bool = False,
) -> dict[str, Any]:
    """Local-only batch fetch of owned research profiles indexed by active asset_key."""
    owner = require_active_owner()
    live_keys = set(live_assets_by_key.keys())
    key_filter = {k.strip() for k in (filter_keys or []) if k and k.strip()} or None

    profiles, bindings_by_profile, active_by_profile, prefs = _load_owner_profile_maps(session, owner)

    serialized_all: list[dict[str, Any]] = []
    profiles_by_key: dict[str, dict[str, Any]] = {}
    unmatched_profiles: list[dict[str, Any]] = []
    all_tags: set[str] = set()

    for pid, profile in profiles.items():
        active_b = active_by_profile.get(pid)
        pref = prefs.get(pid)
        history = bindings_by_profile.get(pid, []) if include_history else None
        item = serialize_profile(
            profile,
            active_binding=active_b,
            pref=pref,
            live_asset_keys=live_keys,
            binding_history=history,
        )
        for t in item['tags']:
            all_tags.add(t)

        if key_filter is not None:
            if active_b and active_b.asset_key in key_filter:
                serialized_all.append(item)
                profiles_by_key[active_b.asset_key] = item
            continue

        serialized_all.append(item)
        if active_b is not None:
            if active_b.asset_key in live_keys:
                profiles_by_key[active_b.asset_key] = item
            else:
                unmatched_profiles.append(item)
        else:
            unmatched_profiles.append(item)

    return {
        'owner_fingerprint': owner_fingerprint(owner),
        'profiles': serialized_all,
        'profiles_by_key': profiles_by_key,
        'unmatched_profiles': unmatched_profiles,
        'available_tags': sorted(all_tags),
    }


def get_profile_detail(
    session,
    profile_id: str,
    live_assets_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    owner = require_active_owner()
    profile = session.scalar(
        select(ResearchProfile).where(ResearchProfile.id == profile_id, ResearchProfile.owner_id == owner)
    )
    if profile is None:
        raise HTTPException(404, '研究档案不存在。')
    bindings = list(
        session.scalars(
            select(ProfileBinding)
            .where(ProfileBinding.owner_id == owner, ProfileBinding.profile_id == profile.id)
            .order_by(ProfileBinding.is_active.desc(), ProfileBinding.effective_from.desc(), ProfileBinding.id.desc())
        )
    )
    active_b = next((b for b in bindings if b.is_active), None)
    pref = session.scalar(
        select(ProfilePreference).where(
            ProfilePreference.owner_id == owner, ProfilePreference.profile_id == profile.id
        )
    )
    return serialize_profile(
        profile,
        active_binding=active_b,
        pref=pref,
        live_asset_keys=set(live_assets_by_key.keys()),
        binding_history=bindings,
    )


def _upsert_single_profile_row(
    session,
    owner: str,
    row: ProfileRowUpsertInput,
    live_assets_by_key: dict[str, dict[str, Any]],
    stamp: datetime,
) -> dict[str, Any]:
    asset_key = row.asset_key.strip()
    display_name = _clean_text(row.display_name, max_len=160, field_label='正式名称', required=True)
    market = (row.market or '').strip().upper()
    if market not in ALLOWED_MARKETS:
        raise HTTPException(422, f'不支持的市场代码：{market}')
    currency = (row.currency or '').strip().upper()
    raw_symbol = (row.raw_symbol or '').strip()
    canonical_code = _clean_text(row.canonical_code, max_len=60, field_label='规范代码')
    provider_symbol = _clean_text(row.provider_symbol, max_len=60, field_label='供应商代码')
    exchange = _clean_text(row.exchange, max_len=60, field_label='交易所')
    source = _clean_text(row.source, max_len=40, field_label='字段来源') or 'manual'
    external_ids = validate_external_ids(row.external_ids)

    live_asset = live_assets_by_key.get(asset_key)
    if live_asset is None:
        raise HTTPException(422, '当前生效持仓中未找到该资产键，请先保存持仓并刷新后再绑定档案。')

    # Preserve original symbol string (including leading zeros) when omitted
    effective_raw_symbol = raw_symbol or str(live_asset.get('symbol') or '')
    effective_currency = currency or str(live_asset.get('currency') or '')
    effective_market = market or str(live_asset.get('market') or '').strip().upper()
    effective_asset_type = row.asset_type
    if effective_asset_type == 'other' and live_asset.get('asset_type') in ALLOWED_ASSET_TYPES:
        effective_asset_type = str(live_asset['asset_type'])

    is_manual_name = bool(row.manual_name or source == 'manual')
    existing_binding = session.scalar(
        select(ProfileBinding)
        .where(
            ProfileBinding.owner_id == owner,
            ProfileBinding.asset_key == asset_key,
            ProfileBinding.is_active.is_(True),
        )
        .with_for_update()
    )

    target_profile: ResearchProfile | None = None
    if row.profile_id:
        target_profile = session.scalar(
            select(ResearchProfile)
            .where(ResearchProfile.id == row.profile_id, ResearchProfile.owner_id == owner)
            .with_for_update()
        )
        if target_profile is None:
            raise HTTPException(404, '指定的研究档案不存在。')
        if existing_binding is not None and existing_binding.profile_id != target_profile.id:
            raise HTTPException(409, '该资产键已绑定其他研究档案，请使用换绑流程预览并确认后再切换。')
    elif existing_binding is not None:
        target_profile = session.scalar(
            select(ResearchProfile)
            .where(ResearchProfile.id == existing_binding.profile_id, ResearchProfile.owner_id == owner)
            .with_for_update()
        )

    suggestions_recorded = False

    if target_profile is not None:
        if row.expected_version is None or target_profile.version != row.expected_version:
            raise HTTPException(
                409,
                f'研究档案版本已变更（当前版本 v{target_profile.version}），请重新加载后再保存。',
            )
        locks = dict(target_profile.manual_locks or {})
        sources = dict(target_profile.field_sources or {})
        suggestions = dict(target_profile.pending_suggestions or {})

        if is_manual_name:
            target_profile.display_name = display_name
            locks['display_name'] = True
            sources['display_name'] = 'manual'
            suggestions.pop('display_name', None)
        elif locks.get('display_name') and display_name != target_profile.display_name:
            # Manual display name takes priority; external updates only record suggestions.
            suggestions['display_name'] = {
                'suggested_name': display_name,
                'source': source,
                'suggested_at': _iso(stamp),
            }
            suggestions_recorded = True
        else:
            target_profile.display_name = display_name
            sources['display_name'] = source
            suggestions.pop('display_name', None)

        if effective_asset_type != 'other':
            target_profile.asset_type = effective_asset_type
            sources['asset_type'] = source
        if effective_market:
            target_profile.market = effective_market
            sources['market'] = source
        if effective_currency:
            target_profile.currency = effective_currency
            sources['currency'] = source
        if effective_raw_symbol and not target_profile.raw_symbol:
            target_profile.raw_symbol = effective_raw_symbol
        if canonical_code:
            target_profile.canonical_code = canonical_code
            sources['canonical_code'] = source
        if provider_symbol:
            target_profile.provider_symbol = provider_symbol
            sources['provider_symbol'] = source
        if exchange:
            target_profile.exchange = exchange
            sources['exchange'] = source
        if external_ids:
            merged_ext = dict(target_profile.external_ids or {})
            merged_ext.update(external_ids)
            target_profile.external_ids = merged_ext
        target_profile.field_sources = sources
        target_profile.manual_locks = locks
        target_profile.pending_suggestions = suggestions
        if live_asset.get('confirmed'):
            target_profile.identity_status = 'confirmed'
        target_profile.verified_at = stamp
        target_profile.version += 1
        target_profile.updated_at = stamp

        if existing_binding is None:
            # Binding an existing unbound/reassigned profile to a free asset_key -> require explicit rebind if it already had another active binding.
            other_active = session.scalar(
                select(ProfileBinding)
                .where(
                    ProfileBinding.owner_id == owner,
                    ProfileBinding.profile_id == target_profile.id,
                    ProfileBinding.is_active.is_(True),
                )
                .with_for_update()
            )
            if other_active is not None:
                raise HTTPException(409, '该研究档案当前已绑定其他资产键，请使用换绑流程预览并确认。')
            existing_binding = ProfileBinding(
                owner_id=owner,
                profile_id=target_profile.id,
                asset_key=asset_key,
                raw_symbol=effective_raw_symbol,
                is_active=True,
                effective_from=stamp,
                effective_to=None,
                reason='initial_bind',
                previous_asset_key=None,
                created_at=stamp,
            )
            session.add(existing_binding)
    else:
        identity_status = 'confirmed' if live_asset.get('confirmed') else ('manual' if is_manual_name else 'unconfirmed')
        locks = {'display_name': True} if is_manual_name else {}
        sources = {
            'display_name': 'manual' if is_manual_name else source,
            'asset_type': source,
            'market': source,
        }
        target_profile = ResearchProfile(
            owner_id=owner,
            display_name=display_name,
            asset_type=effective_asset_type,
            market=effective_market,
            currency=effective_currency,
            raw_symbol=effective_raw_symbol,
            canonical_code=canonical_code or str(live_asset.get('canonical_code') or ''),
            provider_symbol=provider_symbol or str(live_asset.get('market_symbol') or ''),
            exchange=exchange,
            external_ids=external_ids,
            field_sources=sources,
            manual_locks=locks,
            pending_suggestions={},
            identity_status=identity_status,
            verified_at=stamp,
            version=1,
            created_at=stamp,
            updated_at=stamp,
        )
        session.add(target_profile)
        session.flush()

        existing_binding = ProfileBinding(
            owner_id=owner,
            profile_id=target_profile.id,
            asset_key=asset_key,
            raw_symbol=effective_raw_symbol,
            is_active=True,
            effective_from=stamp,
            effective_to=None,
            reason='initial_bind',
            previous_asset_key=None,
            created_at=stamp,
        )
        session.add(existing_binding)
        session.add(
            Audit(
                owner_id=owner,
                action='profile_bind',
                target=target_profile.id,
                details={'asset_key': asset_key, 'raw_symbol': effective_raw_symbol, 'source': source},
            )
        )

    session.flush()
    pref = session.scalar(
        select(ProfilePreference).where(
            ProfilePreference.owner_id == owner, ProfilePreference.profile_id == target_profile.id
        )
    )
    return {
        'client_row_id': row.client_row_id,
        'ok': True,
        'status_code': 200,
        'error': None,
        'suggestions_recorded': suggestions_recorded,
        'profile': serialize_profile(
            target_profile,
            active_binding=existing_binding,
            pref=pref,
            live_asset_keys=set(live_assets_by_key.keys()),
        ),
    }


def upsert_profiles_batch(
    session,
    body: ProfileBatchUpsertRequest,
    live_assets_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Unified single & batch profile create/bind using per-row savepoints so partial failures never lose valid rows."""
    owner = require_active_owner()
    seen_ids: set[str] = set()
    for row in body.rows:
        if row.client_row_id in seen_ids:
            raise HTTPException(422, f'批次内存在重复的 client_row_id：{row.client_row_id}')
        seen_ids.add(row.client_row_id)

    stamp = now()
    results: list[dict[str, Any]] = []
    saved = 0
    failed = 0
    first_error_status: int | None = None
    first_error_msg = ''

    for row in body.rows:
        try:
            with session.begin_nested():
                res = _upsert_single_profile_row(session, owner, row, live_assets_by_key, stamp)
            results.append(res)
            saved += 1
        except HTTPException as exc:
            failed += 1
            msg = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            if first_error_status is None:
                first_error_status = exc.status_code
                first_error_msg = msg
            results.append({
                'client_row_id': row.client_row_id,
                'ok': False,
                'status_code': exc.status_code,
                'error': msg,
                'suggestions_recorded': False,
                'profile': None,
            })

    if saved == 0 and failed > 0:
        status_code = 409 if any(r['status_code'] == 409 for r in results) else (first_error_status or 422)
        raise HTTPException(
            status_code,
            detail={
                'message': first_error_msg or '研究档案保存或绑定未通过校验。',
                'results': results,
            },
        )

    return {
        'saved': saved,
        'failed': failed,
        'results': results,
    }


def patch_profile(
    session,
    profile_id: str,
    body: ProfilePatchInput,
    live_assets_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Update an owned research profile with optimistic locking & manual-name lock protection."""
    owner = require_active_owner()
    profile = session.scalar(
        select(ResearchProfile)
        .where(ResearchProfile.id == profile_id, ResearchProfile.owner_id == owner)
        .with_for_update()
    )
    if profile is None:
        raise HTTPException(404, '研究档案不存在。')
    if profile.version != body.version:
        raise HTTPException(
            409,
            f'研究档案版本已变更（当前版本 v{profile.version}，提交版本 v{body.version}），请重新加载后再保存。',
        )

    stamp = now()
    locks = dict(profile.manual_locks or {})
    sources = dict(profile.field_sources or {})
    suggestions = dict(profile.pending_suggestions or {})
    source = _clean_text(body.source, max_len=40, field_label='字段来源') or 'manual'
    suggestions_recorded = False

    if body.unlock_manual_name:
        locks.pop('display_name', None)

    if body.dismiss_suggestion_field:
        suggestions.pop(body.dismiss_suggestion_field.strip(), None)

    if body.accept_suggestion_field:
        field_key = body.accept_suggestion_field.strip()
        sugg = suggestions.get(field_key)
        if not isinstance(sugg, dict) or field_key != 'display_name' or not sugg.get('suggested_name'):
            raise HTTPException(422, '指定的外部建议不存在或已失效。')
        profile.display_name = str(sugg['suggested_name'])
        sources['display_name'] = str(sugg.get('source') or 'external')
        locks.pop('display_name', None)
        suggestions.pop('display_name', None)
    elif body.display_name is not None:
        new_name = _clean_text(body.display_name, max_len=160, field_label='正式名称', required=True)
        if source == 'manual':
            profile.display_name = new_name
            locks['display_name'] = True
            sources['display_name'] = 'manual'
            suggestions.pop('display_name', None)
        elif locks.get('display_name') and new_name != profile.display_name:
            suggestions['display_name'] = {
                'suggested_name': new_name,
                'source': source,
                'suggested_at': _iso(stamp),
            }
            suggestions_recorded = True
        else:
            profile.display_name = new_name
            sources['display_name'] = source
            suggestions.pop('display_name', None)

    if body.exchange is not None:
        profile.exchange = _clean_text(body.exchange, max_len=60, field_label='交易所')
        sources['exchange'] = source
    if body.canonical_code is not None:
        profile.canonical_code = _clean_text(body.canonical_code, max_len=60, field_label='规范代码')
        sources['canonical_code'] = source
    if body.provider_symbol is not None:
        profile.provider_symbol = _clean_text(body.provider_symbol, max_len=60, field_label='供应商代码')
        sources['provider_symbol'] = source
    if body.external_ids is not None:
        profile.external_ids = validate_external_ids(body.external_ids)

    profile.manual_locks = locks
    profile.field_sources = sources
    profile.pending_suggestions = suggestions
    profile.version += 1
    profile.updated_at = stamp

    session.add(
        Audit(
            owner_id=owner,
            action='profile_update',
            target=profile.id,
            details={'version': profile.version, 'source': source, 'suggestions_recorded': suggestions_recorded},
        )
    )
    session.flush()

    bindings = list(
        session.scalars(
            select(ProfileBinding)
            .where(ProfileBinding.owner_id == owner, ProfileBinding.profile_id == profile.id)
            .order_by(ProfileBinding.is_active.desc(), ProfileBinding.effective_from.desc(), ProfileBinding.id.desc())
        )
    )
    active_b = next((b for b in bindings if b.is_active), None)
    pref = session.scalar(
        select(ProfilePreference).where(
            ProfilePreference.owner_id == owner, ProfilePreference.profile_id == profile.id
        )
    )
    return {
        'suggestions_recorded': suggestions_recorded,
        'profile': serialize_profile(
            profile,
            active_binding=active_b,
            pref=pref,
            live_asset_keys=set(live_assets_by_key.keys()),
            binding_history=bindings,
        ),
    }


def _rebind_preview_token(
    owner: str,
    profile_id: str,
    version: int,
    old_keys: list[str],
    target_asset_key: str,
) -> str:
    raw = f'rebind:{owner}:{profile_id}:v{version}:{"|".join(sorted(old_keys))}->{target_asset_key}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]


def rebind_profile(
    session,
    profile_id: str,
    body: ProfileRebindRequest,
    live_assets_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Two-phase profile rebind: preview affected scope first, then transactional confirm with audit trail."""
    owner = require_active_owner()
    target_key = body.target_asset_key.strip()
    reason = _clean_text(body.reason, max_len=200, field_label='换绑原因') or 'rebind'

    stmt = select(ResearchProfile).where(ResearchProfile.id == profile_id, ResearchProfile.owner_id == owner)
    if body.confirm:
        stmt = stmt.with_for_update()
    profile = session.scalar(stmt)
    if profile is None:
        raise HTTPException(404, '研究档案不存在。')
    if profile.version != body.version:
        raise HTTPException(
            409,
            f'研究档案版本已变更（当前版本 v{profile.version}，提交版本 v{body.version}），请重新加载后再预览换绑。',
        )

    target_asset = live_assets_by_key.get(target_key)
    if target_asset is None:
        raise HTTPException(422, '目标资产键在当前生效持仓中不存在，请刷新持仓后重新选择。')

    active_bindings_stmt = select(ProfileBinding).where(
        ProfileBinding.owner_id == owner,
        ProfileBinding.profile_id == profile.id,
        ProfileBinding.is_active.is_(True),
    )
    if body.confirm:
        active_bindings_stmt = active_bindings_stmt.with_for_update()
    current_active = list(session.scalars(active_bindings_stmt))
    old_keys = [b.asset_key for b in current_active]

    target_conflict_stmt = select(ProfileBinding).where(
        ProfileBinding.owner_id == owner,
        ProfileBinding.asset_key == target_key,
        ProfileBinding.is_active.is_(True),
    )
    if body.confirm:
        target_conflict_stmt = target_conflict_stmt.with_for_update()
    target_existing = session.scalar(target_conflict_stmt)

    conflict_info: dict[str, Any] | None = None
    already_bound_same = target_existing is not None and target_existing.profile_id == profile.id
    if already_bound_same:
        conflict_info = {
            'kind': 'already_bound',
            'message': '该研究档案当前已绑定到此目标资产键，无需重复换绑。',
            'conflicting_profile_id': profile.id,
            'conflicting_profile_name': profile.display_name,
        }
    elif target_existing is not None:
        other_profile = session.scalar(
            select(ResearchProfile).where(
                ResearchProfile.id == target_existing.profile_id,
                ResearchProfile.owner_id == owner,
            )
        )
        conflict_info = {
            'kind': 'target_already_bound',
            'message': (
                f'目标资产键 {target_key} 已绑定其他研究档案'
                f'（{other_profile.display_name if other_profile else target_existing.profile_id}），'
                '冲突时已暂停自动关联，请先核对冲突档案。'
            ),
            'conflicting_profile_id': target_existing.profile_id,
            'conflicting_profile_name': other_profile.display_name if other_profile else None,
        }

    pref = session.scalar(
        select(ProfilePreference).where(
            ProfilePreference.owner_id == owner, ProfilePreference.profile_id == profile.id
        )
    )
    tags = list(pref.tags) if pref and isinstance(pref.tags, list) else []
    bookmarks = list(pref.bookmarks) if pref and isinstance(pref.bookmarks, list) else []
    token = _rebind_preview_token(owner, profile.id, profile.version, old_keys, target_key)
    live_keys = set(live_assets_by_key.keys())

    old_identity = {
        'profile_id': profile.id,
        'display_name': profile.display_name,
        'asset_type': profile.asset_type,
        'market': profile.market,
        'currency': profile.currency,
        'raw_symbol': profile.raw_symbol,
        'active_bindings': [
            {
                'asset_key': b.asset_key,
                'raw_symbol': b.raw_symbol,
                'still_in_holdings': b.asset_key in live_keys,
                'effective_from': _iso(b.effective_from),
            }
            for b in current_active
        ],
    }
    new_identity = {
        'asset_key': target_key,
        'symbol': str(target_asset.get('symbol') or ''),
        'asset_type': str(target_asset.get('asset_type') or 'other'),
        'market': str(target_asset.get('market') or ''),
        'currency': str(target_asset.get('currency') or ''),
        'confirmed': bool(target_asset.get('confirmed')),
    }
    impact = {
        'affected_tags': tags,
        'affected_tags_count': len(tags),
        'affected_bookmarks_count': len(bookmarks),
        'affected_subscriptions_count': 0,
        'affected_events_count': 0,
    }
    invariants_notice = '换绑仅结束旧有效绑定并建立新绑定；历史持仓快照、原始代码与已存证据不会被重写。'

    if not body.confirm:
        return {
            'mode': 'preview',
            'can_confirm': conflict_info is None,
            'preview_token': token,
            'version': profile.version,
            'old_identity': old_identity,
            'new_identity': new_identity,
            'impact': impact,
            'conflict': conflict_info,
            'invariants_notice': invariants_notice,
        }

    if conflict_info is not None:
        raise HTTPException(409, conflict_info['message'])

    if not body.preview_token or body.preview_token.strip() != token:
        raise HTTPException(409, '请先执行换绑预览并确认最新影响范围，再提交确认换绑。')

    stamp = now()
    previous_key = old_keys[0] if old_keys else None
    for b in current_active:
        b.is_active = False
        b.effective_to = stamp
    session.flush()

    new_binding = ProfileBinding(
        owner_id=owner,
        profile_id=profile.id,
        asset_key=target_key,
        raw_symbol=str(target_asset.get('symbol') or ''),
        is_active=True,
        effective_from=stamp,
        effective_to=None,
        reason=reason,
        previous_asset_key=previous_key,
        created_at=stamp,
    )
    session.add(new_binding)

    # Update structural metadata from confirmed target asset without overwriting locked manual display_name or original raw_symbol.
    if target_asset.get('asset_type') in ALLOWED_ASSET_TYPES and str(target_asset['asset_type']) != 'other':
        profile.asset_type = str(target_asset['asset_type'])
    if target_asset.get('market'):
        profile.market = str(target_asset['market']).strip().upper()
    if target_asset.get('currency'):
        profile.currency = str(target_asset['currency']).strip().upper()
    if target_asset.get('market_symbol'):
        profile.provider_symbol = str(target_asset['market_symbol'])
    if target_asset.get('confirmed'):
        profile.identity_status = 'confirmed'
    profile.version += 1
    profile.updated_at = stamp

    session.add(
        Audit(
            owner_id=owner,
            action='profile_rebind',
            target=profile.id,
            details={
                'from_asset_key': previous_key,
                'to_asset_key': target_key,
                'reason': reason,
                'version': profile.version,
            },
        )
    )
    session.flush()

    bindings = list(
        session.scalars(
            select(ProfileBinding)
            .where(ProfileBinding.owner_id == owner, ProfileBinding.profile_id == profile.id)
            .order_by(ProfileBinding.is_active.desc(), ProfileBinding.effective_from.desc(), ProfileBinding.id.desc())
        )
    )
    return {
        'mode': 'confirmed',
        'version': profile.version,
        'from_asset_key': previous_key,
        'to_asset_key': target_key,
        'invariants_notice': invariants_notice,
        'profile': serialize_profile(
            profile,
            active_binding=new_binding,
            pref=pref,
            live_asset_keys=live_keys,
            binding_history=bindings,
        ),
    }


def update_profile_preferences(
    session,
    profile_id: str,
    body: ProfilePreferencesInput,
    live_assets_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Update one profile's bounded tags & public HTTPS bookmarks guarded by profile version."""
    owner = require_active_owner()
    profile = session.scalar(
        select(ResearchProfile)
        .where(ResearchProfile.id == profile_id, ResearchProfile.owner_id == owner)
        .with_for_update()
    )
    if profile is None:
        raise HTTPException(404, '研究档案不存在。')
    if profile.version != body.version:
        raise HTTPException(
            409,
            f'研究档案版本已变更（当前版本 v{profile.version}，提交版本 v{body.version}），请重新加载后再保存标签与书签。',
        )

    cleaned_tags = validate_tags(body.tags)
    cleaned_bookmarks = validate_bookmarks(body.bookmarks)
    stamp = now()

    pref = session.scalar(
        select(ProfilePreference)
        .where(ProfilePreference.owner_id == owner, ProfilePreference.profile_id == profile.id)
        .with_for_update()
    )
    if pref is None:
        pref = ProfilePreference(
            owner_id=owner,
            profile_id=profile.id,
            tags=cleaned_tags,
            bookmarks=cleaned_bookmarks,
            updated_at=stamp,
        )
        session.add(pref)
    else:
        pref.tags = cleaned_tags
        pref.bookmarks = cleaned_bookmarks
        pref.updated_at = stamp

    profile.version += 1
    profile.updated_at = stamp

    session.add(
        Audit(
            owner_id=owner,
            action='profile_preferences',
            target=profile.id,
            details={
                'version': profile.version,
                'tags_count': len(cleaned_tags),
                'bookmarks_count': len(cleaned_bookmarks),
            },
        )
    )
    session.flush()

    bindings = list(
        session.scalars(
            select(ProfileBinding)
            .where(ProfileBinding.owner_id == owner, ProfileBinding.profile_id == profile.id)
            .order_by(ProfileBinding.is_active.desc(), ProfileBinding.effective_from.desc(), ProfileBinding.id.desc())
        )
    )
    active_b = next((b for b in bindings if b.is_active), None)
    return {
        'profile': serialize_profile(
            profile,
            active_binding=active_b,
            pref=pref,
            live_asset_keys=set(live_assets_by_key.keys()),
            binding_history=bindings,
        ),
    }
