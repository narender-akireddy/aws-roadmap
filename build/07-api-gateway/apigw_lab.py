"""API Gateway lab: the front door in front of yesterday's Lambda.

Lambda on its own has no URL anyone should call. API Gateway is the
managed front door: it takes HTTPS requests, decides which route
they match, checks the caller is allowed in (API key, authorizer),
throttles the ones who arrive too fast, and hands the survivor to a
backend - in this lab, a Lambda function via proxy integration.

The concept that matters most coming from Spring: this is not a
controller. There is no code of mine running per request unless I
put a Lambda authorizer there. Routing, throttling, API keys and
CORS are configuration AWS enforces before my function ever wakes
up - which also means a request can fail (403, 429) without my code
running at all, and my logs will show nothing. That one bites
people: the function is healthy, the logs are empty, and the client
still gets an error, because the error happened at the door.

Two API flavours exist. REST APIs are the full-featured original
(usage plans, API keys, request validation, caching). HTTP APIs are
cheaper and simpler, with fewer knobs. This lab builds a REST API
because the usage-plan throttle is the interesting part; the cost
helper shows what the cheaper door would charge for the same
traffic.

The helpers pin the behaviour in plain Python: which route wins
when several could match, how the token-bucket throttle admits a
burst and then refuses, and what a million calls cost either way.
`build_lab()` creates the real thing in moto: /items and
/items/{id}, Lambda proxy integrations, an API key on a usage plan,
and a prod stage.

Run it:  python apigw_lab.py
"""

import io
import json
import zipfile

import boto3
from moto import mock_aws

REGION = "us-east-1"
API_NAME = "items-api"
FUNCTION = "items-handler"

# Per-million-request prices in us-east-1, first tier. REST APIs
# charge $3.50, HTTP APIs $1.00 - the price gap is why HTTP APIs
# exist, and the feature gap is why REST APIs still do.
REST_PRICE_PER_MILLION = 3.50
HTTP_PRICE_PER_MILLION = 1.00


def match_route(routes, method, path):
    """Which route a request lands on, or None for a 403/404.

    `routes` is a list of (method, template) like
    ("GET", "/items/{id}"). Exact segments beat parameters, a
    parameter beats the greedy {proxy+}, and a method mismatch is
    no match at all - API Gateway does not fall through to another
    verb. The greedy route is the catch-all people use to forward
    everything to one Lambda and route in code instead; it works,
    but then the door stops doing any routing for you.
    """
    path_parts = [p for p in path.split("/") if p]
    best = None
    best_score = None
    for route_method, template in routes:
        if route_method != method and route_method != "ANY":
            continue
        parts = [p for p in template.split("/") if p]
        score = []
        matched = True
        for i, part in enumerate(parts):
            if part == "{proxy+}":
                score.append(0)  # greedy matches the rest, weakest claim
                break
            if i >= len(path_parts):
                matched = False
                break
            if part.startswith("{"):
                score.append(1)  # a parameter takes any one segment
            elif part == path_parts[i]:
                score.append(2)  # an exact segment is the strongest claim
            else:
                matched = False
                break
        else:
            if len(parts) != len(path_parts):
                matched = False
        if not matched:
            continue
        # Compare segment by segment; pad shorter scores so an exact
        # short route still beats a greedy long one.
        padded = tuple(score + [2] * (len(path_parts) - len(score)))
        if best_score is None or padded > best_score:
            best = (route_method, template)
            best_score = padded
    return best


def throttle_admits(rate_per_second, burst, arrivals):
    """Token-bucket throttle: steady rate plus a burst allowance.

    API Gateway throttling is a token bucket. Tokens refill at the
    steady rate, the bucket holds at most `burst`, and each request
    spends one. So a quiet API can absorb a sudden spike up to the
    burst size, but sustained traffic above the rate gets 429s -
    the bucket is empty and refills slower than requests arrive.
    `arrivals` is a list of timestamps in seconds; returns how many
    were admitted and how many were throttled.
    """
    tokens = float(burst)
    last = None
    admitted = throttled = 0
    for t in arrivals:
        if last is not None:
            tokens = min(burst, tokens + (t - last) * rate_per_second)
        last = t
        if tokens >= 1:
            tokens -= 1
            admitted += 1
        else:
            throttled += 1
    return {"admitted": admitted, "throttled": throttled}


def monthly_cost(requests, api_type="rest"):
    """What the door itself charges, before Lambda runs.

    At a million requests a month the REST API is $3.50 and the
    HTTP API $1.00 - small numbers, but they scale linearly and
    they are pure overhead on top of the function cost from
    yesterday. Pick REST when you need usage plans, API keys,
    validation or caching; otherwise the cheaper door does the
    same routing job.
    """
    price = REST_PRICE_PER_MILLION if api_type == "rest" else HTTP_PRICE_PER_MILLION
    return requests / 1_000_000 * price


HANDLER_SOURCE = '''\
import json


def handler(event, context=None):
    # Proxy integration: the whole HTTP request arrives as this
    # event dict, and the return value must be a full HTTP
    # response - statusCode, headers, body as a string. Forget
    # the shape and API Gateway answers 502 even though the
    # function ran fine.
    method = event.get("httpMethod", "GET")
    item_id = (event.get("pathParameters") or {}).get("id")
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"method": method, "id": item_id}),
    }
'''


def _zip(filename, source):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(filename, source)
    return buf.getvalue()


