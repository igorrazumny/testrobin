#!/usr/bin/env bash
# REQ-481 clause 3: where finished runs' evidence lives, and the app's own role for it
# (the plan, revision 5, section 2 items 1 and 2, and step 1).
#   (no argument)  sets it up; safe to repeat. The bucket testrobin-evidence-<account>: no public access, the
#                  bucket owner owns every object, encrypted at rest, versioned, old versions gone after 30 days and
#                  current objects never (clause 5); each setting is read back. The task role testrobin-task-role,
#                  the app's first: it may write and read objects under runs/ in that bucket and list that bucket
#                  (so a missing object answers "not found", never "denied"); and, since 2026-11-18, it may ask
#                  ECS about tasks of TestRobin's own cluster and nothing else of ECS, so that after a restart the
#                  app can tell that the task which was running a run has ended (plan section 2 item 7: a run is
#                  marked interrupted only on evidence of its owner's end). Nothing else; read back, then
#                  proved with IAM's simulator, allowed and denied. The running app is not changed: the deploy
#                  gives the task this role in a later change.
#   --status       only reads: the bucket and each setting, the role.
#   --remove       the way back for the role only. The bucket is never removed by this script: it holds evidence,
#                  which has no automatic expiry (clause 5).
set -euo pipefail
REGION=us-east-2
PROJECT=testrobin
ROLE="${PROJECT}-task-role"   # the role and its one inline policy
KEEP_DAYS=30                  # how long a replaced version of an object is kept
TRIES="${EVIDENCE_TRIES:-12}" # IAM is eventually consistent: the simulator may see a new policy a few seconds late
PAUSE="${EVIDENCE_PAUSE:-5}"  # seconds between those tries

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

ACTION=setup
[ $# -le 1 ] || die "too many arguments (usage: setup-evidence.sh [--status|--remove])"
case "${1:-}" in
  "") ;;
  --status) ACTION=status ;;
  --remove) ACTION=remove ;;
  *) die "unknown argument: $1 (usage: setup-evidence.sh [--status|--remove])" ;;
esac
for t in aws python3; do command -v "$t" >/dev/null || die "$t is needed"; done

WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"
BUCKET="${PROJECT}-evidence-${ACCOUNT}"
BUCKET_ARN="arn:aws:s3:::${BUCKET}"

cause() { grep -m 1 '[^[:space:]]' "$1" | head -c 300; }   # the CLI writes a blank line before every error
# The service's own code for a failed call, read from where the CLI puts it: "An error occurred (CODE) when calling
# the OPERATION operation" at the start of the first line with text. The word is not looked for anywhere else in
# the message, which can carry any text, a caller's ARN included.
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}

# Whether something exists: only the service's explicit not-found answer means absent. Any other failed read (denied,
# throttled, unreachable, a bucket of that name in another account) is unknown, never absence.
bucket_state() {  # 0 present and this account's, 1 absent, 2 unknown (the cause is printed)
  if aws s3api head-bucket --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --region "$REGION" \
      >/dev/null 2>"$WORK/read.err"; then return 0; fi
  if error_code_is "$WORK/read.err" 404 HeadBucket; then return 1; fi
  echo "could not tell whether the bucket ${BUCKET} exists and is this account's: $(cause "$WORK/read.err")" >&2
  return 2
}
role_state() {  # 0 present, 1 absent, 2 unknown
  if aws iam get-role --role-name "$ROLE" >/dev/null 2>"$WORK/read.err"; then return 0; fi
  if error_code_is "$WORK/read.err" NoSuchEntity GetRole; then return 1; fi
  echo "could not tell whether the role ${ROLE} exists: $(cause "$WORK/read.err")" >&2
  return 2
}

