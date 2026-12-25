"""Route 53 lab: DNS that makes decisions, on a cache's schedule.

Every earlier day ended with something that has an address - an EC2
instance, an S3 bucket, an EKS load balancer in my Terraform project.
Route 53 is how a name finds that address, and it is not a plain
lookup table. Two things make it different from the DNS I pictured:

1. A name can have several records and a routing policy picks among
   them per query. Weighted splits traffic 90/10 between two
   versions for a canary. Failover serves the primary until its
   health check fails, then the secondary. The record set is a
   small load-balancing decision, made at DNS time.
2. Every answer carries a TTL and resolvers cache it. Changing a
   record does not move traffic instantly - it moves as caches
   expire. A 300-second TTL means up to five minutes of clients
   still going to the old address after I "made the change". That
   is why the lab uses TTL 60 on anything I might fail over, and
   why you lower the TTL a day *before* a planned migration.

Plus the one rule that bites everyone once: no CNAME at the zone
apex (example.com itself). The apex already holds NS and SOA
records, and a CNAME cannot coexist with other records. AWS's
answer is an alias record, which behaves like a CNAME but is legal
at the apex and free to query.

`pick_weighted()` and `pick_failover()` pin the routing decisions
in plain Python. `build_lab()` creates the zones and records in
moto and reads them back.

Run it:  python route53_lab.py
"""

import boto3
from moto import mock_aws

ZONE = "example.com"
# Canonical hosted zone id for ALBs in us-east-1. Every AWS service
# that can be an alias target publishes one of these per region;
# the lab's load balancer is fictional, the id is the real one.
ALB_ZONE_ID = "Z35SXDOTRQ7X7K"
ALB_DNS = "inference-alb-123456789.us-east-1.elb.amazonaws.com"


def pick_weighted(records, roll):
    """Which record a weighted query returns for a given roll.

    `records` is [(name, weight), ...] and `roll` is a number in
    [0, total weight). Route 53 rolls roughly uniformly, so weight
    90 vs 10 sends about 90% of queries to the first record - over
    thousands of queries, not exactly 90 of the first 100, and a
    resolver caching one answer skews it further for its clients.

    Two edges: a weight of 0 never gets picked (the way to drain a
    version without deleting it), but if *every* weight is 0,
    Route 53 treats them as equal instead of returning nothing.
    """
    total = sum(weight for _, weight in records)
    if total == 0:
        index = int(roll * len(records)) % len(records)
        return records[index][0]
    edge = 0
    for name, weight in records:
        edge += weight
        if roll < edge:
            return name
    return records[-1][0]


def pick_failover(primary_healthy, secondary_healthy):
    """Which record a failover pair returns.

    Primary while its health check passes, secondary once it fails.
    If both are unhealthy Route 53 returns the primary anyway -
    a name that resolves to a sick server beats a name that does
    not resolve at all, and the primary is where I would look first.
    """
    if primary_healthy or not secondary_healthy:
        return "primary"
    return "secondary"


def can_use_cname(name, zone):
    """False at the zone apex, True for any subdomain.

    example.com already carries the zone's NS and SOA records, and
    DNS forbids a CNAME next to other records. www.example.com has
    no such company, so a CNAME is fine there. The apex needs an
    alias record instead.
    """
    return name.rstrip(".") != zone.rstrip(".")


def seconds_stale(ttl, cached_seconds_before_change):
    """How long a resolver keeps serving the old answer after a change.

    A resolver that cached the record just before I changed it
    serves the old value for almost the whole TTL. One that cached
    it `cached_seconds_before_change` ago has that much less left.
    Worst case is the TTL itself, which is the number to plan a
    cutover around.
    """
    return max(ttl - cached_seconds_before_change, 0)


def _change(client, zone_id, changes):
    client.change_resource_record_sets(
        HostedZoneId=zone_id, ChangeBatch={"Changes": changes}
    )


def _upsert(record):
    return {"Action": "UPSERT", "ResourceRecordSet": record}