def build_lab():
    """Create the API, its Lambda backend, key and stage in moto.

    What is not here: an actual HTTPS call through the invoke URL.
    moto fakes the control plane (create API, methods, deployment)
    but there is no real endpoint to curl, and Lambda invoke needs
    Docker besides. So the resources are created and read back
    through the API, and the README has the curl commands for a
    real account.
    """
    iam = boto3.client("iam", region_name=REGION)
    lam = boto3.client("lambda", region_name=REGION)
    apigw = boto3.client("apigateway", region_name=REGION)

    role = iam.create_role(
        RoleName="items-handler-exec",
        AssumeRolePolicyDocument=json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }],
        }),
    )["Role"]

    function = lam.create_function(
        FunctionName=FUNCTION,
        Runtime="python3.12",
        Role=role["Arn"],
        Handler="handler.handler",
        Code={"ZipFile": _zip("handler.py", HANDLER_SOURCE)},
        MemorySize=256,
        Timeout=10,
    )

    # REGIONAL endpoint: served from this region only. EDGE would
    # put CloudFront in front; PRIVATE would keep it inside a VPC.
    api = apigw.create_rest_api(
        name=API_NAME,
        description="Items API in front of a Lambda function",
        endpointConfiguration={"types": ["REGIONAL"]},
    )
    api_id = api["id"]
    root_id = apigw.get_resources(restApiId=api_id)["items"][0]["id"]

    items = apigw.create_resource(
        restApiId=api_id, parentId=root_id, pathPart="items"
    )
    item = apigw.create_resource(
        restApiId=api_id, parentId=items["id"], pathPart="{id}"
    )

    # The integration URI is how API Gateway names a Lambda
    # function: the invocations path under the function ARN. POST
    # here is the integration verb (how the gateway calls Lambda),
    # whatever verb the client used.
    integration_uri = (
        f"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/"
        f"{function['FunctionArn']}/invocations"
    )
    for resource_id, method in [(items["id"], "GET"), (items["id"], "POST"),
                                (item["id"], "GET")]:
        apigw.put_method(
            restApiId=api_id,
            resourceId=resource_id,
            httpMethod=method,
            authorizationType="NONE",
            apiKeyRequired=True,
        )
        apigw.put_integration(
            restApiId=api_id,
            resourceId=resource_id,
            httpMethod=method,
            type="AWS_PROXY",
            integrationHttpMethod="POST",
            uri=integration_uri,
        )

    # API Gateway is another service calling in, so - same as S3
    # yesterday - the function needs a resource policy. Scoped to
    # this API and stage, not to every API in the account.
    account_id = function["FunctionArn"].split(":")[4]
    lam.add_permission(
        FunctionName=FUNCTION,
        StatementId="allow-api-gateway",
        Action="lambda:InvokeFunction",
        Principal="apigateway.amazonaws.com",
        SourceArn=f"arn:aws:execute-api:{REGION}:{account_id}:{api_id}/prod/*/*",
    )

    # A deployment is a snapshot; the stage is the named pointer to
    # it (prod). Editing methods after deploying changes nothing
    # live until a new deployment - the classic "my change did not
    # take" trap. Stage throttle here is the account-level guard;
    # the usage plan below is per-client.
    deployment = apigw.create_deployment(restApiId=api_id, stageName="prod")
    apigw.update_stage(
        restApiId=api_id,
        stageName="prod",
        patchOperations=[
            {"op": "replace", "path": "/*/*/throttling/rateLimit", "value": "100"},
            {"op": "replace", "path": "/*/*/throttling/burstLimit", "value": "200"},
        ],
    )

    # Usage plan + API key: the per-client throttle and quota.
    # The key identifies the client (it is not real auth - anyone
    # holding it can call), the plan says 10 req/s steady, burst
    # 20, 10k calls a month. Past any of those: 429, function
    # never runs.
    plan = apigw.create_usage_plan(
        name="basic",
        apiStages=[{"apiId": api_id, "stage": "prod"}],
        throttle={"rateLimit": 10.0, "burstLimit": 20},
        quota={"limit": 10000, "period": "MONTH"},
    )
    key = apigw.create_api_key(name="partner-key", enabled=True)
    apigw.create_usage_plan_key(
        usagePlanId=plan["id"], keyId=key["id"], keyType="API_KEY"
    )

    resources = apigw.get_resources(restApiId=api_id)["items"]
    stage = apigw.get_stage(restApiId=api_id, stageName="prod")
    read_plan = apigw.get_usage_plan(usagePlanId=plan["id"])
    return {
        "api_id": api_id,
        "endpoint_type": api["endpointConfiguration"]["types"][0],
        "paths": sorted(r["path"] for r in resources),
        "methods": {
            r["path"]: sorted(r.get("resourceMethods", {}).keys())
            for r in resources if r.get("resourceMethods")
        },
        "deployment_id": deployment["id"],
        "stage": stage["stageName"],
        "stage_throttle": stage.get("methodSettings", {}).get("*/*", {}),
        "plan_throttle": read_plan["throttle"],
        "plan_quota": read_plan["quota"],
        "key_enabled": key["enabled"],
        "invoke_url": f"https://{api_id}.execute-api.{REGION}.amazonaws.com/prod/items",
        "policy": lam.get_policy(FunctionName=FUNCTION)["Policy"],
    }


if __name__ == "__main__":
    with mock_aws():
        result = build_lab()
    for key, value in result.items():
        print(f"{key}: {value}")
    print()
    routes = [("GET", "/items"), ("GET", "/items/{id}"),
              ("GET", "/items/featured"), ("ANY", "/{proxy+}")]
    print("GET /items/featured ->", match_route(routes, "GET", "/items/featured"))
    print("GET /items/42       ->", match_route(routes, "GET", "/items/42"))
    print("DELETE /items/42    ->", match_route(routes, "DELETE", "/items/42"))
    print("burst of 30 at t=0, rate 10/s burst 20 ->",
          throttle_admits(10, 20, [0] * 30))
