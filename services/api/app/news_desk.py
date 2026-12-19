"""News Desk (P0a + P0b): local-only source routing, owned research profiles/bookmarks, and personal archives."""
from __future__ import annotations

import base64
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select

from .config import ROOT
from .db import Account, SavedReport, request_owner
from .manual_holdings import build_holding_view
from .portfolio_insights import _is_derivative_row, _row_crypto_tag
from .research_profiles import (
    INVALID_OWNERS,
    list_profiles_snapshot,
    normalize_public_https_url,
    owner_fingerprint,
    require_active_owner,
)

LEGACY_OWNER = 'legacy'

ENTRY_TIER_LABELS = {
    'regulatory': '监管披露',
    'issuer': '发行方或项目方',
    'third_party': '第三方',
    'bookmark': '个人书签',
    'market_link': '行情链接',
}

ENTRY_LEVEL_LABELS = {
    'search_portal': '监管检索首页',
    'entity_search_portal': '主体级检索入口',
    'product_aux': '第三方辅助页',
    'project_official': '项目官方入口',
    'bookmark': '个人书签',
    'market_link': '行情参考链接',
}

REFRESH_STATUS_LABELS = {
    'no_subscription': '无订阅',
    'never_refreshed': '从未刷新',
    'ok_no_new': '成功无新增',
    'partial_failure': '部分失败',
    'cache_stale': '缓存过期',
}

# Curated verified crypto spot project directory (official / governance / release pages only).
# Matched strictly on confirmed spot assets; derivatives and stock tokens NEVER inherit these entries.
VERIFIED_CRYPTO_DIRECTORY: dict[str, list[dict[str, str]]] = {
    'BTC': [
        {
            'institution': 'Bitcoin Core',
            'url': 'https://bitcoincore.org/en/releases/',
            'scope': 'Bitcoin Core 客户端发布记录与安全通告',
        },
        {
            'institution': 'Bitcoin.org',
            'url': 'https://bitcoin.org/en/alerts',
            'scope': '比特币网络状态与重要安全提示',
        },
    ],
    'ETH': [
        {
            'institution': 'Ethereum Foundation Blog',
            'url': 'https://blog.ethereum.org/',
            'scope': '以太坊基金会官方公告与网络升级说明',
        },
        {
            'institution': 'Ethereum Roadmap',
            'url': 'https://ethereum.org/en/roadmap/',
            'scope': '以太坊协议升级路线与公开资料',
        },
    ],
    'SOL': [
        {
            'institution': 'Solana Foundation',
            'url': 'https://solana.com/news',
            'scope': 'Solana 官方动态、生态与网络升级公告',
        },
        {
            'institution': 'Solana Status',
            'url': 'https://status.solana.com/',
            'scope': 'Solana 主网运行状态与事件历史',
        },
    ],
    'BNB': [
        {
            'institution': 'BNB Chain Blog',
            'url': 'https://www.bnbchain.org/en/blog',
            'scope': 'BNB Chain 官方公告与协议升级记录',
        },
    ],
    'AVAX': [
        {
            'institution': 'Avalanche Blog',
            'url': 'https://www.avax.network/blog',
            'scope': 'Avalanche 官方公告与网络动态',
        },
    ],
    'LINK': [
        {
            'institution': 'Chainlink Blog',
            'url': 'https://blog.chain.link/',
            'scope': 'Chainlink 官方发布与产品更新',
        },
    ],
    'UNI': [
        {
            'institution': 'Uniswap Governance',
            'url': 'https://gov.uniswap.org/',
            'scope': 'Uniswap 协议治理提案与投票记录',
        },
    ],
    'AAVE': [
        {
            'institution': 'Aave Governance',
            'url': 'https://governance.aave.com/',
            'scope': 'Aave 协议治理提案与风险参数公告',
        },
    ],
    'ARB': [
        {
            'institution': 'Arbitrum Governance',
            'url': 'https://forum.arbitrum.foundation/',
            'scope': 'Arbitrum DAO 治理提案与官方通告',
        },
    ],
    'OP': [
        {
            'institution': 'Optimism Governance',
            'url': 'https://gov.optimism.io/',
            'scope': 'Optimism 治理提案与 Superchain 升级公告',
        },
    ],
    'SUI': [
        {
            'institution': 'Sui Blog',
            'url': 'https://blog.sui.io/',
            'scope': 'Sui 官方公告与主网升级说明',
        },
    ],
    'TON': [
        {
            'institution': 'TON Blog',
            'url': 'https://blog.ton.org/',
            'scope': 'TON 基金会官方公告与生态更新',
        },
    ],
    'DOT': [
        {
            'institution': 'Polkadot Forum',
            'url': 'https://forum.polkadot.network/',
            'scope': 'Polkadot 官方治理与技术讨论',
        },
    ],
    'ATOM': [
        {
            'institution': 'Cosmos Hub Forum',
            'url': 'https://forum.cosmos.network/',
            'scope': 'Cosmos Hub 治理提案与协议公告',
        },
    ],
}

