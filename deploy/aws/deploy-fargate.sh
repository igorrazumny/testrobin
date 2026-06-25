#!/usr/bin/env bash
# TestRobin AWS deploy (Fargate, ARM) — the frequent build/resize/redeploy step,
# the AWS analog of deploy-cloudrun.sh. Reuses the existing ECR image unless --build.
# Usage: deploy-fargate.sh [CPU] [MEM] [--build]
#   CPU/MEM are Fargate units (MB). e.g. 1024 2048 = 1 vCPU / 2 GB ; 512 2048 = 0.5 vCPU / 2 GB
set -uo pipefail
REGION=us-east-2
PROJECT=testrobin
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
CPU="${1:-1024}"
MEM="${2:-2048}"
IMAGE_TAG=arm64-test
ECR="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com/${PROJECT}"
IMAGE="${ECR}:${IMAGE_TAG}"
BUILD=0; for a in "$@"; do [ "$a" = "--build" ] && BUILD=1; done

if [ "$BUILD" = "1" ]; then
  echo "### build + push arm64 image ###"
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com" >/dev/null
  docker build --platform linux/arm64 -t "$IMAGE" -f "$ROOT/Dockerfile" "$ROOT"
  docker push "$IMAGE"
else
  echo "### reusing existing image $IMAGE (pass --build to rebuild) ###"
fi

echo "### CloudWatch log group + ECS cluster ###"
aws logs create-log-group --log-group-name "/ecs/${PROJECT}" --region "$REGION" >/dev/null 2>&1 && echo "log group created" || echo "log group exists"
aws ecs create-cluster --cluster-name "$PROJECT" --region "$REGION" >/dev/null 2>&1 && echo "cluster created" || echo "cluster exists"

echo "### register task def (${CPU} cpu / ${MEM} mb, ARM64) ###"
EXEC_ARN=$(aws iam get-role --role-name "${PROJECT}-exec-role" --query 'Role.Arn' --output text)
P="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${PROJECT}"
cat > /tmp/testrobin-taskdef.json <<JSON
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
TD_ARN=$(aws ecs register-task-definition --cli-input-json file:///tmp/testrobin-taskdef.json --region "$REGION" --query 'taskDefinition.taskDefinitionArn' --output text)
echo "task def: $TD_ARN"

echo "### resolve infra IDs ###"
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --region "$REGION" --query 'Vpcs[0].VpcId' --output text)
SUBNETS=$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC" --region "$REGION" --query 'Subnets[].SubnetId' --output text | tr '\t' ',')
TASK_SG=$(aws ec2 describe-security-groups --filters Name=group-name,Values="${PROJECT}-task-sg" Name=vpc-id,Values="$VPC" --region "$REGION" --query 'SecurityGroups[0].GroupId' --output text)
TG_ARN=$(aws elbv2 describe-target-groups --names "${PROJECT}-tg" --region "$REGION" --query 'TargetGroups[0].TargetGroupArn' --output text)
ALB_DNS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" --query 'LoadBalancers[0].DNSName' --output text)

echo "### create or update ECS service ###"
if aws ecs describe-services --cluster "$PROJECT" --services "$PROJECT" --region "$REGION" --query 'services[0].status' --output text 2>/dev/null | grep -q ACTIVE; then
  aws ecs update-service --cluster "$PROJECT" --service "$PROJECT" --task-definition "$TD_ARN" --force-new-deployment --region "$REGION" >/dev/null && echo "service updated"
else
  aws ecs create-service --cluster "$PROJECT" --service-name "$PROJECT" \
    --task-definition "$TD_ARN" --desired-count 1 --launch-type FARGATE \
    --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
    --load-balancers "targetGroupArn=${TG_ARN},containerName=${PROJECT},containerPort=8080" \
    --health-check-grace-period-seconds 180 --region "$REGION" >/dev/null && echo "service created"
fi

echo ""
echo "============================================================"
echo " TestRobin on AWS Fargate (ARM, ${CPU}cpu/${MEM}mb)"
echo " URL:    http://${ALB_DNS}"
echo " Health: http://${ALB_DNS}/health"
echo " Logs:   aws logs tail /ecs/${PROJECT} --region ${REGION} --follow"
echo " (first start pulls the image + seeds the DB; give it ~2-3 min)"
echo "============================================================"
