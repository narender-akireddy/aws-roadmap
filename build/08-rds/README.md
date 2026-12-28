# Day 8 - RDS

Every database I have worked against so far was somebody else's
problem below the connection string - at work it is an Oracle or
Postgres the platform team runs, and my job starts at the schema.
RDS moves that line. AWS owns the host, the patching, the backups
and the failover plumbing; I still own the schema, the queries,
the indexes, and the connections. The knobs I used to file a
ticket for are now fields on an API call.

The thing I had muddled before this pass: Multi-AZ and read
replicas both keep a second copy of the data, and they buy
completely different things. Multi-AZ is a synchronous standby in
another availability zone. If the primary dies, the standby takes
over and the endpoint DNS flips to it - my app reconnects and
carries on. But the standby serves no reads at all, so Multi-AZ
adds zero read capacity. A read replica is the opposite: it
serves reads, asynchronously, so it lags the primary by however
far replication is behind, and promoting one to primary is a
manual act, not a failover. Availability is Multi-AZ, read scale
is replicas, and wanting both means paying for both. The lab runs
both so the difference is concrete: primary + standby + one
reader is three copies of the data, and the cost helper shows
what that does to the bill (a db.t3.small with 20 GB goes from
about $27/month single-AZ to about $81 with Multi-AZ and a
replica).

## What the lab builds

A Postgres 16 instance, `app-db`, wired the way I would want it
in a real account:

- Private subnets in two AZs in a DB subnet group. Two AZs are
  required even for a single-AZ instance, which is what leaves
  room to turn on Multi-AZ later without rebuilding the network.
  `PubliclyAccessible` is off, so there is no route in from the
  internet at all, and the security group accepts 5432 only from
  the app tier's security group - no CIDR ranges.
- Multi-AZ on, storage encrypted, deletion protection on (a stray
  console click should not be able to drop the database), gp3
  storage at 20 GB with autoscaling allowed up to 100 GB. Storage
  only ever grows; shrinking means restoring to a new instance,
  so the ceiling is a cost guardrail.
- Automated backups kept 7 days, taken 03:00-04:00 UTC, with the
  maintenance window Sunday 04:30. Seven days of retention is
  also the point-in-time restore window: I can restore to any
  moment in that week, except the last ~5 minutes, because
  transaction logs upload in batches. Retention 0 does not mean
  keep forever, it means backups off.
- A parameter group with `log_min_duration_statement=500`, so
  queries slower than half a second land in the log. That one is
  dynamic and applies immediately. `shared_buffers` in the same
  group is static - it sits at pending-reboot until the instance
  restarts. Setting a static parameter and walking away is how a
  config change silently does nothing until the next maintenance
  window.
- A manual snapshot, `app-db-before-migration`, and a restore
  from it. Two things worth remembering: manual snapshots do not
  expire with the retention window (they bill by the GB until
  deleted - the forgotten pre-migration snapshot is a classic
  slow leak), and restore never rewinds the original in place.
  It builds a new instance, and cutover is changing the endpoint
  in the app.

The helpers in `rds_lab.py` pin the arithmetic the console hides.
`max_connections` comes from instance RAM - a db.t3.small allows
about 225, a db.t3.micro about 112 - so small instances run out
of connections long before CPU. `connection_budget` checks pool
math against that limit: 4 app pods with a Hikari pool of 20 is
80 connections and fine; the same config autoscaled to 12 pods
wants 240 and the database starts refusing connections at exactly
the moment traffic peaks. Yesterday's Lambda burst of 200, one
connection each, leaves 22 to spare on this instance. That is the
problem RDS Proxy exists for - it pools on the AWS side so app
instances can scale without each holding its own pool open.

Where this meets my existing work: the Java services I build talk
to databases through connection pools exactly like the ones in
the budget helper, and my Terraform project already has the VPC
this database would sit in - it just has no database in it yet.
I have not run RDS in production; this is the first time I have
wired one up end to end.

## Run it

```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python rds_lab.py
.venv/bin/python -m pytest -q
```

The master password defaults to a lab-only string; set
`RDS_LAB_PASSWORD` to override. In a real account it belongs in
Secrets Manager with rotation, never in code.

## What was not run

Everything runs against moto, which fakes the RDS control plane:
the subnet group, parameter group, instance, snapshot, replica
and restore are created and read back through the API. No
Postgres actually starts, so there is no `psql` session, no real
failover to watch, no replication lag to measure, and the
connection limits are arithmetic, not observed refusals. Those
need a real account.

To try it for real (the free tier covers a db.t3.micro single-AZ
for 12 months, 20 GB storage - Multi-AZ and the replica are not
free, so drop them for a first run):

```
aws rds create-db-subnet-group --db-subnet-group-name app-db-subnets \
  --db-subnet-group-description "private subnets, two AZs" \
  --subnet-ids <private-a> <private-b>
aws rds create-db-instance --db-instance-identifier app-db \
  --db-instance-class db.t3.micro --engine postgres \
  --master-username appadmin --master-user-password <from-secrets-manager> \
  --allocated-storage 20 --max-allocated-storage 100 \
  --backup-retention-period 7 --no-publicly-accessible \
  --storage-encrypted --deletion-protection \
  --db-subnet-group-name app-db-subnets \
  --vpc-security-group-ids <db-sg>
# from an EC2 instance or pod inside the VPC:
psql "host=<endpoint> port=5432 dbname=postgres user=appadmin"
# then, to feel the failover:
aws rds reboot-db-instance --db-instance-identifier app-db \
  --force-failover
```

That last command is the lesson Multi-AZ exists for: the endpoint
stays the same, the IP behind it changes, and the app only
notices a dropped connection and a reconnect. Compare that with
promoting a read replica by hand, which is a different afternoon
entirely.
