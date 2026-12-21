# SPDX-License-Identifier: Apache-2.0
"""In-memory fakes and row builders for the OTA API tests (pattern: services/owner_visit_history/tests).

FakeTable evaluates the string condition grammar the implementation must use:
    clause [AND clause ...], where clause is one of
        attribute_exists(path) | attribute_not_exists(path)
        path = :v | path <> :v | path IN (:a, :b, ...) | size(path) <= :n
    path = name[.name ...], each name literal or ``#alias`` from ExpressionAttributeNames.
update_item supports ``SET path = :v [, path = :v]``, ``SET path = list_append(path, :v)`` and
``SET path = list_append(if_not_exists(path, :empty), :v)``.
Unsupported grammar fails the test loudly rather than silently passing a condition.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field

import pytest
from botocore.exceptions import ClientError

from services.ota import merkle, ota_pb2
from services.ota.approvals import OTA_CAMPAIGN_OPERATOR, SIL_RUNNER_SCOPE, SW_RELEASE_MANAGER, Actor
from services.ota.deps import OtaDeps

NOW_MS = 1_765_000_000_000
DAY_MS = 24 * 3600 * 1000


def conditional_check_failed(op: str) -> ClientError:
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "condition failed"}}, op)


class FakeTable:
    def __init__(self, *, pk: str, sk: str | None = None, indexes: dict[str, str] | None = None,
                 page_size: int = 0):
        self.pk, self.sk = pk, sk
        self.items: dict[tuple, dict] = {}
        self.indexes = indexes or {}
        self.page_size = page_size
        self.writes: list[dict] = []          # every put/update call, including refused ones
        self.before_write = None              # callable(table) run once before the next write
        self.force_condition_failure = False  # next conditional write fails (race simulation)

    # ── helpers ──
    def _key(self, d: dict) -> tuple:
        return (d.get(self.pk),) + ((d.get(self.sk),) if self.sk else ())

    def seed(self, item: dict) -> None:
        self.items[self._key(item)] = copy.deepcopy(item)

    def item(self, **key) -> dict | None:
        it = self.items.get(self._key(key))
        return copy.deepcopy(it) if it is not None else None

    @staticmethod
    def _resolve(path: str, names: dict) -> list[str]:
        return [names.get(p, p) for p in path.strip().split(".")]

    @staticmethod
    def _get(item: dict | None, parts: list[str]):
        cur = item
        for p in parts:
            if not isinstance(cur, dict) or p not in cur:
                return None
            cur = cur[p]
        return cur

    def _eval(self, item: dict | None, cond: str, names: dict, values: dict) -> bool:
        if not cond:
            return True
        for clause in re.split(r"\s+AND\s+", cond.strip()):
            clause = clause.strip().strip("()") if clause.strip().startswith("((") else clause.strip()
            m = re.fullmatch(r"attribute_(not_)?exists\(\s*([^)]+?)\s*\)", clause)
            if m:
                present = self._get(item, self._resolve(m.group(2), names)) is not None
                if present == bool(m.group(1)):
                    return False
                continue
            m = re.fullmatch(r"size\(\s*([^)]+?)\s*\)\s*<=\s*(:\w+)", clause)
            if m:
                v = self._get(item, self._resolve(m.group(1), names))
                if v is None or len(v) > values[m.group(2)]:
                    return False
                continue
            m = re.fullmatch(r"(.+?)\s+IN\s+\((.+)\)", clause)
            if m:
                v = self._get(item, self._resolve(m.group(1), names))
                if v not in [values[x.strip()] for x in m.group(2).split(",")]:
                    return False
                continue
            m = re.fullmatch(r"(.+?)\s*(<>|=)\s*(:\w+)", clause)
            if m:
                v = self._get(item, self._resolve(m.group(1), names))
                eq = v == values[m.group(3)]
                if eq != (m.group(2) == "="):
                    return False
                continue
            raise AssertionError(f"FakeTable: unsupported condition clause {clause!r}")
        return True

    def _pre_write(self) -> None:
        hook, self.before_write = self.before_write, None
        if hook:
            hook(self)

    # ── boto3 Table API ──
    def get_item(self, *, Key: dict, ConsistentRead: bool = False) -> dict:  # noqa: N803
        it = self.items.get(self._key(Key))
        return {"Item": copy.deepcopy(it)} if it is not None else {}

    def put_item(self, *, Item: dict, ConditionExpression: str = "",  # noqa: N803
                 ExpressionAttributeNames: dict | None = None,
                 ExpressionAttributeValues: dict | None = None) -> dict:
        self._pre_write()
        self.writes.append({"op": "PutItem", "Item": copy.deepcopy(Item), "ConditionExpression": ConditionExpression})
        current = self.items.get(self._key(Item))
        if self.force_condition_failure and ConditionExpression:
            self.force_condition_failure = False
            raise conditional_check_failed("PutItem")
        if not self._eval(current, ConditionExpression, ExpressionAttributeNames or {}, ExpressionAttributeValues or {}):
            raise conditional_check_failed("PutItem")
        self.items[self._key(Item)] = copy.deepcopy(Item)
        return {}

    def update_item(self, *, Key: dict, UpdateExpression: str,  # noqa: N803
                    ExpressionAttributeNames: dict | None = None,
                    ExpressionAttributeValues: dict | None = None,
                    ConditionExpression: str = "", ReturnValues: str = "NONE") -> dict:
        self._pre_write()
        names, values = ExpressionAttributeNames or {}, ExpressionAttributeValues or {}
        self.writes.append({"op": "UpdateItem", "Key": dict(Key), "UpdateExpression": UpdateExpression,
                            "ConditionExpression": ConditionExpression, "values": copy.deepcopy(values)})
        current = self.items.get(self._key(Key))
        if self.force_condition_failure and ConditionExpression:
            self.force_condition_failure = False
            raise conditional_check_failed("UpdateItem")
        if not self._eval(current, ConditionExpression, names, values):
            raise conditional_check_failed("UpdateItem")
        item = copy.deepcopy(current) if current is not None else dict(Key)
        expr = UpdateExpression.strip()
        assert expr.upper().startswith("SET "), f"FakeTable: unsupported update {expr!r}"
        for assign in re.split(r",(?![^(]*\))", expr[4:]):
            lhs, rhs = (s.strip() for s in assign.split("=", 1))
            parts = self._resolve(lhs, names)
            m = re.fullmatch(r"list_append\(\s*(.+?)\s*,\s*(:\w+)\s*\)", rhs)
            if m:
                src = re.fullmatch(r"if_not_exists\(\s*(.+?)\s*,\s*(:\w+)\s*\)", m.group(1))
                if src:
                    base = self._get(item, self._resolve(src.group(1), names))
                    base = values[src.group(2)] if base is None else base
                else:
                    base = self._get(item, self._resolve(m.group(1), names)) or []
                new = list(base) + list(values[m.group(2)])
            else:
                new = copy.deepcopy(values[rhs])
            cur = item
            for p in parts[:-1]:
                cur = cur.setdefault(p, {})
            cur[parts[-1]] = new
        self.items[self._key(Key)] = item
        return {"Attributes": copy.deepcopy(item)} if ReturnValues != "NONE" else {}

    def query(self, *, KeyConditionExpression: str, ExpressionAttributeValues: dict,  # noqa: N803
              IndexName: str | None = None, ExpressionAttributeNames: dict | None = None,
              ExclusiveStartKey: dict | None = None, **_ignored) -> dict:
        attr = self.indexes[IndexName] if IndexName else self.pk
        wanted = list(ExpressionAttributeValues.values())[0]
        rows = sorted((i for i in self.items.values() if i.get(attr) == wanted), key=lambda i: self._key(i))
        start = 0
        if ExclusiveStartKey:
            keys = [self._key(r) for r in rows]
            start = keys.index(self._key(ExclusiveStartKey)) + 1
        page = rows[start:start + self.page_size] if self.page_size else rows[start:]
        out = {"Items": copy.deepcopy(page)}
        if self.page_size and start + self.page_size < len(rows):
            last = page[-1]
            out["LastEvaluatedKey"] = {self.pk: last[self.pk], **({self.sk: last[self.sk]} if self.sk else {})}
        return out

    def scan(self, *, ProjectionExpression: str | None = None,  # noqa: N803
             ExpressionAttributeNames: dict | None = None, ExclusiveStartKey: dict | None = None,
             **kwargs) -> dict:
        """Pages of ``page_size`` in key order; projects like DynamoDB (top-level names only) and records calls."""
        self.scans = getattr(self, "scans", [])
        self.scans.append({"ProjectionExpression": ProjectionExpression,
                           "ExpressionAttributeNames": dict(ExpressionAttributeNames or {}), **kwargs})
        rows = sorted(self.items.values(), key=lambda i: tuple(str(k) for k in self._key(i)))
        start = 0
        if ExclusiveStartKey:
            keys = [self._key(r) for r in rows]
            start = keys.index(self._key(ExclusiveStartKey)) + 1
        page = rows[start:start + self.page_size] if self.page_size else rows[start:]
        if ProjectionExpression is not None:
            names = ExpressionAttributeNames or {}
            attrs = [names.get(p.strip(), p.strip()) for p in ProjectionExpression.split(",")]
            page = [{a: r[a] for a in attrs if a in r} for r in page]
        out = {"Items": copy.deepcopy(page)}
        if self.page_size and start + self.page_size < len(rows):
            last = rows[start + self.page_size - 1]
            out["LastEvaluatedKey"] = {self.pk: last[self.pk], **({self.sk: last[self.sk]} if self.sk else {})}
        return out


class FakeSigner:
    def __init__(self):
        self.messages: list[bytes] = []

    def sign(self, message: bytes) -> bytes:
        self.messages.append(message)
        return b"sig:" + str(len(self.messages)).encode()


def signed_messages(deps) -> list[bytes]:
    """Everything either signer signed (release key, then wave-authorization key). ``signed_messages(deps) == []``
    is the "nothing was signed" check: a path that signs with the other key than expected is still seen."""
    authorization = getattr(deps, "authorization_signer", None)
    return list(deps.signer.messages) + (list(authorization.messages) if authorization is not None else [])


class FakeControl:
    def __init__(self):
        self.records: list[dict] = []

    def publish(self, record: dict) -> None:
        self.records.append(copy.deepcopy(record))


class FakeAssignments:
    def __init__(self):
        self.waves: dict[tuple[str, int], list[str]] = {}
        self.remainders: dict[str, list[str]] = {}

    def vins(self, campaign_id: str, wave: int) -> list[str]:
        return list(self.waves.get((campaign_id, wave), []))

    def put(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        self.waves[(campaign_id, wave)] = list(vins)

    def put_remainder(self, campaign_id: str, vins: list[str]) -> None:
        self.remainders[campaign_id] = list(vins)

    def remainder(self, campaign_id: str) -> list[str] | None:
        r = self.remainders.get(campaign_id)
        return None if r is None else list(r)

    def append(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        self.waves.setdefault((campaign_id, wave), []).extend(vins)

    def put_once(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        """Write-once, as ``cohort.S3Assignments.put_once``: equal content is a success, different refuses."""
        key = (campaign_id, wave)
        if key in self.waves:
            if self.waves[key] != list(vins):
                from services.ota.cohort import CohortRefused  # noqa: PLC0415
                raise CohortRefused("ASSIGNMENT_CONFLICT", f"wave {wave} exists with a different VIN list")
            return
        self.waves[key] = list(vins)


# The vehicle registry the fixture's cohort resolves to: sorted and cut by campaign_body()'s wave sizes (2, 3),
# wave 1 = ...101, ...102 and wave 2 = ...201, ...202, ...203 (what the signing tests seed directly).
REGISTRY_VINS = ["MER00000000000203", "MER00000000000101", "MER00000000000202", "MER00000000000102",
                 "MER00000000000201"]
REGISTRY_WAVE_ROOTS = {"1": merkle.merkle_root(["MER00000000000101", "MER00000000000102"]),
                       "2": merkle.merkle_root(["MER00000000000201", "MER00000000000202", "MER00000000000203"])}
REGISTRY_WAVE_COUNTS = {"1": 2, "2": 3}   # startRequest.waveCounts for the roots above (review G5 cycle 3 W1)


class FakeCohortSource:
    """``OtaDeps.cohort_source``: returns ``self.vins_list`` for any cohort and records the cohorts asked for."""

    def __init__(self, vins: list[str] | None = None):
        self.vins_list = list(REGISTRY_VINS if vins is None else vins)
        self.calls: list[dict] = []

    def vins(self, cohort: dict) -> list[str]:
        self.calls.append(copy.deepcopy(cohort))
        return list(self.vins_list)


class FakeScanTable:
    """A boto3 Table that only scans: returns ``pages`` in order, linked by ``LastEvaluatedKey``."""

    def __init__(self, pages: list[list[dict]]):
        self.pages = pages
        self.calls: list[dict] = []

    def scan(self, **kwargs) -> dict:
        self.calls.append(copy.deepcopy(kwargs))
        idx = kwargs.get("ExclusiveStartKey", {}).get("page", 0)
        out = {"Items": copy.deepcopy(self.pages[idx])}
        if idx + 1 < len(self.pages):
            out["LastEvaluatedKey"] = {"page": idx + 1}
        return out


class FakeArtifacts:
    """Artifact objects by S3 key; ``read`` yields chunks of an odd size so range boundaries fall mid-chunk."""
    CHUNK = 1024 * 1024 + 7

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.reads: list[str] = []

    def put(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    def read(self, key: str):
        self.reads.append(key)
        data = self.objects[key]
        for i in range(0, len(data), self.CHUNK):
            yield data[i:i + self.CHUNK]


def artifacts_of(deps: OtaDeps) -> FakeArtifacts:
    return deps.read_artifact.__self__


class FakeObjects:
    """Write-once object store (``OtaDeps.put_object_once``): an existing key with equal bytes is a success,
    different bytes refuse RELEASE_OBJECT_CONFLICT, as the production 412-then-compare does.
    ``fail_after`` = n makes the (n+1)th call raise (a mid-publish failure)."""

    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.puts: list[str] = []
        self.fail_after: int | None = None

    def put_once(self, key: str, body: bytes, content_type: str) -> None:
        if self.fail_after is not None:
            if self.fail_after <= 0:
                self.fail_after = None
                raise RuntimeError("simulated object store failure")
            self.fail_after -= 1
        self.puts.append(key)
        if key in self.objects:
            if self.objects[key][0] != body:
                from services.ota.release_objects import ReleaseRefused  # noqa: PLC0415
                raise ReleaseRefused("RELEASE_OBJECT_CONFLICT", f"{key} exists with different bytes")
            return
        self.objects[key] = (bytes(body), content_type)


def objects_of(deps: OtaDeps) -> FakeObjects:
    return deps.put_object_once.__self__


ARTIFACT_HOST = "cms-staging-ota-artifacts-us-west-2-123456789012.s3.us-west-2.amazonaws.com"


class FakeBenchCar:
    """``OtaDeps.bench_car`` that accepts any VIN and records calls (the real checks: test_sil_bench_car.py)."""

    watch_max_seconds = 3600

    def __init__(self):
        self.calls: list[tuple] = []

    def register(self, vin, model, campaign_id, expires_at_ms):
        self.calls.append(("register", vin, model, campaign_id, expires_at_ms))

    def session_watch_until(self, vin):
        self.calls.append(("session_watch_until", vin))
        return None

    def activate(self, vin, deactivate_after_s, now_ms):
        self.calls.append(("activate", vin, deactivate_after_s, now_ms))
        return "WAITING", "fake"

    def unregister(self, vin, campaign_id):
        self.calls.append(("unregister", vin, campaign_id))
        return False

    def release(self, vin, campaign_id, now_ms):
        self.calls.append(("release", vin, campaign_id, now_ms))
        return {"deactivated": False, "registryRemoved": False}


@pytest.fixture
def deps() -> OtaDeps:
    catalog = FakeTable(pk="packageId", sk="version")
    for target in TARGETS:
        catalog.seed(catalog_row(target))
    bundles = FakeTable(pk="bundleId", sk="version")
    bundles.seed(prod_released_bundle_row())   # the release campaign_body() names (tests may re-seed the key)
    return OtaDeps(
        catalog=catalog,
        bundles=bundles,
        campaigns=FakeTable(pk="campaignId", indexes={"status-index": "status"}),
        vehicle_status=FakeTable(pk="vin", sk="campaignId", indexes={"campaignId-index": "campaignId"}, page_size=2),
        signer=FakeSigner(),
        authorization_signer=FakeSigner(),
        control=FakeControl(),
        assignments=FakeAssignments(),
        gate_config={"requiredSuites": ["happy-path", "power-loss", "bad-signature"],
                     "allowedSuiteCommits": ["c0ffee1"]},
        runner_client_id=RUNNER_CLIENT_ID,
        user_client_id=PORTAL_CLIENT_ID,
        bench_thing_members=lambda: {"MER00000000000101"},
        now_ms=lambda: NOW_MS,
        presign_upload=lambda key, sha256: {"url": f"https://upload.example.invalid/{key}",
                                            "headers": {"x-amz-checksum-sha256": sha256}},
        artifact_host=ARTIFACT_HOST,
        read_artifact=FakeArtifacts().read,
        put_object_once=FakeObjects().put_once,
        cohort_source=FakeCohortSource(),
        bench_car=FakeBenchCar(),
    )


# ── Actors ──
def user(sub: str, *groups: str, fed: str | None = None) -> Actor:
    return Actor(sub=sub, groups=frozenset(groups), federated_ids=frozenset({fed or f"fed-{sub}"}))


RELEASE_A = user("sub-rel-a", SW_RELEASE_MANAGER)
RELEASE_B = user("sub-rel-b", SW_RELEASE_MANAGER)
OPERATOR_A = user("sub-op-a", OTA_CAMPAIGN_OPERATOR)
OPERATOR_B = user("sub-op-b", OTA_CAMPAIGN_OPERATOR)
OUTSIDER = user("sub-out", "fleet-viewer")
RUNNER_CLIENT_ID = "runnerclient0001"   # deployment config value (OtaDeps.runner_client_id)
PORTAL_CLIENT_ID = "portalclient0001"
RUNNER = Actor(sub=RUNNER_CLIENT_ID, scopes=frozenset({SIL_RUNNER_SCOPE}), client_id=RUNNER_CLIENT_ID,
               token_use="access")
# D31 W2: tokens that carry the runner scope but are not the runner.
USER_ACCESS_WITH_RUNNER_SCOPE = Actor(sub="sub-rel-a", groups=frozenset({SW_RELEASE_MANAGER}),
                                      scopes=frozenset({"openid", SIL_RUNNER_SCOPE}), client_id=PORTAL_CLIENT_ID,
                                      token_use="access", username="corporate-idp_rel-a")
USER_ACCESS_NO_GROUPS_WITH_RUNNER_SCOPE = Actor(sub="sub-plain", scopes=frozenset({SIL_RUNNER_SCOPE}),
                                                client_id=RUNNER_CLIENT_ID, token_use="access",
                                                username="corporate-idp_plain")
OTHER_CLIENT_CREDENTIALS = Actor(sub="otherclient0001", scopes=frozenset({SIL_RUNNER_SCOPE}),
                                 client_id="otherclient0001", token_use="access")
RUNNER_ID_TOKEN_SHAPE = Actor(sub=RUNNER_CLIENT_ID, scopes=frozenset({SIL_RUNNER_SCOPE}), client_id=RUNNER_CLIENT_ID,
                              token_use="id")
# Runner client, access token, no username, but with groups: fails only the "no cognito:groups" condition.
RUNNER_CLIENT_WITH_GROUPS = Actor(sub=RUNNER_CLIENT_ID, groups=frozenset({SW_RELEASE_MANAGER}),
                                  scopes=frozenset({SIL_RUNNER_SCOPE}), client_id=RUNNER_CLIENT_ID,
                                  token_use="access")
NOT_RUNNER_WITH_SCOPE = [USER_ACCESS_WITH_RUNNER_SCOPE, USER_ACCESS_NO_GROUPS_WITH_RUNNER_SCOPE,
                         OTHER_CLIENT_CREDENTIALS, RUNNER_ID_TOKEN_SHAPE, RUNNER_CLIENT_WITH_GROUPS]


def claims_for(actor: Actor) -> dict:
    if actor.scopes or actor.token_use == "access":
        claims = {"sub": actor.sub, "client_id": actor.client_id, "token_use": actor.token_use or "access",
                  "scope": " ".join(sorted(actor.scopes))}
        if actor.username:
            claims["username"] = actor.username
        if actor.groups:
            claims["cognito:groups"] = ",".join(sorted(actor.groups))
        return claims
    return {"sub": actor.sub, "token_use": "id", "aud": actor.audience or PORTAL_CLIENT_ID, "cognito:groups": ",".join(sorted(actor.groups)),
            "identities": json.dumps([{"userId": f, "providerName": "corporate-idp"} for f in sorted(actor.federated_ids)])}


def api_event(method: str, resource: str, actor: Actor, path_params: dict | None = None,
              body: dict | None = None) -> dict:
    path = resource
    for k, v in (path_params or {}).items():
        path = path.replace("{" + k + "}", str(v))
    return {"httpMethod": method, "resource": resource, "path": path, "pathParameters": path_params or {},
            "body": json.dumps(body or {}), "requestContext": {"authorizer": {"claims": claims_for(actor)}}}


def kafka_control_event(*keys: str, value: dict | None = None, topic: str = "ota-control") -> dict:
    """An MSK event-source event (Lambda's ``aws:kafka`` shape) carrying one record per *key*, key and value
    base64-encoded as the mapping delivers them; the value is JSON *value* (or a WaveReady-like stub)."""
    import base64  # noqa: PLC0415
    records = []
    for offset, key in enumerate(keys):
        body = value if value is not None else {"type": "WaveReady", "key": key}
        records.append({"topic": topic, "partition": 0, "offset": offset, "timestamp": NOW_MS,
                        "timestampType": "CREATE_TIME",
                        "key": base64.b64encode(key.encode("utf-8")).decode("ascii"),
                        "value": base64.b64encode(json.dumps(body).encode("utf-8")).decode("ascii"),
                        "headers": []})
    return {"eventSource": "aws:kafka",
            "eventSourceArn": "arn:aws:kafka:us-west-2:123456789012:cluster/cms-staging-msk/abcd-1234",
            "bootstrapServers": "b-1.example.invalid:9098", "records": {f"{topic}-0": records}}


# ── Row builders ──
PROD_MANIFEST_BYTES = b'{"bundleId":"meridian-m1","channel":"PROD"}'
MANIFEST_PROD = hashlib.sha256(PROD_MANIFEST_BYTES).hexdigest()   # a real digest of the fixture release's bytes
TARGETS = [
    {"targetId": "BMS", "artifactKey": "ota/artifacts/meridian-m1/BMS/2.1.0.bin", "sha256": "11" * 32,
     "headerDigest": "21" * 32, "fromVersion": "2.0.0", "toVersion": "2.1.0"},
    {"targetId": "ZCU_FRONT", "artifactKey": "ota/artifacts/meridian-m1/ZCU_FRONT/1.4.0.bin", "sha256": "12" * 32,
     "headerDigest": "22" * 32, "fromVersion": "1.3.0", "toVersion": "1.4.0"},
]


def catalog_row(target: dict, status: str = "FINAL", **over) -> dict:
    """sw-catalog row for a bundle target's (targetId, toVersion), carrying the target's artifact/digest fields."""
    block_ids = {"BMS": 1, "ZCU_FRONT": 2}
    row = {"packageId": target["targetId"], "version": target["toVersion"], "status": status, "model": "meridian-m1",
           "bankLayout": "dual",
           "artifactKey": target["artifactKey"], "sha256": target["sha256"], "headerDigest": target["headerDigest"],
           "blockId": block_ids.get(target["targetId"], 9), "rollbackCounter": 3,
           "hardwareIds": [f"HW-{target['targetId']}-A"], "addressRanges": [{"addr": 0x08020000, "len": 0x40000}],
           "size": 4 * 1024 * 1024 + 5, "rangeBytes": 4 * 1024 * 1024,
           "rangeSha256": [target["sha256"][:62] + "a1", target["sha256"][:62] + "a2"]}
    row.update(over)
    return row


def _signed_rc_release() -> dict:
    """bundle_row()'s tested rc release: the real QA ``_sign_release`` output over TARGETS' FINAL catalog rows
    (D26 W3: promotion compares the PROD entries with this manifest; MANIFEST_RC is its digest)."""
    from types import SimpleNamespace  # noqa: PLC0415
    from services.ota import transitions  # noqa: PLC0415
    catalog = FakeTable(pk="packageId", sk="version")
    for target in TARGETS:
        catalog.seed(catalog_row(target))
    rc_deps = SimpleNamespace(catalog=catalog, artifact_host=ARTIFACT_HOST, signer=FakeSigner(),
                              now_ms=lambda: NOW_MS)
    row = {"bundleId": "meridian-m1", "model": "meridian-m1", "targets": copy.deepcopy(TARGETS),
           "installOrder": [t["targetId"] for t in TARGETS], "rollbackPolicy": "bundle"}
    return transitions._sign_release(rc_deps, row, "QA", bundle_version="5.0.0-rc")


RC_RELEASE = _signed_rc_release()
MANIFEST_RC = RC_RELEASE["manifestSha256"]   # a real digest of the stored QA release's manifest bytes


def sil_pass(manifest: str, suites=("happy-path", "power-loss", "bad-signature")) -> list[dict]:
    return [{"manifestSha256": manifest, "suite": s, "suiteCommit": "c0ffee1", "passed": True,
             "recordedAtMs": NOW_MS - 1000} for s in suites]


def bundle_row(status: str, **over) -> dict:
    row = {"bundleId": "meridian-m1", "version": "5.0.0-rc", "model": "meridian-m1", "status": status,
           "channel": status if status in ("DEV", "QA", "PROD") else None, "rcManifestSha256": MANIFEST_RC,
           "targets": copy.deepcopy(TARGETS), "installOrder": [t["targetId"] for t in TARGETS],
           "rollbackPolicy": "bundle", "silResults": sil_pass(MANIFEST_RC)}
    if status in ("QA", "PROD_REQUESTED"):
        row["signedReleases"] = {"QA": copy.deepcopy(RC_RELEASE)}
    row.update(over)
    return row


CAMPAIGN_BUNDLE_VERSION = "4.0.0"   # campaign_body()'s release; its row (4.0.0-rc) is not bundle_row()'s key
PROD_MANIFEST_KEY = f"ota/artifacts/meridian-m1/bundles/meridian-m1/{CAMPAIGN_BUNDLE_VERSION}/PROD/manifest.json"


def prod_released_bundle_row(**over) -> dict:
    """A PROD bundle row whose stored PROD release is the one campaign_body() names (digest MANIFEST_PROD)."""
    release = {"manifestBytes": PROD_MANIFEST_BYTES, "manifestSignature": b"sig:prod",
               "manifestSha256": MANIFEST_PROD, "artifactHost": ARTIFACT_HOST, "manifestKey": PROD_MANIFEST_KEY,
               "headers": [{"targetId": t["targetId"], "headerBytes": b"MSWH-" + t["targetId"].encode(),
                            "signatureDer": b"sig:" + t["targetId"].encode(),
                            "headerSha256": hashlib.sha256(b"MSWH-" + t["targetId"].encode()).hexdigest()}
                           for t in TARGETS],
               "rollbackHeaders": []}
    row = bundle_row("PROD", version=CAMPAIGN_BUNDLE_VERSION + "-rc", prodManifestSha256=MANIFEST_PROD,
                     signedReleases={"PROD": release})
    row.update(over)
    return row


QA_MANIFEST_BYTES = b'{"bundleId":"meridian-m1","channel":"QA"}'
QA_MANIFEST_KEY = "ota/artifacts/meridian-m1/bundles/meridian-m1/5.0.0-rc/QA/manifest.json"


def qa_release(**over) -> dict:
    """bundle_row()'s stored QA release, with real digests of its bytes."""
    headers = []
    for t in TARGETS:
        hb = b"MSWH-QA-" + t["targetId"].encode()
        headers.append({"targetId": t["targetId"], "headerBytes": hb, "signatureDer": b"sig:qa:" + t["targetId"].encode(),
                        "headerSha256": hashlib.sha256(hb).hexdigest()})
    release = {"manifestBytes": QA_MANIFEST_BYTES, "manifestSignature": b"sig:qa",
               "manifestSha256": hashlib.sha256(QA_MANIFEST_BYTES).hexdigest(), "artifactHost": ARTIFACT_HOST,
               "manifestKey": QA_MANIFEST_KEY, "headers": headers,
               "rollbackHeaders": []}
    release.update(over)
    return release


def qa_released_bundle_row(**over) -> dict:
    """bundle_row("QA") holding a signed QA release (what a SiL bench campaign needs)."""
    row = bundle_row("QA", signedReleases={"QA": qa_release()})
    row.update(over)
    return row


def campaign_body(**over) -> dict:
    body = {"campaignId": "camp-1", "bundleId": "meridian-m1", "bundleVersion": CAMPAIGN_BUNDLE_VERSION,
            "manifestSha256": MANIFEST_PROD,
            "model": "meridian-m1", "channel": "PROD",
            "cohort": {"model": "meridian-m1", "currentVersions": {"BMS": "2.0.0"}, "vins": []},
            "waves": [{"wave": 1, "size": 2, "ratePerSecond": 5}, {"wave": 2, "size": 3, "ratePerSecond": 5}],
            "rules": {"minSocPct": 40, "requireParked": True},
            "thresholds": {"maxFailureRate": "0.05", "maxCriticalEvents": 0, "minTerminal": 2},
            "watchWindowMs": 3600 * 1000, "includeLateJoiners": False}
    body.update(over)
    return body


def campaign_row(status: str, **over) -> dict:
    row = campaign_body()
    row.update({"manifestKey": PROD_MANIFEST_KEY, "manifestUrlHost": ARTIFACT_HOST,
                "fromVersions": {t["targetId"]: t["fromVersion"] for t in TARGETS}})
    row["status"] = status
    row["haltHistory"] = []
    if status not in ("CREATED", "START_REQUESTED"):
        # A started campaign carries the approved per-wave roots; every wave open compares against them (review
        # G5 cycle 2 W2). Default: REGISTRY_VINS cut by the body's wave sizes (2, 3).
        row["startRequest"] = {"waveRoots": dict(REGISTRY_WAVE_ROOTS), "waveCounts": dict(REGISTRY_WAVE_COUNTS)}
    row.update(over)
    return row


def wave_ready(wave: int = 1, *, terminal: int = 2, failure_rate: str = "0.0", critical: int = 0,
               watch_end_ms: int = NOW_MS - 1000) -> dict:
    return {f"WAVE_READY#{wave}": {"terminalCount": terminal, "failureRate": failure_rate,
                                   "criticalEventCount": critical, "watchWindowEndMs": watch_end_ms,
                                   "writtenAtMs": watch_end_ms + 10}}


@dataclass
class VehicleSeed:
    vin: str
    wave: int
    state: str
    campaign_id: str = "camp-1"
    extra: dict = field(default_factory=dict)

    def row(self) -> dict:
        return {"vin": self.vin, "campaignId": self.campaign_id, "wave": self.wave, "state": self.state, **self.extra}


# ── What the fake signer signed (D31 channel binding, C1.1) ──
# Software header wire format: SDV vehicle/firmware/bootloader/sw_header.h (big-endian):
#   "MSWH" | format u16 | blockId u16 | softwareVersion u32 | rollbackCounter u32 | channel u8 | ...
# Bundle manifest: JSON (D9), keys as SDV edge/ota-extension/include/meridian/ota/manifest.hpp:
#   bundleId, bundleVersion, model, channel ("DEV" | "QA" | "PROD"), installOrder, rollbackPolicy, artifactHost,
#   targets[{targetId, fromVersion, toVersion, hardwareIds}],
#   artifacts[{targetId, artifactKey, size, sha256, rangeBytes, rangeSha256, headerSha256}].
HEADER_MAGIC = b"MSWH"
HEADER_CHANNEL_OFFSET = 16
HEADER_CHANNELS = {1: "DEV", 2: "QA", 3: "PROD"}


def decode_signed(message: bytes) -> dict:
    """Classify one signed message: ``{"kind": "header", "channel", "bytes"}``,
    ``{"kind": "manifest", "channel", "manifest", "bytes"}`` or ``{"kind": "authorization", "channel", "bytes"}``.
    Anything else fails the test: the OTA key signs nothing but these three."""
    if message[:4] == HEADER_MAGIC:
        assert len(message) > HEADER_CHANNEL_OFFSET, "truncated software header"
        assert int.from_bytes(message[4:6], "big") == 1, "software header format must be 1"
        code = message[HEADER_CHANNEL_OFFSET]
        assert code in HEADER_CHANNELS, f"software header channel byte {code} is not DEV/QA/PROD"
        return {"kind": "header", "channel": HEADER_CHANNELS[code], "bytes": message}
    if message[:1] == b"{":
        manifest = json.loads(message.decode("utf-8"))
        assert isinstance(manifest, dict) and "bundleId" in manifest, "signed JSON is not a bundle manifest"
        return {"kind": "manifest", "channel": manifest.get("channel"), "manifest": manifest, "bytes": message}
    auth = ota_pb2.WaveAuthorization()
    auth.ParseFromString(message)
    assert auth.campaign_id, f"signed bytes are not a header, manifest or WaveAuthorization: {message[:16]!r}"
    return {"kind": "authorization", "channel": ota_pb2.Channel.Name(auth.channel).removeprefix("CHANNEL_"),
            "bytes": message}


def _target_set(targets) -> set[tuple]:
    return {(t["targetId"], t["fromVersion"], t["toVersion"]) for t in targets}


def assert_channel_publish_signed(messages: list[bytes], channel: str, bundle_id: str, targets: list[dict]) -> None:
    """Exactly one manifest and one header per target, every one bound to *channel*; the manifest lists
    exactly *targets* and its ``headerSha256`` values are the digests of the signed headers."""
    decoded = [decode_signed(m) for m in messages]
    manifests = [d for d in decoded if d["kind"] == "manifest"]
    headers = [d for d in decoded if d["kind"] == "header"]
    others = [d for d in decoded if d["kind"] not in ("manifest", "header")]
    assert not others, f"publish signed something other than manifest/headers: {[d['kind'] for d in others]}"
    assert len(manifests) == 1, f"expected one signed manifest, got {len(manifests)}"
    m = manifests[0]["manifest"]
    assert m["channel"] == channel, f"manifest signed with channel {m['channel']!r}, published to {channel!r}"
    assert m["bundleId"] == bundle_id
    assert _target_set(m["targets"]) == _target_set(targets), "manifest target set differs from the bundle's"
    assert len(headers) == len(targets), f"expected {len(targets)} signed headers, got {len(headers)}"
    for h in headers:
        assert h["channel"] == channel, f"software header signed with channel {h['channel']!r}, published to {channel!r}"
    signed_digests = {hashlib.sha256(h["bytes"]).hexdigest() for h in headers}
    listed = {a["headerSha256"] for a in m.get("artifacts", [])}
    assert listed == signed_digests, "manifest headerSha256 values must be the digests of the headers signed with it"


def prod_signed(messages: list[bytes]) -> list[str]:
    """Kinds of PROD-channel manifests/headers among *messages* (authorizations excluded)."""
    return [d["kind"] for d in map(decode_signed, messages)
            if d["kind"] in ("manifest", "header") and d["channel"] == "PROD"]


# ── Recall campaign index (D-223a/b) ──
RECALL_MODEL = "MERIDIAN-AZIMUTH"   # the thing type a recall for model "Azimuth" covers


def recall_index_bytes(campaigns=None, *, computed_at_ms: int = NOW_MS, schema_version=1) -> bytes:
    """The FI recall campaign index object; default one safety recall, 25V-001, for Azimuth and Windrose."""
    import datetime  # noqa: PLC0415
    if campaigns is None:
        campaigns = [{"campaign_id": "25V-001", "recall_class": "safety", "models": ["Azimuth", "Windrose"]}]
    ts = datetime.datetime.fromtimestamp(computed_at_ms / 1000, tz=datetime.timezone.utc).isoformat()
    return json.dumps({"schemaVersion": schema_version, "computed_at": ts, "campaigns": campaigns}).encode()


def use_recall_model(deps: OtaDeps, model: str = RECALL_MODEL, index: bytes | None = None) -> None:
    """Re-seed campaign_body()'s release for *model* and serve *index* (default recall_index_bytes())."""
    deps.bundles.seed(prod_released_bundle_row(model=model))
    data = recall_index_bytes() if index is None else index
    deps.read_recall_index = lambda: data


def recall_body(**over) -> dict:
    """campaign_body() for RECALL_MODEL with recallCampaignId 25V-001."""
    body = campaign_body(model=RECALL_MODEL, recallCampaignId="25V-001")
    body["cohort"] = dict(body["cohort"], model=RECALL_MODEL)
    body.update(over)
    return body
