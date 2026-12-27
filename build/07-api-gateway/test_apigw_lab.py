import json

import pytest
from moto import mock_aws

from apigw_lab import build_lab, match_route, monthly_cost, throttle_admits

ROUTES = [
    ("GET", "/items"),
    ("POST", "/items"),
    ("GET", "/items/{id}"),
    ("GET", "/items/featured"),
    ("ANY", "/{proxy+}"),
]


def test_exact_segment_beats_parameter():
    # /items/featured could match {id}="featured", but the literal
    # route is the stronger claim and wins.
    assert match_route(ROUTES, "GET", "/items/featured") == ("GET", "/items/featured")


def test_parameter_takes_any_single_segment():
    assert match_route(ROUTES, "GET", "/items/42") == ("GET", "/items/{id}")


def test_method_mismatch_falls_to_greedy_not_another_verb():
    # No DELETE route exists. The gateway does not reuse the GET
    # route - only the ANY catch-all saves this from a 403.
    assert match_route(ROUTES, "DELETE", "/items/42") == ("ANY", "/{proxy+}")


def test_without_catchall_unmatched_is_none():
    routes = [r for r in ROUTES if r[1] != "/{proxy+}"]
    assert match_route(routes, "DELETE", "/items/42") is None
    assert match_route(routes, "GET", "/nope") is None


def test_greedy_matches_deep_paths():
    assert match_route(ROUTES, "GET", "/a/b/c/d") == ("ANY", "/{proxy+}")


def test_burst_absorbs_spike_then_throttles():
    # Bucket holds 20, thirty arrive at once: 20 in, 10 get 429s.
    result = throttle_admits(10, 20, [0] * 30)
    assert result == {"admitted": 20, "throttled": 10}


def test_tokens_refill_at_steady_rate():
    # Drain the bucket, wait a second (10 tokens back at 10/s),
    # and the next ten pass but the eleventh does not.
    arrivals = [0] * 20 + [1] * 11
    result = throttle_admits(10, 20, arrivals)
    assert result == {"admitted": 30, "throttled": 1}


def test_sustained_over_rate_keeps_throttling():
    # 20/s sustained against a 10/s rate: after the initial burst
    # is spent, half the traffic is refused.
    arrivals = [i / 20 for i in range(100)]  # 5 seconds at 20/s
    result = throttle_admits(10, 20, arrivals)
    assert result["throttled"] > 0
    assert result["admitted"] < 100


def test_http_api_is_the_cheaper_door():
    assert monthly_cost(1_000_000, "rest") == pytest.approx(3.50)
    assert monthly_cost(1_000_000, "http") == pytest.approx(1.00)
    assert monthly_cost(10_000_000, "rest") == pytest.approx(35.00)


@pytest.fixture(scope="module")
def lab():
    with mock_aws():
        yield build_lab()


def test_api_shape(lab):
    assert lab["endpoint_type"] == "REGIONAL"
    assert lab["paths"] == ["/", "/items", "/items/{id}"]
    assert lab["methods"]["/items"] == ["GET", "POST"]
    assert lab["methods"]["/items/{id}"] == ["GET"]


def test_stage_and_usage_plan_throttles(lab):
    assert lab["stage"] == "prod"
    assert lab["plan_throttle"] == {"rateLimit": 10.0, "burstLimit": 20}
    assert lab["plan_quota"]["limit"] == 10000
    assert lab["plan_quota"]["period"] == "MONTH"
    assert lab["key_enabled"] is True


def test_lambda_permission_scoped_to_this_api(lab):
    policy = json.loads(lab["policy"])
    statement = policy["Statement"][0]
    assert statement["Principal"]["Service"] == "apigateway.amazonaws.com"
    assert lab["api_id"] in statement["Condition"]["ArnLike"]["AWS:SourceArn"]
