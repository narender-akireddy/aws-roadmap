# AWS roadmap

Working through AWS service by service, in the order a software engineer
actually meets them: foundations first (identity, network, compute,
storage), then the build services (serverless, databases, queues), then
the production layer (containers, CI/CD, Terraform, cost).

One service a day. Each day is a short lesson, a small working build,
tests, and a push. The builds run locally against
[moto](https://github.com/getmoto/moto), which fakes the AWS APIs, so
everything here is testable without an AWS account. Where a build is
Terraform, it uses mocked providers the same way my
[aws-ai-infrastructure-terraform](https://github.com/narender-akireddy/aws-ai-infrastructure-terraform)
project does. Nothing here has run against a real AWS account yet -
each folder says what to run if you want to try it for real, and the
free tier covers most of it.

Some of this overlaps with work I have already done. The Terraform
project above already builds a VPC, EKS, IAM roles for service
accounts, ECR, and an S3 model bucket, so those days here go deeper
instead of starting from zero. The checklist marks where I am starting
from.

## Foundations

- [x] **IAM** - users, groups, policies, roles, and how allow/deny
      actually gets decided. Started with IRSA roles in the Terraform
      project; day 1 here is the evaluation logic underneath.
      (`foundations/01-iam`)
- [x] **VPC** - subnets, route tables, NAT, endpoints. Covered in the
      Terraform project; this pass adds an S3 gateway endpoint and
      VPC peering. (`foundations/02-vpc`)
- [x] **EC2** - instances, launch templates, user data. Met it as EKS
      nodes before; this pass runs one directly and owns the recipe.
      (`foundations/03-ec2`)
- [x] **S3** - buckets, versioning, lifecycle, presigned URLs.
      Lifecycle rules already in the Terraform project; this pass
      watches versioning and delete markers up close.
      (`foundations/04-s3`)
- [x] **Route 53** - hosted zones, records, health checks. New;
      this pass is weighted canaries, failover, and why a record
      change is not a cutover. (`foundations/05-route53`)

## Build

- [x] **Lambda** - functions, layers, triggers, cold starts. New;
      this pass is execution-environment reuse, a canary alias,
      and a reserved-concurrency cap. (`build/06-lambda`)
- [x] **API Gateway** - REST APIs in front of Lambda. New; this
      pass is proxy integration, a usage-plan throttle, and why
      errors at the door leave the function logs empty.
      (`build/07-api-gateway`)
- [x] **RDS** - managed Postgres, snapshots, parameter groups. New;
      this pass is Multi-AZ vs read replicas, connection budgets,
      and point-in-time restore. (`build/08-rds`)
- [x] **DynamoDB** - tables, keys, GSIs, on-demand vs provisioned.
      New; this pass is single-table design, an overloaded GSI,
      and hot partitions. (`build/09-dynamodb`)
- [x] **SQS** - queues, visibility timeout, DLQs. Met it as a
      Lambda trigger on day 6; this pass is the queue itself -
      redelivery, a poison message into the DLQ, and a FIFO queue
      for payments. (`build/10-sqs`)
- [x] **CloudWatch** - logs, metrics, alarms. I run Prometheus in
      another project; this pass is where the native equivalent
      differs - alarm state machines, missing data, and
      cardinality with a price tag. (`build/11-cloudwatch`)

## Production

- [x] **Docker** - images and registries. Dockerfiles exist in my
      other projects and ECR is in the Terraform one; this pass is
      the layer cache, multi-stage builds, and tag/lifecycle rules
      set on purpose. (`production/12-docker`)
- [x] **ECS / EKS** - EKS is in the Terraform project; this pass
      builds the orders API on ECS/Fargate and translates back -
      task definition as pod spec, service as Deployment, task
      role as IRSA. (`production/13-ecs-eks`)
- [ ] **CI/CD** - GitHub Actions pipelines. Already running on every
      repo I have; this pass is about deploy strategies.
- [ ] **Terraform** - the whole AWS project above. This pass is
      modules, state, and workspaces in more depth.
- [ ] **Cost Optimization** - budgets, tagging, right-sizing, SPOT.

## Log

**2026-12-21 - IAM.** Built a small lab that creates a user, a group,
three policies, and an IRSA-style role in moto, then evaluates
requests against the policies with the real IAM rules: explicit deny
beats allow, no match means implicit deny. 8 tests. The interesting
bit was making DeleteObject match an Allow (`s3:*`) and a Deny at the
same time, to prove the Deny wins regardless of policy order.

**2026-12-22 - VPC.** I already run a VPC in the Terraform project, so
this pass added the two pieces it is missing: an S3 gateway endpoint
(so private-subnet model downloads skip the NAT gateway and its per-GB
charge) and a peering connection to a second VPC. 10 tests on the
route resolution underneath - longest prefix wins, a subnet is only
"private" because its table has no IGW route, and peering refuses
overlapping CIDRs.

**2026-12-23 - EC2.** Launch template as a versioned recipe: v1 a
t3.micro with a user data script that installs Java 17, v2 a t3.small
made the default, instance launched from v2. Security group opens SSH
only to my IP and the app port only inside the VPC, and the template
requires IMDSv2. The lesson that stuck is stop vs terminate - stop
keeps the disk and private IP but the public IP comes back different,
terminate takes the root volume with it, and a separate data volume
survives. 11 tests.

**2026-12-24 - S3.** My Terraform project already has the bucket
and lifecycle rules, so this pass watched versioning do its thing:
overwrite a model file and the old version stays underneath, delete
it and only a delete marker lands - GET says NoSuchKey while both
versions sit there billing, and removing the marker restores it.
Bucket gets all four Block Public Access switches, default
encryption, a TLS-only policy, logs tiering Standard -> IA ->
Glacier -> expired over a year, noncurrent versions expiring after
30 days so versioning does not bill forever, and a 15-minute
presigned URL instead of a public bucket. 11 tests.

**2026-12-25 - Route 53.** First service here with no prior
footprint in my other projects. Public zone with an alias at the
apex (no CNAME allowed up there - it already holds NS and SOA),
api split blue/green 90/10 then shifted to 50/50, app on failover
with an HTTPS health check on the primary, www as a plain CNAME,
and a private zone tied to a VPC so db.internal only resolves
inside the network. The lesson that stuck: changing a record is
not a cutover - resolvers serve the cached answer until the TTL
expires, so TTL 60 on anything I might fail over, and lower the
TTL a day before a planned migration. 13 tests.

**2026-12-26 - Lambda.** Build phase starts. A thumbnailer function
with a scoped execution role, an imaging layer, two published
versions behind a `live` alias canarying 10% to v2, reserved
concurrency capped at 5 so a burst cannot scale into a small
database, and both trigger shapes: S3 pushing on upload (resource
policy scoped to the bucket) and SQS polled in batches of 5. The
handler keeps a module-level cache so the tests can watch cold
start turn warm - reuse is a bonus, never a promise, so anything
that matters stays out of globals. moto needs Docker to actually
invoke, which this machine does not have, so the handler runs
directly in Python and everything around it goes through the API.
12 tests.

**2026-12-27 - API Gateway.** The front door for yesterday's
Lambda: a regional REST API with /items and /items/{id} on proxy
integration, a resource policy scoped to this API's prod stage, a
stage throttle, and an API key on a usage plan (10 req/s, burst
20, 10k/month). The helpers pin what the config implies - exact
segments beat parameters, parameters beat the greedy catch-all, a
verb with no route does not fall through, and the throttle is a
token bucket that absorbs a spike then refuses sustained
over-rate traffic. The lesson that stuck: errors at the door
(403, 429) happen before the function runs, so empty Lambda logs
plus a client error means look at the gateway. Needed the
moto[apigateway] extra, which plain moto does not pull in.
12 tests.

**2026-12-28 - RDS.** Managed Postgres in private subnets across
two AZs, reachable only from the app tier's security group, with
Multi-AZ, 7 days of automated backups, storage autoscaling to a
100 GB ceiling, and a parameter group logging queries over 500ms.
The lesson that stuck: Multi-AZ and read replicas both keep a
second copy and buy different things - the standby takes over
automatically but serves no reads, the replica serves reads but
lags and promotes only by hand. Also pinned the connection math:
max_connections scales with RAM (about 225 on a db.t3.small), so
12 app pods with a pool of 20 overrun it, and yesterday's Lambda
burst of 200 would leave 22 to spare. Manual snapshot restored
to a new instance, because restore never rewinds in place.
14 tests.

**2026-12-29 - DynamoDB.** The flip from yesterday's RDS: no JOIN,
so the table is designed backwards from the questions. One table
holds profiles, orders, sessions and inventory under key prefixes
(`USER#1001`, `ORDER#2026-12-01#9001`), so user-plus-orders is one
Query, and one GSI is overloaded for both email lookup and
orders-by-status while sessions stay out of the index entirely.
Streams, TTL on sessions, point-in-time recovery, conditional
writes for optimistic locking, and a transaction that places an
order and decrements stock atomically - or neither. A second
provisioned table with autoscaling sits next to the on-demand one
so the billing bet is concrete: steady traffic is cheaper
provisioned, spiky traffic is cheaper on-demand. The lesson that
stuck: the partition key is the scaling decision - send 40% of
5,000 write units to one key value and it throttles against the
~1,000-unit per-partition ceiling while the table looks idle.
16 tests.

**2026-12-30 - SQS.** An orders queue with a dead-letter queue
behind it and a FIFO payments queue beside it. Visibility timeout
180s (6x day 6's 30s Lambda), 20s long polling, redrive after 3
receives, DLQ retention 14 days against the main queue's 4. The
tests watch a message get hidden, redelivered with its receive
count bumped, then deleted; a poison message received three times
and moved to the DLQ instead of a fourth delivery; a retried FIFO
send dropped by its deduplication ID; ordering kept inside one
message group while another group runs in parallel. The lesson
that stuck: receiving does not delete, it hides - so delivery is
at-least-once, duplicates are normal, and the consumer has to be
idempotent. Also, maxReceiveCount counts receives, not failures,
so the DLQ holds "messages nobody managed to delete", which is a
debugging step rather than a verdict. 15 tests.

**2026-12-31 - CloudWatch.** Monitoring for the last few days'
pieces: the thumbnailer Lambda's log group with 30-day retention
instead of never-expire, a metric filter turning ERROR lines into
a metric that publishes real zeros in quiet minutes, a custom
OrdersPlaced counter, and two alarms to SNS - Lambda errors at
2-of-3 minutes so one spike does not page, day 10's DLQ at 1-of-1
because a poison message is not a spike. The lesson that stuck,
coming from Prometheus: an alarm is a state machine over the last
N datapoints, missing data is a setting you choose (breaching
pages you for silence, the default may never fire), and every
dimension combination is a separate metric at $0.30/month - 20
endpoints by 5 status classes is $30, add a user ID and it is a
six-figure bill. Moto does not evaluate alarms or implement
composite alarms and metric math, so that logic lives in tested
pure functions. 15 tests.

**2027-01-01 - Docker.** Production phase starts. A real
multi-stage Dockerfile for a tiny orders API (deps layer before
source, non-root user, exec-form CMD so SIGTERM lands, pinned
python:3.12.7-slim), a .dockerignore, and the ECR repository it
would push to: immutable tags, scan-on-push, lifecycle policy
expiring untagged images after 7 days and keeping the last 10
prod images. The lesson that stuck: an image is a stack of
layers and each layer's cache key includes everything before it,
so instruction order is build time - COPY . . before the
dependency install reruns the install on every code edit.
Multi-stage is the same fact for size: only the final stage
ships (205 MB runtime vs 855 MB single-stage in the test
numbers), and deleting a file in a later layer never shrinks
the layer that added it. No Docker daemon on this machine, so
the Dockerfile is audited statically by tests and the image was
never built here. 13 tests.

**2027-01-02 - ECS / EKS.** EKS I already run in the Terraform
project, so this pass built the orders API on ECS/Fargate and
translated back: task definition as pod spec (immutable, v1 0.5
vCPU/1 GB rolled to a v2 at double size), service as Deployment
(3 tasks, circuit breaker set to roll back a bad revision, scaled
to 6), task role as the IRSA equivalent and execution role as the
one that pulls the image and writes logs. The lessons that stuck:
Fargate sizes are a menu and it bills the reservation, not the
usage ($18.02/month for that first task size, used or not);
deployment percentages round asymmetrically, so a single-task
service at min 100 / max 100 can never deploy; and the ECS control
plane is free where EKS charges $73/month before a pod runs.
Moto does not schedule tasks or run the circuit breaker, so those
rules live in tested pure functions. 14 tests.
