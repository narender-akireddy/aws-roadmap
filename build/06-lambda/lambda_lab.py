"""Lambda lab: code that only exists while an event is being handled.

EC2 day was a server I keep. Lambda is the opposite trade: I hand AWS
a function, and it runs only when something invokes it - an upload
landing in S3, a message arriving in SQS, an HTTP request through
API Gateway (tomorrow). Between events there is no machine of mine
sitting idle, and no bill for one either.

The part that took me a while: an invocation runs in an execution
environment, a small sandbox AWS creates on demand. The first call
pays a cold start (runtime up, my module-level code runs, imports
load). If another event comes soon after, AWS usually reuses that
same environment - warm - so anything I loaded at module level,
like a model or a connection pool, is still there. But reuse is a
bonus, never a promise: concurrent events each get their own
environment, idle ones get frozen and eventually thrown away, and
/tmp is the only writable disk. So the function has to be stateless
about anything that matters, and fast at module level about
everything else.

Scaling is the same idea from the other side. One environment
handles one invocation at a time, so 100 simultaneous events means
roughly 100 environments. That is wonderful until the function
hammers a small database with 100 connections - which is why the
lab sets reserved concurrency, a hard cap on how many environments
this function may use. Past the cap, invocations throttle instead
of scaling.

`handler()` below is the function itself, with a module-level cache
so warm reuse is visible. The helpers pin the arithmetic around it:
how many environments concurrency needs, what an invocation costs
in GB-seconds, and how an alias splits traffic between versions.
`build_lab()` creates the real resources in moto: an execution
role, the function, a layer, two published versions behind a
canary alias, an S3 trigger (push) and an SQS trigger (poll).

Run it:  python lambda_lab.py
"""

import io
import json
import zipfile

import boto3
from moto import mock_aws

REGION = "us-east-1"
FUNCTION = "thumbnailer"
BUCKET = "uploads-narender-lab"
QUEUE = "thumbnail-jobs"

# x86 pricing in us-east-1: $0.20 per million requests, and
# $0.0000166667 per GB-second of memory x duration. Duration bills
# per millisecond, with a 1 ms floor.
REQUEST_PRICE = 0.20 / 1_000_000
GB_SECOND_PRICE = 0.0000166667

# Module-level state. This runs once per execution environment, not
# once per invocation - the whole cold/warm distinction lives here.
_cache = {}
_invocations_in_this_environment = 0


def reset_environment():
    """Pretend AWS threw the sandbox away (tests only)."""
    global _invocations_in_this_environment
    _cache.clear()
    _invocations_in_this_environment = 0


def handler(event, context=None):
    """Make a thumbnail plan for one uploaded image.

    Deliberately boring work - the point is the lifecycle around
    it. The first call in an environment reports cold_start and
    fills the cache; later calls in the same environment see both
    the cache and the invocation count survive.
    """
    global _invocations_in_this_environment
    cold = _invocations_in_this_environment == 0
    _invocations_in_this_environment += 1
    if "sizes" not in _cache:
        _cache["sizes"] = [128, 256, 512]
    key = event.get("key", "unknown")
    return {
        "key": key,
        "thumbnails": [f"{key.rsplit('.', 1)[0]}-{s}.jpg" for s in _cache["sizes"]],
        "cold_start": cold,
        "invocations_in_this_environment": _invocations_in_this_environment,
    }


def environments_needed(concurrent_requests, reserved_concurrency=None):
    """How a burst maps onto execution environments.

    One environment, one invocation at a time - so N simultaneous
    events need N environments. Reserved concurrency caps that;
    everything past the cap throttles (the caller gets a 429-style
    error, or SQS simply retries later) instead of scaling into
    whatever downstream the function talks to.
    """
    if reserved_concurrency is None:
        return {"environments": concurrent_requests, "throttled": 0}
    running = min(concurrent_requests, reserved_concurrency)
    return {
        "environments": running,
        "throttled": concurrent_requests - running,
    }


