# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""C1.2 two keys: the car's trust-key config comes from the two stack outputs, release key → manifest trust anchor,
authorization key → authorizationPublicKeySpkiDerBase64, and one key for both is refused (SDV R8)."""
from __future__ import annotations

import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ota_car_trust_config as tc  # noqa: E402

RELEASE = "arn:aws:kms:us-west-2:123456789012:key/1111aaaa-2222-bbbb-3333-cccc4444dddd"
AUTH = "arn:aws:kms:us-west-2:123456789012:key/5555eeee-6666-ffff-7777-0000aaaabbbb"
SPKI = {RELEASE: b"\x30\x59release-spki", AUTH: b"\x30\x59authorization-spki"}


class CloudFormation:
    def __init__(self, outputs):
        self.outputs, self.calls = outputs, []

    def describe_stacks(self, **kw):
        self.calls.append(kw)
        return {"Stacks": [{"Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in self.outputs.items()]}]}


class Kms:
    def __init__(self, spki=None, **over):
        self.spki, self.over, self.calls = spki or SPKI, over, []

    def get_public_key(self, KeyId):
        self.calls.append(KeyId)
        resp = {"KeyId": KeyId, "PublicKey": self.spki[KeyId], "KeySpec": "ECC_NIST_P256",
                "KeyUsage": "SIGN_VERIFY", "SigningAlgorithms": ["ECDSA_SHA_256"]}
        resp.update(self.over)
        return resp


def _outputs(release=RELEASE, auth=AUTH):
    return {"OtaSigningKeyArn": release, "OtaAuthorizationKeyArn": auth, "OtaApiUrl": "https://x"}


def test_each_key_goes_to_its_own_config_field():
    cf = CloudFormation(_outputs())
    doc = tc.trust_config(cf, Kms(), "cms-staging-ota")
    assert base64.b64decode(doc["authorizationPublicKeySpkiDerBase64"]) == SPKI[AUTH]
    assert [base64.b64decode(x) for x in doc["install"]["manifestTrustAnchorsSpkiDerBase64"]] == [SPKI[RELEASE]]
    assert cf.calls == [{"StackName": "cms-staging-ota"}]
    assert set(doc) == {"authorizationPublicKeySpkiDerBase64", "install"}


def test_one_key_arn_for_both_is_refused():
    with pytest.raises(tc.TrustConfigError, match="same key"):
        tc.trust_config(CloudFormation(_outputs(auth=RELEASE)), Kms(), "s")


def test_equal_public_keys_are_refused():
    with pytest.raises(tc.TrustConfigError, match="equal"):
        tc.trust_config(CloudFormation(_outputs()), Kms(spki={RELEASE: b"k", AUTH: b"k"}), "s")


@pytest.mark.parametrize("missing", ["OtaSigningKeyArn", "OtaAuthorizationKeyArn"])
def test_a_stack_without_both_outputs_is_refused(missing):
    outs = _outputs()
    del outs[missing]
    with pytest.raises(tc.TrustConfigError, match=missing):
        tc.trust_config(CloudFormation(outs), Kms(), "s")


@pytest.mark.parametrize("over", [{"KeySpec": "RSA_2048"}, {"KeyUsage": "ENCRYPT_DECRYPT"},
                                  {"SigningAlgorithms": ["ECDSA_SHA_384"]}, {"PublicKey": b""}])
def test_a_key_of_the_wrong_shape_is_refused(over):
    with pytest.raises(tc.TrustConfigError):
        tc.trust_config(CloudFormation(_outputs()), Kms(**over), "s")


def test_output_is_json_the_car_settings_accept():
    doc = tc.trust_config(CloudFormation(_outputs()), Kms(), "s")
    assert json.loads(json.dumps(doc)) == doc
    assert doc["authorizationPublicKeySpkiDerBase64"] not in doc["install"]["manifestTrustAnchorsSpkiDerBase64"]
