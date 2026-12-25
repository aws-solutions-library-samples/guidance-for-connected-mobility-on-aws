"""
Data Processing API
Unified Lambda handler for:
- Signal Catalog CRUD
- Transform Manifest management
- Data Source configuration
- OEM transform generation
"""

import json
import logging
import math
import re
import uuid
import boto3
import os
from datetime import datetime, timezone
from decimal import Decimal

import campaign_names
import campaign_schedule
import campaign_scripts
import campaign_validation

# AWS clients
dynamodb = boto3.resource('dynamodb')
s3 = boto3.client('s3')

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Environment variables
SIGNAL_CATALOG_TABLE = os.environ['SIGNAL_CATALOG_TABLE']
DATA_SOURCE_CONFIGS_TABLE = os.environ['DATA_SOURCE_CONFIGS_TABLE']
MANIFESTS_BUCKET = os.environ['MANIFESTS_BUCKET']

# LKS table names — set unconditionally by the CDK stack (data_processing_stack.py).
# Using .get() so the Lambda can still import and serve non-LKS routes when these
# are absent (e.g. during unit tests that don't set them).
_STATE_TEMPLATES_TABLE_NAME = os.environ.get('STATE_TEMPLATES_TABLE', '')
_LKS_VEHICLE_STATE_TABLE_NAME = os.environ.get('LKS_VEHICLE_STATE_TABLE', '')
# Settings from lks.json passed as a JSON blob by the CDK stack.
# Falls back to an empty dict; callers that need a setting must guard against KeyError.
_LKS_SETTINGS: dict = json.loads(os.environ.get('LKS_SETTINGS_JSON', '{}'))

# Tables
signal_catalog_table = dynamodb.Table(SIGNAL_CATALOG_TABLE)
data_source_configs_table = dynamodb.Table(DATA_SOURCE_CONFIGS_TABLE)

# LKS tables — None when env vars are absent.
_state_templates_ddb = (
    dynamodb.Table(_STATE_TEMPLATES_TABLE_NAME) if _STATE_TEMPLATES_TABLE_NAME else None
)
_lks_vehicle_state_ddb = (
    dynamodb.Table(_LKS_VEHICLE_STATE_TABLE_NAME) if _LKS_VEHICLE_STATE_TABLE_NAME else None
)


def handler(event, context):
    """Main Lambda handler - routes to appropriate function"""
    
    http_method = event.get('httpMethod', 'GET')
    path = event.get('path', '')
    
    try:
        # ===================================================================
        # State Template Endpoints (FWE LKS). First, because a template name is a
        # path segment: /state-templates/signals or /state-templates/campaigns would
        # otherwise match the '/signals' or '/campaigns' branches below.
        # ===================================================================
        if '/state-templates' in path:
            return _handle_state_templates(event)

        # ===================================================================
        # Vehicle Model Manifest Endpoints (FleetWise-compatible)
        # Must be before /decoder-manifests because both contain '-manifests'.
        # ===================================================================
        elif '/model-manifests' in path:
            if http_method == 'GET':
                return get_model_manifests(event)
            # Every other method writes (or is unknown): platform-admin only, checked before any table access, the
            # same rule as /decoder-manifests (issues/2026-12-10-model-manifest-writes-no-authz).
            try:
                _require_model_manifest_write(event)
            except _Unauthorized:
                return response(403, {'error': 'Forbidden'})
            if http_method == 'POST':
                return create_model_manifest(event)
            elif http_method == 'PUT':
                return update_model_manifest(event)
            elif http_method == 'DELETE':
                return delete_model_manifest(event)
            return response(405, {'error': f'Method {http_method} not allowed on /model-manifests'})

        # ===================================================================
        # Decoder Manifest Endpoints (FleetWise-compatible) — must be before /signals
        # ===================================================================
        elif '/decoder-manifests' in path:
            if http_method == 'GET':
                return get_decoder_manifests(event)
            # Every other method writes (or is unknown): platform-admin only, checked before any table access
            # (issues/2026-12-08-decoder-manifest-writes-no-authz).
            try:
                _require_decoder_manifest_write(event)
            except _Unauthorized:
                return response(403, {'error': 'Forbidden'})
            if http_method == 'POST':
                return create_decoder_manifest(event)
            elif http_method == 'PUT':
                return update_decoder_manifest(event)
            elif http_method == 'DELETE':
                return delete_decoder_manifest(event)
            return response(405, {'error': f'Method {http_method} not allowed on /decoder-manifests'})

        # ===================================================================
        # Signal Catalog Endpoints
        # ===================================================================
        elif '/signals' in path:
            if http_method == 'GET':
                return get_signals(event)
            # Every other method writes the platform-wide catalog (issue
            # 2026-12-07-signals-writes-no-access-check); checked before any table call.
            try:
                _require_signal_catalog_write(event)
            except _Unauthorized:
                return response(403, {'error': 'Forbidden'})
            if http_method == 'POST':
                return create_signal(event)
            elif http_method == 'PUT':
                return update_signal(event)
            elif http_method == 'DELETE':
                return delete_signal(event)
            else:
                return response(405, {'error': f'Method {http_method} not allowed on /signals'})
        
        # ===================================================================
        # Transform Manifest Endpoints
        # ===================================================================
        elif '/manifests' in path:
            if http_method == 'GET':
                return get_manifests(event)
            elif http_method == 'POST':
                return upload_manifest(event)
            elif http_method == 'PUT':
                return update_manifest(event)
            elif http_method == 'DELETE':
                return delete_manifest(event)
        
        # ===================================================================
        # Data Source Configuration Endpoints
        # ===================================================================
        elif '/data-sources' in path:
            if http_method == 'GET':
                return get_data_sources(event)
            elif http_method == 'POST':
                return create_data_source(event)
            elif http_method == 'PUT':
                return update_data_source(event)
            elif http_method == 'DELETE':
                return delete_data_source(event)
        
        # ===================================================================
        # Campaign Management Endpoints
        # ===================================================================
        elif '/campaigns' in path:
            try:
                _require_campaign_access(event)
            except _Unauthorized:
                return response(403, {'error': 'Forbidden'})
            if '/assign' in path and http_method == 'POST':
                return assign_campaign(event)
            elif '/assign' in path and http_method == 'DELETE':
                return unassign_campaign(event)
            elif '/collection-scheme' in path and http_method == 'GET':
                try:
                    return get_collection_scheme(event)
                except _Unauthorized:
                    return response(403, {'error': 'Forbidden'})
            elif '/agent-features' in path and http_method == 'GET':
                return get_agent_features(event)
            elif http_method == 'GET':
                try:
                    return get_campaigns(event)
                except _Unauthorized:
                    return response(403, {'error': 'Forbidden'})
            elif '/validate' in path and http_method == 'POST':
                return validate_campaign(event)
            elif '/estimate' in path and http_method == 'POST':
                return estimate_campaign(event)
            elif http_method == 'POST':
                return create_campaign(event)
            elif http_method == 'PUT':
                return update_campaign(event)
            elif http_method == 'DELETE':
                return delete_campaign(event)
            else:
                return response(405, {'error': f'Method {http_method} not allowed on /campaigns'})

        # ===================================================================
        # OEM Transform Generator
        # ===================================================================
        elif '/generate-oem-transform' in path:
            if http_method == 'POST':
                return generate_oem_transform(event)
        
        # ===================================================================
        # Manifest Validator
        # ===================================================================
        elif '/validate-manifest' in path:
            if http_method == 'POST':
                return validate_manifest(event)


        else:
            return response(404, {'error': 'Not found'})
    
    except Exception as e:
        # Log the full error server-side (includes account id, role ARN on ClientError)
        # but return a generic message to the caller so AWS identifiers are not
        # reflected in the response body (decisions.md § "FGS2.2: generic 500 body").
        correlation_id = str(uuid.uuid4())
        logger.exception("Unhandled error (correlation_id=%s): %s", correlation_id, e)
        return response(500, {'error': 'internal error', 'correlationId': correlation_id})


# ===========================================================================
# Signal Catalog Operations
# ===========================================================================

def _require_signal_catalog_write(event: dict) -> None:
    """Refuse a /signals write unless the caller is ``platform-admin`` or ``connected-services``.

    Same rule as the neighbouring write routes (``/campaigns``, ``/state-templates``): the group gate
    ``_require_campaign_access`` (write groups, a ``sub`` claim), then the owner rule of
    ``_check_campaign_ownership``, under which a fleet operator may write only rows owned by one of its
    fleets and is refused on a row with no owner. Catalog rows have no owner: they are platform-wide, read by
    every fleet's campaign pickers and labels, so only admin and OEM callers may create, edit or deprecate
    them. Raises ``_Unauthorized``.
    """
    _require_campaign_access(event)
    if _caller_fleet_id(event) is not _CALLER_FLEET_UNRESTRICTED:  # raises for an unresolvable fleet operator
        raise _Unauthorized('signal catalog rows are platform-wide; fleet operators may not write them')


def get_signals(event):
    """Get signals - optionally filter by group or status"""
    params = event.get('queryStringParameters') or {}
    signal_group = params.get('group')
    status = params.get('status', 'active')
    
    if signal_group:
        # Query specific group
        result = signal_catalog_table.query(
            KeyConditionExpression='signal_group = :group',
            ExpressionAttributeValues={':group': signal_group}
        )
    elif status:
        # Query by status using GSI
        result = signal_catalog_table.query(
            IndexName='status-index',
            KeyConditionExpression='#status = :status',
            ExpressionAttributeNames={'#status': 'status'},
            ExpressionAttributeValues={':status': status}
        )
    else:
        # Scan all
        result = signal_catalog_table.scan()
    
    return response(200, {
        'signals': decimal_to_float(result['Items']),
        'count': len(result['Items'])
    })


def create_signal(event):
    """Create custom signal"""
    body = json.loads(event['body'])
    
    item = {
        'signal_group': body['signal_group'],
        'signal_name': body['signal_name'],
        'data_type': body['data_type'],
        'description': body.get('description', ''),
        'status': 'active',
        'source': 'custom',
        'created_at': datetime.now(timezone.utc).isoformat(),
        'updated_at': datetime.now(timezone.utc).isoformat()
    }
    
    # Optional fields
    for field in ['unit', 'min_value', 'max_value', 'required', 'example_value']:
        if field in body:
            item[field] = body[field]
    
    signal_catalog_table.put_item(Item=item)
    
    return response(201, {'success': True, 'signal': item})


def update_signal(event):
    """Update signal definition"""
    body = json.loads(event['body'])
    signal_group = body['signal_group']
    signal_name = body['signal_name']
    
    # Build update expression
    update_expr = 'SET updated_at = :ts'
    expr_values = {':ts': datetime.now(timezone.utc).isoformat()}
    
    for field in ['description', 'unit', 'min_value', 'max_value', 'status']:
        if field in body:
            update_expr += f', {field} = :{field}'
            expr_values[f':{field}'] = body[field]
    
    signal_catalog_table.update_item(
        Key={'signal_group': signal_group, 'signal_name': signal_name},
        UpdateExpression=update_expr,
        ExpressionAttributeValues=expr_values
    )
    
    return response(200, {'success': True})


def delete_signal(event):
    """Soft delete signal (mark as deprecated)"""
    body = json.loads(event['body'])
    
    signal_catalog_table.update_item(
        Key={
            'signal_group': body['signal_group'],
            'signal_name': body['signal_name']
        },
        UpdateExpression='SET #status = :status, updated_at = :ts',
        ExpressionAttributeNames={'#status': 'status'},
        ExpressionAttributeValues={
            ':status': 'deprecated',
            ':ts': datetime.now(timezone.utc).isoformat()
        }
    )
    
    return response(200, {'success': True})


# ===========================================================================
# Transform Manifest Operations
# ===========================================================================

def get_manifests(event):
    """List all transform manifests in S3"""
    result = s3.list_objects_v2(
        Bucket=MANIFESTS_BUCKET,
        Prefix='manifests/'
    )
    
    manifests = []
    for obj in result.get('Contents', []):
        key = obj['Key']
        if key.endswith('.json'):
            manifests.append({
                'key': key,
                'name': key.split('/')[-1],
                'size': obj['Size'],
                'last_modified': obj['LastModified'].isoformat()
            })
    
    return response(200, {'manifests': manifests})


def upload_manifest(event):
    """Upload new transform manifest"""
    body = json.loads(event['body'])
    manifest_name = body['name']
    manifest_content = body['manifest']
    
    # Validate manifest structure
    validation = validate_manifest_structure(manifest_content)
    if not validation['valid']:
        return response(400, {'error': 'Invalid manifest', 'details': validation['errors']})
    
    # Upload to S3
    key = f"manifests/{manifest_name}"
    s3.put_object(
        Bucket=MANIFESTS_BUCKET,
        Key=key,
        Body=json.dumps(manifest_content, indent=2),
        ContentType='application/json'
    )
    
    return response(201, {
        'success': True,
        's3_path': f's3://{MANIFESTS_BUCKET}/{key}'
    })


def update_manifest(event):
    """Update existing manifest"""
    return upload_manifest(event)  # Same operation


def delete_manifest(event):
    """Delete manifest from S3"""
    params = event.get('queryStringParameters') or {}
    manifest_name = params.get('name')
    
    if not manifest_name:
        return response(400, {'error': 'Missing manifest name'})
    
    s3.delete_object(
        Bucket=MANIFESTS_BUCKET,
        Key=f'manifests/{manifest_name}'
    )
    
    return response(200, {'success': True})


# ===========================================================================
# Data Source Configuration Operations
# ===========================================================================

def get_data_sources(event):
    """Get all data source configurations"""
    params = event.get('queryStringParameters') or {}
    source_type = params.get('type')
    
    if source_type:
        result = data_source_configs_table.query(
            IndexName='source-type-index',
            KeyConditionExpression='source_type = :type',
            ExpressionAttributeValues={':type': source_type}
        )
    else:
        result = data_source_configs_table.scan()
    
    return response(200, {
        'data_sources': decimal_to_float(result['Items']),
        'count': len(result['Items'])
    })


def create_data_source(event):
    """Register new data source"""
    body = json.loads(event['body'])
    
    item = {
        'source_id': body['source_id'],
        'source_type': body['source_type'],  # iot_core, fleetwise, oem
        'source_name': body.get('source_name', body['source_id']),
        'kafka_topic': body['kafka_topic'],
        'manifest_s3_path': body['manifest_s3_path'],
        'status': 'active',
        'created_at': datetime.now(timezone.utc).isoformat(),
        'updated_at': datetime.now(timezone.utc).isoformat()
    }
    
    # Optional fields
    if 'config' in body:
        item['config'] = body['config']
    
    data_source_configs_table.put_item(Item=item)
    
    return response(201, {'success': True, 'data_source': item})


def update_data_source(event):
    """Update data source configuration"""
    body = json.loads(event['body'])
    source_id = body['source_id']
    
    update_expr = 'SET updated_at = :ts'
    expr_values = {':ts': datetime.now(timezone.utc).isoformat()}
    
    for field in ['source_name', 'kafka_topic', 'manifest_s3_path', 'status', 'config']:
        if field in body:
            update_expr += f', {field} = :{field}'
            expr_values[f':{field}'] = body[field]
    
    data_source_configs_table.update_item(
        Key={'source_id': source_id},
        UpdateExpression=update_expr,
        ExpressionAttributeValues=expr_values
    )
    
    return response(200, {'success': True})


def delete_data_source(event):
    """Delete data source configuration"""
    params = event.get('queryStringParameters') or {}
    source_id = params.get('source_id')
    
    if not source_id:
        return response(400, {'error': 'Missing source_id'})
    
    data_source_configs_table.delete_item(Key={'source_id': source_id})
    
    return response(200, {'success': True})


# ===========================================================================
# OEM Transform Generator
# ===========================================================================

def generate_oem_transform(event):
    """Generate OEM transform manifest from sample data.
    
    Validates that all cms_field values match json_field entries in the signal catalog,
    ensuring OEM data normalizes to the same canonical format as FWE and Direct paths.
    """
    body = json.loads(event['body'])
    
    oem_name = body['oem_name']
    sample_data = body['sample_data']  # Sample JSON from OEM API
    field_mappings = body.get('field_mappings', [])  # User-provided mappings
    
    # Load valid json_field values from signal catalog
    valid_fields = set()
    try:
        catalog_resp = signal_catalog_table.scan(
            ProjectionExpression='json_field',
            FilterExpression='attribute_exists(json_field)'
        )
        for item in catalog_resp.get('Items', []):
            if 'json_field' in item:
                valid_fields.add(item['json_field'])
    except Exception as e:
        # Non-fatal — proceed without validation
        pass
    
    # Auto-detect fields if not provided
    if not field_mappings:
        field_mappings = auto_detect_mappings(sample_data, valid_fields)
    
    # Validate cms_field values against signal catalog
    validation_warnings = []
    for mapping in field_mappings:
        cms_field = mapping.get('cms_field', mapping.get('cms_signal', ''))
        if valid_fields and cms_field not in valid_fields:
            validation_warnings.append(
                f"'{cms_field}' not found in signal catalog. "
                f"Valid fields include: {', '.join(sorted(list(valid_fields)[:10]))}"
            )
    
    # Generate manifest
    manifest = {
        'manifest_version': '1.0.0',
        'transform_type': 'cloud_to_cloud',
        'source_name': oem_name,
        'source_format': 'json',
        'description': f'Auto-generated transform for {oem_name}',
        'signal_mappings': field_mappings,
        'static_fields': {
            'data_source': 'oem',
            'auto_registered': False
        },
        'validation': {
            'required_fields': ['vehicleId', 'timestamp', 'speed']
        },
        'metadata': {
            'created_at': datetime.now(timezone.utc).isoformat(),
            'generated': True
        }
    }
    
    return response(200, {
        'success': True,
        'manifest': manifest,
        'detected_fields': len(field_mappings),
        'validation_warnings': validation_warnings,
        'valid_catalog_fields': sorted(list(valid_fields)) if valid_fields else []
    })


def auto_detect_mappings(sample_data, valid_catalog_fields=None):
    """Auto-detect field mappings from sample OEM data.
    
    Maps OEM fields to signal catalog json_field names (not abbreviations).
    These must match what FWTelemetryProcessor and SimulatorPreprocessor produce.
    """
    mappings = []
    
    # OEM field patterns → signal catalog json_field
    # json_field values come from cms-{stage}-signal-catalog DynamoDB table
    patterns = {
        'speed': ['speed', 'velocity', 'speed_kmh', 'speed_mph', 'vehicle_speed'],
        'lat': ['lat', 'latitude', 'gps.lat', 'location.lat', 'location.latitude'],
        'lng': ['lon', 'lng', 'longitude', 'gps.lon', 'location.lon', 'location.longitude'],
        'heading': ['heading', 'bearing', 'course', 'direction'],
        'odometer': ['odometer', 'mileage', 'total_distance', 'odo'],
        'engineRPM': ['rpm', 'engine_rpm', 'engine_speed', 'engineRPM'],
        'engineTemp': ['engine_temp', 'coolant_temp', 'engineTemp', 'engine_temperature'],
        'fuelLevel': ['fuel', 'fuel_level', 'fuelLevel', 'fuel_percent'],
        'batteryVoltage': ['battery', 'battery_voltage', 'batteryVoltage', 'batt_v'],
        'ignitionOn': ['ignition', 'ignition_status', 'ignitionOn', 'engine_on'],
        'tire_fl': ['tire_fl', 'tire_pressure_fl', 'front_left_tire'],
        'tire_fr': ['tire_fr', 'tire_pressure_fr', 'front_right_tire'],
        'tire_rl': ['tire_rl', 'tire_pressure_rl', 'rear_left_tire'],
        'tire_rr': ['tire_rr', 'tire_pressure_rr', 'rear_right_tire'],
        'seatbeltStatus': ['seatbelt', 'seatbelt_status', 'seatbeltStatus'],
    }
    
    # If we have catalog fields, only map to known fields
    if valid_catalog_fields:
        patterns = {k: v for k, v in patterns.items() if k in valid_catalog_fields}
    
    matched = set()
    
    def find_field(data, prefix=''):
        """Recursively search for field in nested JSON"""
        if not isinstance(data, dict):
            return
        for key, value in data.items():
            full_key = f'{prefix}.{key}' if prefix else key
            
            for cms_field, pattern_list in patterns.items():
                if cms_field in matched:
                    continue
                if key.lower() in [p.lower() for p in pattern_list] or full_key.lower() in [p.lower() for p in pattern_list]:
                    mappings.append({
                        'source_signal': key.upper(),
                        'cms_field': cms_field,
                        'source_path': full_key,
                        'data_type': 'boolean' if isinstance(value, bool) else 'string' if isinstance(value, str) else 'float',
                        'unit_conversion': None
                    })
                    matched.add(cms_field)
            
            if isinstance(value, dict):
                find_field(value, full_key)
    
    find_field(sample_data)
    return mappings


# ===========================================================================
# Manifest Validator
# ===========================================================================

def validate_manifest(event):
    """Validate transform manifest structure"""
    body = json.loads(event['body'])
    manifest = body['manifest']
    
    validation = validate_manifest_structure(manifest)
    
    return response(200 if validation['valid'] else 400, validation)


def validate_manifest_structure(manifest):
    """Validate manifest against schema"""
    errors = []
    
    # Required fields
    required = ['manifest_version', 'transform_type', 'source_name', 'signal_mappings']
    for field in required:
        if field not in manifest:
            errors.append(f'Missing required field: {field}')
    
    # Validate signal mappings
    if 'signal_mappings' in manifest:
        for i, mapping in enumerate(manifest['signal_mappings']):
            if 'cms_signal' not in mapping:
                errors.append(f'Mapping {i}: missing cms_signal')
            if 'source_path' not in mapping:
                errors.append(f'Mapping {i}: missing source_path')
    
    return {
        'valid': len(errors) == 0,
        'errors': errors
    }


# ===========================================================================
# Utility Functions
# ===========================================================================

def response(status_code, body):
    """Format API Gateway response"""
    return {
        'statusCode': status_code,
        'headers': {
            'Content-Type': 'application/json',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET,POST,PUT,DELETE,OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type'
        },
        'body': json.dumps(body, default=str)
    }


def decimal_to_float(obj):
    """Convert Decimal to float for JSON serialization"""
    if isinstance(obj, list):
        return [decimal_to_float(item) for item in obj]
    elif isinstance(obj, dict):
        return {key: decimal_to_float(value) for key, value in obj.items()}
    elif isinstance(obj, Decimal):
        return float(obj)
    return obj


def float_to_decimal(obj):
    """Convert float to Decimal for DynamoDB writes"""
    if isinstance(obj, list):
        return [float_to_decimal(item) for item in obj]
    elif isinstance(obj, dict):
        return {key: float_to_decimal(value) for key, value in obj.items()}
    elif isinstance(obj, float):
        return Decimal(str(obj))
    return obj


# ===========================================================================
# Decoder Manifest Operations (FleetWise-compatible)
# ===========================================================================

DECODER_TABLE = os.environ.get('DECODER_MANIFEST_TABLE', 'cms-prod-decoder-manifest')
decoder_table = dynamodb.Table(DECODER_TABLE)


class _ValidationRefusal(Exception):
    """Raised by _campaign_signal_sets when the manifest cannot be validated (D6)."""


def _campaign_signal_sets(decoder_manifest_id: str):
    """Return (catalog_ids, manifest_ids, string_signal_ids) for campaign signal validation.

    ``catalog_ids``       — frozenset of int IDs from a full paginated scan of
                            ``signal_catalog_table``; rows with no ``signal_id``
                            attribute are skipped; IDs stored as N or S are both
                            accepted.
    ``manifest_ids``      — frozenset of int IDs from the MANIFEST snapshot that
                            the CURRENT_BUILD pointer on the named manifest references.
    ``string_signal_ids`` — frozenset of int IDs from the MANIFEST snapshot's
                            ``stringSignalIds`` attribute (missing = empty).

    Raises ``_ValidationRefusal`` when:
    * ``decoder_manifest_id`` contains '@' (the sync-ID separator).
    * The manifest has no ``CURRENT_BUILD`` item (not yet built / metadata-only).
    * The snapshot has no ``MANIFEST`` item.
    """
    if '@' in decoder_manifest_id:
        raise _ValidationRefusal(
            f"decoderManifestId must not contain '@'"
        )

    # --- catalog IDs: paginated scan -----------------------------------------
    catalog_ids: set = set()
    scan_kwargs: dict = {'ProjectionExpression': 'signal_id'}
    while True:
        resp = signal_catalog_table.scan(**scan_kwargs)
        for it in resp.get('Items', []):
            raw = it.get('signal_id')
            if raw is None:
                continue
            try:
                catalog_ids.add(int(raw))
            except (ValueError, TypeError):
                continue
        last_key = resp.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key

    # --- manifest IDs: CURRENT_BUILD → MANIFEST snapshot ----------------------
    pk = f'DECODER#{decoder_manifest_id}#1'
    build_resp = decoder_table.get_item(Key={'pk': pk, 'sk': 'CURRENT_BUILD'})
    build_item = build_resp.get('Item')
    if not build_item:
        raise _ValidationRefusal(
            f"decoder manifest {decoder_manifest_id} has no built binary CMS can send to cars"
        )
    sync_id = build_item.get('syncId')
    if not sync_id:
        raise _ValidationRefusal(
            f"decoder manifest {decoder_manifest_id} has no built binary CMS can send to cars"
        )

    manifest_pk = f'DECODER#{sync_id}#1'
    manifest_resp = decoder_table.get_item(Key={'pk': manifest_pk, 'sk': 'MANIFEST'})
    manifest_item = manifest_resp.get('Item')
    if not manifest_item:
        raise _ValidationRefusal(
            f"decoder manifest {decoder_manifest_id} has no built binary CMS can send to cars"
        )

    manifest_ids: set = set()
    for sid in manifest_item.get('signalIds', []):
        try:
            manifest_ids.add(int(sid))
        except (ValueError, TypeError):
            continue

    string_signal_ids: set = set()
    raw_sids = manifest_item.get('stringSignalIds', [])
    if not isinstance(raw_sids, list):
        raise _ValidationRefusal(
            f"decoder manifest stringSignalIds must be a list; "
            f"got {type(raw_sids).__name__} (fail closed)"
        )
    for sid in raw_sids:
        try:
            string_signal_ids.add(int(sid))
        except (ValueError, TypeError):
            raise _ValidationRefusal(
                f"decoder manifest stringSignalIds: entry {str(sid)[:64]!r} "
                "is not a valid integer — refusing to let a STRING signal be "
                "treated as numeric (fail closed)"
            )

    return frozenset(catalog_ids), frozenset(manifest_ids), frozenset(string_signal_ids)


