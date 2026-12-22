# SPDX-License-Identifier: Apache-2.0
"""Cohort resolution at campaign start (spec Design "Cohort membership", D27 W1, D26 C2.1).

``request_start`` resolves the campaign's frozen cohort through ``OtaDeps.cohort_source`` into a VIN-to-wave
assignment, writes each wave to ``ota/assignments/<campaignId>/wave-<n>.json`` and the remainder to
``ota/assignments/<campaignId>/remainder.json``, and binds the start request to the per-wave Merkle roots
(``waveRoots``) and the remainder's root (``remainderRoot``). ``approve_start`` re-reads all of them and refuses if
any root differs from the approved one. Flink never scans the vehicle registry.

Wave split: the resolved VINs are de-duplicated and sorted, then cut into waves by the campaign's ``waves[].size``
in order (wave numbers are positions, 1..N). VINs beyond the sum of the wave sizes are the remainder: they are not
in the campaign and are recorded at start, so the late-joiner job never mistakes them for cars added to the
registry after start (late joiners = resolved - assigned - remainder).

Overwrite rule (review G5 cycle 2 W5): the paths are fixed (Flink derives them from the campaign id), so
``write_assignments`` overwrites them, but only while the campaign row is CREATED (a re-request after an edit).
Once the campaign has left CREATED the objects are write-once except the conditional late-joiner ``append``.

v1a cohort = ``model`` + ``currentVersions`` + optional ``vins``. Region is a later phase: a cohort naming ``region``
is refused (COHORT_REGION_UNSUPPORTED) by the registry source before any read, never silently ignored.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Iterable

from botocore.exceptions import ClientError

from services.ota import merkle
from services.ota.approvals import OtaRefused


class CohortRefused(OtaRefused):
    pass


def assignment_key(campaign_id: str, wave: int) -> str:
    return f"ota/assignments/{campaign_id}/wave-{int(wave)}.json"


def remainder_key(campaign_id: str) -> str:
    return f"ota/assignments/{campaign_id}/remainder.json"


# Root of an empty remainder: SHA-256 of no bytes. No Merkle leaf or node equals it (both hash a 0x00/0x01 prefix).
EMPTY_REMAINDER_ROOT = hashlib.sha256(b"").hexdigest()

# The only row status in which the assignment objects may be (over)written.
WRITABLE_STATUS = "CREATED"


def remainder_root(vins) -> str:
    """Hex Merkle root of the remainder VIN set, ``EMPTY_REMAINDER_ROOT`` when it is empty."""
    vins = list(vins)
    return merkle.merkle_root(vins) if vins else EMPTY_REMAINDER_ROOT


def wave_sizes(waves) -> list[int]:
    """Return the positive integer ``size`` of every wave, in order; refuses INVALID_WAVES otherwise.

    Entry ``i`` (0-based) must also carry ``wave == i + 1``: assignments are stored by position
    (``wave-<n>.json``) and the sync app loads only entries that name their ``wave``
    (``OtaSyncCampaignSource.loadRow``), so an entry without it would be signed and started but reach no car
    (issue 2026-12-14-ota-api-accepts-waves-without-wave-number)."""
    if not isinstance(waves, list) or not waves:
        raise CohortRefused("INVALID_WAVES", "a campaign needs at least one wave")
    sizes = []
    for i, w in enumerate(waves):
        number = w.get("wave") if isinstance(w, dict) else None
        if not _is_integral(number) or number != i + 1:
            raise CohortRefused("INVALID_WAVES", f"wave entry {i + 1} needs \"wave\": {i + 1} (waves are numbered "
                                                 "1, 2, ... in order)")
        size = w.get("size")
        if not _is_integral(size) or size <= 0:
            raise CohortRefused("INVALID_WAVES", "every wave needs a positive integer size")
        sizes.append(int(size))
    return sizes


def _is_integral(value) -> bool:
    """An int or an integral Decimal (DynamoDB returns numbers as Decimal); never a bool or a fraction."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return False
    try:
        return value == int(value)
    except (ValueError, OverflowError):   # Decimal NaN / Infinity
        return False


