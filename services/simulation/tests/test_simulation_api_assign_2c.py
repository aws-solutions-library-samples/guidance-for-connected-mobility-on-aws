"""test_simulation_api_assign_2c.py — FG14.1 W2: simulation_api._assign_campaigns.

Tests (spec 2026-12-01-fwe-per-model-manifests § D5):
  - Written row has no decoderManifestId key.
  - put_item uses conditional expression (attribute_not_exists(campaignId)).
  - Conflict (ConditionalCheckFailedException) → "already assigned", no raise.
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock, call, patch

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")

# Ensure simulation/ is importable
_SIM_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

import simulation_api  # noqa: E402


def _make_error(code: str):
    err = MagicMock()
    err.response = {"Error": {"Code": code}}
    return err


class TestAssignCampaigns2c(unittest.TestCase):

    def _run_assign(self, vehicles, table_mock):
        """Patch boto3.resource so _assign_campaigns uses table_mock."""
        from botocore.exceptions import ClientError as _CE
        mock_boto3 = MagicMock()
        ddb_resource = MagicMock()
        ddb_resource.Table.return_value = table_mock
        mock_boto3.resource.return_value = ddb_resource

        import sys
        orig = sys.modules.get("boto3")
        sys.modules["boto3"] = mock_boto3
        try:
            sut = simulation_api.SimulationManager.__new__(simulation_api.SimulationManager)
            sut._assign_campaigns(vehicles)
        finally:
            if orig is None:
                sys.modules.pop("boto3", None)
            else:
                sys.modules["boto3"] = orig

    def test_fg141_no_decoder_manifest_id_in_row(self):
        """Written row must not carry decoderManifestId (spec § D5 / W2)."""
        table = MagicMock()
        table.put_item.return_value = {}
        self._run_assign([{"vin": "VIN001"}], table)
        table.put_item.assert_called_once()
        item = table.put_item.call_args.kwargs.get("Item") or \
               table.put_item.call_args.args[0]
        self.assertNotIn("decoderManifestId", item)

    def test_fg141_conditional_put_attribute_not_exists(self):
        """put_item must include attribute_not_exists(campaignId) condition."""
        table = MagicMock()
        table.put_item.return_value = {}
        self._run_assign([{"vin": "VIN002"}], table)
        table.put_item.assert_called_once()
        kwargs = table.put_item.call_args.kwargs
        cond = kwargs.get("ConditionExpression", "")
        self.assertIn("attribute_not_exists", str(cond))

    def test_fg141_conflict_treated_as_already_assigned_no_raise(self):
        """ConditionalCheckFailedException → no exception raised (already assigned)."""
        from botocore.exceptions import ClientError
        table = MagicMock()
        table.put_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}},
            "PutItem",
        )
        # Should not raise
        self._run_assign([{"vin": "VIN003"}], table)
        table.put_item.assert_called_once()




# ── FG15.2: source stamp, restart condition, unassign guard ─────────────────

import re as _re


class _FakeTable:
    """Minimal in-memory DynamoDB table that evaluates the conditions used by
    _assign_campaigns and _unassign_campaigns.

    Conditions handled:
      put_item:    attribute_not_exists(campaignId) OR #src = :me
      update_item: attribute_exists(campaignId) AND #src = :me
    """

    def __init__(self):
        self._store: dict = {}

    def _resolve(self, cond_str: str, ean: dict, eav: dict):
        """Replace expression-name placeholders (longest-first), then evaluate."""
        resolved = str(cond_str)
        for placeholder, attr in sorted(ean.items(), key=lambda x: -len(x[0])):
            resolved = resolved.replace(placeholder, attr)
        return self._eval(resolved.strip(), eav)

    def _eval(self, expr: str, eav: dict):
        """Evaluate AND / OR / simple predicates (non-recursive for our cases)."""
        if ' AND ' in expr:
            return all(self._simple(part.strip(), eav) for part in expr.split(' AND '))
        if ' OR ' in expr:
            left, right = expr.split(' OR ', 1)
            return self._simple(left.strip(), eav) or self._simple(right.strip(), eav)
        return self._simple(expr, eav)

    def _simple(self, expr: str, eav: dict):
        if 'attribute_not_exists(' in expr:
            attr = _re.search(r'attribute_not_exists\(([\w.]+)\)', expr).group(1)
            # Support dotted nested paths (e.g. collectionScheme.dataPartitions)
            parts = attr.split('.')
            obj = self._current_item
            if obj is None:
                return True
            for part in parts[:-1]:
                if not isinstance(obj, dict) or part not in obj:
                    return True
                obj = obj[part]
            return not isinstance(obj, dict) or parts[-1] not in obj
        if 'attribute_exists(' in expr:
            attr = _re.search(r'attribute_exists\(([\w.]+)\)', expr).group(1)
            parts = attr.split('.')
            obj = self._current_item
            if obj is None:
                return False
            for part in parts[:-1]:
                if not isinstance(obj, dict) or part not in obj:
                    return False
                obj = obj[part]
            return isinstance(obj, dict) and parts[-1] in obj
        if ' = ' in expr:
            attr, val_expr = expr.split(' = ', 1)
            actual = (self._current_item or {}).get(attr.strip())
            expected = eav.get(val_expr.strip())
            return actual == expected
        return False

    def put_item(self, Item, ConditionExpression=None,
                 ExpressionAttributeNames=None, ExpressionAttributeValues=None, **_kw):
        from botocore.exceptions import ClientError
        cid = Item['campaignId']
        self._current_item = self._store.get(cid)
        if ConditionExpression is not None:
            if not self._resolve(ConditionExpression,
                                  ExpressionAttributeNames or {},
                                  ExpressionAttributeValues or {}):
                raise ClientError(
                    {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}},
                    'PutItem')
        self._store[cid] = dict(Item)

    def update_item(self, Key, UpdateExpression=None, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None, ConditionExpression=None, **_kw):
        from botocore.exceptions import ClientError
        cid = Key['campaignId']
        self._current_item = self._store.get(cid)
        if ConditionExpression is not None:
            if not self._resolve(ConditionExpression,
                                  ExpressionAttributeNames or {},
                                  ExpressionAttributeValues or {}):
                raise ClientError(
                    {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}},
                    'UpdateItem')
        if self._current_item is None:
            return
        # Apply "SET attr = val" pairs
        if UpdateExpression:
            set_clause = UpdateExpression.split('SET', 1)[-1]
            for attr_expr, val_expr in (
                    tuple(x.strip() for x in part.split('=', 1)) for part in set_clause.split(',')):
                ean = ExpressionAttributeNames or {}
                eav = ExpressionAttributeValues or {}
                attr = ean.get(attr_expr, attr_expr)
                val = eav.get(val_expr, val_expr)
                self._store[cid][attr] = val

    def get_item(self, Key):
        item = self._store.get(Key.get('campaignId'))
        return {'Item': item} if item else {}


class _BaseAssignHelper(unittest.TestCase):
    """Mixin: helpers for running _assign_campaigns and _unassign_campaigns."""

    def _run_assign(self, vehicles, table_mock):
        mock_boto3 = MagicMock()
        ddb_resource = MagicMock()
        ddb_resource.Table.return_value = table_mock
        mock_boto3.resource.return_value = ddb_resource
        import sys
        orig = sys.modules.get("boto3")
        sys.modules["boto3"] = mock_boto3
        try:
            sut = simulation_api.SimulationManager.__new__(simulation_api.SimulationManager)
            sut._assign_campaigns(vehicles)
        finally:
            if orig is None:
                sys.modules.pop("boto3", None)
            else:
                sys.modules["boto3"] = orig

    def _run_unassign(self, vehicles, table_mock):
        mock_boto3 = MagicMock()
        ddb_resource = MagicMock()
        ddb_resource.Table.return_value = table_mock
        mock_boto3.resource.return_value = ddb_resource
        import sys
        orig = sys.modules.get("boto3")
        sys.modules["boto3"] = mock_boto3
        try:
            sut = simulation_api.SimulationManager.__new__(simulation_api.SimulationManager)
            sut._unassign_campaigns(vehicles)
        finally:
            if orig is None:
                sys.modules.pop("boto3", None)
            else:
                sys.modules["boto3"] = orig


class TestFG152AssignSource(_BaseAssignHelper):
    """FG15.2 M1/M2: assign stamps source, condition allows re-activation of own row."""

    def test_fg152_source_field_in_row(self):
        """Written row must carry source='simulation_api'."""
        table = MagicMock()
        table.put_item.return_value = {}
        self._run_assign([{"vin": "VIN100"}], table)
        table.put_item.assert_called_once()
        item = table.put_item.call_args.kwargs.get("Item") or {}
        self.assertEqual(item.get("source"), "simulation_api",
                         "written row must carry source='simulation_api'")

    def test_fg152_condition_allows_own_row_reactivation(self):
        """The put only creates (attribute_not_exists); an existing own row is re-activated by an update conditioned
        on source = simulation_api (architect, review g5 cycle 3: update in place, so a pin on the row is kept)."""
        table = _FakeTable()
        cid = "cms-fleet-telemetry-30s-VIN101"
        table._store[cid] = {'campaignId': cid, 'status': 'SUSPENDED', 'source': 'simulation_api',
                             'owner': 'platform', 'campaignName': 'cms-fleet-telemetry-30s',
                             'restrictToDecoderManifest': 'meridian-azimuth-v1'}
        self._run_assign([{"vin": "VIN101"}], table)
        item = table.get_item(Key={'campaignId': cid})['Item']
        self.assertEqual(item['status'], 'RUNNING')
        self.assertEqual(item.get('restrictToDecoderManifest'), 'meridian-azimuth-v1',
                         'restart must not replace the row (a pin set on it is kept)')


class TestFG152Restart(_BaseAssignHelper):
    """FG15.2 M2: start → stop → start leaves the sim's own row RUNNING."""

    def _make_table(self):
        return _FakeTable()

    def test_fg152_start_stop_start_own_row_running(self):
        """start → stop → start: in-memory fake honouring conditions → row RUNNING."""
        table = self._make_table()
        vin = "VIN200"
        cid = f"cms-fleet-telemetry-30s-{vin}"

        # start1
        self._run_assign([{"vin": vin}], table)
        self.assertEqual(table.get_item(Key={'campaignId': cid})['Item']['status'],
                         'RUNNING', "after start1: row must be RUNNING")

        # stop
        self._run_unassign([{"vin": vin}], table)
        self.assertEqual(table.get_item(Key={'campaignId': cid})['Item']['status'],
                         'SUSPENDED', "after stop: row must be SUSPENDED")

        # start2 — must re-activate own row
        self._run_assign([{"vin": vin}], table)
        self.assertEqual(table.get_item(Key={'campaignId': cid})['Item']['status'],
                         'RUNNING',
                         "after start2: own SUSPENDED row must be re-activated to RUNNING")

    def test_fg152_start_does_not_touch_api_row(self):
        """start must leave a row written by another writer (source != simulation_api)."""
        table = self._make_table()
        vin = "VIN201"
        cid = f"cms-fleet-telemetry-30s-{vin}"
        # Pre-seed an API-written row
        table._store[cid] = {
            'campaignId': cid, 'targetArn': f'vehicle:{vin}',
            'status': 'RUNNING', 'source': 'api',
        }
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self._run_assign([{"vin": vin}], table)
        # API row must be unchanged
        item = table.get_item(Key={'campaignId': cid})['Item']
        self.assertEqual(item.get('source'), 'api',
                         "assign must not overwrite a row written by another writer")
        self.assertIn("not the simulator's own row or is a store-and-forward campaign", buf.getvalue(),
                      "conflict with non-own row must say it was left as is")


