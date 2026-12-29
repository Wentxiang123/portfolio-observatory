"""N1 Public news evidence, normalized research events, owner-scoped matching & read-only query API.

Strict boundaries (N1):
- Zero external network fetching (N2 scope). No fake news injected for empty states.
- Public tables (`news_items`, `research_events`, `research_event_evidences`) NEVER store
  owner-private fields or private pasted content.
- Private tables (`profile_event_matches`, `profile_refresh_states`) enforce owner isolation
  and composite FKs `(owner_id, profile_id) -> research_profiles(owner_id, id)`.
- Trusted internal write functions (`ingest_public_news_evidence`, `upsert_research_event`,
  `record_profile_refresh_state`, `recompute_owner_event_matches`) are Python-only; NO public
  HTTP write endpoints are exposed for arbitrary public evidence ingestion.
- Read-only HTTP endpoints (`GET /api/news/events`, `GET /api/news/events/{event_id}`) perform
  strictly read-only DB queries with stable keyset cursor pagination.
"""
from __future__ import annotations

import base64
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import heapq
import json
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Text, and_, asc, case, cast, desc, exists, false, func, or_, select
from sqlalchemy.exc import ProgrammingError

from . import db
from .db import (
    NewsItem,
    ProfileBinding,
    ProfileEventMatch,
    ProfilePreference,
    ProfileRefreshState,
    ResearchEvent,
    ResearchEventEvidence,
    ResearchProfile,
    Session,
    now,
    request_owner,
    uid,
)
from .research_profiles import (
    get_profile_sec_binding,
    normalize_public_https_url,
    owner_fingerprint,
    require_active_owner,
)

router = APIRouter(prefix='/api/news', tags=['news-events'])

STALE_EVIDENCE_DAYS = 7
FUTURE_PUBLISH_SKEW_MINUTES = 15
FORBIDDEN_PUBLIC_PAYLOAD_KEYS = frozenset({
    'owner_id',
    'account_id',
    'private_note',
    'pasted_content',
    'holding_value',
    'bookmarks',
    'private_tags',
})

EVENT_STATUS_LABELS: dict[str, str] = {
    'scheduled': '计划中',
    'published': '已发布',
    'revised': '已修订',
    'retracted': '已撤回',
}

CORRECTION_STATUS_LABELS: dict[str, str] = {
    'original': '原件',
    'amended': '修订件',
    'retracted': '撤回声明',
}

RELATION_TYPE_LABELS: dict[str, str] = {
    'primary': '主证据',
    'corroborating': '交叉佐证',
    'amendment': '修订版本',
    'retraction': '撤回依据',
    'schedule_source': '日程来源',
}

QUALITY_STATUS_LABELS: dict[str, str] = {
    'passed': '通过核验',
    'degraded': '质量降级',
    'rejected': '未通过核验',
}

COVERAGE_STATUS_LABELS: dict[str, str] = {
    'covered': '已覆盖',
    'no_announcements_in_window': '覆盖期内无公告',
    'unbound': '未绑定',
    'never_refreshed': '未刷新',
    'refresh_failed': '刷新失败',
    'evidence_stale': '证据过期',
}

MATCH_PATH_LABELS: dict[str, str] = {
    'direct_asset_key': '直接绑定资产键',
    'external_id': '外部标识匹配',
    'canonical_code': '规范代码匹配',
    'tag_match': '标签匹配',
}

VALID_CORRECTION_STATUSES = frozenset({'original', 'amended', 'retracted'})
VALID_EVENT_STATUSES = frozenset({'scheduled', 'published', 'revised', 'retracted'})
VALID_RELATION_TYPES = frozenset({'primary', 'corroborating', 'amendment', 'retraction', 'schedule_source'})
VALID_REFRESH_STATUSES = frozenset({'ok_no_new', 'ok_with_events', 'never_refreshed', 'failed', 'stale'})


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    u = _utc(dt)
    return u.isoformat() if u is not None else None


def _is_missing_n1_table_error(exc: BaseException) -> bool:
    orig = getattr(exc, 'orig', None)
    if orig is not None and type(orig).__name__ == 'UndefinedTable':
        return True
    msg = str(exc).lower()
    return ('undefinedtable' in msg or 'does not exist' in msg) and any(
        tbl in msg
        for tbl in (
            'news_items',
            'research_events',
            'research_event_evidences',
            'profile_event_matches',
            'profile_refresh_states',
        )
    )


# ---------------------------------------------------------------------------
# Quality Validation (Applies identically to official & non-official, positive & negative facts)
# ---------------------------------------------------------------------------

def validate_news_item_quality(
    *,
    source: str,
    external_id: str,
    canonical_url: str,
    title: str,
    summary: str,
    published_at: datetime | None,
    entity_key: str,
    entity_name: str,
    evidence_locator: dict[str, Any] | None,
    correction_status: str,
    is_official: bool,
    payload: dict[str, Any] | None = None,
) -> tuple[str, list[str], str]:
    """Validate evidence entity, date, link, completeness, correction status, rumors & secondary sourcing.

    Returns `(quality_status, quality_issues, normalized_url)`.
    - Even official sources undergo full verification; positive and negative facts share identical rules.
    - High-relevance unverified rumors (`is_rumor=True` or `verification_status='unverified'`) are
      degraded and NEVER enter mainstream.
    - Secondary (non-official) reports must link verifiable original evidence (`original_evidence_url`
      or `original_evidence_id`) and provide independently verifiable fact context.
    """
    issues: list[str] = []
    hard_fail = False
    p_dict = payload if isinstance(payload, dict) else {}
    loc_dict = evidence_locator if isinstance(evidence_locator, dict) else {}

    if not str(source or '').strip():
        issues.append('missing_source')
        hard_fail = True
    if not str(external_id or '').strip():
        issues.append('missing_external_id')
        hard_fail = True

    safe_url = normalize_public_https_url(canonical_url, allow_query=True)
    if not safe_url:
        issues.append('invalid_or_unsafe_url')
        hard_fail = True

    if not str(title or '').strip():
        issues.append('missing_title')
        hard_fail = True

    if published_at is None:
        issues.append('missing_published_at')
        hard_fail = True
    else:
        pub_u = _utc(published_at)
        if pub_u is not None and pub_u > now() + timedelta(minutes=FUTURE_PUBLISH_SKEW_MINUTES):
            issues.append('future_published_at')
            hard_fail = True

    if not str(entity_key or '').strip() and not str(entity_name or '').strip():
        issues.append('missing_entity')
        hard_fail = True

    if correction_status not in VALID_CORRECTION_STATUSES:
        issues.append('invalid_correction_status')
        hard_fail = True

    has_summary = bool(str(summary or '').strip())
    has_locator = bool(loc_dict)
    if not has_summary and not has_locator:
        issues.append('incomplete_summary_and_locator')

    # Unverified rumors NEVER enter mainstream regardless of relevance
    if bool(p_dict.get('is_rumor')) or str(p_dict.get('verification_status') or '').strip().lower() == 'unverified':
        issues.append('unverified_rumor_excluded_from_mainstream')

    if not is_official:
        if not has_locator:
            issues.append('unverified_secondary_without_locator')
        else:
            orig_url_raw = str(loc_dict.get('original_evidence_url') or p_dict.get('original_evidence_url') or '').strip()
            orig_id_raw = str(loc_dict.get('original_evidence_id') or p_dict.get('original_evidence_id') or '').strip()
            has_orig_ref = bool(orig_id_raw) or bool(orig_url_raw and normalize_public_https_url(orig_url_raw, allow_query=True))
            # Enforce secondary reporting original-evidence check whenever explicitly marked secondary
            # or when `original_evidence_url` was provided invalidly
            is_secondary_marked = bool(p_dict.get('is_secondary_report')) or bool(orig_url_raw)
            if is_secondary_marked and not has_orig_ref:
                issues.append('secondary_missing_original_evidence')
            if is_secondary_marked and not (has_summary or str(p_dict.get('new_verifiable_fact') or '').strip()):
                issues.append('secondary_missing_verifiable_fact')

    if hard_fail:
        return 'rejected', issues, safe_url or ''
    if issues:
        return 'degraded', issues, safe_url or ''
    return 'passed', [], safe_url or ''