MODEL_MANIFEST_TABLE = os.environ.get('MODEL_MANIFEST_TABLE', 'cms-prod-model-manifest')
model_manifest_table = dynamodb.Table(MODEL_MANIFEST_TABLE)


# --- 2c Group 5: per-model manifests for campaign writes (interfaces.md "Group 5") ---------------------------------
import campaign_manifests  # noqa: E402


def _catalog_signal_ids() -> frozenset:
    """Every signal ID in the signal catalog (paginated; rows without ``signal_id`` or with junk are skipped)."""
    ids: set = set()
    scan_kwargs: dict = {'ProjectionExpression': 'signal_id'}
    while True:
        resp = signal_catalog_table.scan(**scan_kwargs)
        for it in resp.get('Items', []):
            raw = it.get('signal_id')
            if raw is None:
                continue
            try:
                ids.add(int(raw))
            except (ValueError, TypeError):
                continue
        last_key = resp.get('LastEvaluatedKey')
        if not last_key:
            return frozenset(ids)
        scan_kwargs['ExclusiveStartKey'] = last_key


def _manifest_context():
    """Published manifests and models for this request (raises ``campaign_manifests.ManifestRefusal``)."""
    return campaign_manifests.load_manifest_context(decoder_table, model_manifest_table)


def _manifest_refusal_response(exc):
    """400 for a ``ManifestRefusal``, in the routes' usual ``error`` + ``errors`` shape."""
    return response(400, {'error': str(exc), 'errors': [{'code': exc.code, 'message': str(exc)}]})


FLEETS_TABLE = os.environ.get('FLEETS_TABLE_NAME', '')
_fleets_table = dynamodb.Table(FLEETS_TABLE) if FLEETS_TABLE else None


def _compute_vehicle_count(fleet_ids: list) -> int:
    """Sum vehicleCount across fleet rows for the given fleet IDs."""
    if not fleet_ids or not _fleets_table:
        return 0
    total = 0
    for fid in fleet_ids:
        try:
            resp = _fleets_table.get_item(Key={'fleetId': fid})
            total += int(resp.get('Item', {}).get('vehicleCount', 0))
        except Exception:
            pass
    return total


def get_decoder_manifests(event):
    """List decoder manifests, get signals, or get network interfaces"""
    path = event.get('path', '')
    params = event.get('queryStringParameters') or {}
    name = params.get('name')

    # /decoder-manifests/signals?name=X
    if '/signals' in path and name:
        pk = f'DECODER#{name}#1'
        include_payload = params.get('include_payload', 'false') == 'true'
        resp = decoder_table.query(
            KeyConditionExpression='pk = :pk AND begins_with(sk, :prefix)',
            ExpressionAttributeValues={':pk': pk, ':prefix': 'SIGNAL_DECODER#'}
        )
        signals = []
        for item in resp['Items']:
            sig = {
                'fullyQualifiedName': item['fullyQualifiedName'],
                'signalDecoderType': item.get('signalDecoderType', 'CAN_SIGNAL_DECODER'),
                'interfaceId': item.get('interfaceId', '1'),
                'signalDecoderPayloadType': item.get('signalDecoderPayloadType', 'JSON'),
                'hasPayload': 'signalDecoderPayload' in item,
            }
            if include_payload and 'signalDecoderPayload' in item:
                payload = item['signalDecoderPayload']
                # Handle both JSON dict and legacy compressed payloads
                if isinstance(payload, dict):
                    sig['signalDecoderPayload'] = decimal_to_float(payload)
                elif isinstance(payload, str):
                    try:
                        sig['signalDecoderPayload'] = json.loads(payload)
                    except (json.JSONDecodeError, ValueError):
                        sig['signalDecoderPayload'] = payload
                else:
                    sig['signalDecoderPayload'] = payload
            signals.append(sig)
        return response(200, {'signals': signals, 'count': len(signals)})

    # /decoder-manifests/network-interfaces?name=X
    if '/network-interfaces' in path and name:
        pk = f'DECODER#{name}#1'
        resp = decoder_table.query(
            KeyConditionExpression='pk = :pk AND begins_with(sk, :prefix)',
            ExpressionAttributeValues={':pk': pk, ':prefix': 'NETWORK_INTERFACE#'}
        )
        return response(200, {'networkInterfaces': decimal_to_float(resp['Items']), 'count': len(resp['Items'])})

    # /decoder-manifests?name=X — get specific manifest with all data
    if name:
        pk = f'DECODER#{name}#1'
        meta_resp = decoder_table.get_item(Key={'pk': pk, 'sk': f'DECODER#{name}'})
        if 'Item' not in meta_resp:
            return response(404, {'error': f'Decoder manifest {name} not found'})

        signals_resp = decoder_table.query(
            KeyConditionExpression='pk = :pk AND begins_with(sk, :prefix)',
            ExpressionAttributeValues={':pk': pk, ':prefix': 'SIGNAL_DECODER#'}
        )
        return response(200, {
            'decoderManifest': decimal_to_float(meta_resp['Item']),
            'signalDecoders': decimal_to_float(signals_resp['Items']),
            'signalCount': len(signals_resp['Items'])
        })

    # /decoder-manifests — list all. Every page is read (2c T5.0, review g2 W9): the filter keeps only the
    # DECODER#<name> metadata items, so a page can hold none of them once the table carries per-model
    # SIGNAL_DECODER# rows, and a one-page read silently drops manifests.
    items = _all_pages(
        decoder_table.scan,
        FilterExpression='begins_with(sk, :prefix)',
        ExpressionAttributeValues={':prefix': 'DECODER#'},
        ProjectionExpression='decoderManifestName, decoderManifestVersion, #s, description, createTimestamp, modelName',
        ExpressionAttributeNames={'#s': 'status'}
    )
    # RETIRED records stay in the table (spec D9 keeps their rows) but are listed only on request (D6).
    if params.get('includeRetired') != 'true':
        items = [i for i in items if i.get('status') != 'RETIRED']
    return response(200, {'decoderManifests': decimal_to_float(items), 'count': len(items)})


# ---------------------------------------------------------------------------
# Model / decoder-manifest write rules (spec 2026-12-07-retire-cms-fleet-model D6). Copies of the pure helpers in
# deployment/scripts/_lib/model_check.py (this Lambda can't import deployment scripts).
# ---------------------------------------------------------------------------

_POWERTRAINS = frozenset({'EV', 'HYBRID', 'ICE_GASOLINE', 'ICE_DIESEL'})
_MODEL_STATUSES = frozenset({'DRAFT', 'ACTIVE', 'RETIRED'})
_REF_MAX_LEN = 128
_RETIRE_PATH = ('move its cars to another model with deployment/scripts/retire_model.py, '
                'which retires the model once no car names it')


def _refusal(status, code, message):
    return response(status, {'error': message, 'code': code})


def _is_conditional_failure(exc) -> bool:
    return getattr(exc, 'response', {}).get('Error', {}).get('Code') == 'ConditionalCheckFailedException'


def _ref_problem(ref):
    """Why ``ref`` can't be a model's decoderManifestRef, or None when it can."""
    if not isinstance(ref, str) or not ref.strip():
        return 'decoderManifestRef is required (a decoder manifest name)'
    if len(ref) > _REF_MAX_LEN:
        return f'decoderManifestRef is longer than {_REF_MAX_LEN} characters'
    if '@' in ref:
        return 'decoderManifestRef must be a decoder manifest name, not a sync ID (no "@")'
    return None


def _model_version_key(item: dict):
    """Integer versions rank above lexical ones (model_check._version_key)."""
    v = item.get('modelManifestVersion', '0')
    try:
        return (1, int(v))
    except (ValueError, TypeError):
        return (0, str(v))


def _model_rows(name: str) -> list:
    """Every row of one model (``sk = MODEL#<name>``), over all Scan pages."""
    return _all_pages(model_manifest_table.scan, FilterExpression='sk = :sk',
                      ExpressionAttributeValues={':sk': f'MODEL#{name}'}, ConsistentRead=True)


def _highest_active(rows: list):
    active = [r for r in rows if r.get('status') == 'ACTIVE']
    return max(active, key=_model_version_key) if active else None


def _published_pointer(ref: str):
    """The usable ``CURRENT_BUILD`` pointer of ``DECODER#<ref>#1``, else None (model_check.published_pointer)."""
    item = decoder_table.get_item(Key={'pk': f'DECODER#{ref}#1', 'sk': 'CURRENT_BUILD'},
                                  ConsistentRead=True).get('Item')
    if not item:
        return None
    sync_id, s3_key = item.get('syncId'), item.get('s3Key')
    if not isinstance(sync_id, str) or '@' not in sync_id or sync_id.rsplit('@', 1)[0] != ref:
        return None
    if not isinstance(s3_key, str) or not s3_key.strip():
        return None
    return item


def _activation_refusal(name: str, version: str, ref: str, rows: list):
    """A refusal response when version ``version`` of ``name`` may not be ACTIVE on ``ref``, else None.

    ``ref`` needs a usable published pointer, and must equal the ref of the model's current highest ACTIVE version
    (other than this row) so an ACTIVE model's cars never change decoder manifest by API.
    """
    current = _highest_active([r for r in rows if str(r.get('modelManifestVersion')) != str(version)])
    if current is not None and current.get('decoderManifestRef') != ref:
        return _refusal(409, 'MODEL_REF_CHANGE',
                        f"model {name} version {current.get('modelManifestVersion')} is ACTIVE on decoder manifest "
                        f"{current.get('decoderManifestRef')!r}; version {version} can't be ACTIVE on {ref!r}. "
                        f'To change a model\'s decoder manifest, {_RETIRE_PATH}. Nothing was written.')
    if _published_pointer(ref) is None:
        return _refusal(409, 'REF_NOT_PUBLISHED',
                        f'decoder manifest {ref!r} has no published CURRENT_BUILD pointer with an s3Key, so a model '
                        'naming it can\'t be ACTIVE. Publish it with generate_decoder_manifest.py first. '
                        'Nothing was written.')
    return None


def _models_naming(ref: str) -> list:
    """Every ACTIVE or DRAFT model row (any version) whose decoderManifestRef is ``ref``, over all Scan pages."""
    rows = _all_pages(model_manifest_table.scan,
                      FilterExpression='#st IN (:active, :draft) AND decoderManifestRef = :ref',
                      ExpressionAttributeNames={'#st': 'status'},
                      ExpressionAttributeValues={':active': 'ACTIVE', ':draft': 'DRAFT', ':ref': ref},
                      ConsistentRead=True)
    return [r for r in rows if r.get('status') in ('ACTIVE', 'DRAFT') and r.get('decoderManifestRef') == ref]


def _decoder_write_refusal(name: str):
    """Refusal for a PUT/DELETE on decoder manifest ``name``, else None. Reads only."""
    if '@' in name:
        return _refusal(400, 'MANIFEST_NAME_SYNC_ID',
                        f'{name[:256]!r} is a sync-ID snapshot, not a decoder manifest name; snapshots are never '
                        'changed or deleted. Nothing was written.')
    meta = decoder_table.get_item(Key={'pk': f'DECODER#{name}#1', 'sk': f'DECODER#{name}'},
                                  ConsistentRead=True).get('Item') or {}
    if meta.get('status') == 'RETIRED':
        return _refusal(409, 'MANIFEST_RETIRED',
                        f'decoder manifest {name[:256]!r} is RETIRED; its rows are kept as a record. '
                        'Nothing was written.')
    users = _models_naming(name)
    if users:
        named = _names(sorted({f"{u.get('modelManifestName')} v{u.get('modelManifestVersion')} "
                               f"({u.get('status')})" for u in users}))
        return _refusal(409, 'MANIFEST_IN_USE',
                        f'decoder manifest {name[:256]!r} is named by {len(users)} ACTIVE or DRAFT model '
                        f'row(s): {named}. Nothing was written.')
    return None


_DECODER_REFUSAL_LIMIT = 20   # names listed in a refusal body; the count covers the rest


def _non_negative_int(value):
    """``value`` as an int when it is a non-negative integer (a DDB number or a digit string), else None."""
    from decimal import InvalidOperation

    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d != d.to_integral_value() or d < 0:
        return None
    return int(d)


def _catalog_ids_by_vss_path() -> dict:
    """{vss_path: signal_id} from every page of the signal catalog, for decoder-manifest writes.

    Only a non-negative integer ``signal_id`` counts; rows without one are left out. A ``vss_path``
    that two rows give different IDs maps to None, so a write naming it is refused as ambiguous.
    """
    ids: dict = {}
    scan_kwargs: dict = {'ProjectionExpression': 'vss_path, signal_id'}
    while True:
        resp = signal_catalog_table.scan(**scan_kwargs)
        for it in resp.get('Items', []):
            path = it.get('vss_path')
            sid = _non_negative_int(it.get('signal_id'))
            if not isinstance(path, str) or not path or sid is None:
                continue
            if path not in ids:
                ids[path] = sid
            elif ids[path] != sid:
                ids[path] = None
        last_key = resp.get('LastEvaluatedKey')
        if not last_key:
            return ids
        scan_kwargs['ExclusiveStartKey'] = last_key


def _names(items, limit=_DECODER_REFUSAL_LIMIT):
    """Up to ``limit`` names (each cut to 256 chars), plus a "(+N more)" note when there are more."""
    shown = ', '.join(str(f)[:256] for f in items[:limit])
    return shown + (f' (+{len(items) - limit} more)' if len(items) > limit else '')


def _decoder_signal_ids(fqns, requested_ids=None, catalog=None):
    """Return ({fqn: catalog signal_id}, None), or (None, refusal body) when any FQN can't take a catalog ID.

    A decoder row's signal ID comes only from the signal catalog, keyed by ``vss_path``. The request is
    refused when an FQN appears twice, has no catalog row with a usable ID, has catalog rows with
    different IDs, carries its own ``signalId`` (``requested_ids``) that differs from the catalog's, or
    would share one ID with another FQN. The old code wrote each signal's 1-based position in FQN order,
    which could be another catalog signal's ID (issues/2026-12-07-api-decoder-manifest-positional-ids).

    ``catalog`` is a ``_catalog_ids_by_vss_path()`` result the caller already has (one scan per request);
    None scans here.
    """
    requested_ids = requested_ids or {}
    seen, duplicates = set(), []
    for fqn in fqns:
        if fqn in seen and fqn not in duplicates:
            duplicates.append(fqn)
        seen.add(fqn)
    if catalog is None:
        catalog = _catalog_ids_by_vss_path()
    ids, unknown, ambiguous, mismatched = {}, [], [], []
    for fqn in dict.fromkeys(fqns):
        if fqn not in catalog:
            unknown.append(fqn)
        elif catalog[fqn] is None:
            ambiguous.append(fqn)
        elif fqn in requested_ids and _non_negative_int(requested_ids[fqn]) != catalog[fqn]:
            mismatched.append({'fullyQualifiedName': fqn[:256], 'signalId': str(requested_ids[fqn])[:64],
                               'catalogSignalId': catalog[fqn]})
        else:
            ids[fqn] = catalog[fqn]
    by_id: dict = {}
    for fqn, sid in ids.items():
        by_id.setdefault(sid, []).append(fqn)
    shared = [{'signalId': sid, 'fullyQualifiedNames': [f[:256] for f in names[:_DECODER_REFUSAL_LIMIT]]}
              for sid, names in sorted(by_id.items()) if len(names) > 1]
    if not (duplicates or unknown or ambiguous or mismatched or shared):
        return ids, None

    parts = []
    if duplicates:
        parts.append(f'{len(duplicates)} signal(s) appear more than once: {_names(duplicates)}')
    if unknown:
        parts.append(f'{len(unknown)} signal(s) have no signal ID in the signal catalog: {_names(unknown)}. '
                     'Add catalog rows for them first')
    if ambiguous:
        parts.append(f'{len(ambiguous)} signal(s) have catalog rows with different signal IDs: '
                     f'{_names(ambiguous)}. Fix the duplicate catalog rows first')
    if mismatched:
        parts.append(f"{len(mismatched)} signal(s) carry a signalId that differs from the catalog's: "
                     + _names([f"{m['fullyQualifiedName']} ({m['signalId']} vs {m['catalogSignalId']})"
                               for m in mismatched]))
    if shared:
        parts.append(f'{len(shared)} catalog signal ID(s) belong to more than one of these signals: '
                     + _names([f"{s['signalId']} ({', '.join(s['fullyQualifiedNames'])})" for s in shared]))
    return None, {
        'error': '; '.join(parts) + '. Nothing was written.',
        'duplicateSignals': [f[:256] for f in duplicates[:_DECODER_REFUSAL_LIMIT]],
        'unknownSignals': [f[:256] for f in unknown[:_DECODER_REFUSAL_LIMIT]],
        'unknownSignalCount': len(unknown),
        'ambiguousSignals': [f[:256] for f in ambiguous[:_DECODER_REFUSAL_LIMIT]],
        'mismatchedSignals': mismatched[:_DECODER_REFUSAL_LIMIT],
        'sharedSignalIds': shared[:_DECODER_REFUSAL_LIMIT],
    }


# ---------------------------------------------------------------------------
# Decoder-shape validation helpers (called before catalog lookup or any write)
# ---------------------------------------------------------------------------

_VALID_DECODER_TYPES = frozenset(['CAN_SIGNAL_DECODER', 'OBD_SIGNAL', 'CUSTOM_DECODING_SIGNAL'])
_CAN_KNOWN_FIELDS = ('messageId', 'startBit', 'length', 'factor', 'offset', 'isSigned', 'isBigEndian')
_OBD_KNOWN_FIELDS = ('pidResponseLength', 'serviceMode', 'pid', 'startByte', 'byteLength',
                     'bitRightShift', 'bitMaskLength', 'scaling', 'offset', 'isSigned')


def _check_non_neg_int(val, label):
    """Return an error string when *val* is not a non-negative uint32, None when it is valid."""
    if isinstance(val, bool):
        return f'{label} must be a non-negative integer (bool is not accepted)'
    if not isinstance(val, int) or val < 0:
        return f'{label} must be a non-negative integer (got {repr(val)[:64]})'
    if val > 0xFFFFFFFF:
        return f'{label} must be a uint32 (max 4294967295, got {val})'
    return None


def _check_finite_number(val, label):
    """Return an error string when *val* is not a finite number, None when it is valid."""
    if isinstance(val, bool):
        return f'{label} must be a finite number (bool is not accepted)'
    if not isinstance(val, (int, float)):
        return f'{label} must be a finite number (got {type(val).__name__!r})'
    if isinstance(val, float) and not math.isfinite(val):
        return f'{label} must be finite (got {val!r})'
    return None


def _validate_decoder_shape(sd):
    """Return a reason string if the decoder cannot be built, None if it passes all shape checks."""
    raw_type = sd.get('type')
    decoder_type = 'CAN_SIGNAL_DECODER' if raw_type is None else raw_type
    if not isinstance(decoder_type, str) or decoder_type not in _VALID_DECODER_TYPES:
        return (f'type {str(decoder_type)[:64]!r} is not one of CAN_SIGNAL_DECODER, OBD_SIGNAL, '
                f'CUSTOM_DECODING_SIGNAL')
    if 'interfaceId' in sd:
        interface_id = sd['interfaceId']
        if not isinstance(interface_id, str) or not interface_id:
            return f'interfaceId must be a non-empty string (got {repr(interface_id)[:64]})'
    if decoder_type == 'CUSTOM_DECODING_SIGNAL':
        return None
    if decoder_type == 'CAN_SIGNAL_DECODER':
        can = sd.get('canSignal')
        if not isinstance(can, dict):
            return 'canSignal object is required for CAN_SIGNAL_DECODER'
        for field in ('messageId', 'startBit', 'length'):
            val = can.get(field)
            if val is None:
                return f'canSignal.{field} is required'
            err = _check_non_neg_int(val, f'canSignal.{field}')
            if err:
                return err
        for field in ('factor', 'offset'):
            if field in can:
                err = _check_finite_number(can[field], f'canSignal.{field}')
                if err:
                    return err
        for field in ('isSigned', 'isBigEndian'):
            if field in can and not isinstance(can[field], bool):
                return f'canSignal.{field} must be a bool (got {repr(can[field])[:64]})'
        return None
    # OBD_SIGNAL
    obd = sd.get('obdSignal')
    if not isinstance(obd, dict):
        return 'obdSignal object is required for OBD_SIGNAL'
    for field in ('pidResponseLength', 'serviceMode', 'pid', 'startByte', 'byteLength',
                  'bitRightShift', 'bitMaskLength'):
        val = obd.get(field)
        if val is None:
            return f'obdSignal.{field} is required'
        err = _check_non_neg_int(val, f'obdSignal.{field}')
        if err:
            return err
    for field in ('scaling', 'offset'):
        val = obd.get(field)
        if val is None:
            return f'obdSignal.{field} is required'
        err = _check_finite_number(val, f'obdSignal.{field}')
        if err:
            return err
    if 'isSigned' in obd and not isinstance(obd['isSigned'], bool):
        return f'obdSignal.isSigned must be a bool (got {repr(obd["isSigned"])[:64]})'
    return None


def _vss_aliases_module():
    """``_shared.vss_aliases``: bundled beside this module on Lambda; from source, under ``services/``.

    Raises ImportError when neither is present (the caller fails closed).
    """
    try:
        from _shared import vss_aliases
    except ImportError:
        import sys
        services_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        if not os.path.isfile(os.path.join(services_dir, '_shared', 'vss_aliases.py')):
            raise
        if services_dir not in sys.path:
            sys.path.append(services_dir)
        from _shared import vss_aliases
    return vss_aliases


def create_decoder_manifest(event):
    """Create a decoder manifest from FleetWise-compatible JSON signal decoders.

    Body: {"name": "...", "networkInterfaces": [...], "signalDecoders": [...]}. A DBC file is not accepted: the UI
    wizard parses DBC files in the browser and sends ``signalDecoders``. A body with a ``dbc`` field is refused with
    400 (issues/2026-12-08-decoder-manifest-dbc-upload-broken; the old server-side DBC path needed ``cantools`` and
    ``zstandard``, which this Lambda doesn't bundle, and failed on every request).

    The request is checked in full (decoder shapes, and every signal needs an ID in the signal catalog, by FQN =
    ``vss_path``; see ``_decoder_signal_ids``), but only the metadata record is written (spec D6): a model's
    ``SIGNAL_DECODER#``/``NETWORK_INTERFACE#`` rows are written by the seed from its DBC (D4). A name whose metadata
    record exists is refused with 409 ``MANIFEST_EXISTS`` (conditional put), so POST never overwrites or renumbers.

    VSS 6.1 alias period (spec 2026-12-07-vss-6-1-signal-alignment D8): a ``fullyQualifiedName`` not in the
    catalog whose renames-file new path is, is replaced by the new path before the ID checks. The 201 response lists
    each as ``aliasedSignals``. A path still in the catalog is never remapped. If the renames file is needed and
    unavailable, 500 and nothing is written.
    """
    body = json.loads(event.get('body', '{}'))
    name = body.get('name')
    if not name:
        return response(400, {'error': 'name is required'})
    if not isinstance(name, str) or '@' in name:
        return _refusal(400, 'MANIFEST_NAME_SYNC_ID',
                        'name must be a decoder manifest name string without "@" (an "@" name is a sync-ID '
                        'snapshot). Nothing was written.')

    version = '1'
    pk = f'DECODER#{name}#{version}'
    now = datetime.now(timezone.utc).isoformat()

    if body.get('dbc') is not None:
        return response(400, {'error': 'DBC upload is not supported by this API: parse the DBC file and send '
                                       'signalDecoders (the Create decoder manifest wizard does this). '
                                       'Nothing was written.'})

    # FleetWise-compatible JSON format
    signal_decoders = body.get('signalDecoders', [])

    if not signal_decoders:
        return response(400, {'error': 'signalDecoders is required'})
    if not isinstance(signal_decoders, list) or not all(
            isinstance(sd, dict) and isinstance(sd.get('fullyQualifiedName'), str) and sd['fullyQualifiedName']
            for sd in signal_decoders):
        return response(400, {'error': 'every signalDecoders entry needs a fullyQualifiedName string'})

    # Validate decoder shapes before catalog lookup or any write.
    _bad = []
    for sd in signal_decoders:
        reason = _validate_decoder_shape(sd)
        if reason is not None:
            _bad.append({'fullyQualifiedName': sd['fullyQualifiedName'][:256], 'reason': reason[:256]})
    if _bad:
        n = len(_bad)
        shown = _bad[:_DECODER_REFUSAL_LIMIT]
        parts = '; '.join(f"{d['fullyQualifiedName']}: {d['reason']}" for d in shown)
        if n > _DECODER_REFUSAL_LIMIT:
            parts += f' (+{n - _DECODER_REFUSAL_LIMIT} more)'
        return response(400, {
            'error': f'{n} signal decoder(s) cannot be built: {parts}. Nothing was written.',
            'invalidSignalDecoders': shown,
        })

    # One catalog scan per request: it resolves old-path aliases and gives the IDs.
    catalog = _catalog_ids_by_vss_path()

    # Old VSS paths become their new paths before the ID checks, so a signalId is checked against the new
    # path's ID, an old path plus its new path is a duplicate, and the rows store the new path.
    aliased = []
    resolved_decoders = []
    for sd in signal_decoders:
        fqn = sd['fullyQualifiedName']
        if fqn not in catalog:
            try:
                fqn, old = _vss_aliases_module().resolve_alias(fqn, catalog, context=f'decoder manifest {str(name)[:128]!r}')
            except (ImportError, RuntimeError) as exc:  # RenamesUnavailable is a RuntimeError: fail closed
                logger.error('VSS renames unavailable for decoder manifest %r: %s', str(name)[:128], exc)
                return response(500, {'error': 'The VSS renames file is unavailable, so old signal paths cannot '
                                               'be checked. Nothing was written.'})
            if old is not None:
                aliased.append({'oldPath': old, 'newPath': fqn})
                sd = {**sd, 'fullyQualifiedName': fqn}
        resolved_decoders.append(sd)
    signal_decoders = resolved_decoders

    # Every signal needs its catalog ID before anything is written. A signalId in the request must match it.
    requested_ids = {sd['fullyQualifiedName']: sd['signalId']
                     for sd in signal_decoders if sd.get('signalId') is not None}
    signal_ids, refusal = _decoder_signal_ids([sd['fullyQualifiedName'] for sd in signal_decoders],
                                              requested_ids, catalog)
    if refusal:
        return response(400, refusal)

    # Metadata record only (spec D6). Refuse an existing name before writing; the conditional put closes the race.
    if decoder_table.get_item(Key={'pk': pk, 'sk': f'DECODER#{name}'}, ConsistentRead=True).get('Item'):
        return _refusal(409, 'MANIFEST_EXISTS',
                        f'decoder manifest {name[:256]!r} already exists; POST never overwrites one. '
                        'Nothing was written.')
    try:
        decoder_table.put_item(Item={
            'pk': pk, 'sk': f'DECODER#{name}',
            'decoderManifestName': name, 'decoderManifestVersion': version,
            'status': body.get('status', 'ACTIVE'),
            'description': body.get('description', ''),
            'modelName': body.get('modelManifestArn', name),
            'createTimestamp': now, 'updateTimestamp': now
        }, ConditionExpression='attribute_not_exists(pk)')
    except Exception as exc:  # noqa: BLE001 — only the conditional failure is a refusal
        if _is_conditional_failure(exc):
            return _refusal(409, 'MANIFEST_EXISTS',
                            f'decoder manifest {name[:256]!r} already exists; POST never overwrites one. '
                            'Nothing was written.')
        raise

    created = {
        'name': name, 'status': 'ACTIVE',
        'signalCount': len(signal_ids),
        'message': (f'Created decoder manifest {name} (metadata record). Its {len(signal_ids)} signal decoders '
                    'were checked; signal decoder and network interface rows are written by the seed from the DBC.')
    }
    if aliased:
        created['aliasedSignals'] = aliased
    return response(201, created)


