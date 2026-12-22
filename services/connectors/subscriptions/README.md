# Connected Services Data Products

The subscription plane delivers curated data products to authorized subscribers. Entitlement is default-deny: each pull evaluates grants, ownership, consent, and recipient restrictions per record. Delivery is REST pull on a 5 MB response budget. Audit is durable for all grant, revoke, and consent changes.

## Tables

Six DynamoDB tables in the SubscriptionsStack:

| Table | Key | Purpose |
|---|---|---|
| `data-grants` | PK `grant_key` (`vin#<VIN>` or `fleet#<fleetId>`), SK `product_id`; GSI `product-index` | Grants per (VIN or fleet, product); audit items under PK `audit#<YYYY-MM-DD>` |
| `consent` | PK `pk`, SK `sk` | Current consent per (subject, purpose), its history, the owner registry (VIN → owner), the DSR log, and audit items |
| `delivery-stats` | PK `subscription_id`, SK `day#<YYYY-MM-DD>` | Per-subscription-day counters with 35-day TTL; read by Coverage and Delivery tabs |
| `subscriber-profiles` | PK `subscriber_id` (the subscriber's Cognito `sub`) | A generic `label` and `recipient_category` per subscriber, with `created_at` and `updated_at` |
| `subscriptions` | PK `subscription_id` (ULID); GSI `ConsumerIdIndex` (`consumer_id`, `created_at`) | One row per subscription: `consumer_id` (owner), `product_id`, `vehicle_scope` (VINs), `state`, `quota`, `created_at`, and the terms the subscriber accepted (`recipient_category`, `tier`, `schema_version`, `terms_version`, `terms_accepted_at`) |
| `vehicle-availability` | PK `vin`; GSI `SoldToIndex` | Subscriber-discovery registry for `GET /vehicles/available`. Not an entitlement input; grants are (spec D3) |

<!-- verify: grep -c 'dynamodb.Table(' deployment/stacks/subscriptions_stack.py -->

## Product Catalog

Four products in `products.json` (catalog_version 2.0.0): `telemetry-hifi-v1`, `diagnostics-v1`, `charging-sessions-v1`, `driving-behavior-v1`.

<!-- verify: python3 -c "import json;print(len(json.load(open('services/connectors/subscriptions/products.json'))['products']))" -->

Each product sheet carries `name`, `status`, `source`, `data_category`, `delivery_profile`, `schema_version`, `purpose` (`fleet_operations`, `insurance`, `energy_and_charging`, `service_and_repair` or `mapping`), `personal_data`, `data_categories` (`precise_location` and `driving_behavior` are the sensitive ones), `consent_requirement` (`explicit_purpose`, `standard` or `none`), `retention_days`, `delivery_mode` (`rest_pull`), `freshness`, `terms_version`, `signals` (for the Signals tab), `versions` (the changelog) and `record_fields`. An aggregated product also carries `min_group_size`; the catalog has none. `_lib/catalog.validate_catalog` refuses a sheet missing a field or with an unknown purpose, a sensitive category whose consent isn't `explicit_purpose`, or a personal product with `min_group_size`, or an aggregated product without one.

`record_fields` is the list of fields the pull route serves for that product. `all_stored_fields` is allowed only on `telemetry-hifi-v1`, and no list may name `fleetId` or `driverId`; the pull route also strips both at every depth of every record.

The catalog also carries one rule for all products, `restricted_recipient_categories` (see Restricted recipients).

## Routes

Twenty-two routes (one per `add_method` in deployment/stacks/subscriptions_stack.py):

<!-- verify: grep -c 'add_method' deployment/stacks/subscriptions_stack.py -->

### Subscriber Routes (group: `subscriber`)

| HTTP | Path | Purpose | Auth |
|---|---|---|---|
| POST | /subscriptions | Create subscription | subscriber |
| GET | /subscriptions | List subscriptions | subscriber |
| GET | /subscriptions/{id} | Get subscription | subscriber, ownership-checked |
| POST | /subscriptions/{id}/scope | Enroll VINs | subscriber, ownership-checked |
| DELETE | /subscriptions/{id}/scope/{vin} | Unenroll VIN | subscriber, ownership-checked |
| GET | /subscriptions/{id}/records | Pull records | subscriber, ownership-checked, quota-enforced |
| GET | /vehicles/available | List available vehicles | subscriber |
| GET | /products | List product catalog | subscriber or connected-services |

### Admin Routes (group: `connected-services`)

| HTTP | Path | Purpose | Auth |
|---|---|---|---|
| POST | /admin/subscribers | Provision subscriber account | connected-services |
| GET | /admin/subscriptions | List subscriptions (admin view) | connected-services |
| POST | /admin/subscriptions/vehicles/{vin}/available | Mark VIN available | connected-services |
| GET | /admin/grants | List grants (filter by product, fleet, state) | connected-services |
| POST | /admin/grants | Grant product to VINs or fleet | connected-services |
| POST | /admin/grants/revoke | Revoke grant | connected-services |
| GET | /admin/products/{productId}/coverage | Coverage funnel: enrolled → granted → consented → delivered (7-day) | connected-services |
| GET | /admin/products/{productId}/delivery | Delivery counters per subscription per day | connected-services |
| GET | /admin/consent/coverage | Consent coverage per purpose: valid, revoked, never asked | connected-services |
| GET | /admin/consent/vehicles/{vin} | Consent records for a VIN and history | connected-services |
| GET | /admin/consent/requests | DSR log: type, received, regime, due date, state | connected-services |
| GET | /simulate/vehicles | Vehicles the portal can simulate (Meridian only) | connected-services |
| POST | /simulate/start | Start a simulated trip | connected-services |
| POST | /simulate/start/{vid} | Start a simulated trip for one vehicle | connected-services |

## Authorization

Ownership is determined by the subscription row's `consumer_id` field, extracted from JWT `sub` at create and immutable. On every pull, the caller's JWT claim is matched against the stored `consumer_id`; mismatch is 403 Forbidden.

Entitlement to a record is determined per-VIN by one pure function (`_lib/entitlement.py`):

```
Input: product sheet, subscription, vehicle (vin, fleet, sold_to, subject), grants (VIN + fleet), consent state, record collection time
Output: deliver (bool), reason (str | null)
```

Default deny: every condition is required. A record is withheld if any of the following hold:

1. **`recipient_barred`** — the subscription's `recipient_category` is barred from one of the product's data categories (whole subscription)
2. **`inactive`** — the product isn't `active`, or the subscription is for another product. A subscription that isn't `active` is refused with 403 before the rule runs
3. **`not_enrolled`** — VIN not in subscription scope
4. **`not_in_product_format`** — row format does not match product's required format (wrapped at delivery if possible)
5. **`not_granted`** — no grant for the car or its current fleet, or the grant is revoked, expired or for another product. A car that moved to another fleet reads this way under a fleet grant, and so does a car that joined the fleet after the grant, until the fleet is re-granted
6. **`ownership_changed`** — the car's ownership fingerprint (`sold_to` plus its data subject) differs from the one recorded at grant time: a resale, or a change between owner and fleet subject
7. **`consent_revoked`** — consent exists but is revoked (checked at both record collection time and at pull)
8. **`no_consent`** — consent required but missing or not explicit when product has sensitive data categories (checked at both times)
9. **`below_min_group`** — for an aggregated product, a row's group size is below `min_group_size`

Precedence (highest to lowest): recipient_barred, inactive, not_enrolled, not_in_product_format, not_granted, ownership_changed, consent_revoked, no_consent, below_min_group. Each withheld record gets the first reason that applies.

Grants and consent must hold both at the record's collection time and at the pull (spec D2): a revoke stops delivery at the next pull, and a grant or consent given after a record was collected doesn't cover that record.

### Grants

Per (VIN or fleet, product). A stored grant is `granted` or `revoked` and may carry `expires_at`. A VIN grant records the car's ownership fingerprint (`sold_to` plus its data subject) at grant time. A fleet grant records each covered car's fingerprint (`covered_owners`) and, for a car that joined after the grant, when its coverage starts (`covered_since`, set when the fleet is re-granted); revoking one car of a granted fleet writes a VIN exclusion row (`revoked`). A resale or a change of data subject reads as `ownership_changed`; a car that leaves the granted fleet reads as `not_granted`.

`GET /admin/grants` shows a VIN grant as `enrolled` (active, in an active subscription's scope), `unclaimed` (active, in no scope), `revoked` or `expired`, and a fleet grant as `granted`, `revoked` or `expired`. Rows carry no `granted_by`: who granted stays on the stored row and in the audit item.

Grant and revoke are two calls: a preview, then a confirm with `confirm: true` and the `expected_count` the operator saw. The route recomputes the affected set and refuses with 409 `count_changed` when it differs, so a stale screen can't act on another set. Each grant or revoke and its audit item are written in one DynamoDB transaction.

### Consent and Data Subjects

A data subject is determined by the `consent` table's owner registry: if a VIN is listed, its subject is that owner (personally owned); otherwise the subject is the VIN's CMS fleet (`fleet#<fleetId>`).

Consent is per (subject, purpose). Products with `precise_location` or `driving_behavior` in data_categories require explicit purpose consent (`consent_requirement: explicit_purpose`); a blanket terms acceptance (`explicit: false`) reads as no_consent for those products.

The consent table also holds:

- **Owner registry** (`vin#<VIN>` / `subject`) — maps VINs to personal owners
- **DSR log** (`dsr` / `<received_at>#<id>`) — data subject requests with regime (ccpa, gdpr), received date, due date (45 days for CCPA, one month for GDPR, marked "confirm"), and state

### Restricted Recipients

The catalog's `restricted_recipient_categories` maps a recipient category to the data categories it may not receive, for example `{"consumer_reporting": ["precise_location", "driving_behavior"]}`. Subscription create refuses (409) a product whose data categories intersect the caller's barred list. If such a subscription exists anyway (the catalog changed after create), the pull route withholds all of it as `recipient_barred`.

## Pull Response

GET `/subscriptions/{id}/records?since=<timestamp>&limit=<count>` returns:

```json
{
  "subscription_id": "...",
  "records": [],          // served records, newest first per VIN
  "count": 0,             // len(records), at most limit
  "vins_in_scope": [],
  "unresolved_vins": [],  // scope VINs with no vehicle row
  "withheld": [],         // {vin, vehicleId, count, reason} per VIN and reason; never row content
  "truncated": false,     // true when the 5 MB budget stopped the pull before limit
  "quota": {}
}
```

Rows not in the product's record format (for `telemetry`, a `signals` map) are put in it at delivery (`_lib/source_dispatch.to_record_format`): readings into `signals`, the envelope at the top level. A row that still can't be put in the format is withheld as `not_in_product_format`. A VIN that resolves to no vehicle is listed in `unresolved_vins`. Nothing is dropped silently.

`truncated` is `true` when the byte budget stopped the pull before `limit`: older rows of the last VIN served, and later VINs, were not read. A client must not read `count < limit` as "no more data" when `truncated` is `true`.

Quota is hourly fixed-window, enforced before any telemetry is read. On refusal, the response is 429 with `next_quota_reset_at`.

## Delivery Stats

Per-subscription-per-day counters written by the pull route to the delivery-stats table with 35-day TTL:

- `delivered`: records served
- `withheld_<reason>` and `vins_<reason>`: records withheld per reason, and the VINs behind them
- `vins_delivered`: VINs with at least one record served that day
- `last_pull_at`

Coverage and Delivery tabs read these stats to show delivery and refusal reasons.

## Migration and Seeding

All three take `--stage`, `--region` and `--apply`, are dry runs without `--apply`, and write only through the service's own code.

- **`deployment/scripts/migrate_availability_to_grants.py`**: one grant per (availability VIN, catalog product), actor `migration:availability`, backdated to the earliest `available_since` among the rows it migrates. With `--apply` it first takes an on-demand backup of the availability table and writes a JSON export to `--backup-dir` (default `/tmp`). The availability table is never modified. A second run writes nothing.
- **`deployment/scripts/seed_data_sharing_subscribers.py`**: the CMS subscriber's profile, the terms fields on existing subscription rows (only where absent), and the partner archetypes with one subscription each.
- **`deployment/scripts/seed_data_sharing_demo.py`**: the owner registry entry for the one personally owned demo car, fleet authorizations, owner consent (one purpose revoked), fleet grants and DSR entries.

## Testing

Unit tests sit in each route's `tests/`, in `_lib/tests/` and in `tests/`. Run them from this directory (its `pytest.ini` sets the import mode):

```bash
cd services/connectors/subscriptions
python -m pytest -q
```

The live check talks to a deployed stage's tables and Lambdas and is skipped unless `LIVE_TESTS=1`:

```bash
cd services/connectors/subscriptions
LIVE_TESTS=1 CS_LIVE_STAGE=staging AWS_DEFAULT_REGION=us-west-2 [CS_LIVE_PLAN_DATE=YYYY-MM-DD] \
  python -m pytest tests/test_data_sharing_live.py -v
```

Set `CS_LIVE_PLAN_DATE` when the live tier's plan day lags the UTC date (evenings). It checks each withhold reason it can stage, that a consent revoke stops a VIN at the next pull, that the Coverage funnel matches the stats rows, and the response keys (`truncated`, no nested ids, no operator identity on grant rows). It writes test subscriptions (`livecheck-<run>`) and a test owner subject, and for the run takes the `charging-sessions-v1` VIN grant rows of three live-tier cars out; teardown removes and restores both, and audit items stay. An interrupted run needs a manual cleanup: see `docs/deployment-reference.md` § "Data sharing tables".

## Current Limitations

- Owner consent has no self-service path: the Companion app has no consent control, and owner consent rows come from `seed_data_sharing_demo.py`. The design for an owner route is in the spec's `decisions.md` ("Group 7 design note").
- The catalog has no aggregated product. The rule supports one (`min_group_size`, `below_min_group`).
- The coverage routes read whole tables on each call, which suits demo-scale data. They are throttled at
  2 requests/s, burst 5 (all callers together) at the API stage.

## CORS

The API answers one browser origin, the Connected Services portal's (`CONNECTED_SERVICES_UI_CALLBACK_ORIGIN`
at synth). Every handler's `_api_response` adds `_lib/cors.py` `cors_headers()`, which returns the origin in
env `CORS_ALLOWED_ORIGIN` only when it is a full `https://host[:port]` match, never `*`. The preflight and the
4XX/5XX gateway responses use the same origin. Unset, the API sends no CORS headers. Server callers send no
`Origin` and aren't affected. Details: `docs/deployment-reference.md` § Subscription plane.

## Related Docs

- **Deployment**: `docs/DEPLOYMENT.md`
- **Portal screens**: `modules/connected_services_ui/src/App.tsx` routes; Data Products, Grants, Consent & Privacy views
- **CMS as a subscriber**: `docs/connected-services-consumer.md` (proxy `modules/cms_ui/source/handlers/main_api/connected_services_proxy.py`)
- **Shared utilities**: `_lib/subscriber_scope.py` (consumer_id extraction, scope validation)
- **Entitlement rule**: `_lib/entitlement.py` (default-deny, reasons, precedence)
- **Grants and audit**: `_lib/grants.py` (grant lifecycle); audit items in same transaction
- **Consent**: `_lib/consent.py` (purposes, channels, DSR due dates)
