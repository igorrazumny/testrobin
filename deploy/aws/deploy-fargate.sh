#!/usr/bin/env bash
# TestRobin AWS deploy (Fargate, ARM) — the frequent build/resize/redeploy step,
# the AWS analog of deploy-cloudrun.sh. Reuses the existing ECR image unless --build.
# Usage: deploy-fargate.sh [CPU] [MEM] [--build]
#   CPU/MEM are Fargate units (MB). e.g. 1024 2048 = 1 vCPU / 2 GB ; 512 2048 = 0.5 vCPU / 2 GB
#   --build may appear in any position; CPU/MEM are taken from the non-flag positional args.
# Prerequisite: setup-aws.sh has been run AND the external secrets it lists are set
# (this script pre-flights both and refuses to deploy if anything is missing).
set -uo pipefail
REGION=us-east-2
PROJECT=testrobin
IMAGE_TAG=arm64-test
ROOT=$(cd "$(dirname "$0")/../.." && pwd)

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

# --- arg parsing: --build is a flag (any position); CPU/MEM are positional non-flags ---
CPU=1024; MEM=2048; BUILD=0
pos=()
for a in "$@"; do
  case "$a" in
    --build) BUILD=1 ;;
    -*) die "unknown flag: $a (usage: deploy-fargate.sh [CPU] [MEM] [--build])" ;;
    *) pos+=("$a") ;;
  esac
done
[ "${#pos[@]}" -ge 1 ] && CPU="${pos[0]}"
[ "${#pos[@]}" -ge 2 ] && MEM="${pos[1]}"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws not configured"
need "$ACCOUNT" "AWS account id"
ECR="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com/${PROJECT}"
IMAGE="${ECR}:${IMAGE_TAG}"

echo "### pre-flight: ECR repo + required SSM secrets ###"
REQUIRED=(DATABASE_URL COLDVAULT_API_KEY RUNROBIN_JWT_SECRET RUNROBIN_SEED_PASSWORD OPENAI_API_KEY REDPILL_API_KEY DASHSCOPE_API_KEY MOONSHOT_API_KEY)
missing=()
aws ecr describe-repositories --repository-names "$PROJECT" --region "$REGION" >/dev/null 2>&1 \
  || missing+=("ECR repo '${PROJECT}' — run setup-aws.sh")
# without --build we reuse an existing tag; verify it actually exists or the ECS rollout
# stalls opaquely at runtime (REQ-587).
if [ "$BUILD" = "0" ]; then
  aws ecr describe-images --repository-name "$PROJECT" --image-ids imageTag="$IMAGE_TAG" --region "$REGION" >/dev/null 2>&1 \
    || missing+=("ECR image ${PROJECT}:${IMAGE_TAG} — pass --build to create it")
fi
for p in "${REQUIRED[@]}"; do
  aws ssm get-parameter --name "/${PROJECT}/$p" --region "$REGION" >/dev/null 2>&1 \
    || missing+=("SSM /${PROJECT}/$p")
done
if [ "${#missing[@]}" -gt 0 ]; then
  echo "FATAL: missing prerequisites — run setup-aws.sh and set the external secrets:" >&2
  for m in "${missing[@]}"; do echo "  - $m" >&2; done
  exit 1
fi
echo "pre-flight OK"

if [ "$BUILD" = "1" ]; then
  echo "### build + push arm64 image ###"
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com" >/dev/null \
    || die "ECR docker login failed"
  docker build --platform linux/arm64 -t "$IMAGE" -f "$ROOT/Dockerfile" "$ROOT" || die "docker build failed"
  docker push "$IMAGE" || die "docker push failed"
else
  echo "### reusing existing image $IMAGE (pass --build to rebuild) ###"
fi

echo "### CloudWatch log group + ECS cluster ###"
aws logs create-log-group --log-group-name "/ecs/${PROJECT}" --region "$REGION" >/dev/null 2>&1 && echo "log group created" || echo "log group exists"
aws ecs create-cluster --cluster-name "$PROJECT" --region "$REGION" >/dev/null 2>&1 && echo "cluster created" || echo "cluster exists"

