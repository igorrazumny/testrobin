#!/usr/bin/env bash
# REQ-594 phase 2, step 3b: TestRobin's lifecycle reconciler in dry run, set up in AWS
# (the step 3 design, sections 2, 3 and 6; deploy/aws/lifecycle/reconciler.py).
#   (no argument)  sets it up; safe to repeat. The controller's credential in SSM, made once and never
#                  replaced (through a file, never on a command line); the lifecycle table (DynamoDB, on
#                  demand, key pk) with its time to live on the attribute "expires", which ends the operator
#                  commands' receipts after a day (the operator plan, section 3); the
#                  function's role, which may read the ECS service and its tasks, the credential, the item "app"
#                  and the operators' dry-run item "intent#dry-run", and write only the dry_run record of "app" and its version
#                  (read back, then proved with IAM's simulator); the function (Python 3.13, arm64, 30 s) and its schedule,
#                  every minute; then one run, checked, and its record shown. In
#                  dry run the function changes nothing but the item's dry_run attribute, so nothing users
#                  reach changes. The app gets the credential at its next deploy (deploy-fargate.sh), which
#                  turns its /_control/ paths on.
#   --status       only reads: the resources and the latest dry-run record.
#   --remove       the way back: the schedule, the function and its role go. The table and the credential
#                  stay; the app holds the credential until a deploy without it.
set -euo pipefail
REGION=us-east-2
EDGE_REGION=us-east-1        # CloudFront's web ACL
ACL_NAME=testrobin-app-edge
NAME=testrobin-lifecycle     # the table, the function, its role, its log and its schedule
CLUSTER=testrobin
SERVICE=testrobin
APP_URL=https://app.testrobin.ai
CREDENTIAL_PARAM=/testrobin/CONTROL_SECRET
ORIGIN_ZONE=testrobin.ai.              # the public zone that holds the origin name (make setup-origin-name)
ORIGIN_NAME=origin.app.testrobin.ai.   # as Route 53 writes it; the reconciler reads its routing record and never changes it
TTL_ATTRIBUTE=expires        # the table's time to live: a receipt holds its end here (operator plan, section 3)
RETENTION=14                 # days of the function's log
TRIES="${LIFECYCLE_TRIES:-12}"   # a new role takes a few seconds before Lambda may assume it
PAUSE="${LIFECYCLE_PAUSE:-5}"    # seconds between those tries
HERE=$(cd "$(dirname "$0")" && pwd)

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
# The service's own code for a failed call, read from the start of the first line with text and for the operation
# that was asked, never looked for anywhere else in a message: a denial can name a caller, or quote an error, that
# holds the word for "not found".
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}
# probe OPERATION CMD...: prints the answer, or "missing" only when AWS says, for that operation, that the thing does
# not exist; any other failed read is "unreadable (<cause>)" and returns 1, never absence (the rule of
# setup-wake).
probe() {
  local op=$1 out err
  shift
  if out=$("$@" 2>"$WORK/probe.err"); then echo "${out:-present}"; return 0; fi
  if error_code_is "$WORK/probe.err" 'ResourceNotFoundException|NoSuchEntity|ParameterNotFound' "$op"; then echo missing; return 0; fi
  # The AWS CLI writes a blank line before its error: the first line with text.
  err=$(grep -m 1 '[^[:space:]]' "$WORK/probe.err" || true)
  echo "unreadable (${err:-no answer})"; return 1
}
# present OPERATION CMD...: 0 when it exists, 1 when AWS says it does not; stops the script when it cannot be read.
present() {
  local seen
  seen=$(probe "$@") || die "could not read whether it exists: $seen; nothing more was changed"
  [ "$seen" != missing ]
}

MODE=setup
[ $# -le 1 ] || die "too many arguments (usage: setup-lifecycle.sh [--status|--remove])"
case "${1:-}" in
  "") ;;
  --status) MODE=status ;;
  --remove) MODE=remove ;;
  *) die "unknown argument: $1 (usage: setup-lifecycle.sh [--status|--remove])" ;;
