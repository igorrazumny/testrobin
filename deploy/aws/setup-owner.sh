#!/usr/bin/env bash
# REQ-594 step 6 part 4 (b), b2.2: the lifecycle owner's function, set up in AWS and left INACTIVE
# (the step 6 adapter design, sections 2 and 8; deploy/aws/lifecycle/owner_function.py).
#   (no argument)  sets it up; safe to repeat while no owner is on the item. It READS FIRST and makes nothing unless
#                  all of this is there: exactly one public zone named testrobin.ai., the controller's credential
#                  (made by make setup-lifecycle; never made, replaced or shown here), the lifecycle table, the service
#                  ACTIVE, and NO owner on the item "app". Then, each read back before the next: the function's role
#                  (proved with IAM's simulator, allowed AND denied, before the function exists); its log, 14 days;
#                  the function (Python 3.13, arm64, 256 MB, 300 s; the five modules and nothing else); one run at a
#                  time reserved (only when the account keeps 100 unreserved; no schedule for a function that is not
#                  reserved); no retry and no event older than 60 s; the schedule, every minute; then one synchronous
#                  run, which must answer "inactive". Ownership stays INACTIVE: the function does nothing at every tick
#                  until make owner ARGS=--activate, which is another step with its own go.
#   --status       only reads: the role, the function, its reservation, its asynchronous settings, the schedule, and
#                  whether the item holds an owner. Never a secret.
#   --remove       the way back: the schedule, the function and its role go. REFUSED while the item holds an owner (the
#                  function is then the lifecycle's only actor; deactivation is not built) and when the item cannot be
#                  read. The table, the credential and the log stay.
set -euo pipefail
REGION=us-east-2
NAME=testrobin-owner         # the function, its role, its log and its schedule
TABLE=testrobin-lifecycle    # made by make setup-lifecycle
CLUSTER=testrobin
SERVICE=testrobin
APP_URL=https://app.testrobin.ai
CREDENTIAL_PARAM=/testrobin/CONTROL_SECRET        # the controller's credential, made by make setup-lifecycle
MARK_PARAM=/testrobin/origin/handed-over          # the hand-over mark of the origin name, made by its mover
ORIGIN_ZONE=testrobin.ai.              # the public zone that holds the origin name
ORIGIN_NAME=origin.app.testrobin.ai.   # as Route 53 writes it
ORIGIN_NAME_PLAIN=origin.app.testrobin.ai   # as Route 53's condition keys want it: lower case, no final dot
RETENTION=14                 # days of the function's log
KEEP_UNRESERVED=100          # what the account must keep unreserved after a reservation (AWS refuses less)
TRIES="${OWNER_TRIES:-12}"   # a new role takes a few seconds before Lambda may assume it
PAUSE="${OWNER_PAUSE:-5}"    # seconds between those tries
MODULES=(owner_function.py owner_world.py owner_store.py owner.py origin_mover.py)
HERE=$(cd "$(dirname "$0")" && pwd)

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }
# The service's own code for a failed call, read from the start of the first line with text and for the operation
# that was asked, never looked for anywhere else in a message (the rule of setup-lifecycle.sh).
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}
# probe OPERATION CMD...: prints the answer, or "missing" only when AWS says, for that operation, that the thing does
# not exist; any other failed read is "unreadable (<cause>)" and returns 1, never absence.
probe() {
  local op=$1 out err
  shift
  if out=$("$@" 2>"$WORK/probe.err"); then echo "${out:-present}"; return 0; fi
  if error_code_is "$WORK/probe.err" 'ResourceNotFoundException|NoSuchEntity|ParameterNotFound' "$op"; then echo missing; return 0; fi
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
[ $# -le 1 ] || die "too many arguments (usage: setup-owner.sh [--status|--remove])"
case "${1:-}" in
  "") ;;
  --status) MODE=status ;;
  --remove) MODE=remove ;;
  *) die "unknown argument: $1 (usage: setup-owner.sh [--status|--remove])" ;;
esac
for t in aws python3; do command -v "$t" >/dev/null || die "$t is needed"; done

WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"
TABLE_ARN="arn:aws:dynamodb:${REGION}:${ACCOUNT}:table/${TABLE}"
PARAM_ARN="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter${CREDENTIAL_PARAM}"
MARK_ARN="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter${MARK_PARAM}"
SERVICE_ARN="arn:aws:ecs:${REGION}:${ACCOUNT}:service/${CLUSTER}/${SERVICE}"
CLUSTER_ARN="arn:aws:ecs:${REGION}:${ACCOUNT}:cluster/${CLUSTER}"
LOG_GROUP="/aws/lambda/${NAME}"

