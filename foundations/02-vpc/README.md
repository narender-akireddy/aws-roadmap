# VPC - your own slice of the AWS network

A VPC is a gated apartment complex. The CIDR block (`10.0.0.0/16` here)
is the land it sits on, subnets are the buildings, and the route table
is the road signs at each building's exit. That last part is the thing
worth remembering: a subnet is not public or private because of a
setting on the subnet. It is public if its route table sends
`0.0.0.0/0` to an internet gateway. It is private if that default
route points at a NAT gateway instead - outbound only, like a building
where residents can leave but nobody can walk in uninvited.

I have built the basic version before. My
[aws-ai-infrastructure-terraform](https://github.com/narendarcareer-netizen/aws-ai-infrastructure-terraform)
project has public and private subnets, a NAT gateway, and flow logs,
because EKS nodes should not sit on the open internet. So this day is
about the two pieces that project does not have: a gateway endpoint
and VPC peering.

## The two new pieces

**S3 gateway endpoint.** Without one, a private instance downloading a
model from S3 sends that traffic through the NAT gateway, and NAT
charges per GB processed. A gateway endpoint adds a route to S3's
published IP ranges (a "prefix list", not a CIDR I type) pointing at
the endpoint instead. Same download, no NAT in the path, and gateway
endpoints are free. For a workload that pulls model weights, this is
real money for about four lines of Terraform.

**VPC peering.** Connects two VPCs so they can talk on private IPs -
say the EKS VPC and a second VPC holding a database. Two catches the
lab pins down: the CIDR blocks cannot overlap (both sides claiming
`10.0.0.0/16` would make routing ambiguous, so AWS refuses), and both
sides need a route. This lab adds my side (`10.1.0.0/16 -> pcx-...`);
until the peer adds the return route, packets go out and nothing comes
back, which is the classic peering debugging session.

Under both sits one rule: longest prefix wins. `10.0.1.50` matches
both `10.0.0.0/16` (local) and `0.0.0.0/0` (NAT), and local wins
because /16 is more specific than /0. Route order in the table does
not matter, same as IAM policy order yesterday.

## The lab

`vpc_lab.py` does two things:

- `resolve(routes, dest_ip, service=None)` - the longest-prefix rule
  in plain Python, including the prefix-list route an endpoint adds.
- `build_lab()` - builds the network in moto: VPC `10.0.0.0/16`,
  public `10.0.1.0/24`, private `10.0.2.0/24`, IGW, NAT in the public
  subnet, S3 gateway endpoint on the private route table, and an
  accepted peering connection to `10.1.0.0/16`. It reads the route
  tables back and resolves destinations against what AWS (moto)
  actually stored, not against what I meant to create.

```
$ python vpc_lab.py
private subnet (10.0.2.0/24) sending to:
  10.0.1.50    another subnet in my VPC     -> local
  10.1.3.20    the peered VPC               -> pcx
  52.216.10.1  S3 (gateway endpoint)        -> vpce
  8.8.8.8      the internet                 -> nat

public subnet (10.0.1.0/24) sending to 8.8.8.8 -> igw
can 10.0.0.0/16 peer with 10.1.0.0/16? True
can 10.0.0.0/16 peer with 10.0.128.0/17? False
```

## Run it

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python vpc_lab.py
.venv/bin/python -m pytest -q
```

## What was not run

moto fakes the EC2 API, so no packets actually moved and nothing here
has touched a real AWS account. In a real account the same shape is a
few CLI calls - `aws ec2 create-vpc --cidr-block 10.0.0.0/16`, then
subnets, `create-internet-gateway`, `create-nat-gateway`,
`create-vpc-endpoint --service-name com.amazonaws.us-east-1.s3
--vpc-endpoint-type Gateway`, and `create-vpc-peering-connection` -
but mind the NAT gateway: it bills by the hour even idle, so delete it
the same day. The endpoint and peering are free. One thing moto cannot
show: real S3 traffic taking the endpoint route instead of NAT, which
you would confirm in VPC flow logs (the Terraform project already
turns those on).
