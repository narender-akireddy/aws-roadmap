# Day 11 - CloudWatch

I already run Prometheus in another project, so I came into this
thinking CloudWatch was the same thing with an AWS logo. The
metrics-and-dashboards part is. The part that is not: an alarm
here is a state machine over the last N datapoints, missing data
is a setting I have to choose on purpose, and every dimension
combination is a metric with a monthly price. Those three are
what this lab pins down.

What got built, watching the pieces from the last few days:

- The thumbnailer Lambda's log group (`/aws/lambda/thumbnailer`
  from day 6), created up front so retention is 30 days instead
  of the default never-expire. Lambda creates the group itself on
  first invoke; if you want retention, you create it first or fix
  it after.
- A metric filter that turns every `ERROR` log line into a point
  on `App/LogErrors`, with `defaultValue: 0` so quiet minutes
  publish a real zero instead of silence.
- One custom metric, `App/OrdersPlaced`, the counter Prometheus
  would scrape.
- Two alarms to an SNS topic: Lambda errors at 2-of-3 minutes
  breaching (one spike is noise), and day 10's `orders-dlq` at
  1-of-1, because a poison message sitting in the DLQ is not a
  spike to smooth over.
- A two-widget dashboard: Lambda errors next to DLQ depth.

The helpers in `cloudwatch_lab.py` are the rules I kept getting
wrong:

- `alarm_state()` - M-of-N evaluation and the four ways to treat
  missing data. This is the big one. A metric that only publishes
  when something breaks, plus `TreatMissingData: breaching`,
  pages you for a quiet night. The same metric with the default
  `missing` sits in INSUFFICIENT_DATA and may never fire. Either
  publish zeros (the metric filter's `defaultValue`) or choose
  `notBreaching` for error metrics - but choose.
- `detection_delay_seconds()` - smoothing is not free. 2-of-3 on
  a 60s period means 60-120s before ALARM, plus publish delay.
  A 5-minute period at 3-of-3 cannot page inside 10 minutes.
- `metric_count()` / `custom_metric_cost()` - cardinality with a
  price tag. 20 endpoints x 5 status classes is 100 metrics,
  $30/month. Add a user ID dimension with 50k users and it is
  5 million metrics and a six-figure bill. In Prometheus that
  mistake costs you memory; here it costs money, per metric,
  tiered from $0.30 down to $0.02.
- `log_storage_gb()` - ingestion is $0.50/GB no matter what;
  retention only caps storage ($0.03/GB-month). 2 GB/day at
  30-day retention plateaus at 60 GB. Never-expire is 730 GB
  after a year and still climbing.
- `datapoint_resolution()` - metric data rolls up as it ages
  (1-minute for 15 days, 5-minute for 63, 1-hour for 455) and
  cannot be deleted. Last quarter at 1-minute resolution is not
  a thing the data can answer.
- `error_rate_percent()` - the metric-math expression
  `100 * errors / requests`, with zero requests returning missing
  rather than 0%. No traffic is not proof of health.

Where it differs from my Prometheus setup: Prometheus pulls,
CloudWatch is pushed to (or emitted by AWS services themselves,
which is the real win - Lambda, SQS and RDS publish metrics I
never had to instrument). PromQL is a query language; metric
math is arithmetic on whole series, much weaker. Alertmanager
routes and groups; here alarms fire SNS topics and composite
alarms do the grouping. And CloudWatch Logs is a separate
service wearing the same name - log groups, metric filters and
Logs Insights queries, billed by ingestion, which is where the
surprise bills live.

## What was not run

No AWS credentials on this machine, so everything ran against
moto. Moto stores the log group, filter, alarms and dashboard
fine, but it does not evaluate alarms against real datapoints,
does not emit the metric filter's metric, and does not implement
composite alarms or metric-math expressions at all - which is
why the alarm logic lives in pure functions with tests instead.
Real alarm timing, publish delay and Logs Insights behaviour are
untested here.

## Running it against a real account

With credentials configured (`aws configure` or environment
variables), the same calls work for real - swap the moto fixture
for plain boto3 clients. The CLI equivalents for the interesting
bits:

```bash
aws logs create-log-group --log-group-name /aws/lambda/thumbnailer
aws logs put-retention-policy --log-group-name /aws/lambda/thumbnailer \
  --retention-in-days 30
aws cloudwatch put-metric-alarm --alarm-name orders-dlq-not-empty \
  --namespace AWS/SQS \
  --metric-name ApproximateNumberOfMessagesVisible \
  --dimensions Name=QueueName,Value=orders-dlq \
  --statistic Maximum --period 60 --evaluation-periods 1 \
  --threshold 1 --comparison-operator GreaterThanOrEqualToThreshold \
  --treat-missing-data notBreaching \
  --alarm-actions arn:aws:sns:us-east-1:<account-id>:app-alerts
aws cloudwatch describe-alarms --alarm-names orders-dlq-not-empty
```

Alarms are $0.10/month, the first 3 dashboards are free, and
log ingestion is the line to watch. Delete the log group and
alarms when done; the metrics themselves expire on their own
schedule whether you want them to or not.
