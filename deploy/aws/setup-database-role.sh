#!/usr/bin/env bash
# REQ-594 phase 2, step 5 (the step 5 db plan, sections 14 and 15): the application's
# role and its database inside the cluster that `make setup-database` made. The app is not touched, nothing points
# at the cluster afterwards either, and /testrobin/DATABASE_URL is neither read nor written.
#   (no argument)  1. With this machine's credentials, before anything is written: the cluster is this setup's own
#                  (setup-database.sh --status says "as set up" for every part) and is not tagged as used in
#                  production; tags that cannot be read refuse as well.
#                  2. The application's next connection string (the role runrobin, a new credential from the
#                  system's random source, the cluster's writer endpoint, port 5432, the database testrobin) is
#                  stored as a SecureString in /testrobin/DATABASE_URL_NEXT: created only, never replaced, never
#                  printed, never read back here. One that exists is used as it is; a write that fails or whose
#                  answer is lost is followed by a read of whether it exists, never by a second credential.
#                  3. One disposable task beside the app (regular capacity, no task role; the execution role
#                  injects the master's string and the next one) runs setup-database-role.task.sh: it checks both
#                  strings against this cluster's endpoint, connects as the master through the cluster's resume,
#                  checks which server it is on, reads what exists and refuses a role or database that does not
#                  fit with everything left as found, makes or sets the role with the rights the master really has,
#                  makes the database, and reads everything back on the role's own read-only connection.
#                  What the run made in ECS (a task definition, a log) is removed at the end, also on failure,
#                  after its task has been seen stopped; each run's name is its own (time, process, random number).
#                  Safe to repeat before the move.
#   --check        only reads: the same guards, no parameter is written (a missing one is reported), and the task
#                  runs with read-only sessions and makes or sets nothing.
#   --cleanup      removes what interrupted runs left behind in ECS and the logs; a run whose task has not stopped
#                  is left alone and named.
# There is no --remove: the role and the empty database go with the cluster (make setup-database ARGS=--remove,
# before the move), which removes the parameter too.
set -euo pipefail
REGION=us-east-2
PROJECT=testrobin
ECS_CLUSTER="$PROJECT"
DB_CLUSTER="$PROJECT"
WRITER="${PROJECT}-1"
ROLE=runrobin
DATABASE="$PROJECT"
PORT=5432
ADMIN_PARAM="/${PROJECT}/DATABASE_ADMIN_URL"
NEXT_PARAM="/${PROJECT}/DATABASE_URL_NEXT"
USED_TAG="${PROJECT}:used-in-production"
PREFIX="${PROJECT}-db-role"          # every run's task definition family and log begin with this
IMAGE=public.ecr.aws/docker/library/postgres:16.13   # the server's version; arm64 exists
PAUSE="${ROLE_SETUP_PAUSE:-10}"      # seconds between looks at the task or its log
LIMIT="${ROLE_SETUP_LIMIT:-90}"      # looks per wait, at most: 15 minutes, longer than the longest the program can take
                                     # (its deadline of 480 s, the call running then, and one call of cleanup: 780 s)
export AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""
HERE=$(cd "$(dirname "$0")" && pwd)

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
say() { echo "$(date -u +%H:%M:%SZ) $*"; }
cause() { grep -m 1 '[^[:space:]]' "$1" | head -c 300; }   # the CLI writes a blank line before every error

MODE=apply
[ $# -le 1 ] || die "too many arguments (usage: setup-database-role.sh [--check|--cleanup])"
case "${1:-}" in
  "") ;;
  --check) MODE=check ;;
  --cleanup) MODE=cleanup ;;
  *) die "unknown argument: $1 (usage: setup-database-role.sh [--check|--cleanup])" ;;
esac
for t in aws python3; do command -v "$t" >/dev/null || die "$t is needed"; done
[ -f "${HERE}/setup-database-role.task.sh" ] || die "the task's program is missing beside this script"
WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || { rm -rf "$WORK"; die "aws is not configured"; }
need "$ACCOUNT" "AWS account id"
NAME="${PREFIX}-$(date -u +%Y%m%dT%H%M%SZ)-$$-${RANDOM}"   # this run's own family and log: nobody else has this name

