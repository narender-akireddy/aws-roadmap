"""Day 11 - CloudWatch.

Monitoring for the pieces from the last few days: the thumbnailer
Lambda (day 6), the orders DLQ (day 10), and a custom OrdersPlaced
metric. I already run Prometheus in another project, so the point
here is not "what is a metric" - it is where CloudWatch behaves
differently. Three things kept tripping me: an alarm is a state
machine over the last N datapoints, not a tripwire on one value;
missing data is a setting you choose, and the wrong choice pages
you for silence; and every dimension value combination is a
separate metric you pay for, which is cardinality with a price tag.

The pure functions pin those rules. The moto part at the bottom
builds the log group, metric filter, alarms and dashboard.
"""

import json
import math
import time

import boto3

REGION = "us-east-1"

# us-east-1 list prices. Custom metrics are tiered per metric per
# month; alarms and logs are flat enough to write down.
CUSTOM_METRIC_TIERS = [(10_000, 0.30), (240_000, 0.10),
                       (750_000, 0.05), (math.inf, 0.02)]
STANDARD_ALARM = 0.10     # per alarm per month
HIGH_RES_ALARM = 0.30     # 10s/30s period instead of 60s
COMPOSITE_ALARM = 0.50
LOG_INGEST_PER_GB = 0.50
LOG_STORAGE_PER_GB_MONTH = 0.03
DASHBOARD = 3.00          # per dashboard per month, first 3 free


def alarm_state(datapoints, threshold, evaluation_periods,
                datapoints_to_alarm=None, treat_missing="missing"):
    """OK, ALARM or INSUFFICIENT_DATA for the recent datapoints.

    datapoints is oldest-first, one value per period, None where
    the metric published nothing. The alarm looks at the last
    evaluation_periods values and fires when at least
    datapoints_to_alarm of them breach - "2 out of 3" is how you
    stop one spike from paging you. Missing values follow
    treat_missing: "breaching" counts silence as bad, "notBreaching"
    counts it as good, "ignore" holds the previous state, and the
    default "missing" gives up and says INSUFFICIENT_DATA when
    there is not enough real data to judge.
    """
    if datapoints_to_alarm is None:
        datapoints_to_alarm = evaluation_periods
    window = list(datapoints)[-evaluation_periods:]
    present = [v for v in window if v is not None]
    missing = evaluation_periods - len(present)
    breaching = sum(1 for v in present if v >= threshold)

    if treat_missing == "breaching":
        breaching += missing
    elif treat_missing == "ignore" and not present:
        return "INSUFFICIENT_DATA (ignore: holds previous state)"
    elif treat_missing == "missing" and breaching < datapoints_to_alarm:
        # Not enough real datapoints to reach the bar either way.
        if len(present) < datapoints_to_alarm:
            return "INSUFFICIENT_DATA"

    if breaching >= datapoints_to_alarm:
        return "ALARM"
    return "OK"


def detection_delay_seconds(period_seconds, datapoints_to_alarm):
    """(best, worst) seconds from fault start to ALARM.

    A datapoint only exists once its period closes, so even a
    1-of-1 alarm on a 60s period can take the full minute. With
    2-of-3 the fault has to survive into a second period, which
    is the trade: fewer false pages, slower real ones. Metric
    publish delay (a minute or two for some services) stacks on
    top of both numbers.
    """
    return ((datapoints_to_alarm - 1) * period_seconds,
            datapoints_to_alarm * period_seconds)


def error_rate_percent(errors, requests):
    """The metric-math expression 100 * errors / requests.

    Zero requests returns None, not 0: no traffic is missing data,
    and the alarm's treat_missing setting decides what that means.
    Reporting 0% would quietly claim health you never observed.
    """
    if requests == 0:
        return None
    return 100.0 * errors / requests


def metric_count(dimension_values):
    """Distinct metrics one metric name becomes, given dimensions.

    dimension_values maps dimension name to how many values it
    takes. Every combination is its own metric. This is the same
    cardinality trap as Prometheus labels, except here each series
    has a monthly price - see custom_metric_cost.
    """
    count = 1
    for values in dimension_values.values():
        count *= values
    return count


def custom_metric_cost(metrics):
    """Monthly cost of that many custom metrics, tiered."""
    cost, remaining = 0.0, metrics
    for tier_size, price in CUSTOM_METRIC_TIERS:
        take = min(remaining, tier_size)
        cost += take * price
        remaining -= take
        if remaining <= 0:
            break
    return round(cost, 2)


def log_storage_gb(gb_per_day, retention_days, days_elapsed=None):
    """GB sitting in CloudWatch Logs at steady state.

    With a retention policy it plateaus at gb_per_day * retention.
    Log groups default to never expire, so without one it just
    grows: pass days_elapsed to see where that ends up. Ingestion
    is billed either way; retention only caps the storage line.
    """
    if retention_days is None:
        return gb_per_day * (days_elapsed or 0)
    return gb_per_day * retention_days


def datapoint_resolution(age_days):
    """How fine-grained metric data still is at that age.

    CloudWatch rolls datapoints up as they age and never lets you
    delete them: 1-minute points for 15 days, 5-minute for 63,
    1-hour for 455 (15 months), then gone. High-resolution 1s
    points only survive 3 hours. So "show me last quarter at
    1-minute resolution" is a request the data cannot answer.
    """
    if age_days <= 15:
        return "1 minute"
    if age_days <= 63:
        return "5 minutes"
    if age_days <= 455:
        return "1 hour"
    return "gone"


