"""One exit point for main_api's server errors.

Issue ``issues/2026-12-09-main-api-error-text-leak``. Before this module, 60 route
``except`` blocks in ``index.py`` returned ``{'error': str(e)}`` with status 500, and
the handler-wide ``except`` returned ``'Internal server error: ' + str(e)``. A boto3
``ClientError`` puts the account id, the role ARN and the table ARN in ``str(e)``, so
any signed-in caller could read them.

Rather than edit 60 call sites (and every future one), ``index.handler`` is wrapped by
``exit_point``. Every response the Lambda returns passes through ``finalize``:

* A response with status 500 is rebuilt as ``{'error': <message>,
  'correlationId': <Lambda request id>}``. ``<message>`` is the route's own ``error``
  only when it is one of ``CALLER_MESSAGES`` (static copy written for the caller),
  otherwise ``GENERIC_MESSAGE``. Nothing else from the route's body survives, so
  exception text cannot reach the caller whatever the route put in it. The route's
  original body is printed to CloudWatch with the correlation id, which is where the
  detail belongs.
* An exception escaping the route is printed with its traceback and the
  correlation id, and answered with the generic 500.
* Every 500 carries ``ProxyResult.SECURITY_HEADERS`` (``Cache-Control: no-store``,
  ``X-Content-Type-Options: nosniff``, ``Content-Type: application/json``), the same
  builder the Connected Services routes use, on top of the response's CORS headers.
* Every other status is returned unchanged. 4xx bodies carry main_api's own
  validation messages, meant for the caller; 502/503/504 bodies are static or built
  from main_api's own fields (checked 2026-12-09, see the issue's report.md).

The correlation id is the Lambda request id, the convention F7.2 (POST
service-history) and DMS ``auth.py::server_error_response`` already use.
"""

from __future__ import annotations

import functools
import json
import re
import traceback
from typing import Any, Callable, Dict, Mapping, Optional

from connected_services_proxy import ProxyResult

GENERIC_MESSAGE = 'Internal server error'

#: Static 500 messages written for the caller, kept verbatim. Each one must occur as
#: a string literal in index.py (``test_server_errors.py`` checks), so a copy edit at
#: the route that forgets this set fails a test instead of silently going generic.
CALLER_MESSAGES = frozenset({
    # POST /api/v1/vehicles: the vehicle and certificate exist, the campaign does not.
    "The vehicle and its certificate were created, but "
    "attaching the data collection campaign failed. "
    "Attach one from the vehicle's Campaigns tab.",
    # POST /api/v1/service-history (F7.2), already carried a correlation id.
    'Failed to create service record',
    # GET /api/v1/safety-events: a scoped read whose scope could not be applied.
    'Failed to fetch safety events: scope not applied',
})

NO_REQUEST_ID = 'no-request-id'

#: Longest slice of a route's original 500 body printed to CloudWatch.
LOG_BODY_LIMIT = 4000


def correlation_id(context: Any) -> str:
    """The Lambda request id, or ``NO_REQUEST_ID`` when the context has none.

    Tests pass ``None``, ``{}`` or a bare ``MagicMock`` as the context; only a
    non-empty string counts, so the id is always JSON-serialisable.
    """
    rid = getattr(context, 'aws_request_id', None)
    return rid if isinstance(rid, str) and rid else NO_REQUEST_ID


#: A VIN-shaped path segment (17 characters, no I/O/Q), masked in log lines.
_VIN_SEGMENT = re.compile(r'(?<=/)[A-HJ-NPR-Z0-9]{17}(?=/|$)')


def _where(event: Any) -> str:
    """``METHOD path`` for the log line, with VIN-shaped segments masked. The path
    rather than the resource template: most routes arrive through the
    ``/api/v1/{proxy+}`` resource, and direct invokes carry no resource."""
    if not isinstance(event, Mapping):
        return '-'
    method = event.get('httpMethod') or '-'
    path = event.get('path')
    path = _VIN_SEGMENT.sub('<vin>', path) if isinstance(path, str) and path else '-'
    # CR/LF escaped so a caller-supplied path cannot forge a second log line.
    path = path.replace('\r', '\\r').replace('\n', '\\n')
    return f'{method} {path[:200]}'


def internal_error(cors_headers: Optional[Mapping[str, str]], cid: str,
                   message: str = GENERIC_MESSAGE) -> Dict[str, Any]:
    """The 500 response: static message, correlation id, CORS + security headers."""
    headers = {str(k): str(v) for k, v in (cors_headers or {}).items()}
    return ProxyResult(
        status_code=500,
        body={'error': message, 'correlationId': cid},
    ).to_lambda_response(headers)


def _caller_message(raw_body: Any) -> str:
    """The route's ``error`` if it is a known caller message, else the generic one."""
    if not isinstance(raw_body, str):
        return GENERIC_MESSAGE
    try:
        body = json.loads(raw_body)
    except ValueError:
        return GENERIC_MESSAGE
    if isinstance(body, dict):
        message = body.get('error')
        if isinstance(message, str) and message in CALLER_MESSAGES:
            return message
    return GENERIC_MESSAGE


def _is_500(status: Any) -> bool:
    if isinstance(status, bool):
        return False
    if isinstance(status, (int, float)):
        return status == 500
    if isinstance(status, str):
        return status.strip() == '500'
    return False


def finalize(response: Any, event: Any, cid: str) -> Any:
    """Return ``response`` unchanged unless it is a 500; rebuild a 500 (see module doc)."""
    if not isinstance(response, dict) or not _is_500(response.get('statusCode')):
        return response
    raw_body = response.get('body')
    headers = response.get('headers')
    print(
        f'main_api: 500 [correlationId={cid}] {_where(event)}: '
        f'route body: {str(raw_body)[:LOG_BODY_LIMIT]}'
    )
    return internal_error(headers if isinstance(headers, Mapping) else None,
                          cid, _caller_message(raw_body))


def run(route: Callable[[Any, Any], Any], event: Any, context: Any,
        cors_headers: Mapping[str, str]) -> Any:
    """Call ``route``; answer an escaping exception or a 500 per the module doc."""
    cid = correlation_id(context)
    try:
        response = route(event, context)
    except Exception as e:  # noqa: BLE001 - the Lambda's last line of defence
        print(
            f'main_api: unhandled {type(e).__name__} [correlationId={cid}] '
            f'{_where(event)}: {e}\n{traceback.format_exc()}'
        )
        return internal_error(cors_headers, cid)
    return finalize(response, event, cid)


def exit_point(cors_headers: Mapping[str, str]):
    """Decorator for the Lambda handler. ``functools.wraps`` keeps ``__wrapped__``,
    so ``inspect.getsource(index.handler)`` still returns the route function's source
    (structural tests in ``test_service_history_dms_backed.py`` read it)."""
    frozen = dict(cors_headers)

    def decorate(route: Callable[[Any, Any], Any]):
        @functools.wraps(route)
        def handler(event, context):
            return run(route, event, context, frozen)
        return handler
    return decorate
