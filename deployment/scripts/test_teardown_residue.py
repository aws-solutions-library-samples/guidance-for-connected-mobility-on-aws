"""Teardown residue (prompt 382 items 1 and 3): vehicle IoT things, certificates and secrets, retained user pools and
buckets, and the audit's ECS / IoT / secret / log-group coverage. Fake AWS; no AWS call.

Issues: 2026-12-16-teardown-leaves-vehicle-identities-and-retained-resources (item 1),
2026-12-16-audit-misses-ecs-iot-vehicle-certs (item 3).

Run: cd deployment && .venv/bin/python -m pytest scripts/test_teardown_residue.py -q

MUTANTS: .kiro/specs/2026-12-16-teardown-audit-hygiene/mutants.txt (each caught here).
"""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audit_region_orphans as audit  # noqa: E402
import teardown_region  # noqa: E402
import teardown_region_force as force  # noqa: E402
import teardown_residue as residue  # noqa: E402

R = "ap-northeast-1"
CERT = f"arn:aws:iot:{R}:123456789012:cert/"
MUTATING = {"detach_policy", "detach_thing_principal", "update_certificate", "delete_certificate", "delete_thing",
            "delete_secret", "delete_policy", "delete_user_pool", "delete_user_pool_domain", "update_user_pool",
            "delete_table", "delete_log_group", "delete_bucket", "delete_objects", "delete_stack", "update_table",
            "stop_application", "stop_task", "delete_function", "delete_network_interface", "delete_agent"}


def _err(code: str, op: str = "op") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


class Pager:
    def __init__(self, fn):
        self.fn = fn

    def paginate(self, **kw):
        return self.fn(**kw)


class FakeAws:
    """Records every call as (service, op, kwargs).

    rows: certificate-table items (attr -> str, or {"S": json} for retiredSupersededArns); secrets: names;
    things: name -> {"vehicleId", "principals": [arns]}; policies: cert arn -> [names];
    pools: id -> {"Name", "Domain"?, "DeletionProtection"?}; buckets: name -> Region; clusters: name -> status;
    errors: op -> exception (raised every time) or [exceptions] (raised once each, then the call succeeds)."""

    def __init__(self, rows=(), secrets=(), things=None, policies=None, pools=None, buckets=None, clusters=None,
                 log_groups=(), errors=None):
        self.rows, self.secret_names = list(rows), list(secrets)
        self.things = {k: dict(v) for k, v in (things or {}).items()}
        self.policies = policies or {}
        self.pools = pools or {}
        self.buckets = buckets or {}
        self.clusters = clusters or {}
        self.log_groups = list(log_groups)
        self.errors = dict(errors or {})
        self.calls: list[tuple[str, str, dict]] = []
        self.deleted_certs: set[str] = set()

    def _maybe_raise(self, op, kw=None):
        e = self.errors.get(op)
        if callable(e):
            e = e(kw or {})
            if e is not None:
                raise e
            return
        if isinstance(e, list):
            if e:
                raise e.pop(0)
        elif e is not None:
            raise e

    def client(self, service, region_name=None, **_):
        fake = self

        class C:
            def __getattr__(self, op):
                fn = getattr(fake, f"{service.replace('-', '_')}__{op}", None)
                if fn is None:
                    raise AttributeError(f"{service}.{op} not faked")

                def call(**kw):
                    fake.calls.append((service, op, kw))
                    fake._maybe_raise(op, kw)
                    return fn(**kw)
                return call

            def get_paginator(self, op):
                def run(**kw):
                    fake.calls.append((service, f"paginate:{op}", kw))
                    fake._maybe_raise(op)
                    return getattr(fake, f"{service.replace('-', '_')}__page_{op}")(**kw)
                return Pager(run)
        return C()

    def mutations(self):
        return [(s, o, k) for s, o, k in self.calls if o in MUTATING]

    def ops(self, op):
        return [k for _, o, k in self.calls if o == op]

    # ---- dynamodb / secretsmanager
    def dynamodb__page_scan(self, **kw):
        def attr(v):
            return v if isinstance(v, dict) else {"S": v}
        return [{"Items": [{k: attr(v) for k, v in r.items()} for r in self.rows]}]

    def secretsmanager__page_list_secrets(self, Filters, **kw):
        # The name filter is a word-prefix match, so it can return more; the code re-checks.
        return [{"SecretList": [{"Name": n} for n in self.secret_names]}]

    def secretsmanager__delete_secret(self, SecretId, **kw):
        self.secret_names = [n for n in self.secret_names if n != SecretId]
        return {}

    # ---- iot
    def iot__list_things(self, attributeName=None, attributeValue=None, **kw):
        return {"things": [{"thingName": n} for n, t in self.things.items()
                           if attributeName is None or t.get("vehicleId") == attributeValue]}

    def iot__page_list_things(self, **kw):
        return [{"things": [{"thingName": n} for n in self.things]}]

    def iot__describe_thing(self, thingName):
        if thingName not in self.things:
            raise _err("ResourceNotFoundException")
        return {"attributes": {"vehicleId": self.things[thingName].get("vehicleId")}}

    def iot__list_thing_principals(self, thingName, **kw):
        return {"principals": list(self.things[thingName].get("principals", []))}

    def iot__list_principal_things(self, principal, **kw):
        if principal.rsplit("/", 1)[-1] in self.deleted_certs:
            raise _err("ResourceNotFoundException")
        return {"things": [n for n, t in self.things.items() if principal in t.get("principals", [])]}

    def iot__list_attached_policies(self, target, **kw):
        return {"policies": [{"policyName": p} for p in self.policies.get(target, [])]}

    def iot__describe_certificate(self, certificateId):
        known = {r.get("certificateArn", "").rsplit("/", 1)[-1] for r in self.rows}
        if certificateId not in known:
            raise _err("ResourceNotFoundException")
        return {"certificateDescription": {"status": "ACTIVE"}}

    def iot__detach_policy(self, **kw): return {}

    def iot__detach_thing_principal(self, thingName, principal):
        self.things[thingName]["principals"] = [p for p in self.things[thingName].get("principals", []) if p != principal]
        return {}

    def iot__update_certificate(self, **kw): return {}

    def iot__delete_certificate(self, certificateId):
        self.deleted_certs.add(certificateId)
        return {}

    def iot__delete_thing(self, thingName):
        self.things.pop(thingName, None)
        return {}

    # ---- cognito
    def cognito_idp__list_user_pools(self, **kw):
        return {"UserPools": [{"Id": i, "Name": p["Name"]} for i, p in self.pools.items()]}

    def cognito_idp__describe_user_pool(self, UserPoolId):
        if UserPoolId not in self.pools:
            raise _err("ResourceNotFoundException")
        return {"UserPool": {"Id": UserPoolId, **self.pools[UserPoolId]}}

    def cognito_idp__delete_user_pool_domain(self, **kw): return {}
    def cognito_idp__update_user_pool(self, **kw): return {}
    def cognito_idp__delete_user_pool(self, **kw): return {}

    # ---- s3
    def s3__list_buckets(self, Prefix=None, BucketRegion=None, **kw):
        # Pretends the server ignores the filters, so the code's own checks are what count.
        return {"Buckets": [{"Name": n} for n in self.buckets]}

    def _bucket(self, name):
        v = self.buckets[name]
        return (v, {"aws:cloudformation:stack-name": "cms-test-x"}) if isinstance(v, str) else v

    def s3__get_bucket_location(self, Bucket):
        region = self._bucket(Bucket)[0]
        return {"LocationConstraint": None if region == "us-east-1" else region}

    def s3__get_bucket_tagging(self, Bucket):
        tags = self._bucket(Bucket)[1]
        if tags is None:
            raise _err("NoSuchTagSet")
        return {"TagSet": [{"Key": k, "Value": v} for k, v in tags.items()]}

    def s3__page_list_object_versions(self, Bucket):
        return [{"Versions": [{"Key": "k", "VersionId": "v1"}], "DeleteMarkers": []}]

    def s3__delete_objects(self, **kw): return {}
    def s3__delete_bucket(self, **kw): return {}

    # ---- ecs / logs
    def ecs__page_list_clusters(self, **kw):
        names = list(self.clusters)
        return [{"clusterArns": [f"arn:aws:ecs:r:1:cluster/{n}" for n in names[:1]]},
                {"clusterArns": [f"arn:aws:ecs:r:1:cluster/{n}" for n in names[1:]]}]

    def ecs__describe_clusters(self, clusters):
        return {"clusters": [{"clusterArn": a, "clusterName": a.rsplit("/", 1)[-1],
                              "status": self.clusters[a.rsplit("/", 1)[-1]], "runningTasksCount": 2}
                             for a in clusters]}

    def ecs__page_list_task_definition_families(self, **kw):
        return [{"families": []}]

    def logs__page_describe_log_groups(self, logGroupNamePrefix):
        return [{"logGroups": [{"logGroupName": n} for n in self.log_groups if n.startswith(logGroupNamePrefix)]}]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(residue, "_sleep", lambda s: None)


