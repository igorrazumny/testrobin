#!/usr/bin/env bash
# TestRobin AWS deploy (Fargate, ARM): make deploy-app. Since REQ-594's b2.4 it is the BOOTSTRAP deploy of the lifecycle
# owner's contract (the step 6 adapter design, section 9, v .17 and .18): it changes the
# existing service only while ownership is inactive, under a deploy claim on the lifecycle's state item
# (deploy/aws/deploy_claim.py), and waits up to 15 minutes until the new task has settled with its gate closed.
# Usage: deploy-fargate.sh [CPU] [MEM] (--build | --image sha256:<digest>) [--end-runs]
#        deploy-fargate.sh --settle
#   CPU/MEM are Fargate units (MB). e.g. 256 2048 = 0.25 vCPU / 2 GB ; 1024 2048 = 1 vCPU / 2 GB
#   Flags may appear in any position; CPU/MEM are taken from the non-flag positional args.
#   With no size the deploy uses the lean shape (REQ-587 as amended by REQ-594): 0.25 vCPU / 2 GB, always on regular
#   Fargate capacity: --spot is refused (REQ-594 clause 9: the owner starts every later task on the service's capacity);
#   --on-demand is still accepted and means the default.
#   The image is named by its digest on every path: --build builds and pushes it and takes the digest THIS push reports
#   (the registry must show it with both tags the push set); --image sha256:<digest> reuses an image that the registry
#   shows with the tag commit-<the commit being deployed>, a clean build of exactly that commit. Without either, or with
#   both, nothing is done.
#   Every task definition it registers starts with admission closed (ADMISSION_AT_START=closed) and carries the
#   controller's credential and the origin's TLS pair, both required: from the moment the new task has replaced the old
#   one until the owner opens the gate, the app takes no new runs (the bootstrap's attended interval).
#   It refuses, before anything changes and with no override, an item with an owner, a partial or malformed activation,
#   or another run's deploy claim. --settle settles or cancels a claim by what it says (it sends no deployment).
#   Exit: 0 settled (for --settle also: no claim, or a claim under which nothing was sent cancelled); 1 refused; 2 PENDING.
#   --end-runs deploys even when the deploy guard (REQ-594) sees a run in progress, or cannot tell: the deploy
#   replaces the running task, which ends any run on it. Without it, that refuses before anything changes.
#   AGENT_PROVIDER / AGENT_MODEL (environment) choose the agent's provider and model.
#   The default is openai / gpt-5.4; another provider must be given with its model.
#   COMPILE_PROVIDER / COMPILE_MODEL (environment, REQ-605) choose the compiler's the same way; unset, the
#   task gets neither and the compiler stays on openai / gpt-5.4. Providers: openai, anthropic (Claude),
#   dashscope, redpill, moonshot, platform.
#   AGENT_REASONING_EFFORT / COMPILE_REASONING_EFFORT (environment, REQ-599): none, low, medium or high;
#   unset leaves the provider's default (the task gets the variable only when it is set).
# Prerequisite: setup-aws.sh has been run AND the external secrets it lists are set
# (this script pre-flights both and refuses to deploy if anything is missing).
set -uo pipefail
REGION=us-east-2
PROJECT=testrobin
IMAGE_TAG=arm64-test
ROOT=$(cd "$(dirname "$0")/../.." && pwd)

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

# --- deploy shape (REQ-587): flags in any position; CPU/MEM are positional non-flags ---
# Defaults equal the lean shape: the smallest size that holds one headless Chromium run,
# on regular capacity. REQ-594 parks the app by default, so it is up only when someone
# wants it and an interruption is the wrong saving. Idle use is about 135 MB.
CPU=256; MEM=2048; BUILD=0; CAPACITY=FARGATE; END_RUNS=0; SETTLE=0; IMAGE_DIGEST=""
USAGE="usage: deploy-fargate.sh [CPU] [MEM] (--build | --image sha256:<digest>) [--end-runs]  |  deploy-fargate.sh --settle"
pos=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --build) BUILD=1 ;;
    --end-runs) END_RUNS=1 ;;
    --settle) SETTLE=1 ;;
    --on-demand) ;;   # the default: regular capacity
    --spot) die "--spot is refused: the service runs on regular capacity (FARGATE); the lifecycle owner starts every later task on it, and REQ-594's clause 9 says regular capacity, not spot" ;;
    --image) [ "$#" -ge 2 ] || die "--image needs the image's digest: --image sha256:<64 hex digits>"
             IMAGE_DIGEST="$2"; shift ;;
    -*) die "unknown flag: $1 ($USAGE)" ;;
    *) pos+=("$1") ;;
  esac
  shift
done
[ "${#pos[@]}" -ge 1 ] && CPU="${pos[0]}"
[ "${#pos[@]}" -ge 2 ] && MEM="${pos[1]}"
# The agent's provider and model. The ColdVault Platform (provider "platform") was
# stopped on 2026-10-03, so the default is OpenAI direct, as before REQ-541.
# Only OpenAI has a default model. Another provider must come with its model: the
# backend refuses to guess one (REQ-434), and so does this script.
AGENT_PROVIDER="${AGENT_PROVIDER:-openai}"
if [ -z "${AGENT_MODEL:-}" ]; then
  [ "$AGENT_PROVIDER" = "openai" ] \
    || die "AGENT_PROVIDER=${AGENT_PROVIDER} needs AGENT_MODEL as well: there is no default model outside openai"
  AGENT_MODEL=gpt-5.4
