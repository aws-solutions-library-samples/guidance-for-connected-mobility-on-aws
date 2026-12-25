# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Vehicle attributes: the resolver and the attribute routes (spec 2026-12-17-platform-core-modules, D12 and
Design § 10, interfaces.md).

Resolver: ``cms_platform_runtime.vehicle_attributes.resolve(vehicle, model, fleet, catalogue)`` returns
``{"values": {...}, "source": {...}, "catalogueVersion": str}``; an absent attribute has no key.

Routes (called through ``main_api.index.handler`` with API Gateway proxy events):
``GET /api/v1/vehicles/{id}/attributes``, ``PATCH /api/v1/vehicles/{id}/attributes`` and
``POST /api/v1/vehicle-attributes/imports``. Tables are a fake DynamoDB resource put in place of ``index.dynamodb``;
the routes must read and write through it.

The fake refuses what DynamoDB refuses and fails the test on anything it does not model:
- ``SET a.b`` or ``REMOVE a.b`` when any parent map on the path is absent: ``ValidationException``.
- One expression whose paths overlap (``attributes`` and ``attributes.fleetType``): ``ValidationException``.
- Condition expressions are parsed (``attribute_exists``, ``attribute_not_exists``, ``begins_with``, ``=``, ``<>``,
  ``NOT``, ``AND``, ``OR``, parentheses) and evaluated on the full document path. Other grammar: ``pytest.fail``.
- Which error DynamoDB returns first when both apply is not confirmed (docs/tech.md § 10), so the fake has two modes,
  ``condition_first`` and ``path_first``, and the map-creation writes run in both.
- ``get_item`` needs the exact key; ``query`` and ``scan`` evaluate key and filter conditions, so a join that ignores
  the model version or the fleet id reads the wrong row.
- ``update_item`` on a missing key creates the item, as DynamoDB does, so "never created" is asserted on item count.
- ``ValidationException`` for an unescaped reserved word used as a path segment in any expression (``RESERVED_WORDS``),
  for an ``ExpressionAttributeValues`` or ``ExpressionAttributeNames`` entry no expression uses, and for a ``SET`` or
  ``REMOVE`` section that appears twice. Keywords and reserved words are matched case-insensitively.
- ``Limit`` applies to the items read before ``FilterExpression``, as in DynamoDB; a page that leaves items unread
  returns ``LastEvaluatedKey``, and ``ExclusiveStartKey`` resumes after it.

Import route body: see ``interfaces.md`` ("Import route body"). The import writes the same names under the same rules
as PATCH, except that it never writes ``ownerType``.