def _patched(fake):
    return patch.object(residue.boto3, "client", side_effect=fake.client)


def _world(**over):
    """Stage `test`'s car V1 (thing V1, cert c1, an old rotation cert c1old on the thing too); a car V2 whose thing
    also carries another stage's cert; a thing V3 whose vehicleId attribute points elsewhere; a secret-only car V4
    whose thing V4 has no certificate and no row; secrets for V1, V2, V4 and another stage's car."""
    kw = dict(
        rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1",
               "rotationOldCertificateArn": CERT + "c1old"},
              {"vehicleId": "V2", "thingName": "V2", "certificateArn": CERT + "c2"},
              {"vehicleId": "V3", "thingName": "V3"},
              {"vehicleId": "V5", "thingName": "V5", "certificateArn": CERT + "c5",
               "retiredSupersededArns": {"S": json.dumps([CERT + "c5sup"])}}],
        secrets=["cms/test/vehicle-cert/V1", "cms/test/vehicle-cert/V2", "cms/test/vehicle-cert/V4",
                 "cms/testing/vehicle-cert/V9", "cms/test/vehicle-cert/"],
        things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1", CERT + "c1old"]},
                "V2": {"vehicleId": "V2", "principals": [CERT + "c2", CERT + "foreign"]},
                "V3": {"vehicleId": "OTHER", "principals": []},
                "V4": {"vehicleId": "V4", "principals": []},
                "V5": {"vehicleId": "V5", "principals": [CERT + "c5", CERT + "c5sup"]}},
        policies={CERT + "c1": ["CMS-Vehicle-IoT-Policy-Scoped", "CMS-Vehicle-IoT-Policy-Sim"]})
    kw.update(over)
    return FakeAws(**kw)


def _collect(fake, stage="test"):
    with _patched(fake):
        ids, err = residue.collect_identities(R, stage)
    assert err is None, err
    return ids


def _delete(fake, dry_run=False):
    ids = _collect(fake)
    with _patched(fake):
        return residue.delete_vehicle_identities(R, "test", ids, dry_run)


# ======================================================================== item 1: collect
def test_collect_reads_rows_rotation_certs_and_only_this_stages_secrets():
    ids = _collect(_world())
    assert ids["secrets"] == ["cms/test/vehicle-cert/V1", "cms/test/vehicle-cert/V2", "cms/test/vehicle-cert/V4"]
    assert set(ids["vehicles"]) == {"V1", "V2", "V3", "V4", "V5"}
    assert ids["vehicles"]["V1"] == {"things": {"V1"}, "certs": {CERT + "c1", CERT + "c1old"}}
    assert ids["vehicles"]["V5"]["certs"] == {CERT + "c5", CERT + "c5sup"}


@pytest.mark.parametrize("op", ["scan", "list_secrets"])
def test_collect_listing_error_fails_closed(op):
    fake = _world(errors={op: _err("AccessDeniedException")})
    with _patched(fake):
        ids, err = residue.collect_identities(R, "test")
    assert err and ids == {"vehicles": {}, "secrets": []}


def test_missing_certificate_table_is_not_an_error():
    fake = _world(errors={"scan": _err("ResourceNotFoundException")})
    with _patched(fake):
        ids, err = residue.collect_identities(R, "test")
    assert err is None and set(ids["vehicles"]) == {"V1", "V2", "V4"}


# ======================================================================== item 1: plan and delete
def test_plan_deletes_only_verified_things_and_takes_our_cert_off_a_shared_thing():
    fake = _world()
    ids = _collect(fake)
    with _patched(fake):
        plan, skipped, foreign = residue.plan_vehicle_identities(R, ids)
    things = {e["thing"]: e["certs"] for e in plan if e["thing"]}
    assert things == {"V1": [CERT + "c1", CERT + "c1old"], "V5": [CERT + "c5", CERT + "c5sup"]}
    assert skipped == {}
    assert any("thing V3" in n for n in foreign) and any("thing V4: no recorded certificate" in n for n in foreign)
    # c2 is ours, on the shared thing V2: planned on its own, so it is detached from V2 and deleted.
    assert {"vehicleId": "V2", "thing": None, "certs": [CERT + "c2"]} in plan


def test_delete_order_and_scope():
    fake = _world()
    assert _delete(fake) is True   # V3/V4 are not this stage's; V2's cert is removed from the shared thing
    muts = [(o, k) for _, o, k in fake.mutations()]
    assert ("detach_policy", {"policyName": "CMS-Vehicle-IoT-Policy-Scoped", "target": CERT + "c1"}) in muts
    # Both CMS device policies come off (issue 2026-12-17-device-policy-sim-client-ids-any-cert).
    assert ("detach_policy", {"policyName": "CMS-Vehicle-IoT-Policy-Sim", "target": CERT + "c1"}) in muts
    assert ("update_certificate", {"certificateId": "c1", "newStatus": "INACTIVE"}) in muts
    order = [o for o, _ in muts]
    assert order.index("detach_thing_principal") < order.index("delete_certificate") < order.index("delete_thing")
    assert {k["thingName"] for o, k in muts if o == "delete_thing"} == {"V1", "V5"}
    assert {k["certificateId"] for o, k in muts if o == "delete_certificate"} == {"c1", "c1old", "c2", "c5", "c5sup"}
    assert ("detach_thing_principal", {"thingName": "V2", "principal": CERT + "c2"}) in muts
    assert fake.things["V2"]["principals"] == [CERT + "foreign"]          # the other stage's cert stays on V2
    assert {k["SecretId"] for o, k in muts if o == "delete_secret"} == {
        "cms/test/vehicle-cert/V1", "cms/test/vehicle-cert/V2", "cms/test/vehicle-cert/V4"}
    assert all(k.get("ForceDeleteWithoutRecovery") is True for o, k in muts if o == "delete_secret")
    assert "delete_policy" not in order


