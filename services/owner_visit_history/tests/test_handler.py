"""
Tests for services/owner_visit_history/handler.py.
Uses an in-memory fake of the five tables with keyword-only methods.
"""
from __future__ import annotations

import json
import os
import pytest
from botocore.exceptions import ClientError

import services.owner_visit_history.handler as handler_mod


# ── ClientError factory ───────────────────────────────────────────────────────


def _conditional_check_failed(op: str = "PutItem") -> ClientError:
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "condition failed"}},
        op,
    )


def _other_error(op: str = "GetItem") -> ClientError:
    return ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "throttled"}},
        op,
    )


# ── In-memory fake DynamoDB table ─────────────────────────────────────────────


class FakeTable:
    """
    Minimal in-memory DynamoDB Table replacement.
    All public methods are keyword-only (matching boto3's resource API).
    Supports get_item, put_item (with attribute_not_exists condition enforcement),
    query (vin-index with pagination), and update_item.
    """

    def __init__(self, *, pk: str, sk: str | None = None):
        self._pk = pk
        self._sk = sk
        self._items: dict[tuple, dict] = {}
        # When set, the next put_item raises this exception instead of storing.
        self.inject_put_error: ClientError | None = None
        # When set, the next get_item raises this exception.
        self.inject_get_error: ClientError | None = None
        # When set, the next update_item raises this exception.
        self.inject_update_error: ClientError | None = None
        # When set, the next query raises this exception.
        self.inject_query_error: ClientError | None = None
        # Pagination page size (0 = all at once).
        self._page_size: int = 0
        # GSI items for vin-index: list of {vin, vehicleId}
        self._vin_index: list[dict] = []
        # Records the ConsistentRead value from the most recent get_item call.
        self._last_get_consistent_read: bool | None = None

    def _item_key(self, item: dict) -> tuple:
        k = (item.get(self._pk),)
        if self._sk:
            k = k + (item.get(self._sk),)
        return k

    def _key_tuple(self, key: dict) -> tuple:
        k = (key.get(self._pk),)
        if self._sk:
            k = k + (key.get(self._sk),)
        return k

    def seed(self, item: dict) -> None:
        """Pre-load an item (bypass conditions); also registers it in vin-index if it has 'vin'."""
        self._items[self._item_key(item)] = dict(item)

    def seed_vin_index(self, items: list[dict]) -> None:
        """Seed the vin-index projection (vin + vehicleId only)."""
        self._vin_index = [dict(i) for i in items]

    def get_item(self, *, Key: dict, ConsistentRead: bool = False) -> dict:  # noqa: N803
        self._last_get_consistent_read = ConsistentRead
        if self.inject_get_error:
            err = self.inject_get_error
            self.inject_get_error = None
            raise err
        kt = self._key_tuple(Key)
        item = self._items.get(kt)
        if item is None:
            return {}
        return {"Item": dict(item)}

    def put_item(self, *, Item: dict, ConditionExpression: str = "") -> dict:  # noqa: N803
        if self.inject_put_error:
            err = self.inject_put_error
            self.inject_put_error = None
            raise err
        kt = self._item_key(Item)
        if "attribute_not_exists(" in ConditionExpression:
            # Extract the attribute name from the condition, e.g. "attribute_not_exists(ro_id)"
            attr = ConditionExpression.split("attribute_not_exists(", 1)[1].rstrip(")")
            if kt in self._items and self._items[kt].get(attr) is not None:
                raise _conditional_check_failed()
        self._items[kt] = dict(Item)
        return {}

    def update_item(  # noqa: N803
        self,
        *,
        Key: dict,
        UpdateExpression: str,
        ExpressionAttributeNames: dict,
        ExpressionAttributeValues: dict,
        ConditionExpression: str = "",
    ) -> dict:
        if self.inject_update_error:
            err = self.inject_update_error
            self.inject_update_error = None
            raise err
        kt = self._key_tuple(Key)
        # Enforce attribute_exists condition if present
        if "attribute_exists(" in ConditionExpression:
            attr = ConditionExpression.split("attribute_exists(", 1)[1].rstrip(")")
            item = self._items.get(kt)
            if item is None or item.get(attr) is None:
                raise _conditional_check_failed("UpdateItem")
        item = self._items.get(kt)
        if item is None:
            self._items[kt] = dict(Key)
            item = self._items[kt]
        # Apply SET assignments from the UpdateExpression
        # Pattern: SET #alias = :val, attr = :val2
        set_part = UpdateExpression.strip()
        if set_part.upper().startswith("SET "):
            set_part = set_part[4:]
        for assignment in set_part.split(","):
            assignment = assignment.strip()
            if "=" not in assignment:
                continue
            lhs, rhs = assignment.split("=", 1)
            lhs = lhs.strip()
            rhs = rhs.strip()
            # Resolve attribute name alias
            attr_name = ExpressionAttributeNames.get(lhs, lhs)
            value = ExpressionAttributeValues.get(rhs, rhs)
            item[attr_name] = value
        return {}

    def query(  # noqa: N803
        self,
        *,
        IndexName: str,
        KeyConditionExpression: str,
        ExpressionAttributeValues: dict,
        ProjectionExpression: str = "",
        ExclusiveStartKey: dict | None = None,
    ) -> dict:
        if self.inject_query_error:
            err = self.inject_query_error
            self.inject_query_error = None
            raise err
        if IndexName == "vin-index":
            vin_val = ExpressionAttributeValues.get(":vin", "")
            all_items = self._vin_index  # all items in the index (not pre-filtered)

            if self._page_size > 0:
                # Page BEFORE filtering, like DynamoDB scanning the full index.
                start = 0
                if ExclusiveStartKey:
                    last_vid = ExclusiveStartKey.get("vehicleId")
                    for idx, item in enumerate(all_items):
                        if item.get("vehicleId") == last_vid:
                            start = idx + 1
                            break
                page = all_items[start:start + self._page_size]
                # Filter this page to items matching the key condition.
                filtered = [i for i in page if i.get("vin") == vin_val]
                # Set LEK when there are more items in the full index after this page.
                if page and start + self._page_size < len(all_items):
                    lek: dict | None = {"vehicleId": page[-1]["vehicleId"],
                                        "vin": page[-1].get("vin", "")}
                else:
                    lek = None
                return {"Items": [dict(i) for i in filtered], "LastEvaluatedKey": lek}

            # No pagination — return all matching items in one response.
            matching = [i for i in all_items if i.get("vin") == vin_val]
            return {"Items": [dict(i) for i in matching]}
        raise NotImplementedError(f"IndexName {IndexName!r} not supported by fake")