Dates: the PATCH test refuses ``2025-13-01``, which is stricter than "string YYYY-MM-DD exactly" (calendar validity).
VINs are synthetic.
"""
import copy
import importlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SHARED = REPO / "shared"
sys.path.insert(0, str(SHARED / "python"))
MAIN_API = REPO / "modules" / "cms_ui" / "source" / "handlers" / "main_api"


def _drop_shadowing_modules(monkeypatch) -> None:
    """Drop cached top-level modules that share a name with a main_api module but were loaded from elsewhere.

    In a whole-directory pytest run an earlier test can import e.g. ``deployment/scripts/trip_units.py``; main_api's
    ``import trip_units`` then gets that module and ``index`` fails to import. monkeypatch puts them back afterwards.
    """
    local = {p.stem for p in MAIN_API.glob("*.py")}
    roots = (str(MAIN_API), os.path.realpath(MAIN_API))
    for name in list(sys.modules):
        if name.split(".")[0] not in local:
            continue
        path = getattr(sys.modules[name], "__file__", None) or ""
        if not (os.path.abspath(path).startswith(roots[0]) or os.path.realpath(path).startswith(roots[1])):
            monkeypatch.delitem(sys.modules, name, raising=False)

VIN = "MRSYN00000000001"
VIN_2 = "MRSYN00000000002"
UNKNOWN_VIN = "MRSYN00000000099"
BENCH_VIN = "MRBSSYN0000000001"
FLEET_ID = "fleet-syn-1"
FLEET_ID_2 = "fleet-syn-2"
MODEL_NAME = "MERIDIAN-SYN"
MODEL_VERSION = "1"  # model rows store the version as a string (data_processing_api.py writes str(...))

VEHICLES = "test-vehicles"
MODELS = "test-model-manifest"
FLEETS = "test-fleets"
ENROLLMENT = "test-fleet-enrollment"

# The resolver tests use the real catalogue from the shared contract (``load_catalogue()``), so a contract change
# that breaks a rule below fails here.


def load_resolver():
    if not (SHARED / "python").is_dir():
        pytest.fail("shared/ submodule not initialised: run make init")
    try:
        return importlib.import_module("cms_platform_runtime.vehicle_attributes")
    except ImportError as exc:
        pytest.fail(f"shared/python/cms_platform_runtime/vehicle_attributes does not import: {exc}")


def _vehicle(**fields) -> dict:
    row = {"vehicleId": VIN, "vin": VIN, "fleetId": FLEET_ID, "year": 2024,
           "modelManifestName": MODEL_NAME, "modelManifestVersion": MODEL_VERSION,
           "attributes": {"primaryUse": "commute", "fleetType": "fleet"}}
    row.update(fields)
    return row


def _model(version: str = MODEL_VERSION, **fields) -> dict:
    row = {"pk": f"MODEL#{MODEL_NAME}#{version}", "sk": f"MODEL#{MODEL_NAME}",
           "modelManifestName": MODEL_NAME, "modelManifestVersion": version,
           "bodyType": "suv", "powertrain": "EV", "ecus": [{"ecu": "TCU"}, {"ecu": "BMS"}]}
    row.update(fields)
    return row


def _fleet(fleet_id: str = FLEET_ID, **fields) -> dict:
    row = {"fleetId": fleet_id, "fleetType": "rental"}
    row.update(fields)
    return row


# Two model versions and two fleets that differ, so a join that ignores the version or the fleet id is wrong.
SEED_MODELS = [_model("1"), _model("2", bodyType="van", ecus=[{"ecu": "TCU"}, {"ecu": "ADAS"}])]
SEED_FLEETS = [_fleet(FLEET_ID), _fleet(FLEET_ID_2, fleetType="delivery")]


# --- resolver -----------------------------------------------------------------------------------------------------


def test_resolve_marks_the_source_of_each_attribute():
    va = load_resolver()
    view = va.resolve(_vehicle(plant="PLT-1", ecuHardware={"TCU": "B.2"}), _model(), _fleet(), va.load_catalogue())
    assert view["catalogueVersion"] == "1"
    assert view["values"]["plant"] == "PLT-1" and view["source"]["plant"] == "row"
    assert view["values"]["bodyType"] == "suv" and view["source"]["bodyType"] == "model"
    assert view["values"]["usage"] == "rental" and view["source"]["usage"] == "fleet"
    assert view["values"]["ownerType"] == "fleet" and view["source"]["ownerType"] == "row"
    assert view["values"]["hardwareRevision.TCU"] == "B.2"
    assert view["values"]["modelYear"] == 2024


def test_resolve_leaves_an_absent_attribute_out():
    va = load_resolver()
    view = va.resolve(_vehicle(), None, None, va.load_catalogue())
    for name in ("plant", "buildDate", "bodyType", "usage", "hardwareRevision.TCU"):
        assert name not in view["values"], name
        assert name not in view["source"], name
    assert None not in view["values"].values()


@pytest.mark.parametrize("raw, expected", [
    ("oem-owner", "customer"),
    ("company", "company"), ("cs-demo", "company"), ("test", "company"),
    ("fleet", "fleet"), ("rental", "fleet"),
    (None, None), ("", None), ("   ", None),
    ("OEM-Owner", None), (" oem-owner ", None),
])
def test_resolve_owner_type_follows_the_d12_mapping(raw, expected):
    va = load_resolver()
    attrs = {"primaryUse": "commute"}
    if raw is not None:
        attrs["fleetType"] = raw
    view = va.resolve(_vehicle(attributes=attrs), _model(), _fleet(), va.load_catalogue())
    if expected is None:
        assert "ownerType" not in view["values"]
    else:
        assert view["values"]["ownerType"] == expected


@pytest.mark.parametrize("value, kept", [("2025-03-01", True), ("2025-3-1", False), ("2025-03-01T00:00:00Z", False)])
def test_resolve_keeps_only_yyyy_mm_dd_dates(value, kept):
    va = load_resolver()
    view = va.resolve(_vehicle(buildDate=value), _model(), _fleet(), va.load_catalogue())
    assert ("buildDate" in view["values"]) is kept, view["values"]


# --- fake DynamoDB ------------------------------------------------------------------------------------------------


class FakeClientError(Exception):
    pass


def _client_error(code: str, message: str, operation: str = "UpdateItem"):
    try:
        from botocore.exceptions import ClientError
    except ImportError:  # pragma: no cover
        return FakeClientError(f"{code}: {message}")
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


_MISSING = object()


def _lookup(item: dict, path: tuple):
    node = item
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


# DynamoDB reserved words, the full list from
# https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ReservedWords.html (fetched 2026-12-22, 573 words,
# spelled as published). An unescaped one as a path segment in any expression is a ValidationException.
RESERVED_WORDS = frozenset("""
    ABORT ABSOLUTE ACTION ADD AFTER AGENT AGGREGATE ALL ALLOCATE ALTER ANALYZE AND ANY ARCHIVE ARE ARRAY AS ASC
    ASCII ASENSITIVE ASSERTION ASYMMETRIC AT ATOMIC ATTACH ATTRIBUTE AUTH AUTHORIZATION AUTHORIZE AUTO AVG BACK
    BACKUP BASE BATCH BEFORE BEGIN BETWEEN BIGINT BINARY BIT BLOB BLOCK BOOLEAN BOTH BREADTH BUCKET BULK BY BYTE
    CALL CALLED CALLING CAPACITY CASCADE CASCADED CASE CAST CATALOG CHAR CHARACTER CHECK CLASS CLOB CLOSE
    CLUSTER CLUSTERED CLUSTERING CLUSTERS COALESCE COLLATE COLLATION COLLECTION COLUMN COLUMNS COMBINE COMMENT
    COMMIT COMPACT COMPILE COMPRESS CONDITION CONFLICT CONNECT CONNECTION CONSISTENCY CONSISTENT CONSTRAINT
    CONSTRAINTS CONSTRUCTOR CONSUMED CONTINUE CONVERT COPY CORRESPONDING COUNT COUNTER CREATE CROSS CUBE CURRENT
    CURSOR CYCLE DATA DATABASE DATE DATETIME DAY DEALLOCATE DEC DECIMAL DECLARE DEFAULT DEFERRABLE DEFERRED
    DEFINE DEFINED DEFINITION DELETE DELIMITED DEPTH DEREF DESC DESCRIBE DESCRIPTOR DETACH DETERMINISTIC
    DIAGNOSTICS DIRECTORIES DISABLE DISCONNECT DISTINCT DISTRIBUTE DO DOMAIN DOUBLE DROP DUMP DURATION DYNAMIC
    EACH ELEMENT ELSE ELSEIF EMPTY ENABLE END EQUAL EQUALS ERROR ESCAPE ESCAPED EVAL EVALUATE EXCEEDED EXCEPT
    EXCEPTION EXCEPTIONS EXCLUSIVE EXEC EXECUTE EXISTS EXIT EXPLAIN EXPLODE EXPORT EXPRESSION EXTENDED EXTERNAL
    EXTRACT FAIL FALSE FAMILY FETCH FIELDS FILE FILTER FILTERING FINAL FINISH FIRST FIXED FLATTERN FLOAT FOR
    FORCE FOREIGN FORMAT FORWARD FOUND FREE FROM FULL FUNCTION FUNCTIONS GENERAL GENERATE GET GLOB GLOBAL GO
    GOTO GRANT GREATER GROUP GROUPING HANDLER HASH HAVE HAVING HEAP HIDDEN HOLD HOUR IDENTIFIED IDENTITY IF
    IGNORE IMMEDIATE IMPORT IN INCLUDING INCLUSIVE INCREMENT INCREMENTAL INDEX INDEXED INDEXES INDICATOR
    INFINITE INITIALLY INLINE INNER INNTER INOUT INPUT INSENSITIVE INSERT INSTEAD INT INTEGER INTERSECT INTERVAL
    INTO INVALIDATE IS ISOLATION ITEM ITEMS ITERATE JOIN KEY KEYS LAG LANGUAGE LARGE LAST LATERAL LEAD LEADING
    LEAVE LEFT LENGTH LESS LEVEL LIKE LIMIT LIMITED LINES LIST LOAD LOCAL LOCALTIME LOCALTIMESTAMP LOCATION
    LOCATOR LOCK LOCKS LOG LOGED LONG LOOP LOWER MAP MATCH MATERIALIZED MAX MAXLEN MEMBER MERGE METHOD METRICS
    MIN MINUS MINUTE MISSING MOD MODE MODIFIES MODIFY MODULE MONTH MULTI MULTISET NAME NAMES NATIONAL NATURAL
    NCHAR NCLOB NEW NEXT NO NONE NOT NULL NULLIF NUMBER NUMERIC OBJECT OF OFFLINE OFFSET OLD ON ONLINE ONLY
    OPAQUE OPEN OPERATOR OPTION OR ORDER ORDINALITY OTHER OTHERS OUT OUTER OUTPUT OVER OVERLAPS OVERRIDE OWNER
    PAD PARALLEL PARAMETER PARAMETERS PARTIAL PARTITION PARTITIONED PARTITIONS PATH PERCENT PERCENTILE
    PERMISSION PERMISSIONS PIPE PIPELINED PLAN POOL POSITION PRECISION PREPARE PRESERVE PRIMARY PRIOR PRIVATE
    PRIVILEGES PROCEDURE PROCESSED PROJECT PROJECTION PROPERTY PROVISIONING PUBLIC PUT QUERY QUIT QUORUM RAISE
    RANDOM RANGE RANK RAW READ READS REAL REBUILD RECORD RECURSIVE REDUCE REF REFERENCE REFERENCES REFERENCING
    REGEXP REGION REINDEX RELATIVE RELEASE REMAINDER RENAME REPEAT REPLACE REQUEST RESET RESIGNAL RESOURCE
    RESPONSE RESTORE RESTRICT RESULT RETURN RETURNING RETURNS REVERSE REVOKE RIGHT ROLE ROLES ROLLBACK ROLLUP
    ROUTINE ROW ROWS RULE RULES SAMPLE SATISFIES SAVE SAVEPOINT SCAN SCHEMA SCOPE SCROLL SEARCH SECOND SECTION
    SEGMENT SEGMENTS SELECT SELF SEMI SENSITIVE SEPARATE SEQUENCE SERIALIZABLE SESSION SET SETS SHARD SHARE
    SHARED SHORT SHOW SIGNAL SIMILAR SIZE SKEWED SMALLINT SNAPSHOT SOME SOURCE SPACE SPACES SPARSE SPECIFIC
    SPECIFICTYPE SPLIT SQL SQLCODE SQLERROR SQLEXCEPTION SQLSTATE SQLWARNING START STATE STATIC STATUS STORAGE
    STORE STORED STREAM STRING STRUCT STYLE SUB SUBMULTISET SUBPARTITION SUBSTRING SUBTYPE SUM SUPER SYMMETRIC
    SYNONYM SYSTEM TABLE TABLESAMPLE TEMP TEMPORARY TERMINATED TEXT THAN THEN THROUGHPUT TIME TIMESTAMP TIMEZONE
    TINYINT TO TOKEN TOTAL TOUCH TRAILING TRANSACTION TRANSFORM TRANSLATE TRANSLATION TREAT TRIGGER TRIM TRUE
    TRUNCATE TTL TUPLE TYPE UNDER UNDO UNION UNIQUE UNIT UNKNOWN UNLOGGED UNNEST UNPROCESSED UNSIGNED UNTIL
    UPDATE UPPER URL USAGE USE USER USERS USING UUID VACUUM VALUE VALUED VALUES VARCHAR VARIABLE VARIANCE VARINT
    VARYING VIEW VIEWS VIRTUAL VOID WAIT WHEN WHENEVER WHERE WHILE WINDOW WITH WITHIN WITHOUT WORK WRAPPED WRITE
    YEAR ZONE