def update_decoder_manifest(event):
    """Update decoder manifest status or description.

    Refused (spec D6, before any write): a sync-ID name (``@``) with 400, a RETIRED record with 409
    ``MANIFEST_RETIRED``, and a ref any ACTIVE or DRAFT model names with 409 ``MANIFEST_IN_USE``.
    """
    body = json.loads(event.get('body', '{}'))
    name = body.get('name')
    if not name:
        return response(400, {'error': 'name is required'})
    if not isinstance(name, str):
        return response(400, {'error': 'name must be a string'})
    refusal = _decoder_write_refusal(name)
    if refusal:
        return refusal

    pk = f'DECODER#{name}#1'
    update_expr = 'SET updateTimestamp = :now'
    expr_values = {':now': datetime.now(timezone.utc).isoformat()}

    if 'status' in body:
        update_expr += ', #s = :status'
        expr_values[':status'] = body['status']
    if 'description' in body:
        update_expr += ', description = :desc'
        expr_values[':desc'] = body['description']

    decoder_table.update_item(
        Key={'pk': pk, 'sk': f'DECODER#{name}'},
        UpdateExpression=update_expr,
        ExpressionAttributeValues=expr_values,
        ExpressionAttributeNames={'#s': 'status'} if 'status' in body else {}
    )
    return response(200, {'name': name, 'message': 'Decoder manifest updated'})


def delete_decoder_manifest(event):
    """Delete a decoder manifest's metadata, interface and signal decoder rows; never its ``CURRENT_BUILD`` pointer.

    Pointers move only through the guarded generator (spec D6). Refused before any write as
    :func:`update_decoder_manifest` is.
    """
    params = event.get('queryStringParameters') or {}
    name = params.get('name')
    if not name:
        return response(400, {'error': 'name query parameter is required'})
    refusal = _decoder_write_refusal(name)
    if refusal:
        return refusal

    pk = f'DECODER#{name}#1'
    items = [i for i in _all_pages(decoder_table.query, KeyConditionExpression='pk = :pk',
                                   ExpressionAttributeValues={':pk': pk})
             if i.get('sk') != 'CURRENT_BUILD']

    with decoder_table.batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={'pk': item['pk'], 'sk': item['sk']})

    return response(200, {'name': name, 'deletedItems': len(items), 'message': 'Decoder manifest deleted'})


# ===========================================================================
# Campaign Management Authorization
# ===========================================================================

#: Groups permitted to create, update, or delete campaigns.
_CAMPAIGN_WRITE_GROUPS = frozenset({'platform-admin', 'fleet-operator', 'connected-services'})

#: Groups permitted to read campaigns (superset of write groups).
_CAMPAIGN_READ_GROUPS = _CAMPAIGN_WRITE_GROUPS | frozenset({'fleet-viewer'})

#: HTTP methods that mutate state and therefore require write-group membership.
_WRITE_METHODS = frozenset({'POST', 'PUT', 'DELETE'})


class _Unauthorized(Exception):
    """Caller lacks the required Cognito group for the requested campaign operation.

    Fails closed: an absent, empty, or unknown group is always denied.
    Does not fall through to any other group or default access level.
    """


def _claims(event: dict) -> dict:
    return (
        (event.get('requestContext') or {})
        .get('authorizer', {})
        .get('claims', {})
    ) or {}


def is_cs_portal_token(claims, client_id) -> bool:
    """True only for an ID token issued to the CS portal's app client (prompt 302; OTA's ``is_user_client``).
    *client_id* comes from env ``CS_PORTAL_CLIENT_ID`` (deployment config), never the token. Empty -> False."""
    if not isinstance(client_id, str) or not client_id:
        return False
    if not isinstance(claims, dict):
        return False
    aud, use = claims.get("aud"), claims.get("token_use")
    return isinstance(aud, str) and use == "id" and aud == client_id


def _cs_grant(groups, claims: dict) -> bool:
    """``connected-services`` grants access only through a CS-portal ID token (prompt 302,
    issues/2026-12-15-cs-portal-backends-aud-pin)."""
    return 'connected-services' in groups and is_cs_portal_token(
        claims, os.environ.get("CS_PORTAL_CLIENT_ID", ""))


def _parse_groups(claims: dict) -> list:
    groups_raw = claims.get('cognito:groups', '')
    if isinstance(groups_raw, list):
        return [str(g).strip() for g in groups_raw if str(g).strip()]
    groups_str = str(groups_raw).strip()
    if groups_str.startswith('[') and groups_str.endswith(']'):
        groups_str = groups_str[1:-1]
    return [g.strip() for g in groups_str.split(',') if g.strip()] if groups_str else []


_READ_METHODS = frozenset({'GET'})

#: Groups permitted to create, update or delete decoder manifests. A decoder manifest decides what every car on
#: its model decodes, so writes are platform-admin only, like built-in state templates (state_templates_api.py).
_DECODER_MANIFEST_WRITE_GROUPS = frozenset({'platform-admin'})


def _require_decoder_manifest_write(event: dict) -> None:
    """Raise _Unauthorized unless the caller's ``cognito:groups`` include ``platform-admin``.

    Called for every non-GET method on ``/decoder-manifests`` before any table access. Fails closed: absent claims,
    absent or empty groups, and any other group (fleet-operator, fleet-viewer, connected-services, ...) are refused.
    Group names are compared whole and case-sensitively, as Cognito issues them.
    """
    claims = _claims(event)
    if not claims:
        raise _Unauthorized('no claims present')
    if not _DECODER_MANIFEST_WRITE_GROUPS.intersection(_parse_groups(claims)):
        raise _Unauthorized('decoder manifest writes require platform-admin')
    if not str(claims.get('sub', '') or '').strip():   # as _require_campaign_access (security review S1)
        raise _Unauthorized("token carries no 'sub' claim")


def _require_model_manifest_write(event: dict) -> None:
    """The same platform-admin rule as :func:`_require_decoder_manifest_write`, for every non-GET method on
    ``/model-manifests`` (issues/2026-12-10-model-manifest-writes-no-authz). A model manifest names the decoder
    manifest every car on that model is sent, so its writes are as sensitive as the decoder manifest's."""
    _require_decoder_manifest_write(event)


def _require_campaign_access(event: dict) -> str:
    """Check campaign authorization and return the caller's ``sub`` claim.

    Picks _CAMPAIGN_WRITE_GROUPS for methods in _WRITE_METHODS, _CAMPAIGN_READ_GROUPS
    for methods in _READ_METHODS, and fails closed (as WRITE — i.e. more restrictive)
    for any unrecognised method.

    The fail-closed choice for unknown methods (FGS1.3) prevents a future PATCH
    handler being silently admitted as a read — the day someone adds
    ``PATCH /campaigns`` as a write, a viewer must not inherit it.  Treating an
    unknown method as a write means the worst-case mis-classification grants
    fleet-operator or above (not fleet-viewer), which is wrong but not
    dangerous; the inverse (treating an unknown write as a read) grants
    fleet-viewer and is a silent privilege escalation.  See
    decisions.md § "FGS1.3: fail-closed on unknown HTTP method".

    Raises _Unauthorized on any denied case so the caller can return 403
    without touching DynamoDB.
    """
    method = (event.get('httpMethod') or '').upper()
    if method in _WRITE_METHODS:
        required_groups = _CAMPAIGN_WRITE_GROUPS
    elif method in _READ_METHODS:
        required_groups = _CAMPAIGN_READ_GROUPS
    else:
        # Unknown or unrecognised method — fail closed as a write.
        # See decisions.md § "FGS1.3: fail-closed on unknown HTTP method".
        required_groups = _CAMPAIGN_WRITE_GROUPS

    claims = _claims(event)
    if not claims:
        raise _Unauthorized('no claims present')

    groups = _parse_groups(claims)
    if not groups:
        raise _Unauthorized('cognito:groups absent or empty')

    granting = required_groups.intersection(groups)
    if granting == {'connected-services'} and not _cs_grant(groups, claims):
        raise _Unauthorized('WRONG_CLIENT: connected-services requires a CS portal ID token')
    if not granting:
        raise _Unauthorized(f'no qualifying group for {method}')

    actor = str(claims.get('sub', '') or '').strip()
    if not actor:
        raise _Unauthorized("token carries no 'sub' claim")

    return actor


def _derive_owner(event: dict) -> str:
    """Derive the ``owner`` value for a campaign write from the caller's identity.

    Precedence order (decisions.md § "owner derivation from caller identity"):

    1. ``connected-services`` in groups  → ``"oem"``
    2. ``platform-admin`` in groups      → ``"oem"``
    3. ``fleet-operator`` with exactly one ``custom:fleetIds`` entry
                                         → ``"fleet:<that id>"``
    4. ``fleet-operator`` with zero or more-than-one fleet and no explicit
       ``fleetId`` in the request body   → raises ``_Unauthorized`` (400 caller
       error wrapped as 400, not 403 — the caller is authenticated but the
       request is ambiguous).

    ``platform-admin`` wins when both ``platform-admin`` and ``fleet-operator``
    are present — admin is the broader authority.

    Raises ``_Unauthorized`` if no qualifying group is found (should not reach
    here after ``_require_campaign_access`` has already validated the caller,
    but the guard is belt-and-suspenders).

    ``custom:fleetIds`` is a comma-separated string, e.g. ``"fleet-a,fleet-b"``.
    """
    claims = _claims(event)
    groups = set(_parse_groups(claims))

    # Precedence 1 + 2: OEM-tier callers
    if _cs_grant(groups, claims) or 'platform-admin' in groups:
        return 'oem'

    # Precedence 3 + 4: fleet-operator
    if 'fleet-operator' in groups:
        raw_fleet_ids = str(claims.get('custom:fleetIds', '') or '').strip()
        fleet_ids = [f.strip() for f in raw_fleet_ids.split(',') if f.strip()]
        if len(fleet_ids) == 1:
            return f'fleet:{fleet_ids[0]}'
        # Zero or more than one fleet — reject rather than defaulting arbitrarily.
        raise _Unauthorized(
            'fleet-operator must carry exactly one custom:fleetIds entry; '
            f'got {len(fleet_ids)} entries'
        )

    # Should not be reachable after _require_campaign_access passes, but fail closed.
    raise _Unauthorized('no qualifying group found for owner derivation')


_CALLER_FLEET_UNRESTRICTED = None  # sentinel: caller is admin/OEM, no fleet restriction


def _caller_fleet_id(event: dict):
    """Resolve the caller's fleet identity for ownership checks.

    Returns one of three categories (decisions.md § "fleet caller detection"):

    1. ``_CALLER_FLEET_UNRESTRICTED`` (``None``) — ``platform-admin`` or
       ``connected-services`` caller; no fleet ownership restriction applies.
    2. A non-empty ``frozenset`` of fleet id strings — ``fleet-operator`` with
       one or more valid ``custom:fleetIds`` entries; the caller may act on rows
       where ``owner`` is one of ``"fleet:<id>"`` for ``id`` in this set.
    3. Raises ``_Unauthorized`` — ``fleet-operator`` whose ``custom:fleetIds``
       claim is absent, blank, or contains only empty/whitespace entries.  The
       fleet identity cannot be determined; refusing is safer than defaulting
       arbitrarily (same logic as ``_derive_owner``'s raise in the zero-entry
       case — the precedent twelve lines above the original return-None path).

    Multi-fleet callers (two or more valid ids) are legitimate: a caller
    covering fleets A and B may act on ``fleet:A`` and ``fleet:B`` rows.

    Pattern 2 (``fleet-<id>`` Cognito group) is intentionally absent: that
    group is in neither ``_CAMPAIGN_WRITE_GROUPS`` nor ``_CAMPAIGN_READ_GROUPS``,
    so the dispatcher ``_require_campaign_access`` refuses it before any route
    handler is entered.  Its former presence existed solely to allow tests to
    bypass the dispatcher — see decisions.md § "FG13.1: _caller_fleet_id".
    """
    claims = _claims(event)
    groups = set(_parse_groups(claims))

    # Category 1: admin / OEM callers bypass fleet ownership restrictions entirely.
    if 'platform-admin' in groups or _cs_grant(groups, claims):
        return _CALLER_FLEET_UNRESTRICTED

    # Category 2 / 3: fleet-operator + custom:fleetIds (comma-separated string).
    if 'fleet-operator' in groups:
        raw = str(claims.get('custom:fleetIds', '') or '').strip()
        ids = frozenset(f.strip() for f in raw.split(',') if f.strip())
        if ids:
            return ids  # non-empty frozenset — restricted to these fleet ids
        # Zero valid entries — fleet identity cannot be determined.  Raise
        # rather than returning a falsy empty set (which would silently disable
        # the ownership check via truthiness) or None (which grants unrestricted
        # access — the defect this fix addresses).
        raise _Unauthorized(
            'fleet-operator must carry at least one valid custom:fleetIds entry; '
            'got zero non-empty entries'
        )

    # No qualifying group — should not be reached after _require_campaign_access,
    # but fail closed in case of a direct call.
    raise _Unauthorized('no qualifying group for fleet identity resolution')


def _check_campaign_ownership(row: dict, event: dict) -> None:
    """Raise _Unauthorized if the caller may not mutate this row.

    Three outcomes (decisions.md § "FG13.1: _caller_fleet_id"):

    1. ``_caller_fleet_id`` returns ``_CALLER_FLEET_UNRESTRICTED`` (``None``) —
       caller is ``platform-admin`` or ``connected-services``; no restriction.
    2. ``_caller_fleet_id`` returns a non-empty ``frozenset`` of fleet ids —
       caller is a ``fleet-operator``; the row's ``owner`` must be
       ``"fleet:<id>"`` for some ``id`` in that set.  Any other value —
       ``"oem"``, ``"platform"``, absent (legacy rows) — is refused.
       Fail-closed on absent ``owner`` is the explicit decision: permitting
       absent-owner during the migration window would make that window the
       security hole.  (decisions.md § "Fail closed on absent owner".)
    3. ``_caller_fleet_id`` raises ``_Unauthorized`` — fleet identity is
       ambiguous (malformed ``custom:fleetIds``); the exception propagates
       unchanged.  No comparison is attempted; the caller is refused.
    """
    fleet_ids = _caller_fleet_id(event)  # may raise _Unauthorized for category 3
    if fleet_ids is _CALLER_FLEET_UNRESTRICTED:
        # Admin / OEM caller — no fleet ownership restriction.
        return

    # fleet_ids is a non-empty frozenset — membership test, not equality,
    # to support multi-fleet callers.
    owner = row.get('owner')  # absent → None → not in any fleet set
    fleet_values = {f'fleet:{fid}' for fid in fleet_ids}
    if owner not in fleet_values:
        raise _Unauthorized(
            f'{fleet_values!r} may not modify campaign with owner={owner!r}'
        )


def _caller_fleet_ids_for_state_templates(event: dict):
    """Caller fleet IDs for state-template routes; includes fleet-viewer.

    Returns one of three outcomes:

    1. ``None`` — ``platform-admin`` or ``connected-services``; unrestricted.
    2. A non-empty ``frozenset`` of fleet id strings — ``fleet-operator`` or
       ``fleet-viewer`` with valid ``custom:fleetIds``; caller may list/read
       templates whose owner is ``fleet:<id>`` for any id in this set.
    3. Raises ``_Unauthorized`` — no qualifying group, or a fleet-operator /
       fleet-viewer whose ``custom:fleetIds`` claim is absent or empty; the
       fleet identity cannot be determined.

    Differs from ``_caller_fleet_id``: that helper raises for ``fleet-viewer``
    (not in ``_CAMPAIGN_WRITE_GROUPS``).  This helper explicitly includes
    fleet-viewer because template GETs and LIST are readable by viewers; the
    write gate is enforced by ``_require_campaign_access`` equivalently via the
    ``Deps.require_access`` callable.
    """
    claims = _claims(event)
    groups = set(_parse_groups(claims))

    # Category 1: admin / OEM — unrestricted.
    if 'platform-admin' in groups or _cs_grant(groups, claims):
        return None

    # Category 2 / 3: fleet-operator or fleet-viewer — resolve custom:fleetIds.
    if 'fleet-operator' in groups or 'fleet-viewer' in groups:
        raw = str(claims.get('custom:fleetIds', '') or '').strip()
        ids = frozenset(f.strip() for f in raw.split(',') if f.strip())
        if ids:
            return ids
        raise _Unauthorized(
            'fleet-operator/fleet-viewer must carry at least one valid '
            'custom:fleetIds entry; got zero non-empty entries'
        )

    raise _Unauthorized('no qualifying group for state-template access')


# ===========================================================================
# State Template Hook (T3.3a — wires state_templates_api into the handler)
# ===========================================================================

def _build_state_template_deps():
    """Build state_templates_api.Deps from module-level auth helpers and env vars.

    Deferred import of state_templates_api so the data-processing Lambda can
    still serve non-LKS routes when the LKS env vars are absent.
    """
    import state_templates_api as _sta  # noqa: PLC0415

    if _state_templates_ddb is None or _lks_vehicle_state_ddb is None:
        raise RuntimeError(
            "STATE_TEMPLATES_TABLE and LKS_VEHICLE_STATE_TABLE env vars must be set "
            "for /state-templates routes"
        )

    return _sta.Deps(
        # Auth callables
        require_access=_require_campaign_access,
        derive_owner=_derive_owner,
        caller_fleet_ids=_caller_fleet_ids_for_state_templates,
        is_platform_admin=lambda event: 'platform-admin' in set(
            _parse_groups(_claims(event))
        ),
        # VIN resolution — reuse the existing vin-index helpers
        lookup_vin_fleet=_lookup_vin_fleet_id,
        lookup_vin_vehicle_id=_resolve_vin_to_vehicle_id,
        # DynamoDB tables
        templates_table=_state_templates_ddb,
        vehicle_state_table=_lks_vehicle_state_ddb,
        catalog_table=signal_catalog_table,
        decoder_table=decoder_table,
        model_table=model_manifest_table,
        # Settings from lks.json (passed as LKS_SETTINGS_JSON by the CDK stack)
        settings=_LKS_SETTINGS,
        # Helpers
        now_ms=lambda: int(datetime.now(timezone.utc).timestamp() * 1000),
        response=response,
        Unauthorized=_Unauthorized,
    )


def _handle_state_templates(event: dict) -> dict:
    """Route /state-templates requests to state_templates_api.handle."""
    import state_templates_api as _sta  # noqa: PLC0415
    deps = _build_state_template_deps()
    return _sta.handle(event, deps)


# ===========================================================================
# Campaign Management Operations
# ===========================================================================

CAMPAIGNS_TABLE = os.environ.get('CAMPAIGNS_TABLE', 'cms-prod-campaigns')
campaigns_table = dynamodb.Table(CAMPAIGNS_TABLE)

# Vehicles table — used by assign_campaign to verify VIN-to-fleet membership.
# The env var is set by data_processing_stack.py.  The old code defaulted to
# 'cms-prod-vehicles', which is the wrong name pattern (real name follows
# cms-{stage}-storage-vehicles); that default path was dead in production
# (wrong name AND no IAM grant).  See decisions.md § "FGS1.1: VIN lookup".
VEHICLES_TABLE = os.environ.get('VEHICLES_TABLE', 'cms-prod-storage-vehicles')
_vehicles_ddb = dynamodb.Table(VEHICLES_TABLE)

# Per-car campaign status table (D6).  Set by data_processing_stack.py.  A blank or
# absent env var is valid before the stack deploy; _status_table() returns None and
# get_campaigns omits carCountsByModel / carStatus with a single WARN log entry.
_VEHICLE_CAMPAIGN_STATUS_TABLE_NAME = os.environ.get('VEHICLE_CAMPAIGN_STATUS_TABLE', '').strip()
_status_ddb = dynamodb.Table(_VEHICLE_CAMPAIGN_STATUS_TABLE_NAME) if _VEHICLE_CAMPAIGN_STATUS_TABLE_NAME else None


def _resolve_vin_to_vehicle_id(vin: str) -> str | None:
    """Return the ``vehicleId`` for *vin*, or None if unknown or ambiguous.

    Step 1 of ``_lookup_vin_fleet_id`` in isolation. That function answers "which
    fleet owns this VIN" and returns None both for an unknown VIN *and* for a known
    VIN whose vehicle carries no ``fleetId`` — so it cannot be reused to answer
    "does this VIN exist", which is the question ``assign_campaign`` needs.

    Why existence and not shape: a VIN regex cannot be used here. Of 155 staging
    vehicles, 8 carry a ``vin`` that fails a strict 17-char VIN charset check — 7
    ``DEMO…`` values contain the letter ``O`` (excluded from the real VIN alphabet)
    and one is 16 characters. A shape guard would refuse legitimate vehicles while
    still admitting any 17-char vehicleId. Resolution against the index is the only
    check that distinguishes a VIN from a vehicleId reliably.

    Returns None (never an implicit pass) when the VIN has no record or more than
    one row matches, matching ``_lookup_vin_fleet_id``'s fail-closed treatment of an
    ambiguous VIN.
    """
    try:
        resp = _vehicles_ddb.query(
            IndexName='vin-index',
            KeyConditionExpression='vin = :v',
            ExpressionAttributeValues={':v': vin},
            ProjectionExpression='vehicleId',
            Limit=2,
        )
    except Exception:
        # A failed lookup must not admit the write — fail closed, same as an
        # unknown VIN. Surfacing as "unresolvable" is correct: we do not know
        # that this VIN exists, and writing a row keyed on it is the defect
        # this guard exists to prevent.
        return None
    items = resp.get('Items') or []
    if len(items) != 1:
        return None
    vehicle_id = items[0].get('vehicleId')
    # Treat a falsy vehicleId as unresolved rather than returning `''`. The caller
    # tests `is None`, so an empty string would pass the guard and admit the write.
    # `vehicleId` is the table's partition key so it cannot legitimately be empty —
    # this mirrors the `if not vehicle_id` check the sibling `_lookup_vin_fleet_id`
    # already carries, rather than relying on that invariant holding forever.
    if not vehicle_id:
        return None
    return vehicle_id


