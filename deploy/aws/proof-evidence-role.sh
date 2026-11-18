#!/usr/bin/env bash
# REQ-481 clause 3 (the plan, revision 5, section 2 item 2: "the exact behaviour (an
# existing, a missing and a denied key) is proven live with the task role in step 1, before anything relies on it").
#   (no argument)  runs one disposable task with the app's role testrobin-task-role, on regular capacity beside the
#                  app, whose container makes real calls with that role and prints each answer:
#                    allowed   writing, reading back and listing its own object under runs/_proof/<id>/
#                    missing   an object under runs/ that does not exist answers "not found" (NoSuchKey, 404),
#                              never "denied"
#                    conditional  the writes backend/evidence_store.py depends on (REQ-481 plan, section 2 item
#                              3): creating an object only if it is not there, and replacing it only if it is
#                              still the version read; each is allowed once and then refused with S3's
#                              PreconditionFailed (412), which is what the store takes for "someone else wrote"
#                    denied    reading an object that exists outside runs/ (this script puts it there first, with
#                              this machine's credentials, under _proof-outside/: a missing one would answer
#                              "not found" whatever the role may read, because the role may list its bucket, as
#                              the first live run showed on 2026-11-17), writing outside runs/, deleting its own
#                              object, listing the account's buckets, another bucket of the account (when one
#                              exists), a secret in SSM
#                    ecs       (since 2026-11-18) asking ECS about a task of TestRobin's own cluster is allowed:
#                              the app's running task answers with its status, and a task that does not exist
#                              answers MISSING, not an error, which is what the app's sweep reads as "gone";
#                              a task of another cluster and listing tasks are denied
#                  The answers are read from the task's log and judged here; with this machine's credentials the
#                  script also reads that the object was stored encrypted. Every answer is printed, then PASS or
#                  FAIL. What the run made is removed at the end, also on failure, and checked: first its task is
#                  stopped and seen stopped (its last status, not only what ECS was asked for); only then go the
#                  task definition, the log, and every version of the objects under runs/_proof/ (a prefix no run
#                  uses: a run's id is a UUID) and under _proof-outside/ (where the role is tried outside runs/,
#                  and which holds something only if it was wrongly allowed). While a task is not confirmed
#                  stopped, those are kept and named, with a non-zero status. ECS deletes a task definition in its
#                  own time, up to an hour: the run says so instead of calling it gone. A run starts only when
#                  no task of an earlier proof is still running or stopping, nothing else of one exists but such
#                  a queued task definition, and every one of those reads answered. The app's service, tasks and
#                  task definitions, the role and the bucket's settings are never changed.
#   --cleanup      removes what an interrupted run left behind, with the same check.
set -euo pipefail
REGION=us-east-2
CLUSTER=testrobin
PROJECT=testrobin
ROLE="${PROJECT}-task-role"
NAME="${PROJECT}-evidence-proof"   # the task definition family and its log
PREFIX="runs/_proof/"              # the proof's own objects
OUTSIDE="_proof-outside/"          # where the role must be refused; with PREFIX the only keys this script ever deletes
IMAGE=public.ecr.aws/aws-cli/aws-cli:2.40.3
PAUSE="${PROOF_PAUSE:-10}"         # seconds between looks at the task or its log
LIMIT="${PROOF_LIMIT:-60}"         # looks per wait, at most

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
say() { echo "$(date -u +%H:%M:%SZ) $*"; }

MODE=prove
[ $# -le 1 ] || die "too many arguments (usage: proof-evidence-role.sh [--cleanup])"
case "${1:-}" in
  "") ;;
  --cleanup) MODE=cleanup ;;
  *) die "unknown argument: $1 (usage: proof-evidence-role.sh [--cleanup])" ;;
esac
for t in aws python3; do command -v "$t" >/dev/null || die "$t is needed"; done
WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"
BUCKET="${PROJECT}-evidence-${ACCOUNT}"
cause() { grep -m 1 '[^[:space:]]' "$1" | head -c 300; }   # the CLI writes a blank line before every error

proof_versions() {  # every version and delete marker under the proof's two prefixes, as "<key> <version id>" lines
  local p
  for p in "$PREFIX" "$OUTSIDE"; do  # the second holds something only if the role was wrongly allowed to write there
    aws s3api list-object-versions --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --prefix "$p" \
      --region "$REGION" --output json | python3 -I -c 'import json, sys
text = sys.stdin.read()
d = json.loads(text) if text.strip() else {}
for item in (d.get("Versions") or []) + (d.get("DeleteMarkers") or []):
    print(item["Key"], item["VersionId"])' || return 1
  done
}