def test_a_rerun_converges():
    fake = _world()
    assert _delete(fake) is True
    before = len(fake.mutations())
    assert _delete(fake) is True
    assert [o for _, o, _ in fake.mutations()[before:]] == []


def test_not_this_stages_things_dont_fail_the_run():
    """Review c2 W2 probes A and B: another vehicle's thing a row names, and another stage's thing with the same
    vehicleId, are left alone without failing; the stage's own thing and certificate still go."""
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "RENAMED", "certificateArn": CERT + "c1"},
                        {"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1"}],
                  secrets=["cms/test/vehicle-cert/V1"],
                  things={"RENAMED": {"vehicleId": "SOMEONE-ELSE", "principals": [CERT + "theirs"]},
                          "V1": {"vehicleId": "V1", "principals": [CERT + "c1"]},
                          "V1-OTHER-STAGE": {"vehicleId": "V1", "principals": [CERT + "zz"]}})
    assert _delete(fake) is True
    assert {k["thingName"] for k in fake.ops("delete_thing")} == {"V1"}
    assert "RENAMED" in fake.things and "V1-OTHER-STAGE" in fake.things


def test_our_cert_on_another_vehicles_thing_fails_the_vehicle():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1"}],
                  secrets=["cms/test/vehicle-cert/V1"],
                  things={"V1": {"vehicleId": "V1", "principals": []},
                          "OTHER": {"vehicleId": "Z", "principals": [CERT + "c1"]}})
    fake.rows.append({"vehicleId": "V1", "thingName": "OTHER"})
    assert _delete(fake) is False
    assert fake.ops("delete_certificate") == [] and fake.ops("delete_secret") == []


def test_dry_run_mutates_nothing():
    fake = _world()
    _delete(fake, dry_run=True)
    assert fake.mutations() == []


def test_a_cert_on_another_kept_thing_is_not_deleted_and_its_thing_stays():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1"}], secrets=[],
                  things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1"]},
                          "OTHERCAR": {"vehicleId": "Z", "principals": [CERT + "c1"]}})
    assert _delete(fake) is False
    assert fake.ops("delete_certificate") == [] and fake.ops("delete_thing") == []


@pytest.mark.parametrize("op", ["list_things", "describe_thing", "list_thing_principals", "list_principal_things"])
def test_iot_listing_errors_leave_the_vehicle_and_its_secret(op):
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1"}],
                  secrets=["cms/test/vehicle-cert/V1"],
                  things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1"]}},
                  errors={op: _err("ThrottlingException")})
    assert _delete(fake) is False
    assert fake.ops("delete_thing") == [] and fake.ops("delete_certificate") == []
    assert fake.ops("delete_secret") == []


def test_eventual_consistency_is_retried():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1"}],
                  secrets=["cms/test/vehicle-cert/V1"],
                  things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1"]}},
                  errors={"delete_certificate": [_err("DeleteConflictException")] * 2,
                          "delete_thing": [_err("InvalidRequestException")] * 3})
    assert _delete(fake) is True
    assert len(fake.ops("delete_certificate")) == 3 and len(fake.ops("delete_thing")) == 4
    assert fake.ops("delete_secret") == [{"SecretId": "cms/test/vehicle-cert/V1", "ForceDeleteWithoutRecovery": True}]


def test_a_delete_that_keeps_failing_keeps_the_secret():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1"}],
                  secrets=["cms/test/vehicle-cert/V1"],
                  things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1"]}},
                  errors={"delete_thing": _err("InvalidRequestException")})
    assert _delete(fake) is False
    assert len(fake.ops("delete_thing")) == residue.RETRY_ATTEMPTS
    assert fake.ops("delete_secret") == []


# ======================================================================== item 1: pools and buckets sweep
def _pool_world():
    return FakeAws(pools={"p1": {"Name": "cms-test-ui-users", "Domain": "cms-test-x", "DeletionProtection": "ACTIVE"},
                          "p2": {"Name": "cms-testing-ui-users"}, "p3": {"Name": "avx-users"}},
                   buckets={"cms-test-ui-frontend-x": R, "cms-test-kb-y": R, "cms-test-elsewhere": "us-west-2",
                            "cms-testing-z": R, "avx-test-q": R,
                            "cms-test-device-farm-ipa-123456789012": (R, None),            # operator's, untagged
                            "cms-test-other-stack": (R, {"aws:cloudformation:stack-name": "dms-test-y"}),
                            "cms-test-manual-x": (R, None),                                  # untagged, not on the operator list
                            "cms-test-other-cms-stage": (R, {"aws:cloudformation:stack-name": "cms-testing-ui"}),
                            "cms-test-untagged-tags": (R, {"team": "x"})})


def test_sweep_deletes_only_this_stages_pools_and_buckets_in_this_region():
    fake = _pool_world()
    with _patched(fake):
        assert residue.sweep_stage_pools_and_buckets(R, "test", False) is True
    assert [o for _, o, _ in fake.mutations() if "pool" in o] == ["delete_user_pool_domain", "update_user_pool",
                                                                    "delete_user_pool"]
    assert fake.ops("delete_user_pool") == [{"UserPoolId": "p1"}]
    assert {k["Bucket"] for k in fake.ops("delete_bucket")} == {"cms-test-ui-frontend-x", "cms-test-kb-y"}
    assert fake.ops("delete_objects")  # emptied first


def test_sweep_dry_run_mutates_nothing():
    fake = _pool_world()
    with _patched(fake):
        residue.sweep_stage_pools_and_buckets(R, "test", True)
    assert fake.mutations() == []


@pytest.mark.parametrize("op", ["list_user_pools", "list_buckets", "delete_user_pool", "delete_bucket",
                                "describe_user_pool", "get_bucket_location", "get_bucket_tagging"])
def test_sweep_errors_are_reported(op):
    fake = _pool_world()
    fake.errors[op] = _err("AccessDeniedException")
    with _patched(fake):
        assert residue.sweep_stage_pools_and_buckets(R, "test", False) is False


# ======================================================================== item 1: wiring in both mains
def _force_main(fake, argv_extra=(), tiers_ok=True, remaining=()):
    order = []
    argv = ["prog", "--region", R, "--stage", "test", "--skip-bedrock", "--skip-iam-role", *argv_extra]
    real_collect = residue.collect_identities
    with patch.object(sys, "argv", argv), patch.object(force.boto3, "client", side_effect=fake.client), \
         _patched(fake), \
         patch.object(force, "owner_region_check", return_value=(None, False)), \
         patch.object(force, "unlisted_stacks", return_value=[]), \
         patch.object(force, "unlisted_stacks_checked", return_value=(list(remaining), None)), \
         patch.object(residue, "collect_identities", side_effect=lambda *a: order.append("collect") or real_collect(*a)), \
         patch.object(force, "delete_tier", side_effect=lambda *a, **k: order.append("tier") or tiers_ok), \
         patch.object(force, "delete_orphaned_log_groups"), \
         patch.object(force, "delete_orphaned_ddb_tables", side_effect=lambda *a, **k: order.append(("tables", k))):
        rc = force.main()
    return rc, order


