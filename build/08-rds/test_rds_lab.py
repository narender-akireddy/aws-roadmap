from datetime import datetime, timedelta, timezone

import pytest
from moto import mock_aws

from rds_lab import (
    apply_method,
    build_lab,
    connection_budget,
    max_connections,
    monthly_cost,
    next_storage_gb,
    pitr_verdict,
    what_it_buys,
)

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)


def test_max_connections_scales_with_ram():
    # The default parameter group derives the limit from memory:
    # 1 GB (t3.micro) ~112, 2 GB (t3.small) ~225, capped at 5000
    # no matter how big the instance gets.
    assert max_connections(1) == 112
    assert max_connections(2) == 225
    assert max_connections(256) == 5000


def test_connection_budget_catches_autoscale_overrun():
    # 4 pods with a pool of 20 fit a t3.small easily. The same
    # config at 12 pods wants 240 against a ~222 usable limit -
    # the database refuses connections exactly when traffic peaks.
    assert connection_budget(4, 20, 2)["fits"] is True
    over = connection_budget(12, 20, 2)
    assert over["fits"] is False
    assert over["wanted"] == 240
    assert over["headroom"] < 0


def test_lambda_burst_nearly_drains_a_small_instance():
    # Yesterday's prediction question, quantified: 200 concurrent
    # Lambdas each holding one connection against a t3.small.
    budget = connection_budget(200, 1, 2)
    assert budget["fits"] is True
    assert budget["headroom"] == 22  # one more burst and it refuses


def test_pitr_inside_retention_window():
    assert pitr_verdict(NOW - timedelta(days=3), NOW, 7) == "restorable"
    assert pitr_verdict(NOW - timedelta(hours=2), NOW, 7) == "restorable"


def test_pitr_too_old_and_too_recent():
    # Older than retention: the logs are gone. Younger than ~5
    # minutes: the logs have not uploaded yet. Both ends bite.
    assert "older" in pitr_verdict(NOW - timedelta(days=8), NOW, 7)
    assert "too recent" in pitr_verdict(NOW - timedelta(minutes=1), NOW, 7)
    assert pitr_verdict(NOW + timedelta(hours=1), NOW, 7) == "in the future"


def test_pitr_off_when_retention_is_zero():
    # Retention 0 is not "keep backups forever", it is "no
    # automated backups at all".
    assert "off" in pitr_verdict(NOW - timedelta(days=1), NOW, 0)


def test_multi_az_is_availability_not_read_scale():
    # The standby takes over automatically but serves no reads.
    # Turning on Multi-AZ to fix a read-heavy workload buys nothing.
    buys = what_it_buys("multi-az")
    assert buys["automatic_failover"] is True
    assert buys["serves_reads"] is False


def test_read_replica_is_read_scale_not_failover():
    buys = what_it_buys("read-replica")
    assert buys["serves_reads"] is True
    assert buys["automatic_failover"] is False
    with pytest.raises(ValueError):
        what_it_buys("aurora")


def test_storage_autoscaling_rules():
    # Free space under 10% and cooldown passed: grow by the
    # greater of 10 GiB or 10%.
    assert next_storage_gb(20, 100, free_pct=5, hours_since_last_scale=24) == 30
    assert next_storage_gb(200, 500, free_pct=5, hours_since_last_scale=24) == 220
    # Plenty free, or scaled too recently: stay put.
    assert next_storage_gb(20, 100, free_pct=50, hours_since_last_scale=24) is None
    assert next_storage_gb(20, 100, free_pct=5, hours_since_last_scale=2) is None
    # At the ceiling it stops, and the step never overshoots it.
    assert next_storage_gb(100, 100, free_pct=1, hours_since_last_scale=24) is None
    assert next_storage_gb(95, 100, free_pct=1, hours_since_last_scale=24) == 100


def test_parameter_apply_methods():
    # Slow-query logging is dynamic; shared_buffers needs a reboot.
    # Setting a static parameter and walking away changes nothing
    # until the next restart.
    assert apply_method("log_min_duration_statement") == "immediate"
    assert apply_method("shared_buffers") == "pending-reboot"
    assert apply_method("max_connections") == "pending-reboot"
    with pytest.raises(ValueError):
        apply_method("some_made_up_knob")


def test_monthly_cost_multi_az_and_replica():
    single = monthly_cost("db.t3.small", 20)
    # Multi-AZ is a second full copy: instance and storage double.
    assert monthly_cost("db.t3.small", 20, multi_az=True) == round(single * 2, 2)
    # Multi-AZ plus one replica is three copies.
    assert monthly_cost("db.t3.small", 20, multi_az=True,
                        replicas=1) == round(single * 3, 2)
    with pytest.raises(ValueError):
        monthly_cost("db.x9.enormous", 20)


def test_build_lab_primary_is_private_and_protected():
    with mock_aws():
        result = build_lab()
    assert result["engine"].startswith("postgres")
    assert result["port"] == 5432
    assert result["multi_az"] is True
    assert result["backup_retention_days"] == 7
    # No public route in, encrypted at rest, and deletion
    # protection so a stray console click cannot drop the database.
    assert result["publicly_accessible"] is False
    assert result["storage_encrypted"] is True
    assert result["deletion_protection"] is True
    assert result["storage_gb"] == 20
    assert result["storage_ceiling_gb"] == 100


def test_build_lab_replica_snapshot_and_restore():
    with mock_aws():
        result = build_lab()
    # The replica hangs off the primary and is listed on it.
    assert result["reader_source"] == "app-db"
    assert result["primary_replicas"] == ["app-db-reader"]
    # Manual snapshot, and restoring it produced a separate
    # instance rather than rewinding the primary.
    assert result["snapshot_type"] == "manual"
    assert result["restored"] == "app-db-restored"


def test_build_lab_parameter_group_and_ingress():
    with mock_aws():
        result = build_lab()
    assert result["params"]["log_min_duration_statement"] == ("500", "immediate")
    assert result["params"]["shared_buffers"][1] == "pending-reboot"
    # 5432 accepts only the app tier's security group - no CIDR.
    rules = result["db_ingress"]
    assert len(rules) == 1
    assert rules[0]["FromPort"] == 5432
    assert rules[0]["UserIdGroupPairs"]
    assert not rules[0].get("IpRanges")