# --- what a run makes in ECS and the logs, and its removal: the inventory's rules (deploy/aws/db-inventory.sh) ----------
tasks_of() {  # $1 a family: every task of it ECS still knows, as "<arn> <lastStatus>" lines; fails on a failed read
  local desired arns arn status
  for desired in RUNNING STOPPED; do   # both: a task told to stop is gone from the default listing while it may still run
    arns=$(aws ecs list-tasks --cluster "$ECS_CLUSTER" --family "$1" --desired-status "$desired" \
             --query 'taskArns[]' --output text) || return 1
    for arn in $arns; do
      [ "$arn" = None ] && continue
      status=$(aws ecs describe-tasks --cluster "$ECS_CLUSTER" --tasks "$arn" --query 'tasks[0].lastStatus' --output text) || return 1
      [ -n "$status" ] && [ "$status" != None ] || return 1
      echo "$arn $status"
    done
  done
}
definitions_of() {  # $1 a family's WHOLE name (ECS matches the whole name here), $2 a status; fails on a failed read
  local out
  out=$(aws ecs list-task-definitions --family-prefix "$1" --status "$2" --query 'taskDefinitionArns[]' --output text) || return 1
  printf '%s\n' "$out" | tr '\t' '\n' | grep -v '^None$' | grep . || true
}
logs_of() {  # $1 a family or the prefix: the log groups that begin with it; fails on a failed read
  local out
  out=$(aws logs describe-log-groups --log-group-name-prefix "/ecs/$1" --query 'logGroups[].logGroupName' --output text) || return 1
  printf '%s\n' "$out" | tr '\t' '\n' | grep -v '^None$' | grep . || true
}
left_of() {  # $1 a family: what of it exists, one line each; a read that fails is named, never taken for absence
  local state tds logs tasks
  if tasks=$(tasks_of "$1" 2>/dev/null); then
    tasks=$(printf '%s\n' "$tasks" | grep -v ' STOPPED$' | tr '\n' ' ')
    [ -z "${tasks// /}" ] || echo "$1: tasks not stopped: ${tasks}"
  else
    echo "$1: tasks (unreadable)"
  fi
  for state in ACTIVE INACTIVE; do
    if tds=$(definitions_of "$1" "$state" 2>/dev/null); then
      [ -z "$tds" ] || echo "$1: task definitions ${state}: ${tds//$'\n'/ }"
    else
      echo "$1: task definitions ${state} (unreadable)"
    fi
  done
  if logs=$(logs_of "$1" 2>/dev/null); then
    [ -z "$logs" ] || echo "$1: log group ${logs//$'\n'/ }"
  else
    echo "$1: log group (unreadable)"
  fi
}
remove_one() {  # $1 a family, $2 "stop" to stop its tasks first (this run's own) or "leave" (another run's may be at work)
  local arn last open td state
  if [ "$2" = stop ] && open=$(tasks_of "$1" 2>/dev/null); then
    while read -r arn last; do
      [ -n "$arn" ] && [ "$last" != STOPPED ] || continue
      aws ecs stop-task --cluster "$ECS_CLUSTER" --task "$arn" --reason "database role setup cleanup" >/dev/null
    done <<< "$open"
  fi
  open=unreadable
  for _ in $(seq 1 "$LIMIT"); do
    if open=$(tasks_of "$1" 2>/dev/null); then
      open=$(printf '%s\n' "$open" | grep -v ' STOPPED$' | grep .) || { open=""; break; }
    else
      open=unreadable
    fi
    [ "$2" = stop ] || break            # another run's task is not waited for
    sleep "$PAUSE"
  done
  if [ -n "$open" ]; then
    say "$1: its tasks are not confirmed stopped (${open//$'\n'/; }): its log and task definition are kept"
    return 1
  fi
  for state in ACTIVE INACTIVE; do
    for td in $(definitions_of "$1" "$state" 2>/dev/null); do
      [ "$state" = ACTIVE ] && aws ecs deregister-task-definition --task-definition "$td" >/dev/null
      aws ecs delete-task-definitions --task-definitions "$td" >/dev/null
    done
  done
  aws logs delete-log-group --log-group-name "/ecs/$1" 2>/dev/null
  return 0
}
runs() {  # every run of this script that has a task definition or a log, by its name; fails on a failed read
  local f l
  f=$(aws ecs list-task-definition-families --family-prefix "${PREFIX}-" --status ALL --query 'families[]' --output text) || return 1
  l=$(logs_of "${PREFIX}-") || return 1
  { printf '%s\n' "$f" | tr '\t' '\n' | grep -v '^None$'; printf '%s\n' "$l" | sed 's#^/ecs/##'; } | grep . | sort -u || true
}
cleanup() {  # at the end of a run: only what carries this run's own name
  # shellcheck disable=SC2319  # in the EXIT trap $? is the status that ended the run
  local status=$? left
  set +e
  say "cleanup"
  remove_one "$NAME" stop
  left=$(left_of "$NAME")
  rm -rf "$WORK"
  if [ -n "$left" ]; then
    say "LEFT BEHIND: ${left//$'\n'/; }"
    say "remove it with: make setup-database-role ARGS=--cleanup"
    [ "$status" = 0 ] && status=1
  else
    say "removed what this run created in ECS and the logs (checked): its task stopped, no log, no task definition left to remove"
  fi
  exit "$status"
}

