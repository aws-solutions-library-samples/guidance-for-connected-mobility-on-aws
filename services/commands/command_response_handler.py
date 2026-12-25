"""
Command Response Handler — IoT rule action that processes vehicle command acks.
Triggered by IoT rules on:
  - 'cms/commands/things/+/executions/+/response/protobuf' (FWE protobuf)
  - 'cms/commands/+/response' (legacy JSON from MQTT direct simulators)
  - 'cms/commands/things/+/executions/+/sovd/response' (SOVD JSON diagnostics)
Updates command status in DDB and, for SOVD responses, writes dtc-history rows.

SOVD topic routing rationale (Task 2.3):
  Topic-based routing is used (event['topic'] matching the SOVD sub-path) rather than
  payload-field inspection (checking command_type in the JSON body).  The IoT rule SQL
  `SELECT * FROM 'cms/commands/things/+/executions/+/sovd/response'` provides a strong
  guarantee at the broker level that only SOVD messages reach this branch; payload-field
  inspection would be spoofable by any ill-formed sidecar publishing to the topic with
  an unexpected command_type value.  The IoT rule is the authoritative discriminator.
"""
import hashlib
import json
import logging
import os
import re
import base64
import binascii
import boto3
import time
import zlib
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, timedelta

from _shared.ecu_by_number import ECU_NAME_TO_NUM_STR as _ECU_NAME_TO_NUM_STR

logger = logging.getLogger(__name__)

ddb = boto3.resource('dynamodb')
STAGE = os.environ.get('DEPLOYMENT_STAGE', 'prod')
COMMANDS_TABLE = ddb.Table(os.environ.get('COMMANDS_TABLE', f'cms-{STAGE}-storage-commands'))
DTC_HISTORY_TABLE = ddb.Table(os.environ.get('DTC_HISTORY_TABLE', f'cms-{STAGE}-storage-dtc-history'))
VEHICLES_TABLE = ddb.Table(os.environ.get('VEHICLES_TABLE', f'cms-{STAGE}-storage-vehicles'))
MAINTENANCE_ALERTS_TABLE = ddb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE', f'cms-{STAGE}-storage-maintenance-alerts'))

# Maximum payload size to inline as `response` Map on the DDB command row.
# Matches the sidecar's own offload threshold (realtime_telemetry_simulator.py:1886).
# The `run_routine` path bypasses the sidecar's size guard (storage_uri=None, no
# threshold check), so this handler-side guard is the only thing preventing an
# oversized `run_routine` body from being written to DDB.
# NOTE: this is separate from DDB's 400 KB item limit — 80 KB is the sidecar's
# offload trigger, and we keep handler-side behaviour consistent with that contract.
_RESPONSE_SIZE_THRESHOLD_BYTES = 80 * 1024  # 81 920 bytes

# D6 (spec 2026-12-10-one-cloud-connection-per-car): a large SOVD response arrives as
# {correlation_id, status, command_type, encoding: "gzip+base64", data}. The decoded
# body is capped so a small gzip bomb cannot exhaust the Lambda's memory.
_SOVD_ENCODING_GZIP_B64 = 'gzip+base64'
# Just above the 300 KB store limit below: a larger body is never stored, so decoding it only costs memory
# (security review Group 3, Suggestion 2).
_SOVD_DECODED_MAX_BYTES = 320 * 1024
_SOVD_DECODE_CHUNK_BYTES = 64 * 1024
_SOVD_DECODE_FAILED_REASON = 'RESPONSE_DECODE_FAILED'
# A decoded response is stored inline like an inline one, but D6 compresses only
# responses whose JSON is over 80 KB, so the 80 KB inline limit would drop every one.
# Decoded responses get their own limit, under DynamoDB's 400 KB item size with room
# for the row's other attributes. Above it the response map is not written (logged),
# as for an oversized inline response today.
_DECODED_RESPONSE_INLINE_MAX_BYTES = 300 * 1024


class _SovdDecodeError(ValueError):
    """An encoded SOVD response that cannot be decoded into a JSON object."""


def _gunzip_capped(blob: bytes, cap: int) -> bytes:
    """Gunzip one gzip member, refusing output past ``cap`` bytes, truncation and trailing data."""
    decomp = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    out = bytearray()
    pending = blob
    try:
        while True:
            out += decomp.decompress(pending, _SOVD_DECODE_CHUNK_BYTES)
            if len(out) > cap:
                raise _SovdDecodeError(f'decompressed size exceeds {cap} bytes')
            pending = decomp.unconsumed_tail
            if decomp.eof or not pending:
                break
    except zlib.error as e:
        raise _SovdDecodeError(f'bad gzip: {e}') from e
    if not decomp.eof:
        raise _SovdDecodeError('truncated gzip stream')
    if decomp.unused_data:
        raise _SovdDecodeError('trailing data after gzip stream')
    return bytes(out)


def _decode_sovd_payload(payload: dict) -> dict:
    """Return the logical SOVD response for ``payload``.

    No ``encoding`` key: ``payload`` unchanged (the inline path). ``encoding ==
    "gzip+base64"``: ``data`` is strict-base64-decoded, gunzipped (capped) and
    JSON-parsed; the resulting object is merged over the envelope without
    ``encoding``/``data``, so the result equals the same response sent inline.
    A decoded field that contradicts an envelope field is refused. Any other
    ``encoding`` value (including null) is refused. Raises ``_SovdDecodeError``.
    """
    if 'encoding' not in payload:
        return payload
    encoding = payload.get('encoding')
    if encoding != _SOVD_ENCODING_GZIP_B64:
        raise _SovdDecodeError(f'unknown encoding {encoding!r}')
    data = payload.get('data')
    if not isinstance(data, str) or not data:
        raise _SovdDecodeError('data is not a non-empty string')
    try:
        blob = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as e:
        raise _SovdDecodeError(f'bad base64: {e}') from e
    raw = _gunzip_capped(blob, _SOVD_DECODED_MAX_BYTES)
    try:
        body = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise _SovdDecodeError(f'not JSON: {type(e).__name__}') from e
    if not isinstance(body, dict):
        raise _SovdDecodeError(f'decoded JSON is a {type(body).__name__}, not an object')
    envelope = {k: v for k, v in payload.items() if k not in ('encoding', 'data')}
    for key in set(envelope) & set(body):
        if envelope[key] != body[key]:
            raise _SovdDecodeError(f'decoded {key!r} contradicts the envelope')
    return {**envelope, **body}

# FWE protobuf status enum → string
FWE_STATUS_MAP = {
    0: 'UNKNOWN',
    1: 'SUCCEEDED',
    2: 'TIMEOUT',
    4: 'FAILED',
    10: 'IN_PROGRESS',
}

# SOVD topic suffix that the IoT rule routes on
_SOVD_TOPIC_SUFFIX = '/sovd/response'

# Terminal SOVD command statuses.  A command that has reached any of these states
# is considered settled — it must NOT be overwritten by a later non-terminal
# message (e.g. an out-of-order PROGRESS after the terminal has arrived).
# F22 (decisions.md 2026-09-04): the earlier guard covered only SUCCEEDED, leaving
# PARTIAL and FAILED strandable by a late PROGRESS.  Both are now protected.
# F21: 'SUCCEEDED' is a cross-file literal contract with the sidecar; do NOT rename.
_TERMINAL_STATUSES: frozenset = frozenset({'SUCCEEDED', 'PARTIAL', 'FAILED'})

# A clear completes the code's open maintenance alerts (spec
# 2026-11-12-dtc-clear-completes-alert): DMS attaches a car's codes from its OPEN,
# SCHEDULED and IN_PROGRESS alerts. Copied from main_api `dtc_clear.py` (a different
# Lambda package); test_remote_clear_completes_alert.test_constants_match_main_api_dtc_clear
# pins the copies together.
OPEN_ALERT_STATUSES = ('OPEN', 'SCHEDULED', 'IN_PROGRESS')
ALERTS_INDEX = 'vehicleId-timestamp-index'
ALERT_COMPLETE_UPDATE = 'SET #s = :s, updatedAt = :u'
ALERT_COMPLETE_CONDITION = '#s = :prev AND vehicleId = :v AND dtcCode = :c'
ALERTS_KEY_CONDITION = 'vehicleId = :v AND #ts <= :t'
# EMF metric constants (parity-tested against main_api/dtc_clear.py)
ALERT_COMPLETION_METRIC_NAMESPACE = 'CMS/DtcClear'
ALERT_COMPLETION_METRIC_NAME = 'AlertCompletionFailed'


def _parse_protobuf(payload_bytes):
    """Decode FWE CommandResponse protobuf."""
    import command_response_pb2 as resp_pb
    resp = resp_pb.CommandResponse()
    resp.ParseFromString(payload_bytes)
    return {
        'commandId': resp.command_id,
        'status': FWE_STATUS_MAP.get(resp.status, 'UNKNOWN'),
        'reason': resp.reason_description,
        'reasonCode': resp.reason_code,
    }


def _extract_s3_key_from_uri(storage_uri: str) -> str:
    """Extract the S3 object key from an s3:// URI.

    R2 (spec): the DDB row stores the S3 key, not the pre-signed URL.
    Pre-signed URL generation happens on-demand at history GET route runtime,
    scoped to 15 minutes, using the caller's identity.  Storing a pre-signed
    URL would embed a bearer token with a fixed expiry in the audit record.

    FG2.2 (security-review Cycle 2 Warning #2): any URI that does not begin
    with 's3://' is rejected — return None and log a WARNING.  The caller
    must treat None as "no valid S3 storage" and MUST NOT store the raw string
    in the DDB Item's s3Key field.  This prevents a rogue sidecar from
    injecting an https:// pre-signed URL (complete with X-Amz-Signature) into
    the audit record via the storage_uri field.

    Args:
        storage_uri: e.g. 's3://cms-staging-storage-sovd-responses/VIN/corr.json'

    Returns:
        Object key string (e.g. 'VIN/corr.json'), or None if the URI is not
        a valid s3:// URI.
    """
    if storage_uri is None:
        return None

    # Suggestion cleanup 2026-09-01 (reviewer C4 Suggestion 2 / SR C3 Suggestion 2):
    # defend against non-string inputs (list, dict, int) from a rogue or
    # malformed sidecar. The top-level handler catches AttributeError but a
    # typed guard here fails cleanly with a specific WARNING and avoids the
    # implicit stack-trace log.
    if not isinstance(storage_uri, str):
        logger.warning(
            "non-string storage_uri rejected, type=%s — "
            "the sidecar contract requires an s3:// URI as a string.",
            type(storage_uri).__name__,
        )
        return None

    if not storage_uri.startswith('s3://'):
        # Determine scheme for the warning log (safe to log — we do NOT echo the full URI)
        scheme = storage_uri.split('://')[0] if '://' in storage_uri else '<no-scheme>'
        logger.warning(
            "non-s3:// storage_uri rejected, scheme=%s — "
            "refusing to persist non-S3 URI to avoid storing bearer tokens",
            scheme,
        )
        return None

    # Remove 's3://<bucket>/' prefix to isolate the object key
    # Format: s3://<bucket>/<key>
    without_scheme = storage_uri[5:]  # strip 's3://'
    slash_pos = without_scheme.find('/')
    if slash_pos >= 0:
        return without_scheme[slash_pos + 1:]
    return without_scheme


