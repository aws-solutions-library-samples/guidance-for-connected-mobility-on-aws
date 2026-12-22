"""IAM action lists for the event catalog (`cms-{stage}-event-catalog`).

The catalog decides which readings raise alerts and how severe they are (severity 4 = stop
driving), so only the seed scripts, run with operator credentials, write it. Every CDK role
reads it at most. Roles whose other grants could cover the catalog (a shared role, a `{prefix}-*`
wildcard) also carry an explicit Deny on these write actions.

Issue: issues/2026-12-08-catalog-write-and-flink-role-grants/.
"""

EVENT_CATALOG_WRITE_ACTIONS = [
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:PartiQLInsert",
    "dynamodb:PartiQLUpdate",
    "dynamodb:PartiQLDelete",
    "dynamodb:DeleteTable",
    "dynamodb:UpdateTable",
]
