# SPDX-License-Identifier: Apache-2.0
"""Two-person rule, content hash and SiL promotion gate.

S4   approver ``sub`` != requester ``sub``; approver in an eligible group (D19).
S16  approval bound to the request's content hash (D26 C2.1) and to a different federated
     identity, ``identities[].userId`` (D26 C2.2); system-halt resume needs a second person (C2.3).
S5   PROD promotion only if the latest SiL result for the rc manifest digest is a full pass of
     every required suite in the gate configuration, and the PROD target set equals the tested
     rc target set (D26 W3).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal

SW_RELEASE_MANAGER = "sw-release-manager"
OTA_CAMPAIGN_OPERATOR = "ota-campaign-operator"
# D34: a platform admin may do every OTA user action (both personas' and every approval), so a small customer can run
# OTA with one role. Not the SiL runner's routes (those take the runner's client-credentials token only).
PLATFORM_ADMIN = "platform-admin"
# Security g7a c1 W1: which Cognito group holds the platform-admin role is a deployment setting (CDK context
# ``otaAdminGroup`` -> env ``OTA_ADMIN_GROUP``, default ``platform-admin``). ``api.actor_from_event`` maps the
# configured group to the PLATFORM_ADMIN role at the trust boundary, so everything below works on roles.
OTA_ADMIN_GROUP_PATTERN = r"[A-Za-z0-9_.@+=-]{1,128}"
# Security g7a c2 S2: the CMS roles main_api's admins may assign (main_api ``_cms_assignable_groups``,
# ota_stack ``CMS_ASSIGNABLE_GROUPS``; deployment tests pin all three equal). None but the default may be the OTA admin
# group, since every main_api admin could grant it.
CMS_ASSIGNABLE_GROUPS = frozenset({"platform-admin", "fleet-operator", "fleet-viewer", "fleet-guest", "connect-agent",
                                   "product-engineer"})
# D19: either persona may approve the other's action; D34: so may a platform admin.
ELIGIBLE_APPROVER_GROUPS = frozenset({SW_RELEASE_MANAGER, OTA_CAMPAIGN_OPERATOR, PLATFORM_ADMIN})
# Client-credentials scope of the SiL runner (D26 W4).
SIL_RUNNER_SCOPE = "ota-api/sil.runner"
# D31: every campaignId/offerId CMS accepts or mints is ASCII and at most 64 bytes.
MAX_ID_BYTES = 64
# D26 C2.1: the campaign fields an approval is bound to.
CAMPAIGN_CONTENT_FIELDS = ("manifestSha256", "cohort", "waves", "rules", "thresholds", "watchWindowMs",
                           "includeLateJoiners")


class OtaRefused(Exception):
    """Base for every refusal; ``code`` is the stable machine-readable reason."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class ApprovalRefused(OtaRefused):
    pass


class PromotionRefused(OtaRefused):
    pass


class Forbidden(OtaRefused):
    pass


@dataclass(frozen=True)
class Actor:
    """Caller identity taken from the Cognito authorizer claims.

    A user token has ``sub``, ``groups`` and ``federated_ids`` (and, for a user access token,
    ``username``). The SiL runner's client-credentials token is an access token with ``scopes``
    containing SIL_RUNNER_SCOPE, a ``client_id``, and no ``username`` or groups. Holding the scope
    does not make a caller the runner; see ``is_runner`` (D31, S6/S17).
    """

    sub: str
    groups: frozenset[str] = field(default_factory=frozenset)
    federated_ids: frozenset[str] = field(default_factory=frozenset)
    # The Cognito group that gave this actor the PLATFORM_ADMIN role (the configured OTA admin group), recorded in
    # ``approverGroups`` so the audit names the real group.
    admin_group: str = PLATFORM_ADMIN
    # The token's own ``cognito:groups`` before the role mapping (review g7a c3 S1): ``is_runner`` requires these empty
    # too, so a token holding only an unmapped group (e.g. ``platform-admin``) still counts as having groups.
    token_groups: frozenset[str] = field(default_factory=frozenset)
    scopes: frozenset[str] = field(default_factory=frozenset)
    client_id: str | None = None
    token_use: str | None = None   # Cognito ``token_use``: "id" or "access"
    username: str | None = None    # present on user access tokens, absent on client credentials
    audience: str | None = None    # the ID token's ``aud``: the app client the token was issued to

    @property
    def has_runner_scope(self) -> bool:
        """The token lists the runner scope. Necessary, not sufficient: use ``is_runner``."""
        return SIL_RUNNER_SCOPE in self.scopes