""".split())


def _refuse_reserved(segment: str, operation: str) -> None:
    if segment.upper() in RESERVED_WORDS:
        raise _client_error("ValidationException", "Invalid expression: Attribute name is a reserved keyword; "
                            f"reserved keyword: {segment}", operation)


def _check_unused(names, values, expressions, operation: str) -> None:
    """DynamoDB refuses an ExpressionAttributeNames or ExpressionAttributeValues entry that no expression uses."""
    used = set()
    for expression in expressions:
        if isinstance(expression, str):
            used.update(re.findall(r"[#:][A-Za-z0-9_]+", expression))
    for kind, supplied in (("ExpressionAttributeNames", names), ("ExpressionAttributeValues", values)):
        if supplied is not None and len(supplied) == 0:
            raise _client_error("ValidationException", f"{kind} must not be empty", operation)
        unused = sorted(set(supplied or {}) - used)
        if unused:
            raise _client_error("ValidationException", f"Value provided in {kind} unused in expressions: "
                                f"keys: {{{', '.join(unused)}}}", operation)


_TOKEN = re.compile(r"\s*(?:(?P<kw>(?i:AND|OR|NOT))\b|(?P<fn>attribute_exists|attribute_not_exists|begins_with)\s*(?=\()"
                    r"|(?P<punc>[(),])|(?P<op><>|=)|(?P<value>:[A-Za-z0-9_]+)"
                    r"|(?P<path>#?[A-Za-z_][A-Za-z0-9_]*(?:\.#?[A-Za-z_][A-Za-z0-9_]*)*))")


class _Condition:
    """Parser for the condition grammar the routes may use. Anything else fails the test, never passes silently."""

    def __init__(self, text: str, names: dict, values: dict, operation: str = "UpdateItem"):
        self.names, self.values, self.operation = names, values, operation
        self.tokens, pos = [], 0
        text = text.strip()
        while pos < len(text):
            match = _TOKEN.match(text, pos)
            if not match or match.end() == pos:
                pytest.fail(f"fake table does not model condition grammar at {text[pos:]!r} in {text!r}")
            kind = match.lastgroup
            token = match.group(kind)
            self.tokens.append((kind, token.upper() if kind == "kw" else token))
            pos = match.end()
            while pos < len(text) and text[pos].isspace():
                pos += 1
        self.i = 0
        self.tree = self._or()
        if self.i != len(self.tokens):
            pytest.fail(f"fake table does not model condition grammar: trailing {self.tokens[self.i:]} in {text!r}")
        self.text = text

    def _peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else (None, None)

    def _take(self, kind, value=None):
        tok = self._peek()
        if tok[0] != kind or (value is not None and tok[1] != value):
            pytest.fail(f"fake table does not model condition grammar: expected {value or kind}, got {tok}")
        self.i += 1
        return tok[1]

    def _or(self):
        node = self._and()
        while self._peek() == ("kw", "OR"):
            self.i += 1
            node = ("or", node, self._and())
        return node

    def _and(self):
        node = self._not()
        while self._peek() == ("kw", "AND"):
            self.i += 1
            node = ("and", node, self._not())
        return node

    def _not(self):
        if self._peek() == ("kw", "NOT"):
            self.i += 1
            return ("not", self._not())
        return self._primary()

    def _primary(self):
        kind, value = self._peek()
        if (kind, value) == ("punc", "("):
            self.i += 1
            node = self._or()
            self._take("punc", ")")
            return node
        if kind == "fn":
            self.i += 1
            self._take("punc", "(")
            path = self.path(self._take("path"))
            if value == "begins_with":
                self._take("punc", ",")
                operand = self._value(self._take("value"))
                self._take("punc", ")")
                return ("begins_with", path, operand)
            self._take("punc", ")")
            return (value, path)
        if kind == "path":
            path = self.path(self._take("path"))
            op = self._take("op")
            return (op, path, self._value(self._take("value")))
        pytest.fail(f"fake table does not model condition grammar at token {(kind, value)}")

    def path(self, token: str) -> tuple:
        parts = []
        for part in token.split("."):
            if part.startswith("#"):
                if part not in self.names:
                    pytest.fail(f"expression attribute name {part} is not defined")
                part = self.names[part]
            else:
                _refuse_reserved(part, self.operation)
            parts.append(part)
        return tuple(parts)

    def _value(self, token: str):
        if token not in self.values:
            pytest.fail(f"expression attribute value {token} is not defined")
        return self.values[token]

    def paths(self, node=None) -> list:
        node = self.tree if node is None else node
        if node[0] in ("or", "and"):
            return self.paths(node[1]) + self.paths(node[2])
        if node[0] == "not":
            return self.paths(node[1])
        return [node[1]]

    def evaluate(self, item: dict, node=None) -> bool:
        node = self.tree if node is None else node
        op = node[0]
        if op == "or":
            return self.evaluate(item, node[1]) or self.evaluate(item, node[2])
        if op == "and":
            return self.evaluate(item, node[1]) and self.evaluate(item, node[2])
        if op == "not":
            return not self.evaluate(item, node[1])
        found = _lookup(item, node[1])
        if op == "attribute_exists":
            return found is not _MISSING
        if op == "attribute_not_exists":
            return found is _MISSING
        if op == "begins_with":
            return isinstance(found, str) and found.startswith(node[2])
        if op == "=":
            return found is not _MISSING and found == node[2]
        return found is _MISSING or found != node[2]  # "<>"

    def resolved_text(self) -> str:
        return re.sub(r"#[A-Za-z0-9_]+", lambda m: self.names.get(m.group(0), m.group(0)), self.text)


def _boto_condition(cond, item: dict) -> bool:
    """Evaluate a boto3 ``Key``/``Attr`` condition object; fail on an operator the fake doesn't model."""
    from boto3.dynamodb import conditions as c
    values = cond._values
    if isinstance(cond, c.And):
        return _boto_condition(values[0], item) and _boto_condition(values[1], item)
    if isinstance(cond, c.Or):
        return _boto_condition(values[0], item) or _boto_condition(values[1], item)
    if isinstance(cond, c.Not):
        return not _boto_condition(values[0], item)
    found = _lookup(item, tuple(values[0].name.split(".")))
    if isinstance(cond, c.AttributeExists):
        return found is not _MISSING
    if isinstance(cond, c.AttributeNotExists):
        return found is _MISSING
    if isinstance(cond, c.Equals):
        return found is not _MISSING and found == values[1]
    if isinstance(cond, c.NotEquals):
        return found is _MISSING or found != values[1]
    if isinstance(cond, c.BeginsWith):
        return isinstance(found, str) and found.startswith(values[1])
    if isinstance(cond, c.In):
        return found is not _MISSING and found in values[1]
    pytest.fail(f"fake table does not model boto3 condition {type(cond).__name__}")


def _boto_names(cond) -> list:
    from boto3.dynamodb import conditions as c
    if isinstance(cond, (c.And, c.Or, c.Not)):
        return [n for v in cond._values for n in _boto_names(v)]
    return [cond._values[0].name]


