#!/usr/bin/env bash
# REQ-594 phase 2, step 3 (the step 3 design, section 1: "to verify live in step 3"):
# what ECS task scale-in protection does for a real task, proved on a disposable service beside the app.
#   (no argument)  creates testrobin-protection-proof: a role that may protect tasks in the cluster, a task
#                  definition of a small public Python image whose only job is to protect its own task for
#                  PROOF_MINUTES through the ECS agent, and a service of one task on spot capacity. Then:
#                  1. Scale-in. The desired count goes to 0 while the task is protected: the task must keep
#                     running while its protection lasts, and stop after it expires. Meanwhile the script asks
#                     ECS from outside to protect it again and records the answer (AWS documents a refusal,
#                     DEPLOYMENT_BLOCKED, while more tasks are protected than the desired count).
#                  2. A deployment. With one protected task running, a new deployment starts: the new task must
#                     start beside it, and the protected one must keep running until its protection expires.
#                  Every observation is printed with its time, then PASS or FAIL per step. Everything the run
#                  created is removed at the end, also when a step fails. The app's service, tasks, task
#                  definitions, roles and load balancer are never changed.
#   --cleanup      removes what an interrupted run left behind.
set -euo pipefail
REGION=us-east-2
CLUSTER=testrobin
NAME=testrobin-protection-proof   # the role, the task definition family, the service and its log
IMAGE=public.ecr.aws/docker/library/python:3.13-alpine
MINUTES="${PROOF_MINUTES:-5}"     # how long the task protects itself (ECS allows 1 to 2880)
PAUSE="${PROOF_PAUSE:-15}"        # seconds between observations
LIMIT="${PROOF_LIMIT:-60}"        # observations per wait, at most

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
say() { echo "$(date -u +%H:%M:%SZ) $*"; }
exists() { "$@" >/dev/null 2>&1; }

MODE=prove
[ $# -le 1 ] || die "too many arguments (usage: proof-task-protection.sh [--cleanup])"
case "${1:-}" in
  "") ;;
  --cleanup) MODE=cleanup ;;
  *) die "unknown argument: $1 (usage: proof-task-protection.sh [--cleanup])" ;;
esac
command -v aws >/dev/null || die "aws is needed"
WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"

proof_tasks() {  # the disposable service's tasks that ECS wants running, one per line
  aws ecs list-tasks --cluster "$CLUSTER" --service-name "$NAME" --desired-status RUNNING --region "$REGION" \
    --query 'taskArns[]' --output text 2>/dev/null | tr '\t' '\n' | grep . || true
}
task_status() { aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$1" --region "$REGION" --query 'tasks[0].lastStatus' --output text; }
protection() {  # "<enabled> <expiry epoch>" of one task; the expiry is 0 when there is none
  aws ecs get-task-protection --cluster "$CLUSTER" --tasks "$1" --region "$REGION" \
    --query 'protectedTasks[0].[protectionEnabled,expirationDate]' --output text \
    | python3 -I -c 'import datetime, sys
on, _, until = sys.stdin.read().strip().partition("\t")
try:
    at = int(datetime.datetime.fromisoformat(until.replace("Z", "+00:00")).timestamp())
except ValueError:
    at = 0
print(on, at)'
}

cleanup() {
  set +e
  say "cleanup"
  for t in $(proof_tasks); do
    aws ecs update-task-protection --cluster "$CLUSTER" --tasks "$t" --no-protection-enabled --region "$REGION" >/dev/null
  done
  if [ "$(aws ecs describe-services --cluster "$CLUSTER" --services "$NAME" --region "$REGION" \
          --query 'services[0].status' --output text)" = ACTIVE ]; then
    aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --desired-count 0 --region "$REGION" >/dev/null
    aws ecs delete-service --cluster "$CLUSTER" --service "$NAME" --force --region "$REGION" >/dev/null
  fi
  for td in $(aws ecs list-task-definitions --family-prefix "$NAME" --region "$REGION" --query 'taskDefinitionArns[]' --output text 2>/dev/null); do
    aws ecs deregister-task-definition --task-definition "$td" --region "$REGION" >/dev/null
    aws ecs delete-task-definitions --task-definitions "$td" --region "$REGION" >/dev/null
  done
  aws logs delete-log-group --log-group-name "/ecs/${NAME}" --region "$REGION" 2>/dev/null
  aws iam delete-role-policy --role-name "$NAME" --policy-name "$NAME" 2>/dev/null
  aws iam delete-role --role-name "$NAME" 2>/dev/null
  rm -rf "$WORK"
  say "removed everything the proof created"
}

if [ "$MODE" = cleanup ]; then cleanup; exit 0; fi
if exists aws iam get-role --role-name "$NAME" \
   || [ "$(aws ecs describe-services --cluster "$CLUSTER" --services "$NAME" --region "$REGION" \
          --query 'services[0].status' --output text 2>/dev/null)" = ACTIVE ]; then
  rm -rf "$WORK"
  die "a previous proof left ${NAME} behind; run: make proof-task-protection ARGS=--cleanup"
fi
trap cleanup EXIT

say "### setup: ${NAME} (nothing of the app changes) ###"
EXEC_ARN=$(aws iam get-role --role-name testrobin-exec-role --query Role.Arn --output text)  # read only: pulls and logs
need "$EXEC_ARN" "the app's execution role"
SUBNETS=$(aws elbv2 describe-load-balancers --names testrobin-alb --region "$REGION" \
  --query 'LoadBalancers[0].AvailabilityZones[].SubnetId' --output text | tr '\t' ',')
need "$SUBNETS" "the subnets"
TASK_SG=$(aws ec2 describe-security-groups --filters Name=group-name,Values=testrobin-task-sg --region "$REGION" \
  --query 'SecurityGroups[0].GroupId' --output text)
need "$TASK_SG" "the task security group"
cat > "$WORK/trust.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"},
  "Action": "sts:AssumeRole"}]}