def test_force_dry_run_mutates_nothing():
    fake = _world(pools={"p1": {"Name": "cms-test-ui-users"}}, buckets={"cms-test-b": R})
    rc, order = _force_main(fake, ["--dry-run"])
    assert fake.mutations() == []
    assert fake.ops("delete_thing") == []


def test_force_collects_first_then_identities_before_the_table_sweep():
    fake = _world()
    fake.errors["delete_thing"] = _err("InvalidRequestException")   # V1's thing won't go
    rc, order = _force_main(fake)
    assert order[0] == "collect" and "tier" in order
    assert rc == 1   # V1's thing residue
    # the identity step failed for some vehicles: the certificate table is kept for a re-run
    assert order[-1] == ("tables", {"keep": ("cms-test-storage-vehicle-certificates",)})
    assert fake.ops("delete_thing")


def test_force_clean_run_drops_the_certificate_table():
    fake = _world(rows=[], secrets=["cms/test/vehicle-cert/V9"], things={})
    rc, order = _force_main(fake)
    assert rc == 0 and order[-1] == ("tables", {"keep": ()})


@pytest.mark.parametrize("kw", [{"tiers_ok": False}, {"remaining": ["cms-test-lks"]}])
def test_force_sweeps_nothing_when_stacks_are_left(kw):
    fake = _world(pools={"p1": {"Name": "cms-test-ui-users"}}, buckets={"cms-test-b": R})
    rc, order = _force_main(fake, **kw)
    assert fake.mutations() == []


def test_force_collect_error_deletes_no_identity_and_fails():
    fake = _world(errors={"scan": _err("AccessDeniedException")})
    rc, order = _force_main(fake)
    assert rc == 1 and fake.ops("delete_thing") == [] and fake.ops("delete_secret") == []
    assert order[-1] == ("tables", {"keep": ("cms-test-storage-vehicle-certificates",)})


def _tr_main(fake, dry_run, tier_ok=True):
    order = []
    argv = ["prog", "--region", R, "--stage", "test"] + (["--dry-run"] if dry_run else [])
    real_collect = residue.collect_identities
    cf = fake.client("cloudformation")
    with patch.object(sys, "argv", argv), patch.object(teardown_region.boto3, "client", side_effect=fake.client), \
         _patched(fake), patch("builtins.input", return_value=R), \
         patch.object(force, "owner_region_refusal", return_value=None), \
         patch.object(force, "unlisted_stacks", return_value=[]), \
         patch.object(force, "unlisted_stacks_checked", return_value=([], None)), \
         patch.object(force, "stack_exists", return_value=None), \
         patch.object(residue, "collect_identities", side_effect=lambda *a: order.append("collect") or real_collect(*a)), \
         patch.object(teardown_region, "delete_tier", side_effect=lambda *a, **k: order.append("tier") or tier_ok), \
         patch.object(teardown_region, "delete_orphaned_log_groups"), \
         patch.object(teardown_region, "delete_orphaned_tables", side_effect=lambda *a: order.append(("tables", a))), \
         patch.object(teardown_region, "delete_orphaned_secrets"):
        try:
            teardown_region.main()
            rc = 0
        except SystemExit as e:
            rc = e.code
    return rc, order


def test_teardown_region_dry_run_mutates_nothing_and_lists_identities(capsys):
    fake = _world(pools={"p1": {"Name": "cms-test-ui-users"}}, buckets={"cms-test-b": R})
    rc, order = _tr_main(fake, dry_run=True)
    assert fake.mutations() == []
    out = capsys.readouterr().out
    assert "deleting IoT thing V1" in out and "deleting retained user pool cms-test-ui-users" in out
    assert "tier" not in order


def test_teardown_region_collects_before_the_tiers_and_keeps_the_table_on_residue():
    fake = _world()
    fake.errors["delete_thing"] = _err("InvalidRequestException")   # V1's thing won't go
    rc, order = _tr_main(fake, dry_run=False)
    assert order[0] == "collect" and order[1] == "tier"
    assert rc == 1
    assert order[-1] == ("tables", (R, "test", ("cms-test-storage-vehicle-certificates",)))
    assert fake.ops("delete_thing")


def test_teardown_region_clean_run_drops_the_table():
    rc, order = _tr_main(_world(), dry_run=False)
    assert rc == 0 and order[-1] == ("tables", (R, "test", ()))


def test_teardown_region_collect_error_deletes_nothing_and_exits_1():
    fake = _world(errors={"list_secrets": _err("AccessDeniedException")})
    rc, order = _tr_main(fake, dry_run=False)
    assert rc == 1 and fake.ops("delete_thing") == [] and fake.ops("delete_secret") == []
    assert order[-1] == ("tables", (R, "test", ("cms-test-storage-vehicle-certificates",)))


def test_teardown_region_tier_failure_sweeps_nothing():
    fake = _world(pools={"p1": {"Name": "cms-test-ui-users"}}, buckets={"cms-test-b": R})
    rc, order = _tr_main(fake, dry_run=False, tier_ok=False)
    assert rc == 1 and fake.mutations() == []


def test_teardown_region_deletes_a_stacks_retain_buckets_with_it():
    """teardown_region.delete_tier used to only empty a stack's buckets, so Retain buckets outlived it."""
    from unittest.mock import MagicMock
    cf = MagicMock()
    cf.meta.region_name = R
    cf.describe_stacks.return_value = {"Stacks": [{"StackStatus": "UPDATE_COMPLETE", "Outputs": []}]}
    with patch.object(force, "stack_importers", return_value=([], None)), \
         patch.object(force, "stop_flink_apps"), patch.object(force, "stop_ecs_tasks", return_value=True), \
         patch.object(force, "stack_ecs_cluster_names", return_value=set()), \
         patch.object(force, "stack_flink_app_names", return_value=set()), \
         patch.object(force, "empty_buckets_in_stack") as buckets, \
         patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
        assert teardown_region.delete_tier(cf, ["cms-test-ui"], "test") is True
    buckets.assert_called_once_with(cf, R, "cms-test-ui", False, delete_ota_audit=False)


# ======================================================================== item 3: audit
def test_audit_ecs_paginates_and_matches_the_name_prefix():
    fake = FakeAws(clusters={"cms-test-simulation": "ACTIVE", "cms-test-ws-fanout": "ACTIVE",
                             "cms-testing-simulation": "ACTIVE", "xcms-test-y": "ACTIVE",
                             "cms-test-old": "INACTIVE"})
    with patch.object(audit.boto3, "client", side_effect=fake.client):
        out = audit.audit_ecs(R, "test")
    names = {o["name"] for o in out if o["kind"] == "ecs-cluster"}
    assert names == {"cms-test-simulation", "cms-test-ws-fanout"}
    assert all(o["details"]["runningTasksCount"] == 2 for o in out if o["kind"] == "ecs-cluster")


def test_audit_lists_vehicle_cert_secrets():
    from unittest.mock import MagicMock
    sm = MagicMock()
    sm.get_paginator.return_value.paginate.return_value = [{"SecretList": [
        {"Name": "cms/test/vehicle-cert/V1"}, {"Name": "cms/testing/vehicle-cert/V9"}, {"Name": "cms-test-x"},
        {"Name": "avx/test/x"}]}]
    with patch.object(audit.boto3, "client", return_value=sm):
        names = {o["name"] for o in audit.audit_secrets_manager(R, "test")}
    assert names == {"cms/test/vehicle-cert/V1", "cms-test-x"}


