import json
from pathlib import Path

import pytest
from moto import mock_aws

from docker_lab import (
    REPO, audit_dockerfile, build, can_push_tag, ecr_storage_cost,
    first_changed_layer, is_ignored, lifecycle_expired,
    parse_dockerfile, pin_strength, rebuild_seconds, shipped_mb,
    single_stage_mb,
)

HERE = Path(__file__).parent
DOCKERFILE = (HERE / "Dockerfile").read_text()


# --- the layer cache ------------------------------------------------

def test_first_change_invalidates_everything_after_it():
    old = ["FROM python", "COPY requirements.txt .",
           "RUN pip install", "COPY app.py ."]
    # Only the app changed: deps stay cached.
    new = old[:-1] + ["COPY app.py .  # v2"]
    assert first_changed_layer(old, new) == 3
    # A new dependency busts the install layer and the copy after it.
    new2 = ["FROM python", "COPY requirements.txt .  # +requests",
            "RUN pip install", "COPY app.py ."]
    assert first_changed_layer(old, new2) == 1
    assert first_changed_layer(old, old) is None


def test_copy_order_is_the_whole_cache_game():
    # Deps-first ordering: a code edit rebuilds one cheap layer.
    deps_first = [30, 1, 120, 1]     # base, copy reqs, install, copy app
    assert rebuild_seconds(deps_first, 3) == 1
    # COPY . . first: the same edit reruns the 120s install.
    copy_all_first = [30, 1, 120]
    assert rebuild_seconds(copy_all_first, 1) == 121
    assert rebuild_seconds(deps_first, None) == 0


# --- image size -------------------------------------------------------

def test_multi_stage_ships_only_the_final_stage():
    # Build stage: JDK + Maven + sources. Runtime: JRE + jar.
    stages = [[450, 120, 80], [180, 25]]
    assert shipped_mb(stages) == 205
    assert single_stage_mb(stages) == 855


def test_ecr_storage_is_a_dime_per_gb_month():
    # 205 MB image, 30 kept versions, a year: still small money,
    # which is why nobody cleans up until the bill says otherwise.
    assert ecr_storage_cost(0.205 * 30, months=12) == 7.38


# --- pinning ----------------------------------------------------------

def test_latest_is_not_a_version():
    assert pin_strength("python") == "unpinned"
    assert pin_strength("python:latest") == "unpinned"
    assert pin_strength("python:3.12") == "minor"
    assert pin_strength("python:3.12.7-slim") == "version"
    assert pin_strength("python@sha256:abc123") == "digest"
    # A registry port is not a tag.
    assert pin_strength("localhost:5000/orders-api") == "unpinned"
    assert pin_strength("123456789012.dkr.ecr.us-east-1.amazonaws.com/"
                        "orders-api:prod-42") == "version"


# --- the Dockerfile in this folder -------------------------------------

def test_our_dockerfile_passes_the_audit():
    assert audit_dockerfile(DOCKERFILE) == []


def test_dockerfile_is_multi_stage_and_runs_unprivileged():
    instructions = parse_dockerfile(DOCKERFILE)
    froms = [r for kw, r in instructions if kw == "FROM"]
    assert len(froms) == 2
    assert any("AS build" in r for r in froms)
    users = [r for kw, r in instructions if kw == "USER"]
    assert users == ["appuser"]
    # Exec-form CMD, so python is PID 1 and gets SIGTERM directly -
    # shell form would swallow the stop signal ECS sends.
    cmds = [r for kw, r in instructions if kw == "CMD"]
    assert cmds == ['["python", "app.py"]']


def test_audit_catches_the_usual_mistakes():
    bad = """
    FROM python:latest
    WORKDIR /app
    COPY . .
    RUN pip install -r requirements.txt
    ENV API_SECRET=hunter2
    CMD python app.py
    """
    issues = audit_dockerfile(bad)
    assert any("not pinned" in i for i in issues)
    assert any("root" in i for i in issues)
    assert any("HEALTHCHECK" in i for i in issues)
    assert any("COPY . ." in i for i in issues)
    assert any("secret" in i for i in issues)


def test_dockerignore_keeps_the_context_clean():
    patterns = [l.strip() for l in
                (HERE / ".dockerignore").read_text().splitlines() if l.strip()]
    assert is_ignored(".git/config", patterns)
    assert is_ignored("test_docker_lab.py", patterns)
    assert is_ignored("__pycache__/app.pyc", patterns)
    # The app and its requirements must still get in.
    assert not is_ignored("app.py", patterns)
    assert not is_ignored("requirements-app.txt", patterns)


# --- ECR lifecycle ------------------------------------------------------

def test_lifecycle_keeps_newest_and_drops_old_untagged():
    images = (
        [{"tag": f"prod-{i}", "pushed_day": i} for i in range(1, 15)] +
        [{"tag": None, "pushed_day": 1},     # untagged, 29 days old
         {"tag": None, "pushed_day": 28}]    # untagged, 2 days old
    )
    expired = lifecycle_expired(images, keep_last_n=10,
                                untagged_after_days=7, now_day=30)
    expired_tags = sorted(i["tag"] for i in expired if i["tag"])
    assert expired_tags == ["prod-1", "prod-2", "prod-3", "prod-4"]
    assert sum(1 for i in expired if i["tag"] is None) == 1


def test_immutable_tags_cannot_be_overwritten():
    existing = {"prod-42", "prod-41"}
    assert can_push_tag(existing, "prod-42", "IMMUTABLE") is False
    assert can_push_tag(existing, "prod-43", "IMMUTABLE") is True
    # Mutable (the default) lets prod quietly change meaning.
    assert can_push_tag(existing, "prod-42", "MUTABLE") is True


# --- the ECR repository, via moto ----------------------------------------

@pytest.fixture
def ecr_repo():
    with mock_aws():
        ecr, repo = build()
        yield ecr, repo


def test_repository_is_immutable_and_scans_on_push(ecr_repo):
    ecr, repo = ecr_repo
    assert repo["repositoryName"] == REPO
    described = ecr.describe_repositories(
        repositoryNames=[REPO])["repositories"][0]
    assert described["imageTagMutability"] == "IMMUTABLE"
    assert described["imageScanningConfiguration"]["scanOnPush"] is True
    assert described["repositoryUri"].endswith("/" + REPO)


def test_lifecycle_policy_is_attached(ecr_repo):
    ecr, _ = ecr_repo
    policy = json.loads(ecr.get_lifecycle_policy(
        repositoryName=REPO)["lifecyclePolicyText"])
    rules = policy["rules"]
    assert rules[0]["selection"]["tagStatus"] == "untagged"
    assert rules[0]["selection"]["countNumber"] == 7
    assert rules[1]["selection"]["tagPrefixList"] == ["prod-"]
    assert rules[1]["selection"]["countNumber"] == 10