def is_runner(actor: Actor, runner_client_id: str) -> bool:
    """True only for the SiL runner's client-credentials token (D31 runner identity).

    Requires all of: ``token_use == "access"``; the runner scope; no ``username``; no groups;
    ``client_id == runner_client_id``, where *runner_client_id* comes from deployment config
    (``OtaDeps.runner_client_id``), never from the token. An empty *runner_client_id* matches
    nothing (fail closed).
    """
    if not isinstance(runner_client_id, str) or not runner_client_id:
        return False
    return (actor.token_use == "access"
            and SIL_RUNNER_SCOPE in actor.scopes
            and not actor.username
            and not actor.groups
            and not actor.token_groups
            and isinstance(actor.client_id, str)
            and actor.client_id == runner_client_id)


def require_group(actor: Actor, groups: frozenset[str] | set[str]) -> None:
    """Raise Forbidden unless *actor* is a federated user in at least one of *groups*, or a federated platform admin
    (D34: ``platform-admin`` satisfies every OTA user route's group set).

    D26 C2.2: the OTA groups (``platform-admin`` included) accept only federated users, so a native Cognito user
    placed in one is refused ``NOT_FEDERATED`` on every route, reads included (v1a has no native-user OTA reader)."""
    if (set(actor.groups) & ELIGIBLE_APPROVER_GROUPS) and not actor.federated_ids:
        raise Forbidden("NOT_FEDERATED", "OTA routes accept only federated users")
    allowed = set(groups) | {PLATFORM_ADMIN}
    if actor.has_runner_scope or not (set(actor.groups) & allowed):
        raise Forbidden("FORBIDDEN", "caller is not in a group allowed on this route")


def require_user_token(actor: Actor) -> None:
    """Raise Forbidden for any token holding the runner scope, runner or not (S17: normal routes
    refuse it)."""
    if actor.has_runner_scope:
        raise Forbidden("RUNNER_SCOPE_REFUSED", "the SiL runner scope is not accepted on this route")


def is_user_client(actor: Actor, user_client_id: str) -> bool:
    """True only for an ID token issued to the CS portal's app client (security g7a c3 S1).

    Requires ``token_use == "id"`` and ``aud == user_client_id``, where *user_client_id* comes from deployment config
    (``OtaDeps.user_client_id``, env ``OTA_USER_CLIENT_ID``), never from the token. The user routes' authorizer has no
    scopes, so API Gateway passes ID tokens only; an access token is refused here as well. An empty *user_client_id*
    matches nothing (fail closed)."""
    if not isinstance(user_client_id, str) or not user_client_id:
        return False
    return (actor.token_use == "id"
            and isinstance(actor.audience, str)
            and actor.audience == user_client_id)


def require_user_client(actor: Actor, user_client_id: str) -> None:
    """Raise Forbidden ``WRONG_CLIENT`` unless ``is_user_client(actor, user_client_id)``: a token from any other app
    client in the pool (a future one, or one created by hand) can't reach the OTA user routes."""
    if not is_user_client(actor, user_client_id):
        raise Forbidden("WRONG_CLIENT", "OTA user routes accept only the CS portal app client's ID tokens")


