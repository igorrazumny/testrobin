#!/usr/bin/env bash
# REQ-594 phase 2 step 5 (the step 5 db plan, section 6 step 1): what is in TestRobin's
# database and around it, read before anything is built for the move. It only reads.
#   (no argument)  runs one disposable task beside the app, on regular capacity, with PostgreSQL's own client in the
#                  server's version. The task gets the app's DATABASE_URL from SSM the way the app does (the
#                  execution role injects it; this machine never reads it) and no task role. Its sessions are
#                  read-only by setting, and say so before the first query; a session that is not read-only stops
#                  the inventory. It reads catalogs and counts: schemas, tables with sizes and exact row counts,
#                  sequences with last_value and is_called, large objects, extensions, roles, owners, grants,
#                  default privileges, functions, triggers, row-security policies, settings, encoding and
#                  collation, replication, who is connected, and the migration version. No row of an application
#                  table is printed, and no statement text of another session.
#                  With this machine's credentials it also reads what else in the account could reach or write the
#                  database: the instance, proxies, the database's security group, functions inside the network,
#                  schedules and rules, and task definitions that are given DATABASE_URL.
#                  A section that cannot be read says "unreadable" with the cause; it is never printed as empty.
#                  What the run made (a task definition, a log) is removed at the end, also on failure, after its
#                  task has been seen stopped. The app's service, tasks and task definitions are never changed.
#   --cleanup      removes what an interrupted run left behind, with the same check.
# The database's credentials are never printed and its address is masked: a connection that fails is reported
# as one of a fixed list of causes, and a query's error has any server address replaced before it is printed.
set -euo pipefail
REGION=us-east-2
CLUSTER=testrobin
PROJECT=testrobin
DB_INSTANCE="${PROJECT}-db"
NAME="${PROJECT}-db-inventory"     # the task definition family and its log
IMAGE=public.ecr.aws/docker/library/postgres:16.13   # the server's version (read 2026-11-18); arm64 exists
PAUSE="${INVENTORY_PAUSE:-10}"     # seconds between looks at the task or its log
LIMIT="${INVENTORY_LIMIT:-60}"     # looks per wait, at most

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
say() { echo "$(date -u +%H:%M:%SZ) $*"; }
cause() { grep -m 1 '[^[:space:]]' "$1" | head -c 300; }   # the CLI writes a blank line before every error

MODE="read"
[ $# -le 1 ] || die "too many arguments (usage: db-inventory.sh [--cleanup])"
case "${1:-}" in
  "") ;;
  --cleanup) MODE=cleanup ;;
  *) die "unknown argument: $1 (usage: db-inventory.sh [--cleanup])" ;;
esac
for t in aws python3; do command -v "$t" >/dev/null || die "$t is needed"; done
WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"

own_tasks() {  # every task of this family ECS still knows, as "<arn> <lastStatus>" lines; fails on a failed read.
  # Both desired states: a task told to stop is gone from the default listing while it may still run.
  local desired arns arn status
  for desired in RUNNING STOPPED; do
    arns=$(aws ecs list-tasks --cluster "$CLUSTER" --family "$NAME" --desired-status "$desired" --region "$REGION" \
             --query 'taskArns[]' --output text) || return 1
    for arn in $arns; do
      [ "$arn" = None ] && continue
      status=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$arn" --region "$REGION" \
                 --query 'tasks[0].lastStatus' --output text) || return 1
      [ -n "$status" ] && [ "$status" != None ] || return 1
      echo "$arn $status"
    done
  done
}
queued_definitions() {  # task definitions ECS is still deleting; fails when the read fails, never an empty list then
  local out
  out=$(aws ecs list-task-definitions --family-prefix "$NAME" --status DELETE_IN_PROGRESS --region "$REGION" \
          --query 'taskDefinitionArns[]' --output text 2>/dev/null) || return 1
  printf '%s\n' "$out" | tr '\t' '\n' | grep -v '^None$' | grep . || true
}
leftovers() {  # what of an inventory exists, one line each. A read that fails is named as well, never taken for absence.
  local state tds logs tasks
  if tasks=$(own_tasks 2>/dev/null); then
    tasks=$(printf '%s\n' "$tasks" | grep -v ' STOPPED$' | tr '\n' ' ')
    [ -z "${tasks// /}" ] || echo "tasks not stopped: ${tasks}"
  else
    echo "tasks (unreadable)"
  fi
  for state in ACTIVE INACTIVE; do
    tds=$(aws ecs list-task-definitions --family-prefix "$NAME" --status "$state" --region "$REGION" \
            --query 'taskDefinitionArns[]' --output text 2>/dev/null) || tds=unreadable
    [ -z "$tds" ] || [ "$tds" = None ] || echo "task definitions ${state}: ${tds}"
  done
  queued_definitions >/dev/null 2>&1 || echo "task definitions being deleted (unreadable)"
  logs=$(aws logs describe-log-groups --log-group-name-prefix "/ecs/${NAME}" --region "$REGION" \
           --query "logGroups[?logGroupName=='/ecs/${NAME}'].logGroupName" --output text 2>/dev/null) || logs=unreadable
  [ -z "$logs" ] || [ "$logs" = None ] || echo "log group /ecs/${NAME} (${logs})"
}

