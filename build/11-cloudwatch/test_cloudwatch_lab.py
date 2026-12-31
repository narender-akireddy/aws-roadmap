import time

import boto3
import pytest
from moto import mock_aws

from cloudwatch_lab import (
    REGION, alarm_state, build, custom_metric_cost,
    datapoint_resolution, detection_delay_seconds, error_rate_percent,
    log_storage_gb, metric_count, monthly_cost,
)


# --- the alarm state machine -------------------------------------

def test_two_of_three_ignores_a_single_spike():
    # One bad minute in three is noise; the alarm stays OK.
    assert alarm_state([0, 5, 0], threshold=1, evaluation_periods=3,
                       datapoints_to_alarm=2) == "OK"
    # Two bad minutes is a pattern.
    assert alarm_state([5, 5, 0], threshold=1, evaluation_periods=3,
                       datapoints_to_alarm=2) == "ALARM"


def test_default_datapoints_to_alarm_is_all_of_them():
    # Without M-of-N, 3 evaluation periods means 3 breaching.
    assert alarm_state([5, 5, 0], 1, 3) == "OK"
    assert alarm_state([5, 5, 5], 1, 3) == "ALARM"


def test_missing_data_is_a_choice_not_a_fact():
    silence = [None, None, None]
    # Silence as bad: pages you on a quiet night.
    assert alarm_state(silence, 1, 3, 2, "breaching") == "ALARM"
    # Silence as good: right for error metrics.
    assert alarm_state(silence, 1, 3, 2, "notBreaching") == "OK"
    # Default: refuses to judge.
    assert alarm_state(silence, 1, 3, 2, "missing") == "INSUFFICIENT_DATA"
    # Ignore: holds whatever state it already had.
    assert alarm_state(silence, 1, 3, 2, "ignore").startswith(
        "INSUFFICIENT_DATA")


def test_detection_delay_is_the_price_of_smoothing():
    assert detection_delay_seconds(60, 1) == (0, 60)
    assert detection_delay_seconds(60, 2) == (60, 120)
    # A 5-minute period with 3-of-3 cannot page inside 10 minutes.
    assert detection_delay_seconds(300, 3) == (600, 900)


def test_error_rate_with_no_traffic_is_missing_not_zero():
    assert error_rate_percent(3, 100) == 3.0
    assert error_rate_percent(0, 0) is None


# --- cardinality and cost ----------------------------------------

def test_dimensions_multiply_into_metrics():
    # 20 endpoints x 5 status classes is already 100 metrics.
    assert metric_count({"Endpoint": 20, "Status": 5}) == 100
    assert custom_metric_cost(100) == 30.00
    # Add a user dimension and it stops being a rounding error.
    exploded = metric_count({"Endpoint": 20, "Status": 5,
                             "UserId": 50_000})
    assert exploded == 5_000_000
    assert custom_metric_cost(exploded) > 100_000


def test_custom_metric_tiers():
    assert custom_metric_cost(1) == 0.30
    assert custom_metric_cost(10_000) == 3000.00
    # The 10,001st metric is billed at the next tier, $0.10.
    assert custom_metric_cost(10_001) == 3000.10


def test_log_retention_caps_storage_not_ingestion():
    # 2 GB/day with 30-day retention plateaus at 60 GB stored.
    assert log_storage_gb(2, 30) == 60
    # Never-expire (the default) after a year is 730 GB and growing.
    assert log_storage_gb(2, None, days_elapsed=365) == 730


def test_metric_data_rolls_up_and_cannot_be_deleted():
    assert datapoint_resolution(10) == "1 minute"
    assert datapoint_resolution(30) == "5 minutes"
    assert datapoint_resolution(200) == "1 hour"
    assert datapoint_resolution(500) == "gone"


def test_monthly_cost_small_app():
    # 5 alarms, 20 custom metrics, 30 GB logs in, 60 GB stored,
    # 2 dashboards (inside the 3 free).
    cost = monthly_cost(standard_alarms=5, custom_metrics=20,
                        log_gb_ingested=30, log_gb_stored=60,
                        dashboards=2)
    assert cost == pytest.approx(0.50 + 6.00 + 15.00 + 1.80)
    # The 4th dashboard starts costing money.
    assert monthly_cost(dashboards=4) == 3.00


# --- the moto build ----------------------------------------------

@pytest.fixture()
def built():
    with mock_aws():
        logs = boto3.client("logs", region_name=REGION)
        cw = boto3.client("cloudwatch", region_name=REGION)
        sns = boto3.client("sns", region_name=REGION)
        yield logs, cw, build(logs, cw, sns)


def test_log_group_has_retention_and_error_lines(built):
    logs, _, info = built
    groups = logs.describe_log_groups(
        logGroupNamePrefix=info["log_group"])["logGroups"]
    assert groups[0]["retentionInDays"] == 30
    errors = logs.filter_log_events(
        logGroupName=info["log_group"], filterPattern="ERROR")["events"]
    assert len(errors) == 2


def test_metric_filter_turns_errors_into_a_metric(built):
    logs, _, info = built
    filters = logs.describe_metric_filters(
        logGroupName=info["log_group"])["metricFilters"]
    assert len(filters) == 1
    transform = filters[0]["metricTransformations"][0]
    assert transform["metricName"] == "LogErrors"
    # defaultValue 0 is the whole point: quiet periods publish 0.
    assert transform["defaultValue"] == 0


def test_custom_metric_is_published(built):
    _, cw, _ = built
    metrics = cw.list_metrics(Namespace="App")["Metrics"]
    assert [m["MetricName"] for m in metrics] == ["OrdersPlaced"]
    stats = cw.get_metric_statistics(
        Namespace="App", MetricName="OrdersPlaced",
        StartTime=time.time() - 3600, EndTime=time.time() + 60,
        Period=300, Statistics=["Sum"])["Datapoints"]
    assert sum(d["Sum"] for d in stats) == 5


def test_alarms_carry_their_evaluation_rules(built):
    _, cw, info = built
    alarms = {a["AlarmName"]: a for a in cw.describe_alarms(
        AlarmNames=info["alarms"])["MetricAlarms"]}
    thumb = alarms["thumbnailer-errors"]
    assert (thumb["EvaluationPeriods"], thumb["DatapointsToAlarm"]) == (3, 2)
    assert thumb["TreatMissingData"] == "notBreaching"
    assert thumb["AlarmActions"] == [info["topic_arn"]]
    dlq = alarms["orders-dlq-not-empty"]
    assert dlq["EvaluationPeriods"] == 1
    assert dlq["Dimensions"] == [{"Name": "QueueName",
                                  "Value": "orders-dlq"}]


def test_dashboard_exists(built):
    _, cw, info = built
    dash = cw.get_dashboard(DashboardName=info["dashboard"])
    assert "orders-dlq" in dash["DashboardBody"]
