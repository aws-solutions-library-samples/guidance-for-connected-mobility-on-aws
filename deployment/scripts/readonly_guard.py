# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Make a dry run provably read-only.

Spec: ADP ``.kiro/specs/2026-09-30-cms-adp-convergence-stage1`` decisions.md 2026-10-02
"Group 2 review cycle 1 rulings" ruling 8, and the CMS re-VIN area session's ruling that
the guard is installed for the whole process at start (decisions.md "CMS re-VIN area").

Two layers:

``install_process_guard()``
    Wraps ``botocore.client.BaseClient._make_api_call``, the one method every generated
    client method (and every boto3 resource, paginator and waiter) goes through. Any
    operation whose name does not start with a read prefix raises ``ReadOnlyViolation``
    before parameters are validated, the request is signed, or any ``before-call``
    handler (including a botocore ``Stubber``) runs. It covers clients from every
    session in the process, including ones a library builds on its own. Dry-run CLIs
    call it as the first statement after argument parsing, before any session or client
    exists. It also registers the event-level guard on the boto3 default session.

``install(session)`` / ``install_on_client(client)``
    The event-level guard: a ``before-call`` handler on one session or client. Kept for
    callers that want a guard on a specific object; it does NOT cover other sessions, and
    a ``Stubber`` activated before it short-circuits it.

Usage::

    args = parser.parse_args(argv)
    if not args.apply:
        readonly_guard.install_process_guard()
    session = boto3.Session(region_name=args.region)
