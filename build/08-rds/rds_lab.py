"""RDS lab: managed Postgres, and the two copies that are not the same.

RDS is Postgres where AWS owns the host: provisioning, patching,
backups, storage, and failover plumbing. I still own the schema,
the queries, the indexes, and - the part that bites - the
connections. Coming from Spring services against a database someone
else ran, the shift is that the knobs I used to ask a DBA for are
now API fields: Multi-AZ, backup retention, parameter group,
storage autoscaling.

The confusion this lab pins down: Multi-AZ and read replicas both
keep a second copy of the data, and they buy completely different
things. Multi-AZ is a synchronous standby in another AZ that takes
over automatically when the primary dies - it serves no reads, so
it adds zero read capacity. A read replica is asynchronous, serves
reads, and lags behind the primary by however much replication is
behind; promoting one is a manual act, not a failover. Availability
is Multi-AZ, read scale is replicas, and wanting both means paying
for both.

The helpers do the arithmetic the console does not show: how many
connections an instance class actually allows (it scales with RAM,
so a small instance runs out fast - yesterday's Lambda burst of 200
would nearly drain a db.t3.small), whether a point-in-time restore
target is inside the backup window, when storage autoscaling
fires, and what Multi-AZ does to the monthly bill.

`build_lab()` creates the real thing in moto: private subnets in
two AZs, a security group that only accepts 5432 from the app
tier, a parameter group with slow-query logging turned on, a
Multi-AZ Postgres with 7 days of automated backups, a manual
snapshot, a read replica, and a restore from that snapshot -
which lands as a brand-new instance, because RDS restore never
rewinds the original in place.

Run it:  python rds_lab.py
"""

import os
from datetime import datetime, timedelta, timezone

import boto3

REGION = "us-east-1"
DB_ID = "app-db"
READER_ID = "app-db-reader"
RESTORED_ID = "app-db-restored"
SNAPSHOT_ID = "app-db-before-migration"
PARAM_GROUP = "app-postgres16"
SUBNET_GROUP = "app-db-subnets"

# On-demand hourly prices, us-east-1, single-AZ, plus gp3 storage
# per GB-month. Approximate and they drift - the shape is the point:
# Multi-AZ roughly doubles instance and storage, a replica is
# another whole instance.
HOURLY = {
    "db.t3.micro": 0.017,
    "db.t3.small": 0.034,
    "db.t3.medium": 0.068,
    "db.m6g.large": 0.171,
}
GP3_PER_GB_MONTH = 0.115
HOURS_PER_MONTH = 730

# Postgres parameters split into dynamic (apply now, no restart)
# and static (pending-reboot). Guessing wrong is how a config
# change silently does nothing until the next maintenance window.
DYNAMIC_PARAMS = {"log_min_duration_statement", "work_mem",
                  "statement_timeout", "idle_in_transaction_session_timeout"}
STATIC_PARAMS = {"shared_buffers", "max_connections", "wal_level"}


def max_connections(memory_gb):
    """Postgres max_connections default for an RDS instance class.

    The default parameter group sets it from instance RAM:
    LEAST(memory_bytes / 9531392, 5000). So a db.t3.small (2 GB)
    allows about 225 connections and a db.t3.micro (1 GB) about
    112 - before Postgres reserves a few for superusers. Small
    instances run out of connections long before they run out of
    CPU, which is why pool sizing is an RDS conversation, not just
    an app conversation.
    """
    return min(int(memory_gb * 1024 ** 3 / 9531392), 5000)


def connection_budget(app_instances, pool_per_instance, memory_gb,
                      reserved=3):
    """Do the app's connection pools fit inside the instance limit?

    `reserved` covers the superuser connections Postgres holds back.
    The failure mode this catches: four Spring pods with a Hikari
    pool of 20 is 80 connections, fine on a t3.small; autoscale to
    twelve pods and the same config wants 240 against a limit of
    ~225, and the database starts refusing connections at exactly
    the moment traffic is highest. RDS Proxy exists for this -
    it pools on the AWS side so the app can scale without each
    instance holding its own pool open.
    """
    wanted = app_instances * pool_per_instance
    limit = max_connections(memory_gb) - reserved
    return {
        "wanted": wanted,
        "limit": limit,
        "fits": wanted <= limit,
        "headroom": limit - wanted,
    }


def pitr_verdict(target, now, retention_days):
    """Can I restore to `target` with automated backups?

    Point-in-time restore replays transaction logs on top of the
    daily snapshot, so any moment inside the retention window is
    reachable - except the last few minutes, because logs upload
    to S3 in batches and the newest restorable time trails real
    time by about 5 minutes. Retention 0 turns automated backups
    off entirely, and with them point-in-time restore.
    """
    if retention_days <= 0:
        return "no automated backups - point-in-time restore is off"
    if target > now:
        return "in the future"
    if target > now - timedelta(minutes=5):
        return "too recent - transaction logs have not uploaded yet"
    if target < now - timedelta(days=retention_days):
        return "older than the backup retention window"
    return "restorable"


