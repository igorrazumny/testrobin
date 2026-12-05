#!/usr/bin/env bash
# REQ-594 phase 2, step 3: the wake function, a read-only preview in dry run, set up in AWS
# (the wake plan, revision 3, sections 1, 2, 4 and 6; deploy/aws/wake/wake.py).
#   (no argument)  sets it up; safe to repeat. The function's role, which may only read the lifecycle item "app"
#                  and write its own log (read back, then proved with IAM's simulator); the function (Python 3.13,
#                  arm64, 128 MB, 15 s) with the waking page bundled and WAKE_MODE=dry-run; the account's concurrency
#                  read and a cap tried (A1); its URL with AuthType AWS_IAM; the two permissions of TestRobin's
#                  CloudFront distribution on it, and no other; then one run, checked. In dry run the function writes
#                  and invokes nothing. Next, `make setup-edge` routes /_wake* to it. It refuses, before any change, a
#                  function that is live: a routine setup never takes it back to the dry run.
#   --live         switches the function that exists to the live mode (the step 6 wake commands design,
#                  sections 2 and 3.6), and refuses before any change unless an owner is active by the
#                  store's own reading of the item app and the owner's reserved concurrency reads 1. Then: the role may
#                  read app and intent#live, add to intent#live's wake_pending alone and invoke the owner's function
#                  (proved with IAM's simulator both ways); this function's cap of 5 and the owner's 1 read back; the code
#                  with the owner's pure modules; only then the configuration (WAKE_MODE=live, OWNER_FUNCTION, 30 s),
#                  read back and said, also when the change's own answer was lost.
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
OWNER=testrobin-owner        # the owner's function (make setup-owner), which the live mode nudges
LIVE_TIMEOUT=30              # seconds in live: at least wake.py's LIVE_BUDGET_SECONDS (25) plus MARGIN_SECONDS (1)
RETENTION=14                 # days of the function's log
TRIES="${WAKE_TRIES:-12}"    # a new role takes a few seconds before Lambda may assume it
PAUSE="${WAKE_PAUSE:-5}"     # seconds between those tries
HERE=$(cd "$(dirname "$0")" && pwd)
PAGE="$HERE/waking-page/index.html"
LIFECYCLE="$HERE/lifecycle"  # the owner's pure modules: the store's own reading here, and bundled beside wake.py in live
EDGE="${WAKE_EDGE_SCRIPT:-$HERE/setup-edge.sh}"   # the tests give a stand-in here

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

ACTION=setup
[ $# -le 1 ] || die "too many arguments (usage: setup-wake.sh [--live|--status|--remove])"
case "${1:-}" in
  "") ;;
  --live) MODE=live; TIMEOUT=$LIVE_TIMEOUT ;;
  --status) ACTION=status ;;
  --remove) ACTION=remove ;;
  *) die "unknown argument: $1 (usage: setup-wake.sh [--live|--status|--remove])" ;;