def test_audit_lists_the_stages_verified_vehicle_things_and_certs():
    fake = _world()
    with patch.object(audit.boto3, "client", side_effect=fake.client), _patched(fake):
        out = audit.audit_iot_vehicle_identities(R, "test")
    # V4 (secret-only, cert-less, no row) isn't verifiably this stage's: reported, not counted.
    assert {o["name"] for o in out if o["kind"] == "iot-thing"} == {"V1", "V2", "V5"}
    assert {o["name"] for o in out if o["kind"] == "iot-certificate"} == {"c1", "c2", "c5"}
    assert fake.mutations() == []


def test_audit_counts_an_unnamed_thing_holding_a_recorded_cert():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "OLDNAME", "certificateArn": CERT + "c1"}], secrets=[],
                  things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1"]},
                          "V1-OTHER-STAGE": {"vehicleId": "V1", "principals": [CERT + "zz"]}})
    with patch.object(audit.boto3, "client", side_effect=fake.client), _patched(fake):
        out = audit.audit_iot_vehicle_identities(R, "test")
    assert {o["name"] for o in out if o["kind"] == "iot-thing"} == {"V1"}


def test_audit_lists_auto_named_log_groups():
    fake = FakeAws(log_groups=["cms-test-ws-fanout-FanoutTaskLogGroup-abc", "cms-testing-x", "/aws/lambda/cms-test-f"])
    with patch.object(audit.boto3, "client", side_effect=fake.client):
        names = {o["name"] for o in audit.audit_log_groups(R, "test")}
    assert names == {"cms-test-ws-fanout-FanoutTaskLogGroup-abc", "/aws/lambda/cms-test-f"}


def test_teardown_sweeps_auto_named_log_groups_of_this_stage_only():
    deleted = []

    class Logs:
        def describe_log_groups(self, logGroupNamePrefix):
            names = ["cms-test-ws-fanout-FanoutTaskLogGroup-abc", "cms-testing-x"]
            return {"logGroups": [{"logGroupName": n} for n in names if n.startswith(logGroupNamePrefix)]}

        def delete_log_group(self, logGroupName):
            deleted.append(logGroupName)

    with patch.object(force.boto3, "client", return_value=Logs()):
        force.delete_orphaned_log_groups(R, "test", False)
    assert deleted == ["cms-test-ws-fanout-FanoutTaskLogGroup-abc"]


def test_categories_audit_covers_teardown():
    assert set(force.TEARDOWN_CATEGORIES) <= set(audit.AUDIT_CATEGORIES)
    assert {"iot-thing", "iot-certificate", "secrets-manager-secret", "cognito-user-pool"} <= set(
        force.TEARDOWN_CATEGORIES)


# ======================================================================== review c1 C1 follow-ups
@pytest.mark.parametrize("op", ["list_things", "describe_thing"])
def test_a_thing_that_couldnt_be_read_keeps_the_secret(op):
    """A row-named, certificate-less thing: if it can't be listed or described, the vehicle isn't clean."""
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "V1"}], secrets=["cms/test/vehicle-cert/V1"],
                  things={"V1": {"vehicleId": "V1", "principals": []}}, errors={op: _err("ThrottlingException")})
    assert _delete(fake) is False
    assert fake.ops("delete_secret") == [] and fake.ops("delete_thing") == []


def test_a_recorded_certificate_on_no_thing_is_deleted():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1",
                         "rotationOldCertificateArn": CERT + "loose"}], secrets=[],
                  things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1"]}})
    assert _delete(fake) is True
    assert {k["certificateId"] for k in fake.ops("delete_certificate")} == {"c1", "loose"}


def test_delete_rechecks_the_secret_prefix():
    fake = _world(rows=[], secrets=[], things={})
    with _patched(fake):
        residue.delete_vehicle_identities(R, "test", {"vehicles": {}, "secrets": [
            "cms/testing/vehicle-cert/V9", "cms/test/vehicle-cert/", "cms/test/vehicle-cert/V1"]}, False)
    assert [k["SecretId"] for k in fake.ops("delete_secret")] == ["cms/test/vehicle-cert/V1"]


def test_force_table_sweep_keeps_the_named_tables():
    deleted = []

    class Ddb:
        def get_paginator(self, op):
            return Pager(lambda **kw: [{"TableNames": ["cms-test-storage-vehicle-certificates", "cms-test-storage-x"]}])

        def describe_table(self, TableName):
            if TableName in deleted:
                raise _err("ResourceNotFoundException")
            return {"Table": {"TableStatus": "ACTIVE"}}

        def delete_table(self, TableName):
            deleted.append(TableName)

    with patch.object(force.boto3, "client", return_value=Ddb()):
        force.delete_orphaned_ddb_tables(R, "test", False, keep=("cms-test-storage-vehicle-certificates",))
    assert deleted == ["cms-test-storage-x"]


def test_teardown_region_table_sweep_keeps_the_named_tables():
    deleted = []

    class Ddb:
        def get_paginator(self, op):
            return Pager(lambda **kw: [{"TableNames": ["cms-test-storage-vehicle-certificates", "cms-test-storage-x"]}])

        def delete_table(self, TableName):
            deleted.append(TableName)

    with patch.object(teardown_region.boto3, "client", return_value=Ddb()):
        teardown_region.delete_orphaned_tables(R, "test", ("cms-test-storage-vehicle-certificates",))
    assert deleted == ["cms-test-storage-x"]


def test_a_failed_pool_or_bucket_sweep_fails_both_mains():
    fake = _world(rows=[], secrets=[], things={}, pools={"p1": {"Name": "cms-test-ui-users"}},
                  errors={"delete_user_pool": _err("AccessDeniedException")})
    rc, _ = _force_main(fake)
    assert rc == 1
    fake = _world(rows=[], secrets=[], things={}, pools={"p1": {"Name": "cms-test-ui-users"}},
                  errors={"delete_user_pool": _err("AccessDeniedException")})
    rc, _ = _tr_main(fake, dry_run=False)
    assert rc == 1


def test_retrying_treats_not_found_as_done():
    calls = []

    def gone(**kw):
        calls.append(kw)
        raise _err("ResourceNotFoundException")
    residue._retrying(gone, ("InvalidRequestException",), thingName="T")
    assert calls == [{"thingName": "T"}]


def test_bucket_sweep_keeps_buckets_no_stage_stack_made():
    fake = _pool_world()
    with _patched(fake):
        residue.sweep_stage_pools_and_buckets(R, "test", False)
    deleted = {k["Bucket"] for k in fake.ops("delete_bucket")}
    assert "cms-test-device-farm-ipa-123456789012" not in deleted        # untagged: operator's
    assert "cms-test-other-stack" not in deleted and "cms-test-untagged-tags" not in deleted
    assert "cms-test-manual-x" not in deleted and "cms-test-other-cms-stage" not in deleted


def test_a_pending_revin_certificate_is_recorded():
    ids = _collect(_world(rows=[{"vehicleId": "V1", "thingName": "V1", "certificateArn": CERT + "c1",
                                 "pendingCertificateArn": CERT + "pend"}], secrets=[]))
    assert ids["vehicles"]["V1"]["certs"] == {CERT + "c1", CERT + "pend"}