# owned: "owner" when the item app holds an owner or its version, "none" when it holds neither (or is not there yet);
# fails when the item cannot be read: that is never taken for "no owner".
owned() {
  local out
  out=$(aws dynamodb get-item --table-name "$TABLE" --region "$REGION" --key '{"pk": {"S": "app"}}' --consistent-read \
    --projection-expression "#o, owner_version" --expression-attribute-names '{"#o": "owner"}' --output json) || return 1
  python3 -I -c 'import json, sys
text = sys.stdin.read()                     # the CLI prints nothing at all for an item that does not exist
item = json.loads(text).get("Item", {}) if text.strip() else {}
if not isinstance(item, dict):
    sys.exit(1)
print("owner" if "owner" in item or "owner_version" in item else "none")' <<< "$out"
}
reserved() {  # the function's reserved concurrency: a number, or None when none is set
  aws lambda get-function-concurrency --function-name "$NAME" --region "$REGION" \
    --query ReservedConcurrentExecutions --output text
}
asynchronous() {  # "<retries> <oldest event, seconds>" of the function's asynchronous settings
  aws lambda get-function-event-invoke-config --function-name "$NAME" --region "$REGION" \
    --query '[MaximumRetryAttempts,MaximumEventAgeInSeconds]' --output text
}

if [ "$MODE" = status ]; then
  echo "role:        $(probe GetRole aws iam get-role --role-name "$NAME" --query Role.Arn --output text)"
  echo "function:    $(probe GetFunctionConfiguration aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" --query State --output text)"
  echo "reservation: $(probe GetFunctionConcurrency reserved)"
  echo "asynchronous (retries, oldest event in s): $(probe GetFunctionEventInvokeConfig asynchronous | tr '\t' ' ')"
  echo "schedule:    $(probe DescribeRule aws events describe-rule --name "$NAME" --region "$REGION" --query State --output text)"
  if seen=$(owned); then
    [ "$seen" = owner ] && echo "ownership:   ACTIVE (the item holds an owner)" || echo "ownership:   INACTIVE (no owner on the item)"
  else
    echo "ownership:   unreadable (the item could not be read)"
  fi
  exit 0
fi

if [ "$MODE" = remove ]; then
  seen=$(owned) || die "the item app could not be read, so it is not known whether an owner is active; nothing was removed"
  [ "$seen" = none ] || die "ownership is ACTIVE (the item app holds an owner): the function is the lifecycle's only actor and deactivation is not built; nothing was removed"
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
  echo "kept: the table ${TABLE}, ${CREDENTIAL_PARAM} and the log ${LOG_GROUP}"
  exit 0
fi

echo "### reads first: nothing is made unless all of this is there ###"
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
present GetParameter aws ssm get-parameter --name "$CREDENTIAL_PARAM" --region "$REGION" --query Parameter.Name --output text \
  || die "the controller's credential ${CREDENTIAL_PARAM} is not there: make setup-lifecycle makes it; nothing was changed"
echo "the controller's credential is there (kept; never shown)"
present DescribeTable aws dynamodb describe-table --table-name "$TABLE" --region "$REGION" --query Table.TableStatus --output text \
  || die "the lifecycle table ${TABLE} is not there: make setup-lifecycle makes it; nothing was changed"
echo "the lifecycle table is there"
STATUS=$(aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" --region "$REGION" \
  --query 'services[0].status' --output text) || die "the service ${CLUSTER}/${SERVICE} could not be read; nothing was changed"
[ "$STATUS" = ACTIVE ] || die "the service ${CLUSTER}/${SERVICE} reads ${STATUS:-nothing}, not ACTIVE; nothing was changed"
echo "the service is ACTIVE"
seen=$(owned) || die "the item app could not be read, so it is not known whether an owner is active; nothing was changed"
[ "$seen" = none ] || die "ownership is ACTIVE (the item app holds an owner): this command changes nothing then (updating a live owner's function is not built); read with --status"
echo "no owner is on the item"

echo "### the function that is there, read before anything is changed ###"
# Nothing that can give authority to code is changed before that code is accepted (the adapter's contract, v .15): a
# function that is there may already name this command's role, so it is read before the role is made or its policy is
# put. What this command never sets and a function can carry: a layer (code beside the package, which runs with the
# function's role), a log that goes elsewhere or filters its lines, and a VPC attachment (which can cut off what the
# function must reach while its one inactive run still answers). The read-back after the update asks again.
carried() {  # $1: the function's configuration as read (JSON); prints what it carries and fails, or prints nothing
  python3 -I -c 'import json, sys
got, wrong = json.load(open(sys.argv[1])), []
if got.get("Layers"):
    wrong.append("it has layers: " + json.dumps(got["Layers"], sort_keys=True))
log = got.get("LoggingConfig")
if not isinstance(log, dict) or (log.get("LogFormat"), log.get("LogGroup")) != ("Text", sys.argv[2]):
    wrong.append("its log is not its own log group in text form: " + json.dumps(log, sort_keys=True))
if "VpcConfig" in got:                      # no attachment: no VpcConfig at all, or exactly the empty form AWS gives
    vpc = got["VpcConfig"]
    empty = (isinstance(vpc, dict) and set(vpc) - {"Ipv6AllowedForDualStack"} == {"SubnetIds", "SecurityGroupIds", "VpcId"}
             and (vpc["SubnetIds"], vpc["SecurityGroupIds"], vpc["VpcId"]) == ([], [], "") and vpc.get("Ipv6AllowedForDualStack", False) is False)
    if not empty:
        wrong.append("it is attached to a VPC, or its VPC form is not the empty one: " + json.dumps(vpc, sort_keys=True))
if wrong:
    sys.exit("; ".join(wrong))' "$1" "$LOG_GROUP"
}
UNCHANGED="nothing was changed (not the role or its policy, not the function, its rule or its targets)"
if present GetFunction aws lambda get-function --function-name "$NAME" --region "$REGION"; then
  aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" --output json > "$WORK/before.json" \
    || die "the function ${NAME} is there and could not be read; ${UNCHANGED}"
  carried "$WORK/before.json" \
    || die "the function ${NAME} is there and carries what this command never sets; ${UNCHANGED}"
  FUNCTION_THERE=yes; echo "present, and it carries nothing that this command does not set"
else
  FUNCTION_THERE=no; echo "not there yet"
fi

echo "### the function's role (${NAME}) ###"
cat > "$WORK/trust.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
  "Action": "sts:AssumeRole"}]}