# Fixed, non-scannable allowlist for historical excerpt compatibility (P0a).
LEGACY_HISTORICAL_MANIFEST = (
    {
        'id': 'sol-history-20261021',
        'title': 'SOL 近期盈利背景分析（历史节选 · 3.3 节）',
        'as_of': '2026-10-21T01:49:51+08:00',
        'relative_path': Path('output') / 'reports' / 'SOL持仓与交易分析_20261021.md',
        'section_start': '### 3.3 ',
        'section_end': '## 4.',
        'download_url': '/api/research/sol-history',
        'filename': 'SOL-research-20261021.md',
        'excerpt_scope': '仅限原授权身份 · 2026-10-21 历史窗口第 3.3 节（非当前行情归因）',
        'allowed_owners': frozenset({LEGACY_OWNER}),
    },
)


def _make_entry(
    *,
    institution: str,
    url: str,
    entry_tier: str,
    entry_level: str,
    scope: str,
    copy_code: str | None = None,
    search_hint: str | None = None,
    sources: list[str] | None = None,
) -> dict[str, Any] | None:
    safe_url = normalize_public_https_url(url)
    if not safe_url:
        return None
    return {
        'institution': institution,
        'url': safe_url,
        'entry_tier': entry_tier,
        'tier_label': ENTRY_TIER_LABELS.get(entry_tier, entry_tier),
        'entry_level': entry_level,
        'entry_level_label': ENTRY_LEVEL_LABELS.get(entry_level, entry_level),
        'scope': scope,
        'access_mode': 'manual_verify',
        'access_mode_label': '人工核验',
        'auto_fetched': False,
        'auto_subscribe': False,
        'copy_code': copy_code,
        'search_hint': search_hint,
        'provenance': sources or ['系统模板'],
    }


def _row_source_label(row: dict[str, Any]) -> str:
    if row.get('has_source') is False or str(row.get('account_id') or '').startswith('unassigned:'):
        return '未指定来源'
    platform = row.get('platform') or ''
    if platform == 'Alipay':
        platform = '支付宝'
    name = (row.get('account_name') or '').strip()
    if platform and name:
        return name if name.lower().startswith(platform.lower()) else f'{platform} · {name}'
    return platform or name or '未指定来源'


def _extract_asset_flags(asset: dict[str, Any]) -> tuple[bool, str | None]:
    is_derivative = False
    crypto_tag: str | None = None
    for row in asset.get('rows') or []:
        if _is_derivative_row(row):
            is_derivative = True
            crypto_tag = 'derivative'
        else:
            tag = _row_crypto_tag(row)
            if tag == 'derivative':
                is_derivative = True
                crypto_tag = 'derivative'
            elif tag == 'stock_token' and crypto_tag != 'derivative':
                crypto_tag = 'stock_token'
    return is_derivative, crypto_tag


def _extract_canonical_code(asset: dict[str, Any]) -> str:
    rows = asset.get('rows') or []
    for row in rows:
        if row.get('canonical_code'):
            return str(row['canonical_code']).strip().upper()
    return str(asset.get('market_symbol') or asset.get('symbol') or '').strip().upper()


