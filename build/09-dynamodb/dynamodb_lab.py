"""DynamoDB lab: design for the questions, not for the entities.

Yesterday's RDS table was normalized the way I was taught: users in
one table, orders in another, a JOIN at read time to stitch them
together. DynamoDB has no JOIN. So the design work flips around -
I list the access patterns first ("get a user and their recent
orders", "find a user by email", "list orders waiting to ship"),
then shape keys so each question is one Query against one
partition. That is the whole single-table idea: different entity
types share one table, told apart by key prefixes like USER#1001
and ORDER#2026-12-01#9001, and data gets duplicated into a GSI on
purpose because storage is cheap and a second round trip is not.

The other flip is scaling. There is no instance, no connection
pool - yesterday's Lambda-burst connection problem simply does not
exist here, because every call is an IAM-signed HTTP request. What
replaces it is the partition key. DynamoDB spreads items across
partitions by hashing the partition key, and each partition has a
ceiling (about 1,000 write units and 3,000 read units a second).
Pick a low-cardinality key like status, or funnel everything
through one celebrity user, and that one partition throttles while
the table as a whole looks idle. A hot partition is the DynamoDB
version of the connection budget: capacity you paid for that the
hot spot cannot use.

The helpers pin the arithmetic: capacity units round up (writes in
1 KB chunks, reads in 4 KB), eventual reads cost half of strong
ones, transactions cost double, and on-demand vs provisioned is a
bet on how steady the traffic is. `build_lab()` creates the table
in moto: on-demand, one overloaded GSI serving both email lookup
and order-status listing, TTL on sessions, streams on, point-in-
time recovery on, plus a small provisioned table with autoscaling
so the two billing modes sit side by side.

Run it:  python dynamodb_lab.py
"""

import math
import time

import boto3

REGION = "us-east-1"
TABLE = "app"
PROVISIONED_TABLE = "app-provisioned"

# Per-partition ceilings. A partition is also capped at 10 GB of
# storage; past any of these, DynamoDB splits it - but a single
# partition *key value* can never use more than one partition's
# ceiling, which is what makes hot keys throttle.
PARTITION_WCU = 1000
PARTITION_RCU = 3000
PARTITION_GB = 10

# us-east-1 standard table class, approximate and they drift.
# Provisioned is per unit-hour whether I use it or not; on-demand
# is per request unit actually consumed. Storage is the same
# $0.25/GB-month either way.
PROVISIONED_WCU_HOUR = 0.00065
PROVISIONED_RCU_HOUR = 0.00013
ON_DEMAND_PER_MILLION_WRITES = 1.25
ON_DEMAND_PER_MILLION_READS = 0.25
STORAGE_PER_GB_MONTH = 0.25
HOURS_PER_MONTH = 730
SECONDS_PER_MONTH = 30 * 24 * 3600


def write_capacity(item_size_kb, writes_per_second, transactional=False):
    """Write units per second for items of this size.

    One write unit is one write a second for an item up to 1 KB.
    A 2.5 KB item costs 3 units, not 2.5 - it rounds up, so item
    size is a billing decision. Transactional writes cost double
    because DynamoDB writes the item twice under the hood
    (prepare, then commit).
    """
    units = math.ceil(item_size_kb) * writes_per_second
    return units * 2 if transactional else units


def read_capacity(item_size_kb, reads_per_second, consistency="eventual"):
    """Read units per second.

    One read unit is one *strongly consistent* read a second for
    an item up to 4 KB. Eventually consistent reads - the default -
    cost half. Transactional reads cost double the strong price.
    So the same 3 KB item read 100 times a second is 50 units
    eventual, 100 strong, 200 transactional: consistency is a
    line item, not just a correctness knob.
    """
    base = math.ceil(item_size_kb / 4) * reads_per_second
    if consistency == "eventual":
        return base / 2
    if consistency == "strong":
        return base
    if consistency == "transactional":
        return base * 2
    raise ValueError(f"unknown consistency: {consistency}")


def partitions_needed(total_wcu, total_rcu, storage_gb):
    """How many partitions the table splits into, at minimum.

    Whichever ceiling bites first decides. This is also why a
    table never shrinks its partition count back down - splits
    are one-way, so a load test that spikes throughput leaves
    the table spread thinner afterwards.
    """
    return max(
        1,
        math.ceil(total_wcu / PARTITION_WCU),
        math.ceil(total_rcu / PARTITION_RCU),
        math.ceil(storage_gb / PARTITION_GB),
    )