esac
for t in aws curl python3; do command -v "$t" >/dev/null || die "$t is needed"; done
[ -f "$PAGE" ] || die "the waking page is missing: $PAGE"
PURE=(owner_store owner origin_mover)
for m in "${PURE[@]}"; do [ "$MODE" != live ] || [ -f "$LIFECYCLE/$m.py" ] || die "the owner's module is missing: $LIFECYCLE/$m.py"; done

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
mode_now() {  # the function's WAKE_MODE as Lambda reads it, "absent" on its explicit not-found; fails when unreadable
  local got
  if got=$(aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" \
      --query Environment.Variables.WAKE_MODE --output text 2>"$WORK/mode.err"); then
    printf '%s\n' "$got"
  elif error_code_is "$WORK/mode.err" ResourceNotFoundException GetFunctionConfiguration; then
    echo absent
  else
    return 1
  fi
}
reservation() {  # $1 a function: its reserved concurrency as Lambda reads it back, "none" without one; fails when unreadable
  local got
  got=$(aws lambda get-function-concurrency --function-name "$1" --region "$REGION" \
    --query ReservedConcurrentExecutions --output text 2>/dev/null) || return 1
  [ "$got" != None ] || got=none
  printf '%s\n' "$got"
}
# Whether an owner is active (the contract's section 2): the item app, read strongly consistently, and read by the store's
# own reading (owner_store.Step.read, as activation, the owner and the wake function read it) as one activation or none.
# Prints what it found; 0 an owner is active, 3 positively none, anything else unknown (never taken for none).
owner_reading() {
  aws dynamodb get-item --table-name "$TABLE" --region "$REGION" --key '{"pk": {"S": "app"}}' --consistent-read \
      --output json > "$WORK/app.json" 2>"$WORK/app.err" \
    || { echo "the item app could not be read ($(head -c 200 "$WORK/app.err" | tr '\n' ' '))"; return 2; }
  python3 -I -c 'import importlib.util, json, sys
folder, path, table = sys.argv[1:4]
modules = []
for name in ("owner_store", "owner", "origin_mover"):
    spec = importlib.util.spec_from_file_location(name + "_of_setup_wake", folder + "/" + name + ".py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    modules.append(module)
store, owner, mover = modules
text = open(path).read().strip()
try:
    answer = json.loads(text) if text else {}   # no output at all: DynamoDB holds no such item
except ValueError:
    print("the answer for the item app is not JSON")
    sys.exit(2)
class Answer:   # the CLI answer, handed to the store the way its client hands one
    def get_item(self, **asked):
        return answer
try:
    (_, state), _ = store.Step(Answer(), table, None, owner, mover).read()
except store.Problem as problem:
    print("the item app does not read as one activation or none: %s" % problem)
    sys.exit(2)
if state is None:
    print("no owner is active")
    sys.exit(3)
print("an owner is active: epoch %s, phase %s" % (state.get("epoch"), state.get("phase")))' "$LIFECYCLE" "$WORK/app.json" "$TABLE"
}
# The live mode's access, read and never repaired: the URL is AuthType AWS_IAM and the
# function's policy is EXACTLY the distribution's two statements as this setup's add-permission writes them, compared
# whole. Prints what it found; returns 1 with the reason when it is anything else, unreadable included.
access_now() {  # needs FUNCTION_ARN and DIST_ARN
  local auth
  auth=$(aws lambda get-function-url-config --function-name "$NAME" --region "$REGION" --query AuthType --output text \
    2>"$WORK/access.err") || { echo "the function's URL could not be read, or there is none ($(head -c 200 "$WORK/access.err" | tr '\n' ' '))"; return 1; }
  [ "$auth" = AWS_IAM ] || { echo "the function's URL is AuthType ${auth:-none}, not AWS_IAM"; return 1; }
  aws lambda get-policy --function-name "$NAME" --region "$REGION" --query Policy --output text > "$WORK/access.json" \
    2>"$WORK/access.err" || { echo "the function's policy could not be read, or there is none ($(head -c 200 "$WORK/access.err" | tr '\n' ' '))"; return 1; }
  python3 -I -c 'import json, sys
function, dist = sys.argv[2:4]
def statement(sid, action, narrow):
    return {"Sid": sid, "Effect": "Allow", "Principal": {"Service": "cloudfront.amazonaws.com"}, "Action": action, "Resource": function,
            "Condition": dict(narrow, ArnLike={"AWS:SourceArn": dist})}
want = [statement("cloudfront-url", "lambda:InvokeFunctionUrl", {"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}}),
        statement("cloudfront-invoke", "lambda:InvokeFunction", {"Bool": {"lambda:InvokedViaFunctionUrl": "true"}})]
try:
    got = json.load(open(sys.argv[1])).get("Statement")
except (ValueError, AttributeError):
    got = None
whole = lambda s: json.dumps(s, sort_keys=True)
if not isinstance(got, list) or sorted(map(whole, got)) != sorted(map(whole, want)):
    sids = sorted(str(s.get("Sid")) for s in got if isinstance(s, dict)) if isinstance(got, list) else ["unreadable"]
    print("the function\x27s policy is not exactly the distribution\x27s two permissions (it holds: " + (" ".join(sids) or "nothing") + ")")
    sys.exit(1)
print("the URL is AuthType AWS_IAM, and the policy is exactly the distribution\x27s two permissions")' "$WORK/access.json" "$FUNCTION_ARN" "$DIST_ARN"
}
# The role's whole inventory, as make setup-owner reads its own: its trust exactly Lambda's,
# no permissions boundary, inline policies none or this command's one (only this one after its policy is put), no
# attached policy. A listing that is cut, malformed or unreadable is never an empty one. Nothing is removed or rewritten.
inventory() {  # $1: "before" the live policy is put, or "after"
  aws iam get-role --role-name "$NAME" --output json > "$WORK/role.json" 2>"$WORK/inventory.err" || return 1
  aws iam list-role-policies --role-name "$NAME" --output json > "$WORK/inline.json" 2>>"$WORK/inventory.err" || return 1
  aws iam list-attached-role-policies --role-name "$NAME" --output json > "$WORK/attached.json" 2>>"$WORK/inventory.err" || return 1
  python3 -I -c 'import json, sys
try:
    role, inline, attached, trust = (json.load(open(path)) for path in sys.argv[1:5])
except ValueError:
    sys.exit("the role, or a listing of its policies, did not read as one")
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
configuration() {  # what the live mode sets, as Lambda reads it back: the update's status, mode, owner, table, timeout
  aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" --output text --query \
    '[LastUpdateStatus,Environment.Variables.WAKE_MODE,Environment.Variables.OWNER_FUNCTION,Environment.Variables.LIFECYCLE_TABLE,Timeout]'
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

# Before any change: the function's mode now, and for the live mode the owner (the contract's section 2). A mode that
# cannot be read is unknown, never taken for "not live".
echo "### the function's mode now ###"
NOW=$(mode_now) || die "could not read the function's mode ($(head -c 200 "$WORK/mode.err" | tr '\n' ' ')); nothing was changed"
echo "$NOW"
if [ "$MODE" = live ]; then
  [ "$NOW" != absent ] || die "there is no wake function to switch: make setup-wake first (the live mode never makes one); nothing was changed"
  [ "$NOW" = dry-run ] || [ "$NOW" = live ] || die "the function's mode reads ${NOW}; nothing was changed"
  echo "### the owner, before any change ###"
  rc=0; FOUND=$(owner_reading) || rc=$?
  case "$rc" in
    0) echo "$FOUND" ;;
    3) die "${FOUND}: the live mode needs an active owner (make owner ARGS=--activate); nothing was changed" ;;
    *) die "${FOUND:-the item app could not be read}; an owner that cannot be read is never taken for one; nothing was changed" ;;
  esac
  GOT=$(reservation "$OWNER") || die "could not read the reserved concurrency of ${OWNER}; nothing was changed"
  [ "$GOT" = 1 ] || die "the owner's reserved concurrency reads ${GOT}, not 1 (make setup-owner); nothing was changed"
  echo "the owner's reserved concurrency: 1"
  # Before ANY live change (the role's live rights, the reservations, the code, the configuration), the function's
  # access must already be the distribution's alone: the live code is never callable outside it.
  echo "### the URL and the distribution's permissions, before any live change ###"
  FUNCTION_ARN=$(aws lambda get-function-configuration --function-name "$NAME" --region "$REGION" --query FunctionArn     --output text) || die "could not read the function's ARN; nothing was changed"
  need "$FUNCTION_ARN" "the function's ARN"
  if ! ACCESS=$(access_now); then
    if [ "$NOW" = live ]; then
      die "${ACCESS}: this setup's access check fails on a live function; nothing was changed, and the live setting was retained (make setup-wake ARGS=--status; a repair or a removal is its own step)"
    fi
    die "${ACCESS}; nothing was changed: the dry run's setup (make setup-wake) sets the URL and the two permissions, and a statement it did not make is checked by hand"
  fi
  echo "$ACCESS"
else
  [ "$NOW" != live ] || die "the wake function is live: a setup without --live never takes it back to the dry run (its way out is --remove); nothing was changed"
  [ "$NOW" = absent ] || [ "$NOW" = dry-run ] || die "the function's mode reads ${NOW}; nothing was changed"
fi

echo "### the function's role (${NAME}) ###"
cat > "$WORK/trust.json" <<JSON
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
  "Action": "sts:AssumeRole"}]}
