#!/usr/bin/env bash
# REQ-594 phase 2, step 3: the wake function, a read-only preview in dry run, set up in AWS
# (the wake plan, revision 3, sections 1, 2, 4 and 6; deploy/aws/wake/wake.py).
#   (no argument)  sets it up; safe to repeat. The function's role, which may only read the lifecycle item "app"
#                  and write its own log (read back, then proved with IAM's simulator); the function (Python 3.13,
#                  arm64, 128 MB, 15 s) with the waking page bundled and WAKE_MODE=dry-run; the account's concurrency
#                  read and a cap tried (A1); its URL with AuthType AWS_IAM; the two permissions of TestRobin's
#                  CloudFront distribution on it, and no other; then one run, checked. In dry run the function writes
#                  and invokes nothing. Next, `make setup-edge` routes /_wake* to it.
#   --status       only reads: the function and its mode, its URL, its permissions, the bundled page's SHA-256 beside
#                  the committed page's (a changed page needs this setup again, A5), and the account's concurrency.
#   --remove       the way back: setup-edge.sh --without-wake takes the route, the origin and its access control out
#                  of the distribution and waits until it is deployed; only then do the URL, the function and its role
#                  go. The log stays.
set -euo pipefail
REGION=us-east-2
NAME=testrobin-wake          # the function, its role and its log
TABLE=testrobin-lifecycle    # the lifecycle item's table (make setup-lifecycle)
RECONCILER=testrobin-lifecycle
DOMAIN=app.testrobin.ai
MODE=dry-run
TIMEOUT=15                   # seconds; at least wake.py's BUDGET_SECONDS plus MARGIN_SECONDS 
CAP=5                        # the wake function's concurrent runs at most, once the account allows a reservation (A1)
RETENTION=14                 # days of the function's log
TRIES="${WAKE_TRIES:-12}"    # a new role takes a few seconds before Lambda may assume it
PAUSE="${WAKE_PAUSE:-5}"     # seconds between those tries
HERE=$(cd "$(dirname "$0")" && pwd)
PAGE="$HERE/waking-page/index.html"
EDGE="${WAKE_EDGE_SCRIPT:-$HERE/setup-edge.sh}"   # the tests give a stand-in here

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

ACTION=setup
[ $# -le 1 ] || die "too many arguments (usage: setup-wake.sh [--status|--remove])"
case "${1:-}" in
  "") ;;
  --status) ACTION=status ;;
  --remove) ACTION=remove ;;
  *) die "unknown argument: $1 (usage: setup-wake.sh [--status|--remove])" ;;
esac
for t in aws curl python3; do command -v "$t" >/dev/null || die "$t is needed"; done
[ -f "$PAGE" ] || die "the waking page is missing: $PAGE"

WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"
TABLE_ARN="arn:aws:dynamodb:${REGION}:${ACCOUNT}:table/${TABLE}"
LOG_GROUP="/aws/lambda/${NAME}"

# Whether a resource exists: only the service's explicit not-found answer means absent; any other failure of the read
# (denied, throttled, unreachable) is unknown and never taken for absence.
# The service's own code for a failed call, read from the start of the first line with text and for the operation
# that was asked, never looked for anywhere else in a message: a denial can name a caller, or quote an error, that
# holds the word for "not found".
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}
present() {  # $1 = what it is, $2 = the operation, then the read: 0 present, 1 absent, 2 unknown (the error is printed)
  local what=$1 op=$2
  shift 2
  if "$@" >/dev/null 2>"$WORK/read.err"; then return 0; fi
  if error_code_is "$WORK/read.err" 'ResourceNotFoundException|NoSuchEntity' "$op"; then return 1; fi
  echo "could not tell whether ${what} exists: $(head -c 300 "$WORK/read.err" | tr '\n' ' ')" >&2
  return 2
}

