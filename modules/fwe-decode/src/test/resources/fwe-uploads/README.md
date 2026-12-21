# FWE upload fixtures

`staging-2026-12-01T19.jsonl`: 505 FleetWise Edge uploads, one JSON object per line, in the shape the IoT rule
`fw_{stage}_iot_msk_rule` puts on `fw-telemetry-raw`: `data` (base64 `VehicleData` protobuf), `vehicleId` (VIN, IoT
topic segment 4) and `ts` (the rule's `timestamp()`, epoch ms).

Source: the CMS staging raw-telemetry backup for 2026-12-01 19:00-20:00Z, three simulated FWE agents (Meridian demo
fleet cars, simulated CAN). Two campaigns (`cms-live-vehicle-signals`, `cms-fleet-gps-10s`), decoder manifest
`cms-fleet-v3`, one sample per signal per upload, 18-30 samples per upload.

Sanitized before commit (spec `2026-12-01-fwe-every-sample-stored`):
- VINs replaced with `TESTFWE0000000001` to `TESTFWE0000000003` in `vehicleId`. The protobuf carries no VIN (checked
  byte-for-byte); its only strings are the campaign and manifest sync IDs above.
- Signal values (including positions) are the simulator's output; nothing from a real vehicle.
- `scripts/lib/secret-scan.py --config .publish-secrets-scan.yml` reports the file clean.

Used by the shared decoder's golden tests: decoding every line must give the same records `FWTelemetryProcessor`
gives today, and every sample's `sample_time` = `collection_event_time_ms_epoch + relative_time_ms`.

`cms-fleet-v3-signal-names.json`: signal ID to VSS name for decoder manifest `cms-fleet-v3`, read from the CMS staging
decoder-manifest table on 2026-12-01. Generic VSS names only. The lake writer's fixture test uses it so the
`location_samples` split (latitude and longitude, 1,010 of the 11,727 samples) is exercised.
