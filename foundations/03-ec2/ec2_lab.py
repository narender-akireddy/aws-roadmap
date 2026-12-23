"""EC2 lab: an instance is a recipe plus a lifecycle.

Coming from EKS, I mostly met EC2 as "the nodes under the cluster" -
somebody else's launch template picked the AMI and instance type and
I never touched them. Running one directly, two things matter more
than the console's long form:

1. The launch template is the recipe. AMI, instance type, key pair,
   security group, user data script, metadata options - versioned, so
   "what changed?" has an answer. Instances launched from version 1
   keep running version 1's shape after version 2 becomes the default.
2. Stop is not terminate. Stop keeps the EBS root volume and the
   private IP, loses the public IP and anything on instance-store
   disks. Terminate deletes the instance, and the root volume with it
   unless you said otherwise. That one distinction is most of the
   "my server came back different / did not come back" stories.

`allows()` is the security-group check in plain Python (default deny,
like IAM). `what_survives()` pins the lifecycle table. `build_lab()`
creates the template, launches from it, and stop/starts the instance
in moto to watch the public IP change.

Run it:  python ec2_lab.py
"""

import base64
import ipaddress

import boto3
from moto import mock_aws

# My home IP would go here in a real account. 203.0.113.0/24 is the
# TEST-NET-3 range reserved for documentation, so it is safe to commit.
MY_IP = "203.0.113.10/32"

USER_DATA = """#!/bin/bash
# Runs once, as root, on first boot. This is how a plain instance
# becomes a Java box without me SSHing in to set it up by hand.
dnf install -y java-17-amazon-corretto
echo "java app placeholder" > /opt/app.txt
"""


def allows(rules, port, source_ip):
    """True if a security-group rule lets `source_ip` reach `port`.

    `rules` is a list of (from_port, to_port, cidr) tuples. No match
    means no - security groups have no explicit deny, they just start
    closed and you open holes. (They are also stateful: return
    traffic for an allowed connection gets back out without an egress
    rule. That part is hard to show without real packets.)
    """
    ip = ipaddress.ip_address(source_ip)
    for from_port, to_port, cidr in rules:
        if from_port <= port <= to_port and ip in ipaddress.ip_network(cidr):
            return True
    return False


def what_survives(action):
    """What is still there after reboot / stop-start / terminate.

    The row people get wrong is public_ip on stop-start: the address
    is released and a different one is assigned, so anything pointing
    at the old IP breaks. An Elastic IP is the fix - it stays yours
    until you release it. Private IP survives stop-start because it
    belongs to the network interface, not the running instance.
    """
    table = {
        "reboot": {
            "root_ebs": True,
            "instance_store": True,
            "public_ip": True,
            "private_ip": True,
            "elastic_ip": True,
        },
        "stop_start": {
            "root_ebs": True,
            "instance_store": False,
            "public_ip": False,
            "private_ip": True,
            "elastic_ip": True,
        },
        # Root EBS assumes the default DeleteOnTermination=true.
        # A separate volume with that flag off survives - the lab
        # attaches one to prove it.
        "terminate": {
            "root_ebs": False,
            "instance_store": False,
            "public_ip": False,
            "private_ip": False,
            "elastic_ip": True,  # disassociated, still allocated to you
        },
    }
    return table[action]


def _describe(ec2, instance_id):
    return ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0][
        "Instances"
    ][0]