def test_audit_principal_read_error_is_not_counted():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "OLDNAME", "certificateArn": CERT + "c1"}], secrets=[],
                  things={"V1": {"vehicleId": "V1", "principals": [CERT + "c1"]}},
                  errors={"list_thing_principals": _err("ThrottlingException")})
    with patch.object(audit.boto3, "client", side_effect=fake.client), _patched(fake):
        out = audit.audit_iot_vehicle_identities(R, "test")
    assert [o for o in out if o["kind"] == "iot-thing"] == []


def test_an_operator_owned_name_is_kept_even_with_a_stack_tag():
    fake = FakeAws(buckets={"cms-test-device-farm-ipa-123456789012": (R, {"aws:cloudformation:stack-name": "cms-test-ui"})})
    with _patched(fake):
        assert residue.sweep_stage_pools_and_buckets(R, "test", False) is True
    assert fake.ops("delete_bucket") == []


@pytest.mark.parametrize("row_thing", ["OLDVIN", "NEWVIN"])
def test_a_teardown_mid_revin_converges(row_thing):
    """Review c3 W2 (probes P1, P1b): revin_iot step 2 cleared the old thing's vehicleId while the old certificate is
    still attached. Pending (row names the old VIN) or committed (row names the new VIN): the old thing is the
    stage's (all principals recorded, vehicleId empty) and goes too."""
    rows = [{"vehicleId": "V1", "thingName": row_thing, "certificateArn": CERT + "new",
             "oldCertificateArn": CERT + "old"}]
    fake = _world(rows=rows, secrets=["cms/test/vehicle-cert/V1"],
                  things={"OLDVIN": {"vehicleId": "", "principals": [CERT + "old"]},
                          "NEWVIN": {"vehicleId": "V1", "principals": [CERT + "new"]}})
    assert _delete(fake) is True
    assert fake.things == {}
    assert {k["certificateId"] for k in fake.ops("delete_certificate")} == {"new", "old"}
    assert fake.ops("delete_secret")
    n = len(fake.mutations())
    assert _delete(fake) is True and len(fake.mutations()) == n


def test_a_row_naming_another_stage_vehicles_thing_is_clean_first_time():
    """Review c3 S1 (probe P2)."""
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "X", "certificateArn": CERT + "c1"},
                        {"vehicleId": "V2", "thingName": "X", "certificateArn": CERT + "c2"}],
                  secrets=["cms/test/vehicle-cert/V1", "cms/test/vehicle-cert/V2"],
                  things={"X": {"vehicleId": "V2", "principals": [CERT + "c2"]}})
    assert _delete(fake) is True
    assert fake.things == {} and len(fake.ops("delete_secret")) == 2


def test_a_thing_mixing_our_and_unrecorded_certs_with_another_vehicleid_is_kept():
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "OLDVIN", "certificateArn": CERT + "c1"}],
                  secrets=["cms/test/vehicle-cert/V1"],
                  things={"OLDVIN": {"vehicleId": "", "principals": [CERT + "c1", CERT + "theirs"]}})
    assert _delete(fake) is False
    assert "OLDVIN" in fake.things and fake.ops("delete_secret") == []


def _committed_revin(oldvin_principals, errors=None):
    return _world(rows=[{"vehicleId": "V1", "thingName": "NEWVIN", "certificateArn": CERT + "new",
                         "oldCertificateArn": CERT + "old"}], secrets=["cms/test/vehicle-cert/V1"],
                  things={"OLDVIN": {"vehicleId": "", "principals": oldvin_principals},
                          "NEWVIN": {"vehicleId": "V1", "principals": [CERT + "new"]}}, errors=errors)


def test_an_unrecorded_cert_on_the_old_thing_keeps_it():
    fake = _committed_revin([CERT + "old", CERT + "theirs"])
    assert _delete(fake) is False
    assert "OLDVIN" in fake.things and fake.ops("delete_secret") == []


def test_an_unreadable_old_thing_is_kept():
    fake = _committed_revin([CERT + "old"], errors={
        "describe_thing": lambda kw: _err("ThrottlingException") if kw.get("thingName") == "OLDVIN" else None})
    assert _delete(fake) is False
    assert "OLDVIN" in fake.things and fake.ops("delete_secret") == []


def test_a_thing_planned_under_its_own_vehicle_keeps_that_vehicles_secret_on_failure():
    """Review c4 S1: V1's row names V2's thing X; if X's certificate won't delete, V2 (not V1) keeps its secret."""
    fake = _world(rows=[{"vehicleId": "V1", "thingName": "X", "certificateArn": CERT + "c1"},
                        {"vehicleId": "V2", "thingName": "X", "certificateArn": CERT + "c2"}],
                  secrets=["cms/test/vehicle-cert/V1", "cms/test/vehicle-cert/V2"],
                  things={"X": {"vehicleId": "V2", "principals": [CERT + "c2"]}},
                  errors={"delete_certificate": lambda kw: _err("AccessDeniedException")
                          if kw.get("certificateId") == "c2" else None})
    assert _delete(fake) is False
    assert "cms/test/vehicle-cert/V2" not in {k["SecretId"] for k in fake.ops("delete_secret")}


def test_a_rescued_thing_holding_a_kept_cert_is_not_retried():
    """Review c4 S2 (probe Q3): the old thing's recorded certificate is also on a foreign thing, so it stays."""
    fake = _committed_revin([CERT + "old"])
    fake.things["FOREIGN"] = {"vehicleId": "Z", "principals": [CERT + "old"]}
    assert _delete(fake) is False
    assert fake.ops("delete_thing") == [{"thingName": "NEWVIN"}]


# ======================================================================== security c1 W1: out-of-Region stack buckets
class _StackBucketS3:
    def __init__(self, located, error=None):
        self.located, self.error, self.calls = located, error, []

    def get_bucket_location(self, Bucket):
        if self.error:
            raise self.error
        return {"LocationConstraint": None if self.located == "us-east-1" else self.located}

    def get_paginator(self, op):
        return Pager(lambda **kw: [{"Versions": [{"Key": "k", "VersionId": "v"}], "DeleteMarkers": []}])

    def delete_objects(self, **kw):
        self.calls.append("delete_objects")

    def delete_bucket(self, **kw):
        self.calls.append("delete_bucket")


def _stack_cf(buckets=("cms-test-ui-frontend-x",)):
    from unittest.mock import MagicMock
    cf = MagicMock()
    page = {"StackResourceSummaries": [{"ResourceType": "AWS::S3::Bucket", "PhysicalResourceId": b} for b in buckets]}
    cf.list_stack_resources.return_value = page
    cf.get_paginator.return_value.paginate.return_value = [page]
    return cf


@pytest.mark.parametrize("located,error,expect_ok,deleted", [
    (R, None, True, True),
    ("us-west-2", None, False, False),                                  # another Region's deploy: never touched
    (R, _err("AccessDenied"), False, False),                            # unreadable: fail, don't assume gone
    (R, _err("NoSuchBucket"), True, False),                             # already gone
])
def test_stack_buckets_are_deleted_only_in_the_teardown_region(located, error, expect_ok, deleted):
    s3 = _StackBucketS3(located, error)
    with patch.object(force.boto3, "client", return_value=s3):
        assert force.empty_buckets_in_stack(_stack_cf(), R, "cms-test-ui", False) is expect_ok
    assert ("delete_bucket" in s3.calls) is deleted