def hot_partition(total_units_per_second, busiest_key_share, kind="write"):
    """Does the busiest partition key value throttle on its own?

    Provisioning 5,000 write units does not help if 40% of the
    writes land on one key value: that key gets 2,000 units a
    second against a ~1,000 ceiling and throttles, while the
    table-level graph sits at 40% and looks healthy. The fix is
    a better key (add a suffix to spread it, or pick something
    high-cardinality), not more capacity.
    """
    ceiling = PARTITION_WCU if kind == "write" else PARTITION_RCU
    busiest = total_units_per_second * busiest_key_share
    return {
        "busiest_key_units": busiest,
        "partition_ceiling": ceiling,
        "throttles": busiest > ceiling,
    }


def monthly_cost(mode, provisioned_wcu, provisioned_rcu,
                 avg_wcu, avg_rcu, storage_gb):
    """On-demand vs provisioned for the same workload.

    Provisioned bills the ceiling I set, used or not. On-demand
    bills the average actually consumed, at a higher per-unit
    rate. Steady traffic near the ceiling: provisioned wins.
    Spiky traffic where the peak is 50x the average: on-demand
    wins, because provisioned would bill the peak all month.
    Autoscaling narrows the gap but reacts in minutes, so it
    does not save a sudden spike.
    """
    storage = storage_gb * STORAGE_PER_GB_MONTH
    if mode == "provisioned":
        throughput = HOURS_PER_MONTH * (
            provisioned_wcu * PROVISIONED_WCU_HOUR
            + provisioned_rcu * PROVISIONED_RCU_HOUR
        )
    elif mode == "on-demand":
        throughput = (
            avg_wcu * SECONDS_PER_MONTH / 1_000_000
            * ON_DEMAND_PER_MILLION_WRITES
            + avg_rcu * SECONDS_PER_MONTH / 1_000_000
            * ON_DEMAND_PER_MILLION_READS
        )
    else:
        raise ValueError(f"unknown mode: {mode}")
    return {
        "throughput": round(throughput, 2),
        "storage": round(storage, 2),
        "total": round(throughput + storage, 2),
    }


def ttl_status(expires_at_epoch, now_epoch):
    """What TTL expiry actually means for a reader.

    TTL is a background sweeper, not a delete at the deadline:
    DynamoDB typically removes expired items within 48 hours,
    and until it does, the item is still returned by reads. So
    anything that must stop working at expiry - a session token,
    say - has to check the timestamp in the app too. TTL is for
    cleanup and storage bills, not for correctness.
    """
    if expires_at_epoch > now_epoch:
        return "live"
    return "expired - may still be readable until the sweeper runs"


def read_your_writes(consistency, via_gsi=False):
    """Will a read right after a write see that write?

    A strongly consistent read on the base table will. An
    eventually consistent read might not - it can land on a
    replica that has not caught up, the same lag as yesterday's
    RDS read replica, just usually sub-second. A GSI is always
    eventually consistent; strong reads are not offered on one
    at all, so "find user by email, then trust it immediately"
    needs a base-table read to confirm.
    """
    if via_gsi:
        return "not guaranteed - GSIs are always eventually consistent"
    if consistency == "strong":
        return "guaranteed"
    return "not guaranteed - the replica may not have caught up"


def in_sparse_gsi(item, gsi_partition_attr="GSI1PK"):
    """Sparse index membership: no GSI key attribute, no index entry.

    Only items carrying the GSI key attributes appear in the
    index. That is a feature, not a gap - it is how one table
    holds sessions that never pollute the email/status index,
    and how "orders awaiting shipment" can be an index over
    just the orders that still need shipping.
    """
    return gsi_partition_attr in item


def _item(**attrs):
    """Tiny marshaller for the string/number items this lab uses."""
    out = {}
    for name, value in attrs.items():
        if isinstance(value, (int, float)):
            out[name] = {"N": str(value)}
        else:
            out[name] = {"S": str(value)}
    return out