class FakeTable:
    """Enough of a boto3 Table for GetItem, PutItem, Query, Scan and SET/REMOVE UpdateItem, refusing like DynamoDB."""

    def __init__(self, name: str, key_fields: tuple, items=(), error_order: str = "condition_first"):
        if error_order not in ("condition_first", "path_first"):
            raise ValueError(error_order)
        self.name = name
        self.key_fields = key_fields
        self.error_order = error_order
        self.items = [copy.deepcopy(i) for i in items]
        self.updates = []  # (UpdateExpression, ConditionExpression with names resolved) per call, in order
        self.set_targets = []  # (resolved SET paths as dotted strings, resolved condition) per call, in order
        self.writes = 0

    def _check_key(self, key: dict, operation: str):
        if set(key) != set(self.key_fields):
            raise _client_error("ValidationException", "The provided key element does not match the schema",
                                operation)

    def _find(self, key: dict):
        for item in self.items:
            if all(item.get(k) == v for k, v in key.items()):
                return item
        return None

    def _condition(self, expression, names, values, operation="UpdateItem"):
        if expression is None:
            return None
        if not isinstance(expression, str):
            pytest.fail("fake table supports string ConditionExpression only")
        return _Condition(expression, names or {}, values or {}, operation)

    def _matches(self, expression, item, names, values, operation) -> bool:
        if expression is None:
            return True
        if isinstance(expression, str):
            return _Condition(expression, names or {}, values or {}, operation).evaluate(item)
        return _boto_condition(expression, item)

    def _project(self, item: dict, projection, names, operation) -> dict:
        if projection is None:
            return copy.deepcopy(item)
        if not isinstance(projection, str):
            pytest.fail("fake table supports string ProjectionExpression only")
        out = {}
        for token in projection.split(","):
            path = _Condition("attribute_exists(" + token.strip() + ")", names or {}, {}, operation).tree[1]
            if len(path) != 1:
                pytest.fail(f"fake table models top-level projections only, got {token!r}")
            if path[0] in item:
                out[path[0]] = copy.deepcopy(item[path[0]])
        return out

    def get_item(self, Key, ProjectionExpression=None, ExpressionAttributeNames=None, **kwargs):  # noqa: N803
        if kwargs.keys() - {"ConsistentRead", "ReturnConsumedCapacity"}:
            pytest.fail(f"fake get_item does not model {sorted(kwargs)}")
        _check_unused(ExpressionAttributeNames, None, [ProjectionExpression], "GetItem")
        self._check_key(Key, "GetItem")
        if ProjectionExpression is not None:
            self._project({}, ProjectionExpression, ExpressionAttributeNames, "GetItem")  # refuse before the lookup
        item = self._find(Key)
        if item is None:
            return {}
        return {"Item": self._project(item, ProjectionExpression, ExpressionAttributeNames, "GetItem")}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeNames=None,  # noqa: N803
                 ExpressionAttributeValues=None, **_):
        _check_unused(ExpressionAttributeNames, ExpressionAttributeValues, [ConditionExpression], "PutItem")
        key = {k: Item[k] for k in self.key_fields}
        existing = self._find(key)
        condition = self._condition(ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues,
                                    "PutItem")
        if condition is not None and not condition.evaluate(existing or {}):
            raise _client_error("ConditionalCheckFailedException", "The conditional request failed", "PutItem")
        self.writes += 1
        if existing is not None:
            self.items.remove(existing)
        self.items.append(copy.deepcopy(Item))
        return {}

    def _read(self, operation, key_condition, kwargs):
        allowed = {"FilterExpression", "ProjectionExpression", "ExpressionAttributeNames", "ExpressionAttributeValues",
                   "IndexName", "Select", "ExclusiveStartKey", "ConsistentRead", "Limit", "ScanIndexForward",
                   "ReturnConsumedCapacity"}
        if kwargs.keys() - allowed:
            pytest.fail(f"fake {operation} does not model {sorted(kwargs.keys() - allowed)}")
        names, values = kwargs.get("ExpressionAttributeNames"), kwargs.get("ExpressionAttributeValues")
        op = "Query" if operation == "query" else "Scan"
        _check_unused(names, values, [key_condition, kwargs.get("FilterExpression"),
                                      kwargs.get("ProjectionExpression")], op)
        for expression in (key_condition, kwargs.get("FilterExpression")):
            if isinstance(expression, str):
                _Condition(expression, names or {}, values or {}, op)  # parse, refusing reserved words
        if kwargs.get("ProjectionExpression") is not None:
            self._project({}, kwargs["ProjectionExpression"], names, op)
        # Limit counts the items read (after the key condition, before the filter), as DynamoDB does.
        read = [i for i in self.items if self._matches(key_condition, i, names, values, op)]
        start = kwargs.get("ExclusiveStartKey")
        if start:
            at = [n for n, i in enumerate(read) if all(i.get(k) == v for k, v in start.items())]
            if not at:
                pytest.fail(f"fake {operation}: ExclusiveStartKey {start} is not a key this fake returned")
            read = read[at[0] + 1:]
        limit = kwargs.get("Limit")
        if limit is not None and limit < 1:
            raise _client_error("ValidationException", "1 validation error detected: Value at 'limit' failed to "
                                "satisfy constraint: Member must have value greater than or equal to 1", op)
        page = read[:limit] if limit else read
        rows = [i for i in page if self._matches(kwargs.get("FilterExpression"), i, names, values, op)]
        out = {"Count": len(rows), "ScannedCount": len(page)}
        if len(page) < len(read):
            out["LastEvaluatedKey"] = {k: copy.deepcopy(page[-1][k]) for k in self.key_fields if k in page[-1]}
        if kwargs.get("Select") != "COUNT":
            out["Items"] = [self._project(i, kwargs.get("ProjectionExpression"), names, op) for i in rows]
        return out

    def query(self, KeyConditionExpression=None, **kwargs):  # noqa: N803
        if KeyConditionExpression is None:
            raise _client_error("ValidationException", "Query requires a KeyConditionExpression", "Query")
        if not kwargs.get("IndexName"):
            if isinstance(KeyConditionExpression, str):
                cond = _Condition(KeyConditionExpression, kwargs.get("ExpressionAttributeNames") or {},
                                  kwargs.get("ExpressionAttributeValues") or {}, "Query")
                referenced = [p[0] for p in cond.paths()]
            else:
                referenced = _boto_names(KeyConditionExpression)
            if self.key_fields[0] not in referenced:
                raise _client_error("ValidationException", "Query condition missed key schema element", "Query")
        return self._read("query", KeyConditionExpression, kwargs)

    def scan(self, **kwargs):
        return self._read("scan", None, kwargs)

    def update_item(self, Key, UpdateExpression, ConditionExpression=None,  # noqa: N803
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None, **_):
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        if not isinstance(UpdateExpression, str):
            pytest.fail("fake table supports string UpdateExpression only")
        _check_unused(ExpressionAttributeNames, ExpressionAttributeValues, [UpdateExpression, ConditionExpression],
                      "UpdateItem")
        self._check_key(Key, "UpdateItem")
        condition = self._condition(ConditionExpression, names, values)
        resolved_condition = condition.resolved_text() if condition else None

        # Section keywords are case-insensitive; a keyword inside a path or placeholder (``a.set``, ``#set``, ``:set``)
        # is not a section.
        clauses = re.split(r"(?<![\w#.:])(SET|REMOVE|ADD|DELETE)(?![\w.])", UpdateExpression, flags=re.IGNORECASE)
        if clauses[0].strip():
            pytest.fail(f"fake table cannot parse UpdateExpression {UpdateExpression!r}")
        sections = [c.upper() for c in clauses[1::2]]
        for keyword in set(sections):
            if sections.count(keyword) > 1:
                raise _client_error("ValidationException", f"Invalid UpdateExpression: The \"{keyword}\" section "
                                    "can only be used once in an update expression")
        sets, removes = [], []
        for i in range(1, len(clauses), 2):
            keyword = clauses[i].upper()
            if keyword in ("ADD", "DELETE"):
                pytest.fail(f"fake table does not model {keyword} in {UpdateExpression!r}")
            for part in (p.strip() for p in clauses[i + 1].split(",")):
                if not part:
                    pytest.fail(f"fake table cannot parse UpdateExpression {UpdateExpression!r}")
                if keyword == "SET":
                    match = re.fullmatch(r"(#?[\w#.]+)\s*=\s*(:\w+)", part)
                    if not match:
                        pytest.fail(f"fake table models only 'path = :value' in SET, got {part!r}")
                    sets.append((self._path(match.group(1), names), match.group(2)))
                else:
                    removes.append(self._path(part, names))
        self.updates.append((UpdateExpression, resolved_condition))
        targets = [p for p, _ in sets] + removes
        self.set_targets.append(([".".join(p) for p, _ in sets], resolved_condition))

        item = self._find(Key)
        current = copy.deepcopy(item) if item is not None else {}

        def check_condition():
            if condition is not None and not condition.evaluate(current):
                raise _client_error("ConditionalCheckFailedException", "The conditional request failed")

        def check_paths():
            for a in range(len(targets)):
                for b in range(a + 1, len(targets)):
                    short, long_ = sorted((targets[a], targets[b]), key=len)
                    if long_[:len(short)] == short:
                        raise _client_error("ValidationException", "Invalid UpdateExpression: Two document paths "
                                            "overlap with each other")
            for target in targets:
                if len(target) > 1 and not isinstance(_lookup(current, target[:-1]), dict):
                    raise _client_error("ValidationException",
                                        "The document path provided in the update expression is invalid for update")

        if self.error_order == "condition_first":
            check_condition()
            check_paths()
        else:
            check_paths()
            check_condition()

        for path, token in sets:
            if token not in values:
                pytest.fail(f"expression attribute value {token} is not defined")
            node = current
            for part in path[:-1]:
                node = node[part]
            node[path[-1]] = copy.deepcopy(values[token])
        for path in removes:
            node = _lookup(current, path[:-1]) if len(path) > 1 else current
            node.pop(path[-1], None)
        current.update(Key)
        self.writes += 1
        if item is not None:
            self.items.remove(item)
        self.items.append(current)
        return {"Attributes": copy.deepcopy(current)}

    @staticmethod
    def _path(token: str, names: dict) -> tuple:
        parts = []
        for part in token.strip().split("."):
            if part.startswith("#"):
                if part not in names:
                    pytest.fail(f"expression attribute name {part} is not defined")
                part = names[part]
            elif not re.fullmatch(r"[A-Za-z_]\w*", part):
                pytest.fail(f"fake table does not model path segment {part!r}")
            else:
                _refuse_reserved(part, "UpdateItem")
            parts.append(part)
        return tuple(parts)


class FakeResource:
    def __init__(self, tables: dict):
        self.tables = tables

    def Table(self, name):  # noqa: N802 - boto3 name
        if name not in self.tables:
            self.tables[name] = FakeTable(name, ("id",))
        return self.tables[name]


@pytest.fixture(params=["condition_first", "path_first"])
def error_order(request):
    """DynamoDB's error order for a write that fails both the condition and the path check is not confirmed."""
    return request.param


@pytest.fixture
def api(monkeypatch):
    for key, value in {
        "AWS_REGION": "us-west-2",
        "AWS_DEFAULT_REGION": "us-west-2",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9",  # any real AWS call fails fast instead of reaching an account
        "REDIS_ENDPOINT": "",
        "DEPLOYMENT_STAGE": "test",
        "VEHICLES_TABLE_NAME": VEHICLES,
        "MODEL_MANIFEST_TABLE_NAME": MODELS,
        "FLEETS_TABLE_NAME": FLEETS,
        "FLEET_ENROLLMENT_TABLE_NAME": ENROLLMENT,
        "SAFETY_EVENTS_TABLE_NAME": "test-safety-events",
        "DASHBOARD_METRICS_CACHE_TABLE": "test-dashboard-metrics",
        "DRIVERS_TABLE_NAME": "test-drivers",
        "SERVICE_HISTORY_TABLE_NAME": "test-service-history",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ROUTE_OWNER", raising=False)
    monkeypatch.syspath_prepend(str(MAIN_API))
    _drop_shadowing_modules(monkeypatch)
    try:
        index = importlib.import_module("index")
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"main_api/index.py does not import: {type(exc).__name__}: {exc}")

    def make(vehicles, error_order: str = "condition_first"):
        # Enrollment rows let the existing fleet-operator scope check (get_allowed_vehicle_ids) see each car.
        enrollments = [{"PK": f"FLEET#{v['fleetId']}", "SK": f"VEHICLE#{v['vehicleId']}", "vehicleId": v["vehicleId"]}
                       for v in vehicles if v.get("fleetId")]
        resource = FakeResource({
            VEHICLES: FakeTable(VEHICLES, ("vehicleId",), vehicles, error_order),
            MODELS: FakeTable(MODELS, ("pk", "sk"), SEED_MODELS, error_order),
            FLEETS: FakeTable(FLEETS, ("fleetId",), SEED_FLEETS, error_order),
            ENROLLMENT: FakeTable(ENROLLMENT, ("PK", "SK"), enrollments, error_order),
        })
        monkeypatch.setattr(index, "dynamodb", resource, raising=False)
        return index, resource.tables[VEHICLES]

    return make