def _lookup_vin_fleet_id(vin: str) -> str | None:
    """Return the fleetId for *vin*, or None if the VIN is unknown or ambiguous.

    Two-step lookup (decisions.md § "FGS1.1: VIN lookup shape"):

    1. Query ``vin-index`` (KEYS_ONLY — projects ``vin`` + table PK ``vehicleId``)
       to resolve the VIN to its ``vehicleId``.  Fetch up to 2 results: if more
       than one row matches, the VIN is shared by multiple vehicles and the
       authorization answer would depend on index ordering.  Treat that as
       ambiguous and return None (decisions.md § "FGS2.3: ambiguous VIN").
    2. GetItem on the table using ``vehicleId`` to retrieve ``fleetId``.

    A Scan is not used: a full-table Scan on a hot path is an availability
    concern and repeats the unpaginated-scan defect FG13.4 just fixed.
    A single Query+GetItem per VIN is O(1) and does not grow with fleet size.

    Returns None (not an implicit pass) when the VIN has no record or is
    ambiguous — the caller treats that as unauthorized, consistent with
    fail-closed semantics (decisions.md § "FGS1.1: unknown VIN is not a pass").
    """
    # Step 1 — vin → vehicleId via vin-index (KEYS_ONLY).
    # Fetch up to 2 items: if more than one matches, the VIN is ambiguous
    # (two vehicles share a VIN) and the authorization answer is index-ordering-
    # dependent.  Treat that as ambiguous and refuse, matching _caller_fleet_id's
    # treatment of an ambiguous fleet claim (decisions.md § "FGS2.3: ambiguous VIN").
    try:
        resp = _vehicles_ddb.query(
            IndexName='vin-index',
            KeyConditionExpression='vin = :v',
            ExpressionAttributeValues={':v': vin},
            ProjectionExpression='vehicleId',
            Limit=2,
        )
    except Exception:
        return None
    items = resp.get('Items', [])
    if not items:
        return None
    if len(items) > 1:
        # More than one vehicle shares this VIN — authorization answer would
        # depend on index ordering, which is not deterministic.  Fail closed.
        return None
    vehicle_id = items[0].get('vehicleId')
    if not vehicle_id:
        return None

    # Step 2 — vehicleId → fleetId via GetItem on the main table.
    try:
        item_resp = _vehicles_ddb.get_item(
            Key={'vehicleId': vehicle_id},
            ProjectionExpression='fleetId',
        )
    except Exception:
        return None
    return item_resp.get('Item', {}).get('fleetId') or None


def _campaign_read_scope(event):
    """``None`` when the caller reads every campaign row, else the caller's fleet ids.

    issues/2026-09-20-get-campaigns-returns-all-tenants-rows (user decision
    2026-10-05): platform-admin, connected-services and fleet-viewer read every
    row; a fleet-operator reads OEM templates plus assignments targeting its own
    fleets or vehicles. A fleet-viewer that is also a fleet-operator is scoped as
    an operator, as main_api does. A fleet-operator with no fleet raises
    ``_Unauthorized`` (``_caller_fleet_id``).
    """
    groups = set(_parse_groups(_claims(event)))
    if 'platform-admin' in groups or _cs_grant(groups, _claims(event)):
        return None
    if 'fleet-operator' in groups:
        return _caller_fleet_id(event)
    if 'fleet-viewer' in groups:
        return None
    raise _Unauthorized('no qualifying group for a campaign read')


def _campaign_row_visible(row, fleet_ids, vin_fleet):
    """Whether a fleet-operator holding ``fleet_ids`` may read ``row``.

    * ``template``: an OEM definition, unless its owner names another fleet;
    * ``all``: a broadcast that targets the caller's vehicles too;
    * ``fleet:<id>``: only the caller's fleets;
    * ``vehicle:<VIN>``: only a VIN whose vehicle is in the caller's fleets
      (``vin_fleet`` resolves it; an unknown or ambiguous VIN is hidden);
    * anything else: hidden.
    """
    target = row.get('targetArn')
    if not isinstance(target, str):
        return False
    if target == 'template':
        owner = row.get('owner')
        return not (isinstance(owner, str) and owner.startswith('fleet:')
                    and owner[len('fleet:'):] not in fleet_ids)
    if target == 'all':
        return True
    if target.startswith('fleet:'):
        return target[len('fleet:'):] in fleet_ids
    if target.startswith('vehicle:'):
        return vin_fleet(target[len('vehicle:'):]) in fleet_ids
    return False


def _all_pages(call, **kwargs):
    """Every page of a DynamoDB query or scan (each branch read one page)."""
    items = []
    while True:
        resp = call(**kwargs)
        items.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            return items
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']


# ---------------------------------------------------------------------------
# Per-car store-and-forward size pass (spec D11)
# ---------------------------------------------------------------------------

_MB = 1_048_576


def _running_snf_bytes_by_target() -> dict:
    """``{targetArn: {campaignName: bytes}}`` for every RUNNING campaign row that has store-and-forward partitions.

    RUNNING rows are the ones CampaignSyncProcessor sends; a car gets the rows targeting ``vehicle:<VIN>`` and ``all``.
    One paginated query on ``status-index``, run only when the campaign being checked is itself store and forward.
    """
    items = _all_pages(
        campaigns_table.query,
        IndexName='status-index',
        KeyConditionExpression='#s = :s',
        FilterExpression='attribute_exists(collectionScheme.dataPartitions)',
        ExpressionAttributeNames={'#s': 'status'},
        ExpressionAttributeValues={':s': 'RUNNING'},
    )
    by_target: dict = {}
    for it in items:
        target = it.get('targetArn')
        size = campaign_validation.snf_scheme_bytes(it.get('collectionScheme'))
        if not isinstance(target, str) or size <= 0:
            continue
        name = it.get('campaignName') or it.get('campaignId')
        names = by_target.setdefault(target, {})
        names[name] = names.get(name, 0) + size
    return by_target


def _snf_targets(rows) -> tuple:
    """``(vins, all_cars)`` for the RUNNING rows among ``rows`` (the cars an edit of those rows reaches)."""
    vins = []
    all_cars = False
    for it in rows:
        if it.get('status') != 'RUNNING':
            continue
        target = it.get('targetArn')
        if target == 'all':
            all_cars = True
        elif isinstance(target, str) and target.startswith('vehicle:'):
            vins.append(target[len('vehicle:'):])
    return vins, all_cars


def _snf_car_cap_errors(campaign_name, scheme, *, vins=(), all_cars=False) -> list:
    """Refuse a write that would put a car over the per-car store-and-forward cap (spec D11).

    The total for a car is this campaign's partitions plus every other RUNNING store-and-forward campaign the car runs
    (its ``vehicle:<VIN>`` rows and every ``all`` row).  ``vins`` are the cars this write reaches; ``all_cars`` means it
    reaches every car (an ``all`` row), so the car with the most other stored partitions is checked, without naming it
    (it may be in another fleet).  Returns ``[(code, message)]``; empty when the scheme has no partitions or every car
    stays within the cap.  With no cars (a template on create), only this campaign's own total is checked.
    """
    new_bytes = campaign_validation.snf_scheme_bytes(scheme)
    if new_bytes <= 0:
        return []
    cap = campaign_validation.max_car_bytes()
    if new_bytes > cap:
        return [('PARTITION_CAR_SIZE',
                 f'dataPartitions total {new_bytes // _MB} MB, over the per-car cap of {cap // _MB} MB')]
    if not vins and not all_cars:
        return []
    by_target = _running_snf_bytes_by_target()

    def _others(target):
        return sum(b for n, b in by_target.get(target, {}).items() if n != campaign_name)

    on_all = _others('all')
    if all_cars:
        worst = max((_others(t) for t in by_target if t.startswith('vehicle:')), default=0)
        if on_all + worst + new_bytes > cap:
            return [('PARTITION_CAR_SIZE',
                     f'store-and-forward partitions on at least one vehicle would total '
                     f'{(on_all + worst + new_bytes) // _MB} MB with this campaign, over the per-car cap of '
                     f'{cap // _MB} MB')]
        return []
    for vin in vins:
        total = on_all + _others(f'vehicle:{vin}') + new_bytes
        if total > cap:
            return [('PARTITION_CAR_SIZE',
                     f'store-and-forward partitions on vehicle {str(vin)[:32]} would total {total // _MB} MB with '
                     f'this campaign, over the per-car cap of {cap // _MB} MB')]
    return []


def _cap_refusal(errors: list):
    """The 400 response for ``_snf_car_cap_errors`` output, in the validators' error shape."""
    return response(400, {
        'error': errors[0][1],
        'errors': [{'code': c, 'message': m} for c, m in errors],
    })


# ---------------------------------------------------------------------------
# Per-car status enrichment helpers (D6 / T5.2d)
# ---------------------------------------------------------------------------

#: UI-relevant attributes read from the status table for the ``?vehicle=`` branch.
_STATUS_UI_ATTRS = frozenset({
    'syncStatus', 'syncReason', 'syncId', 'decoderManifestSyncId',
    'modelManifestName', 'undecodableSignals',
    'lastCheckinAt', 'restrictToDecoderManifest',
    'campaignName', 'targetArn',
})


def _status_table():
    """Return the per-car campaign status DDB Table, or None when the env var is unset."""
    return _status_ddb


def _reason_code(reason):
    """Extract the bucketing code from a ``syncReason`` string.

    General rule: text before the first ``:``.
    Special case for ``INVALID: X (...)``: the word immediately after ``INVALID: ``
    (the actual error code rather than the generic ``INVALID`` prefix).
    """
    if not isinstance(reason, str) or not reason:
        return None
    if reason.startswith('INVALID: '):
        after = reason[len('INVALID: '):]
        parts = after.split()
        return parts[0] if parts else 'INVALID'
    code = reason.split(':')[0].strip()
    return code or None


def _car_counts_by_model(status_items, fleet_ids, vin_fleet_fn):
    """Aggregate status items into the ``carCountsByModel`` list (spec D6 / T5.2d).

    ``fleet_ids`` is the caller's frozenset (None for admins who see every VIN);
    ``vin_fleet_fn`` resolves a VIN to its fleet id.  Items whose VIN the caller
    cannot see are silently dropped — same rule as the campaign-row scope.
    """
    by_model: dict = {}
    for item in status_items:
        vin = item.get('vehicleId')
        if fleet_ids is not None and vin_fleet_fn(vin) not in fleet_ids:
            continue  # fleet filter: drop items the caller cannot see
        model_name = item.get('modelManifestName') or '(no model)'
        entry = by_model.setdefault(model_name, {'cars': 0, 'byStatus': {}, 'byReason': {}})
        entry['cars'] += 1
        status_val = item.get('syncStatus')
        if status_val:
            entry['byStatus'][status_val] = entry['byStatus'].get(status_val, 0) + 1
        code = _reason_code(item.get('syncReason'))
        if code:
            entry['byReason'][code] = entry['byReason'].get(code, 0) + 1
    return [
        {
            'modelManifestName': mn,
            'cars': by_model[mn]['cars'],
            'byStatus': by_model[mn]['byStatus'],
            'byReason': by_model[mn]['byReason'],
        }
        for mn in sorted(by_model)
    ]


def _scope_all_row_car_sync(item, fleet_ids, vin_fleet):
    """An `all` row's ``carSync`` map limited to VINs in the caller's fleets (D7 / T4.0). `all` rows are visible to
    every fleet-operator, but stage 1's carSync map names every car's VIN. Other rows are returned unchanged."""
    car_sync = item.get('carSync') if item.get('targetArn') == 'all' else None
    if not isinstance(car_sync, dict):
        return item
    return {**item, 'carSync': {v: st for v, st in car_sync.items() if vin_fleet(v) in fleet_ids}}


# ---------------------------------------------------------------------------
# FWE sample-lake gate (spec 2026-12-01-fwe-every-sample-stored D7, D9, T8.2)
# ---------------------------------------------------------------------------

_MULTI_SAMPLE_LAKE_MSG = (
    "this deployment does not store multi-sample uploads"
)

_ACTIVE_DTCS_NEEDS_LAKE_MSG = (
    'collectionScheme.diagnosticsMode SEND_ACTIVE_DTCS requires the sample lake '
    '(deploy with FWE_LAKE_ENABLED=true)'
)

_FWE_LAKE_ENABLED_ENV: str | None = None


def _fwe_lake_enabled() -> bool:
    """Return True only when ``FWE_LAKE_ENABLED`` is exactly the string ``'true'``.

    The CDK stack sets this to ``'true'`` or ``'false'``; any other value (empty
    string, absent key, the string ``'false'``) is treated as off.  Truthiness
    is NOT used: ``'false'`` is truthy in Python and would silently enable the
    gate on a deployment without the writer.

    Result is cached in ``_FWE_LAKE_ENABLED_ENV`` so the env var is read once
    per Lambda cold start.
    """
    global _FWE_LAKE_ENABLED_ENV
    if _FWE_LAKE_ENABLED_ENV is None:
        _FWE_LAKE_ENABLED_ENV = os.environ.get('FWE_LAKE_ENABLED', 'false')
    return _FWE_LAKE_ENABLED_ENV == 'true'


def _max_sample_count_in_content(content: dict) -> int:
    """Return the largest ``maxSampleCount`` across all signals in *content*, or 1."""
    scheme = content.get('collectionScheme') or {}
    opts = scheme.get('signalOptions') or {}
    best = 1
    for v in opts.values():
        if isinstance(v, dict):
            try:
                best = max(best, int(v.get('maxSampleCount') or 1))
            except (TypeError, ValueError):
                pass
    return best


def _multi_sample_lake_check(content: dict) -> list:
    """Refuse if any signal in *content* has ``maxSampleCount`` > 1 and the lake is off.

    Returns ``[(code, message)]`` (empty when the lake is on or no buffer exceeds 1).
    Applied to the written campaign only (not per-car), so this check happens
    before the per-car estimator pass.
    """
    if _fwe_lake_enabled():
        return []
    if _max_sample_count_in_content(content) > 1:
        return [('MULTI_SAMPLE_NEEDS_LAKE', _MULTI_SAMPLE_LAKE_MSG)]
    return []


def _active_dtcs_lake_check(normalized: dict) -> list:
    """Return [(code, msg)] when diagnosticsMode SEND_ACTIVE_DTCS needs the lake which is off.

    Applied at every write site and at dry-run validate alongside
    ``_multi_sample_lake_check``.  The validator already checks the feature flag
    (FEATURE_INCLUDE_ACTIVE_DTCS); this check covers the deployment's data-lake
    requirement (D4, T4.3).
    """
    if _fwe_lake_enabled():
        return []
    scheme = normalized.get('collectionScheme', {})
    if isinstance(scheme, dict) and scheme.get('diagnosticsMode') == 'SEND_ACTIVE_DTCS':
        return [('ACTIVE_DTCS_NEEDS_LAKE', _ACTIVE_DTCS_NEEDS_LAKE_MSG)]
    return []


def _campaign_alone_estimator_errors(content: dict) -> list:
    """Run estimate([this campaign alone]) and return refusals except MULTI_SAMPLE_NEEDS_LAKE.

    Called at every write site immediately after ``_multi_sample_lake_check`` to catch
    ``SAMPLE_BUFFER_OVER_CAP``, ``SINGLE_PART_OVER_IOT_PAYLOAD`` and
    ``SAMPLE_MEMORY_OVER_FWE_LIMIT`` for the campaign itself — independent of whether
    any cars exist (spec 2026-12-01 T8.2 part 2 fix A).  ``MULTI_SAMPLE_NEEDS_LAKE``
    is excluded because ``_multi_sample_lake_check`` already reports it.
    """
    import campaign_options as _campaign_options
    import fwe_collection_estimate as _fce

    profile_data = _fce.load_profile_data()
    campaigns_list = [_campaign_options.estimator_groups(content)]
    result = _fce.estimate(campaigns_list, profile_data, lake_enabled=_fwe_lake_enabled())

    errors = []
    for item in result.get('refusals', []):
        code = item.get('code', '')
        if code == 'MULTI_SAMPLE_NEEDS_LAKE':
            continue
        msg = item.get('reason', 'estimator refusal')
        errors.append((code, msg))
    return errors


def _buffer_cap_errors_for_cars(campaign_name: str, content: dict, *, vins=(), all_cars=False) -> list:
    """Run the per-car estimator for every affected car (spec 2026-12-01 T8.2 MUST 3).

    ONE paginated ``status-index`` RUNNING query fetches all existing rows; they are
    grouped by target in memory (fix B).  For specific VINs the car's campaign set is
    ``all`` rows + that car's ``vehicle:`` rows (minus this campaign) + this campaign.
    For ``all_cars`` every ``vehicle:`` target is checked AND the ``all``-only set
    (the set for a car that only has ``all`` rows — catches the case where there are
    no ``vehicle:`` rows at all).

    Only runs when the campaign has at least one buffer > 1.  Returns
    ``[(code, message)]`` on the first refusal found, empty when all cars pass.
    ``MULTI_SAMPLE_NEEDS_LAKE`` is excluded (handled at campaign level).
    Warnings are not returned.
    """
    if not vins and not all_cars:
        return []
    if _max_sample_count_in_content(content) <= 1:
        return []

    import campaign_options as _campaign_options
    import fwe_collection_estimate as _fce

    profile_data = _fce.load_profile_data()

    # ONE paginated RUNNING query — replaces the per-car 2-query approach.
    running = _all_pages(
        campaigns_table.query,
        IndexName='status-index',
        KeyConditionExpression='#s = :s',
        ExpressionAttributeNames={'#s': 'status'},
        ExpressionAttributeValues={':s': 'RUNNING'},
    )

    # Group by target in memory.
    all_target_rows: list = []
    by_vin: dict = {}
    for row in running:
        target = row.get('targetArn', '')
        if target == 'all':
            all_target_rows.append(row)
        elif isinstance(target, str) and target.startswith('vehicle:'):
            by_vin.setdefault(target[len('vehicle:'):], []).append(row)

    this_entry = _campaign_options.estimator_groups(content)

    def _other_entries(vin_key: str | None) -> list:
        """Other-campaigns list for a specific vin_key (None = all-only set).

        Rows whose scheme cannot be parsed (e.g. TIME_BASED with no periodMs,
        non-integer signal ID) are skipped with a single WARNING log line naming
        the campaign only — they do not cause a 500.  Consistent with
        ``snf_scheme_bytes``, which silently treats unreadable rows as 0.
        """
        source = all_target_rows + (by_vin.get(vin_key, []) if vin_key else [])
        result = []
        for row in source:
            rname = row.get('campaignName') or row.get('campaignId')
            if rname == campaign_name:
                continue
            row_content = {
                'collectionScheme': row.get('collectionScheme', {}),
                'signalsToCollect': row.get('signalsToCollect', []),
            }
            try:
                entry = _campaign_options.estimator_groups(row_content)
            except Exception:
                logger.warning('per-car estimator: skipping unreadable row for campaign %s', rname)
                continue
            ui = entry.get('upload_interval_s')
            if ui is not None and ui <= 0:
                logger.warning('per-car estimator: skipping unreadable row for campaign %s', rname)
                continue
            result.append(entry)
        return result

    def _check(vin_label: str, campaigns_list: list) -> list:
        """Return per-car memory refusals only.

        Only ``SAMPLE_MEMORY_OVER_FWE_LIMIT`` is returned; other per-campaign
        refusals (``SINGLE_PART_OVER_IOT_PAYLOAD``, ``SAMPLE_BUFFER_OVER_CAP``
        for a row that pre-dates the API cap) belong to the campaign-alone check,
        not to this per-car pass.  ``MULTI_SAMPLE_NEEDS_LAKE`` is excluded as
        before (handled at campaign level).
        """
        est = _fce.estimate(campaigns_list, profile_data, lake_enabled=_fwe_lake_enabled())
        errors = []
        for item in est.get('refusals', []):
            code = item.get('code', '')
            if code == 'MULTI_SAMPLE_NEEDS_LAKE':
                continue
            if code != 'SAMPLE_MEMORY_OVER_FWE_LIMIT':
                continue
            msg = item.get('reason', 'estimator refusal')
            errors.append((code, f'{vin_label}: {msg}'))
        return errors

    if all_cars:
        # Check every vehicle: target.  With all_cars the failing vehicle may be
        # in another fleet, so the message does not name the specific VIN.
        for vin in by_vin:
            errs = _check('at least one vehicle', _other_entries(vin) + [this_entry])
            if errs:
                return errs
        # Check the all-only set: a car that has only 'all' rows and no vehicle: rows.
        errs = _check('all-only set', _other_entries(None) + [this_entry])
        if errs:
            return errs
        return []

    for vin in vins:
        errs = _check(f'vehicle {str(vin)[:32]}', _other_entries(vin) + [this_entry])
        if errs:
            return errs
    return []


def get_campaigns(event):
    """List campaigns or get a specific one by campaignName, scoped to the caller.

    issues/2026-09-20-get-campaigns-returns-all-tenants-rows: every branch
    returned every tenant's rows. The scope applies after each branch's read
    (the ``?vehicle=`` and ``?status=`` branches query GSIs, so it can't be a key
    condition).

    D6 / T5.2d enrichment:
    - ``?name=X``: adds ``carCountsByModel`` from the ``campaignId-index`` GSI.
    - ``?vehicle=VIN``: adds ``carStatus`` from the status table's ``vehicleId`` key.
    Both are scoped to the caller's fleets exactly as campaign rows are.
    """
    fleet_ids = _campaign_read_scope(event)
    params = event.get('queryStringParameters') or {}
    name = params.get('name')
    status_filter = params.get('status')
    vehicle = params.get('vehicle')

    if vehicle:
        # Get campaigns assigned to a specific vehicle
        items = _all_pages(
            campaigns_table.query,
            IndexName='targetArn-index',
            KeyConditionExpression='targetArn = :t',
            ExpressionAttributeValues={':t': f'vehicle:{vehicle}'}
        )
    elif status_filter:
        items = _all_pages(
            campaigns_table.query,
            IndexName='status-index',
            KeyConditionExpression='#s = :s',
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues={':s': status_filter}
        )
    elif name:
        # Get all assignments for a campaign template name
        items = _all_pages(
            campaigns_table.scan,
            FilterExpression='campaignName = :n',
            ExpressionAttributeValues={':n': name}
        )
    else:
        items = _all_pages(campaigns_table.scan)

    # Hoist VIN→fleet cache so the D6 enrichment below can reuse lookups already
    # made during fleet-scoping, and can resolve the ?vehicle= VIN when needed.
    _vin_cache: dict = {}

    def _vin_fleet(vin):
        if vin not in _vin_cache:
            _vin_cache[vin] = _lookup_vin_fleet_id(vin)
        return _vin_cache[vin]

    if fleet_ids is not None:
        items = [i for i in items if _campaign_row_visible(i, fleet_ids, _vin_fleet)]

        # Scope the carSync map of every `all` row to VINs in the caller's fleets
        # (D7 / T4.0).  `all` rows are visible to every fleet-operator, but their
        # carSync map names every car's VIN.  Drop any VIN whose fleet is not in
        # the caller's fleet set (unknown or in another fleet).
        items = [_scope_all_row_car_sync(item, fleet_ids, _vin_fleet) for item in items]

    # D6: per-car status enrichment ----------------------------------------
    extra: dict = {}
    st = _status_table()
    if st is None:
        if name or vehicle:
            logger.warning(
                'VEHICLE_CAMPAIGN_STATUS_TABLE not set; omitting carCountsByModel/carStatus'
            )
    elif name:
        # Query campaignId-index for every campaignId visible in the filtered rows.
        # Never query a campaignId for a row the caller can't see (they were already
        # removed by fleet-scoping above).
        try:
            campaign_ids = {i['campaignId'] for i in items if 'campaignId' in i}
            all_status = []
            for cid in campaign_ids:
                all_status.extend(_all_pages(
                    st.query,
                    IndexName='campaignId-index',
                    KeyConditionExpression='campaignId = :c',
                    ExpressionAttributeValues={':c': cid},
                ))
            extra['carCountsByModel'] = _car_counts_by_model(all_status, fleet_ids, _vin_fleet)
        except Exception:
            logger.exception('status table query failed for ?name=%s', name)
            return response(503, {'error': 'status table unavailable'})
    elif vehicle:
        # Only query status when the caller can see the VIN (same rule as row scope).
        vin_visible = (fleet_ids is None) or (_vin_fleet(vehicle) in fleet_ids)
        if vin_visible:
            try:
                # Query RUNNING `all` rows from the campaigns table (never Scan; all pages).
                fleet_wide_raw = [
                    r for r in _all_pages(
                        campaigns_table.query,
                        IndexName='targetArn-index',
                        KeyConditionExpression='targetArn = :t',
                        ExpressionAttributeValues={':t': 'all'},
                    )
                    if r.get('status') == 'RUNNING'
                ]
                # Apply the same _campaign_row_visible scope as the vehicle's rows.
                if fleet_ids is not None:
                    # Same row scope AND the same carSync scope as the list branch (review g6 cycle 3 Critical:
                    # an `all` row's stage-1 carSync map names every car, across fleets).
                    fleet_wide = [
                        _scope_all_row_car_sync(r, fleet_ids, _vin_fleet) for r in fleet_wide_raw
                        if _campaign_row_visible(r, fleet_ids, _vin_fleet)
                    ]
                else:
                    fleet_wide = fleet_wide_raw

                # Build a campaignId → row lookup for carStatus filtering and enrichment.
                # Keep only entries whose campaignId is on the vehicle's own rows or on a
                # visible `all` row.  A stale status item (deleted/unassigned campaign,
                # alive for its 30-day TTL) is dropped.
                row_by_cid: dict = {r['campaignId']: r for r in items if 'campaignId' in r}
                for r in fleet_wide:
                    if 'campaignId' in r:
                        row_by_cid[r['campaignId']] = r

                status_items = _all_pages(
                    st.query,
                    KeyConditionExpression='vehicleId = :v',
                    ExpressionAttributeValues={':v': vehicle},
                )
                car_status: dict = {}
                for it in status_items:
                    cid = it.get('campaignId')
                    if cid and cid in row_by_cid:
                        row = row_by_cid[cid]
                        entry = {
                            k: decimal_to_float(v)
                            for k, v in it.items()
                            if k in _STATUS_UI_ATTRS
                        }
                        # Enrich from the campaign row (authoritative source).
                        entry['campaignName'] = row.get('campaignName')
                        entry['targetArn'] = row.get('targetArn')
                        car_status[cid] = entry
                extra['carStatus'] = car_status
                extra['fleetWideCampaigns'] = decimal_to_float(fleet_wide)
            except Exception:
                logger.exception('status table query failed for ?vehicle=%s', vehicle)
                return response(503, {'error': 'status table unavailable'})

    if 'fleetWideCampaigns' in extra:
        extra['fleetWideCampaigns'] = [_without_all_row_sync_id(r) for r in extra['fleetWideCampaigns']]
    items = [_without_all_row_sync_id(i) for i in items]
    # Spec 2026-12-23-campaign-schedule D4: SCHEDULED / RUNNING / EXPIRED from the row's times (server clock).
    _now_s = datetime.now(timezone.utc).timestamp()
    items = [campaign_schedule.with_state(i, _now_s) for i in items]
    if 'fleetWideCampaigns' in extra:
        extra['fleetWideCampaigns'] = [campaign_schedule.with_state(r, _now_s) for r in extra['fleetWideCampaigns']]
    return response(200, {
        'campaigns': decimal_to_float(items),
        'count': len(items),
        **extra,
    })


