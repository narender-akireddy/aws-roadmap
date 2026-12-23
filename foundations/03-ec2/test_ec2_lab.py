import base64

import boto3
import pytest
from moto import mock_aws

from ec2_lab import USER_DATA, allows, build_lab, what_survives

RULES = [(22, 22, "203.0.113.10/32"), (8080, 8080, "10.0.0.0/16")]


def test_ssh_only_from_my_ip():
    assert allows(RULES, 22, "203.0.113.10")
    # One address over is a different host - /32 means exactly one.
    assert not allows(RULES, 22, "203.0.113.11")


def test_app_port_only_from_inside_the_vpc():
    assert allows(RULES, 8080, "10.0.2.50")
    assert not allows(RULES, 8080, "198.51.100.7")


def test_no_rule_means_closed():
    # Nothing opens 443 or 3306, so both stay shut even for me.
    assert not allows(RULES, 443, "203.0.113.10")
    assert not allows(RULES, 3306, "10.0.2.50")


def test_stop_start_loses_public_ip_and_instance_store():
    survives = what_survives("stop_start")
    assert survives["root_ebs"]
    assert survives["private_ip"]
    assert not survives["public_ip"]
    assert not survives["instance_store"]


def test_reboot_keeps_everything():
    assert all(what_survives("reboot").values())


def test_terminate_takes_the_root_volume_with_it():
    survives = what_survives("terminate")
    assert not survives["root_ebs"]
    assert not survives["private_ip"]
    # The Elastic IP is still allocated to the account (and still
    # billing a small amount) until explicitly released.
    assert survives["elastic_ip"]


@pytest.fixture()
def lab():
    with mock_aws():
        yield build_lab()


def test_launched_from_default_template_version(lab):
    # v1 said t3.micro, v2 said t3.small and became the default.
    assert lab["instance_type"] == "t3.small"
    assert lab["versions"][1]["InstanceType"] == "t3.micro"
    assert lab["state_after"] == "running"


def test_template_carries_user_data_and_imdsv2(lab):
    data = lab["versions"][1]
    assert base64.b64decode(data["UserData"]).decode() == USER_DATA
    assert data["MetadataOptions"]["HttpTokens"] == "required"


def test_built_security_group_matches_the_intent(lab):
    assert allows(lab["rules"], 22, "203.0.113.10")
    assert not allows(lab["rules"], 22, "198.51.100.7")
    assert allows(lab["rules"], 8080, "10.0.2.50")
    assert not allows(lab["rules"], 8080, "198.51.100.7")


def test_stop_releases_public_ip_start_assigns_a_new_one(lab):
    assert lab["public_ip_before"]
    assert lab["public_ip_stopped"] is None
    assert lab["public_ip_after"]
    assert lab["public_ip_after"] != lab["public_ip_before"]
    # The private address belongs to the network interface, so it
    # comes back exactly as it was.
    assert lab["private_ip_after"] == lab["private_ip_before"]


def test_terminate_leaves_the_separate_data_volume(lab):
    ec2 = boto3.client("ec2", region_name="us-east-1")
    ec2.terminate_instances(InstanceIds=[lab["instance_id"]])
    state = ec2.describe_instances(InstanceIds=[lab["instance_id"]])["Reservations"][
        0
    ]["Instances"][0]["State"]["Name"]
    assert state == "terminated"
    volume = ec2.describe_volumes(VolumeIds=[lab["volume_id"]])["Volumes"][0]
    assert volume["State"] == "available"
    assert volume["Attachments"] == []