JSON
NAMES=route53:ChangeResourceRecordSetsNormalizedRecordNames
TYPES=route53:ChangeResourceRecordSetsRecordTypes
ACTIONS=route53:ChangeResourceRecordSetsActions
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "ReadOwnItems", "Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app", "intent#live"]},
                 "Null": {"dynamodb:LeadingKeys": "false"}}},
  {"Sid": "WriteOwnJournals", "Effect": "Allow", "Action": "dynamodb:UpdateItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app"],
                   "dynamodb:Attributes": ["pk", "owner", "owner_version", "origin_journal", "origin_version"]},
                 "Null": {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"},
                 "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"}}},
  {"Sid": "TheService", "Effect": "Allow", "Action": ["ecs:DescribeServices", "ecs:UpdateService"], "Resource": "${SERVICE_ARN}"},
  {"Sid": "ListTasks", "Effect": "Allow", "Action": "ecs:ListTasks", "Resource": "*",
   "Condition": {"ArnEquals": {"ecs:cluster": "${CLUSTER_ARN}"}}},
  {"Sid": "ReadTasks", "Effect": "Allow", "Action": "ecs:DescribeTasks",
   "Resource": "arn:aws:ecs:${REGION}:${ACCOUNT}:task/${CLUSTER}/*"},
  {"Sid": "ReadDefinitionsAndInterfaces", "Effect": "Allow",
   "Action": ["ecs:DescribeTaskDefinition", "ec2:DescribeNetworkInterfaces"], "Resource": "*"},
  {"Sid": "ReadOriginName", "Effect": "Allow", "Action": "route53:ListResourceRecordSets", "Resource": "${ORIGIN_ZONE_ARN}"},
  {"Sid": "ChangeOriginName", "Effect": "Allow", "Action": "route53:ChangeResourceRecordSets", "Resource": "${ORIGIN_ZONE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"${NAMES}": ["${ORIGIN_NAME_PLAIN}"], "${TYPES}": ["A", "TXT"], "${ACTIONS}": ["CREATE", "DELETE"]},
                 "Null": {"${NAMES}": "false", "${TYPES}": "false", "${ACTIONS}": "false"}}},
  {"Sid": "ReadChange", "Effect": "Allow", "Action": "route53:GetChange", "Resource": "arn:aws:route53:::change/*"},
  {"Sid": "CredentialAndMark", "Effect": "Allow", "Action": "ssm:GetParameter", "Resource": ["${PARAM_ARN}", "${MARK_ARN}"]},
  {"Sid": "DecryptCredential", "Effect": "Allow", "Action": "kms:Decrypt", "Resource": "*",
   "Condition": {"StringEquals": {"kms:ViaService": "ssm.${REGION}.amazonaws.com",
                                  "kms:EncryptionContext:PARAMETER_ARN": "${PARAM_ARN}"}}},
  {"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
   "Resource": "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:${LOG_GROUP}:*"}]}