JSON
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow",
  "Action": ["ecs:UpdateTaskProtection", "ecs:GetTaskProtection"],
  "Resource": "arn:aws:ecs:${REGION}:${ACCOUNT}:task/${CLUSTER}/*"}]}
JSON
aws iam create-role --role-name "$NAME" --assume-role-policy-document "file://${WORK}/trust.json" \
  --description "Disposable: REQ-594 proof of ECS task protection" >/dev/null
aws iam put-role-policy --role-name "$NAME" --policy-name "$NAME" --policy-document "file://${WORK}/policy.json"
ROLE_ARN=$(aws iam get-role --role-name "$NAME" --query Role.Arn --output text)
need "$ROLE_ARN" "the proof's role"
aws logs create-log-group --log-group-name "/ecs/${NAME}" --region "$REGION"
# The container protects its own task through the ECS agent, then waits.
PROGRAM='import json, os, time, urllib.request
r = urllib.request.Request(os.environ["ECS_AGENT_URI"] + "/task-protection/v1/state", method="PUT",
    data=json.dumps({"ProtectionEnabled": True, "ExpiresInMinutes": int(os.environ["MINUTES"])}).encode(),
    headers={"Content-Type": "application/json"})
print(urllib.request.urlopen(r, timeout=10).read().decode(), flush=True)
while True: time.sleep(30)'
python3 -I -c 'import json, sys
print(json.dumps({"family": sys.argv[1], "requiresCompatibilities": ["FARGATE"], "networkMode": "awsvpc",
  "cpu": "256", "memory": "512", "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
  "executionRoleArn": sys.argv[2], "taskRoleArn": sys.argv[3],
  "containerDefinitions": [{"name": "proof", "image": sys.argv[4], "essential": True,
    "command": ["python", "-c", sys.argv[5]], "environment": [{"name": "MINUTES", "value": sys.argv[6]}],
    "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": "/ecs/" + sys.argv[1],
      "awslogs-region": sys.argv[7], "awslogs-stream-prefix": "proof"}}}]}))' \
  "$NAME" "$EXEC_ARN" "$ROLE_ARN" "$IMAGE" "$PROGRAM" "$MINUTES" "$REGION" > "$WORK/taskdef.json"