# The bucket's five settings as this setup makes them: each is read, and each line says what was found.
s3read() { aws s3api "$@" --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --region "$REGION"; }
setting() {  # $1 = which; prints what the bucket holds, or fails with the cause in $WORK/read.err
  case "$1" in
    public-access) s3read get-public-access-block --output text --query \
      'PublicAccessBlockConfiguration.[BlockPublicAcls,IgnorePublicAcls,BlockPublicPolicy,RestrictPublicBuckets]' ;;
    ownership) s3read get-bucket-ownership-controls --query 'OwnershipControls.Rules[].ObjectOwnership' --output text ;;
    encryption) s3read get-bucket-encryption --output text --query \
      'ServerSideEncryptionConfiguration.Rules[].ApplyServerSideEncryptionByDefault.SSEAlgorithm' ;;
    versioning) s3read get-bucket-versioning --query Status --output text ;;
    lifecycle) s3read get-bucket-lifecycle-configuration --query Rules --output json | python3 -I -c 'import json, sys
# One line: each rule as its status, its days for replaced versions, and "whole" when it covers the whole bucket and
# neither expires current objects nor moves anything; "other" otherwise.
rules = json.load(sys.stdin) or []
print(" ".join("{}:{}:{}".format(r.get("Status"), (r.get("NoncurrentVersionExpiration") or {}).get("NoncurrentDays"),
      "other" if r.get("Expiration") or r.get("Transitions") or r.get("NoncurrentVersionTransitions")
      or (r.get("Filter") or {}) not in ({}, {"Prefix": ""}) or r.get("Prefix") else "whole") for r in rules))' ;;
  esac 2>"$WORK/read.err"
}
wanted() {  # $1 = which; what `setting` prints when the bucket is as this setup makes it
  case "$1" in
    public-access) printf 'True\tTrue\tTrue\tTrue' ;;
    ownership) echo BucketOwnerEnforced ;;
    encryption) echo AES256 ;;
    versioning) echo Enabled ;;
    lifecycle) echo "Enabled:${KEEP_DAYS}:whole" ;;
  esac
}
SETTINGS="public-access ownership encryption versioning lifecycle"

if [ "$ACTION" = status ]; then
  rc=0; bucket_state || rc=$?
  case "$rc" in
    0) echo "bucket:        ${BUCKET}"
       for s in $SETTINGS; do
         if GOT=$(setting "$s"); then
           [ "$GOT" = "$(wanted "$s")" ] && echo "$(printf '%-14s' "${s}:") as set up" \
             || echo "$(printf '%-14s' "${s}:") NOT as set up (${GOT:-nothing}); run make setup-evidence"
         elif error_code_is "$WORK/read.err" 'NoSuch[A-Za-z]*Configuration|OwnershipControlsNotFoundError' '[A-Za-z]+'; then
           echo "$(printf '%-14s' "${s}:") NOT as set up (none); run make setup-evidence"   # AWS's explicit word for none
         else
           echo "$(printf '%-14s' "${s}:") unreadable ($(cause "$WORK/read.err"))"
         fi
       done ;;
    1) echo "bucket:        missing" ;;
    *) echo "bucket:        unreadable (see above)" ;;
  esac
  rc=0; role_state || rc=$?
  case "$rc" in
    0) echo "role:          ${ROLE}" ;;
    1) echo "role:          missing" ;;
    *) echo "role:          unreadable (see above)" ;;
  esac
  exit 0
fi

if [ "$ACTION" = remove ]; then
  rc=0; role_state || rc=$?
  case "$rc" in
    0) aws iam delete-role-policy --role-name "$ROLE" --policy-name "$ROLE" 2>"$WORK/read.err" \
         || error_code_is "$WORK/read.err" NoSuchEntity DeleteRolePolicy || die "could not remove the role's policy: $(cause "$WORK/read.err")"
       aws iam delete-role --role-name "$ROLE" || die "the role ${ROLE} could not be removed (a task definition that names it keeps working only while it exists)"
       echo "role removed" ;;
    1) echo "role: none" ;;
    *) die "removal incomplete: could not tell whether the role exists; nothing was removed: run it again" ;;
  esac
  echo "kept: the bucket ${BUCKET} and everything in it (evidence has no automatic expiry, REQ-481 clause 5)"
  exit 0