#: Top-level sync attributes an `all` row may still carry from before the retire spec (historical; never current).
_ALL_ROW_LEGACY_SYNC_ATTRS = ('syncId', 'syncIdSince')


def _without_all_row_sync_id(row):
    """An `all` row without its top-level syncId/syncIdSince (retire spec D4 "`all` rows").

    An `all` row's current state is ``syncIdByManifest``; a stored top-level ``syncId`` was written for the
    baseline base only and is historical. ``vehicle:`` rows keep theirs.
    """
    if not isinstance(row, dict) or row.get('targetArn') != 'all':
        return row
    if not any(k in row for k in _ALL_ROW_LEGACY_SYNC_ATTRS):
        return row
    return {k: v for k, v in row.items() if k not in _ALL_ROW_LEGACY_SYNC_ATTRS}


def _python_script_refusal(content: dict):
    """400 when a python custom function names a script missing from the scripts bucket (spec p481 D5)."""
    refusal = campaign_scripts.check_python_scripts(
        campaign_validation.python_script_refs(content), s3=s3,
        bucket=os.environ.get('CAMPAIGN_SCRIPTS_BUCKET'), owner=os.environ.get('CAMPAIGN_SCRIPTS_BUCKET_OWNER'))
    if not refusal:
        return None
    code, msg = refusal
    return response(400, {'error': msg, 'errors': [{'code': code, 'message': msg}]})


def create_campaign(event):
    """Create a campaign template (not yet assigned to vehicles).

    2c D5: campaigns are cross-model; decoderManifestId is no longer required.
    Any non-blank body decoderManifestId is refused (MANIFEST_ID_UNSUPPORTED, retire spec D4).
    restrictToDecoderManifest pins the campaign to one manifest (PIN_NOT_PUBLISHED/PIN_INVALID).
    Returns 400 on refusal (nothing written); 201 with coverageByModel, undecodableSignals,
    duplicateSignals on success.
    """
    body = json.loads(event.get('body', '{}'))
    name = body.get('campaignName') or body.get('name')
    if not name:
        return response(400, {'error': 'campaignName is required'})
    # A campaign's name is its frames' campaignSyncId, and Flink TelemetryDataProcessor stores
    # frames only for a few name families: refuse a name whose frames no processor would keep
    # (issue 2026-11-08-flink-unknown-campaign-drops-silent; rule in campaign_names.py).
    name_error = campaign_names.create_name_error(name, bool(body.get('eventRef')))
    if name_error:
        return response(400, {'error': name_error})

    # Retire spec D4: any non-blank decoderManifestId → 400 MANIFEST_ID_UNSUPPORTED (no baseline exemption)
    try:
        campaign_manifests.legacy_manifest_field(body)
    except campaign_manifests.ManifestRefusal as exc:
        return _manifest_refusal_response(exc)

    # Owner derivation runs before the manifest context load so ordering-sensitive
    # tests that check "owner error before validation" still pass.
    try:
        item_owner = _derive_owner(event)
    except _Unauthorized as exc:
        return response(400, {'error': f'owner derivation failed: {exc}'})

    # Build the content dict for validation.
    # collectionScheme: prefer the body's dict; fall back to legacy top-level fields.
    cs_raw = body.get('collectionScheme')
    if isinstance(cs_raw, dict) and cs_raw:
        scheme_for_content = dict(cs_raw)
    else:
        # Legacy callers that set type/periodMs/conditionExpression at the top level
        scheme_for_content = {'type': body.get('type', 'TIME_BASED')}
        for lk in ('periodMs', 'conditionExpression', 'minimumIntervalMs', 'triggerMode'):
            if lk in body:
                scheme_for_content[lk] = body[lk]

    # Pass unknown body keys through so the validator can refuse FWE-only options (D5)
    _KNOWN_BODY_KEYS = frozenset({
        'campaignName', 'name', 'decoderManifestId', 'description',
        'eventRef', 'type', 'collectionScheme', 'periodMs',
        'conditionExpression', 'minimumIntervalMs', 'triggerMode',
        'signalsToCollect', 'signalsToFetch', 'restrictToDecoderManifest',
        'startTime', 'expiryTime',  # spec 2026-12-23-campaign-schedule D1: checked by campaign_schedule
    })
    content: dict = {
        'collectionScheme': scheme_for_content,
        'signalsToCollect': body.get('signalsToCollect', []),
    }
    if 'signalsToFetch' in body:
        content['signalsToFetch'] = body['signalsToFetch']
    for k, v in body.items():
        if k not in _KNOWN_BODY_KEYS:
            content[k] = v

    # 2c validation pattern: cross-model context, pin check, then validate (D5)
    try:
        ctx = _manifest_context()
        pin = ctx.check_pin(body.get('restrictToDecoderManifest'))
    except campaign_manifests.ManifestRefusal as exc:
        return _manifest_refusal_response(exc)

    catalog_ids = _catalog_signal_ids() | ctx.known_signal_ids()
    manifest_ids, string_ids = ctx.validation_sets(pin)
    vr = campaign_validation.validate_campaign_content(
        content, catalog_signal_ids=catalog_ids, manifest_signal_ids=manifest_ids,
        string_signal_ids=string_ids, campaign_name=name,
    )
    if vr.errors:
        return response(400, {
            'error': vr.errors[0][1],
            'errors': [{'code': c, 'message': m} for c, m in vr.errors],
        })
    py_refusal = _python_script_refusal(content)
    if py_refusal:
        return py_refusal
    # Spec 2026-12-23-campaign-schedule D1: startTime/expiryTime (FleetWise semantics), before any write.
    try:
        _schedule = campaign_schedule.resolve(body, None)
    except campaign_schedule.ScheduleError as exc:
        return response(400, {'error': exc.message, 'errors': [{'code': exc.code, 'message': exc.message}]})
    # A template reaches no car yet: only its own partitions are checked against the per-car cap (D11).
    cap_errors = _snf_car_cap_errors(name, vr.normalized['collectionScheme'])
    if cap_errors:
        return _cap_refusal(cap_errors)

    # T8.2 MUST 2: refuse if any buffer > 1 and the lake is off (campaign level).
    lake_errors = _multi_sample_lake_check(vr.normalized)
    if lake_errors:
        return _cap_refusal(lake_errors)
    # T4.3: refuse SEND_ACTIVE_DTCS when the lake is off.
    dtcs_errors = _active_dtcs_lake_check(vr.normalized)
    if dtcs_errors:
        return _cap_refusal(dtcs_errors)
    # T8.2 fix A: campaign-alone estimator (SAMPLE_BUFFER_OVER_CAP, SINGLE_PART, MEMORY).
    alone_errors = _campaign_alone_estimator_errors(vr.normalized)
    if alone_errors:
        return _cap_refusal(alone_errors)
    # T8.2 MUST 3: per-car estimator check — no VINs for a template, so this returns [].

    # coverageByModel: include pin in content when set so RESTRICTED entries appear
    coverage_content = {**vr.normalized, 'restrictToDecoderManifest': pin} if pin else vr.normalized
    coverage = ctx.coverage(coverage_content, campaign_name=name)

    # Write the normalized content (deduplicated signals, defaults filled in).
    # Never write decoderManifestId on new rows (D5); include pin only when set.
    item = {
        'campaignId': name,  # Template uses name as ID
        'campaignName': name,
        'status': 'ACTIVE',
        'targetArn': 'template',
        'createdAt': datetime.now(timezone.utc).isoformat(),
        'description': body.get('description', ''),
        'collectionScheme': vr.normalized['collectionScheme'],
        'signalsToCollect': vr.normalized['signalsToCollect'],
        'owner': item_owner,
    }
    item.update(campaign_schedule.item_fields(_schedule))
    _create_norm_fetch = vr.normalized.get('signalsToFetch')
    if _create_norm_fetch:
        item['signalsToFetch'] = _create_norm_fetch
    if pin:
        item['restrictToDecoderManifest'] = pin
    if body.get('eventRef'):
        item['eventRef'] = body['eventRef']

    try:
        campaigns_table.put_item(
            Item=item,
            ConditionExpression='attribute_not_exists(campaignId)',
        )
    except campaigns_table.meta.client.exceptions.ConditionalCheckFailedException:
        return response(409, {'error': f'Campaign {name} already exists'})

    out = {
        **decimal_to_float(item),
        'undecodableSignals': vr.undecodable_signals,
        'duplicateSignals': vr.duplicate_signals,
        'coverageByModel': coverage,
        'scheduleState': campaign_schedule.schedule_state(item),
    }
    return response(201, out)


# ---------------------------------------------------------------------------
# Dry-run validation (D5, D9)
# ---------------------------------------------------------------------------

import re as _re

def _catalog_signal_names() -> dict:
    """Return {int_id: signal_name} for all signals in the catalog (for display).

    Used only by ``validate_campaign``; kept separate from ``_campaign_signal_sets``
    to avoid changing its return signature for all callers.
    """
    names: dict = {}
    scan_kwargs: dict = {'ProjectionExpression': 'signal_id, signal_name'}
    while True:
        resp = signal_catalog_table.scan(**scan_kwargs)
        for it in resp.get('Items', []):
            raw_id = it.get('signal_id')
            raw_name = it.get('signal_name')
            if raw_id is None:
                continue
            try:
                names[int(raw_id)] = str(raw_name) if raw_name is not None else f'signal_{int(raw_id)}'
            except (ValueError, TypeError):
                continue
        last_key = resp.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key
    return names


def _build_display(expr: str, catalog_names: dict) -> str:
    """Replace every signal(N) token in *expr* with 'Name (N)' using catalog_names."""
    def _replace(m: '_re.Match') -> str:
        try:
            n = int(m.group(1))
        except ValueError:
            return m.group(0)
        name = catalog_names.get(n)
        if name:
            return f'{name} ({n})'
        return m.group(0)
    # The grammar's whitespace (space, \t \n \r \f \v) may sit inside and before the parentheses; re.ASCII keeps \s
    # and \d to the ASCII characters the grammar's tokenizer accepts (review g4-5 cycle 1 W4).
    return _re.sub(r'\bsignal\s*\(\s*(\d+)\s*\)', _replace, expr, flags=_re.ASCII)


def get_agent_features(event):
    """``GET /api/v1/campaigns/agent-features``: what this deployment's FWE agent accepts (spec D12, T7.2).

    The wizard reads it before the operator fills in the event-capture and store-and-forward sections, so a section
    the validators would refuse is shown disabled with the reason, rather than failing on submit. Returns::

        {features: {custom_function_examples, named_signal_interface, store_and_forward,
                    obd_pids, someip_collection, uds_dtc_fetch, condition_based_fetch,
                    include_active_dtcs, upload_on_request},
         bufferAboveOne: false,
         fetch: {min_trigger_interval_ms: int},
         storeAndForward: {maxPartitionBytes, maxCarBytes, maxTimeToLiveSeconds},
         reasons: {<key>: <message> for every switch that is off}}

    Read-only; the ``/campaigns`` dispatcher has already checked campaign read access. The values come from the same
    ``fwe_agent.json`` the validators read, and ``bufferAboveOne`` follows the lake flag
    (``_fwe_lake_enabled()``), so this endpoint cannot say "on" where a validator says "off".
    """
    cfg = campaign_validation._agent_config()
    cfg_feats = cfg.get('features', {})
    feats = {k: cfg_feats.get(k) is True
             for k in (
                 'custom_function_examples', 'named_signal_interface', 'store_and_forward',
                 'obd_pids', 'someip_collection', 'uds_dtc_fetch', 'condition_based_fetch',
                 'include_active_dtcs', 'upload_on_request',
             )}
    snf = cfg.get('store_and_forward', {})
    min_trigger_ms = int((cfg.get('fetch') or {}).get('min_trigger_interval_ms', 5000))
    buffer_above_one = _fwe_lake_enabled()
    reasons = {}
    if not feats['custom_function_examples']:
        reasons['custom_function_examples'] = (
            "Custom functions (math and multi_rising_edge_trigger) are not enabled in this deployment's FWE agent "
            "(feature custom_function_examples)")
    if not feats['store_and_forward']:
        reasons['store_and_forward'] = (
            "Store and forward is not enabled in this deployment's FWE agent (feature store_and_forward)")
    if not feats['named_signal_interface']:
        reasons['named_signal_interface'] = (
            "The agent's named-signal interface is not enabled (feature named_signal_interface); "
            "MultiRisingEdgeTrigger values are not decoded")
    if not feats['obd_pids']:
        reasons['obd_pids'] = (
            "OBD-II signals are not enabled in this deployment's FWE agent (feature obd_pids)")
    if not feats['someip_collection']:
        reasons['someip_collection'] = (
            "SOME/IP collection is not enabled in this deployment's FWE agent (feature someip_collection)")
    if not feats['uds_dtc_fetch']:
        reasons['uds_dtc_fetch'] = (
            "UDS DTC fetch is not enabled in this deployment's FWE agent (feature uds_dtc_fetch)")
    if not feats['condition_based_fetch']:
        reasons['condition_based_fetch'] = (
            "Condition-based fetch is not enabled in this deployment's FWE agent (feature condition_based_fetch)")
    if not feats['include_active_dtcs']:
        reasons['include_active_dtcs'] = (
            "Active DTC reporting is not enabled in this deployment's FWE agent (feature include_active_dtcs)")
    elif not buffer_above_one:
        # Feature is on but the lake is off: SEND_ACTIVE_DTCS would be refused at validate time.
        reasons['include_active_dtcs_lake'] = _ACTIVE_DTCS_NEEDS_LAKE_MSG
    if not feats['upload_on_request']:
        reasons['upload_on_request'] = (
            "Upload on request is not enabled in this deployment's FWE agent (feature upload_on_request)")
    if not buffer_above_one:
        reasons['bufferAboveOne'] = _MULTI_SAMPLE_LAKE_MSG
    return response(200, {
        'features': feats,
        'bufferAboveOne': buffer_above_one,
        'fetch': {'min_trigger_interval_ms': min_trigger_ms},
        'sampleBufferCap': campaign_validation.sample_buffer_cap(),
        'storeAndForward': {
            'maxPartitionBytes': int(snf.get('max_partition_bytes', 0)),
            'maxCarBytes': int(snf.get('max_car_bytes', 0)),
            'maxTimeToLiveSeconds': int(snf.get('max_time_to_live_seconds', 0)),
        },
        'reasons': reasons,
    })


def validate_campaign(event):
    """Dry-run validation for campaign content. POST /api/v1/campaigns/validate.

    Runs create's validation and authorization (authorization is enforced by the
    dispatcher before this function is called); returns::

        {ok, errors, warnings, tree, depth, display, partitions}

    ``errors``  — list of {code, message} dicts; empty when ok=true.
    ``warnings`` — list of {code, message} dicts (undecodable / duplicate signals).
    ``tree``    — parse tree dict from condition_grammar, or null for TIME_BASED.
    ``depth``   — integer built-depth, or null for TIME_BASED.
    ``display`` — conditionExpression with every signal(N) replaced by Name (N).
    ``partitions`` — list of ``{id, uploadTree, uploadDepth, uploadDisplay}`` for every
        store-and-forward partition in ``dataPartitions`` (empty list for non-S&F); each
        tree is the ``parse_condition_tree`` output of the partition's
        ``uploadOptions.expression`` (null when the expression cannot be parsed —
        the ``errors`` list already carries the reason).  T7.1 renders these trees
        back into its builder without parsing text in TypeScript (spec D5).

    Writes nothing.  Auth is already checked by the ``/campaigns`` dispatcher.
    """
    body = json.loads(event.get('body', '{}'))
    name = body.get('campaignName') or body.get('name')
    if not name:
        return response(400, {
            'ok': False,
            'error': 'campaignName is required',
            'errors': [{'code': 'CAMPAIGN_NAME_REQUIRED', 'message': 'campaignName is required'}],
        })

    name_error = campaign_names.create_name_error(name, bool(body.get('eventRef')))
    if name_error:
        return response(400, {
            'ok': False,
            'error': name_error,
            'errors': [{'code': 'CAMPAIGN_NAME_INVALID', 'message': name_error}],
        })

    # Retire spec D4: any non-blank decoderManifestId → 400 MANIFEST_ID_UNSUPPORTED (no baseline exemption)
    try:
        campaign_manifests.legacy_manifest_field(body)
    except campaign_manifests.ManifestRefusal as exc:
        return response(400, {
            'ok': False,
            'error': str(exc),
            'errors': [{'code': exc.code, 'message': str(exc)}],
        })

    # Authorization: same as create (spec D7, "dry run with create's authorization").
    try:
        _derive_owner(event)
    except _Unauthorized as exc:
        return response(400, {
            'ok': False,
            'error': str(exc),
            'errors': [{'code': 'OWNER_DERIVATION_FAILED', 'message': str(exc)}],
        })

    # Build content dict the same way create does.
    cs_raw = body.get('collectionScheme')
    if isinstance(cs_raw, dict) and cs_raw:
        scheme_for_content = dict(cs_raw)
    else:
        scheme_for_content = {'type': body.get('type', 'TIME_BASED')}
        for lk in ('periodMs', 'conditionExpression', 'minimumIntervalMs', 'triggerMode'):
            if lk in body:
                scheme_for_content[lk] = body[lk]

    _KNOWN_BODY_KEYS = frozenset({
        'campaignName', 'name', 'decoderManifestId', 'description',
        'eventRef', 'type', 'collectionScheme', 'periodMs',
        'conditionExpression', 'minimumIntervalMs', 'triggerMode',
        'signalsToCollect', 'signalsToFetch', 'restrictToDecoderManifest',
        'startTime', 'expiryTime',  # spec 2026-12-23-campaign-schedule D1: checked by campaign_schedule
    })
    content: dict = {
        'collectionScheme': scheme_for_content,
        'signalsToCollect': body.get('signalsToCollect', []),
    }
    if 'signalsToFetch' in body:
        content['signalsToFetch'] = body['signalsToFetch']
    for k, v in body.items():
        if k not in _KNOWN_BODY_KEYS:
            content[k] = v

    # 2c validation pattern: cross-model context, pin check, then validate (D5)
    try:
        ctx = _manifest_context()
        pin = ctx.check_pin(body.get('restrictToDecoderManifest'))
    except campaign_manifests.ManifestRefusal as exc:
        return response(400, {
            'ok': False,
            'error': str(exc),
            'errors': [{'code': exc.code, 'message': str(exc)}],
        })

    catalog_ids = _catalog_signal_ids() | ctx.known_signal_ids()
    manifest_ids, string_ids = ctx.validation_sets(pin)
    vr = campaign_validation.validate_campaign_content(
        content, catalog_signal_ids=catalog_ids, manifest_signal_ids=manifest_ids,
        string_signal_ids=string_ids, campaign_name=name,
    )

    # coverageByModel: include pin in content when set
    coverage_content = {**vr.normalized, 'restrictToDecoderManifest': pin} if pin else vr.normalized
    coverage = ctx.coverage(coverage_content, campaign_name=name)

    # Build tree/depth from the condition expression (CONDITION_BASED only).
    cond_tree = None
    cond_depth = None
    cond_expr = scheme_for_content.get('conditionExpression', '')
    if scheme_for_content.get('type') == 'CONDITION_BASED' and isinstance(cond_expr, str) and cond_expr:
        from condition_grammar import ConditionError as _CE
        from condition_grammar import parse_condition_tree as _pct
        try:
            _t, _d, _, _ = _pct(
                cond_expr,
                manifest_signal_ids=manifest_ids,
                string_signal_ids=string_ids,
            )
            cond_tree = _t
            cond_depth = _d
        except _CE:
            pass  # errors already captured by validate_campaign_content

    # Build display string.
    catalog_names = _catalog_signal_names()
    display = _build_display(cond_expr if isinstance(cond_expr, str) else '', catalog_names)

    # Per-partition upload-condition trees (T7.0, spec D5).  The UI's builder uses
    # the tree rather than parsing the expression in TypeScript.  Partitions whose
    # structural checks failed above (missing storageOptions, missing uploadOptions
    # map, wrong value types) still appear here when they carry a string
    # ``uploadOptions.expression``; otherwise they are included with nulls so the
    # UI can line a row up against its error.  A parse that raises leaves the
    # fields null — the reason is in ``errors`` (same expression, same reader).
    from condition_grammar import ConditionError as _CE_U
    from condition_grammar import parse_condition_tree as _pct_u
    partitions_out: list = []
    partitions_raw = scheme_for_content.get('dataPartitions')
    if isinstance(partitions_raw, list):
        for part in partitions_raw:
            if not isinstance(part, dict):
                continue
            pid = part.get('id')
            upload = part.get('uploadOptions')
            u_expr = upload.get('expression') if isinstance(upload, dict) else None
            u_tree = None
            u_depth: object = None
            u_display = None
            if isinstance(u_expr, str) and u_expr:
                try:
                    _t2, _d2, _, _ = _pct_u(
                        u_expr,
                        manifest_signal_ids=frozenset(),  # uploadOptions already validated above
                        string_signal_ids=string_ids,
                    )
                    u_tree = _t2
                    u_depth = _d2
                except _CE_U:
                    pass
                u_display = _build_display(u_expr, catalog_names)
            partitions_out.append({
                'id': pid if isinstance(pid, str) else None,
                'uploadTree': u_tree,
                'uploadDepth': u_depth,
                'uploadDisplay': u_display,
            })

    # Warnings: undecodable and duplicate signals; non-fatal validator warnings (e.g. FETCH_ALWAYS_INTERVAL).
    warnings = []
    for sid in vr.undecodable_signals:
        warnings.append({'code': 'SIGNAL_UNDECODABLE', 'message': f'signal {sid} is not decodable by the manifest'})
    for sid in vr.duplicate_signals:
        warnings.append({'code': 'SIGNAL_DUPLICATE', 'message': f'signal {sid} appears more than once in signalsToCollect'})
    for _w_code, _w_msg in vr.warnings:
        warnings.append({'code': _w_code, 'message': _w_msg})

    errors_out = [{'code': c, 'message': m} for c, m in vr.errors]
    if not vr.errors:
        # Same per-car cap check as create (this campaign's own partitions; D11).
        all_errors = (
            _snf_car_cap_errors(name, vr.normalized['collectionScheme'])
            + _multi_sample_lake_check(vr.normalized)   # T8.2 MUST 2: lake gate
            + _active_dtcs_lake_check(vr.normalized)    # T4.3: ACTIVE_DTCS_NEEDS_LAKE
            + _campaign_alone_estimator_errors(vr.normalized)  # T8.2 fix A: campaign-alone estimator
            # T8.2 MUST 3: per-car estimator; no vins for a dry-run, so returns []
        )
        errors_out = [{'code': c, 'message': m} for c, m in all_errors]

    # Spec 2026-12-23-campaign-schedule D1: the same schedule refusal create applies.
    try:
        campaign_schedule.resolve(body, None)
    except campaign_schedule.ScheduleError as exc:
        errors_out.append({'code': exc.code, 'message': exc.message})

    out = {
        'ok': not bool(errors_out),
        'errors': errors_out,
        'warnings': warnings,
        'tree': cond_tree,
        'depth': cond_depth,
        'display': display,
        'partitions': partitions_out,
        'coverageByModel': coverage,
    }
    return response(200, out)


def _put_coverage_content(normalized: dict, stored_row: dict, pin: "str | None") -> dict:
    """Build the content dict for PUT's coverageByModel (W1).

    Includes the stored row's legacy decoderManifestId so an unpinned row carrying any
    non-blank value shows LEGACY_MANIFEST_ID on every model (the processor sees the
    stored value and routes it the same way). A pin supersedes the legacy value (rule 1).
    """
    out = {**normalized}
    _legacy = stored_row.get('decoderManifestId') if stored_row else None
    if isinstance(_legacy, str) and _legacy.strip():
        out['decoderManifestId'] = _legacy
    if pin:
        out['restrictToDecoderManifest'] = pin
    return out