def _write_dtc_history_rows(vehicle_id: str, command_id: str, correlation_id: str,
                             components: dict, now_ms: int) -> None:
    """Write dtc-history rows for a sovd_read_dtcs response.

    Per D-4 (spec 2026-09-29-dtc-clear-and-injection-truth-model) and the dedup
    contract from 2026-06-17-dtc-dedup-first-last-seen-schedule-service:

    For each DTC in each component:
      1. Query the sparse `active-code-index` GSI by (vehicleId, activeCode=code).
      2. On HIT  → UpdateItem keyed with the timestamp FROM THE GSI RESULT,
                    incrementing occurrenceCount and setting lastSeenAt.
      3. On MISS → PutItem the full item with timestamp=now_ms, code=code,
                   ecu=ecu_id, activeCode=code (sparse GSI key).

    Field names:
      - 'code'  (not 'dtcCode')  — matches all 946 existing rows and every consumer.
      - 'ecu'   (not 'ecuId')   — matches the frontend, dtc_ecu.py, and D-4 decision.
      - 'timestamp' as the RANGE key — no ConditionalPutItem with attribute_not_exists,
        which with a composite key writes a new row per scan (D-4 failure mode).

    Args:
        vehicle_id:     VIN or vehicle identifier.
        command_id:     The commandId of the SOVD read_dtcs command.
        correlation_id: Correlation ID from the SOVD response payload.
        components:     The 'components' dict from the SOVD response.
        now_ms:         Current epoch milliseconds for firstSeenAt/lastSeenAt.
    """
    row_index = 0
    for ecu_id, ecu_data in components.items():
        dtcs = ecu_data.get('dtcs', [])
        for dtc in dtcs:
            dtc_code = dtc.get('code', '')
            if not dtc_code:
                continue

            freeze_frame = dtc.get('freeze_frame') or {}

            # Use a per-DTC timestamp offset to guarantee unique (vehicleId, timestamp) keys
            # within a single SOVD scan response.  Multiple DTCs arrive with the same now_ms;
            # without an offset, PutItem for the second DTC would overwrite the first.
            dtc_ts = now_ms + row_index
            row_index += 1

            # Step 1: query the sparse active-code-index GSI to find any existing
            # ACTIVE row for (vehicleId, activeCode=dtc_code).
            gsi_items = []
            try:
                gsi_resp = DTC_HISTORY_TABLE.query(
                    IndexName='active-code-index',
                    KeyConditionExpression='vehicleId = :v AND activeCode = :c',
                    ExpressionAttributeValues={
                        ':v': vehicle_id,
                        ':c': dtc_code,
                    },
                )
                gsi_items = gsi_resp.get('Items', [])
            except Exception as gsi_err:
                # GSI may not exist yet (e.g. in older test fixtures) or call may fail —
                # log and fall through to PutItem.
                print(f"⚠️ GSI query failed for {vehicle_id}/{dtc_code}: {gsi_err}")

            if gsi_items:
                # Step 2: HIT — existing ACTIVE row.  UpdateItem keyed with the
                # timestamp FROM THE GSI RESULT (the base-table RANGE key).
                existing = gsi_items[0]
                existing_ts = existing.get('timestamp')
                if existing_ts is not None:
                    # FG9 — backfill `ecu` onto a row that has none.
                    #
                    # Found by the first live run of the Group 4 gate, 2026-09-30.
                    # D5's whole point is that this path is the ONLY producer that
                    # observes which ECU a fault belongs to. But it is not the only
                    # producer that writes the row: `fwe-uds-dtc` (the FWE →
                    # Flink pipeline) had already created an ACTIVE P0420 row ~40 s
                    # before the SOVD scan, carrying no `ecu`. The GSI therefore
                    # HIT, this branch ran, and the observed ECU was discarded —
                    # so the row stayed ECU-less and D5 was closed in the unit
                    # tests and still open in production.
                    #
                    # Writing `ecu` here does NOT contradict spec § "Explicitly NOT
                    # backfilling `ecu` onto the 946 existing rows". That section
                    # refuses to persist a *derived* ECU, because a stored guess is
                    # indistinguishable from a measurement. This value is the
                    # opposite: it is the component key the vehicle itself answered
                    # on. `ecuObservedBy`/`ecuObservedAt` record that provenance so
                    # a later reader can still tell measured from inferred — which
                    # is the property that section actually protects.
                    #
                    # `if_not_exists` so a real observation is never overwritten by
                    # a later one, and so this is idempotent under QoS-1 redelivery.
                    update_expr = (
                        'SET occurrenceCount = '
                        'if_not_exists(occurrenceCount, :zero) + :one, '
                        'lastSeenAt = :now'
                    )
                    expr_vals = {':one': 1, ':zero': 0, ':now': now_ms}
                    if ecu_id:
                        update_expr += (
                            ', ecu = if_not_exists(ecu, :ecu)'
                            ', ecuObservedBy = if_not_exists(ecuObservedBy, :obs)'
                            ', ecuObservedAt = if_not_exists(ecuObservedAt, :now)'
                        )
                        expr_vals[':ecu'] = ecu_id
                        expr_vals[':obs'] = 'sovd'
                    # `sovdLastSeenAt` is SOVD-specific and always refreshed — unlike
                    # the three fields above, which use if_not_exists so a first real
                    # observation is never overwritten.
                    #
                    # It answers a question nothing else on the row can: "when did a
                    # real diagnostic read of the vehicle last confirm this fault?"
                    # `lastSeenAt` cannot, because the cloud producers bump it too;
                    # `source` and `commandId` cannot, because on this branch the row
                    # belongs to whichever producer created it and overwriting their
                    # provenance would be a lie.
                    #
                    # It is also what makes the Group 4 live gate assertable: the
                    # harness needs "the observing path touched this row during THIS
                    # run", and `ecuObservedAt` is pinned to the FIRST observation by
                    # if_not_exists, so it goes stale from run 2 onward — the same
                    # vacuity FG5.2's commandId floor was added to prevent.
                    update_expr += ', sovdLastSeenAt = :now'
                    try:
                        DTC_HISTORY_TABLE.update_item(
                            Key={'vehicleId': vehicle_id, 'timestamp': existing_ts},
                            UpdateExpression=update_expr,
                            ExpressionAttributeValues=expr_vals,
                        )
                        continue
                    except Exception as update_err:
                        print(f"⚠️ Failed to increment occurrenceCount for "
                              f"{vehicle_id}/{dtc_code}: {update_err}")
                        # Fall through to PutItem with a fresh timestamp

            # Step 3: MISS (or UpdateItem failed) — PutItem a fresh row.
            item = {
                'vehicleId': vehicle_id,
                'timestamp': dtc_ts,       # RANGE key — unique per DTC in this response
                'code': dtc_code,           # field name used by all 946 existing rows
                'source': 'sovd',
                'commandId': command_id,
                'correlationId': correlation_id,
                'ecu': ecu_id,             # field name consumed by frontend + dtc_ecu.py
                'activeCode': dtc_code,    # sparse GSI key; REMOVED on clear
                'status': 'ACTIVE',
                'firstSeenAt': dtc_ts,
                'lastSeenAt': dtc_ts,
                # Same field the dedup-hit branch refreshes, so both paths leave one
                # consistent "SOVD confirmed this fault at T" trace regardless of
                # which producer owns the row.
                'sovdLastSeenAt': now_ms,
                'occurrenceCount': 1,
            }
            if freeze_frame:
                item['freezeFrame'] = freeze_frame
            # Provenance, matching the dedup-update branch. A row THIS path created is
            # unambiguously a measurement — it exists because the vehicle answered — so
            # it must carry the same marker as a backfill onto another producer's row.
            #
            # Guarded on a non-empty ecu_id for the same reason the dedup branch is
            # (review Cycle 5 Suggestion): writing ecuObservedBy='sovd' beside ecu=''
            # would claim a measurement that carries no ECU, which is worse than
            # recording neither.
            if ecu_id:
                item['ecuObservedBy'] = 'sovd'
                item['ecuObservedAt'] = now_ms

            try:
                DTC_HISTORY_TABLE.put_item(Item=item)
            except Exception as e:
                msg = f'sovd_read_dtcs: failed to write dtc-history for {vehicle_id}/{dtc_code}: {e}'
                print(f"⚠️ {msg}")
                # A read_dtcs that persisted nothing is not a successful scan —
                # surface the failure onto the command row so the UI can see it,
                # the same way the clear path surfaces its failures.
                _surface_clear_error(command_id, msg)


def _surface_clear_error(command_id: str, error_msg: str) -> None:
    """Surface a sovd_clear_dtcs path failure onto the command row.

    Swallowing a revocation failure with print + return would report success to
    the operator — D2's shape again.  A failed revoke that writes nothing to
    the command row is indistinguishable from a succeeded one.

    The update is best-effort: if it fails itself, we log and move on.
    """
    try:
        COMMANDS_TABLE.update_item(
            Key={'commandId': command_id},
            UpdateExpression='SET clearError = :e REMOVE clearPending',
            ExpressionAttributeValues={':e': error_msg},
        )
    except Exception as surface_err:
        logger.error(
            'Failed to surface clear error for %s onto command row: %s',
            command_id, surface_err,
        )


def _matching_fault_state_keys(ecus: dict, ecu_num_str: str) -> list:
    """ALL keys in `faultState.ecus` that denote the given ECU number.

    Returns every match, not the first. `faultState.ecus` keys are labels, not
    identifiers — `_parse_map` derives an ECU's identity from its `req`/`resp` CAN
    addresses (long form) or its position (short form) and never reads the key, so
    `'2'` and `'ECU2'` are both valid for the same ECU and can legitimately COEXIST
    on one item (two writers, two vintages).

    Returning only the first match is what review Cycle 5 flagged: a clear would
    revoke one spelling, leave the other live, and still report SUCCEEDED with no
    `clearError` — so the fault returns on the next idle tick, which is the exact
    failure this spec exists to close. The docstring of the original single-match
    helper already argued "a third spelling could appear"; if that is true then all
    matches must be revoked, not one.
    """
    if not isinstance(ecus, dict):
        return []
    return [
        str(k) for k in ecus
        if _normalise_fault_state_ecu_key(str(k)) == ecu_num_str
    ]