JSON
# The role's whole inventory, of a role that is there and of one this run made alike: its trust is exactly Lambda's
# (compared as JSON), its inline policies are none (before the policy is put) or the one this command names, it has no
# attached policy and no permissions boundary. Each listing is read whole: one that is cut, malformed or not readable
# is never an empty one. Anything else is somebody else's doing: it is said and refused, never repaired here.
inventory() {  # $1: "before" the policy is put, or "after"
  aws iam get-role --role-name "$NAME" --output json > "$WORK/role.json" || return 1
  aws iam list-role-policies --role-name "$NAME" --output json > "$WORK/inline.json" || return 1
  aws iam list-attached-role-policies --role-name "$NAME" --output json > "$WORK/attached.json" || return 1
  python3 -I -c 'import json, sys
role, inline, attached, trust = (json.load(open(path)) for path in sys.argv[1:5])
name, when, wrong = sys.argv[5], sys.argv[6], []
role = role.get("Role") if isinstance(role, dict) else None
if not isinstance(role, dict) or not isinstance(inline, dict) or not isinstance(attached, dict):
    sys.exit("the role, or a listing of its policies, did not read as one")
if role.get("AssumeRolePolicyDocument") != trust:
    wrong.append("its trust is not Lambda alone: " + json.dumps(role.get("AssumeRolePolicyDocument"), sort_keys=True))
if "PermissionsBoundary" in role:
    wrong.append("it has a permissions boundary")
for listing, key, allowed in ((inline, "PolicyNames", [[name]] if when == "after" else [[], [name]]), (attached, "AttachedPolicies", [[]])):
    if not isinstance(listing.get(key), list) or listing.get("IsTruncated") or listing.get("Marker"):
        sys.exit(f"the role\x27s {key} did not read as one whole list")
    if listing[key] not in allowed:
        wrong.append(f"its {key} are {json.dumps(listing[key])}")
if wrong:
    sys.exit("the role as read: " + "; ".join(wrong))' "$WORK/role.json" "$WORK/inline.json" "$WORK/attached.json" "$WORK/trust.json" "$NAME" "$1"
}
if present GetRole aws iam get-role --role-name "$NAME"; then      # read and accepted, still changing nothing
  inventory before || die "the role ${NAME} is there and is not the role this command makes, or could not be read whole; nothing of it was changed"
  ROLE_THERE=yes; echo "present, and exactly this command's role"
else
  ROLE_THERE=no; echo "not there yet"
fi

