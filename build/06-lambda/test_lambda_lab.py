import json

import pytest
from moto import mock_aws

from lambda_lab import (
    build_lab,
    environments_needed,
    handler,
    invocation_cost,
    pick_alias_version,
    reset_environment,
)


@pytest.fixture(autouse=True)
def fresh_environment():
    reset_environment()
    yield
    reset_environment()


def test_first_call_is_cold_second_is_warm():
    first = handler({"key": "cat.jpg"})
    second = handler({"key": "dog.jpg"})
    assert first["cold_start"] is True
    assert second["cold_start"] is False
    assert second["invocations_in_this_environment"] == 2
    assert first["thumbnails"] == ["cat-128.jpg", "cat-256.jpg", "cat-512.jpg"]


def test_new_environment_is_cold_again():
    handler({"key": "cat.jpg"})
    reset_environment()
    again = handler({"key": "cat.jpg"})
    assert again["cold_start"] is True
    assert again["invocations_in_this_environment"] == 1


def test_concurrency_scales_one_environment_per_request():
    assert environments_needed(100) == {"environments": 100, "throttled": 0}
    assert environments_needed(1) == {"environments": 1, "throttled": 0}


def test_reserved_concurrency_caps_and_throttles():
    # The cap that protects a small downstream database.
    assert environments_needed(100, reserved_concurrency=5) == {
        "environments": 5,
        "throttled": 95,
    }
    assert environments_needed(3, reserved_concurrency=5) == {
        "environments": 3,
        "throttled": 0,
    }


def test_cost_is_requests_plus_gb_seconds():
    # 512 MB for 200 ms = 0.1 GB-seconds, plus one request.
    cost = invocation_cost(memory_mb=512, duration_ms=200)
    assert cost == pytest.approx(0.20 / 1_000_000 + 0.1 * 0.0000166667)


def test_doubling_memory_and_halving_time_costs_about_the_same():
    # Memory is the CPU knob; the GB-second product is what bills.
    slow = invocation_cost(memory_mb=512, duration_ms=400)
    fast = invocation_cost(memory_mb=1024, duration_ms=200)
    assert fast == pytest.approx(slow)


def test_alias_canary_splits_traffic():
    assert pick_alias_version(0.05, "1", "2", 0.10) == "2"
    assert pick_alias_version(0.50, "1", "2", 0.10) == "1"
    # Rollback / full shift are just weight changes.
    assert pick_alias_version(0.99, "1", "2", 0.0) == "1"
    assert pick_alias_version(0.01, "1", "2", 1.0) == "2"


@mock_aws
def test_function_shape():
    result = build_lab()
    assert result["runtime"] == "python3.12"
    assert result["memory_mb"] == 512
    assert result["timeout_s"] == 30
    # Config update landed before v2 was published.
    assert result["env_stage"] == "prod"
    assert len(result["layers"]) == 1
    assert "imaging-libs" in result["layers"][0]


@mock_aws
def test_versions_and_canary_alias():
    result = build_lab()
    assert result["versions"] == ["1", "2"]
    assert result["alias"]["name"] == "live"
    assert result["alias"]["main_version"] == "1"
    assert result["alias"]["canary_weights"] == {"2": 0.10}


@mock_aws
def test_reserved_concurrency_cap_is_set():
    assert build_lab()["reserved_concurrency"] == 5


@mock_aws
def test_s3_push_trigger_has_scoped_permission():
    result = build_lab()
    assert result["s3_notification_events"] == ["s3:ObjectCreated:*"]
    policy = json.loads(result["policy"])
    statements = policy["Statement"]
    assert len(statements) == 1
    stmt = statements[0]
    assert stmt["Principal"]["Service"] == "s3.amazonaws.com"
    assert stmt["Action"] == "lambda:InvokeFunction"
    assert stmt["Condition"]["ArnLike"]["AWS:SourceArn"].endswith(
        "uploads-narender-lab"
    )


@mock_aws
def test_sqs_poll_trigger_batches():
    # No resource-policy statement for SQS - Lambda polls with its
    # execution role. The mapping is the whole trigger.
    assert build_lab()["sqs_batch_size"] == 5
