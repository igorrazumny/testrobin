#!/usr/bin/env bash
# REQ-594 phase 2, step 3 (the step 3 design, section 1: "to verify live in step 3"):
# what ECS task scale-in protection does for a real task, proved on a disposable service beside the app.
#   (no argument)  creates testrobin-protection-proof: a role that may protect tasks in the cluster, a task
#                  definition of a small public Python image whose only job is to protect its own task for
#                  PROOF_MINUTES through the ECS agent, and a service of one task on regular capacity (a spot
#                  reclaim is not covered by protection and would fail the proof for a promise ECS kept). Then:
#                  1. Scale-in. The desired count goes to 0 while the task is protected. The task must be seen
#                     running while its protection lasts, and ECS must begin stopping it no earlier than the
#                     expiry (ECS's own stoppingAt, not the moment we happened to look). Meanwhile the script
#                     asks ECS from outside to protect it again and records the answer (AWS documents a
#                     refusal, DEPLOYMENT_BLOCKED, while more tasks are protected than the desired count).
#                  2. A deployment. With one protected task running, a new deployment starts. The new task must
#                     be seen running beside the old one while the old one is protected, and ECS must begin
#                     stopping the old one no earlier than its expiry.
#                  Every observation is printed with its time, then PASS or FAIL per step. Everything the run
#                  created is removed at the end, also when a step fails, and its absence is checked: anything
#                  left is named and the exit status is not 0. A run starts only when nothing of an earlier proof
#                  exists (service, task definitions, log, role) and every one of those reads answered; otherwise
#                  it makes and removes nothing and names what it found. The app's service, tasks, task
#                  definitions, roles and load balancer are never changed.
#   --cleanup      removes what an interrupted run left behind, with the same check.
set -euo pipefail
REGION=us-east-2
CLUSTER=testrobin
NAME=testrobin-protection-proof   # the role, the task definition family, the service and its log
IMAGE=public.ecr.aws/docker/library/python:3.13-alpine
MINUTES="${PROOF_MINUTES:-5}"     # how long the task protects itself (ECS allows 1 to 2880)
PAUSE="${PROOF_PAUSE:-15}"        # seconds between observations
LIMIT="${PROOF_LIMIT:-60}"        # observations per wait, at most
SKEW=2                            # seconds of clock difference tolerated between ECS's times and ours

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
say() { echo "$(date -u +%H:%M:%SZ) $*"; }
epoch() {  # an ISO time from the AWS CLI on stdin, as epoch seconds; fails without one
  python3 -I -c 'import datetime, sys
v = sys.stdin.read().strip()
try:
    print(int(datetime.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()))
except ValueError:
    sys.exit(1)'
}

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
stopping_at() {  # when ECS began stopping the task, as epoch seconds
  aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$1" --region "$REGION" --query 'tasks[0].stoppingAt' \
    --output text | epoch
}
protection() {  # "<enabled> <expiry epoch>" of one task; fails when the expiry cannot be read
  local on until
  read -r on until < <(aws ecs get-task-protection --cluster "$CLUSTER" --tasks "$1" --region "$REGION" \
    --query 'protectedTasks[0].[protectionEnabled,expirationDate]' --output text) || return 1
  until=$(echo "$until" | epoch) || return 1
  echo "$on $until"
}
service_status() { aws ecs describe-services --cluster "$CLUSTER" --services "$NAME" --region "$REGION" --query 'services[0].status' --output text; }