fi

echo "### the bucket (${BUCKET}) ###"
rc=0; bucket_state || rc=$?
case "$rc" in
  0) echo "present" ;;
  1) aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" --object-ownership BucketOwnerEnforced \
       --create-bucket-configuration "LocationConstraint=${REGION}" >/dev/null || die "the bucket could not be created"
     echo "created" ;;
  *) die "nothing was changed" ;;
esac
cat > "$WORK/lifecycle.json" <<JSON
{"Rules": [{"ID": "replaced-versions", "Status": "Enabled", "Filter": {},
            "NoncurrentVersionExpiration": {"NoncurrentDays": ${KEEP_DAYS}}}]}
JSON
s3write() { aws s3api "$@" --bucket "$BUCKET" --expected-bucket-owner "$ACCOUNT" --region "$REGION" >/dev/null; }
s3write put-public-access-block --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
s3write put-bucket-ownership-controls --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
s3write put-bucket-encryption --server-side-encryption-configuration \
  '{"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}'
s3write put-bucket-versioning --versioning-configuration Status=Enabled
s3write put-bucket-lifecycle-configuration --lifecycle-configuration "file://${WORK}/lifecycle.json"
for s in $SETTINGS; do
  GOT=$(setting "$s") || die "could not read the bucket's ${s} back: $(cause "$WORK/read.err")"
  [ "$GOT" = "$(wanted "$s")" ] || die "the bucket's ${s} does not read back as set (${GOT:-nothing})"
done
echo "no public access, owner-owned objects, encrypted at rest, versioned, replaced versions kept ${KEEP_DAYS} days, current objects never expire: each read back"

echo "### the app's role (${ROLE}) ###"
cat > "$WORK/trust.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"},
  "Action": "sts:AssumeRole",
  "Condition": {"StringEquals": {"aws:SourceAccount": "${ACCOUNT}"},
                "ArnLike": {"aws:SourceArn": "arn:aws:ecs:${REGION}:${ACCOUNT}:*"}}}]}
JSON
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "OwnRunObjects", "Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"],
   "Resource": "${BUCKET_ARN}/runs/*"},
  {"Sid": "TellMissingFromDenied", "Effect": "Allow", "Action": "s3:ListBucket", "Resource": "${BUCKET_ARN}"},
  {"Sid": "IsARunsOwnerStillThere", "Effect": "Allow", "Action": "ecs:DescribeTasks",
   "Resource": "arn:aws:ecs:${REGION}:${ACCOUNT}:task/${PROJECT}/*"}]}
JSON
same() { python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' "$1" "$2"; }
rc=0; role_state || rc=$?
case "$rc" in
  0) aws iam update-assume-role-policy --role-name "$ROLE" --policy-document "file://${WORK}/trust.json"
     echo "present" ;;
  1) aws iam create-role --role-name "$ROLE" --assume-role-policy-document "file://${WORK}/trust.json" \
       --description "TestRobin app: its evidence only (REQ-481)" >/dev/null
     echo "created" ;;
  *) die "the bucket is set up; the role was not changed" ;;
esac
aws iam put-role-policy --role-name "$ROLE" --policy-name "$ROLE" --policy-document "file://${WORK}/policy.json"
ROLE_ARN=$(aws iam get-role --role-name "$ROLE" --query Role.Arn --output text)
need "$ROLE_ARN" "the role's ARN"
aws iam get-role --role-name "$ROLE" --query Role.AssumeRolePolicyDocument --output json > "$WORK/trust.got.json" \
  || die "could not read the role's trust back"
same "$WORK/trust.json" "$WORK/trust.got.json" || die "the role's trust is not the one just set"
aws iam get-role-policy --role-name "$ROLE" --policy-name "$ROLE" --query PolicyDocument --output json > "$WORK/got.json" \
  || die "could not read the role's policy back"
same "$WORK/policy.json" "$WORK/got.json" || die "the role's policy is not the one just set"
# This setup owns the role: a policy it did not make would widen what the app can reach (clause 3).
INLINE=$(aws iam list-role-policies --role-name "$ROLE" --query PolicyNames --output text) \
  || die "could not list the role's policies"