class TestFG152UnassignGuard(_BaseAssignHelper):
    """FG15.2 M3: unassign only suspends own rows."""

    def _make_table(self):
        return _FakeTable()

    def test_fg152_stop_skips_api_row(self):
        """stop must not suspend a row written by another writer."""
        table = self._make_table()
        vin = "VIN300"
        cid = f"cms-fleet-telemetry-30s-{vin}"
        table._store[cid] = {
            'campaignId': cid, 'targetArn': f'vehicle:{vin}',
            'status': 'RUNNING', 'source': 'api',
        }
        self._run_unassign([{"vin": vin}], table)
        item = table.get_item(Key={'campaignId': cid})['Item']
        self.assertEqual(item['status'], 'RUNNING',
                         "stop must not touch a row with source != 'simulation_api'")

    def test_fg152_stop_suspends_own_row(self):
        """stop DOES suspend a row written by simulation_api."""
        table = self._make_table()
        vin = "VIN301"
        cid = f"cms-fleet-telemetry-30s-{vin}"
        table._store[cid] = {
            'campaignId': cid, 'targetArn': f'vehicle:{vin}',
            'status': 'RUNNING', 'source': 'simulation_api',
        }
        self._run_unassign([{"vin": vin}], table)
        item = table.get_item(Key={'campaignId': cid})['Item']
        self.assertEqual(item['status'], 'SUSPENDED',
                         "stop must suspend a row with source='simulation_api'")