# ── Fake _Tables container ────────────────────────────────────────────────────


class FakeTables:
    """Container of five FakeTable instances, injectable via handler_mod._tables."""

    def __init__(self):
        self.repair_orders = FakeTable(pk="ro_id")
        self.rooftops = FakeTable(pk="dealer_id")
        self.vehicles = FakeTable(pk="vehicleId")
        self.service_history = FakeTable(pk="vehicleId", sk="serviceDate")
        self.ledger = FakeTable(pk="ro_id")


# ── Fixtures ──────────────────────────────────────────────────────────────────


_VALID_RO_ID = "RO-TEST-001"
_VALID_VIN = "1HGCM82633A004352"
_VEHICLE_ID = "VEH-OWNER-001"
_CHANGED_AT = "2026-11-14T10:00:00.000000Z"
_DEALER_ID = "DLR-00001"
_DEALER_NAME = "Portland Meridian"


def _make_ro(**overrides) -> dict:
    base = {
        "ro_id": _VALID_RO_ID,
        "customer_type": "retail",
        "initiated_by": "owner",
        "ro_partition": "RO",
        "status": "Delivered",
        "vehicle_vin": _VALID_VIN,
        "dealer_id": _DEALER_ID,
        "lines": [
            {"line_no": 1, "labor_op": "BRAKE-PAD-REPLACE", "pay_type": "customer_pay"}
        ],
    }
    base.update(overrides)
    return base


def _make_event(
    *,
    ro_id: str = _VALID_RO_ID,
    to_status: str = "Delivered",
    from_status: str = "InProgress",
    changed_at: str = _CHANGED_AT,
    source: str = "dms.service-lane",
    detail_type: str = "dms.ro.status_changed",
) -> dict:
    return {
        "source": source,
        "detail-type": detail_type,
        "detail": {
            "ro_id": ro_id,
            "to_status": to_status,
            "from_status": from_status,
            "changed_at": changed_at,
        },
    }


@pytest.fixture(autouse=True)
def reset_tables(monkeypatch):
    """Install a fresh FakeTables and set required env vars before each test."""
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("DMS_REPAIR_ORDERS_TABLE", "dms-test-repair-orders")
    monkeypatch.setenv("DMS_ROOFTOPS_TABLE", "dms-test-rooftops")
    monkeypatch.setenv("VEHICLES_TABLE", "cms-test-vehicles")
    monkeypatch.setenv("SERVICE_HISTORY_TABLE", "cms-test-service-history")
    monkeypatch.setenv("LEDGER_TABLE", "cms-test-ledger")

    fakes = FakeTables()
    monkeypatch.setattr(handler_mod, "_tables", fakes)
    return fakes


def _get_fakes() -> FakeTables:
    return handler_mod._tables  # type: ignore[return-value]


