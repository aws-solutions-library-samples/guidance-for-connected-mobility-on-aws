# Data Processing API Documentation

Base URL: `https://{api-id}.execute-api.us-east-1.amazonaws.com/prod`

## Signal Catalog Endpoints

### GET /signals
Get all signals or filter by group/status

**Query Parameters:**
- `group` (optional): Filter by signal group (e.g., "location", "diagnostics")
- `status` (optional): Filter by status ("active", "deprecated")

**Response:**
```json
{
  "signals": [
    {
      "signal_group": "location",
      "signal_name": "spd",
      "data_type": "number",
      "unit": "mph",
      "required": true,
      "description": "Speed in miles per hour",
      "status": "active"
    }
  ],
  "count": 70
}
```

### Signal catalog writes: who may call them
`POST`, `PUT` and `DELETE /signals` change the platform-wide catalog that every fleet's campaign pickers and labels
read, so they require the `platform-admin` or `connected-services` Cognito group (and a `sub` claim). Any other
caller, including `fleet-operator` and `fleet-viewer`, gets `403 {"error": "Forbidden"}` before the table is touched;
an admitted caller using another method gets `405`. `GET /signals` stays open to any authenticated caller.

### POST /signals
Create custom signal

**Request Body:**
```json
{
  "signal_group": "custom",
  "signal_name": "my_custom_signal",
  "data_type": "number",
  "unit": "units",
  "description": "My custom signal",
  "required": false,
  "min_value": 0,
  "max_value": 100
}
```

### PUT /signals
Update signal definition

**Request Body:**
```json
{
  "signal_group": "custom",
  "signal_name": "my_custom_signal",
  "description": "Updated description",
  "unit": "new_units"
}
```

### DELETE /signals
Soft delete signal (mark as deprecated)

**Request Body:**
```json
{
  "signal_group": "custom",
  "signal_name": "my_custom_signal"
}
```

---

## Transform Manifest Endpoints

### GET /manifests
List all transform manifests

**Response:**
```json
{
  "manifests": [
    {
      "key": "manifests/fleetwise-transform.json",
      "name": "fleetwise-transform.json",
      "size": 4567,
      "last_modified": "2025-10-21T15:30:00Z"
    }
  ]
}
```

### POST /manifests
Upload new transform manifest

**Request Body:**
```json
{
  "name": "oem1-transform.json",
  "manifest": {
    "manifest_version": "1.0.0",
    "transform_type": "cloud_to_cloud",
    "source_name": "OEM1",
    "signal_mappings": [...]
  }
}
```

### DELETE /manifests
Delete manifest

**Query Parameters:**
- `name`: Manifest filename

---

## Data Source Configuration Endpoints

### GET /data-sources
Get all data source configurations

**Query Parameters:**
- `type` (optional): Filter by source type ("iot_core", "fleetwise", "oem")

**Response:**
```json
{
  "data_sources": [
    {
      "source_id": "fleetwise-prod",
      "source_type": "fleetwise",
      "source_name": "FleetWise Production",
      "kafka_topic": "fleetwise-raw",
      "manifest_s3_path": "s3://bucket/manifests/fleetwise-transform.json",
      "status": "active"
    }
  ],
  "count": 3
}
```

### POST /data-sources
Register new data source

**Request Body:**
```json
{
  "source_id": "oem1-prod",
  "source_type": "oem",
  "source_name": "OEM1 Production",
  "kafka_topic": "oem-raw",
  "manifest_s3_path": "s3://bucket/manifests/oem1-transform.json",
  "config": {
    "api_url": "https://api.oem1.com",
    "polling_interval": 5
  }
}
```

### PUT /data-sources
Update data source configuration

**Request Body:**
```json
{
  "source_id": "oem1-prod",
  "status": "inactive",
  "manifest_s3_path": "s3://bucket/manifests/oem1-transform-v2.json"
}
```

### DELETE /data-sources
Delete data source

**Query Parameters:**
- `source_id`: Data source ID

---

## OEM Transform Generator

### POST /generate-oem-transform
Auto-generate transform manifest from sample OEM data

**Request Body:**
```json
{
  "oem_name": "OEM1",
  "sample_data": {
    "vehicle_id": "ABC123",
    "gps": {
      "lat": 40.7128,
      "lon": -74.0060
    },
    "speed_kmh": 89.0
  },
  "field_mappings": []
}
```