def split_waves(vins: Iterable[str], waves) -> list[list[str]]:
    """Cut the sorted, de-duplicated *vins* into waves by size. Refuses EMPTY_WAVE if any wave gets no VIN."""
    return split_with_remainder(vins, waves)[0]


def split_with_remainder(vins: Iterable[str], waves) -> tuple[list[list[str]], list[str]]:
    """``split_waves`` plus the remainder: the sorted VINs beyond the sum of the wave sizes (may be empty).
    Refuses INVALID_VIN if any resolved VIN fails ``merkle.check_vin`` (not one MQTT topic level), before any
    assignment is written or root signed."""
    sizes = wave_sizes(waves)
    ordered = sorted({v for v in vins if isinstance(v, str) and v})
    for v in ordered:
        try:
            merkle.check_vin(v)
        except merkle.InvalidVin:
            raise CohortRefused("INVALID_VIN", f"cohort VIN {v!r} is not a single MQTT topic level of printable "
                                               "ASCII") from None
    out, start = [], 0
    for n, size in enumerate(sizes, 1):
        chunk = ordered[start:start + size]
        if not chunk:
            raise CohortRefused("EMPTY_WAVE", f"wave {n} has no vehicles in the cohort")
        out.append(chunk)
        start += size
    return out, ordered[start:]


def resolve(deps, campaign: dict) -> list[list[str]]:
    """Resolve *campaign*'s cohort through ``deps.cohort_source`` into waves (no write)."""
    return resolve_with_remainder(deps, campaign)[0]


def resolve_with_remainder(deps, campaign: dict) -> tuple[list[list[str]], list[str]]:
    """Resolve *campaign*'s cohort into ``(waves, remainder)`` (no write)."""
    if deps.cohort_source is None:
        raise CohortRefused("NO_COHORT_SOURCE", "no vehicle registry configured")
    cohort = campaign.get("cohort")
    if not isinstance(cohort, dict) or not isinstance(cohort.get("model"), str) or not cohort["model"]:
        raise CohortRefused("INVALID_COHORT", "cohort needs a model")
    return split_with_remainder(deps.cohort_source.vins(cohort), campaign.get("waves"))


def refuse_region(cohort) -> None:
    """Refuse COHORT_REGION_UNSUPPORTED if *cohort* names ``region`` (any value). Region is a later phase."""
    if isinstance(cohort, dict) and "region" in cohort:
        raise CohortRefused("COHORT_REGION_UNSUPPORTED", "cohort region is a later phase; remove region")


def wave_roots(waves: list[list[str]]) -> dict[str, str]:
    """Hex Merkle root per wave, keyed by the wave number as a string."""
    return {str(n): merkle.merkle_root(vins) for n, vins in enumerate(waves, 1)}


def write_assignments(deps, campaign_id: str, waves: list[list[str]], remainder: list[str]) -> None:
    """Write every wave's assignment and the remainder, overwriting earlier ones (W5).

    Refuses ASSIGNMENT_FROZEN, before any write, unless a consistent read of the campaign row finds it CREATED:
    once the campaign has left CREATED the objects are write-once (late joiners append conditionally)."""
    row = deps.campaigns.get_item(Key={"campaignId": campaign_id}, ConsistentRead=True).get("Item") or {}
    if row.get("status") != WRITABLE_STATUS:
        raise CohortRefused("ASSIGNMENT_FROZEN",
                            f"assignments are written only while the campaign is {WRITABLE_STATUS}")
    for n, vins in enumerate(waves, 1):
        deps.assignments.put(campaign_id, n, list(vins))
    deps.assignments.put_remainder(campaign_id, sorted(set(remainder)))