def _seed_happy_path(fakes: FakeTables | None = None) -> FakeTables:
    """Seed all five tables for the standard happy-path scenario."""
    if fakes is None:
        fakes = _get_fakes()
    fakes.repair_orders.seed(_make_ro())
    fakes.rooftops.seed({"dealer_id": _DEALER_ID, "name": _DEALER_NAME})
    fakes.vehicles.seed_vin_index([{"vin": _VALID_VIN, "vehicleId": _VEHICLE_ID}])
    fakes.vehicles.seed({"vehicleId": _VEHICLE_ID, "attributes": {"fleetType": "oem-owner"}})
    return fakes


# ── Happy path ────────────────────────────────────────────────────────────────


def test_happy_path_writes_history_row_and_ledger_written():
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(), None)

    # One service-history row written
    assert len(fakes.service_history._items) == 1
    row = next(iter(fakes.service_history._items.values()))
    assert row["serviceId"] == _VALID_RO_ID
    assert row["vehicleId"] == _VEHICLE_ID
    assert row["provenance"] == "dms_repair_order"

    # Ledger is in state "written"
    ledger_item = fakes.ledger._items.get((_VALID_RO_ID,))
    assert ledger_item is not None
    assert ledger_item["state"] == "written"
    assert "writtenAt" in ledger_item


# ── Replay / idempotency ──────────────────────────────────────────────────────


def test_replay_same_event_writes_nothing_new():
    """A second call with the same event must not add a row or raise."""
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(), None)
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 1


def test_later_closed_event_writes_nothing_new():
    """
    A Delivered event already wrote the row (ledger state='written').
    A subsequent Closed event must see the ledger and return early.
    """
    fakes = _seed_happy_path()
    # Simulate the first (Delivered) event having already run and completed.
    # Seed a "written" ledger entry.
    service_date = handler_mod._normalise_dt(_CHANGED_AT)
    fakes.ledger.seed(
        {
            "ro_id": _VALID_RO_ID,
            "vehicleId": _VEHICLE_ID,
            "serviceDate": service_date,
            "state": "written",
            "claimedAt": "2026-11-14T10:00:01.000000+00:00",
            "writtenAt": "2026-11-14T10:00:02.000000+00:00",
        }
    )
    closed_event = _make_event(to_status="Closed", from_status="Delivered",
                               changed_at="2026-11-14T11:00:00.000000Z")
    # Seed the RO for the Closed event (must still match for the eligibility path to get to ledger)
    fakes.repair_orders.seed(_make_ro(status="Closed"))
    handler_mod.handler(closed_event, None)
    # No new row
    assert len(fakes.service_history._items) == 0


# ── Crash recovery: resume from claimed ledger ────────────────────────────────


def test_resume_after_crash_between_ledger_claim_and_row_write():
    """
    When the ledger already shows 'claimed' (crash after step 5 but before step 6),
    the handler must resume using the stored vehicleId and serviceDate.
    """
    fakes = _seed_happy_path()
    service_date = handler_mod._normalise_dt(_CHANGED_AT)
    # Simulate a previous run that claimed the ledger but never finished.
    fakes.ledger.seed(
        {
            "ro_id": _VALID_RO_ID,
            "vehicleId": _VEHICLE_ID,
            "serviceDate": service_date,
            "state": "claimed",
            "claimedAt": "2026-11-14T10:00:01.000000+00:00",
        }
    )
    handler_mod.handler(_make_event(), None)
    # Row should now be written
    assert len(fakes.service_history._items) == 1
    ledger_item = fakes.ledger._items.get((_VALID_RO_ID,))
    assert ledger_item["state"] == "written"


# ── Existing row with another serviceId raises ────────────────────────────────


def test_existing_row_different_service_id_raises():
    """
    If a row already exists at (vehicleId, serviceDate) with a different serviceId,
    the handler must raise rather than silently succeed.
    """
    fakes = _seed_happy_path()
    service_date = handler_mod._normalise_dt(_CHANGED_AT)
    # Pre-seed a row with a different ro_id at the same key
    fakes.service_history.seed(
        {
            "vehicleId": _VEHICLE_ID,
            "serviceDate": service_date,
            "serviceId": "RO-DIFFERENT-999",
            "provenance": "dms_repair_order",
        }
    )
    with pytest.raises(Exception):
        handler_mod.handler(_make_event(), None)


# ── Ineligible / non-owner paths write nothing ───────────────────────────────


def test_ineligible_fleet_booking_writes_nothing():
    fakes = _seed_happy_path()
    fakes.repair_orders.seed(_make_ro(initiated_by="cms_booking"))
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0
    assert len(fakes.ledger._items) == 0


def test_ineligible_not_retail_writes_nothing():
    fakes = _seed_happy_path()
    fakes.repair_orders.seed(_make_ro(customer_type="fleet"))
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0


def test_non_owner_fleet_type_writes_nothing():
    fakes = _seed_happy_path()
    # Override the vehicle to a fleet car
    fakes.vehicles.seed({"vehicleId": _VEHICLE_ID, "attributes": {"fleetType": "oem-fleet"}})
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0
    assert len(fakes.ledger._items) == 0


