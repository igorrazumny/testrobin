#!/usr/bin/env bash
# REQ-594 clause 6, phase 2 step 2 (the step 2 cert plan, sections 3, 4, 4a and 9): the
# certificate function testrobin-cert, set up in AWS (deploy/aws/cert/cert.py). The app is not touched: no deploy reads
# the pair before the plan's next change gives it to the task.
#   staging | production
#                  sets the function up in that mode; safe to repeat, and how the mode is changed. The mode is
#                  always named: nothing here picks one. In staging the function talks to Let's Encrypt's staging
#                  service and keeps its pair and account key under /testrobin/staging/, which no deploy reads;
#                  staging runs first, end to end (TC-REQ-594-39), then production.
#                  What it makes: the function's role, limited to the challenge's one TXT record, its own four
#                  parameters, its own item `cert` in the lifecycle table and its log (set, read back, then proved
#                  with IAM's simulator, allowed and denied cases); the bundle, built from the hash-pinned wheels of
#                  deploy/aws/cert/requirements.txt for Lambda's platform and refused over Lambda's size limits; the
#                  function (Python 3.13, arm64, a timeout below the lease's 15 minutes); its schedule, every 12
#                  hours; then one run, checked, with the mode's record shown. The first run issues a certificate
#                  and can take some minutes (the DNS record's propagation and Let's Encrypt's validation).
#                  It needs the lifecycle table (make setup-lifecycle) and the zone of testrobin.ai.
#   --status       only reads: the role, the function with its mode, the schedule, which of the four parameters
#                  exist (never a value), and each mode's record. A failed read is "unreadable", never "missing".
#   --remove       the way back: the schedule, the function and its role go. The parameters and the item stay.
# Not here yet, each with its own change: the deploy's injection of the pair, `--check-served` (plan section 9,
# live check 4), and the email of a failed renewal (plan section 8: the function records that it would email).
set -euo pipefail
REGION=us-east-2
NAME=testrobin-cert          # the function, its role, its log and its schedule
TABLE=testrobin-lifecycle    # the lifecycle table (setup-lifecycle.sh makes it); the function's item is `cert`
DOMAIN=testrobin.ai          # the zone that holds app.testrobin.ai
CHALLENGE=_acme-challenge.app.testrobin.ai   # as IAM wants a record's name: lower case, no trailing dot
PARAMS=(/testrobin/ORIGIN_TLS_PAIR /testrobin/ACME_ACCOUNT_KEY /testrobin/staging/ORIGIN_TLS_PAIR /testrobin/staging/ACME_ACCOUNT_KEY)
TIMEOUT=600                  # seconds: below the function's lease of 15 minutes (plan section 4a)
MEMORY=256
RETENTION=14                 # days of the function's log
ZIP_LIMIT=$((50 * 1024 * 1024))        # what Lambda takes in a direct upload
UNZIPPED_LIMIT=$((250 * 1024 * 1024))  # what a function may hold unzipped
TRIES="${CERT_TRIES:-12}"    # a new role takes a few seconds before Lambda may assume it, and IAM before it simulates it
PAUSE="${CERT_PAUSE:-5}"     # seconds between those tries
PIP="${CERT_PIP:-python3 -m pip}"   # the installer of the bundle's wheels (the tests give their own)
HERE=$(cd "$(dirname "$0")" && pwd)
export AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
# The service's own code for a failed call, read from the start of the first line with text and for the operation
# that was asked, never looked for anywhere else in a message: a denial can name a caller called NoSuchEntity.
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}
# probe OPERATION CMD...: prints the answer, or "missing" only when AWS says, for that operation, that the thing
# does not exist; any other failed read is "unreadable (<cause>)" and returns 1, never absence.
probe() {
  local op=$1 out; shift
  if out=$("$@" 2>"$WORK/probe.err"); then echo "${out:-present}"; return 0; fi
  if error_code_is "$WORK/probe.err" 'ResourceNotFoundException|NoSuchEntity|ParameterNotFound' "$op"; then echo missing; return 0; fi
  echo "unreadable ($(grep -m 1 '[^[:space:]]' "$WORK/probe.err" | head -c 300))"; return 1
}
present() {  # OPERATION CMD...: 0 when it exists, 1 when AWS says it does not; stops the script when it cannot be read
  local seen
  seen=$(probe "$@") || die "could not read whether it exists: $seen; nothing more was changed"
  [ "$seen" != missing ]
}