JSON
OWNER_ARN="arn:aws:lambda:${REGION}:${ACCOUNT}:function:${OWNER}"
if [ "$MODE" = live ]; then   # the contract's 3.6: read app and intent#live; add to wake_pending alone; nudge the owner
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "ReadOwnItems", "Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app", "intent#live"]},
                 "Null": {"dynamodb:LeadingKeys": "false"}}},
  {"Sid": "AskForAWake", "Effect": "Allow", "Action": "dynamodb:UpdateItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["intent#live"], "dynamodb:Attributes": ["pk", "wake_pending"]},
                 "Null": {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"},
                 "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"}}},
  {"Sid": "NudgeTheOwner", "Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": "${OWNER_ARN}"},
  {"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
   "Resource": "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:${LOG_GROUP}:*"}]}
JSON
else
cat > "$WORK/policy.json" <<JSON
{"Version": "2012-10-17", "Statement": [
  {"Sid": "ReadOwnItem", "Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": "${TABLE_ARN}",
   "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app"]},
                 "Null": {"dynamodb:LeadingKeys": "false"}}},
  {"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
   "Resource": "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:${LOG_GROUP}:*"}]}
JSON
fi
rc=0; present "the role" GetRole aws iam get-role --role-name "$NAME" || rc=$?
[ "$rc" != 2 ] || die "could not read the role ${NAME}; nothing was changed"
if [ "$MODE" = live ]; then   # the whole role, read and accepted before it gets the live rights; nothing of it is repaired
  [ "$rc" = 0 ] || die "the role ${NAME} is gone (make setup-wake makes it); nothing was changed"
  FOUND=$(inventory before 2>&1)     || die "the role ${NAME} is not exactly this command's role, or could not be read whole: ${FOUND:-$(head -c 200 "$WORK/inventory.err" | tr '\n' ' ')}; nothing was changed"
  echo "present, and exactly this command's role"