class TestG5C3PreSourceRows(_BaseAssignHelper):
    """Review g5 cycle 3 W1: rows the sim wrote before it stamped `source` (owner platform, its campaign name)."""

    def _old_row(self, cid, status):
        return {'campaignId': cid, 'targetArn': 'vehicle:X', 'status': status, 'owner': 'platform',
                'campaignName': 'cms-fleet-telemetry-30s'}

    def test_old_shape_suspended_row_is_reactivated_and_stamped(self):
        table = _FakeTable()
        cid = "cms-fleet-telemetry-30s-VIN400"
        table._store[cid] = self._old_row(cid, 'SUSPENDED')
        self._run_assign([{"vin": "VIN400"}], table)
        item = table.get_item(Key={'campaignId': cid})['Item']
        self.assertEqual(item['status'], 'RUNNING')
        self.assertEqual(item['source'], 'simulation_api')

    def test_old_shape_running_row_is_suspended_on_stop(self):
        table = _FakeTable()
        cid = "cms-fleet-telemetry-30s-VIN401"
        table._store[cid] = self._old_row(cid, 'RUNNING')
        self._run_unassign([{"vin": "VIN401"}], table)
        self.assertEqual(table.get_item(Key={'campaignId': cid})['Item']['status'], 'SUSPENDED')

    def test_row_owned_by_someone_else_without_source_is_left_alone(self):
        table = _FakeTable()
        cid = "cms-fleet-telemetry-30s-VIN402"
        table._store[cid] = {'campaignId': cid, 'status': 'SUSPENDED', 'owner': 'oem',
                             'campaignName': 'cms-fleet-telemetry-30s'}
        self._run_assign([{"vin": "VIN402"}], table)
        self._run_unassign([{"vin": "VIN402"}], table)
        item = table.get_item(Key={'campaignId': cid})['Item']
        self.assertEqual((item['status'], item.get('source')), ('SUSPENDED', None))


if __name__ == "__main__":
    unittest.main()