def _remove_fault_state_for_ecu(vehicle_id: str, ecu_key: str,
                                  codes_to_clear: list, command_id: str) -> None:
    """Remove cleared DTC codes from faultState on the vehicle item.

    Part of the sovd_clear_dtcs revocation path.  UpdateItem only — never
    DeleteItem.  Reads current faultState, computes the residual, writes back.
    Mirrors simulation_lambda._set_faults's REMOVE path: when ecus becomes
    empty, faultState is REMOVE'd from the item entirely.

    Matches keys through `_matching_fault_state_keys`, so it shares the label
    tolerance of the planning step rather than matching literally. Review Cycle 5
    caught the divergence: this function re-read `faultState` and matched
    `ecu_key` exactly, with none of `_find_fault_state_entry`'s tolerance and no
    error on a miss — FG8's defect verbatim, one function further down, where a
    miss was logged at INFO and reported as success.

    On DDB failure, or on finding nothing to revoke, surfaces the error onto the
    command row rather than swallowing with print + return (which would report
    success to the operator).

    Args:
        vehicle_id:      VIN or vehicleId key.
        ecu_key:         ECU key as resolved by the planning step. Matched
                         tolerantly, and EVERY key denoting the same ECU is revoked.
        codes_to_clear:  the codes the planning step named. Since FG14 this is a
                         CROSS-CHECK, not the scope: a 0x14 wipes the addressed ECU's
                         whole memory (DU-1), so every code under every matching key is
                         revoked and a divergence is logged at INFO. The blast-radius
                         guard is unchanged and remains per-ECU — codes on OTHER ECUs
                         are never touched.
                         (Docstring corrected per review Cycle 7: it previously said
                         "remove from that ECU only", describing the superseded
                         per-code contract. A docstring out of step with its code is
                         the shape that produced Cycle 6's Critical.)
        command_id:      Used to surface failures onto the command row.
    """
    try:
        resp = VEHICLES_TABLE.get_item(Key={'vehicleId': vehicle_id})
    except Exception as e:
        msg = f'sovd_clear_dtcs: vehicles get_item failed for {vehicle_id}: {e}'
        logger.error(msg)
        _surface_clear_error(command_id, msg)
        return

    item = resp.get('Item')
    if not item:
        logger.warning('sovd_clear_dtcs: vehicle %s not found in vehicles table', vehicle_id)
        return

    fault_state = item.get('faultState')
    if not fault_state:
        # No faultState on this vehicle — nothing to revoke.
        return

    ecus = dict(fault_state.get('ecus') or {})
    # Tolerant match, and EVERY key denoting this ECU — two spellings can coexist.
    target_keys = _matching_fault_state_keys(ecus, _normalise_fault_state_ecu_key(ecu_key))
    if not target_keys:
        # Surfaced, not logged at INFO. Reaching here means the planning step found
        # an entry and it has since vanished, or the key threading between the two
        # steps broke. Either way the operator was told a clear succeeded while
        # nothing was revoked — the defect class this spec exists to close.
        msg = (
            f'sovd_clear_dtcs: no faultState.ecus key matching ECU {ecu_key!r} for '
            f'{vehicle_id} at revocation time (keys present: {sorted(ecus)}). '
            f'Nothing was revoked; the fault will return on the next idle tick.'
        )
        logger.error(msg)
        _surface_clear_error(command_id, msg)
        return

    for target in target_keys:
        # A clear is ECU-SCOPED (DU-1, settled): UDS 0x14 wipes the addressed ECU's
        # entire DTC memory, so every code under every key denoting this ECU goes —
        # not just the codes the planning step happened to read.
        #
        # Review Cycle 6 caught the gap this closes: W1 was fixed for KEYS but not
        # CODES. The planning step reads one representative entry, so `codes_to_clear`
        # came from that entry alone. With two spellings carrying DIVERGENT dtcs
        # (`'2': ['P0420']`, `'ECU2': ['P0300']`) the second entry's codes survived a
        # clear that reported SUCCEEDED — the same live-fault-after-success shape as
        # W1 itself, one level down.
        #
        # `codes_to_clear` is retained in the signature and asserted against below,
        # because a target whose codes are entirely absent from it means the planning
        # step and the revocation step disagree about what is being cleared, and that
        # is worth surfacing rather than silently widening.
        entry_codes = list(ecus[target].get('dtcs') or [])
        unexpected = [c for c in entry_codes if c not in codes_to_clear]
        if unexpected:
            logger.info(
                'sovd_clear_dtcs: ECU key %s for %s also carries %s, not named by the '
                'plan. Revoking them too — a 0x14 clears the whole ECU (DU-1).',
                target, vehicle_id, unexpected,
            )
        del ecus[target]

    try:
        if not ecus:
            # Mirror simulation_lambda._set_faults: empty ecus map → REMOVE faultState.
            VEHICLES_TABLE.update_item(
                Key={'vehicleId': vehicle_id},
                UpdateExpression='REMOVE faultState',
            )
        else:
            updated_fault_state = dict(fault_state, ecus=ecus)
            VEHICLES_TABLE.update_item(
                Key={'vehicleId': vehicle_id},
                UpdateExpression='SET faultState = :fs',
                ExpressionAttributeValues={':fs': updated_fault_state},
            )
    except Exception as e:
        msg = (
            f'sovd_clear_dtcs: vehicles update_item failed for '
            f'{vehicle_id}/{ecu_key}: {e}'
        )
        logger.error(msg)
        _surface_clear_error(command_id, msg)


def _row_is_cleared(item: dict) -> bool:
    """True when a dtc-history row is cleared, by the readers' rule.

    Same rule as main_api `vehicle_health._row_is_cleared` (CMS vehicle health) and AVX's
    readers: a cleared status (CLEARED, CLEARED_REMOTE, RESOLVED) or a clear marker
    (clearedDate, resetAt, a whole positive epoch-ms clearedAt). DTC_CLEARED_INDICATOR_ACTIVE
    (OEM1: code cleared at the port, warning light still on) is active whatever markers it
    carries; MaintenanceProcessor writes it WITH a clearedDate, so without this a remote clear
    skipped the row and the fault stayed open in vehicle health (issue
    2026-12-16-remote-clear-skips-cleared-indicator-active-rows). Copied, not imported (a
    different Lambda package); tests/test_remote_clear_marks_every_active_row.py pins the
    two copies together.
    """
    status = str(item.get('status') or '').upper()
    if status == 'DTC_CLEARED_INDICATOR_ACTIVE':
        return False
    if status in ('CLEARED', 'CLEARED_REMOTE', 'RESOLVED'):
        return True
    if item.get('clearedDate') or item.get('resetAt'):
        return True
    cleared_at = item.get('clearedAt')
    if cleared_at is None or isinstance(cleared_at, bool):
        return False
    try:
        value = Decimal(str(cleared_at))
    except (InvalidOperation, ValueError):
        return False
    return value.is_finite() and value == value.to_integral_value() and value > 0


def _emit_alert_completion_failed(errors: int) -> None:
    """Print one EMF record for `errors` failed alert completions; never raises.

    Dimension Stage (the alarm filters on it); writer 'remote_clear' is a plain
    property. Same shape as main_api dtc_clear.emit_alert_completion_failed.
    """
    try:
        count = int(errors)
        if count <= 0:
            return
        record = {
            '_aws': {
                'Timestamp': int(time.time() * 1000),
                'CloudWatchMetrics': [{
                    'Namespace': ALERT_COMPLETION_METRIC_NAMESPACE,
                    'Dimensions': [['Stage']],
                    'Metrics': [{'Name': ALERT_COMPLETION_METRIC_NAME, 'Unit': 'Count'}],
                }],
            },
            'Stage': STAGE,
            'writer': 'remote_clear',
            ALERT_COMPLETION_METRIC_NAME: count,
        }
        print(json.dumps(record))
    except Exception:  # noqa: BLE001
        pass


def _complete_code_alerts(vehicle_id: str, code: str, until_ms: int) -> None:
    """Set the vehicle's OPEN/SCHEDULED/IN_PROGRESS alerts of `code` raised at or before
    `until_ms` (the clear's `clearedAt`) to COMPLETED.

    Same rule and write as main_api `dtc_clear.complete_code_alerts`, which mirrors
    PATCH /api/v1/maintenance-alerts/{alertId}: reads the vehicle's partition of
    ALERTS_INDEX, every page, bounded by the alert's `timestamp` so a recurrence raised
    after the clear stays OPEN; writes SET status COMPLETED + updatedAt conditioned on the
    status read, vehicleId and dtcCode. Never raises: a lost race
    (ConditionalCheckFailedException) is skipped, any other failure logs
    DTC_CLEAR_ALERT_COMPLETION_FAILED and leaves the clear as it is. Emits one EMF line
    via _emit_alert_completion_failed when any error occurred (read failure = 1,
    each failed write = 1, lost race = 0).
    """
    _errors = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    alerts = []
    try:
        kwargs: dict = {
            'IndexName': ALERTS_INDEX,
            'KeyConditionExpression': ALERTS_KEY_CONDITION,
            'ExpressionAttributeValues': {':v': vehicle_id, ':t': until_ms},
            'ProjectionExpression': '#s, alertId, vehicleId, dtcCode, #ts',
            'ExpressionAttributeNames': {'#s': 'status', '#ts': 'timestamp'},
        }
        while True:
            resp = MAINTENANCE_ALERTS_TABLE.query(**kwargs)
            for item in resp.get('Items', []):
                if (item.get('vehicleId') == vehicle_id
                        and item.get('dtcCode') == code
                        and item.get('status') in OPEN_ALERT_STATUSES):
                    alerts.append(item)
            lek = resp.get('LastEvaluatedKey')
            if not lek:
                break
            kwargs['ExclusiveStartKey'] = lek
    except Exception as exc:
        logger.error(
            'DTC_CLEAR_ALERT_COMPLETION_FAILED vehicle=%s code=%s exc=%s',
            vehicle_id, code, type(exc).__name__,
        )
        _errors += 1
        _emit_alert_completion_failed(_errors)
        return
    for alert in alerts:
        alert_id = alert.get('alertId')
        prev_status = alert.get('status')
        try:
            MAINTENANCE_ALERTS_TABLE.update_item(
                Key={'alertId': alert_id},
                UpdateExpression=ALERT_COMPLETE_UPDATE,
                ConditionExpression=ALERT_COMPLETE_CONDITION,
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues={
                    ':s': 'COMPLETED',
                    ':u': now_iso,
                    ':prev': prev_status,
                    ':v': vehicle_id,
                    ':c': code,
                },
            )
        except Exception as exc:
            if (getattr(exc, 'response', None) or {}).get('Error', {}).get('Code') == 'ConditionalCheckFailedException':
                continue
            logger.error(
                'DTC_CLEAR_ALERT_COMPLETION_FAILED vehicle=%s code=%s alertId=%s exc=%s',
                vehicle_id, code, alert_id, type(exc).__name__,
            )
            _errors += 1
    _emit_alert_completion_failed(_errors)


