# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A stateful fake DynamoDB client for vss_rename.py's catalog writes (spec 2026-12-07-vss-6-1-signal-alignment
D7 step 3, D10; Group 3D.2a D2.4).

It holds the signal catalog in wire format and evaluates the UpdateItem / PutItem / DeleteItem expressions
vss_rename.py emits (``SET a = :v, ... REMOVE b, ...``; conditions ``ref = :v`` and ``attribute_not_exists(ref)``
joined by ``AND``), raising ConditionalCheckFailedException like the service. Other tables are static scans.
No AWS calls. Not a general DynamoDB emulator: an expression shape it doesn't know raises AssertionError.
"""
from __future__ import annotations

import copy
import re

from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

_BACKUP_ARN = "arn:aws:dynamodb:us-west-2:123456789012:table/cms-staging-decoder-manifest/backup/01000000"
_TD = TypeDeserializer()


def _val(wire):
    return _TD.deserialize(wire)


def _cond_fail(op: str):
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"}}, op
    )


class StatefulCatalogDDB:
    def __init__(self, stage: str, catalog_rows_wire: list[dict], other_tables: dict | None = None):
        self.catalog_table = f"cms-{stage}-signal-catalog"
        self.store: dict = {
            (r["signal_group"]["S"], r["signal_name"]["S"]): copy.deepcopy(r) for r in catalog_rows_wire
        }
        self.other = other_tables or {}
        self.update_item_calls: list[dict] = []
        self.put_item_calls: list[dict] = []
        self.delete_item_calls: list[dict] = []
        self.transact_write_calls: list[dict] = []
        #: called once, before the first catalog write (a concurrent edit after the before-image).
        self.before_first_write = None

    # -- reads ------------------------------------------------------------
    def scan(self, TableName: str, **kwargs) -> dict:
        if TableName == self.catalog_table:
            items = [copy.deepcopy(v) for _, v in sorted(self.store.items())]
        else:
            items = self.other.get(TableName, [])
        return {"Items": items, "Count": len(items)}

    def row(self, group: str, name: str) -> dict | None:
        return self.store.get((group, name))

    def describe_table(self, TableName: str) -> dict:
        return {"Table": {"TableArn": f"arn:aws:dynamodb:us-west-2:123456789012:table/{TableName}"}}

    def get_resource_policy(self, ResourceArn: str) -> dict:
        raise ClientError({"Error": {"Code": "PolicyNotFoundException", "Message": "none"}}, "GetResourcePolicy")

    def create_backup(self, TableName: str, BackupName: str) -> dict:
        # The real service's BackupName constraint (DynamoDB API Reference, CreateBackup: pattern [a-zA-Z0-9_.-]+,
        # 3-255 characters); the live run on 2026-12-13 was refused on a ':' the stub had accepted.
        import re as _re
        if not _re.fullmatch(r"[a-zA-Z0-9_.-]{3,255}", BackupName):
            raise ClientError({"Error": {"Code": "ValidationException",
                                         "Message": f"backupName {BackupName!r} fails the constraint"}}, "CreateBackup")
        self.backup_names = getattr(self, "backup_names", []) + [BackupName]
        return {"BackupDetails": {"BackupArn": _BACKUP_ARN, "BackupStatus": "AVAILABLE"}}

    def transact_write_items(self, **kwargs) -> dict:
        self.transact_write_calls.append(kwargs)
        return {}

    # -- expression evaluation ----------------------------------------------
    @staticmethod
    def _ref(token: str, names: dict) -> str:
        token = token.strip()
        return names[token] if token.startswith("#") else token

    def _check(self, item: dict | None, cond: str | None, names: dict, values: dict) -> bool:
        if not cond:
            return True
        for clause in cond.split(" AND "):
            clause = clause.strip()
            m = re.fullmatch(r"attribute_exists\((\S+)\)", clause)
            if m:
                if item is None or self._ref(m.group(1), names) not in item:
                    return False
                continue
            m = re.fullmatch(r"attribute_not_exists\((\S+)\)", clause)
            if m:
                if item is not None and self._ref(m.group(1), names) in item:
                    return False
                continue
            m = re.fullmatch(r"(\S+) = (:\S+)", clause)
            assert m, f"unknown condition clause {clause!r}"
            attr = self._ref(m.group(1), names)
            if item is None or attr not in item or _val(item[attr]) != _val(values[m.group(2)]):
                return False
        return True

    def _first_write(self):
        hook, self.before_first_write = self.before_first_write, None
        if hook is not None:
            hook(self)

    # -- writes -------------------------------------------------------------
    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression=None,
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None) -> dict:
        assert TableName == self.catalog_table
        self.update_item_calls.append(dict(
            TableName=TableName, Key=Key, UpdateExpression=UpdateExpression,
            ConditionExpression=ConditionExpression,
            ExpressionAttributeNames=ExpressionAttributeNames or {},
            ExpressionAttributeValues=ExpressionAttributeValues or {},
        ))
        self._first_write()
        names, values = ExpressionAttributeNames or {}, ExpressionAttributeValues or {}
        k = (Key["signal_group"]["S"], Key["signal_name"]["S"])
        item = self.store.get(k)
        if not self._check(item, ConditionExpression, names, values):
            raise _cond_fail("UpdateItem")
        new = copy.deepcopy(item) if item is not None else dict(Key)
        m = re.fullmatch(r"(?:SET (?P<set>.+?))?\s*(?:REMOVE (?P<rm>.+))?", UpdateExpression.strip())
        assert m and (m.group("set") or m.group("rm")), f"unknown UpdateExpression {UpdateExpression!r}"
        for part in (m.group("set") or "").split(","):
            if part.strip():
                ref, tok = part.split(" = ")
                new[self._ref(ref, names)] = values[tok.strip()]
        for ref in (m.group("rm") or "").split(","):
            if ref.strip():
                new.pop(self._ref(ref, names), None)
        self.store[k] = new
        return {}

    def put_item(self, TableName, Item, ConditionExpression=None, **kwargs) -> dict:
        assert TableName == self.catalog_table
        self.put_item_calls.append(dict(TableName=TableName, Item=Item, ConditionExpression=ConditionExpression))
        self._first_write()
        k = (Item["signal_group"]["S"], Item["signal_name"]["S"])
        if not self._check(self.store.get(k), ConditionExpression, {}, {}):
            raise _cond_fail("PutItem")
        self.store[k] = copy.deepcopy(Item)
        return {}

    def delete_item(self, TableName, Key, ConditionExpression=None, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None) -> dict:
        assert TableName == self.catalog_table
        self.delete_item_calls.append(dict(TableName=TableName, Key=Key, ConditionExpression=ConditionExpression))
        k = (Key["signal_group"]["S"], Key["signal_name"]["S"])
        if not self._check(self.store.get(k), ConditionExpression, ExpressionAttributeNames or {},
                           ExpressionAttributeValues or {}):
            raise _cond_fail("DeleteItem")
        self.store.pop(k, None)
        return {}


class StatefulDecoderDDB(StatefulCatalogDDB):
    """StatefulCatalogDDB plus a decoder-manifest table (wire format, keyed by pk/sk) whose TransactWriteItems
    (Put / Delete, conditions as above plus ``attribute_exists``) apply atomically: one failed condition or two
    operations on one key cancel the whole transaction (TransactionCanceledException), as the service does.
    A call with more than TRANSACT_MAX_ITEMS actions (the DynamoDB API Reference's TransactItems maximum, 100;
    set here independently of vss_rename) raises ValidationException and writes nothing."""

    TRANSACT_MAX_ITEMS = 100

    def __init__(self, stage: str, catalog_rows_wire: list[dict], decoder_items_wire: list[dict],
                 other_tables: dict | None = None):
        super().__init__(stage, catalog_rows_wire, other_tables)
        self.decoder_table = f"cms-{stage}-decoder-manifest"
        self.decoder: dict = {(i["pk"]["S"], i["sk"]["S"]): copy.deepcopy(i) for i in decoder_items_wire}
        #: called once, before the first transaction (a concurrent edit after the scan).
        self.before_first_transact = None
        #: 1-based indexes (over transact_write_calls) of calls cancelled outright, writing nothing.
        self.cancel_transact_calls: set = set()

    def scan(self, TableName: str, **kwargs) -> dict:
        if TableName == self.decoder_table:
            items = [copy.deepcopy(v) for _, v in sorted(self.decoder.items())]
            return {"Items": items, "Count": len(items)}
        return super().scan(TableName, **kwargs)

    def partition(self, pk_prefix: str) -> dict:
        """{sk: item} for every item whose pk starts with pk_prefix."""
        return {sk: copy.deepcopy(v) for (pk, sk), v in self.decoder.items() if pk.startswith(pk_prefix)}

    def transact_write_items(self, TransactItems: list) -> dict:
        self.transact_write_calls.append({"TransactItems": TransactItems})
        hook, self.before_first_transact = self.before_first_transact, None
        if hook is not None:
            hook(self)
        if not 1 <= len(TransactItems) <= self.TRANSACT_MAX_ITEMS:
            raise ClientError({"Error": {"Code": "ValidationException",
                                         "Message": f"1 validation error detected: Value at 'transactItems' "
                                                    f"failed to satisfy constraint: Member must have length "
                                                    f"less than or equal to {self.TRANSACT_MAX_ITEMS}"}},
                              "TransactWriteItems")
        if len(self.transact_write_calls) in self.cancel_transact_calls:
            raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                         "Message": "Transaction cancelled [ConditionalCheckFailed]"}},
                              "TransactWriteItems")
        staged = copy.deepcopy(self.decoder)
        seen: set = set()
        for op in TransactItems:
            (kind, body), = op.items()
            assert body["TableName"] == self.decoder_table, body["TableName"]
            if kind == "Put":
                key = (body["Item"]["pk"]["S"], body["Item"]["sk"]["S"])
            elif kind == "Delete":
                key = (body["Key"]["pk"]["S"], body["Key"]["sk"]["S"])
            else:
                raise AssertionError(f"unknown transaction op {kind}")
            if key in seen:
                raise ClientError({"Error": {"Code": "ValidationException",
                                             "Message": "Transaction request cannot include multiple operations "
                                                        "on one item"}}, "TransactWriteItems")
            seen.add(key)
            if not self._check(self.decoder.get(key), body.get("ConditionExpression"),
                               body.get("ExpressionAttributeNames") or {},
                               body.get("ExpressionAttributeValues") or {}):
                raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                             "Message": "Transaction cancelled [ConditionalCheckFailed]"}},
                                  "TransactWriteItems")
            if kind == "Put":
                staged[key] = copy.deepcopy(body["Item"])
            else:
                staged.pop(key, None)
        self.decoder = staged
        return {}


class FakeSTS:
    def get_caller_identity(self) -> dict:
        return {"Arn": "arn:aws:iam::123456789012:user/test-user", "UserId": "AIDA", "Account": "123456789012"}


class FakeSession:
    def __init__(self, ddb):
        self._ddb = ddb

    def client(self, service_name: str, **kwargs):
        return {"dynamodb": self._ddb, "sts": FakeSTS()}[service_name]