if [ "$MODE" = cleanup ]; then
  ALL=$(runs) || { rm -rf "$WORK"; die "could not read which runs left something; nothing was removed"; }
  STATUS=0; FOUND=0
  for one in $ALL; do
    [ -n "$(left_of "$one")" ] || continue      # a family ECS still lists while it finishes deleting it: nothing to do
    FOUND=1
    remove_one "$one" leave || STATUS=1
    LEFT=$(left_of "$one")
    if [ -n "$LEFT" ]; then say "LEFT BEHIND: ${LEFT//$'\n'/; }"; STATUS=1; else say "$one: removed (checked)"; fi
  done
  [ "$FOUND" = 1 ] || say "nothing of a run was found"
  [ "$STATUS" = 0 ] || say "a run whose task has not stopped ends by itself; run this again afterwards"
  rm -rf "$WORK"
  exit "$STATUS"
fi

# --- 1. the guards, before anything is written ---------------------------------------------------------------------------
say "### the cluster (read only) ###"
bash "${HERE}/setup-database.sh" --status >"$WORK/status.txt" 2>"$WORK/status.err" \
  || { cat "$WORK/status.txt"; rm -rf "$WORK"; die "the cluster's status could not be read: $(cause "$WORK/status.err")"; }
sed 's/^/  /' "$WORK/status.txt"
if grep -q -E 'NOT as set up|missing|unreadable' "$WORK/status.txt" || [ "$(grep -c 'as set up' "$WORK/status.txt")" != 6 ]; then
  rm -rf "$WORK"; die "the cluster is not as make setup-database leaves it (six parts 'as set up'); nothing was written"
fi
TAGS=$(aws rds list-tags-for-resource --resource-name "arn:aws:rds:${REGION}:${ACCOUNT}:cluster:${DB_CLUSTER}" \
         --query 'TagList[].Key' --output text 2>"$WORK/read.err") \
  || { why=$(cause "$WORK/read.err"); rm -rf "$WORK"; die "the cluster's tags could not be read (${why}); nothing was written"; }
for t in $TAGS; do
  [ "$t" != "$USED_TAG" ] || { rm -rf "$WORK"; die "the cluster is tagged as used in production: the role's credential is the app's now and is not set here"; }
done
ENDPOINT=$(aws rds describe-db-clusters --db-cluster-identifier "$DB_CLUSTER" --query 'DBClusters[0].Endpoint' --output text 2>"$WORK/read.err") \
  || { why=$(cause "$WORK/read.err"); rm -rf "$WORK"; die "the cluster's writer endpoint could not be read (${why})"; }