usage="usage: setup-cert.sh staging|production|--status|--check-served|--remove"
[ $# -eq 1 ] || die "one argument is needed ($usage)"
case "$1" in
  staging|production) ACTION=setup; MODE=$1 ;;
  --status) ACTION=status ;;
  --check-served)   # reads the certificate the app's task really serves on 8443 (check_served_cert.py says how)
    command -v python3 >/dev/null || die "python3 is needed"
    exec python3 -I "$(cd "$(dirname "$0")" && pwd)/check_served_cert.py" ;;
  --remove) ACTION=remove ;;
  *) die "unknown argument: $1 ($usage)" ;;
esac
for t in aws python3 zip; do command -v "$t" >/dev/null || die "$t is needed"; done

WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"
TABLE_ARN="arn:aws:dynamodb:${REGION}:${ACCOUNT}:table/${TABLE}"
LOG_GROUP="/aws/lambda/${NAME}"
param_arn() { echo "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter$1"; }

show_records() {  # each mode's record from get-item's JSON on stdin: no key material is ever in it (cert.py)
  python3 -I -c 'import json, sys
text = sys.stdin.read()                      # the CLI prints nothing at all for an item that is not there
item = (json.loads(text) if text.strip() else {}).get("Item") or {}
try:
    records = json.loads(item["record"]["S"]) if "record" in item else {}
except (ValueError, KeyError, TypeError):
    print("  (the record is not in the function\x27s form)"); sys.exit(0)
if not records:
    print("  (no run recorded yet)")
for mode in sorted(records):
    r = records[mode] if isinstance(records[mode], dict) else {}
    print(f"  {mode}:")
    for key in ("result", "serial", "not_before", "not_after", "next_renewal", "next_renewal_source", "last_try", "failures", "retry_after", "email_igor"):
        if key in r:
            print(f"    {key}: {r[key]}")'
}
latest() {
  aws dynamodb get-item --table-name "$TABLE" --key '{"pk": {"S": "cert"}}' --consistent-read \
    --projection-expression "#r" --expression-attribute-names '{"#r": "record"}' --output json
}

if [ "$ACTION" = status ]; then
  echo "role:       $(probe GetRole aws iam get-role --role-name "$NAME" --query Role.RoleName --output text)"
  echo "function:   $(probe GetFunctionConfiguration aws lambda get-function-configuration --function-name "$NAME" --query '[State,Environment.Variables.CERT_MODE]' --output text | tr '\t' ' ')"
  echo "schedule:   $(probe DescribeRule aws events describe-rule --name "$NAME" --query '[State,ScheduleExpression]' --output text | tr '\t' ' ')"
  for p in "${PARAMS[@]}"; do   # never the value: only that it exists
    seen=$(probe GetParameter aws ssm get-parameter --name "$p" --query Parameter.Name --output text) && [ "$seen" != missing ] && seen=present
    echo "parameter ${p}: ${seen}"
  done
  echo "the function's records:"
  seen=$(probe GetItem latest) || { echo "  $seen"; exit 0; }
  case "$seen" in
    missing) echo "  (no table)" ;;
    present) echo "  (no run recorded yet)" ;;
    *) show_records <<< "$seen" ;;
  esac
  exit 0
fi