def _mark_dtc_history_cleared_remote(vehicle_id: str, code: str,
                                      cleared_by: str, attestation: dict,
                                      now_ms: int, command_id: str) -> bool:
    """Mark every active dtc-history row of the code CLEARED_REMOTE.

    Reads the vehicle's partition filtered on `code`, all pages
    (issues/2026-10-05-remote-clear-misses-legacy-active-rows). It used to find rows
    through the sparse active-code-index GSI only, so an ACTIVE row written before
    `activeCode` existed was never marked and kept the code active in every reader.
    "Active" is the readers' rule (`_row_is_cleared`, negated); rows already cleared keep
    their record. For each row, UpdateItem conditioned on its status being unchanged:
      SET status='CLEARED_REMOTE', clearedAt, clearedBy, clearedAttestation
      REMOVE activeCode  — drops the row from the sparse GSI
    A lost race (the row changed since the read) is skipped.

    On DDB failure, surfaces the error onto the command row rather than
    swallowing with print + return.

    Returns True when the code has no active row left from this clear's point of view:
    every row was written or lost its race, or none was active. Returns False after any
    error surfaced onto the command row; `_apply_revocations` then leaves the code's
    alerts alone (spec 2026-11-12-dtc-clear-completes-alert), so a code still active in
    CMS is never hidden from DMS.

    Args:
        vehicle_id:   VIN / vehicleId.
        code:         DTC code, e.g. 'P0420'.
        cleared_by:   From the commands row's issuedBy field — NOT the vehicle
                      echo (which is not an authoritative audit source for this field).
        attestation:  Operator attestation dict from the commands row.
        now_ms:       Epoch milliseconds for clearedAt.
        command_id:   Used to surface failures onto the command row.
    """
    # Step 1: every row of the code on this vehicle (the table's key is
    # (vehicleId, timestamp); `code` is a filter).
    rows = []
    try:
        query = {
            'KeyConditionExpression': 'vehicleId = :v',
            'FilterExpression': '#c = :c',
            'ExpressionAttributeNames': {'#c': 'code'},
            'ExpressionAttributeValues': {':v': vehicle_id, ':c': code},
            'ConsistentRead': True,
        }
        while True:
            resp = DTC_HISTORY_TABLE.query(**query)
            rows.extend(resp.get('Items', []))
            lek = resp.get('LastEvaluatedKey')
            if not lek:
                break
            query['ExclusiveStartKey'] = lek
    except Exception as e:
        msg = (
            f'sovd_clear_dtcs: dtc-history query failed for '
            f'{vehicle_id}/{code}: {e}'
        )
        logger.error(msg)
        _surface_clear_error(command_id, msg)
        return False

    targets = [r for r in rows if not _row_is_cleared(r)]
    if not targets:
        logger.info(
            'sovd_clear_dtcs: no active dtc-history row found for %s/%s — '
            'nothing to mark CLEARED_REMOTE',
            vehicle_id, code,
        )
        return True

    # Step 2: update each active row (one normally; legacy duplicates too).
    has_error = False
    for existing in targets:
        existing_ts = existing.get('timestamp')
        if existing_ts is None:
            logger.warning(
                'sovd_clear_dtcs: dtc-history row for %s/%s has no timestamp — skipped',
                vehicle_id, code,
            )
            continue
        values = {
            ':s': 'CLEARED_REMOTE',
            ':ca': now_ms,
            ':cb': cleared_by,
            ':cat': attestation,
        }
        if 'status' in existing:
            condition = '#s = :prev'
            values[':prev'] = existing['status']
        else:
            condition = 'attribute_not_exists(#s)'
        try:
            DTC_HISTORY_TABLE.update_item(
                Key={'vehicleId': vehicle_id, 'timestamp': existing_ts},
                UpdateExpression=(
                    'SET #s = :s, clearedAt = :ca, clearedBy = :cb, '
                    'clearedAttestation = :cat REMOVE activeCode'
                ),
                ConditionExpression=condition,
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues=values,
            )
            logger.info(
                'sovd_clear_dtcs: marked %s/%s (ts=%s) CLEARED_REMOTE',
                vehicle_id, code, existing_ts,
            )
        except Exception as e:
            if (getattr(e, 'response', None) or {}).get('Error', {}).get('Code') == 'ConditionalCheckFailedException':
                logger.info(
                    'sovd_clear_dtcs: %s/%s (ts=%s) changed since it was read — left as is',
                    vehicle_id, code, existing_ts,
                )
                continue
            msg = (
                f'sovd_clear_dtcs: dtc-history update_item failed for '
                f'{vehicle_id}/{code}/ts={existing_ts}: {e}'
            )
            logger.error(msg)
            _surface_clear_error(command_id, msg)
            has_error = True
    return not has_error


def _normalise_fault_state_ecu_key(key: str) -> str:
    """Reduce a `faultState.ecus` key to its bare ECU number.

    `'2'` → `'2'`, `'ECU2'` → `'2'`, `'ecu2'` → `'2'`. Anything else is returned
    unchanged so an unrecognised key simply fails to match rather than matching
    the wrong entry.
    """
    k = key.strip()
    if k[:3].upper() == 'ECU' and k[3:].isdigit():
        return k[3:]
    return k


def _find_fault_state_entry(ecus: dict, ecu_name: str, ecu_num_str: str):
    """Locate the `faultState.ecus` entry for an ECU, tolerant of key spelling.

    Returns `(key, entry)`, or `(None, None)` when no entry matches.

    WHY THIS IS NOT A PLAIN `ecus.get(ecu_num_str)`
    -----------------------------------------------
    Found by inspecting LIVE staging data 2026-09-29, after four review cycles
    and eleven mutation batteries had passed. Two key spellings exist in the
    wild for the same thing:

      * `simulation_lambda._set_faults` (the `/faults` API) writes
        `ecus[str(ecu_num)]` → `'2'`  (simulation_lambda.py:3209)
      * `MRDN0000000000014`, the only vehicle in staging actually holding a fault,
        carries `ecus['ECU2']` — the label shape used throughout
        `services/simulation/uds_dtc_responder.py` (see its `_parse_map`
        docstring, ~line 182).

    Crucially, **the key is a label, not an identifier.** `_parse_map` derives the
    ECU's real identity from the explicit `req`/`resp` CAN addresses in long form,
    or from the entry's POSITION in short form — it never interprets the key. So
    both spellings are equally valid to the vehicle, a third could appear, and a
    resolver that matches the key literally will silently revoke nothing.

    A silent miss here is the precise failure this spec exists to close: the
    clear reports success, `faultState` survives, and `PresenceLoop` re-asserts
    the fault on the next idle tick. It would have hit the one vehicle holding a
    real fault, which is to say: every clear anyone actually tried.

    Normalising is preferred over adding a name→CAN-address map to `_shared`,
    which would be a third copy of the ECU vocabulary needing its own drift
    guard — see `_shared/ecu_by_number.py`'s header on that hazard.
    """
    if not isinstance(ecus, dict):
        return None, None
    # Exact hit first — today's writer, and the cheapest path.
    entry = ecus.get(ecu_num_str)
    if entry:
        return ecu_num_str, entry
    # Then any key that normalises to the same ECU number ('ECU2' → '2').
    # Only the first is returned here because this is the PLANNING step, which needs
    # one representative entry to read codes from; the revocation step re-matches via
    # _matching_fault_state_keys and removes EVERY key denoting this ECU. Review
    # Cycle 5 flagged first-match-only as a Warning precisely because two spellings
    # can coexist — that is handled at revocation, not here.
    for key, candidate in ecus.items():
        if _normalise_fault_state_ecu_key(str(key)) == ecu_num_str:
            return str(key), candidate
    return None, None


