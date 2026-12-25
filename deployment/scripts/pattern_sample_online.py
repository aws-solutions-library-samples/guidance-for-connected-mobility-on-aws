# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Operator CLI to bring a quality-agent pattern-sample cohort online (spec D10, task 4.2).

Dry run by default: installs a process-wide guard (reads + exact Athena SQL only),
reads all relevant data, builds the plan from pattern_sample_plan.plan(), and prints
the full per-car write plan — VIN, role, mint yes/no, codes per ECU, agent start —
plus skipped VINs with reasons, running/needed/cap counts, and the manifest path.

  python3 deployment/scripts/pattern_sample_online.py \\
      --pattern-id <16-hex> --affected 5 --controls 3 \\
      --athena-workgroup <wg> --athena-output s3://<bucket>/results/

--apply:
  No guard.  STS caller account must equal --account-id.  Prints manifest path before
  apply starts; prints cleanup result if apply fails.  Calls apply_plan().

--cleanup --manifest PATH --account-id ACCT:
  Undoes a previous --apply via its manifest.  No Athena args needed.

Exit codes: 0 OK / dry-run pass, 1 refused or unknown-pattern, 2 argument / account
mismatch.

Prints VINs and counts only — never key material.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

_SCRIPTS = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from pattern_sample_plan import (
    affected_candidates,
    control_sql,
    identity_sql,
    modal_model_year,
    newest_rank1_row,
    open_codes_sql,
    plan,
    rank,
)

_PATTERN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_DRY_RUN_MARK = "_pso_dry_run_guard"

# Maximum ranked-list depth the walk may reach (mirrors AVX cap).
_MAX_CONTROLS_WALK = 200
_MAX_AFFECTED_WALK = 50


# ---------------------------------------------------------------------------
# Dry-run guard
# ---------------------------------------------------------------------------


def _install_dry_run_guard(allowed_sql: "set[str]") -> None:
    """Install a process-wide dry-run guard.

    Admits:
    - All read operations (names starting with one of ``readonly_guard.READ_PREFIXES``:
      Describe/Get/List/Scan/Query/BatchGet/TestAuthorization/Head).
    - ``athena:StartQueryExecution`` whose ``QueryString`` is in *allowed_sql*.

    Refuses everything else with :class:`readonly_guard.ReadOnlyViolation`.

    Uses a **live reference** to *allowed_sql* so SQL strings added after installation
    are admitted at call time.  Idempotent.
    """
    import botocore.client  # noqa: PLC0415
    from readonly_guard import READ_PREFIXES, ReadOnlyViolation  # noqa: PLC0415

    current = botocore.client.BaseClient._make_api_call
    if getattr(current, _DRY_RUN_MARK, False):
        return
    original = getattr(current, "_cms_readonly_original", current)

    _allowed = allowed_sql  # live mutable reference

    def _guarded(self, operation_name: str, api_params: dict):  # type: ignore[override]
        if operation_name.startswith(READ_PREFIXES):
            return original(self, operation_name, api_params)
        if operation_name == "StartQueryExecution":
            sql = api_params.get("QueryString", "")
            if sql in _allowed:
                return original(self, operation_name, api_params)
            raise ReadOnlyViolation(
                "dry-run guard refused athena:StartQueryExecution — "
                f"QueryString not in allowed_sql; got {sql[:80]!r}"
            )
        svc = getattr(getattr(self, "_service_model", None), "service_name", "?")
        raise ReadOnlyViolation(f"dry run refused {svc}:{operation_name}")

    setattr(_guarded, _DRY_RUN_MARK, True)
    _guarded._cms_readonly_original = original  # type: ignore[attr-defined]
    botocore.client.BaseClient._make_api_call = _guarded


# ---------------------------------------------------------------------------
# Individual readers (each follows pagination to the end)
# ---------------------------------------------------------------------------