echo "### this run's package ###"
(cd "$HERE/lifecycle" && python3 -I -m zipfile -c "$WORK/owner.zip" "${MODULES[@]}") || die "the function's package could not be made; nothing was changed"
CODE=$(python3 -I -c 'import base64, hashlib, sys
print(base64.b64encode(hashlib.sha256(open(sys.argv[1], "rb").read()).digest()).decode())' "$WORK/owner.zip") || die "the package's hash could not be made; nothing was changed"
if [ "$FUNCTION_THERE" = yes ]; then
  # The function that is there may already name this role: it gets this run's package, and its hash is read back,
  # BEFORE the role is made or its permissions change, so that no new authority goes to code this run did not install.
  # It stays invocable meanwhile: this orders this command's own changes, and ends nothing that is already running.
  INSTALL="the role and its permissions were not changed; this run made no reservation and no schedule"
  aws lambda update-function-code --function-name "$NAME" --zip-file "fileb://${WORK}/owner.zip" --architectures arm64 \
    --region "$REGION" >/dev/null || die "this run's package could not be installed on the function ${NAME}; ${INSTALL}"
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION" \
    || die "the function ${NAME} did not finish its update to this run's package; ${INSTALL}"
  aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" --output json > "$WORK/installed.json" \
    || die "the function ${NAME} could not be read after its package was installed; ${INSTALL}"
  python3 -I -c 'import json, sys
got = json.load(open(sys.argv[1]))
seen = (got.get("CodeSha256"), got.get("Architectures"), got.get("LastUpdateStatus"))
if seen != (sys.argv[2], ["arm64"], "Successful"):
    sys.exit("the function as read after its package was installed: " + json.dumps(seen))' "$WORK/installed.json" "$CODE" \
    || die "the function ${NAME} does not read back with this run's package on arm64; ${INSTALL}"
  echo "the function that is there runs this run's package on arm64, read back by its hash, before the role is changed"
fi

echo "### the role's permissions ###"
if [ "$ROLE_THERE" = no ]; then
  aws iam create-role --role-name "$NAME" --assume-role-policy-document "file://${WORK}/trust.json" \
    --description "TestRobin lifecycle owner (REQ-594)" >/dev/null
  echo "the role: created"
fi
aws iam put-role-policy --role-name "$NAME" --policy-name "$NAME" --policy-document "file://${WORK}/policy.json"
ROLE_ARN=$(aws iam get-role --role-name "$NAME" --query Role.Arn --output text)
need "$ROLE_ARN" "the role's ARN"
aws iam get-role-policy --role-name "$NAME" --policy-name "$NAME" --query PolicyDocument --output json > "$WORK/got.json" \
  || die "could not read the role's policy back"
python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' \
  "$WORK/policy.json" "$WORK/got.json" || die "the role's policy is not the one just set; no function was made"
inventory after || die "the role does not read back as this command makes it; no function was made"

# The proof: what the role may do, as IAM's simulator evaluates it. Only a decision IAM gave counts; a failed call or
# any other answer fails, so an error never passes as a denial.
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
KEY="dynamodb:LeadingKeys"
ATTRS="dynamodb:Attributes"
VIA="kms:ViaService=ssm.${REGION}.amazonaws.com"
OTHER_PARAM="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/testrobin/DATABASE_URL"
THE_NAME="${NAMES}=[${ORIGIN_NAME_PLAIN}]"
proved=no
for _ in $(seq 1 "$TRIES"); do
  if allows dynamodb:GetItem "$TABLE_ARN" "${KEY}=[app]" \
     && allows dynamodb:GetItem "$TABLE_ARN" "${KEY}=[intent#live]" \
     && denies dynamodb:GetItem "$TABLE_ARN" "${KEY}=[intent#dry-run]" \
     && denies dynamodb:GetItem "$TABLE_ARN" "${KEY}=[other]" \
     && allows dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[owner,owner_version]" \
     && allows dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[origin_journal,origin_version,owner_version]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[dry_run]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[owner,dry_run]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[deploy]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${ATTRS}=[owner]" \
     && denies dynamodb:PutItem "$TABLE_ARN" "${KEY}=[app]" \
     && denies dynamodb:DeleteItem "$TABLE_ARN" "${KEY}=[app]" \
     && allows ecs:DescribeServices "$SERVICE_ARN" \
     && allows ecs:UpdateService "$SERVICE_ARN" \
     && allows ecs:ListTasks '*' "ecs:cluster=${CLUSTER_ARN}" \
     && denies ecs:ListTasks '*' "ecs:cluster=arn:aws:ecs:${REGION}:${ACCOUNT}:cluster/another" \
     && denies ecs:ListTasks '*' \
     && allows ecs:DescribeTasks "arn:aws:ecs:${REGION}:${ACCOUNT}:task/${CLUSTER}/0123456789abcdef0123456789abcdef" \
     && denies ecs:DescribeTasks "arn:aws:ecs:${REGION}:${ACCOUNT}:task/another/0123456789abcdef0123456789abcdef" \
     && allows ecs:DescribeTaskDefinition '*' \
     && allows ec2:DescribeNetworkInterfaces '*' \
     && denies s3:GetObject '*' \
     && denies ecs:UpdateService "arn:aws:ecs:${REGION}:${ACCOUNT}:service/${CLUSTER}/another" \
     && denies lambda:InvokeFunction "arn:aws:lambda:${REGION}:${ACCOUNT}:function:${NAME}" \
     && denies lambda:InvokeFunction "arn:aws:lambda:${REGION}:${ACCOUNT}:function:testrobin-lifecycle" \
     && allows route53:ListResourceRecordSets "$ORIGIN_ZONE_ARN" \
     && allows route53:ChangeResourceRecordSets "$ORIGIN_ZONE_ARN" "$THE_NAME" "${TYPES}=[A,TXT]" "${ACTIONS}=[CREATE,DELETE]" \
     && denies route53:ChangeResourceRecordSets "$ORIGIN_ZONE_ARN" \
     && denies route53:ChangeResourceRecordSets "$ORIGIN_ZONE_ARN" "${NAMES}=[app.testrobin.ai]" "${TYPES}=[A,TXT]" "${ACTIONS}=[CREATE,DELETE]" \
     && denies route53:ChangeResourceRecordSets "$ORIGIN_ZONE_ARN" "$THE_NAME" "${TYPES}=[CNAME]" "${ACTIONS}=[CREATE,DELETE]" \
     && denies route53:ChangeResourceRecordSets "$ORIGIN_ZONE_ARN" "$THE_NAME" "${TYPES}=[A,TXT]" "${ACTIONS}=[UPSERT]" \
     && denies route53:ChangeResourceRecordSets "arn:aws:route53:::hostedzone/ZOTHERZONE000" "$THE_NAME" "${TYPES}=[A,TXT]" "${ACTIONS}=[CREATE,DELETE]" \
     && allows route53:GetChange "arn:aws:route53:::change/C0000000000000" \
     && allows ssm:GetParameter "$PARAM_ARN" \
     && allows ssm:GetParameter "$MARK_ARN" \
     && denies ssm:GetParameter "$OTHER_PARAM" \
     && allows kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${PARAM_ARN}" \
     && denies kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${OTHER_PARAM}"; then
    proved=yes; break
  fi
  sleep "$PAUSE"
done
[ "$proved" = yes ] || die "IAM's simulator does not show the role limited to its two items, its two journals, the one service, the origin name's two record types and its credential; no function was made"
echo "the role reads its item and what is wanted, writes only the owner's and the name's journals, changes only the one service's count and the origin name's A and TXT records by CREATE and DELETE, reads only its credential and the hand-over mark, and invokes nothing: proved with IAM's simulator"

echo "### the function (${NAME}) ###"
if ! aws logs create-log-group --log-group-name "$LOG_GROUP" --region "$REGION" 2>"$WORK/log.err"; then
  error_code_is "$WORK/log.err" ResourceAlreadyExistsException CreateLogGroup || { cat "$WORK/log.err" >&2; die "the function's log could not be made"; }
fi
aws logs put-retention-policy --log-group-name "$LOG_GROUP" --retention-in-days "$RETENTION" --region "$REGION"
cat > "$WORK/env.json" <<JSON
{"Variables": {"LIFECYCLE_TABLE": "${TABLE}", "ECS_SERVICE_ARN": "${SERVICE_ARN}", "APP_URL": "${APP_URL}",
               "CONTROL_CREDENTIAL_PARAM": "${CREDENTIAL_PARAM}", "ORIGIN_ZONE_ID": "${ORIGIN_ZONE_ID}",
               "ORIGIN_NAME": "${ORIGIN_NAME}", "HANDOVER_MARK_PARAM": "${MARK_PARAM}"}}
JSON
SETTINGS=(--runtime python3.13 --handler owner_function.handler --role "$ROLE_ARN" --timeout 300 --memory-size 256
          --environment "file://${WORK}/env.json")
if [ "$FUNCTION_THERE" = yes ]; then      # read and accepted, and given this run's package, before the role's permissions changed
  aws lambda update-function-configuration --function-name "$NAME" "${SETTINGS[@]}" --region "$REGION" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION"
  echo "its configuration updated"
else
  made=""
  for _ in $(seq 1 "$TRIES"); do
    if aws lambda create-function --function-name "$NAME" "${SETTINGS[@]}" --architectures arm64 \
        --zip-file "fileb://${WORK}/owner.zip" --region "$REGION" >/dev/null 2>"$WORK/create.err"; then
      made=1; break
    fi
    grep -q "cannot be assumed" "$WORK/create.err" || { cat "$WORK/create.err" >&2; die "the function could not be created"; }
    sleep "$PAUSE"
  done
  [ -n "$made" ] || die "Lambda could still not assume the new role after ${TRIES} tries"
  aws lambda wait function-active-v2 --function-name "$NAME" --region "$REGION"
  echo "created"
fi
# ONE read-back, of a function this run made and of one it updated alike: everything section 2 says of it, the code
# included, as the SHA-256 of the very package that was sent (base64, as Lambda gives it), and two things this command
# never sets and a function that is there can carry: a layer, and a log that goes elsewhere or filters its lines.
# Nothing is reserved or scheduled for a function that does not read back so.
aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" --output json > "$WORK/function.json" \
  || die "the function could not be read back; this run made no reservation and no schedule"
FUNCTION_ARN=$(python3 -I -c 'import json, sys
got, env = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))["Variables"]
want = {"Architectures": ["arm64"], "Runtime": "python3.13", "Handler": "owner_function.handler", "Role": sys.argv[3], "Timeout": 300,
        "MemorySize": 256, "CodeSha256": sys.argv[4], "State": "Active", "LastUpdateStatus": "Successful"}
