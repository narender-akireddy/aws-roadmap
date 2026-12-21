import json

import boto3
import pytest
from moto import mock_aws

from iam_lab import DENY_DELETE, READ_MODELS, WRITE_MODELS, build_lab, evaluate

ALL = [READ_MODELS, WRITE_MODELS, DENY_DELETE]
MODELS_OBJ = "arn:aws:s3:::models/v1/weights.bin"


def test_allow_when_a_statement_matches():
    assert evaluate(ALL, "s3:GetObject", MODELS_OBJ) == "allow"


def test_explicit_deny_beats_a_matching_allow():
    # WRITE_MODELS allows s3:* on models/*, so DeleteObject has a
    # matching Allow. The Deny still wins. This is the rule people
    # get wrong in interviews.
    assert evaluate(ALL, "s3:DeleteObject", MODELS_OBJ) == "explicit_deny"


def test_no_matching_statement_is_implicit_deny():
    assert evaluate(ALL, "ec2:RunInstances") == "implicit_deny"


def test_resource_mismatch_is_implicit_deny():
    assert evaluate(ALL, "s3:GetObject", "arn:aws:s3:::other/x") == "implicit_deny"


def test_wildcard_action_matches():
    policy = {
        "Statement": [
            {"Effect": "Allow", "Action": "s3:Get*", "Resource": "*"}
        ]
    }
    assert evaluate([policy], "s3:GetObject") == "allow"
    assert evaluate([policy], "s3:PutObject") == "implicit_deny"


def test_policy_order_does_not_matter():
    flipped = [DENY_DELETE, WRITE_MODELS, READ_MODELS]
    assert evaluate(flipped, "s3:DeleteObject", MODELS_OBJ) == "explicit_deny"
    assert evaluate(flipped, "s3:GetObject", MODELS_OBJ) == "allow"


@pytest.fixture
def lab():
    with mock_aws():
        iam, policies = build_lab()
        yield iam, policies


def test_user_inherits_group_policies(lab):
    iam, policies = lab
    groups = iam.list_groups_for_user(UserName="narender")["Groups"]
    assert [g["GroupName"] for g in groups] == ["developers"]
    assert len(policies) == 3
    assert evaluate(policies, "s3:GetObject", MODELS_OBJ) == "allow"


def test_role_trust_names_one_service_account(lab):
    iam, _ = lab
    role = iam.get_role(RoleName="ai-inference-api")["Role"]
    trust = role["AssumeRolePolicyDocument"]
    if isinstance(trust, str):
        trust = json.loads(trust)
    stmt = trust["Statement"][0]
    assert stmt["Action"] == "sts:AssumeRoleWithWebIdentity"
    subject = stmt["Condition"]["StringEquals"][
        "oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE:sub"
    ]
    assert subject == "system:serviceaccount:ai-inference:inference-api"
