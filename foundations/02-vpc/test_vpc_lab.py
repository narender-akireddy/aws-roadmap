import boto3
import pytest
from moto import mock_aws

from vpc_lab import build_lab, can_peer, resolve

PRIVATE_ROUTES = [
    {"cidr": "10.0.0.0/16", "target": "local"},
    {"cidr": "0.0.0.0/0", "target": "nat-123"},
    {"prefix_list": "s3", "target": "vpce-123"},
    {"cidr": "10.1.0.0/16", "target": "pcx-123"},
]


def test_local_traffic_stays_local():
    # 10.0.1.50 matches both 10.0.0.0/16 and 0.0.0.0/0.
    # Longest prefix wins, so it never leaves the VPC.
    assert resolve(PRIVATE_ROUTES, "10.0.1.50") == "local"


def test_internet_traffic_goes_to_nat():
    assert resolve(PRIVATE_ROUTES, "8.8.8.8") == "nat-123"


def test_s3_traffic_skips_nat_via_endpoint():
    # Same destination IP, but tagged as S3: the prefix-list route
    # beats the default route, so no NAT data-processing charge.
    assert resolve(PRIVATE_ROUTES, "52.216.10.1", service="s3") == "vpce-123"
    assert resolve(PRIVATE_ROUTES, "52.216.10.1") == "nat-123"


def test_peer_vpc_traffic_uses_peering():
    assert resolve(PRIVATE_ROUTES, "10.1.3.20") == "pcx-123"


def test_no_route_means_no_path():
    routes = [{"cidr": "10.0.0.0/16", "target": "local"}]
    assert resolve(routes, "8.8.8.8") is None


def test_route_order_does_not_matter():
    flipped = list(reversed(PRIVATE_ROUTES))
    assert resolve(flipped, "10.0.1.50") == "local"
    assert resolve(flipped, "10.1.3.20") == "pcx-123"
    assert resolve(flipped, "52.216.10.1", service="s3") == "vpce-123"


def test_peering_needs_non_overlapping_cidrs():
    assert can_peer("10.0.0.0/16", "10.1.0.0/16")
    assert not can_peer("10.0.0.0/16", "10.0.128.0/17")
    assert not can_peer("10.0.0.0/16", "10.0.0.0/16")


@pytest.fixture()
def lab():
    with mock_aws():
        yield build_lab()


def test_built_private_table_routes_as_expected(lab):
    ids, private_routes, _ = lab
    assert resolve(private_routes, "10.0.1.50") == "local"
    assert resolve(private_routes, "8.8.8.8") == ids["nat"]
    assert resolve(private_routes, "52.216.10.1", service="s3") == ids["endpoint"]
    assert resolve(private_routes, "10.1.3.20") == ids["pcx"]


def test_public_subnet_is_public_because_of_its_route(lab):
    ids, private_routes, public_routes = lab
    assert resolve(public_routes, "8.8.8.8") == ids["igw"]
    # The private table has no IGW route at all - that absence is
    # the entire definition of "private subnet".
    assert ids["igw"] not in [r["target"] for r in private_routes]


def test_peering_connection_is_active(lab):
    ids, _, _ = lab
    ec2 = boto3.client("ec2", region_name="us-east-1")
    status = ec2.describe_vpc_peering_connections(
        VpcPeeringConnectionIds=[ids["pcx"]]
    )["VpcPeeringConnections"][0]["Status"]["Code"]
    assert status == "active"