def estimate_campaign(event):
    """Dry-run campaign estimator.  POST /api/v1/campaigns/estimate.

    Same body parsing and content validation as ``/validate``, plus optional
    ``vins`` list (up to 50 strings).  Fleet-operators may only name VINs that
    belong to their own fleets; multi-fleet operators (two or more
    ``custom:fleetIds`` entries) are supported — owner derivation is not
    required for a read-only estimate.  Read-only: writes nothing.

    Returns 200::

        {lakeEnabled, sampleBufferCap,
         campaign: {estimate, refusals, warnings, aggregate},
         cars: [{vin, refusals, warnings, aggregate}],
         refusals: [distinct codes]}
    """
    body = json.loads(event.get('body', '{}'))

    # -- Validate input (same as /validate) ----------------------------------
    name = body.get('campaignName') or body.get('name')
    if not name:
        return response(400, {
            'ok': False,
            'error': 'campaignName is required',
            'errors': [{'code': 'CAMPAIGN_NAME_REQUIRED', 'message': 'campaignName is required'}],
        })

    name_error = campaign_names.create_name_error(name, bool(body.get('eventRef')))
    if name_error:
        return response(400, {
            'ok': False,
            'error': name_error,
            'errors': [{'code': 'CAMPAIGN_NAME_INVALID', 'message': name_error}],
        })

    if 'signalsToFetch' in body:
        return response(400, {
            'ok': False,
            'error': 'signalsToFetch is not allowed on estimate',
            'errors': [{'code': 'FETCH_ON_CREATE', 'message': 'signalsToFetch is not allowed on estimate'}],
        })

    # As /validate: decoderManifestId is optional and any non-blank value is refused (MANIFEST_ID_UNSUPPORTED,
    # retire spec D4).
    try:
        campaign_manifests.legacy_manifest_field(body)
    except campaign_manifests.ManifestRefusal as exc:
        return response(400, {
            'ok': False,
            'error': str(exc),
            'errors': [{'code': exc.code, 'message': str(exc)}],
        })

    # Fleet identity, before reading anything: no owner is derived (a read-only estimate names no owner),
    # so a fleet operator of several fleets is admitted (issue 2026-12-07-estimate-refuses-multi-fleet-operators).
    try:
        caller_fleets = _caller_fleet_id(event)
    except _Unauthorized as exc:
        return response(403, {'error': f'Fleet identity unresolvable: {exc}'})

    cs_raw = body.get('collectionScheme')
    if isinstance(cs_raw, dict) and cs_raw:
        scheme_for_content = dict(cs_raw)
    else:
        scheme_for_content = {'type': body.get('type', 'TIME_BASED')}
        for lk in ('periodMs', 'conditionExpression', 'minimumIntervalMs', 'triggerMode'):
            if lk in body:
                scheme_for_content[lk] = body[lk]

    _KNOWN_BODY_KEYS = frozenset({
        'campaignName', 'name', 'decoderManifestId', 'description',
        'eventRef', 'type', 'collectionScheme', 'periodMs',
        'conditionExpression', 'minimumIntervalMs', 'triggerMode',
        'signalsToCollect', 'signalsToFetch', 'vins', 'restrictToDecoderManifest',
        'startTime', 'expiryTime',  # spec 2026-12-23-campaign-schedule D1 (no car effect on an estimate)
    })
    content: dict = {
        'collectionScheme': scheme_for_content,
        'signalsToCollect': body.get('signalsToCollect', []),
    }
    for k, v in body.items():
        if k not in _KNOWN_BODY_KEYS:
            content[k] = v

    # 2c validation pattern (as /validate): cross-model context, optional pin, then validate.
    try:
        ctx = _manifest_context()
        pin = ctx.check_pin(body.get('restrictToDecoderManifest'))
    except campaign_manifests.ManifestRefusal as exc:
        return response(400, {
            'ok': False,
            'error': str(exc),
            'errors': [{'code': exc.code, 'message': str(exc)}],
        })
    catalog_ids = _catalog_signal_ids() | ctx.known_signal_ids()
    manifest_ids, string_ids = ctx.validation_sets(pin)

    vr = campaign_validation.validate_campaign_content(
        content, catalog_signal_ids=catalog_ids, manifest_signal_ids=manifest_ids,
        string_signal_ids=string_ids, campaign_name=name,
    )
    if vr.errors:
        return response(400, {
            'error': vr.errors[0][1],
            'errors': [{'code': c, 'message': m} for c, m in vr.errors],
        })

    # -- Parse vins ----------------------------------------------------------
    vins_raw = body.get('vins')
    if vins_raw is None:
        vins = []
    elif not isinstance(vins_raw, list):
        return response(400, {
            'error': 'vins must be a list',
            'errors': [{'code': 'VINS_NOT_A_LIST', 'message': 'vins must be a list'}],
        })
    elif len(vins_raw) > 50:
        return response(400, {
            'error': 'vins must have at most 50 entries',
            'errors': [{'code': 'VINS_TOO_MANY', 'message': 'vins must have at most 50 entries'}],
        })
    elif not all(isinstance(v, str) and 0 < len(v) <= 64 for v in vins_raw):
        return response(400, {
            'error': 'each vin must be a non-empty string of at most 64 characters',
            'errors': [{'code': 'VIN_INVALID',
                        'message': 'each vin must be a non-empty string of at most 64 characters'}],
        })
    else:
        vins = list(dict.fromkeys(vins_raw))

    # -- Fleet-operator VIN visibility check (caller_fleets resolved above) --
    if caller_fleets is not _CALLER_FLEET_UNRESTRICTED and vins:
        fleet_values = {f'fleet:{fid}' for fid in caller_fleets}
        for vin in vins:
            vin_fleet = _lookup_vin_fleet_id(vin)
            # One message for "unknown" and "another fleet's car": a read-only dry run must not tell a
            # fleet operator which fleet owns a VIN it can't see.
            if vin_fleet is None or f'fleet:{vin_fleet}' not in fleet_values:
                return response(403, {'error': f'Forbidden: VIN {vin[:32]!r} is not in your fleets'})

    # -- Campaign-alone estimate ---------------------------------------------
    import campaign_options as _campaign_options
    import fwe_collection_estimate as _fce

    profile_data = _fce.load_profile_data()
    this_entry = _campaign_options.estimator_groups(vr.normalized)
    _snf_cfg = campaign_validation._agent_config().get("store_and_forward") or {}
    _fwd_rate_raw = _snf_cfg.get("forward_records_per_s")
    forward_records_per_s = float(_fwd_rate_raw) if _fwd_rate_raw else None
    campaign_result = _fce.estimate(
        [this_entry], profile_data, lake_enabled=_fwe_lake_enabled(),
        forward_records_per_s=forward_records_per_s,
    )

    # -- Per-VIN estimates ---------------------------------------------------
    car_results: list = []
    if vins:
        running = _all_pages(
            campaigns_table.query,
            IndexName='status-index',
            KeyConditionExpression='#s = :s',
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues={':s': 'RUNNING'},
        )
        all_target_rows = [r for r in running if r.get('targetArn') == 'all']
        by_vin: dict = {}
        for r in running:
            t = r.get('targetArn', '')
            if isinstance(t, str) and t.startswith('vehicle:'):
                by_vin.setdefault(t[len('vehicle:'):], []).append(r)

        for vin in vins:
            car_campaigns: list = []
            for row in all_target_rows + by_vin.get(vin, []):
                rname = row.get('campaignName') or row.get('campaignId')
                if rname == name:
                    continue
                row_content = {
                    'collectionScheme': row.get('collectionScheme', {}),
                    'signalsToCollect': row.get('signalsToCollect', []),
                }
                try:
                    entry = _campaign_options.estimator_groups(row_content)
                except Exception:
                    logger.warning('estimate per-vin: skipping unreadable row for campaign %s', rname)
                    continue
                ui = entry.get('upload_interval_s')
                if ui is not None and ui <= 0:
                    logger.warning('estimate per-vin: skipping unreadable row for campaign %s', rname)
                    continue
                car_campaigns.append(entry)
            car_campaigns.append(this_entry)
            car_result = _fce.estimate(
                car_campaigns, profile_data, lake_enabled=_fwe_lake_enabled(),
                forward_records_per_s=forward_records_per_s,
            )
            car_results.append({
                'vin': vin,
                'refusals': [
                    r for r in car_result['refusals']
                    if r.get('code') != 'MULTI_SAMPLE_NEEDS_LAKE'
                ],
                'warnings': car_result['warnings'],
                'aggregate': car_result['aggregate'],
            })

    # -- Build response ------------------------------------------------------
    all_codes = [r.get('code') for r in campaign_result['refusals']]
    for car in car_results:
        all_codes.extend(r.get('code') for r in car['refusals'])
    distinct_codes = list(dict.fromkeys(c for c in all_codes if c))

    return response(200, {
        'lakeEnabled': _fwe_lake_enabled(),
        'sampleBufferCap': campaign_validation.sample_buffer_cap(),
        'campaign': {
            'estimate': campaign_result['per_campaign'][0] if campaign_result['per_campaign'] else {},
            'refusals': campaign_result['refusals'],
            'warnings': campaign_result['warnings'],
            'aggregate': campaign_result['aggregate'],
        },
        'cars': car_results,
        'refusals': distinct_codes,
    })


def update_campaign(event):
    """Update campaign template or assignment row (Design C, D2).

    Three paths:

    1. **Status-only / description-only** (no content keys in the body):
       behaves exactly as today — single row, ownership-checked, no validation.

    2. **Content edit on an assignment row that has a template** (targetArn !=
       'template' and a template row exists for campaignName):
       refused with 409 — "edit the template; its assignments follow it".

    3. **Content edit on a template row**:
       validate → paginated scan for all assignment rows → ownership-check every
       row → write template then each assignment row (conditional on
       attribute_exists).  Response lists updated, previouslyDrifted, vanished
       rows, undecodableSignals and duplicateSignals.

    Content edit on an assignment row that has *no* template (e.g. per-vehicle
    uds-dtc rows) falls into path 3 logic adapted for a single row.
    """
    body = json.loads(event.get('body', '{}'))
    campaign_id = body.get('campaignId')
    if not campaign_id:
        return response(400, {'error': 'campaignId is required'})
    # Spec 2026-12-10 S12: only the critical-event compiler's role edits cms-critical-* rows.
    critical_error = campaign_names.critical_name_error(campaign_id, body.get('campaignName'))
    if critical_error:
        return response(400, {'error': critical_error})

    # Decide whether the body carries any "content keys" — anything that is not
    # a pure status/description/routing field.
    _NON_CONTENT_KEYS = frozenset({'campaignId', 'status', 'description'})
    body_has_content = any(k not in _NON_CONTENT_KEYS for k in body)

    # Fetch the target row for ownership check and type determination.
    row = campaigns_table.get_item(Key={'campaignId': campaign_id}).get('Item')
    if row is None:
        return response(404, {'error': f'Campaign {campaign_id} not found'})
    critical_error = campaign_names.critical_name_error(row.get('campaignName'))
    if critical_error:
        return response(400, {'error': critical_error})
    try:
        _check_campaign_ownership(row, event)
    except _Unauthorized:
        return response(403, {'error': 'Forbidden: cannot modify this campaign'})

    # ------------------------------------------------------------------
    # Path 1: Status-only / description-only (unchanged behaviour)
    # ------------------------------------------------------------------
    if not body_has_content:
        # Resuming a store-and-forward row puts its partitions back on the car: the per-car cap applies (D11).
        if body.get('status') == 'RUNNING' and row.get('status') != 'RUNNING':
            # W3: active-DTCs lake check on resume — applies to any campaign re-activated, not just S&F.
            _resume_dtcs_check = {
                'collectionScheme': row.get('collectionScheme', {}),
                'signalsToCollect': row.get('signalsToCollect', []),
            }
            dtcs_errors = _active_dtcs_lake_check(_resume_dtcs_check)  # T4.3 W3
            if dtcs_errors:
                return _cap_refusal(dtcs_errors)
            vins, all_cars = _snf_targets([{**row, 'status': 'RUNNING'}])
            if vins or all_cars:
                cap_errors = _snf_car_cap_errors(
                    row.get('campaignName') or campaign_id, row.get('collectionScheme'),
                    vins=vins, all_cars=all_cars)
                if cap_errors:
                    return _cap_refusal(cap_errors)
                # T8.2 MUST 2: lake gate for resume (uses the row's stored scheme).
                _resume_content = {
                    'collectionScheme': row.get('collectionScheme', {}),
                    'signalsToCollect': row.get('signalsToCollect', []),
                }
                lake_errors = _multi_sample_lake_check(_resume_content)
                if lake_errors:
                    return _cap_refusal(lake_errors)
                # T8.2 fix A: campaign-alone estimator on resume.
                alone_errors = _campaign_alone_estimator_errors(_resume_content)
                if alone_errors:
                    return _cap_refusal(alone_errors)
                # T8.2 MUST 3: per-car estimator check on resume.
                est_errors = _buffer_cap_errors_for_cars(
                    row.get('campaignName') or campaign_id, _resume_content,
                    vins=vins, all_cars=all_cars)
                if est_errors:
                    return _cap_refusal(est_errors)
        update_expr = []
        attr_values: dict = {}
        attr_names: dict = {}

        if 'status' in body:
            update_expr.append('#s = :s')
            attr_names['#s'] = 'status'
            attr_values[':s'] = body['status']
        if 'description' in body:
            update_expr.append('description = :d')
            attr_values[':d'] = body['description']

        update_expr.append('lastUpdated = :lu')
        attr_values[':lu'] = datetime.now(timezone.utc).isoformat()

        # owner is attribution established at creation — not updated here.
        # ConditionExpression prevents upsert-creating a partial row.
        try:
            campaigns_table.update_item(
                Key={'campaignId': campaign_id},
                UpdateExpression='SET ' + ', '.join(update_expr),
                ExpressionAttributeValues=attr_values,
                ConditionExpression='attribute_exists(campaignId)',
                **({"ExpressionAttributeNames": attr_names} if attr_names else {})
            )
        except campaigns_table.meta.client.exceptions.ConditionalCheckFailedException:
            return response(404, {'error': f'Campaign {campaign_id} not found'})
        return response(200, {'campaignId': campaign_id, 'updated': True})

    # ------------------------------------------------------------------
    # Path 2 / 3: Content edit
    # ------------------------------------------------------------------
    target_arn = row.get('targetArn')
    campaign_name = row.get('campaignName', campaign_id)

    if target_arn != 'template':
        # This is an assignment row.  Check if a template exists for it.
        tmpl_check = campaigns_table.get_item(
            Key={'campaignId': campaign_name}
        ).get('Item')
        if tmpl_check and tmpl_check.get('targetArn') == 'template':
            # Path 2: refuse direct content edits when a template owns this row.
            return response(409, {'error': 'edit the template; its assignments follow it'})
        # No template — treat this row as its own "template" for the single-row
        # validated edit below.
        is_template = False
    else:
        is_template = True
        campaign_name = campaign_id  # for a template campaignId == campaignName

    # Build merged content (body overlays the stored row content).
    # Retire spec D4: any non-blank body decoderManifestId → 400 MANIFEST_ID_UNSUPPORTED, before any read or write.
    # Pin (restrictToDecoderManifest): body value if key present (null/blank → clear), else stored row's.
    try:
        campaign_manifests.legacy_manifest_field(body)
        ctx = _manifest_context()
        _pin_raw = body['restrictToDecoderManifest'] if 'restrictToDecoderManifest' in body else row.get('restrictToDecoderManifest')
        pin = ctx.check_pin(_pin_raw)
    except campaign_manifests.ManifestRefusal as exc:
        return _manifest_refusal_response(exc)
    # Whether the body explicitly cleared the pin (null/blank key present).
    _clear_pin = pin is None and 'restrictToDecoderManifest' in body

    # W1: refuse before any write when the edit would leave a template unpinned with a
    # stored decoderManifestId (any non-blank value; retire spec D4 has no baseline exemption).  The assignment rows would widen to every
    # model and coverageByModel would report LEGACY_MANIFEST_ID on all of them, while
    # the rows themselves are written without that field (the 2c hard rule).  The only
    # remedy is to set a pin or remove the legacy field, so we refuse 400 here.
    # Only fires when the body explicitly clears an existing pin (_clear_pin=True):
    # a template that was always unpinned is covered by assign_campaign's refusal at
    # row-write time, so clearing a pin is the only way to reach this state.
    if is_template and _clear_pin:
        _stored_legacy = row.get('decoderManifestId')
        if isinstance(_stored_legacy, str) and _stored_legacy.strip():
            _san = campaign_validation._sanitize_manifest_id(_stored_legacy.strip())
            _legacy_reason = f"LEGACY_MANIFEST_ID: {_san}; remove it, or set restrictToDecoderManifest"
            return response(400, {
                'error': _legacy_reason,
                'errors': [{'code': 'LEGACY_MANIFEST_ID', 'message': _legacy_reason}],
            })

    merged_scheme = body.get('collectionScheme', row.get('collectionScheme', {}))
    merged_signals = body.get('signalsToCollect', row.get('signalsToCollect', []))

    _KNOWN_UPDATE_KEYS = frozenset({
        'campaignId', 'status', 'description',
        'decoderManifestId', 'restrictToDecoderManifest', 'collectionScheme',
        'signalsToCollect', 'signalsToFetch',
        'startTime', 'expiryTime',  # spec 2026-12-23-campaign-schedule D1: checked by campaign_schedule
    })
    content: dict = {
        'collectionScheme': merged_scheme,
        'signalsToCollect': merged_signals,
    }
    # signalsToFetch: body replaces stored (absent key keeps stored, empty list clears, null refused by validator).
    if 'signalsToFetch' in body:
        content['signalsToFetch'] = body['signalsToFetch']  # None → validator refuses; [] → clears; value → replaces
    elif row.get('signalsToFetch') is not None:
        content['signalsToFetch'] = row['signalsToFetch']
    # Pass any unknown (FWE-only option) keys through to the validator (D5).
    for k, v in body.items():
        if k not in _KNOWN_UPDATE_KEYS:
            content[k] = v

    # Validate content (D5).
    catalog_ids = _catalog_signal_ids() | ctx.known_signal_ids()
    manifest_ids, string_ids = ctx.validation_sets(pin)
    vr = campaign_validation.validate_campaign_content(
        content, catalog_signal_ids=catalog_ids, manifest_signal_ids=manifest_ids,
        string_signal_ids=string_ids, campaign_name=campaign_name,
    )
    if vr.errors:
        return response(400, {
            'error': vr.errors[0][1],
            'errors': [{'code': c, 'message': m} for c, m in vr.errors],
        })
    py_refusal = _python_script_refusal(content)
    if py_refusal:
        return py_refusal

    norm_scheme = vr.normalized['collectionScheme']
    norm_signals = vr.normalized['signalsToCollect']
    norm_fetch = vr.normalized.get('signalsToFetch')

    # Spec 2026-12-23-campaign-schedule D1: body times overlay the stored ones (null clears), before any write.
    try:
        _schedule = campaign_schedule.resolve(body, row)
    except campaign_schedule.ScheduleError as exc:
        return response(400, {'error': exc.message, 'errors': [{'code': exc.code, 'message': exc.message}]})

    if not is_template and not row.get('campaignName') and norm_scheme.get('dataPartitions'):
        # CampaignSyncProcessor names a store-and-forward scheme's storage directory after the row's campaignName and
        # refuses a row without one, so the API must not fall back to campaignId here (review g1-4 Suggestion).
        msg = ('dataPartitions: this campaign row has no campaignName, which a store-and-forward campaign needs '
               '(it names the storage directory on the car)')
        return response(400, {'error': msg, 'errors': [{'code': 'PARTITION_NAME_INVALID', 'message': msg}]})

    def _content_update_kwargs(cid: str, *, is_assignment: bool = False, target: dict | None = None) -> dict:
        """Build the update_item kwargs for a content write on ``cid``.

        is_assignment=True: description/status are not propagated; when the
        template has no signalsToFetch, a REMOVE clause is added so that any
        existing signalsToFetch on the assignment is cleared.
        ConditionExpression must be passed inline at every call site so the
        write-site guard recognises the safe pattern.
        """
        upd = [
            'collectionScheme = :cs',
            'signalsToCollect = :sig',
            'contentUpdatedAt = :cat',
            'lastUpdated = :lu',
        ]
        avals: dict = {
            ':cs': norm_scheme,
            ':sig': norm_signals,
            ':cat': _now_iso,
            ':lu': _now_iso,
        }
        anames: dict = {}
        if not is_assignment:
            body_description = body.get('description')
            body_status = body.get('status')
            if body_description is not None:
                upd.append('description = :desc')
                avals[':desc'] = body_description
            if body_status is not None:
                upd.append('#s = :s')
                anames['#s'] = 'status'
                avals[':s'] = body_status
        remove_attrs: list = []
        if norm_fetch:  # non-empty list → SET on all rows
            upd.append('signalsToFetch = :sf')
            avals[':sf'] = norm_fetch
        elif norm_fetch is not None or is_assignment:
            # Empty list (body explicit clear) or assignment syncing with template having no fetch
            remove_attrs.append('signalsToFetch')
        # D5: pin propagation — SET on all rows when present; REMOVE on assignments when absent;
        # REMOVE on template only when body explicitly cleared it.
        if pin is not None:
            upd.append('restrictToDecoderManifest = :pin')
            avals[':pin'] = pin
        elif is_assignment:
            remove_attrs.append('restrictToDecoderManifest')
        elif _clear_pin:
            remove_attrs.append('restrictToDecoderManifest')
        # Spec 2026-12-23-campaign-schedule D2: the resolved schedule on every row the edit writes. A default
        # (None) is REMOVEd only where it would change something (the body cleared it, or the row has one), so an
        # unscheduled edit writes the same expression as before.
        for _key, _ph in ((campaign_schedule.START_KEY, 'st'), (campaign_schedule.EXPIRY_KEY, 'et')):
            _val = _schedule[_key]
            if _val is not None:
                upd.append(f'#{_ph} = :{_ph}')
                anames[f'#{_ph}'] = _key
                avals[f':{_ph}'] = _val
            elif _key in body or (target or {}).get(_key) is not None:
                remove_attrs.append(f'#{_ph}')
                anames[f'#{_ph}'] = _key
        update_expr = 'SET ' + ', '.join(upd)
        if remove_attrs:
            update_expr += ' REMOVE ' + ', '.join(remove_attrs)
        result: dict = {
            'Key': {'campaignId': cid},
            'UpdateExpression': update_expr,
            'ExpressionAttributeValues': avals,
        }
        if anames:
            result['ExpressionAttributeNames'] = anames
        return result

    _now_iso = datetime.now(timezone.utc).isoformat()

    if not is_template:
        # ------------------------------------------------------------------
        # Single-row validated edit (assignment with no template).
        # ------------------------------------------------------------------
        # The edit may also set ``status`` (``_content_update_kwargs`` writes it), so the cars it reaches follow the
        # status the row will have after the write: a content edit that resumes a SUSPENDED row is cap-checked, and
        # one that suspends a RUNNING row is not (review g4-5 cycle 1 W1).
        _status_after = body.get('status') if body.get('status') is not None else row.get('status')
        vins, all_cars = _snf_targets([{**row, 'status': _status_after}])
        cap_errors = _snf_car_cap_errors(campaign_name, norm_scheme, vins=vins, all_cars=all_cars)
        if cap_errors:
            return _cap_refusal(cap_errors)
        # T8.2 MUST 2 & 3: lake gate, campaign-alone estimator, and per-car estimator for single-row content edit.
        lake_errors = _multi_sample_lake_check(vr.normalized)
        if lake_errors:
            return _cap_refusal(lake_errors)
        dtcs_errors = _active_dtcs_lake_check(vr.normalized)  # T4.3
        if dtcs_errors:
            return _cap_refusal(dtcs_errors)
        alone_errors = _campaign_alone_estimator_errors(vr.normalized)  # T8.2 fix A
        if alone_errors:
            return _cap_refusal(alone_errors)
        est_errors = _buffer_cap_errors_for_cars(campaign_name, vr.normalized,
                                                 vins=vins, all_cars=all_cars)
        if est_errors:
            return _cap_refusal(est_errors)
        try:
            campaigns_table.update_item(
                **_content_update_kwargs(campaign_id, target=row),
                ConditionExpression='attribute_exists(campaignId)',
            )
        except campaigns_table.meta.client.exceptions.ConditionalCheckFailedException:
            return response(404, {'error': f'Campaign {campaign_id} not found'})
        _resp_single: dict = {
            'campaignId': campaign_id,
            'updated': True,
            'updatedRows': [campaign_id],
            'scheduleState': campaign_schedule.schedule_state(campaign_schedule.item_fields(_schedule)),
            'previouslyDrifted': [],
            'vanished': [],
            'skipped': [],
            'undecodableSignals': vr.undecodable_signals,
            'duplicateSignals': vr.duplicate_signals,
            'coverageByModel': ctx.coverage(
                _put_coverage_content(vr.normalized, row, pin), campaign_name=campaign_name
            ),
        }
        return response(200, _resp_single)

    # ------------------------------------------------------------------
    # Path 3: Template edit — propagate to all assignment rows.
    # ------------------------------------------------------------------
    # Read every assignment row for this campaign name (paginated scan).
    scan_kwargs: dict = {
        'FilterExpression': 'campaignName = :n',
        'ExpressionAttributeValues': {':n': campaign_name},
    }
    assignment_rows: list = []
    while True:
        resp = campaigns_table.scan(**scan_kwargs)
        for it in resp.get('Items', []):
            if it.get('targetArn') != 'template':
                assignment_rows.append(it)
        last_key = resp.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key

    # Ownership-check every assignment row before writing anything.
    # A single failure refuses the whole operation (all-or-nothing on auth).
    for item in assignment_rows:
        try:
            _check_campaign_ownership(item, event)
        except _Unauthorized:
            return response(403, {'error': 'Forbidden: cannot modify this campaign'})

    # Per-car store-and-forward cap for every car the edit reaches through a RUNNING assignment (D11).
    vins, all_cars = _snf_targets(assignment_rows)
    cap_errors = _snf_car_cap_errors(campaign_name, norm_scheme, vins=vins, all_cars=all_cars)
    if cap_errors:
        return _cap_refusal(cap_errors)
    # T8.2 MUST 2 & 3: lake gate, campaign-alone estimator, and per-car estimator for template content edit.
    lake_errors = _multi_sample_lake_check(vr.normalized)
    if lake_errors:
        return _cap_refusal(lake_errors)
    dtcs_errors = _active_dtcs_lake_check(vr.normalized)  # T4.3
    if dtcs_errors:
        return _cap_refusal(dtcs_errors)
    alone_errors = _campaign_alone_estimator_errors(vr.normalized)  # T8.2 fix A
    if alone_errors:
        return _cap_refusal(alone_errors)
    est_errors = _buffer_cap_errors_for_cars(campaign_name, vr.normalized, vins=vins, all_cars=all_cars)
    if est_errors:
        return _cap_refusal(est_errors)

    # Identify assignment rows whose stored content differed from the template
    # BEFORE this edit.  Normalize both sides so that deduplicated assignment
    # rows (written via the assign path) are not falsely reported as drifted
    # against a raw template that may still carry duplicate signals.
    tmpl_scheme = row.get('collectionScheme', {})
    tmpl_signals = row.get('signalsToCollect', [])
    tmpl_fetch = row.get('signalsToFetch')

    _tmpl_cmp: dict = {
        'collectionScheme': tmpl_scheme,
        'signalsToCollect': tmpl_signals,
    }
    if tmpl_fetch is not None:
        _tmpl_cmp['signalsToFetch'] = tmpl_fetch
    _tmpl_norm = campaign_validation.validate_campaign_content(
        _tmpl_cmp,
        catalog_signal_ids=catalog_ids,
        manifest_signal_ids=manifest_ids,
    ).normalized

    previously_drifted: list = []
    for it in assignment_rows:
        _asgn_cmp: dict = {
            'collectionScheme': it.get('collectionScheme', {}),
            'signalsToCollect': it.get('signalsToCollect', []),
        }
        if it.get('signalsToFetch') is not None:
            _asgn_cmp['signalsToFetch'] = it['signalsToFetch']
        _asgn_norm = campaign_validation.validate_campaign_content(
            _asgn_cmp,
            catalog_signal_ids=catalog_ids,
            manifest_signal_ids=manifest_ids,
        ).normalized
        if (_asgn_norm.get('collectionScheme') != _tmpl_norm.get('collectionScheme') or
                _asgn_norm.get('signalsToCollect') != _tmpl_norm.get('signalsToCollect') or
                it.get('restrictToDecoderManifest') != row.get('restrictToDecoderManifest') or
                campaign_schedule.copy_fields(it) != campaign_schedule.copy_fields(row) or
                _asgn_norm.get('signalsToFetch') != _tmpl_norm.get('signalsToFetch')):
            previously_drifted.append(it['campaignId'])

    # D5: build skipped list — RUNNING vehicle rows whose car would be RESTRICTED by the processor
    # because the template now has a pin pointing at a different manifest than the car's model uses.
    # 'all' rows produce no per-car listing (brief D5; no vehicles scan).
    skipped: list = []
    if pin is not None:
        for it in assignment_rows:
            target = it.get('targetArn', '')
            if not target.startswith('vehicle:') or it.get('status') != 'RUNNING':
                continue
            vin = target[len('vehicle:'):]
            vehicle_item = _vehicles_ddb.get_item(Key={'vehicleId': vin}).get('Item') or {}
            model_name = vehicle_item.get('modelManifestName', '')
            base, unresolved_reason = ctx.base_for_model(model_name)
            if base is None:
                # Retire spec D3: the processor skips this car; report its reason, never a placeholder snapshot.
                skipped.append({
                    'campaignId': it['campaignId'],
                    'vehicleId': vin,
                    'code': 'MANIFEST_UNRESOLVED',
                    'reason': f'MANIFEST_UNRESOLVED: {unresolved_reason}',
                    'unresolvedReason': unresolved_reason,
                })
            elif base != pin:
                snap = ctx.published[base]
                rr = campaign_validation.route_for_manifest(
                    {**vr.normalized, 'restrictToDecoderManifest': pin},
                    snap,
                )
                skipped.append({
                    'campaignId': it['campaignId'],
                    'vehicleId': vin,
                    'code': rr['code'],
                    'reason': rr['reason'],
                })

    # Write the template row first, then each assignment row.
    # Each write is conditional on attribute_exists(campaignId) so a row
    # deleted between our scan and our write is detected and reported as
    # "vanished" rather than silently re-created.
    try:
        campaigns_table.update_item(
            **_content_update_kwargs(campaign_id, target=row),
            ConditionExpression='attribute_exists(campaignId)',
        )
    except campaigns_table.meta.client.exceptions.ConditionalCheckFailedException:
        return response(404, {'error': f'Campaign {campaign_id} not found'})

    updated: list = [campaign_id]
    vanished: list = []

    for it in assignment_rows:
        a_id = it['campaignId']
        try:
            campaigns_table.update_item(
                **_content_update_kwargs(a_id, is_assignment=True, target=it),
                ConditionExpression='attribute_exists(campaignId)',
            )
            updated.append(a_id)
        except campaigns_table.meta.client.exceptions.ConditionalCheckFailedException:
            vanished.append(a_id)

    _resp_tmpl: dict = {
        'campaignId': campaign_id,
        'updated': True,
        'updatedRows': updated,
        'scheduleState': campaign_schedule.schedule_state(campaign_schedule.item_fields(_schedule)),
        'previouslyDrifted': previously_drifted,
        'vanished': vanished,
        'skipped': skipped,
        'undecodableSignals': vr.undecodable_signals,
        'duplicateSignals': vr.duplicate_signals,
        'coverageByModel': ctx.coverage(
            _put_coverage_content(vr.normalized, row, pin), campaign_name=campaign_name
        ),
    }
    return response(200, _resp_tmpl)


