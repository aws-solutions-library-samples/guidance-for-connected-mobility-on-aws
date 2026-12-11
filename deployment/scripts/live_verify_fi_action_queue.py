#!/usr/bin/env python3
"""Live verification of CMS's FI Action Queue routes (AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5).

Runs against REAL staging: AVX's tables and REST API, the auto-approval evaluator, the
CMS Cognito pool and, in ``--mode deployed``, CMS's own API Gateway and main_api Lambda.

Modes:
  local     CMS's ``fi_action_queue`` module runs in this process, against the real AVX
            tables and the real AVX API. Proves the storage shape, the token forwarding
            and AVX's answers before a CMS deploy.
  deployed  The same checks through CMS's deployed API (``APIEndpoint`` of cms-{stage}-ui),
            under the Lambda's own role. Run after the deploy.

What it creates, all deleted in ``finally`` followed by a residue scan:
  * ephemeral CMS-pool users: fleet-operator on fleet A, fleet-operator on fleet B, and a
    fleet-viewer;
  * ``LIVETEST-`` Findings for ``LIVETEST-FLEET-<A|B>-<run>`` fleets, their decision Actions,
    and one ``LIVETEST-`` approval rule. No iOS or CMS user holds these fleets (spec D12).
Nothing pages: no item forces an alarm.

Checks:
  1 read scope: A reads A (200, its items, no B item); A naming B -> 403; a viewer reads A,
    and a viewer's all-fleets read is answered (records fleetsChecked)
  2 the browser allowlist: no fleet_id, created_by, decided_by id, owner_id, note
  3 approve as A: decided, decidedByYou, the stored decided_by is A's sub
  4 check 1: A approving B's item through CMS -> 403, nothing stored
  5 two gates: CMS's fleet check mutated out (in this process), A on B's item -> AVX 403
  6 override -> overridden; decline -> rejected; a viewer cannot approve
  7 rules: created off, created_by never returned, enabled, a new item auto-approved and
    shown as auto_approved in the queue; a guarded kind -> 400
  8 agents: the vehicle health agent's diagnostics component has a run record

Usage:
  LIVE_TESTS=1 python3 deployment/scripts/live_verify_fi_action_queue.py --mode local
  LIVE_TESTS=1 python3 deployment/scripts/live_verify_fi_action_queue.py --mode deployed
Exit 0 pass, 1 fail, 2 skipped. Tokens and passwords are never printed.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator

MAIN_API = Path(__file__).resolve().parents[2] / "modules/cms_ui/source/handlers/main_api"
SENTINELS = ("fleet_id", "created_by", "owner_id", "finding_key", "inputs_hash", "subject_key")
AUDIT_KEYS = {"at", "fromStatus", "toStatus", "failureKind", "failureReason", "errorStatus", "guardrail"}
DECISION_KEYS = {"actionId", "findingId", "actionKind", "targetSystem", "status", "decision", "decidedByKind",
                 "decidedByYou", "createdAt", "updatedAt", "targetRef", "auditTrail", "parameters"}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def _iso(t: dt.datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def _claims(token: str) -> dict:
    p = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


class Results:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def check(self, item: str, ok: bool, detail: str) -> bool:
        self.rows.append((item, "PASS" if ok else "FAIL", detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {item}: {detail}", flush=True)
        return ok

    def note(self, item: str, detail: str) -> None:
        self.rows.append((item, "NOTE", detail))
        print(f"  [NOTE] {item}: {detail}", flush=True)


@contextlib.contextmanager
def principal(idp: Any, pool_id: str, client_id: str, label: str, groups: list[str],
              fleet_ids: str | None) -> Iterator[str]:
    username = f"livetest-cmsfi-{label}-{int(time.time())}-{secrets.token_hex(3)}@example.invalid"
    password = f"Lv{secrets.token_urlsafe(18)}!9Qz"
    attrs = [{"Name": "email", "Value": username}, {"Name": "email_verified", "Value": "true"}]
    if fleet_ids is not None:
        attrs.append({"Name": "custom:fleetIds", "Value": fleet_ids})
    created = False
    try:
        idp.admin_create_user(UserPoolId=pool_id, Username=username, MessageAction="SUPPRESS",
                              UserAttributes=attrs)
        created = True
        idp.admin_set_user_password(UserPoolId=pool_id, Username=username, Password=password, Permanent=True)
        for g in groups:
            idp.admin_add_user_to_group(UserPoolId=pool_id, Username=username, GroupName=g)
        auth = idp.initiate_auth(ClientId=client_id, AuthFlow="USER_PASSWORD_AUTH",
                                 AuthParameters={"USERNAME": username, "PASSWORD": password})
        print(f"  principal {label}: groups={groups} fleetIds={fleet_ids!r} (ephemeral)")
        yield auth["AuthenticationResult"]["IdToken"]
    finally:
        if created:
            try:
                idp.admin_delete_user(UserPoolId=pool_id, Username=username)
                print(f"  cleanup: deleted principal {label}")
            except Exception as exc:  # noqa: BLE001
                print(f"  cleanup: FAILED to delete {username}: {type(exc).__name__}", file=sys.stderr)


def password_client(idp: Any, pool_id: str) -> str:
    for c in idp.list_user_pool_clients(UserPoolId=pool_id, MaxResults=30)["UserPoolClients"]:
        desc = idp.describe_user_pool_client(UserPoolId=pool_id, ClientId=c["ClientId"])["UserPoolClient"]
        if "ALLOW_USER_PASSWORD_AUTH" in (desc.get("ExplicitAuthFlows") or []):
            return c["ClientId"]
    raise SystemExit(f"no app client on {pool_id} allows USER_PASSWORD_AUTH")


def make_finding(fid: str, fleet: str, rec: dict | None) -> dict:
    now = _now()
    item: dict[str, Any] = {
        "finding_id": fid, "finding_key": hashlib.sha256(fid.encode()).hexdigest(),
        "agent_id": "agent-fi-cost", "agent_version": "0.0.0", "scope": {"fleet_id": fleet},
        "fleet_id": fleet, "severity": "attention", "computed_at": _iso(now),
        "expires_at": _iso(now + dt.timedelta(days=1)), "confidence": "high",
        "finding_kind": "fleet.cost.anomaly",
        "headline": "LIVETEST fixture (CMS FI Action Queue live verification)",
        "detail": "LIVETEST fixture; deleted by deployment/scripts/live_verify_fi_action_queue.py.",
        "evidence": [{"kind": "livetest", "source": "livetest", "value": {"n": 1},
                      "computed_at": _iso(now), "provenance": "mocked"}],
        "inputs_hash": hashlib.sha256(b"livetest").hexdigest(), "tokens_used": 0, "cost_usd": 0,
        "audit_trail": [], "subject_key": fid,
    }
    if rec is not None:
        item["recommended_action"] = rec
    return item


class LocalCms:
    """CMS's module in this process: the same code main_api runs, against real AWS."""

    def __init__(self, stage: str, region: str, avx_url: str):
        import boto3
        sys.path.insert(0, str(MAIN_API))
        import fi_action_queue
        self.q = fi_action_queue
        self.ddb = boto3.resource("dynamodb", region_name=region)
        self.env = {"DEPLOYMENT_STAGE": stage, "AVX_API_ENDPOINT": avx_url,
                    "FLEETS_TABLE_NAME": f"cms-{stage}-storage-fleets"}

    def caller(self, token: str):
        c = _claims(token)
        groups = c.get("cognito:groups") or []
        groups = set(groups if isinstance(groups, list) else str(groups).split(","))
        fleets = tuple(f.strip() for f in (c.get("custom:fleetIds") or "").split(",") if f.strip())
        viewer = "fleet-viewer" in groups and "fleet-operator" not in groups
        guest = "fleet-guest" in groups and not ({"platform-admin", "fleet-operator", "fleet-viewer"} & groups)
        return self.q.Caller(groups=frozenset(groups), fleet_ids=fleets,
                             unscoped=("platform-admin" in groups) or viewer,
                             read_only=viewer or guest, sub=c.get("sub", ""))

    def call(self, method: str, path: str, token: str, body: Any = None, query: dict | None = None):
        resp = self.q.route(method=method, path=path, query=query or {},
                            raw_body=None if body is None else json.dumps(body),
                            headers={"Authorization": token}, caller=self.caller(token),
                            dynamodb=self.ddb, environ=self.env)
        return resp["statusCode"], (json.loads(resp["body"]) if resp["body"] else {})