sha() { python3 -I -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1"; }
concurrency() {  # the account's concurrent executions: "<limit> <unreserved>"
  aws lambda get-account-settings --region "$REGION" \
    --query 'AccountLimit.[ConcurrentExecutions,UnreservedConcurrentExecutions]' --output text
}
dist_arn() {
  aws cloudfront list-distributions --query \
    "DistributionList.Items[?Aliases.Items && contains(Aliases.Items, '${DOMAIN}')] | [0].ARN" --output text
}

if [ "$ACTION" = status ]; then
  rc=0; present "the function" GetFunction aws lambda get-function --function-name "$NAME" --region "$REGION" || rc=$?
  if [ "$rc" = 0 ]; then
    echo "function:    $(aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" \
      --query '[State,Environment.Variables.WAKE_MODE]' --output text)"
    # Only the service's explicit not-found means missing or none; any other failed read is unreadable.
    if URL_LINE=$(aws lambda get-function-url-config --function-name "$NAME" --region "$REGION" \
        --query '[FunctionUrl,AuthType]' --output text 2>"$WORK/url.err"); then
      echo "url:         ${URL_LINE}"
    elif error_code_is "$WORK/url.err" ResourceNotFoundException GetFunctionUrlConfig; then
      echo "url:         missing"
    else
      echo "url:         unreadable ($(head -c 200 "$WORK/url.err" | tr '\n' ' '))"
    fi
    if POLICY=$(aws lambda get-policy --function-name "$NAME" --region "$REGION" --query Policy --output text \
        2>"$WORK/policy.err"); then
      echo "permissions: $(printf '%s' "$POLICY" | python3 -I -c 'import json, sys
print(" ".join(sorted(s["Sid"] for s in json.load(sys.stdin)["Statement"])))' 2>/dev/null || echo unreadable)"
    elif error_code_is "$WORK/policy.err" ResourceNotFoundException GetPolicy; then
      echo "permissions: none"
    else
      echo "permissions: unreadable ($(head -c 200 "$WORK/policy.err" | tr '\n' ' '))"
    fi
    LOCATION=$(aws lambda get-function --function-name "$NAME" --region "$REGION" --query Code.Location --output text)
    if curl -s -f -m 30 -o "$WORK/bundle.zip" "$LOCATION"; then
      BUNDLED=$(python3 -I -c 'import hashlib, sys, zipfile
print(hashlib.sha256(zipfile.ZipFile(sys.argv[1]).read("index.html")).hexdigest())' "$WORK/bundle.zip" 2>/dev/null || echo unreadable)
    else
      BUNDLED=unreadable
    fi
    COMMITTED=$(sha "$PAGE")
    echo "page:        bundled ${BUNDLED}, committed ${COMMITTED}"
    [ "$BUNDLED" = "$COMMITTED" ] || echo "             the bundled page differs: run make setup-wake again (A5)"
  elif [ "$rc" = 1 ]; then
    echo "function:    missing"
  else
    echo "function:    unreadable (see above)"
  fi
  if ACCOUNT_LINE=$(concurrency 2>/dev/null) && [ -n "$ACCOUNT_LINE" ]; then
    read -r LIMIT UNRESERVED <<< "$ACCOUNT_LINE"
    echo "concurrency: the account's ${LIMIT}, unreserved ${UNRESERVED}"
  else
    echo "concurrency: unreadable"
  fi
  exit 0
fi

if [ "$ACTION" = remove ]; then
  # The route goes first, and the distribution is deployed without it, before its origin can disappear.
  bash "$EDGE" --without-wake || die "make setup-edge ARGS=--without-wake did not finish (see above), so nothing of the function was removed; check the route with make setup-edge ARGS=--status, then run this again"
  # In order: the URL, the function, its role. The first part whose read fails stops the removal, and it and every
  # part after it are kept: an unread function may still need its role.
  incomplete() { die "removal incomplete: could not tell whether $1 still exists; it and the parts after it were kept: run it again"; }
  rc=0; present "the function's URL" GetFunctionUrlConfig aws lambda get-function-url-config --function-name "$NAME" --region "$REGION" || rc=$?
  case "$rc" in
    0) aws lambda delete-function-url-config --function-name "$NAME" --region "$REGION"; echo "url removed" ;;
    1) echo "url: none" ;;
    *) incomplete "the URL" ;;
  esac
  rc=0; present "the function" GetFunction aws lambda get-function --function-name "$NAME" --region "$REGION" || rc=$?
  case "$rc" in
    0) aws lambda delete-function --function-name "$NAME" --region "$REGION"; echo "function removed" ;;
    1) echo "function: none" ;;
    *) incomplete "the function" ;;
  esac
  rc=0; present "the role" GetRole aws iam get-role --role-name "$NAME" || rc=$?
  case "$rc" in
    0) aws iam delete-role-policy --role-name "$NAME" --policy-name "$NAME" 2>/dev/null || true
       aws iam delete-role --role-name "$NAME"; echo "role removed" ;;
    1) echo "role: none" ;;
    *) incomplete "the role" ;;
  esac
  echo "kept: the log ${LOG_GROUP}"
  exit 0