def invocation_cost(memory_mb, duration_ms, requests=1):
    """What the meter reads: requests plus memory x time.

    Memory is also the CPU knob - Lambda allocates CPU in
    proportion to memory, so doubling memory can halve duration
    and cost about the same while finishing sooner. There is no
    separate CPU setting to tune.
    """
    gb_seconds = (memory_mb / 1024) * max(duration_ms, 1) / 1000
    return requests * (REQUEST_PRICE + gb_seconds * GB_SECOND_PRICE)


def pick_alias_version(roll, main_version, canary_version, canary_weight):
    """Which version an alias sends an invocation to.

    An alias like `live` points at one published version and can
    send a slice of traffic to a second one. 0.10 to v2 is a
    canary deploy: watch errors on a tenth of traffic, then shift
    the weight to 1.0 or roll it back to 0. Rollback is just a
    weight change - no redeploy, because published versions are
    immutable snapshots.
    """
    return canary_version if roll < canary_weight else main_version


HANDLER_SOURCE = '''\
_cache = {}
_count = 0


def handler(event, context=None):
    global _count
    cold = _count == 0
    _count += 1
    if "sizes" not in _cache:
        _cache["sizes"] = [128, 256, 512]
    key = event.get("key", "unknown")
    return {
        "key": key,
        "thumbnails": [f"{key.rsplit('.', 1)[0]}-{s}.jpg" for s in _cache["sizes"]],
        "cold_start": cold,
        "invocations_in_this_environment": _count,
    }
'''


def _zip(filename, source):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(filename, source)
    return buf.getvalue()


