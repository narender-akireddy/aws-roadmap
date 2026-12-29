import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from dynamodb_lab import (
    TABLE,
    build_lab,
    hot_partition,
    in_sparse_gsi,
    monthly_cost,
    partitions_needed,
    read_capacity,
    read_your_writes,
    ttl_status,
    write_capacity,
)


def test_write_units_round_up_to_whole_kb():
    # 1 write unit = 1 write/sec for an item up to 1 KB. A 2.5 KB
    # item at 10 writes/sec is 30 units, not 25.
    assert write_capacity(0.4, 10) == 10
    assert write_capacity(2.5, 10) == 30


def test_transactional_writes_cost_double():
    assert write_capacity(1, 10, transactional=True) == 20


def test_read_units_depend_on_consistency():
    # Same 3 KB item, 100 reads/sec: eventual is half the strong
    # price, transactional is double it.
    assert read_capacity(3, 100, "eventual") == 50
    assert read_capacity(3, 100, "strong") == 100
    assert read_capacity(3, 100, "transactional") == 200
    # Reads round up in 4 KB chunks: 5 KB strong = 2 units a read.
    assert read_capacity(5, 10, "strong") == 20
    with pytest.raises(ValueError):
        read_capacity(1, 1, "linearizable")


def test_partitions_split_on_whichever_ceiling_bites():
    assert partitions_needed(500, 1000, 5) == 1
    assert partitions_needed(2500, 1000, 5) == 3    # write ceiling
    assert partitions_needed(500, 10000, 5) == 4    # read ceiling
    assert partitions_needed(500, 1000, 95) == 10   # 10 GB each


def test_hot_partition_throttles_while_table_looks_idle():
    # 5,000 WCU provisioned, but 40% of writes hit one key value:
    # 2,000 units against a ~1,000 per-partition ceiling. More
    # table capacity does not fix a bad key.
    hot = hot_partition(5000, 0.4)
    assert hot["busiest_key_units"] == 2000
    assert hot["throttles"] is True
    assert hot_partition(5000, 0.1)["throttles"] is False


def test_provisioned_wins_steady_on_demand_wins_spiky():
    # Steady 50/50 around the clock: provisioned bills the units,
    # on-demand bills every request at a higher rate.
    steady_prov = monthly_cost("provisioned", 50, 50, 50, 50, 10)
    steady_od = monthly_cost("on-demand", 50, 50, 50, 50, 10)
    assert steady_prov["total"] < steady_od["total"]
    # Peak 50 but average 1: provisioned still bills 50 all month.
    spiky_prov = monthly_cost("provisioned", 50, 50, 1, 1, 10)
    spiky_od = monthly_cost("on-demand", 50, 50, 1, 1, 10)
    assert spiky_od["total"] < spiky_prov["total"]
    with pytest.raises(ValueError):
        monthly_cost("reserved", 1, 1, 1, 1, 1)


def test_ttl_expiry_is_not_a_delete_deadline():
    assert ttl_status(2000, 1000) == "live"
    assert "may still be readable" in ttl_status(1000, 2000)


def test_read_your_writes_needs_strong_on_the_base_table():
    assert read_your_writes("strong") == "guaranteed"
    assert "not guaranteed" in read_your_writes("eventual")
    # GSIs never offer strong reads, whatever you ask for.
    assert "GSI" in read_your_writes("strong", via_gsi=True)


def test_sparse_gsi_membership_is_opt_in_by_attribute():
    assert in_sparse_gsi({"PK": "USER#1", "GSI1PK": "EMAIL#a@b.c"})
    assert not in_sparse_gsi({"PK": "SESSION#x", "SK": "SESSION"})


@mock_aws
def test_table_shape_on_demand_gsi_streams_pitr_ttl():
    lab = build_lab()
    ddb = lab["ddb"]
    table = ddb.describe_table(TableName=TABLE)["Table"]
    assert table["BillingModeSummary"]["BillingMode"] == "PAY_PER_REQUEST"
    assert table["DeletionProtectionEnabled"] is True
    assert table["StreamSpecification"]["StreamViewType"] == \
        "NEW_AND_OLD_IMAGES"
    gsi = table["GlobalSecondaryIndexes"][0]
    assert gsi["IndexName"] == "GSI1"
    ttl = ddb.describe_time_to_live(TableName=TABLE)
    assert ttl["TimeToLiveDescription"]["AttributeName"] == "expires_at"
    backups = ddb.describe_continuous_backups(TableName=TABLE)
    pitr = backups["ContinuousBackupsDescription"][
        "PointInTimeRecoveryDescription"]
    assert pitr["PointInTimeRecoveryStatus"] == "ENABLED"


@mock_aws
def test_one_query_gets_user_and_orders_no_join():
    lab = build_lab()
    ddb = lab["ddb"]
    resp = ddb.query(
        TableName=TABLE,
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": {"S": "USER#1001"}},
    )
    sks = [i["SK"]["S"] for i in resp["Items"]]
    # Sort key order puts the orders in date order for free.
    assert sks == ["ORDER#2026-12-01#9001", "ORDER#2026-12-20#9002",
                   "PROFILE"]
    orders = ddb.query(
        TableName=TABLE,
        KeyConditionExpression="PK = :pk AND begins_with(SK, :o)",
        ExpressionAttributeValues={":pk": {"S": "USER#1001"},
                                   ":o": {"S": "ORDER#"}},
    )
    assert orders["Count"] == 2