cleanup() {
  # shellcheck disable=SC2319  # in the EXIT trap $? is the status that ended the run; called for --cleanup it is 0
  local status=$? left=() state td item arn last open queued
  set +e
  say "cleanup"
  if open=$(own_tasks 2>/dev/null); then   # first the task is stopped and seen stopped; until then its log stays
    while read -r arn last; do
      [ -n "$arn" ] && [ "$last" != STOPPED ] || continue
      aws ecs stop-task --cluster "$CLUSTER" --task "$arn" --reason "inventory cleanup" --region "$REGION" >/dev/null
    done <<< "$open"
  fi
  open=unreadable
  for _ in $(seq 1 "$LIMIT"); do
    if open=$(own_tasks 2>/dev/null); then
      open=$(printf '%s\n' "$open" | grep -v ' STOPPED$' | grep .) || { open=""; break; }
    else
      open=unreadable
    fi
    sleep "$PAUSE"
  done
  if [ -n "$open" ]; then
    say "the inventory's tasks are not confirmed stopped (${open//$'\n'/; }): its log and task definition are kept"
  else
    for state in ACTIVE INACTIVE; do
      for td in $(aws ecs list-task-definitions --family-prefix "$NAME" --status "$state" --region "$REGION" \
                    --query 'taskDefinitionArns[]' --output text 2>/dev/null); do
        [ "$td" = None ] && continue
        [ "$state" = ACTIVE ] && aws ecs deregister-task-definition --task-definition "$td" --region "$REGION" >/dev/null
        aws ecs delete-task-definitions --task-definitions "$td" --region "$REGION" >/dev/null
      done
    done
    aws logs delete-log-group --log-group-name "/ecs/${NAME}" --region "$REGION" 2>/dev/null
  fi
  while IFS= read -r item; do [ -z "$item" ] || left+=("$item"); done <<< "$(leftovers)"
  if queued=$(queued_definitions); then
    queued=$(printf '%s' "$queued" | tr '\n' ' ')
  elif [[ " ${left[*]-} " != *"task definitions being deleted (unreadable)"* ]]; then
    left+=("task definitions being deleted (unreadable)")
  fi
  rm -rf "$WORK"
  if [ "${#left[@]}" -gt 0 ]; then
    say "LEFT BEHIND: ${left[*]}"
    say "remove it with: make db-inventory ARGS=--cleanup"
    [ "$status" = 0 ] && status=1
  elif [ -n "${queued// /}" ]; then
    say "removed what the inventory created (checked): tasks stopped, no log. ECS is still deleting its task definition, which can take up to an hour and needs nothing more: ${queued}"
  else
    say "removed everything the inventory created (checked)"
  fi
  exit "$status"
}

if [ "$MODE" = cleanup ]; then cleanup; fi
LEFT=$(leftovers)
if [ -n "$LEFT" ]; then
  rm -rf "$WORK"
  printf '%s\n' "$LEFT" | sed 's/^/  /' >&2
  die "a previous inventory left the above behind, or it could not be checked; nothing was made or removed. Remove it with: make db-inventory ARGS=--cleanup"
fi
if ! QUEUED=$(queued_definitions); then
  rm -rf "$WORK"
  die "could not read which task definitions ECS is still deleting; nothing was made or removed"
fi
QUEUED=$(printf '%s' "$QUEUED" | tr '\n' ' ')
[ -z "${QUEUED// /}" ] || say "note: ECS is still deleting an earlier inventory's task definition (nothing to do): ${QUEUED}"
trap cleanup EXIT

# --- around the database, with this machine's credentials (read-only calls) ---
around() {  # $1 the section's name, the rest the read; prints its answer, or "unreadable" with the cause
  local name=$1 out; shift
  echo "AROUND ${name}"
  if out=$("$@" 2>"$WORK/read.err"); then
    if [ -z "$out" ] || [ "$out" = None ] || [ "$out" = "[]" ]; then echo "  (none)"; else printf '%s\n' "$out" | sed 's/^/  /'; fi
  else
    echo "  unreadable ($(cause "$WORK/read.err"))"; UNREAD=1
  fi
}
UNREAD=0
say "### around the database (this machine's credentials, reads only) ###"
around instance aws rds describe-db-instances --db-instance-identifier "$DB_INSTANCE" --region "$REGION" --output json \
  --query 'DBInstances[0].{engine:EngineVersion,class:DBInstanceClass,encrypted:StorageEncrypted,public:PubliclyAccessible,backupDays:BackupRetentionPeriod,parameterGroups:DBParameterGroups[].DBParameterGroupName,securityGroups:VpcSecurityGroups[].VpcSecurityGroupId,replicas:ReadReplicaDBInstanceIdentifiers,deletionProtection:DeletionProtection}'