fi

echo "### what the function needs ###"
DIST_ARN=$(dist_arn) || die "could not read the CloudFront distributions"
need "$DIST_ARN" "the distribution for ${DOMAIN} (make setup-edge first)"
rc=0; present "the lifecycle table" DescribeTable aws dynamodb describe-table --table-name "$TABLE" --region "$REGION" || rc=$?
[ "$rc" != 1 ] || die "the lifecycle table ${TABLE} is missing (make setup-lifecycle first)"
[ "$rc" = 0 ] || die "could not read the lifecycle table ${TABLE}"
echo "distribution ${DIST_ARN##*/}, table ${TABLE}"

echo "### the function's role (${NAME}) ###"
cat > "$WORK/trust.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
  "Action": "sts:AssumeRole"}]}
JSON
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "ReadOwnItem", "Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app"]},
                 "Null": {"dynamodb:LeadingKeys": "false"}}},
  {"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
   "Resource": "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:${LOG_GROUP}:*"}]}
JSON
rc=0; present "the role" GetRole aws iam get-role --role-name "$NAME" || rc=$?
[ "$rc" != 2 ] || die "could not read the role ${NAME}; nothing was changed"
if [ "$rc" = 0 ]; then
  echo "present"
else
  aws iam create-role --role-name "$NAME" --assume-role-policy-document "file://${WORK}/trust.json" \
    --description "TestRobin wake function, dry run (REQ-594)" >/dev/null
  echo "created"
fi
aws iam put-role-policy --role-name "$NAME" --policy-name "$NAME" --policy-document "file://${WORK}/policy.json"
ROLE_ARN=$(aws iam get-role --role-name "$NAME" --query Role.Arn --output text)
need "$ROLE_ARN" "the role's ARN"
aws iam get-role-policy --role-name "$NAME" --policy-name "$NAME" --query PolicyDocument --output json > "$WORK/got.json" \
  || die "could not read the role's policy back"
python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])) != json.load(open(sys.argv[2])))' \
  "$WORK/policy.json" "$WORK/got.json" || die "the role's policy is not the one just set"

# The proof, as IAM's simulator evaluates the role: its own item is readable; any write, another key, the
# reconciler's invocation, ECS and the controller's credential are denied. Only a decision IAM gave counts.
decide() {  # $1 action, $2 resource, then context "key=[a,b]"; prints the decision
  local action=$1 resource=$2 out ctx=()
  shift 2
  if [ $# -gt 0 ]; then
    ctx=(--context-entries "$(python3 -I -c 'import json, sys
out = []
for entry in sys.argv[1:]:
    key, _, value = entry.partition("=")
    out.append({"ContextKeyName": key, "ContextKeyType": "stringList", "ContextKeyValues": value.strip("[]").split(",")})
print(json.dumps(out))' "$@")")
  fi
  out=$(aws iam simulate-principal-policy --policy-source-arn "$ROLE_ARN" --action-names "$action" \
    --resource-arns "$resource" ${ctx[@]+"${ctx[@]}"} --query 'EvaluationResults[0].EvalDecision' --output text) || return 1
  case "$out" in allowed|implicitDeny|explicitDeny) echo "$out" ;; *) return 1 ;; esac
}
allows() { local d; d=$(decide "$@") || return 1; [ "$d" = allowed ]; }
denies() { local d; d=$(decide "$@") || return 1; [ "$d" = implicitDeny ] || [ "$d" = explicitDeny ]; }
proved=no
for _ in $(seq 1 "$TRIES"); do
  if allows dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" \
     && denies dynamodb:GetItem "$TABLE_ARN" "dynamodb:LeadingKeys=[other]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" "dynamodb:Attributes=[wake_pending]" \
     && denies dynamodb:UpdateItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" "dynamodb:Attributes=[dry_run]" \
     && denies dynamodb:PutItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" \
     && denies dynamodb:DeleteItem "$TABLE_ARN" "dynamodb:LeadingKeys=[app]" \
     && denies lambda:InvokeFunction "arn:aws:lambda:${REGION}:${ACCOUNT}:function:${RECONCILER}" \
     && denies ecs:UpdateService "arn:aws:ecs:${REGION}:${ACCOUNT}:service/testrobin/testrobin" \
     && denies ssm:GetParameter "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/testrobin/CONTROL_SECRET"; then
    proved=yes; break
  fi
  sleep "$PAUSE"
