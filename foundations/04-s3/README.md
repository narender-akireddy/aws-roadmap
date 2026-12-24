# S3 - a bucket of keys, not a filesystem

S3 looks like folders full of files, and that picture is wrong in
the one way that matters. A bucket holds objects, each object is
bytes plus metadata under one flat key string -
`logs/2026/12/app.log` is a single name, the slashes are just
characters in it. Listing with a prefix and a delimiter fakes the
folder view the console shows.

I already run an S3 bucket in my
[aws-ai-infrastructure-terraform](https://github.com/narendarcareer-netizen/aws-ai-infrastructure-terraform)
project, model artifacts with lifecycle rules on it. What I had
never watched happen is versioning, so that is this lab: overwrite
a model file, delete it, and see what is actually still in the
bucket.

## The idea that matters: delete does not delete

With versioning on, an overwrite does not replace anything. The
new upload stacks on top as the latest version and the old bytes
stay underneath, reachable by version id. A delete is even less
destructive - it only adds a delete marker as the newest version.
A plain GET follows the newest version, hits the marker, and
returns NoSuchKey, so the object *looks* gone. Both versions are
still there. Removing the marker brings the object back exactly as
it was, which the lab does.

That is the safety net (an accidental overwrite or delete is
undoable) and the trap (you pay storage for every version you have
ever written, including the 40 GB model you overwrote six times)
in the same feature. The fix for the trap is in the lifecycle
rule: noncurrent versions expire 30 days after they stop being
current. Versioning without that rule is a bill that only grows.

## The rest of the bucket setup

- **Block Public Access, all four switches.** Public buckets are
  how data leaks happen. This makes going public something I have
  to do deliberately, in two places, instead of by one misclick.
- **Default encryption (SSE-S3, AES256).** Every object encrypted
  at rest without me remembering per upload.
- **A TLS-only bucket policy** - deny `s3:*` when
  `aws:SecureTransport` is false. One policy, closes the plain
  HTTP path entirely.
- **Lifecycle for `logs/`**: Standard for 30 days, Standard-IA to
  90, Glacier Flexible Retrieval to 365, then expired. Plus
  aborting incomplete multipart uploads after 7 days, because an
  abandoned upload bills for its parts quietly. IA has a 30-day
  minimum and a retrieval fee, so tiering logs I still read weekly
  would cost more, not less - the schedule assumes logs go cold.
- **Presigned URL** for the model file, 15 minutes. Whoever holds
  the link can download that one object until it expires, no AWS
  credentials and no public bucket. It is a bearer token, so the
  window stays short.

## The lab

`s3_lab.py` has three plain-Python pieces and the moto build:

- `storage_class_at(age_days)` - where a log object sits at a
  given age under the lifecycle rule above.
- `visible_version_id(versions, delete_markers)` - which version a
  plain GET sees; a latest delete marker means it sees nothing.
- `presigned_seconds_left(url, now)` - the expiry baked into a
  presigned link.
- `build_lab()` - bucket with versioning, public-access block,
  encryption and lifecycle; upload model v1, overwrite with v2,
  delete (marker), confirm GET fails while 2 versions remain,
  remove the marker to restore, fetch v1 by version id, list
  `logs/` with a delimiter, and mint the presigned URL.

```
$ python s3_lab.py
bucket narender-model-artifacts-lab: versioning on, public access blocked, AES256 encryption
overwrite: GET returns b'v2-weights-bigger' (v1 is still stored underneath)
delete:    marker added = True, plain GET -> NoSuchKey, but 2 versions remain
restore:   marker removed, GET returns b'v2-weights-bigger'; v1 by version id -> b'v1-weights'
logs/ listing: files=['logs/readme.txt'] prefixes=['logs/2026/']

  log age   0 days -> STANDARD
  log age  29 days -> STANDARD
  log age  30 days -> STANDARD_IA
  log age  89 days -> STANDARD_IA
  log age  90 days -> GLACIER
  log age 364 days -> GLACIER
  log age 365 days -> None
```

One moto quirk worth knowing: moto serves requests over plain HTTP
internally, so the TLS-only policy has to go on *after* the uploads
in the lab - put it on first and it correctly denies my own
PutObject with a 403. In a real account boto3 talks HTTPS and the
policy goes on at bucket creation.

## Run it

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python s3_lab.py
.venv/bin/python -m pytest -q
```

## What was not run

moto fakes the S3 API, so no object was stored anywhere real,
nothing tiered down (lifecycle transitions take real days), and
the presigned URL was never fetched over HTTP. In a real account
the same shape is:

```
aws s3api create-bucket --bucket <globally-unique-name>
aws s3api put-bucket-versioning --bucket <name> \
  --versioning-configuration Status=Enabled
aws s3api put-public-access-block --bucket <name> \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3 cp model.bin s3://<name>/models/model.bin
aws s3api list-object-versions --bucket <name> --prefix models/
aws s3 presign s3://<name>/models/model.bin --expires-in 900
```

Bucket names are global across all of AWS, so the lab name would
need changing. S3 itself is cheap - about $0.023/GB-month for
Standard in us-east-1 - which is exactly why versioning bills
sneak up: nobody notices until the bucket holds every version of
everything. What moto cannot show: a lifecycle transition actually
happening, Glacier restore waits, or a presigned URL working in a
browser. Those need the real account and real time.
