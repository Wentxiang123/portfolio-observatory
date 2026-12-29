"""N2 SEC EDGAR official client, shared rate budget, filing parser & untrusted-body sanitizer.

Strict security & data-integrity boundaries:
- Requests ONLY fixed official SEC EDGAR endpoints (`https://data.sec.gov/submissions/CIK{cik10}.json`
  and `https://www.sec.gov/Archives/edgar/data/{int(cik10)}/{acc_nodash}/{primary_doc}`) via the
  isolated `'sec'` outbound HTTP domain (`follow_redirects=False`, `trust_env=False`, no cookies,
  streaming byte caps, SEC-compliant `User-Agent`).
- Enforces a cross-instance project-wide rate budget of at most 2 requests/second (`min_interval_sec=0.5`)
  coordinated via a lock file in `var/private` (with clean in-process/test override hooks).
- Never guesses CIK from ticker symbols; requires normalized 10-digit CIK confirmed by the user.
- Covers 10-K, 10-Q, 8-K, 20-F, 6-K, their `/A` amendments, and withdrawal/retraction forms (`RW`, `AW`,
  `RW WD`, `AW WD`).
- Index-first design: persists filing index, accession number, timestamp & verified official URL first;
  never infers earnings from unparsed filings.
- On-demand body fetch treats SEC documents strictly as untrusted input: strips all scripts, styles,
  images, frames, embeds, and HTML markup to pure plain text, detects incomplete/malformed bodies,
  and never prefetches automatically.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from .config import PRIVATE
from .outbound_http import (
    OutboundValidationError,
    fetch_domain_json,
    fetch_domain_text,
    get_sec_user_agent,
)
from .research_profiles import normalize_public_https_url

SEC_SOURCE = 'sec_edgar'
SEC_PARSER_VERSION = 'sec-edgar-v1'
SEC_MANUAL_SEARCH_URL = 'https://www.sec.gov/edgar/search/'

DEFAULT_SEC_LOOKBACK_DAYS = 90
DEFAULT_SEC_OVERLAP_DAYS = 7
MAX_SEC_LOOKBACK_DAYS = 365
SEC_SHARED_MIN_INTERVAL_SEC = 0.5  # <= 2 requests/sec across ALL instances
SEC_BODY_MAX_BYTES = 2 * 1024 * 1024
SEC_BODY_MAX_CHARS = 3000
SEC_BODY_MIN_MEANINGFUL_CHARS = 40

SUPPORTED_BASE_FORMS: frozenset[str] = frozenset({'10-K', '10-Q', '8-K', '20-F', '6-K'})
SUPPORTED_AMENDMENT_FORMS: frozenset[str] = frozenset({f'{f}/A' for f in SUPPORTED_BASE_FORMS})
SUPPORTED_WITHDRAWAL_FORMS: frozenset[str] = frozenset({'RW', 'AW', 'RW WD', 'AW WD'})
PERIODIC_BASE_FORMS: frozenset[str] = frozenset({'10-K', '10-Q', '20-F'})

VALID_SEC_ENTITY_KINDS: frozenset[str] = frozenset({'issuer', 'security', 'etf'})
SEC_ENTITY_KIND_LABELS: dict[str, str] = {
    'issuer': '发行人（上市公司）',
    'security': '特定证券 / 存托凭证',
    'etf': '交易所交易基金（ETF / 信托）',
}

_CIK_RAW_RE = re.compile(r'^(?:CIK[\s:\-]*)?0*(\d{1,10})$', re.IGNORECASE)
_ACCESSION_RE = re.compile(r'^(\d{10})-(\d{2})-(\d{6})$')
_SAFE_DOC_RE = re.compile(r'^[A-Za-z0-9._-]{1,160}$')
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

_ETF_NAME_HINTS = ('ETF', 'EXCHANGE TRADED', 'INDEX FUND', 'ISHARES', 'VANGUARD', 'SPDR', 'INVESCO', 'PROSHARES', 'TRUST')
_ETF_FORM_HINTS = frozenset({'N-CSR', 'N-CSRS', 'N-PORT-P', 'N-CEN', '485BPOS', '485APOS', '497'})

_SHARED_BUDGET_LOCK = threading.Lock()
_IN_PROCESS_LAST_TS: dict[str, float] = {}


def normalize_cik(raw: Any) -> str:
    """Normalize a SEC CIK into a canonical 10-digit zero-padded string (e.g. '0000320193')."""
    if raw is None:
        raise ValueError('CIK 不能为空。')
    text = str(raw).strip()
    m = _CIK_RAW_RE.fullmatch(text)
    if not m:
        raise ValueError('CIK 格式无效：请输入 1–10 位纯数字（可带 CIK 前缀，例如 0000320193 或 320193）。')
    digits = m.group(1)
    if int(digits) <= 0:
        raise ValueError('CIK 不能全为 0。')
    return digits.zfill(10)


def validate_accession_number(raw: Any) -> str:
    text = str(raw or '').strip()
    if not _ACCESSION_RE.fullmatch(text):
        raise ValueError(f'SEC 申报编号格式无效：{text[:40]}')
    return text


def validate_primary_document(raw: Any) -> str | None:
    text = str(raw or '').strip()
    if not text:
        return None
    if '/' in text or '\\' in text or '..' in text:
        return None
    if not _SAFE_DOC_RE.fullmatch(text):
        return None
    return text


def build_sec_submissions_url(cik: str) -> str:
    cik10 = normalize_cik(cik)
    return f'https://data.sec.gov/submissions/CIK{cik10}.json'


def build_sec_filing_index_url(cik: str, accession_number: str) -> str:
    cik10 = normalize_cik(cik)
    acc = validate_accession_number(accession_number)
    acc_nodash = acc.replace('-', '')
    url = f'https://www.sec.gov/Archives/edgar/data/{int(cik10)}/{acc_nodash}/{acc}-index.htm'
    safe = normalize_public_https_url(url, allow_query=False)
    if not safe:
        raise ValueError('无法构造合法的 SEC 官方索引链接。')
    return safe


def build_sec_filing_url(cik: str, accession_number: str, primary_document: str | None) -> str:
    cik10 = normalize_cik(cik)
    acc = validate_accession_number(accession_number)
    doc = validate_primary_document(primary_document)
    if not doc:
        return build_sec_filing_index_url(cik10, acc)
    acc_nodash = acc.replace('-', '')
    url = f'https://www.sec.gov/Archives/edgar/data/{int(cik10)}/{acc_nodash}/{doc}'
    safe = normalize_public_https_url(url, allow_query=False)
    if not safe:
        return build_sec_filing_index_url(cik10, acc)
    return safe


def _lock_file_handle(fh) -> None:
    if os.name == 'nt':
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)


def _unlock_file_handle(fh) -> None:
    if os.name == 'nt':
        import msvcrt

        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


def acquire_sec_rate_slot(
    *,
    min_interval_sec: float = SEC_SHARED_MIN_INTERVAL_SEC,
    budget_dir: Path | None = None,
    time_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> float:
    """Enforce project-wide shared SEC budget (<= 2 req/sec across all local instances).

    Returns the wait duration in seconds that was applied.
    """
    interval = max(0.0, float(min_interval_sec))
    if interval <= 0.0:
        return 0.0

    target_dir = Path(budget_dir) if budget_dir is not None else PRIVATE
    target_dir.mkdir(parents=True, exist_ok=True)
    lock_path = target_dir / 'sec_rate_budget.lock'
    state_path = target_dir / 'sec_rate_budget.ts'
    key = str(state_path.resolve())

    wait_s = 0.0
    with _SHARED_BUDGET_LOCK:
        try:
            with open(lock_path, 'a+b') as lfh:
                if lfh.tell() == 0:
                    lfh.write(b'0')
                    lfh.flush()
                _lock_file_handle(lfh)
                try:
                    now_ts = float(time_fn())
                    last_ts = _IN_PROCESS_LAST_TS.get(key, 0.0)
                    if state_path.exists():
                        try:
                            file_ts = float(state_path.read_text(encoding='ascii').strip() or '0')
                            if file_ts > last_ts:
                                last_ts = file_ts
                        except (OSError, ValueError):
                            pass
                    if now_ts < last_ts - 60.0:
                        # Handle wall-clock jump backwards gracefully
                        last_ts = 0.0
                    due_ts = last_ts + interval
                    if now_ts < due_ts:
                        wait_s = min(due_ts - now_ts, 5.0)
                        reserved_ts = now_ts + wait_s
                    else:
                        reserved_ts = now_ts
                    _IN_PROCESS_LAST_TS[key] = reserved_ts
                    try:
                        state_path.write_text(f'{reserved_ts:.6f}', encoding='ascii')
                    except OSError:
                        pass
                finally:
                    _unlock_file_handle(lfh)
        except OSError:
            # Fallback to in-process shared limiter if filesystem lock is unavailable
            now_ts = float(time_fn())
            last_ts = _IN_PROCESS_LAST_TS.get(key, 0.0)
            due_ts = last_ts + interval
            if now_ts < due_ts:
                wait_s = min(due_ts - now_ts, 5.0)
                _IN_PROCESS_LAST_TS[key] = now_ts + wait_s
            else:
                _IN_PROCESS_LAST_TS[key] = now_ts

    if wait_s > 0.0:
        sleep_fn(wait_s)
    return wait_s


def reset_sec_rate_budget(budget_dir: Path | None = None) -> None:
    """Clear shared SEC rate limiter state (for isolated tests)."""
    target_dir = Path(budget_dir) if budget_dir is not None else PRIVATE
    state_path = target_dir / 'sec_rate_budget.ts'
    key = str(state_path.resolve())
    with _SHARED_BUDGET_LOCK:
        _IN_PROCESS_LAST_TS.pop(key, None)
        try:
            state_path.unlink()
        except OSError:
            pass


def fetch_sec_submissions_raw(
    cik: str,
    *,
    client: Any = None,
    budget_dir: Path | None = None,
    min_interval_sec: float = SEC_SHARED_MIN_INTERVAL_SEC,
    max_retries: int | None = None,
    time_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch official SEC submissions JSON for `cik` through isolated `'sec'` domain."""
    cik10 = normalize_cik(cik)
    url = build_sec_submissions_url(cik10)
    acquire_sec_rate_slot(
        min_interval_sec=min_interval_sec,
        budget_dir=budget_dir,
        time_fn=time_fn,
        sleep_fn=sleep_fn,
    )
    data = fetch_domain_json(
        'sec',
        url,
        extra_headers={'User-Agent': get_sec_user_agent()},
        max_retries=max_retries,
        client=client,
    )
    if not isinstance(data, dict) or not data.get('name'):
        raise OutboundValidationError(
            domain='sec',
            kind='format_changed',
            safe_message='SEC 主体申报响应缺少必要字段（name），已暂停该来源并保留已有结果。',
            retryable=False,
        )
    returned_cik_raw = data.get('cik')
    if returned_cik_raw is not None and str(returned_cik_raw).strip():
        try:
            returned_cik = normalize_cik(returned_cik_raw)
        except ValueError:
            raise OutboundValidationError(
                domain='sec',
                kind='format_changed',
                safe_message='SEC 主体申报响应中的 CIK 格式异常，已暂停该来源。',
                retryable=False,
            ) from None
        if returned_cik != cik10:
            raise OutboundValidationError(
                domain='sec',
                kind='format_changed',
                safe_message='SEC 返回的主体 CIK 与请求主体不一致，已拒绝写入。',
                retryable=False,
            )
    return data