def delete_campaign(event):
    """Delete a campaign template and all its assignments.

    Authorization is all-or-nothing (decisions.md § "FG13.4: delete_campaign
    fail-partial → all-or-nothing"):

    1. The template row is read; if absent the call is refused (fail closed).
    2. All assignment rows are collected via a paginated scan (following
       LastEvaluatedKey — same pattern as Group 3's simulation_lambda.py fix).
    3. Every row — template and all assignments — is ownership-checked BEFORE
       any deletion.  If any row fails the check the whole operation is refused
       and nothing is deleted.  This replaces the prior delete-then-check
       ordering that could partially complete a delete on an authorization
       failure.
    """
    params = event.get('queryStringParameters') or {}
    campaign_id = params.get('campaignId')
    if not campaign_id:
        return response(400, {'error': 'campaignId query param is required'})
    # Spec 2026-12-10 S12: only the critical-event compiler's role removes cms-critical-* rows.
    critical_error = campaign_names.critical_name_error(campaign_id)
    if critical_error:
        return response(400, {'error': critical_error})

    # Ownership guard — read the template row to check ownership before deleting.
    # Fleet callers may only delete campaigns they own; fail closed on absent owner.
    # Fail closed on a missing row too: no row read means we cannot verify ownership,
    # so we refuse rather than deleting blindly (consistent with update_campaign's 404
    # and with the eventually-consistent read window — a missing get_item result should
    # not authorise a delete).
    template_row = campaigns_table.get_item(Key={'campaignId': campaign_id}).get('Item')
    if template_row is None:
        return response(404, {'error': f'Campaign {campaign_id} not found'})
    critical_error = campaign_names.critical_name_error(template_row.get('campaignName'))
    if critical_error:
        return response(400, {'error': critical_error})
    try:
        _check_campaign_ownership(template_row, event)
    except _Unauthorized:
        return response(403, {'error': 'Forbidden: cannot delete this campaign'})

    # Collect all assignment rows via a paginated scan (follow LastEvaluatedKey
    # to completion — an unpaginated scan covers only page 1).
    scan_kwargs: dict = {
        'FilterExpression': 'campaignName = :n',
        'ExpressionAttributeValues': {':n': campaign_id},
    }
    assignment_rows = []
    while True:
        resp = campaigns_table.scan(**scan_kwargs)
        assignment_rows.extend(resp.get('Items', []))
        last_key = resp.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key

    # Validate every assignment row's ownership before any delete.
    # A single unauthorized row refuses the whole operation — no partial deletes.
    for item in assignment_rows:
        try:
            _check_campaign_ownership(item, event)
        except _Unauthorized:
            return response(403, {'error': 'Forbidden: cannot delete this campaign'})

    # All rows validated — proceed with deletes.
    campaigns_table.delete_item(Key={'campaignId': campaign_id})
    for item in assignment_rows:
        campaigns_table.delete_item(Key={'campaignId': item['campaignId']})

    return response(200, {'deleted': campaign_id, 'assignmentsRemoved': len(assignment_rows)})


def assign_campaign(event):
    """Assign a campaign to one or more vehicles (2c: per-car manifest routing, spec D5).

    Authorization (FGS1.1, decisions.md § "FGS1.1: VIN-fleet membership check"):

    Fleet-operator callers may only assign campaigns to VINs that belong to
    their own fleet.  The check is all-or-nothing — every VIN in the request
    is validated before any row is written; a single out-of-fleet VIN refuses
    the whole request.  Unrestricted callers (platform-admin, connected-services)
    bypass the check.

    Fleet-wide assignment (fleetId-only body) is not supported here — this is
    the per-vehicle endpoint.  The vehicles table has no fleetId GSI, and a
    full-table Scan is O(table size) on a hot path.  Direct callers to
    POST /api/v1/fleet-campaigns/assign (decisions.md § "FGS2.1: Scan deleted").

    2c changes (spec D5, interfaces.md "Group 5"):
    - decoderManifestId is no longer required on the template (MANIFEST_REQUIRED gone).
    - Validation uses _manifest_context() / 2c pattern instead of _campaign_signal_sets().
    - Per-car routing: vehicle row → modelManifestName → ctx.base_for_model →
      route_for_manifest; skip codes go to skipped[], other codes → 400. A car whose model doesn't
      resolve (retire spec D3) gets no row and is skipped as MANIFEST_UNRESOLVED with its unresolvedReason.
    - Written rows carry no decoderManifestId; pin (restrictToDecoderManifest) copied.
    - Response adds skipped, coverageByModel (with carCount), carManifests.
    """
    body = json.loads(event.get('body', '{}'))
    campaign_name = body.get('campaignName')
    vehicles = body.get('vehicles', [])
    fleet_id = body.get('fleetId')
    if not campaign_name or not vehicles:
        if fleet_id and not vehicles:
            # Fleet-wide assignment is not supported on this per-vehicle endpoint.
            # The vehicles table has no fleetId GSI, and a full-table Scan would
            # be O(table size) on a hot path — exactly the breadth the narrow
            # vin-index grants were chosen to avoid.
            # Use POST /api/v1/fleet-campaigns/assign for fleet-wide assignment.
            return response(400, {
                'error': (
                    'fleet-wide assignment is not supported on this endpoint; '
                    'use POST /api/v1/fleet-campaigns/assign'
                )
            })
        return response(400, {'error': 'campaignName and vehicles[] are required'})
    # Spec 2026-12-10 S12: only the critical-event compiler's role attaches cms-critical-* rows to cars.
    critical_error = campaign_names.critical_name_error(campaign_name)
    if critical_error:
        return response(400, {'error': critical_error})

    # Get the campaign template
    template = campaigns_table.get_item(Key={'campaignId': campaign_name}).get('Item')
    if not template:
        return response(404, {'error': f'Campaign template {campaign_name} not found'})
    critical_error = campaign_names.critical_name_error(template.get('campaignId'), template.get('campaignName'))
    if critical_error:
        return response(400, {'error': critical_error})
    # p481 review c1 S2: assignment is what sends the campaign to cars; a script deleted since create would make
    # the condition silently false there.
    py_refusal = _python_script_refusal(template)
    if py_refusal:
        return py_refusal
    # Spec 2026-12-23-campaign-schedule (review c1 S2): an expired template would write rows that never run.
    _tmpl_state = campaign_schedule.schedule_state(template)
    if _tmpl_state in (campaign_schedule.EXPIRED, campaign_schedule.INVALID):
        if _tmpl_state == campaign_schedule.EXPIRED:
            _exp_code = campaign_schedule.EXPIRY_PAST
            _exp_msg = (f'campaign {campaign_name} has expired; set a later expiryTime on the template '
                        'before assigning it')
        else:  # review c2 S2: a stored time the sync would refuse; the rows would never reach the car
            _exp_code = campaign_schedule.TIME_INVALID
            _exp_msg = (f'campaign {campaign_name} has a startTime or expiryTime that is not a number of seconds; '
                        'fix it on the template before assigning it')
        return response(400, {'error': _exp_msg, 'errors': [{'code': _exp_code, 'message': _exp_msg}]})

    # Derive owner from caller identity before any writes — fail fast on ambiguous fleet.
    try:
        owner = _derive_owner(event)
    except _Unauthorized as exc:
        return response(400, {'error': f'owner derivation failed: {exc}'})

    # Resolve caller's fleet restriction (None = unrestricted admin/OEM caller).
    try:
        caller_fleets = _caller_fleet_id(event)
    except _Unauthorized as exc:
        return response(403, {'error': f'Fleet identity unresolvable: {exc}'})

    # VIN-fleet membership check — validate ALL VINs before writing ANY row.
    # All-or-nothing: a single cross-fleet VIN refuses the whole request.
    # Unrestricted callers (caller_fleets is None) skip the check.
    if caller_fleets is not _CALLER_FLEET_UNRESTRICTED:
        fleet_values = {f'fleet:{fid}' for fid in caller_fleets}
        for vin in vehicles:
            vin_fleet = _lookup_vin_fleet_id(vin)
            if vin_fleet is None:
                # Unknown VIN — fail closed; not an implicit pass.
                return response(403, {
                    'error': f'Forbidden: VIN {vin!r} not found or fleet cannot be determined'
                })
            if f'fleet:{vin_fleet}' not in fleet_values:
                return response(403, {
                    'error': (
                        f'Forbidden: VIN {vin!r} belongs to fleet {vin_fleet!r}, '
                        f'not within your fleet set'
                    )
                })

    # VIN-existence guard (2026-09-20).  Every entry in `vehicles` must resolve to
    # exactly one vehicle via `vin-index`.  An entry that does not is REJECTED, not
    # written.
    #
    # Why this is here and not only in the client: this handler writes
    # `campaignId = f'{campaign_name}-{vin}'` and `targetArn = f'vehicle:{vin}'` from
    # whatever strings it is handed, and the consumer
    # (`_ensure_telemetry_campaign` in the simulation Lambda) looks the row up BY VIN.
    # A caller passing a vehicleId therefore creates a row that reads as a valid
    # assignment and is invisible to the check that asked for it — silently, with a
    # 200.  That shipped: a campaign row keyed by a pre-migration surrogate vehicleId
    # exists on staging (kept as history per spec D2).
    # Three cms_ui call sites also reach this route, so a client-side fix alone would
    # leave the hole open.  See
    # issues/2026-09-20-cs-quick-assign-writes-vehicleid-keyed-campaign-row/.
    #
    # SCOPE — this guard covers THIS route only.  The same `vehicle:{vin}` row is
    # written by at least three other sites that still have NO existence check and
    # still carry the vehicleId-fallback shape this guard exists to catch:
    #   * main_api/index.py:9239        v.get('vin', v.get('vehicleId', ''))
    #   * simulation_api.py:603, :627, :1054
    # Those are pre-existing and out of scope here, but do not read this comment as
    # "the defect class is closed" — it is closed on one path while the risk still
    # travels by the others.  Tracked in the issue above.
    #
    # Deliberately existence-based rather than shape-based — see
    # `_resolve_vin_to_vehicle_id`'s docstring for why a VIN regex would reject 8
    # legitimate staging vehicles while still admitting a 17-char vehicleId.
    rejected = []
    resolved_vins = []
    for vin in vehicles:
        if _resolve_vin_to_vehicle_id(vin) is None:
            rejected.append({
                'value': vin,
                'reason': (
                    f'{vin!r} does not resolve to exactly one vehicle by VIN. '
                    f'This field takes VINs, not vehicleIds — a vehicleId here '
                    f'would write a row the VIN-keyed campaign check cannot find.'
                ),
            })
        else:
            resolved_vins.append(vin)

    assigned: list = []
    already_assigned: list = []
    skipped: list = []
    undecodable_signals: list = []
    duplicate_signals: list = []
    car_manifests: list = []
    coverage: list = []

    # 2c validation pattern (spec D5; interfaces.md "Group 5").
    # Replaces the old _campaign_signal_sets() / MANIFEST_REQUIRED path.
    if resolved_vins:
        pin_raw = template.get('restrictToDecoderManifest')
        try:
            ctx = _manifest_context()
            pin = ctx.check_pin(pin_raw)
        except campaign_manifests.ManifestRefusal as exc:
            return _manifest_refusal_response(exc)

        catalog_ids = _catalog_signal_ids() | ctx.known_signal_ids()
        manifest_ids, string_ids = ctx.validation_sets(pin)

        tmpl_content: dict = {
            'collectionScheme': template.get('collectionScheme', {}),
            'signalsToCollect': template.get('signalsToCollect', []),
        }
        if 'signalsToFetch' in template:
            tmpl_content['signalsToFetch'] = template['signalsToFetch']

        vr = campaign_validation.validate_campaign_content(
            tmpl_content,
            catalog_signal_ids=catalog_ids,
            manifest_signal_ids=manifest_ids,
            string_signal_ids=string_ids,
            campaign_name=campaign_name,
        )
        if vr.errors:
            return response(400, {
                'error': vr.errors[0][1],
                'errors': [{'code': c, 'message': m} for c, m in vr.errors],
            })

        undecodable_signals = vr.undecodable_signals
        duplicate_signals = vr.duplicate_signals
        norm_scheme = vr.normalized['collectionScheme']
        norm_signals = vr.normalized['signalsToCollect']
        norm_fetch = vr.normalized.get('signalsToFetch')

        # Per-car store-and-forward cap for every car this request assigns (D11), before any row is written.
        cap_errors = _snf_car_cap_errors(campaign_name, norm_scheme, vins=resolved_vins)
        if cap_errors:
            return _cap_refusal(cap_errors)
        # T8.2 MUST 2 & 3: lake gate, campaign-alone estimator, and per-car estimator for assign.
        lake_errors = _multi_sample_lake_check(vr.normalized)
        if lake_errors:
            return _cap_refusal(lake_errors)
        dtcs_errors = _active_dtcs_lake_check(vr.normalized)  # T4.3
        if dtcs_errors:
            return _cap_refusal(dtcs_errors)
        alone_errors = _campaign_alone_estimator_errors(vr.normalized)  # T8.2 fix A
        if alone_errors:
            return _cap_refusal(alone_errors)
        est_errors = _buffer_cap_errors_for_cars(campaign_name, vr.normalized, vins=resolved_vins)
        if est_errors:
            return _cap_refusal(est_errors)

        # Phase 1: gather per-car model info (no writes yet — ownership check complete
        # above; vehicles table is read per-car via get_item, never Scan).
        # Maps vin → (model_name, base, unresolved_reason, snap). Retire spec D3: a car whose model doesn't resolve
        # has base None, its D3 reason and snap None; it gets no row and is reported as MANIFEST_UNRESOLVED.
        vin_model_info: dict = {}
        for vin in resolved_vins:
            vehicle_item = _vehicles_ddb.get_item(Key={'vehicleId': vin}).get('Item') or {}
            model_name: str = vehicle_item.get('modelManifestName') or ''
            base, unresolved_reason = ctx.base_for_model(model_name or None)
            snap = ctx.published.get(base) if base is not None else None
            vin_model_info[vin] = (model_name, base, unresolved_reason, snap)

        # Build coverageByModel and add per-request carCount per model entry.
        content_for_coverage = {**vr.normalized}
        if pin:
            content_for_coverage['restrictToDecoderManifest'] = pin
        coverage = ctx.coverage(content_for_coverage, campaign_name=campaign_name)

        # Build row_base early so it can be used for both extra-entry routing and Phase 2 writes.
        # skip codes: spec D5 rule list; any other non-None code → 400 (e.g. LEGACY_MANIFEST_ID).
        _SKIP_CODES = frozenset({
            'RESTRICTED', 'CONDITION_SIGNAL_UNDECODABLE', 'FETCH_SIGNAL_UNDECODABLE',
            'NO_DECODABLE_SIGNALS',
        })
        row_base = dict(vr.normalized)
        if pin:
            row_base['restrictToDecoderManifest'] = pin
        # Include campaignName so route_for_manifest can pass it to validate_campaign_content
        # for S&F partition name validation (campaign_validation.py route_for_manifest).
        row_base['campaignName'] = campaign_name
        # The template's legacy decoderManifestId goes into routing as the processor sees it on the rows' source:
        # unpinned + any non-blank value → LEGACY_MANIFEST_ID (rule 2, refused below); a pin supersedes it (rule 1).
        _tmpl_legacy = template.get('decoderManifestId')
        if isinstance(_tmpl_legacy, str) and _tmpl_legacy.strip():
            row_base['decoderManifestId'] = _tmpl_legacy

        # carCount: count requested cars (from resolved_vins) per model.
        # Cars whose model is not an ACTIVE coverage entry (no/unknown model) get their own entry below:
        # '(no model)' for a blank model, else the raw model name with its unresolvedReason.
        coverage_model_names: set = {e['modelManifestName'] for e in coverage}
        model_name_counts: dict = {}
        no_model_vins: list = []
        for vin in resolved_vins:
            m_name, _, _, _ = vin_model_info[vin]
            if m_name and m_name in coverage_model_names:
                model_name_counts[m_name] = model_name_counts.get(m_name, 0) + 1
            else:
                # No model, unknown model, or model not in ACTIVE coverage entries.
                no_model_vins.append(vin)
        for entry in coverage:
            entry['carCount'] = model_name_counts.get(entry['modelManifestName'], 0)
        if no_model_vins:
            # Cars whose model is not an ACTIVE coverage entry: group by distinct model name and
            # build one synthetic entry per group via route_for_manifest (W3).
            # Blank/whitespace model → "(no model)"; unknown model → its own entry with real reason.
            extra_groups: dict = {}  # raw_name → {'count': int, 'base': str|None, 'unresolved_reason': str|None, 'snap'}
            for vin in no_model_vins:
                m_name, _base, _unresolved, _snap = vin_model_info[vin]
                # Blank/whitespace → resolve as None so base_for_model gives "no model"
                lookup_name = m_name if (m_name and m_name.strip()) else None
                base_x, unresolved_reason_x = ctx.base_for_model(lookup_name)
                # Use the raw model name as the key; blank/whitespace → "(no model)".
                display_name = m_name if (m_name and m_name.strip()) else '(no model)'
                snap_x = ctx.published.get(base_x) if base_x is not None else None
                if display_name not in extra_groups:
                    extra_groups[display_name] = {
                        'count': 0,
                        'base': base_x,
                        'unresolved_reason': unresolved_reason_x,
                        'snap': snap_x,
                    }
                extra_groups[display_name]['count'] += 1
            for display_name, grp in sorted(extra_groups.items()):
                if grp['snap'] is None:
                    # Retire spec D3: no placeholder snapshot for an unresolved base.
                    coverage.append({
                        'modelManifestName': display_name,
                        'decoderManifest': None,
                        'decoderManifestSyncId': None,
                        'unresolvedReason': grp['unresolved_reason'],
                        'undecodableSignals': [],
                        'conditionDecodable': False,
                        'code': 'MANIFEST_UNRESOLVED',
                        'carCount': grp['count'],
                    })
                    continue
                extra_route = campaign_validation.route_for_manifest(row_base, grp['snap'])
                has_cond_x = isinstance(vr.normalized.get('collectionScheme'), dict) and 'conditionExpression' in vr.normalized.get('collectionScheme', {})
                if has_cond_x:
                    _cond_sigs_x = campaign_validation._condition_signal_ids(vr.normalized.get('collectionScheme'))
                    _m_sigs_x = frozenset(int(s) for s in grp['snap'].get('signalIds', []))
                    cond_dec_x = all(s in _m_sigs_x for s in _cond_sigs_x) if _cond_sigs_x else True
                else:
                    cond_dec_x = True
                coverage.append({
                    'modelManifestName': display_name,
                    'decoderManifest': grp['base'],
                    'decoderManifestSyncId': grp['snap'].get('syncId'),
                    'unresolvedReason': None,
                    'undecodableSignals': extra_route['undecodableSignals'],
                    'conditionDecodable': cond_dec_x,
                    'code': extra_route['code'],
                    'carCount': grp['count'],
                })

        # Phase 2: per-car routing then writes (row_base already built above).
        # Route EVERY car before the first write, so a refusal on any car writes nothing (architect, review of T5.2c).
        routes: dict = {}
        for vin in resolved_vins:
            _m, _b, _u, snap = vin_model_info[vin]
            if snap is None:
                continue  # unresolved model: reported in skipped below, never routed against a placeholder
            route = campaign_validation.route_for_manifest(row_base, snap)
            code = route['code']
            if code is not None and code not in _SKIP_CODES:
                # Other codes (e.g. LEGACY_MANIFEST_ID on an unpinned template with an old value) → 400, nothing
                # written (spec D5).
                return response(400, {
                    'error': route['reason'] or code,
                    'errors': [{'code': code, 'message': route['reason'] or code}],
                })
            routes[vin] = route

        for vin in resolved_vins:
            model_name, base, unresolved_reason, snap = vin_model_info[vin]
            if snap is None:
                skipped.append({'vehicleId': vin, 'code': 'MANIFEST_UNRESOLVED',
                                'reason': f'MANIFEST_UNRESOLVED: {unresolved_reason}',
                                'unresolvedReason': unresolved_reason})
                continue
            route = routes[vin]
            code = route['code']
            if code in _SKIP_CODES:
                skipped.append({'vehicleId': vin, 'code': code, 'reason': route['reason']})
                continue

            item = {
                'campaignId': f'{campaign_name}-{vin}',
                'campaignName': campaign_name,
                'targetArn': f'vehicle:{vin}',
                # 2c: no decoderManifestId written on new rows (spec D5, interfaces.md).
                'status': 'RUNNING',
                'createdAt': datetime.now(timezone.utc).isoformat(),
                'collectionScheme': norm_scheme,
                'signalsToCollect': norm_signals,
                'owner': owner,
            }
            if pin:
                item['restrictToDecoderManifest'] = pin
            # Spec 2026-12-23-campaign-schedule D2: the template's start/expiry reach the car through this row.
            item.update(campaign_schedule.copy_fields(template))
            if template.get('eventRef'):
                item['eventRef'] = template['eventRef']
            # UDS-DTC templates carry a signalsToFetch array — one entry per ECU
            # describing a DTC_QUERY to fire on a timer. CampaignSyncProcessor
            # emits these as FetchInformation protobuf fields to FWE, which then
            # fires UDS 0x19 requests on the CAN bus. Only present on templates
            # that opt into the UDS path (e.g. uds-dtc-polling); regular
            # telemetry-collection templates leave this empty.
            if norm_fetch:
                item['signalsToFetch'] = norm_fetch
            # Preserve any template-level diagnostic/source tags so operators
            # can see where an assignment originated (e.g. "uds-dtc-template").
            for optional_field in ('source', 'description', 'category'):
                if template.get(optional_field):
                    item[optional_field] = template[optional_field]
            try:
                campaigns_table.put_item(
                    Item=item,
                    # attribute_not_exists preserves the existing owner when a per-vehicle
                    # row already exists (written by _ensure_telemetry_campaign or a prior
                    # assign). This is the ownership-hijack guard for assign_campaign:
                    # an existing row may be owned by "platform" or a different fleet;
                    # overwriting it unconditionally would let any fleet-operator claim
                    # that ownership. Skipping the already-owned row on conflict is
                    # correct because the VIN is already assigned — the operation was
                    # idempotent, not a failure.
                    ConditionExpression='attribute_not_exists(campaignId)',
                )
                assigned.append(vin)
                car_manifests.append({
                    'vehicleId': vin,
                    'modelManifestName': model_name or None,
                    'decoderManifest': snap['baseName'],
                    'undecodableSignals': route['undecodableSignals'],
                })
            except campaigns_table.meta.client.exceptions.ConditionalCheckFailedException:
                # Row exists — the VIN is already assigned; preserve the existing owner.
                #
                # This is idempotent SUCCESS, not a failure, and it is now reported as
                # such in its own list.  Previously it was indistinguishable from "nothing
                # matched" because both produced `assigned: []`, and the CS UI read that
                # ambiguity as a hard error advising a retry that could never clear — the
                # row always already exists on the second attempt.  An ambiguous sentinel
                # in the contract is the defect; the UI merely picked the wrong reading.
                already_assigned.append(vin)

    return response(200, {
        'campaignName': campaign_name,
        # `assigned` keeps its original meaning — rows NEWLY written.
        #
        # Measured 2026-09-20, not assumed: THREE cms_ui call sites POST this route
        # (`CreateCampaignWizard.tsx:118`, `CampaignViewer.tsx:136`,
        # `VehicleCampaignsTable.tsx:136`), and exactly ONE of them reads `assigned`
        # (`CampaignViewer.tsx:145`, which reports its length). A fourth site,
        # `FleetDetailsPage.tsx:644`, posts the DIFFERENT
        # `/api/v1/fleet-campaigns/assign` route in main_api and is NOT covered by
        # this guard. An earlier revision of this comment said "4 CMS UI call sites
        # read it", which was wrong twice over — corrected after review flagged it as
        # the same unverified-claim class as the README defect T10.4 fixed.
        'assigned': assigned,
        'alreadyAssigned': already_assigned,
        'rejected': rejected,
        'skipped': skipped,
        'undecodableSignals': undecodable_signals,
        'duplicateSignals': duplicate_signals,
        'coverageByModel': coverage,
        'carManifests': car_manifests,
    })


