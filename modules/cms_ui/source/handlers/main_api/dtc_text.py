"""Plain fault text for DTC rows and maintenance alerts.

The UDS fault path (Flink ``MaintenanceProcessor.handleUdsDtcEvent``) stores decoder text as
the description of every code it records: "DTC C0035 reported via UDS 0x19 on signal_901",
in the dtc-history ``description`` and the maintenance alert ``message``. A fleet operator
can't use that. The event catalog (``cms-{stage}-event-catalog``) holds the code's plain
description ("Left-front wheel speed sensor circuit issue — ABS degraded"), so the read
routes show that instead. Rows written with any other text keep it.

Issue: issues/2026-11-11-dl1-n1-diagnostics-session-detail/ (C2).
"""

import re
import time

# Exactly the text MaintenanceProcessor writes: "DTC " + code + " reported via UDS 0x19 on "
# + signalName (or "unknown"). Anchored both ends, so a description that merely mentions UDS
# is never replaced.
_UDS_REPORT_TEXT_RE = re.compile(r'^DTC (?P<code>[A-Z0-9_]{1,16}) reported via UDS 0x19 on \S*$')

# The reading the Flink catalog evaluator appended to alert text before 2026-12-08.
_ENDS_WITH_READING_RE = re.compile(r'\(actual: -?[0-9][0-9.]*\)\s*$')

CACHE_SECONDS = 300
# One cache per Lambda container, shared by every caller. That is safe only because the event
# catalog is tenant-agnostic (dtc_code -> one description for every fleet); a per-tenant field
# in the catalog would need a keyed cache (security review c1 suggestion).
_cache = {'at': None, 'by_code': None}


def is_uds_report_text(text, code=None):
    """True when ``text`` is the UDS path's decoder text (for ``code``, when given)."""
    if not isinstance(text, str):
        return False
    m = _UDS_REPORT_TEXT_RE.match(text)
    if m is None:
        return False
    return code is None or m.group('code') == code


def load_catalog_descriptions(table):
    """dtc_code -> description from the event catalog table (every page)."""
    by_code = {}
    kwargs = {'ProjectionExpression': 'dtc_code, description'}
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get('Items', []):
            code = item.get('dtc_code')
            desc = item.get('description')
            if isinstance(code, str) and code and isinstance(desc, str) and desc.strip():
                by_code.setdefault(code, desc.strip())
        last = resp.get('LastEvaluatedKey')
        if not last:
            return by_code
        kwargs['ExclusiveStartKey'] = last


def catalog_descriptions(table_factory, clock=time.monotonic):
    """Cached catalog descriptions for this Lambda container (``CACHE_SECONDS``).

    ``table_factory`` returns the boto3 Table; called only on a cache miss. A failed read
    returns {} and caches nothing, so callers leave the stored text as it is and the next
    request tries again.
    """
    now = clock()
    if _cache['by_code'] is not None and _cache['at'] is not None and now - _cache['at'] < CACHE_SECONDS:
        return _cache['by_code']
    try:
        by_code = load_catalog_descriptions(table_factory())
    except Exception as e:  # noqa: BLE001 — display text only; never fail the read route
        print(f"DTC_TEXT_CATALOG_UNAVAILABLE type={type(e).__name__}")
        return {}
    _cache['at'] = now
    _cache['by_code'] = by_code
    return by_code


def plain_fault_text(items, code_key, text_key, table_factory, clock=time.monotonic):
    """Replace the UDS decoder text in ``items[*][text_key]`` with the catalog description.

    Only items whose text is the decoder text for their own ``code_key`` code, and whose
    code the catalog describes, change. The catalog is read only when some item needs it.
    Mutates and returns ``items``.
    """
    needs = [it for it in items
             if isinstance(it, dict) and is_uds_report_text(it.get(text_key), it.get(code_key))]
    if not needs:
        return items
    by_code = catalog_descriptions(table_factory, clock=clock)
    for it in needs:
        desc = by_code.get(it.get(code_key))
        if desc:
            it[text_key] = desc
    return items


def fleet_reading_text(items, text_key):
    """Append the reading (``triggerDetail``) to ``items[*][text_key]``, for fleet routes only.

    Since 2026-12-08 the Flink catalog evaluator stores the catalog's words as the text owner and
    driver surfaces read (they read the tables directly, through AVX), and the reading that crossed
    the rule apart, in ``triggerDetail`` ("tire_pressure_fl < 15.0 (actual: 8.0)"). Fleet routes show
    both, in the form the text had before: "<words> — <reading>". Rows without a non-blank string
    ``triggerDetail``, and texts that already end with it (rows written before the change), are left
    as they are. Mutates and returns ``items``.

    Issue: issues/2026-12-08-alert-text-engineering-suffix/.
    """
    for it in items:
        if not isinstance(it, dict):
            continue
        detail = it.get('triggerDetail')
        if not isinstance(detail, str) or not detail.strip():
            continue
        detail = detail.strip()
        text = it.get(text_key)
        text = text.strip() if isinstance(text, str) else ''
        # A text that already ends with a reading (a row written before the change, or by an
        # older Flink JAR after it, whose reading may differ from triggerDetail) keeps its own.
        if text.endswith(detail) or _ENDS_WITH_READING_RE.search(text):
            continue
        it[text_key] = f'{text} — {detail}' if text else detail
    return items


def _reset_cache_for_tests():
    _cache['at'] = None
    _cache['by_code'] = None