def _invoke(index, method: str, path: str, body=None, groups: str = "platform-admin",
            fleet_ids: str = f"{FLEET_ID},{FLEET_ID_2}", query=None) -> dict:
    event = {
        "httpMethod": method,
        "path": path,
        "resource": "/{proxy+}",
        "headers": {"Content-Type": "application/json"},
        "queryStringParameters": query,
        "pathParameters": {"proxy": path.lstrip("/")},
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": {"cognito:groups": groups, "email": "syn@example.com",
                                                   "custom:fleetIds": fleet_ids}}},
    }
    return index.handler(event, None)


def _call(index, method: str, vin: str, body=None, groups: str = "platform-admin", **kw) -> dict:
    response = _invoke(index, method, f"/api/v1/vehicles/{vin}/attributes", body, groups, **kw)
    if response.get("statusCode") == 404:
        pytest.fail(f"{method} /api/v1/vehicles/{{id}}/attributes answered 404: route not built yet")
    return response


def _import(index, body, groups: str = "platform-admin") -> dict:
    response = _invoke(index, "POST", "/api/v1/vehicle-attributes/imports", body, groups)
    if response.get("statusCode") == 404:
        pytest.fail("POST /api/v1/vehicle-attributes/imports answered 404: route not built yet")
    return response


# Self-tests for the fake's DynamoDB refusals (green now; they keep the fake honest for G3).
def _validation_error(call) -> str:
    with pytest.raises(Exception) as caught:
        call()
    error = getattr(caught.value, "response", {}).get("Error", {})
    assert error.get("Code") == "ValidationException", caught.value
    return error.get("Message", "")


@pytest.mark.parametrize("kind", ["ExpressionAttributeValues", "ExpressionAttributeNames"])
def test_fake_refuses_an_empty_expression_map(kind):
    table = FakeTable(VEHICLES, ("vehicleId",), [_vehicle(plant="PLT-1")])
    message = _validation_error(lambda: table.update_item(Key={"vehicleId": VIN}, UpdateExpression="REMOVE plant",
                                                          **{kind: {}}))
    assert "must not be empty" in message and kind in message
    assert _row(table)["plant"] == "PLT-1"


@pytest.mark.parametrize("limit", [0, -1])
def test_fake_refuses_a_limit_below_one(limit):
    table = FakeTable(VEHICLES, ("vehicleId",), [_vehicle()])
    _validation_error(lambda: table.scan(Limit=limit))


@pytest.mark.parametrize("placeholder", [":set", ":remove", ":add", ":delete"])
def test_fake_reads_a_keyword_named_value_placeholder_as_a_value(placeholder):
    table = FakeTable(VEHICLES, ("vehicleId",), [_vehicle()])
    table.update_item(Key={"vehicleId": VIN}, UpdateExpression=f"SET plant = {placeholder}",
                      ExpressionAttributeValues={placeholder: "PLT-9"})
    assert _row(table)["plant"] == "PLT-9"


def _row(table: FakeTable, vin: str = VIN) -> dict:
    return table._find({"vehicleId": vin})


def _refused(response) -> bool:
    return 400 <= response.get("statusCode", 0) < 500


def _whole_map_sets(table: FakeTable, name: str = "attributes") -> list:
    """Update calls that SET a whole map (only allowed with attribute_not_exists on that map)."""
    return [(targets, condition) for targets, condition in table.set_targets
            if name in targets and f"attribute_not_exists({name})" not in (condition or "").replace(" ", "")]


# --- GET -----------------------------------------------------------------------------------------------------------


def test_get_returns_the_resolved_view(api):
    index, _ = api([_vehicle(plant="PLT-1")])
    response = _call(index, "GET", VIN)
    assert response["statusCode"] == 200, response
    body = json.loads(response["body"])
    assert body["values"]["plant"] == "PLT-1" and body["source"]["plant"] == "row"
    assert body["values"]["bodyType"] == "suv" and body["source"]["bodyType"] == "model"
    assert body["values"]["usage"] == "rental" and body["source"]["usage"] == "fleet"
    assert "buildDate" not in body["values"]
    assert body["catalogueVersion"]


def test_get_joins_the_cars_model_version_and_fleet(api):
    index, _ = api([_vehicle(modelManifestVersion="2", fleetId=FLEET_ID_2)])
    response = _call(index, "GET", VIN)
    assert response["statusCode"] == 200, response
    values = json.loads(response["body"])["values"]
    assert values["bodyType"] == "van", values  # version 2, not version 1's "suv"
    assert values["usage"] == "delivery", values  # fleet-syn-2, not fleet-syn-1's "rental"


# A viewer beside platform-admin only loses writes; the admin read tier is unchanged (decisions 2026-12-22 12:53Z).
@pytest.mark.parametrize("groups", ["platform-admin", "platform-admin,fleet-viewer"])
def test_get_shows_owner_attributes_to_platform_admin(api, groups):
    index, _ = api([_vehicle(inServiceDate="2025-01-15")])
    response = _call(index, "GET", VIN, groups=groups)
    assert response["statusCode"] == 200, response
    values = json.loads(response["body"])["values"]
    assert values["ownerType"] == "fleet" and values["inServiceDate"] == "2025-01-15", values


# Owner attributes are platform-admin only (spec question 10). fleet-viewer is an unscoped reader in main_api
# (has_unscoped_access), so a route gating on has_unscoped_access instead of platform-admin fails here.
NON_ADMIN_GROUPS = ["fleet-operator", "fleet-viewer", "fleet-guest", "agent", ""]


@pytest.mark.parametrize("groups", NON_ADMIN_GROUPS, ids=[g or "no-groups" for g in NON_ADMIN_GROUPS])
def test_get_hides_owner_attributes_from_non_admins(api, groups):
    # The route applies the vehicle detail route's scope (index.py _va_deny_out_of_scope): fleet-viewer is unscoped,
    # every other caller reads the cars enrolled in its custom:fleetIds. _invoke's claims name FLEET_ID and the
    # fixture enrolls VIN there, so every group here, groupless included, reads the car: 200, never 403.
    index, _ = api([_vehicle(inServiceDate="2025-01-15",
                             attributes={"primaryUse": "commute", "fleetType": "oem-owner"})])
    response = _call(index, "GET", VIN, groups=groups)
    assert response["statusCode"] == 200, response
    text = response.get("body") or ""
    for leak in ("ownerType", "inServiceDate", "2025-01-15", "fleetType", "customer", "oem-owner"):
        assert leak not in text, (leak, text)
    assert json.loads(text)["values"]["bodyType"] == "suv", text  # the car's other attributes are served


# PUT /api/v1/vehicles/{id} returns the ALL_NEW row; fleet-operator is the one non-admin group allowed to write.
@pytest.mark.parametrize("groups, kept", [("fleet-operator", False), ("platform-admin", True)])
def test_put_vehicle_response_strips_owner_attributes_for_non_admins(api, groups, kept):
    index, _ = api([_vehicle(inServiceDate="2025-01-15", startingFacts={"inServiceDate": "2025-01-15"},
                             attributes={"primaryUse": "commute", "fleetType": "oem-owner"})])
    response = _invoke(index, "PUT", f"/api/v1/vehicles/{VIN}", {"color": "red"}, groups=groups)
    assert response["statusCode"] == 200, response
    vehicle = json.loads(response["body"])["vehicle"]
    assert vehicle["color"] == "red", vehicle
    assert ("primaryUse" in vehicle["attributes"]) is kept, vehicle  # not a key the fleet console reads
    assert ("inServiceDate" in vehicle) is kept, vehicle
    assert ("inServiceDate" in vehicle["startingFacts"]) is kept, vehicle
    assert ("fleetType" in vehicle["attributes"]) is kept, vehicle


