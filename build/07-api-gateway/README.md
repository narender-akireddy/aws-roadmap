# Day 7 - API Gateway

Yesterday's Lambda has no front door. Nothing outside AWS can call
it over HTTPS until something sits in front, takes the request,
decides where it goes, and hands it over. That something is API
Gateway, and the mental shift for me is that it is not a controller
in the Spring sense. No code of mine runs per request. Routing,
API keys, throttling and CORS are configuration AWS enforces before
my function wakes up.

That cuts both ways. The good side: a flood of requests gets
throttled at the door and my Lambda (and whatever database sits
behind it) never sees it. The confusing side: a request can fail
with 403 or 429 while my function logs show nothing at all, because
the error happened before invocation. Empty logs plus a client
error means look at the gateway first.

## What the lab builds

A regional REST API, `items-api`, in front of a small Lambda:

- `/items` with GET and POST, `/items/{id}` with GET, all wired to
  the function with Lambda proxy integration - the whole HTTP
  request arrives as one event dict, and the function must return
  a full response (`statusCode`, headers, body as a string). Get
  that shape wrong and the gateway answers 502 even though the
  function ran fine.
- A resource policy on the function letting only this API's prod
  stage invoke it. Same pattern as the S3 trigger yesterday:
  another service calling in needs permission, scoped tight.
- A `prod` stage with its own throttle (100 req/s, burst 200).
  A deployment is a snapshot and the stage points at it, so
  editing a method changes nothing live until I deploy again -
  the classic "my change did not take" trap.
- An API key on a usage plan: 10 req/s steady, burst 20, 10,000
  calls a month for that client. The key identifies the client;
  it is not real authentication, anyone holding it can call. Real
  auth is a Lambda or JWT authorizer, which I skipped here.

The helpers in `apigw_lab.py` pin the behaviour the config only
implies. Route matching: an exact segment beats a parameter
(`/items/featured` over `/items/{id}`), a parameter beats the
greedy `{proxy+}` catch-all, and a verb with no route does not
fall through to another verb. Throttling is a token bucket -
tokens refill at the steady rate, the bucket holds the burst, so
a quiet API absorbs a spike and sustained over-rate traffic gets
429s. And the cost helper: a million requests is $3.50 on a REST
API, $1.00 on an HTTP API. HTTP APIs are the cheaper, simpler door
(no usage plans or API keys); REST is what you pick when you need
those knobs, validation, or caching.

Where this meets my existing work: my inference service on EKS
sits behind a Kubernetes ingress, which does the same front-door
job with YAML instead of AWS config. API Gateway is that layer as
a managed service, paired with Lambda instead of pods. I have not
run it in production - this is the first time I have wired one up.

## Run it

```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python apigw_lab.py
.venv/bin/python -m pytest -q
```

Note the `moto[apigateway]` extra in requirements.txt - plain moto
does not pull in the OpenAPI validator the API Gateway mock needs,
and the import fails without it.

## What was not run

Everything runs against moto, which fakes the AWS control plane:
the API, resources, methods, integrations, deployment, stage,
usage plan and key are created and read back through the API.
There is no real invoke URL to curl, and Lambda invoke needs
Docker, which this machine does not have - so no request has
actually travelled through the door. Real 403/429 behaviour,
authorizers, and CloudWatch access logs need a real account.

To try it for real (free tier covers a million REST API calls a
month for the first year):

```
aws apigateway create-rest-api --name items-api \
  --endpoint-configuration types=REGIONAL
# create /items resource, GET method with --api-key-required,
# AWS_PROXY integration to the Lambda ARN, then:
aws apigateway create-deployment --rest-api-id <id> --stage-name prod
aws apigateway create-api-key --name partner-key --enabled
curl -H "x-api-key: <key>" \
  https://<id>.execute-api.us-east-1.amazonaws.com/prod/items
curl https://<id>.execute-api.us-east-1.amazonaws.com/prod/items
# second call: 403, and the Lambda logs stay empty
```

That second curl is the lesson. Then hammer it past 10 req/s with
the key attached and watch the 429s arrive while the function
stays calm.