def build_lab():
    """Create the function and its triggers in moto, read them back.

    Note what is not here: an actual invoke through the Lambda API.
    moto runs function code in Docker, and this machine has no
    Docker - so the handler is exercised directly in Python (the
    tests import it), and everything around it - role, versions,
    alias, triggers, concurrency cap - is created and read back
    through the API. The README has the commands to invoke it for
    real in an AWS account.
    """
    iam = boto3.client("iam", region_name=REGION)
    lam = boto3.client("lambda", region_name=REGION)
    s3 = boto3.client("s3", region_name=REGION)
    sqs = boto3.client("sqs", region_name=REGION)

    # The execution role is what the function *is* while it runs.
    # Least privilege here means: write its own logs, read the
    # upload bucket, nothing else. It is a different thing from a
    # resource policy (who may invoke the function) - S3 needs one
    # of those below, SQS does not, because Lambda polls SQS using
    # this role instead of SQS pushing.
    role = iam.create_role(
        RoleName="thumbnailer-exec",
        AssumeRolePolicyDocument=json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }],
        }),
    )["Role"]
    iam.put_role_policy(
        RoleName="thumbnailer-exec",
        PolicyName="logs-and-uploads",
        PolicyDocument=json.dumps({
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["logs:CreateLogGroup", "logs:CreateLogStream",
                               "logs:PutLogEvents"],
                    "Resource": "arn:aws:logs:*:*:*",
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3:GetObject"],
                    "Resource": f"arn:aws:s3:::{BUCKET}/*",
                },
                {
                    "Effect": "Allow",
                    "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage",
                               "sqs:GetQueueAttributes"],
                    "Resource": f"arn:aws:sqs:{REGION}:*:thumbnail-jobs",
                },
            ],
        }),
    )

    # A layer is shared code/dependencies versioned separately from
    # the function, mounted at /opt. Image libraries are the
    # classic case - too big to keep re-uploading with every edit
    # of a 30-line handler.
    layer = lam.publish_layer_version(
        LayerName="imaging-libs",
        Content={"ZipFile": _zip("python/imaging.py", "# stand-in for Pillow\n")},
        CompatibleRuntimes=["python3.12"],
    )

    function = lam.create_function(
        FunctionName=FUNCTION,
        Runtime="python3.12",
        Role=role["Arn"],
        Handler="handler.handler",
        Code={"ZipFile": _zip("handler.py", HANDLER_SOURCE)},
        MemorySize=512,
        Timeout=30,
        Layers=[layer["LayerVersionArn"]],
        Environment={"Variables": {"STAGE": "dev", "THUMBNAIL_SIZES": "128,256,512"}},
    )

    # Publish v1, change config, publish v2. $LATEST keeps moving;
    # published versions never change, which is what makes the
    # alias canary (and instant rollback) possible.
    v1 = lam.publish_version(FunctionName=FUNCTION)["Version"]
    lam.update_function_configuration(
        FunctionName=FUNCTION,
        Environment={"Variables": {"STAGE": "prod", "THUMBNAIL_SIZES": "128,256,512"}},
    )
    v2 = lam.publish_version(FunctionName=FUNCTION)["Version"]

    # `live` mostly serves v1, 10% canary to v2.
    alias = lam.create_alias(
        FunctionName=FUNCTION,
        Name="live",
        FunctionVersion=v1,
        RoutingConfig={"AdditionalVersionWeights": {v2: 0.10}},
    )

    # Cap this function at 5 concurrent environments. Uncapped, a
    # burst of uploads scales as far as the account limit allows -
    # fine for S3, fatal for a small RDS instance downstream.
    lam.put_function_concurrency(
        FunctionName=FUNCTION, ReservedConcurrentExecutions=5
    )

    # Trigger 1, push: S3 invokes the function on upload. S3 is
    # another service calling in, so it needs a resource policy
    # granting s3.amazonaws.com lambda:InvokeFunction, scoped to
    # this bucket.
    s3.create_bucket(Bucket=BUCKET)
    lam.add_permission(
        FunctionName=FUNCTION,
        StatementId="allow-s3-uploads",
        Action="lambda:InvokeFunction",
        Principal="s3.amazonaws.com",
        SourceArn=f"arn:aws:s3:::{BUCKET}",
    )
    s3.put_bucket_notification_configuration(
        Bucket=BUCKET,
        NotificationConfiguration={
            "LambdaFunctionConfigurations": [{
                "LambdaFunctionArn": function["FunctionArn"],
                "Events": ["s3:ObjectCreated:*"],
                "Filter": {"Key": {"FilterRules": [
                    {"Name": "suffix", "Value": ".jpg"},
                ]}},
            }],
        },
    )

    # Trigger 2, poll: Lambda reads the queue itself, in batches.
    # No resource policy - the execution role's SQS permissions
    # above are what let it poll. Batch size 5 means one
    # invocation can receive up to 5 messages at once.
    queue_url = sqs.create_queue(QueueName=QUEUE)["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["QueueArn"]
    )["Attributes"]["QueueArn"]
    mapping = lam.create_event_source_mapping(
        EventSourceArn=queue_arn,
        FunctionName=FUNCTION,
        BatchSize=5,
    )

    config = lam.get_function_configuration(FunctionName=FUNCTION)
    return {
        "function_arn": function["FunctionArn"],
        "runtime": config["Runtime"],
        "memory_mb": config["MemorySize"],
        "timeout_s": config["Timeout"],
        "env_stage": config["Environment"]["Variables"]["STAGE"],
        "layers": [layer_arn["Arn"] for layer_arn in config.get("Layers", [])],
        "versions": [v1, v2],
        "alias": {
            "name": alias["Name"],
            "main_version": alias["FunctionVersion"],
            "canary_weights": alias["RoutingConfig"]["AdditionalVersionWeights"],
        },
        "reserved_concurrency": lam.get_function_concurrency(
            FunctionName=FUNCTION
        )["ReservedConcurrentExecutions"],
        "s3_notification_events": s3.get_bucket_notification_configuration(
            Bucket=BUCKET
        )["LambdaFunctionConfigurations"][0]["Events"],
        "sqs_batch_size": mapping["BatchSize"],
        "policy": lam.get_policy(FunctionName=FUNCTION)["Policy"],
    }


if __name__ == "__main__":
    with mock_aws():
        result = build_lab()
    for key, value in result.items():
        print(f"{key}: {value}")
    print()
    reset_environment()
    print("first call: ", handler({"key": "cat.jpg"}))
    print("second call:", handler({"key": "dog.jpg"}))
