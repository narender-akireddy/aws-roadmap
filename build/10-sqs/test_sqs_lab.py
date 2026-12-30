import json
import time

import boto3
import pytest
from moto import mock_aws

from sqs_lab import (
    REGION,
    attempts_before_dlq,
    batch_outcome,
    billed_requests,
    build,
    dedup_verdict,
    duplicate_risk,
    empty_polls_per_hour,
    fifo_throughput,
    monthly_cost,
    recommended_visibility,
)


@pytest.fixture
def queues():
    with mock_aws():
        sqs = boto3.client("sqs", region_name=REGION)
        orders, dlq, payments = build(sqs)
        yield sqs, orders, dlq, payments


def attrs(sqs, url):
    return sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])[
        "Attributes"
    ]


def test_visibility_must_cover_the_slow_case():
    assert duplicate_risk(10, 180) == "safe"
    assert duplicate_risk(160, 180).startswith("tight")
    assert duplicate_risk(200, 180).startswith("duplicate")


def test_lambda_visibility_is_six_times_the_timeout():
    # Day 6's thumbnailer had a 30s budget; its queue gets 180s.
    assert recommended_visibility(30) == 180


def test_max_receive_count_counts_receives_not_failures():
    assert attempts_before_dlq(3) == 3


def test_fifo_throughput_ceiling():
    assert fifo_throughput(batch_size=1) == 300
    assert fifo_throughput(batch_size=10) == 3_000
    assert fifo_throughput(batch_size=10, high_throughput=True) == 70_000


def test_dedup_window_is_five_minutes():
    assert dedup_verdict(60).startswith("dropped")
    assert dedup_verdict(301).startswith("delivered")


def test_billing_counts_64kb_chunks():
    assert billed_requests(1, 4) == 1
    assert billed_requests(1, 64) == 1
    assert billed_requests(1, 200) == 4
    # 10 million small standard requests = $4; FIFO is 25% more.
    assert monthly_cost(10_000_000) == pytest.approx(4.00)
    assert monthly_cost(10_000_000, queue_type="fifo") == pytest.approx(5.00)


def test_long_polling_cuts_empty_receives():
    assert empty_polls_per_hour(20) == 180
    assert empty_polls_per_hour(0) is None


def test_partial_batch_failure_only_retries_the_bad_one():
    ids = [f"m{i}" for i in range(10)]
    outcome = batch_outcome(ids, failed_ids={"m7"})
    assert outcome["retry"] == ["m7"]
    assert len(outcome["deleted"]) == 9


def test_orders_queue_is_wired_to_its_dlq(queues):
    sqs, orders, dlq, _ = queues
    a = attrs(sqs, orders)
    assert a["VisibilityTimeout"] == "180"
    assert a["ReceiveMessageWaitTimeSeconds"] == "20"
    policy = json.loads(a["RedrivePolicy"])
    assert policy["maxReceiveCount"] == 3
    assert policy["deadLetterTargetArn"] == attrs(sqs, dlq)["QueueArn"]
    # DLQ keeps messages 14 days, longer than the main queue's 4.
    assert attrs(sqs, dlq)["MessageRetentionPeriod"] == str(14 * 24 * 3600)


def test_receive_hides_then_redelivers_until_deleted(queues):
    sqs, orders, _, _ = queues
    sqs.send_message(QueueUrl=orders, MessageBody='{"order": 9001}')

    first = sqs.receive_message(
        QueueUrl=orders, MaxNumberOfMessages=1, AttributeNames=["All"]
    )["Messages"][0]
    assert first["Attributes"]["ApproximateReceiveCount"] == "1"
    # Still inside the visibility timeout: nobody else sees it.
    assert "Messages" not in sqs.receive_message(QueueUrl=orders, WaitTimeSeconds=0)

    # Consumer dies without deleting. Timeout lapses (forced to 0
    # here instead of waiting 180s) and the message comes back.
    sqs.change_message_visibility(
        QueueUrl=orders, ReceiptHandle=first["ReceiptHandle"],
        VisibilityTimeout=0,
    )
    second = sqs.receive_message(
        QueueUrl=orders, MaxNumberOfMessages=1, AttributeNames=["All"]
    )["Messages"][0]
    assert second["Attributes"]["ApproximateReceiveCount"] == "2"

    sqs.delete_message(QueueUrl=orders, ReceiptHandle=second["ReceiptHandle"])
    assert "Messages" not in sqs.receive_message(QueueUrl=orders, WaitTimeSeconds=0)