done
[ "$proved" = yes ] || die "IAM's simulator does not show the role limited to reading its own item"
echo "the role reads only its own item, writes and invokes nothing: proved with IAM's simulator"

echo "### the function (${NAME}), with the waking page bundled ###"
cp "$HERE/wake/wake.py" "$WORK/wake.py"
cp "$PAGE" "$WORK/index.html"
(cd "$WORK" && python3 -I -m zipfile -c wake.zip wake.py index.html)
cat > "$WORK/env.json" <<JSON
{"Variables": {"WAKE_MODE": "${MODE}", "LIFECYCLE_TABLE": "${TABLE}"}}
JSON
aws logs create-log-group --log-group-name "$LOG_GROUP" --region "$REGION" 2>/dev/null || true  # it may exist
aws logs put-retention-policy --log-group-name "$LOG_GROUP" --retention-in-days "$RETENTION" --region "$REGION"
SETTINGS=(--runtime python3.13 --handler wake.handler --role "$ROLE_ARN" --timeout "$TIMEOUT" --memory-size 128
          --environment "file://${WORK}/env.json")
rc=0; present "the function" GetFunction aws lambda get-function --function-name "$NAME" --region "$REGION" || rc=$?
[ "$rc" != 2 ] || die "could not read the function ${NAME}"
if [ "$rc" = 0 ]; then
  aws lambda update-function-code --function-name "$NAME" --zip-file "fileb://${WORK}/wake.zip" --region "$REGION" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION"
  aws lambda update-function-configuration --function-name "$NAME" "${SETTINGS[@]}" --region "$REGION" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION"
  echo "updated"
else
  made=""
  for _ in $(seq 1 "$TRIES"); do
    if aws lambda create-function --function-name "$NAME" "${SETTINGS[@]}" --architectures arm64 \
        --zip-file "fileb://${WORK}/wake.zip" --region "$REGION" >/dev/null 2>"$WORK/create.err"; then
      made=1; break
    fi
    grep -q "cannot be assumed" "$WORK/create.err" || { cat "$WORK/create.err" >&2; die "the function could not be created"; }
    sleep "$PAUSE"
  done
  [ -n "$made" ] || die "Lambda could still not assume the new role after ${TRIES} tries"
  aws lambda wait function-active-v2 --function-name "$NAME" --region "$REGION"
  echo "created"