# Question 10 holds for every main_api route that returns a vehicle row, not only the attribute route: today the
# vehicle detail and list routes return the whole row (the per-car attributes map, whose raw fleetType carries the
# owner marker, e.g. `oem-owner` for a privately owned car, and inServiceDate top-level or under startingFacts).
# The UI reads neither field from them. Both an owner car and a fleet car are seeded, so a strip applied only to
# owner cars fails. issues/2026-12-22-vehicle-routes-return-owner-attributes.
# The same fact also sits under the aliases purchaseDate and in_service_date, and the owner persona car carries
# attributes.primaryUse = "personal" (a private-owner marker) and two owner-financial fields
# (seed_driver_users.py, security-review-p464-g3-b-cycle1 W1).
OWNER_ALIASES = {"purchaseDate": "2025-01-16", "in_service_date": "2025-01-17", "purchasePrice": 41234,
                 "annualInsurancePremium": 1789}
OWNER_LEAKS = ("inServiceDate", "2025-01-15", "purchaseDate", "2025-01-16", "in_service_date", "2025-01-17",
               "purchasePrice", "41234", "annualInsurancePremium", "1789", "primaryUse", '"personal"')
OWNER_ROWS = {
    "owner-car": (dict(OWNER_ALIASES, inServiceDate="2025-01-15",
                       startingFacts=dict(OWNER_ALIASES, inServiceDate="2025-01-15"),
                       attributes={"primaryUse": "personal", "fleetType": "oem-owner", "make": "Meridian"}),
                  ('"oem-owner"', '"customer"')),
    "fleet-car": (dict(OWNER_ALIASES, inServiceDate="2025-01-15",
                       startingFacts=dict(OWNER_ALIASES, inServiceDate="2025-01-15"),
                       attributes={"primaryUse": "commute", "fleetType": "fleet", "make": "Meridian"}), ()),
}


def _vehicle_dicts(body: dict) -> list:
    if isinstance(body.get("vehicle"), dict):
        return [body["vehicle"]]
    return [v for v in body.get("vehicles") or [] if isinstance(v, dict)]


@pytest.mark.parametrize("car", sorted(OWNER_ROWS))
@pytest.mark.parametrize("path", [f"/api/v1/vehicles/{VIN}", "/api/v1/vehicles"], ids=["detail", "list"])
@pytest.mark.parametrize("groups", NON_ADMIN_GROUPS, ids=[g or "no-groups" for g in NON_ADMIN_GROUPS])
def test_vehicle_routes_return_no_owner_attributes_to_non_admins(api, groups, path, car):
    seed, banned_values = OWNER_ROWS[car]
    index, _ = api([_vehicle(**copy.deepcopy(seed))])
    response = _invoke(index, "GET", path, groups=groups)
    text = response.get("body") or ""
    for leak in OWNER_LEAKS + banned_values:
        assert leak not in text, (leak, response.get("statusCode"), text[:400])
    if response.get("statusCode") == 200:
        for vehicle in _vehicle_dicts(json.loads(text)):
            # The fleet's own fleetType (its usage) may appear top-level; the per-car raw marker may not.
            assert "fleetType" not in (vehicle.get("attributes") or {}), vehicle.get("attributes")
    if groups in ("fleet-operator", "fleet-viewer"):
        assert response.get("statusCode") == 200 and VIN in text, response  # the car is still served
        assert _vehicle_dicts(json.loads(text)), "response shape changed: no vehicle objects to check"
        for vehicle in _vehicle_dicts(json.loads(text)):
            assert vehicle["attributes"] == {"make": "Meridian"}, vehicle  # the console's keys are still served


@pytest.mark.parametrize("car", sorted(OWNER_ROWS))
@pytest.mark.parametrize("path", [f"/api/v1/vehicles/{VIN}", "/api/v1/vehicles"], ids=["detail", "list"])
def test_vehicle_routes_return_owner_attributes_to_platform_admin(api, path, car):
    seed, _ = OWNER_ROWS[car]
    index, _ = api([_vehicle(**copy.deepcopy(seed))])
    response = _invoke(index, "GET", path, groups="platform-admin")
    assert response["statusCode"] == 200, response
    (vehicle,) = [v for v in _vehicle_dicts(json.loads(response["body"])) if v.get("vehicleId") == VIN]
    for field in ("inServiceDate",) + tuple(OWNER_ALIASES):
        assert field in vehicle and field in vehicle["startingFacts"], (field, vehicle)
    assert vehicle["attributes"]["primaryUse"] == seed["attributes"]["primaryUse"], vehicle
    assert vehicle["attributes"]["fleetType"] == seed["attributes"]["fleetType"], vehicle


# Suggestion 1: the list route must not order cars by a field the strip removes. Outside platform-admin such a
# sortBy falls back to the default createdAt sort. Each stripped key orders the three cars A, C, B (desc); createdAt
# orders them C, B, A.
SORT_CARS = [("MRSYN0000000000A", "2025-01-01", "2024-12-01", 300, "zz"),
             ("MRSYN0000000000B", "2025-02-01", "2024-10-01", 100, "aa"),
             ("MRSYN0000000000C", "2025-03-01", "2024-11-01", 200, "mm")]
OWNER_SORT_KEYS = ["inServiceDate", "purchaseDate", "in_service_date", "purchasePrice", "annualInsurancePremium",
                   "attributes", "startingFacts"]


def _sort_rows() -> list:
    return [_vehicle(vehicleId=vin, vin=vin, createdAt=created, inServiceDate=day, purchaseDate=day,
                     in_service_date=day, purchasePrice=price, annualInsurancePremium=price,
                     startingFacts={"inServiceDate": day}, attributes={"primaryUse": use})
            for vin, created, day, price, use in SORT_CARS]


def _list_order(index, groups: str, sort_by: str) -> list:
    response = _invoke(index, "GET", "/api/v1/vehicles", groups=groups,
                       query={"sortBy": sort_by, "sortOrder": "desc", "limit": "10"})
    assert response["statusCode"] == 200, response
    return [v["vehicleId"] for v in json.loads(response["body"])["vehicles"]]


@pytest.mark.parametrize("sort_by", OWNER_SORT_KEYS)
@pytest.mark.parametrize("groups", ["fleet-viewer", "fleet-operator"])
def test_vehicle_list_refuses_to_sort_non_admins_on_owner_fields(api, groups, sort_by):
    index, _ = api(_sort_rows())
    assert _list_order(index, groups, sort_by) == [c[0] for c in reversed(SORT_CARS)]  # createdAt desc


@pytest.mark.parametrize("sort_by", OWNER_SORT_KEYS)
def test_vehicle_list_sorts_platform_admin_on_owner_fields(api, sort_by):
    index, _ = api(_sort_rows())
    vins = [c[0] for c in SORT_CARS]
    assert _list_order(index, "platform-admin", sort_by) == [vins[0], vins[2], vins[1]]


# Design § 10: the GET is for readers of the vehicle today, so the existing fleet scope applies to the new route.
@pytest.mark.parametrize("groups, fleet_ids", [("fleet-operator", FLEET_ID), ("fleet-guest", FLEET_ID),
                                               ("fleet-operator", ""), ("fleet-guest", ""), ("agent", FLEET_ID),
                                               # an operator who is also a viewer is a scoped operator in main_api
                                               ("fleet-operator,fleet-viewer", FLEET_ID)])
def test_get_refuses_a_car_outside_the_callers_fleets(api, groups, fleet_ids):
    index, _ = api([_vehicle(fleetId=FLEET_ID_2, plant="PLT-7")])
    response = _invoke(index, "GET", f"/api/v1/vehicles/{VIN}/attributes", groups=groups, fleet_ids=fleet_ids)
    assert response.get("statusCode") in (403, 404), response
    assert "PLT-7" not in (response.get("body") or "") and '"values"' not in (response.get("body") or ""), response


def test_get_serves_an_unscoped_viewer_without_owner_attributes(api):
    index, _ = api([_vehicle(fleetId=FLEET_ID_2, plant="PLT-7", inServiceDate="2025-01-15")])
    response = _call(index, "GET", VIN, groups="fleet-viewer", fleet_ids="")
    assert response["statusCode"] == 200, response
    assert json.loads(response["body"])["values"]["plant"] == "PLT-7"
    assert "ownerType" not in response["body"] and "inServiceDate" not in response["body"], response


# --- PATCH: ownerType limits ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("start, target", [("fleet", "company"), ("company", "fleet"), (None, "fleet"),
                                           ("", "company")])
def test_patch_may_set_owner_type_fleet_or_company(api, start, target):
    attrs = {"primaryUse": "commute"}
    if start is not None:
        attrs["fleetType"] = start
    index, table = api([_vehicle(attributes=attrs)])
    response = _call(index, "PATCH", VIN, {"ownerType": target})
    assert response["statusCode"] == 200, response
    assert _row(table)["attributes"]["fleetType"] == target


@pytest.mark.parametrize("target", ["customer", "oem-owner", "OEM-Owner", "rental", "cs-demo", "owner-unknown-xyz"])
def test_patch_writes_only_fleet_or_company_as_owner_type(api, target):
    index, table = api([_vehicle()])
    assert _refused(_call(index, "PATCH", VIN, {"ownerType": target}))
    assert _row(table)["attributes"]["fleetType"] == "fleet" and table.writes == 0