echo "### register task def (${CPU} cpu / ${MEM} mb, ARM64) ###"
EXEC_ARN=$(aws iam get-role --role-name "${PROJECT}-exec-role" --query 'Role.Arn' --output text 2>/dev/null)
need "$EXEC_ARN" "exec role ${PROJECT}-exec-role not found — run setup-aws.sh"
P="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${PROJECT}"
TASKDEF_JSON="$(mktemp)" || die "mktemp failed"
trap 'rm -f "$TASKDEF_JSON"' EXIT
cat > "$TASKDEF_JSON" <<JSON
{
  "family": "${PROJECT}",
  "requiresCompatibilities": ["FARGATE"],
  "networkMode": "awsvpc",
  "cpu": "${CPU}",
  "memory": "${MEM}",
  "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
  "executionRoleArn": "${EXEC_ARN}",
  "containerDefinitions": [{
    "name": "${PROJECT}",
    "image": "${IMAGE}",
    "essential": true,
    "portMappings": [{"containerPort": 8080, "protocol": "tcp"}],
    "environment": [
      {"name": "RUNROBIN_USE_DB", "value": "true"},
      {"name": "RUNROBIN_DEV_MODE", "value": "false"},
      {"name": "AGENT_PROVIDER", "value": "platform"},
      {"name": "AGENT_MODEL", "value": "anthropic-opus"},
      {"name": "HEADLESS_ENABLED", "value": "true"},
      {"name": "SCREENSHOT_MAX_EDGE", "value": "1280"},
      {"name": "AGENT_MAX_STEP_ITERS", "value": "18"},
      {"name": "PYTHONUNBUFFERED", "value": "1"},
      {"name": "PYTHONIOENCODING", "value": "utf-8"},
      {"name": "TESTROBIN_ENV", "value": "production"},
      {"name": "TESTROBIN_LOG_LEVEL", "value": "info"},
      {"name": "ALLOWED_ORIGINS", "value": "https://testrobin.ai,https://testrobin.9robots.ai,https://runrobin.ai"}
    ],
    "secrets": [
      {"name": "DATABASE_URL", "valueFrom": "${P}/DATABASE_URL"},
      {"name": "COLDVAULT_API_KEY", "valueFrom": "${P}/COLDVAULT_API_KEY"},
      {"name": "RUNROBIN_JWT_SECRET", "valueFrom": "${P}/RUNROBIN_JWT_SECRET"},
      {"name": "RUNROBIN_SEED_PASSWORD", "valueFrom": "${P}/RUNROBIN_SEED_PASSWORD"},
      {"name": "OPENAI_API_KEY", "valueFrom": "${P}/OPENAI_API_KEY"},
      {"name": "REDPILL_API_KEY", "valueFrom": "${P}/REDPILL_API_KEY"},
      {"name": "DASHSCOPE_API_KEY", "valueFrom": "${P}/DASHSCOPE_API_KEY"},
      {"name": "MOONSHOT_API_KEY", "valueFrom": "${P}/MOONSHOT_API_KEY"}
    ],
    "logConfiguration": {
      "logDriver": "awslogs",
      "options": {"awslogs-group": "/ecs/${PROJECT}", "awslogs-region": "${REGION}", "awslogs-stream-prefix": "ecs"}
    }
  }]
}
JSON
TD_ARN=$(aws ecs register-task-definition --cli-input-json "file://${TASKDEF_JSON}" --region "$REGION" --query 'taskDefinition.taskDefinitionArn' --output text)
need "$TD_ARN" "task definition registration failed"
echo "task def: $TD_ARN"

echo "### resolve infra IDs ###"
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --region "$REGION" --query 'Vpcs[0].VpcId' --output text)
need "$VPC" "default VPC"
SUBNETS=$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC" --region "$REGION" --query 'Subnets[].SubnetId' --output text | tr '\t' ',')
need "$SUBNETS" "subnets"
TASK_SG=$(aws ec2 describe-security-groups --filters Name=group-name,Values="${PROJECT}-task-sg" Name=vpc-id,Values="$VPC" --region "$REGION" --query 'SecurityGroups[0].GroupId' --output text)
need "$TASK_SG" "task SG (run setup-aws.sh)"
TG_ARN=$(aws elbv2 describe-target-groups --names "${PROJECT}-tg" --region "$REGION" --query 'TargetGroups[0].TargetGroupArn' --output text)
need "$TG_ARN" "target group (run setup-aws.sh)"
ALB_DNS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" --query 'LoadBalancers[0].DNSName' --output text)
need "$ALB_DNS" "ALB (run setup-aws.sh)"

echo "### create or update ECS service ###"
if aws ecs describe-services --cluster "$PROJECT" --services "$PROJECT" --region "$REGION" --query 'services[0].status' --output text 2>/dev/null | grep -q ACTIVE; then
  # reassert --network-configuration on update too (not just create): keeps assignPublicIp +
  # ALB-only SG correct even if the service config was manually drifted (REQ-587).
  if aws ecs update-service --cluster "$PROJECT" --service "$PROJECT" --task-definition "$TD_ARN" \
    --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
    --force-new-deployment --region "$REGION" >/dev/null; then
    echo "service updated"
  else die "service update failed"; fi
else
  # assignPublicIp=ENABLED is REQUIRED, not a security oversight (REQ-587): the tasks
  # run in PUBLIC subnets with NO NAT gateway, so they need a public IP for egress to ECR
  # (image pull), SSM (secret injection) and the GCP ColdVault Platform. Inbound is already
  # blocked to ALB-only by the task SG — do NOT disable this or deployments break.
  if aws ecs create-service --cluster "$PROJECT" --service-name "$PROJECT" \
    --task-definition "$TD_ARN" --desired-count 1 --launch-type FARGATE \
    --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
    --load-balancers "targetGroupArn=${TG_ARN},containerName=${PROJECT},containerPort=8080" \
    --health-check-grace-period-seconds 180 --region "$REGION" >/dev/null; then
    echo "service created"
  else die "service create failed"; fi
fi

echo ""
echo "============================================================"
echo " TestRobin on AWS Fargate (ARM, ${CPU}cpu/${MEM}mb)"
echo " URL:    http://${ALB_DNS}"
echo " Health: http://${ALB_DNS}/health"
echo " Logs:   aws logs tail /ecs/${PROJECT} --region ${REGION} --follow"
echo " (first start pulls the image + seeds the DB; give it ~2-3 min)"
echo "============================================================"