def parse_sec_entity_metadata(cik: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Extract official SEC entity identity summary for manual preview & confirmation."""
    cik10 = normalize_cik(cik)
    if not isinstance(raw, dict):
        raise ValueError('SEC 主体元数据格式无效。')
    name = str(raw.get('name') or '').strip()
    if not name:
        raise ValueError('SEC 主体元数据缺少名称。')

    tickers_raw = raw.get('tickers') if isinstance(raw.get('tickers'), list) else []
    exchanges_raw = raw.get('exchanges') if isinstance(raw.get('exchanges'), list) else []
    tickers = list(dict.fromkeys(str(t).strip().upper() for t in tickers_raw if str(t or '').strip()))[:16]
    exchanges = list(dict.fromkeys(str(e).strip() for e in exchanges_raw if str(e or '').strip()))[:16]

    entity_type = str(raw.get('entityType') or '').strip()
    sic = str(raw.get('sic') or '').strip()
    sic_desc = str(raw.get('sicDescription') or '').strip()
    category = str(raw.get('category') or '').strip()

    recent_forms: list[str] = []
    filings = raw.get('filings')
    recent = filings.get('recent') if isinstance(filings, dict) else None
    if isinstance(recent, dict) and isinstance(recent.get('form'), list):
        for fm in recent['form'][:40]:
            f_up = str(fm or '').strip().upper()
            if f_up and f_up not in recent_forms:
                recent_forms.append(f_up)
            if len(recent_forms) >= 8:
                break

    name_up = name.upper()
    is_etf_like = (
        any(h in name_up for h in _ETF_NAME_HINTS)
        or any(f in _ETF_FORM_HINTS for f in recent_forms)
        or 'INVESTMENT' in sic_desc.upper()
        or 'TRUST' in entity_type.upper()
    )
    inferred_kind = 'etf' if is_etf_like else 'issuer'

    return {
        'cik': cik10,
        'entity_name': name[:160],
        'entity_type': entity_type[:64],
        'inferred_entity_kind': inferred_kind,
        'tickers': tickers,
        'exchanges': exchanges,
        'sic': sic[:16],
        'sic_description': sic_desc[:120],
        'category': category[:120],
        'recent_forms': recent_forms,
        'manual_edgar_url': f'https://www.sec.gov/edgar/browse/?CIK={cik10}',
    }


def fetch_sec_entity_metadata(
    cik: str,
    *,
    client: Any = None,
    budget_dir: Path | None = None,
    min_interval_sec: float = SEC_SHARED_MIN_INTERVAL_SEC,
) -> dict[str, Any]:
    raw = fetch_sec_submissions_raw(
        cik,
        client=client,
        budget_dir=budget_dir,
        min_interval_sec=min_interval_sec,
    )
    return parse_sec_entity_metadata(cik, raw)


def _parse_sec_timestamp(
    acceptance_raw: Any,
    filing_date_raw: Any,
) -> tuple[date, datetime, str, str, datetime | None]:
    """Parse SEC filing timestamp with explicit precision & basis.

    - Explicit timezone on `acceptanceDateTime` -> `(filing_d, utc_dt, 'datetime', 'sec_acceptance_datetime', None)`.
    - Naive `acceptanceDateTime` -> NEW records strictly use `filing_date` midnight UTC with
      `('date', 'sec_filing_date_only')` (never forcing naive time as UTC), while returning
      `legacy_naive_utc` so `ingest_sec_filings_batch` can stay compatible with already-stored
      legacy rows without causing v1 digest conflicts or fake revisions.
    - Missing/invalid `acceptanceDateTime` -> `filing_date` midnight UTC with `('date', 'sec_filing_date_only', None)`.
    """
    fd_str = str(filing_date_raw or '').strip()
    if not _ISO_DATE_RE.fullmatch(fd_str):
        raise ValueError(f'无效的 SEC 申报日期：{fd_str[:30]}')
    filing_d = date.fromisoformat(fd_str)
    midnight_utc = datetime(filing_d.year, filing_d.month, filing_d.day, 0, 0, 0, tzinfo=timezone.utc)
    acc_str = str(acceptance_raw or '').strip()
    if acc_str:
        norm = acc_str[:-1] + '+00:00' if acc_str.endswith('Z') else acc_str
        try:
            dt = datetime.fromisoformat(norm)
            if dt.tzinfo is not None:
                return filing_d, dt.astimezone(timezone.utc), 'datetime', 'sec_acceptance_datetime', None
            return filing_d, midnight_utc, 'date', 'sec_filing_date_only', dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return filing_d, midnight_utc, 'date', 'sec_filing_date_only', None


def _classify_sec_form(
    form_raw: str,
    *,
    is_withdrawal_flag: bool = False,
    retracted_acc: str | None = None,
    primary_desc: str = '',
) -> tuple[str, str, str, str, str] | None:
    """Return `(form_norm, base_form, correction_status, relation_type, event_status)` or None if unsupported."""
    form = str(form_raw or '').strip().upper()
    if not form:
        return None
    if is_withdrawal_flag or retracted_acc or form in SUPPORTED_WITHDRAWAL_FORMS:
        base = form.split('/')[0].strip() if '/' in form else form
        return (form, base, 'retracted', 'retraction', 'retracted')
    if form in SUPPORTED_AMENDMENT_FORMS:
        base = form[:-2]
        if 'WITHDRAW' in primary_desc.upper() or 'RETRACT' in primary_desc.upper():
            return (form, base, 'retracted', 'retraction', 'retracted')
        return (form, base, 'amended', 'amendment', 'revised')
    if form in SUPPORTED_BASE_FORMS:
        return (form, form, 'original', 'primary', 'published')
    return None


@dataclass(frozen=True)
class SecFilingRecord:
    cik: str
    entity_name: str
    accession_number: str
    form: str
    base_form: str
    filing_date: date
    report_date: str | None
    published_at: datetime
    primary_document: str | None
    primary_doc_description: str
    canonical_url: str
    index_url: str
    correction_status: str
    relation_type: str
    event_status: str
    items: list[str]
    file_number: str
    film_number: str
    amends_accession: str | None
    retracted_accession: str | None
    target_form: str | None
    timestamp_precision: str = 'date'
    timestamp_basis: str = 'sec_filing_date_only'
    legacy_naive_published_at: datetime | None = None

    @property
    def title(self) -> str:
        if self.correction_status == 'retracted':
            return f'{self.entity_name} 撤回 {self.target_form or self.form} 申报'
        if self.correction_status == 'amended':
            return f'{self.entity_name} 提交 {self.form} 修订申报'
        return f'{self.entity_name} 提交 {self.form} 申报'

    @property
    def summary(self) -> str:
        parts = [f'申报编号 {self.accession_number}']
        if self.report_date:
            parts.append(f'报告期 {self.report_date}')
        if self.items:
            parts.append(f'条目 {", ".join(self.items[:6])}')
        if self.correction_status == 'retracted':
            action = f'提交 {self.form} 撤回声明'
        elif self.correction_status == 'amended':
            action = f'提交 {self.form} 修订件'
        else:
            action = f'提交 {self.form} 申报'
        return (
            f'主体 {self.entity_name}（CIK {self.cik}）于 {self.filing_date.isoformat()} {action}'
            f'（{"，".join(parts)}）。当前仅展示官方索引与核验链接，未解析正文，不推断业绩；'
            '请通过原文链接核验或按需提取纯文本摘要。'
        )

    def evidence_locator(self) -> dict[str, Any]:
        loc: dict[str, Any] = {
            'cik': self.cik,
            'form': self.form,
            'accession_number': self.accession_number,
            'filing_date': self.filing_date.isoformat(),
        }
        if self.report_date:
            loc['report_date'] = self.report_date
        if self.primary_document:
            loc['primary_document'] = self.primary_document
        if self.file_number:
            loc['file_number'] = self.file_number
        if self.items:
            loc['items'] = ','.join(self.items[:8])
        if self.amends_accession:
            loc['amends_accession'] = self.amends_accession
        if self.retracted_accession:
            loc['retracted_accession'] = self.retracted_accession
        return loc


def parse_sec_submissions_filings(
    cik: str,
    raw: dict[str, Any],
    *,
    window_from: date,
    window_to: date,
) -> tuple[dict[str, Any], list[SecFilingRecord]]:
    """Parse supported SEC EDGAR filings within `[window_from, window_to]` from submissions JSON.

    Raises `OutboundValidationError(domain='sec', kind='format_changed')` if required columnar
    structure is missing or broken so callers halt the source and preserve prior valid data.
    """
    cik10 = normalize_cik(cik)
    meta = parse_sec_entity_metadata(cik10, raw)
    filings = raw.get('filings')
    recent = filings.get('recent') if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        raise OutboundValidationError(
            domain='sec',
            kind='format_changed',
            safe_message='SEC 申报索引缺少 filings.recent 结构，已暂停该来源并保留已有结果。',
            retryable=False,
        )

    accessions = recent.get('accessionNumber')
    forms = recent.get('form')
    filing_dates = recent.get('filingDate')
    if not (isinstance(accessions, list) and isinstance(forms, list) and isinstance(filing_dates, list)):
        raise OutboundValidationError(
            domain='sec',
            kind='format_changed',
            safe_message='SEC filings.recent 缺少必要列（accessionNumber / form / filingDate），已暂停该来源。',
            retryable=False,
        )
    n = min(len(accessions), len(forms), len(filing_dates))
    if len(accessions) != len(forms) or len(accessions) != len(filing_dates):
        raise OutboundValidationError(
            domain='sec',
            kind='format_changed',
            safe_message='SEC filings.recent 列长度不一致，已暂停该来源并保留已有结果。',
            retryable=False,
        )

    acceptance_dts = recent.get('acceptanceDateTime') if isinstance(recent.get('acceptanceDateTime'), list) else []
    report_dates = recent.get('reportDate') if isinstance(recent.get('reportDate'), list) else []
    primary_docs = recent.get('primaryDocument') if isinstance(recent.get('primaryDocument'), list) else []
    primary_descs = recent.get('primaryDocDescription') if isinstance(recent.get('primaryDocDescription'), list) else []
    items_col = recent.get('items') if isinstance(recent.get('items'), list) else []
    file_nums = recent.get('fileNumber') if isinstance(recent.get('fileNumber'), list) else []
    film_nums = recent.get('filmNumber') if isinstance(recent.get('filmNumber'), list) else []
    amends_col = recent.get('amendsAccessionNumber') if isinstance(recent.get('amendsAccessionNumber'), list) else []
    retracted_col = recent.get('retractedAccessionNumber') if isinstance(recent.get('retractedAccessionNumber'), list) else []
    target_forms_col = recent.get('targetForm') if isinstance(recent.get('targetForm'), list) else []

    out: list[SecFilingRecord] = []
    seen_accessions: set[str] = set()

    for idx in range(n):
        raw_form = str(forms[idx] or '').strip().upper()
        raw_desc = str(primary_descs[idx] or '').strip() if idx < len(primary_descs) else ''
        raw_retracted = str(retracted_col[idx] or '').strip() if idx < len(retracted_col) else ''
        retracted_acc: str | None = None
        if raw_retracted:
            try:
                retracted_acc = validate_accession_number(raw_retracted)
            except ValueError:
                retracted_acc = None

        classified = _classify_sec_form(
            raw_form,
            retracted_acc=retracted_acc,
            primary_desc=raw_desc,
        )
        if classified is None:
            continue
        form_norm, base_form, corr_status, rel_type, ev_status = classified

        try:
            acc = validate_accession_number(accessions[idx])
            filing_d, pub_dt, ts_prec, ts_basis, legacy_naive_dt = _parse_sec_timestamp(
                acceptance_dts[idx] if idx < len(acceptance_dts) else None,
                filing_dates[idx],
            )
        except ValueError:
            continue

        if filing_d < window_from or filing_d > window_to:
            continue
        if acc in seen_accessions:
            continue
        seen_accessions.add(acc)

        rep_raw = str(report_dates[idx] or '').strip() if idx < len(report_dates) else ''
        rep_date = rep_raw if _ISO_DATE_RE.fullmatch(rep_raw) else None
        pdoc = validate_primary_document(primary_docs[idx] if idx < len(primary_docs) else None)
        canonical_url = build_sec_filing_url(cik10, acc, pdoc)
        index_url = build_sec_filing_index_url(cik10, acc)

        raw_items = items_col[idx] if idx < len(items_col) else []
        clean_items: list[str] = []
        if isinstance(raw_items, list):
            clean_items = [str(x).strip() for x in raw_items if str(x or '').strip()][:12]
        elif isinstance(raw_items, str) and raw_items.strip():
            clean_items = [x.strip() for x in raw_items.split(',') if x.strip()][:12]

        raw_amends = str(amends_col[idx] or '').strip() if idx < len(amends_col) else ''
        amends_acc: str | None = None
        if raw_amends:
            try:
                amends_acc = validate_accession_number(raw_amends)
            except ValueError:
                amends_acc = None

        t_form = str(target_forms_col[idx] or '').strip().upper() if idx < len(target_forms_col) else ''
        out.append(
            SecFilingRecord(
                cik=cik10,
                entity_name=meta['entity_name'],
                accession_number=acc,
                form=form_norm,
                base_form=base_form,
                filing_date=filing_d,
                report_date=rep_date,
                published_at=pub_dt,
                primary_document=pdoc,
                primary_doc_description=raw_desc[:120],
                canonical_url=canonical_url,
                index_url=index_url,
                correction_status=corr_status,
                relation_type=rel_type,
                event_status=ev_status,
                items=clean_items,
                file_number=str(file_nums[idx] or '').strip()[:40] if idx < len(file_nums) else '',
                film_number=str(film_nums[idx] or '').strip()[:40] if idx < len(film_nums) else '',
                amends_accession=amends_acc,
                retracted_accession=retracted_acc,
                target_form=t_form or None,
                timestamp_precision=ts_prec,
                timestamp_basis=ts_basis,
                legacy_naive_published_at=legacy_naive_dt,
            )
        )

    # Sort chronologically ASC so originals are ingested before later amendments/retractions!
    out.sort(key=lambda r: (r.published_at, r.accession_number))
    return meta, out


# ---------------------------------------------------------------------------
# Untrusted SEC Filing Body Sanitizer (Plain Text ONLY, Zero Script/Image/HTML)
# ---------------------------------------------------------------------------

_STRIP_CONTENT_TAGS = frozenset({
    'script',
    'style',
    'noscript',
    'iframe',
    'object',
    'embed',
    'svg',
    'math',
    'head',
    'template',
    'canvas',
    'audio',
    'video',
})

_BLOCK_BREAK_TAGS = frozenset({
    'p', 'div', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'br', 'hr', 'section', 'article', 'table',
})


class _SafeSecHtmlTextExtractor(HTMLParser):
    """Strict HTML-to-plain-text extractor that drops all executable/active/external content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._chunks: list[str] = []
        self.saw_html = False
        self.unclosed_skip = False
        self.dropped_active_tags = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.saw_html = True
        if t in _STRIP_CONTENT_TAGS:
            self._skip_stack.append(t)
            self.dropped_active_tags += 1
            return
        if t in {'img', 'link', 'meta', 'source', 'base'}:
            self.dropped_active_tags += 1
            return
        if not self._skip_stack and t in _BLOCK_BREAK_TAGS:
            self._chunks.append('\n')

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.saw_html = True
        if t in _STRIP_CONTENT_TAGS or t in {'img', 'link', 'meta', 'source', 'base'}:
            self.dropped_active_tags += 1
            return
        if not self._skip_stack and t in _BLOCK_BREAK_TAGS:
            self._chunks.append('\n')

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_stack and t in _STRIP_CONTENT_TAGS:
            # Pop up to matching tag
            for i in range(len(self._skip_stack) - 1, -1, -1):
                if self._skip_stack[i] == t:
                    del self._skip_stack[i:]
                    break
            return
        if not self._skip_stack and t in _BLOCK_BREAK_TAGS:
            self._chunks.append('\n')

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if data:
            self._chunks.append(data)

    def finalize(self) -> str:
        self.unclosed_skip = bool(self._skip_stack)
        raw_text = ''.join(self._chunks)
        lines: list[str] = []
        for ln in raw_text.splitlines():
            clean = ' '.join(ln.split())
            if clean:
                lines.append(clean)
        return '\n'.join(lines)


def sanitize_sec_filing_body(
    raw_content: str,
    *,
    max_chars: int = SEC_BODY_MAX_CHARS,
    fetched_at: datetime | None = None,
) -> dict[str, Any]:
    """Sanitize untrusted SEC filing HTML/text into safe plain text and detect malformed/incomplete bodies."""
    stamp = fetched_at or datetime.now(timezone.utc)
    if not isinstance(raw_content, str) or not raw_content.strip():
        return {
            'body_status': 'incomplete',
            'body_excerpt': '',
            'body_truncated': False,
            'body_char_count': 0,
            'body_issues': ['empty_body'],
            'body_sha256': '',
            'body_fetched_at': stamp.isoformat(),
        }

    issues: list[str] = []
    # Check for binary/garbled control bytes
    bad_ctrl = sum(1 for ch in raw_content[:8000] if ord(ch) < 32 and ch not in '\t\r\n')
    if '\x00' in raw_content or (len(raw_content) > 0 and bad_ctrl > max(8, len(raw_content[:8000]) * 0.05)):
        return {
            'body_status': 'malformed',
            'body_excerpt': '',
            'body_truncated': False,
            'body_char_count': 0,
            'body_issues': ['binary_or_corrupted_body'],
            'body_sha256': '',
            'body_fetched_at': stamp.isoformat(),
        }

    # Detect severely truncated HTML (starts with <html> but lacks closing tag and ends mid-tag)
    trimmed = raw_content.strip()
    looks_html = '<html' in trimmed[:1000].lower() or '<body' in trimmed[:2000].lower() or '<div' in trimmed[:1000].lower()
    if looks_html and trimmed.endswith('<'):
        issues.append('truncated_html_tag')

    parser = _SafeSecHtmlTextExtractor()
    try:
        parser.feed(raw_content)
        parser.close()
        plain = parser.finalize()
    except Exception:
        return {
            'body_status': 'malformed',
            'body_excerpt': '',
            'body_truncated': False,
            'body_char_count': 0,
            'body_issues': ['html_parse_error'],
            'body_sha256': '',
            'body_fetched_at': stamp.isoformat(),
        }

    if parser.unclosed_skip:
        issues.append('unclosed_active_block')

    # Strip any residual angle brackets or control characters for defense in depth
    plain = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', ' ', plain)
    plain = plain.replace('<', ' ').replace('>', ' ').strip()

    if len(plain) < SEC_BODY_MIN_MEANINGFUL_CHARS:
        issues.append('incomplete_or_too_short_body')
        status = 'malformed' if 'unclosed_active_block' in issues else 'incomplete'
        return {
            'body_status': status,
            'body_excerpt': plain,
            'body_truncated': False,
            'body_char_count': len(plain),
            'body_issues': issues,
            'body_sha256': hashlib.sha256(plain.encode('utf-8')).hexdigest() if plain else '',
            'body_fetched_at': stamp.isoformat(),
        }

    truncated = len(plain) > max_chars
    excerpt = plain[:max_chars].rstrip() + ('…' if truncated else '')
    if looks_html and '</html' not in trimmed[-500:].lower() and '</body' not in trimmed[-500:].lower() and len(plain) < 200:
        issues.append('possibly_truncated_document')

    status = 'malformed' if 'unclosed_active_block' in issues else ('incomplete' if 'possibly_truncated_document' in issues or 'truncated_html_tag' in issues else 'parsed')
    return {
        'body_status': status,
        'body_excerpt': excerpt,
        'body_truncated': truncated,
        'body_char_count': len(plain),
        'body_issues': issues,
        'body_sha256': hashlib.sha256(plain.encode('utf-8')).hexdigest(),
        'body_fetched_at': stamp.isoformat(),
    }


def fetch_sec_filing_body(
    cik: str,
    accession_number: str,
    primary_document: str,
    *,
    client: Any = None,
    budget_dir: Path | None = None,
    min_interval_sec: float = SEC_SHARED_MIN_INTERVAL_SEC,
    max_retries: int | None = 0,
    time_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """On-demand fetch & strict plain-text sanitization of one official SEC filing document."""
    doc = validate_primary_document(primary_document)
    if not doc:
        raise ValueError('该申报缺少有效的官方主文档文件名，无法按需提取正文。')
    url = build_sec_filing_url(cik, accession_number, doc)
    acquire_sec_rate_slot(
        min_interval_sec=min_interval_sec,
        budget_dir=budget_dir,
        time_fn=time_fn,
        sleep_fn=sleep_fn,
    )
    raw_text = fetch_domain_text(
        'sec',
        url,
        extra_headers={'User-Agent': get_sec_user_agent()},
        max_response_bytes=SEC_BODY_MAX_BYTES,
        max_retries=max_retries,
        client=client,
    )
    return sanitize_sec_filing_body(raw_text)