leftovers() {  # what of a proof exists, one line each: the service unless gone, task definitions, the log, the role.
  # A read that fails is named as well, never taken for absence.
  local svc tds logs state
  svc=$(service_status 2>/dev/null) || svc=unreadable
  case "$svc" in INACTIVE|None) ;; *) echo "service ${NAME} (${svc:-unreadable})" ;; esac
  for state in ACTIVE INACTIVE; do
    tds=$(aws ecs list-task-definitions --family-prefix "$NAME" --status "$state" --region "$REGION" \
            --query 'taskDefinitionArns[]' --output text 2>/dev/null) || tds=unreadable
    [ -z "$tds" ] || [ "$tds" = None ] || echo "task definitions ${state}: ${tds}"
  done
  logs=$(aws logs describe-log-groups --log-group-name-prefix "/ecs/${NAME}" --region "$REGION" \
           --query "logGroups[?logGroupName=='/ecs/${NAME}'].logGroupName" --output text 2>/dev/null) || logs=unreadable
  [ -z "$logs" ] || [ "$logs" = None ] || echo "log group /ecs/${NAME} (${logs})"
  if aws iam get-role --role-name "$NAME" >/dev/null 2>"$WORK/role.err"; then
    echo "role ${NAME}"
  elif ! grep -q NoSuchEntity "$WORK/role.err"; then
    echo "role ${NAME} (could not confirm it is gone)"
  fi
}

cleanup() {
  # shellcheck disable=SC2319  # in the EXIT trap $? is the status that ended the run; called for --cleanup it is 0
  local status=$? left=() svc state td item
  set +e
  say "cleanup"
  for t in $(proof_tasks); do
    aws ecs update-task-protection --cluster "$CLUSTER" --tasks "$t" --no-protection-enabled --region "$REGION" >/dev/null
  done
  svc=$(service_status 2>/dev/null)
  if [ "$svc" = ACTIVE ]; then
    aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --desired-count 0 --region "$REGION" >/dev/null
    aws ecs delete-service --cluster "$CLUSTER" --service "$NAME" --force --region "$REGION" >/dev/null
  fi
  if [ "$svc" = ACTIVE ] || [ "$svc" = DRAINING ]; then
    aws ecs wait services-inactive --cluster "$CLUSTER" --services "$NAME" --region "$REGION"
  fi
  for state in ACTIVE INACTIVE; do
    for td in $(aws ecs list-task-definitions --family-prefix "$NAME" --status "$state" --region "$REGION" \
                  --query 'taskDefinitionArns[]' --output text 2>/dev/null); do
      [ "$td" = None ] && continue
      [ "$state" = ACTIVE ] && aws ecs deregister-task-definition --task-definition "$td" --region "$REGION" >/dev/null
      aws ecs delete-task-definitions --task-definitions "$td" --region "$REGION" >/dev/null
    done
  done
  aws logs delete-log-group --log-group-name "/ecs/${NAME}" --region "$REGION" 2>/dev/null
  aws iam delete-role-policy --role-name "$NAME" --policy-name "$NAME" 2>/dev/null
  aws iam delete-role --role-name "$NAME" 2>/dev/null
  # What is left, checked rather than assumed; a read that fails counts as left.
  while IFS= read -r item; do left+=("$item"); done < <(leftovers)
  rm -rf "$WORK"
  if [ "${#left[@]}" -gt 0 ]; then
    say "LEFT BEHIND: ${left[*]}"
    say "remove it with: make proof-task-protection ARGS=--cleanup"
    [ "$status" = 0 ] && status=1
  else
    say "removed everything the proof created (checked)"
  fi
  exit "$status"
}

if [ "$MODE" = cleanup ]; then cleanup; fi
# Nothing is made, and so nothing is removed, while anything of an earlier proof exists or cannot be checked:
# the cleanup trap removes everything under the proof's names, so it is armed only
# once the full inventory is confirmed empty; an earlier run's log and task definitions stay until --cleanup.
LEFT=$(leftovers)
if [ -n "$LEFT" ]; then
  rm -rf "$WORK"
  printf '%s\n' "$LEFT" | sed 's/^/  /' >&2
  die "a previous proof left the above behind, or it could not be checked; nothing was made or removed. Remove it with: make proof-task-protection ARGS=--cleanup"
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
  --capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
  --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
  --region "$REGION" >/dev/null
say "service created: ${NAME}, one task, protecting itself for ${MINUTES} min"

