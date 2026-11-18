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
#                  task has been seen stopped. Each run names what it makes after itself (the time, its process
#                  and a random number), so what carries that name is this run's own and nothing else's: its
#                  cleanup touches that name only, also when an answer was lost, and two inventories started
#                  together cannot remove each other's task, log or definition.
#                  The app's service, tasks and task definitions are never changed.
#   --cleanup      removes what interrupted inventories left behind. An inventory whose task has not stopped is
#                  left alone and named: it ends by itself, and --cleanup can be run again afterwards.
# Reading is not lock-free: the exact row counts take the ordinary read lock on each table, as any query does,
# waiting at most 5 seconds for it and running at most 120 seconds per statement.
# The database's credentials are never printed and its address is masked: a connection that fails is reported
# as one of a fixed list of causes, and a query's error has any server address replaced before it is printed.
set -euo pipefail
REGION=us-east-2
CLUSTER=testrobin
PROJECT=testrobin
DB_INSTANCE="${PROJECT}-db"
PREFIX="${PROJECT}-db-inventory"   # every inventory's task definition family and log begin with this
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
NAME="${PREFIX}-$(date -u +%Y%m%dT%H%M%SZ)-$$-${RANDOM}"   # this run's own family and log: nobody else has this name

tasks_of() {  # $1 a family: every task of it ECS still knows, as "<arn> <lastStatus>" lines; fails on a failed read.
  # Both desired states: a task told to stop is gone from the default listing while it may still run.
  local desired arns arn status
  for desired in RUNNING STOPPED; do
    arns=$(aws ecs list-tasks --cluster "$CLUSTER" --family "$1" --desired-status "$desired" --region "$REGION" \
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
definitions_of() {  # $1 a family's whole name, $2 a status: its task definitions, one per line; fails on a failed read.
  # ECS matches the whole family name here, whatever the option is called: a beginning of a name finds nothing
  # (read from the account on 2026-11-18).
  local out
  out=$(aws ecs list-task-definitions --family-prefix "$1" --status "$2" --region "$REGION" \
          --query 'taskDefinitionArns[]' --output text) || return 1
  printf '%s\n' "$out" | tr '\t' '\n' | grep -v '^None$' | grep . || true
}
logs_of() {  # $1 a family or the prefix: the log groups that begin with it, one per line; fails on a failed read
  local out
  out=$(aws logs describe-log-groups --log-group-name-prefix "/ecs/$1" --region "$REGION" \
          --query 'logGroups[].logGroupName' --output text) || return 1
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
      aws ecs stop-task --cluster "$CLUSTER" --task "$arn" --reason "inventory cleanup" --region "$REGION" >/dev/null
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
      [ "$state" = ACTIVE ] && aws ecs deregister-task-definition --task-definition "$td" --region "$REGION" >/dev/null
      aws ecs delete-task-definitions --task-definitions "$td" --region "$REGION" >/dev/null
    done
  done
  aws logs delete-log-group --log-group-name "/ecs/$1" --region "$REGION" 2>/dev/null
  return 0
}
inventories() {  # every inventory that has a task definition or a log, by its name, one per line; fails on a failed read
  # Families are found by the listing that does take a beginning of a name (ListTaskDefinitionFamilies); each one's
  # definitions are then asked for by its whole name. A log without a definition, and a definition without a log,
  # both count.
  local f l
  f=$(aws ecs list-task-definition-families --family-prefix "${PREFIX}-" --status ALL --region "$REGION" \
        --query 'families[]' --output text) || return 1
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
    say "remove it with: make db-inventory ARGS=--cleanup"
    [ "$status" = 0 ] && status=1
  else
    say "removed what the inventory created (checked): its task stopped, no log, no task definition left to remove (ECS finishes deleting a definition in its own time)"
  fi
  exit "$status"
}

if [ "$MODE" = cleanup ]; then
  ALL=$(inventories) || { rm -rf "$WORK"; die "could not read which inventories left something; nothing was removed"; }
  STATUS=0
  FOUND=0
  for one in $ALL; do
    [ -n "$(left_of "$one")" ] || continue      # a family ECS still lists while it finishes deleting it: nothing to do
    FOUND=1
    remove_one "$one" leave || STATUS=1
    LEFT=$(left_of "$one")
    if [ -n "$LEFT" ]; then say "LEFT BEHIND: ${LEFT//$'\n'/; }"; STATUS=1; else say "$one: removed (checked)"; fi
  done
  [ "$FOUND" = 1 ] || say "nothing of an inventory was found"
  [ "$STATUS" = 0 ] || say "an inventory whose task has not stopped ends by itself; run this again afterwards"
  rm -rf "$WORK"
  exit "$STATUS"
fi
OTHERS=$(inventories) || { rm -rf "$WORK"; die "could not read whether another inventory's resources exist; nothing was made"; }
[ -z "$OTHERS" ] || say "note: another inventory's resources exist (${OTHERS//$'\n'/, }); they are not touched. If none is running, remove them with: make db-inventory ARGS=--cleanup"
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
around "schedules (by name; what each one targets is not read here)" aws scheduler list-schedules --region "$REGION" --query 'Schedules[].{name:Name,state:State}' --output json
around "rules (by name; what each one targets is not read here)" aws events list-rules --region "$REGION" --query 'Rules[].{name:Name,state:State,schedule:ScheduleExpression}' --output json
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
around "task-definitions-given-the-database (the latest active revision of each family only; older revisions are not read)" with_database
running_definitions() {  # the task definition of every task running in the cluster now; fails on a failed read
  local arns arn
  arns=$(aws ecs list-tasks --cluster "$CLUSTER" --desired-status RUNNING --region "$REGION" --query 'taskArns[]' --output text) || return 1
  for arn in $arns; do
    [ "$arn" = None ] && continue
    # ECS answers a task it cannot describe with an empty list and a reason, and no error: only a task that is
    # named back with its definition counts, anything else makes the section unreadable.
    aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$arn" --region "$REGION" --output json | python3 -I -c 'import json, sys
want = sys.argv[1]
answer = json.load(sys.stdin)
named = [t for t in answer.get("tasks") or [] if t.get("taskArn") == want and t.get("taskDefinitionArn")]
if len(named) != 1 or answer.get("failures"):
    why = ((answer.get("failures") or [{}])[0].get("reason")) or "no answer about it"
    sys.stderr.write("\nthe task %s was listed but ECS did not describe it (%s)\n" % (want.split("/")[-1], why))
    sys.exit(1)
print(named[0]["taskDefinitionArn"])' "$arn" || return 1
  done
}
around "task-definitions-of-running-tasks (what runs now, whatever its revision)" running_definitions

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