esac
for t in aws openssl python3; do command -v "$t" >/dev/null || die "$t is needed"; done

WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"
TABLE_ARN="arn:aws:dynamodb:${REGION}:${ACCOUNT}:table/${NAME}"
PARAM_ARN="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter${CREDENTIAL_PARAM}"
LOG_GROUP="/aws/lambda/${NAME}"

show_record() {  # the latest dry-run record from get-item's JSON on stdin, readable
  python3 -I -c 'import datetime, json, sys
sys.path.insert(0, sys.argv[1])
from reconciler import plain
item = json.load(sys.stdin).get("Item") or {}
if "dry_run" not in item:
    print("  (no dry run recorded yet)"); sys.exit(0)
d = plain(item["dry_run"])
print("  at:", datetime.datetime.fromtimestamp(d["at"], datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"))
for key in ("would", "why", "email_igor", "awake", "pending", "marks"):
    print(f"  {key}:", json.dumps(d.get(key)) if key in ("awake", "pending", "marks") else d.get(key))
print("  origin name:", json.dumps((d.get("observed") or {}).get("origin")))' "$HERE/lifecycle"
}
ttl() {  # "<status> <attribute>" of the table's time to live
  aws dynamodb describe-time-to-live --table-name "$NAME" --region "$REGION" \
    --query 'TimeToLiveDescription.[TimeToLiveStatus,AttributeName]' --output text
}
latest() {
  aws dynamodb get-item --table-name "$NAME" --region "$REGION" --key '{"pk": {"S": "app"}}' --consistent-read \
    --projection-expression dry_run --output json
}

if [ "$MODE" = status ]; then
  echo "table:      $(probe DescribeTable aws dynamodb describe-table --table-name "$NAME" --region "$REGION" --query 'Table.TableStatus' --output text)"
  echo "time to live: $(probe DescribeTimeToLive ttl | tr '\t' ' ')"
  echo "function:   $(probe GetFunctionConfiguration aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" --query State --output text)"
  echo "schedule:   $(probe DescribeRule aws events describe-rule --name "$NAME" --region "$REGION" --query State --output text)"
  seen=$(probe GetParameter aws ssm get-parameter --name "$CREDENTIAL_PARAM" --region "$REGION" --query Parameter.Name --output text) \
    && [ "$seen" != missing ] && seen=present   # never the value: only that it exists
  echo "credential: $seen"
  echo "latest dry run:"
  seen=$(probe GetItem latest) || { echo "  $seen"; exit 0; }
  case "$seen" in   # an empty answer (probe's "present") is no app item yet: the CLI prints nothing
    missing) echo "  (no table)" ;;
    present) echo "  (no dry run recorded yet)" ;;
    *) show_record <<< "$seen" ;;
  esac
  exit 0
fi

if [ "$MODE" = remove ]; then
  if present DescribeRule aws events describe-rule --name "$NAME" --region "$REGION"; then
    aws events remove-targets --rule "$NAME" --ids 1 --region "$REGION" >/dev/null
    aws events delete-rule --name "$NAME" --region "$REGION"
    echo "schedule removed"
  fi
  if present GetFunction aws lambda get-function --function-name "$NAME" --region "$REGION"; then
    aws lambda delete-function --function-name "$NAME" --region "$REGION"
    echo "function removed"
  fi
  if present GetRole aws iam get-role --role-name "$NAME"; then
    aws iam delete-role-policy --role-name "$NAME" --policy-name "$NAME" 2>/dev/null || true
    aws iam delete-role --role-name "$NAME"
    echo "role removed"
  fi
  echo "kept: the table ${NAME} and ${CREDENTIAL_PARAM}"
  exit 0
fi