TD=""
for _ in 1 2 3 4 5 6; do  # a new role takes a few seconds before ECS may pass it
  TD=$(aws ecs register-task-definition --cli-input-json "file://${WORK}/taskdef.json" --region "$REGION" \
    --query taskDefinition.taskDefinitionArn --output text 2>/dev/null) && break
  sleep "$PAUSE"
done
need "$TD" "the proof's task definition"
aws ecs create-service --cluster "$CLUSTER" --service-name "$NAME" --task-definition "$TD" --desired-count 1 \
  --capacity-provider-strategy capacityProvider=FARGATE_SPOT,weight=1 \
  --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
  --region "$REGION" >/dev/null
say "service created: ${NAME}, one task, protecting itself for ${MINUTES} min"

wait_protected() {  # echo the arn of a running, protected task other than $1 (if given)
  local t on until
  for _ in $(seq 1 "$LIMIT"); do
    for t in $(proof_tasks); do
      [ "$t" = "${1:-}" ] && continue
      [ "$(task_status "$t")" = RUNNING ] || continue
      read -r on until < <(protection "$t")
      if [ "$on" = True ]; then echo "$t $until"; return 0; fi
    done
    sleep "$PAUSE"
  done
  return 1
}
FAILED=0
verdict() { if [ "$1" = 0 ]; then say "PASS: $2"; else say "FAIL: $2"; FAILED=1; fi; }

watch_until_expiry() {  # $1 the task, $2 its expiry: running throughout its protection, stopped after it
  local t=$1 until=$2 s now broke=0 stopped=""
  for _ in $(seq 1 "$LIMIT"); do
    s=$(task_status "$t"); now=$(date -u +%s)
    if [ "$now" -lt $((until - 5)) ]; then
      say "  ${t##*/} ${s}, protected for $((until - now)) s more"
      [ "$s" = RUNNING ] || broke=1   # stopped or stopping while still protected
    elif [ "$s" = STOPPED ] || [ "$s" = DEPROVISIONING ] || [ "$s" = STOPPING ]; then
      stopped=1; say "  ${t##*/} ${s}, $((now - until)) s after its protection expired"; break
    else
      say "  ${t##*/} ${s}, protection expired $((now - until)) s ago"
    fi
    sleep "$PAUSE"
  done
  [ "$broke" = 0 ] && [ -n "$stopped" ]
}

say "### 1. scale-in while protected ###"
read -r A A_UNTIL < <(wait_protected) || die "the task did not protect itself (see the log /ecs/${NAME})"
say "task $(basename "$A") running and protected until $(date -u -r "$A_UNTIL" +%H:%M:%SZ 2>/dev/null || date -u -d "@$A_UNTIL" +%H:%M:%SZ)"
aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --desired-count 0 --region "$REGION" >/dev/null
say "desired count 0"
ANSWER=$(aws ecs update-task-protection --cluster "$CLUSTER" --tasks "$A" --protection-enabled \
  --expires-in-minutes "$MINUTES" --region "$REGION" --query '[length(protectedTasks), failures[0].reason]' \
  --output text 2>&1 || true)
say "re-protecting it from outside with desired count 0 answered: ${ANSWER}"
read -r _ A_UNTIL < <(protection "$A")   # an accepted re-protection moves the expiry
set +e; watch_until_expiry "$A" "$A_UNTIL"; verdict $? "a protected task outlives a scale-in to 0 and stops after its protection expires"; set -e

say "### 2. a deployment while protected ###"
aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --desired-count 1 --region "$REGION" >/dev/null
read -r B B_UNTIL < <(wait_protected "$A") || die "no new protected task after the scale-out"
say "task $(basename "$B") running and protected; a new deployment starts"
aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --force-new-deployment --region "$REGION" >/dev/null
set +e
read -r _ _ < <(wait_protected "$B"); started=$?
verdict "$started" "the deployment starts its new task beside the protected one"
watch_until_expiry "$B" "$B_UNTIL"; verdict $? "the protected task of the old deployment keeps running until its protection expires"
set -e
say "### result ###"
[ "$FAILED" = 0 ] && say "every step passed" || { say "a step failed: see FAIL above"; exit 1; }