"""

from __future__ import annotations

# "Head": S3 HeadObject / HeadBucket, the only AWS operations named Head* (both HTTP HEAD reads;
# pinned by tests/test_readonly_guard.py::test_every_head_operation_is_an_http_head). The 2c preflight
# probes manifest objects with head_object (issue 2026-12-06-readonly-guard-refuses-head-object).
READ_PREFIXES = (
    "Describe", "Get", "List", "Scan", "Query", "BatchGet", "TestAuthorization", "Head",
)

# Exact-match read operations outside the ``READ_PREFIXES`` set.
# ``FilterLogEvents`` (CloudWatch Logs) is the one ``Filter*`` operation botocore knows
# today (pinned by tests/test_readonly_guard.py::test_every_filter_operation_is_filter_log_events),
# and it is an HTTP POST read: the service pattern is a POST body with a query. A prefix
# admission ``"Filter"`` would silently admit any future ``Filter*`` write (e.g. a batch
# predicate-filter writer), so the admission is exact. retire_model.py --check reads the
# processor's check-in log through FilterLogEvents (spec
# 2026-12-07-retire-cms-fleet-model D11 list 6; T3.1 security review S1).
READ_EXACT: frozenset = frozenset({"FilterLogEvents"})

_MARK = "_cms_readonly_guard"


class ReadOnlyViolation(RuntimeError):
    """Raised when a dry run attempts a mutating AWS call."""


def _is_read(operation_name: str) -> bool:
    if not isinstance(operation_name, str):
        return False
    if operation_name in READ_EXACT:
        return True
    return operation_name.startswith(READ_PREFIXES)


def _handler(model, **_kwargs):
    name = model.name
    if not _is_read(name):
        raise ReadOnlyViolation(f"dry run refused mutating call {model.service_model.service_name}:{name}")


def install(session) -> None:
    """Install the event-level guard on a ``boto3.Session``."""
    session.events.register("before-call.*.*", _handler, unique_id="readonly-guard")


def install_on_client(client) -> None:
    """Install the event-level guard on a single already-created client."""
    client.meta.events.register("before-call.*.*", _handler, unique_id="readonly-guard")


def process_guard_installed() -> bool:
    """True if ``install_process_guard`` is active in this process."""
    import botocore.client

    return bool(getattr(botocore.client.BaseClient._make_api_call, _MARK, False))


def install_process_guard() -> None:
    """Refuse every non-read AWS operation made anywhere in this process.

    Idempotent. There is deliberately no public uninstall: a dry-run process stays
    read-only until it exits. Tests that need to undo it run the guarded code in a
    subprocess, or use ``_uninstall_process_guard_for_tests``.
    """
    import boto3
    import botocore.client

    if not process_guard_installed():
        original = botocore.client.BaseClient._make_api_call

        def _guarded_make_api_call(self, operation_name, api_params):
            if not _is_read(operation_name):
                service = getattr(getattr(self, "_service_model", None), "service_name", "?")
                raise ReadOnlyViolation(f"dry run refused mutating call {service}:{operation_name}")
            return original(self, operation_name, api_params)

        setattr(_guarded_make_api_call, _MARK, True)
        _guarded_make_api_call._cms_readonly_original = original  # type: ignore[attr-defined]
        botocore.client.BaseClient._make_api_call = _guarded_make_api_call

    # The default session too, so ``boto3.client(...)`` carries the event-level guard.
    if boto3.DEFAULT_SESSION is None:
        boto3.setup_default_session()
    install(boto3.DEFAULT_SESSION)


def install_dry_run_guard(*, athena_sql_prefix: str) -> None:
    """Install the dry-run process guard: admits reads + exactly the one SELECT.

    Called BEFORE any client is built.  Admits:

    * All read operations.
    * ``athena:StartQueryExecution`` whose ``QueryString`` starts with
      ``athena_sql_prefix`` — the SELECT generated by the script.

    All other write operations raise :class:`ReadOnlyViolation`.

    Idempotent; unwraps any prior guard before installing.

    Mutation ``if sql.startswith(_sqp):`` → ``if False:``
    → the approved SELECT raises ReadOnlyViolation →
    ``test_dry_run_guard_admits_select_via_stubber`` fails (unexpected exception).

    Mutation ``if sql.startswith(_sqp):`` → ``if True:``
    → any Athena statement is admitted →
    ``test_dry_run_guard_refuses_other_athena_statements`` fails
    (ReadOnlyViolation not raised for DROP TABLE → pytest.raises DID NOT RAISE).
    """
    import boto3  # noqa: F401 — import kept for consistency; no session install (C2 fix)
    import botocore.client

    current = botocore.client.BaseClient._make_api_call
    original = getattr(current, "_cms_readonly_original", current)

    _sqp = athena_sql_prefix

    def _dry_run_make_api_call(self, operation_name, api_params):
        if _is_read(operation_name):
            return original(self, operation_name, api_params)

        service = getattr(
            getattr(self, "_service_model", None), "service_name", "?"
        )

        if operation_name == "StartQueryExecution":
            sql = api_params.get("QueryString", "")
            if sql.startswith(_sqp):
                return original(self, operation_name, api_params)
            raise ReadOnlyViolation(
                f"dry-run guard refused {service}:StartQueryExecution — "
                f"QueryString does not start with expected prefix; "
                f"got {sql[:80]!r}"
            )

        raise ReadOnlyViolation(
            f"dry run refused mutating call {service}:{operation_name}"
        )

    setattr(_dry_run_make_api_call, _MARK, True)
    _dry_run_make_api_call._cms_readonly_original = original  # type: ignore[attr-defined]
    botocore.client.BaseClient._make_api_call = _dry_run_make_api_call
    # C2 fix: no session-level install here.


def install_allowlist_guard(allowed_writes: "frozenset[str]") -> None:
    """Replace any current process guard with one that permits only reads and
    the listed write operations.

    For ``--apply`` mode: only the two approved AWS writes are permitted.
    All other mutations raise :class:`ReadOnlyViolation`.

    Idempotent. Unwraps any prior guard before installing so the original
    ``_make_api_call`` is always the innermost delegate.

    ``allowed_writes`` example: ``frozenset({"UpdateItem", "PutObject"})``
    """
    import boto3
    import botocore.client

    current = botocore.client.BaseClient._make_api_call
    original = getattr(current, "_cms_readonly_original", current)

    _allowed = frozenset(allowed_writes)

    def _allowlist_make_api_call(self, operation_name, api_params):
        if not _is_read(operation_name) and operation_name not in _allowed:
            service = getattr(
                getattr(self, "_service_model", None), "service_name", "?"
            )
            raise ReadOnlyViolation(
                f"apply guard refused {service}:{operation_name}; "
                f"allowed writes: {sorted(_allowed)}"
            )
        return original(self, operation_name, api_params)

    setattr(_allowlist_make_api_call, _MARK, True)
    _allowlist_make_api_call._cms_readonly_original = original  # type: ignore[attr-defined]
    botocore.client.BaseClient._make_api_call = _allowlist_make_api_call
    # C2: no session-level install — the process wrapper is the sole guard.
    # install(DEFAULT_SESSION) registered _handler (read-only) on the session, which
    # fired inside original() and refused writes the wrapper had already admitted.


def _uninstall_process_guard_for_tests() -> None:
    """Restore the original ``_make_api_call`` and drop the default session's handler (tests only).

    ``install_process_guard`` also registers ``_handler`` on ``boto3.DEFAULT_SESSION``; leaving it
    there made every later client built from the default session refuse writes
    (``ReadOnlyViolation``) in tests that ran after an uninstall.
    """
    import boto3
    import botocore.client

    current = botocore.client.BaseClient._make_api_call
    original = getattr(current, "_cms_readonly_original", None)
    if original is not None:
        botocore.client.BaseClient._make_api_call = original
    # Other tests replace boto3.DEFAULT_SESSION with fakes whose ``events`` has no ``unregister``;
    # an uninstall must not raise there (it broke ~700 later tests' setup in a full run).
    unregister = getattr(getattr(boto3.DEFAULT_SESSION, "events", None), "unregister", None)
    if callable(unregister):
        unregister("before-call.*.*", unique_id="readonly-guard")


def install_apply_guard(
    *,
    vehicles_table: str,
    update_condition: str,
    athena_sql_prefix: str,
    backup_bucket_prefix: str,
    backup_key_prefix: str,
) -> None:
    """Install the ``--apply`` process guard with parameter-level checks.

    Called BEFORE any client is built so the guard is active for the entire
    ``--apply`` run, including client construction itself.  Admits:

    * All read operations.
    * ``athena:StartQueryExecution`` whose ``QueryString`` starts with
      ``athena_sql_prefix`` (the ``SELECT`` generated by the script).
    * ``dynamodb:UpdateItem`` on ``vehicles_table`` with
      ``ConditionExpression`` exactly equal to ``update_condition`` (the caller's
      write-once condition; this module names no table field).
    * ``s3:PutObject`` to a bucket whose name starts with
      ``backup_bucket_prefix`` and whose key starts with ``backup_key_prefix``.

    All other write operations raise :class:`ReadOnlyViolation`.

    Parameters are inspected in the ``before-parameter-build`` layer via the
    ``botocore.client.BaseClient._make_api_call`` wrapper — the same mechanism
    used by :func:`install_process_guard`.

    Idempotent; unwraps any prior guard before installing.

    Mutation: install this AFTER ``_build_clients()`` →
    ``test_main_apply_installs_guard_before_clients`` fails.
    """
    import boto3
    import botocore.client

    current = botocore.client.BaseClient._make_api_call
    original = getattr(current, "_cms_readonly_original", current)

    _vt = vehicles_table
    _sqp = athena_sql_prefix
    _bbp = backup_bucket_prefix
    _bkp = backup_key_prefix

    def _apply_make_api_call(self, operation_name, api_params):
        if _is_read(operation_name):
            return original(self, operation_name, api_params)

        service = getattr(
            getattr(self, "_service_model", None), "service_name", "?"
        )

        if operation_name == "StartQueryExecution":
            sql = api_params.get("QueryString", "")
            if sql.startswith(_sqp):
                return original(self, operation_name, api_params)
            raise ReadOnlyViolation(
                f"apply guard refused {service}:StartQueryExecution — "
                f"QueryString does not start with expected prefix; "
                f"got {sql[:80]!r}"
            )

        if operation_name == "UpdateItem":
            if (
                api_params.get("TableName") == _vt
                and api_params.get("ConditionExpression")
                == update_condition
            ):
                return original(self, operation_name, api_params)
            raise ReadOnlyViolation(
                f"apply guard refused {service}:UpdateItem — "
                f"TableName={api_params.get('TableName')!r} "
                f"ConditionExpression={api_params.get('ConditionExpression')!r}"
            )

        if operation_name == "PutObject":
            bucket = api_params.get("Bucket", "")
            key = api_params.get("Key", "")
            if bucket.startswith(_bbp) and key.startswith(_bkp):
                return original(self, operation_name, api_params)
            raise ReadOnlyViolation(
                f"apply guard refused {service}:PutObject — "
                f"Bucket={bucket!r} Key={key!r}"
            )

        raise ReadOnlyViolation(
            f"apply guard refused {service}:{operation_name}"
        )

    setattr(_apply_make_api_call, _MARK, True)
    _apply_make_api_call._cms_readonly_original = original  # type: ignore[attr-defined]
    botocore.client.BaseClient._make_api_call = _apply_make_api_call
    # C2: no session-level install — the process wrapper is the sole guard.
    # install(DEFAULT_SESSION) registered _handler (read-only) on every client built
    # after this point, causing before-call to refuse the very writes the wrapper admits.