fi
FUNCTION_ARN=$(aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" \
  --query FunctionArn --output text)
need "$FUNCTION_ARN" "the function's ARN"
echo "page SHA-256: $(sha "$PAGE")"

echo "### concurrency (A1) ###"
read -r LIMIT UNRESERVED <<< "$(concurrency)"
need "${LIMIT:-}" "the account's concurrency"
echo "the account's concurrent executions: ${LIMIT}, unreserved ${UNRESERVED}"
if ! aws lambda put-function-concurrency --function-name "$NAME" --reserved-concurrent-executions "$CAP" \
    --region "$REGION" >/dev/null 2>&1; then
  echo "WARNING: the wake function's runs could not be capped at ${CAP} (the account's limit is ${LIMIT}); harmless in dry run. The quota increase, a reservation for the reconciler and this cap come before the live mode (plan section 8)." >&2
fi

echo "### its URL, AuthType AWS_IAM ###"
if AUTH=$(aws lambda get-function-url-config --function-name "$NAME" --region "$REGION" --query AuthType \
    --output text 2>"$WORK/url.err"); then
  [ "$AUTH" = AWS_IAM ] || aws lambda update-function-url-config --function-name "$NAME" --auth-type AWS_IAM \
    --region "$REGION" >/dev/null
elif error_code_is "$WORK/url.err" ResourceNotFoundException GetFunctionUrlConfig; then
  aws lambda create-function-url-config --function-name "$NAME" --auth-type AWS_IAM --region "$REGION" >/dev/null
else
  cat "$WORK/url.err" >&2; die "could not read the function's URL"
fi
read -r URL AUTH <<< "$(aws lambda get-function-url-config --function-name "$NAME" --region "$REGION" \
  --query '[FunctionUrl,AuthType]' --output text)"
[ "${AUTH:-}" = AWS_IAM ] || die "the function's URL is not AuthType AWS_IAM (${AUTH:-none})"
echo "${URL}"

# The distribution's two rights on the function, and no other statement (plan section 4).
echo "### the distribution's permissions ###"
statement_ok() {  # $1 sid; exit 0 when the function's policy has that statement exactly as this setup makes it
  aws lambda get-policy --function-name "$NAME" --region "$REGION" --query Policy --output text 2>/dev/null \
    | python3 -I -c 'import json, sys
sid, function, dist = sys.argv[1:4]
want = {"cloudfront-url": ("lambda:InvokeFunctionUrl", "StringEquals", "lambda:FunctionUrlAuthType", "AWS_IAM"),
        "cloudfront-invoke": ("lambda:InvokeFunction", "Bool", "lambda:InvokedViaFunctionUrl", "true")}[sid]
for s in json.load(sys.stdin).get("Statement") or []:
    if s.get("Sid") != sid:
        continue
    c = s.get("Condition") or {}
    source = (c.get("ArnLike") or c.get("ArnEquals") or {}).get("AWS:SourceArn")
    ok = (s.get("Effect") == "Allow" and s.get("Principal") == {"Service": "cloudfront.amazonaws.com"}
          and s.get("Action") == want[0] and s.get("Resource") == function and source == dist
          and str((c.get(want[1]) or {}).get(want[2])).lower() == want[3].lower())
    sys.exit(0 if ok else 1)
sys.exit(1)' "$1" "$FUNCTION_ARN" "$DIST_ARN" 2>/dev/null   # no policy yet, or an answer of another shape: not ok
}
grant() {  # $1 sid, $2 action, then the option that narrows it
  local sid=$1 action=$2
  shift 2
  statement_ok "$sid" && { echo "${sid}: present"; return 0; }
  aws lambda remove-permission --function-name "$NAME" --statement-id "$sid" --region "$REGION" >/dev/null 2>&1 || true
  aws lambda add-permission --function-name "$NAME" --statement-id "$sid" --action "$action" \
    --principal cloudfront.amazonaws.com --source-arn "$DIST_ARN" "$@" --region "$REGION" >/dev/null
  statement_ok "$sid" || die "the permission ${sid} does not read back as set"
  echo "${sid}: granted"
}
grant cloudfront-url lambda:InvokeFunctionUrl --function-url-auth-type AWS_IAM
grant cloudfront-invoke lambda:InvokeFunction --invoked-via-function-url
OTHERS=$(aws lambda get-policy --function-name "$NAME" --region "$REGION" --query Policy --output text \
  | python3 -I -c 'import json, sys
print(" ".join(sorted(s.get("Sid", "?") for s in json.load(sys.stdin)["Statement"]
                      if s.get("Sid") not in ("cloudfront-url", "cloudfront-invoke"))))') \
  || die "could not read the function's policy"
[ -z "$OTHERS" ] || die "the function's policy has statements this setup did not make: ${OTHERS}; check them"

echo "### one run, checked ###"
printf '%s' '{"version": "2.0", "rawPath": "/_wake/status", "requestContext": {"http": {"method": "GET", "path": "/_wake/status"}}}' \
  > "$WORK/event.json"
# The invocation's own status is kept: a run that cannot be invoked stops here with AWS's error.
INVOKED=$(aws lambda invoke --function-name "$NAME" --payload "file://${WORK}/event.json" \
  --log-type Tail --cli-binary-format raw-in-base64-out "$WORK/out.json" --region "$REGION" \
  --query '[FunctionError,LogResult]' --output text) || die "the function's first run could not be invoked"
read -r ERROR LOGS <<< "$INVOKED"
[ "$ERROR" = "None" ] || { cat "$WORK/out.json" >&2; die "the function's first run failed (${ERROR})"; }
python3 -I -c 'import json, sys
answer = json.load(open(sys.argv[1]))
assert answer["statusCode"] == 200, answer
print("GET /_wake/status:", json.loads(answer["body"])["state"])' "$WORK/out.json" \
  || die "the function's first run did not answer 200 with a state"
# A cold start's cost, measured: Lambda's REPORT line of this first run, with its Init Duration.
printf '%s' "${LOGS:-}" | python3 -I -c 'import base64, sys
text = base64.b64decode(sys.stdin.read().strip() or "").decode("utf-8", "replace")
print("first run, from Lambda REPORT line:", next((l.strip() for l in text.splitlines() if l.startswith("REPORT")), "none in the log tail"))' \
  2>/dev/null || echo "first run, from Lambda REPORT line: unreadable"
echo "Dry run: the function answers from the reconciler's record and writes nothing. Next: make setup-edge (routes /_wake* to it)."
