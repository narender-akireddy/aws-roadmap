"""VPC lab: the route table is the whole story.

A subnet is not public or private because of some flag on the subnet.
It is public if its route table sends 0.0.0.0/0 to an internet gateway,
and private if that default route points at a NAT gateway (or nowhere).
Everything else in a VPC - endpoints, peering - is just more rows in
that same table, and AWS picks the row with the longest matching
prefix. That one rule explains most "why can't this instance reach X"
debugging.

`resolve()` below is that rule in plain Python. `build_lab()` builds
the network my Terraform project already has (public + private subnet,
IGW, NAT) and then adds the two things that project does not have yet:
an S3 gateway endpoint and a VPC peering connection. It reads the
private route table back from moto and resolves a few destinations
against it.

Run it:  python vpc_lab.py
"""

import ipaddress

import boto3
from moto import mock_aws


def resolve(routes, dest_ip, service=None):
    """Return the target a route table sends `dest_ip` to, or None.

    `routes` is a list of dicts, each with a "target" and either a
    "cidr" or a "prefix_list" naming an AWS service (that is how a
    gateway endpoint shows up - a route to S3's published IP ranges,
    not to one CIDR I typed). A matching prefix-list route beats the
    default route: AWS treats it as more specific than 0.0.0.0/0, so
    S3 traffic from a private subnet skips the NAT gateway entirely.
    Among CIDR routes, longest prefix wins, same as any router.
    """
    ip = ipaddress.ip_address(dest_ip)
    best = None  # (specificity, target)
    for route in routes:
        if "prefix_list" in route:
            if service is not None and route["prefix_list"] == service:
                # More specific than any CIDR route we will see here.
                candidate = (33, route["target"])
                if best is None or candidate[0] > best[0]:
                    best = candidate
            continue
        network = ipaddress.ip_network(route["cidr"])
        if ip in network:
            candidate = (network.prefixlen, route["target"])
            if best is None or candidate[0] > best[0]:
                best = candidate
    return best[1] if best else None


def can_peer(cidr_a, cidr_b):
    """Two VPCs can only peer if their CIDR blocks do not overlap.

    Peering adds a route like 10.1.0.0/16 -> pcx-... to each side. If
    both sides claimed 10.0.0.0/16, that route would collide with the
    local route and AWS would have no way to tell the two networks
    apart, so it refuses the peering up front.
    """
    return not ipaddress.ip_network(cidr_a).overlaps(ipaddress.ip_network(cidr_b))


def _routes_from(ec2, route_table_id):
    """Read a route table back and shape it for resolve()."""
    table = ec2.describe_route_tables(RouteTableIds=[route_table_id])[
        "RouteTables"
    ][0]
    # Prefix list IDs are opaque; map the S3 one back to a name.
    s3_prefix_list = next(
        p["PrefixListId"]
        for p in ec2.describe_prefix_lists()["PrefixLists"]
        if p["PrefixListName"].endswith(".s3")
    )
    routes = []
    for route in table["Routes"]:
        target = (
            route.get("GatewayId")
            or route.get("NatGatewayId")
            or route.get("VpcPeeringConnectionId")
        )
        if route.get("DestinationPrefixListId") == s3_prefix_list:
            routes.append({"prefix_list": "s3", "target": target})
        elif route.get("DestinationCidrBlock"):
            routes.append({"cidr": route["DestinationCidrBlock"], "target": target})
    return routes


def build_lab():
    """Build the network in moto, return (ids, private_routes, public_routes)."""
    ec2 = boto3.client("ec2", region_name="us-east-1")

    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    peer_vpc = ec2.create_vpc(CidrBlock="10.1.0.0/16")["Vpc"]["VpcId"]
    public = ec2.create_subnet(
        VpcId=vpc, CidrBlock="10.0.1.0/24", AvailabilityZone="us-east-1a"
    )["Subnet"]["SubnetId"]
    private = ec2.create_subnet(
        VpcId=vpc, CidrBlock="10.0.2.0/24", AvailabilityZone="us-east-1a"
    )["Subnet"]["SubnetId"]

    igw = ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
    ec2.attach_internet_gateway(InternetGatewayId=igw, VpcId=vpc)
    public_rt = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
    ec2.create_route(
        RouteTableId=public_rt, DestinationCidrBlock="0.0.0.0/0", GatewayId=igw
    )
    ec2.associate_route_table(RouteTableId=public_rt, SubnetId=public)

    # The NAT gateway lives in the public subnet - it needs the IGW
    # route itself, which is the part people forget when they draw this.
    eip = ec2.allocate_address(Domain="vpc")["AllocationId"]
    nat = ec2.create_nat_gateway(SubnetId=public, AllocationId=eip)["NatGateway"][
        "NatGatewayId"
    ]
    private_rt = ec2.create_route_table(VpcId=vpc)["RouteTable"]["RouteTableId"]
    ec2.create_route(
        RouteTableId=private_rt, DestinationCidrBlock="0.0.0.0/0", NatGatewayId=nat
    )
    ec2.associate_route_table(RouteTableId=private_rt, SubnetId=private)

    # New for me: a gateway endpoint puts a prefix-list route to S3 in
    # the private table, so model downloads stop paying NAT data fees.
    endpoint = ec2.create_vpc_endpoint(
        VpcId=vpc,
        ServiceName="com.amazonaws.us-east-1.s3",
        VpcEndpointType="Gateway",
        RouteTableIds=[private_rt],
    )["VpcEndpoint"]["VpcEndpointId"]

    # Also new: peering to a second VPC. Both sides need a route; this
    # lab adds ours, and the README notes the return route the peer
    # side would need before anything actually flows.
    pcx = ec2.create_vpc_peering_connection(VpcId=vpc, PeerVpcId=peer_vpc)[
        "VpcPeeringConnection"
    ]["VpcPeeringConnectionId"]
    ec2.accept_vpc_peering_connection(VpcPeeringConnectionId=pcx)
    ec2.create_route(
        RouteTableId=private_rt,
        DestinationCidrBlock="10.1.0.0/16",
        VpcPeeringConnectionId=pcx,
    )

    ids = {
        "vpc": vpc,
        "peer_vpc": peer_vpc,
        "public_subnet": public,
        "private_subnet": private,
        "igw": igw,
        "nat": nat,
        "endpoint": endpoint,
        "pcx": pcx,
    }
    return ids, _routes_from(ec2, private_rt), _routes_from(ec2, public_rt)


def main():
    with mock_aws():
        ids, private_routes, public_routes = build_lab()
        print("private subnet (10.0.2.0/24) sending to:")
        cases = [
            ("10.0.1.50", None, "another subnet in my VPC"),
            ("10.1.3.20", None, "the peered VPC"),
            ("52.216.10.1", "s3", "S3 (gateway endpoint)"),
            ("8.8.8.8", None, "the internet"),
        ]
        for dest, service, label in cases:
            target = resolve(private_routes, dest, service=service)
            kind = target.split("-")[0] if target else "none"
            print(f"  {dest:<12} {label:<28} -> {kind}")
        print()
        print("public subnet (10.0.1.0/24) sending to 8.8.8.8 ->",
              resolve(public_routes, "8.8.8.8").split("-")[0])
        print("can 10.0.0.0/16 peer with 10.1.0.0/16?", can_peer("10.0.0.0/16", "10.1.0.0/16"))
        print("can 10.0.0.0/16 peer with 10.0.128.0/17?", can_peer("10.0.0.0/16", "10.0.128.0/17"))


if __name__ == "__main__":
    main()