if [ "$ACTION" = remove ]; then
  if present DescribeRule aws events describe-rule --name "$NAME"; then
    aws events remove-targets --rule "$NAME" --ids 1 >/dev/null
    aws events delete-rule --name "$NAME"
    echo "schedule removed"
  fi
  if present GetFunction aws lambda get-function --function-name "$NAME"; then
    aws lambda delete-function --function-name "$NAME"
    echo "function removed"
  fi
  if present GetRole aws iam get-role --role-name "$NAME"; then
    aws iam delete-role-policy --role-name "$NAME" --policy-name "$NAME" 2>/dev/null || true
    aws iam delete-role --role-name "$NAME"
    echo "role removed"
  fi
  echo "kept: the parameters (${PARAMS[*]}) and the item cert of ${TABLE}"
  exit 0
fi

# --- what must be there before anything is made -------------------------------------------------------------------------
echo "### before anything is made ###"
present DescribeTable aws dynamodb describe-table --table-name "$TABLE" || die "the lifecycle table ${TABLE} is missing: make setup-lifecycle first"
aws route53 list-hosted-zones-by-name --dns-name "$DOMAIN" --max-items 1 \
  --query 'HostedZones[0].[Name,Id,Config.PrivateZone]' --output text >"$WORK/zone.txt" || die "the zone of ${DOMAIN} could not be read"
read -r ZONE_NAME ZONE_PATH ZONE_PRIVATE < "$WORK/zone.txt" || true
# The listing begins at the name asked for and gives the next zone when that one does not exist: the name is compared.
[ "${ZONE_NAME:-}" = "${DOMAIN}." ] || die "no hosted zone is named ${DOMAIN} (the listing gave: ${ZONE_NAME:-nothing})"
[ "${ZONE_PRIVATE:-}" = False ] || die "the zone of ${DOMAIN} is not a public one"
ZONE_ID=${ZONE_PATH#/hostedzone/}
need "$ZONE_ID" "the zone's id"
ZONE_ARN="arn:aws:route53:::hostedzone/${ZONE_ID}"
echo "the lifecycle table and the public zone of ${DOMAIN} are there"

# --- the bundle, before anything in AWS changes: a bundle that cannot be built changes nothing -----------------------------
echo "### the function's bundle (hash-pinned wheels for Lambda's platform) ###"
mkdir "$WORK/bundle"
# An installer older than 22 judges the pinned packages by the Python it runs on, not by the one asked for, and
# refuses them on an older Python (seen with the system's 21.2 on Python 3.9, 2026-11-18): said here, not guessed at.
# shellcheck disable=SC2086
PIP_MAJOR=$($PIP --version 2>/dev/null | sed -n 's/^pip \([0-9][0-9]*\)\..*/\1/p')
[ -n "$PIP_MAJOR" ] && [ "$PIP_MAJOR" -ge 22 ] \
  || die "the installer (${PIP}) is version ${PIP_MAJOR:-unknown}; 22 or newer is needed to build for Lambda's platform (CERT_PIP names another, for example 'python3.13 -m pip'); nothing was changed"
# shellcheck disable=SC2086  # the installer is a command with its arguments
$PIP install --quiet --disable-pip-version-check --no-cache-dir --require-hashes --only-binary=:all: \
  --platform manylinux2014_aarch64 --implementation cp --python-version 3.13 \
  --target "$WORK/bundle" -r "$HERE/cert/requirements.txt" >"$WORK/pip.out" 2>&1 \
  || { tail -n 20 "$WORK/pip.out" >&2; die "the bundle could not be built from deploy/aws/cert/requirements.txt; nothing was changed"; }
[ -d "$WORK/bundle/acme" ] || die "the bundle holds no acme package; nothing was changed"
cp "$HERE/cert/cert.py" "$WORK/bundle/cert.py"
(cd "$WORK/bundle" && zip -q -r -X "$WORK/cert.zip" . -x '*.pyc' -x '*/__pycache__/*') || die "the bundle could not be zipped"
read -r ZIPPED UNZIPPED < <(python3 -I -c 'import os, sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
print(os.path.getsize(sys.argv[1]), sum(i.file_size for i in z.infolist()))' "$WORK/cert.zip")
[ "$ZIPPED" -le "$ZIP_LIMIT" ] || die "the bundle is ${ZIPPED} bytes zipped, over Lambda's ${ZIP_LIMIT} for a direct upload; nothing was changed"
[ "$UNZIPPED" -le "$UNZIPPED_LIMIT" ] || die "the bundle is ${UNZIPPED} bytes unzipped, over Lambda's ${UNZIPPED_LIMIT}; nothing was changed"
echo "built: ${ZIPPED} bytes zipped, ${UNZIPPED} unzipped"

# --- the role ---------------------------------------------------------------------------------------------------------
echo "### the function's role (${NAME}) ###"
cat > "$WORK/trust.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
  "Action": "sts:AssumeRole"}]}
