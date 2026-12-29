# Day 9 - DynamoDB

Yesterday was RDS: normalized tables, a JOIN at read time, and a
connection budget that a Lambda burst could drain. DynamoDB flips
both. There is no JOIN, so I design backwards from the questions
the app asks. And there is no connection pool - every call is an
IAM-signed HTTP request - so the scaling limit moves somewhere
else: the partition key.

The single-table idea took me a while to accept. One table, `app`,
holds profiles, orders, sessions and inventory, told apart by key
prefixes: `USER#1001` / `PROFILE`, `USER#1001` /
`ORDER#2026-12-01#9001`, `SESSION#abc123`, `PRODUCT#SKU-42`.
Because a profile and its orders share the `USER#1001` partition,
"user and their recent orders" is one Query, and the sort key
puts the orders in date order for free. In Postgres I would
normalize and join; here I duplicate data on purpose, because
storage is $0.25/GB-month and a second round trip costs latency
every single read.

## What the lab builds

- The `app` table on-demand (pay per request), with one GSI,
  `GSI1`, overloaded for two different questions: user-by-email
  (`GSI1PK = EMAIL#...`) and orders-by-status
  (`GSI1PK = STATUS#SHIPPED`). Overloading an index like that
  would be a code smell in Postgres; here it is the normal way
  to avoid paying for a second index. Sessions carry no GSI
  keys, so they never appear in the index - a sparse index,
  which is also how "orders still needing shipment" would work.
- Streams on with `NEW_AND_OLD_IMAGES`, so a Lambda could react
  to every change (send the shipping email when status flips).
  Point-in-time recovery on - 35 days of it, unlike RDS where
  retention was my choice. Deletion protection on, encryption
  with a KMS key. TTL on an `expires_at` attribute for sessions.
- A second table, `app-provisioned`, at 5 read / 5 write units
  with target-tracking autoscaling (write 5-100, read 5-50, 70%
  target), so the two billing modes sit side by side.

The helpers in `dynamodb_lab.py` pin the arithmetic. Capacity
rounds up: writes in 1 KB chunks, reads in 4 KB, so item size is
a billing decision. Eventually consistent reads cost half of
strong ones, transactional writes cost double - consistency is a
line item. On-demand vs provisioned is a bet on steadiness:
steady 50/50 traffic is cheaper provisioned (about $31/month vs
about $197 on-demand at those rates, storage included either
way), but if 50 is the peak and the average is 1, on-demand wins
easily because provisioned bills the ceiling all month.

The failure mode I keep coming back to is the hot partition.
DynamoDB hashes the partition key to spread items across
partitions, each capped around 1,000 write units and 3,000 read
units a second. Provision 5,000 write units and send 40% of them
to one key value - one celebrity user, or a key like `status`
with three values - and that key throttles at 2,000 against its
1,000 ceiling while the table graph sits at 40% and looks
healthy. More capacity does not fix a bad key; the key has to
spread the load. It is the DynamoDB version of yesterday's
connection budget: capacity I paid for that the hot spot cannot
use.

Two smaller things the tests pin down. Conditional writes are
how you do optimistic locking without a transaction: update the
profile only `WHERE version = 1`, and the second writer holding
the stale version gets `ConditionalCheckFailedException` instead
of silently clobbering the first. And a transaction can place an
order and decrement stock atomically - ask for more than the
stock and neither write lands, no orphan order. TTL, meanwhile,
is a sweeper, not a deadline: expired items can stay readable
for up to 48 hours, so a session check has to look at the
timestamp itself.

Where this meets my existing work: the Java services I build
talk to relational databases, and my Terraform project has no
DynamoDB in it. The /items API from the API Gateway day is the
kind of thing that would sit in front of a table like this -
that, plus a Lambda stream consumer, is the first real build I
would try. I have not run DynamoDB in production.

## Run it

```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python dynamodb_lab.py
.venv/bin/python -m pytest -q
```

## What was not run

Everything runs against moto, which fakes the DynamoDB API: the
tables, GSI, TTL setting, streams flag, PITR, conditional writes
and the transaction are created and read back through the API.
What moto cannot show is the behavior that matters most in
production - real partition throttling and adaptive capacity,
eventual-consistency lag (moto answers immediately), the TTL
sweeper actually deleting, a stream triggering a Lambda, and
single-digit-millisecond latency at scale. Those need a real
account.

To try it for real (on-demand has a free tier of 25 GB storage
and 2.5M read / 1M write request units a month; a lab table
like this costs cents):

```
aws dynamodb create-table --table-name app \
  --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=PK,AttributeType=S \
    AttributeName=SK,AttributeType=S \
    AttributeName=GSI1PK,AttributeType=S \
    AttributeName=GSI1SK,AttributeType=S \
  --key-schema AttributeName=PK,KeyType=HASH \
    AttributeName=SK,KeyType=RANGE \
  --global-secondary-indexes '[{
    "IndexName": "GSI1",
    "KeySchema": [
      {"AttributeName": "GSI1PK", "KeyType": "HASH"},
      {"AttributeName": "GSI1SK", "KeyType": "RANGE"}],
    "Projection": {"ProjectionType": "ALL"}}]' \
  --stream-specification StreamEnabled=true,StreamViewType=NEW_AND_OLD_IMAGES \
  --deletion-protection-enabled
aws dynamodb put-item --table-name app --item '{
  "PK": {"S": "USER#1001"}, "SK": {"S": "PROFILE"},
  "email": {"S": "narender@example.com"},
  "GSI1PK": {"S": "EMAIL#narender@example.com"},
  "GSI1SK": {"S": "USER#1001"}}'
aws dynamodb query --table-name app \
  --key-condition-expression "PK = :pk" \
  --expression-attribute-values '{":pk": {"S": "USER#1001"}}'
# cleanup needs deletion protection off first:
aws dynamodb update-table --table-name app --no-deletion-protection-enabled
aws dynamodb delete-table --table-name app
```

The query at the end is the whole lesson in one command: it
returns the profile and every order in a single call, because
the keys were designed for that question before any data went
in. A question nobody designed for - "all orders over $100 last
Tuesday" - has no good answer here short of a Scan, and that
trade is the price of the speed.