fi
# REQ-605: the compiler's provider and model, passed to the task only when chosen (unset: as before)
COMPILE_ENV=""
if [ -n "${COMPILE_PROVIDER:-}" ]; then
  if [ -z "${COMPILE_MODEL:-}" ]; then
    [ "$COMPILE_PROVIDER" = "openai" ] \
      || die "COMPILE_PROVIDER=${COMPILE_PROVIDER} needs COMPILE_MODEL as well: there is no default model outside openai"
    COMPILE_MODEL=gpt-5.4
  fi
  COMPILE_ENV=",
      {\"name\": \"COMPILE_PROVIDER\", \"value\": \"${COMPILE_PROVIDER}\"},
      {\"name\": \"COMPILE_MODEL\", \"value\": \"${COMPILE_MODEL}\"}"
elif [ -n "${COMPILE_MODEL:-}" ]; then
  die "COMPILE_MODEL=${COMPILE_MODEL} needs COMPILE_PROVIDER as well"
fi
# REQ-599: the reasoning effort of the agent's and the compiler's calls, only when set (unset keeps the
# provider's default); a value the backend would refuse stops the deploy before any AWS call.
EFFORT_ENV=""
for EFFORT_VAR in AGENT_REASONING_EFFORT COMPILE_REASONING_EFFORT; do
  EFFORT_VAL="${!EFFORT_VAR:-}"
  [ -z "$EFFORT_VAL" ] && continue
  case "$EFFORT_VAL" in
    none|low|medium|high) ;;
    *) die "${EFFORT_VAR}=${EFFORT_VAL} is not one of none, low, medium, high" ;;
  esac
  EFFORT_ENV="${EFFORT_ENV},
      {\"name\": \"${EFFORT_VAR}\", \"value\": \"${EFFORT_VAL}\"}"
done
# --- end deploy shape ---
command -v python3 >/dev/null || die "python3 is needed for the deploy guard and for reading AWS's answers (REQ-594); nothing was changed"

# REQ-594 b2.4: the deploy's claim on the lifecycle's state item is written by deploy/aws/deploy_claim.py, under the
# repository's own Python (boto3, one attempt per call). --settle does nothing else.
CLAIM_PY="$ROOT/.venv/bin/python"
CLAIM=("$CLAIM_PY" -I "$ROOT/deploy/aws/deploy_claim.py")
[ -x "$CLAIM_PY" ] || die "the repository's Python ($CLAIM_PY, with boto3) is needed for the deploy's claim (REQ-594); nothing was changed"
if [ "$SETTLE" = "1" ]; then
  [ "$BUILD" = "0" ] && [ "$END_RUNS" = "0" ] && [ -z "$IMAGE_DIGEST" ] && [ "${#pos[@]}" -eq 0 ] \
    || die "--settle takes no other argument ($USAGE)"
  exec "${CLAIM[@]}" recover
fi
if [ "$BUILD" = "1" ]; then
  [ -z "$IMAGE_DIGEST" ] || die "--build and --image name two images; give one ($USAGE)"
else
  [ -n "$IMAGE_DIGEST" ] || die "name the image: --build, or --image sha256:<digest> of an image built from this commit ($USAGE); nothing was changed"
  [[ "$IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || die "--image takes a digest, sha256:<64 hex digits>, not '${IMAGE_DIGEST}'"
fi

# --- provider keys (REQ-597 clause 2) ---
# The app gets only the secrets it uses. OpenAI's key in every case: the vision checks
# (backend/grounding.py) and the compiling of an application's context (backend/applications.py)
# call OpenAI directly. The agent's and the compiler's providers' keys as well when those are other
# providers (the names of backend/inference_provider.py). Other keys may stay in SSM; the app never gets them.
provider_key() {  # $1 the variable's name, $2 the provider
  case "$2" in
    openai) echo OPENAI_API_KEY ;;
    anthropic) echo ANTHROPIC_API_KEY ;;
    dashscope) echo DASHSCOPE_API_KEY ;;
    redpill) echo REDPILL_API_KEY ;;
    moonshot) echo MOONSHOT_API_KEY ;;
    platform) echo COLDVAULT_API_KEY ;;
    *) die "$1=$2 is not a provider TestRobin knows (openai, anthropic, dashscope, redpill, moonshot, platform)" ;;
  esac
}
# REQ-597 clause 2 as clarified 2026-11-10: the CloudFront origin secret too, which the app checks on every
# request so that only TestRobin's own distribution reaches it (REQ-594 clause 6, backend/origin_guard.py).
SECRET_NAMES=(DATABASE_URL RUNROBIN_JWT_SECRET RUNROBIN_SEED_PASSWORD OPENAI_API_KEY EDGE_ORIGIN_SECRET)
PROVIDER_KEY=$(provider_key AGENT_PROVIDER "$AGENT_PROVIDER") || exit 1
[ "$PROVIDER_KEY" = OPENAI_API_KEY ] || SECRET_NAMES+=("$PROVIDER_KEY")
if [ -n "${COMPILE_PROVIDER:-}" ]; then
  COMPILE_KEY=$(provider_key COMPILE_PROVIDER "$COMPILE_PROVIDER") || exit 1
  case " ${SECRET_NAMES[*]} " in *" $COMPILE_KEY "*) ;; *) SECRET_NAMES+=("$COMPILE_KEY") ;; esac
fi
# --- end provider keys ---

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws not configured"
need "$ACCOUNT" "AWS account id"
ECR="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com/${PROJECT}"
IMAGE="${ECR}:${IMAGE_TAG}"

echo "### pre-flight: ECR repo + required SSM secrets ###"
# REQ-597 clause 2: exactly what the app gets; REQ-594 b2.4: the controller's credential too (the TLS pair below)
REQUIRED=("${SECRET_NAMES[@]}" CONTROL_SECRET)
missing=()
aws ecr describe-repositories --repository-names "$PROJECT" --region "$REGION" >/dev/null 2>&1 \
  || missing+=("ECR repo '${PROJECT}' — run setup-aws.sh")
for p in "${REQUIRED[@]}"; do
  aws ssm get-parameter --name "/${PROJECT}/$p" --region "$REGION" >/dev/null 2>&1 \
    || missing+=("SSM /${PROJECT}/$p")
