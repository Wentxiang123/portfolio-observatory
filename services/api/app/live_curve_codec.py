"""Pure FX-dictionary compaction & inflation codec for `portfolio_live` curve documents.

Deduplicates identical per-point `fx` payloads into a day-level `fx_dict` + `fx_ref`
while preserving 100% lossless round-trip semantics and backward compatibility with
legacy inline `point['fx']` documents.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any


def _fx_canon_id(fx_obj: dict[str, Any]) -> str:
    canon = json.dumps(fx_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'fx_' + hashlib.sha256(canon.encode('utf-8')).hexdigest()[:12]


def compact_points_fx_dict(
    points: list[dict[str, Any]],
    existing_fx_dict: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Deduplicate identical per-point `fx` payloads into `(compacted_points, fx_dict)`."""
    src_dict = existing_fx_dict if isinstance(existing_fx_dict, dict) else {}
    used_dict: dict[str, dict[str, Any]] = {}
    compacted: list[dict[str, Any]] = []
    for raw_pt in points:
        pt = dict(raw_pt)
        fx_val = pt.get('fx')
        if isinstance(fx_val, dict):
            fid = _fx_canon_id(fx_val)
            if fid not in used_dict:
                used_dict[fid] = copy.deepcopy(fx_val)
            pt['fx_ref'] = fid
            pt.pop('fx', None)
        elif pt.get('fx_ref') in src_dict:
            fid = str(pt['fx_ref'])
            if fid not in used_dict:
                used_dict[fid] = copy.deepcopy(src_dict[fid])
            pt.pop('fx', None)
        compacted.append(pt)
    return compacted, used_dict


def inflate_points_fx_dict(
    points: list[dict[str, Any]],
    fx_dict: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Restore full inline `point['fx']` semantics from `fx_dict` + `fx_ref`."""
    dmap = fx_dict if isinstance(fx_dict, dict) else {}
    inflated: list[dict[str, Any]] = []
    for raw_pt in points:
        pt = dict(raw_pt)
        if not isinstance(pt.get('fx'), dict):
            ref = pt.get('fx_ref')
            if isinstance(ref, str) and ref in dmap:
                pt['fx'] = copy.deepcopy(dmap[ref])
                pt.pop('fx_ref', None)
        else:
            pt.pop('fx_ref', None)
        inflated.append(pt)
    return inflated


def compact_live_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a persistence-ready copy of a `portfolio_live` doc with deduplicated `fx_dict`."""
    out = dict(doc)
    pts = list(doc.get('points') or [])
    compacted_pts, fx_dict = compact_points_fx_dict(pts, doc.get('fx_dict'))
    out['points'] = compacted_pts
    out['fx_dict'] = fx_dict
    return out


def inflate_live_doc(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return an in-memory / API-ready copy preserving original inline `point['fx']` semantics."""
    if not isinstance(doc, dict):
        return None
    out = dict(doc)
    if 'points' in doc:
        out['points'] = inflate_points_fx_dict(list(doc.get('points') or []), doc.get('fx_dict'))
    out.pop('fx_dict', None)
    return out