around proxies aws rds describe-db-proxies --region "$REGION" --query 'DBProxies[].DBProxyName' --output json
DB_SG=$(aws rds describe-db-instances --db-instance-identifier "$DB_INSTANCE" --region "$REGION" \
  --query 'DBInstances[0].VpcSecurityGroups[0].VpcSecurityGroupId' --output text 2>/dev/null) || DB_SG=""
if [ -n "$DB_SG" ] && [ "$DB_SG" != None ]; then
  around who-may-connect aws ec2 describe-security-groups --group-ids "$DB_SG" --region "$REGION" --output json \
    --query 'SecurityGroups[0].IpPermissions[].{from:FromPort,to:ToPort,groups:UserIdGroupPairs[].GroupId,ranges:IpRanges[].CidrIp}'
else
  echo "AROUND who-may-connect"; echo "  unreadable (the instance's security group was not read)"; UNREAD=1
fi
around functions-in-a-network aws lambda list-functions --region "$REGION" --output json \
  --query 'Functions[?VpcConfig.VpcId].{name:FunctionName,groups:VpcConfig.SecurityGroupIds}'
around schedules aws scheduler list-schedules --region "$REGION" --query 'Schedules[].{name:Name,state:State}' --output json
around rules aws events list-rules --region "$REGION" --query 'Rules[].{name:Name,state:State,schedule:ScheduleExpression}' --output json
with_database() {  # every active task definition family whose latest revision is given DATABASE_URL; fails on a failed read
  local families family got
  families=$(aws ecs list-task-definition-families --status ACTIVE --region "$REGION" --query 'families[]' --output text) || return 1
  for family in $families; do
    [ "$family" = None ] && continue
    got=$(aws ecs describe-task-definition --task-definition "$family" --region "$REGION" --output text \
            --query 'length(taskDefinition.containerDefinitions[].secrets[?name==`DATABASE_URL`][])') || return 1
    [ "$got" = 0 ] || echo "$family"
  done
}
around task-definitions-given-the-database with_database

# --- inside the database: one disposable task ---
say "### setup: ${NAME} (nothing of the app changes) ###"
EXEC_ARN=$(aws iam get-role --role-name "${PROJECT}-exec-role" --query Role.Arn --output text)  # read only: pulls, logs, the secret
need "$EXEC_ARN" "the app's execution role"
SUBNETS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" \
  --query 'LoadBalancers[0].AvailabilityZones[].SubnetId' --output text | tr '\t' ',')
need "$SUBNETS" "the subnets"
TASK_SG=$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${PROJECT}-task-sg" --region "$REGION" \
  --query 'SecurityGroups[0].GroupId' --output text)
need "$TASK_SG" "the task security group"
aws logs create-log-group --log-group-name "/ecs/${NAME}" --region "$REGION"

python3 -I - "$NAME" "$EXEC_ARN" "$IMAGE" "$REGION" "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${PROJECT}/DATABASE_URL" \
  "$(dirname "$0")/db-inventory.sql" > "$WORK/taskdef.json" <<'PY'