done
# REQ-594 b2.4: the origin's TLS pair is required too. Only its metadata is read, never its value: this is the first
# of the two looks of the rule below (the proof comes after it, the second look right before the service's change).
tls_pair_meta() {  # prints "absent", or "version N, modified T" for the one parameter of that exact name; fails on anything else
  local answer
  answer=$(aws ssm describe-parameters --parameter-filters "Key=Name,Option=Equals,Values=/${PROJECT}/ORIGIN_TLS_PAIR" \
    --region "$REGION" --output json) || return 1
  printf '%s' "$answer" | python3 -I -c '
import datetime, json, math, sys
try:
    answer = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
def a_time(value):   # the two forms the CLI gives a timestamp: ISO 8601 text, or seconds since 1970 as a finite number
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(value) and value > 0
    if not isinstance(value, str) or value != value.strip() or "T" not in value:
        return False
    try:
        datetime.datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return False
    return True
found = answer.get("Parameters") if isinstance(answer, dict) else None
if not isinstance(found, list) or answer.get("NextToken"):
    sys.exit(1)                                   # not a whole answer: unknown, never "absent"
if not found:
    print("absent"); sys.exit(0)
one = found[0] if len(found) == 1 and isinstance(found[0], dict) else {}
version, modified = one.get("Version"), one.get("LastModifiedDate")
if (one.get("Name") != sys.argv[1] or one.get("Type") != "SecureString" or isinstance(version, bool)
        or not isinstance(version, int) or version < 1 or not a_time(modified)):
    sys.exit(1)                                   # a time that does not read as one is unknown metadata, as the rest
print("version %d, modified %s" % (version, json.dumps(modified)))' "/${PROJECT}/ORIGIN_TLS_PAIR"
}
TLS_BEFORE=$(tls_pair_meta) || die "could not read whether SSM holds the TLS pair, or its metadata is not whole; the service was not changed"
[ "$TLS_BEFORE" != absent ] || missing+=("SSM /${PROJECT}/ORIGIN_TLS_PAIR (the origin's TLS pair, required since REQ-594 b2.4)")
if [ "${#missing[@]}" -gt 0 ]; then
  echo "FATAL: missing prerequisites — run setup-aws.sh and set the external secrets:" >&2
  for m in "${missing[@]}"; do echo "  - $m" >&2; done
  exit 1
fi
echo "pre-flight OK"

# --- the image's provenance without --build (REQ-594 b2.4; the adapter's contract, section 9, v .18) ---
# The digest named must be in the registry with the tag commit-<the commit being deployed>: a clean build of exactly
# that commit (a -dirty tag is no such provenance). Its tags and push time are shown. A tag is never looked up.
DIGEST=""
if [ "$BUILD" = "0" ]; then
  HEAD_FULL=$(git -C "$ROOT" rev-parse --verify 'HEAD^{commit}') && [[ "$HEAD_FULL" =~ ^[0-9a-f]{40}$ ]] \
    || die "could not read the commit being deployed; nothing was changed"
  SHOWN=$(aws ecr describe-images --repository-name "$PROJECT" --image-ids imageDigest="$IMAGE_DIGEST" --region "$REGION" --output json) \
    || die "the registry does not show the image ${IMAGE_DIGEST}, or could not be read; nothing was changed"
  PROVENANCE=$(printf '%s' "$SHOWN" | python3 -I -c 'import json, sys
answer = json.load(sys.stdin)
found = answer.get("imageDetails") if isinstance(answer, dict) else None
one = found[0] if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else {}
tags = one.get("imageTags") if isinstance(one.get("imageTags"), list) else []
if one.get("imageDigest") != sys.argv[1] or "commit-" + sys.argv[2] not in tags:
    sys.exit(1)
print("tags %s, pushed %s" % (", ".join(sorted(str(t) for t in tags)), one.get("imagePushedAt")))' "$IMAGE_DIGEST" "$HEAD_FULL") \
    || die "the image ${IMAGE_DIGEST} is not shown with the tag commit-${HEAD_FULL}: it is no clean build of the commit being deployed; build it with --build. Nothing was changed"
  DIGEST="$IMAGE_DIGEST"
  echo "image: ${ECR}@${DIGEST} (${PROVENANCE})"
fi
# --- end the image's provenance ---

# --- evidence storage (REQ-481 clause 3; the plan, revision 5, step 1) ---
# The app's own role and its evidence bucket, made and proved by make setup-evidence and make proof-evidence-role.
# Read here, before anything changes. Every task gets the role and the bucket's name: the app saves each run's
# evidence there from its first step (backend/evidence_persist.py), so a task without them would run tests whose
# reports do not survive it. No role, a failed read, or a role without its bucket stops the deploy with nothing
# changed. (Until 2026-11-18 IAM's explicit "no such role" meant a deploy without evidence.)
# The service's own code for a failed call, read from where the CLI puts it: "An error occurred (CODE) when calling
# the OPERATION operation" at the start of the first line with text. The word is not looked for anywhere else in
# the message, which can carry any text, a caller's ARN included.
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}
TASK_ROLE_ARN=""
EVIDENCE_BUCKET=""
EVIDENCE_ERR="$(mktemp)" || die "mktemp failed"
if TASK_ROLE_ARN=$(aws iam get-role --role-name "${PROJECT}-task-role" --query 'Role.Arn' --output text 2>"$EVIDENCE_ERR"); then
  case "$TASK_ROLE_ARN" in
    "arn:aws:iam::${ACCOUNT}:role/${PROJECT}-task-role") ;;
    *) rm -f "$EVIDENCE_ERR"; die "the role ${PROJECT}-task-role read as '${TASK_ROLE_ARN}', not this account's role; nothing was changed" ;;
  esac
  EVIDENCE_BUCKET="${PROJECT}-evidence-${ACCOUNT}"
  if ! aws s3api head-bucket --bucket "$EVIDENCE_BUCKET" --expected-bucket-owner "$ACCOUNT" --region "$REGION" \
      >/dev/null 2>"$EVIDENCE_ERR"; then
    CAUSE=$(grep -m 1 '[^[:space:]]' "$EVIDENCE_ERR" | head -c 300); rm -f "$EVIDENCE_ERR"
    die "the role ${PROJECT}-task-role exists but its bucket ${EVIDENCE_BUCKET} cannot be read (${CAUSE}); nothing was changed. See: make setup-evidence ARGS=--status"
  fi
  echo "evidence: on (role ${PROJECT}-task-role, bucket ${EVIDENCE_BUCKET})"
