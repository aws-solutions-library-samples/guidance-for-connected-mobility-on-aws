"""Hand-written DynamoDB / S3 fakes for the Command Center tests.

Keyword-only like boto3 (a positional call raises TypeError, which MagicMock would hide).
Not a fixture file: nothing outside tests imports this.
"""
from __future__ import annotations

import io
import json
from typing import Any


class ScanForbidden(AssertionError):
    pass


class FakeTable:
    """A boto3 ``Table`` stand-in.

    ``pages`` (list of item lists) drives ``scan``: each call returns the next page and a
    ``LastEvaluatedKey`` while pages remain. ``items`` (dict keyed by the partition-key
    value) drives get/put. ``allow_scan=False`` makes any scan raise.
    """

    def __init__(self, name: str = "fake", *, pages: list[list[dict]] | None = None,
                 key: str = "metricKey", allow_scan: bool = True, fail: Exception | None = None):
        self.name = name
        self.table_name = name
        self.pages = pages or []
        self.key = key
        self.items: dict[str, dict] = {}
        self.allow_scan = allow_scan
        self.fail = fail
        self.calls: list[tuple[str, dict]] = []
        self.put_order: list[str] = []

    def scan(self, **kwargs: Any) -> dict:
        self.calls.append(("scan", kwargs))
        if not self.allow_scan:
            raise ScanForbidden("scan called")
        if self.fail:
            raise self.fail
        start = kwargs.get("ExclusiveStartKey")
        idx = 0 if start is None else int(start["page"]) + 1
        if idx >= len(self.pages):
            return {"Items": []}
        resp: dict = {"Items": [dict(i) for i in self.pages[idx]]}
        if idx + 1 < len(self.pages):
            resp["LastEvaluatedKey"] = {"page": idx}
        return resp

    def query(self, **kwargs: Any) -> dict:
        self.calls.append(("query", kwargs))
        if self.fail:
            raise self.fail
        return {"Items": []}

    def get_item(self, *, Key: dict, **kwargs: Any) -> dict:
        self.calls.append(("get_item", {"Key": Key, **kwargs}))
        if self.fail:
            raise self.fail
        item = self.items.get(Key[self.key])
        return {"Item": dict(item)} if item is not None else {}

    def put_item(self, *, Item: dict, **kwargs: Any) -> dict:
        self.calls.append(("put_item", {"Item": Item, **kwargs}))
        if self.fail:
            raise self.fail
        _assert_no_float(Item)
        self.items[Item[self.key]] = dict(Item)
        self.put_order.append(Item[self.key])
        return {}


def _assert_no_float(v: Any) -> None:
    if isinstance(v, float):
        raise TypeError("Float types are not supported. Use Decimal types instead.")
    if isinstance(v, dict):
        for x in v.values():
            _assert_no_float(x)
    if isinstance(v, list):
        for x in v:
            _assert_no_float(x)


class FakeDynamoResource:
    """``boto3.resource('dynamodb')`` stand-in: ``Table(name)`` and ``batch_get_item``.

    ``unprocessed_once`` returns the first request's keys (all but the first) as
    ``UnprocessedKeys`` once, to exercise the retry.
    """

    def __init__(self, tables: dict[str, FakeTable], *, unprocessed_once: bool = False):
        self.tables = tables
        self.unprocessed_once = unprocessed_once
        self.batch_calls: list[dict] = []

    def Table(self, name: str) -> FakeTable:  # noqa: N802 - boto3 name
        return self.tables[name]

    def batch_get_item(self, *, RequestItems: dict, **kwargs: Any) -> dict:
        self.batch_calls.append(RequestItems)
        out: dict[str, list] = {}
        unprocessed: dict[str, dict] = {}
        for tname, req in RequestItems.items():
            keys = req["Keys"]
            if len(keys) > 100:
                raise ValueError("Too many items requested for the BatchGetItem call")
            t = self.tables[tname]
            if t.fail:
                raise t.fail
            served = keys
            if self.unprocessed_once and len(keys) > 1:
                served, rest = keys[:1], keys[1:]
                unprocessed[tname] = {"Keys": rest}
                self.unprocessed_once = False
            out[tname] = [dict(t.items[k[t.key]]) for k in served if k[t.key] in t.items]
        return {"Responses": out, "UnprocessedKeys": unprocessed}


class FakeS3:
    """``get_object`` over a dict of (bucket, key) → JSON-able payload or bytes."""

    def __init__(self, objects: dict[tuple[str, str], Any] | None = None, fail: Exception | None = None):
        self.objects = objects or {}
        self.fail = fail
        self.calls: list[dict] = []

    def get_object(self, *, Bucket: str, Key: str, **kwargs: Any) -> dict:
        self.calls.append({"Bucket": Bucket, "Key": Key, **kwargs})
        if self.fail:
            raise self.fail
        if (Bucket, Key) not in self.objects:
            raise KeyError(f"NoSuchKey {Bucket}/{Key}")
        body = self.objects[(Bucket, Key)]
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return {"Body": io.BytesIO(raw), "ContentLength": len(raw)}