echo "### the origin name's zone (${ORIGIN_ZONE}) ###"
# Exactly one zone of that name, and public: two zones can carry one name, and a listing's order is no choice.
aws route53 list-hosted-zones --output json > "$WORK/zones.json" || die "the hosted zones could not be read; nothing was changed"
ORIGIN_ZONE_ID=$(python3 -I -c 'import json, re, sys
answer = json.load(sys.stdin)
zones = answer.get("HostedZones")
if not isinstance(zones, list) or answer.get("IsTruncated") or answer.get("NextToken") or answer.get("NextMarker"):
    sys.exit("the hosted zones did not read as one whole list")
named = [z for z in zones if isinstance(z, dict) and z.get("Name") == sys.argv[1]]
if len(named) != 1:
    sys.exit(f"{len(named)} hosted zones are named {sys.argv[1]}; exactly one is expected")
found = re.fullmatch(r"/hostedzone/(Z[A-Z0-9]+)", str(named[0].get("Id", "")))
if not found or (named[0].get("Config") or {}).get("PrivateZone") is not False:
    sys.exit("the zone did not read as a public zone with an id")
print(found.group(1))' "$ORIGIN_ZONE" < "$WORK/zones.json") || die "the origin name's zone could not be told; nothing was changed"
need "$ORIGIN_ZONE_ID" "the origin name's zone id"
ORIGIN_ZONE_ARN="arn:aws:route53:::hostedzone/${ORIGIN_ZONE_ID}"
echo "the one public zone named ${ORIGIN_ZONE} is ${ORIGIN_ZONE_ID}"

# The reconciler sends the credential through app.testrobin.ai, so a request of it that a firewall rule counts or
# blocks must not write it to a log: setup-edge.py redacts x-testrobin-control in the
# firewall's log and the web ACL's data protection. Nothing is made before both are confirmed.
echo "### the firewall never logs the controller's credential ###"
read -r ACL_ARN ACL_ID < <(aws wafv2 list-web-acls --scope CLOUDFRONT --region "$EDGE_REGION" \
  --query "WebACLs[?Name=='${ACL_NAME}'] | [0].[ARN,Id]" --output text) || true
need "${ACL_ARN:-}" "the web ACL ${ACL_NAME}"
if aws wafv2 get-logging-configuration --resource-arn "$ACL_ARN" --region "$EDGE_REGION" \
     --query 'LoggingConfiguration.RedactedFields[].SingleHeader.Name' --output text >"$WORK/redacted.txt" 2>"$WORK/redacted.err"; then
  tr '\t' '\n' < "$WORK/redacted.txt" | grep -qx x-testrobin-control \
    || die "the firewall's log does not redact x-testrobin-control: apply make setup-edge first"
  echo "its log redacts the header"
elif error_code_is "$WORK/redacted.err" WAFNonexistentItemException GetLoggingConfiguration; then
  echo "it keeps no log"
else
  cat "$WORK/redacted.err" >&2
  die "could not read the firewall's log configuration"
fi
# The data protection is judged by its whole entries, not by key names: the same
# name can protect a cookie or a query argument instead of the header, and an entry can be set to keep the value
# in rule-match or rate-based details. Every header entry naming x-testrobin-control must replace or hash it with
# neither exception, and there must be one; anything else, or an answer that is not this structure, stops here.
aws wafv2 get-web-acl --name "$ACL_NAME" --scope CLOUDFRONT --id "${ACL_ID:-}" --region "$EDGE_REGION" \
  --query 'WebACL.DataProtectionConfig' --output json >"$WORK/protection.json" \
  || die "could not read the web ACL's data protection"
python3 -I -c 'import json, sys
entries = (json.load(open(sys.argv[1])) or {}).get("DataProtections") or []
header = [p for p in entries if p["Field"]["FieldType"] == "SINGLE_HEADER"
          and "x-testrobin-control" in [k.lower() for k in p["Field"].get("FieldKeys") or []]]
whole = [p for p in header if p.get("Action") in ("SUBSTITUTION", "HASH")
         and p.get("ExcludeRuleMatchDetails", False) is False and p.get("ExcludeRateBasedDetails", False) is False]
sys.exit(0 if header and whole == header else 1)' "$WORK/protection.json" 2>/dev/null \
  || die "the web ACL's data protection does not replace the header x-testrobin-control in every detail: apply make setup-edge first"
echo "its data protection replaces the header in every detail"

echo "### the controller's credential (${CREDENTIAL_PARAM}) ###"
if present GetParameter aws ssm get-parameter --name "$CREDENTIAL_PARAM" --region "$REGION"; then
  echo "present, kept (the app holds it)"
else  # put-parameter without --overwrite: an existing value is never replaced
  openssl rand -hex 32 | tr -d '\n' > "$WORK/credential"
  aws ssm put-parameter --name "$CREDENTIAL_PARAM" --type SecureString --value "file://${WORK}/credential" \
    --region "$REGION" >/dev/null
  rm -f "$WORK/credential"
  echo "created"
fi

echo "### the lifecycle table (${NAME}) ###"
if present DescribeTable aws dynamodb describe-table --table-name "$NAME" --region "$REGION"; then
  echo "present"
else
  aws dynamodb create-table --table-name "$NAME" --billing-mode PAY_PER_REQUEST \
    --attribute-definitions AttributeName=pk,AttributeType=S --key-schema AttributeName=pk,KeyType=HASH \
    --region "$REGION" >/dev/null
  aws dynamodb wait table-exists --table-name "$NAME" --region "$REGION"
  echo "created"
fi

# The operator commands' receipts end after a day by the table's time to live: a timestamp alone deletes nothing. A time to live on another attribute
# was set elsewhere and is never changed here.
echo "### the table's time to live, on ${TTL_ATTRIBUTE} ###"
TTL_NOW=$(ttl) || die "could not read the table's time to live"
read -r TTL_STATUS TTL_NAME <<< "$TTL_NOW"
case "${TTL_STATUS:-}" in
  ENABLED|ENABLING)
    [ "${TTL_NAME:-}" = "$TTL_ATTRIBUTE" ] \
      || die "the table's time to live is on ${TTL_NAME:-another attribute}, not ${TTL_ATTRIBUTE}; the time to live was not changed: check it"
    echo "on (${TTL_STATUS})" ;;
  DISABLED)
    aws dynamodb update-time-to-live --table-name "$NAME" --region "$REGION" \
      --time-to-live-specification "Enabled=true,AttributeName=${TTL_ATTRIBUTE}" >/dev/null
    TTL_NOW=$(ttl) || die "could not read the table's time to live back"
    read -r TTL_STATUS TTL_NAME <<< "$TTL_NOW"
    case "${TTL_STATUS:-}" in ENABLED|ENABLING) ;; *) die "the table's time to live did not turn on (${TTL_STATUS:-no answer})" ;; esac
    [ "${TTL_NAME:-}" = "$TTL_ATTRIBUTE" ] || die "the table's time to live is on ${TTL_NAME:-no attribute}, not ${TTL_ATTRIBUTE}"
    echo "turned on (${TTL_STATUS})" ;;
  *) die "the table's time to live is ${TTL_STATUS:-unreadable}: run this again once it has settled" ;;
