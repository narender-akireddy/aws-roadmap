# Day 6 - Lambda

Build phase starts here, and Lambda is the first service on this
roadmap that is not a thing I keep running. EC2 was a server with
my name on it. Lambda is a function AWS runs when an event shows
up - an upload, a queue message, an HTTP request - and between
events there is nothing of mine sitting idle and nothing billing.

I have not run Lambda in production. The closest thing in my
projects is the inference service on EKS, which is the opposite
shape: pods that stay up, waiting. So this day is mostly about the
lifecycle difference, because that is where Lambda surprises
people coming from servers.

## The execution environment is the whole story

An invocation runs in a sandbox AWS creates on demand. First call
in a fresh sandbox is a cold start: runtime boots, imports load,
module-level code runs. The next call soon after usually lands in
the same sandbox, warm, with module-level state intact - a loaded
model, a connection pool, a cache. The lab's handler keeps a
counter and a cache at module level so the tests can watch cold
turn into warm, and watch a fresh environment go cold again.

Reuse is a bonus, never a promise. Concurrent events each get
their own environment (one invocation per environment at a time),
idle ones get frozen and eventually discarded, and only /tmp is
writable. Anything that must survive goes in S3 or a database, not
in a global variable.

That one-environment-per-invocation rule is also the scaling
model: 100 simultaneous events, roughly 100 environments. Great
until the function opens 100 connections to a small database. The
lab sets reserved concurrency to 5 - a hard cap; past it,
invocations throttle instead of scaling. It is the knob I would
reach for before pointing Lambda at RDS.

## What the lab builds

A `thumbnailer` function (Python 3.12, 512 MB, 30 s timeout) with:

- an execution role scoped to its own logs, reading the upload
  bucket, and polling one queue - what the function *is* while it
  runs
- a layer for imaging libraries, versioned separately from the
  handler so dependency updates do not mean redeploying code
- two published versions behind a `live` alias sending 10% of
  traffic to v2 - a canary deploy, and rollback is just moving
  the weight back, since published versions are immutable
- an S3 trigger on `.jpg` uploads, with a resource policy letting
  only that bucket invoke the function (push: S3 calls in)
- an SQS event source mapping, batch size 5 (poll: Lambda reads
  the queue using its execution role, so no resource policy)

Memory is the only sizing knob and it is secretly the CPU knob
too - CPU scales with memory. The cost helper in the lab pins the
arithmetic: requests plus GB-seconds, so doubling memory and
halving duration costs about the same and finishes sooner. For a
Java function, where cold starts actually hurt, that trade matters
more than it does for this Python toy.

## Run it

```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python lambda_lab.py
.venv/bin/python -m pytest -q
```

## What was not run

Everything here runs against moto, which fakes the AWS APIs. One
honest gap this time: moto executes function code inside Docker,
and this machine has no Docker, so the handler is exercised
directly in Python rather than through the Lambda invoke API.
Everything around it - role, layer, versions, alias, triggers,
concurrency cap - is created and read back through the API. Cold
start timings, real throttling behavior, and CloudWatch logs are
things only a real account can show.

To try it for real (free tier covers a million requests a month):

```
aws lambda create-function --function-name thumbnailer \
  --runtime python3.12 --role <execution-role-arn> \
  --handler handler.handler --zip-file fileb://function.zip \
  --memory-size 512 --timeout 30
aws lambda invoke --function-name thumbnailer \
  --payload '{"key":"cat.jpg"}' --cli-binary-format raw-in-base64-out out.json
cat out.json
aws logs tail /aws/lambda/thumbnailer --follow
```

Invoke it twice in a row and compare the `cold_start` field, then
wait half an hour and invoke again.