def require_runner_scope(actor: Actor, runner_client_id: str) -> None:
    """Raise Forbidden unless ``is_runner(actor, runner_client_id)`` (S6: SiL routes refuse user
    tokens, user access tokens carrying the scope, and other app clients' tokens)."""
    if not is_runner(actor, runner_client_id):
        raise Forbidden("NOT_RUNNER", "route accepts only the SiL runner's client-credentials token")


def campaign_content_hash(campaign: dict) -> str:
    """SHA-256 hex of the canonical campaign content (D26 C2.1): bundle manifest digest, cohort,
    waves, rules, thresholds, watch window, late-joiner flag. Key order must not matter."""
    return _sha256_canonical({f: campaign.get(f) for f in CAMPAIGN_CONTENT_FIELDS})


def campaign_start_hash(campaign: dict, wave_roots, remainder_root=None, wave_counts=None) -> str:
    """SHA-256 hex of the start request's canonical content: the campaign content (C2.1) plus ``waveRoots``,
    the hex Merkle root of each wave's resolved VIN set, so the approver approves those cars (D27 W1), plus
    ``remainderRoot``, the root of the resolved VINs beyond the wave sizes (review G5 cycle 2), so the
    late-joiner job can't be fed a different remainder after the approval, plus ``waveCounts``, each wave's VIN
    count keyed like ``waveRoots``, so every sign path can check the approved prefix (review G5 cycle 3 W1)."""
    content = {f: campaign.get(f) for f in CAMPAIGN_CONTENT_FIELDS}
    content["waveRoots"] = wave_roots
    content["remainderRoot"] = remainder_root
    content["waveCounts"] = _counts(wave_counts)
    return _sha256_canonical(content)


def _counts(wave_counts):
    """``waveCounts`` as stored by DynamoDB (Decimal) hashes the same as when requested (int)."""
    if not isinstance(wave_counts, dict):
        return wave_counts
    return {k: int(v) if isinstance(v, Decimal) and v.is_finite() and v == v.to_integral_value() else v
            for k, v in wave_counts.items()}


def promotion_content_hash(bundle: dict) -> str:
    """SHA-256 hex of the rc manifest digest and target set (D26 C2.1)."""
    targets = sorted(bundle.get("targets") or [], key=lambda t: json.dumps(t, sort_keys=True))
    return _sha256_canonical({"rcManifestSha256": bundle.get("rcManifestSha256"), "targets": targets})


def make_request(actor: Actor, content_hash: str, now_ms: int) -> dict:
    """Return the request record stored on the row: requester sub, federated ids, hash, time."""
    return {"sub": actor.sub, "federatedIds": sorted(actor.federated_ids), "contentHash": content_hash,
            "requestedAtMs": now_ms}


def check_approval(request: dict, approver: Actor, current_content_hash: str, *,
                   admin_self_approval: bool = False) -> bool:
    """Raise ApprovalRefused unless the two-person rule holds; return True when the approval is a platform admin
    approving their own request (D34), else False.

    D34: when *admin_self_approval* is True (deployment setting ``OTA_ADMIN_SELF_APPROVAL``) a federated
    ``platform-admin`` approver is exempt from ``SAME_SUB`` and ``SAME_FEDERATED_IDENTITY``; every other check still
    applies. Anyone else, or any approver when the setting is off, needs a different person.

    Codes: ``SAME_SUB``, ``SAME_FEDERATED_IDENTITY``, ``NOT_ELIGIBLE``, ``NOT_FEDERATED``,
    ``CONTENT_CHANGED``.
    """
    req_sub = request.get("sub")
    req_hash = request.get("contentHash")
    req_fed = set(request.get("federatedIds") or [])
    admin_self = (admin_self_approval is True and PLATFORM_ADMIN in set(approver.groups)
                  and bool(approver.federated_ids))
    same_sub = bool(req_sub) and approver.sub == req_sub
    if not req_sub or (same_sub and not admin_self):
        raise ApprovalRefused("SAME_SUB", "the requester cannot approve their own request")
    if not (set(approver.groups) & ELIGIBLE_APPROVER_GROUPS):
        raise ApprovalRefused("NOT_ELIGIBLE", "approver is not in an eligible group")
    if not approver.federated_ids or not req_fed:
        raise ApprovalRefused("NOT_FEDERATED", "requester and approver must both be federated users")
    same_fed = bool(set(approver.federated_ids) & req_fed)
    if same_fed and not admin_self:
        raise ApprovalRefused("SAME_FEDERATED_IDENTITY", "approver shares a federated identity with the requester")
    if not req_hash or not current_content_hash or req_hash != current_content_hash:
        raise ApprovalRefused("CONTENT_CHANGED", "content changed after the request")
    return same_sub or same_fed