JSON
PARAM_ARNS=$(for p in "${PARAMS[@]}"; do printf '"%s",' "$(param_arn "$p")"; done); PARAM_ARNS="[${PARAM_ARNS%,}]"
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "ChallengeRecordOnly", "Effect": "Allow", "Action": "route53:ChangeResourceRecordSets", "Resource": "${ZONE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"route53:ChangeResourceRecordSetsNormalizedRecordNames": ["${CHALLENGE}"],
                                               "route53:ChangeResourceRecordSetsRecordTypes": ["TXT"],
                                               "route53:ChangeResourceRecordSetsActions": ["UPSERT", "DELETE"]},
                 "Null": {"route53:ChangeResourceRecordSetsNormalizedRecordNames": "false",
                          "route53:ChangeResourceRecordSetsRecordTypes": "false",
                          "route53:ChangeResourceRecordSetsActions": "false"}}},
  {"Sid": "ReadZoneRecords", "Effect": "Allow", "Action": "route53:ListResourceRecordSets", "Resource": "${ZONE_ARN}"},
  {"Sid": "ReadChange", "Effect": "Allow", "Action": "route53:GetChange", "Resource": "arn:aws:route53:::change/*"},
  {"Sid": "OwnParameters", "Effect": "Allow", "Action": ["ssm:GetParameter", "ssm:PutParameter"], "Resource": ${PARAM_ARNS}},
  {"Sid": "OwnParametersKey", "Effect": "Allow", "Action": ["kms:Decrypt", "kms:GenerateDataKey"], "Resource": "*",
   "Condition": {"StringEquals": {"kms:ViaService": "ssm.${REGION}.amazonaws.com"},
                 "ForAnyValue:StringEquals": {"kms:EncryptionContext:PARAMETER_ARN": ${PARAM_ARNS}}}},
  {"Sid": "OwnItem", "Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:UpdateItem"], "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["cert"]},
                 "Null": {"dynamodb:LeadingKeys": "false"}}},
  {"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
   "Resource": "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:${LOG_GROUP}:*"}]}
JSON
if present GetRole aws iam get-role --role-name "$NAME"; then
  echo "present"
else
  aws iam create-role --role-name "$NAME" --assume-role-policy-document "file://${WORK}/trust.json" \
    --description "TestRobin certificate function (REQ-594 clause 6)" >/dev/null
  echo "created"
fi
# Who may take the role is read before it is given anything, for a role that was there as for a new one: only
# Lambda, and nothing else. A role that trusts anyone else is not given the certificate's rights; a person looks
# (The permissions' proof says nothing about who may use them).
aws iam get-role --role-name "$NAME" --query Role.AssumeRolePolicyDocument --output json > "$WORK/trusted.json" \
  || die "who may take the role could not be read; the role was given nothing"
python3 -I -c 'import json, sys
want, got = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
def plain(doc):
    out = []
    for s in doc.get("Statement") or []:
        s = dict(s); s.pop("Sid", None)
        out.append(json.dumps(s, sort_keys=True))
    return sorted(out)
sys.exit(0 if isinstance(got, dict) and plain(got) == plain(want) else 1)' "$WORK/trust.json" "$WORK/trusted.json" \
  || die "the role ${NAME} may be taken by someone other than Lambda alone; it was given nothing: a person looks"