def build_lab():
    """Create the tables and seed items; return clients and facts.

    Single table `app`, on-demand. Access patterns it serves:
    user + their orders in one Query (PK = USER#1001), user by
    email via GSI1 (GSI1PK = EMAIL#...), orders by status via
    the same GSI1 (GSI1PK = STATUS#SHIPPED) - one index,
    overloaded for two questions, which is normal here and
    would be a code smell in Postgres.
    """
    ddb = boto3.client("dynamodb", region_name=REGION)
    autoscaling = boto3.client("application-autoscaling",
                               region_name=REGION)

    ddb.create_table(
        TableName=TABLE,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
            {"AttributeName": "GSI1PK", "AttributeType": "S"},
            {"AttributeName": "GSI1SK", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "GSI1",
            "KeySchema": [
                {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        StreamSpecification={
            "StreamEnabled": True,
            "StreamViewType": "NEW_AND_OLD_IMAGES",
        },
        SSESpecification={"Enabled": True, "SSEType": "KMS"},
        DeletionProtectionEnabled=True,
    )
    ddb.update_time_to_live(
        TableName=TABLE,
        TimeToLiveSpecification={"Enabled": True,
                                 "AttributeName": "expires_at"},
    )
    ddb.update_continuous_backups(
        TableName=TABLE,
        PointInTimeRecoverySpecification={
            "PointInTimeRecoveryEnabled": True},
    )

    items = [
        # Profile and orders share the USER#1001 partition, so
        # "user and their orders" is one Query, no JOIN.
        _item(PK="USER#1001", SK="PROFILE", name="Narender",
              email="narender@example.com", version=1,
              GSI1PK="EMAIL#narender@example.com", GSI1SK="USER#1001"),
        _item(PK="USER#1001", SK="ORDER#2026-12-01#9001",
              status="SHIPPED", total=49,
              GSI1PK="STATUS#SHIPPED",
              GSI1SK="ORDER#2026-12-01#9001"),
        _item(PK="USER#1001", SK="ORDER#2026-12-20#9002",
              status="PENDING", total=129,
              GSI1PK="STATUS#PENDING",
              GSI1SK="ORDER#2026-12-20#9002"),
        _item(PK="USER#1002", SK="PROFILE", name="Second User",
              email="second@example.com", version=1,
              GSI1PK="EMAIL#second@example.com", GSI1SK="USER#1002"),
        # A session with a TTL and no GSI keys: it lives in the
        # table but never appears in GSI1 (sparse index).
        _item(PK="SESSION#abc123", SK="SESSION", user_id="1001",
              expires_at=int(time.time()) + 3600),
        # Inventory, decremented transactionally with an order.
        _item(PK="PRODUCT#SKU-42", SK="INVENTORY", stock=10),
    ]
    for item in items:
        ddb.put_item(TableName=TABLE, Item=item)

    # The other billing mode, small: 5/5 provisioned with
    # target-tracking autoscaling at 70% utilization.
    ddb.create_table(
        TableName=PROVISIONED_TABLE,
        BillingMode="PROVISIONED",
        ProvisionedThroughput={"ReadCapacityUnits": 5,
                               "WriteCapacityUnits": 5},
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}],
    )
    for dimension, maximum in (
            ("dynamodb:table:WriteCapacityUnits", 100),
            ("dynamodb:table:ReadCapacityUnits", 50)):
        autoscaling.register_scalable_target(
            ServiceNamespace="dynamodb",
            ResourceId=f"table/{PROVISIONED_TABLE}",
            ScalableDimension=dimension,
            MinCapacity=5, MaxCapacity=maximum,
        )
        metric = ("DynamoDBWriteCapacityUtilization"
                  if "Write" in dimension
                  else "DynamoDBReadCapacityUtilization")
        autoscaling.put_scaling_policy(
            ServiceNamespace="dynamodb",
            ResourceId=f"table/{PROVISIONED_TABLE}",
            ScalableDimension=dimension,
            PolicyName=f"{dimension.split(':')[-1]}-target",
            PolicyType="TargetTrackingScaling",
            TargetTrackingScalingPolicyConfiguration={
                "TargetValue": 70.0,
                "PredefinedMetricSpecification": {
                    "PredefinedMetricType": metric},
            },
        )

    return {"ddb": ddb, "autoscaling": autoscaling,
            "table": TABLE, "provisioned_table": PROVISIONED_TABLE}


if __name__ == "__main__":
    from moto import mock_aws

    with mock_aws():
        lab = build_lab()
        ddb = lab["ddb"]
        resp = ddb.query(
            TableName=TABLE,
            KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": {"S": "USER#1001"}},
        )
        print("USER#1001 partition, one Query, no JOIN:")
        for item in resp["Items"]:
            print(" ", item["PK"]["S"], item["SK"]["S"])
        print("hot partition check (5000 WCU, 40% on one key):",
              hot_partition(5000, 0.4))
        print("steady 50/50 provisioned vs on-demand:",
              monthly_cost("provisioned", 50, 50, 50, 50, 10),
              monthly_cost("on-demand", 50, 50, 50, 50, 10))
