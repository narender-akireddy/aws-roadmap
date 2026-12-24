import time

import pytest
from moto import mock_aws

from s3_lab import (
    build_lab,
    presigned_seconds_left,
    storage_class_at,
    visible_version_id,
)


def test_logs_tier_down_on_schedule():
    assert storage_class_at(0) == "STANDARD"
    assert storage_class_at(29) == "STANDARD"
    assert storage_class_at(30) == "STANDARD_IA"
    assert storage_class_at(89) == "STANDARD_IA"
    assert storage_class_at(90) == "GLACIER"
    assert storage_class_at(364) == "GLACIER"
    # A year in, the log is expired, not archived forever.
    assert storage_class_at(365) is None


def test_delete_marker_hides_every_version():
    versions = [
        {"VersionId": "v2", "IsLatest": False},
        {"VersionId": "v1", "IsLatest": False},
    ]
    markers = [{"VersionId": "marker", "IsLatest": True}]
    # The bytes exist, a plain GET still sees nothing.
    assert visible_version_id(versions, markers) is None


def test_latest_version_is_the_visible_one():
    versions = [
        {"VersionId": "v2", "IsLatest": True},
        {"VersionId": "v1", "IsLatest": False},
    ]
    assert visible_version_id(versions, []) == "v2"
    assert visible_version_id([], []) is None


@pytest.fixture()
def lab():
    with mock_aws():
        yield build_lab()


def test_overwrite_stacks_instead_of_replacing(lab):
    assert lab["v1"] != lab["v2"]
    assert lab["current_after_overwrite"] == b"v2-weights-bigger"
    # v1 never went anywhere - it is reachable by version id.
    assert lab["old_version"] == b"v1-weights"


def test_delete_only_adds_a_marker(lab):
    assert lab["delete_marker"] is True
    assert lab["error_after_delete"] == "NoSuchKey"
    # Both versions survive the "delete", marker on top.
    assert len(lab["versions_after_delete"]) == 2
    assert len(lab["markers_after_delete"]) == 1
    assert (
        visible_version_id(
            lab["versions_after_delete"], lab["markers_after_delete"]
        )
        is None
    )


def test_removing_the_marker_restores_the_object(lab):
    assert lab["restored"] == b"v2-weights-bigger"


def test_folders_are_just_prefixes(lab):
    # Delimiter listing: readme.txt sits at this level, everything
    # under 2026/ collapses into one common prefix. No folder
    # object exists anywhere - the keys are the whole story.
    assert lab["listing_keys"] == ["logs/readme.txt"]
    assert lab["listing_prefixes"] == ["logs/2026/"]


def test_bucket_is_private_by_default(lab):
    assert all(lab["public_access_block"].values())
    assert lab["encryption"] == "AES256"


def test_bucket_policy_denies_plain_http(lab):
    statement = lab["policy"]["Statement"][0]
    assert statement["Effect"] == "Deny"
    assert statement["Condition"]["Bool"]["aws:SecureTransport"] == "false"


def test_lifecycle_covers_versions_and_multipart_too(lab):
    rule = lab["lifecycle"]
    assert rule["Filter"]["Prefix"] == "logs/"
    assert [t["StorageClass"] for t in rule["Transitions"]] == [
        "STANDARD_IA",
        "GLACIER",
    ]
    assert rule["Expiration"]["Days"] == 365
    # Without these two, versioning and abandoned uploads bill
    # forever in the background.
    assert rule["NoncurrentVersionExpiration"]["NoncurrentDays"] == 30
    assert rule["AbortIncompleteMultipartUpload"]["DaysAfterInitiation"] == 7


def test_presigned_url_expires_in_fifteen_minutes(lab):
    left = presigned_seconds_left(lab["presigned_url"], int(time.time()))
    # Generated moments ago with ExpiresIn=900, so just under that.
    assert 800 < left <= 900
    assert "models/model.bin" in lab["presigned_url"]