proof_tasks() {  # every task of the proof's family ECS still knows, as "<arn> <lastStatus>" lines; fails on a failed read.
  # Both desired states are asked for: a task that was told to stop has the desired status STOPPED while it may
  # still run, and the default listing (desired RUNNING) no longer shows it.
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
queued_definitions() {  # task definitions ECS is deleting (DELETE_IN_PROGRESS): not gone yet, and nothing more to do.
  # One per line; fails when the read fails, so a failed read is never an empty list.
  local out
  out=$(aws ecs list-task-definitions --family-prefix "$NAME" --status DELETE_IN_PROGRESS --region "$REGION" \
          --query 'taskDefinitionArns[]' --output text 2>/dev/null) || return 1
  printf '%s\n' "$out" | tr '\t' '\n' | grep -v '^None$' | grep . || true
}

leftovers() {  # what of a proof exists, one line each. A read that fails is named as well, never taken for absence.
  # A task counts until its last status is STOPPED. A task definition that ECS is deleting is not listed here: it is
  # named apart (queued_definitions), since ECS may take up to an hour and nothing more can be done about it.
  local state tds logs tasks vers
  if tasks=$(proof_tasks 2>/dev/null); then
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
  if vers=$(proof_versions 2>/dev/null); then
    [ -z "$vers" ] || echo "objects under ${PREFIX} or ${OUTSIDE}: $(printf '%s\n' "$vers" | wc -l | tr -d ' ') version(s)"
  else
    echo "objects under ${PREFIX} or ${OUTSIDE} (unreadable)"
  fi
}

cleanup() {
  # shellcheck disable=SC2319  # in the EXIT trap $? is the status that ended the run; called for --cleanup it is 0
  local status=$? left=() state td item key ver arn last open queued
  set +e
  say "cleanup"
  # First every task of the proof is stopped, and seen stopped: until then its log, its task definition and its
  # objects stay, so nothing a running task still uses or writes is removed under it.
  if open=$(proof_tasks 2>/dev/null); then   # a read that fails stops nothing here and is met again just below
    while read -r arn last; do
      [ -n "$arn" ] && [ "$last" != STOPPED ] || continue
      aws ecs stop-task --cluster "$CLUSTER" --task "$arn" --reason "proof cleanup" --region "$REGION" >/dev/null
    done <<< "$open"
  fi
  open=unreadable
  for _ in $(seq 1 "$LIMIT"); do
    if open=$(proof_tasks 2>/dev/null); then
      open=$(printf '%s\n' "$open" | grep -v ' STOPPED$' | grep .) || { open=""; break; }
    else
      open=unreadable
    fi
    sleep "$PAUSE"
  done
  if [ -n "$open" ]; then
    say "the proof's tasks are not confirmed stopped (${open//$'\n'/; }): its log, task definition and objects are kept"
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
    # Only keys under the proof's two prefixes, each by its exact version: nothing of a run is ever named here.
    # The listing is complete before the first deletion, so no listing runs while objects go.
    if item=$(proof_versions 2>/dev/null); then
      while read -r key ver; do
        case "$key" in "$PREFIX"*|"$OUTSIDE"*) ;; *) continue ;; esac
        aws s3api delete-object --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --key "$key" \
          --version-id "$ver" --region "$REGION" >/dev/null
      done <<< "$item"
    fi
  fi
  while IFS= read -r item; do left+=("$item"); done < <(leftovers)
  # Read once more for the closing line; a read that fails here is left unknown, never "none" (R1).
  if queued=$(queued_definitions); then
    queued=$(printf '%s' "$queued" | tr '\n' ' ')
  elif [[ " ${left[*]-} " != *"task definitions being deleted (unreadable)"* ]]; then
    left+=("task definitions being deleted (unreadable)")
  fi
  rm -rf "$WORK"
  if [ "${#left[@]}" -gt 0 ]; then
    say "LEFT BEHIND: ${left[*]}"
    say "remove it with: make proof-evidence-role ARGS=--cleanup"
    [ "$status" = 0 ] && status=1
  elif [ -n "${queued// /}" ]; then
    say "removed what the proof created (checked): tasks stopped, no log, no objects. ECS is still deleting its task definition, which can take up to an hour and needs nothing more: ${queued}"
  else
    say "removed everything the proof created (checked)"
  fi
  exit "$status"
}