echo "only Lambda may take the role: read back"
aws iam put-role-policy --role-name "$NAME" --policy-name "$NAME" --policy-document "file://${WORK}/policy.json"
ROLE_ARN=$(aws iam get-role --role-name "$NAME" --query Role.Arn --output text)
need "$ROLE_ARN" "the role's ARN"
aws iam get-role-policy --role-name "$NAME" --policy-name "$NAME" --query PolicyDocument --output json > "$WORK/got.json" \
  || die "could not read the role's policy back"
python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' \
  "$WORK/policy.json" "$WORK/got.json" || die "the role's policy is not the one just set"
OTHERS=$(aws iam list-role-policies --role-name "$NAME" --query 'PolicyNames' --output text) || die "the role's policies could not be listed"
[ "$OTHERS" = "$NAME" ] || die "the role carries another inline policy than its own (${OTHERS}); a person looks"
ATTACHED=$(aws iam list-attached-role-policies --role-name "$NAME" --query 'AttachedPolicies[].PolicyName' --output text) \
  || die "the role's attached policies could not be listed"
[ -z "$ATTACHED" ] || [ "$ATTACHED" = None ] || die "the role has attached policies (${ATTACHED}); a person looks"

# The proof: what the role may do, as IAM's simulator evaluates it. Only a decision IAM gave counts; a failed call or
# any other answer fails, so an error never passes as a denial (setup-lifecycle.sh's rule).
decide() {  # $1 action, $2 resource, then context "key=value" or "key=[a,b]" (a list); prints the decision
  local action=$1 resource=$2 out ctx=()
  shift 2
  if [ $# -gt 0 ]; then
    ctx=(--context-entries "$(python3 -I -c 'import json, sys
out = []
for entry in sys.argv[1:]:
    key, _, value = entry.partition("=")
    many = value.startswith("[")
    out.append({"ContextKeyName": key, "ContextKeyType": "stringList" if many else "string",
                "ContextKeyValues": value.strip("[]").split(",") if many else [value]})
print(json.dumps(out))' "$@")")
  fi
  out=$(aws iam simulate-principal-policy --policy-source-arn "$ROLE_ARN" --action-names "$action" \
    --resource-arns "$resource" ${ctx[@]+"${ctx[@]}"} --query 'EvaluationResults[0].EvalDecision' --output text) || return 1
  case "$out" in allowed|implicitDeny|explicitDeny) echo "$out" ;; *) return 1 ;; esac
}
allows() { local d; d=$(decide "$@") || return 1; [ "$d" = allowed ]; }
denies() { local d; d=$(decide "$@") || return 1; [ "$d" = implicitDeny ] || [ "$d" = explicitDeny ]; }
N="route53:ChangeResourceRecordSetsNormalizedRecordNames"; T="route53:ChangeResourceRecordSetsRecordTypes"; A="route53:ChangeResourceRecordSetsActions"
VIA="kms:ViaService=ssm.${REGION}.amazonaws.com"
PAIR_ARN=$(param_arn /testrobin/ORIGIN_TLS_PAIR); STAGING_KEY_ARN=$(param_arn /testrobin/staging/ACME_ACCOUNT_KEY)
DB_ARN=$(param_arn /testrobin/DATABASE_URL); CONTROL_ARN=$(param_arn /testrobin/CONTROL_SECRET)
proved=no
for _ in $(seq 1 "$TRIES"); do
  if allows route53:ChangeResourceRecordSets "$ZONE_ARN" "$N=[${CHALLENGE}]" "$T=[TXT]" "$A=[UPSERT]" \
     && allows route53:ChangeResourceRecordSets "$ZONE_ARN" "$N=[${CHALLENGE}]" "$T=[TXT]" "$A=[DELETE]" \
     && denies route53:ChangeResourceRecordSets "$ZONE_ARN" "$N=[app.testrobin.ai]" "$T=[TXT]" "$A=[UPSERT]" \
     && denies route53:ChangeResourceRecordSets "$ZONE_ARN" "$N=[${CHALLENGE},app.testrobin.ai]" "$T=[TXT]" "$A=[UPSERT]" \
     && denies route53:ChangeResourceRecordSets "$ZONE_ARN" "$N=[${CHALLENGE}]" "$T=[A]" "$A=[UPSERT]" \
     && denies route53:ChangeResourceRecordSets "$ZONE_ARN" "$N=[${CHALLENGE}]" "$T=[TXT,CNAME]" "$A=[UPSERT]" \
     && denies route53:ChangeResourceRecordSets "$ZONE_ARN" "$N=[${CHALLENGE}]" "$T=[TXT]" "$A=[CREATE]" \
     && denies route53:ChangeResourceRecordSets "$ZONE_ARN" \
     && denies route53:ChangeResourceRecordSets "arn:aws:route53:::hostedzone/ZOTHERZONE000" "$N=[${CHALLENGE}]" "$T=[TXT]" "$A=[UPSERT]" \
     && allows route53:ListResourceRecordSets "$ZONE_ARN" \
     && allows route53:GetChange "arn:aws:route53:::change/C123" \
     && denies route53:DeleteHostedZone "$ZONE_ARN" \
     && allows ssm:GetParameter "$PAIR_ARN" && allows ssm:PutParameter "$PAIR_ARN" \
     && allows ssm:GetParameter "$STAGING_KEY_ARN" && allows ssm:PutParameter "$STAGING_KEY_ARN" \
     && denies ssm:GetParameter "$DB_ARN" && denies ssm:PutParameter "$DB_ARN" \
     && denies ssm:GetParameter "$CONTROL_ARN" && denies ssm:DeleteParameter "$PAIR_ARN" \
     && allows kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${PAIR_ARN}" \
     && allows kms:GenerateDataKey '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${PAIR_ARN}" \
     && denies kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${DB_ARN}" \
     && denies kms:Decrypt '*' "kms:ViaService=s3.${REGION}.amazonaws.com" "kms:EncryptionContext:PARAMETER_ARN=${PAIR_ARN}" \
     && allows dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[cert]" \
     && allows dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[cert]" \
     && denies dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[intent#live]" \
     && denies dynamodb:PutItem "$TABLE_ARN" "dynamodb:LeadingKeys=[cert]" \
     && denies dynamodb:DeleteItem "$TABLE_ARN" "dynamodb:LeadingKeys=[cert]" \
     && denies dynamodb:Scan "$TABLE_ARN"; then
    proved=yes; break
  fi
  sleep "$PAUSE"