def test_patch_refuses_clearing_owner_type(api):
    index, table = api([_vehicle()])
    assert _refused(_call(index, "PATCH", VIN, {"ownerType": None}))
    assert _row(table)["attributes"]["fleetType"] == "fleet" and table.writes == 0


@pytest.mark.parametrize("target", ["fleet", "company"])
def test_patch_refuses_moving_a_car_off_customer(api, target):
    index, table = api([_vehicle(attributes={"primaryUse": "commute", "fleetType": "oem-owner"})])
    assert _refused(_call(index, "PATCH", VIN, {"ownerType": target}))
    assert _row(table)["attributes"]["fleetType"] == "oem-owner" and table.writes == 0


def test_patch_refuses_an_ambiguous_raw_owner_value(api):
    index, table = api([_vehicle(attributes={"primaryUse": "commute", "fleetType": "OEM-Owner"})])
    assert _refused(_call(index, "PATCH", VIN, {"ownerType": "fleet"}))
    assert table.writes == 0


@pytest.mark.parametrize("raw, target", [("cs-demo", "company"), ("rental", "fleet")])
def test_patch_writing_the_value_a_car_reads_is_a_no_op(api, raw, target):
    index, table = api([_vehicle(attributes={"primaryUse": "commute", "fleetType": raw})])
    assert _call(index, "PATCH", VIN, {"ownerType": target})["statusCode"] == 200
    assert _row(table)["attributes"]["fleetType"] == raw


# --- PATCH: path-only writes ---------------------------------------------------------------------------------------


def test_patch_writes_paths_and_keeps_primary_use(api):
    index, table = api([_vehicle(attributes={"primaryUse": "commute", "operationalCity": "Austin",
                                             "fleetType": "fleet"})])
    response = _call(index, "PATCH", VIN, {"ownerType": "company", "plant": "PLT-9"})
    assert response["statusCode"] == 200, response
    row = _row(table)
    assert row["attributes"] == {"primaryUse": "commute", "operationalCity": "Austin", "fleetType": "company"}
    assert row["plant"] == "PLT-9"
    assert len(table.updates) == 1, f"expected one UpdateItem, got {table.updates}"
    assert not _whole_map_sets(table), table.updates


def test_patch_creates_the_map_in_two_steps_when_absent(api, error_order):
    vehicle = _vehicle()
    del vehicle["attributes"]
    index, table = api([vehicle], error_order)
    response = _call(index, "PATCH", VIN, {"ownerType": "fleet"})
    assert response["statusCode"] == 200, response
    assert _row(table)["attributes"] == {"fleetType": "fleet"}
    first_targets, first_condition = table.set_targets[0]
    last_targets, last_condition = table.set_targets[-1]
    assert "attributes.fleetType" in first_targets and "attribute_exists(attributes)" in (
        first_condition or "").replace(" ", ""), table.set_targets
    assert "attributes" in last_targets and "attribute_not_exists(attributes)" in (
        last_condition or "").replace(" ", ""), table.set_targets
    assert not _whole_map_sets(table), table.set_targets


# A car deleted between the route's read and its write must not come back as a stub row: every UpdateItem the
# routes send carries attribute_exists(vehicleId).
def _all_updates_need_the_row(table) -> None:
    assert table.updates, "no UpdateItem sent"
    for expression, condition in table.updates:
        assert "attribute_exists(vehicleId)" in (condition or "").replace(" ", ""), (expression, condition)


def test_patch_writes_only_to_an_existing_row(api):
    index, table = api([_vehicle(attributes={"primaryUse": "commute", "fleetType": "fleet"})])
    assert _call(index, "PATCH", VIN, {"ownerType": "company", "plant": "PLT-9", "market": None})["statusCode"] == 200
    _all_updates_need_the_row(table)


def test_patch_two_step_map_creation_writes_only_to_an_existing_row(api, error_order):
    vehicle = _vehicle()
    del vehicle["attributes"]
    index, table = api([vehicle], error_order)
    assert _call(index, "PATCH", VIN, {"ownerType": "fleet"})["statusCode"] == 200
    _all_updates_need_the_row(table)


def test_import_writes_only_to_an_existing_row(api):
    index, table = api([_vehicle(), _vehicle(vehicleId=VIN_2, vin=VIN_2)])
    response = _import(index, {"rows": [{"vin": VIN, "attributes": {"plant": "PLT-2"}},
                                        {"vin": VIN_2, "attributes": {"market": "DE"}}], "dryRun": False})
    assert response["statusCode"] == 200, response
    _all_updates_need_the_row(table)


def test_patch_null_removes_a_build_attribute(api):
    index, table = api([_vehicle(plant="PLT-1")])
    assert _call(index, "PATCH", VIN, {"plant": None})["statusCode"] == 200
    assert "plant" not in _row(table)
    assert "REMOVE" in table.updates[-1][0]


# Only per-car build and operational names may be written. Every other name, including whole maps, identity names,
# model- and fleet-owned names and names outside the catalogue, is refused before any write.
REFUSED_NAMES = [
    ("attributes", {"primaryUse": "x"}), ("ecuHardware", {"TCU": "B.1"}), ("vehicleId", "MRSYN00000000077"),
    ("vin", "MRSYN00000000077"), ("make", "Meridian"), ("model", "Other"), ("modelYear", 2023),
    ("batteryCapacityKwh", 80), ("trims", {"LR": {"batteryCapacityKwh": 80}}), ("bodyType", "van"),
    ("powertrain", "EV"), ("usage", "rental"), ("silBench", True), ("notInTheCatalogue", "x"),
    # Raw storage paths and malformed hardwareRevision names: a route that maps dotted names onto storage paths
    # must not reach the owner marker or the ECU map around the D12 limits.
    ("attributes.fleetType", "customer"), ("attributes.primaryUse", "x"), ("ecuHardware.TCU", "B.1"),
    ("fleetType", "fleet"), ("hardwareRevision", "B.1"), ("hardwareRevision.TCU.x", "B.1"), ("hardwareRevision.", "B.1"),
]


@pytest.mark.parametrize("name, value", REFUSED_NAMES, ids=[n for n, _ in REFUSED_NAMES])
def test_patch_writes_only_catalogue_build_and_operational_names(api, name, value):
    index, table = api([_vehicle(ecuHardware={"BMS": "A.1"})])
    before = copy.deepcopy(_row(table))
    assert _refused(_call(index, "PATCH", VIN, {name: value}))
    assert table.writes == 0 and _row(table) == before


# fleet-viewer stays read-only even alongside platform-admin (main_api's is_read_only), so that pair is refused too.
WRITE_REFUSED_GROUPS = NON_ADMIN_GROUPS + ["platform-admin,fleet-viewer"]


@pytest.mark.parametrize("groups", WRITE_REFUSED_GROUPS, ids=[g or "no-groups" for g in WRITE_REFUSED_GROUPS])
def test_patch_requires_platform_admin(api, groups):
    index, table = api([_vehicle()])
    response = _call(index, "PATCH", VIN, {"plant": "PLT-1"}, groups=groups)
    assert response["statusCode"] == 403, response
    assert table.writes == 0


def test_patch_on_an_unknown_vin_is_404_and_creates_no_row(api):
    index, table = api([_vehicle()])
    assert _call(index, "PATCH", VIN, {"plant": "PLT-1"})["statusCode"] == 200  # the route exists
    response = _invoke(index, "PATCH", f"/api/v1/vehicles/{UNKNOWN_VIN}/attributes", {"plant": "PLT-1"})
    assert response["statusCode"] == 404 and UNKNOWN_VIN in (response.get("body") or ""), response
    assert _row(table, UNKNOWN_VIN) is None and len(table.items) == 1


# --- PATCH: hardwareRevision.<ECU> ---------------------------------------------------------------------------------


@pytest.mark.parametrize("existing", [None, {"BMS": "A.1"}], ids=["no-map", "map"])
def test_patch_writes_hardware_revision_by_path(api, error_order, existing):
    vehicle = _vehicle() if existing is None else _vehicle(ecuHardware=dict(existing))
    index, table = api([vehicle], error_order)
    response = _call(index, "PATCH", VIN, {"hardwareRevision.TCU": "B.3"})
    assert response["statusCode"] == 200, response
    assert _row(table)["ecuHardware"] == {**(existing or {}), "TCU": "B.3"}
    assert "hardwareRevision.TCU" not in _row(table) and "ecuHardware.TCU" not in _row(table)
    assert not _whole_map_sets(table, "ecuHardware"), table.set_targets
    assert _row(table)["attributes"] == {"primaryUse": "commute", "fleetType": "fleet"}


@pytest.mark.parametrize("version, name", [("1", "hardwareRevision.XYZ"), ("1", "hardwareRevision.ADAS"),
                                           ("2", "hardwareRevision.BMS")])
def test_patch_refuses_an_ecu_not_in_the_cars_model_version(api, version, name):
    index, table = api([_vehicle(modelManifestVersion=version)])
    before = copy.deepcopy(_row(table))
    assert _refused(_call(index, "PATCH", VIN, {name: "B.3"}))
    assert table.writes == 0 and _row(table) == before


