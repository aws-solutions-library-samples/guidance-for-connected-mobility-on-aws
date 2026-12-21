# SPDX-License-Identifier: Apache-2.0
"""Injected dependencies of the OTA API, so tests replace AWS clients with in-memory fakes.

Tables follow the boto3 Table resource API (keyword-only ``get_item``, ``put_item``,
``update_item``, ``query``) with string condition expressions.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Protocol


class Signer(Protocol):
    """KMS ``Sign`` on one OTA signing key (S1: the OTA API role is the only allowed signer)."""

    def sign(self, message: bytes) -> bytes: ...


class ControlPublisher(Protocol):
    """Writes records (``WaveOpened``, ``CohortUpdated``, ``WaveHalted`` ...) to MSK ``ota-control``."""

    def publish(self, record: dict) -> None: ...


class Assignments(Protocol):
    """VIN-to-wave assignment stored in S3 (frozen at start; late joiners append to the last wave)."""

    def vins(self, campaign_id: str, wave: int) -> list[str]: ...

    def append(self, campaign_id: str, wave: int, vins: list[str]) -> None: ...

    def put_once(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        """Write the wave's assignment if absent; an existing equal VIN list is a success, a different one
        raises (``ASSIGNMENT_CONFLICT``)."""
        ...

    def put(self, campaign_id: str, wave: int, vins: list[str]) -> None:
        """Overwrite the wave's assignment (``cohort.write_assignments`` only, while the row is CREATED)."""
        ...

    def put_remainder(self, campaign_id: str, vins: list[str]) -> None:
        """Overwrite ``remainder.json``: the resolved VINs beyond the wave sizes at start (may be empty)."""
        ...

    def remainder(self, campaign_id: str) -> list[str] | None:
        """The stored remainder, None when absent."""
        ...


class CohortSource(Protocol):
    """Vehicle registry query: the VINs matching a campaign cohort (model, region, explicit VINs), all pages."""

    def vins(self, cohort: dict) -> list[str]: ...


class BenchCar(Protocol):
    """The SiL bench car's registry row and ``vehicle-status`` activation (``services.ota.bench_car``; issue
    2026-12-16-ota-sil-bench-car-d8). Writes only ``MRBS*`` VINs and only rows carrying the SiL mark."""

    watch_max_seconds: int   # LKS ``watchMaxSeconds``: the longest deactivateAfterSeconds an activate may ask for

    def register(self, vin: str, model: str, campaign_id: str, expires_at_ms: int) -> None: ...

    def session_watch_until(self, vin: str) -> int | None:
        """SESSION#vehicle-status ``watchUntil`` (epoch ms), None when absent."""
        ...

    def activate(self, vin: str, deactivate_after_s: int, now_ms: int) -> tuple[str, str | None]:
        """("ACTIVATED", None), or ("WAITING", reason) when the commands Lambda's prepare() refuses."""
        ...

    def unregister(self, vin: str, campaign_id: str) -> bool: ...
    def release(self, vin: str, campaign_id: str, now_ms: int) -> dict:
        """``{"deactivated": bool, "registryRemoved": bool}``; the marked row's delete, then a best-effort deactivate."""
        ...


@dataclass
class OtaDeps:
    catalog: Any            # cms-<stage>-sw-catalog          pk packageId, sk version
    bundles: Any            # cms-<stage>-sw-bundles          pk bundleId,  sk version
    campaigns: Any          # cms-<stage>-ota-campaigns       pk campaignId
    vehicle_status: Any     # cms-<stage>-storage-ota-vehicle-status pk vin, sk campaignId
    # Two keys (C1.2, issue 2026-12-14-ota-one-key-manifests-and-authorizations): ``signer`` is the release key
    # (bundle manifests and software headers, the car's manifest trust anchor); ``authorization_signer`` is the
    # wave-authorization key. The car refuses a configuration where they are equal (SDV R8), so the two must never
    # share a key; ``signing.sign_logged`` picks the signer by signLog kind and refuses one object as both.
    signer: Signer
    authorization_signer: Signer
    control: ControlPublisher
    assignments: Assignments
    gate_config: dict       # {"requiredSuites": [...], "allowedSuiteCommits": [...]}
    runner_client_id: str   # Cognito app client id of the SiL runner, from deployment config (D31)
    bench_thing_members: Callable[[], set[str]]  # VINs of things in the meridian-bench group
    now_ms: Callable[[], int]
    # Presigns an S3 PUT for an artifact upload: (s3_key, sha256_hex) -> {"url": ..., "headers": {...}}. The
    # production presigner binds the upload to the digest (x-amz-checksum-sha256). None refuses registration.
    presign_upload: Callable[[str, str], dict] | None = None
    # Virtual-hosted S3 host of the artifact bucket (``<bucket>.s3.<region>.amazonaws.com``), signed into every
    # manifest as ``artifactHost`` (D26 C1.5). Empty refuses every channel publish.
    artifact_host: str = ""
    # Streams an uploaded artifact as byte chunks: (s3_key) -> iterable of bytes. Finalize computes size, SHA-256
    # and the per-range digests from it. None refuses finalize.
    read_artifact: Callable[[str], Iterable[bytes]] | None = None
    # Write-once object store on the artifact bucket: (key, body, content_type). An existing object with equal
    # bytes counts as written; different bytes refuse (RELEASE_OBJECT_CONFLICT). None refuses every release
    # publication (NO_OBJECT_STORE) before any write.
    put_object_once: Callable[[str, bytes, str], None] | None = None
    # Vehicle registry query used by request_start to resolve the frozen cohort into the wave assignment.
    # None refuses every start request (NO_COHORT_SOURCE) before any write.
    cohort_source: CohortSource | None = None
    # Reads the FI recall campaign index object (D-223a; S3 GetObject in the index's region, us-east-1). Called by
    # create_campaign when the body carries recallCampaignId. None refuses those creates
    # (RECALL_SOURCE_UNAVAILABLE); creates without a recall link never call it.
    read_recall_index: Callable[[], bytes] | None = None
    # D34: a federated platform admin may approve their own request (deployment setting OTA_ADMIN_SELF_APPROVAL,
    # exactly "true"). False (the code default) keeps the strict two-person rule for everyone.
    admin_self_approval: bool = False
    # Security g7a c3 S1: the CS portal app client id (deployment setting OTA_USER_CLIENT_ID). User routes accept only
    # ID tokens whose ``aud`` is this client; empty (the code default) refuses every user route.
    user_client_id: str = ""
    # Sends one ``ReleaseCandidatePublished`` detail to the OTA event bus (``rc_events``; SDV D17). None (no
    # OTA_EVENT_BUS_NAME) skips the event; a QA publish is never refused for it.
    release_events: Callable[[dict], None] | None = None
    # SiL bench car (issue 2026-12-16-ota-sil-bench-car-d8). None refuses every bench campaign create and every
    # ``/sil/bench-car`` call (NO_BENCH_CAR) before any write.
    bench_car: BenchCar | None = None