elif error_code_is "$EVIDENCE_ERR" NoSuchEntity GetRole; then
  rm -f "$EVIDENCE_ERR"
  die "there is no role ${PROJECT}-task-role, so the app could not keep its runs' evidence (REQ-481); nothing was changed. Make it and its bucket first: make setup-evidence"
else
  CAUSE=$(grep -m 1 '[^[:space:]]' "$EVIDENCE_ERR" | head -c 300); rm -f "$EVIDENCE_ERR"
  die "could not tell whether the role ${PROJECT}-task-role exists (${CAUSE}); nothing was changed"
fi
rm -f "$EVIDENCE_ERR"
[ -n "$TASK_ROLE_ARN" ] && [ -n "$EVIDENCE_BUCKET" ] || die "the evidence role or bucket was not read; nothing was changed"
TASK_ROLE_JSON="
  \"taskRoleArn\": \"${TASK_ROLE_ARN}\","
EVIDENCE_ENV=",
      {\"name\": \"EVIDENCE_BUCKET\", \"value\": \"${EVIDENCE_BUCKET}\"}"
# How long ECS waits between asking the container to stop and killing it (its default is 30 s). The app needs, one
# after the other: 10 s until a stopping server closes open connections (backend/serve.py, GRACEFUL), the runs'
# own way out (the browser's stop, and up to 30 s for a report's narrative), and 20 s for the evidence worker to
# store what was handed over (backend/evidence_persist.py, DRAIN_SECONDS). Fargate allows at most 120.
STOP_TIMEOUT=90
# --- end evidence storage ---

# --- the cutover's record (REQ-481 clause 6; the plan, revision 6 and its note) ---
# Rows of runs from before run ownership name no owner; `make end-legacy-runs` ends them once, after it has proved
# that every task from before has stopped. For that proof every deploy, until that step has finished, writes down
# the tasks it is about to replace: one parameter per task under /testrobin/cutover/old-tasks/, created and never
# overwritten, so that no writer reads a list and replaces it. Finished is the step's own marker,
# /testrobin/cutover/finished. Whether it exists is read here, before anything changes; a read that fails stops the
# deploy, since a deploy that wrote nothing down could hide an old task for good.
CUTOVER="/${PROJECT}/cutover"
TASK_ARN_FORM="^arn:aws:ecs:${REGION}:${ACCOUNT}:task/${PROJECT}/[0-9a-f]{32}\$"
CUTOVER_SEEN=$(aws ssm describe-parameters --parameter-filters "Key=Name,Option=Equals,Values=${CUTOVER}/finished" \
  --region "$REGION" --query 'Parameters[].Name' --output text) \
  || die "could not read whether the cutover of REQ-481 is finished (${CUTOVER}/finished); nothing was changed"
case "$CUTOVER_SEEN" in
  "${CUTOVER}/finished") CUTOVER_OPEN=0; echo "cutover: finished (${CUTOVER}/finished); no task is written down" ;;
  ""|None) CUTOVER_OPEN=1; echo "cutover: not finished; the tasks this deploy replaces are written down before the service changes" ;;
  *) die "the read of ${CUTOVER}/finished answered '${CUTOVER_SEEN}', which is neither that parameter nor nothing; nothing was changed" ;;