def test_two_vehicle_ids_for_vin_writes_nothing():
    """More than one vehicleId for the same VIN → refuse."""
    fakes = _seed_happy_path()
    fakes.vehicles.seed_vin_index([
        {"vin": _VALID_VIN, "vehicleId": "VEH-A"},
        {"vin": _VALID_VIN, "vehicleId": "VEH-B"},
    ])
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0
    assert len(fakes.ledger._items) == 0


def test_zero_vehicle_ids_for_vin_writes_nothing():
    """No vehicleId for the VIN → refuse."""
    fakes = _seed_happy_path()
    fakes.vehicles.seed_vin_index([])
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0


def test_missing_ro_writes_nothing():
    """GetItem on repair-orders returns nothing → return early."""
    _get_fakes()  # tables set up by autouse fixture
    handler_mod.handler(_make_event(), None)
    assert len(_get_fakes().service_history._items) == 0


# ── Pagination: vin-index follows LastEvaluatedKey ────────────────────────────


def test_vin_index_pagination_single_result():
    """When results span two pages but only one vehicleId, it succeeds."""
    fakes = _seed_happy_path()
    # Store two vin-index items for different VINs (one for our VIN on page 2)
    extra_vin = "EXTRA000000000000"
    fakes.vehicles.seed_vin_index([
        {"vin": extra_vin, "vehicleId": "VEH-OTHER"},
        {"vin": _VALID_VIN, "vehicleId": _VEHICLE_ID},
    ])
    fakes.vehicles._page_size = 1  # one item per page
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 1


# ── Table errors raise (no swallowing) ────────────────────────────────────────


def test_repair_orders_get_item_error_raises():
    fakes = _seed_happy_path()
    fakes.repair_orders.inject_get_error = _other_error("GetItem")
    with pytest.raises(ClientError):
        handler_mod.handler(_make_event(), None)


def test_vehicles_get_item_error_raises():
    fakes = _seed_happy_path()
    fakes.vehicles.inject_get_error = _other_error("GetItem")
    with pytest.raises(ClientError):
        handler_mod.handler(_make_event(), None)


def test_ledger_put_item_non_conditional_error_raises():
    fakes = _seed_happy_path()
    fakes.ledger.inject_put_error = _other_error("PutItem")
    with pytest.raises(ClientError):
        handler_mod.handler(_make_event(), None)


def test_service_history_put_item_non_conditional_error_raises():
    fakes = _seed_happy_path()
    fakes.service_history.inject_put_error = _other_error("PutItem")
    with pytest.raises(ClientError):
        handler_mod.handler(_make_event(), None)


def test_ledger_update_item_error_raises():
    fakes = _seed_happy_path()
    fakes.ledger.inject_update_error = _other_error("UpdateItem")
    with pytest.raises(ClientError):
        handler_mod.handler(_make_event(), None)


# ── Bad events return without raising ─────────────────────────────────────────


def test_bad_event_wrong_source_returns():
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(source="wrong.source"), None)
    assert len(fakes.service_history._items) == 0


def test_bad_event_wrong_detail_type_returns():
    fakes = _seed_happy_path()
    ev = _make_event()
    ev["detail-type"] = "wrong.type"
    handler_mod.handler(ev, None)
    assert len(fakes.service_history._items) == 0


def test_bad_event_invalid_ro_id_returns():
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(ro_id="invalid ro id!"), None)
    assert len(fakes.service_history._items) == 0


def test_bad_event_missing_to_status_returns():
    fakes = _seed_happy_path()
    ev = _make_event()
    del ev["detail"]["to_status"]
    handler_mod.handler(ev, None)
    assert len(fakes.service_history._items) == 0


def test_bad_event_unparseable_changed_at_returns():
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(changed_at="not-a-date"), None)
    assert len(fakes.service_history._items) == 0


def test_bad_event_ro_id_too_long_returns():
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(ro_id="A" * 129), None)
    assert len(fakes.service_history._items) == 0


# ── Log lines carry no full VIN ───────────────────────────────────────────────


def test_log_lines_carry_no_full_vin(caplog):
    import logging
    fakes = _seed_happy_path()
    with caplog.at_level(logging.INFO, logger="services.owner_visit_history.handler"):
        handler_mod.handler(_make_event(), None)
    for record in caplog.records:
        assert _VALID_VIN not in record.getMessage(), (
            f"Full VIN found in log: {record.getMessage()!r}"
        )


def test_log_lines_carry_no_full_vin_on_error_paths(caplog):
    """Ineligible paths must also not log the full VIN."""
    import logging
    fakes = _seed_happy_path()
    fakes.repair_orders.seed(_make_ro(customer_type="fleet"))
    with caplog.at_level(logging.INFO, logger="services.owner_visit_history.handler"):
        handler_mod.handler(_make_event(), None)
    for record in caplog.records:
        assert _VALID_VIN not in record.getMessage()