def what_it_buys(feature):
    """Multi-AZ vs read replica: same second copy, different job."""
    table = {
        "multi-az": {
            "copy": "synchronous standby in another AZ",
            "serves_reads": False,
            "automatic_failover": True,
            "replication_lag": "none - writes commit on both",
        },
        "read-replica": {
            "copy": "asynchronous replica, same or another region",
            "serves_reads": True,
            "automatic_failover": False,
            "replication_lag": "seconds to minutes under write load",
        },
    }
    if feature not in table:
        raise ValueError(f"unknown feature: {feature}")
    return table[feature]


def next_storage_gb(current_gb, max_gb, free_pct, hours_since_last_scale):
    """Storage autoscaling: the new size, or None to stay put.

    RDS grows storage when free space drops under 10% of allocated
    and at least 6 hours have passed since the last modification.
    Each step adds the greater of 10 GiB or 10% of current size,
    capped at the ceiling I set. It only ever grows - shrinking
    means restoring to a new instance - so the ceiling is a cost
    guardrail, not a target.
    """
    if free_pct >= 10 or hours_since_last_scale < 6:
        return None
    if current_gb >= max_gb:
        return None
    step = max(10, round(current_gb * 0.10))
    return min(current_gb + step, max_gb)


def apply_method(parameter):
    """immediate for dynamic parameters, pending-reboot for static."""
    if parameter in DYNAMIC_PARAMS:
        return "immediate"
    if parameter in STATIC_PARAMS:
        return "pending-reboot"
    raise ValueError(f"unknown parameter: {parameter} - check the docs")


def monthly_cost(instance_class, storage_gb, multi_az=False, replicas=0):
    """Rough monthly bill: instance(s) + gp3 storage.

    Multi-AZ doubles both lines because the standby is a full
    second instance with its own storage. Each read replica adds
    another instance and its own storage. Backup storage up to the
    size of the database is included; manual snapshots bill by the
    GB until deleted, which is how a forgotten pre-migration
    snapshot quietly rents space forever.
    """
    if instance_class not in HOURLY:
        raise ValueError(f"no price on file for {instance_class}")
    copies = 1 + replicas + (1 if multi_az else 0)
    instance = HOURLY[instance_class] * HOURS_PER_MONTH * copies
    storage = GP3_PER_GB_MONTH * storage_gb * copies
    return round(instance + storage, 2)


