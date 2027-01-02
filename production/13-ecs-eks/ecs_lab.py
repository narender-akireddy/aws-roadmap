"""Day 13 - ECS / EKS.

EKS is not new to me: the Terraform project already runs a cluster
with IRSA roles. ECS is the new one, so this lab builds the orders
API on ECS/Fargate and keeps comparing against what I know. The
mapping that made it click: a task definition is the pod spec, a
service is the Deployment, a task is a pod, and Fargate is "nodes
that somebody else owns". The rules underneath - Fargate sizes,
deployment rounding, binpacking, the two IAM roles - are pure
functions; the cluster/service/task calls run against moto.
"""
import json
import math

import boto3

REGION = "us-east-1"
CLUSTER = "orders"
SERVICE = "orders-api"
FAMILY = "orders-api"

# --- Fargate sizes ---------------------------------------------------
# Fargate does not take any cpu/memory pair you feel like. CPU comes
# in fixed steps (256 units = 0.25 vCPU, 1024 = 1 vCPU) and each step
# allows a memory range in 1 GB increments. Ask for 512 cpu with
# 512 MB and the API refuses - the floor for 0.5 vCPU is 1 GB.

FARGATE_MEMORY_MB = {
    256: [512, 1024, 2048],
    512: list(range(1024, 4096 + 1, 1024)),
    1024: list(range(2048, 8192 + 1, 1024)),
    2048: list(range(4096, 16384 + 1, 1024)),
    4096: list(range(8192, 30720 + 1, 1024)),
}


def valid_fargate_size(cpu_units, memory_mb):
    return memory_mb in FARGATE_MEMORY_MB.get(cpu_units, [])


# Fargate bills per second on what you reserved, not what you used:
# $0.04048 per vCPU-hour and $0.004445 per GB-hour in us-east-1.
# Reserve 2 GB for a container that uses 300 MB and you pay for 2 GB
# around the clock. Right-sizing is the whole cost game here.

VCPU_HOUR = 0.04048
GB_HOUR = 0.004445
HOURS_MONTH = 730


def fargate_monthly_cost(cpu_units, memory_mb, tasks=1):
    per_task_hour = (cpu_units / 1024) * VCPU_HOUR \
        + (memory_mb / 1024) * GB_HOUR
    return round(per_task_hour * HOURS_MONTH * tasks, 2)


# --- deployment bounds -----------------------------------------------
# A rolling deploy is two percentages of desired count, and the
# rounding is asymmetric on purpose: minimumHealthyPercent rounds UP
# (never dip below the floor you asked for), maximumPercent rounds
# DOWN (never exceed the ceiling). With desired=3, min 100 / max 200
# the deploy can run 6 tasks briefly and never drops below 3 healthy.
# The trap: desired=1, min 100, max 100 can never deploy at all - the
# new task cannot start (ceiling) and the old cannot stop (floor).

def deployment_bounds(desired, min_healthy_percent, max_percent):
    min_healthy = math.ceil(desired * min_healthy_percent / 100)
    max_running = math.floor(desired * max_percent / 100)
    return min_healthy, max_running


def deployment_can_progress(desired, min_healthy_percent, max_percent):
    min_healthy, max_running = deployment_bounds(
        desired, min_healthy_percent, max_percent)
    # Either room to start a new task alongside, or permission to
    # stop an old one first. Neither means the deploy sits forever.
    return max_running > desired or min_healthy < desired


# --- EC2 launch type: binpacking --------------------------------------
# Skip Fargate and tasks land on EC2 instances I own (day 3), which
# means placement is my problem: how many tasks fit on one instance
# is min(cpu fit, memory fit), and the leftover sliver on every
# instance is capacity I pay for and cannot sell. This is the same
# binpacking Kubernetes does with pod requests - ECS just makes the
# arithmetic visible because there is no scheduler magic hiding it.