@pytest.mark.parametrize("value", ["B 3", "B/3", "x" * 33, "", 3])
def test_patch_refuses_a_hardware_revision_outside_the_family_pattern(api, value):
    index, table = api([_vehicle()])
    assert _refused(_call(index, "PATCH", VIN, {"hardwareRevision.TCU": value}))
    assert table.writes == 0


# --- PATCH: bench rows ---------------------------------------------------------------------------------------------


def test_patch_refuses_a_bench_vin(api):
    bench = _vehicle(vehicleId=BENCH_VIN, vin=BENCH_VIN)
    index, table = api([bench])
    assert _refused(_call(index, "PATCH", BENCH_VIN, {"plant": "PLT-1"}))
    assert table.writes == 0 and "plant" not in _row(table, BENCH_VIN)


def test_patch_refuses_a_row_marked_sil_bench(api):
    index, table = api([_vehicle(silBench=True)])
    assert _refused(_call(index, "PATCH", VIN, {"plant": "PLT-1"}))
    assert table.writes == 0


# --- PATCH: types --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["2025-3-1", "2025-03-01T00:00:00Z", "03/01/2025", "2025-13-01"])
def test_patch_refuses_any_date_but_yyyy_mm_dd(api, value):
    index, table = api([_vehicle()])
    assert _refused(_call(index, "PATCH", VIN, {"buildDate": value}))
    assert table.writes == 0


def test_patch_accepts_a_yyyy_mm_dd_date(api):
    index, table = api([_vehicle()])
    assert _call(index, "PATCH", VIN, {"buildDate": "2025-03-01"})["statusCode"] == 200
    assert _row(table)["buildDate"] == "2025-03-01"


@pytest.mark.parametrize("name, value", [
    ("market", "USA"), ("market", "us"), ("market", 12),
    ("trim", "LR/AWD"), ("trim", "x" * 33), ("trim", 5),
    ("testVehicle", "true"), ("testVehicle", 1),
    ("plant", "plt-1"), ("plant", "P" * 17),
])
def test_patch_refuses_a_value_of_the_wrong_type(api, name, value):
    index, table = api([_vehicle()])
    assert _refused(_call(index, "PATCH", VIN, {name: value}))
    assert table.writes == 0


@pytest.mark.parametrize("name, value", [("market", "DE"), ("trim", "LR AWD"), ("testVehicle", True)])
def test_patch_accepts_a_value_of_the_catalogue_type(api, name, value):
    index, table = api([_vehicle()])
    assert _call(index, "PATCH", VIN, {name: value})["statusCode"] == 200
    assert _row(table)[name] == value


# --- POST imports --------------------------------------------------------------------------------------------------


def _results(response) -> dict:
    body = json.loads(response["body"])
    return {r["vin"]: r for r in body["results"]}


def test_import_is_a_dry_run_by_default(api):
    index, table = api([_vehicle()])
    response = _import(index, {"rows": [{"vin": VIN, "attributes": {"plant": "PLT-2"}}]})
    assert response["statusCode"] == 200, response
    assert _results(response)[VIN]["ok"] is True
    assert table.writes == 0 and "plant" not in _row(table)


def test_import_writes_known_vins_when_dry_run_is_false(api):
    index, table = api([_vehicle(), _vehicle(vehicleId=VIN_2, vin=VIN_2)])
    rows = [{"vin": VIN, "attributes": {"plant": "PLT-2"}}, {"vin": VIN_2, "attributes": {"market": "DE"}}]
    response = _import(index, {"rows": rows, "dryRun": False})
    assert response["statusCode"] == 200, response
    assert set(_results(response)) == {VIN, VIN_2}
    assert _row(table)["plant"] == "PLT-2" and _row(table, VIN_2)["market"] == "DE"
    assert _row(table)["attributes"] == {"primaryUse": "commute", "fleetType": "fleet"}


def test_import_refuses_an_unknown_vin_per_row_and_creates_no_row(api):
    index, table = api([_vehicle()])
    rows = [{"vin": VIN, "attributes": {"plant": "PLT-2"}}, {"vin": UNKNOWN_VIN, "attributes": {"plant": "PLT-2"}}]
    response = _import(index, {"rows": rows, "dryRun": False})
    assert response["statusCode"] == 200, response
    results = _results(response)
    assert results[VIN]["ok"] is True and results[UNKNOWN_VIN]["ok"] is False, results
    assert _row(table)["plant"] == "PLT-2"
    assert _row(table, UNKNOWN_VIN) is None and len(table.items) == 1


def test_import_refuses_more_than_1000_rows(api):
    index, table = api([_vehicle()])
    rows = [{"vin": VIN, "attributes": {"plant": "PLT-2"}}] * 1001
    assert _refused(_import(index, {"rows": rows, "dryRun": False}))
    assert table.writes == 0 and "plant" not in _row(table)


def test_import_accepts_1000_rows(api):
    index, table = api([_vehicle()])
    rows = [{"vin": VIN, "attributes": {"plant": "PLT-2"}}] * 1000
    response = _import(index, {"rows": rows, "dryRun": True})
    assert response["statusCode"] == 200, response
    assert len(json.loads(response["body"])["results"]) == 1000
    assert table.writes == 0


@pytest.mark.parametrize("groups", WRITE_REFUSED_GROUPS, ids=[g or "no-groups" for g in WRITE_REFUSED_GROUPS])
def test_import_requires_platform_admin(api, groups):
    index, table = api([_vehicle()])
    response = _import(index, {"rows": [{"vin": VIN, "attributes": {"plant": "PLT-2"}}], "dryRun": False},
                       groups=groups)
    assert response["statusCode"] == 403, response
    assert table.writes == 0 and "plant" not in _row(table)


# The import is a second writer of the same per-car names, so the PATCH write rules apply per row. It never writes
# ownerType (Design § 10: written by PATCH only), so every ownerType value is refused, including fleet and company.
# Each case: (seed for the refused car, the refused row). The refused car is VIN unless the case names BENCH_VIN.
IMPORT_REFUSALS = (
    [(f"ownerType-{v}", {}, {"vin": VIN, "attributes": {"ownerType": v}})
     for v in ("customer", "oem-owner", "fleet", "company")]
    + [("ecu-in-no-version", {}, {"vin": VIN, "attributes": {"hardwareRevision.XYZ": "B.3"}}),
       ("ecu-of-another-version", {}, {"vin": VIN, "attributes": {"hardwareRevision.ADAS": "B.3"}})]
    + [(f"name-{n}", {}, {"vin": VIN, "attributes": {n: v}}) for n, v in REFUSED_NAMES]
    + [("bench-vin", {"vehicleId": BENCH_VIN, "vin": BENCH_VIN}, {"vin": BENCH_VIN, "attributes": {"plant": "PLT-3"}}),
       ("sil-bench-row", {"silBench": True}, {"vin": VIN, "attributes": {"plant": "PLT-3"}})]
    + [(f"type-{n}-{v!r}", {}, {"vin": VIN, "attributes": {n: v}})
       for n, v in (("market", "USA"), ("trim", 5), ("testVehicle", "true"), ("buildDate", "2025-13-01"),
                    ("plant", "plt-1"))]
)


def _import_case(api, seed):
    refused = _vehicle(ecuHardware={"BMS": "A.1"}, **seed)
    index, table = api([refused, _vehicle(vehicleId=VIN_2, vin=VIN_2)])
    return index, table, refused["vehicleId"]


@pytest.mark.parametrize("seed, row", [(s, r) for _, s, r in IMPORT_REFUSALS], ids=[i for i, _, _ in IMPORT_REFUSALS])
def test_import_applies_the_write_rules_per_row(api, seed, row):
    index, table, refused_vin = _import_case(api, seed)
    before = copy.deepcopy(_row(table, refused_vin))
    sibling = {"vin": VIN_2, "attributes": {"plant": "PLT-2"}}
    response = _import(index, {"rows": [row, sibling], "dryRun": False})
    assert response["statusCode"] == 200, response
    results = _results(response)
    assert results[refused_vin]["ok"] is False and results[VIN_2]["ok"] is True, results
    assert _row(table, refused_vin) == before
    assert _row(table, VIN_2)["plant"] == "PLT-2"
    # The row check can't see a write of the value the refused car already holds (ownerType-fleet); the count can.
    assert table.writes == 1, "only the sibling row may be written"


def test_import_dry_run_reports_a_refused_row_without_writing(api):
    index, table, refused_vin = _import_case(api, {})
    before = copy.deepcopy(table.items)
    rows = [{"vin": VIN, "attributes": {"ownerType": "oem-owner"}}, {"vin": VIN_2, "attributes": {"plant": "PLT-2"}}]
    response = _import(index, {"rows": rows, "dryRun": True})
    assert response["statusCode"] == 200, response
    results = _results(response)
    assert results[refused_vin]["ok"] is False and results[VIN_2]["ok"] is True, results
    assert table.writes == 0 and table.items == before
