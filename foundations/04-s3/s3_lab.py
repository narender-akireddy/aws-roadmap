"""S3 lab: a bucket of keys, not a filesystem.

I already have an S3 bucket in my Terraform project - model
artifacts, with lifecycle rules tiering old objects down. What I had
not actually watched happen is versioning: overwrite a key, delete
it, and see what is really still in the bucket. That turns out to be
the whole mental model:

1. There are no folders. A key is one flat string like
   "logs/2026/12/app.log"; the slashes are just characters. Listing
   with a prefix and a delimiter fakes the folder view.
2. With versioning on, overwrite and delete do not destroy anything.
   An overwrite stacks a new version on top of the old one, and a
   delete just adds a delete marker as the newest version. A plain
   GET follows the newest version, so it 404s - but every older
   version is still there, still billed, and restorable by deleting
   the marker. That is the safety net and the surprise bill in one.

`storage_class_at()` pins the lifecycle tier-down the lab configures.
`visible_version_id()` is the "which version does a plain GET see"
rule in plain Python. `build_lab()` does the overwrite/delete/restore
dance in moto and reads everything back.

Run it:  python s3_lab.py
"""

import json
from urllib.parse import parse_qs, urlparse

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws

BUCKET = "narender-model-artifacts-lab"
MODEL_KEY = "models/model.bin"

# Deny anything that is not HTTPS. This is the one bucket policy I
# would put on every bucket on day one; it costs nothing and closes
# the plain-HTTP path completely.
TLS_ONLY_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "DenyInsecureTransport",
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": [
                f"arn:aws:s3:::{BUCKET}",
                f"arn:aws:s3:::{BUCKET}/*",
            ],
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        }
    ],
}


def storage_class_at(age_days):
    """Where a logs/ object sits at a given age, per the lab's rules.

    Standard for the first month while logs are hot, Standard-IA
    after 30 days, Glacier Flexible Retrieval after 90, gone at a
    year. Returns None once expired. Two catches worth remembering:
    IA bills a 30-day minimum and a per-GB retrieval fee, so tiering
    something I still read every week costs more, not less; and
    Glacier means a restore wait before the bytes come back, it is
    not just a cheaper Standard.
    """
    if age_days < 30:
        return "STANDARD"
    if age_days < 90:
        return "STANDARD_IA"
    if age_days < 365:
        return "GLACIER"
    return None


def visible_version_id(versions, delete_markers):
    """The version a plain GET (no VersionId) would return, or None.

    `versions` and `delete_markers` are the lists from
    list_object_versions for one key. The newest entry wins: if it
    is a delete marker the object looks deleted even though the
    bytes are all still there. That gap between "looks deleted" and
    "is deleted" is exactly what versioning is for.
    """
    for marker in delete_markers:
        if marker["IsLatest"]:
            return None
    for version in versions:
        if version["IsLatest"]:
            return version["VersionId"]
    return None


def presigned_seconds_left(url, now_epoch):
    """Seconds until a presigned URL stops working.

    A presigned URL is just a signed request with an expiry baked
    in - whoever holds the link can use it until that moment, no
    AWS credentials needed. That is the point (share one object for
    15 minutes without making the bucket public) and also the risk:
    the link is a bearer token, so keep the window short.
    """
    query = parse_qs(urlparse(url).query)
    return int(query["Expires"][0]) - now_epoch