elif [ "$rc" = 0 ]; then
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
if [ "$MODE" = live ]; then   # read whole again beside the simulator's proof
  FOUND=$(inventory after 2>&1) \
    || die "the role ${NAME} does not read as exactly this command's role after its policy was put: ${FOUND:-$(head -c 200 "$WORK/inventory.err" | tr '\n' ' ')}; the function's code and configuration were not changed"
  echo "the role reads whole: Lambda's trust, no boundary, its one inline policy, nothing attached"
fi

# The proof, as IAM's simulator evaluates the role: in dry run its own item is readable and any write, another
# key, the reconciler's invocation, ECS and the controller's credential are denied; in live (3.6) the complete requests
# the function sends are allowed, and an operator's attribute, a write of app or of a receipt, a put or a delete of
# intent#live, another read and another invocation are denied. Only a decision IAM gave counts.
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
RETURNS="dynamodb:ReturnValues"
FUNCTIONS="arn:aws:lambda:${REGION}:${ACCOUNT}:function"
proof_dry_run() {
  allows dynamodb:GetItem "$TABLE_ARN" "${KEY}=[app]" \
    && denies dynamodb:GetItem "$TABLE_ARN" "${KEY}=[other]" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[wake_pending]" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[dry_run]" \
    && denies dynamodb:PutItem "$TABLE_ARN" "${KEY}=[app]" \
    && denies dynamodb:DeleteItem "$TABLE_ARN" "${KEY}=[app]" \
    && denies lambda:InvokeFunction "${FUNCTIONS}:${RECONCILER}" \
    && denies ecs:UpdateService "arn:aws:ecs:${REGION}:${ACCOUNT}:service/testrobin/testrobin" \
    && denies ssm:GetParameter "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/testrobin/CONTROL_SECRET"
}
proof_live() {
  allows dynamodb:GetItem "$TABLE_ARN" "${KEY}=[app]" \
    && allows dynamodb:GetItem "$TABLE_ARN" "${KEY}=[intent#live]" \
    && denies dynamodb:GetItem "$TABLE_ARN" "${KEY}=[intent#dry-run]" \
    && denies dynamodb:GetItem "$TABLE_ARN" "${KEY}=[receipt#x]" \
    && denies dynamodb:GetItem "$TABLE_ARN" "${KEY}=[other]" \
    && allows dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${ATTRS}=[wake_pending]" "${RETURNS}=NONE" \
    && allows dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${ATTRS}=[pk,wake_pending]" "${RETURNS}=NONE" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${ATTRS}=[wake_pending]" "${RETURNS}=ALL_NEW" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${ATTRS}=[seq]" "${RETURNS}=NONE" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${ATTRS}=[op]" "${RETURNS}=NONE" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${ATTRS}=[wake_pending,seq]" "${RETURNS}=NONE" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[intent#live]" "${RETURNS}=NONE" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[app]" "${ATTRS}=[wake_pending]" "${RETURNS}=NONE" \
    && denies dynamodb:UpdateItem "$TABLE_ARN" "${KEY}=[receipt#x]" "${ATTRS}=[wake_pending]" "${RETURNS}=NONE" \
    && denies dynamodb:PutItem "$TABLE_ARN" "${KEY}=[intent#live]" \
    && denies dynamodb:DeleteItem "$TABLE_ARN" "${KEY}=[intent#live]" \
    && denies dynamodb:PutItem "$TABLE_ARN" "${KEY}=[app]" \
    && denies dynamodb:DeleteItem "$TABLE_ARN" "${KEY}=[app]" \
    && denies dynamodb:PutItem "$TABLE_ARN" "${KEY}=[receipt#x]" \
    && allows lambda:InvokeFunction "$OWNER_ARN" \
    && denies lambda:InvokeFunction "${FUNCTIONS}:${RECONCILER}" \
    && denies lambda:InvokeFunction "${FUNCTIONS}:${NAME}" \
    && denies ecs:UpdateService "arn:aws:ecs:${REGION}:${ACCOUNT}:service/testrobin/testrobin" \
    && denies ssm:GetParameter "arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/testrobin/CONTROL_SECRET"
}
proved=no
for _ in $(seq 1 "$TRIES"); do
  if { [ "$MODE" = live ] && proof_live; } || { [ "$MODE" != live ] && proof_dry_run; }; then
    proved=yes; break
  fi
  sleep "$PAUSE"
done
if [ "$MODE" = live ]; then
  [ "$proved" = yes ] || die "IAM's simulator does not show the role limited to the live mode's requests; the function's code and configuration were not changed"
  echo "the role reads app and intent#live, adds to wake_pending alone and invokes only the owner: proved with IAM's simulator"
else
  [ "$proved" = yes ] || die "IAM's simulator does not show the role limited to reading its own item"
  echo "the role reads only its own item, writes and invokes nothing: proved with IAM's simulator"
fi

# Live: both reservations in place and read back BEFORE the function's code or configuration changes (section 2).
# A refusal here leaves the function as it was; its role keeps the live rights, which the dry run's code never uses
# (a setup without --live puts the dry run's policy back).
if [ "$MODE" = live ]; then
  echo "### the reservations, read back before the switch ###"
  aws lambda put-function-concurrency --function-name "$NAME" --reserved-concurrent-executions "$CAP" \
      --region "$REGION" >/dev/null 2>"$WORK/cap.err" \
    || die "this function's cap of ${CAP} could not be set ($(head -c 200 "$WORK/cap.err" | tr '\n' ' ')); the function's code and configuration were not changed"
  GOT=$(reservation "$NAME") || die "could not read this function's cap back; the function's code and configuration were not changed"
  [ "$GOT" = "$CAP" ] || die "this function's cap reads ${GOT}, not ${CAP}; the function's code and configuration were not changed"
  GOT=$(reservation "$OWNER") || die "could not read the owner's reserved concurrency back; the function's code and configuration were not changed"
  [ "$GOT" = 1 ] || die "the owner's reserved concurrency reads ${GOT}, not 1; the function's code and configuration were not changed"
  echo "read back: this function's cap ${CAP}, the owner's reservation 1"
fi

echo "### the function (${NAME}), with the waking page bundled ###"
cp "$HERE/wake/wake.py" "$WORK/wake.py"
cp "$PAGE" "$WORK/index.html"
BUNDLE=(wake.py index.html)
if [ "$MODE" = live ]; then   # the owner's pure modules beside wake.py: the store's own reading of the item (section 2)
  for m in "${PURE[@]}"; do cp "$LIFECYCLE/$m.py" "$WORK/$m.py"; BUNDLE+=("$m.py"); done
fi
(cd "$WORK" && python3 -I -m zipfile -c wake.zip "${BUNDLE[@]}")
if [ "$MODE" = live ]; then
  printf '{"Variables": {"WAKE_MODE": "live", "LIFECYCLE_TABLE": "%s", "OWNER_FUNCTION": "%s"}}\n' "$TABLE" "$OWNER" > "$WORK/env.json"
else
cat > "$WORK/env.json" <<JSON
{"Variables": {"WAKE_MODE": "${MODE}", "LIFECYCLE_TABLE": "${TABLE}"}}
JSON
fi
aws logs create-log-group --log-group-name "$LOG_GROUP" --region "$REGION" 2>/dev/null || true  # it may exist
aws logs put-retention-policy --log-group-name "$LOG_GROUP" --retention-in-days "$RETENTION" --region "$REGION"
SETTINGS=(--runtime python3.13 --handler wake.handler --role "$ROLE_ARN" --timeout "$TIMEOUT" --memory-size 128
          --environment "file://${WORK}/env.json")
rc=0; present "the function" GetFunction aws lambda get-function --function-name "$NAME" --region "$REGION" || rc=$?
[ "$rc" != 2 ] || die "could not read the function ${NAME}"
if [ "$MODE" = live ]; then
  [ "$rc" = 0 ] || die "the function ${NAME} is gone: make setup-wake first; nothing was switched"
  aws lambda update-function-code --function-name "$NAME" --zip-file "fileb://${WORK}/wake.zip" --region "$REGION" >/dev/null
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION"
  echo "code updated (wake.py, the page and the owner's modules); the configuration is not changed yet"
  echo "### the switch: the function's configuration, live ###"
  rc=0; FOUND=$(owner_reading) || rc=$?   # the owner once more, right before the switch
  [ "$rc" = 0 ] || die "${FOUND:-the item app could not be read}: no owner reads as active now; the code is updated, the configuration is as it was"
  aws lambda update-function-configuration --function-name "$NAME" "${SETTINGS[@]}" --region "$REGION" >/dev/null 2>"$WORK/config.err" \
    || echo "the change of the configuration was not confirmed ($(head -c 300 "$WORK/config.err" | tr '\n' ' ')): it may have applied; it is read back" >&2
  aws lambda wait function-updated-v2 --function-name "$NAME" --region "$REGION" 2>/dev/null || true   # what holds is read back next
  READ_BACK=$(configuration) || die "the configuration could not be read back after its change, so its effect is not known: make setup-wake ARGS=--status"
  read -r STATUS_IS MODE_IS OWNER_IS TABLE_IS TIMEOUT_IS <<< "$READ_BACK"
  echo "the configuration reads: update ${STATUS_IS}, WAKE_MODE ${MODE_IS}, OWNER_FUNCTION ${OWNER_IS}, table ${TABLE_IS}, timeout ${TIMEOUT_IS} s"
  [ "$STATUS_IS" = Successful ] && [ "$MODE_IS" = live ] && [ "$OWNER_IS" = "$OWNER" ] && [ "$TABLE_IS" = "$TABLE" ] \
    && [ "$TIMEOUT_IS" = "$TIMEOUT" ] || die "the configuration is not the live mode this setup sets (above): run make setup-wake ARGS=--live again"
  echo "switched: live"
elif [ "$rc" = 0 ]; then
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
if [ "$MODE" = live ]; then
  echo "this function's cap of ${CAP} and the owner's reservation of 1 were read back before the switch"
elif ! aws lambda put-function-concurrency --function-name "$NAME" --reserved-concurrent-executions "$CAP" \
    --region "$REGION" >/dev/null 2>&1; then
  echo "WARNING: the wake function's runs could not be capped at ${CAP} (the account's limit is ${LIMIT}); harmless in dry run. The quota increase, a reservation for the reconciler and this cap come before the live mode (plan section 8)." >&2
fi

if [ "$MODE" = live ]; then   # verification only, never the repair below: the same check as before the switch
  echo "### its URL and the distribution's permissions, read again ###"
  ACCESS=$(access_now) || die "${ACCESS}: after the switch the function's access is not this setup's; the live setting was retained: make setup-wake ARGS=--status"
  echo "$ACCESS"
else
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
fi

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
if [ "$MODE" = live ]; then
  echo "Live: a page's counted POST adds to intent#live's wake_pending and nudges ${OWNER}; GET /_wake/status reads the owner and writes nothing."
else
  echo "Dry run: the function answers from the reconciler's record and writes nothing. Next: make setup-edge (routes /_wake* to it)."
fi