esac
# The image's commit, as a second tag in the registry: commit-<the full commit id>, or with -dirty when the working
# tree had changes (untracked files too: the build takes them). The step accepts only the first form.
commit_tag() {  # $1 the repository's root; prints the tag; fails when the commit or the tree's state cannot be read
  local full state
  full=$(git -C "$1" rev-parse --verify 'HEAD^{commit}') || return 1
  [[ "$full" =~ ^[0-9a-f]{40}$ ]] || return 1
  # every untracked file is asked for by name: a user's or a repository's status.showUntrackedFiles=no would hide
  # them, and the build takes them all the same
  state=$(git -C "$1" status --porcelain --untracked-files=all) || return 1
  if [ -z "$state" ]; then echo "commit-${full}"; else echo "commit-${full}-dirty"; fi
}
# Every task of the cluster that is not positively stopped, whatever its last status, in both desired states: each
# gets its parameter. A listing or description that fails, an ARN that is not a task of this cluster, a write that
# is neither made nor "already there", or a task missing from the read-back stops the deploy before the service
# changes.
record_old_tasks() {
  local desired out arn all="" stopped="" chunk=() made=0 kept=0 id err seen
  for desired in RUNNING STOPPED; do
    out=$(aws ecs list-tasks --cluster "$PROJECT" --desired-status "$desired" --region "$REGION" \
            --query 'taskArns[]' --output text) || { echo "the cluster's tasks (desired ${desired}) could not be listed" >&2; return 1; }
    all="${all} ${out}"
  done
  local arns=()
  for arn in $all; do
    [ "$arn" = None ] && continue
    [[ "$arn" =~ $TASK_ARN_FORM ]] || { echo "the listing named '${arn}', which is not a task of this cluster" >&2; return 1; }
    case " ${arns[*]-} " in *" ${arn} "*) ;; *) arns+=("$arn") ;; esac
  done
  if [ "${#arns[@]}" -eq 0 ]; then echo "cutover: the cluster has no task to write down"; return 0; fi
  local i=0
  while [ "$i" -lt "${#arns[@]}" ]; do
    chunk=("${arns[@]:$i:100}"); i=$((i + 100))
    # shellcheck disable=SC2016  # the backticks are JMESPath literals
    out=$(aws ecs describe-tasks --cluster "$PROJECT" --tasks "${chunk[@]}" --region "$REGION" \
            --query 'tasks[?lastStatus==`STOPPED`].taskArn' --output text) || { echo "the cluster's tasks could not be described" >&2; return 1; }
    stopped="${stopped} ${out}"
  done
  err=$(mktemp) || return 1
  local open=()
  for arn in "${arns[@]}"; do
    case " $(printf '%s' "$stopped" | tr '\t\n' '  ') " in *" ${arn} "*) continue ;; esac
    open+=("$arn"); id=${arn##*/}
    if aws ssm put-parameter --name "${CUTOVER}/old-tasks/${id}" --type String --value "$arn" --no-overwrite \
         --description "REQ-481: a task from before the cutover; make end-legacy-runs proves it stopped" \
         --region "$REGION" >/dev/null 2>"$err"; then
      made=$((made + 1))
    elif error_code_is "$err" ParameterAlreadyExists PutParameter; then
      kept=$((kept + 1))
    else
      echo "a task could not be written down ($(grep -m 1 '[^[:space:]]' "$err" | head -c 300))" >&2; rm -f "$err"; return 1
    fi
  done
  rm -f "$err"
  if [ "${#open[@]}" -eq 0 ]; then echo "cutover: every task of the cluster is stopped; none to write down"; return 0; fi
  # The read-back is each task's own record, whole: its name, the type String and exactly its ARN as the value. An
  # entry already there that holds anything else is not this task's record; it stops the deploy and is not repaired
  # by overwriting.
  # It is read as JSON and compared field by field: text output does not keep a value's boundaries (a value of
  # several lines can hold a whole made-up row), and a reader that stops at its first match breaks the pipe of a
  # long record.
  seen=$(mktemp) || return 1
  if ! aws ssm get-parameters-by-path --path "${CUTOVER}/old-tasks" --region "$REGION" --output json >"$seen" 2>/dev/null; then
    rm -f "$seen"; echo "the written tasks could not be read back" >&2; return 1
  fi
  if ! python3 -I -c 'import json, sys
answer = json.load(open(sys.argv[1], encoding="utf-8"))
entries = answer["Parameters"]
if not isinstance(entries, list) or answer.get("NextToken"):
    sys.exit(1)
have = {(e.get("Name"), e.get("Type"), e.get("Value")) for e in entries if isinstance(e, dict)}
sys.exit(1 if [a for a in sys.argv[3:] if (sys.argv[2] + "/" + a.rsplit("/", 1)[1], "String", a) not in have] else 0)' \
      "$seen" "${CUTOVER}/old-tasks" "${open[@]}" 2>/dev/null; then
    rm -f "$seen"; echo "a task that was written down is not in the read-back as its own record" >&2; return 1
  fi
  rm -f "$seen"
  echo "cutover: ${#open[@]} task(s) not stopped are written down under ${CUTOVER}/old-tasks/ (${made} new, ${kept} there already); read back"
}
# --- end cutover's record ---

# --- the deploy guard (REQ-594; the protection on plan, revision 2, section 7) ---
# Before anything changes (the build, the push, the log group and cluster, the task definition, the service): this
# deploy replaces the running task, which ends any run on it while task protection stays off (until step 6). The
# guard goes on only on a positive answer that no run is in progress; work, or anything it cannot tell, refuses
# here, unless --end-runs. It sits in this script, so make deploy-app and a direct call are both covered.
command -v python3 >/dev/null || die "python3 is needed for the deploy guard"
GUARD=(python3 -I "$ROOT/deploy/aws/deploy_guard.py" "$PROJECT" "$REGION")
if [ "$END_RUNS" = "1" ]; then GUARD+=(--end-runs); fi
"${GUARD[@]}" || exit 1
# --- end deploy guard ---

# --- the deploy's claim (REQ-594 b2.4; the adapter's contract, section 9, v .17 to .19) ---
# Acquired before the first change: the item read as ONE inactive item without a claim, the service as the one ACTIVE
# service. Until the deployment's request is sent, every stop of this script cancels the claim this run holds (a sent
# claim and another run's claim are never removed); from the request on, the helper settles it or ends PENDING.
# Only a cancel that ends 0 is a resolved cancel (v .19): any other end, one that could not run included, leaves the
# claim possibly held, and the run ends PENDING (2) whatever the step said; both explanations stay printed.
WORK="$(mktemp -d)" || die "mktemp failed"
STATE="$WORK/claim.json"
PRESEND=0
on_exit() {
  local rc=$? kept
  trap - EXIT
  if [ "$PRESEND" = "1" ]; then
    "${CLAIM[@]}" cancel "$STATE"; kept=$?
    if [ "$kept" != "0" ]; then                                    # no proof of a cancel: the claim may still be held
      echo "deploy: PENDING: this run's claim is not known to be cancelled (its cancel ended ${kept}); make deploy-app ARGS=--settle settles or cancels it" >&2
      rc=2
    elif [ "$rc" = "2" ]; then rc=1; fi                            # pending, then cancelled: nothing was sent
  fi
  rm -rf "$WORK"
  exit "$rc"
}
trap on_exit EXIT
PRESEND=1
"${CLAIM[@]}" acquire "$STATE" || exit $?
# --- end the deploy's claim ---

