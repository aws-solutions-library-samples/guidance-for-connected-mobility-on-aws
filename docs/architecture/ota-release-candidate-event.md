# OTA: the release-candidate event that starts a bench test

When a software release manager publishes a release candidate to the **QA** channel, CMS sends one
event, `ReleaseCandidatePublished`. The software-defined vehicle (SDV) repository's software-in-the-loop
(SiL) runner listens for it and starts one bench run of the candidate. You don't trigger anything by
hand: the publish sends the event.

## How it works

The OTA API (Lambda `cms-<stage>-ota-api`, code in `services/ota/`) handles
`POST /api/v1/ota/bundles/{bundleId}/versions/{version}/publish`. After the bundle row is written, it puts
the event on its own EventBridge bus, `cms-<stage>-ota-events`.

| Publish body | Event |
|---|---|
| `{"channel": "QA"}`, and the row write succeeds | one event, sent after the row write |
| `{"channel": "DEV"}` | none |
| any refused publish (wrong channel, a version that doesn't end in `-rc`, a QA version that isn't `X.Y.Z-rc` with 1-3 digits each (code `NOT_RC`; the runner runs only that form), caller not in `sw-release-manager`, an illegal status change, a manifest or catalog problem, a lost conditional write) | none |

A DEV publish accepts any version ending in `-rc`, but only an `X.Y.Z-rc` row can later be published to QA,
so name a bundle `X.Y.Z-rc` from the start.

The publish never fails because of the event. By then the bundle row and signed release are stored, and
a second QA publish is refused, so failing the request would only hide a publish that happened.

## Checking what happened

Every QA publish writes one `ota_rc_event` JSON line to the OTA API's log group. Its `outcome` is one of:

- `sent`: EventBridge accepted the event.
- `skipped`, with a `reason`:
  - `NO_EVENT_BUS`: the Lambda has no `OTA_EVENT_BUS_NAME`.
  - `NO_MODEL`: the bundle has no `model` (a guard; publish already refuses such a bundle).
  - `NO_SUITE_COMMIT`: the gate config's `allowedSuiteCommits` is empty.
  - `NO_REQUIRED_SUITES`: the gate config's `requiredSuites` is empty.
- `failed`: `PutEvents` raised or didn't accept the entry (`error`, `message`). Start the SiL run by hand.

```bash
aws logs filter-log-events --region us-west-2 --log-group-name /aws/lambda/cms-staging-ota-api \
  --filter-pattern '"ota_rc_event"' --start-time $(($(date +%s) - 3600))000 --query 'events[].message'
```

## Who can start a bench run

Only the OTA API can. The bus's resource policy denies `events:PutEvents` to every principal whose
`aws:PrincipalArn` isn't the OTA API role (`cms-<stage>-ota-api-<region>`). That covers other roles,
users, accounts and AWS services, including an administrator with `events:PutEvents` on `*`. A check on
staging on 2026-12-15 confirmed it: the operator user and a CDK deploy-role session both got
`AccessDeniedException ... explicit deny in a resource-based policy`. The policy doesn't cover
EventBridge replays, so the bus has no archive.

## Not working end to end yet

The SDV runner's code is connected (SDV prompt 345 item 7): its `OnReleaseCandidate` rule is on
`cms-<stage>-ota-events` only, ignores archive replays (`"replay-name": [{"exists": false}]`), and its
`prepare` step takes `X.Y.Z-rc`. Two things remain before a QA publish starts a real bench run on staging, as
of 2026-12-16:

- **SDV runner deployed.** The runner stack `sdv-<stage>-sil-runner` is not deployed yet (SDV T8.5).
- **Staging gate config.** Staging's `allowedSuiteCommits` is empty, so staging logs
  `skipped NO_SUITE_COMMIT`. The OTA API reads the gate config at deploy time, so a change needs a
  `cms-<stage>-ota` stack deploy.

## Reference

### Event

`source` `cms.ota`, `detail-type` `ReleaseCandidatePublished`, bus `cms-<stage>-ota-events`. Example
detail:

```json
{"bundleId": "example-bundle", "bundleVersion": "9.9.0-rc",
 "manifestSha256": "2d9cae00…", "thingTypeName": "MERIDIAN-AZIMUTH",
 "suiteCommit": "0000000", "suites": ["bad-signature", "happy-path", "power-loss"]}
```

| Field | Where it comes from |
|---|---|
| `bundleId`, `bundleVersion` | the bundle row's key (`X.Y.Z-rc`). The runner sends both back to `POST /api/v1/ota/sil/campaigns` and `POST /api/v1/ota/sil/results`. |
| `manifestSha256` | the signed QA manifest; equal to the row's `rcManifestSha256` |
| `thingTypeName` | the bundle's `model` |
| `suiteCommit` | the last entry of the gate config's `allowedSuiteCommits` (SSM parameter `/cms/<stage>/ota/gate-config`) |
| `suites` | the gate config's `requiredSuites`, with repeats removed, in config order |

### Tests

```bash
# From the repo root. SDV_REPO_PATH names an SDV checkout that has sil/runner;
# without one, the 3 contract tests are skipped.
SDV_REPO_PATH=<sdv-checkout> deployment/.venv/bin/python -m pytest services/ota/tests/test_rc_events.py \
  services/ota/tests/test_rc_events_sdv_contract.py -q
cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_rc_event_bus.py -q
```

`test_rc_events_sdv_contract.py` runs the event detail through the runner's own `prepare`, and checks on
one list of versions that CMS's QA rule (`rc_events.SIL_RC_VERSION`) and the runner accept the same ones.