import json, sys
name, exec_arn, image, region, secret, sql_path = sys.argv[1:7]
sql = open(sql_path, encoding="utf-8").read()
# The container's program: plain sh. The address and credentials stay in the environment and in psql's own
# connection; nothing here prints them. A connection that fails is reported by severity and SQLSTATE class only.
program = r'''set -u
d=${TMPDIR:-/tmp}
case "$DATABASE_URL" in
  postgresql+*://*|postgres+*://*) url="postgresql://${DATABASE_URL#*://}" ;;
  postgresql://*|postgres://*) url=$DATABASE_URL ;;
  *) echo "INVENTORY connect rc=1 the value is not a PostgreSQL address"; echo "INVENTORY done rc=1"; exit 1 ;;
esac
export PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=120000 -c lock_timeout=5000"
export PGCONNECT_TIMEOUT=20 PGAPPNAME=testrobin-db-inventory
unset DATABASE_URL
printf '%s' "$INVENTORY_SQL" > "$d/inventory.sql"
if ! psql "$url" -X -w -A -t -c "select 1" >/dev/null 2>"$d/err"; then
  why="a cause not on the list"
  for known in "password authentication failed" "no pg_hba.conf entry" "timeout expired" "Connection refused" \
      "could not translate host name" "does not exist" "SSL" "too many connections"; do
    if grep -q -F "$known" "$d/err"; then why=$known; break; fi
  done
  echo "INVENTORY connect rc=1 ($why)"; echo "INVENTORY done rc=1"; exit 1
fi
ro=$(psql "$url" -X -w -A -t -c "show transaction_read_only" 2>/dev/null)
echo "INVENTORY read-only $ro"
if [ "$ro" != on ]; then echo "INVENTORY done rc=1"; exit 1; fi
# Every section is read even when one fails; a failed one shows its error in place and fails the whole.
psql "$url" -X -w -A -F '|' -P footer=off -f "$d/inventory.sql" > "$d/out" 2>&1; rc=$?
sed -E 's/"[^" ]*\.amazonaws\.com"/"(the database)"/g; s/\(([0-9]{1,3}\.){3}[0-9]{1,3}\)/(address)/g; s#postgres(ql)?://[^ ]*#(address)#g' "$d/out"
if grep -q -E '^psql:.*(ERROR|FATAL):' "$d/out"; then rc=1; fi
echo "INVENTORY done rc=$rc"; exit $rc'''
print(json.dumps({"family": name, "requiresCompatibilities": ["FARGATE"], "networkMode": "awsvpc",
  "cpu": "256", "memory": "512", "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
  "executionRoleArn": exec_arn,
  "containerDefinitions": [{"name": "inventory", "image": image, "essential": True,
    "entryPoint": ["sh", "-c"], "command": [program],
    "environment": [{"name": "INVENTORY_SQL", "value": sql}],
    "secrets": [{"name": "DATABASE_URL", "valueFrom": secret}],
    "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": "/ecs/" + name,
      "awslogs-region": region, "awslogs-stream-prefix": "inventory"}}}]}))
PY
TD=$(aws ecs register-task-definition --cli-input-json "file://${WORK}/taskdef.json" --region "$REGION" \
  --query taskDefinition.taskDefinitionArn --output text)
need "$TD" "the inventory's task definition"
TASK=$(aws ecs run-task --cluster "$CLUSTER" --task-definition "$TD" --count 1 \
  --capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
  --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
  --region "$REGION" --query 'tasks[0].taskArn' --output text)
need "$TASK" "the inventory's task"
say "task started: ${TASK##*/} (no task role; read-only sessions)"

STATUS=""
for _ in $(seq 1 "$LIMIT"); do
  STATUS=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" --region "$REGION" \
    --query 'tasks[0].lastStatus' --output text) || STATUS=unreadable
  [ "$STATUS" = STOPPED ] && break
  sleep "$PAUSE"
done
[ "$STATUS" = STOPPED ] || die "the task did not stop in time (last status: ${STATUS})"
EXIT_CODE=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" --region "$REGION" \
  --query 'tasks[0].containers[0].exitCode' --output text)
say "task stopped, the container's exit code: ${EXIT_CODE}"
: > "$WORK/log.txt"
for _ in $(seq 1 "$LIMIT"); do  # the log can arrive a few seconds after the task stops
  aws logs get-log-events --log-group-name "/ecs/${NAME}" --log-stream-name "inventory/inventory/${TASK##*/}" \
    --start-from-head --region "$REGION" --query 'events[].message' --output json 2>/dev/null \
    | python3 -I -c 'import json, sys
text = sys.stdin.read()
print("\n".join(json.loads(text) if text.strip() else []))' > "$WORK/log.txt" || true
  grep -q '^INVENTORY done ' "$WORK/log.txt" && break
  sleep "$PAUSE"
done

say "### inside the database ###"
sed 's/^/  /' "$WORK/log.txt"
FAILED=0
grep -q '^INVENTORY read-only on$' "$WORK/log.txt" || { echo "  NOT AS EXPECTED: the session did not say it is read-only"; FAILED=1; }
grep -q '^INVENTORY done rc=0$' "$WORK/log.txt" || { echo "  NOT AS EXPECTED: the inventory did not finish (its last line is missing or says a failure)"; FAILED=1; }
[ "$EXIT_CODE" = 0 ] || { echo "  NOT AS EXPECTED: the container's exit code: ${EXIT_CODE}"; FAILED=1; }
[ "$UNREAD" = 0 ] || { echo "  NOT AS EXPECTED: a section around the database was unreadable (see above)"; FAILED=1; }
if [ "$FAILED" = 0 ]; then
  say "DONE: the inventory is complete; nothing was written to the database or changed in the account"
else
  say "INCOMPLETE: see the lines above; what is printed is not the whole inventory"
fi
exit "$FAILED"