done
[ "$proved" = yes ] || die "IAM's simulator does not show the role limited to the challenge record, its own parameters and its own item; the function was not made or changed"
echo "the role changes only the challenge's TXT record, reads and writes only its four parameters and its item cert: proved with IAM's simulator"

# --- the function -------------------------------------------------------------------------------------------------------
echo "### the function (${NAME}), mode ${MODE} ###"
cat > "$WORK/env.json" <<JSON
{"Variables": {"CERT_MODE": "${MODE}", "LIFECYCLE_TABLE": "${TABLE}", "HOSTED_ZONE_ID": "${ZONE_ID}"}}
JSON
aws logs create-log-group --log-group-name "$LOG_GROUP" 2>/dev/null || true  # it may exist
aws logs put-retention-policy --log-group-name "$LOG_GROUP" --retention-in-days "$RETENTION"
SETTINGS=(--runtime python3.13 --handler cert.handler --role "$ROLE_ARN" --timeout "$TIMEOUT" --memory-size "$MEMORY"
          --environment "file://${WORK}/env.json")
if present GetFunction aws lambda get-function --function-name "$NAME"; then
  WAS=$(aws lambda get-function-configuration --function-name "$NAME" --query 'Architectures[0]' --output text) \
    || die "the existing function's architecture could not be read; nothing of it was changed"
  [ "$WAS" = arm64 ] || die "the existing function ${NAME} is ${WAS}, not arm64; nothing of it was changed (remove it first: --remove)"
  aws lambda update-function-code --function-name "$NAME" --architectures arm64 --zip-file "fileb://${WORK}/cert.zip" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME"
  aws lambda update-function-configuration --function-name "$NAME" "${SETTINGS[@]}" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME"
  echo "updated"