def build_lab():
    """Create the bucket in moto, overwrite + delete + restore a model."""
    s3 = boto3.client("s3", region_name="us-east-1")

    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )
    # All four switches on. Public buckets are how data leaks happen;
    # this makes "accidentally public" something I have to do on
    # purpose, in two places.
    s3.put_public_access_block(
        Bucket=BUCKET,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=BUCKET,
        ServerSideEncryptionConfiguration={
            "Rules": [
                {
                    "ApplyServerSideEncryptionByDefault": {
                        "SSEAlgorithm": "AES256"
                    },
                    "BucketKeyEnabled": True,
                }
            ]
        },
    )
    # Logs tier down and expire; old versions of anything expire 30
    # days after they stop being current (otherwise versioning keeps
    # every overwrite forever); abandoned multipart uploads get
    # cleaned up after a week instead of billing quietly.
    s3.put_bucket_lifecycle_configuration(
        Bucket=BUCKET,
        LifecycleConfiguration={
            "Rules": [
                {
                    "ID": "logs-tier-down",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "logs/"},
                    "Transitions": [
                        {"Days": 30, "StorageClass": "STANDARD_IA"},
                        {"Days": 90, "StorageClass": "GLACIER"},
                    ],
                    "Expiration": {"Days": 365},
                    "NoncurrentVersionExpiration": {"NoncurrentDays": 30},
                    "AbortIncompleteMultipartUpload": {
                        "DaysAfterInitiation": 7
                    },
                }
            ]
        },
    )
    # Two uploads to the same key. The second does not replace the
    # first - it stacks on top of it.
    v1 = s3.put_object(
        Bucket=BUCKET, Key=MODEL_KEY, Body=b"v1-weights",
        Metadata={"training-run": "42"},
    )["VersionId"]
    v2 = s3.put_object(
        Bucket=BUCKET, Key=MODEL_KEY, Body=b"v2-weights-bigger"
    )["VersionId"]
    current = s3.get_object(Bucket=BUCKET, Key=MODEL_KEY)["Body"].read()

    # Delete. With versioning on this only adds a delete marker.
    delete = s3.delete_object(Bucket=BUCKET, Key=MODEL_KEY)
    try:
        s3.get_object(Bucket=BUCKET, Key=MODEL_KEY)
        error_after_delete = None
    except ClientError as err:
        error_after_delete = err.response["Error"]["Code"]
    listed = s3.list_object_versions(Bucket=BUCKET, Prefix=MODEL_KEY)
    versions = listed.get("Versions", [])
    markers = listed.get("DeleteMarkers", [])

    # Undo the delete by removing the marker itself. v2 is current
    # again, and v1 is still reachable by its version id.
    s3.delete_object(Bucket=BUCKET, Key=MODEL_KEY, VersionId=markers[0]["VersionId"])
    restored = s3.get_object(Bucket=BUCKET, Key=MODEL_KEY)["Body"].read()
    old_version = s3.get_object(
        Bucket=BUCKET, Key=MODEL_KEY, VersionId=v1
    )["Body"].read()

    # "Folders": two keys under logs/, listed the way a console
    # would show them - one file at this level, one common prefix.
    s3.put_object(Bucket=BUCKET, Key="logs/readme.txt", Body=b"start here")
    s3.put_object(Bucket=BUCKET, Key="logs/2026/12/app.log", Body=b"log line")
    listing = s3.list_objects_v2(Bucket=BUCKET, Prefix="logs/", Delimiter="/")

    # Share the model for 15 minutes without touching bucket policy.
    presigned_url = s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": BUCKET, "Key": MODEL_KEY},
        ExpiresIn=900,
    )

    # TLS-only policy goes on last here, only because moto serves
    # requests over plain HTTP internally - put it on first and it
    # quite correctly denies the lab's own uploads with a 403. In a
    # real account boto3 talks HTTPS, so this goes on at creation.
    s3.put_bucket_policy(Bucket=BUCKET, Policy=json.dumps(TLS_ONLY_POLICY))

    return {
        "bucket": BUCKET,
        "v1": v1,
        "v2": v2,
        "current_after_overwrite": current,
        "delete_marker": delete.get("DeleteMarker", False),
        "error_after_delete": error_after_delete,
        "versions_after_delete": versions,
        "markers_after_delete": markers,
        "restored": restored,
        "old_version": old_version,
        "listing_keys": [obj["Key"] for obj in listing.get("Contents", [])],
        "listing_prefixes": [
            p["Prefix"] for p in listing.get("CommonPrefixes", [])
        ],
        "presigned_url": presigned_url,
        "public_access_block": s3.get_public_access_block(Bucket=BUCKET)[
            "PublicAccessBlockConfiguration"
        ],
        "encryption": s3.get_bucket_encryption(Bucket=BUCKET)[
            "ServerSideEncryptionConfiguration"
        ]["Rules"][0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"],
        "lifecycle": s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)[
            "Rules"
        ][0],
        "policy": json.loads(
            s3.get_bucket_policy(Bucket=BUCKET)["Policy"]
        ),
    }


def main():
    with mock_aws():
        lab = build_lab()
        print(f"bucket {lab['bucket']}: versioning on, public access blocked, "
              f"{lab['encryption']} encryption")
        print(f"overwrite: GET returns {lab['current_after_overwrite']!r} "
              f"(v1 is still stored underneath)")
        print(f"delete:    marker added = {lab['delete_marker']}, "
              f"plain GET -> {lab['error_after_delete']}, "
              f"but {len(lab['versions_after_delete'])} versions remain")
        print(f"restore:   marker removed, GET returns {lab['restored']!r}; "
              f"v1 by version id -> {lab['old_version']!r}")
        print(f"logs/ listing: files={lab['listing_keys']} "
              f"prefixes={lab['listing_prefixes']}")
        print()
        for age in (0, 29, 30, 89, 90, 364, 365):
            print(f"  log age {age:>3} days -> {storage_class_at(age)}")


if __name__ == "__main__":
    main()