def _compute_item_sha256(
    *,
    source: str,
    external_id: str,
    canonical_url: str,
    title: str,
    summary: str,
    published_at: datetime | None,
    evidence_locator: dict[str, Any],
    parser_version: str,
    correction_status: str,
) -> str:
    raw = json.dumps(
        {
            'source': source,
            'external_id': external_id,
            'canonical_url': canonical_url,
            'title': title,
            'summary': summary,
            'published_at': _iso(published_at),
            'evidence_locator': evidence_locator,
            'parser_version': parser_version,
            'correction_status': correction_status,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _find_forbidden_private_keys(obj: Any, *, path: str = '') -> list[str]:
    """Recursively scan dicts/lists/tuples for any forbidden private key names."""
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            k_str = str(k).strip()
            k_low = k_str.lower()
            cur_path = f'{path}.{k_str}' if path else k_str
            if k_low in FORBIDDEN_PUBLIC_PAYLOAD_KEYS:
                hits.append(cur_path)
            hits.extend(_find_forbidden_private_keys(v, path=cur_path))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            cur_path = f'{path}[{idx}]'
            hits.extend(_find_forbidden_private_keys(item, path=cur_path))
    return hits


def _assert_no_private_json(obj: Any, *, field_name: str = 'payload') -> dict[str, Any]:
    if obj is None:
        return {}
    if not isinstance(obj, dict):
        raise ValueError(f'公开证据/事件 {field_name} 必须为字典对象。')
    bad = _find_forbidden_private_keys(obj)
    if bad:
        raise ValueError(f'公开证据/事件 {field_name} 禁止包含私有字段：{", ".join(sorted(set(bad)))}')
    return dict(obj)


# ---------------------------------------------------------------------------
# Trusted Internal Write Services (Offline samples & future N2 fetchers ONLY)
# ---------------------------------------------------------------------------

def ingest_public_news_evidence(
    session,
    *,
    source: str,
    external_id: str,
    canonical_url: str,
    title: str,
    summary: str = '',
    published_at: datetime,
    fetched_at: datetime | None = None,
    evidence_locator: dict[str, Any] | None = None,
    parser_version: str = 'v1',
    entity_key: str = '',
    entity_name: str = '',
    correction_status: str = 'original',
    content_version: int | None = None,
    supersedes_item_id: str | None = None,
    is_official: bool = True,
    payload: dict[str, Any] | None = None,
) -> tuple[NewsItem, bool]:
    """Trusted internal idempotent writer for public `news_items`.

    - Deduplicates by `(source, external_id, content_version)`.
    - Revisions append a new `content_version` while preserving the original item and
      recording `supersedes_item_id`.
    - Strictly rejects owner-private fields in `payload`.
    Returns `(item, created)`.
    """
    src = str(source or '').strip()
    ext_id = str(external_id or '').strip()
    if not src or not ext_id:
        raise ValueError('公开证据必须包含 source 与 external_id。')
    if correction_status not in VALID_CORRECTION_STATUSES:
        raise ValueError(f'无效的更正状态：{correction_status}')
    clean_payload = _assert_no_private_json(payload, field_name='payload')
    clean_locator = _assert_no_private_json(evidence_locator, field_name='evidence_locator')
    clean_title = str(title or '').strip()[:300]
    clean_summary = str(summary or '').strip()
    pub_utc = _utc(published_at)
    assert pub_utc is not None
    fetch_utc = _utc(fetched_at) or now()

    quality_status, quality_issues, safe_url = validate_news_item_quality(
        source=src,
        external_id=ext_id,
        canonical_url=canonical_url,
        title=clean_title,
        summary=clean_summary,
        published_at=pub_utc,
        entity_key=entity_key,
        entity_name=entity_name,
        evidence_locator=clean_locator,
        correction_status=correction_status,
        is_official=is_official,
        payload=clean_payload,
    )
    stored_url = safe_url or str(canonical_url or '').strip()[:450]
    digest = _compute_item_sha256(
        source=src,
        external_id=ext_id,
        canonical_url=stored_url,
        title=clean_title,
        summary=clean_summary,
        published_at=pub_utc,
        evidence_locator=clean_locator,
        parser_version=str(parser_version or 'v1').strip()[:32],
        correction_status=correction_status,
    )

    existing_rows = list(
        session.scalars(
            select(NewsItem)
            .where(NewsItem.source == src, NewsItem.external_id == ext_id)
            .order_by(NewsItem.content_version.desc())
        )
    )

    if content_version is not None:
        target_ver = int(content_version)
        if target_ver < 1:
            raise ValueError('content_version 必须 >= 1。')
        matched = next((r for r in existing_rows if int(r.content_version) == target_ver), None)
        if matched is not None:
            if matched.content_sha256 == digest:
                return matched, False
            raise ValueError(
                f'证据 ({src}, {ext_id}, v{target_ver}) 已存在且内容摘要不同；修订必须追加新版本以保留原件。'
            )
        prior_item_id = supersedes_item_id or (existing_rows[0].id if existing_rows else None)
    else:
        if existing_rows:
            latest = existing_rows[0]
            if latest.content_sha256 == digest and latest.correction_status == correction_status:
                return latest, False
            target_ver = int(latest.content_version) + 1
            prior_item_id = supersedes_item_id or latest.id
        else:
            target_ver = 1
            prior_item_id = supersedes_item_id

    item = NewsItem(
        id=uid(),
        source=src[:48],
        external_id=ext_id[:160],
        content_version=target_ver,
        canonical_url=stored_url[:450],
        title=clean_title,
        summary=clean_summary,
        published_at=pub_utc,
        fetched_at=fetch_utc,
        evidence_locator=clean_locator,
        parser_version=str(parser_version or 'v1').strip()[:32],
        content_sha256=digest,
        entity_key=str(entity_key or '').strip()[:160],
        entity_name=str(entity_name or '').strip()[:160],
        correction_status=correction_status,
        supersedes_item_id=prior_item_id,
        quality_status=quality_status,
        quality_issues=quality_issues,
        is_official=bool(is_official),
        payload=clean_payload,
        created_at=now(),
    )
    session.add(item)
    session.flush()
    return item, True


def upsert_research_event(
    session,
    *,
    event_key: str,
    subject_key: str,
    subject_name: str = '',
    market: str = '',
    currency: str = '',
    event_type: str = 'filing',
    title: str,
    summary: str = '',
    scheduled_at: datetime | None = None,
    occurred_at: datetime | None = None,
    status: str | None = None,
    tags: list[str] | None = None,
    payload: dict[str, Any] | None = None,
    evidence_links: list[tuple[str, str, bool]] | None = None,
) -> tuple[ResearchEvent, bool]:
    """Trusted internal idempotent writer/merger for public `research_events` and `research_event_evidences`.

    - Multiple sources (`news_items`) can link to the same `event_key`.
    - Tracks `scheduled` / `published` / `revised` / `retracted` cleanly.
    - Amendments increment `revision_count` once per distinct amendment evidence without duplicating the event.
    """
    ek = str(event_key or '').strip()[:200]
    sk = str(subject_key or '').strip()[:160]
    if not ek or not sk:
        raise ValueError('事件必须包含 event_key 与 subject_key。')
    clean_payload = _assert_no_private_json(payload, field_name='payload')
    clean_tags = list(dict.fromkeys(str(t).strip() for t in (tags or []) if str(t).strip()))[:20]

    sched_utc = _utc(scheduled_at)
    occ_utc = _utc(occurred_at)
    stamp = now()

    existing = session.scalar(select(ResearchEvent).where(ResearchEvent.event_key == ek))
    created = existing is None
    if existing is None:
        init_status = status or ('scheduled' if (sched_utc is not None and occ_utc is None) else 'published')
        if init_status not in VALID_EVENT_STATUSES:
            raise ValueError(f'无效的事件状态：{init_status}')
        ev = ResearchEvent(
            id=uid(),
            event_key=ek,
            subject_key=sk,
            subject_name=str(subject_name or '').strip()[:160],
            market=str(market or '').strip().upper()[:30],
            currency=str(currency or '').strip().upper()[:20],
            event_type=str(event_type or 'filing').strip()[:48],
            title=str(title or '').strip()[:300],
            summary=str(summary or '').strip(),
            scheduled_at=sched_utc,
            occurred_at=occ_utc,
            status=init_status,
            quality_status='degraded',
            quality_issues=['no_linked_evidence'],
            revision_count=1 if init_status == 'revised' else 0,
            latest_evidence_id=None,
            tags=clean_tags,
            payload=clean_payload,
            created_at=stamp,
            updated_at=stamp,
        )
        session.add(ev)
        session.flush()
    else:
        ev = existing
        if subject_name:
            ev.subject_name = str(subject_name).strip()[:160]
        if market:
            ev.market = str(market).strip().upper()[:30]
        if currency:
            ev.currency = str(currency).strip().upper()[:20]
        if title:
            ev.title = str(title).strip()[:300]
        if summary:
            ev.summary = str(summary).strip()
        if sched_utc is not None:
            ev.scheduled_at = sched_utc
        if occ_utc is not None:
            ev.occurred_at = occ_utc
        if clean_tags:
            merged_tags = list(dict.fromkeys([*(ev.tags or []), *clean_tags]))[:20]
            ev.tags = merged_tags
        if clean_payload:
            ev.payload = {**(ev.payload or {}), **clean_payload}
        ev.updated_at = stamp

    # Attach evidence links idempotently & reconcile event status / revision_count / quality
    new_amendment_added = False
    new_retraction_added = False
    for news_item_id, rel_type, is_prim in (evidence_links or []):
        if rel_type not in VALID_RELATION_TYPES:
            raise ValueError(f'无效的证据关系类型：{rel_type}')
        link = session.scalar(
            select(ResearchEventEvidence).where(
                ResearchEventEvidence.event_id == ev.id,
                ResearchEventEvidence.news_item_id == news_item_id,
            )
        )
        if link is None:
            session.add(
                ResearchEventEvidence(
                    id=uid(),
                    event_id=ev.id,
                    news_item_id=news_item_id,
                    relation_type=rel_type,
                    is_primary=bool(is_prim),
                    created_at=stamp,
                )
            )
            if rel_type == 'amendment':
                new_amendment_added = True
            elif rel_type == 'retraction':
                new_retraction_added = True
        ev.latest_evidence_id = news_item_id

    session.flush()

    # Recompute event status & quality from all linked evidence items.
    # Strict rules:
    # - Zero linked evidence -> degraded ('no_linked_evidence'), NEVER enters mainstream.
    # - Every linked evidence item's entity_key must match event.subject_key (or declared external_ids);
    #   any mismatch or rejected evidence prevents the event from entering mainstream even if older
    #   passed evidence exists (blocks bad/wrong-subject content from piggybacking on old evidence).
    linked_rows = session.execute(
        select(ResearchEventEvidence, NewsItem)
        .join(NewsItem, NewsItem.id == ResearchEventEvidence.news_item_id)
        .where(ResearchEventEvidence.event_id == ev.id)
        .order_by(NewsItem.published_at.desc(), NewsItem.content_version.desc(), NewsItem.id.desc())
    ).all()

    if linked_rows:
        ev_subj_up = str(ev.subject_key or '').strip().upper()
        ev_ext = (ev.payload or {}).get('external_ids') if isinstance(ev.payload, dict) else {}
        allowed_entity_keys = {ev_subj_up}
        if isinstance(ev_ext, dict):
            for k, v in ev_ext.items():
                ks = str(k).strip().upper()
                vs = str(v).strip().upper()
                if ks and vs:
                    allowed_entity_keys.add(f'{ks}:{vs}')

        all_issues: list[str] = []
        any_rejected = False
        any_degraded = False
        any_subject_mismatch = False
        passed_matching_ids: list[str] = []

        for _lk, ni in linked_rows:
            ni_ent_up = str(ni.entity_key or '').strip().upper()
            ent_mismatch = (not ni_ent_up) or (ni_ent_up not in allowed_entity_keys)
            if ent_mismatch:
                any_subject_mismatch = True
                if 'entity_subject_mismatch' not in all_issues:
                    all_issues.append('entity_subject_mismatch')
            if ni.quality_status == 'rejected':
                any_rejected = True
            elif ni.quality_status == 'degraded':
                any_degraded = True
            elif not ent_mismatch:
                passed_matching_ids.append(ni.id)
            for iss in (ni.quality_issues or []):
                if str(iss) not in all_issues:
                    all_issues.append(str(iss))

        ev.latest_evidence_id = passed_matching_ids[0] if passed_matching_ids else linked_rows[0][1].id

        if any_rejected or any_subject_mismatch:
            ev.quality_status = 'rejected'
            ev.quality_issues = all_issues
        elif any_degraded or not passed_matching_ids:
            ev.quality_status = 'degraded'
            ev.quality_issues = all_issues or ['no_passed_evidence']
        else:
            ev.quality_status = 'passed'
            ev.quality_issues = []

        has_retraction = any(
            lk.relation_type == 'retraction' or ni.correction_status == 'retracted'
            for lk, ni in linked_rows
        )
        has_amendment = any(
            lk.relation_type == 'amendment' or ni.correction_status == 'amended'
            for lk, ni in linked_rows
        )
        if status is not None:
            if status not in VALID_EVENT_STATUSES:
                raise ValueError(f'无效的事件状态：{status}')
            ev.status = status
        elif has_retraction or new_retraction_added:
            ev.status = 'retracted'
        elif has_amendment or new_amendment_added:
            ev.status = 'revised'
        elif ev.occurred_at is not None and ev.status == 'scheduled':
            ev.status = 'published'

        if new_amendment_added and not created:
            ev.revision_count = int(ev.revision_count or 0) + 1
    else:
        ev.quality_status = 'degraded'
        ev.quality_issues = ['no_linked_evidence']
        if status is not None:
            if status not in VALID_EVENT_STATUSES:
                raise ValueError(f'无效的事件状态：{status}')
            ev.status = status

    ev.updated_at = stamp
    session.flush()
    _recompute_matches_for_event_across_owners(session, ev)
    return ev, created


def _resolve_sec_event_key_and_superseded(
    session,
    *,
    cik10: str,
    rec: Any,
) -> tuple[str, str | None]:
    """Resolve deterministic `event_key` and superseded `NewsItem.id` for a SEC filing.

    - Periodic filings (`10-K`, `10-Q`, `20-F` and `/A`) group by `(cik10, base_form, report_date)`.
    - Current amendments (`8-K/A`, `6-K/A`) & withdrawals (`RW`, `AW`) attach to the target event by
      explicit `amends_accession` / `retracted_accession` or matching `(cik10, target_form, report_date)`.
    """
    from .sec_client import PERIODIC_BASE_FORMS, SEC_SOURCE

    target_acc = rec.retracted_accession or rec.amends_accession
    if target_acc:
        target_ni = session.scalar(
            select(NewsItem)
            .where(NewsItem.source == SEC_SOURCE, NewsItem.external_id == target_acc)
            .order_by(NewsItem.content_version.desc())
            .limit(1)
        )
        if target_ni is not None:
            lk = session.scalar(
                select(ResearchEventEvidence)
                .where(ResearchEventEvidence.news_item_id == target_ni.id)
                .limit(1)
            )
            if lk is not None:
                ev = session.scalar(select(ResearchEvent).where(ResearchEvent.id == lk.event_id))
                if ev is not None:
                    return ev.event_key, target_ni.id
            return f'sec:{cik10}:{rec.target_form or rec.base_form}:{target_acc}', target_ni.id

    if rec.base_form in PERIODIC_BASE_FORMS and rec.report_date:
        ek = f'sec:{cik10}:{rec.base_form}:{rec.report_date}'
        existing_ev = session.scalar(select(ResearchEvent).where(ResearchEvent.event_key == ek))
        prior_id = existing_ev.latest_evidence_id if (existing_ev is not None and rec.correction_status != 'original') else None
        return ek, prior_id

    if rec.correction_status in {'amended', 'retracted'}:
        # Fallback: match latest existing SEC event for the same CIK + base/target form (+ report_date if present)
        target_base = rec.target_form or rec.base_form
        candidates = list(
            session.scalars(
                select(ResearchEvent)
                .where(ResearchEvent.subject_key == f'cik:{cik10}')
                .order_by(ResearchEvent.occurred_at.desc(), ResearchEvent.created_at.desc())
                .limit(30)
            )
        )
        for cand in candidates:
            cp = cand.payload if isinstance(cand.payload, dict) else {}
            c_base = str(cp.get('base_form') or '').strip().upper()
            c_rep = str(cp.get('report_date') or '').strip()
            if rec.report_date and c_rep == rec.report_date and (not target_base or c_base == target_base or rec.correction_status == 'retracted'):
                return cand.event_key, cand.latest_evidence_id
            if not rec.report_date and target_base and c_base == target_base:
                return cand.event_key, cand.latest_evidence_id

    ek = f'sec:{cik10}:{rec.base_form}:{rec.accession_number}'
    return ek, None


def ingest_sec_filings_batch(
    session,
    *,
    cik: str,
    entity_name: str,
    filings: list[Any],
    fetched_at: datetime | None = None,
) -> dict[str, Any]:
    """Idempotently persist a batch of parsed SEC EDGAR filings into public N1 evidence & event tables.

    Strictly stores ONLY public SEC metadata (zero owner-private fields).
    """
    from .sec_client import SEC_PARSER_VERSION, SEC_SOURCE, normalize_cik

    cik10 = normalize_cik(cik)
    subject_key = f'cik:{cik10}'
    stamp = _utc(fetched_at) or now()

    ingested_items = 0
    deduplicated_items = 0
    created_events = 0
    updated_events = 0
    amendments_count = 0
    retractions_count = 0
    latest_accession: str | None = None
    latest_filing_date: str | None = None

    for rec in filings:
        ek, prior_item_id = _resolve_sec_event_key_and_superseded(session, cik10=cik10, rec=rec)
        item_payload: dict[str, Any] = {
            'cik': cik10,
            'form': rec.form,
            'base_form': rec.base_form,
            'filing_date': rec.filing_date.isoformat(),
            'index_url': rec.index_url,
            'body_status': 'not_fetched',
            'timestamp_precision': getattr(rec, 'timestamp_precision', 'date'),
            'timestamp_basis': getattr(rec, 'timestamp_basis', 'sec_filing_date_only'),
        }
        if rec.report_date:
            item_payload['report_date'] = rec.report_date
        if rec.primary_doc_description:
            item_payload['primary_doc_description'] = rec.primary_doc_description
        if rec.items:
            item_payload['items'] = list(rec.items)

        # Compat for already-stored legacy naive SEC rows: reuse prior published_at only when an
        # existing v1 NewsItem matches the old naive UTC timestamp, avoiding digest conflicts/fake revisions.
        eff_pub_at = rec.published_at
        legacy_naive_dt = getattr(rec, 'legacy_naive_published_at', None)
        if legacy_naive_dt is not None:
            ex_ni = session.scalar(
                select(NewsItem).where(
                    NewsItem.source == SEC_SOURCE,
                    NewsItem.external_id == rec.accession_number,
                    NewsItem.content_version == 1,
                )
            )
            if ex_ni is not None and ex_ni.published_at is not None:
                ex_pub = _utc(ex_ni.published_at)
                if ex_pub == legacy_naive_dt:
                    eff_pub_at = ex_pub

        ni, ni_created = ingest_public_news_evidence(
            session,
            source=SEC_SOURCE,
            external_id=rec.accession_number,
            canonical_url=rec.canonical_url,
            title=rec.title,
            summary=rec.summary,
            published_at=eff_pub_at,
            fetched_at=stamp,
            evidence_locator=rec.evidence_locator(),
            parser_version=SEC_PARSER_VERSION,
            entity_key=subject_key,
            entity_name=rec.entity_name or entity_name,
            correction_status=rec.correction_status,
            content_version=1,
            supersedes_item_id=prior_item_id,
            is_official=True,
            payload=item_payload,
        )
        if ni_created:
            ingested_items += 1
            if rec.correction_status == 'amended':
                amendments_count += 1
            elif rec.correction_status == 'retracted':
                retractions_count += 1
        else:
            deduplicated_items += 1

        ev_type = f'sec_{rec.base_form.lower().replace("-", "_").replace(" ", "_")}'
        ev_payload: dict[str, Any] = {
            'external_ids': {'cik': cik10},
            'source': SEC_SOURCE,
            'base_form': rec.base_form,
            'latest_form': rec.form,
            'filing_date': rec.filing_date.isoformat(),
            'timestamp_precision': getattr(rec, 'timestamp_precision', 'date'),
            'timestamp_basis': getattr(rec, 'timestamp_basis', 'sec_filing_date_only'),
        }
        if rec.report_date:
            ev_payload['report_date'] = rec.report_date
        ev_tags = ['sec_filing', rec.base_form]
        if rec.correction_status == 'amended':
            ev_tags.append('amended')
        elif rec.correction_status == 'retracted':
            ev_tags.append('retracted')

        _ev, ev_created = upsert_research_event(
            session,
            event_key=ek,
            subject_key=subject_key,
            subject_name=rec.entity_name or entity_name,
            market='US',
            currency='USD',
            event_type=ev_type,
            title=rec.title,
            summary=rec.summary,
            occurred_at=rec.published_at,
            status=None,
            tags=ev_tags,
            payload=ev_payload,
            evidence_links=[(ni.id, rec.relation_type, rec.relation_type == 'primary')],
        )
        if ev_created:
            created_events += 1
        elif ni_created:
            updated_events += 1

        fdate_str = rec.filing_date.isoformat()
        if latest_filing_date is None or fdate_str >= latest_filing_date:
            latest_filing_date = fdate_str
            latest_accession = rec.accession_number

    return {
        'cik': cik10,
        'entity_name': entity_name,
        'total_seen': len(filings),
        'ingested_items': ingested_items,
        'deduplicated_items': deduplicated_items,
        'created_events': created_events,
        'updated_events': updated_events,
        'amendments_count': amendments_count,
        'retractions_count': retractions_count,
        'latest_accession': latest_accession,
        'latest_filing_date': latest_filing_date,
    }


def record_profile_refresh_state(
    session,
    owner: str,
    profile_id: str,
    *,
    source: str = 'default',
    status: str,
    last_success_at: datetime | None = None,
    last_attempt_at: datetime | None = None,
    coverage_from: datetime | None = None,
    coverage_to: datetime | None = None,
    failure_reason: str | None = None,
    watermark_payload: dict[str, Any] | None = None,
) -> ProfileRefreshState:
    """Trusted internal writer for owner-scoped `profile_refresh_states` (never advances success watermark on failure)."""
    if status not in VALID_REFRESH_STATUSES:
        raise ValueError(f'无效的刷新状态：{status}')
    profile = session.scalar(
        select(ResearchProfile).where(
            ResearchProfile.id == profile_id,
            ResearchProfile.owner_id == owner,
        )
    )
    if profile is None:
        raise ValueError(f'研究档案 {profile_id} 不存在或不属于当前用户，拒绝写入刷新水位。')

    src = str(source or 'default').strip()[:48]
    stamp = now()
    row = session.scalar(
        select(ProfileRefreshState).where(
            ProfileRefreshState.owner_id == owner,
            ProfileRefreshState.profile_id == profile_id,
            ProfileRefreshState.source == src,
        )
    )
    if row is None:
        row = ProfileRefreshState(
            id=uid(),
            owner_id=owner,
            profile_id=profile_id,
            source=src,
            status=status,
            last_success_at=_utc(last_success_at) if status != 'failed' else None,
            last_attempt_at=_utc(last_attempt_at) or stamp,
            coverage_from=_utc(coverage_from) if status != 'failed' else None,
            coverage_to=_utc(coverage_to) if status != 'failed' else None,
            failure_reason=str(failure_reason)[:300] if failure_reason else None,
            watermark_payload=dict(watermark_payload or {}),
            updated_at=stamp,
        )
        session.add(row)
    else:
        row.status = status
        row.last_attempt_at = _utc(last_attempt_at) or stamp
        if status == 'failed':
            # Failure NEVER advances last_success_at or coverage window!
            row.failure_reason = str(failure_reason or '刷新失败')[:300]
        else:
            if last_success_at is not None:
                row.last_success_at = _utc(last_success_at)
            if coverage_from is not None:
                row.coverage_from = _utc(coverage_from)
            if coverage_to is not None:
                row.coverage_to = _utc(coverage_to)
            row.failure_reason = None
        if watermark_payload is not None:
            row.watermark_payload = dict(watermark_payload)
        row.updated_at = stamp
    session.flush()
    return row


def invalidate_profile_sec_refresh_state(
    session,
    owner: str,
    profile_id: str,
    *,
    reason: str,
    binding_version: int,
    cik: str | None = None,
) -> bool:
    """Reset/invalidate an owner profile's `sec_edgar` refresh watermark on SEC rebind/unbind/CIK change.

    Ensures a newly bound (or same-CIK rebound) subject starts with a fresh 90-day initial window
    and cannot inherit stale watermarks from a previous binding. Degrades cleanly on pre-0010 DBs.
    """
    from .sec_client import SEC_SOURCE

    try:
        with session.begin_nested():
            row = session.scalar(
                select(ProfileRefreshState)
                .where(
                    ProfileRefreshState.owner_id == owner,
                    ProfileRefreshState.profile_id == profile_id,
                    ProfileRefreshState.source == SEC_SOURCE,
                )
                .with_for_update()
            )
            if row is None:
                return False
            stamp = now()
            row.status = 'never_refreshed'
            row.last_success_at = None
            row.coverage_from = None
            row.coverage_to = None
            row.failure_reason = None
            row.watermark_payload = {
                'invalidated_reason': str(reason)[:80],
                'binding_version': int(binding_version),
                'cik': cik,
                'invalidated_at': stamp.isoformat(),
            }
            row.updated_at = stamp
            session.flush()
            return True
    except ProgrammingError as exc:
        if _is_missing_n1_table_error(exc):
            return False
        raise


# ---------------------------------------------------------------------------
# Private Match Recomputation (Strictly owner-scoped, never mutates public tables)
# ---------------------------------------------------------------------------

def _match_profile_to_event(
    profile: ResearchProfile,
    active_binding: ProfileBinding | None,
    pref: ProfilePreference | None,
    ev: ResearchEvent,
) -> tuple[str, str, int] | None:
    """Evaluate highest-priority match path between one owned profile and one public event."""
    ev_subj = str(ev.subject_key or '').strip()
    ev_subj_up = ev_subj.upper()
    ev_payload = ev.payload if isinstance(ev.payload, dict) else {}
    ev_ext = ev_payload.get('external_ids') if isinstance(ev_payload.get('external_ids'), dict) else {}

    # Strict same-name different-entity protection for CIK-scoped SEC filings:
    # A `cik:<10-digit>` SEC event matches ONLY profiles with that exact confirmed CIK
    # (never via unconfirmed ticker guess or same-name tag collision).
    ev_cik = str(ev_ext.get('cik') or '').strip()
    if not ev_cik and ev_subj_up.startswith('CIK:'):
        ev_cik = ev_subj.split(':', 1)[1].strip()
    if ev_cik:
        sec_b = get_profile_sec_binding(profile)
        if ev_subj_up.startswith('CIK:'):
            if sec_b and sec_b.get('confirmed') and str(sec_b.get('cik')) == ev_cik:
                kind_lbl = str(sec_b.get('entity_kind_label') or sec_b.get('entity_kind') or 'SEC主体')
                return (
                    'external_id',
                    f'已确认 SEC 主体 CIK {ev_cik}（{kind_lbl}）匹配申报',
                    95,
                )
            return None
        # Non-CIK subject event that also carries a CIK: reject if profile has a different confirmed CIK
        if sec_b and sec_b.get('confirmed') and str(sec_b.get('cik')) != ev_cik:
            return None

    # 1. Direct active binding asset_key match (highest relevance: 100)
    if active_binding is not None and active_binding.asset_key:
        if active_binding.asset_key == ev_subj or active_binding.asset_key.upper() == ev_subj_up:
            return (
                'direct_asset_key',
                f'已绑定资产键 {active_binding.asset_key} 直接匹配事件主体',
                100,
            )

    # 2. External ID match (relevance: 90)
    prof_ext = profile.external_ids if isinstance(profile.external_ids, dict) else {}
    for k, v in prof_ext.items():
        key_l = str(k).strip().lower()
        val_s = str(v).strip().upper()
        if not key_l or not val_s or key_l == 'sec_entity_kind':
            continue
        if key_l == 'cik':
            sec_b = get_profile_sec_binding(profile)
            if not (sec_b and sec_b.get('confirmed')):
                continue
        if f'{key_l}:{val_s}'.upper() == ev_subj_up:
            return ('external_id', f'外部标识 {key_l}:{v} 匹配事件主体', 90)
        if key_l in ev_ext and str(ev_ext[key_l]).strip().upper() == val_s:
            return ('external_id', f'外部标识 {key_l}:{v} 匹配事件外部标识', 90)

    # 3. Canonical code + market match (relevance: 80)
    c_code = str(profile.canonical_code or '').strip().upper()
    p_mkt = str(profile.market or '').strip().upper()
    ev_code = str(ev_payload.get('canonical_code') or '').strip().upper()
    ev_mkt = str(ev.market or '').strip().upper()
    if c_code and p_mkt and (
        (ev_code == c_code and (not ev_mkt or ev_mkt == p_mkt))
        or (ev_subj_up.endswith(f':{c_code}') and (not ev_mkt or ev_mkt == p_mkt))
    ):
        return ('canonical_code', f'规范代码 {p_mkt}:{c_code} 匹配事件', 80)

    # 4. Tag match (relevance: 50)
    prof_tags = {str(t).strip().lower(): str(t).strip() for t in (pref.tags if pref and isinstance(pref.tags, list) else []) if str(t).strip()}
    ev_tags = {str(t).strip().lower() for t in (ev.tags or []) if str(t).strip()}
    hit = sorted(prof_tags.keys() & ev_tags)
    if hit:
        labels = '、'.join(prof_tags[h] for h in hit[:3])
        return ('tag_match', f'研究标签匹配：{labels}', 50)

    return None


def _recompute_matches_for_event_across_owners(session, ev: ResearchEvent) -> None:
    """Update `profile_event_matches` for a single newly ingested/updated public event across owners.

    Runs strictly per-owner so owners remain isolated and existing profiles automatically pick up
    newly ingested events without requiring a manual profile edit.
    """
    prev_owner = request_owner.get()
    try:
        tok_none = request_owner.set(None)
        try:
            with session.begin_nested():
                owner_ids = list(
                    session.scalars(select(ResearchProfile.owner_id).distinct())
                )
        except ProgrammingError as exc:
            if _is_missing_n1_table_error(exc):
                return
            raise
        finally:
            request_owner.reset(tok_none)

        stamp = now()
        for oid in owner_ids:
            if not oid:
                continue
            tok_o = request_owner.set(str(oid))
            try:
                with session.begin_nested():
                    profiles = list(
                        session.scalars(
                            select(ResearchProfile).where(ResearchProfile.owner_id == oid)
                        )
                    )
                    active_bindings: dict[str, ProfileBinding] = {
                        b.profile_id: b
                        for b in session.scalars(
                            select(ProfileBinding).where(
                                ProfileBinding.owner_id == oid,
                                ProfileBinding.is_active.is_(True),
                            )
                        )
                    }
                    prefs: dict[str, ProfilePreference] = {
                        p.profile_id: p
                        for p in session.scalars(
                            select(ProfilePreference).where(ProfilePreference.owner_id == oid)
                        )
                    }
                    existing_by_prof = {
                        m.profile_id: m
                        for m in session.scalars(
                            select(ProfileEventMatch).where(
                                ProfileEventMatch.owner_id == oid,
                                ProfileEventMatch.event_id == ev.id,
                            )
                        )
                    }
                    live_keys = _live_keys_readonly(session, str(oid))
                    desired_profs: set[str] = set()
                    for prof in profiles:
                        ab = active_bindings.get(prof.id)
                        pref = prefs.get(prof.id)
                        hit = _match_profile_to_event(prof, ab, pref, ev)
                        if hit is None:
                            continue
                        m_path, m_reason, m_score = hit
                        desired_profs.add(prof.id)
                        bound_key = ab.asset_key if ab is not None else None
                        hold_snap = {
                            'in_current_holdings': bool(bound_key and bound_key in live_keys),
                            'asset_key': bound_key,
                            'as_of': stamp.isoformat(),
                        }
                        cur_m = existing_by_prof.get(prof.id)
                        if cur_m is None:
                            session.add(
                                ProfileEventMatch(
                                    id=uid(),
                                    owner_id=str(oid),
                                    profile_id=prof.id,
                                    event_id=ev.id,
                                    match_path=m_path,
                                    match_reason=m_reason[:200],
                                    relevance_score=m_score,
                                    binding_version=int(prof.version),
                                    matched_asset_key=bound_key,
                                    holding_snapshot=hold_snap,
                                    computed_at=stamp,
                                )
                            )
                        else:
                            cur_m.match_path = m_path
                            cur_m.match_reason = m_reason[:200]
                            cur_m.relevance_score = m_score
                            cur_m.binding_version = int(prof.version)
                            cur_m.matched_asset_key = bound_key
                            cur_m.holding_snapshot = hold_snap
                            cur_m.computed_at = stamp
                    for pid, cur_m in existing_by_prof.items():
                        if pid not in desired_profs:
                            session.delete(cur_m)
                    session.flush()
            finally:
                request_owner.reset(tok_o)
    finally:
        if request_owner.get() != prev_owner:
            request_owner.set(prev_owner)


def recompute_owner_event_matches(
    session,
    owner: str,
    *,
    live_assets_by_key: dict[str, dict[str, Any]] | None = None,
    ledger_version: int | None = None,
) -> dict[str, int]:
    """Recompute ALL `ProfileEventMatch` rows strictly for `owner` from latest local bindings, tags & holdings.

    Never modifies public `news_items` / `research_events`, and never touches any other owner's rows.
    Degrades gracefully if migration 0010 tables do not exist yet.
    """
    tok = request_owner.set(owner)
    try:
        try:
            with session.begin_nested():
                profiles = list(
                    session.scalars(
                        select(ResearchProfile).where(ResearchProfile.owner_id == owner)
                    )
                )
                active_bindings: dict[str, ProfileBinding] = {
                    b.profile_id: b
                    for b in session.scalars(
                        select(ProfileBinding).where(
                            ProfileBinding.owner_id == owner,
                            ProfileBinding.is_active.is_(True),
                        )
                    )
                }
                prefs: dict[str, ProfilePreference] = {
                    p.profile_id: p
                    for p in session.scalars(
                        select(ProfilePreference).where(ProfilePreference.owner_id == owner)
                    )
                }
                events = list(session.scalars(select(ResearchEvent)))
                existing_matches = {
                    (m.profile_id, m.event_id): m
                    for m in session.scalars(
                        select(ProfileEventMatch).where(ProfileEventMatch.owner_id == owner)
                    )
                }

                live_keys = set((live_assets_by_key or {}).keys())
                stamp = now()
                desired_keys: set[tuple[str, str]] = set()
                created = 0
                updated = 0
                deleted = 0

                for prof in profiles:
                    ab = active_bindings.get(prof.id)
                    pref = prefs.get(prof.id)
                    bound_key = ab.asset_key if ab is not None else None
                    in_holdings = bool(bound_key and bound_key in live_keys)
                    hold_snap = {
                        'in_current_holdings': in_holdings,
                        'asset_key': bound_key,
                        'ledger_version': ledger_version,
                        'as_of': stamp.isoformat(),
                    }
                    for ev in events:
                        hit = _match_profile_to_event(prof, ab, pref, ev)
                        if hit is None:
                            continue
                        m_path, m_reason, m_score = hit
                        pair = (prof.id, ev.id)
                        desired_keys.add(pair)
                        cur_m = existing_matches.get(pair)
                        if cur_m is None:
                            session.add(
                                ProfileEventMatch(
                                    id=uid(),
                                    owner_id=owner,
                                    profile_id=prof.id,
                                    event_id=ev.id,
                                    match_path=m_path,
                                    match_reason=m_reason[:200],
                                    relevance_score=m_score,
                                    binding_version=int(prof.version),
                                    matched_asset_key=bound_key,
                                    holding_snapshot=hold_snap,
                                    computed_at=stamp,
                                )
                            )
                            created += 1
                        else:
                            cur_m.match_path = m_path
                            cur_m.match_reason = m_reason[:200]
                            cur_m.relevance_score = m_score
                            cur_m.binding_version = int(prof.version)
                            cur_m.matched_asset_key = bound_key
                            cur_m.holding_snapshot = hold_snap
                            cur_m.computed_at = stamp
                            updated += 1

                for pair, cur_m in existing_matches.items():
                    if pair not in desired_keys:
                        session.delete(cur_m)
                        deleted += 1

                session.flush()
                return {'created': created, 'updated': updated, 'deleted': deleted}
        except ProgrammingError as exc:
            if _is_missing_n1_table_error(exc):
                return {'created': 0, 'updated': 0, 'deleted': 0}
            raise
    finally:
        request_owner.reset(tok)


def count_profile_matched_events_readonly(session, owner: str, profile_id: str) -> int:
    """Safely count matched events for one owned profile (returns 0 on pre-0010 DBs)."""
    try:
        with session.begin_nested():
            cnt = session.scalar(
                select(func.count(ProfileEventMatch.id)).where(
                    ProfileEventMatch.owner_id == owner,
                    ProfileEventMatch.profile_id == profile_id,
                )
            )
            return int(cnt or 0)
    except ProgrammingError as exc:
        if _is_missing_n1_table_error(exc):
            return 0
        raise


# ---------------------------------------------------------------------------
# Read-Only Query & Cursor Pagination Schemas / Endpoints
# ---------------------------------------------------------------------------

class EventMatchSummary(BaseModel):
    model_config = ConfigDict(extra='forbid')

    profile_id: str
    profile_name: str
    match_path: str
    match_path_label: str
    match_reason: str
    relevance_score: int
    binding_version: int
    matched_asset_key: str | None = None
    in_current_holdings: bool = False


class ProfileCoverageSummary(BaseModel):
    model_config = ConfigDict(extra='forbid')

    profile_id: str
    profile_name: str
    asset_key: str | None = None
    source: str
    coverage_status: str
    coverage_status_label: str
    last_success_at: str | None = None
    coverage_from: str | None = None
    coverage_to: str | None = None
    failure_reason: str | None = None


class NewsEvidenceDetail(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: str
    source: str
    external_id: str
    content_version: int
    canonical_url: str | None = None
    url_safe: bool = False
    title: str
    summary: str
    published_at: str
    fetched_at: str
    evidence_locator: dict[str, Any] = Field(default_factory=dict)
    parser_version: str
    entity_key: str
    entity_name: str
    correction_status: str
    correction_status_label: str
    supersedes_item_id: str | None = None
    relation_type: str
    relation_type_label: str
    is_primary: bool
    quality_status: str
    quality_status_label: str
    quality_issues: list[str] = Field(default_factory=list)
    is_official: bool
    body_status: Literal['not_fetched', 'parsed', 'incomplete', 'malformed'] = 'not_fetched'
    body_excerpt: str = ''
    body_fetched_at: str | None = None
    body_truncated: bool = False
    body_issues: list[str] = Field(default_factory=list)
    can_fetch_body: bool = False


class SecProfileRefreshRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    lookback_days: int = Field(default=90, ge=1, le=365)
    overlap_days: int = Field(default=7, ge=0, le=30)
    force: bool = Field(default=True)


class NewsEvidenceBodyResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    item_id: str
    source: str
    external_id: str
    body_status: Literal['not_fetched', 'parsed', 'incomplete', 'malformed']
    body_excerpt: str = ''
    body_fetched_at: str | None = None
    body_truncated: bool = False
    body_issues: list[str] = Field(default_factory=list)
    already_cached: bool = False


class ResearchEventSummary(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: str
    event_key: str
    subject_key: str
    subject_name: str
    market: str
    currency: str
    event_type: str
    title: str
    summary: str
    scheduled_at: str | None = None
    occurred_at: str | None = None
    published_at: str | None = None
    status: str
    status_label: str
    quality_status: str
    quality_status_label: str
    quality_issues: list[str] = Field(default_factory=list)
    revision_count: int
    evidence_count: int
    latest_evidence_id: str | None = None
    latest_evidence_url: str | None = None
    latest_evidence_source: str | None = None
    tags: list[str] = Field(default_factory=list)
    matches: list[EventMatchSummary] = Field(default_factory=list)


class NewsEventsPageResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    view: Literal['mainstream', 'scheduled', 'all']
    coverage_status: Literal[
        'covered',
        'no_announcements_in_window',
        'unbound',
        'never_refreshed',
        'refresh_failed',
        'evidence_stale',
    ]
    coverage_status_label: str
    coverage_detail: str
    profile_coverage: list[ProfileCoverageSummary] = Field(default_factory=list)
    items: list[ResearchEventSummary] = Field(default_factory=list)
    limit: int
    has_more: bool
    next_cursor: str | None = None
    auto_fetch_enabled: bool = False


from .news_exposure import (
    EventExposureProjection,
    EventObservationWindow,
    EventValueRecord,
    EventVerificationSummary,
    compute_event_exposure_for_owner,
    compute_event_verification_summary,
    compute_observation_window,
    extract_event_value_records,
)


class ResearchEventDetailResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    event: ResearchEventSummary
    evidences: list[NewsEvidenceDetail] = Field(default_factory=list)
    exposure: EventExposureProjection | None = None
    observation_window: EventObservationWindow | None = None
    verification_summary: EventVerificationSummary | None = None
    value_records: list[EventValueRecord] = Field(default_factory=list)
    auto_fetch_enabled: bool = False


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii')


def _decode_cursor(raw: str | None, *, expected_view: str) -> tuple[datetime, int | None, str] | None:
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode('ascii')).decode('utf-8'))
        if not isinstance(data, dict) or data.get('v') != expected_view:
            raise ValueError('view_mismatch')
        ts = datetime.fromisoformat(str(data['t']))
        ev_id = str(data['id'])
        if not ev_id:
            raise ValueError('empty_id')
        rel = int(data['r']) if ('r' in data and data['r'] is not None) else None
        return _utc(ts) or ts, rel, ev_id
    except Exception:
        raise HTTPException(422, '分页游标无效，请重新加载事件列表。') from None


EVENT_PAGE_MIN_BATCH = 40
EVENT_PAGE_MAX_BATCH = 200


def _build_owner_match_sql_filter(
    owner: str,
    scoped_profiles: list[ResearchProfile],
    active_bindings: dict[str, ProfileBinding],
    prefs: dict[str, ProfilePreference],
):
    """Build a read-only SQL `OR` superset filter for `_match_profile_to_event` (zero false negatives).

    Avoids full-table ORM loads when `matched_only`, `profile_id`, `asset_key`, or coverage counting
    restricts events to one owner's profiles.
    """
    if not scoped_profiles:
        return false()

    scoped_pids = [p.id for p in scoped_profiles]
    clauses: list[Any] = [
        exists(
            select(1).where(
                ProfileEventMatch.owner_id == owner,
                ProfileEventMatch.event_id == ResearchEvent.id,
                ProfileEventMatch.profile_id.in_(scoped_pids),
            )
        )
    ]

    subj_keys_up: set[str] = set()
    confirmed_ciks: set[str] = set()
    other_ext_vals: set[str] = set()
    canonical_pairs: set[tuple[str, str]] = set()
    tag_tokens: set[str] = set()

    for prof in scoped_profiles:
        ab = active_bindings.get(prof.id)
        if ab is not None and ab.asset_key:
            subj_keys_up.add(ab.asset_key.strip().upper())

        sec_b = get_profile_sec_binding(prof)
        if sec_b and sec_b.get('confirmed') and sec_b.get('cik'):
            cik_s = str(sec_b['cik']).strip().upper()
            confirmed_ciks.add(cik_s)
            subj_keys_up.add(f'CIK:{cik_s}')

        prof_ext = prof.external_ids if isinstance(prof.external_ids, dict) else {}
        for k, v in prof_ext.items():
            kl = str(k).strip().lower()
            vu = str(v).strip().upper()
            if not kl or not vu or kl in {'sec_entity_kind', 'cik'}:
                continue
            subj_keys_up.add(f'{kl.upper()}:{vu}')
            other_ext_vals.add(str(v).strip())

        c_code = str(prof.canonical_code or '').strip().upper()
        p_mkt = str(prof.market or '').strip().upper()
        if c_code and p_mkt:
            canonical_pairs.add((p_mkt, c_code))

        pref = prefs.get(prof.id)
        if pref and isinstance(pref.tags, list):
            for t in pref.tags:
                ts = str(t or '').strip()
                if ts:
                    tag_tokens.add(ts)

    if subj_keys_up:
        clauses.append(func.upper(ResearchEvent.subject_key).in_(tuple(sorted(subj_keys_up))))

    payload_text = cast(ResearchEvent.payload, Text)
    tags_text = cast(ResearchEvent.tags, Text)

    for cik_s in sorted(confirmed_ciks):
        clauses.append(payload_text.ilike(f'%{cik_s}%'))
    for ext_v in sorted(other_ext_vals):
        clauses.append(payload_text.ilike(f'%{ext_v}%'))
    for p_mkt, c_code in sorted(canonical_pairs):
        clauses.append(
            and_(
                or_(func.upper(ResearchEvent.market) == p_mkt, ResearchEvent.market == ''),
                or_(
                    func.upper(ResearchEvent.subject_key).like(f'%:{c_code}'),
                    payload_text.ilike(f'%{c_code}%'),
                ),
            )
        )
    for tag in sorted(tag_tokens):
        clauses.append(tags_text.ilike(f'%{tag}%'))

    return or_(*clauses)


def _compute_owner_coverage_summary(
    session,
    owner: str,
    *,
    currency: str | None,
    asset_key: str | None,
    profile_id: str | None,
    profiles: list[ResearchProfile] | None = None,
    active_bindings: dict[str, ProfileBinding] | None = None,
    prefs: dict[str, ProfilePreference] | None = None,
) -> tuple[str, str, str, list[ProfileCoverageSummary]]:
    """Compute distinct coverage status independently of event list filters (`view`, `status`, `matched_only`, pagination).

    Strictly counts ONLY quality-passed **published / revised** events (`status IN ('published', 'revised')`)
    matched per `(profile, source, coverage_window)` — scheduled (`status='scheduled'`) and retracted
    (`status='retracted'`) events NEVER masquerade as published announcements.
    """
    if profiles is None:
        profiles = list(
            session.scalars(
                select(ResearchProfile).where(ResearchProfile.owner_id == owner)
            )
        )
    if active_bindings is None:
        active_bindings = {
            b.profile_id: b
            for b in session.scalars(
                select(ProfileBinding).where(
                    ProfileBinding.owner_id == owner,
                    ProfileBinding.is_active.is_(True),
                )
            )
        }
    if prefs is None:
        prefs = {
            p.profile_id: p
            for p in session.scalars(
                select(ProfilePreference).where(ProfilePreference.owner_id == owner)
            )
        }

    scoped_profiles: list[ResearchProfile] = []
    for p in profiles:
        ab = active_bindings.get(p.id)
        if profile_id and p.id != profile_id:
            continue
        if asset_key and (ab is None or ab.asset_key != asset_key):
            continue
        if currency and p.currency and p.currency.upper() != currency.upper():
            continue
        scoped_profiles.append(p)

    bound_profiles = [p for p in scoped_profiles if p.id in active_bindings]
    if not bound_profiles:
        return (
            'unbound',
            COVERAGE_STATUS_LABELS['unbound'],
            '当前范围尚未绑定研究档案，无法判定公告覆盖；请先在持仓观察中确认档案绑定。',
            [],
        )

    bound_pids = [p.id for p in bound_profiles]
    refresh_rows = list(
        session.scalars(
            select(ProfileRefreshState).where(
                ProfileRefreshState.owner_id == owner,
                ProfileRefreshState.profile_id.in_(bound_pids),
            )
        )
    )
    refresh_by_prof: dict[str, list[ProfileRefreshState]] = defaultdict(list)
    for r in refresh_rows:
        refresh_by_prof[r.profile_id].append(r)

    cur_now = now()
    stale_cutoff = cur_now - timedelta(days=STALE_EVIDENCE_DAYS)

    # Identify active (non-failed, refreshed) states that need independent in-window announcement counts
    active_states: list[tuple[ResearchProfile, ProfileRefreshState]] = []
    for p in bound_profiles:
        for st in refresh_by_prof.get(p.id, []):
            last_ok = _utc(st.last_success_at)
            if st.status not in {'failed', 'never_refreshed'} and last_ok is not None and st.status != 'stale' and last_ok >= stale_cutoff:
                active_states.append((p, st))

    # Query ONLY published/revised, quality-passed events matching the active bound profiles
    # (completely independent of list `view`, `status`, `matched_only`, or pagination cursor!)
    ev_pub_by_prof: dict[str, list[tuple[datetime, set[str]]]] = defaultdict(list)
    if active_states:
        active_profs_map = {p.id: p for p, _st in active_states}
        active_profs = list(active_profs_map.values())

        eff_pub_sq = (
            select(
                ResearchEventEvidence.event_id.label('event_id'),
                func.max(NewsItem.published_at).label('eff_pub_at'),
            )
            .join(NewsItem, NewsItem.id == ResearchEventEvidence.news_item_id)
            .where(NewsItem.quality_status == 'passed')
            .group_by(ResearchEventEvidence.event_id)
            .subquery()
        )
        eff_pub_col = func.coalesce(
            eff_pub_sq.c.eff_pub_at,
            ResearchEvent.occurred_at,
            ResearchEvent.created_at,
        )
        cov_stmt = (
            select(ResearchEvent, eff_pub_col.label('eff_pub_at'))
            .outerjoin(eff_pub_sq, eff_pub_sq.c.event_id == ResearchEvent.id)
            .where(
                ResearchEvent.quality_status == 'passed',
                ResearchEvent.status.in_(('published', 'revised')),
                _build_owner_match_sql_filter(owner, active_profs, active_bindings, prefs),
            )
        )
        # Apply bounding window in SQL whenever every active state specifies coverage bounds
        all_have_from = all(_utc(st.coverage_from) is not None for _p, st in active_states)
        all_have_to = all(_utc(st.coverage_to) is not None for _p, st in active_states)
        if all_have_from:
            min_from = min(_utc(st.coverage_from) for _p, st in active_states if st.coverage_from is not None)
            cov_stmt = cov_stmt.where(eff_pub_col >= min_from)
        if all_have_to:
            max_to = max(_utc(st.coverage_to) for _p, st in active_states if st.coverage_to is not None)
            cov_stmt = cov_stmt.where(eff_pub_col <= max_to)

        cov_candidates = list(session.execute(cov_stmt).all())
        cand_ids = [ev.id for ev, _dt in cov_candidates]
        sources_by_ev: dict[str, set[str]] = defaultdict(set)
        if cand_ids:
            for eid, ni_src in session.execute(
                select(ResearchEventEvidence.event_id, NewsItem.source)
                .join(NewsItem, NewsItem.id == ResearchEventEvidence.news_item_id)
                .where(
                    ResearchEventEvidence.event_id.in_(cand_ids),
                    NewsItem.quality_status == 'passed',
                )
            ).all():
                if ni_src:
                    sources_by_ev[str(eid)].add(str(ni_src))

        for ev, eff_pub_at in cov_candidates:
            eff_dt = _utc(eff_pub_at) or _utc(ev.occurred_at) or _utc(ev.created_at) or cur_now
            ev_srcs = sources_by_ev.get(ev.id, set())
            for p in active_profs:
                if _match_profile_to_event(p, active_bindings.get(p.id), prefs.get(p.id), ev) is not None:
                    ev_pub_by_prof[p.id].append((eff_dt, ev_srcs))

    per_prof: list[ProfileCoverageSummary] = []
    any_failed = False
    any_stale = False
    any_never = False
    any_ok = False
    in_window_valid_events = 0

    for p in bound_profiles:
        ab = active_bindings.get(p.id)
        states = refresh_by_prof.get(p.id, [])
        prof_ev_records = ev_pub_by_prof.get(p.id, [])
        if not states:
            any_never = True
            per_prof.append(
                ProfileCoverageSummary(
                    profile_id=p.id,
                    profile_name=p.display_name,
                    asset_key=ab.asset_key if ab else None,
                    source='default',
                    coverage_status='never_refreshed',
                    coverage_status_label=COVERAGE_STATUS_LABELS['never_refreshed'],
                )
            )
            continue
        for st in states:
            last_ok = _utc(st.last_success_at)
            cov_from = _utc(st.coverage_from)
            cov_to = _utc(st.coverage_to)
            st_src = str(st.source or 'default').strip()
            in_win_cnt = sum(
                1
                for dt, ev_srcs in prof_ev_records
                if (cov_from is None or dt >= cov_from)
                and (cov_to is None or dt <= cov_to)
                and (st_src == 'default' or st_src in ev_srcs)
            )
            if st.status == 'failed':
                any_failed = True
                c_stat = 'refresh_failed'
            elif st.status == 'never_refreshed' or last_ok is None:
                any_never = True
                c_stat = 'never_refreshed'
            elif st.status == 'stale' or last_ok < stale_cutoff:
                any_stale = True
                c_stat = 'evidence_stale'
            else:
                any_ok = True
                in_window_valid_events += in_win_cnt
                c_stat = 'covered' if in_win_cnt > 0 else 'no_announcements_in_window'
            per_prof.append(
                ProfileCoverageSummary(
                    profile_id=p.id,
                    profile_name=p.display_name,
                    asset_key=ab.asset_key if ab else None,
                    source=st.source,
                    coverage_status=c_stat,
                    coverage_status_label=COVERAGE_STATUS_LABELS[c_stat],
                    last_success_at=_iso(last_ok),
                    coverage_from=_iso(cov_from),
                    coverage_to=_iso(cov_to),
                    failure_reason=st.failure_reason,
                )
            )

    if any_failed:
        return (
            'refresh_failed',
            COVERAGE_STATUS_LABELS['refresh_failed'],
            '部分已绑定档案最近一次刷新失败，已保留旧水位且未假定为无公告。',
            per_prof,
        )
    if any_stale and not any_ok:
        return (
            'evidence_stale',
            COVERAGE_STATUS_LABELS['evidence_stale'],
            f'已绑定档案最近成功刷新已超过 {STALE_EVIDENCE_DAYS} 天，现有证据可能过期。',
            per_prof,
        )
    if any_never and not any_ok:
        return (
            'never_refreshed',
            COVERAGE_STATUS_LABELS['never_refreshed'],
            '已绑定档案尚未执行信源刷新（N1 阶段不自动联网抓取，不以假消息填充列表）。',
            per_prof,
        )
    if in_window_valid_events == 0:
        return (
            'no_announcements_in_window',
            COVERAGE_STATUS_LABELS['no_announcements_in_window'],
            '已绑定档案在当前刷新覆盖窗口内无已发布匹配公告（计划日程不计为已发布公告）。',
            per_prof,
        )
    if any_stale:
        return (
            'evidence_stale',
            COVERAGE_STATUS_LABELS['evidence_stale'],
            '部分已绑定档案证据已超过时效窗口，请留意各档案最后刷新时间。',
            per_prof,
        )
    return (
        'covered',
        COVERAGE_STATUS_LABELS['covered'],
        '已绑定档案在覆盖窗口内已有可追溯已发布事件记录（只读展示，无自动外网请求）。',
        per_prof,
    )


def _serialize_event_summary(
    ev: ResearchEvent,
    *,
    evidence_count: int,
    latest_item: NewsItem | None,
    effective_published_at: datetime | None,
    owner_matches: list[EventMatchSummary],
) -> ResearchEventSummary:
    safe_latest_url = (
        normalize_public_https_url(latest_item.canonical_url, allow_query=True)
        if latest_item is not None
        else None
    )
    return ResearchEventSummary(
        id=ev.id,
        event_key=ev.event_key,
        subject_key=ev.subject_key,
        subject_name=ev.subject_name,
        market=ev.market,
        currency=ev.currency,
        event_type=ev.event_type,
        title=ev.title,
        summary=ev.summary,
        scheduled_at=_iso(ev.scheduled_at),
        occurred_at=_iso(ev.occurred_at),
        published_at=_iso(effective_published_at or (latest_item.published_at if latest_item is not None else None)),
        status=ev.status,
        status_label=EVENT_STATUS_LABELS.get(ev.status, ev.status),
        quality_status=ev.quality_status,
        quality_status_label=QUALITY_STATUS_LABELS.get(ev.quality_status, ev.quality_status),
        quality_issues=list(ev.quality_issues or []),
        revision_count=int(ev.revision_count or 0),
        evidence_count=evidence_count,
        latest_evidence_id=ev.latest_evidence_id,
        latest_evidence_url=safe_latest_url,
        latest_evidence_source=latest_item.source if latest_item is not None else None,
        tags=list(ev.tags or []),
        matches=owner_matches,
    )


def _load_owner_readonly_match_context(session, owner: str) -> tuple[
    list[ResearchProfile],
    dict[str, ProfileBinding],
    dict[str, ProfilePreference],
    set[str],
]:
    profiles = list(
        session.scalars(select(ResearchProfile).where(ResearchProfile.owner_id == owner))
    )
    active_bindings = {
        b.profile_id: b
        for b in session.scalars(
            select(ProfileBinding).where(
                ProfileBinding.owner_id == owner,
                ProfileBinding.is_active.is_(True),
            )
        )
    }
    prefs = {
        p.profile_id: p
        for p in session.scalars(
            select(ProfilePreference).where(ProfilePreference.owner_id == owner)
        )
    }
    live_keys = _live_keys_readonly(session, owner)
    return profiles, active_bindings, prefs, live_keys


def _resolve_owner_matches_for_event_readonly(
    ev: ResearchEvent,
    *,
    profiles: list[ResearchProfile],
    active_bindings: dict[str, ProfileBinding],
    prefs: dict[str, ProfilePreference],
    live_keys: set[str],
    profile_id_filter: str | None = None,
    asset_key_filter: str | None = None,
) -> list[EventMatchSummary]:
    """Pure read-only evaluation of current owner's matches against latest bindings, tags & live holdings."""
    out: list[EventMatchSummary] = []
    for prof in profiles:
        if profile_id_filter and prof.id != profile_id_filter:
            continue
        ab = active_bindings.get(prof.id)
        bound_key = ab.asset_key if ab is not None else None
        if asset_key_filter and bound_key != asset_key_filter:
            continue
        hit = _match_profile_to_event(prof, ab, prefs.get(prof.id), ev)
        if hit is None:
            continue
        m_path, m_reason, m_score = hit
        out.append(
            EventMatchSummary(
                profile_id=prof.id,
                profile_name=prof.display_name,
                match_path=m_path,
                match_path_label=MATCH_PATH_LABELS.get(m_path, m_path),
                match_reason=m_reason,
                relevance_score=m_score,
                binding_version=int(prof.version),
                matched_asset_key=bound_key,
                in_current_holdings=bool(bound_key and bound_key in live_keys),
            )
        )
    out.sort(key=lambda x: (-x.relevance_score, x.profile_id))
    return out


def _live_keys_readonly(session, owner: str) -> set[str]:
    """Read current live asset_keys for `owner` without mutating DB."""
    from . import main as app_main
    from .manual_holdings import build_holding_view

    tok = request_owner.set(owner)
    try:
        snap = app_main.portfolio_snapshot(session)
        hv = build_holding_view(session, snap)
        return {str(a['key']) for a in (hv.get('assets') or []) if a.get('key')}
    except Exception:
        return set()
    finally:
        request_owner.reset(tok)


def query_news_events(
    session,
    owner: str,
    *,
    view: Literal['mainstream', 'scheduled', 'all'] = 'mainstream',
    currency: str | None = None,
    asset_key: str | None = None,
    profile_id: str | None = None,
    status: str | None = None,
    matched_only: bool = False,
    limit: int = 20,
    cursor: str | None = None,
) -> NewsEventsPageResponse:
    """Strictly read-only SQL-filtered & keyset-paginated query for N1 events and owner-scoped matches.

    Never loads the full `research_events` table into Python memory: pushes view, currency, status,
    owner-match superset, ordering, and keyset cursor bounds into bounded DB queries while keeping
    live relevance ordering, read-only SQL, owner isolation, and filter-independent coverage stats.
    """
    decoded = _decode_cursor(cursor, expected_view=view)
    eff_limit = max(1, min(100, int(limit)))

    if status is not None and status not in VALID_EVENT_STATUSES:
        raise HTTPException(422, f'无效的事件状态筛选：{status}')

    tok = request_owner.set(owner)
    try:
        profiles, active_bindings, prefs, live_keys = _load_owner_readonly_match_context(session, owner)

        # Effective evidence published_at subquery (strictly from quality-passed evidence!)
        eff_pub_sq = (
            select(
                ResearchEventEvidence.event_id.label('event_id'),
                func.max(NewsItem.published_at).label('eff_pub_at'),
            )
            .join(NewsItem, NewsItem.id == ResearchEventEvidence.news_item_id)
            .where(NewsItem.quality_status == 'passed')
            .group_by(ResearchEventEvidence.event_id)
            .subquery()
        )
        eff_pub_col = func.coalesce(
            eff_pub_sq.c.eff_pub_at,
            ResearchEvent.occurred_at,
            ResearchEvent.created_at,
        )

        need_match_filter = bool(matched_only or profile_id or asset_key)
        scoped_match_profiles: list[ResearchProfile] = []
        if need_match_filter:
            for p in profiles:
                if profile_id and p.id != profile_id:
                    continue
                ab = active_bindings.get(p.id)
                if asset_key and (ab is None or ab.asset_key != asset_key):
                    continue
                scoped_match_profiles.append(p)
        tier1_profiles = scoped_match_profiles if need_match_filter else profiles

        def _base_stmt():
            stmt = (
                select(ResearchEvent, eff_pub_col.label('eff_pub_at'))
                .outerjoin(eff_pub_sq, eff_pub_sq.c.event_id == ResearchEvent.id)
            )
            if view == 'mainstream':
                stmt = stmt.where(
                    ResearchEvent.quality_status == 'passed',
                    ResearchEvent.status != 'scheduled',
                )
            elif view == 'scheduled':
                stmt = stmt.where(
                    ResearchEvent.quality_status == 'passed',
                    ResearchEvent.status == 'scheduled',
                    ResearchEvent.scheduled_at.is_not(None),
                )
            if currency:
                stmt = stmt.where(
                    or_(
                        ResearchEvent.currency == currency.strip().upper(),
                        ResearchEvent.currency == '',
                    )
                )
            if status:
                stmt = stmt.where(ResearchEvent.status == status)
            if need_match_filter:
                stmt = stmt.where(
                    _build_owner_match_sql_filter(owner, scoped_match_profiles, active_bindings, prefs)
                )
            return stmt

        batch_size = min(EVENT_PAGE_MAX_BATCH, max(eff_limit * 2 + 10, EVENT_PAGE_MIN_BATCH))
        matches_by_ev: dict[str, list[EventMatchSummary]] = {}
        collected: list[tuple[ResearchEvent, datetime, int]] = []
        seen_ev_ids: set[str] = set()

        def _collect_timestamp_group(
            target_ts: datetime,
            *,
            cursor_bound: tuple[int, str] | None,
        ) -> None:
            """Stream one exact `eff_pub_col == target_ts` tie-group in bounded SQL keyset batches.

            Never loads an entire large tie-group ORM into memory at once and has no fixed total cap:
            - Sub-phase A streams profile-matched candidates (`live_rel > 0`) via bounded keyset
              batches into a top-`remaining_slots` min-heap (retaining at most `eff_limit + 1` rows).
            - Sub-phase B streams unmatched (`live_rel == 0`) rows directly in `id DESC` SQL keyset
              order and stops immediately once `eff_limit + 1` items are collected.
            """
            remaining_slots = (eff_limit + 1) - len(collected)
            if remaining_slots <= 0:
                return

            run_tier1 = bool(tier1_profiles) and (cursor_bound is None or cursor_bound[0] > 0)
            if run_tier1:
                tier1_heap: list[tuple[int, str, ResearchEvent, datetime, list[EventMatchSummary]]] = []
                last_t1_id: str | None = None
                while True:
                    t1_stmt = _base_stmt().where(eff_pub_col == target_ts)
                    if not need_match_filter:
                        t1_stmt = t1_stmt.where(
                            _build_owner_match_sql_filter(owner, tier1_profiles, active_bindings, prefs)
                        )
                    if last_t1_id is not None:
                        t1_stmt = t1_stmt.where(ResearchEvent.id < last_t1_id)
                    t1_stmt = t1_stmt.order_by(desc(ResearchEvent.id)).limit(batch_size)
                    t1_rows = list(session.execute(t1_stmt).all())
                    if not t1_rows:
                        break
                    last_t1_id = t1_rows[-1][0].id
                    for ev, eff_pub_at in t1_rows:
                        m_list = _resolve_owner_matches_for_event_readonly(
                            ev,
                            profiles=profiles,
                            active_bindings=active_bindings,
                            prefs=prefs,
                            live_keys=live_keys,
                            profile_id_filter=profile_id,
                            asset_key_filter=asset_key,
                        )
                        rel_score = max((m.relevance_score for m in m_list), default=0)
                        if rel_score <= 0:
                            continue
                        if cursor_bound is not None and (rel_score, ev.id) >= cursor_bound:
                            continue
                        eff_dt = _utc(eff_pub_at) or _utc(ev.occurred_at) or _utc(ev.created_at) or target_ts
                        entry = (rel_score, ev.id, ev, eff_dt, m_list)
                        if len(tier1_heap) < remaining_slots:
                            heapq.heappush(tier1_heap, entry)
                        elif (rel_score, ev.id) > (tier1_heap[0][0], tier1_heap[0][1]):
                            heapq.heapreplace(tier1_heap, entry)
                    if len(t1_rows) < batch_size:
                        break

                tier1_heap.sort(key=lambda x: (x[0], x[1]), reverse=True)
                for rel_score, ev_id, ev, eff_dt, m_list in tier1_heap:
                    if ev_id not in seen_ev_ids:
                        seen_ev_ids.add(ev_id)
                        matches_by_ev[ev_id] = m_list
                        collected.append((ev, eff_dt, rel_score))

            if not need_match_filter and len(collected) <= eff_limit:
                last_t2_id: str | None = (
                    cursor_bound[1] if (cursor_bound is not None and cursor_bound[0] == 0) else None
                )
                while len(collected) <= eff_limit:
                    t2_stmt = _base_stmt().where(eff_pub_col == target_ts)
                    if last_t2_id is not None:
                        t2_stmt = t2_stmt.where(ResearchEvent.id < last_t2_id)
                    t2_stmt = t2_stmt.order_by(desc(ResearchEvent.id)).limit(batch_size)
                    t2_rows = list(session.execute(t2_stmt).all())
                    if not t2_rows:
                        break
                    last_t2_id = t2_rows[-1][0].id
                    for ev, eff_pub_at in t2_rows:
                        if ev.id in seen_ev_ids:
                            continue
                        m_list = _resolve_owner_matches_for_event_readonly(
                            ev,
                            profiles=profiles,
                            active_bindings=active_bindings,
                            prefs=prefs,
                            live_keys=live_keys,
                            profile_id_filter=profile_id,
                            asset_key_filter=asset_key,
                        )
                        rel_score = max((m.relevance_score for m in m_list), default=0)
                        if rel_score > 0:
                            # Already evaluated (or excluded by cursor_bound) in Sub-phase A
                            continue
                        eff_dt = _utc(eff_pub_at) or _utc(ev.occurred_at) or _utc(ev.created_at) or target_ts
                        seen_ev_ids.add(ev.id)
                        matches_by_ev[ev.id] = m_list
                        collected.append((ev, eff_dt, 0))
                        if len(collected) > eff_limit:
                            break
                    if len(t2_rows) < batch_size:
                        break

        if view == 'scheduled':
            # Deterministic SQL keyset pagination: scheduled_at ASC, id ASC (unbounded batches until filled or EOF)
            last_sched: datetime | None = decoded[0] if decoded is not None else None
            last_id: str | None = decoded[2] if decoded is not None else None

            while len(collected) <= eff_limit:
                stmt = _base_stmt()
                if last_sched is not None and last_id is not None:
                    stmt = stmt.where(
                        or_(
                            ResearchEvent.scheduled_at > last_sched,
                            and_(ResearchEvent.scheduled_at == last_sched, ResearchEvent.id > last_id),
                        )
                    )
                stmt = stmt.order_by(asc(ResearchEvent.scheduled_at), asc(ResearchEvent.id)).limit(batch_size)
                rows = list(session.execute(stmt).all())
                if not rows:
                    break
                tail_ev_raw = rows[-1][0]
                last_sched = _utc(tail_ev_raw.scheduled_at)
                last_id = tail_ev_raw.id

                for ev, eff_pub_at in rows:
                    if ev.id in seen_ev_ids:
                        continue
                    m_list = _resolve_owner_matches_for_event_readonly(
                        ev,
                        profiles=profiles,
                        active_bindings=active_bindings,
                        prefs=prefs,
                        live_keys=live_keys,
                        profile_id_filter=profile_id,
                        asset_key_filter=asset_key,
                    )
                    if need_match_filter and not m_list:
                        continue
                    eff_dt = _utc(eff_pub_at) or _utc(ev.occurred_at) or _utc(ev.created_at) or now()
                    rel_score = max((m.relevance_score for m in m_list), default=0)
                    seen_ev_ids.add(ev.id)
                    matches_by_ev[ev.id] = m_list
                    collected.append((ev, eff_dt, rel_score))
                    if len(collected) > eff_limit:
                        break
                if len(rows) < batch_size:
                    break

            collected.sort(
                key=lambda tup: (
                    _utc(tup[0].scheduled_at) or datetime.max.replace(tzinfo=timezone.utc),
                    tup[0].id,
                )
            )
        else:
            # Deterministic SQL keyset pagination: eff_pub_at DESC, live relevance_score DESC, id DESC
            upper_ts_exclusive: datetime | None = None
            if decoded is not None:
                c_ts, c_rel, c_id = decoded
                eff_c_rel = c_rel if c_rel is not None else 0
                _collect_timestamp_group(c_ts, cursor_bound=(eff_c_rel, c_id))
                upper_ts_exclusive = c_ts

            while len(collected) <= eff_limit:
                stmt = _base_stmt()
                if upper_ts_exclusive is not None:
                    stmt = stmt.where(eff_pub_col < upper_ts_exclusive)
                stmt = stmt.order_by(desc(eff_pub_col), desc(ResearchEvent.id)).limit(batch_size)
                rows = list(session.execute(stmt).all())
                if not rows:
                    break

                groups: list[tuple[datetime, list[tuple[ResearchEvent, datetime]]]] = []
                for ev, eff_pub_at in rows:
                    eff_dt = _utc(eff_pub_at) or _utc(ev.occurred_at) or _utc(ev.created_at) or now()
                    if groups and groups[-1][0] == eff_dt:
                        groups[-1][1].append((ev, eff_dt))
                    else:
                        groups.append((eff_dt, [(ev, eff_dt)]))

                batch_full = len(rows) == batch_size
                for g_idx, (g_ts, g_rows) in enumerate(groups):
                    is_last_group = g_idx == len(groups) - 1
                    if is_last_group and batch_full:
                        # Timestamp spans or reaches batch tail: stream via bounded keyset without full-group ORM load!
                        _collect_timestamp_group(g_ts, cursor_bound=None)
                    else:
                        g_accepted: list[tuple[ResearchEvent, datetime, int, list[EventMatchSummary]]] = []
                        for ev, eff_dt in g_rows:
                            if ev.id in seen_ev_ids:
                                continue
                            m_list = _resolve_owner_matches_for_event_readonly(
                                ev,
                                profiles=profiles,
                                active_bindings=active_bindings,
                                prefs=prefs,
                                live_keys=live_keys,
                                profile_id_filter=profile_id,
                                asset_key_filter=asset_key,
                            )
                            if need_match_filter and not m_list:
                                continue
                            rel_score = max((m.relevance_score for m in m_list), default=0)
                            g_accepted.append((ev, eff_dt, rel_score, m_list))
                        g_accepted.sort(key=lambda x: (x[2], x[0].id), reverse=True)
                        for ev, eff_dt, rel_score, m_list in g_accepted:
                            seen_ev_ids.add(ev.id)
                            matches_by_ev[ev.id] = m_list
                            collected.append((ev, eff_dt, rel_score))
                            if len(collected) > eff_limit:
                                break
                    if len(collected) > eff_limit:
                        break

                upper_ts_exclusive = groups[-1][0]
                if not batch_full:
                    break

            collected.sort(key=lambda tup: (tup[1], tup[2], tup[0].id), reverse=True)

        has_more = len(collected) > eff_limit
        page_tuples = collected[:eff_limit]
        page_rows = [tup[0] for tup in page_tuples]

        # Batch-load evidence counts & latest evidence items
        ev_ids = [r.id for r in page_rows]
        ev_counts: dict[str, int] = {}
        if ev_ids:
            for eid, cnt in session.execute(
                select(ResearchEventEvidence.event_id, func.count(ResearchEventEvidence.id))
                .where(ResearchEventEvidence.event_id.in_(ev_ids))
                .group_by(ResearchEventEvidence.event_id)
            ).all():
                ev_counts[str(eid)] = int(cnt or 0)

        latest_ids = [r.latest_evidence_id for r in page_rows if r.latest_evidence_id]
        latest_by_id: dict[str, NewsItem] = {}
        if latest_ids:
            for ni in session.scalars(select(NewsItem).where(NewsItem.id.in_(latest_ids))):
                latest_by_id[ni.id] = ni

        items_out = [
            _serialize_event_summary(
                ev,
                evidence_count=ev_counts.get(ev.id, 0),
                latest_item=latest_by_id.get(ev.latest_evidence_id) if ev.latest_evidence_id else None,
                effective_published_at=eff_dt,
                owner_matches=matches_by_ev.get(ev.id, []),
            )
            for ev, eff_dt, _rel in page_tuples
        ]

        next_cursor_str: str | None = None
        if has_more and page_tuples:
            tail_ev, tail_eff_dt, tail_rel = page_tuples[-1]
            if view == 'scheduled':
                if tail_ev.scheduled_at is not None:
                    next_cursor_str = _encode_cursor({'v': view, 't': _iso(tail_ev.scheduled_at), 'id': tail_ev.id})
            else:
                next_cursor_str = _encode_cursor({'v': view, 't': _iso(tail_eff_dt), 'r': tail_rel, 'id': tail_ev.id})

        cov_stat, cov_label, cov_detail, prof_cov = _compute_owner_coverage_summary(
            session,
            owner,
            currency=currency,
            asset_key=asset_key,
            profile_id=profile_id,
            profiles=profiles,
            active_bindings=active_bindings,
            prefs=prefs,
        )
        return NewsEventsPageResponse(
            owner_fingerprint=owner_fingerprint(owner),
            view=view,
            coverage_status=cov_stat,  # type: ignore[arg-type]
            coverage_status_label=cov_label,
            coverage_detail=cov_detail,
            profile_coverage=prof_cov,
            items=items_out,
            limit=eff_limit,
            has_more=has_more,
            next_cursor=next_cursor_str,
            auto_fetch_enabled=False,
        )
    finally:
        request_owner.reset(tok)


def query_news_event_detail(
    session,
    owner: str,
    event_id: str,
    *,
    currency: str | None = None,
) -> ResearchEventDetailResponse:
    """Strictly read-only event detail including traceable evidence versions, N3 exposure,
    observation window, active verification summary, original/revised values & owner-isolated matches."""
    tok = request_owner.set(owner)
    try:
        ev = session.scalar(select(ResearchEvent).where(ResearchEvent.id == event_id))
        if ev is None:
            raise HTTPException(404, '研究事件不存在。')

        linked = session.execute(
            select(ResearchEventEvidence, NewsItem)
            .join(NewsItem, NewsItem.id == ResearchEventEvidence.news_item_id)
            .where(ResearchEventEvidence.event_id == ev.id)
            .order_by(NewsItem.published_at.desc(), NewsItem.content_version.desc(), NewsItem.id.desc())
        ).all()

        profiles, active_bindings, prefs, live_keys = _load_owner_readonly_match_context(session, owner)
        owner_matches = _resolve_owner_matches_for_event_readonly(
            ev,
            profiles=profiles,
            active_bindings=active_bindings,
            prefs=prefs,
            live_keys=live_keys,
        )
        passed_items = [ni for _lk, ni in linked if ni.quality_status == 'passed']
        latest_item = passed_items[0] if passed_items else (linked[0][1] if linked else None)
        eff_pub_at = passed_items[0].published_at if passed_items else (latest_item.published_at if latest_item else ev.occurred_at)

        ev_summary = _serialize_event_summary(
            ev,
            evidence_count=len(linked),
            latest_item=latest_item,
            effective_published_at=eff_pub_at,
            owner_matches=owner_matches,
        )
        evidences_out: list[NewsEvidenceDetail] = []
        for lk, ni in linked:
            safe_url = normalize_public_https_url(ni.canonical_url, allow_query=True)
            ni_payload = ni.payload if isinstance(ni.payload, dict) else {}
            ni_loc = ni.evidence_locator if isinstance(ni.evidence_locator, dict) else {}
            raw_bstat = str(ni_payload.get('body_status') or 'not_fetched')
            bstat: Literal['not_fetched', 'parsed', 'incomplete', 'malformed'] = (
                raw_bstat if raw_bstat in {'not_fetched', 'parsed', 'incomplete', 'malformed'} else 'not_fetched'
            )  # type: ignore[assignment]
            can_fetch = (
                ni.source == 'sec_edgar'
                and bool(ni_loc.get('cik'))
                and bool(ni_loc.get('accession_number'))
                and bool(ni_loc.get('primary_document'))
            )
            evidences_out.append(
                NewsEvidenceDetail(
                    id=ni.id,
                    source=ni.source,
                    external_id=ni.external_id,
                    content_version=int(ni.content_version),
                    canonical_url=safe_url,
                    url_safe=bool(safe_url),
                    title=ni.title,
                    summary=ni.summary,
                    published_at=_iso(ni.published_at) or '',
                    fetched_at=_iso(ni.fetched_at) or '',
                    evidence_locator=dict(ni_loc),
                    parser_version=ni.parser_version,
                    entity_key=ni.entity_key,
                    entity_name=ni.entity_name,
                    correction_status=ni.correction_status,
                    correction_status_label=CORRECTION_STATUS_LABELS.get(ni.correction_status, ni.correction_status),
                    supersedes_item_id=ni.supersedes_item_id,
                    relation_type=lk.relation_type,
                    relation_type_label=RELATION_TYPE_LABELS.get(lk.relation_type, lk.relation_type),
                    is_primary=bool(lk.is_primary),
                    quality_status=ni.quality_status,
                    quality_status_label=QUALITY_STATUS_LABELS.get(ni.quality_status, ni.quality_status),
                    quality_issues=list(ni.quality_issues or []),
                    is_official=bool(ni.is_official),
                    body_status=bstat,
                    body_excerpt=str(ni_payload.get('body_excerpt') or ''),
                    body_fetched_at=str(ni_payload.get('body_fetched_at')) if ni_payload.get('body_fetched_at') else None,
                    body_truncated=bool(ni_payload.get('body_truncated', False)),
                    body_issues=[str(x) for x in (ni_payload.get('body_issues') or [])],
                    can_fetch_body=can_fetch,
                )
            )

        exposure = compute_event_exposure_for_owner(
            session,
            owner,
            ev,
            currency=currency,
            effective_published_at=eff_pub_at,
            profiles=profiles,
            active_bindings=active_bindings,
        )
        obs_window = compute_observation_window(ev, effective_published_at=eff_pub_at)
        verif = compute_event_verification_summary(
            session,
            owner,
            ev,
            linked,
            [m.profile_id for m in owner_matches],
        )
        val_records = extract_event_value_records(ev, linked)

        return ResearchEventDetailResponse(
            owner_fingerprint=owner_fingerprint(owner),
            event=ev_summary,
            evidences=evidences_out,
            exposure=exposure,
            observation_window=obs_window,
            verification_summary=verif,
            value_records=val_records,
            auto_fetch_enabled=False,
        )
    finally:
        request_owner.reset(tok)


# ---------------------------------------------------------------------------
# Read-Only FastAPI Routes (Mounted under `local_access` in main.py)
# ---------------------------------------------------------------------------

@router.get('/events', response_model=NewsEventsPageResponse)
def list_news_events_endpoint(
    view: Literal['mainstream', 'scheduled', 'all'] = Query(default='mainstream'),
    currency: str | None = Query(default=None, max_length=20),
    asset_key: str | None = Query(default=None, max_length=160),
    profile_id: str | None = Query(default=None, max_length=36),
    status: str | None = Query(default=None, max_length=24),
    matched_only: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=300),
):
    owner = require_active_owner()
    try:
        with Session() as s:
            return query_news_events(
                s,
                owner,
                view=view,
                currency=currency,
                asset_key=asset_key,
                profile_id=profile_id,
                status=status,
                matched_only=matched_only,
                limit=limit,
                cursor=cursor,
            )
    except ProgrammingError as exc:
        if _is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        raise


@router.get('/events/{event_id}', response_model=ResearchEventDetailResponse)
def get_news_event_detail_endpoint(
    event_id: str,
    currency: str | None = Query(default=None, max_length=20),
):
    owner = require_active_owner()
    try:
        with Session() as s:
            return query_news_event_detail(s, owner, event_id, currency=currency)
    except ProgrammingError as exc:
        if _is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        raise


@router.get('/events/{event_id}/exposure', response_model=EventExposureProjection)
def get_news_event_exposure_endpoint(
    event_id: str,
    currency: str | None = Query(default=None, max_length=20),
):
    owner = require_active_owner()
    try:
        with Session() as s:
            ev = s.scalar(select(ResearchEvent).where(ResearchEvent.id == event_id))
            if ev is None:
                raise HTTPException(404, '研究事件不存在。')
            return compute_event_exposure_for_owner(s, owner, ev, currency=currency)
    except ProgrammingError as exc:
        if _is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        raise


def fetch_and_store_sec_evidence_body(
    owner: str,
    item_id: str,
    *,
    force: bool = False,
    fetch_body_fn: Any = None,
) -> NewsEvidenceBodyResponse:
    """Explicit on-demand SEC filing body fetch & plain-text sanitization (zero DB held during network)."""
    from .outbound_http import OutboundHttpError
    from .sec_client import SEC_SOURCE, fetch_sec_filing_body

    # 1. Short read-only lookup of evidence locator (release DB before network!)
    tok = request_owner.set(owner)
    try:
        with Session() as s:
            ni = s.scalar(select(NewsItem).where(NewsItem.id == item_id))
            if ni is None:
                raise HTTPException(404, '公开证据条目不存在。')
            if ni.source != SEC_SOURCE:
                raise HTTPException(422, '仅支持对 SEC EDGAR 申报条目按需拉取纯文本安全摘要。')
            loc = dict(ni.evidence_locator or {})
            payload = dict(ni.payload or {})
            ext_id = ni.external_id
            src = ni.source
            existing_status = str(payload.get('body_status') or 'not_fetched')
            if not force and existing_status == 'parsed' and payload.get('body_excerpt'):
                return NewsEvidenceBodyResponse(
                    owner_fingerprint=owner_fingerprint(owner),
                    item_id=item_id,
                    source=src,
                    external_id=ext_id,
                    body_status='parsed',
                    body_excerpt=str(payload.get('body_excerpt') or ''),
                    body_fetched_at=str(payload.get('body_fetched_at')) if payload.get('body_fetched_at') else None,
                    body_truncated=bool(payload.get('body_truncated', False)),
                    body_issues=[str(x) for x in (payload.get('body_issues') or [])],
                    already_cached=True,
                )
            cik = str(loc.get('cik') or '').strip()
            acc = str(loc.get('accession_number') or ext_id).strip()
            pdoc = str(loc.get('primary_document') or '').strip()
            if not cik or not acc or not pdoc:
                raise HTTPException(422, '该 SEC 申报缺少主文档定位信息，请直接点击官方链接核验。')
    finally:
        request_owner.reset(tok)

    # 2. Fetch & sanitize untrusted SEC document strictly outside DB transactions
    eff_fetch = fetch_body_fn or fetch_sec_filing_body
    try:
        body_res = eff_fetch(cik, acc, pdoc)
    except OutboundHttpError as exc:
        status_code = 429 if exc.kind == 'rate_limited' else 502
        raise HTTPException(status_code, exc.safe_message) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

    bstat = str(body_res.get('body_status') or 'malformed')
    if bstat not in {'parsed', 'incomplete', 'malformed'}:
        bstat = 'malformed'
    excerpt = str(body_res.get('body_excerpt') or '')
    fetched_at_s = str(body_res.get('body_fetched_at') or _iso(now()) or '')
    truncated = bool(body_res.get('body_truncated', False))
    issues = [str(x) for x in (body_res.get('body_issues') or [])]
    bsha = str(body_res.get('body_sha256') or '')

    # 3. Short transactional update of NewsItem.payload (preserves original index title/summary/sha256!)
    tok2 = request_owner.set(owner)
    try:
        with Session.begin() as s:
            ni = s.scalar(select(NewsItem).where(NewsItem.id == item_id).with_for_update())
            if ni is None:
                raise HTTPException(404, '公开证据条目不存在。')
            updated_payload = dict(ni.payload or {})
            updated_payload.update({
                'body_status': bstat,
                'body_excerpt': excerpt,
                'body_fetched_at': fetched_at_s,
                'body_truncated': truncated,
                'body_issues': issues,
                'body_sha256': bsha,
                'body_char_count': int(body_res.get('body_char_count') or len(excerpt)),
            })
            ni.payload = updated_payload
    finally:
        request_owner.reset(tok2)

    return NewsEvidenceBodyResponse(
        owner_fingerprint=owner_fingerprint(owner),
        item_id=item_id,
        source=src,
        external_id=ext_id,
        body_status=bstat,  # type: ignore[arg-type]
        body_excerpt=excerpt,
        body_fetched_at=fetched_at_s,
        body_truncated=truncated,
        body_issues=issues,
        already_cached=False,
    )


@router.post('/evidences/{item_id}/fetch-body', response_model=NewsEvidenceBodyResponse)
def fetch_news_evidence_body_endpoint(
    item_id: str,
    force: bool = Query(default=False),
):
    from .local_mode import throttle

    owner = require_active_owner()
    throttle('sec-body:' + owner, 12, 60)
    try:
        return fetch_and_store_sec_evidence_body(owner, item_id, force=force)
    except ProgrammingError as exc:
        if _is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        raise


from .research_jobs import ResearchJobResponse


@router.post('/profiles/{profile_id}/sec-refresh', status_code=202, response_model=ResearchJobResponse)
def trigger_profile_sec_refresh_endpoint(
    profile_id: str,
    body: SecProfileRefreshRequest | None = None,
):
    from .local_mode import throttle
    from .research_jobs import (
        _raise_if_missing_table,
        _serialize_job,
        enqueue_sec_filings_refresh_job,
    )

    owner = require_active_owner()
    throttle('sec-refresh:' + owner, 10, 60)
    req = body or SecProfileRefreshRequest()
    try:
        job, deduplicated = enqueue_sec_filings_refresh_job(
            owner,
            profile_id=profile_id,
            lookback_days=req.lookback_days,
            overlap_days=req.overlap_days,
            force=req.force,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except ProgrammingError as exc:
        if _is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        _raise_if_missing_table(exc)
    return ResearchJobResponse(**_serialize_job(job, deduplicated=deduplicated))