def build_lab():
    """Launch from a template in moto, stop/start it, report what moved."""
    ec2 = boto3.client("ec2", region_name="us-east-1")

    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(
        VpcId=vpc, CidrBlock="10.0.1.0/24", AvailabilityZone="us-east-1a"
    )["Subnet"]["SubnetId"]

    # SSH from my IP only, the app port from inside the VPC only.
    # Opening 22 to 0.0.0.0/0 is the classic first-week mistake.
    sg = ec2.create_security_group(
        GroupName="java-app", Description="java app instance", VpcId=vpc
    )["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=sg,
        IpPermissions=[
            {
                "IpProtocol": "tcp",
                "FromPort": 22,
                "ToPort": 22,
                "IpRanges": [{"CidrIp": MY_IP}],
            },
            {
                "IpProtocol": "tcp",
                "FromPort": 8080,
                "ToPort": 8080,
                "IpRanges": [{"CidrIp": "10.0.0.0/16"}],
            },
        ],
    )
    ec2.create_key_pair(KeyName="lab-key")

    ami = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    ec2.create_launch_template(
        LaunchTemplateName="java-app",
        LaunchTemplateData={
            "ImageId": ami,
            "InstanceType": "t3.micro",
            "KeyName": "lab-key",
            "UserData": base64.b64encode(USER_DATA.encode()).decode(),
            # IMDSv2 only. The metadata endpoint hands out IAM role
            # credentials to anything that can reach 169.254.169.254,
            # and requiring a session token blocks the plain-GET
            # SSRF trick that stole credentials in the Capital One
            # breach. One line, worth always setting.
            "MetadataOptions": {"HttpTokens": "required", "HttpEndpoint": "enabled"},
            "NetworkInterfaces": [
                {
                    "DeviceIndex": 0,
                    "SubnetId": subnet,
                    "Groups": [sg],
                    "AssociatePublicIpAddress": True,
                }
            ],
            "BlockDeviceMappings": [
                {
                    "DeviceName": "/dev/xvda",
                    "Ebs": {
                        "VolumeSize": 20,
                        "VolumeType": "gp3",
                        "DeleteOnTermination": True,
                    },
                }
            ],
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [{"Key": "Name", "Value": "java-app-1"}],
                }
            ],
        },
    )

    # Version 2 bumps the size. Version 1 stays exactly as it was,
    # and anything already running from it is untouched.
    ec2.create_launch_template_version(
        LaunchTemplateName="java-app",
        SourceVersion="1",
        LaunchTemplateData={"InstanceType": "t3.small"},
    )
    ec2.modify_launch_template(LaunchTemplateName="java-app", DefaultVersion="2")

    instance_id = ec2.run_instances(
        LaunchTemplate={"LaunchTemplateName": "java-app", "Version": "$Default"},
        MinCount=1,
        MaxCount=1,
    )["Instances"][0]["InstanceId"]

    # A data volume separate from the root disk, so terminate does
    # not take the data with it.
    volume_id = ec2.create_volume(
        AvailabilityZone="us-east-1a", Size=10, VolumeType="gp3"
    )["VolumeId"]
    ec2.attach_volume(VolumeId=volume_id, InstanceId=instance_id, Device="/dev/xvdf")

    before = _describe(ec2, instance_id)
    ec2.stop_instances(InstanceIds=[instance_id])
    stopped = _describe(ec2, instance_id)
    ec2.start_instances(InstanceIds=[instance_id])
    after = _describe(ec2, instance_id)

    # Read the rules back in allows() shape.
    permissions = ec2.describe_security_groups(GroupIds=[sg])["SecurityGroups"][0][
        "IpPermissions"
    ]
    rules = [
        (p["FromPort"], p["ToPort"], r["CidrIp"])
        for p in permissions
        for r in p["IpRanges"]
    ]
    versions = {
        v["VersionNumber"]: v["LaunchTemplateData"]
        for v in ec2.describe_launch_template_versions(
            LaunchTemplateName="java-app", Versions=["1", "2"]
        )["LaunchTemplateVersions"]
    }

    return {
        "instance_id": instance_id,
        "instance_type": before["InstanceType"],
        "volume_id": volume_id,
        "rules": rules,
        "versions": versions,
        "public_ip_before": before.get("PublicIpAddress"),
        "public_ip_stopped": stopped.get("PublicIpAddress"),
        "public_ip_after": after.get("PublicIpAddress"),
        "private_ip_before": before.get("PrivateIpAddress"),
        "private_ip_after": after.get("PrivateIpAddress"),
        "state_after": after["State"]["Name"],
    }


def main():
    with mock_aws():
        lab = build_lab()
        print(f"launched {lab['instance_id']} as {lab['instance_type']} "
              f"(template v2 is the default, v1 was t3.micro)")
        print(f"public IP:  {lab['public_ip_before']} -> stopped: "
              f"{lab['public_ip_stopped']} -> started: {lab['public_ip_after']}")
        print(f"private IP: {lab['private_ip_before']} -> {lab['private_ip_after']} "
              f"(unchanged)")
        print()
        for port, ip, label in [
            (22, "203.0.113.10", "SSH from my IP"),
            (22, "198.51.100.7", "SSH from a stranger"),
            (8080, "10.0.2.50", "app port from inside the VPC"),
            (8080, "198.51.100.7", "app port from the internet"),
        ]:
            print(f"  {label:<32} port {port:<5} -> {allows(lab['rules'], port, ip)}")


if __name__ == "__main__":
    main()