if [ "$MODE" = cleanup ]; then cleanup; fi
LEFT=$(leftovers)
if [ -n "$LEFT" ]; then
  rm -rf "$WORK"
  printf '%s\n' "$LEFT" | sed 's/^/  /' >&2
  die "a previous proof left the above behind, or it could not be checked; nothing was made or removed. Remove it with: make proof-evidence-role ARGS=--cleanup"
fi
if ! QUEUED=$(queued_definitions); then   # it answered a moment ago, inside leftovers; a failure now is unknown too (R1)
  rm -rf "$WORK"
  die "could not read which task definitions ECS is still deleting; nothing was made or removed"
fi
QUEUED=$(printf '%s' "$QUEUED" | tr '\n' ' ')
[ -z "${QUEUED// /}" ] || say "note: ECS is still deleting an earlier proof's task definition (nothing to do): ${QUEUED}"
# What the proof stands on, read before anything is made: the bucket is this account's and the role exists.
aws s3api head-bucket --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --region "$REGION" >/dev/null \
  2>"$WORK/read.err" || { c=$(cause "$WORK/read.err"); rm -rf "$WORK"; die "the bucket ${BUCKET} cannot be read (${c}); run make setup-evidence first"; }
ROLE_ARN=$(aws iam get-role --role-name "$ROLE" --query Role.Arn --output text 2>"$WORK/read.err") \
  || { c=$(cause "$WORK/read.err"); rm -rf "$WORK"; die "the role ${ROLE} cannot be read (${c}); run make setup-evidence first"; }
need "$ROLE_ARN" "the role's ARN"
trap cleanup EXIT

say "### setup: ${NAME} (nothing of the app changes) ###"
EXEC_ARN=$(aws iam get-role --role-name "${PROJECT}-exec-role" --query Role.Arn --output text)  # read only: pulls and logs
need "$EXEC_ARN" "the app's execution role"
SUBNETS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" \
  --query 'LoadBalancers[0].AvailabilityZones[].SubnetId' --output text | tr '\t' ',')
need "$SUBNETS" "the subnets"
TASK_SG=$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${PROJECT}-task-sg" --region "$REGION" \
  --query 'SecurityGroups[0].GroupId' --output text)
need "$TASK_SG" "the task security group"
# Another bucket of this account, if there is one, for the denied call that names it.
OTHER=$(aws s3api list-buckets --query "Buckets[?Name!='${BUCKET}'].Name | [0]" --output text) || die "could not list the account's buckets"
[ "$OTHER" != None ] || OTHER=""
# The app's own running task, if there is one, for the role to ask ECS about; and a task that never existed.
APP_TASK=$(aws ecs list-tasks --cluster "$CLUSTER" --service-name "$PROJECT" --desired-status RUNNING --region "$REGION" \
  --query 'taskArns[0]' --output text) || die "could not list the app's tasks"
[ "$APP_TASK" != None ] || APP_TASK=""
GONE_TASK="arn:aws:ecs:${REGION}:${ACCOUNT}:task/${CLUSTER}/00000000000000000000000000000000"
OTHER_TASK="arn:aws:ecs:${REGION}:${ACCOUNT}:task/not-${CLUSTER}/00000000000000000000000000000000"
ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
KEY="${PREFIX}${ID}/object"
OUTKEY="${OUTSIDE}${ID}"
# An object outside runs/ for the role to be refused: only an object that exists can show a denied read.
printf '%s\n' "$ID" > "$WORK/outside"
aws s3api put-object --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --key "$OUTKEY" --body "$WORK/outside" \
  --region "$REGION" >/dev/null
aws logs create-log-group --log-group-name "/ecs/${NAME}" --region "$REGION"