def tasks_that_fit(instance_cpu_units, instance_memory_mb,
                   task_cpu_units, task_memory_mb):
    return min(instance_cpu_units // task_cpu_units,
               instance_memory_mb // task_memory_mb)


# --- service autoscaling ----------------------------------------------
# Target tracking keeps a metric near a target by scaling desired
# count proportionally: at 90% CPU against a 60% target with 4 tasks,
# ask for ceil(4 * 90/60) = 6. Same idea as an HPA in EKS. The catch
# is the same too - it reacts after the spike, so headroom in the
# steady state is what actually absorbs the first minute.

def target_tracking_desired(current_tasks, metric_value, target_value):
    if metric_value <= 0:
        return current_tasks
    return max(1, math.ceil(current_tasks * metric_value / target_value))


# --- the two IAM roles -------------------------------------------------
# ECS splits identity in two, and mixing them up is the classic first
# bug. The EXECUTION role is used by the ECS agent to start the task:
# pull the image from ECR (day 12), write logs to CloudWatch (day 11),
# fetch secrets. The TASK role is what my code gets - the equivalent
# of the IRSA role on a pod in my Terraform project. App needs S3?
# That goes on the task role, never the execution role, or every
# container on the cluster inherits it.

EXECUTION_ACTIONS = {"ecr:GetAuthorizationToken", "ecr:BatchGetImage",
                     "logs:CreateLogStream", "logs:PutLogEvents",
                     "secretsmanager:GetSecretValue"}


def which_role(action):
    return "execution" if action in EXECUTION_ACTIONS else "task"


# --- ECS vs EKS control plane ------------------------------------------
# The ECS control plane is free. EKS charges $0.10/hour per cluster
# whether anything runs on it or not - $73/month before a single pod.
# That buys the Kubernetes API and the ecosystem around it, which my
# Terraform project already pays for. For one Java service with no
# Helm charts and no operators, ECS is the cheaper default; EKS earns
# its keep when the platform itself is the point.

def control_plane_monthly_cost(orchestrator):
    return {"ecs": 0.0, "eks": round(0.10 * HOURS_MONTH, 2)}[orchestrator]


# --- the build ----------------------------------------------------------

def _role(iam, name):
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow",
        "Principal": {"Service": "ecs-tasks.amazonaws.com"},
        "Action": "sts:AssumeRole"}]}
    return iam.create_role(
        RoleName=name, AssumeRolePolicyDocument=json.dumps(trust)
    )["Role"]["Arn"]


def _task_definition(ecs, revision_image, cpu, memory,
                     execution_role, task_role):
    return ecs.register_task_definition(
        family=FAMILY,
        networkMode="awsvpc",           # each task gets its own ENI/IP
        requiresCompatibilities=["FARGATE"],
        cpu=str(cpu), memory=str(memory),
        executionRoleArn=execution_role,
        taskRoleArn=task_role,
        containerDefinitions=[{
            "name": "api",
            # The image day 12's ECR repository holds. Immutable tags
            # there mean prod-1 is one exact image, forever.
            "image": revision_image,
            "cpu": cpu, "memory": memory,
            "essential": True,
            "portMappings": [{"containerPort": 8080, "protocol": "tcp"}],
            "logConfiguration": {
                "logDriver": "awslogs",
                "options": {"awslogs-group": "/ecs/orders-api",
                            "awslogs-region": REGION,
                            "awslogs-stream-prefix": "ecs"}},
            "healthCheck": {
                "command": ["CMD-SHELL",
                            "wget -qO- http://localhost:8080/health || exit 1"],
                "interval": 30, "timeout": 5, "retries": 3,
                "startPeriod": 60},
        }],
    )["taskDefinition"]