def test_a_foreign_region_bucket_stops_the_stack_delete_in_both_scripts():
    cf = _stack_cf()
    cf.meta.region_name = R
    cf.describe_stacks.return_value = {"Stacks": [{"StackStatus": "UPDATE_COMPLETE", "Outputs": []}]}
    s3 = _StackBucketS3("us-west-2")
    with patch.object(force.boto3, "client", return_value=s3), \
         patch.object(force, "stack_importers", return_value=([], None)), \
         patch.object(force, "stop_flink_apps"), patch.object(force, "stop_ecs_tasks", return_value=True), \
         patch.object(force, "stack_ecs_cluster_names", return_value=set()), \
         patch.object(force, "stack_flink_app_names", return_value=set()), \
         patch.object(force, "disable_ddb_deletion_protection"), \
         patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
        assert teardown_region.delete_tier(cf, ["cms-test-ui"], "test") is False
        assert force.delete_stack_with_retry(cf, R, "test", "cms-test-ui", False) is False
    cf.delete_stack.assert_not_called()
    assert s3.calls == []


def test_a_stack_bucket_delete_error_fails_the_stack():
    s3 = _StackBucketS3(R)
    s3.delete_bucket = lambda **kw: (_ for _ in ()).throw(_err("BucketNotEmpty"))
    with patch.object(force.boto3, "client", return_value=s3):
        assert force.empty_buckets_in_stack(_stack_cf(), R, "cms-test-ui", False) is False


def test_a_foreign_bucket_is_found_before_any_local_bucket_is_deleted():
    """Security c2 S1: two passes, so the in-Region bucket isn't lost before the stack is refused."""
    class TwoRegions(_StackBucketS3):
        def get_bucket_location(self, Bucket):
            return {"LocationConstraint": R if Bucket == "local" else "us-west-2"}
    for order in (("local", "foreign"), ("foreign", "local")):
        s3 = TwoRegions(R)
        with patch.object(force.boto3, "client", return_value=s3):
            assert force.empty_buckets_in_stack(_stack_cf(order), R, "cms-test-ui", False) is False
        assert s3.calls == []


# ======================================================================== PO 2026-12-16 Q2: OTA audit-trail bucket kept
OTA_AUDIT = f"cms-test-ota-audit-{R}-123456789012"


