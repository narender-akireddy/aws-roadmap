"""IAM lab: how AWS decides allow vs deny.

The whole of IAM policy evaluation comes down to three outcomes:

1. Explicit deny  - any matching Deny statement. Always wins.
2. Allow          - at least one matching Allow and no Deny.
3. Implicit deny  - nothing matched. This is the default.

`evaluate()` below is that logic in plain Python. `build_lab()` sets up
real IAM objects (user, group, policies, a role) against moto, which
fakes the AWS API locally, then reads the policies back and runs them
through `evaluate()` so you can see the three outcomes happen.

Run it:  python iam_lab.py
"""

import fnmatch
import json

import boto3
from moto import mock_aws


def _matches(patterns, value):
    if isinstance(patterns, str):
        patterns = [patterns]
    return any(fnmatch.fnmatchcase(value, p) for p in patterns)


def evaluate(policies, action, resource="*"):
    """Return 'explicit_deny', 'allow', or 'implicit_deny' for a request.

    `policies` is a list of policy documents (dicts). Order does not
    matter - AWS checks every statement, and one Deny anywhere ends it.
    """
    allowed = False
    for policy in policies:
        for stmt in policy["Statement"]:
            if not _matches(stmt["Action"], action):
                continue
            if not _matches(stmt.get("Resource", "*"), resource):
                continue
            if stmt["Effect"] == "Deny":
                return "explicit_deny"
            allowed = True
    return "allow" if allowed else "implicit_deny"


READ_MODELS = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "ReadModelBucket",
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:ListBucket"],
            "Resource": ["arn:aws:s3:::models", "arn:aws:s3:::models/*"],
        }
    ],
}

# Deliberately broad. Exists so the Deny below has something to beat.
WRITE_MODELS = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "WriteModelBucket",
            "Effect": "Allow",
            "Action": "s3:*",
            "Resource": "arn:aws:s3:::models/*",
        }
    ],
}

DENY_DELETE = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "NeverDelete",
            "Effect": "Deny",
            "Action": "s3:DeleteObject",
            "Resource": "*",
        }
    ],
}

# Same shape as the IRSA roles in my aws-ai-infrastructure-terraform
# project: only this one Kubernetes service account may assume the role.
ROLE_TRUST = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {
                "Federated": "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE"
            },
            "Action": "sts:AssumeRoleWithWebIdentity",
            "Condition": {
                "StringEquals": {
                    "oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE:sub": "system:serviceaccount:ai-inference:inference-api"
                }
            },
        }
    ],
}


def build_lab():
    """Create the IAM objects in moto and return the attached policies."""
    iam = boto3.client("iam", region_name="us-east-1")

    iam.create_group(GroupName="developers")
    iam.create_user(UserName="narender")
    iam.add_user_to_group(GroupName="developers", UserName="narender")

    for name, doc in [
        ("ReadModels", READ_MODELS),
        ("WriteModels", WRITE_MODELS),
        ("DenyDelete", DENY_DELETE),
    ]:
        arn = iam.create_policy(PolicyName=name, PolicyDocument=json.dumps(doc))[
            "Policy"
        ]["Arn"]
        iam.attach_group_policy(GroupName="developers", PolicyArn=arn)

    iam.create_role(
        RoleName="ai-inference-api",
        AssumeRolePolicyDocument=json.dumps(ROLE_TRUST),
    )

    # Read the policies back the way AWS would see them: everything
    # attached to the group the user belongs to.
    attached = iam.list_attached_group_policies(GroupName="developers")[
        "AttachedPolicies"
    ]
    policies = []
    for p in attached:
        version = iam.get_policy(PolicyArn=p["PolicyArn"])["Policy"][
            "DefaultVersionId"
        ]
        doc = iam.get_policy_version(PolicyArn=p["PolicyArn"], VersionId=version)[
            "PolicyVersion"
        ]["Document"]
        policies.append(json.loads(doc) if isinstance(doc, str) else doc)
    return iam, policies


CHECKS = [
    ("s3:GetObject", "arn:aws:s3:::models/v1/weights.bin"),
    ("s3:PutObject", "arn:aws:s3:::models/v1/weights.bin"),
    ("s3:DeleteObject", "arn:aws:s3:::models/v1/weights.bin"),
    ("s3:GetObject", "arn:aws:s3:::someone-elses-bucket/x"),
    ("ec2:RunInstances", "*"),
]


def main():
    with mock_aws():
        _, policies = build_lab()
        print(f"{'action':<20} {'resource':<45} decision")
        print("-" * 85)
        for action, resource in CHECKS:
            print(f"{action:<20} {resource:<45} {evaluate(policies, action, resource)}")


if __name__ == "__main__":
    main()