# The container's program: plain sh, each call's status and whole answer on one line each.
# shellcheck disable=SC2016  # expanded in the container, not here
PROGRAM='set -f
d=${TMPDIR:-/tmp}
t() { n=$1; shift; out=$("$@" 2>&1); rc=$?; set -- $out; echo "CASE $n rc=$rc $*"; }
echo "$ID" > "$d/f"
t put aws s3api put-object --bucket "$BUCKET" --key "$KEY" --body "$d"/f
t get aws s3api get-object --bucket "$BUCKET" --key "$KEY" "$d"/g
[ "$(cat "$d/g" 2>/dev/null)" = "$ID" ]; echo "CASE same rc=$?"
t list aws s3api list-objects-v2 --bucket "$BUCKET" --prefix "${KEY%object}" --query "Contents[].Key" --output text
t missing-get aws s3api get-object --bucket "$BUCKET" --key "${KEY%object}missing" "$d"/m
t missing-head aws s3api head-object --bucket "$BUCKET" --key "${KEY%object}missing"
once="${KEY%object}once"
t create aws s3api put-object --bucket "$BUCKET" --key "$once" --body "$d"/f --if-none-match "*"
t create-again aws s3api put-object --bucket "$BUCKET" --key "$once" --body "$d"/f --if-none-match "*"
etag=$(aws s3api head-object --bucket "$BUCKET" --key "$once" --query ETag --output text 2>/dev/null)
echo "$ID second" > "$d/f2"
t replace aws s3api put-object --bucket "$BUCKET" --key "$once" --body "$d"/f2 --if-match "$etag"
t replace-stale aws s3api put-object --bucket "$BUCKET" --key "$once" --body "$d"/f --if-match "$etag"
t outside-get aws s3api get-object --bucket "$BUCKET" --key "$OUTKEY" "$d"/o
t outside-put aws s3api put-object --bucket "$BUCKET" --key "$OUTKEY-put" --body "$d"/f
t delete aws s3api delete-object --bucket "$BUCKET" --key "$KEY"
t buckets aws s3api list-buckets
t ssm aws ssm get-parameter --name /testrobin/CONTROL_SECRET
if [ -n "$OTHER" ]; then t other-bucket aws s3api list-objects-v2 --bucket "$OTHER" --max-keys 1; fi
if [ -n "$APP_TASK" ]; then t ecs-own aws ecs describe-tasks --cluster "$CLUSTER_NAME" --tasks "$APP_TASK" --query "tasks[0].lastStatus" --output text; fi
t ecs-missing aws ecs describe-tasks --cluster "$CLUSTER_NAME" --tasks "$GONE_TASK" --query "failures[0].reason" --output text
t ecs-other-cluster aws ecs describe-tasks --cluster "not-$CLUSTER_NAME" --tasks "$OTHER_TASK"
t ecs-list aws ecs list-tasks --cluster "$CLUSTER_NAME"
echo "CASE done rc=0"'
python3 -I -c 'import json, sys
name, exec_arn, role_arn, image, program, region, bucket, key, run_id, other, outkey, cluster, app, gone, far = sys.argv[1:16]
env = {"AWS_DEFAULT_REGION": region, "BUCKET": bucket, "KEY": key, "ID": run_id, "OTHER": other, "OUTKEY": outkey,
       "CLUSTER_NAME": cluster, "APP_TASK": app, "GONE_TASK": gone, "OTHER_TASK": far}
print(json.dumps({"family": name, "requiresCompatibilities": ["FARGATE"], "networkMode": "awsvpc",
  "cpu": "256", "memory": "512", "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
  "executionRoleArn": exec_arn, "taskRoleArn": role_arn,
  "containerDefinitions": [{"name": "proof", "image": image, "essential": True,
    "entryPoint": ["sh", "-c"], "command": [program],
    "environment": [{"name": k, "value": v} for k, v in sorted(env.items())],
    "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": "/ecs/" + name,
      "awslogs-region": region, "awslogs-stream-prefix": "proof"}}}]}))' \
  "$NAME" "$EXEC_ARN" "$ROLE_ARN" "$IMAGE" "$PROGRAM" "$REGION" "$BUCKET" "$KEY" "$ID" "$OTHER" "$OUTKEY" \
  "$CLUSTER" "$APP_TASK" "$GONE_TASK" "$OTHER_TASK" > "$WORK/taskdef.json"
TD=$(aws ecs register-task-definition --cli-input-json "file://${WORK}/taskdef.json" --region "$REGION" \
  --query taskDefinition.taskDefinitionArn --output text)
need "$TD" "the proof's task definition"
TASK=$(aws ecs run-task --cluster "$CLUSTER" --task-definition "$TD" --count 1 \
  --capacity-provider-strategy capacityProvider=FARGATE,weight=1 \
  --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${TASK_SG}],assignPublicIp=ENABLED}" \
  --region "$REGION" --query 'tasks[0].taskArn' --output text)
