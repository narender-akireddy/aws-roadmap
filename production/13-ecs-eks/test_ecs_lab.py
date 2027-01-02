import pytest
from moto import mock_aws

from ecs_lab import (
    build, control_plane_monthly_cost, deployment_bounds,
    deployment_can_progress, fargate_monthly_cost, target_tracking_desired,
    tasks_that_fit, valid_fargate_size, which_role,
)


# --- Fargate sizes and price ------------------------------------------

def test_fargate_sizes_are_a_menu_not_a_slider():
    assert valid_fargate_size(512, 1024)
    assert valid_fargate_size(512, 4096)
    # 0.5 vCPU with 512 MB: below the floor, API refuses.
    assert not valid_fargate_size(512, 512)
    # 0.25 vCPU caps at 2 GB no matter what the container wants.
    assert not valid_fargate_size(256, 4096)
    # No such CPU step at all.
    assert not valid_fargate_size(768, 2048)


def test_fargate_bills_the_reservation_not_the_usage():
    # 0.5 vCPU / 1 GB around the clock: $18.02 a task.
    assert fargate_monthly_cost(512, 1024) == 18.02
    # Three tasks of it, the service below: $54.06 before traffic.
    assert fargate_monthly_cost(512, 1024, tasks=3) == 54.06
    # Doubling both (the v2 revision) doubles the bill exactly.
    assert fargate_monthly_cost(1024, 2048) == 36.04


# --- deployment bounds --------------------------------------------------

def test_deployment_rounding_is_asymmetric():
    # desired 3, min 100 / max 200: never below 3 healthy, up to 6
    # running mid-deploy. New tasks start before old ones stop.
    assert deployment_bounds(3, 100, 200) == (3, 6)
    # desired 3, min 50: ceil(1.5) = 2 must stay healthy, not 1.
    assert deployment_bounds(3, 50, 200) == (2, 6)
    # desired 3, max 150: floor(4.5) = 4 running at most, not 5.
    assert deployment_bounds(3, 100, 150) == (3, 4)


def test_single_task_service_can_deadlock_its_own_deploy():
    # desired 1, min 100, max 100: new task cannot start, old task
    # cannot stop. The deploy sits there until someone notices.
    assert not deployment_can_progress(1, 100, 100)
    # Either knob fixes it: headroom to start, or permission to stop.
    assert deployment_can_progress(1, 100, 200)
    assert deployment_can_progress(1, 0, 100)
    assert deployment_can_progress(3, 100, 200)


# --- binpacking on EC2 launch type ---------------------------------------

def test_binpacking_leaves_paid_for_slivers():
    # A 2 vCPU / 8 GB instance (t3.large-ish) running 0.5 vCPU / 1 GB
    # tasks: CPU allows 4, memory allows 8, so 4 fit and 4 GB of the
    # instance is stranded. Fargate's premium is partly paying AWS
    # to eat that sliver instead.
    assert tasks_that_fit(2048, 8192, 512, 1024) == 4
    # Memory-bound the other way: 2 GB tasks on the same box.
    assert tasks_that_fit(2048, 8192, 512, 2048) == 4
    assert tasks_that_fit(2048, 8192, 256, 4096) == 2


# --- autoscaling ----------------------------------------------------------

def test_target_tracking_scales_proportionally():
    # 4 tasks at 90% CPU against a 60% target: ask for 6.
    assert target_tracking_desired(4, 90, 60) == 6
    # Quiet period scales in, but never to zero through this path.
    assert target_tracking_desired(6, 20, 60) == 2
    assert target_tracking_desired(2, 5, 60) == 1
    # No metric data is not a reason to move.
    assert target_tracking_desired(3, 0, 60) == 3


# --- the two roles ---------------------------------------------------------

def test_execution_role_starts_the_task_task_role_is_the_app():
    assert which_role("ecr:BatchGetImage") == "execution"
    assert which_role("logs:PutLogEvents") == "execution"
    assert which_role("secretsmanager:GetSecretValue") == "execution"
    # What my code calls at runtime belongs on the task role - the
    # IRSA equivalent. On the execution role it would leak to every
    # container the agent starts.
    assert which_role("s3:PutObject") == "task"
    assert which_role("dynamodb:Query") == "task"


# --- ECS vs EKS -------------------------------------------------------------

def test_eks_control_plane_bills_before_any_pod_runs():
    assert control_plane_monthly_cost("ecs") == 0.0
    assert control_plane_monthly_cost("eks") == 73.0


# --- the build, against moto -------------------------------------------------

@pytest.fixture(scope="module")
def built():
    with mock_aws():
        yield build()


def test_service_keeps_desired_count_on_fargate(built):
    svc = built["described"]
    assert svc["status"] == "ACTIVE"
    assert svc["launchType"] == "FARGATE"
    # Scaled 3 -> 6 during the build.
    assert svc["desiredCount"] == 6
    assert svc["networkConfiguration"]["awsvpcConfiguration"][
        "assignPublicIp"] == "DISABLED"
    assert len(svc["networkConfiguration"]["awsvpcConfiguration"]
               ["subnets"]) == 2


def test_task_definition_revisions_are_immutable_steps(built):
    v1, v2 = built["v1"], built["v2"]
    assert v1["revision"] == 1 and v2["revision"] == 2
    assert (v1["cpu"], v1["memory"]) == ("512", "1024")
    assert (v2["cpu"], v2["memory"]) == ("1024", "2048")
    # The service rolled onto v2; v1 still exists for rollback.
    assert built["described"]["taskDefinition"] == v2["taskDefinitionArn"]


def test_two_roles_are_wired_separately(built):
    v2 = built["v2"]
    assert v2["executionRoleArn"] == built["execution_role"]
    assert v2["taskRoleArn"] == built["task_role"]
    assert built["execution_role"] != built["task_role"]


def test_container_pulls_day12_image_and_logs_to_cloudwatch(built):
    container = built["v2"]["containerDefinitions"][0]
    assert container["image"] == "orders-api:prod-2"
    assert container["portMappings"][0]["containerPort"] == 8080
    assert container["logConfiguration"]["options"][
        "awslogs-group"] == "/ecs/orders-api"
    assert container["essential"] is True


def test_one_off_task_runs_outside_the_service(built):
    # Started, then stopped by hand - nothing restarts it, unlike a
    # service task. That is the service/task split in one assert.
    assert built["one_off_status"] == "STOPPED"


def test_eks_cluster_exists_for_contrast(built):
    assert built["eks_cluster"]["name"] == "orders-eks"
    assert built["eks_cluster"]["status"] == "ACTIVE"