def _compute_clear_plan(
    vehicle_id: str,
    command_id: str,
    components: dict,
    now_ms: int,
) -> tuple:
    """Compute the command-row outputs for a sovd_clear_dtcs response.  Read-only.

    No DDB writes are performed here.  The caller folds the results into the single
    terminal update_item so that clearError, revokedEcus, response, and status are
    all committed atomically inside the idempotency guard (FG5.1).

    revokedEcus is returned as a plain Python list (DynamoDB L) — never a Python
    set (DynamoDB SS) — so every reader path including commands_lambda._resp can
    serialise it without error (FG5.1 Critical 1).

    Returns:
        (clear_error, new_revoked_ecus, pending_revocations, already_revoked)
        clear_error:         str or None.
        new_revoked_ecus:    list[str]  — ECU names newly revoked this delivery
                             (not in already_revoked; FG6.3 dedup guard).
        pending_revocations: list[dict] — deferred side-effect info for
                             _apply_revocations.  Each entry:
                             {ecu_name, ecu_num_str, dtcs, cleared_by, attestation}.
        already_revoked:     set[str]   — ECU names already in revokedEcus from a
                             prior delivery.  Returned so the caller can build a
                             full SET expression instead of list_append (FG6.2).
    """
    clear_error = None
    new_revoked_ecus: list = []
    pending_revocations: list = []

    # Read clearedBy, attestation, already_revoked from the commands table row.
    # issuedBy is written by commands_lambda.py:972; requestedBy is not written by
    # any production component.
    try:
        cmd_item = COMMANDS_TABLE.get_item(Key={'commandId': command_id}).get('Item') or {}
    except Exception as e:
        return f'sovd_clear_dtcs: failed to read commands row {command_id}: {e}', [], [], set()

    cleared_by = cmd_item.get('issuedBy', '')
    attestation = cmd_item.get('attestation') or {}
    # revokedEcus may be a DynamoDB List (new writes) or StringSet (legacy rows);
    # set() handles both since boto3 returns a Python set for DynamoDB StringSet.
    already_revoked: set = set(cmd_item.get('revokedEcus') or [])

    # Read faultState from the vehicles table.
    try:
        veh_resp = VEHICLES_TABLE.get_item(Key={'vehicleId': vehicle_id})
    except Exception as e:
        return f'sovd_clear_dtcs: vehicles get_item failed for {vehicle_id}: {e}', [], [], set()

    veh_item = veh_resp.get('Item')
    if not veh_item:
        logger.warning(
            'sovd_clear_dtcs: vehicle %s not found in vehicles table — nothing to revoke',
            vehicle_id,
        )
        return None, [], [], set()

    fault_state = veh_item.get('faultState')
    if not fault_state:
        logger.info(
            'sovd_clear_dtcs: vehicle %s has no faultState — nothing to revoke',
            vehicle_id,
        )
        return None, [], [], set()

    ecus_snapshot = fault_state.get('ecus') or {}

    for ecu_name, component in components.items():
        component_status = component.get('status', '')
        if component_status != 'CLEARED':
            # CLEAR_FAILED (or unknown): per D4, revoke nothing for this ECU.
            logger.info(
                'sovd_clear_dtcs: ECU %s for %s reports %s — skipping revocation',
                ecu_name, vehicle_id, component_status,
            )
            continue

        # Resolve ECU name → the faultState.ecus key holding that ECU's entry.
        ecu_num_str = _ECU_NAME_TO_NUM_STR.get(ecu_name)
        if not ecu_num_str:
            clear_error = (
                f'sovd_clear_dtcs: unknown ECU name {ecu_name!r} in response — '
                f'cannot resolve to faultState key; revocation skipped for this ECU. '
                f'Update _shared/ecu_by_number.py if a new ECU was added to '
                f'simulation_lambda._ECU_BY_NUMBER.'
            )
            logger.error(clear_error)
            continue

        ecu_key, ecu_entry = _find_fault_state_entry(
            ecus_snapshot, ecu_name, ecu_num_str,
        )
        # Keep the plan/log field name stable for downstream code and messages.
        ecu_num_str = ecu_key or ecu_num_str
        if not ecu_entry:
            if ecu_name in already_revoked:
                logger.info(
                    'sovd_clear_dtcs: ECU %s (key %s) for %s was already revoked '
                    'by a prior delivery of command %s — skipping quietly.',
                    ecu_name, ecu_num_str, vehicle_id, command_id,
                )
                continue
            clear_error = (
                f'sovd_clear_dtcs: vehicle reports {ecu_name!r} (key {ecu_num_str!r}) '
                f'CLEARED but that ECU is absent from faultState for {vehicle_id}. '
                f'Possible cause: ECU prefix→number table mismatch (FG3.2). '
                f'Surfacing as clearError rather than silently no-opping.'
            )
            logger.error(clear_error)
            continue

        dtcs = list(ecu_entry.get('dtcs') or [])
        if not dtcs:
            logger.info(
                'sovd_clear_dtcs: ECU %s (key %s) for %s has no dtcs in faultState',
                ecu_name, ecu_num_str, vehicle_id,
            )
            continue

        # This ECU will be revoked.  Collect for the atomic write and defer the
        # faultState + dtc-history side effects to _apply_revocations.
        # Dedup guard (FG6.3): skip if already recorded by a prior delivery.
        # The guard in the `not ecu_entry` branch above handles the idempotent
        # re-delivery case; this guard handles re-deliveries that arrive *after*
        # an apply-time faultState failure — where revokedEcus was written but
        # the faultState entry was not removed, so ecu_entry is still present.
        if ecu_name in already_revoked:
            logger.info(
                'sovd_clear_dtcs: ECU %s for %s already in revokedEcus '
                'from a prior delivery of command %s — skipping duplicate append.',
                ecu_name, vehicle_id, command_id,
            )
            continue
        new_revoked_ecus.append(ecu_name)
        pending_revocations.append({
            'ecu_name': ecu_name,
            'ecu_num_str': ecu_num_str,
            'dtcs': dtcs,
            'cleared_by': cleared_by,
            'attestation': attestation,
        })

    return clear_error, new_revoked_ecus, pending_revocations, already_revoked


def _apply_revocations(
    vehicle_id: str,
    command_id: str,
    pending: list,
    now_ms: int,
) -> None:
    """Apply deferred faultState removal and dtc-history writes for a clear_dtcs.

    Called AFTER the terminal status update_item so these side effects only run
    when the idempotency guard passes (FG5.1, Critical 2).  A guard-rejected
    message produces no faultState change and no dtc-history write.
    """
    for rev in pending:
        _remove_fault_state_for_ecu(vehicle_id, rev['ecu_num_str'], rev['dtcs'], command_id)
        for code in rev['dtcs']:
            ok = _mark_dtc_history_cleared_remote(
                vehicle_id=vehicle_id,
                code=code,
                cleared_by=rev['cleared_by'],
                attestation=rev['attestation'],
                now_ms=now_ms,
                command_id=command_id,
            )
            if ok:
                _complete_code_alerts(vehicle_id=vehicle_id, code=code, until_ms=now_ms)

    # FG6.4: all revocations applied — clear the outstanding flag that was set in the
    # same update_item as the terminal status.  The modal treats SUCCEEDED+clearPending
    # as "not yet final"; removing it tells the modal the row is settled.
    # On the error path, _surface_clear_error already REMOVE's clearPending and writes
    # clearError instead, so the modal sees the failure rather than false success.
    try:
        COMMANDS_TABLE.update_item(
            Key={'commandId': command_id},
            UpdateExpression='REMOVE clearPending',
        )
    except Exception as _cp_err:
        logger.warning(
            'sovd_clear_dtcs: failed to clear clearPending flag for %s: %s',
            command_id, _cp_err,
        )