def test_poison_message_lands_in_the_dlq(queues):
    sqs, orders, dlq, _ = queues
    sqs.send_message(QueueUrl=orders, MessageBody="not json at all")

    # Three receives, never deleted - maxReceiveCount is 3.
    for expected in ("1", "2", "3"):
        msg = sqs.receive_message(
            QueueUrl=orders, MaxNumberOfMessages=1, AttributeNames=["All"]
        )["Messages"][0]
        assert msg["Attributes"]["ApproximateReceiveCount"] == expected
        sqs.change_message_visibility(
            QueueUrl=orders, ReceiptHandle=msg["ReceiptHandle"],
            VisibilityTimeout=0,
        )

    # The fourth delivery never happens; SQS moved it instead.
    assert "Messages" not in sqs.receive_message(QueueUrl=orders, WaitTimeSeconds=0)
    moved = sqs.receive_message(QueueUrl=dlq, MaxNumberOfMessages=1)["Messages"]
    assert moved[0]["Body"] == "not json at all"


def test_fifo_dedup_drops_a_producer_retry(queues):
    sqs, _, _, payments = queues
    for _ in range(2):  # same send retried after a network blip
        sqs.send_message(
            QueueUrl=payments,
            MessageBody='{"account": 42, "amount": 50}',
            MessageGroupId="account-42",
            MessageDeduplicationId="pay-2026-12-30-001",
        )
    msgs = sqs.receive_message(QueueUrl=payments, MaxNumberOfMessages=10)[
        "Messages"
    ]
    assert len(msgs) == 1


def test_fifo_keeps_order_within_a_group(queues):
    sqs, _, _, payments = queues
    for n in (1, 2, 3):
        sqs.send_message(
            QueueUrl=payments,
            MessageBody=f"step-{n}",
            MessageGroupId="account-42",
            MessageDeduplicationId=f"step-{n}",
        )
    # A different group is a different lane - it does not wait
    # behind account-42, which is how FIFO still parallelises.
    sqs.send_message(
        QueueUrl=payments,
        MessageBody="other-account",
        MessageGroupId="account-7",
        MessageDeduplicationId="other-1",
    )
    bodies = [
        m["Body"]
        for m in sqs.receive_message(QueueUrl=payments, MaxNumberOfMessages=10)[
            "Messages"
        ]
    ]
    steps = [b for b in bodies if b.startswith("step-")]
    assert steps == ["step-1", "step-2", "step-3"]
    assert "other-account" in bodies


def test_batch_send_and_delete(queues):
    sqs, orders, _, _ = queues
    entries = [
        {"Id": str(i), "MessageBody": f'{{"order": {9000 + i}}}'}
        for i in range(10)
    ]
    sent = sqs.send_message_batch(QueueUrl=orders, Entries=entries)
    assert len(sent["Successful"]) == 10

    msgs = sqs.receive_message(QueueUrl=orders, MaxNumberOfMessages=10)[
        "Messages"
    ]
    assert len(msgs) == 10
    deleted = sqs.delete_message_batch(
        QueueUrl=orders,
        Entries=[
            {"Id": str(i), "ReceiptHandle": m["ReceiptHandle"]}
            for i, m in enumerate(msgs)
        ],
    )
    assert len(deleted["Successful"]) == 10
    assert attrs(sqs, orders)["ApproximateNumberOfMessages"] == "0"


def test_delay_queue_holds_the_message(queues):
    sqs, _, _, _ = queues
    # A retry-with-backoff queue: nothing is visible for 2 seconds.
    url = sqs.create_queue(
        QueueName="orders-retry", Attributes={"DelaySeconds": "2"}
    )["QueueUrl"]
    sqs.send_message(QueueUrl=url, MessageBody="try me later")
    assert "Messages" not in sqs.receive_message(QueueUrl=url, WaitTimeSeconds=0)
    time.sleep(2.2)
    assert len(sqs.receive_message(QueueUrl=url, WaitTimeSeconds=0)["Messages"]) == 1