ATTACHED=$(aws iam list-attached-role-policies --role-name "$ROLE" --query 'AttachedPolicies[].PolicyName' --output text) \
  || die "could not list the role's attached policies"
[ "$INLINE" = "$ROLE" ] && { [ -z "$ATTACHED" ] || [ "$ATTACHED" = None ]; } \
  || die "the role has policies this setup did not make (inline: ${INLINE:-none}; attached: ${ATTACHED:-none}); check them"

# The proof, as IAM's simulator evaluates every policy the role has: its own run objects and its own bucket's
# listing are allowed; another prefix, another bucket, deleting, the bucket's own settings, and anything outside S3
# are denied. Only a decision IAM gave counts: a failed call can never pass as a denial.
decide() {  # $1 action, $2 resource; prints the decision
  local out
  out=$(aws iam simulate-principal-policy --policy-source-arn "$ROLE_ARN" --action-names "$1" \
    --resource-arns "$2" --query 'EvaluationResults[0].EvalDecision' --output text) || return 1
  case "$out" in allowed|implicitDeny|explicitDeny) echo "$out" ;; *) return 1 ;; esac
}
allows() { local d; d=$(decide "$@") || return 1; [ "$d" = allowed ]; }
denies() { local d; d=$(decide "$@") || return 1; [ "$d" = implicitDeny ] || [ "$d" = explicitDeny ]; }
OTHER="arn:aws:s3:::not-${BUCKET}"
OWN_TASK="arn:aws:ecs:${REGION}:${ACCOUNT}:task/${PROJECT}/0123456789abcdef0123456789abcdef"
proved=no
for _ in $(seq 1 "$TRIES"); do
  if allows s3:PutObject "${BUCKET_ARN}/runs/r1/record.json" \
     && allows s3:GetObject "${BUCKET_ARN}/runs/r1/record.json" \
     && allows s3:ListBucket "$BUCKET_ARN" \
     && denies s3:PutObject "${BUCKET_ARN}/other/r1" \
     && denies s3:GetObject "${BUCKET_ARN}/other/r1" \
     && denies s3:DeleteObject "${BUCKET_ARN}/runs/r1/record.json" \
     && denies s3:PutObject "${OTHER}/runs/r1/record.json" \
     && denies s3:GetObject "${OTHER}/runs/r1/record.json" \
     && denies s3:ListBucket "$OTHER" \
     && denies s3:ListAllMyBuckets '*' \
     && denies s3:PutBucketPolicy "$BUCKET_ARN" \
     && denies s3:DeleteBucket "$BUCKET_ARN" \
     && denies ssm:GetParameter "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${PROJECT}/DATABASE_URL" \
     && allows ecs:DescribeTasks "$OWN_TASK" \
     && denies ecs:DescribeTasks "arn:aws:ecs:${REGION}:${ACCOUNT}:task/not-${PROJECT}/0123456789abcdef0123456789abcdef" \
     && denies ecs:StopTask "$OWN_TASK" \
     && denies ecs:ListTasks '*' \
     && denies ecs:UpdateService "arn:aws:ecs:${REGION}:${ACCOUNT}:service/${PROJECT}/${PROJECT}" \
     && denies ecs:RunTask "arn:aws:ecs:${REGION}:${ACCOUNT}:task-definition/${PROJECT}:1"; then
    proved=yes; break
  fi
  sleep "$PAUSE"
done
[ "$proved" = yes ] || die "IAM's simulator does not show the role limited to its own evidence and its own cluster's tasks"
echo "the role writes and reads only runs/ in its bucket, lists only that bucket, and of ECS may only ask about tasks of the cluster ${PROJECT}: proved with IAM's simulator"
echo "The app is unchanged: no task has this role yet. Its behaviour with real calls (an existing, a missing and a denied object) is proved live before anything relies on it (plan section 2, item 2)."
