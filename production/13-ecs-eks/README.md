# Day 13 - ECS / EKS

EKS I already run: the
[Terraform project](https://github.com/narender-akireddy/aws-ai-infrastructure-terraform)
has a cluster with IRSA roles and ECR. ECS was the new one, so this
lab builds the orders API on ECS with Fargate and keeps translating
back to Kubernetes terms, because that is the vocabulary I have.

The mapping that made it click:

- task definition = pod spec (immutable, versioned by revision)
- service = Deployment (keeps a desired count alive, rolls deploys)
- task = pod
- cluster = a namespace-ish grouping, except it costs nothing
- Fargate = nodes somebody else owns; EC2 launch type = my nodes,
  my binpacking problem

## What the lab does

`ecs_lab.py` builds, against moto: a VPC with private subnets in two
AZs, two IAM roles, a CloudWatch log group, an ECS cluster, task
definition v1 (0.5 vCPU / 1 GB, image `orders-api:prod-1` from day
12's ECR repo), and a Fargate service running 3 tasks with a
deployment circuit breaker set to roll back on a bad revision. Then
v2 doubles the size (a task definition change is a new revision, the
service rolls onto it), the service scales to 6, a one-off task runs
outside the service and gets stopped by hand, and an EKS cluster is
created next to it for contrast.

The pure functions pin the rules the config implies:

- **Fargate sizes are a menu.** CPU in fixed steps, memory in a range
  per step. 0.5 vCPU with 512 MB is refused; the floor is 1 GB.
- **Fargate bills the reservation.** $0.04048/vCPU-hour plus
  $0.004445/GB-hour, so 0.5 vCPU / 1 GB around the clock is
  $18.02/month per task whether the container uses it or not.
  Right-sizing is the cost game.
- **Deployment rounding is asymmetric.** minimumHealthyPercent
  rounds up, maximumPercent rounds down. Desired 3 at 100/200 never
  drops below 3 healthy and can run 6 mid-deploy. Desired 1 at
  100/100 can never deploy at all - the new task cannot start and
  the old one cannot stop.
- **Binpacking strands capacity.** Four 0.5 vCPU / 1 GB tasks on a
  2 vCPU / 8 GB instance leave 4 GB paid for and unusable. Part of
  Fargate's premium is AWS eating that sliver.
- **Two IAM roles, different jobs.** The execution role starts the
  task (pull image, write logs, fetch secrets). The task role is
  what my code gets - the IRSA equivalent. App permissions on the
  execution role leak to every container the agent starts.
- **The control plane price differs.** ECS is free; EKS is
  $0.10/hour, $73/month before a single pod runs. That buys the
  Kubernetes API and its ecosystem. For one service with no Helm
  charts or operators, ECS is the cheaper default.

## What was not run

No AWS credentials, Docker, or kubectl on this machine, so nothing
here ran against real AWS. Moto accepts the API calls but does not
schedule tasks, evaluate health checks, run the circuit breaker, or
echo the deployment configuration back - those behaviors live in the
tested pure functions. The image `orders-api:prod-1` was never pulled
by anything; day 12's Dockerfile was audited statically, not built.

## Running it for real

With AWS credentials for an account you can spend a few dollars in
(Fargate tasks bill per second; delete the service when done):

```bash
aws ecs create-cluster --cluster-name orders
aws ecs register-task-definition --cli-input-json file://task-def.json
aws ecs create-service --cluster orders --service-name orders-api \
  --task-definition orders-api --desired-count 3 \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[subnet-a,subnet-b],assignPublicIp=DISABLED}"
aws ecs describe-services --cluster orders --services orders-api
# cleanup
aws ecs update-service --cluster orders --service orders-api --desired-count 0
aws ecs delete-service --cluster orders --service orders-api --force
aws ecs delete-cluster --cluster orders
```

The task definition JSON is the `register_task_definition` call in
`ecs_lab.py` with real subnet IDs, role ARNs, and the ECR image URI
swapped in.

## Tests

```bash
pytest production/13-ecs-eks -q   # 14 tests
```
