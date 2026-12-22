"""Pairing rule for ground-and-book (spec 2026-11-02-fi-ground-book-return D1).

Pure: no boto3, no top-level import of fi_action_queue (it will import this module).
"""
from __future__ import annotations

_FH_AGENT = "agent-fi-fleet-health"


def _queue():
    """fi_action_queue, imported at call time: it imports this module at its top, and its
    decision id, fleet and expiry helpers are the ones `view=page` uses (one rule)."""
    import fi_action_queue  # noqa: PLC0415

    return fi_action_queue


# ── public API ─────────────────────────────────────────────────────────────────


def pair_booking(
    grounding: dict,
    candidates: list,
    actions: dict,
    now_iso: str,
) -> tuple:
    """Return (booking, reason) pairing a grounding Finding with a booking Finding.

    reason=None  → booking is the Finding to approve via bookService.
    reason str   → why no booking will be made (spec D1 codes):
                   not_fleet_health, no_booking_item, already_decided,
                   no_dealer, disclosure_differs.
    """
    # ── Step 1: grounding must be from the fleet-health agent ──────────────────
    if grounding.get("agent_id") != _FH_AGENT:
        return (None, "not_fleet_health")

    q = _queue()
    g_vin = grounding.get("vin")
    g_fleet = q._finding_fleet(grounding)
    if not (isinstance(g_vin, str) and g_vin and g_fleet):
        return (None, "no_booking_item")

    # Fault codes the booking's needs must cover.
    g_rec = grounding.get("recommended_action")
    g_params = g_rec.get("parameters") if isinstance(g_rec, dict) else None
    raw_codes = g_params.get("fault_codes", []) if isinstance(g_params, dict) else []
    fault_codes = raw_codes if isinstance(raw_codes, list) else []
    fault_needs = {f"fault:{c}" for c in fault_codes if isinstance(c, str) and c}
    if not fault_needs:
        return (None, "no_booking_item")

    # ── Step 2: structurally valid candidates ──────────────────────────────────
    valid: list[dict] = []
    for cand in candidates:
        try:
            if not isinstance(cand, dict):
                continue
            if cand.get("agent_id") != _FH_AGENT:
                continue
            if cand.get("vin") != g_vin:
                continue
            if q._finding_fleet(cand) != g_fleet:
                continue
            c_rec = cand.get("recommended_action")
            if not isinstance(c_rec, dict):
                continue
            if c_rec.get("action_kind") != "book_fleet_service":
                continue
            if not isinstance(cand.get("computed_at"), str):
                continue
            if not (isinstance(cand.get("finding_id"), str) and cand["finding_id"]):
                continue
            if q._expired(cand, now_iso):
                continue
            c_params = c_rec.get("parameters")
            if not isinstance(c_params, dict):
                continue
            needs = c_params.get("needs")
            if not isinstance(needs, list):
                continue
            need_ids: set[str] = set()
            for n in needs:
                if isinstance(n, dict) and isinstance(n.get("need_id"), str):
                    need_ids.add(n["need_id"])
            if not fault_needs.issubset(need_ids):
                continue
            valid.append(cand)
        except Exception:  # noqa: BLE001
            continue

    if not valid:
        return (None, "no_booking_item")

    def _key(c: dict) -> tuple:
        return (c.get("computed_at", ""), c.get("finding_id", ""))

    # ── Step 3: separate decided from eligible (decided/expired excluded before pick) ──
    eligible = [c for c in valid if q.decision_id(c["finding_id"]) not in actions]
    decided = [c for c in valid if q.decision_id(c["finding_id"]) in actions]

    if not eligible:
        return (max(decided, key=_key), "already_decided")

    best = max(eligible, key=_key)

    # ── Step 4: best-match checks ──────────────────────────────────────────────
    b_params = best["recommended_action"]["parameters"]  # validated in loop
    dealer = b_params.get("dealer_id") if isinstance(b_params, dict) else None
    if not (isinstance(dealer, str) and dealer.strip()):
        return (best, "no_dealer")

    if grounding.get("disclosure_txt") != best.get("disclosure_txt"):
        return (best, "disclosure_differs")

    return (best, None)