if [ "$BUILD" = "1" ]; then
  echo "### build + push arm64 image ###"
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com" >/dev/null \
    || die "ECR docker login failed"
  # REQ-573 (amended 2026-11-07): the image carries the version the evidence report names,
  # <UTC date>.<short sha of the commit built>, in place of the repository file's stale number.
  SHA="$(git -C "$ROOT" rev-parse --short=7 HEAD)" || die "cannot read the commit for the version stamp"
  COMMIT_TAG=$(commit_tag "$ROOT") || die "cannot read the commit or the working tree's state for the image's commit tag"
  STAMP="$(date -u +%Y.%m.%d).${SHA}"
  echo "version stamp ${STAMP}"
  docker build --platform linux/arm64 --build-arg "TESTROBIN_VERSION=${STAMP}" -t "$IMAGE" -f "$ROOT/Dockerfile" "$ROOT" || die "docker build failed"
  # REQ-594 b2.4: the digest is the one THIS push reports for the tag it pushed; a tag is never looked up afterwards
  pushed() {  # $1 the reference pushed, $2 its tag; shows the push's output and prints the digest it reported
    local out rc
    out=$(docker push "$1" 2>&1); rc=$?
    printf '%s\n' "$out" >&2
    [ "$rc" = "0" ] || return 1
    printf '%s\n' "$out" | sed -n "s/^${2}: digest: \(sha256:[0-9a-f]\{64\}\) size: [0-9][0-9]*\$/\1/p" | tail -1
  }
  DIGEST=$(pushed "$IMAGE" "$IMAGE_TAG") || die "docker push failed; the service was not changed"
  [[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || die "the push did not report the digest of what it pushed; the service was not changed"
  # REQ-481: the commit this image was built from, where the cutover's step reads it (the state before the build)
  docker tag "$IMAGE" "${ECR}:${COMMIT_TAG}" || die "could not tag the image with its commit; the service was not changed"
  PUSHED=$(pushed "${ECR}:${COMMIT_TAG}" "$COMMIT_TAG") || die "could not push the image's commit tag; the service was not changed"
  [ "$PUSHED" = "$DIGEST" ] || die "the commit tag's push reported another digest than the image's; the service was not changed"
  echo "image tagged ${COMMIT_TAG}"
  SHOWN=$(aws ecr describe-images --repository-name "$PROJECT" --image-ids imageDigest="$DIGEST" --region "$REGION" --output json) \
    || die "the registry could not be read for the pushed digest ${DIGEST}; the service was not changed"
  printf '%s' "$SHOWN" | python3 -I -c 'import json, sys
answer = json.load(sys.stdin)
found = answer.get("imageDetails") if isinstance(answer, dict) else None
one = found[0] if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else {}
tags = one.get("imageTags") if isinstance(one.get("imageTags"), list) else []
sys.exit(0 if one.get("imageDigest") == sys.argv[1] and set(sys.argv[2:]) <= set(tags) else 1)' "$DIGEST" "$IMAGE_TAG" "$COMMIT_TAG" \
    || die "the registry does not show the pushed digest ${DIGEST} with both tags this push set (${IMAGE_TAG}, ${COMMIT_TAG}); the service was not changed"
  echo "image: ${ECR}@${DIGEST} (this push, verified in the registry)"
fi

echo "### CloudWatch log group + ECS cluster ###"
aws logs create-log-group --log-group-name "/ecs/${PROJECT}" --region "$REGION" >/dev/null 2>&1 && echo "log group created" || echo "log group exists"
aws ecs create-cluster --cluster-name "$PROJECT" --region "$REGION" >/dev/null 2>&1 && echo "cluster created" || echo "cluster exists"
# --- capacity providers (REQ-587) ---
# Both Fargate capacity providers on the cluster, so the service can run on spot or on demand.
# put-cluster-capacity-providers replaces the cluster's whole provider set and its default,
# so it runs only on a cluster that has none. Any other set is left alone and stops the deploy.
CP_RAW=$(aws ecs describe-clusters --clusters "$PROJECT" --region "$REGION" \
  --query 'clusters[0].capacityProviders' --output text) || die "could not read the cluster's capacity providers"
CP_SET=$(printf '%s\n' "$CP_RAW" | tr '\t ' '\n\n' | grep -v -e '^$' -e '^None$' | sort | tr '\n' ' ' | sed 's/ $//')
case "$CP_SET" in
  "FARGATE FARGATE_SPOT") echo "capacity providers present" ;;
  "")
    aws ecs put-cluster-capacity-providers --cluster "$PROJECT" --capacity-providers FARGATE FARGATE_SPOT \
      --default-capacity-provider-strategy capacityProvider=FARGATE,weight=1 --region "$REGION" >/dev/null \
      || die "could not attach the Fargate capacity providers to the cluster"
    echo "capacity providers attached" ;;
  *) die "cluster ${PROJECT} has capacity providers [${CP_SET}]; this script only attaches FARGATE and FARGATE_SPOT to a cluster that has none. Attach both by hand, then deploy again" ;;
esac
# --- end capacity providers ---

echo "### register task def (${CPU} cpu / ${MEM} mb, ARM64, ${CAPACITY}, agent ${AGENT_PROVIDER}/${AGENT_MODEL}, reasoning effort ${AGENT_REASONING_EFFORT:-provider default}) ###"
EXEC_ARN=$(aws iam get-role --role-name "${PROJECT}-exec-role" --query 'Role.Arn' --output text 2>/dev/null)
need "$EXEC_ARN" "exec role ${PROJECT}-exec-role not found — run setup-aws.sh"
P="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${PROJECT}"
# --- MCP and A2A settings (REQ-063, REQ-064) ---
# MCP is on when SSM has TESTROBIN_MCP_SECRET, A2A when it has TESTROBIN_A2A_KEY (OPERATIONS.md §1e).
# Either needs TESTROBIN_MCP_USER_EMAIL, the user both act as; that email alone is a mistake.
# A mismatch stops the deploy before anything changes. The deploy never reads the values.
AGENT_SECRETS=""
FOUND=$(aws ssm get-parameters --names "/${PROJECT}/TESTROBIN_MCP_SECRET" "/${PROJECT}/TESTROBIN_A2A_KEY" \
  "/${PROJECT}/TESTROBIN_MCP_USER_EMAIL" --region "$REGION" --query 'Parameters[].Name' --output text) \
  || die "could not read the MCP and A2A parameters from SSM"