def build_lab():
    """Create the database and everything around it. Caller wraps
    this in mock_aws() locally; against real AWS the same calls
    work with real credentials and a real password from Secrets
    Manager instead of the lab default."""
    ec2 = boto3.client("ec2", region_name=REGION)
    rds = boto3.client("rds", region_name=REGION)

    vpc_id = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnets = []
    for az, cidr in (("us-east-1a", "10.0.1.0/24"),
                     ("us-east-1b", "10.0.2.0/24")):
        subnets.append(ec2.create_subnet(
            VpcId=vpc_id, CidrBlock=cidr, AvailabilityZone=az,
        )["Subnet"]["SubnetId"])

    # The database accepts 5432 only from the app tier's group -
    # never a CIDR, never 0.0.0.0/0. PubliclyAccessible stays off,
    # so there is no route in from the internet at all.
    app_sg = ec2.create_security_group(
        GroupName="app-sg", Description="app tier", VpcId=vpc_id,
    )["GroupId"]
    db_sg = ec2.create_security_group(
        GroupName="db-sg", Description="postgres from app tier only",
        VpcId=vpc_id,
    )["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=db_sg,
        IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432,
            "UserIdGroupPairs": [{"GroupId": app_sg}],
        }],
    )

    # A subnet group needs subnets in at least two AZs even for a
    # single-AZ instance - that is what leaves room for Multi-AZ
    # and replicas later without rebuilding the network.
    rds.create_db_subnet_group(
        DBSubnetGroupName=SUBNET_GROUP,
        DBSubnetGroupDescription="private subnets, two AZs",
        SubnetIds=subnets,
    )

    rds.create_db_parameter_group(
        DBParameterGroupName=PARAM_GROUP,
        DBParameterGroupFamily="postgres16",
        Description="app postgres settings",
    )
    rds.modify_db_parameter_group(
        DBParameterGroupName=PARAM_GROUP,
        Parameters=[
            # Log anything slower than 500ms - dynamic, applies now.
            {"ParameterName": "log_min_duration_statement",
             "ParameterValue": "500", "ApplyMethod": "immediate"},
            # Static: sits pending-reboot until the instance restarts.
            {"ParameterName": "shared_buffers",
             "ParameterValue": "{DBInstanceClassMemory/32768}",
             "ApplyMethod": "pending-reboot"},
        ],
    )

    password = os.environ.get("RDS_LAB_PASSWORD", "lab-only-change-me-123")
    rds.create_db_instance(
        DBInstanceIdentifier=DB_ID,
        DBInstanceClass="db.t3.small",
        Engine="postgres",
        EngineVersion="16.4",
        MasterUsername="appadmin",
        MasterUserPassword=password,
        AllocatedStorage=20,
        MaxAllocatedStorage=100,  # autoscaling ceiling
        StorageType="gp3",
        MultiAZ=True,
        BackupRetentionPeriod=7,
        PreferredBackupWindow="03:00-04:00",
        PreferredMaintenanceWindow="sun:04:30-sun:05:30",
        DBSubnetGroupName=SUBNET_GROUP,
        VpcSecurityGroupIds=[db_sg],
        DBParameterGroupName=PARAM_GROUP,
        PubliclyAccessible=False,
        StorageEncrypted=True,
        DeletionProtection=True,
        CopyTagsToSnapshot=True,
        Tags=[{"Key": "app", "Value": "items"}],
    )

    # Manual snapshot before a migration. Unlike automated backups
    # it does not expire with the retention window - it lives until
    # someone deletes it, and bills the whole time.
    rds.create_db_snapshot(
        DBSnapshotIdentifier=SNAPSHOT_ID, DBInstanceIdentifier=DB_ID,
    )

    # The read copy. Separate endpoint, app decides which queries
    # can tolerate lag and routes those here.
    rds.create_db_instance_read_replica(
        DBInstanceIdentifier=READER_ID,
        SourceDBInstanceIdentifier=DB_ID,
        DBInstanceClass="db.t3.small",
        PubliclyAccessible=False,
    )

    # Restore never rewinds in place: it builds a new instance from
    # the snapshot, and cutover is an endpoint change in the app.
    rds.restore_db_instance_from_db_snapshot(
        DBInstanceIdentifier=RESTORED_ID,
        DBSnapshotIdentifier=SNAPSHOT_ID,
        DBInstanceClass="db.t3.small",
        PubliclyAccessible=False,
        MultiAZ=False,
    )

    primary = rds.describe_db_instances(
        DBInstanceIdentifier=DB_ID)["DBInstances"][0]
    reader = rds.describe_db_instances(
        DBInstanceIdentifier=READER_ID)["DBInstances"][0]
    restored = rds.describe_db_instances(
        DBInstanceIdentifier=RESTORED_ID)["DBInstances"][0]
    snapshot = rds.describe_db_snapshots(
        DBSnapshotIdentifier=SNAPSHOT_ID)["DBSnapshots"][0]
    params = {
        p["ParameterName"]: p
        for p in rds.describe_db_parameters(
            DBParameterGroupName=PARAM_GROUP)["Parameters"]
        if p["ParameterName"] in ("log_min_duration_statement",
                                  "shared_buffers")
    }
    sg_rules = ec2.describe_security_groups(
        GroupIds=[db_sg])["SecurityGroups"][0]["IpPermissions"]

    return {
        "primary": primary["DBInstanceIdentifier"],
        "engine": f"{primary['Engine']} {primary.get('EngineVersion')}",
        "endpoint": primary["Endpoint"]["Address"],
        "port": primary["Endpoint"]["Port"],
        "multi_az": primary["MultiAZ"],
        "backup_retention_days": primary["BackupRetentionPeriod"],
        "publicly_accessible": primary["PubliclyAccessible"],
        "storage_encrypted": primary["StorageEncrypted"],
        "deletion_protection": primary["DeletionProtection"],
        "storage_gb": primary["AllocatedStorage"],
        "storage_ceiling_gb": primary["MaxAllocatedStorage"],
        "reader": reader["DBInstanceIdentifier"],
        "reader_source": reader.get("ReadReplicaSourceDBInstanceIdentifier"),
        "primary_replicas": primary.get("ReadReplicaDBInstanceIdentifiers"),
        "snapshot": snapshot["DBSnapshotIdentifier"],
        "snapshot_type": snapshot.get("SnapshotType"),
        "restored": restored["DBInstanceIdentifier"],
        "params": {name: (p["ParameterValue"], p["ApplyMethod"])
                   for name, p in params.items()},
        "db_ingress": sg_rules,
    }


if __name__ == "__main__":
    from moto import mock_aws

    with mock_aws():
        result = build_lab()
    for key, value in result.items():
        print(f"{key}: {value}")
    print()
    now = datetime.now(timezone.utc)
    print("t3.small max_connections ->", max_connections(2))
    print("4 pods x pool 20 ->", connection_budget(4, 20, 2))
    print("12 pods x pool 20 ->", connection_budget(12, 20, 2))
    print("restore to 3 days ago, 7d retention ->",
          pitr_verdict(now - timedelta(days=3), now, 7))
    print("restore to 1 minute ago ->",
          pitr_verdict(now - timedelta(minutes=1), now, 7))
    print("multi-az buys ->", what_it_buys("multi-az"))
    print("read replica buys ->", what_it_buys("read-replica"))
    print("t3.small 20GB single-AZ $/mo ->",
          monthly_cost("db.t3.small", 20))
    print("same, Multi-AZ + 1 replica ->",
          monthly_cost("db.t3.small", 20, multi_az=True, replicas=1))
