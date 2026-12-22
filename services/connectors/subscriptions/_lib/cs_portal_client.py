"""Pin the CS portal's ``connected-services`` grants to the portal's app client.

Prompt 302 (issue ``2026-12-15-cs-portal-backends-aud-pin``). The subscriptions
API sits behind a ``COGNITO_USER_POOLS`` authorizer, which accepts ID tokens from
any app client in the pool. A ``connected-services`` grant exists for the CS
portal, so it is honoured only for an ID token whose ``aud`` is the portal's
client id. That id comes from deployment config (env ``CS_PORTAL_CLIENT_ID``),
never from the token. A missing or empty env value refuses every caller.
"""

from __future__ import annotations

import os

#: Reason string carried by the refusal (logged; the 403 body stays generic).
WRONG_CLIENT = "WRONG_CLIENT"


def is_cs_portal_token(claims, client_id) -> bool:
    """True only for an ID token issued to the CS portal's app client (prompt 302; OTA's ``is_user_client``).
    *client_id* comes from env ``CS_PORTAL_CLIENT_ID`` (deployment config), never the token. Empty -> False."""
    if not isinstance(client_id, str) or not client_id:
        return False
    if not isinstance(claims, dict):
        return False
    aud, use = claims.get("aud"), claims.get("token_use")
    return isinstance(aud, str) and use == "id" and aud == client_id


def cs_portal_client_id() -> str:
    """Return env ``CS_PORTAL_CLIENT_ID``, read at call time so tests can set it."""
    return os.environ.get("CS_PORTAL_CLIENT_ID", "")