def approval_marks(approver: Actor, self_approved: bool) -> dict:
    """The D34 fields on every approval record: ``selfApproved`` and the approver's OTA groups (``approverGroups``)."""
    groups = {approver.admin_group if g == PLATFORM_ADMIN else g
              for g in set(approver.groups) & ELIGIBLE_APPROVER_GROUPS}
    return {"selfApproved": self_approved is True, "approverGroups": sorted(groups)}


def check_sil_gate(bundle: dict, prod_targets: list[dict], gate_config: dict) -> None:
    """Raise PromotionRefused unless S5 holds.

    *bundle* carries ``rcManifestSha256``, ``targets`` and ``silResults`` (list of
    ``{manifestSha256, suite, suiteCommit, passed, recordedAtMs}``). *gate_config* carries
    ``requiredSuites`` and ``allowedSuiteCommits``. Codes: ``NO_SIL_PASS``, ``SUITE_MISSING``,
    ``SUITE_FAILED``, ``SUITE_COMMIT_NOT_ALLOWED``, ``TARGETS_DIFFER``.
    """
    digest = bundle.get("rcManifestSha256")
    required = list(gate_config.get("requiredSuites") or [])
    allowed_commits = set(gate_config.get("allowedSuiteCommits") or [])
    results = [r for r in (bundle.get("silResults") or []) if digest and r.get("manifestSha256") == digest]
    if not required or not results:
        raise PromotionRefused("NO_SIL_PASS", "no SiL result for the rc manifest digest")
    for suite in required:
        runs = [r for r in results if r.get("suite") == suite]
        if not runs:
            raise PromotionRefused("SUITE_MISSING", f"no SiL result for required suite {suite}")
        # Latest result wins; on a timestamp tie a failure wins (fail closed).
        latest = max(runs, key=lambda r: (r.get("recordedAtMs") or 0, r.get("passed") is not True))
        if latest.get("passed") is not True:
            raise PromotionRefused("SUITE_FAILED", f"latest result of suite {suite} is not a pass")
        if latest.get("suiteCommit") not in allowed_commits:
            raise PromotionRefused("SUITE_COMMIT_NOT_ALLOWED", f"suite {suite} ran from a commit not in gate config")
    tested, prod = _target_set(bundle.get("targets")), _target_set(prod_targets)
    if not tested or tested != prod:
        raise PromotionRefused("TARGETS_DIFFER", "PROD target set differs from the tested rc target set")


def _target_set(targets) -> set[tuple]:
    return {(t.get("targetId"), t.get("artifactKey"), t.get("sha256"), t.get("headerDigest"),
             t.get("role", "install")) for t in (targets or [])}


def _sha256_canonical(value) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def check_ascii_id(value, field_name: str) -> str:
    """Return *value* if it is an ASCII string of 1..MAX_ID_BYTES bytes, else raise OtaRefused (D31)."""
    if (not isinstance(value, str) or not value or len(value) > MAX_ID_BYTES
            or any(not (0x20 <= ord(c) <= 0x7E) for c in value)):
        raise OtaRefused("INVALID_ID", f"{field_name} must be 1..{MAX_ID_BYTES} printable ASCII bytes")
    return value