esac

echo "### the function's role (${NAME}) ###"
cat > "$WORK/trust.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
  "Action": "sts:AssumeRole"}]}
JSON
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "ReadOwnItem", "Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app", "intent#dry-run"]},
                 "Null": {"dynamodb:LeadingKeys": "false"}}},
  {"Sid": "WriteOwnRecord", "Effect": "Allow", "Action": "dynamodb:UpdateItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app"], "dynamodb:Attributes": ["pk", "dry_run", "dry_run_version"]},
                 "Null": {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"},
                 "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"}}},
  {"Sid": "ReadService", "Effect": "Allow", "Action": "ecs:DescribeServices",
   "Resource": "arn:aws:ecs:${REGION}:${ACCOUNT}:service/${CLUSTER}/${SERVICE}"},
  {"Sid": "ListTasks", "Effect": "Allow", "Action": "ecs:ListTasks", "Resource": "*",
   "Condition": {"ArnEquals": {"ecs:cluster": "arn:aws:ecs:${REGION}:${ACCOUNT}:cluster/${CLUSTER}"}}},
  {"Sid": "ReadTasks", "Effect": "Allow", "Action": ["ecs:DescribeTasks", "ecs:GetTaskProtection"],
   "Resource": "arn:aws:ecs:${REGION}:${ACCOUNT}:task/${CLUSTER}/*"},
  {"Sid": "Credential", "Effect": "Allow", "Action": "ssm:GetParameter", "Resource": "${PARAM_ARN}"},
  {"Sid": "DecryptCredential", "Effect": "Allow", "Action": "kms:Decrypt", "Resource": "*",
   "Condition": {"StringEquals": {"kms:ViaService": "ssm.${REGION}.amazonaws.com",
                                  "kms:EncryptionContext:PARAMETER_ARN": "${PARAM_ARN}"}}},
  {"Sid": "ReadOriginName", "Effect": "Allow", "Action": "route53:ListResourceRecordSets", "Resource": "${ORIGIN_ZONE_ARN}"},
  {"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
   "Resource": "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:${LOG_GROUP}:*"}]}