def build():
    ec2 = boto3.client("ec2", region_name=REGION)
    iam = boto3.client("iam", region_name=REGION)
    logs = boto3.client("logs", region_name=REGION)
    ecs = boto3.client("ecs", region_name=REGION)
    eks = boto3.client("eks", region_name=REGION)

    # Private subnets in two AZs (day 2). Fargate tasks get no public
    # IP; image pulls and AWS calls go through NAT or endpoints.
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnets = [
        ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24",
                          AvailabilityZone=az)["Subnet"]["SubnetId"]
        for i, az in enumerate(["us-east-1a", "us-east-1b"], start=1)
    ]

    # Execution role: pull the image, write the logs. On a real
    # account this is the managed AmazonECSTaskExecutionRolePolicy;
    # spelled out here so the actions are visible (and moto does
    # not carry that managed policy).
    execution_role = _role(iam, "ordersEcsExecutionRole")
    iam.put_role_policy(
        RoleName="ordersEcsExecutionRole", PolicyName="start-the-task",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow",
            "Action": ["ecr:GetAuthorizationToken", "ecr:BatchGetImage",
                       "ecr:GetDownloadUrlForLayer",
                       "logs:CreateLogStream", "logs:PutLogEvents"],
            "Resource": "*"}]}))

    # Task role: only what the orders code itself calls - read/write
    # its own bucket prefix, nothing else. IRSA discipline, ECS name.
    task_role = _role(iam, "ordersApiTaskRole")
    iam.put_role_policy(
        RoleName="ordersApiTaskRole", PolicyName="orders-bucket",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:PutObject"],
            "Resource": "arn:aws:s3:::orders-uploads/*"}]}))

    logs.create_log_group(logGroupName="/ecs/orders-api")
    logs.put_retention_policy(logGroupName="/ecs/orders-api",
                              retentionInDays=30)

    ecs.create_cluster(clusterName=CLUSTER)

    v1 = _task_definition(ecs, "orders-api:prod-1", 512, 1024,
                          execution_role, task_role)

    # The service is the Deployment: keep 3 tasks running, roll
    # deploys with headroom, and let the circuit breaker roll back
    # automatically if the new revision never becomes healthy.
    service = ecs.create_service(
        cluster=CLUSTER, serviceName=SERVICE,
        taskDefinition=v1["taskDefinitionArn"],
        desiredCount=3, launchType="FARGATE",
        networkConfiguration={"awsvpcConfiguration": {
            "subnets": subnets, "assignPublicIp": "DISABLED"}},
        deploymentConfiguration={
            "maximumPercent": 200, "minimumHealthyPercent": 100,
            "deploymentCircuitBreaker": {"enable": True, "rollback": True}},
    )["service"]

    # v2: the service outgrew 1 GB. A task definition is immutable -
    # a size change is a new revision, and the service rolls onto it.
    v2 = _task_definition(ecs, "orders-api:prod-2", 1024, 2048,
                          execution_role, task_role)
    ecs.update_service(cluster=CLUSTER, service=SERVICE,
                       taskDefinition=v2["taskDefinitionArn"])

    # Scale out for a traffic bump, the manual version of what target
    # tracking would do on CPU.
    ecs.update_service(cluster=CLUSTER, service=SERVICE, desiredCount=6)

    # A one-off task (a migration, a backfill) runs outside the
    # service: start it, let it finish, stop it. No desired count
    # keeps it alive - that difference is the whole service/task split.
    one_off = ecs.run_task(
        cluster=CLUSTER, taskDefinition=v2["taskDefinitionArn"],
        launchType="FARGATE",
        networkConfiguration={"awsvpcConfiguration": {"subnets": subnets}},
    )["tasks"][0]
    stopped = ecs.stop_task(cluster=CLUSTER, task=one_off["taskArn"],
                            reason="backfill done")["task"]

    # The EKS side, for contrast: same subnets, a cluster role, and a
    # control plane that bills by the hour. My Terraform project runs
    # the real version of this with node groups and IRSA on top.
    eks_cluster = eks.create_cluster(
        name="orders-eks", roleArn=execution_role,
        resourcesVpcConfig={"subnetIds": subnets})["cluster"]

    described = ecs.describe_services(
        cluster=CLUSTER, services=[SERVICE])["services"][0]
    return {
        "subnets": subnets,
        "execution_role": execution_role,
        "task_role": task_role,
        "v1": v1, "v2": v2,
        "service": service, "described": described,
        "one_off_status": stopped["lastStatus"],
        "eks_cluster": eks_cluster,
    }