class DeployedCms:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, token: str, body: Any = None, query: dict | None = None):
        url = self.base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        req = urllib.request.Request(url, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                raw = r.read()
                return r.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw) if raw else {}
            except ValueError:
                return exc.code, {"raw": raw[:200].decode(errors="replace")}


def wait_for(fn, timeout_s: float, every_s: float = 5.0):
    deadline = time.time() + timeout_s
    while True:
        value = fn()
        if value or time.time() >= deadline:
            return value
        time.sleep(every_s)


def main() -> int:
    if os.environ.get("LIVE_TESTS") != "1":
        print("SKIPPED: set LIVE_TESTS=1. Writes LIVETEST- rows to AVX staging tables and creates "
              "ephemeral Cognito users.")
        return 2
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("local", "deployed"), required=True)
    ap.add_argument("--stage", default="staging")
    ap.add_argument("--region", default="us-west-2")
    args = ap.parse_args()
    if args.stage != "staging":
        raise SystemExit("staging only")

    import boto3
    stage, region = args.stage, args.region
    cfn = boto3.client("cloudformation", region_name=region)

    def output(stack: str, key: str) -> str:
        outs = cfn.describe_stacks(StackName=stack)["Stacks"][0]["Outputs"]
        return next(o["OutputValue"] for o in outs if o["OutputKey"] == key)

    avx_url = output(f"vsa-{stage}-api", "RestApiUrl").rstrip("/")
    pool_id = output(f"cms-{stage}-ui", "UserPoolId")
    idp = boto3.client("cognito-idp", region_name=region)
    client_id = password_client(idp, pool_id)
    local = LocalCms(stage, region, avx_url)
    cms = local if args.mode == "local" else DeployedCms(output(f"cms-{stage}-ui", "APIEndpoint"))
    ddb = boto3.resource("dynamodb", region_name=region)
    findings = ddb.Table(f"vsa-{stage}-avx-findings")
    actions = ddb.Table(f"vsa-{stage}-avx-actions")
    rules = ddb.Table(f"vsa-{stage}-avx-approval-rules")

    run = f"{int(time.time())}"
    fleet_a, fleet_b = f"LIVETEST-FLEET-A-{run}", f"LIVETEST-FLEET-B-{run}"
    fid = {n: f"LIVETEST-CMSFI-{run}-{n}" for n in ("ack", "ovr", "dec", "inf", "b", "rule")}
    rule_id = f"LIVETEST-cmsfi-rule-{run}"
    ack = {"action_kind": "acknowledge_only", "target_system": "none", "parameters": {"note": "as recommended"}}
    res = Results()
    written: list[str] = []
    q = local.q
    actions_path, rules_path = q.ACTIONS_PATH, q.RULES_PATH

    def put(fid_: str, fleet: str, rec: dict | None) -> None:
        findings.put_item(Item=make_finding(fid_, fleet, rec))
        written.append(fid_)

    def stored(fid_: str) -> dict:
        return actions.get_item(Key={"action_id": q.decision_id(fid_)}, ConsistentRead=True).get("Item") or {}

    print(f"run {run}, mode {args.mode}: fleets {fleet_a} / {fleet_b}")
    try:
        with principal(idp, pool_id, client_id, "opA", ["fleet-operator"], fleet_a) as tok_a, \
             principal(idp, pool_id, client_id, "opB", ["fleet-operator"], fleet_b) as tok_b, \
             principal(idp, pool_id, client_id, "viewer", ["fleet-viewer"], None) as tok_v:
            sub_a = _claims(tok_a)["sub"]
            put(fid["ack"], fleet_a, ack)
            put(fid["ovr"], fleet_a, ack)
            put(fid["dec"], fleet_a, ack)
            put(fid["inf"], fleet_a, None)
            put(fid["b"], fleet_b, ack)

            print("\n1. Read scope")
            s, body = cms.call("GET", actions_path, tok_a)
            ids = {i["findingId"] for i in body.get("items", [])}
            res.check("1a", s == 200 and body.get("queueState") == "data"
                      and {fid["ack"], fid["inf"]} <= ids and fid["b"] not in ids,
                      f"A reads its queue -> {s} {body.get('queueState')}, own items {len(ids & set(fid.values()))}, "
                      f"B's item shown: {fid['b'] in ids}")
            inf = next((i for i in body.get("items", []) if i["findingId"] == fid["inf"]), {})
            res.check("1b", inf.get("informational") is True and inf.get("queueStatus") == "pending",
                      "the item with no recommendation is informational")
            s, body = cms.call("GET", actions_path, tok_a, query={"fleetId": fleet_b})
            res.check("1c", s == 403, f"A names fleet B -> {s} {body.get('error')}")
            s, body = cms.call("GET", actions_path, tok_v, query={"fleetId": fleet_a})
            res.check("1d", s == 200 and fid["ack"] in {i["findingId"] for i in body.get("items", [])},
                      f"a fleet-viewer reads fleet A -> {s}")

            s, body = cms.call("GET", actions_path, tok_v)
            res.check("1e", s == 200 and body.get("queueState") != "unavailable",
                      f"a fleet-viewer's all-fleets read -> {s} {body.get('queueState')}, "
                      f"fleetsChecked={body.get('fleetsChecked')} (withheld above {q.MAX_FLEETS})")

            print("\n2. Browser allowlist")
            s, body = cms.call("GET", actions_path, tok_a)
            text = json.dumps(body)
            res.check("2", not [x for x in SENTINELS if x in text] and sub_a not in text,
                      f"storage and identity fields absent: {[x for x in SENTINELS if x in text] or 'none'}")

            print("\n3. Approve as A")
            s, body = cms.call("POST", f"{actions_path}/{fid['ack']}/approve", tok_a, {})
            item = body.get("item") or {}
            res.check("3a", s == 200 and item.get("queueStatus") in ("approved", "executed")
                      and (body.get("decision") or {}).get("decidedByYou") is True,
                      f"approve -> {s}, queueStatus={item.get('queueStatus')!r}")
            res.check("3b", (stored(fid["ack"]).get("decided_by") or {}) == {"kind": "operator", "id": sub_a}
                      and sub_a not in json.dumps(body),
                      "stored decided_by is A's sub; the response does not carry it")

            print("\n4. Check 1: CMS refuses A on B's item")
            s, body = cms.call("POST", f"{actions_path}/{fid['b']}/approve", tok_a, {})
            res.check("4", s == 403 and body.get("error") == "fleet_not_in_scope" and not stored(fid["b"]),
                      f"A approves B's item through CMS -> {s} {body.get('error')}, nothing stored")

            print("\n5. Two gates: CMS's check mutated out, AVX still refuses")
            original = q._write_fleet_check
            q._write_fleet_check = lambda caller, fleet: None
            try:
                s, body = local.call("POST", f"{actions_path}/{fid['b']}/approve", tok_a, {})
            finally:
                q._write_fleet_check = original
            res.check("5", s == 403 and body.get("avxStatus") == 403 and not stored(fid["b"]),
                      f"with check 1 removed -> {s}, AVX status {body.get('avxStatus')}, nothing stored")

            print("\n6. Override, decline, viewer")
            s, body = cms.call("POST", f"{actions_path}/{fid['ovr']}/approve", tok_a,
                               {"parameters": {"note": "changed by operator"}})
            res.check("6a", s == 200 and (body.get("decision") or {}).get("decision") == "overridden",
                      f"approve with changes -> {s}, decision={(body.get('decision') or {}).get('decision')!r}")
            s, body = cms.call("POST", f"{actions_path}/{fid['dec']}/decline", tok_a, {"reason": "LIVETEST"})
            res.check("6b", s == 200 and (body.get("item") or {}).get("queueStatus") == "rejected",
                      f"decline -> {s}, queueStatus={(body.get('item') or {}).get('queueStatus')!r}")
            s, body = cms.call("POST", f"{actions_path}/{fid['inf']}/approve", tok_v, {})
            res.check("6c", s == 403 and body.get("error") == "read_only", f"viewer approves -> {s} {body.get('error')}")

            print("\n6d. Allowlist on decided items (audit entries carry no note or by)")
            s, body = cms.call("GET", actions_path, tok_a)
            decisions = [i["decision"] for i in body.get("items", []) if i.get("decision")]
            bad = [sorted(set(d) - DECISION_KEYS) for d in decisions if set(d) - DECISION_KEYS]
            bad += [sorted(set(e) - AUDIT_KEYS) for d in decisions for e in d.get("auditTrail", []) if set(e) != AUDIT_KEYS]
            bad += [sorted(set(e) - AUDIT_KEYS - {"type", "findingId", "actionId", "feature"})
                    for e in body.get("activity", []) if e.get("type") == "status"
                    and set(e) - AUDIT_KEYS - {"type", "findingId", "actionId", "feature"}]
            trails = sum(len(d.get("auditTrail", [])) for d in decisions)
            res.check("6d", len(decisions) >= 3 and trails >= 1 and not bad and sub_a not in json.dumps(body),
                      f"{len(decisions)} decisions, {trails} audit entries; unexpected keys: {bad or 'none'}")

            print("\n7. Rules")
            s, body = cms.call("PUT", f"{rules_path}/{fleet_a}/{rule_id}", tok_a, {"actionKind": "acknowledge_only"})
            rule = body.get("rule") or {}
            res.check("7a", s == 200 and rule.get("enabled") is False and "created_by" not in json.dumps(body)
                      and sub_a not in json.dumps(body),
                      f"create -> {s}, enabled={rule.get('enabled')!r}, no created_by")
            s, body = cms.call("PUT", f"{rules_path}/{fleet_a}/{rule_id}", tok_a, {"enabled": True})
            res.check("7b", s == 200 and (body.get("rule") or {}).get("enabled") is True, f"enable -> {s}")
            s, body = cms.call("GET", rules_path, tok_a, query={"fleetId": fleet_a})
            res.check("7c", s == 200 and [r["ruleId"] for r in body.get("rules", [])] == [rule_id]
                      and sub_a not in json.dumps(body), f"list -> {s}, {len(body.get('rules', []))} rule(s)")
            s, body = cms.call("PUT", f"{rules_path}/{fleet_a}/{rule_id}-g", tok_a, {"actionKind": "ground_vehicle"})
            res.check("7d", s == 400, f"guarded kind -> {s} {body.get('error')}")
            s, body = cms.call("PUT", f"{rules_path}/{fleet_b}/{rule_id}", tok_a, {"actionKind": "acknowledge_only"})
            res.check("7e", s == 403, f"A writes fleet B's rule -> {s} {body.get('error')}")
            t = time.time()
            put(fid["rule"], fleet_a, ack)
            row = wait_for(lambda: stored(fid["rule"]) or None, 120) or {}
            res.check("7f", row.get("decision") == "auto_approved", f"evaluator decided after {time.time() - t:.0f}s")

            def shown_auto():
                _s, b = cms.call("GET", actions_path, tok_a)
                it = next((i for i in b.get("items", []) if i["findingId"] == fid["rule"]), {})
                return it if (it.get("decision") or {}).get("decidedByKind") == "rule" else None
            it = wait_for(shown_auto, 60) or {}
            res.check("7g", (it.get("decision") or {}).get("decision") == "auto_approved",
                      f"queue shows the rule's decision: {it.get('queueStatus')!r}")
            s, _ = cms.call("DELETE", f"{rules_path}/{fleet_a}/{rule_id}", tok_a)
            res.check("7h", s == 204, f"delete -> {s}")

            print("\n8. Agents")
            s, body = cms.call("GET", actions_path, tok_a, query={"feature": "health"})
            health = next((a for a in body.get("agents", []) if a["agentId"] == "agent-2-vehicle-health"), {})
            diag = next((c for c in health.get("components", []) if c["component"] == "diagnostics"), {})
            res.check("8", diag.get("state") == "ran", f"diagnostics last ran {diag.get('finishedAt')}")
    finally:
        print("\nTeardown")
        for f in written:
            findings.delete_item(Key={"finding_id": f})
            actions.delete_item(Key={"action_id": q.decision_id(f)})
        for r in (rule_id, f"{rule_id}-g"):
            rules.delete_item(Key={"fleet_id": fleet_a, "rule_id": r})
            rules.delete_item(Key={"fleet_id": fleet_b, "rule_id": r})

        def residue(table, key: str) -> int:
            n, kw = 0, {"FilterExpression": "begins_with(#k, :p)", "ExpressionAttributeNames": {"#k": key},
                        "ExpressionAttributeValues": {":p": f"LIVETEST-CMSFI-{run}" if key == "finding_id"
                                                      else f"LIVETEST-cmsfi-rule-{run}"},
                        "ProjectionExpression": "#k"}
            while True:
                page = table.scan(**kw)
                n += len(page.get("Items", []))
                if "LastEvaluatedKey" not in page:
                    return n
                kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        left = {"findings": residue(findings, "finding_id"), "actions": residue(actions, "finding_id"),
                "rules": residue(rules, "rule_id")}
        res.check("residue", not any(left.values()), f"LIVETEST rows left: {left}")

    print("\nSummary")
    for item, status, detail in res.rows:
        print(f"  {status:4}  {item:8}  {detail}")
    failed = [r for r in res.rows if r[1] == "FAIL"]
    print(f"\n{'FAIL' if failed else 'PASS'}: {sum(r[1] == 'PASS' for r in res.rows)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