@mock_aws
def test_overloaded_gsi_answers_email_and_status():
    lab = build_lab()
    ddb = lab["ddb"]
    by_email = ddb.query(
        TableName=TABLE, IndexName="GSI1",
        KeyConditionExpression="GSI1PK = :pk",
        ExpressionAttributeValues={
            ":pk": {"S": "EMAIL#narender@example.com"}},
    )
    assert by_email["Count"] == 1
    assert by_email["Items"][0]["PK"]["S"] == "USER#1001"
    shipped = ddb.query(
        TableName=TABLE, IndexName="GSI1",
        KeyConditionExpression="GSI1PK = :pk",
        ExpressionAttributeValues={":pk": {"S": "STATUS#SHIPPED"}},
    )
    assert shipped["Count"] == 1
    assert shipped["Items"][0]["SK"]["S"] == "ORDER#2026-12-01#9001"
    # The session and the inventory item have no GSI keys, so
    # they are not in the index at all: 6 items in the table,
    # only the 4 profiles/orders in GSI1.
    assert ddb.scan(TableName=TABLE)["Count"] == 6
    assert ddb.scan(TableName=TABLE, IndexName="GSI1")["Count"] == 4


@mock_aws
def test_conditional_put_refuses_to_overwrite_profile():
    lab = build_lab()
    ddb = lab["ddb"]
    with pytest.raises(ClientError) as err:
        ddb.put_item(
            TableName=TABLE,
            Item={"PK": {"S": "USER#1001"}, "SK": {"S": "PROFILE"}},
            ConditionExpression="attribute_not_exists(PK)",
        )
    assert err.value.response["Error"]["Code"] == \
        "ConditionalCheckFailedException"


@mock_aws
def test_optimistic_locking_with_a_version_attribute():
    lab = build_lab()
    ddb = lab["ddb"]
    key = {"PK": {"S": "USER#1001"}, "SK": {"S": "PROFILE"}}
    # Two writers read version 1. The first update wins...
    ddb.update_item(
        TableName=TABLE, Key=key,
        UpdateExpression="SET #n = :n, version = :new",
        ConditionExpression="version = :old",
        ExpressionAttributeNames={"#n": "name"},
        ExpressionAttributeValues={":n": {"S": "N. Akireddy"},
                                   ":old": {"N": "1"},
                                   ":new": {"N": "2"}},
    )
    # ...the second, still holding version 1, is refused instead
    # of silently clobbering the first writer's change.
    with pytest.raises(ClientError) as err:
        ddb.update_item(
            TableName=TABLE, Key=key,
            UpdateExpression="SET #n = :n, version = :new",
            ConditionExpression="version = :old",
            ExpressionAttributeNames={"#n": "name"},
            ExpressionAttributeValues={":n": {"S": "Stale Write"},
                                       ":old": {"N": "1"},
                                       ":new": {"N": "2"}},
        )
    assert err.value.response["Error"]["Code"] == \
        "ConditionalCheckFailedException"


@mock_aws
def test_transaction_order_and_stock_move_together_or_not_at_all():
    lab = build_lab()
    ddb = lab["ddb"]

    def place_order(order_sk, quantity):
        return ddb.transact_write_items(TransactItems=[
            {"Put": {"TableName": TABLE, "Item": {
                "PK": {"S": "USER#1002"}, "SK": {"S": order_sk},
                "status": {"S": "PENDING"}}}},
            {"Update": {
                "TableName": TABLE,
                "Key": {"PK": {"S": "PRODUCT#SKU-42"},
                        "SK": {"S": "INVENTORY"}},
                "UpdateExpression": "SET stock = stock - :q",
                "ConditionExpression": "stock >= :q",
                "ExpressionAttributeValues": {":q": {"N": str(quantity)}},
            }},
        ])

    place_order("ORDER#2026-12-29#9003", 3)
    stock = ddb.get_item(
        TableName=TABLE,
        Key={"PK": {"S": "PRODUCT#SKU-42"}, "SK": {"S": "INVENTORY"}},
        ConsistentRead=True,
    )["Item"]["stock"]["N"]
    assert stock == "7"
    # Asking for more than the stock fails the whole transaction:
    # no order item is left behind without its stock decrement.
    with pytest.raises(ClientError):
        place_order("ORDER#2026-12-29#9004", 100)
    missing = ddb.get_item(
        TableName=TABLE,
        Key={"PK": {"S": "USER#1002"},
             "SK": {"S": "ORDER#2026-12-29#9004"}},
    )
    assert "Item" not in missing


@mock_aws
def test_provisioned_table_has_autoscaling_targets():
    lab = build_lab()
    ddb, autoscaling = lab["ddb"], lab["autoscaling"]
    table = ddb.describe_table(
        TableName=lab["provisioned_table"])["Table"]
    throughput = table["ProvisionedThroughput"]
    assert throughput["ReadCapacityUnits"] == 5
    assert throughput["WriteCapacityUnits"] == 5
    targets = autoscaling.describe_scalable_targets(
        ServiceNamespace="dynamodb")["ScalableTargets"]
    by_dimension = {t["ScalableDimension"]: t for t in targets}
    write = by_dimension["dynamodb:table:WriteCapacityUnits"]
    assert (write["MinCapacity"], write["MaxCapacity"]) == (5, 100)
    read = by_dimension["dynamodb:table:ReadCapacityUnits"]
    assert (read["MinCapacity"], read["MaxCapacity"]) == (5, 50)
