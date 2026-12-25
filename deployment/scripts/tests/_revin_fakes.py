# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Test doubles for the CMS re-VIN scripts (not a test module).

* ``FakeIoT`` — a stateful IoT client. Every call's parameters are validated against the real
  botocore IoT service model (so a wrong parameter name fails like the real client), errors
  are botocore ``ClientError`` with the real codes, and ``fail`` injects a failure on the Nth
  call of an operation. ``test_authorization`` models the scoped device policy: a resource is
  ALLOWED only for the thing the certificate is exclusively attached to (by name, or by that
  thing's ``vehicleId`` attribute) and only while the scoped policy is attached.
* ``create_cms_tables`` — moto DynamoDB tables with the live staging key schemas and indexes
  (describe-table, 2026-10-02).
"""
from __future__ import annotations

import itertools
import json
import os
import re
import sys

import botocore.session
from botocore import xform_name
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator

_OTA_OFFER_RE = re.compile(r":topic/cms/fleetwise/vehicles/[^/]+/ota/offer$")
"""Publish resources the scoped device policy explicitly denies (SDV OTA S12)."""

_HANDLER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                            "modules", "cms_ui", "source", "handlers", "main_api"))
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)
from iot_device_policy import render_device_policy, render_sim_policy  # noqa: E402

ACCOUNT = "123456789012"
REGION = "us-west-2"
SCOPED = "CMS-Vehicle-IoT-Policy-Scoped"
SIM = "CMS-Vehicle-IoT-Policy-Sim"
LEGACY = "CMS-Vehicle-IoT-Policy"

_MODEL = botocore.session.get_session().get_service_model("iot")
_OPS = {xform_name(op): op for op in _MODEL.operation_names}


def _err(code: str, op: str, msg: str = "") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": msg or code}}, op)


class _Exc:
    class ResourceNotFoundException(ClientError):
        pass

    class ResourceAlreadyExistsException(ClientError):
        pass


def _typed(code: str, op: str) -> ClientError:
    cls = getattr(_Exc, code, None)
    if cls is None:
        return _err(code, op)
    return cls({"Error": {"Code": code, "Message": code}}, op)


class FakeIoT:
    exceptions = _Exc

    def __init__(self):
        self.things: dict[str, dict] = {}          # name -> {"attributes": {...}}
        self.certs: dict[str, dict] = {}           # arn -> {"id", "status"}
        self.attach: dict[str, list] = {}          # thing -> [(arn, type)]
        self.cert_policies: dict[str, set] = {}    # arn -> {policy}
        self.policies: dict[str, str] = {SCOPED: json.dumps(render_device_policy("staging")),
                                         SIM: json.dumps(render_sim_policy("staging"))}
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, tuple[int, str]] = {}  # method -> (nth call, code)
        self._n: dict[str, int] = {}
        self._ids = itertools.count(1)
        # Registry lag: number of list_things calls that still see the old attribute value.
        self.registry_lag = 0
        self._stale: dict[str, dict] = {}
        self.minted = 0

    # ── plumbing ────────────────────────────────────────────────────────────
    def _call(self, method: str, params: dict) -> None:
        op = _OPS[method]
        ParamValidator().validate(params, _MODEL.operation_model(op).input_shape)
        self.calls.append((method, dict(params)))
        self._n[method] = self._n.get(method, 0) + 1
        if method in self.fail:
            nth, code = self.fail[method]
            if self._n[method] == nth:
                raise _typed(code, op)

    def writes(self) -> list[str]:
        reads = ("describe_", "list_", "get_", "test_")
        return [m for m, _ in self.calls if not m.startswith(reads)]

    def mint(self, status: str = "ACTIVE") -> str:
        cid = f"{next(self._ids):064x}"
        arn = f"arn:aws:iot:{REGION}:{ACCOUNT}:cert/{cid}"
        self.certs[arn] = {"id": cid, "status": status}
        self.cert_policies[arn] = set()
        return arn

    def add_thing(self, name: str, *, vehicle_id: str | None = None, cert: str | None = None,
                  exclusive: bool = True, policy: str = SCOPED) -> str:
        self.things[name] = {"attributes": ({"vehicleId": vehicle_id} if vehicle_id else {})}
        self.attach[name] = []
        if cert is None:
            cert = self.mint()
        self.attach[name].append((cert, "EXCLUSIVE_THING" if exclusive else "NON_EXCLUSIVE_THING"))
        self.cert_policies[cert].add(policy)
        return cert

    def _arn_by_id(self, cid: str) -> str:
        for arn, c in self.certs.items():
            if c["id"] == cid:
                return arn
        raise _typed("ResourceNotFoundException", "DescribeCertificate")

    def _holders(self, arn: str) -> list[str]:
        return [t for t, lst in self.attach.items() if any(a == arn for a, _ in lst)]

    # ── reads ───────────────────────────────────────────────────────────────
    def describe_thing(self, **kw):
        self._call("describe_thing", kw)
        t = self.things.get(kw["thingName"])
        if t is None:
            raise _typed("ResourceNotFoundException", "DescribeThing")
        return {"thingName": kw["thingName"], "attributes": dict(t["attributes"])}

    def list_thing_principals_v2(self, **kw):
        self._call("list_thing_principals_v2", kw)
        if kw["thingName"] not in self.things:
            raise _typed("ResourceNotFoundException", "ListThingPrincipalsV2")
        return {"thingPrincipalObjects": [{"principal": a, "thingPrincipalType": ty}
                                          for a, ty in self.attach.get(kw["thingName"], [])]}

    def list_principal_things(self, **kw):
        self._call("list_principal_things", kw)
        if kw["principal"] not in self.certs:
            raise _typed("ResourceNotFoundException", "ListPrincipalThings")
        return {"things": self._holders(kw["principal"])}

    def describe_certificate(self, **kw):
        self._call("describe_certificate", kw)
        arn = self._arn_by_id(kw["certificateId"])
        c = self.certs[arn]
        return {"certificateDescription": {"certificateArn": arn, "certificateId": c["id"],
                                           "status": c["status"]}}

    def list_attached_policies(self, **kw):
        self._call("list_attached_policies", kw)
        arn = kw["target"]
        return {"policies": [{"policyName": p, "policyArn": f"arn:aws:iot:::policy/{p}"}
                             for p in sorted(self.cert_policies.get(arn, set()))]}

    def list_things(self, **kw):
        self._call("list_things", kw)
        name, value = kw.get("attributeName"), kw.get("attributeValue")
        out = []
        for t, d in sorted(self.things.items()):
            attrs = self._stale.get(t, d["attributes"]) if self.registry_lag > 0 else d["attributes"]
            if name and name not in attrs:
                continue
            if value is not None and attrs.get(name) != value:
                continue
            out.append({"thingName": t, "attributes": dict(attrs)})
        if self.registry_lag > 0:
            self.registry_lag -= 1
        return {"things": out}

    def get_policy(self, **kw):
        self._call("get_policy", kw)
        if kw["policyName"] not in self.policies:
            raise _typed("ResourceNotFoundException", "GetPolicy")
        return {"policyName": kw["policyName"], "policyDocument": self.policies[kw["policyName"]]}

    def list_policy_versions(self, **kw):
        self._call("list_policy_versions", kw)
        return {"policyVersions": [{"versionId": "1", "isDefaultVersion": True}]}

    def test_authorization(self, **kw):
        self._call("test_authorization", kw)
        arn, client_id = kw["principal"], kw["clientId"]
        holders = [(t, ty) for t, lst in self.attach.items() for a, ty in lst if a == arn]
        skip = set(kw.get("policyNamesToSkip", []))
        if skip - self.cert_policies.get(arn, set()):
            # Real IoT (staging, 2026-10-02): skipping a policy that is not attached is an error.
            raise _err("InvalidRequestException", "TestAuthorization",
                       "Policies in PolicyNamesToSkip are not attached.")
        scoped = SCOPED in self.cert_policies.get(arn, set()) and SCOPED not in skip
        # The {thing}-sim / {thing}-sim-* client IDs come only from the sim policy
        # (issue 2026-12-17-device-policy-sim-client-ids-any-cert).
        sim = SIM in self.cert_policies.get(arn, set()) and SIM not in skip
        ok_thing = None
        if scoped and len(holders) == 1 and holders[0][1] == "EXCLUSIVE_THING" and holders[0][0] == client_id:
            ok_thing = client_id
        vid = self.things.get(ok_thing, {}).get("attributes", {}).get("vehicleId") if ok_thing else None
        results = []
        for ai in kw["authInfos"]:
            res = ai["resources"][0]
            allowed = False
            if ok_thing:
                tail = res.split(":", 5)[-1]
                parts = re.split(r"[/]", tail)
                if tail.startswith("client/"):
                    allowed = parts[-1] == ok_thing or (sim and (
                        parts[-1] == f"{ok_thing}-sim"
                        # client/${ThingName}-sim-* (issues/2026-10-08-sim-mqtt-duplicate-client-id)
                        or parts[-1].startswith(f"{ok_thing}-sim-")))
                elif ok_thing in parts:
                    allowed = True
                elif vid and vid in parts:
                    allowed = True
            decision = "ALLOWED" if allowed else "IMPLICIT_DENY"
            if ai.get("actionType") == "PUBLISH" and _OTA_OFFER_RE.search(res):
                # S12: the device policy's explicit Deny on the car's own ota/offer topic wins
                # over its vehicles/* Publish grant (iot_device_policy.render_device_policy).
                decision = "EXPLICIT_DENY"
            results.append({"authInfo": ai, "authDecision": decision})
        return {"authResults": results}

    # ── writes ──────────────────────────────────────────────────────────────
    def update_thing(self, **kw):
        self._call("update_thing", kw)
        t = self.things.get(kw["thingName"])
        if t is None:
            raise _typed("ResourceNotFoundException", "UpdateThing")
        self._stale[kw["thingName"]] = dict(t["attributes"])
        for k, v in kw["attributePayload"].get("attributes", {}).items():
            if v == "":
                t["attributes"].pop(k, None)
            else:
                t["attributes"][k] = v
        return {}

    def create_thing_type(self, **kw):
        # SDV OTA D4: model thing types; an existing name raises like the service.
        self._call("create_thing_type", kw)
        types = self.__dict__.setdefault("thing_types", {})
        if kw["thingTypeName"] in types:
            raise _typed("ResourceAlreadyExistsException", "CreateThingType")
        types[kw["thingTypeName"]] = list(kw["thingTypeProperties"]["searchableAttributes"])
        return {"thingTypeName": kw["thingTypeName"]}

    def describe_thing_type(self, **kw):
        self._call("describe_thing_type", kw)
        types = self.__dict__.setdefault("thing_types", {})
        if kw["thingTypeName"] not in types:
            raise _typed("ResourceNotFoundException", "DescribeThingType")
        return {"thingTypeName": kw["thingTypeName"],
                "thingTypeProperties": {"searchableAttributes": types[kw["thingTypeName"]]},
                "thingTypeMetadata": {"deprecated": False}}

    def create_thing(self, **kw):
        self._call("create_thing", kw)
        if kw["thingName"] in self.things:
            raise _typed("ResourceAlreadyExistsException", "CreateThing")
        self.things[kw["thingName"]] = {
            "attributes": dict(kw.get("attributePayload", {}).get("attributes", {}))}
        self.attach[kw["thingName"]] = []
        return {"thingName": kw["thingName"]}

    def create_keys_and_certificate(self, **kw):
        self._call("create_keys_and_certificate", kw)
        self.minted += 1
        arn = self.mint("ACTIVE" if kw.get("setAsActive") else "INACTIVE")
        cid = self.certs[arn]["id"]
        return {"certificateArn": arn, "certificateId": cid, "certificatePem": f"PEM-{cid[-4:]}",
                "keyPair": {"PrivateKey": f"PRIV-{cid[-4:]}", "PublicKey": f"PUB-{cid[-4:]}"}}

    def create_policy(self, **kw):
        self._call("create_policy", kw)
        if kw["policyName"] in self.policies:
            raise _typed("ResourceAlreadyExistsException", "CreatePolicy")
        self.policies[kw["policyName"]] = kw["policyDocument"]
        return {}

    def create_policy_version(self, **kw):
        self._call("create_policy_version", kw)
        self.policies[kw["policyName"]] = kw["policyDocument"]
        return {}

    def attach_thing_principal(self, **kw):
        self._call("attach_thing_principal", kw)
        name, arn = kw["thingName"], kw["principal"]
        ty = kw.get("thingPrincipalType", "NON_EXCLUSIVE_THING")
        if name not in self.things:
            raise _typed("ResourceNotFoundException", "AttachThingPrincipal")
        if any(a == arn for a, _ in self.attach[name]):
            return {}
        if ty == "EXCLUSIVE_THING" and self._holders(arn):
            raise _err("InvalidRequestException", "AttachThingPrincipal", "exclusive cert held")
        self.attach[name].append((arn, ty))
        return {}

    def attach_principal_policy(self, **kw):
        self._call("attach_principal_policy", kw)
        self.cert_policies.setdefault(kw["principal"], set()).add(kw["policyName"])
        return {}

    def detach_thing_principal(self, **kw):
        self._call("detach_thing_principal", kw)
        name = kw["thingName"]
        self.attach[name] = [(a, t) for a, t in self.attach.get(name, []) if a != kw["principal"]]
        return {}

    def detach_policy(self, **kw):
        self._call("detach_policy", kw)
        self.cert_policies.get(kw["target"], set()).discard(kw["policyName"])
        return {}

    def update_certificate(self, **kw):
        self._call("update_certificate", kw)
        self.certs[self._arn_by_id(kw["certificateId"])]["status"] = kw["newStatus"]
        return {}

    def delete_certificate(self, **kw):
        self._call("delete_certificate", kw)
        arn = self._arn_by_id(kw["certificateId"])
        if self.certs[arn]["status"] == "ACTIVE":
            raise _err("CertificateStateException", "DeleteCertificate", "active")
        if self._holders(arn) or self.cert_policies.get(arn):
            raise _err("DeleteConflictException", "DeleteCertificate", "attached")
        del self.certs[arn]
        self.cert_policies.pop(arn, None)
        return {}

    def delete_thing(self, **kw):
        self._call("delete_thing", kw)
        name = kw["thingName"]
        if name not in self.things:
            raise _typed("ResourceNotFoundException", "DeleteThing")
        if self.attach.get(name):
            raise _err("InvalidRequestException", "DeleteThing", "principals attached")
        del self.things[name]
        self.attach.pop(name, None)
        return {}


# ── moto tables ───────────────────────────────────────────────────────────

def _t(name, keys, types, gsis=(), stream=False):
    spec = {
        "TableName": f"cms-staging-{name}",
        "KeySchema": [{"AttributeName": k, "KeyType": kt} for k, kt in keys],
        "AttributeDefinitions": [{"AttributeName": a, "AttributeType": ty} for a, ty in types.items()],
        "BillingMode": "PAY_PER_REQUEST",
    }
    if gsis:
        spec["GlobalSecondaryIndexes"] = [
            {"IndexName": n, "KeySchema": [{"AttributeName": k, "KeyType": kt} for k, kt in ks],
             "Projection": {"ProjectionType": pt}} for n, ks, pt in gsis]
    return spec


def _tx(prefix, name, keys, types, gsis=()):
    """Table spec with a custom service prefix (e.g. 'vsa', 'dms')."""
    spec = {
        "TableName": f"{prefix}-staging-{name}",
        "KeySchema": [{"AttributeName": k, "KeyType": kt} for k, kt in keys],
        "AttributeDefinitions": [{"AttributeName": a, "AttributeType": ty}
                                  for a, ty in types.items()],
        "BillingMode": "PAY_PER_REQUEST",
    }
    if gsis:
        spec["GlobalSecondaryIndexes"] = [
            {"IndexName": n,
             "KeySchema": [{"AttributeName": k, "KeyType": kt} for k, kt in ks],
             "Projection": {"ProjectionType": pt}}
            for n, ks, pt in gsis]
    return spec


H, R = "HASH", "RANGE"
TABLES = [
    _t("storage-vehicles", [("vehicleId", H)], {"vehicleId": "S", "vin": "S"},
       [("vin-index", [("vin", H)], "KEYS_ONLY")]),
    _t("storage-fleet-enrollment", [("PK", H), ("SK", R)],
       {"PK": "S", "SK": "S", "vehicleId": "S", "fleetId": "S"},
       [("vehicleId-index", [("vehicleId", H), ("fleetId", R)], "ALL")]),
    _t("storage-fleets", [("fleetId", H)], {"fleetId": "S"}),
    _t("storage-telemetry", [("vehicleId", H), ("timestamp", R)],
       {"vehicleId": "S", "timestamp": "N"}),
    _t("storage-dtc-history", [("vehicleId", H), ("timestamp", R)],
       {"vehicleId": "S", "timestamp": "N"}),
    _t("storage-service-history", [("vehicleId", H), ("serviceDate", R)],
       {"vehicleId": "S", "serviceDate": "S"}),
    _t("storage-safety-events", [("eventId", H)], {"eventId": "S", "vehicleId": "S"},
       [("vehicleId-index", [("vehicleId", H)], "ALL")]),
    _t("storage-maintenance-alerts", [("alertId", H)], {"alertId": "S", "vehicleId": "S"},
       [("vehicleId-index", [("vehicleId", H)], "ALL")]),
    _t("storage-trips", [("tripId", H)], {"tripId": "S", "vehicleId": "S"},
       [("vehicleId-index", [("vehicleId", H)], "ALL")]),
    _t("storage-commands", [("commandId", H)], {"commandId": "S", "vehicleId": "S"},
       [("vehicleId-index", [("vehicleId", H)], "ALL")]),
    _t("storage-charging-sessions", [("vehicleId", H), ("sessionStartTime", R)],
       {"vehicleId": "S", "sessionStartTime": "S"}),
    _t("storage-vehicle-certificates", [("vehicleId", H)], {"vehicleId": "S"}),
    # --- D2 key-rewrite surfaces (real key schemas — describe-table 2026-10-28) -
    _t("storage-vehicle-snapshot", [("vehicleId", H)], {"vehicleId": "S"}),
    _t("storage-record-coverage", [("vehicleId", H), ("coverageKey", R)],
       {"vehicleId": "S", "coverageKey": "S"}),
    _t("storage-safety-events-latest", [("vehicleId", H)], {"vehicleId": "S"}),
    _t("storage-maintenance-alerts-latest", [("vehicleId", H)], {"vehicleId": "S"}),
    # storage-live-plan: keyed (planDate HASH, sk RANGE) — no vehicle GSI.
    _t("storage-live-plan", [("planDate", H), ("sk", R)],
       {"planDate": "S", "sk": "S"}),
    # --- D2 attr-update surfaces (real key schemas) --------------------------
    # storage-maintenance-alerts-counted: alertId HASH only, no GSI.
    _t("storage-maintenance-alerts-counted", [("alertId", H)], {"alertId": "S"}),
    # storage-pm-plans: (fleetId HASH, planId RANGE), no GSI.
    _t("storage-pm-plans", [("fleetId", H), ("planId", R)],
       {"fleetId": "S", "planId": "S"}),
    _t("storage-geofences", [("geofenceId", H)], {"geofenceId": "S", "vehicleId": "S"},
       [("vehicleId-index", [("vehicleId", H)], "ALL")]),
    # -----------------------------------------------------------------------
    _t("storage-subscriptions", [("vehicleId", H)], {"vehicleId": "S"}),
    _t("storage-drivers", [("driverId", H)], {"driverId": "S"}),
    _t(f"storage-subscriptions-{REGION}-{ACCOUNT}", [("subscription_id", H)],
       {"subscription_id": "S"}),
    _t(f"storage-vehicle-availability-{REGION}-{ACCOUNT}", [("vin", H)], {"vin": "S"}),
    _t("campaigns", [("campaignId", H)],
       {"campaignId": "S", "sourceFleetId": "S", "targetArn": "S", "status": "S"},
       [("sourceFleetId-index", [("sourceFleetId", H)], "ALL"),
        ("targetArn-index", [("targetArn", H)], "ALL"),
        ("status-index", [("status", H)], "ALL")]),
]

# Cross-service D2 tables (VSA and DMS prefix) — real key schemas.
_CROSS_TABLES = [
    # vsa-avx-findings: finding_id HASH + by_vehicle + by_vin GSIs.
    _tx("vsa", "avx-findings", [("finding_id", H)],
        {"finding_id": "S", "vehicle_id": "S", "vin": "S"},
        [("by_vehicle", [("vehicle_id", H)], "ALL"),
         ("by_vin", [("vin", H)], "ALL")]),
    # vsa-rsa-dispatch: dispatchId HASH + status-createdAt-index.
    _tx("vsa", "rsa-dispatch", [("dispatchId", H)],
        {"dispatchId": "S", "status": "S", "createdAt": "S"},
        [("status-createdAt-index", [("status", H), ("createdAt", R)], "ALL")]),
    # vsa-triage-decisions: sessionId HASH, no GSI.
    _tx("vsa", "triage-decisions", [("sessionId", H)], {"sessionId": "S"}),
    # dms-telematics-events: (vehicle_vin HASH, event_ts RANGE) + dealer/dtc indexes.
    _tx("dms", "telematics-events", [("vehicle_vin", H), ("event_ts", R)],
        {"vehicle_vin": "S", "event_ts": "N", "dealer_id": "S", "dtc_code": "S"},
        [("dealer-fresh-index", [("dealer_id", H), ("event_ts", R)], "ALL"),
         ("dtc-index", [("dtc_code", H), ("event_ts", R)], "ALL")]),
]


def create_cms_tables(ddb_client) -> None:
    for spec in TABLES + _CROSS_TABLES:
        ddb_client.create_table(**spec)


def dumps(o) -> str:
    return json.dumps(o, default=str, sort_keys=True)


# ── ECS fake (for migration preflight tests) ──────────────────────────────

class FakeECS:
    """Minimal ECS fake supporting list_tasks / describe_tasks (read-only).

    Used to simulate running simulation tasks for preflight checks in
    migrate_vehicle_id.py.  The simulation lambda sets
    group=f"sim:{vehicle_id}" on every RunTask call.  FWE agent tasks set
    VEHICLE_NAME=f"{vin}-<suffix>" in container overrides (no group field).

    page_size: maximum ARNs returned per list_tasks page (default 100, matches
    real ECS API limit).  Lower values let tests exercise pagination cheaply.
    describe_calls: incremented on every describe_tasks call so tests can
    assert the number of chunks used.
    """

    def __init__(self):
        self.tasks: dict[str, dict] = {}      # arn -> task dict
        self.page_size: int = 100             # configurable for pagination tests
        self.describe_calls: int = 0          # count describe_tasks invocations

    def add_task(self, arn: str, group: str = "", status: str = "RUNNING",
                 vehicle_name: str | None = None) -> None:
        """Add a task to the fake cluster.

        vehicle_name: if set, adds a VEHICLE_NAME env var to the first
        container override (simulates a FWE agent task).  Only VEHICLE_NAME
        is stored; no other secret-carrying override values are kept.
        """
        task: dict = {
            "taskArn": arn,
            "group": group,
            "lastStatus": status,
            "clusterArn": arn.split("task/")[0] if "task/" in arn else "",
        }
        if vehicle_name is not None:
            task["overrides"] = {
                "containerOverrides": [{
                    "name": "sim",
                    "environment": [{"name": "VEHICLE_NAME", "value": vehicle_name}],
                }]
            }
        self.tasks[arn] = task

    def list_tasks(self, **kw) -> dict:
        """Return up to self.page_size ARNs, filtered by desiredStatus.

        Supports nextToken (an integer offset encoded as a string) so the
        preflight can page through large task lists.
        """
        desired = kw.get("desiredStatus", "")
        all_arns = [
            arn for arn, task in sorted(self.tasks.items())
            if not desired or task.get("lastStatus") == desired
        ]
        start = int(kw["nextToken"]) if kw.get("nextToken") else 0
        page = all_arns[start:start + self.page_size]
        end = start + self.page_size
        return {
            "taskArns": page,
            "nextToken": str(end) if end < len(all_arns) else "",
        }

    def describe_tasks(self, **kw) -> dict:
        self.describe_calls += 1
        arns = kw.get("tasks", [])
        return {
            "tasks": [self.tasks[a] for a in arns if a in self.tasks],
            "failures": [],
        }


class FakeIdp:
    """Minimal Cognito IDP fake.  Lists the two standard stage pools with no users.

    Used as the default ``_idp`` patch so that --apply tests that do not care
    about Cognito resolve the pool names successfully and skip quietly.
    """

    def __init__(self, stage: str = "staging",
                 extra_pools: list[tuple[str, str]] | None = None):
        self._pools = [
            (f"cms-{stage}-ui-users", f"P_CMS_{stage}"),
            (f"vsa-{stage}-meridian-fleet", f"P_AVX_{stage}"),
        ]
        if extra_pools:
            self._pools.extend(extra_pools)
        self.users: dict[str, dict] = {pid: {} for _, pid in self._pools}
        self.calls: list[tuple[str, str]] = []

    def list_user_pools(self, MaxResults=60, NextToken=None):
        return {"UserPools": [{"Name": n, "Id": i} for n, i in self._pools]}

    def get_paginator(self, op):
        return self

    def paginate(self, UserPoolId, **_):
        yield {"Users": [
            {"Username": u,
             "Attributes": [{"Name": "custom:vehicleId", "Value": v}]}
            for u, v in self.users.get(UserPoolId, {}).items()
        ]}

    def admin_update_user_attributes(self, UserPoolId, Username, UserAttributes):
        self.calls.append((UserPoolId, Username))
        for a in UserAttributes:
            if a["Name"] == "custom:vehicleId":
                self.users[UserPoolId][Username] = a["Value"]
        return {}