else
  made=""
  for _ in $(seq 1 "$TRIES"); do
    if aws lambda create-function --function-name "$NAME" "${SETTINGS[@]}" --architectures arm64 \
        --zip-file "fileb://${WORK}/cert.zip" >/dev/null 2>"$WORK/create.err"; then
      made=1; break
    fi
    grep -q "cannot be assumed" "$WORK/create.err" || { cat "$WORK/create.err" >&2; die "the function could not be created"; }
    sleep "$PAUSE"
  done
  [ -n "$made" ] || die "Lambda could still not assume the new role after ${TRIES} tries"
  aws lambda wait function-active-v2 --function-name "$NAME"
  echo "created"
fi
read -r GOT_MODE GOT_TIMEOUT GOT_ARCH FUNCTION_ARN < <(aws lambda get-function-configuration --function-name "$NAME" \
  --query '[Environment.Variables.CERT_MODE,Timeout,Architectures[0],FunctionArn]' --output text) || die "the function could not be read back"
[ "$GOT_MODE" = "$MODE" ] && [ "$GOT_TIMEOUT" = "$TIMEOUT" ] && [ "$GOT_ARCH" = arm64 ] \
  || die "the function is not as set: mode ${GOT_MODE}, timeout ${GOT_TIMEOUT}, ${GOT_ARCH}"
need "$FUNCTION_ARN" "the function's ARN"
echo "read back: mode ${GOT_MODE}, timeout ${GOT_TIMEOUT} s, ${GOT_ARCH}"

echo "### the schedule, every 12 hours ###"
RULE_ARN=$(aws events put-rule --name "$NAME" --schedule-expression "rate(12 hours)" --state ENABLED \
  --description "TestRobin certificate function (REQ-594 clause 6)" --query RuleArn --output text)
need "$RULE_ARN" "the schedule's ARN"
# The schedule's right to invoke the function is read from the function's own policy, never taken from an answer:
# a conflict can mean the statement is there, is another one under the same name, or that Lambda was busy.
# A statement of that name that is not exactly this one is replaced, and read again.
permitted() {  # 0 exactly this statement is there; 1 none of that name; 2 one of that name that is another; 3 unreadable
  if ! aws lambda get-policy --function-name "$NAME" --query Policy --output text >"$WORK/fpolicy.json" 2>"$WORK/fpolicy.err"; then
    error_code_is "$WORK/fpolicy.err" ResourceNotFoundException GetPolicy && return 1
    return 3
  fi
  python3 -I -c 'import json, sys
doc = json.load(open(sys.argv[1])); sid, fn, rule = sys.argv[2:5]
named = [s for s in doc.get("Statement") or [] if s.get("Sid") == sid]
if not named: sys.exit(1)
want = {"Sid": sid, "Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "lambda:InvokeFunction",
        "Resource": fn, "Condition": {"ArnLike": {"AWS:SourceArn": rule}}}
sys.exit(0 if len(named) == 1 and named[0] == want else 2)' "$WORK/fpolicy.json" "${NAME}-schedule" "$FUNCTION_ARN" "$RULE_ARN"
}
allowed=no
for _ in $(seq 1 "$TRIES"); do
  rc=0; permitted || rc=$?
  case "$rc" in
    0) allowed=yes; break ;;
    1) aws lambda add-permission --function-name "$NAME" --statement-id "${NAME}-schedule" --action lambda:InvokeFunction \
         --principal events.amazonaws.com --source-arn "$RULE_ARN" >/dev/null 2>"$WORK/permission.err" || true ;;
    2) aws lambda remove-permission --function-name "$NAME" --statement-id "${NAME}-schedule" >/dev/null 2>"$WORK/permission.err" || true ;;
    *) die "the function's policy could not be read ($(grep -m 1 '[^[:space:]]' "$WORK/fpolicy.err" | head -c 200)); the schedule's right to invoke it is unknown" ;;
  esac
  sleep "$PAUSE"
