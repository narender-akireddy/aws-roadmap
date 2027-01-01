# Day 12 - Docker

Production phase. I have Dockerfiles in my other projects and an
ECR repository in the Terraform one, but the builds run in CI -
I have never sat with what the image actually is. Today: an image
is a stack of layers, the cache key for each layer includes
everything before it, and almost every Docker annoyance I have
hit is one of those two facts wearing a disguise.

What got built:

- A real multi-stage `Dockerfile` for a tiny stdlib-only orders
  API (`app.py`, `/health` endpoint). Build stage installs deps
  and byte-compiles; runtime stage copies only the result, runs
  as a non-root user, exec-form `CMD` so the app is PID 1 and
  actually receives the SIGTERM ECS will send it tomorrow.
- `.dockerignore` keeping `.git`, caches and tests out of the
  build context.
- The ECR repository the image would be pushed to, via moto:
  `orders-api`, immutable tags, scan-on-push, and a lifecycle
  policy (untagged expire after 7 days, keep the last 10
  `prod-*` images). My Terraform project has ECR already; this
  is the first time I set the tag and lifecycle rules on purpose
  instead of accepting defaults.

The helpers in `docker_lab.py` are the rules underneath:

- `first_changed_layer()` / `rebuild_seconds()` - the cache.
  Copy `requirements.txt` and install before copying source, and
  a code edit rebuilds one cheap layer. `COPY . .` first, and
  the same edit reruns the whole dependency install. Same
  Dockerfile contents, different order, minutes apart per build.
- `shipped_mb()` vs `single_stage_mb()` - multi-stage in one
  number. JDK + Maven + sources is 855 MB as one stage; the
  runtime stage alone (JRE + jar) is 205 MB. Only the last stage
  ships. Related trap: deleting a file in a later layer does not
  shrink the layer that added it, which is why the apt lists are
  removed in the same `RUN` that creates them.
- `pin_strength()` - `python` and `python:latest` are moving
  targets, `python:3.12` still moves within the minor,
  `python:3.12.7-slim` is a version, and only a digest cannot
  move at all. The Dockerfile pins 3.12.7; a digest would be the
  stricter choice and I noted it rather than pretending.
- `audit_dockerfile()` - my own checklist as code: pinned base,
  non-root final `USER`, `HEALTHCHECK` present, no `COPY . .`
  before the dependency install, no secret in `ENV`/`ARG` (it
  sits in layer history forever, deleting it later changes
  nothing). The test runs it against this folder's Dockerfile
  (clean) and a deliberately bad one (all five issues).
- `lifecycle_expired()` / `can_push_tag()` - the ECR side.
  Immutable tags mean `prod-42` can never quietly point at
  different bytes; you deploy a new tag or a digest and roll
  back by name. Storage is $0.10/GB-month, cheap enough that
  nobody cleans up until the lifecycle policy does it for them.

## What was not run

There is no Docker daemon on this machine, so the image was
never built or run here - the Dockerfile is verified statically
by the audit tests, and `app.py` only byte-compiles. Layer sizes
and rebuild times in the tests are illustrative numbers pinning
the arithmetic, not measurements. The ECR repository ran against
moto, which stores the configuration but obviously never receives
a pushed image or runs a scan. Base-image CVEs, real cache
behaviour and the healthcheck actually firing are all untested
here; CI on my other repos is where Docker builds have actually
run.

## Running it for real

On a machine with Docker:

```bash
cd production/12-docker
docker build -t orders-api:prod-1 .
docker run --rm -p 8080:8080 orders-api:prod-1
curl localhost:8080/health
docker history orders-api:prod-1   # the layers, sizes included
```

Pushing to ECR (the repository this lab creates):

```bash
aws ecr create-repository --repository-name orders-api \
  --image-tag-mutability IMMUTABLE \
  --image-scanning-configuration scanOnPush=true
aws ecr get-login-password --region us-east-1 | \
  docker login --username AWS --password-stdin \
  <account-id>.dkr.ecr.us-east-1.amazonaws.com
docker tag orders-api:prod-1 \
  <account-id>.dkr.ecr.us-east-1.amazonaws.com/orders-api:prod-1
docker push <account-id>.dkr.ecr.us-east-1.amazonaws.com/orders-api:prod-1
aws ecr describe-image-scan-findings --repository-name orders-api \
  --image-id imageTag=prod-1
```

ECR storage is the only real cost at this size, and the lifecycle
policy caps it. Tomorrow this image needs somewhere to run -
that is ECS, and the healthcheck and SIGTERM details stop being
theoretical.