**Response:**
```json
{
  "success": true,
  "manifest": {
    "manifest_version": "1.0.0",
    "transform_type": "cloud_to_cloud",
    "source_name": "OEM1",
    "signal_mappings": [
      {
        "cms_signal": "vin",
        "source_path": "vehicle_id",
        "data_type": "string",
        "required": true
      },
      {
        "cms_signal": "lat",
        "source_path": "gps.lat",
        "data_type": "float",
        "required": true
      }
    ]
  },
  "detected_fields": 3
}
```

---

## Manifest Validator

### POST /validate-manifest
Validate transform manifest structure

**Request Body:**
```json
{
  "manifest": {
    "manifest_version": "1.0.0",
    "transform_type": "cloud_to_cloud",
    "source_name": "Test",
    "signal_mappings": []
  }
}
```

**Response:**
```json
{
  "valid": true,
  "errors": []
}
```

---

## Campaign Endpoints

Only `POST /campaigns` is described here; the other `/campaigns` routes (`GET`, `PUT`, `DELETE`,
`POST /campaigns/assign`, `DELETE /campaigns/assign`, `GET /campaigns/collection-scheme`) are documented in
the handler's docstrings in `lambda/data_processing_api.py`.

### POST /campaigns
Create a campaign template (`targetArn: "template"`, not yet assigned to a vehicle). Callers in
`platform-admin`, `fleet-operator` or `connected-services`.

The campaign's name is the `campaignSyncId` its frames carry, and Flink `TelemetryDataProcessor` stores
frames only for some names, so the name must be one the pipeline keeps
(`lambda/campaign_names.py`, pinned to the Java lists by `tests/test_campaign_names.py`):
- without `eventRef`: it starts with `cms-fleet-telemetry`, `cms-fleet-gps` or `cms-live-vehicle-signals`;
- with `eventRef` (a safety campaign): it may also start with `cms-safety-`.

`uds-dtc-*` templates are seeded by `deployment/scripts/seed_uds_dtc_template.py`, not created here.

**Request Body:**
```json
{
  "campaignName": "cms-fleet-telemetry-15s",
  "description": "15 s position and battery",
  "collectionScheme": {"type": "TIME_BASED", "periodMs": 15000},
  "signalsToCollect": [1, 2, 269]
}
```

Campaigns reach every vehicle model. To limit a campaign to one model's decoder manifest, set
`restrictToDecoderManifest` (for example `"meridian-trailwind-v1"`). The older `decoderManifestId` field is refused
(`lambda/campaign_manifests.py` `legacy_manifest_field`).

Optional `startTime` and `expiryTime` schedule the campaign, as in AWS IoT FleetWise: seconds since the epoch, or an
ISO 8601 time with a UTC offset (`"2027-01-15T08:00:00Z"`). Left out, the campaign starts when assigned and doesn't
expire. The agent on the car starts and stops it (`lambda/campaign_schedule.py`). `PUT /campaigns` takes the same two
fields (`null` clears one), and `GET /campaigns` adds `scheduleState` (`SCHEDULED`, `RUNNING`, `EXPIRED` or `INVALID`)
to each row. Sending FleetWise's defaults (`0`, 9999-12-31T00:00:00Z) explicitly is the same as leaving them out.
Refusals, with `errors[0].code`: `SCHEDULE_TIME_INVALID`, `SCHEDULE_EXPIRY_BEFORE_START` (the expiry must be after
the start), `SCHEDULE_EXPIRY_PAST` (the expiry must be in the future). `POST /campaigns/assign` refuses an expired
template with `SCHEDULE_EXPIRY_PAST` (and one with a stored non-number time with `SCHEDULE_TIME_INVALID`).

