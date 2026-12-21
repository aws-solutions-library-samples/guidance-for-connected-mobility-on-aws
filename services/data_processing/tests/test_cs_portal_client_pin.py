"""connected-services grants need a CS-portal ID token (prompt 302, issues/2026-12-15-cs-portal-backends-aud-pin).

Every place the data-processing API lets ``connected-services`` in also requires ``is_cs_portal_token`` against env
``CS_PORTAL_CLIENT_ID``. platform-admin and fleet-operator keep working with any app client (the CMS UI).
"""

import os
import sys
import unittest
from unittest.mock import patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
}):
    import data_processing_api as api  # noqa: E402

PORTAL = 'portal-client-id'
CMS = 'cms-ui-client-id'


def _claims(groups, aud=PORTAL, token_use='id', fleet_ids=None):
    c = {'cognito:groups': ','.join(groups), 'sub': 'test-sub', 'aud': aud, 'token_use': token_use}
    if fleet_ids is not None:
        c['custom:fleetIds'] = fleet_ids
    return c


def _event(claims, method='POST', path='/campaigns'):
    return {'httpMethod': method, 'path': path, 'queryStringParameters': {}, 'body': '{}',
            'requestContext': {'authorizer': {'claims': claims}}}


class TestHelper(unittest.TestCase):
    def test_portal_id_token(self):
        self.assertTrue(api.is_cs_portal_token({'aud': PORTAL, 'token_use': 'id'}, PORTAL))

    def test_refusals(self):
        for claims, cid in [({'aud': CMS, 'token_use': 'id'}, PORTAL),
                            ({'aud': PORTAL, 'token_use': 'access'}, PORTAL),
                            ({'aud': PORTAL}, PORTAL),
                            ({'aud': PORTAL, 'token_use': 'id'}, ''),
                            ({'aud': '', 'token_use': 'id'}, ''),
                            ({'aud': PORTAL, 'token_use': 'id'}, None),
                            ({'aud': [PORTAL], 'token_use': 'id'}, PORTAL),
                            (None, PORTAL)]:
            with self.subTest(claims=claims, cid=cid):
                self.assertFalse(api.is_cs_portal_token(claims, cid))


class _EnvCase(unittest.TestCase):
    env = PORTAL

    def setUp(self):
        p = patch.dict(os.environ, {'CS_PORTAL_CLIENT_ID': self.env})
        p.start()
        self.addCleanup(p.stop)


class TestConnectedServicesPinned(_EnvCase):
    """The five grant sites with a CS-portal token, a CMS-client token and an access token."""

    def _sites(self, claims):
        ev = _event(claims)
        out = {}
        try:
            out['write'] = api._require_campaign_access(ev)
        except api._Unauthorized as exc:
            out['write'] = f'refused: {exc}'
        for name, fn in [('owner', api._derive_owner), ('fleet', api._caller_fleet_id),
                         ('templates', api._caller_fleet_ids_for_state_templates),
                         ('read', api._campaign_read_scope)]:
            try:
                out[name] = fn(ev)
            except api._Unauthorized as exc:
                out[name] = f'refused: {exc}'
        return out

    def test_portal_token_allowed_everywhere(self):
        self.assertEqual(self._sites(_claims(['connected-services'])),
                         {'write': 'test-sub', 'owner': 'oem', 'fleet': None, 'templates': None, 'read': None})

    def test_cms_client_token_refused_everywhere(self):
        out = self._sites(_claims(['connected-services'], aud=CMS))
        self.assertTrue(out['write'].startswith('refused: WRONG_CLIENT'), out)
        for k in ('owner', 'fleet', 'templates', 'read'):
            self.assertTrue(str(out[k]).startswith('refused'), (k, out))

    def test_access_token_refused_everywhere(self):
        out = self._sites(_claims(['connected-services'], token_use='access'))
        self.assertTrue(out['write'].startswith('refused: WRONG_CLIENT'), out)
        for k in ('owner', 'fleet', 'templates', 'read'):
            self.assertTrue(str(out[k]).startswith('refused'), (k, out))

    def test_cs_plus_operator_on_cms_client_is_scoped_as_operator(self):
        out = self._sites(_claims(['connected-services', 'fleet-operator'], aud=CMS, fleet_ids='FLEET-A'))
        # Review p302 c1 W1: the CMS-UI operator who also holds connected-services keeps campaign writes.
        self.assertEqual(out['write'], 'test-sub')
        self.assertEqual(out['owner'], 'fleet:FLEET-A')
        self.assertEqual(out['fleet'], frozenset({'FLEET-A'}))
        self.assertEqual(out['templates'], frozenset({'FLEET-A'}))
        self.assertEqual(out['read'], frozenset({'FLEET-A'}))

    def test_cs_plus_admin_on_cms_client_keeps_admin_access(self):
        # Review p302 c1 W1: on staging every Federate user is platform-admin, so a portal user in the CMS UI is this.
        out = self._sites(_claims(['connected-services', 'platform-admin'], aud=CMS))
        self.assertEqual(out, {'write': 'test-sub', 'owner': 'oem', 'fleet': None, 'templates': None, 'read': None})

    def test_non_cs_grants_unchanged_on_cms_client(self):
        out = self._sites(_claims(['platform-admin'], aud=CMS))
        self.assertEqual(out, {'write': 'test-sub', 'owner': 'oem', 'fleet': None, 'templates': None, 'read': None})
        self.assertEqual(api._require_campaign_access(_event(_claims(['fleet-operator'], aud=CMS))), 'test-sub')

    def test_handler_403_for_cms_client(self):
        res = api.handler(_event(_claims(['connected-services'], aud=CMS)), None)
        self.assertEqual(res['statusCode'], 403, res)


class TestEnvUnset(_EnvCase):
    env = ''

    def test_portal_token_refused_without_env(self):
        with self.assertRaisesRegex(api._Unauthorized, 'WRONG_CLIENT'):
            api._require_campaign_access(_event(_claims(['connected-services'])))
        self.assertIsNone(api._campaign_read_scope(_event(_claims(['platform-admin'], aud=CMS))))
        with self.assertRaises(api._Unauthorized):
            api._campaign_read_scope(_event(_claims(['connected-services'])))


if __name__ == '__main__':
    unittest.main()
