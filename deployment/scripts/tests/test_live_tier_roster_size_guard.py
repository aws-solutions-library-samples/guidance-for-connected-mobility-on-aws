"""Roster --size above 25 is refused (backlog row "Roster size guard").

The user kept the live tier at step 1 on 2026-10-22 and descoped steps 50, 100 and 200
(ADP spec 2026-10-04-cms-adp-convergence-stage2, tasks 8.1-8.3; security review 9.1 c1 S4).
SIZE_SPLIT still holds those steps, so the refusal is in parse_args, before any AWS call.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import live_tier_roster as _mod  # noqa: E402


@pytest.mark.parametrize('size', ['50', '100', '200'])
@pytest.mark.parametrize('extra', [[], ['--apply', '--account-id', '111111111111'],
                                   ['--resume'], ['--pause']])
def test_descoped_steps_are_refused_with_the_reason(size, extra, capsys):
    with pytest.raises(SystemExit) as exc:
        _mod.parse_args(['--size', size, *extra])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert f'--size {size} is not approved' in err
    assert 'stays at step 1 (25)' in err and 'descoped on 2026-10-22' in err


def test_step_one_is_accepted():
    assert _mod.parse_args([]).size == 25
    assert _mod.parse_args(['--size', '25', '--apply', '--account-id', '111111111111']).size == 25


def test_a_size_that_is_no_step_is_still_refused(capsys):
    with pytest.raises(SystemExit) as exc:
        _mod.parse_args(['--size', '30'])
    assert exc.value.code == 2
    assert 'invalid choice' in capsys.readouterr().err


def test_a_refused_size_makes_no_aws_call(monkeypatch):
    fake_boto3 = MagicMock()
    monkeypatch.setattr(_mod, 'boto3', fake_boto3)
    with pytest.raises(SystemExit) as exc:
        _mod.run(['--size', '50', '--apply', '--account-id', '111111111111'])
    assert exc.value.code == 2
    assert fake_boto3.mock_calls == []