def test_ota_audit_bucket_name_matches_the_stack_helper():
    """Pinned to stacks/ota_detection.audit_bucket_name, so a rename there can't silently drop the keep."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from stacks.ota_detection import audit_bucket_name  # noqa: PLC0415
    for stage, region in (("test", R), ("staging", "us-west-2"), ("dev", "us-gov-west-1"), ("qa-2", "eu-central-1"),
                          ("test", "eusc-de-east-1")):
        name = audit_bucket_name(stage, region, "123456789012")
        assert residue.is_ota_audit_bucket(name, stage) and residue.is_ota_audit_bucket(name, None)
    assert not residue.is_ota_audit_bucket(audit_bucket_name("testing", R, "123456789012"), "test")
    for other in ("cms-test-ota-artifacts-ap-northeast-1-123456789012", "cms-test-ota-audit-x",
                  "cms-test-ota-audit-ap-northeast-1-123456789012-copy", "cms-test-ui-frontend-x"):
        assert not residue.is_ota_audit_bucket(other, "test") and not residue.is_ota_audit_bucket(other, None)


@pytest.mark.parametrize("flag", [False, True])
def test_sweep_keeps_the_ota_audit_bucket_unless_flagged(flag, capsys):
    fake = FakeAws(buckets={OTA_AUDIT: (R, {"aws:cloudformation:stack-name": "cms-test-ota"}), "cms-test-kb-y": R})
    with _patched(fake):
        assert residue.sweep_stage_pools_and_buckets(R, "test", False, delete_ota_audit=flag) is True
    deleted = {k["Bucket"] for k in fake.ops("delete_bucket")}
    assert deleted == ({OTA_AUDIT, "cms-test-kb-y"} if flag else {"cms-test-kb-y"})
    out = capsys.readouterr().out
    assert (f"keeping OTA audit-trail bucket {OTA_AUDIT}" in out) is (not flag)
    assert ("--delete-ota-audit-trail" in out) is (not flag)


def test_sweep_dry_run_names_the_kept_ota_audit_bucket(capsys):
    fake = FakeAws(buckets={OTA_AUDIT: (R, {"aws:cloudformation:stack-name": "cms-test-ota"})})
    with _patched(fake):
        residue.sweep_stage_pools_and_buckets(R, "test", True)
    assert fake.mutations() == []
    assert f"keeping OTA audit-trail bucket {OTA_AUDIT}" in capsys.readouterr().out


@pytest.mark.parametrize("flag", [False, True])
def test_stack_step_keeps_the_ota_audit_bucket_unless_flagged(flag, capsys):
    deleted = []

    class S3(_StackBucketS3):
        def delete_bucket(self, Bucket):
            deleted.append(Bucket)

    with patch.object(force.boto3, "client", return_value=S3(R)):
        assert force.empty_buckets_in_stack(_stack_cf((OTA_AUDIT, "cms-test-ota-x")), R, "cms-test-ota", False,
                                            delete_ota_audit=flag) is True
    assert deleted == ([OTA_AUDIT, "cms-test-ota-x"] if flag else ["cms-test-ota-x"])
    assert (f"keeping OTA audit-trail bucket {OTA_AUDIT}" in capsys.readouterr().out) is (not flag)


def test_stack_step_default_keeps_the_ota_audit_bucket():
    s3 = _StackBucketS3(R)
    with patch.object(force.boto3, "client", return_value=s3):
        assert force.empty_buckets_in_stack(_stack_cf((OTA_AUDIT,)), R, "cms-test-ota", False) is True
    assert s3.calls == []


@pytest.mark.parametrize("flag", [False, True])
def test_force_main_passes_the_flag_to_the_stack_step_and_the_sweep(flag):
    seen = {}
    argv = ["prog", "--region", R, "--stage", "test", "--skip-bedrock", "--skip-iam-role"] + (
        [residue.OTA_AUDIT_FLAG] if flag else [])
    fake = _world(rows=[], secrets=[], things={})
    with patch.object(sys, "argv", argv), patch.object(force.boto3, "client", side_effect=fake.client), \
         _patched(fake), \
         patch.object(force, "owner_region_check", return_value=(None, False)), \
         patch.object(force, "unlisted_stacks", return_value=[]), \
         patch.object(force, "unlisted_stacks_checked", return_value=([], None)), \
         patch.object(force, "stack_exists", return_value="UPDATE_COMPLETE"), \
         patch.object(force, "delete_stack_with_retry",
                      side_effect=lambda *a, **k: seen.setdefault("stack", set()).add(k["delete_ota_audit"]) or True), \
         patch.object(residue, "sweep_stage_pools_and_buckets",
                      side_effect=lambda *a, **k: seen.setdefault("sweep", set()).add(k["delete_ota_audit"]) or True), \
         patch.object(force, "delete_orphaned_log_groups"), patch.object(force, "delete_orphaned_ddb_tables"):
        force.main()
    assert seen == {"stack": {flag}, "sweep": {flag}}


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_teardown_region_main_passes_the_flag_to_the_tiers_and_the_sweep(flag, dry_run):
    seen = {}
    argv = ["prog", "--region", R, "--stage", "test"] + (["--dry-run"] if dry_run else []) + (
        [residue.OTA_AUDIT_FLAG] if flag else [])
    fake = _world(rows=[], secrets=[], things={})
    with patch.object(sys, "argv", argv), patch.object(teardown_region.boto3, "client", side_effect=fake.client), \
         _patched(fake), patch("builtins.input", return_value=R), \
         patch.object(force, "owner_region_refusal", return_value=None), \
         patch.object(force, "unlisted_stacks", return_value=[]), \
         patch.object(force, "unlisted_stacks_checked", return_value=([], None)), \
         patch.object(force, "stack_exists", return_value=None), \
         patch.object(teardown_region, "delete_tier",
                      side_effect=lambda *a, **k: seen.setdefault("tier", set()).add(k["delete_ota_audit"]) or True), \
         patch.object(residue, "sweep_stage_pools_and_buckets",
                      side_effect=lambda *a, **k: seen.setdefault("sweep", set()).add(k["delete_ota_audit"]) or True), \
         patch.object(teardown_region, "delete_orphaned_log_groups"), \
         patch.object(teardown_region, "delete_orphaned_tables"), \
         patch.object(teardown_region, "delete_orphaned_secrets"):
        try:
            teardown_region.main()
        except SystemExit:
            pass
    assert seen == ({"sweep": {flag}} if dry_run else {"tier": {flag}, "sweep": {flag}})


@pytest.mark.parametrize("flag", [False, True])
def test_teardown_region_delete_tier_forwards_the_flag(flag):
    from unittest.mock import MagicMock
    cf = MagicMock()
    cf.meta.region_name = R
    with patch.object(force, "stack_exists", return_value="UPDATE_COMPLETE"), \
         patch.object(force, "stack_importers", return_value=([], None)), \
         patch.object(force, "stop_flink_apps"), patch.object(force, "stop_ecs_tasks", return_value=True), \
         patch.object(force, "stack_ecs_cluster_names", return_value=set()), \
         patch.object(force, "stack_flink_app_names", return_value=set()), \
         patch.object(force, "empty_buckets_in_stack", return_value=True) as buckets, \
         patch.object(force, "_wait_for_stack_delete", return_value="deleted"):
        assert teardown_region.delete_tier(cf, ["cms-test-ota"], "test", delete_ota_audit=flag) is True
    buckets.assert_called_once_with(cf, R, "cms-test-ota", False, delete_ota_audit=flag)


@pytest.mark.parametrize("flag", [False, True])
def test_force_delete_tier_and_stack_forward_the_flag(flag):
    from unittest.mock import MagicMock
    with patch.object(force, "stack_exists", return_value="UPDATE_COMPLETE"), \
         patch.object(force, "delete_stack_with_retry", return_value=True) as stack:
        force.delete_tier(MagicMock(), R, "test", ["ota"], False, set(), delete_ota_audit=flag)
    assert stack.call_args.kwargs == {"delete_ota_audit": flag}


# --- review c5 W1: preflight --auto-clean must keep it too
def _preflight_s3(buckets):
    from unittest.mock import MagicMock
    s3 = MagicMock()
    s3.list_buckets.return_value = {"Buckets": [{"Name": n} for n in buckets]}
    s3.get_bucket_location.side_effect = lambda Bucket: {"LocationConstraint": buckets[Bucket]}
    return s3


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("auto_clean", [False, True])
def test_preflight_keeps_the_ota_audit_bucket_unless_flagged(flag, auto_clean, capsys):
    import preflight_region_clean as preflight  # noqa: PLC0415
    s3 = _preflight_s3({OTA_AUDIT: R, "cms-test-kb-y": R})
    with patch.object(preflight.boto3, "client", return_value=s3), \
         patch.object(preflight, "_force_delete_bucket") as deleted:
        blockers = preflight.check_s3_buckets(R, "test", auto_clean, delete_ota_audit=flag)
    assert blockers == (2 if flag else 1)
    expect = ({OTA_AUDIT, "cms-test-kb-y"} if flag else {"cms-test-kb-y"}) if auto_clean else set()
    assert {c.args[1] for c in deleted.call_args_list} == expect
    assert (f"kept OTA audit-trail bucket {OTA_AUDIT}" in capsys.readouterr().out) is (not flag)


def test_preflight_keeps_a_prefix_overlapping_stages_ota_audit_bucket():
    """Stage test's prefix cms-test- also reaches stage test-x's buckets: its audit record is kept too."""
    import preflight_region_clean as preflight  # noqa: PLC0415
    other = f"cms-test-x-ota-audit-{R}-123456789012"
    for flag in (False, True):
        s3 = _preflight_s3({other: R, "cms-test-x-other": R})
        with patch.object(preflight.boto3, "client", return_value=s3), \
             patch.object(preflight, "_force_delete_bucket") as deleted:
            assert preflight.check_s3_buckets(R, "test", True, delete_ota_audit=flag) == 1
        assert [c.args[1] for c in deleted.call_args_list] == ["cms-test-x-other"]


@pytest.mark.parametrize("flag", [False, True])
def test_sweep_keeps_a_prefix_overlapping_stages_ota_audit_bucket(flag):
    other = f"cms-test-x-ota-audit-{R}-123456789012"
    fake = FakeAws(buckets={other: (R, {"aws:cloudformation:stack-name": "cms-test-x-ota"}),
                            OTA_AUDIT: (R, {"aws:cloudformation:stack-name": "cms-test-ota"})})
    with _patched(fake):
        assert residue.sweep_stage_pools_and_buckets(R, "test", False, delete_ota_audit=flag) is True
    assert [k["Bucket"] for k in fake.ops("delete_bucket")] == ([OTA_AUDIT] if flag else [])


@pytest.mark.parametrize("flag", [False, True])
def test_preflight_main_passes_the_flag(flag):
    import preflight_region_clean as preflight  # noqa: PLC0415
    seen = []
    argv = ["prog", "--region", R, "--stage", "test", "--auto-clean"] + ([residue.OTA_AUDIT_FLAG] if flag else [])
    others = [n for n in dir(preflight) if n.startswith("check_") and n != "check_s3_buckets"]
    with patch.object(sys, "argv", argv), \
         patch.object(preflight, "check_s3_buckets", side_effect=lambda *a, **k: seen.append(k["delete_ota_audit"]) or 0):
        for n in others:
            patch.object(preflight, n, return_value=0).start()
        try:
            preflight.main()
        finally:
            patch.stopall()
    assert seen == [flag]


@pytest.mark.parametrize("prog,argv", [
    ("force", ["--region", R, "--stage", "test", "--delete-ota"]),
    ("tr", ["--region", R, "--stage", "test", "--de"]),
    ("preflight", ["--region", R, "--stage", "test", "--d"]),
])
def test_the_ota_audit_flag_needs_its_full_name(prog, argv):
    """Security c3 S2: an abbreviation must not release the audit record."""
    import preflight_region_clean as preflight  # noqa: PLC0415
    main = {"force": force.main, "tr": teardown_region.main, "preflight": preflight.main}[prog]
    with patch.object(sys, "argv", ["prog", *argv]), pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 2   # argparse: unrecognized argument, before any AWS call