need "$TASK" "the proof's task"
say "task started: ${TASK##*/} with the role ${ROLE}; other bucket named: ${OTHER:-none in this account, that case is not tried}; the app's task asked about: ${APP_TASK:-none is running, that case is not tried}"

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
  aws logs get-log-events --log-group-name "/ecs/${NAME}" --log-stream-name "proof/proof/${TASK##*/}" \
    --start-from-head --region "$REGION" --query 'events[].message' --output json 2>/dev/null \
    | python3 -I -c 'import json, sys
text = sys.stdin.read()
print("\n".join(json.loads(text) if text.strip() else []))' > "$WORK/log.txt" || true
  grep -q '^CASE done ' "$WORK/log.txt" && break
  sleep "$PAUSE"
done
SSE=$(aws s3api head-object --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --key "$KEY" --region "$REGION" \
  --query ServerSideEncryption --output text 2>/dev/null) || SSE=unreadable

say "### the role's answers ###"
sed 's/^/  /' "$WORK/log.txt"
echo "  stored object's encryption (read with this machine's credentials): ${SSE}"
FAILED=0
python3 -I - "$WORK/log.txt" "$OTHER" "$APP_TASK" <<'PY' || FAILED=1
import re, sys
lines = [l for l in open(sys.argv[1]).read().splitlines() if l.startswith("CASE ")]
seen = {}
said = {}
for l in lines:
    _, name, rc, *rest = l.split(" ")
    code = re.search(r"An error occurred \(([^)]*)\)", " ".join(rest))
    seen[name] = (rc, code.group(1) if code else "")
    said[name] = " ".join(rest)
want = {"put": ("rc=0", ""), "get": ("rc=0", ""), "same": ("rc=0", ""), "list": ("rc=0", ""),
        "missing-get": ("rc=254", "NoSuchKey"), "missing-head": ("rc=254", "404"),
        "create": ("rc=0", ""), "create-again": ("rc=254", "PreconditionFailed"),
        "replace": ("rc=0", ""), "replace-stale": ("rc=254", "PreconditionFailed"),
        "outside-get": ("rc=254", "AccessDenied"), "outside-put": ("rc=254", "AccessDenied"),
        "delete": ("rc=254", "AccessDenied"), "buckets": ("rc=254", "AccessDenied"),
        "ssm": ("rc=254", "AccessDeniedException"), "done": ("rc=0", ""),
        "ecs-missing": ("rc=0", ""), "ecs-other-cluster": ("rc=254", "AccessDeniedException"),
        "ecs-list": ("rc=254", "AccessDeniedException")}
if sys.argv[2]:
    want["other-bucket"] = ("rc=254", "AccessDenied")
if sys.argv[3]:
    want["ecs-own"] = ("rc=0", "")
bad = [f"{n}: wanted {w}, got {seen.get(n, 'no answer')}" for n, w in want.items() if seen.get(n) != w]
if seen.get("ecs-missing") == ("rc=0", "") and said.get("ecs-missing") != "MISSING":
    bad.append(f"ecs-missing: wanted the answer MISSING, got {said.get('ecs-missing')!r}")
if sys.argv[3] and seen.get("ecs-own") == ("rc=0", "") and not re.fullmatch(r"[A-Z_]+", said.get("ecs-own", "")):
    bad.append(f"ecs-own: wanted the task's status, got {said.get('ecs-own')!r}")
for b in bad:
    print("  NOT AS EXPECTED " + b)
sys.exit(1 if bad else 0)
PY
[ "$EXIT_CODE" = 0 ] || { echo "  NOT AS EXPECTED the container's exit code: ${EXIT_CODE}"; FAILED=1; }
[ "$SSE" = AES256 ] || { echo "  NOT AS EXPECTED the stored object's encryption: ${SSE}"; FAILED=1; }
if [ "$FAILED" = 0 ]; then
  say "PASS: with real calls the role writes and reads only under runs/ in its bucket and may list that bucket's keys; a missing object answers not found; conditional writes hold once and are then refused (PreconditionFailed); of ECS it may ask about its own cluster's tasks, and one that does not exist answers MISSING; everything else tried is denied"
else
  say "FAIL: see the lines above"
fi
exit "$FAILED"