def monthly_cost(standard_alarms=0, high_res_alarms=0,
                 composite_alarms=0, custom_metrics=0,
                 log_gb_ingested=0, log_gb_stored=0, dashboards=0):
    """Rough monthly bill for a small app's monitoring."""
    return round(
        standard_alarms * STANDARD_ALARM
        + high_res_alarms * HIGH_RES_ALARM
        + composite_alarms * COMPOSITE_ALARM
        + custom_metric_cost(custom_metrics)
        + log_gb_ingested * LOG_INGEST_PER_GB
        + log_gb_stored * LOG_STORAGE_PER_GB_MONTH
        + max(0, dashboards - 3) * DASHBOARD, 2)


def build(logs, cw, sns):
    """Log group + metric filter, custom metric, alarms, dashboard.

    Returns a dict of the names created.
    """
    topic_arn = sns.create_topic(Name="app-alerts")["TopicArn"]

    # The thumbnailer's log group. Lambda creates /aws/lambda/<name>
    # itself on first invoke; creating it here is how you set the
    # retention before the logs start piling up never-expire.
    group = "/aws/lambda/thumbnailer"
    logs.create_log_group(logGroupName=group)
    logs.put_retention_policy(logGroupName=group, retentionInDays=30)
    logs.create_log_stream(logGroupName=group, logStreamName="demo")
    now = int(time.time() * 1000)
    logs.put_log_events(
        logGroupName=group, logStreamName="demo",
        logEvents=[
            {"timestamp": now, "message": "INFO resized order-9001"},
            {"timestamp": now + 1, "message": "ERROR S3 timeout order-9002"},
            {"timestamp": now + 2, "message": "INFO resized order-9003"},
            {"timestamp": now + 3, "message": "ERROR bad image order-9004"},
        ])

    # A metric filter turns log lines into a metric: every ERROR
    # line adds 1 to App/LogErrors. defaultValue 0 means periods
    # with no errors publish a real 0 instead of silence - that is
    # what makes the alarm below judgeable at 3 AM.
    logs.put_metric_filter(
        logGroupName=group, filterName="error-lines",
        filterPattern="ERROR",
        metricTransformations=[{
            "metricName": "LogErrors", "metricNamespace": "App",
            "metricValue": "1", "defaultValue": 0}])

    # A custom business metric, the kind Prometheus would call a
    # counter. One dimension with one value = one metric = $0.30.
    cw.put_metric_data(Namespace="App", MetricData=[{
        "MetricName": "OrdersPlaced", "Value": 5, "Unit": "Count",
        "Dimensions": [{"Name": "Service", "Value": "orders"}]}])

    # Lambda errors: 2 of the last 3 minutes breaching, not one
    # spike. Lambda publishes Errors=0 in quiet minutes, and
    # notBreaching covers the minutes it publishes nothing.
    cw.put_metric_alarm(
        AlarmName="thumbnailer-errors", Namespace="AWS/Lambda",
        MetricName="Errors",
        Dimensions=[{"Name": "FunctionName", "Value": "thumbnailer"}],
        Statistic="Sum", Period=60, EvaluationPeriods=3,
        DatapointsToAlarm=2, Threshold=1,
        ComparisonOperator="GreaterThanOrEqualToThreshold",
        TreatMissingData="notBreaching", AlarmActions=[topic_arn],
        OKActions=[topic_arn])

    # Anything sitting in day 10's DLQ is a human's problem now.
    # SQS publishes this metric every minute, so 1-of-1 at >= 1
    # is right here - a poison message is not a spike to smooth.
    cw.put_metric_alarm(
        AlarmName="orders-dlq-not-empty", Namespace="AWS/SQS",
        MetricName="ApproximateNumberOfMessagesVisible",
        Dimensions=[{"Name": "QueueName", "Value": "orders-dlq"}],
        Statistic="Maximum", Period=60, EvaluationPeriods=1,
        Threshold=1, ComparisonOperator="GreaterThanOrEqualToThreshold",
        TreatMissingData="notBreaching", AlarmActions=[topic_arn])

    dashboard = {"widgets": [
        {"type": "metric", "x": 0, "y": 0, "width": 12, "height": 6,
         "properties": {"title": "Lambda errors",
                        "metrics": [["AWS/Lambda", "Errors", "FunctionName",
                                     "thumbnailer"]],
                        "period": 60, "stat": "Sum", "region": REGION}},
        {"type": "metric", "x": 12, "y": 0, "width": 12, "height": 6,
         "properties": {"title": "DLQ depth",
                        "metrics": [["AWS/SQS",
                                     "ApproximateNumberOfMessagesVisible",
                                     "QueueName", "orders-dlq"]],
                        "period": 60, "stat": "Maximum", "region": REGION}},
    ]}
    cw.put_dashboard(DashboardName="orders-app",
                     DashboardBody=json.dumps(dashboard))

    return {"topic_arn": topic_arn, "log_group": group,
            "alarms": ["thumbnailer-errors", "orders-dlq-not-empty"],
            "dashboard": "orders-app"}


if __name__ == "__main__":
    with __import__("moto").mock_aws():
        built = build(boto3.client("logs", region_name=REGION),
                      boto3.client("cloudwatch", region_name=REGION),
                      boto3.client("sns", region_name=REGION))
        print(json.dumps(built, indent=2))