A condition can call a Python script with `custom_function('python', 'scripts/<name>/', '<module>', args...)` (0 to
8 numeric or boolean args, where boolean means a comparison: the literals `true` and `false` are `CONDITION_SYNTAX`;
the call is boolean). The expression still needs a `signal()` somewhere, as an arg or beside the call, or it is
`CONDITION_NO_SIGNAL`. Grammar and the operator steps:
[`docs/migrating-from-fleetwise.md` § Python custom functions](../../docs/migrating-from-fleetwise.md#python-custom-functions).
Refusals, with `errors[0].code` (`400`):
- `FEATURE_PYTHON_FUNCTION`: the deployment's `python_custom_functions` feature is off, or the Lambda has no
  `CAMPAIGN_SCRIPTS_BUCKET` / `CAMPAIGN_SCRIPTS_BUCKET_OWNER` ("no campaign scripts bucket (or its owner) is
  configured"). The data-processing stack always sets both, so a deployed API doesn't reach that second case. If
  the fleetwise stack (which creates the bucket) isn't deployed, the bucket is missing, S3 answers HeadObject with
  404, and the refusal is `CONDITION_PYTHON_SCRIPT_MISSING`.
- `CONDITION_PYTHON_PREFIX`: the prefix doesn't match `scripts/<name>/` (`<name>`: 1 to 63 of `a-z`, `0-9`, `-`,
  starting with a letter or digit; trailing `/` required).
- `CONDITION_PYTHON_MODULE`: the module isn't a Python identifier of at most 64 characters.
- `CONDITION_ARITY`: the prefix or module is missing or not a string, or there are more than 8 args. Checked
  before the prefix and module rules.
- `CONDITION_TYPE`: a string arg, or the call's result used as a number (`custom_function('python', ...) > 1`).
- `CONDITION_PYTHON_SCRIPT_MISSING`: `<s3Prefix><module>.py` isn't in the scripts bucket ("python script
  scripts/<name>/<module>.py does not exist in the campaign scripts bucket"). Checked on `POST /campaigns`,
  `PUT /campaigns` and `POST /campaigns/assign`; nothing is written.
<!-- verify: grep -n '"FEATURE_PYTHON_FUNCTION"\|"CONDITION_PYTHON_' services/data_processing/lambda/condition_grammar.py services/data_processing/lambda/campaign_validation.py services/data_processing/lambda/campaign_scripts.py; grep -n "_python_script_refusal(" services/data_processing/lambda/data_processing_api.py -->
<!-- verify: grep -n "_PYTHON_MAX_ARGS: int = 8\|_RE_PYTHON_PREFIX = \|_RE_PYTHON_MODULE = " services/data_processing/lambda/condition_grammar.py -->
<!-- verify: grep -n "'CAMPAIGN_SCRIPTS_BUCKET\(_OWNER\)\?':" deployment/stacks/data_processing_stack.py; grep -n "_MISSING_CODES = " services/data_processing/lambda/campaign_scripts.py -->
<!-- verify (needs deployment/.venv): cd services/data_processing/lambda && ../../../deployment/.venv/bin/python -c "import condition_grammar as g; g.parse_condition_tree(\"custom_function('python', 'scripts/a/', 'm')\", manifest_signal_ids=frozenset(), string_signal_ids=frozenset())"   # expect CONDITION_NO_SIGNAL -->

**Responses:** `201` with the written item; `400 {"error": "campaignName is required"}`;
`400 {"error": "campaignName must start with one of cms-fleet-telemetry, cms-fleet-gps, cms-live-vehicle-signals: the telemetry pipeline stores frames only for these names and drops any other campaign's frames"}`
(with `eventRef`, the message names `cms-safety-` too); `400` when the owner can't be derived from the
caller's fleets; `400` with `errors[0].code` `MANIFEST_ID_UNSUPPORTED` for any non-blank `decoderManifestId`;
`403` for other groups; `409` when the name exists.

---

## Example Usage

### Python
```python
import requests

API_BASE = "https://abc123.execute-api.us-east-1.amazonaws.com/prod"

# Get all location signals
response = requests.get(f"{API_BASE}/signals?group=location")
signals = response.json()['signals']

# Create custom signal
new_signal = {
    "signal_group": "custom",
    "signal_name": "tire_wear_rate",
    "data_type": "float",
    "unit": "mm/1000km",
    "description": "Tire wear rate"
}
response = requests.post(f"{API_BASE}/signals", json=new_signal)

# Upload OEM transform manifest
manifest = {...}  # Your manifest
response = requests.post(
    f"{API_BASE}/manifests",
    json={"name": "oem1-transform.json", "manifest": manifest}
)

# Register data source
data_source = {
    "source_id": "oem1-prod",
    "source_type": "oem",
    "kafka_topic": "oem-raw",
    "manifest_s3_path": "s3://bucket/manifests/oem1-transform.json"
}
response = requests.post(f"{API_BASE}/data-sources", json=data_source)
```

### cURL
```bash
# Get signals
curl https://abc123.execute-api.us-east-1.amazonaws.com/prod/signals

# Create signal
curl -X POST https://abc123.execute-api.us-east-1.amazonaws.com/prod/signals \
  -H "Content-Type: application/json" \
  -d '{"signal_group":"custom","signal_name":"test","data_type":"float"}'

# Generate OEM transform
curl -X POST https://abc123.execute-api.us-east-1.amazonaws.com/prod/generate-oem-transform \
  -H "Content-Type: application/json" \
  -d '{"oem_name":"OEM1","sample_data":{...}}'
```