wrong = [f"{key} reads {got.get(key)!r}, not {value!r}" for key, value in want.items() if got.get(key) != value]
environment = got.get("Environment")
if not isinstance(environment, dict) or environment.get("Error") is not None or environment.get("Variables") != env:
    wrong.append("its environment is not the one just set, or has an error")
if wrong or not isinstance(got.get("FunctionArn"), str) or not got["FunctionArn"]:
    sys.exit("the function as read back: " + ("; ".join(wrong) or "no ARN"))
print(got["FunctionArn"])' "$WORK/function.json" "$WORK/env.json" "$ROLE_ARN" "$CODE") \
  || die "the function does not read back as it was set; this run made no reservation and no schedule"
carried "$WORK/function.json" || die "the function does not read back as it was set; this run made no reservation and no schedule"
echo "read back: arm64, python3.13, 256 MB, 300 s, its role, its environment, the package just built, no layer, and its own log in text form"

EXISTS="what exists now: the role and the function ${NAME}; this run made no schedule and enabled none (a reservation or a schedule of an earlier run can be there: --status shows them); ownership is INACTIVE"
echo "### one run at a time, reserved ###"
RESERVED=$(reserved) || die "the function's reservation could not be read; ${EXISTS}"
if [ "$RESERVED" != 1 ]; then
  # What the account keeps is counted after the REPLACEMENT: what the function has reserved now comes back to it.
  NOW=0
  if [ "$RESERVED" != None ]; then
    [[ "$RESERVED" =~ ^[0-9]+$ ]] || die "the function's reservation reads ${RESERVED}, neither none nor a whole number; ${EXISTS}"
    NOW=$RESERVED
  fi
  UNRESERVED=$(aws lambda get-account-settings --region "$REGION" \
    --query AccountLimit.UnreservedConcurrentExecutions --output text) || die "the account's unreserved concurrency could not be read; ${EXISTS}"
  [[ "$UNRESERVED" =~ ^[0-9]+$ ]] || die "the account's unreserved concurrency did not read as a number (${UNRESERVED}); ${EXISTS}"
  [ $((UNRESERVED + NOW - 1)) -ge "$KEEP_UNRESERVED" ] \
    || die "one run at a time cannot be reserved: the account has ${UNRESERVED} unreserved and must keep ${KEEP_UNRESERVED} (the function has ${NOW} reserved now); ${EXISTS}"
  aws lambda put-function-concurrency --function-name "$NAME" --reserved-concurrent-executions 1 \
    --region "$REGION" >/dev/null 2>"$WORK/reserve.err" \
    || { cat "$WORK/reserve.err" >&2; die "the reservation of one run at a time was refused; ${EXISTS}"; }
  RESERVED=$(reserved) || die "the function's reservation could not be read back; ${EXISTS}"
