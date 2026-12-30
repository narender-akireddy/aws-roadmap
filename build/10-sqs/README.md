# Day 10 - SQS

Yesterday's DynamoDB table can hold an order. It cannot slow down
the work that order triggers. If checkout writes the order and then
calls the invoice service, the email service, and the warehouse
system inline, checkout is as slow and as fragile as the worst of
the three. SQS is the buffer in between: checkout drops a message
and returns, consumers work through the backlog at their own pace,
and a warehouse outage becomes a growing queue instead of failed
checkouts. Day 6 already met SQS from the other side - the Lambda
event source mapping polling a queue in batches of 5. Today is the
queue itself.

The thing I had wrong: receiving a message does not remove it. It
hides it for the visibility timeout. Delete it and it is gone; fail
to delete it in time - crash, timeout, slow downstream - and it
reappears for another consumer, even if the first one is still
working on it. That one mechanic explains most of SQS: delivery is
at-least-once, duplicates are normal, and the consumer has to be
idempotent. There is no setting that makes a standard queue
exactly-once; there is only making a second run harmless, usually
by keying the write on the order ID so the repeat overwrites itself.

## What I built

An `orders` queue with a dead-letter queue behind it, and a
`payments.fifo` queue next to it.

- `orders`: 180s visibility timeout (the consumer is day 6's 30s
  Lambda, and AWS guidance is 6x the function timeout), 20s long
  polling, 4-day retention, SSE on, redrive policy sending a
  message to the DLQ after 3 receives.
- `orders-dlq`: 14-day retention, deliberately longer than the main
  queue. A poison message that expires out of the DLQ over a long
  weekend takes the evidence with it.
- `payments.fifo`: FIFO with explicit deduplication IDs, not
  content-based - two identical $50 payments are two payments.
  Order is per message group, so account-42's payments apply in
  sequence while account-7 runs in parallel.

The tests watch the mechanics happen: a message received, hidden,
redelivered with its receive count incremented after the timeout
lapses, then deleted; a poison message received three times and
moved to the DLQ instead of a fourth delivery; a retried FIFO send
with the same deduplication ID arriving once; a delay queue holding
a message for 2 seconds; batch send and delete of 10.

The pure functions pin the numbers I would otherwise guess at:
visibility vs processing time, FIFO's 300/s (3,000/s batched,
70,000/s high-throughput) ceiling, the 5-minute dedup window,
billing per 64 KB chunk ($0.40 per million standard requests,
$0.50 FIFO), long polling cutting an idle consumer to 180 empty
receives an hour, and partial batch failure retrying only the one
bad message out of 10 instead of all 10.

## What I took away

`maxReceiveCount` counts receives, not failures. A consumer that
crashes on a perfectly good message three times sends it to the
DLQ just the same. So the DLQ is not "bad messages", it is
"messages nobody managed to delete", and reading it is a debugging
step, not a verdict. Redriving from the DLQ back to the source
queue is a console/API operation (`StartMessageMoveTask`) once the
consumer is fixed - moto does not implement it, so that part is
documented here rather than tested.

Standard vs FIFO is a real trade, not a quality ranking. Standard
is effectively unlimited throughput, at-least-once, best-effort
order. FIFO buys ordering per group and producer-side dedup, and
charges you a throughput ceiling and 25% more per request. Orders
go standard because order 9002 does not care about 9001; payments
on one account go FIFO because a debit before its credit matters.

## Not run against real AWS

No AWS credentials on this machine, so everything ran against moto.
moto models the queue mechanics faithfully - visibility, redelivery
counts, the DLQ move, FIFO dedup and ordering, delay - but there is
no real throughput ceiling, no cross-AZ replication lag (the reason
standard queues can deliver out of order and, rarely, twice), and
no `StartMessageMoveTask` for DLQ redrive. Long polling timing is
also not meaningful locally.

To run it for real, with credentials configured:

```bash
cd build/10-sqs
python sqs_lab.py        # creates orders, orders-dlq, payments.fifo
aws sqs send-message --queue-url <orders-url> \
  --message-body '{"order": 9001}'
aws sqs receive-message --queue-url <orders-url> \
  --max-number-of-messages 1 --wait-time-seconds 20
# delete with the ReceiptHandle from the receive, or watch it
# reappear after 180s and check ApproximateReceiveCount
aws sqs get-queue-attributes --queue-url <orders-url> \
  --attribute-names ApproximateNumberOfMessages \
  ApproximateNumberOfMessagesNotVisible
```

That last pair is the CloudWatch alarm for tomorrow: visible
messages climbing means consumers are behind, not-visible climbing
means they are stuck. Cleanup when done:
`aws sqs delete-queue --queue-url <url>` for each of the three.

## Run the tests

```bash
pip install -r requirements.txt
pytest -q
```