need "$ENDPOINT" "the cluster has no writer endpoint"
say "the cluster is this setup's own, not used in production; its writer endpoint is read"

# --- 2. the application's next connection string: created only ------------------------------------------------------------
param_type() {  # prints the parameter's type, or nothing when it is absent; fails on a failed read
  local out
  out=$(aws ssm describe-parameters --parameter-filters "Key=Name,Option=Equals,Values=${NEXT_PARAM}" \
          --query 'Parameters[].Type' --output text 2>"$WORK/read.err") || return 1
  [ "$out" = None ] && out=""
  printf '%s' "$out"
}
say "### the parameter ${NEXT_PARAM} ###"
TYPE=$(param_type) || { why=$(cause "$WORK/read.err"); rm -rf "$WORK"; die "whether the parameter exists could not be read (${why}); nothing was written"; }
if [ -z "$TYPE" ]; then
  [ "$MODE" = apply ] || { rm -rf "$WORK"; die "the parameter is missing: nothing is made yet (run without --check)"; }
  python3 -I - >"$WORK/param.json" <<PY
import json, secrets
print(json.dumps({"Name": "${NEXT_PARAM}", "Type": "SecureString", "Overwrite": False,
                  "Value": "postgresql://${ROLE}:" + secrets.token_urlsafe(33) + "@${ENDPOINT}:${PORT}/${DATABASE}"}))
PY
  if aws ssm put-parameter --cli-input-json "file://${WORK}/param.json" >/dev/null 2>"$WORK/put.err"; then
    say "written (create-only; never printed, never read back here)"
  else
    say "the write did not confirm ($(cause "$WORK/put.err")); reading whether the parameter exists"
  fi
  rm -f "$WORK/param.json"
  TYPE=$(param_type) || { why=$(cause "$WORK/read.err"); rm -rf "$WORK"; die "the parameter could not be read after its write (${why}); run this again: a stored one is used, never replaced"; }
  [ -n "$TYPE" ] || { rm -rf "$WORK"; die "the parameter could not be written; nothing else was done"; }
else
  say "present: used as it is, never replaced (the task checks what it names)"
fi
[ "$TYPE" = SecureString ] || { rm -rf "$WORK"; die "the parameter ${NEXT_PARAM} is not a SecureString (${TYPE}); nothing else was done"; }

# --- 3. the task --------------------------------------------------------------------------------------------------------
OTHERS=$(runs) || { rm -rf "$WORK"; die "could not read whether another run's resources exist; no task was started"; }
[ -z "$OTHERS" ] || say "note: another run's resources exist (${OTHERS//$'\n'/, }); they are not touched. If none is running: make setup-database-role ARGS=--cleanup"
trap cleanup EXIT
say "### the task: ${NAME} (mode ${MODE}; nothing of the app changes) ###"
EXEC_ARN=$(aws iam get-role --role-name "${PROJECT}-exec-role" --query Role.Arn --output text)  # read only: pulls, logs, the two strings
need "$EXEC_ARN" "the app's execution role"
SUBNETS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --query 'LoadBalancers[0].AvailabilityZones[].SubnetId' --output text | tr '\t' ',')
need "$SUBNETS" "the subnets"
TASK_SG=$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${PROJECT}-task-sg" --query 'SecurityGroups[0].GroupId' --output text)
need "$TASK_SG" "the task security group"
aws logs create-log-group --log-group-name "/ecs/${NAME}"
python3 -I - "$NAME" "$EXEC_ARN" "$IMAGE" "$REGION" "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter" "${HERE}/setup-database-role.task.sh" \
  "$MODE" "$ROLE" "$DATABASE" "$ENDPOINT" "$WRITER" "$ADMIN_PARAM" "$NEXT_PARAM" > "$WORK/taskdef.json" <<'PY'