def test_log_lines_carry_masked_vin(caplog):
    """Log lines should contain the VIN masked to its first 4 characters."""
    import logging
    fakes = _seed_happy_path()
    with caplog.at_level(logging.INFO, logger="services.owner_visit_history.handler"):
        handler_mod.handler(_make_event(), None)
    all_logs = " ".join(r.getMessage() for r in caplog.records)
    # The first 4 chars of the VIN should appear in the written log
    assert _VALID_VIN[:4] in all_logs


# ── DynamoDB-safe values: no floats ──────────────────────────────────────────


def test_history_row_stores_no_float_values():
    """All stored values must be DynamoDB-safe (no float)."""
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(), None)
    row = next(iter(fakes.service_history._items.values()))

    def _check_no_floats(obj, path=""):
        if isinstance(obj, float):
            pytest.fail(f"Float value at {path!r}: {obj!r}")
        elif isinstance(obj, dict):
            for k, v in obj.items():
                _check_no_floats(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _check_no_floats(v, f"{path}[{i}]")

    _check_no_floats(row)


# ── Architect additions (2026-11-13): real DMS shapes and resume key ──────────


def test_real_dms_ro_shape_uses_vehicle_vin():
    """DMS ROs carry ``vehicle_vin`` (no ``vin``); the writer must find the car from it."""
    fakes = _seed_happy_path()
    ro = _make_ro()
    assert "vin" not in ro and ro["vehicle_vin"] == _VALID_VIN
    handler_mod.handler(_make_event(), None)
    row = next(iter(fakes.service_history._items.values()))
    assert row["vin"] == _VALID_VIN and row["vehicleId"] == _VEHICLE_ID


def test_resume_from_later_event_writes_at_the_claimed_key():
    """A Delivered run claimed the ledger and died; the later Closed event writes the row at the
    claimed serviceDate (not its own changed_at), so the ledger and the row agree."""
    fakes = _seed_happy_path()
    claimed_date = handler_mod._normalise_dt(_CHANGED_AT)
    fakes.ledger.seed({"ro_id": _VALID_RO_ID, "vehicleId": _VEHICLE_ID,
                       "serviceDate": claimed_date, "state": "claimed",
                       "claimedAt": "2026-11-14T10:00:01.000000+00:00"})
    fakes.repair_orders.seed(_make_ro(status="Closed"))
    handler_mod.handler(_make_event(to_status="Closed", from_status="Delivered",
                                    changed_at="2026-11-14T12:00:00Z"), None)
    assert list(fakes.service_history._items) == [(_VEHICLE_ID, claimed_date)]
    row = fakes.service_history._items[(_VEHICLE_ID, claimed_date)]
    assert row["serviceDetails"]["roStatus"] == "Closed"
    assert fakes.ledger._items[(_VALID_RO_ID,)]["state"] == "written"


def test_vehicle_attributes_none_is_not_owner():
    fakes = _seed_happy_path()
    fakes.vehicles.seed({"vehicleId": _VEHICLE_ID, "attributes": None})
    handler_mod.handler(_make_event(), None)
    assert not fakes.service_history._items and not fakes.ledger._items


def test_lambda_layout_imports_visit_top_level(tmp_path, monkeypatch):
    """In the Lambda zip, handler.py and visit.py sit at the root: ``import handler`` must work."""
    import importlib, shutil, sys
    src = handler_mod.__file__.rsplit("/", 1)[0]
    for name in ("handler.py", "visit.py"):
        shutil.copy(f"{src}/{name}", tmp_path / name)
    monkeypatch.syspath_prepend(str(tmp_path))
    for mod in ("handler", "visit"):
        sys.modules.pop(mod, None)
    m = importlib.import_module("handler")
    assert m.render.__module__ == "visit"
    for mod in ("handler", "visit"):
        sys.modules.pop(mod, None)


# ── F1.2 new tests ────────────────────────────────────────────────────────────

# Real owner-booking fixture (owner_appointments.py:298-330)
# ro_id = RO-OWN-{sha256[:20]} format; dealer-portland; avx_owner_assistant;
# fallback line with empty labor_op built by _normalize_lines({}, item).
_OWN_RO_ID = "RO-OWN-abcdef1234567890ab00"
_OWN_DEALER_ID = "dealer-portland"
_OWN_DEALER_NAME = "Meridian of Portland"
_OWN_CONCERN = "My brakes feel soft"


def _make_own_ro(**overrides) -> dict:
    """Owner-booking RO matching the shape produced by owner_appointments.py."""
    base = {
        "ro_id": _OWN_RO_ID,
        "customer_type": "retail",
        "initiated_by": "avx_owner_assistant",
        "ro_partition": "RO",
        "status": "Delivered",
        "vehicle_vin": _VALID_VIN,
        "dealer_id": _OWN_DEALER_ID,
        # Fallback line from _normalize_lines({}, item): labor_op="" from item["labor_op"]=""
        "lines": [
            {
                "line_no": 1,
                "labor_op": "",
                "description": _OWN_CONCERN,
                "pay_type": "customer_pay",
            }
        ],
    }
    base.update(overrides)
    return base


def _seed_own_ro_happy_path() -> FakeTables:
    fakes = _get_fakes()
    fakes.repair_orders.seed(_make_own_ro())
    fakes.rooftops.seed({"dealer_id": _OWN_DEALER_ID, "name": _OWN_DEALER_NAME})
    fakes.vehicles.seed_vin_index([{"vin": _VALID_VIN, "vehicleId": _VEHICLE_ID}])
    fakes.vehicles.seed({"vehicleId": _VEHICLE_ID, "attributes": {"fleetType": "oem-owner"}})
    return fakes


def test_logger_level_is_info():
    """The handler module sets log.setLevel(INFO) on import (W1).

    Mutation M: remove log.setLevel(INFO) → logger.level == 0 (NOTSET) → test fails.
    """
    import importlib
    import logging
    import sys
    mod_name = "services.owner_visit_history.handler"
    orig = sys.modules.pop(mod_name, None)
    try:
        m = importlib.import_module(mod_name)
        assert m.log.level == logging.INFO, (
            f"Expected logger level INFO ({logging.INFO}), got {m.log.level}"
        )
    finally:
        if orig is not None:
            sys.modules[mod_name] = orig
        else:
            sys.modules.pop(mod_name, None)


def test_ro_read_uses_consistent_read():
    """The RO get_item call must use ConsistentRead=True (W2 / M1).

    Mutation M1: remove ConsistentRead=True → _last_get_consistent_read is False → test fails.
    """
    fakes = _seed_happy_path()
    handler_mod.handler(_make_event(), None)
    assert fakes.repair_orders._last_get_consistent_read is True, (
        "RO get_item must use ConsistentRead=True"
    )


def test_two_vehicle_ids_one_vin_across_pages_refuses():
    """Two vehicleIds for one VIN split across index pages → refuse (W2 / M2).

    Fake pages BEFORE filtering with page_size=2.  Items are interleaved:
    [VEH-A/VALID, OTHER-VIN/VEH-X, VEH-B/VALID].  Page 1 returns VEH-A (filtered);
    page 2 returns VEH-B (filtered).  Handler collects both → len=2 → no write.

    Mutation M2: stop after first page → collects only VEH-A → len=1 → writes → test fails.
    """
    fakes = _seed_happy_path()
    fakes.vehicles.seed_vin_index([
        {"vin": _VALID_VIN, "vehicleId": "VEH-A"},
        {"vin": "OTHER-VIN-00000000000", "vehicleId": "VEH-OTHER"},
        {"vin": _VALID_VIN, "vehicleId": "VEH-B"},
    ])
    fakes.vehicles._page_size = 2  # page 1: [VEH-A, VEH-OTHER] filtered→[VEH-A]; page 2: [VEH-B]
    fakes.vehicles.seed({"vehicleId": "VEH-A", "attributes": {"fleetType": "oem-owner"}})
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0, "Must refuse when two vehicleIds found"
    assert len(fakes.ledger._items) == 0


def test_same_service_id_row_at_claimed_key_resumes_to_written():
    """Row already written at the claimed key with the same serviceId → resume to written (W3a).

    Scenario: Delivered run claimed ledger + wrote row + crashed before the ledger update.
    The retry finds claimed ledger, tries to put the row again (ConditionalCheckFailed),
    reads it, sees same serviceId → no collision → updates ledger to written.
    """
    fakes = _seed_happy_path()
    service_date = handler_mod._normalise_dt(_CHANGED_AT)
    # Simulate crash after row write, before ledger update.
    fakes.ledger.seed({
        "ro_id": _VALID_RO_ID,
        "vehicleId": _VEHICLE_ID,
        "serviceDate": service_date,
        "state": "claimed",
        "claimedAt": "2026-11-14T10:00:01.000000+00:00",
    })
    fakes.service_history.seed({
        "vehicleId": _VEHICLE_ID,
        "serviceDate": service_date,
        "serviceId": _VALID_RO_ID,          # same RO — idempotent resume
        "provenance": "dms_repair_order",
    })
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 1   # no duplicate row
    ledger = fakes.ledger._items.get((_VALID_RO_ID,))
    assert ledger is not None
    assert ledger["state"] == "written"


def test_conflict_read_at_claimed_key_not_event_key():
    """Conflict read must use the claimed key (vehicleId, serviceDate from ledger), not the
    event's changed_at (W3b).

    Setup: claimed ledger has serviceDate=CLAIMED_DATE ≠ EVENT_DATE.
    Row at (VEH, CLAIMED_DATE) has serviceId="RO-DIFFERENT-999" → collision.
    Row at (VEH, EVENT_DATE) has serviceId=_VALID_RO_ID → would look idempotent.

    Correct code: reads CLAIMED_DATE row → collision → RuntimeError.
    Mutant (reads EVENT_DATE row): sees same serviceId → no collision → marks written.
    Test expects RuntimeError → mutant fails.
    """
    fakes = _seed_happy_path()
    claimed_date = "2026-11-14T08:00:00.000000+00:00"   # earlier than the event's changed_at
    event_date = handler_mod._normalise_dt(_CHANGED_AT)
    assert claimed_date != event_date

    fakes.ledger.seed({
        "ro_id": _VALID_RO_ID,
        "vehicleId": _VEHICLE_ID,
        "serviceDate": claimed_date,
        "state": "claimed",
        "claimedAt": "2026-11-14T08:00:01.000000+00:00",
    })
    # Row at the CLAIMED key: different serviceId → collision
    fakes.service_history.seed({
        "vehicleId": _VEHICLE_ID,
        "serviceDate": claimed_date,
        "serviceId": "RO-DIFFERENT-999",
        "provenance": "dms_repair_order",
    })
    # Row at the EVENT key: same serviceId → would look idempotent (decoy for the mutant)
    fakes.service_history.seed({
        "vehicleId": _VEHICLE_ID,
        "serviceDate": event_date,
        "serviceId": _VALID_RO_ID,
        "provenance": "dms_repair_order",
    })
    with pytest.raises(RuntimeError):
        handler_mod.handler(_make_event(), None)
    # Other row must be unchanged
    decoy = fakes.service_history._items.get((_VEHICLE_ID, claimed_date))
    assert decoy is not None and decoy["serviceId"] == "RO-DIFFERENT-999"
    # Ledger remains claimed (not written)
    ledger = fakes.ledger._items.get((_VALID_RO_ID,))
    assert ledger["state"] == "claimed"


def test_collision_raises_runtime_error_leaves_other_row_and_ledger_claimed():
    """Key collision on the row write raises RuntimeError; other row unchanged; ledger claimed (W3c).

    Tightened from the original test_existing_row_different_service_id_raises.
    """
    fakes = _seed_happy_path()
    service_date = handler_mod._normalise_dt(_CHANGED_AT)
    fakes.service_history.seed({
        "vehicleId": _VEHICLE_ID,
        "serviceDate": service_date,
        "serviceId": "RO-DIFFERENT-999",
        "provenance": "dms_repair_order",
        "extra_field": "must_be_unchanged",
    })
    with pytest.raises(RuntimeError, match="service_history key collision"):
        handler_mod.handler(_make_event(), None)
    # Other row untouched
    other = fakes.service_history._items[(_VEHICLE_ID, service_date)]
    assert other["serviceId"] == "RO-DIFFERENT-999"
    assert other["extra_field"] == "must_be_unchanged"
    # Ledger was claimed (step 5) but never written (step 7 not reached)
    ledger = fakes.ledger._items.get((_VALID_RO_ID,))
    assert ledger is not None and ledger["state"] == "claimed"


def test_empty_ledger_after_lost_claim_raises_retryable():
    """Empty ledger after ConditionalCheckFailed → clear RuntimeError (retryable) (W3 / suggestion).

    Scenario: ledger claimed then deleted concurrently before the resume read.
    Mutation: treat None item as {} and KeyError → different error class → test fails.
    """
    fakes = _seed_happy_path()
    # Pre-seed a claimed ledger item so the put fails, then immediately delete it
    # so the resume get_item returns nothing.
    service_date = handler_mod._normalise_dt(_CHANGED_AT)

    _original_put = fakes.ledger.put_item
    _original_get = fakes.ledger.get_item

    def _failing_put(*, Item, ConditionExpression=""):
        # First call: raise ConditionalCheckFailed to trigger the resume path.
        fakes.ledger.put_item = _original_put          # restore for future calls
        raise _conditional_check_failed("PutItem")

    def _empty_get(*, Key, ConsistentRead=False):
        # Resume path get_item returns nothing (item was deleted).
        return {}

    fakes.ledger.put_item = _failing_put
    fakes.ledger.get_item = _empty_get

    with pytest.raises(RuntimeError, match="not found after ConditionalCheckFailed"):
        handler_mod.handler(_make_event(), None)


def test_real_owner_booking_fixture_happy_path():
    """Handler correctly processes a real owner-booking RO shape (avx_owner_assistant,
    dealer-portland, RO-OWN-… id, fallback line with empty labor_op).

    The description from the concern must NOT appear in the history row.
    """
    fakes = _seed_own_ro_happy_path()
    handler_mod.handler(_make_event(ro_id=_OWN_RO_ID), None)

    assert len(fakes.service_history._items) == 1
    row = next(iter(fakes.service_history._items.values()))
    assert row["serviceId"] == _OWN_RO_ID
    assert row["dealerId"] == _OWN_DEALER_ID
    assert row["provider"] == _OWN_DEALER_NAME
    # Empty labor_op + no fault_code → "Other work" label; concern text must NOT appear
    import json
    serialised = json.dumps(row)
    assert _OWN_CONCERN not in serialised
    assert row["serviceDetails"]["lines"][0]["work"] == "Other work"
    # Ledger written
    ledger = fakes.ledger._items.get((_OWN_RO_ID,))
    assert ledger is not None and ledger["state"] == "written"


def test_missing_vehicle_vin_logs_and_returns():
    """RO with empty vehicle_vin and no vin → log and return without any key-using call."""
    fakes = _seed_happy_path()
    fakes.repair_orders.seed(_make_ro(vehicle_vin="", status="Delivered"))
    # Remove vin key entirely to avoid legacy fallback
    ro = dict(_make_ro(status="Delivered"))
    ro.pop("vehicle_vin", None)
    ro["vin"] = ""
    fakes.repair_orders.seed(ro)
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0
    assert len(fakes.ledger._items) == 0


def test_missing_dealer_id_logs_and_returns():
    """RO with empty dealer_id → log and return before the rooftops get_item call."""
    fakes = _seed_happy_path()
    fakes.repair_orders.seed(_make_ro(dealer_id=""))
    handler_mod.handler(_make_event(), None)
    assert len(fakes.service_history._items) == 0
    assert fakes.ledger._items.get((_VALID_RO_ID,)) is None


# ── Review cycle 2 suggestions (architect): survivors N1-N4, N7-N12 ──────────


def test_resume_reads_are_consistent():
    """N1/N2: the ledger resume read and the row conflict read are strongly consistent."""
    fakes = _seed_happy_path()
    sd = handler_mod._normalise_dt(_CHANGED_AT)
    fakes.ledger.seed({"ro_id": _VALID_RO_ID, "vehicleId": _VEHICLE_ID, "serviceDate": sd,
                       "state": "claimed", "claimedAt": "x"})
    fakes.service_history.seed({"vehicleId": _VEHICLE_ID, "serviceDate": sd, "serviceId": _VALID_RO_ID})
    handler_mod.handler(_make_event(), None)
    assert fakes.ledger._last_get_consistent_read is True
    assert fakes.service_history._last_get_consistent_read is True


def test_ledger_update_is_conditional(monkeypatch):
    """N3: the ledger update must require the claimed item to exist."""
    fakes = _seed_happy_path()
    seen = {}
    orig = fakes.ledger.update_item
    def spy(**kw):
        seen.update(kw)
        return orig(**kw)
    monkeypatch.setattr(fakes.ledger, "update_item", spy)
    handler_mod.handler(_make_event(), None)
    assert seen.get("ConditionExpression") == "attribute_exists(ro_id)"


def test_empty_vin_never_queries(monkeypatch):
    """N4: an RO with no VIN logs and returns before any key-using call (real DynamoDB would raise)."""
    fakes = _seed_happy_path()
    fakes.repair_orders.seed(_make_ro(vehicle_vin=""))
    def boom(**kw):
        raise AssertionError("vin-index queried with an empty VIN")
    monkeypatch.setattr(fakes.vehicles, "query", boom)
    handler_mod.handler(_make_event(), None)
    assert not fakes.ledger._items


def test_empty_dealer_leaves_no_claim():
    fakes = _seed_happy_path()
    fakes.repair_orders.seed(_make_ro(dealer_id=""))
    handler_mod.handler(_make_event(), None)
    assert not fakes.ledger._items and not fakes.service_history._items


def test_ro_id_with_trailing_newline_is_bad_event():
    """N7: fullmatch, not match ($ accepts a trailing newline)."""
    fakes = _seed_happy_path()
    bad = _VALID_RO_ID + "\n"
    fakes.repair_orders.seed(_make_ro(ro_id=bad))  # so a lax regex would go on to write
    handler_mod.handler(_make_event(ro_id=bad), None)
    assert not fakes.service_history._items and not fakes.ledger._items


def test_log_fields_are_record_attributes(caplog):
    """JSON log format: ``extra=`` makes event/ro_id top-level fields for Logs Insights queries."""
    import logging
    _seed_happy_path()
    with caplog.at_level(logging.INFO, logger="services.owner_visit_history.handler"):
        handler_mod.handler(_make_event(), None)
    written = [r for r in caplog.records if getattr(r, "event", None) == "written"]
    assert len(written) == 1 and written[0].ro_id == _VALID_RO_ID