# ---------------------------------------------------------------------------
# SF2 (security-review-g2-c1 W2): project maker-row response payloads
# ---------------------------------------------------------------------------
# Regexes used only by project_maker_answer — defined module-level for clarity.
_PMR_STATUS_RE = re.compile(r'^[A-Z_]{1,32}$')
_PMR_COMPONENT_KEY_RE = re.compile(r'^[A-Za-z0-9_]{1,32}$')
_PMR_DTC_CODE_RE = re.compile(r'^[A-Z0-9_]{1,16}$')
_PMR_DTC_STATUS_RE = re.compile(r'^[A-Za-z_]{1,32}$')
_PMR_UNIT_RE = re.compile(r'^[A-Za-z0-9 %/._-]{0,16}$')
# ISO-8601 timestamp — mirrors maker._ISO_TS_RE (same pattern, local copy to
# avoid importing across service boundaries).
_PMR_ISO_TS_RE = re.compile(
    r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?')
# Allowlisted freeze-frame signal names (pins to uds_freeze_frame_fixtures._ALL_SIGNALS).
_PMR_FREEZE_FRAME_ALLOWLIST = frozenset({
    # chassis / wheel-speed (all powertrains)
    'vehicleSpeed', 'wheelSpeedFrontLeft', 'wheelSpeedFrontRight',
    'wheelSpeedRearLeft', 'wheelSpeedRearRight', 'brakePressure',
    # combustion / hybrid powertrain
    'engineRpm', 'coolantTemp', 'engineLoad', 'throttlePosition', 'fuelTrim',
    # EV powertrain
    'motorSpeed', 'hvBatteryVoltage', 'stateOfCharge', 'lvBatteryVoltage',
})


def _pmr_freeze_frame(ff: object) -> dict:
    """Project a freeze_frame dict for a maker answer (SF2).

    Keeps only the allowlisted signal names (the simulator's vocabulary,
    uds_freeze_frame_fixtures._ALL_SIGNALS); each signal keeps only
    value (int/float, not bool), unit (regex or None), timestamp (number or
    ISO-8601 fullmatch or None).  At most 20 signals.
    """
    if not isinstance(ff, dict):
        return {}
    out: dict = {}
    for name, sig in ff.items():
        if len(out) >= 20:
            break
        if name not in _PMR_FREEZE_FRAME_ALLOWLIST:
            continue
        if not isinstance(sig, dict):
            continue
        # value: int/float only, never bool
        raw_val = sig.get('value')
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            continue
        value = raw_val
        # unit: string matching regex, else None
        raw_unit = sig.get('unit')
        unit = raw_unit if isinstance(raw_unit, str) and _PMR_UNIT_RE.fullmatch(raw_unit) else None
        # timestamp: number (not bool) or ISO-8601 fullmatch, else None
        raw_ts = sig.get('timestamp')
        if isinstance(raw_ts, bool):
            ts = None
        elif isinstance(raw_ts, (int, float)):
            ts = raw_ts
        elif isinstance(raw_ts, str) and _PMR_ISO_TS_RE.fullmatch(raw_ts):
            ts = raw_ts
        else:
            ts = None
        out[name] = {'value': value, 'unit': unit, 'timestamp': ts}
    return out


def _pmr_version_obj(v: object) -> dict | None:
    """Project actual/expected: keep only sw_version and hw_version (strings ≤64)."""
    if not isinstance(v, dict):
        return None
    out: dict = {}
    for field in ('sw_version', 'hw_version'):
        raw = v.get(field)
        if raw is None:
            out[field] = None
        elif isinstance(raw, str) and len(raw) <= 64:
            out[field] = raw
        else:
            out[field] = None
    return out


def _pmr_dtc(d: object) -> dict | None:
    """Project a single DTC entry.  Returns None when code fails the regex (drop the item)."""
    if not isinstance(d, dict):
        return None
    code = d.get('code')
    if not isinstance(code, str) or not _PMR_DTC_CODE_RE.fullmatch(code):
        return None
    out: dict = {'code': code}
    status = d.get('status')
    if isinstance(status, str) and _PMR_DTC_STATUS_RE.fullmatch(status):
        out['status'] = status
    ff = d.get('freeze_frame')
    out['freeze_frame'] = _pmr_freeze_frame(ff) if isinstance(ff, dict) else {}
    return out


def project_maker_answer(payload: object) -> dict:
    """Allowlisted projection of a sidecar SOVD response for quality_investigation rows (SF2).

    Keeps only: status (^[A-Z_]{1,32}$), retry_after_ms (int not bool),
    components (at most 16 entries, each with only dtcs/actual/expected).
    Everything else is dropped.  Purpose is intentionally NOT read from payload —
    it must come from the commands row (cmd_item) to prevent device forgery.
    """
    if not isinstance(payload, dict):
        return {}
    out: dict = {}
    # status
    raw_status = payload.get('status')
    if isinstance(raw_status, str) and _PMR_STATUS_RE.fullmatch(raw_status):
        out['status'] = raw_status
    # retry_after_ms: int only, never bool
    raw_retry = payload.get('retry_after_ms')
    if not isinstance(raw_retry, bool) and isinstance(raw_retry, int):
        out['retry_after_ms'] = raw_retry
    # components
    raw_comps = payload.get('components')
    if isinstance(raw_comps, dict):
        comps_out: dict = {}
        for key, comp in raw_comps.items():
            if len(comps_out) >= 16:
                break
            if not isinstance(key, str) or not _PMR_COMPONENT_KEY_RE.fullmatch(key):
                continue
            if not isinstance(comp, dict):
                continue
            comp_out: dict = {}
            # dtcs
            raw_dtcs = comp.get('dtcs')
            if isinstance(raw_dtcs, list):
                dtcs_out = []
                for d in raw_dtcs:
                    if len(dtcs_out) >= 50:
                        break
                    projected = _pmr_dtc(d)
                    if projected is not None:
                        dtcs_out.append(projected)
                comp_out['dtcs'] = dtcs_out
            # actual / expected
            for field in ('actual', 'expected'):
                raw = comp.get(field)
                projected_v = _pmr_version_obj(raw)
                if projected_v is not None:
                    comp_out[field] = projected_v
            comps_out[key] = comp_out
        out['components'] = comps_out
    return out


def _handle_sovd_response(event: dict, payload: dict, now: datetime) -> None:
    """Process an SOVD JSON response from the sidecar.

    Called when the IoT rule routes a message from
    'cms/commands/things/+/executions/+/sovd/response' to this Lambda.

    Handles two command types:
      - sovd_read_dtcs: writes DTC rows to dtc-history with source='sovd'.
      - sovd_clear_dtcs: marks matching dtc-history rows CLEARED_REMOTE.

    Also stores the S3 object KEY (not the pre-signed URL) on the commands row
    when storage_uri is present in the payload.  Per R2 in spec, pre-signed URL
    generation is deferred to the history GET route runtime.

    Args:
        event:   The raw IoT rule event dict.
        payload: The parsed JSON payload from the MQTT message.
        now:     Current datetime (UTC) for timestamping.
    """
    now_ms = int(now.timestamp() * 1000)

    # ── Field-provenance: every field read from the IoT event or SOVD payload ─────────
    #
    # For each field, the production component that writes it and the approximate
    # source line are named here.  A field absent from both the event and the
    # payload is a silent '' which may silently corrupt downstream writes.
    # This comment is the generalisation of review Cycle 1 Critical 1 (2026-09-29):
    # `vehicleId` was read here but is absent from both sources in production.
    #
    # Field              Source component                               Approx. line
    # ─────────────────  ──────────────────────────────────────────────  ──────────
    # commandId/         realtime_telemetry_simulator.py                 ~1979 (terminal)
    #   correlation_id   (published as `correlation_id` in the payload)  ~949  (PROGRESS)
    # correlationId      realtime_telemetry_simulator.py                 ~1979 (terminal)
    #                    (same message; field alias for the same value)   ~949  (PROGRESS)
    # vehicle_id         NOT in event or payload — set from the commands  see latency
    #                    row below.  IoT rule at commands_stack.py:389    block below
    #                    projects only `topic()`, not vehicleId. Compare
    #                    the FWE rule at :327 which does project
    #                    `topic(4) AS vehicleId`. The SOVD sidecar
    #                    response payloads carry {correlation_id, status,
    #                    components, latency_ms, storage_uri} only —
    #                    never vehicleId/vehicle_id (verified at
    #                    realtime_telemetry_simulator.py:~1131, ~1163,
    #                    ~1499, ~1642, ~1880, ~1931, ~1979 (terminal),
    #                    ~2017 (summary)).
    # commandType/       realtime_telemetry_simulator.py                 ~1981 (terminal)
    #   command_type     (published as `command_type` in terminal payload) ~2019 (summary)
    #                    PROGRESS messages carry NO command_type — their keys are
    #                    {correlation_id, status, progress, components}.
    # components         realtime_telemetry_simulator.py                 ~1982 (terminal)
    #                                                                     ~960  (PROGRESS)
    # status             realtime_telemetry_simulator.py                 ~1980 (terminal)
    #                                                                     ~954  (PROGRESS)
    # storageUri/        realtime_telemetry_simulator.py                 ~1984 (terminal,
    #   storage_uri      Present as None in ALL seven SOVD response           always None)
    #                    payloads (~1136, ~1163, ~1499, ~1642, ~1880,   ~2020 (summary,
    #                    ~1931, ~1984).  Only a non-None value is              real S3 key)
    #                    conditional (~2005, ~2020).
    # ────────────────────────────────────────────────────────────────────────────────
    #
    # ── Commands-row fields (read via COMMANDS_TABLE.get_item at ~814 and in
    #    _compute_clear_plan) — written by commands_lambda.py at command-issue
    #    time.  Absent here means absent in production. ─────────────────────────────
    #
    # Field              Source / writer                                Approx. line
    # ─────────────────  ──────────────────────────────────────────────  ──────────
    # vehicleId          commands_lambda._handle_sovd_command            ~963
    #                    (set from the API request's vehicleId path seg)
    # issuedBy           commands_lambda._handle_sovd_command            ~972
    #                    (caller['user_email'] from the JWT claim)
    #                    read in _compute_clear_plan as cleared_by
    # attestation        commands_lambda._handle_sovd_command            ~975-978
    #                    (present only for clear_dtcs and run_routine)
    # timestamp          commands_lambda._handle_sovd_command            ~970
    #                    (epoch ms at command-issue time, used for latency)
    # revokedEcus        command_response_handler._compute_clear_plan    written here
    #                    DynamoDB List (L); folded into the terminal update_item (FG5.1)
    # ────────────────────────────────────────────────────────────────────────────────
    # D6: decode a gzip+base64 response into the same payload an inline one carries.
    # Undecodable → a terminal FAILED with reason RESPONSE_DECODE_FAILED and none of
    # the envelope's data (no components, no response map, no s3Key); never raised.
    decode_error = None
    was_encoded = 'encoding' in payload
    try:
        payload = _decode_sovd_payload(payload)
    except _SovdDecodeError as e:
        decode_error = str(e)
        payload = {k: v for k, v in payload.items() if k not in ('encoding', 'data')}
    command_id = payload.get('commandId') or payload.get('correlation_id', '')
    correlation_id = payload.get('correlationId') or payload.get('correlation_id', '')
    # vehicle_id is NOT in the SOVD event or payload — see provenance block above.
    # It is read from the commands row below (set by commands_lambda.py at issue time).
    vehicle_id = ''
    command_type = payload.get('commandType') or payload.get('command_type', '')
    components = payload.get('components') or {}
    status = payload.get('status', 'SUCCEEDED')
    storage_uri = payload.get('storageUri') or payload.get('storage_uri')
    if decode_error is not None:
        print(f"⚠️ Undecodable SOVD response for {command_id!r}: {decode_error} — stored FAILED")
        components = None
        status = 'FAILED'
        storage_uri = None

    if not command_id:
        print(f"⚠️ No commandId/correlation_id in SOVD response: {json.dumps(event)}")
        return

    # --- PROGRESS branch (F22) ---
    # PROGRESS messages carry per-ECU progress metadata that must be persisted onto
    # the command row so that the frontend poll path can expose it.  They must NOT
    # update the command's terminal status, respondedAt, or latencyMs — those
    # describe the terminal response, not an in-flight progress report.
    # PROGRESS must also never reach _write_dtc_history_rows; the guard is explicit
    # here (not relying on _publish_ecu_progress happening to omit command_type).
    if status == 'PROGRESS':
        progress = payload.get('progress') or {}
        if not progress:
            print(f"⚠️ PROGRESS message for {command_id} carries no progress object — ignored.")
            return

        # Latest-progress semantics: only advance if the incoming ecu_index is
        # greater than the one already stored.  This guards against out-of-order
        # delivery at QoS-1 while still persisting the first arriving ECU report.
        # The condition is: no progress stored yet  OR  new ecu_index > stored.
        progress_update_expr = 'SET #prog = :prog, updatedAt = :u'
        progress_expr_values = {
            ':prog': progress,
            ':u': now_ms,
            ':new_idx': int(progress.get('ecu_index', 0)),
        }
        progress_expr_names = {'#prog': 'progress'}
        progress_condition = (
            'attribute_not_exists(#prog) OR '
            'attribute_not_exists(#prog.ecu_index) OR '
            '#prog.ecu_index < :new_idx'
        )

        try:
            COMMANDS_TABLE.update_item(
                Key={'commandId': command_id},
                UpdateExpression=progress_update_expr,
                ExpressionAttributeNames=progress_expr_names,
                ExpressionAttributeValues=progress_expr_values,
                ConditionExpression=progress_condition,
            )
            ecu_name = progress.get('ecu_name', '?')
            ecu_index = progress.get('ecu_index', '?')
            ecu_total = progress.get('ecu_total', '?')
            print(f"📶 SOVD PROGRESS {command_id} — ECU {ecu_index}/{ecu_total}: {ecu_name}")
        except COMMANDS_TABLE.meta.client.exceptions.ConditionalCheckFailedException:
            # A later ecu_index is already stored — harmless, discard this one.
            print(f"↩️  Ignored out-of-order PROGRESS for {command_id} "
                  f"(ecu_index={progress.get('ecu_index')} already superseded).")
        except Exception as e:
            print(f"⚠️ Failed to persist PROGRESS for {command_id}: {e}")
        return

    # --- Update commands DDB row (terminal and non-PROGRESS statuses) ---
    update_expr = 'SET #s = :s, respondedAt = :r, updatedAt = :u'
    expr_values: dict = {
        ':s': status,
        ':r': now.isoformat(),
        ':u': now_ms,
    }
    expr_names: dict = {'#s': 'status'}
    if decode_error is not None:
        update_expr += ', reason = :reason'
        expr_values[':reason'] = _SOVD_DECODE_FAILED_REASON

    # R2: store the S3 object KEY, not the pre-signed URL.
    # Pre-signed URL generation happens on-demand at _get_history read time,
    # scoped to 15 minutes, using the caller's Cognito identity.
    # Storing a pre-signed URL would embed a bearer token with a fixed expiry.
    # FG2.2: _extract_s3_key_from_uri returns None for non-s3:// URIs — skip
    # s3Key update entirely when None is returned (no bearer token in DDB row).
    if storage_uri:
        s3_key = _extract_s3_key_from_uri(storage_uri)
        if s3_key is not None:
            update_expr += ', s3Key = :s3k'
            expr_values[':s3k'] = s3_key

    # Fetch the commands row for (a) latency and (b) vehicle_id.
    # vehicle_id is not in the SOVD event or payload — see field-provenance block above.
    # commands_lambda.py writes 'vehicleId': vehicle_id onto the row at command-issue time.
    # Do NOT substitute topic(4) for vehicle_id: that segment is the VIN, and
    # issues/2026-09-05-vehicleid-diverges-from-vin/ records 69 staging vehicles where
    # vehicleId != vin — projecting topic(4) would swap a silent no-op for a silent
    # wrong-partition write.
    try:
        cmd_item = COMMANDS_TABLE.get_item(Key={'commandId': command_id}).get('Item') or {}
        vehicle_id = cmd_item.get('vehicleId', '')
        if cmd_item.get('timestamp'):
            latency_ms = now_ms - int(cmd_item['timestamp'])
            update_expr += ', latencyMs = :lat'
            expr_values[':lat'] = latency_ms
    except Exception:
        pass

    # FG7.1 (security-review Cycle 1 Warning 1): cross-check the topic VIN against
    # the VIN persisted on the commands row at issue time.
    #
    # Attack: any device holding a valid cms-device-policy cert can publish a forged
    # SOVD response on another vehicle's topic carrying an outstanding commandId.
    # Without this check the handler would revoke faultState and stamp clearedBy on
    # the WRONG vehicle using the real operator's identity.
    #
    # Topic structure: cms/commands/things/{VIN}/executions/{id}/sovd/response
    # VIN is at segment index 3 (0-based split on '/').
    #
    # CROSS-CHECK ONLY — the topic VIN is NOT the authority for vehicle_id.
    # vehicle_id must still come from the commands row ('vehicleId') because
    # 69 staging vehicles have vehicleId != vin (issues/2026-09-05-vehicleid-
    # diverges-from-vin/): projecting topic segment 3 as vehicle_id would
    # cause a silent wrong-partition write on those vehicles.
    #
    # Fail closed on an unparseable or absent topic — a missing topic is not a pass.
    # Written below: commands_lambda.py writes 'vin': vin onto the row at issue time.
    #
    # Field provenance for the cross-check:
    #   topic_vin    — event['topic'], segment 3; IoT rule injects topic() per
    #                  commands_stack.py:389 (`SELECT *, topic() AS topic`)
    #   cmd_vin      — cmd_item['vin'], written by commands_lambda._send_sovd_command
    #                  alongside vehicleId at command-issue time.  Absent on
    #                  pre-FG7.1 rows (legacy rows carry no 'vin' attribute).
    _topic_str = event.get('topic', '')
    _topic_parts = _topic_str.split('/')
    _topic_vin = _topic_parts[3] if len(_topic_parts) > 3 else ''
    _cmd_vin = cmd_item.get('vin', '')
    if not _topic_vin or not _cmd_vin or _topic_vin != _cmd_vin:
        _vin_mismatch_msg = (
            f"Topic VIN {_topic_vin!r} does not match command row vin {_cmd_vin!r} "
            f"for command {command_id!r} — response rejected"
        )
        print(f"🚫 FG7.1 VIN cross-check failed: {_vin_mismatch_msg}")
        if command_type in ('sovd_clear_dtcs', 'clear_dtcs'):
            _surface_clear_error(command_id, _vin_mismatch_msg)
        return

    # --- Compute DTC outputs for the atomic terminal write (clear_dtcs path) ---
    # FG5.1: status, response, clearError, and revokedEcus are committed in ONE
    # update_item inside the idempotency guard below.  This closes Critical 2
    # (DTC side effects escaped the guard when the block ran before the guard),
    # Warning 1 (response written after status in a separate call), and Critical 1
    # (revokedEcus stored as a DynamoDB StringSet that commands_lambda._resp cannot
    # serialise -- every successful clear produced a permanent 500 on GET /api/commands).
    _pending_revocations: list = []
    if isinstance(components, dict) and command_type in ('sovd_clear_dtcs', 'clear_dtcs'):
        _clear_error, _new_revoked_ecus, _pending_revocations, _already_revoked = _compute_clear_plan(
            vehicle_id=vehicle_id,
            command_id=command_id,
            components=components,
            now_ms=now_ms,
        )
        if _clear_error:
            update_expr += ', clearError = :ce'
            expr_values[':ce'] = _clear_error
        if _new_revoked_ecus:
            # Build a full SET of all revokedEcus (existing + new, deduped by the
            # guard in _compute_clear_plan above).  Using SET revokedEcus = :full_revoked
            # instead of list_append survives a legacy StringSet attribute on the row:
            # list_append raises ValidationException on an SS type, which is uncaught
            # and costs the terminal status (FG6.2 Warning 3).  A direct SET replaces
            # the attribute in one expression regardless of the existing type.
            # sorted(_already_revoked) gives deterministic ordering from prior deliveries.
            _full_revoked = sorted(_already_revoked) + _new_revoked_ecus
            update_expr += ', revokedEcus = :full_revoked'
            expr_values[':full_revoked'] = _full_revoked
        if _pending_revocations:
            # FG6.4 (Warning 4): mark that apply-time revocations are still in flight.
            # _apply_revocations runs AFTER this update_item (to keep Critical 2 closed),
            # so a reader polling for status=SUCCEEDED must NOT call onSuccess() until
            # clearPending is absent — meaning revocations have either succeeded (the flag
            # is REMOVE'd by _apply_revocations) or failed (_surface_clear_error REMOVE's
            # it and sets clearError instead).  Do NOT re-order these writes.
            update_expr += ', clearPending = :clear_pending'
            expr_values[':clear_pending'] = True

    # --- Prepare response payload for the atomic terminal write (G2A T2A.1) ---
    # Inline size-guard + serialisation so that response is committed in the same
    # update_item as status, clearError, and revokedEcus.  Only written when there
    # is no sidecar-offloaded S3 key (unchanged contract from _persist_response_payload).
    # An oversized or non-serialisable payload is silently skipped; the terminal
    # status still commits.
    #
    # SF2 (security-review-g2-c1 W2): for quality_investigation rows the stored
    # response is the allowlisted projection, never the raw sidecar payload.
    # purpose is read from cmd_item (server-written at dispatch), never from payload.
    if not storage_uri and decode_error is None:
        _inline_payload = (
            project_maker_answer(payload)
            if cmd_item.get('purpose') == 'quality_investigation'
            else payload
        )
        try:
            _resp_serialized = json.dumps(_inline_payload, separators=(',', ':'), allow_nan=False)
            _resp_size = len(_resp_serialized.encode('utf-8'))
            _inline_limit = (
                _DECODED_RESPONSE_INLINE_MAX_BYTES if was_encoded else _RESPONSE_SIZE_THRESHOLD_BYTES
            )
            if _resp_size <= _inline_limit:
                _resp_ddb = json.loads(_resp_serialized, parse_float=Decimal)
                update_expr += ', #resp = :resp_map'
                expr_names['#resp'] = 'response'
                expr_values[':resp_map'] = _resp_ddb
                logger.debug('response payload for %s (%d bytes) — inlined', command_id, _resp_size)
            else:
                _digest = hashlib.sha256(_resp_serialized.encode('utf-8')).hexdigest()[:16]
                logger.info(
                    'response payload for %s too large to inline (%d bytes > %d, '
                    'sha256_prefix=%s) — response attr NOT written',
                    command_id, _resp_size, _inline_limit, _digest,
                )
        except (TypeError, ValueError) as _exc:
            logger.warning(
                'response payload for %s is not JSON-serializable (%s) — skipped',
                command_id, type(_exc).__name__,
            )

    # Two independent idempotency rules (F21 / F22 / F23):
    #
    # Rule 1 (F22, new): a non-terminal status must not overwrite a terminal one.
    #   A slow PROGRESS arriving after PARTIAL must not demote PARTIAL.
    #   Condition: attribute not yet set, OR current value is not in _TERMINAL_STATUSES.
    #
    # Rule 2 (F21, pre-existing): a non-SUCCEEDED terminal status must not overwrite
    #   SUCCEEDED.  "A slow FAILED cannot overwrite a SUCCEEDED. Two independent
    #   responders can answer the same command; SUCCEEDED must win."
    #   This comment, written three lines above the T7.0 code that destroyed it, is
    #   the invariant — the code must match it.
    #   Condition: attribute not yet set, OR current value is not SUCCEEDED.
    #
    # Rule 3: SUCCEEDED itself carries NO condition — it is always allowed to write.
    #   This preserves SUCCEEDED-vs-PARTIAL precedence: SUCCEEDED may still overwrite
    #   PARTIAL (T6.5 v1.1 question deferred; this guard does not touch it).
    #
    # F23 root cause: T7.0 collapsed these into one membership test
    #   (`if status not in _TERMINAL_STATUSES:`), which applied Rule 1 only.
    #   PARTIAL and FAILED are terminal, so they took condition=None and wrote
    #   unconditionally — clobbering SUCCEEDED.  The fix separates the two rules.
    #
    # The conditions are built dynamically from _TERMINAL_STATUSES so that a test
    # can perturb the set and prove the guard weakens accordingly (negative control).


    condition = None
    if status == 'SUCCEEDED':
        # Rule 3: SUCCEEDED always wins — no condition needed.
        pass
    elif status in _TERMINAL_STATUSES:
        # Rule 2: terminal-but-not-SUCCEEDED may not overwrite SUCCEEDED.
        condition = 'attribute_not_exists(#s) OR #s <> :succeeded'
        expr_values[':succeeded'] = 'SUCCEEDED'
    else:
        # Rule 1: non-terminal may not overwrite any terminal status.
        terminal_placeholders = {
            f':_t{i}': v
            for i, v in enumerate(sorted(_TERMINAL_STATUSES))
        }
        in_list = ', '.join(terminal_placeholders.keys())
        condition = f'attribute_not_exists(#s) OR NOT #s IN ({in_list})'
        expr_values.update(terminal_placeholders)

    try:
        kwargs = dict(
            Key={'commandId': command_id},
            UpdateExpression=update_expr,
            ExpressionAttributeNames=expr_names,
            ExpressionAttributeValues=expr_values,
        )
        if condition:
            kwargs['ConditionExpression'] = condition
        try:
            COMMANDS_TABLE.update_item(**kwargs)
        except COMMANDS_TABLE.meta.client.exceptions.ClientError as e:
            # A stored response map can cost more in DynamoDB than in compact JSON, so a body
            # under the inline limit can still push the item past 400 KB. Keep the terminal
            # status: retry once without the response map (security review Group 3).
            if (e.response.get('Error', {}).get('Code') != 'ValidationException'
                    or '#resp' not in expr_names):
                raise
            print(f"⚠ SOVD response map for {command_id} rejected by DynamoDB "
                  f"({e.response['Error'].get('Message', '')[:120]}); storing status without it")
            kwargs['UpdateExpression'] = kwargs['UpdateExpression'].replace(', #resp = :resp_map', '')
            kwargs['ExpressionAttributeNames'] = {k: v for k, v in expr_names.items() if k != '#resp'}
            kwargs['ExpressionAttributeValues'] = {k: v for k, v in expr_values.items() if k != ':resp_map'}
            COMMANDS_TABLE.update_item(**kwargs)
    except COMMANDS_TABLE.meta.client.exceptions.ConditionalCheckFailedException:
        print(f"↩️  Ignored {status} SOVD response for {command_id} — already in terminal state.")
        return

    # --- Apply deferred DTC side effects (AFTER the idempotency guard) ---
    # Side effects run only when the guard passes.  A guard-rejected message
    # produces no faultState change and no dtc-history write (FG5.1, Critical 2).
    if isinstance(components, dict):
        if command_type in ('sovd_read_dtcs', 'read_dtcs'):
            # D5 (spec 2026-11-10-quality-agent-sovd-reads): maker reads
            # (purpose == 'quality_investigation') skip dtc-history writes.
            # The row update above still runs; only the fleet history is skipped.
            # purpose is read from the commands row, never the payload.
            if cmd_item.get('purpose') != 'quality_investigation':
                _write_dtc_history_rows(
                    vehicle_id=vehicle_id,
                    command_id=command_id,
                    correlation_id=correlation_id,
                    components=components,
                    now_ms=now_ms,
                )
        elif command_type in ('sovd_clear_dtcs', 'clear_dtcs') and _pending_revocations:
            _apply_revocations(
                vehicle_id=vehicle_id,
                command_id=command_id,
                pending=_pending_revocations,
                now_ms=now_ms,
            )

    print(f"✅ SOVD command {command_id} → {status} for {vehicle_id} "
          f"(command_type: {command_type})")


#: Statuses an FWE actuator command settles in (FWE_STATUS_MAP's non-progress values). A progress report
#: (IN_PROGRESS) arriving after one of these is stale: IoT rule invocations of this Lambda can run out of order.
_FWE_FINAL_STATUSES = ('SUCCEEDED', 'FAILED', 'TIMEOUT')


def _record_in_progress(command_id: str, vehicle_id: str, reason: str, reason_code, now: datetime) -> None:
    """Record an IN_PROGRESS report on a command row without ever moving a settled command back.

    FWE sends IN_PROGRESS for long-running actuator commands before the final status (SOME/IP
    ``setInt32LongRunning``: "N percent" about every second, then SUCCEEDED; spec
    2026-12-02-fwe-edge-interfaces D10, decisions "Group 12 started"). The report writes the status,
    ``progressReason`` (FWE's reason description), ``progressAt`` and ``firstInProgressAt`` (first report
    only), and ``reasonCode`` when present. It doesn't write ``reason``: a final status with an empty reason
    would otherwise keep the last progress text. It is refused once the row is SUCCEEDED, FAILED or TIMEOUT;
    a final status still overwrites IN_PROGRESS (the handler's final path has no condition against it).
    """
    update_expr = ('SET #s = :s, respondedAt = :r, updatedAt = :u, progressAt = :r, '
                   'firstInProgressAt = if_not_exists(firstInProgressAt, :r)')
    expr_values = {
        ':s': 'IN_PROGRESS',
        ':r': now.isoformat(),
        ':u': int(now.timestamp() * 1000),
    }
    if reason:
        update_expr += ', progressReason = :pr'
        expr_values[':pr'] = reason
    if reason_code is not None:
        update_expr += ', reasonCode = :rc'
        expr_values[':rc'] = int(reason_code)
    final_placeholders = []
    for i, final in enumerate(_FWE_FINAL_STATUSES):
        expr_values[f':final{i}'] = final
        final_placeholders.append(f':final{i}')
    condition = f"attribute_not_exists(#s) OR NOT (#s IN ({', '.join(final_placeholders)}))"
    try:
        COMMANDS_TABLE.update_item(
            Key={'commandId': command_id},
            UpdateExpression=update_expr,
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues=expr_values,
            ConditionExpression=condition,
        )
    except COMMANDS_TABLE.meta.client.exceptions.ConditionalCheckFailedException:
        print(f"↩️  Ignored IN_PROGRESS for {command_id}: the command already settled "
              f"(progress: {reason!r}).")
        return
    print(f"⏳ Command {command_id} → IN_PROGRESS for {vehicle_id} (progress: {reason!r}, reasonCode: {reason_code})")


def handler(event, context):
    """Process command response from vehicle (protobuf, JSON, or SOVD JSON).

    IoT rules route messages here from three topic patterns:
      1. FWE protobuf:  'cms/commands/things/+/executions/+/response/protobuf'
      2. Legacy JSON:   'cms/commands/+/response'
      3. SOVD JSON:     'cms/commands/things/+/executions/+/sovd/response'

    SOVD routing is topic-based (event['topic'] suffix check).  The IoT rule SQL
    guarantees only SOVD messages arrive on the SOVD topic pattern, making topic
    routing more robust than payload-field inspection.
    """
    try:
        now = datetime.now(timezone.utc)

        # --- SOVD branch: detect by topic suffix ---
        topic = event.get('topic', '')
        if topic.endswith(_SOVD_TOPIC_SUFFIX):
            # SOVD JSON response path.
            # AWS IoT rule SQL 'SELECT * FROM ...' inlines all JSON payload fields
            # directly into the event dict (not nested under a 'payload' key).
            # The topic itself is injected as event['topic'] by the rule engine.
            # If a non-inline 'payload' or 'body' string is provided (e.g. in tests
            # that simulate an older rule format), parse it; otherwise use event as-is.
            raw = event.get('payload') or event.get('body')
            if raw and isinstance(raw, str) and raw.strip():
                payload = json.loads(raw)
            elif raw and isinstance(raw, dict):
                payload = raw
            else:
                # Standard IoT SELECT * path: all fields are already in event
                payload = event
            _handle_sovd_response(event, payload, now)
            return

        # Detect protobuf vs JSON payload
        # IoT rule with base64-encoded binary payload passes 'b64_payload'
        b64 = event.get('b64_payload')
        if b64:
            payload_bytes = base64.b64decode(b64)
            parsed = _parse_protobuf(payload_bytes)
            command_id = parsed['commandId']
            status = parsed['status']
            reason = parsed.get('reason', '')
            # FWE frequently rejects with a populated numeric reason_code and an
            # EMPTY reason_description — e.g. REASON_CODE_NO_DECODING_RULES_FOUND
            # is queued with "" as the description (ActuatorCommandManager.cpp:153).
            # Dropping the code left a bare FAILED with nothing to diagnose from.
            reason_code = parsed.get('reasonCode')
            vehicle_id = event.get('vehicleId', '')
        else:
            # Legacy JSON path
            command_id = event.get('commandId')
            status = event.get('status', 'UNKNOWN')
            vehicle_id = event.get('vehicleId', '')
            reason = event.get('reason', '')
            reason_code = None

        if not command_id:
            print(f"⚠️ No commandId in response: {json.dumps(event)}")
            return

        if status == 'IN_PROGRESS':
            _record_in_progress(command_id, vehicle_id, reason, reason_code, now)
            return

        update_expr = 'SET #s = :s, respondedAt = :r, updatedAt = :u'
        expr_values = {
            ':s': status,
            ':r': now.isoformat(),
            ':u': int(now.timestamp() * 1000),
        }
        expr_names = {'#s': 'status'}

        if reason:
            update_expr += ', reason = :reason'
            expr_values[':reason'] = reason

        if reason_code is not None:
            update_expr += ', reasonCode = :rc'
            expr_values[':rc'] = int(reason_code)

        # Calculate latency
        try:
            item = COMMANDS_TABLE.get_item(Key={'commandId': command_id}).get('Item')
            if item and item.get('timestamp'):
                latency_ms = int(now.timestamp() * 1000) - int(item['timestamp'])
                update_expr += ', latencyMs = :lat'
                expr_values[':lat'] = latency_ms
        except Exception:
            pass

        # Two independent responders can answer the same command on an FWE-path
        # vehicle, and they disagree:
        #   * the fwe-simulator answers JSON on cms/commands/<vehicleId>/response
        #     with SUCCEEDED — it is the component that actually actuates (it
        #     mutates VehicleState and writes the CAN frame the agent decodes);
        #   * the FWE agent answers protobuf on
        #     cms/commands/things/<VIN>/executions/<id>/response/protobuf with
        #     FAILED / reasonCode 3 (NO_DECODING_RULES_FOUND), because FWE-native
        #     actuation is not wired yet (see the issue's § D3).
        # The agent is typically slower, so last-write-wins would overwrite a
        # truthful SUCCEEDED with a spurious FAILED and the UI would report a
        # failure for a door that did lock. Before 2026-08-04 this could not
        # happen because the protobuf request was mis-addressed and no agent ever
        # replied (§ D1); fixing the address exposed the race.
        # Rule: a non-SUCCEEDED response may not move a command out of SUCCEEDED.
        condition = None
        if status != 'SUCCEEDED':
            condition = 'attribute_not_exists(#s) OR #s <> :succeeded'
            expr_values[':succeeded'] = 'SUCCEEDED'

        try:
            kwargs = dict(
                Key={'commandId': command_id},
                UpdateExpression=update_expr,
                ExpressionAttributeNames=expr_names,
                ExpressionAttributeValues=expr_values,
            )
            if condition:
                kwargs['ConditionExpression'] = condition
            COMMANDS_TABLE.update_item(**kwargs)
        except COMMANDS_TABLE.meta.client.exceptions.ConditionalCheckFailedException:
            print(f"↩️  Ignored {status} response for {command_id} — already SUCCEEDED "
                  f"(reasonCode: {reason_code}). A slower non-success responder must not "
                  f"overwrite a completed command.")
            return

        print(f"✅ Command {command_id} → {status} for {vehicle_id} "
              f"(reason: {reason!r}, reasonCode: {reason_code})")

    except Exception as e:
        print(f"❌ Error processing command response: {e}")
        raise