def build_lab():
    """Create the zones and records in moto, read them back.

    Public zone example.com:
      - apex alias -> the ALB (no CNAME allowed up there)
      - api weighted blue 90 / green 10, then shifted to 50/50
      - app failover primary/secondary, health check on primary
      - www CNAME -> api
    Private zone internal.example.com tied to a VPC, so db resolves
    only inside the network from day 2.
    """
    route53 = boto3.client("route53", region_name="us-east-1")
    ec2 = boto3.client("ec2", region_name="us-east-1")

    zone_id = route53.create_hosted_zone(
        Name=ZONE, CallerReference="route53-lab-public"
    )["HostedZone"]["Id"]

    health_check_id = route53.create_health_check(
        CallerReference="route53-lab-primary",
        HealthCheckConfig={
            "Type": "HTTPS",
            "FullyQualifiedDomainName": f"app.{ZONE}",
            "Port": 443,
            "ResourcePath": "/health",
            "RequestInterval": 30,
            "FailureThreshold": 3,
        },
    )["HealthCheck"]["Id"]

    _change(
        route53,
        zone_id,
        [
            _upsert(
                {
                    "Name": ZONE,
                    "Type": "A",
                    "AliasTarget": {
                        "HostedZoneId": ALB_ZONE_ID,
                        "DNSName": ALB_DNS,
                        "EvaluateTargetHealth": True,
                    },
                }
            ),
            _upsert(
                {
                    "Name": f"api.{ZONE}",
                    "Type": "A",
                    "TTL": 60,
                    "SetIdentifier": "blue",
                    "Weight": 90,
                    "ResourceRecords": [{"Value": "10.0.0.11"}],
                }
            ),
            _upsert(
                {
                    "Name": f"api.{ZONE}",
                    "Type": "A",
                    "TTL": 60,
                    "SetIdentifier": "green",
                    "Weight": 10,
                    "ResourceRecords": [{"Value": "10.0.0.12"}],
                }
            ),
            _upsert(
                {
                    "Name": f"app.{ZONE}",
                    "Type": "A",
                    "TTL": 60,
                    "SetIdentifier": "primary",
                    "Failover": "PRIMARY",
                    "HealthCheckId": health_check_id,
                    "ResourceRecords": [{"Value": "10.0.1.11"}],
                }
            ),
            _upsert(
                {
                    "Name": f"app.{ZONE}",
                    "Type": "A",
                    "TTL": 60,
                    "SetIdentifier": "secondary",
                    "Failover": "SECONDARY",
                    "ResourceRecords": [{"Value": "10.0.1.12"}],
                }
            ),
            _upsert(
                {
                    "Name": f"www.{ZONE}",
                    "Type": "CNAME",
                    "TTL": 300,
                    "ResourceRecords": [{"Value": f"api.{ZONE}"}],
                }
            ),
        ],
    )

    # The canary looked fine, so green takes half the traffic. One
    # UPSERT per record; resolvers pick the new split up as their
    # 60-second caches expire, not all at once.
    for name, ip in (("blue", "10.0.0.11"), ("green", "10.0.0.12")):
        _change(
            route53,
            zone_id,
            [
                _upsert(
                    {
                        "Name": f"api.{ZONE}",
                        "Type": "A",
                        "TTL": 60,
                        "SetIdentifier": name,
                        "Weight": 50,
                        "ResourceRecords": [{"Value": ip}],
                    }
                )
            ],
        )

    vpc_id = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    private_zone_id = route53.create_hosted_zone(
        Name=f"internal.{ZONE}",
        CallerReference="route53-lab-private",
        VPC={"VPCRegion": "us-east-1", "VPCId": vpc_id},
        HostedZoneConfig={"PrivateZone": True},
    )["HostedZone"]["Id"]
    _change(
        route53,
        private_zone_id,
        [
            _upsert(
                {
                    "Name": f"db.internal.{ZONE}",
                    "Type": "A",
                    "TTL": 60,
                    "ResourceRecords": [{"Value": "10.0.3.20"}],
                }
            )
        ],
    )

    records = route53.list_resource_record_sets(HostedZoneId=zone_id)[
        "ResourceRecordSets"
    ]
    by_name = {}
    for record in records:
        by_name.setdefault(record["Name"], []).append(record)

    weighted = {
        r["SetIdentifier"]: r["Weight"]
        for r in by_name[f"api.{ZONE}."]
    }
    failover = {
        r["SetIdentifier"]: r for r in by_name[f"app.{ZONE}."]
    }
    apex = [r for r in by_name[f"{ZONE}."] if r["Type"] == "A"][0]
    private_zone = route53.get_hosted_zone(Id=private_zone_id)

    return {
        "zone_id": zone_id,
        "nameservers": [
            r["Value"]
            for r in by_name[f"{ZONE}."]
            if r["Type"] == "NS"
            for r in r["ResourceRecords"]
        ],
        "apex_alias_target": apex["AliasTarget"]["DNSName"],
        "apex_has_ttl": "TTL" in apex,
        "weighted_after_shift": weighted,
        "failover_primary_health_check": failover["primary"].get(
            "HealthCheckId"
        ),
        "health_check_id": health_check_id,
        "www_cname_target": by_name[f"www.{ZONE}."][0][
            "ResourceRecords"
        ][0]["Value"],
        "private_zone_vpc": private_zone["VPCs"][0]["VPCId"],
        "vpc_id": vpc_id,
    }


def main():
    with mock_aws():
        lab = build_lab()

    print(f"zone {ZONE}: {len(lab['nameservers'])} nameservers, "
          f"apex alias -> {lab['apex_alias_target']}")
    print(f"api.{ZONE} weighted after canary shift: "
          f"{lab['weighted_after_shift']}")
    print(f"app.{ZONE} failover primary health check: "
          f"{lab['failover_primary_health_check'] is not None}")
    print(f"www.{ZONE} CNAME -> {lab['www_cname_target']}")
    print(f"internal.{ZONE} private zone on VPC: "
          f"{lab['private_zone_vpc'] == lab['vpc_id']}")
    print()
    print("weighted rolls out of 100 (blue 90 / green 10):")
    for roll in (0, 45, 89, 90, 99):
        print(f"  roll {roll:>2} -> "
              f"{pick_weighted([('blue', 90), ('green', 10)], roll)}")
    print()
    print("failover:")
    for primary, secondary in ((True, True), (False, True),
                               (False, False)):
        print(f"  primary healthy={primary}, secondary "
              f"healthy={secondary} -> "
              f"{pick_failover(primary, secondary)}")
    print()
    print("stale cache after a record change, TTL 300:")
    for cached_ago in (0, 120, 299, 300):
        print(f"  cached {cached_ago:>3}s before the change -> "
              f"old answer for {seconds_stale(300, cached_ago)}s more")


if __name__ == "__main__":
    main()
