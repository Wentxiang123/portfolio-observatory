"""Step 08.1 unified per-account symbol mapping resolver, alias normalizer, and mapping digest helper.

Invariants:
- Distinguishes raw voucher symbol (`raw_symbol`), internal canonical asset symbol (`canonical_symbol`),
  and market-data provider symbol (`provider_symbol`).
- Resolves per `(account_id, market, currency, raw_symbol)` FIRST using confirmed `db.Instrument` rows.
  When `account_id` is known, NEVER falls back to another account's `owner_unique` mapping!
  Two accounts holding the same raw symbol mapped to different `(market, provider_symbol)` NEVER collide
  and NEVER let the first record overwrite the second account.
- Conflicts (`ambiguous`) are judged by `(market, provider_symbol)` tuple (not symbol alone).
- Two accounts holding different aliases of the same canonical asset (e.g., IBKR `BRK B` -> `BRK-B` and
  moomoo `BRK-B` -> `BRK-B`) unify cleanly when `(market, provider_symbol, currency)` all match.
- NEVER globally replaces spaces with `-`: unmapped spaced symbols (e.g. `BRK B` without an Instrument)
  remain `mapping_status='missing'` (`provider_symbol=None`) for explicit user confirmation.
- Legacy historical bar keys are ONLY allowed when provably equivalent (punctuation/whitespace-only
  difference) AND unambiguous across active mappings for that `(owner, market, currency)`.
- All bar reads verify `currency` so cross-currency bars with the same symbol never pollute valuation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
import re
from typing import Any, Iterable, Literal

from sqlalchemy import select

from .. import db
from . import price_evidence as pe

MappingStatus = Literal['confirmed', 'default', 'ambiguous', 'missing']
_EQUIV_STRIP_RE = re.compile(r'[\s\-._/]+')


@dataclass(frozen=True)
class ResolvedSymbolMapping:
    account_id: str | None
    raw_symbol: str
    canonical_symbol: str
    market: str
    currency: str
    asset_type: str
    provider_symbol: str | None
    mapping_status: MappingStatus
    mapping_source: str
    legacy_bar_symbols: tuple[str, ...] = ()
    instrument_revision: str = ''

    @property
    def digest_tuple(self) -> tuple[Any, ...]:
        return (
            self.account_id or '',
            self.market,
            self.currency,
            self.raw_symbol,
            self.provider_symbol or '',
            self.asset_type,
            self.mapping_status,
            self.mapping_source,
            list(self.legacy_bar_symbols),
            self.instrument_revision,
        )


def _norm_sym(raw: Any) -> str:
    return str(raw or '').strip().upper()


def _has_whitespace(sym: str) -> bool:
    return any(ch.isspace() for ch in sym)


def _canonical_equiv_key(sym: str) -> str:
    """Alphanumeric equivalence key stripping spaces/hyphens/dots/underscores/slashes."""
    return _EQUIV_STRIP_RE.sub('', _norm_sym(sym))


def _inst_matches_currency_market(
    inst: db.Instrument,
    *,
    currency: str,
    market_hint: str | None,
) -> bool:
    inst_cur = str(inst.currency or '').strip().upper()
    if inst_cur and currency and inst_cur != currency:
        return False
    if market_hint:
        inst_mkt = str(inst.market or '').strip().upper()
        if inst_mkt:
            norm_inst = pe.normalize_market_code(inst_mkt, inst_cur or currency, inst.asset_type)
            norm_hint = pe.normalize_market_code(market_hint, currency, inst.asset_type)
            if norm_inst != norm_hint:
                return False
    return True


def _collect_targets(
    rows: list[db.Instrument],
    *,
    currency: str,
    fallback_asset_type: str,
) -> tuple[set[tuple[str, str]], str, str]:
    """Return `(distinct (market, provider_symbol) targets, chosen_asset_type, revision_sig)`."""
    targets: set[tuple[str, str]] = set()
    chosen_atype = fallback_asset_type
    rev_parts: list[str] = []
    for r in rows:
        ps = _norm_sym(r.provider_symbol)
        at = str(r.asset_type or fallback_asset_type or 'stock').strip().lower()
        mkt = pe.normalize_market_code(r.market, str(r.currency or currency).strip().upper(), at)
        mrev = int(getattr(r, 'mapping_revision', 0) or 0)
        rev_parts.append(f'{r.id}:{mkt}:{ps}:{at}:{int(r.enabled or 0)}:mr{mrev}')
        if not ps:
            continue
        targets.add((mkt, ps))
        chosen_atype = at
    rev_parts.sort()
    rev_sig = hashlib.sha256('|'.join(rev_parts).encode('utf-8')).hexdigest()[:12] if rev_parts else ''
    return targets, chosen_atype, rev_sig


class SymbolMappingIndex:
    """Owner-scoped read-only index of enabled `db.Instrument` rows."""

    def __init__(self, rows: list[db.Instrument]) -> None:
        self._by_acct_sym: dict[tuple[str, str], list[db.Instrument]] = {}
        self._by_sym: dict[str, list[db.Instrument]] = {}
        # Track all distinct (market, provider_symbol) targets per (currency, raw_symbol)
        # so we can guarantee legacy_bar_symbols is NEVER ambiguous across accounts!
        self._targets_by_cur_sym: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for r in rows:
            if not int(r.enabled or 0):
                continue
            sym = _norm_sym(r.symbol)
            if not sym:
                continue
            aid = str(r.account_id or '').strip()
            if aid:
                self._by_acct_sym.setdefault((aid, sym), []).append(r)
            self._by_sym.setdefault(sym, []).append(r)
            ps = _norm_sym(r.provider_symbol)
            if ps:
                cur_r = str(r.currency or '').strip().upper()
                at_r = str(r.asset_type or 'stock').strip().lower()
                mkt_r = pe.normalize_market_code(r.market, cur_r, at_r)
                self._targets_by_cur_sym.setdefault((cur_r, sym), set()).add((mkt_r, ps))

    def _safe_legacy_keys(self, raw_sym: str, eff_mkt: str, eff_ps: str, cur: str) -> tuple[str, ...]:
        """Allow `raw_sym` as a legacy bar key ONLY when provably equivalent AND unambiguous."""
        if not raw_sym or not eff_ps or raw_sym == eff_ps:
            return ()
        # Must be provably equivalent (punctuation/whitespace-only difference, e.g. `BRK B` <-> `BRK-B`)
        if _canonical_equiv_key(raw_sym) != _canonical_equiv_key(eff_ps):
            return ()
        # Must be unambiguous: no other active Instrument maps `raw_sym` to a different (market, provider_symbol)
        all_targets = self._targets_by_cur_sym.get((cur, raw_sym), set())
        other_targets = {t for t in all_targets if t != (eff_mkt, eff_ps)}
        if other_targets:
            return ()
        return (raw_sym,)

    def resolve(
        self,
        *,
        account_id: str | None,
        raw_symbol: str,
        currency: str,
        market_hint: str | None = None,
        asset_type_hint: str = 'stock',
        explicit_market_symbol: str | None = None,
    ) -> ResolvedSymbolMapping:
        sym = _norm_sym(raw_symbol)
        cur = str(currency or '').strip().upper()
        aid = str(account_id or '').strip() or None
        base_at = str(asset_type_hint or 'stock').strip().lower()
        base_mkt = pe.normalize_market_code(market_hint, cur, base_at)

        # 1. Exact account-level confirmed Instrument
        if aid:
            acct_rows = [
                r
                for r in self._by_acct_sym.get((aid, sym), [])
                if _inst_matches_currency_market(r, currency=cur, market_hint=market_hint)
            ]
            if acct_rows:
                targets, eff_at, rev_sig = _collect_targets(
                    acct_rows, currency=cur, fallback_asset_type=base_at
                )
                if len(targets) == 1:
                    eff_mkt, eff_ps = next(iter(targets))
                    if eff_mkt == 'CRYPTO' and '-' not in eff_ps:
                        eff_ps = f'{eff_ps}-{cur}'
                    legacy = self._safe_legacy_keys(sym, eff_mkt, eff_ps, cur)
                    return ResolvedSymbolMapping(
                        account_id=aid,
                        raw_symbol=sym,
                        canonical_symbol=eff_ps,
                        market=eff_mkt,
                        currency=cur,
                        asset_type=eff_at,
                        provider_symbol=eff_ps,
                        mapping_status='confirmed',
                        mapping_source='instrument_account',
                        legacy_bar_symbols=legacy,
                        instrument_revision=rev_sig,
                    )
                if len(targets) > 1:
                    return ResolvedSymbolMapping(
                        account_id=aid,
                        raw_symbol=sym,
                        canonical_symbol=sym,
                        market=base_mkt,
                        currency=cur,
                        asset_type=base_at,
                        provider_symbol=None,
                        mapping_status='ambiguous',
                        mapping_source='ambiguous',
                        instrument_revision=rev_sig,
                    )

        # 2. Explicit market_symbol on manual snapshot / position action (takes precedence over owner_unique!)
        exp_ms = _norm_sym(explicit_market_symbol)
        if exp_ms and exp_ms != sym and not _has_whitespace(exp_ms):
            eff_ps = f'{exp_ms}-{cur}' if (base_mkt == 'CRYPTO' and '-' not in exp_ms) else exp_ms
            legacy = self._safe_legacy_keys(sym, base_mkt, eff_ps, cur)
            return ResolvedSymbolMapping(
                account_id=aid,
                raw_symbol=sym,
                canonical_symbol=eff_ps,
                market=base_mkt,
                currency=cur,
                asset_type=base_at,
                provider_symbol=eff_ps,
                mapping_status='confirmed',
                mapping_source='manual_snapshot',
                legacy_bar_symbols=legacy,
            )

        # 3. Owner-wide Instrument fallback ONLY when `account_id` is None (known account NEVER borrows
        #    another account's Instrument mapping!). Conflict judged by `(market, provider_symbol)` tuple.
        if aid is None:
            owner_rows = [
                r
                for r in self._by_sym.get(sym, [])
                if _inst_matches_currency_market(r, currency=cur, market_hint=market_hint)
            ]
            if owner_rows:
                targets, eff_at, rev_sig = _collect_targets(
                    owner_rows, currency=cur, fallback_asset_type=base_at
                )
                if len(targets) == 1:
                    eff_mkt, eff_ps = next(iter(targets))
                    if eff_mkt == 'CRYPTO' and '-' not in eff_ps:
                        eff_ps = f'{eff_ps}-{cur}'
                    legacy = self._safe_legacy_keys(sym, eff_mkt, eff_ps, cur)
                    return ResolvedSymbolMapping(
                        account_id=None,
                        raw_symbol=sym,
                        canonical_symbol=eff_ps,
                        market=eff_mkt,
                        currency=cur,
                        asset_type=eff_at,
                        provider_symbol=eff_ps,
                        mapping_status='confirmed',
                        mapping_source='instrument_owner_unique',
                        legacy_bar_symbols=legacy,
                        instrument_revision=rev_sig,
                    )
                if len(targets) > 1:
                    return ResolvedSymbolMapping(
                        account_id=None,
                        raw_symbol=sym,
                        canonical_symbol=sym,
                        market=base_mkt,
                        currency=cur,
                        asset_type=base_at,
                        provider_symbol=None,
                        mapping_status='ambiguous',
                        mapping_source='ambiguous',
                        instrument_revision=rev_sig,
                    )

        # 4. Default fallback: NEVER globally replace whitespace (e.g. `BRK B` without Instrument -> missing!)
        if _has_whitespace(sym):
            return ResolvedSymbolMapping(
                account_id=aid,
                raw_symbol=sym,
                canonical_symbol=sym,
                market=base_mkt,
                currency=cur,
                asset_type=base_at,
                provider_symbol=None,
                mapping_status='missing',
                mapping_source='missing',
            )

        eff_ps = f'{sym}-{cur}' if (base_mkt == 'CRYPTO' and '-' not in sym) else sym
        return ResolvedSymbolMapping(
            account_id=aid,
            raw_symbol=sym,
            canonical_symbol=sym,
            market=base_mkt,
            currency=cur,
            asset_type=base_at,
            provider_symbol=eff_ps,
            mapping_status='default',
            mapping_source='default_symbol',
            legacy_bar_symbols=(),
        )


def load_owner_symbol_mapping_index(session, owner: str) -> SymbolMappingIndex:
    rows = list(
        session.scalars(
            select(db.Instrument).where(
                db.Instrument.owner_id == owner,
                db.Instrument.enabled == 1,
            )
        )
    )
    return SymbolMappingIndex(rows)


def compute_scope_mapping_digest(mappings: Iterable[ResolvedSymbolMapping]) -> str:
    """Deterministic SHA-256 digest over every symbol mapping actually used in the scope."""
    unique_rows = sorted({json.dumps(m.digest_tuple, separators=(',', ':'), ensure_ascii=False) for m in mappings})
    payload = '\n'.join(unique_rows)
    digest = hashlib.sha256(f'sm2|{payload}'.encode('utf-8')).hexdigest()[:24]
    return f'sm2:{digest}'


def load_bars_for_mapping(
    session,
    *,
    market: str,
    provider_symbol: str | None,
    legacy_bar_symbols: Iterable[str],
    date_from: date,
    date_to: date,
    currency: str | None = None,
    extra_by_mkt_sym: dict[tuple[str, str], list[pe.PriceBarRecord]] | None = None,
) -> dict[date, db.HistoricalPriceBar]:
    """Load persisted bars for `provider_symbol` with provably-equivalent legacy fallback & currency check."""
    if not provider_symbol:
        return {}
    mkt = pe.normalize_market_code(market)
    cur_u = str(currency or '').strip().upper()

    def _cur_ok(bar_obj: Any) -> bool:
        if not cur_u:
            return True
        b_cur = str(getattr(bar_obj, 'currency', '') or '').strip().upper()
        return b_cur == cur_u

    raw_loaded = pe.load_best_price_bars_by_bj_day(session, mkt, provider_symbol, date_from, date_to)
    loaded: dict[date, db.HistoricalPriceBar] = {
        d_k: b for d_k, b in raw_loaded.items() if _cur_ok(b)
    }

    # Fill ONLY missing dates from provably-equivalent legacy keys (no double counting, currency-checked)
    for leg_sym in legacy_bar_symbols:
        ls = _norm_sym(leg_sym)
        if not ls or ls == provider_symbol:
            continue
        leg_bars = pe.load_best_price_bars_by_bj_day(session, mkt, ls, date_from, date_to)
        for d_key, bar in leg_bars.items():
            if d_key not in loaded and _cur_ok(bar):
                loaded[d_key] = bar

    if extra_by_mkt_sym:
        for eb in extra_by_mkt_sym.get((mkt, provider_symbol), ()):
            if not _cur_ok(eb):
                continue
            synth = db.HistoricalPriceBar(
                market=eb.market,
                symbol=eb.symbol,
                trading_date=eb.trading_date,
                business_date_bj=eb.business_date_bj,
                price_basis=eb.price_basis,
                source=eb.source,
                version=eb.version,
                close_price=eb.close_price,
                currency=eb.currency,
                split_numerator=eb.split_numerator,
                split_denominator=eb.split_denominator,
                cash_dividend=eb.cash_dividend,
                is_official=eb.is_official,
                is_estimated=eb.is_estimated,
                available_at=eb.available_at,
                fetched_at=db.now(),
                payload=dict(eb.payload or {}),
            )
            prev = loaded.get(eb.business_date_bj)
            if prev is None or pe._bar_priority(synth) >= pe._bar_priority(prev):
                loaded[eb.business_date_bj] = synth

    return loaded
