#!/usr/bin/env bash
# REQ-597 clause 3: the role that starts the app (testrobin-exec-role) reads TestRobin's own settings only,
# its parameters under /testrobin/ in SSM, and decrypts only their values: KMS through SSM, with that
# parameter's ARN as the encryption context SSM always sends. It sets that inline policy (testrobin-ssm-read),
# reads it back, proves it with IAM's policy simulator, and changes nothing else in the account.
#   (no argument)  set, read back and prove the policy. setup-aws.sh calls this for a fresh setup;
#                  `make exec-role-policy` applies it to the running account. Do not re-run setup-aws.sh
#                  for it: that would also open the load balancer's port 80 to the internet again.
#   --print        print the policy and change nothing.
set -euo pipefail
REGION=us-east-2
PROJECT=testrobin
ROLE="${PROJECT}-exec-role"
NAME="${PROJECT}-ssm-read"
TRIES="${POLICY_TRIES:-12}"   # IAM is eventually consistent: the simulator may see a new policy a few seconds late
PAUSE="${POLICY_PAUSE:-5}"

die() { echo "FATAL: $*" >&2; exit 1; }
[ $# -le 1 ] || die "too many arguments (usage: exec-role-policy.sh [--print])"
case "${1:-}" in ""|--print) ;; *) die "unknown argument: $1 (usage: exec-role-policy.sh [--print])" ;; esac

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws not configured"
[ -n "$ACCOUNT" ] && [ "$ACCOUNT" != None ] || die "no AWS account id"
OWN="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/${PROJECT}/"
POLICY=$(printf '{"Version":"2012-10-17","Statement":[%s,%s]}' \
  "$(printf '{"Effect":"Allow","Action":["ssm:GetParameters","ssm:GetParameter"],"Resource":"%s*"}' "$OWN")" \
  "$(printf '{"Effect":"Allow","Action":["kms:Decrypt"],"Resource":"*","Condition":{"StringEquals":{"kms:ViaService":"ssm.%s.amazonaws.com"},"StringLike":{"kms:EncryptionContext:PARAMETER_ARN":"%s*"}}}' "$REGION" "$OWN")")
if [ "${1:-}" = --print ]; then echo "$POLICY"; exit 0; fi

aws iam put-role-policy --role-name "$ROLE" --policy-name "$NAME" --policy-document "$POLICY" \
  || die "could not set ${NAME} on ${ROLE}"
GOT=$(aws iam get-role-policy --role-name "$ROLE" --policy-name "$NAME" --query PolicyDocument --output json) \
  || die "could not read ${NAME} back from ${ROLE}"
python3 -I -c 'import json, sys; sys.exit(json.loads(sys.argv[1]) != json.loads(sys.argv[2]))' "$POLICY" "$GOT" \
  || die "${NAME} on ${ROLE} is not the policy just set"

# The proof: what the role may do now, as IAM evaluates every policy the role has.
ROLE_ARN="arn:aws:iam::${ACCOUNT}:role/${ROLE}"
decide() {  # $1 = action, $2 = resource, then context entries "key=value"; prints IAM's decision: allowed,
  # implicitDeny or explicitDeny. A failed call, no decision or any other answer fails: only a
  # decision IAM actually gave can count, so an error can never pass as a denial.
  local action=$1 resource=$2 entry out
  shift 2
  if [ $# -eq 0 ]; then  # no context at all, as a direct call to KMS would have
    out=$(aws iam simulate-principal-policy --policy-source-arn "$ROLE_ARN" --action-names "$action" \
      --resource-arns "$resource" --query 'EvaluationResults[0].EvalDecision' --output text) || return 1
  else
    local ctx=()
    for entry in "$@"; do ctx+=("ContextKeyName=${entry%%=*},ContextKeyValues=${entry#*=},ContextKeyType=string"); done
    out=$(aws iam simulate-principal-policy --policy-source-arn "$ROLE_ARN" --action-names "$action" \
      --resource-arns "$resource" --context-entries "${ctx[@]}" \
      --query 'EvaluationResults[0].EvalDecision' --output text) || return 1
  fi
  case "$out" in allowed|implicitDeny|explicitDeny) echo "$out" ;; *) return 1 ;; esac
}
allows() { local d; d=$(decide "$@") || return 1; [ "$d" = allowed ]; }
denies() { local d; d=$(decide "$@") || return 1; [ "$d" = implicitDeny ] || [ "$d" = explicitDeny ]; }
VIA="kms:ViaService=ssm.${REGION}.amazonaws.com"
OTHER="arn:aws:ssm:${REGION}:${ACCOUNT}:parameter/not-testrobin/x"
ok=no
for _ in $(seq 1 "$TRIES"); do
  if allows ssm:GetParameter "${OWN}DATABASE_URL" \
     && denies ssm:GetParameter "$OTHER" \
     && allows kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${OWN}DATABASE_URL" \
     && denies kms:Decrypt '*' "$VIA" "kms:EncryptionContext:PARAMETER_ARN=${OTHER}" \
     && denies kms:Decrypt '*'; then
    ok=yes; break
  fi
  sleep "$PAUSE"
done
[ "$ok" = yes ] || die "IAM's simulator does not show ${ROLE} limited to ${PROJECT}'s own settings; check ${NAME}"
echo "${ROLE}: ${NAME} reads and decrypts ${PROJECT}'s own settings only (${OWN}*); proved with IAM's simulator"
