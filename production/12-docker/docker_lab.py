"""Day 12 - Docker (and ECR, where the image lives on AWS).

No Docker daemon on this machine, so the Dockerfile is checked
statically and the rules underneath it - layer cache, image size,
tag pinning, ECR lifecycle - are pure functions with tests. The
ECR repository itself is real API calls against moto.
"""
import fnmatch
import json
import re

import boto3

REGION = "us-east-1"
REPO = "orders-api"


# --- the layer cache ------------------------------------------------
# An image is a stack of layers, one per instruction. The cache key
# for layer N includes every layer before it, so the first changed
# instruction invalidates itself and everything after it. Order is
# the whole game: things that change rarely go first.

def first_changed_layer(old, new):
    """Index of the first instruction that differs, or None if the
    new build is a prefix-extension of the old one (all cached)."""
    for i, (a, b) in enumerate(zip(old, new)):
        if a != b:
            return i
    return None


def rebuild_seconds(layer_seconds, first_changed):
    """Time to rebuild given per-layer costs. Everything from the
    first changed layer down reruns; the rest is cache."""
    if first_changed is None:
        return 0
    return sum(layer_seconds[first_changed:])


# --- image size ------------------------------------------------------
# Multi-stage: only the final stage ships. Build tools, compilers
# and test deps in earlier stages cost build time, not image size.
# And deleting a file in a later layer does not shrink an earlier
# one - the bytes are still in that layer, just whited out.

def shipped_mb(stage_layer_mb):
    """stage_layer_mb: list of stages, each a list of layer sizes.
    Only the last stage is the image you push and pull."""
    return sum(stage_layer_mb[-1])


def single_stage_mb(stage_layer_mb):
    """What the same work costs as one stage: everything ships."""
    return sum(sum(stage) for stage in stage_layer_mb)


# --- pinning ---------------------------------------------------------
# `python` and `python:latest` are moving targets: the same
# Dockerfile builds a different image next month. A version tag is
# better; a digest is the only thing that cannot move at all.

def pin_strength(image_ref):
    if "@sha256:" in image_ref:
        return "digest"
    # A tag is after the last ':' only if that ':' is past the
    # last '/' (otherwise it is a registry port, not a tag).
    name = image_ref.rsplit("/", 1)[-1]
    if ":" not in name:
        return "unpinned"
    tag = name.rsplit(":", 1)[-1]
    if tag == "latest":
        return "unpinned"
    # python:3.12 still moves within the minor; 3.12.7 does not
    # (in practice - only a digest is a guarantee).
    if re.fullmatch(r"\d+\.\d+", tag):
        return "minor"
    return "version"


# --- Dockerfile audit -------------------------------------------------

def parse_dockerfile(text):
    """Instructions as (KEYWORD, rest), joining \\ continuations and
    skipping comments. Good enough to audit, not a full parser."""
    joined = re.sub(r"\\\n\s*", " ", text)
    instructions = []
    for line in joined.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        keyword, _, rest = line.partition(" ")
        instructions.append((keyword.upper(), rest.strip()))
    return instructions


def audit_dockerfile(text):
    """The mistakes I would actually make. Returns issue strings;
    empty list means the Dockerfile passes my own checklist."""
    instructions = parse_dockerfile(text)
    issues = []

    froms = [rest for kw, rest in instructions if kw == "FROM"]
    if not froms:
        return ["no FROM"]
    for ref in froms:
        image = ref.split()[0]
        if pin_strength(image) in ("unpinned", "minor"):
            issues.append(f"base image not pinned to a version: {image}")

    users = [rest for kw, rest in instructions if kw == "USER"]
    if not users:
        issues.append("no USER - container runs as root")
    elif users[-1] in ("root", "0"):
        issues.append("final USER is root")

    if not any(kw == "HEALTHCHECK" for kw, _ in instructions):
        issues.append("no HEALTHCHECK - orchestrator cannot tell "
                      "alive from wedged")

    # COPY . . before installing deps means every source edit
    # busts the dependency layer cache.
    keywords = [kw for kw, _ in instructions]
    for i, (kw, rest) in enumerate(instructions):
        if kw == "COPY" and rest.split()[0] in (".", "./"):
            later = instructions[i + 1:]
            if any(k == "RUN" and ("pip install" in r or
                                   "npm ci" in r or
                                   "mvn" in r or "gradle" in r)
                   for k, r in later):
                issues.append("COPY . . before dependency install - "
                              "every code edit rebuilds deps")
            break

    for kw, rest in instructions:
        if kw in ("ENV", "ARG") and re.search(
                r"(PASSWORD|SECRET|TOKEN|_KEY)\s*=", rest, re.I):
            issues.append("secret baked into image via ENV/ARG - "
                          "it is in the layer history forever")
    return issues


def is_ignored(path, patterns):
    """Simplified .dockerignore: fnmatch per pattern, no negation.
    What is not ignored goes into the build context - and anything
    COPYed from it is in the image."""
    return any(fnmatch.fnmatch(path, p) or
               fnmatch.fnmatch(path, p.rstrip("/") + "/*")
               for p in patterns)


# --- ECR: where the image lives --------------------------------------
# ECR storage is $0.10/GB-month. Images are mostly shared base
# layers, but every push of a new app layer adds up, and untagged
# images (the leftovers when a tag moves) never clean themselves.

def ecr_storage_cost(gb, months=1):
    return round(gb * 0.10 * months, 2)


def lifecycle_expired(images, keep_last_n, untagged_after_days, now_day):
    """Which images an ECR lifecycle policy would expire.
    images: dicts with tag (None if untagged), pushed_day.
    Rules here: untagged older than N days go; tagged keep only
    the newest keep_last_n. Returns the expired images."""
    expired = []
    tagged = sorted((i for i in images if i["tag"]),
                    key=lambda i: i["pushed_day"], reverse=True)
    expired.extend(tagged[keep_last_n:])
    for img in images:
        if img["tag"] is None and \
                now_day - img["pushed_day"] > untagged_after_days:
            expired.append(img)
    return expired


def can_push_tag(existing_tags, tag, immutability):
    """With IMMUTABLE tags, re-pushing an existing tag is rejected:
    `prod` can never quietly point at different bytes. That is the
    point - deploy by digest or unique tag, roll back by name."""
    if immutability == "IMMUTABLE" and tag in existing_tags:
        return False
    return True


LIFECYCLE_POLICY = {
    "rules": [
        {
            "rulePriority": 1,
            "description": "expire untagged after 7 days",
            "selection": {
                "tagStatus": "untagged",
                "countType": "sinceImagePushed",
                "countUnit": "days",
                "countNumber": 7,
            },
            "action": {"type": "expire"},
        },
        {
            "rulePriority": 2,
            "description": "keep last 10 prod images",
            "selection": {
                "tagStatus": "tagged",
                "tagPrefixList": ["prod-"],
                "countType": "imageCountMoreThan",
                "countNumber": 10,
            },
            "action": {"type": "expire"},
        },
    ]
}


def build():
    """Create the ECR repository the Dockerfile's image would be
    pushed to. Returns (ecr client, repository dict)."""
    ecr = boto3.client("ecr", region_name=REGION)
    repo = ecr.create_repository(
        repositoryName=REPO,
        imageTagMutability="IMMUTABLE",
        imageScanningConfiguration={"scanOnPush": True},
        encryptionConfiguration={"encryptionType": "AES256"},
    )["repository"]
    ecr.put_lifecycle_policy(
        repositoryName=REPO,
        lifecyclePolicyText=json.dumps(LIFECYCLE_POLICY),
    )
    return ecr, repo
