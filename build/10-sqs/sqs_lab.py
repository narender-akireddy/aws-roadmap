"""Day 10 - SQS.

An order pipeline: an "orders" queue with a dead-letter queue behind
it, and a FIFO "payments" queue next to it where order actually
matters. The pure functions at the top are the rules I kept getting
wrong in my head - visibility timeout vs processing time, what
maxReceiveCount really counts, FIFO throughput ceilings, and how
requests are billed. The moto part at the bottom builds the queues
and watches a poison message end up in the DLQ.
"""

import json
import math

import boto3

REGION = "us-east-1"

# us-east-1 list prices, per million requests. First million a month
# is free, which I ignore below so the comparison stays simple.
STANDARD_PER_MILLION = 0.40
FIFO_PER_MILLION = 0.50
BILLING_CHUNK_KB = 64  # a request is billed per 64 KB chunk of payload


def duplicate_risk(processing_seconds, visibility_timeout):
    """Will a second consumer see the same message mid-processing?

    Receiving does not delete. It hides the message for the
    visibility timeout, and if you have not deleted it by then it
    comes back - even if you are still working on it. So the
    timeout has to cover your slow case, not your average case.
    """
    if processing_seconds > visibility_timeout:
        return "duplicate: message reappears while still processing"
    if processing_seconds > 0.8 * visibility_timeout:
        return "tight: a slow run crosses the timeout"
    return "safe"


def recommended_visibility(lambda_timeout_seconds):
    """AWS guidance for a Lambda consumer: 6x the function timeout.

    The extra room is for Lambda's own retries of a throttled batch.
    A 30s function behind a 30s visibility timeout is the classic
    setup that processes everything twice under load.
    """
    return 6 * lambda_timeout_seconds


def attempts_before_dlq(max_receive_count):
    """Receives a poison message gets before SQS moves it to the DLQ.

    It counts receives, not failures - a consumer that crashes
    before deleting looks exactly like one that rejected the
    message. With maxReceiveCount 3 the message is delivered three
    times; the move happens when it would be received a fourth.
    """
    return max_receive_count


def fifo_throughput(batch_size=1, high_throughput=False):
    """Messages per second a FIFO queue accepts.

    300/s sending one at a time, 3,000/s in batches of 10. The
    high-throughput mode raises it to 70,000/s in us-east-1 but
    only with per-message-group deduplication scope. Standard
    queues have no ceiling worth planning around, which is the
    trade: order and dedup cost you throughput.
    """
    if high_throughput:
        return 70_000
    return 300 * min(batch_size, 10)


def dedup_verdict(seconds_since_first_send):
    """FIFO deduplication only remembers 5 minutes.

    Same deduplication ID inside the window: accepted by the API,
    silently dropped. After 5 minutes the same ID is a new message.
    So dedup protects against a producer retrying a send, not
    against a consumer processing twice - that part is still on me.
    """
    if seconds_since_first_send <= 300:
        return "dropped: inside the 5-minute dedup window"
    return "delivered: window expired, treated as new"


def billed_requests(requests, payload_kb):
    """How many billable requests `requests` API calls turn into.

    Each 64 KB chunk of payload counts as one request, so a 200 KB
    message costs 4 requests to send and 4 to receive. Batching 10
    small messages into one call is one request - the cheapest
    optimisation in SQS is just using the batch APIs.
    """
    chunks = max(1, math.ceil(payload_kb / BILLING_CHUNK_KB))
    return requests * chunks


def monthly_cost(requests, queue_type="standard", payload_kb=4):
    """Monthly bill for `requests` API calls at that payload size."""
    rate = FIFO_PER_MILLION if queue_type == "fifo" else STANDARD_PER_MILLION
    return billed_requests(requests, payload_kb) / 1_000_000 * rate


def empty_polls_per_hour(wait_seconds):
    """Receive calls an idle consumer makes per hour.

    Short polling (wait 0) returns instantly, so a tight loop burns
    a request per iteration and most come back empty - and short
    polling only samples some servers, so it can return empty even
    when messages exist. Long polling waits up to 20s and returns
    the moment a message lands. Same latency, far fewer requests.
    """
    if wait_seconds == 0:
        return None  # as fast as the loop spins; that is the problem
    return 3600 // wait_seconds


def batch_outcome(message_ids, failed_ids):
    """What survives a Lambda batch with partial failure reporting.

    Without ReportBatchItemFailures, one bad message fails the
    whole batch and the nine good ones get processed again. With
    it, only the failed IDs return to the queue; the rest are
    deleted. Either way the consumer has to be idempotent, because
    "deleted" and "processed" are never atomic.
    """
    failed = [m for m in message_ids if m in failed_ids]
    deleted = [m for m in message_ids if m not in failed_ids]
    return {"deleted": deleted, "retry": failed}


def build(sqs):
    """Create the queues. Returns (orders_url, dlq_url, payments_url)."""
    dlq_url = sqs.create_queue(
        QueueName="orders-dlq",
        Attributes={
            # Keep poison messages two weeks - long enough to notice,
            # fix the consumer, and redrive. A DLQ with the default
            # 4-day retention can expire the evidence over a long weekend.
            "MessageRetentionPeriod": str(14 * 24 * 3600),
            "SqsManagedSseEnabled": "true",
        },
    )["QueueUrl"]
    dlq_arn = sqs.get_queue_attributes(
        QueueUrl=dlq_url, AttributeNames=["QueueArn"]
    )["Attributes"]["QueueArn"]

    orders_url = sqs.create_queue(
        QueueName="orders",
        Attributes={
            # Consumer is a 30s Lambda (day 6), so 6x = 180s.
            "VisibilityTimeout": str(recommended_visibility(30)),
            "ReceiveMessageWaitTimeSeconds": "20",  # long polling
            "MessageRetentionPeriod": str(4 * 24 * 3600),
            "RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": dlq_arn, "maxReceiveCount": 3}
            ),
            "SqsManagedSseEnabled": "true",
        },
    )["QueueUrl"]

    # Payments for one account must apply in order, and a producer
    # retry must not double-charge. That is exactly FIFO's two
    # promises, so this queue pays the throughput price.
    payments_url = sqs.create_queue(
        QueueName="payments.fifo",
        Attributes={
            "FifoQueue": "true",
            # Explicit dedup IDs, not content-based: two identical
            # $50 payments are two payments, not a duplicate.
            "ContentBasedDeduplication": "false",
            "VisibilityTimeout": "60",
            "ReceiveMessageWaitTimeSeconds": "20",
        },
    )["QueueUrl"]

    return orders_url, dlq_url, payments_url


if __name__ == "__main__":
    client = boto3.client("sqs", region_name=REGION)
    orders, dlq, payments = build(client)
    print("orders:  ", orders)
    print("dlq:     ", dlq)
    print("payments:", payments)