wait_protected() {  # echo "<arn> <expiry>" of a running, protected task other than $1 (if given)
  local t on until
  for _ in $(seq 1 "$LIMIT"); do
    for t in $(proof_tasks); do
      [ "$t" = "${1:-}" ] && continue
      [ "$(task_status "$t")" = RUNNING ] || continue
      read -r on until < <(protection "$t") || continue
      if [ "$on" = True ]; then echo "$t $until"; return 0; fi
    done
    sleep "$PAUSE"
  done
  return 1
}
FAILED=0
verdict() { if [ "$1" = 0 ]; then say "PASS: $2"; else say "FAIL: $2"; FAILED=1; fi; }

outlives() {  # $1 the task, $2 its protection's expiry; $3 "deployment" when its replacement must be seen beside it
  local t=$1 until=$2 deploying=${3:-} s now new seen=0 overlap=0 broke=0 stopped=0 stopping
  for _ in $(seq 1 "$LIMIT"); do
    s=$(task_status "$t") || { say "  could not read ${t##*/}"; return 1; }
    now=$(date -u +%s)
    if [ "$now" -lt $((until - 5)) ]; then
      if [ "$s" = RUNNING ]; then
        seen=1
        if [ -n "$deploying" ]; then
          for new in $(proof_tasks); do
            [ "$new" != "$t" ] && [ "$(task_status "$new")" = RUNNING ] && overlap=1
          done
        fi
        say "  ${t##*/} RUNNING, protected for $((until - now)) s more$([ "$overlap" = 1 ] && echo ', its replacement running beside it')"
      else
        broke=1
        say "  ${t##*/} ${s} while still protected"
      fi
    fi
    case "$s" in STOPPED|STOPPING|DEPROVISIONING) stopped=1; break ;; esac
    sleep "$PAUSE"
  done
  [ "$stopped" = 1 ] || { say "  ${t##*/} did not stop within the observation limit"; return 1; }
  stopping=$(stopping_at "$t") || { say "  could not read when ECS began stopping ${t##*/}"; return 1; }
  say "  ECS began stopping ${t##*/} $((stopping - until)) s after its protection expired"
  [ "$seen" = 1 ] || say "  ${t##*/} was never seen running while protected"
  [ -z "$deploying" ] || [ "$overlap" = 1 ] \
    || say "  no replacement was seen running beside it while protected (a slow start: try a longer PROOF_MINUTES)"
  [ "$broke" = 0 ] && [ "$seen" = 1 ] && [ "$stopping" -ge $((until - SKEW)) ] && { [ -z "$deploying" ] || [ "$overlap" = 1 ]; }
}

say "### 1. scale-in while protected ###"
read -r A A_UNTIL < <(wait_protected) || die "the task did not protect itself (see the log /ecs/${NAME})"
say "task ${A##*/} running and protected until $(date -u -r "$A_UNTIL" +%H:%M:%SZ 2>/dev/null || date -u -d "@$A_UNTIL" +%H:%M:%SZ)"
aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --desired-count 0 --region "$REGION" >/dev/null
say "desired count 0"
ANSWER=$(aws ecs update-task-protection --cluster "$CLUSTER" --tasks "$A" --protection-enabled \
  --expires-in-minutes "$MINUTES" --region "$REGION" --query '[length(protectedTasks), failures[0].reason]' \
  --output text 2>&1 || true)
say "re-protecting it from outside with desired count 0 answered: ${ANSWER}"
read -r _ A_UNTIL < <(protection "$A") || die "could not read the protection's expiry again"  # an accepted re-protection moves it
set +e; outlives "$A" "$A_UNTIL"; verdict $? "a protected task outlives a scale-in to 0 and ECS stops it only after its protection expires"; set -e

say "### 2. a deployment while protected ###"
aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --desired-count 1 --region "$REGION" >/dev/null
read -r B B_UNTIL < <(wait_protected "$A") || die "no new protected task after the scale-out"
say "task ${B##*/} running and protected; a new deployment starts"
aws ecs update-service --cluster "$CLUSTER" --service "$NAME" --force-new-deployment --region "$REGION" >/dev/null
set +e; outlives "$B" "$B_UNTIL" deployment
verdict $? "a deployment starts its new task beside the protected old one, which ECS stops only after its protection expires"; set -e
say "### result ###"
if [ "$FAILED" = 0 ]; then say "every step passed"; else say "a step failed: see FAIL above"; exit 1; fi