def _ddb_pattern_scan(ddb: Any, stage: str, pattern_id: str) -> list[dict]:
    """Scan ``adp-{stage}-fault-patterns`` for *pattern_id* group.

    Follows ``LastEvaluatedKey`` until all pages are read.
    """
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415

    tbl = ddb.Table(f"adp-{stage}-fault-patterns")
    kwargs: dict = {"FilterExpression": Attr("pattern_group_id").eq(pattern_id)}
    items: list[dict] = []
    while True:
        resp = tbl.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def _athena_wait(
    athena: Any,
    execution_id: str,
    *,
    poll_secs: float = 2.0,
) -> None:
    """Poll ``get_query_execution`` until SUCCEEDED or raise on FAILED/CANCELLED."""
    while True:
        resp = athena.get_query_execution(QueryExecutionId=execution_id)
        state = resp["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            return
        if state in ("FAILED", "CANCELLED"):
            reason = resp["QueryExecution"]["Status"].get("StateChangeReason", "")
            raise RuntimeError(f"Athena query {execution_id} {state}: {reason}")
        time.sleep(poll_secs)


def _athena_rows(athena: Any, execution_id: str) -> list[dict]:
    """Fetch ALL pages of Athena results, following ``NextToken``.

    Returns rows as ``{column: value}`` dicts, using the first row as the header.
    """
    kwargs: dict = {"QueryExecutionId": execution_id}
    header: "list[str] | None" = None
    rows: list[dict] = []
    while True:
        resp = athena.get_query_results(**kwargs)
        result_rows = resp["ResultSet"].get("Rows", [])
        if header is None and result_rows:
            header = [
                col.get("VarCharValue", "")
                for col in result_rows[0].get("Data", [])
            ]
            result_rows = result_rows[1:]  # skip header on first page
        for row_data in result_rows:
            vals = [
                col.get("VarCharValue", "")
                for col in row_data.get("Data", [])
            ]
            if header:
                rows.append(dict(zip(header, vals)))
        token = resp.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    return rows


def _run_athena(
    athena: Any,
    sql: str,
    workgroup: str,
    output: str,
    *,
    poll_secs: float = 2.0,
) -> list[dict]:
    """Start a query, wait for completion, and return all rows."""
    resp = athena.start_query_execution(
        QueryString=sql,
        WorkGroup=workgroup,
        ResultConfiguration={"OutputLocation": output},
    )
    execution_id = resp["QueryExecutionId"]
    _athena_wait(athena, execution_id, poll_secs=poll_secs)
    return _athena_rows(athena, execution_id)


def _vehicles(ddb: Any, stage: str, vins: list[str]) -> dict[str, dict]:
    """BatchGetItem from ``cms-{stage}-storage-vehicles`` for the given VINs.

    Returns ``{vin: row_dict}`` with boto3-resource-style deserialized values.
    Follows ``UnprocessedKeys`` until all keys are resolved.
    """
    if not vins:
        return {}
    tbl_name = f"cms-{stage}-storage-vehicles"
    result: dict[str, dict] = {}
    pending = list(vins)
    while pending:
        batch = pending[:100]
        pending = pending[100:]
        unprocessed: list[dict] = [{"vehicleId": v} for v in batch]
        while unprocessed:
            resp = ddb.batch_get_item(
                RequestItems={tbl_name: {"Keys": unprocessed}}
            )
            for row in resp.get("Responses", {}).get(tbl_name, []):
                vin = str(row.get("vehicleId") or row.get("vin") or "")
                if vin:
                    result[vin] = row
            unproc = (resp.get("UnprocessedKeys") or {}).get(tbl_name) or {}
            unprocessed = unproc.get("Keys", [])
    return result


def _cert_vins(ddb: Any, stage: str) -> "frozenset[str]":
    """Scan ``cms-{stage}-storage-vehicle-certificates`` for ``vehicleId`` only.

    ``ProjectionExpression`` is exactly ``'vehicleId'`` — never includes key
    material such as ``certificateId`` or ``privateKeySecretArn``.
    Follows ``LastEvaluatedKey`` until all pages are read.
    """
    tbl = ddb.Table(f"cms-{stage}-storage-vehicle-certificates")
    kwargs: dict = {"ProjectionExpression": "vehicleId"}
    result: set[str] = set()
    while True:
        resp = tbl.scan(**kwargs)
        for item in resp.get("Items", []):
            vid = str(item.get("vehicleId") or "")
            if vid:
                result.add(vid)
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return frozenset(result)


def _polling_campaign_vins(
    ddb: Any,
    stage: str,
    vins: list[str],
) -> "frozenset[str]":
    """Return the subset of *vins* that have a RUNNING ``uds-dtc-polling`` campaign.

    Queries ``targetArn-index`` GSI per VIN (mirrors
    ``simulation_lambda._set_faults`` ~lines 4420-4445).
    """
    from boto3.dynamodb.conditions import Attr, Key  # noqa: PLC0415

    tbl = ddb.Table(f"cms-{stage}-campaigns")
    running: set[str] = set()
    for vin in vins:
        kwargs: dict = {
            "IndexName": "targetArn-index",
            "KeyConditionExpression": Key("targetArn").eq(f"vehicle:{vin}"),
            "FilterExpression": Attr("status").eq("RUNNING"),
        }
        while True:
            resp = tbl.query(**kwargs)
            for c in resp.get("Items", []):
                cid = str(c.get("campaignId") or c.get("campaignName") or "")
                if "uds-dtc-polling" in cid:
                    running.add(vin)
                    break
            if vin in running:
                break
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
    return frozenset(running)


def _running_agents(ecs: Any, stage: str) -> int:
    """Count RUNNING ECS tasks for the FWE agent family.

    Cluster ``cms-{stage}-simulation``, family ``cms-{stage}-fwe-agent``.
    Follows ``nextToken`` pagination.
    """
    kwargs: dict = {
        "cluster": f"cms-{stage}-simulation",
        "family": f"cms-{stage}-fwe-agent",
        "desiredStatus": "RUNNING",
    }
    count = 0
    while True:
        resp = ecs.list_tasks(**kwargs)
        count += len(resp.get("taskArns", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return count


# ---------------------------------------------------------------------------
# Run ID generation
# ---------------------------------------------------------------------------


def _generate_run_id() -> str:
    """Return a per-apply run id: ``psso-<UTC yyyymmddthhmmssz>-<6 hex>``."""
    ts = datetime.now(tz=timezone.utc).strftime("%Y%m%dt%H%M%Sz")
    suffix = os.urandom(3).hex()
    return f"psso-{ts}-{suffix}"


# ---------------------------------------------------------------------------
# Dry-run output
# ---------------------------------------------------------------------------


def _ecus_summary(fault_state: "dict | None") -> str:
    """Format ECU code breakdown for dry-run output."""
    if not fault_state:
        return "codes=(none)"
    ecus = fault_state.get("ecus") or {}
    if not ecus:
        return "codes=(none)"
    parts: list[str] = []
    for ecu_key in sorted(ecus.keys(), key=lambda k: int(k) if k.isdigit() else k):
        dtcs = ecus[ecu_key].get("dtcs") or []
        parts.append(f"ecu{ecu_key}:[{','.join(dtcs)}]")
    return "codes=" + " ".join(parts)


def _print_dry_run(
    plan_result: dict,
    manifest_path: str,
    running_count: int,
    pattern_id: str,
    out=print,
) -> None:
    """Print the full per-car write plan for dry-run mode (spec D10, C2)."""
    cars = plan_result.get("cars", [])
    skipped = plan_result.get("skipped", [])
    agents_needed = plan_result.get("agents_needed", 0)

    out(f"DRY RUN — {len(cars)} car(s) — pattern {pattern_id}")
    for car in cars:
        vin = car.get("vin", "?")
        role = car.get("role", "?")
        mint = "yes" if car.get("mint_certificate") else "no"
        ecus_str = _ecus_summary(car.get("fault_state"))
        agent = "yes" if car.get("start_agent") else "no"
        out(f"  {vin}  role={role}  mint={mint}  {ecus_str}  agent={agent}")

    skipped_count = len(skipped)
    out(f"skipped ({skipped_count}):")
    for s in skipped:
        out(f"  {s.get('vin', '?')}  reason={s.get('reason', '?')}")

    out(
        f"running_agents={running_count}  agents_needed={agents_needed}  cap=10"
    )
    out(f"manifest: {manifest_path}")


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Bring a quality-agent pattern-sample cohort online (spec D10)."
        )
    )
    p.add_argument("--stage", default="staging")
    p.add_argument(
        "--pattern-id",
        dest="pattern_id",
        required=True,
        help="Pattern group ID — 16 lowercase hex digits.",
    )
    p.add_argument("--affected", type=int, default=5, help="Affected cars wanted.")
    p.add_argument("--controls", type=int, default=3, help="Control cars wanted.")
    p.add_argument("--region", default="us-west-2", help="CMS region.")
    p.add_argument(
        "--adp-region", dest="adp_region", default="us-east-1", help="ADP region."
    )
    # Athena args not required: --cleanup needs no Athena (C1 fix).
    p.add_argument(
        "--athena-workgroup",
        dest="athena_workgroup",
        default=None,
        help="Athena workgroup (required for dry run and --apply).",
    )
    p.add_argument(
        "--athena-output",
        dest="athena_output",
        default=None,
        help="S3 URI for Athena result output (required for dry run and --apply).",
    )
    p.add_argument("--profile", default=None, help="AWS profile (default: env).")
    p.add_argument("--apply", action="store_true", help="Write (default: dry run).")
    p.add_argument(
        "--account-id",
        dest="account_id",
        default=None,
        help="Required with --apply and --cleanup; must equal STS caller account.",
    )
    p.add_argument(
        "--cleanup",
        action="store_true",
        help="Undo a previous --apply; requires --manifest and --account-id.",
    )
    p.add_argument(
        "--manifest",
        default=None,
        help=(
            "Manifest path.  For --apply defaults to "
            "~/pattern-sample-<pattern>-<UTC yyyymmddTHHMMZ>.json."
        ),
    )
    return p


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: "list[str] | None" = None) -> int:  # noqa: PLR0911, PLR0912, PLR0915
    args = build_parser().parse_args(argv)

    if not _PATTERN_ID_RE.fullmatch(args.pattern_id):
        print(
            f"REFUSED: --pattern-id {args.pattern_id!r} does not match "
            r"^[0-9a-f]{16}$",
            file=sys.stderr,
        )
        return 2

    # ── --cleanup path ─────────────────────────────────────────────────────
    if args.cleanup:
        if not args.manifest:
            print("REFUSED: --cleanup needs --manifest", file=sys.stderr)
            return 2
        # W3: --cleanup requires --account-id matching STS.
        if not args.account_id:
            print("REFUSED: --cleanup needs --account-id", file=sys.stderr)
            return 2

        import boto3  # noqa: PLC0415
        from pattern_sample_apply import _default_invoke_sim, cleanup  # noqa: PLC0415

        cms_session = boto3.Session(
            profile_name=args.profile, region_name=args.region
        )
        # W3: account check for cleanup.
        account = cms_session.client("sts").get_caller_identity()["Account"]
        if account != args.account_id:
            print(
                f"REFUSED: credentials are for account {account}, "
                f"not --account-id {args.account_id}",
                file=sys.stderr,
            )
            return 2

        # C1: build invoke_sim default; cleanup fills its own default but explicit is clearer.
        invoke_sim = _default_invoke_sim(cms_session, args.stage)
        result = cleanup(
            args.manifest,
            session=cms_session,
            stage=args.stage,
            invoke_sim=invoke_sim,
        )
        print(
            json.dumps(
                {"removed": result.get("removed", 0), "status": result.get("status")}
            )
        )
        return 0 if result.get("status") in ("done", "nothing") else 1

    # ── Athena args required for dry run and --apply ───────────────────────
    if not args.athena_workgroup:
        print(
            "REFUSED: --athena-workgroup required for dry run and --apply",
            file=sys.stderr,
        )
        return 2
    if not args.athena_output:
        print(
            "REFUSED: --athena-output required for dry run and --apply",
            file=sys.stderr,
        )
        return 2

    if args.apply and not args.account_id:
        print("REFUSED: --apply needs --account-id", file=sys.stderr)
        return 2

    # ── Manifest path ──────────────────────────────────────────────────────
    if args.manifest:
        manifest_path = os.path.expanduser(args.manifest)
    else:
        ts = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%MZ")
        manifest_path = os.path.expanduser(
            f"~/pattern-sample-{args.pattern_id}-{ts}.json"
        )

    # ── Dry-run guard: installed as the first statement before any session ─
    allowed_sql: set[str] = set()
    if not args.apply:
        _install_dry_run_guard(allowed_sql)

    import boto3  # noqa: PLC0415

    adp_session = boto3.Session(
        profile_name=args.profile, region_name=args.adp_region
    )
    cms_session = boto3.Session(
        profile_name=args.profile, region_name=args.region
    )

    # ── Account check for --apply ──────────────────────────────────────────
    if args.apply:
        account = cms_session.client("sts").get_caller_identity()["Account"]
        if account != args.account_id:
            print(
                f"REFUSED: credentials are for account {account}, "
                f"not --account-id {args.account_id}",
                file=sys.stderr,
            )
            return 2

    adp_ddb = adp_session.resource("dynamodb")
    cms_ddb = cms_session.resource("dynamodb")
    adp_athena = adp_session.client("athena")
    cms_ecs = cms_session.client("ecs")

    # ── 1. DDB: rank-1 pattern row ─────────────────────────────────────────
    pattern_rows = _ddb_pattern_scan(adp_ddb, args.stage, args.pattern_id)
    rank1_row = newest_rank1_row(pattern_rows)
    if rank1_row is None:
        print(
            json.dumps(
                {"status": "unknown_pattern", "pattern_id": args.pattern_id}
            )
        )
        return 1

    code_family: str = str(rank1_row.get("code_family") or "")
    affected_ranked = affected_candidates(rank1_row)
    if not affected_ranked:
        print(json.dumps({"status": "no_affected_vins"}))
        return 1

    # ── 2. Athena identity → modal model/year ─────────────────────────────
    id_sql = identity_sql(args.stage, affected_ranked)
    allowed_sql.add(id_sql)
    id_rows = _run_athena(
        adp_athena, id_sql, args.athena_workgroup, args.athena_output
    )
    model, year = modal_model_year(id_rows)

    # ── 3. Athena control candidates ──────────────────────────────────────
    # e15/e21: use rank() for ordering; pass family= to control_sql (not sorted()).
    controls_ranked: list[str] = []
    if model and year:
        ctrl_sql_str = control_sql(
            args.stage,
            model,
            year,
            excluded=affected_ranked,
            family=code_family,
        )
        allowed_sql.add(ctrl_sql_str)
        ctrl_rows = _run_athena(
            adp_athena, ctrl_sql_str, args.athena_workgroup, args.athena_output
        )
        ctrl_vins_all = [
            str(row.get("vin") or "") for row in ctrl_rows if row.get("vin")
        ]
        controls_ranked = rank(args.pattern_id, ctrl_vins_all)

    # ── 4. Athena open codes — read for the FULL ranked lists (W7) ─────────
    # W7: read rows for the whole ranked list the walk may reach:
    # affected up to _MAX_AFFECTED_WALK (50), controls up to _MAX_CONTROLS_WALK (200).
    sample_vins = list(
        dict.fromkeys(
            affected_ranked[:_MAX_AFFECTED_WALK]
            + controls_ranked[:_MAX_CONTROLS_WALK]
        )
    )
    open_codes_rows: list[dict] = []
    if code_family and sample_vins:
        for chunk_start in range(0, len(sample_vins), 50):
            chunk = sample_vins[chunk_start : chunk_start + 50]
            oc_sql = open_codes_sql(args.stage, chunk, code_family)
            allowed_sql.add(oc_sql)
            open_codes_rows.extend(
                _run_athena(
                    adp_athena, oc_sql, args.athena_workgroup, args.athena_output
                )
            )

    open_codes: dict[str, list[dict]] = {}
    for row in open_codes_rows:
        vin = str(row.get("vin") or "")
        if vin:
            open_codes.setdefault(vin, []).append(row)

    # ── 5. CMS resources — read for FULL ranked lists (W7) ─────────────────
    all_candidate_vins = list(
        dict.fromkeys(
            affected_ranked[:_MAX_AFFECTED_WALK]
            + controls_ranked[:_MAX_CONTROLS_WALK]
        )
    )
    vehicles_map = _vehicles(cms_ddb, args.stage, all_candidate_vins)
    cert_vins_set = _cert_vins(cms_ddb, args.stage)
    polling_vins = _polling_campaign_vins(cms_ddb, args.stage, all_candidate_vins)
    running_count = _running_agents(cms_ecs, args.stage)

    now = datetime.now(tz=timezone.utc)

    # ── 6. Generate run_id and build plan ──────────────────────────────────
    run_id = _generate_run_id()

    plan_result = plan(
        pattern_group_id=args.pattern_id,
        code_family=code_family,
        affected_ranked=affected_ranked,
        controls_ranked=controls_ranked,
        want_affected=args.affected,
        want_controls=args.controls,
        vehicles=vehicles_map,
        cert_vins=cert_vins_set,
        open_codes=open_codes,
        polling_campaign_vins=polling_vins,
        running_agents=running_count,
        now=now,
        run_id=run_id,
    )

    if plan_result.get("refused"):
        print(
            json.dumps(
                {
                    "status": "refused",
                    "already_online": plan_result.get("already_online", 0),
                    "skipped_count": len(plan_result.get("skipped", [])),
                    "agents_needed": plan_result.get("agents_needed", 0),
                }
            )
        )
        return 1

    cars = plan_result.get("cars", [])

    if not args.apply:
        # C2: dry run prints every write (D10, D-U1, Accept criteria).
        _print_dry_run(plan_result, manifest_path, running_count, args.pattern_id)
        return 0

    # ── --apply path ───────────────────────────────────────────────────────
    from pattern_sample_apply import apply_plan  # noqa: PLC0415

    # Print manifest path before apply starts so the operator can find it on failure.
    print(f"manifest: {manifest_path}")

    apply_result = apply_plan(
        plan_result,
        session=cms_session,
        stage=args.stage,
        manifest_path=manifest_path,
        run_id=run_id,
    )
    print(
        json.dumps(
            {
                "status": apply_result.get("status"),
                "manifest": apply_result.get("manifest"),
            }
        )
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