def _collect_market_links(asset: dict[str, Any]) -> list[dict[str, Any]]:
    by_url: dict[str, list[str]] = {}
    rows = asset.get('rows') or []
    for row in rows:
        safe_url = normalize_public_https_url(row.get('market_url'))
        if not safe_url:
            continue
        label = _row_source_label(row)
        bucket = by_url.setdefault(safe_url, [])
        if label not in bucket:
            bucket.append(label)
    if not by_url and asset.get('market_url'):
        safe_url = normalize_public_https_url(asset.get('market_url'))
        if safe_url:
            by_url[safe_url] = ['已有行情链接']
    links = []
    for url, owners in by_url.items():
        entry = _make_entry(
            institution='已绑定行情链接',
            url=url,
            entry_tier='market_link',
            entry_level='market_link',
            scope='已有行情链接，仅供人工跳转查看，不自动订阅公告',
            sources=owners,
        )
        if entry:
            links.append(entry)
    return links


def build_asset_research_entry(
    asset: dict[str, Any],
    profile_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Route a deduplicated holding_view asset to verified manual research entries, user bookmarks, and gap reasons.

    Strictly uses resolved asset_type, market, confirmed status, and row tags; never guesses
    asset_type from key prefixes and never fabricates unverified direct URLs.
    """
    key = str(asset['key'])
    symbol = str(asset['symbol'])
    currency = str(asset['currency'])
    asset_type = str(asset.get('asset_type') or 'other').strip().lower()
    display_category = str(asset.get('display_category') or ('unclassified' if asset_type == 'other' else asset_type))
    market = str(asset.get('market') or '').strip().upper()
    confirmed = bool(asset.get('confirmed'))
    canonical_code = _extract_canonical_code(asset)
    is_derivative, crypto_tag = _extract_asset_flags(asset)

    research_entries: list[dict[str, Any]] = []
    gap_kind: str | None = None
    gap_reason: str | None = None
    auto_fetch_boundary = '当前版本（P0a）仅提供本地清单与人工核验入口，未启用自动抓取。'
    target_codes: dict[str, str] = {}

    if is_derivative:
        gap_kind = 'derivative_no_spot_inheritance'
        gap_reason = '合约/衍生品不继承现货项目官方入口；请核对交易所合约规则或自行补充研究记录。'
        auto_fetch_boundary = '合约及衍生品不继承现货入口，暂不提供自动公告订阅。'
    elif crypto_tag == 'stock_token':
        gap_kind = 'stock_token_no_spot_inheritance'
        gap_reason = '股票代币不继承加密现货或对应股票的官方披露入口；请核对代币发行方说明并人工核查。'
        auto_fetch_boundary = '股票代币不继承现货或股票主体入口，暂不提供自动公告订阅。'
    elif asset_type == 'other' or not market:
        gap_kind = 'unclassified_or_missing_market'
        gap_reason = '尚未确认品种或交易市场，暂不匹配公开披露入口；请前往「我的组合」补充资产类型与市场。'
        auto_fetch_boundary = '补充品种与市场后再匹配对应市场的公开研究入口。'
    elif not confirmed:
        if asset_type == 'crypto':
            gap_kind = 'unverified_crypto_project'
            gap_reason = '交易对或代码不足以确认加密项目身份，且未收录于已核验项目目录；禁止构造未经验证的直达外链。'
            auto_fetch_boundary = '交易对不足以证明项目身份，未确认主体前不提供自动入口。'
        else:
            gap_kind = 'unconfirmed_identity'
            gap_reason = '标的代码与市场/计价币尚未形成规范标识，暂不构造直达外链；请前往「我的组合」核对代码与市场。'
            auto_fetch_boundary = '规范标识确认后才匹配对应市场入口。'
    elif market == 'US' and asset_type == 'stock':
        target_codes = {'display_code': symbol, 'edgar_code': canonical_code}
        entry = _make_entry(
            institution='SEC EDGAR',
            url='https://www.sec.gov/edgar/search/',
            entry_tier='regulatory',
            entry_level='search_portal',
            scope='美国上市公司法定申报检索（10-K / 10-Q / 8-K / 20-F / 6-K）',
            copy_code=canonical_code,
            search_hint=f'在 SEC EDGAR 搜索框输入代码 {canonical_code}，核对申报主体（CIK）及最新定期/重大事项申报。',
        )
        if entry:
            research_entries.append(entry)
        auto_fetch_boundary = '确认公司申报主体（CIK）后可在后续批次启用 SEC 申报刷新；当前提供人工检索入口，不自动猜拼公司 IR 网址。'
    elif market == 'US' and asset_type == 'etf':
        target_codes = {'display_code': symbol, 'edgar_code': canonical_code}
        for item in (
            _make_entry(
                institution='SEC EDGAR（基金与 ETF 检索）',
                url='https://www.sec.gov/edgar/search/',
                entry_tier='regulatory',
                entry_level='entity_search_portal',
                scope='主体级检索：同一申报信托可能含多只 ETF，产品级证据确认前仅提供主体级人工入口',
                copy_code=canonical_code,
                search_hint=f'在 SEC EDGAR 输入 {canonical_code} 或发行商名称，核对对应 Series / Class 与招募说明书。',
            ),
            _make_entry(
                institution='SEC Investment Company Search',
                url='https://www.sec.gov/edgar/searchedgar/mutualsearch',
                entry_tier='regulatory',
                entry_level='entity_search_portal',
                scope='SEC 共同基金与 ETF 目录检索（按基金系列/份额核验）',
                copy_code=canonical_code,
                search_hint=f'使用代码 {canonical_code} 检索基金系列及发行商正式申报文件。',
            ),
        ):
            if item:
                research_entries.append(item)
        auto_fetch_boundary = '同一申报主体可能包含多只 ETF；产品证据不足时仅展示主体级入口，不自动归并公告。'
    elif market in {'CN_SH', 'CN_SZ'} and asset_type in {'stock', 'etf'}:
        digits = canonical_code[:6] if re.fullmatch(r'\d{6}(?:\.(?:SS|SH|SZ))?', canonical_code) else ''
        if not digits:
            gap_kind = 'unconfirmed_identity'
            gap_reason = '沪深代码不符合 6 位规范格式，暂不生成披露检索入口。'
        else:
            mkt_label = '沪市' if market == 'CN_SH' else '深市'
            kind_label = '场内 ETF（可另行核对基金管理人公告）' if asset_type == 'etf' else '上市公司'
            target_codes = {'display_code': digits, 'provider_code': canonical_code}
            exchange_inst = '上海证券交易所' if market == 'CN_SH' else '深圳证券交易所'
            exchange_url = (
                'https://www.sse.com.cn/disclosure/listedinfo/announcement/'
                if market == 'CN_SH'
                else 'https://www.szse.cn/disclosure/listed/notice/index.html'
            )
            for item in (
                _make_entry(
                    institution='巨潮资讯网（CNINFO）',
                    url='https://www.cninfo.com.cn/',
                    entry_tier='regulatory',
                    entry_level='search_portal',
                    scope=f'{mkt_label}{kind_label}法定信息披露检索',
                    copy_code=digits,
                    search_hint=f'在巨潮资讯网输入 6 位代码 {digits}（{mkt_label}）检索最新公告与定期报告。',
                ),
                _make_entry(
                    institution=exchange_inst,
                    url=exchange_url,
                    entry_tier='regulatory',
                    entry_level='search_portal',
                    scope=f'{exchange_inst}官方公告与监管问询检索',
                    copy_code=digits,
                    search_hint=f'在{exchange_inst}信息披露页按 6 位代码 {digits} 检索原始公告。',
                ),
            ):
                if item:
                    research_entries.append(item)
            auto_fetch_boundary = '已保留 6 位代码与沪深市场信息；当前仅提供官方人工检索入口，暂不自动抓取。'
    elif market == 'HK' and asset_type in {'stock', 'etf'}:
        raw_base = canonical_code[:-3] if canonical_code.endswith('.HK') else canonical_code
        if not re.fullmatch(r'\d{1,5}', raw_base) or int(raw_base) <= 0:
            gap_kind = 'unconfirmed_identity'
            gap_reason = '港股代码无法转换为披露易 5 位股份代号，暂不生成入口。'
        else:
            hkex_code = str(int(raw_base)).zfill(5)
            target_codes = {'display_code': symbol, 'provider_code': canonical_code, 'hkex_code': hkex_code}
            entry = _make_entry(
                institution='香港交易所披露易（HKEXnews）',
                url='https://www.hkexnews.hk/index_c.htm',
                entry_tier='regulatory',
                entry_level='search_portal',
                scope='香港上市公司及港股 ETF 法定公告检索（已转换为 5 位股份代号）',
                copy_code=hkex_code,
                search_hint=f'在披露易输入 5 位股份代号 {hkex_code} 检索公告（行情供应商代码：{canonical_code}）。',
            )
            if entry:
                research_entries.append(entry)
            auto_fetch_boundary = '展示代码与供应商代码分存并按披露易 5 位格式转换；当前仅提供人工检索入口。'
    elif market == 'MY' and asset_type in {'stock', 'etf'}:
        raw_base = canonical_code[:-3] if canonical_code.endswith('.KL') else canonical_code
        if not re.fullmatch(r'[A-Z0-9]{4,8}', raw_base):
            gap_kind = 'unconfirmed_identity'
            gap_reason = '马股代码不符合规范格式，暂不生成披露检索入口。'
        else:
            target_codes = {'display_code': raw_base, 'provider_code': canonical_code}
            entry = _make_entry(
                institution='马来西亚交易所（Bursa Malaysia）',
                url='https://www.bursamalaysia.com/market_information/announcements/company_announcement',
                entry_tier='regulatory',
                entry_level='search_portal',
                scope='马来西亚交易所上市公司及 ETF 法定公告检索',
                copy_code=raw_base,
                search_hint=f'在 Bursa Malaysia 公告页按股票代码 {raw_base} 检索最新财报与公司公告（行情代码：{canonical_code}）。',
            )
            if entry:
                research_entries.append(entry)
            auto_fetch_boundary = '已保留马股代码与 MYR 计价信息；当前提供交易所官方人工检索入口。'
    elif market == 'FUND_CN' and asset_type == 'fund':
        if not re.fullmatch(r'\d{6}', canonical_code):
            gap_kind = 'unconfirmed_identity'
            gap_reason = '境内场外基金代码须为 6 位数字（保留前导零），暂不生成入口。'
        else:
            target_codes = {'display_code': canonical_code, 'fund_code': canonical_code}
            for item in (
                _make_entry(
                    institution='中国证监会基金电子披露网站',
                    url='https://eid.csrc.gov.cn/fund/disclose/index.html',
                    entry_tier='regulatory',
                    entry_level='search_portal',
                    scope='境内公募基金法定公告、季报、年报与管理人披露检索',
                    copy_code=canonical_code,
                    search_hint=f'在证监会基金电子披露平台输入 6 位基金代码 {canonical_code}（保留前导零，勿与同号股票混淆）。',
                ),
                _make_entry(
                    institution='天天基金（辅助资料）',
                    url=f'https://fund.eastmoney.com/{canonical_code}.html',
                    entry_tier='third_party',
                    entry_level='product_aux',
                    scope=f'第三方基金档案与公告索引（代码 {canonical_code}，仅作辅助，以管理人与证监会披露为准）',
                ),
            ):
                if item:
                    research_entries.append(item)
            auto_fetch_boundary = '已保留 6 位前导零基金代码且不与同号股票合并；当前仅提供人工核验入口。'
    elif market == 'CRYPTO' and asset_type == 'crypto':
        dir_entries = VERIFIED_CRYPTO_DIRECTORY.get(canonical_code)
        if dir_entries:
            target_codes = {'display_code': symbol, 'spot_asset': canonical_code}
            for spec in dir_entries:
                item = _make_entry(
                    institution=spec['institution'],
                    url=spec['url'],
                    entry_tier='issuer',
                    entry_level='project_official',
                    scope=f"{spec['scope']}（仅适用于已确认现货资产 {canonical_code}；同名代币或跨链封装资产请勿套用）",
                )
                if item:
                    research_entries.append(item)
            auto_fetch_boundary = '项目目录按已确认现货身份绑定；合约与股票代币不继承此入口，当前不自动抓取。'
        else:
            gap_kind = 'unverified_crypto_project'
            gap_reason = f'现货代码 {canonical_code} 暂未收录于已核验项目目录，禁止构造未经验证的官网链接；可在后续版本补充研究档案与个人书签。'
            auto_fetch_boundary = '未收录于已核验项目目录前仅支持人工补充。'
    else:
        gap_kind = 'unconfigured_market_template'
        gap_reason = f'暂未配置 {market} 市场（{display_category}）的已验证披露模板，禁止构造未经验证的直达链接；可先核对行情链接或在后续版本添加书签。'
        auto_fetch_boundary = '该市场尚未配置验证模板，仅支持人工核验与后续个人书签。'

    market_links = _collect_market_links(asset)

    # Merge personal HTTPS bookmarks alongside system entries; deduplicate overlapping URLs preserving provenance.
    research_by_url = {entry['url']: entry for entry in research_entries}
    user_bookmarks = list(profile_data.get('bookmarks') or []) if profile_data else []
    user_tags = list(profile_data.get('tags') or []) if profile_data else []
    for bm in user_bookmarks:
        if not isinstance(bm, dict):
            continue
        safe_bm_url = normalize_public_https_url(bm.get('url'), allow_query=False)
        if not safe_bm_url:
            continue
        bm_title = str(bm.get('title') or '个人书签').strip() or '个人书签'
        bm_note = str(bm.get('note') or '').strip()
        existing = research_by_url.get(safe_bm_url)
        if existing is not None:
            tag = f'个人书签（{bm_title}）'
            if tag not in existing['provenance']:
                existing['provenance'].append(tag)
        else:
            bm_entry = _make_entry(
                institution=bm_title,
                url=safe_bm_url,
                entry_tier='bookmark',
                entry_level='bookmark',
                scope=bm_note or '个人公开 HTTPS 书签（仅供浏览器人工核验，服务端不抓取）',
                sources=['个人书签'],
            )
            if bm_entry:
                research_entries.append(bm_entry)
                research_by_url[safe_bm_url] = bm_entry

    # Deduplicate overlapping URLs between research entries and market links while preserving provenance.
    deduped_market_links: list[dict[str, Any]] = []
    for link in market_links:
        existing = research_by_url.get(link['url'])
        if existing is not None:
            for src in link['provenance']:
                tag = f'行情链接（{src}）'
                if tag not in existing['provenance']:
                    existing['provenance'].append(tag)
        else:
            deduped_market_links.append(link)

    has_research_entry = len(research_entries) > 0
    return {
        'key': key,
        'symbol': symbol,
        'display_name': profile_data.get('display_name') if profile_data else None,
        'currency': currency,
        'confirmed': confirmed,
        'asset_type': asset_type,
        'display_category': display_category,
        'market': market,
        'market_symbol': str(asset.get('market_symbol') or ''),
        'canonical_code': canonical_code if confirmed else None,
        'target_codes': target_codes,
        'crypto_tag': crypto_tag,
        'is_derivative': is_derivative,
        'has_research_entry': has_research_entry,
        'research_entries': research_entries,
        'market_links': deduped_market_links,
        'gap_kind': gap_kind,
        'gap_reason': gap_reason,
        'refresh_status': 'no_subscription',
        'refresh_status_label': REFRESH_STATUS_LABELS['no_subscription'],
        'refreshable': False,
        'auto_fetch_boundary': auto_fetch_boundary,
        'profile': profile_data,
        'tags': user_tags,
        'bookmarks': user_bookmarks,
    }


def build_news_overview(session, portfolio: dict[str, Any]) -> dict[str, Any]:
    """Return local-only research routing, owned profiles/bookmarks & coverage indexed by asset key (zero valuation fields)."""
    owner = require_active_owner()
    holding_view = build_holding_view(session, portfolio)
    assets_all = holding_view.get('assets') or []
    groups = holding_view.get('groups') or []
    live_assets_by_key = {a['key']: a for a in assets_all}
    profile_snap = list_profiles_snapshot(session, live_assets_by_key)
    profiles_by_key = profile_snap['profiles_by_key']

    assets_by_cur: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for asset in assets_all:
        assets_by_cur[asset['currency']].append(asset)

    all_currencies = sorted({g['currency'] for g in groups} | set(assets_by_cur.keys()))
    assets_by_key: dict[str, dict[str, Any]] = {}
    currency_summaries: list[dict[str, Any]] = []

    for cur in all_currencies:
        cur_assets = assets_by_cur.get(cur, [])
        cur_keys: list[str] = []
        confirmed_count = 0
        with_link_count = 0
        refreshable_count = 0
        missing_entry_keys: list[str] = []

        for asset in cur_assets:
            entry = build_asset_research_entry(asset, profiles_by_key.get(asset['key']))
            key = entry['key']
            assets_by_key[key] = entry
            cur_keys.append(key)
            if entry['confirmed']:
                confirmed_count += 1
            if entry['has_research_entry']:
                with_link_count += 1
            else:
                missing_entry_keys.append(key)
            if entry['refreshable']:
                refreshable_count += 1

        currency_summaries.append({
            'currency': cur,
            'asset_keys': cur_keys,
            'coverage': {
                'effective_asset_count': len(cur_keys),
                'confirmed_identity_count': confirmed_count,
                'with_research_link_count': with_link_count,
                'refreshable_count': refreshable_count,
            },
            'missing_entry_keys': missing_entry_keys,
        })

    return {
        'owner_fingerprint': owner_fingerprint(owner),
        'ledger_version': portfolio.get('ledger_version'),
        'auto_refresh_enabled': False,
        'last_refresh_result': {
            'status': 'no_subscription',
            'status_label': REFRESH_STATUS_LABELS['no_subscription'],
            'message': '当前仅使用本地持仓、研究档案与已验证人工入口，页面加载不发起任何外部请求。',
        },
        'currencies': currency_summaries,
        'assets_by_key': assets_by_key,
        'profiles_by_key': profiles_by_key,
        'unmatched_profiles': profile_snap['unmatched_profiles'],
        'available_tags': profile_snap['available_tags'],
    }


_FENCE_OPEN_RE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')


def _extract_markdown_section(content: str, section_start: str) -> str | None:
    """Extract a line-start Markdown section up to the next same- or higher-level heading.

    Fails closed (returns None) if the start heading is not found at line start or if no
    subsequent same- or higher-level Markdown heading terminates the section.
    """
    prefix = section_start.strip()
    heading_match = re.match(r'^(#{1,6})[ \t]+', prefix)
    if not heading_match:
        return None
    level = len(heading_match.group(1))
    start_re = re.compile(rf'^{re.escape(prefix)}(?:[ \t]+.*)?$')
    stop_re = re.compile(rf'^ {{0,3}}#{{1,{level}}}(?:[ \t].*)?$')

    lines = content.splitlines(keepends=True)
    start_idx: int | None = None
    fence_char: str | None = None
    fence_len = 0

    for idx, raw_line in enumerate(lines):
        line = raw_line.rstrip('\r\n')
        if fence_char is not None:
            if re.match(rf'^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$', line):
                fence_char = None
                fence_len = 0
            continue

        open_match = _FENCE_OPEN_RE.match(line)
        if open_match:
            marker, info = open_match.group(1), open_match.group(2)
            if marker[0] == '~' or '`' not in info:
                fence_char = marker[0]
                fence_len = len(marker)
                continue

        if start_idx is None:
            if start_re.match(line):
                start_idx = idx
        elif stop_re.match(line):
            return ''.join(lines[start_idx:idx])

    return None


def _resolve_legacy_file(root: Path, relative_path: Path) -> Path | None:
    try:
        root_path = Path(root)
        base_dir = (root_path / 'output' / 'reports').resolve()
        candidate = (root_path / relative_path).resolve()
        candidate.relative_to(base_dir)
        if not candidate.exists() or not candidate.is_file():
            return None
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    return candidate


def load_legacy_sol_excerpt(*, root: Path | None = None) -> dict[str, Any] | None:
    """Load the single restricted legacy SOL section 3.3 excerpt for the original authorized owner only."""
    owner = request_owner.get()
    if owner != LEGACY_OWNER:
        return None
    item = LEGACY_HISTORICAL_MANIFEST[0]
    if owner not in item['allowed_owners']:
        return None
    if root is None:
        effective_root: Any = ROOT
    elif isinstance(root, str) and not root.strip():
        return None
    else:
        effective_root = root
    path = _resolve_legacy_file(effective_root, item['relative_path'])
    if path is None:
        return None
    try:
        content = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError, ValueError):
        return None
    excerpt = _extract_markdown_section(content, item['section_start'])
    if excerpt is None:
        return None
    return {
        'id': item['id'],
        'title': item['title'],
        'as_of': item['as_of'],
        'sha256': hashlib.sha256(content.encode('utf-8')).hexdigest(),
        'excerpt_sha256': hashlib.sha256(excerpt.encode('utf-8')).hexdigest(),
        'excerpt_scope': item['excerpt_scope'],
        'download_url': item['download_url'],
        'filename': item['filename'],
        'text': excerpt,
    }


def list_legacy_excerpts(*, root: Path | None = None) -> list[dict[str, Any]]:
    data = load_legacy_sol_excerpt(root=root)
    if not data:
        return []
    return [
        {
            'id': data['id'],
            'title': data['title'],
            'as_of': data['as_of'],
            'sha256': data['sha256'],
            'excerpt_sha256': data['excerpt_sha256'],
            'excerpt_scope': data['excerpt_scope'],
            'download_url': data['download_url'],
        }
    ]


def _encode_report_cursor(created_at: datetime, report_id: str) -> str:
    payload = {
        't': created_at.astimezone(timezone.utc).isoformat(),
        'i': report_id,
    }
    raw = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii')


def _decode_report_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        padded = cursor + '=' * (-len(cursor) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8'))
        if not isinstance(decoded, dict):
            raise ValueError('bad cursor')
        ts = datetime.fromisoformat(str(decoded['t']))
        rid = str(decoded['i']).strip()
        if ts.tzinfo is None or not rid or len(rid) > 64:
            raise ValueError('bad cursor')
        return ts.astimezone(timezone.utc), rid
    except Exception as exc:
        raise HTTPException(422, '分页游标格式无效，请刷新报告列表后重试。') from exc


def _account_scope_label(account_id: str, accounts: dict[str, Account]) -> str:
    if account_id == 'all':
        return '全部平台（我的投资账户）'
    acc = accounts.get(account_id)
    if acc is None:
        return f'单账户（{account_id}）'
    platform = '支付宝' if acc.platform == 'Alipay' else acc.platform
    return f'{acc.name}（{platform} · {acc.currency}）'


def list_research_reports(
    session,
    *,
    limit: int = 30,
    cursor: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Return paginated SavedReport metadata belonging strictly to the active owner."""
    owner = require_active_owner()
    if limit < 1 or limit > 100:
        raise HTTPException(422, '每页条数须在 1 到 100 之间。')

    stmt = select(SavedReport).where(SavedReport.owner_id == owner)
    if cursor:
        cursor_ts, cursor_id = _decode_report_cursor(cursor)
        stmt = stmt.where(
            (SavedReport.created_at < cursor_ts)
            | ((SavedReport.created_at == cursor_ts) & (SavedReport.id < cursor_id))
        )
    stmt = stmt.order_by(SavedReport.created_at.desc(), SavedReport.id.desc()).limit(limit + 1)
    rows = list(session.scalars(stmt))
    has_more = len(rows) > limit
    page_rows = rows[:limit]

    total = int(
        session.scalar(select(func.count(SavedReport.id)).where(SavedReport.owner_id == owner)) or 0
    )
    account_ids = {r.account_id for r in page_rows if r.account_id != 'all'}
    accounts = (
        {
            acc.id: acc
            for acc in session.scalars(
                select(Account).where(Account.owner_id == owner, Account.id.in_(account_ids))
            )
        }
        if account_ids
        else {}
    )

    items = [
        {
            'id': r.id,
            'account_id': r.account_id,
            'account_scope': _account_scope_label(r.account_id, accounts),
            'ledger_version': r.ledger_version,
            'created_at': r.created_at.astimezone(timezone.utc).isoformat(),
            'download_url': f'/api/reports/{r.id}/download',
        }
        for r in page_rows
    ]
    next_cursor = (
        _encode_report_cursor(page_rows[-1].created_at, page_rows[-1].id)
        if has_more and page_rows
        else None
    )

    return {
        'owner_fingerprint': owner_fingerprint(owner),
        'items': items,
        'total': total,
        'limit': limit,
        'has_more': has_more,
        'next_cursor': next_cursor,
        'legacy_excerpts': list_legacy_excerpts(root=root),
    }