done
[ "$allowed" = yes ] || die "the schedule's right to invoke the function is not in the function's policy after ${TRIES} tries ($(grep -m 1 '[^[:space:]]' "$WORK/permission.err" 2>/dev/null | head -c 200))"
echo "the schedule, and nothing else under that name, may invoke the function: read from its policy"
FAILED=$(aws events put-targets --rule "$NAME" --targets "Id=1,Arn=${FUNCTION_ARN}" --query FailedEntryCount --output text)
[ "$FAILED" = "0" ] || die "the schedule's target was refused (${FAILED} failed)"

echo "### one run, checked (a first run issues a certificate and can take some minutes) ###"
ERROR=$(aws lambda invoke --function-name "$NAME" --payload '{}' --cli-binary-format raw-in-base64-out \
  --cli-read-timeout $((TIMEOUT + 60)) --cli-connect-timeout 10 "$WORK/out.json" --query FunctionError --output text) \
  || die "the function could not be invoked"
[ "$ERROR" = "None" ] || { cat "$WORK/out.json" >&2; die "the function's run failed (${ERROR})"; }
RESULT=$(python3 -I -c 'import json, sys
answer = json.load(open(sys.argv[1]))
print(answer.get("result", "") if isinstance(answer, dict) else "")' "$WORK/out.json") || die "the function's answer is not readable"
echo "the run answered: ${RESULT}"
latest > "$WORK/item.json" || die "the function's record could not be read"
show_records < "$WORK/item.json"
# Only these answers are a function that works: a certificate issued, or one that needs nothing yet.
case "$RESULT" in
  issued|"nothing to do") ;;
  *) die "the run did not issue or confirm a certificate (${RESULT}); the function and its schedule stay, and its record above says why" ;;
esac
# And only with its record written: the run says when its last write failed, and the mode's own record must hold
# the certificate the run spoke of. An older record, or none, is not this run's proof.
python3 -I -c 'import json, sys
stored = open(sys.argv[2]).read()             # empty when there is no item
answer, item, mode = json.load(open(sys.argv[1])), (json.loads(stored) if stored.strip() else {}).get("Item") or {}, sys.argv[3]
if answer.get("record_written") is False:
    sys.exit("the run could not write its record")
try:
    record = json.loads(item["record"]["S"]).get(mode)
except (KeyError, ValueError, TypeError, AttributeError):
    record = None
if not isinstance(record, dict) or not record.get("serial") or not record.get("not_after"):
    sys.exit("the record of mode %s names no certificate" % mode)
if answer["result"] == "issued" and (record.get("result") != "issued" or record.get("serial") != answer.get("serial")):
    sys.exit("the record of mode %s is not that of the certificate this run issued" % mode)
if answer["result"] == "nothing to do" and answer.get("next_renewal") != record.get("next_renewal"):
    sys.exit("the record of mode %s is not the one this run read" % mode)' "$WORK/out.json" "$WORK/item.json" "$MODE" 2>"$WORK/record.err" \
  || die "the run answered ${RESULT}, but its record does not stand behind it ($(head -c 200 "$WORK/record.err")); the step is not finished: run it again"
echo "the mode's record holds that certificate: read back"
SEEN=$(probe GetParameter aws ssm get-parameter --name "${PARAMS[$([ "$MODE" = staging ] && echo 2 || echo 0)]}" --query Parameter.Type --output text) \
  || die "the stored pair could not be asked about: ${SEEN}"
[ "$SEEN" = SecureString ] || die "the mode's pair is not stored as a SecureString (${SEEN})"
echo "DONE (${MODE}): the function runs every 12 hours; its pair is stored (never read here). The app is unchanged: no deploy reads the pair yet."