JSON
if present GetRole aws iam get-role --role-name "$NAME"; then
  echo "present"
else
  aws iam create-role --role-name "$NAME" --assume-role-policy-document "file://${WORK}/trust.json" \
    --description "TestRobin lifecycle reconciler (REQ-594)" >/dev/null
  echo "created"
fi
aws iam put-role-policy --role-name "$NAME" --policy-name "$NAME" --policy-document "file://${WORK}/policy.json"
ROLE_ARN=$(aws iam get-role --role-name "$NAME" --query Role.Arn --output text)
need "$ROLE_ARN" "the role's ARN"
aws iam get-role-policy --role-name "$NAME" --policy-name "$NAME" --query PolicyDocument --output json > "$WORK/got.json" \
  || die "could not read the role's policy back"
python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' \
  "$WORK/policy.json" "$WORK/got.json" || die "the role's policy is not the one just set"

# The proof: what the role may do, as IAM's simulator evaluates it. Only a decision IAM
# gave counts; a failed call or any other answer fails, so an error never passes as a denial.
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
VIA="kms:ViaService=ssm.${REGION}.amazonaws.com"
proved=no
for _ in $(seq 1 "$TRIES"); do
  if allows dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" \
     && allows dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[intent#dry-run]" \
     && denies dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[intent#live]" \
     && denies dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[other]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[intent#dry-run]" "dynamodb:Attributes=[op]" \
     && allows dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" "dynamodb:Attributes=[dry_run]" \
     && allows dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" "dynamodb:Attributes=[dry_run,dry_run_version]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" "dynamodb:Attributes=[state]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" "dynamodb:Attributes=[dry_run,state]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[other]" "dynamodb:Attributes=[dry_run]" \
     && denies dynamodb:PutItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" \
     && allows ssm:GetParameter "$PARAM_ARN" \
     && denies ssm:GetParameter "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/testrobin/DATABASE_URL" \
     && allows kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${PARAM_ARN}" \
     && denies kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/testrobin/DATABASE_URL" \
     && allows route53:ListResourceRecordSets "$ORIGIN_ZONE_ARN" \
     && denies route53:ChangeResourceRecordSets "$ORIGIN_ZONE_ARN" \
     && denies route53:ListResourceRecordSets "arn:aws:route53:::hostedzone/ZOTHERZONE000" \
     && denies ecs:UpdateService "arn:aws:ecs:${REGION}:${ACCOUNT}:service/${CLUSTER}/${SERVICE}"; then
    proved=yes; break
  fi
  sleep "$PAUSE"
done
[ "$proved" = yes ] || die "IAM's simulator does not show the role limited to its own item, record, credential and the reading of the origin name's zone"
echo "the role reads its own item and the operators' dry-run item, writes only its dry_run record, reads only its credential, lists the origin name's zone and changes no record: proved with IAM's simulator"

echo "### the function (${NAME}) ###"
python3 -I -m zipfile -c "$WORK/reconciler.zip" "$HERE/lifecycle/reconciler.py"
cat > "$WORK/env.json" <<JSON
{"Variables": {"LIFECYCLE_TABLE": "${NAME}", "ECS_CLUSTER": "${CLUSTER}", "ECS_SERVICE": "${SERVICE}",
               "APP_URL": "${APP_URL}", "CONTROL_CREDENTIAL_PARAM": "${CREDENTIAL_PARAM}",
               "ORIGIN_ZONE_ID": "${ORIGIN_ZONE_ID}", "ORIGIN_NAME": "${ORIGIN_NAME}"}}
JSON
aws logs create-log-group --log-group-name "$LOG_GROUP" --region "$REGION" 2>/dev/null || true  # it may exist
aws logs put-retention-policy --log-group-name "$LOG_GROUP" --retention-in-days "$RETENTION" --region "$REGION"
SETTINGS=(--runtime python3.13 --handler reconciler.handler --role "$ROLE_ARN" --timeout 30 --memory-size 128
          --environment "file://${WORK}/env.json")
if present GetFunction aws lambda get-function --function-name "$NAME" --region "$REGION"; then
  aws lambda update-function-code --function-name "$NAME" --zip-file "fileb://${WORK}/reconciler.zip" \
    --region "$REGION" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION"
  aws lambda update-function-configuration --function-name "$NAME" "${SETTINGS[@]}" --region "$REGION" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION"
  echo "updated"
else
  made=""
  for _ in $(seq 1 "$TRIES"); do
    if aws lambda create-function --function-name "$NAME" "${SETTINGS[@]}" --architectures arm64 \
        --zip-file "fileb://${WORK}/reconciler.zip" --region "$REGION" >/dev/null 2>"$WORK/create.err"; then
      made=1; break
    fi
    grep -q "cannot be assumed" "$WORK/create.err" || { cat "$WORK/create.err" >&2; die "the function could not be created"; }
    sleep "$PAUSE"
  done
  [ -n "$made" ] || die "Lambda could still not assume the new role after ${TRIES} tries"
  aws lambda wait function-active-v2 --function-name "$NAME" --region "$REGION"
  echo "created"
fi
if ! aws lambda put-function-concurrency --function-name "$NAME" --reserved-concurrent-executions 1 \
    --region "$REGION" >/dev/null 2>&1; then
  echo "WARNING: one run at a time could not be reserved (the account's concurrency limit); harmless in dry run" >&2
fi
FUNCTION_ARN=$(aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" \
  --query FunctionArn --output text)
need "$FUNCTION_ARN" "the function's ARN"

echo "### the schedule, every minute ###"
RULE_ARN=$(aws events put-rule --name "$NAME" --schedule-expression "rate(1 minute)" --state ENABLED \
  --description "TestRobin lifecycle reconciler (REQ-594)" --region "$REGION" --query RuleArn --output text)
need "$RULE_ARN" "the schedule's ARN"
if ! aws lambda add-permission --function-name "$NAME" --statement-id "${NAME}-schedule" \
    --action lambda:InvokeFunction --principal events.amazonaws.com --source-arn "$RULE_ARN" \
    --region "$REGION" >/dev/null 2>"$WORK/permission.err"; then
  grep -q ResourceConflictException "$WORK/permission.err" \
    || { cat "$WORK/permission.err" >&2; die "the schedule may not invoke the function"; }
fi
FAILED=$(aws events put-targets --rule "$NAME" --targets "Id=1,Arn=${FUNCTION_ARN}" --region "$REGION" \
  --query FailedEntryCount --output text)
[ "$FAILED" = "0" ] || die "the schedule's target was refused (${FAILED} failed)"

echo "### one run, checked ###"
ERROR=$(aws lambda invoke --function-name "$NAME" --payload '{}' --cli-binary-format raw-in-base64-out \
  "$WORK/out.json" --region "$REGION" --query FunctionError --output text)
[ "$ERROR" = "None" ] || { cat "$WORK/out.json" >&2; die "the function's first run failed (${ERROR})"; }
latest > "$WORK/item.json"
show_record < "$WORK/item.json"
echo "Dry run: the function records what it would do every minute and changes nothing users reach (REQ-594 step 3)."
