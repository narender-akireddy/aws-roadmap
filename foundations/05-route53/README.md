# Route 53 - DNS that makes decisions, on a cache's schedule

Every earlier day ended with something that has an address: an EC2
instance, an S3 bucket, the load balancer in front of EKS in my
Terraform project. Route 53 is how a name finds that address, and
it is not the plain lookup table I pictured. A name can hold
several records, a routing policy picks among them on each query,
and every answer is cached by resolvers for its TTL. The decision
is smart; the delivery is on a cache's schedule.

## The idea that matters: the change is not the cutover

When I change a record, nothing moves instantly. Resolvers that
already cached the old answer keep serving it until the TTL runs
out - a 300-second TTL means up to five minutes of clients still
going to the old address after I "made the change", and some
resolvers are sloppy about honoring TTLs at all. That one fact
drives the settings in this lab: TTL 60 on anything I might fail
over or shift traffic on, and the standard migration move of
lowering the TTL a day *before* the cutover, waiting for the old
long-TTL caches to drain, then changing the record.

It also explains canary behavior. Shifting api from 90/10 to
50/50 does not flip half the traffic at once; it flips as caches
expire. And the 90/10 split itself is statistical - about 90% of
queries over time, skewed by whichever answer each resolver
happened to cache. Weighted routing is a traffic dial, not an
exact splitter.

## The records in the lab

- **Apex alias.** example.com itself cannot be a CNAME - the apex
  already holds the zone's NS and SOA records, and a CNAME cannot
  sit next to other records. An alias record is AWS's workaround:
  it points at a load balancer (or CloudFront, or an S3 website),
  is legal at the apex, follows the target if its IPs change, and
  queries to it are free. It has no TTL of its own; it inherits
  the target's. `EvaluateTargetHealth` lets Route 53 stop
  returning it when the load balancer reports no healthy targets.
- **Weighted, api blue/green.** Two A records, same name, weights
  90/10, then UPSERTed to 50/50 once the canary looks fine.
  Weight 0 drains a version without deleting it. Odd edge worth
  knowing: if every weight is 0, Route 53 splits evenly instead
  of returning nothing.
- **Failover, app primary/secondary.** The primary carries a
  health check - HTTPS GET /health every 30 seconds, unhealthy
  after 3 failures, so roughly 90 seconds to detect. While it
  passes, queries get the primary; when it fails, the secondary.
  If both are unhealthy, Route 53 returns the primary anyway: a
  name resolving to a sick server beats a name that does not
  resolve.
- **www CNAME to api.** Fine on a subdomain, which is exactly
  where CNAMEs belong.
- **Private zone, internal.example.com.** Tied to the VPC from
  day 2, so `db.internal.example.com` resolves only inside that
  network. Same name could exist publicly with a different
  answer - split-horizon DNS, and a classic source of "works on
  my machine" confusion when it is set up by accident.

## The lab

`route53_lab.py` has the routing decisions in plain Python plus
the moto build:

- `pick_weighted(records, roll)` - which record a weighted query
  returns, including the weight-0 and all-zeros edges.
- `pick_failover(primary_healthy, secondary_healthy)` - primary,
  secondary, and the both-unhealthy case.
- `can_use_cname(name, zone)` - False at the apex.
- `seconds_stale(ttl, cached_seconds_before_change)` - how long
  a resolver keeps serving the old answer.
- `build_lab()` - public zone with the alias, weighted pair
  (shifted 90/10 to 50/50), failover pair with health check, www
  CNAME; private zone on a fresh VPC with a db record. Reads
  everything back.

```
$ python route53_lab.py
zone example.com: 4 nameservers, apex alias -> inference-alb-123456789.us-east-1.elb.amazonaws.com
api.example.com weighted after canary shift: {'blue': 50, 'green': 50}
app.example.com failover primary health check: True
www.example.com CNAME -> api.example.com
internal.example.com private zone on VPC: True

weighted rolls out of 100 (blue 90 / green 10):
  roll  0 -> blue
  roll 45 -> blue
  roll 89 -> blue
  roll 90 -> green
  roll 99 -> green
...
```

## Run it

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python route53_lab.py
.venv/bin/python -m pytest -q
```

## What was not run

moto fakes the Route 53 API, so no zone was delegated, no query
was ever answered, and the health check never probed anything -
moto reports it healthy on faith. The load balancer the alias
points at does not exist; the alias target zone id
(`Z35SXDOTRQ7X7K`, ALBs in us-east-1) is the real published one,
the DNS name is made up. In a real account the same shape is:

```
aws route53 create-hosted-zone --name example.com \
  --caller-reference $(date +%s)
# point the registrar's NS records at the four nameservers returned
aws route53 change-resource-record-sets --hosted-zone-id <id> \
  --change-batch file://records.json
aws route53 create-health-check --caller-reference $(date +%s) \
  --health-check-config Type=HTTPS,FullyQualifiedDomainName=app.example.com,Port=443,ResourcePath=/health,RequestInterval=30,FailureThreshold=3
dig api.example.com    # run it a few times, watch the answer vary
```

A hosted zone is $0.50/month plus $0.40 per million queries;
alias queries to AWS targets are free, health checks are
$0.50/month each. What moto cannot show: real resolver caching,
propagation, or a health check actually failing over. Those need
a real domain, real traffic, and breaking something on purpose.