import json, sys
name, exec_arn, image, region, ssm, program, mode, role, database, endpoint, writer, admin, nxt = sys.argv[1:14]
print(json.dumps({"family": name, "requiresCompatibilities": ["FARGATE"], "networkMode": "awsvpc",
  "cpu": "256", "memory": "512", "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
  "executionRoleArn": exec_arn,
  "containerDefinitions": [{"name": "role", "image": image, "essential": True,
    "entryPoint": ["sh", "-c"], "command": [open(program, encoding="utf-8").read()],
    "environment": [{"name": k, "value": v} for k, v in (("ROLE_MODE", mode), ("ROLE_NAME", role), ("ROLE_DB", database),
                                                         ("ROLE_HOST", endpoint), ("ROLE_WRITER", writer))],
    "secrets": [{"name": "ADMIN_URL", "valueFrom": ssm + admin}, {"name": "NEXT_URL", "valueFrom": ssm + nxt}],
    "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": "/ecs/" + name,
      "awslogs-region": region, "awslogs-stream-prefix": "role"}}}]}))
PY
TD=$(aws ecs register-task-definition --cli-input-json "file://${WORK}/taskdef.json" --query taskDefinition.taskDefinitionArn --output text)
need "$TD" "the task definition"
TASK=$(aws ecs run-task --cluster "$ECS_CLUSTER" --task-definition "$TD" --count 1 \
  --capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
  --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
  --query 'tasks[0].taskArn' --output text)
need "$TASK" "the task"
say "task started: ${TASK##*/} (no task role)"
STATUS=""
for _ in $(seq 1 "$LIMIT"); do
  STATUS=$(aws ecs describe-tasks --cluster "$ECS_CLUSTER" --tasks "$TASK" --query 'tasks[0].lastStatus' --output text) || STATUS=unreadable
  [ "$STATUS" = STOPPED ] && break
  sleep "$PAUSE"
done
[ "$STATUS" = STOPPED ] || die "the task did not stop in time (last status: ${STATUS})"
EXIT_CODE=$(aws ecs describe-tasks --cluster "$ECS_CLUSTER" --tasks "$TASK" --query 'tasks[0].containers[0].exitCode' --output text)
say "task stopped, the container's exit code: ${EXIT_CODE}"
: > "$WORK/log.txt"
for _ in $(seq 1 "$LIMIT"); do  # the log can arrive a few seconds after the task stops
  aws logs get-log-events --log-group-name "/ecs/${NAME}" --log-stream-name "role/role/${TASK##*/}" \
    --start-from-head --query 'events[].message' --output json 2>/dev/null \
    | python3 -I -c 'import json, sys
text = sys.stdin.read()
print("\n".join(json.loads(text) if text.strip() else []))' > "$WORK/log.txt" || true
  grep -q '^ROLE done ' "$WORK/log.txt" && break
  sleep "$PAUSE"
done
say "### inside the cluster ###"
sed 's/^/  /' "$WORK/log.txt"
FAILED=0
grep -q -x "ROLE as the plan says (section 14): the role, its database, and nothing more" "$WORK/log.txt" \
  || { echo "  NOT AS EXPECTED: the task did not read everything back as the plan says"; FAILED=1; }
grep -q -x 'ROLE done rc=0' "$WORK/log.txt" || { echo "  NOT AS EXPECTED: the task did not finish (its last line is missing or says a failure)"; FAILED=1; }
[ "$EXIT_CODE" = 0 ] || { echo "  NOT AS EXPECTED: the container's exit code: ${EXIT_CODE}"; FAILED=1; }
if [ "$FAILED" = 0 ] && [ "$MODE" = apply ]; then
  say "DONE: the role ${ROLE} and its empty database ${DATABASE} exist in the cluster and were read back on the role's own connection; its connection string waits in ${NEXT_PARAM}. The app is unchanged and nothing points at the cluster. Next: the rehearsal."
elif [ "$FAILED" = 0 ]; then
  say "CHECKED: the role ${ROLE} and its database ${DATABASE} are as the plan says; nothing was made or set"
else
  say "NOT DONE: see the lines above. Run it again once the cause is known: before the move it is safe to repeat"
fi
exit "$FAILED"