FOUND=" $(printf '%s' "$FOUND" | tr '\t\n' '  ') "
has() { case "$FOUND" in *" /${PROJECT}/$1 "*) return 0 ;; *) return 1 ;; esac; }
if has TESTROBIN_MCP_SECRET || has TESTROBIN_A2A_KEY; then
  has TESTROBIN_MCP_USER_EMAIL \
    || die "SSM has the MCP secret or the A2A key but not /${PROJECT}/TESTROBIN_MCP_USER_EMAIL, the user they act as; set it"
elif has TESTROBIN_MCP_USER_EMAIL; then
  die "SSM has /${PROJECT}/TESTROBIN_MCP_USER_EMAIL but neither /${PROJECT}/TESTROBIN_MCP_SECRET nor /${PROJECT}/TESTROBIN_A2A_KEY; set one, or remove it"
fi
for n in TESTROBIN_MCP_SECRET TESTROBIN_A2A_KEY TESTROBIN_MCP_USER_EMAIL; do
  if has "$n"; then AGENT_SECRETS="${AGENT_SECRETS},
      {\"name\": \"$n\", \"valueFrom\": \"${P}/$n\"}"; fi
done
if has TESTROBIN_MCP_SECRET; then echo "MCP: on (the address holds /${PROJECT}/TESTROBIN_MCP_SECRET)"
else echo "MCP: off (no /${PROJECT}/TESTROBIN_MCP_SECRET in SSM)"; fi
if has TESTROBIN_A2A_KEY; then echo "A2A: on (key /${PROJECT}/TESTROBIN_A2A_KEY)"
else echo "A2A: off (no /${PROJECT}/TESTROBIN_A2A_KEY in SSM)"; fi
# --- end MCP and A2A settings ---
# --- the lifecycle controller's credential (REQ-594 step 3a; REQ-597 clause 2 as clarified 2026-11-10) ---
# REQUIRED since b2.4 (the owner opens the gate through it): a deploy without it is refused.
FOUND_CONTROL=$(aws ssm get-parameters --names "/${PROJECT}/CONTROL_SECRET" --region "$REGION" \
  --query 'Parameters[].Name' --output text) || die "could not read the controller's parameter from SSM; the service was not changed"
[ "$FOUND_CONTROL" = "/${PROJECT}/CONTROL_SECRET" ] \
  || die "SSM holds no /${PROJECT}/CONTROL_SECRET: the controller's credential is required (REQ-594 b2.4); the service was not changed"
CONTROL_JSON=",
      {\"name\": \"CONTROL_SECRET\", \"valueFrom\": \"${P}/CONTROL_SECRET\"}"
echo "control: on (/${PROJECT}/CONTROL_SECRET)"
# --- end controller's credential ---
# --- the origin's TLS pair (REQ-594 clause 6; the step 2 cert plan section 5) ---
# REQUIRED since b2.4 (its first look is in the pre-flight, above): every task gets it. The rule:
#   The disposable task must load the injected pair successfully. The deploy observes the pair's metadata before the
#   proof and again immediately before updating the service. It proceeds only when both observations are
#   complete, readable and unchanged. This detects an observed change during the deploy; it does not lock the
#   parameter or bind a future task's injected value. Each service task reads the current stored pair when it starts.
#   A later replacement may therefore be unproved by this deploy. If that value does not load, the app refuses to
#   start; there is no fallback to serving without the configured TLS.
# The deploy never reads the pair's value. The proof and the service run the same image, named by the one digest this
# deploy resolved (this push's, or the one named and shown with its provenance): a digest cannot change.
[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || die "the image's digest is not known here; the service was not changed"
TASK_IMAGE="${ECR}@${DIGEST}"
echo "### the TLS pair: proved in a task of its own before the service gets it (REQ-594) ###"
python3 -I "$(cd "$(dirname "$0")" && pwd)/prove_tls_pair.py" "$TASK_IMAGE" \
  || die "the TLS pair was not proved in a task of this image; the service was not changed. Read the lines above; make setup-cert ARGS=--status shows the stored pair"
TLS_JSON=",
      {\"name\": \"ORIGIN_TLS_PAIR\", \"valueFrom\": \"${P}/ORIGIN_TLS_PAIR\"}"
echo "TLS: on (/${PROJECT}/ORIGIN_TLS_PAIR; a task of this image loaded it; metadata observed before the proof: ${TLS_BEFORE})"
# --- end TLS pair ---
# REQ-594 phase 2 step 2: the load balancer's health checks come from inside the VPC and carry no origin
# header; the app exempts exactly those (GET /health on 8080 from these ranges), so it is given the VPC's ranges.
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --region "$REGION" --query 'Vpcs[0].VpcId' --output text)
need "$VPC" "default VPC"
# shellcheck disable=SC2016  # the backticks are JMESPath literals
VPC_CIDRS=$(aws ec2 describe-vpcs --vpc-ids "$VPC" --region "$REGION" \
  --query 'Vpcs[0].CidrBlockAssociationSet[?CidrBlockState.State==`associated`].CidrBlock' --output text | tr '\t' ',')
[[ "$VPC_CIDRS" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+(,[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+)*$ ]] \
  || die "could not read the VPC's address ranges (got '${VPC_CIDRS}')"
SECRETS_JSON=""  # REQ-597 clause 2: the task's secrets are exactly SECRET_NAMES, then the MCP and A2A ones
for n in "${SECRET_NAMES[@]}"; do
  SECRETS_JSON="${SECRETS_JSON:+${SECRETS_JSON},}
      {\"name\": \"$n\", \"valueFrom\": \"${P}/$n\"}"
done
TASKDEF_JSON="$WORK/taskdef.json"
cat > "$TASKDEF_JSON" <<JSON
{
  "family": "${PROJECT}",
  "requiresCompatibilities": ["FARGATE"],
  "networkMode": "awsvpc",
  "cpu": "${CPU}",
  "memory": "${MEM}",
  "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
  "executionRoleArn": "${EXEC_ARN}",${TASK_ROLE_JSON}
  "containerDefinitions": [{
    "name": "${PROJECT}",
    "image": "${TASK_IMAGE}",
    "essential": true,
    "stopTimeout": ${STOP_TIMEOUT},
    "portMappings": [{"containerPort": 8080, "protocol": "tcp"}],
    "environment": [
      {"name": "RUNROBIN_USE_DB", "value": "true"},
      {"name": "RUNROBIN_DEV_MODE", "value": "false"},
      {"name": "AGENT_PROVIDER", "value": "${AGENT_PROVIDER}"},
      {"name": "AGENT_MODEL", "value": "${AGENT_MODEL}"}${COMPILE_ENV}${EFFORT_ENV},
      {"name": "HEADLESS_ENABLED", "value": "true"},
      {"name": "SCREENSHOT_MAX_EDGE", "value": "1280"},
      {"name": "AGENT_MAX_STEP_ITERS", "value": "18"},
      {"name": "PYTHONUNBUFFERED", "value": "1"},
      {"name": "PYTHONIOENCODING", "value": "utf-8"},
      {"name": "TESTROBIN_ENV", "value": "production"},
      {"name": "TESTROBIN_INTERNAL_CIDRS", "value": "${VPC_CIDRS}"},
      {"name": "TESTROBIN_LOG_LEVEL", "value": "info"},
      {"name": "ALLOWED_ORIGINS", "value": "https://testrobin.ai,https://testrobin.9robots.ai,https://runrobin.ai"}${EVIDENCE_ENV},
      {"name": "ADMISSION_AT_START", "value": "closed"}
    ],
    "secrets": [${SECRETS_JSON}${CONTROL_JSON}${TLS_JSON}${AGENT_SECRETS}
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
# The task runs only in the load balancer's own subnets: the ALB does not route to a
# target in an availability zone it is not enabled for, so a task placed elsewhere
# would be unreachable. This also lets the ALB use two zones instead of three.
SUBNETS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" --query 'LoadBalancers[0].AvailabilityZones[].SubnetId' --output text | tr '\t' ',')
need "$SUBNETS" "ALB subnets (run setup-aws.sh)"
TASK_SG=$(aws ec2 describe-security-groups --filters Name=group-name,Values="${PROJECT}-task-sg" Name=vpc-id,Values="$VPC" --region "$REGION" --query 'SecurityGroups[0].GroupId' --output text)
need "$TASK_SG" "task SG (run setup-aws.sh)"
ALB_DNS=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" --query 'LoadBalancers[0].DNSName' --output text)
need "$ALB_DNS" "ALB (run setup-aws.sh)"

if [ "$CUTOVER_OPEN" = 1 ]; then
  echo "### the cutover's record of old tasks (REQ-481) ###"
  record_old_tasks || die "the tasks this deploy replaces could not all be written down; the service was not changed. Run the deploy again"
  # The note that this snapshot was taken, also when it found no task: the step tells an empty record from none by it.
  aws ssm put-parameter --name "${CUTOVER}/snapshots/$(date -u +%Y%m%dT%H%M%SZ)-$$" --type String --no-overwrite \
    --value "the deploy looked at the cluster's tasks before it changed the service" \
    --description "REQ-481: a deploy took its snapshot of the tasks it replaces" --region "$REGION" >/dev/null \
    || die "the note that the snapshot was taken could not be written; the service was not changed. Run the deploy again"
  CUTOVER_DIGEST="$DIGEST"   # the digest the service's definition names
fi

# REQ-594 b2.4: the target and the deploy's record, with the claim (the definition is read back first)
"${CLAIM[@]}" record "$STATE" "$TD_ARN" "$TASK_IMAGE" || exit $?

# REQ-594: the pair's metadata once more, immediately before the service is updated (the rule above).
TLS_AFTER=$(tls_pair_meta) || die "the TLS pair's metadata could not be read again before the service's change; the service was not changed. Run the deploy again"
[ "$TLS_AFTER" = "$TLS_BEFORE" ] \
  || die "the stored TLS pair changed during the deploy (before the proof: ${TLS_BEFORE}; now: ${TLS_AFTER}); the service was not changed. Run the deploy again"
if [ "$TLS_BEFORE" != absent ]; then
  echo "TLS pair: metadata observed before and after the proof: ${TLS_BEFORE}. Each task reads the stored pair when it starts; one stored later is not proved by this deploy"
fi
echo "### update the existing ECS service under the claim, and wait until it has settled (REQ-594 b2.4) ###"
# The ONE UpdateService: the target definition on FARGATE, with --network-configuration reasserted (assignPublicIp=ENABLED
# is REQUIRED, REQ-587: the tasks run in PUBLIC subnets with NO NAT gateway and need a public IP for egress to ECR,
# SSM and the agent's model provider; inbound stays ALB-only by the task SG). No service is created on this path.
PRESEND=0   # from here the helper settles the claim or ends PENDING; this script no longer cancels it
"${CLAIM[@]}" send "$STATE" "$SUBNETS" "$TASK_SG" || exit $?

echo ""
echo "============================================================"
echo " TestRobin on AWS Fargate (ARM, ${CPU}cpu/${MEM}mb, ${CAPACITY}), settled: ${TD_ARN}"
echo " Image:  ${TASK_IMAGE}"
echo " URL:    http://${ALB_DNS}"
echo " Logs:   aws logs tail /ecs/${PROJECT} --region ${REGION} --follow"
echo " Admission is CLOSED: the app takes no new runs until the lifecycle owner opens it. Next, each with approval:"
echo "   make origin ARGS=--live, then make owner ARGS=--activate"
echo "============================================================"
if [ "$CUTOVER_OPEN" = 1 ]; then
  echo ""
  echo " The cutover of REQ-481 is not finished: rows of runs from before run ownership still read \"running\"."
  echo " Once this deployment has completed and the image is one built from main:"
  echo "   make end-legacy-runs ARGS=${CUTOVER_DIGEST}"
fi