def check_remainder(deps, campaign_id: str, approved_root, code: str = "ASSIGNMENT_CHANGED") -> list[str]:
    """Re-read ``remainder.json`` and return it; refuses *code* unless it exists and its root equals
    *approved_root* (``startRequest.remainderRoot``)."""
    if not isinstance(approved_root, str) or not approved_root:
        raise CohortRefused(code, "the start request carries no remainder root")
    stored = deps.assignments.remainder(campaign_id)
    if stored is None:
        raise CohortRefused(code, "the remainder is missing")
    try:
        root = remainder_root(stored)
    except (merkle.InvalidVin, TypeError):
        raise CohortRefused(code, "the remainder holds an invalid VIN") from None
    if root != approved_root:
        raise CohortRefused(code, "the remainder differs from the approved one")
    return list(stored)


def check_assignments(deps, campaign_id: str, waves, approved_roots) -> dict[str, str]:
    """Re-read every wave's assignment and return its roots; refuses EMPTY_WAVE or ASSIGNMENT_CHANGED unless
    each equals *approved_roots* (the roots the start request was approved over)."""
    if not isinstance(approved_roots, dict):
        raise CohortRefused("ASSIGNMENT_CHANGED", "the start request carries no wave roots")
    sizes = wave_sizes(waves)
    if set(approved_roots) != {str(n) for n in range(1, len(sizes) + 1)}:
        raise CohortRefused("ASSIGNMENT_CHANGED", "approved wave roots do not cover the campaign's waves")
    roots = {}
    for n in range(1, len(sizes) + 1):
        vins = deps.assignments.vins(campaign_id, n)
        if not vins:
            raise CohortRefused("EMPTY_WAVE", f"wave {n} assignment is empty")
        root = merkle.merkle_root(vins)
        if root != approved_roots[str(n)]:
            raise CohortRefused("ASSIGNMENT_CHANGED", f"wave {n} assignment differs from the approved one")
        roots[str(n)] = root
    return roots


