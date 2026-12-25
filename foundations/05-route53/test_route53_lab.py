import pytest
from moto import mock_aws

from route53_lab import (
    build_lab,
    can_use_cname,
    pick_failover,
    pick_weighted,
    seconds_stale,
)

BLUE_GREEN = [("blue", 90), ("green", 10)]


def test_weighted_boundaries():
    assert pick_weighted(BLUE_GREEN, 0) == "blue"
    assert pick_weighted(BLUE_GREEN, 89) == "blue"
    assert pick_weighted(BLUE_GREEN, 90) == "green"
    assert pick_weighted(BLUE_GREEN, 99) == "green"


def test_weight_zero_drains_a_version():
    records = [("blue", 100), ("green", 0)]
    assert all(pick_weighted(records, roll) == "blue"
               for roll in range(100))


def test_all_zero_weights_split_evenly():
    records = [("blue", 0), ("green", 0)]
    assert pick_weighted(records, 0.25) == "blue"
    assert pick_weighted(records, 0.75) == "green"


def test_failover_follows_primary_health():
    assert pick_failover(True, True) == "primary"
    assert pick_failover(False, True) == "secondary"


def test_failover_both_unhealthy_still_resolves():
    assert pick_failover(False, False) == "primary"


def test_no_cname_at_the_apex():
    assert can_use_cname("example.com", "example.com") is False
    assert can_use_cname("www.example.com", "example.com") is True


def test_stale_cache_lasts_at_most_the_ttl():
    assert seconds_stale(300, 0) == 300
    assert seconds_stale(300, 120) == 180
    assert seconds_stale(300, 300) == 0
    assert seconds_stale(300, 900) == 0


@pytest.fixture(scope="module")
def lab():
    with mock_aws():
        yield build_lab()


def test_zone_comes_with_nameservers(lab):
    assert len(lab["nameservers"]) == 4


def test_apex_is_an_alias_without_its_own_ttl(lab):
    assert lab["apex_alias_target"].endswith(
        "us-east-1.elb.amazonaws.com"
    )
    # Alias records inherit the target's TTL; there is none to set.
    assert lab["apex_has_ttl"] is False


def test_canary_shifted_to_fifty_fifty(lab):
    assert lab["weighted_after_shift"] == {"blue": 50, "green": 50}


def test_failover_primary_carries_the_health_check(lab):
    assert lab["failover_primary_health_check"] == lab["health_check_id"]


def test_www_is_a_cname_to_api(lab):
    assert lab["www_cname_target"] == "api.example.com"


def test_private_zone_is_tied_to_the_vpc(lab):
    assert lab["private_zone_vpc"] == lab["vpc_id"]
