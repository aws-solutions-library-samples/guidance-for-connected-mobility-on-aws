"""IAM grant channel helper for FWE lake stack synth tests — task F9.1.

Returns every channel through which an IAM role receives permissions from a
synthesized CloudFormation template, covering all four channels that the
existing per-file helpers (_f8_all_stmts in test_fwe_lake_tables.py and
_get_all_role_policy_statements in test_fwe_lake_retention.py) did not inspect.

Channels covered:
  1. AWS::IAM::Policy resources whose Roles includes the role
  2. AWS::IAM::ManagedPolicy resources whose Roles includes the role
  3. The role's own Properties.Policies (inline policies)
  4. The role's ManagedPolicyArns, resolved to human-readable strings
  (5. The role's AssumeRolePolicyDocument trust statements)

Mutants this helper enables catching (review-g3-cycle3.md Critical):
  INLINE-JOB          — inline s3:* on * on the job role
  MP-JOB-S3FULL       — AmazonS3FullAccess on the job role
  MP-SCHED            — AmazonS3FullAccess on the Scheduler role
  MP-OPT              — AWSGlueConsoleFullAccess on the optimizer role
  MP-HANDLER          — AmazonS3FullAccess alongside AWSLambdaBasicExecutionRole
  MANAGEDPOLICY-RES-SCHED — glue:* on * via iam.ManagedPolicy(roles=[scheduler_role])
  TRUST-WIDE-JOB      — CompositePrincipal(Glue + AccountRoot) on the job role trust
"""
from __future__ import annotations


def resolve_cfn_token(
    val: object,
    bucket_lid: str | None = None,
    key_lid: str | None = None,
) -> str:
    """F8.1 token resolver — resolve a CloudFormation intrinsic to a human-readable string.

    Resolution rules (applied recursively):
      Fn::Join ["sep", parts]      → sep.join(resolved parts)
      Ref: AWS::Xxx                → "${AWS::Xxx}"
      Ref: other                   → "${Ref:other}"
      Fn::GetAtt [bucket_lid, Arn] → "<BucketArn>"  (only when bucket_lid supplied)
      Fn::GetAtt [key_lid, Arn]    → "<KeyArn>"     (only when key_lid supplied)
      Fn::GetAtt [lid, attr]       → "${GetAtt:lid.attr}"
      plain string                 → unchanged
      other intrinsic              → "<cfn:key>"

    This is the same contract as _f8_resolve / _f8r_resolve in the test files; those
    two copies were written independently for their respective test modules and converge
    here into one shared implementation.
    """
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        if "Fn::Join" in val:
            sep, parts = val["Fn::Join"]
            return sep.join(resolve_cfn_token(p, bucket_lid, key_lid) for p in parts)
        if "Ref" in val:
            ref = val["Ref"]
            if ref.startswith("AWS::"):
                return "${" + ref + "}"
            return "${Ref:" + ref + "}"
        if "Fn::GetAtt" in val:
            lid, attr = val["Fn::GetAtt"]
            if bucket_lid and lid == bucket_lid:
                return "<BucketArn>"
            if key_lid and lid == key_lid:
                return "<KeyArn>"
            return "${GetAtt:" + lid + "." + attr + "}"
        # Unrecognised intrinsic — return a recognisable marker so callers fail loudly
        first_key = next(iter(val))
        return f"<cfn:{first_key}>"
    return str(val)


def get_role_grants(template: dict, role_lid: str) -> dict:
    """Return every grant channel for the named IAM role.

    Parameters
    ----------
    template:
        The raw CloudFormation template dict as returned by ``json.loads(json.dumps(raw))``.
    role_lid:
        The CloudFormation logical ID of the ``AWS::IAM::Role`` resource.

    Returns
    -------
    dict with keys:
      "policy_statements"          list[dict] — from every AWS::IAM::Policy
                                   whose Roles list includes role_lid
      "managed_policy_statements"  list[dict] — from every AWS::IAM::ManagedPolicy
                                   whose Roles list includes role_lid
      "inline_statements"          list[dict] — from the role's own Properties.Policies
      "managed_policy_arns"        list[str]  — role's ManagedPolicyArns, each resolved
                                   via resolve_cfn_token (bucket/key params omitted so
                                   the ARN string is portable)
      "trust_statements"           list[dict] — from AssumeRolePolicyDocument.Statement
      "all_statements"             list[dict] — combined policy + managed_policy + inline
    """
    resources = template.get("Resources", {})
    role_res = resources.get(role_lid, {})

    policy_stmts: list = []
    mp_stmts: list = []
    inline_stmts: list = []
    mp_arns: list = []

    # 1. AWS::IAM::Policy resources naming this role
    for res in resources.values():
        if res.get("Type") != "AWS::IAM::Policy":
            continue
        for role_ref in res.get("Properties", {}).get("Roles", []):
            if isinstance(role_ref, dict) and role_ref.get("Ref") == role_lid:
                policy_stmts.extend(
                    res["Properties"]["PolicyDocument"]["Statement"]
                )

    # 2. AWS::IAM::ManagedPolicy resources naming this role
    for res in resources.values():
        if res.get("Type") != "AWS::IAM::ManagedPolicy":
            continue
        for role_ref in res.get("Properties", {}).get("Roles", []):
            if isinstance(role_ref, dict) and role_ref.get("Ref") == role_lid:
                mp_stmts.extend(
                    res["Properties"]["PolicyDocument"]["Statement"]
                )

    # 3. The role's own inline policies (Properties.Policies)
    for inline in role_res.get("Properties", {}).get("Policies", []):
        inline_stmts.extend(inline.get("PolicyDocument", {}).get("Statement", []))

    # 4. The role's ManagedPolicyArns, resolved to strings
    for arn in role_res.get("Properties", {}).get("ManagedPolicyArns", []):
        mp_arns.append(resolve_cfn_token(arn))

    # 5. Trust document
    trust_stmts = list(
        role_res
        .get("Properties", {})
        .get("AssumeRolePolicyDocument", {})
        .get("Statement", [])
    )

    return {
        "policy_statements": policy_stmts,
        "managed_policy_statements": mp_stmts,
        "inline_statements": inline_stmts,
        "managed_policy_arns": mp_arns,
        "trust_statements": trust_stmts,
        "all_statements": policy_stmts + mp_stmts + inline_stmts,
    }