fi
[ "$RESERVED" = 1 ] || die "the function's reservation reads ${RESERVED}, not 1; ${EXISTS}"
echo "reserved: 1"

echo "### no retry, and no event older than 60 s ###"
aws lambda put-function-event-invoke-config --function-name "$NAME" --maximum-retry-attempts 0 \
  --maximum-event-age-in-seconds 60 --region "$REGION" >/dev/null || die "the function's asynchronous settings could not be set; ${EXISTS}"
ASYNC=$(asynchronous) || die "the function's asynchronous settings could not be read back; ${EXISTS}"
[ "$(tr '\t' ' ' <<< "$ASYNC")" = "0 60" ] || die "the function's asynchronous settings read $(tr '\t' ' ' <<< "$ASYNC"), not 0 retries and 60 s; ${EXISTS}"
echo "set and read back"

echo "### the schedule, every minute ###"
RULE_ARN="arn:aws:events:${REGION}:${ACCOUNT}:rule/${NAME}"
# The rule with ALL its targets, as this command makes them: its ARN as AWS gives it is the very one the permission
# names, its schedule is this one, and it has no target but this function under the one id (put-targets adds and
# removes nothing, so an extra target of somebody else would stay and be enabled with the rule). Read whole; anything
# else is said and refused, and nothing of it is removed here.
scheduled() {  # $1: the state the rule must read, or "any"; $2: "ours" (the one target), or "none-or-ours"
  aws events describe-rule --name "$NAME" --region "$REGION" --output json > "$WORK/rule.json" || return 1
  aws events list-targets-by-rule --rule "$NAME" --region "$REGION" --output json > "$WORK/targets.json" || return 1
  python3 -I -c 'import json, sys
rule, listing = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
arn, function, state, targets = sys.argv[3:7]
ours = [{"Id": "1", "Arn": function}]
if not isinstance(rule, dict) or not isinstance(listing, dict) or not isinstance(listing.get("Targets"), list) or listing.get("NextToken"):
    sys.exit("the rule, or the list of its targets, did not read as one whole answer")
wrong = []
if (rule.get("Arn"), rule.get("ScheduleExpression"), rule.get("EventPattern")) != (arn, "rate(1 minute)", None):
    wrong.append("it is not this rule, by its ARN, with its schedule of one minute and no event pattern")
if rule.get("State") not in (("ENABLED", "DISABLED") if state == "any" else (state,)):
    wrong.append("its state reads " + repr(rule.get("State")))
if listing["Targets"] not in ([ours] if targets == "ours" else [[], ours]):
    wrong.append("its targets are " + json.dumps(listing["Targets"], sort_keys=True))
if wrong:
    sys.exit("the schedule as read: " + "; ".join(wrong))' "$WORK/rule.json" "$WORK/targets.json" "$RULE_ARN" "$FUNCTION_ARN" "$1" "$2"
}
if present DescribeRule aws events describe-rule --name "$NAME" --region "$REGION"; then
  scheduled any none-or-ours || die "the schedule ${NAME} is there and is not this command's rule with at most its one target, or could not be read whole; nothing of it was changed; ${EXISTS}"
  echo "present, and exactly this command's rule"