class S3Assignments:
    """``OtaDeps.assignments`` over an S3 client: ``ota/assignments/<campaignId>/wave-<n>.json``, a JSON VIN list."""

    def __init__(self, s3, bucket: str):
        if not bucket:
            raise RuntimeError("assignments need a bucket")
        self.s3, self.bucket = s3, bucket

    APPEND_RETRIES = 5

    def _read(self, campaign_id: str, wave: int) -> tuple[list[str], str | None]:
        """Return the stored VIN list and its ETag; ``([], None)`` when the object does not exist (``""`` when
        S3 returned no ETag, which ``append`` refuses rather than writing unconditionally)."""
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=assignment_key(campaign_id, wave))
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return [], None
            raise
        return list(json.loads(obj["Body"].read())), obj.get("ETag") or ""

    def vins(self, campaign_id: str, wave: int) -> list[str]:
        return self._read(campaign_id, wave)[0]

    def append(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        """Late joiners (``includeLateJoiners``) and the SiL bench extend the stored list.

        Conditional read-modify-write: the write carries ``IfMatch=<etag>`` of the read (``IfNoneMatch="*"`` when
        the object did not exist), so a concurrent append can't be overwritten. On 412 (or S3's 409
        ConditionalRequestConflict) it re-reads and retries, at most ``APPEND_RETRIES`` times, then refuses
        ASSIGNMENT_CONTENDED. The stored list stays de-duplicated; its existing order is kept and new VINs go at the
        end (sorted among themselves), so the approved prefix ``current[:waveCounts[n]]`` that every sign path
        checks (review G5 cycle 3 W1) is never reordered by an append.
        """
        key = assignment_key(campaign_id, wave)
        for _ in range(self.APPEND_RETRIES + 1):
            current, etag = self._read(campaign_id, wave)
            seen = set(current)
            merged = list(current) + sorted({v for v in vins if isinstance(v, str) and v} - seen)
            if etag is not None and merged == current:
                return
            if etag == "":
                raise CohortRefused("ASSIGNMENT_CONTENDED", f"{key}: read returned no ETag")
            cond = {"IfMatch": etag} if etag is not None else {"IfNoneMatch": "*"}
            try:
                self.s3.put_object(Bucket=self.bucket, Key=key, **cond,
                                   Body=json.dumps(merged).encode("utf-8"), ContentType="application/json")
                return
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code")
                status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if code not in ("PreconditionFailed", "ConditionalRequestConflict") and status not in (412, 409):
                    raise
        raise CohortRefused("ASSIGNMENT_CONTENDED",
                            f"{key}: append lost the conditional write {self.APPEND_RETRIES + 1} times")

    def put(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        """Unconditional ``PutObject`` of the wave's VIN list; only ``write_assignments`` calls it (CREATED row)."""
        self.s3.put_object(Bucket=self.bucket, Key=assignment_key(campaign_id, wave),
                           Body=json.dumps(list(vins)).encode("utf-8"), ContentType="application/json")

    def put_remainder(self, campaign_id: str, vins: list[str]) -> None:
        """Unconditional ``PutObject`` of ``remainder.json``; only ``write_assignments`` calls it (CREATED row)."""
        self.s3.put_object(Bucket=self.bucket, Key=remainder_key(campaign_id),
                           Body=json.dumps(list(vins)).encode("utf-8"), ContentType="application/json")

    def remainder(self, campaign_id: str) -> list[str] | None:
        """The stored remainder VIN list, or None when ``remainder.json`` does not exist."""
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=remainder_key(campaign_id))
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        data = json.loads(obj["Body"].read())
        if not isinstance(data, list):
            raise CohortRefused("REMAINDER_MISMATCH", f"{remainder_key(campaign_id)} is not a JSON list")
        return data

    def put_once(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        """``PutObject`` with ``IfNoneMatch="*"``. A 412 is a success only if the stored list equals *vins*;
        otherwise ASSIGNMENT_CONFLICT. Any other error propagates."""
        key = assignment_key(campaign_id, wave)
        try:
            self.s3.put_object(Bucket=self.bucket, Key=key, IfNoneMatch="*",
                               Body=json.dumps(list(vins)).encode("utf-8"), ContentType="application/json")
            return
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code != "PreconditionFailed" and status != 412:
                raise
        if self.vins(campaign_id, wave) != list(vins):
            raise CohortRefused("ASSIGNMENT_CONFLICT", f"{key} exists with a different VIN list")


class DynamoCohortSource:
    """Vehicle registry (``cms-<stage>-storage-vehicles``, pk ``vehicleId``) as a cohort source.

    Matches ``modelManifestName == cohort.model`` and, when ``cohort.vins`` is non-empty, only those VINs.
    Region is a later phase (v1a, user 2026-12-11): a cohort that names ``region`` at all (any value, the empty
    string included) is refused with COHORT_REGION_UNSUPPORTED before the registry is read, so an operator can't
    believe a region filter applied. ``cohort.currentVersions`` is not filtered here: Flink's per-target
    ``fromVersion`` check refuses a car whose installed version differs. The registry has no model index, so this
    is a paginated Scan that follows every ``LastEvaluatedKey``.
    """

    def __init__(self, table):
        self.table = table

    def vins(self, cohort: dict) -> list[str]:
        refuse_region(cohort)
        names = {"#m": "modelManifestName", "#v": "vin"}
        values = {":m": cohort["model"]}
        expr = "#m = :m"
        kwargs = {"FilterExpression": expr, "ExpressionAttributeNames": names,
                  "ExpressionAttributeValues": values, "ProjectionExpression": "#v"}
        out: list[str] = []
        while True:
            page = self.table.scan(**kwargs)
            out.extend(i["vin"] for i in page.get("Items") or [] if isinstance(i.get("vin"), str))
            last = page.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        explicit = cohort.get("vins") or []
        if explicit:
            wanted = set(explicit)
            out = [v for v in out if v in wanted]
        return out