def unassign_campaign(event):
    """Remove campaign assignment from vehicles.

    Authorization is all-or-nothing (decisions.md § "FGS1.2: unassign_campaign
    validate-all-then-delete"):

    1. Every per-VIN row is read and ownership-checked BEFORE any deletion.
       A single unauthorized row refuses the whole batch and performs zero
       delete_item calls.  This matches delete_campaign's FG13.4 property —
       the validate-then-mutate shape is now consistent across both handlers.
    2. A missing row is skipped (nothing to unassign); it is NOT an
       authorization bypass because there is nothing to delete.

    The previous implementation interleaved get/check/delete inside the loop,
    deleting authorized rows before the first unauthorized one was reached —
    a fail-partial shape that gave partial completion rather than the correct
    all-or-nothing refusal.  See decisions.md § "FGS1.2: unassign_campaign
    validate-all-then-delete".
    """
    body = json.loads(event.get('body', '{}'))
    campaign_name = body.get('campaignName')
    vehicles = body.get('vehicles', [])
    if not campaign_name or not vehicles:
        return response(400, {'error': 'campaignName and vehicles[] are required'})
    # Spec 2026-12-10 S12: only the critical-event compiler's role removes cms-critical-* rows from cars.
    critical_error = campaign_names.critical_name_error(campaign_name)
    if critical_error:
        return response(400, {'error': critical_error})

    # Phase 1 — collect existing rows and validate ownership before any delete.
    rows_to_delete = []
    for vin in vehicles:
        campaign_id = f'{campaign_name}-{vin}'
        row = campaigns_table.get_item(Key={'campaignId': campaign_id}).get('Item')
        if row is None:
            # Row does not exist — nothing to unassign; skip silently.
            continue
        # S12: the stored row's ID and name too, so an attach row whose derived ID hides the prefix is still refused
        # (security review g6 T6.2/T6.3 cycle 1). Phase 1, so a refusal deletes nothing.
        critical_error = campaign_names.critical_name_error(row.get('campaignId'), row.get('campaignName'))
        if critical_error:
            return response(400, {'error': critical_error})
        try:
            _check_campaign_ownership(row, event)
        except _Unauthorized:
            return response(403, {'error': 'Forbidden: cannot unassign this campaign'})
        rows_to_delete.append((campaign_id, vin))

    # Phase 2 — all rows validated; perform deletes.
    removed = []
    for campaign_id, vin in rows_to_delete:
        campaigns_table.delete_item(Key={'campaignId': campaign_id})
        removed.append(vin)

    return response(200, {'campaignName': campaign_name, 'removed': removed})


def get_collection_scheme(event):
    """Get collection scheme details for a campaign"""
    params = event.get('queryStringParameters') or {}
    name = params.get('name')
    if not name:
        return response(400, {'error': 'name query param is required'})

    # Same read scope as GET /campaigns (issue 2026-09-20-get-campaigns-returns-all-
    # tenants-rows), resolved before the read so a caller refused outright can't
    # tell which ids exist; a row the caller may not list answers as not found.
    fleet_ids = _campaign_read_scope(event)
    item = campaigns_table.get_item(Key={'campaignId': name}).get('Item')
    if not item:
        return response(404, {'error': f'Campaign {name} not found'})
    if fleet_ids is not None and not _campaign_row_visible(item, fleet_ids, _lookup_vin_fleet_id):
        return response(404, {'error': f'Campaign {name} not found'})

    # Resolve signal names from signal catalog
    signals = []
    for sig in item.get('signalsToCollect', []):
        sig_id = int(sig) if isinstance(sig, (int, float, Decimal)) else int(sig.get('id', sig))
        # Look up signal name from catalog
        try:
            cat_resp = signal_catalog_table.query(
                IndexName='signal_id-index',
                KeyConditionExpression='signal_id = :sid',
                ExpressionAttributeValues={':sid': int(sig_id)}
            )
            cat_items = cat_resp.get('Items', [])
            sig_name = cat_items[0]['name'] if cat_items else f'signal_{sig_id}'
        except Exception:
            sig_name = f'signal_{sig_id}'
        signals.append({'name': sig_name, 'signalId': int(sig_id), 'maxSampleCount': 1, 'minimumSamplingIntervalMs': 0})

    # Retire spec D3: no default manifest name. A campaign reaches every model unless it is pinned;
    # restrictToDecoderManifest is null when unpinned (all models).
    pin = item.get('restrictToDecoderManifest')
    if not isinstance(pin, str) or not pin.strip():
        pin = None
    return response(200, {
        'collectionScheme': {
            'campaignName': item.get('campaignName', name),
            'decoderManifestName': item.get('decoderManifestId'),
            'restrictToDecoderManifest': pin,
            'collectionScheme': decimal_to_float(item.get('collectionScheme', {})),
            'signalsToCollect': signals,
        }
    })


# ===========================================================================
# Vehicle Model Manifest Operations (AWS IoT FleetWise — Model Manifest concept)
#
# A vehicle model defines which signals a given vehicle platform emits, paired
# with a decoder manifest that translates CAN/Ethernet frames into those
# signals. The Meridian demo seeds one per model (e.g. MERIDIAN-WINDROSE,
# MERIDIAN-TRAILWIND). Schema mirrors decoder-manifest:
#   pk = MODEL#{name}#{version}
#   sk = MODEL#{name}
# ===========================================================================

# ---------------------------------------------------------------------------
# Model attributes (spec 2026-12-17-platform-core-modules D12, Design § 10). Copies of the shared contract's
# ``vehicleAttributes`` values this Lambda needs (it doesn't bundle the contract); test_model_manifest_attributes.py
# checks they equal shared/contract/platform-contract.json.
# ---------------------------------------------------------------------------

VEHICLE_ATTRIBUTES_EVENT_SOURCE = 'platform.vehicle-attributes'
VEHICLE_ATTRIBUTES_EVENT_DETAIL_TYPE = 'vehicle-attributes-changed'
_BODY_TYPES = frozenset({'sedan', 'suv', 'van', 'pickup', 'hatchback', 'wagon', 'coupe', 'bus', 'truck'})
_BATTERY_MAX_KWH = 300
_ICE_POWERTRAINS = frozenset({'ICE_GASOLINE', 'ICE_DIESEL'})
_TRIM_CODE = re.compile(r'^[A-Za-z0-9 ._-]{1,32}$')
_MODEL_ATTRIBUTE_FIELDS = ('bodyType', 'batteryCapacityKwh', 'trims')
_EVENT_PUT_FAILED_METRIC = 'VehicleAttributesEventPutFailed'
_events_client = None


def _battery_problem(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return f'{label} must be a number'
    if not math.isfinite(float(value)) or not 0 < value <= _BATTERY_MAX_KWH:
        return f'{label} must be greater than 0 and at most {_BATTERY_MAX_KWH}'
    return None


def _model_attribute_problem(body: dict, powertrain):
    """Why ``body``'s model attributes can't be stored for ``powertrain``, or None. A ``null`` value means unset."""
    ice = powertrain in _ICE_POWERTRAINS
    if body.get('bodyType') is not None and body['bodyType'] not in _BODY_TYPES:
        return 'INVALID_BODY_TYPE', f'bodyType must be one of {", ".join(sorted(_BODY_TYPES))}'
    battery = body.get('batteryCapacityKwh')
    if battery is not None:
        if ice:
            return 'BATTERY_ON_ICE', f'batteryCapacityKwh can\'t be set on a {powertrain} model'
        problem = _battery_problem(battery, 'batteryCapacityKwh')
        if problem:
            return 'INVALID_BATTERY_CAPACITY', problem
    trims = body.get('trims')
    if trims is None:
        return None
    if not isinstance(trims, dict):
        return 'INVALID_TRIMS', 'trims must be a map of trim code to {batteryCapacityKwh?}'
    for code, entry in trims.items():
        if not isinstance(code, str) or not _TRIM_CODE.match(code):
            return 'INVALID_TRIMS', f'trim code {str(code)[:40]!r} must match {_TRIM_CODE.pattern}'
        if not isinstance(entry, dict) or set(entry) - {'batteryCapacityKwh'}:
            return 'INVALID_TRIMS', f'trims.{code} may carry only batteryCapacityKwh'
        if 'batteryCapacityKwh' in entry:
            if ice:
                return 'BATTERY_ON_ICE', f'trims.{code}.batteryCapacityKwh can\'t be set on a {powertrain} model'
            problem = _battery_problem(entry['batteryCapacityKwh'], f'trims.{code}.batteryCapacityKwh')
            if problem:
                return 'INVALID_BATTERY_CAPACITY', problem
    return None


def _emit_metric(name: str) -> None:
    """One EMF count line (namespace Platform/VehicleAttributes, dimension stage)."""
    print(json.dumps({
        '_aws': {'Timestamp': int(datetime.now(timezone.utc).timestamp() * 1000),
                 'CloudWatchMetrics': [{'Namespace': 'Platform/VehicleAttributes', 'Dimensions': [['stage']],
                                        'Metrics': [{'Name': name, 'Unit': 'Count'}]}]},
        'stage': os.environ.get('DEPLOYMENT_STAGE', 'unknown'),
        name: 1,
    }))


def _put_model_changed_event(name: str, version: str) -> None:
    """Put one vehicle-attributes-changed event for a model write on the default bus.

    Best effort: the model row is already written, so a failure (an exception, or a ``FailedEntryCount`` above 0)
    is logged and counted in ``VehicleAttributesEventPutFailed`` and the write still succeeds.
    """
    global _events_client
    try:
        if _events_client is None:
            _events_client = boto3.client('events')
        resp = _events_client.put_events(Entries=[{
            'Source': VEHICLE_ATTRIBUTES_EVENT_SOURCE,
            'DetailType': VEHICLE_ATTRIBUTES_EVENT_DETAIL_TYPE,
            'Detail': json.dumps({'scope': 'model', 'name': name, 'version': version}),
        }])
        if resp.get('FailedEntryCount'):
            raise RuntimeError(f"PutEvents refused the entry: {resp.get('Entries')}")
    except Exception:  # noqa: BLE001 — the write has happened; the event is best effort
        logger.exception('vehicle-attributes-changed event not put for model %s v%s', str(name)[:128], version)
        _emit_metric(_EVENT_PUT_FAILED_METRIC)


def _copied_model_attributes(rows: list, powertrain: str, body: dict) -> dict:
    """Model attributes a new version copies from the latest existing version, for fields ``body`` doesn't set.

    A battery value isn't copied onto an ICE version (it would be refused if sent).
    """
    if not rows:
        return {}
    latest = max(rows, key=_model_version_key)
    copied = {}
    for field in _MODEL_ATTRIBUTE_FIELDS:
        if field in body or field not in latest:
            continue
        value = latest[field]
        if powertrain in _ICE_POWERTRAINS:
            if field == 'batteryCapacityKwh':
                continue
            if field == 'trims' and isinstance(value, dict):
                value = {code: {k: v for k, v in entry.items() if k != 'batteryCapacityKwh'}
                         if isinstance(entry, dict) else entry for code, entry in value.items()}
        copied[field] = value
    return copied


def get_model_manifests(event):
    """List all model manifests, or get a specific one by name."""
    path = event.get('path', '')
    params = event.get('queryStringParameters') or {}
    name = params.get('name')

    if name:
        # GET /api/v1/model-manifests?name=MERIDIAN-WINDROSE — return a single model
        resp = model_manifest_table.query(
            KeyConditionExpression='sk = :sk',
            IndexName=None,  # No GSI needed; we scan-by-sk via filter below if absent
            ExpressionAttributeValues={':sk': f'MODEL#{name}'},
        ) if False else model_manifest_table.scan(
            FilterExpression='sk = :sk',
            ExpressionAttributeValues={':sk': f'MODEL#{name}'},
        )
        items = resp.get('Items', [])
        if not items:
            return response(404, {'error': f'Model manifest {name} not found'})
        # If multiple versions exist, return the highest one (lex-sortable on pk).
        latest = sorted(items, key=lambda i: i['pk'], reverse=True)[0]
        latest = decimal_to_float(latest)
        latest['vehicleCount'] = _compute_vehicle_count(latest.get('fleetIds', []))
        return response(200, {'modelManifest': latest})

    # GET /api/v1/model-manifests — list all
    resp = model_manifest_table.scan(
        FilterExpression='begins_with(sk, :prefix)',
        ExpressionAttributeValues={':prefix': 'MODEL#'},
    )
    items = decimal_to_float(resp.get('Items', []))
    # Inject live vehicleCount from fleet rows.
    for item in items:
        item['vehicleCount'] = _compute_vehicle_count(item.get('fleetIds', []))
    # Sort by name for stable presentation.
    items.sort(key=lambda i: i.get('modelManifestName', ''))
    return response(200, {'modelManifests': items, 'count': len(items)})


def create_model_manifest(event):
    """Create a new model manifest. Body: {name, version, powertrain, decoderManifestRef, ...fields}.

    Spec D6: ``powertrain`` in {EV, HYBRID, ICE_GASOLINE, ICE_DIESEL} and a non-blank ``decoderManifestRef``
    (<=128 chars, no ``@``) are required; ``didProfileRef`` is stored when given; status defaults to DRAFT. An ACTIVE
    row needs the ref's published pointer and, when the model already has an ACTIVE version, the same ref (409
    ``MODEL_REF_CHANGE``). Every refusal happens before the write.
    """
    try:
        body = json.loads(event.get('body') or '{}')
    except json.JSONDecodeError:
        return response(400, {'error': 'Invalid JSON body'})

    name = body.get('modelManifestName') or body.get('name')
    version = str(body.get('modelManifestVersion') or body.get('version') or '1')
    if not name:
        return response(400, {'error': 'modelManifestName is required'})

    powertrain = body.get('powertrain')
    if not isinstance(powertrain, str) or powertrain not in _POWERTRAINS:
        return _refusal(400, 'INVALID_POWERTRAIN',
                        f'powertrain must be one of {", ".join(sorted(_POWERTRAINS))}. Nothing was written.')
    ref = body.get('decoderManifestRef')
    problem = _ref_problem(ref)
    if problem:
        return _refusal(400, 'INVALID_DECODER_MANIFEST_REF', f'{problem}. Nothing was written.')
    status = body.get('status', 'DRAFT')
    if status not in _MODEL_STATUSES:
        return _refusal(400, 'INVALID_STATUS',
                        f'status must be one of {", ".join(sorted(_MODEL_STATUSES))}. Nothing was written.')
    did_profile_ref = body.get('didProfileRef')
    if did_profile_ref is not None and (not isinstance(did_profile_ref, str) or not did_profile_ref.strip()):
        return _refusal(400, 'INVALID_DID_PROFILE_REF',
                        'didProfileRef, when given, must be a non-blank string. Nothing was written.')
    if status == 'ACTIVE':
        refused = _activation_refusal(name, version, ref, _model_rows(name))
        if refused:
            return refused
    attr_problem = _model_attribute_problem(body, powertrain)
    if attr_problem:
        return _refusal(400, attr_problem[0], f'{attr_problem[1]}. Nothing was written.')
    model_attributes = {f: body[f] for f in _MODEL_ATTRIBUTE_FIELDS if body.get(f) is not None}
    model_attributes.update(_copied_model_attributes(_model_rows(name), powertrain, body))

    now = datetime.now(timezone.utc).isoformat()
    item = {
        'pk':                    f'MODEL#{name}#{version}',
        'sk':                    f'MODEL#{name}',
        'modelManifestName':     name,
        'modelManifestVersion':  version,
        'displayName':           body.get('displayName', name),
        'modelLine':             body.get('modelLine', ''),
        'platform':              body.get('platform', ''),
        'status':                status,
        'powertrain':            powertrain,
        'productionPhase':       body.get('productionPhase', 'validation'),
        'description':           body.get('description', ''),
        'decoderManifestRef':    ref,
        'signalCatalogArn':      body.get('signalCatalogArn', ''),
        'ecuConfigId':           body.get('ecuConfigId', ''),
        'ecus':                  body.get('ecus', []),
        'signalCount':           body.get('signalCount', 0),
        'vehicleCount':          body.get('vehicleCount', 0),
        'fleetIds':              body.get('fleetIds', []),
        'createTimestamp':       now,
        'updateTimestamp':       now,
    }
    if did_profile_ref is not None:
        item['didProfileRef'] = did_profile_ref
    item.update(model_attributes)
    item = float_to_decimal(item)
    try:
        model_manifest_table.put_item(
            Item=item,
            ConditionExpression='attribute_not_exists(pk)',
        )
    except Exception as exc:  # noqa: BLE001 — only the conditional failure is a refusal
        if _is_conditional_failure(exc):
            return _refusal(409, 'MODEL_EXISTS', f'Model manifest {name} v{version} already exists')
        raise
    _put_model_changed_event(name, version)
    return response(201, {'modelManifest': decimal_to_float(item)})


def update_model_manifest(event):
    """Update a model manifest's mutable fields.

    Spec D6, every refusal before the write: DRAFT -> ACTIVE needs the ref's published pointer and the same-ref rule;
    on an ACTIVE row a ``decoderManifestRef`` change or a ``status`` away from ACTIVE is 409 ``MODEL_ACTIVE`` (an
    ACTIVE model's cars move only through ``retire_model.py``). The write is conditional on the status read.
    """
    try:
        body = json.loads(event.get('body') or '{}')
    except json.JSONDecodeError:
        return response(400, {'error': 'Invalid JSON body'})

    name = body.get('modelManifestName') or body.get('name')
    version = str(body.get('modelManifestVersion') or body.get('version') or '1')
    if not name:
        return response(400, {'error': 'modelManifestName is required'})

    pk = f'MODEL#{name}#{version}'
    sk = f'MODEL#{name}'
    now = datetime.now(timezone.utc).isoformat()

    # Build the update expression dynamically over allowed mutable fields.
    mutable = ['displayName', 'description', 'status', 'productionPhase',
               'decoderManifestRef', 'ecus', 'signalCount', 'vehicleCount', 'fleetIds', *_MODEL_ATTRIBUTE_FIELDS]
    set_clauses = ['updateTimestamp = :ts']
    remove_clauses = []
    values = {':ts': now}
    for f in mutable:
        if f in body:
            if f in _MODEL_ATTRIBUTE_FIELDS and body[f] is None:
                remove_clauses.append(f'#{f}')  # null clears a model attribute
                continue
            set_clauses.append(f'#{f} = :{f}')
            values[f':{f}'] = body[f]
    names = {f'#{f}': f for f in mutable if f in body}

    if len(set_clauses) == 1 and not remove_clauses:
        return response(400, {'error': 'No mutable fields provided in body'})

    if 'status' in body and body['status'] not in _MODEL_STATUSES:
        return _refusal(400, 'INVALID_STATUS',
                        f'status must be one of {", ".join(sorted(_MODEL_STATUSES))}. Nothing was written.')
    if 'decoderManifestRef' in body:
        problem = _ref_problem(body['decoderManifestRef'])
        if problem:
            return _refusal(400, 'INVALID_DECODER_MANIFEST_REF', f'{problem}. Nothing was written.')

    row = model_manifest_table.get_item(Key={'pk': pk, 'sk': sk}, ConsistentRead=True).get('Item')
    if row is None:
        return response(404, {'error': f'Model manifest {name} v{version} not found'})
    if 'powertrain' in body and body['powertrain'] != row.get('powertrain'):
        return _refusal(409, 'POWERTRAIN_IMMUTABLE',
                        f'powertrain of model {name} v{version} can\'t change; create a new model. '
                        f'Nothing was written.')
    attr_problem = _model_attribute_problem(body, row.get('powertrain'))
    if attr_problem:
        return _refusal(400, attr_problem[0], f'{attr_problem[1]}. Nothing was written.')
    current_status = row.get('status')
    new_status = body.get('status', current_status)
    new_ref = body.get('decoderManifestRef', row.get('decoderManifestRef'))
    if current_status == 'ACTIVE':
        if new_ref != row.get('decoderManifestRef') or new_status != 'ACTIVE':
            return _refusal(409, 'MODEL_ACTIVE',
                            f'model {name} v{version} is ACTIVE: its decoderManifestRef and status can\'t change by '
                            f'API. To move its cars, {_RETIRE_PATH}. Nothing was written.')
    elif new_status == 'ACTIVE':
        if current_status == 'RETIRED':
            return _refusal(409, 'MODEL_RETIRED',
                            f'model {name} v{version} is RETIRED and stays a record. Nothing was written.')
        problem = _ref_problem(new_ref)
        if problem:
            return _refusal(409, 'INVALID_DECODER_MANIFEST_REF', f'{problem}. Nothing was written.')
        refused = _activation_refusal(name, version, new_ref, _model_rows(name))
        if refused:
            return refused

    # Conditional on the status just read, so a concurrent change can't slip past the checks above.
    names['#cur_st'] = 'status'
    if current_status is None:
        condition = 'attribute_exists(pk) AND attribute_not_exists(#cur_st)'
    else:
        values[':cur_st'] = current_status
        condition = 'attribute_exists(pk) AND #cur_st = :cur_st'
    try:
        model_manifest_table.update_item(
            Key={'pk': pk, 'sk': sk},
            UpdateExpression='SET ' + ', '.join(set_clauses)
                             + (' REMOVE ' + ', '.join(remove_clauses) if remove_clauses else ''),
            ExpressionAttributeValues=float_to_decimal(values),
            ExpressionAttributeNames=names,
            ConditionExpression=condition,
        )
    except Exception as exc:  # noqa: BLE001 — only the conditional failure is a refusal
        if _is_conditional_failure(exc):
            return _refusal(409, 'MODEL_CHANGED',
                            f'Model manifest {name} v{version} changed while this request ran; retry it')
        raise

    _put_model_changed_event(name, version)
    return response(200, {'modelManifestName': name, 'modelManifestVersion': version, 'updated': True})


def delete_model_manifest(event):
    """Delete a model manifest version. An ACTIVE row is refused with 409 ``MODEL_ACTIVE`` (spec D6)."""
    params = event.get('queryStringParameters') or {}
    name = params.get('name')
    version = params.get('version', '1')
    if not name:
        return response(400, {'error': 'name query parameter is required'})

    key = {'pk': f'MODEL#{name}#{version}', 'sk': f'MODEL#{name}'}
    row = model_manifest_table.get_item(Key=key, ConsistentRead=True).get('Item')
    if row is None:
        return response(404, {'error': f'Model manifest {name} v{version} not found'})
    if row.get('status') == 'ACTIVE':
        return _refusal(409, 'MODEL_ACTIVE',
                        f'model {name} v{version} is ACTIVE and can\'t be deleted. {_RETIRE_PATH[0].upper()}'
                        f'{_RETIRE_PATH[1:]}. Nothing was written.')

    try:
        model_manifest_table.delete_item(
            Key=key,
            ConditionExpression='attribute_exists(pk) AND #st <> :active',
            ExpressionAttributeNames={'#st': 'status'},
            ExpressionAttributeValues={':active': 'ACTIVE'},
        )
    except Exception as exc:  # noqa: BLE001 — only the conditional failure is a refusal
        if _is_conditional_failure(exc):
            return _refusal(409, 'MODEL_ACTIVE',
                            f'Model manifest {name} v{version} is gone or became ACTIVE while this request ran')
        raise

    _put_model_changed_event(name, version)
    return response(200, {'deleted': True, 'modelManifestName': name, 'modelManifestVersion': version})