else   # made DISABLED: it is enabled last, when its permission and its target are verified
  aws events put-rule --name "$NAME" --schedule-expression "rate(1 minute)" --state DISABLED \
    --description "TestRobin lifecycle owner (REQ-594)" --region "$REGION" >/dev/null || die "the schedule could not be made; ${EXISTS}"
  echo "made, disabled until its permission and its target are verified"
fi
# From here on a rule exists: one this run made, disabled, or one it found. Every stop until it is enabled says so.
RULE_IS="what exists now: the role and the function ${NAME}, reserved, and the schedule ${NAME}, which this run has not enabled (if it reads ENABLED, an earlier run enabled it: --status shows it); ownership is INACTIVE"
if ! aws lambda add-permission --function-name "$NAME" --statement-id "${NAME}-schedule" \
    --action lambda:InvokeFunction --principal events.amazonaws.com --source-arn "$RULE_ARN" \
    --region "$REGION" >/dev/null 2>"$WORK/permission.err"; then
  error_code_is "$WORK/permission.err" ResourceConflictException AddPermission \
    || { cat "$WORK/permission.err" >&2; die "the schedule may not invoke the function; ${RULE_IS}"; }
fi
# "It is there already" is only a reason to read. The function's policy, parsed, must be exactly ONE statement: this
# rule, as the events service, invoking this function. A statement of that id for another rule, another statement, a
# policy that cannot be read or does not parse: the rule is not enabled by this run and no target is put.
aws lambda get-policy --function-name "$NAME" --region "$REGION" --output json > "$WORK/granted.json" \
  || die "the function's policy could not be read, so its permission is not known; this run enabled no schedule and put no target; ${RULE_IS}"
python3 -I -c 'import json, sys
try:
    policy = json.loads(json.load(open(sys.argv[1]))["Policy"])
    statements = policy["Statement"]
except (ValueError, KeyError, TypeError):
    sys.exit("the function\x27s policy did not read as a policy")
want = {"Sid": sys.argv[2], "Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "lambda:InvokeFunction",
        "Resource": sys.argv[3], "Condition": {"ArnLike": {"AWS:SourceArn": sys.argv[4]}}}
if statements != [want]:
    sys.exit("the function\x27s policy holds: " + json.dumps(statements, sort_keys=True))' "$WORK/granted.json" "${NAME}-schedule" "$FUNCTION_ARN" "$RULE_ARN" \
  || die "the function's policy is not exactly the one permission of its schedule; this run enabled no schedule and put no target; ${RULE_IS}"
FAILED=$(aws events put-targets --rule "$NAME" --targets "Id=1,Arn=${FUNCTION_ARN}" --region "$REGION" \
  --query FailedEntryCount --output text) || die "the schedule's target could not be put; ${RULE_IS}"
[ "$FAILED" = "0" ] || die "the schedule's target was refused (${FAILED} failed); ${RULE_IS}"
scheduled any ours || die "the schedule's one target does not read back as this function; this run enabled no schedule; ${RULE_IS}"
aws events enable-rule --name "$NAME" --region "$REGION" \
  || die "the call to enable the schedule failed, and whether it applied is not known: --status shows the rule's state; the role and the function ${NAME}, reserved, exist; ownership is INACTIVE"
scheduled ENABLED ours || die "the schedule does not read back enabled with its one target after this run asked for it: --status shows what it is; ownership is INACTIVE"
echo "enabled, with its one target and its one permission, each read back"

echo "### one run, checked ###"
# From here on the schedule is enabled: a stop says so, and that the function, with no owner on the item, must do nothing.
ENABLED_IS="the schedule ${NAME} is ENABLED and invokes the function every minute; ownership is INACTIVE (no owner is on the item), so it must do nothing: read its log"
ERROR=$(aws lambda invoke --function-name "$NAME" --payload '{}' --cli-binary-format raw-in-base64-out \
  "$WORK/out.json" --region "$REGION" --query FunctionError --output text) || die "the function could not be invoked; ${ENABLED_IS}"
[ "$ERROR" = "None" ] || { cat "$WORK/out.json" >&2; die "the function's first run failed (${ERROR}); ${ENABLED_IS}"; }
SAID=$(python3 -I -c 'import json, sys
answer = json.load(open(sys.argv[1]))
print(answer.get("state") if isinstance(answer, dict) else None)' "$WORK/out.json") || die "the function's answer did not read as one; ${ENABLED_IS}"
[ "$SAID" = inactive ] || die "the function answered \"${SAID}\" while the item holds no owner: it must answer inactive and do nothing; ${ENABLED_IS}"
echo "it answers: inactive"
echo "Ownership is INACTIVE: the function runs every minute and does nothing. Next, each with approval: the deploy with admission closed at start, make origin ARGS=--live for the new task, then make owner ARGS=--activate."
