#!/usr/bin/env bash
# TestRobin AWS foundation — faithful Fargate port (REQ-587, bash like deploy-cloudrun.sh).
# Run ONCE. Idempotent: safe to re-run (describe-or-create). The slow part is RDS (~5-10 min):
# this script WAITS for RDS to come up so it can derive + store DATABASE_URL before returning.
# Pairs with deploy-fargate.sh (the frequent build+push+resize+redeploy step).
#
# What this DOES create: ECR repo, VPC lookup, security groups, INTERNAL secrets it can generate
# (JWT, RDS password, seed password, DATABASE_URL), RDS, IAM exec-role, ALB+TG+listener.
# What it CANNOT create (external — you must set them, see the checklist printed at the end):
# OPENAI_API_KEY, COLDVAULT_API_KEY, REDPILL_API_KEY, DASHSCOPE_API_KEY, MOONSHOT_API_KEY.
set -uo pipefail

REGION=us-east-2
PROJECT=testrobin

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws not configured (sts get-caller-identity failed)"
need "$ACCOUNT" "could not resolve AWS account id"

echo "### ECR repository ###"
aws ecr create-repository --repository-name "$PROJECT" --region "$REGION" >/dev/null 2>&1 \
  && echo "ecr repo created" || echo "ecr repo exists"

echo "### default VPC + subnets ###"
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --region "$REGION" \
  --query 'Vpcs[0].VpcId' --output text)
need "$VPC" "no default VPC in $REGION"
SUBNETS=$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC" --region "$REGION" \
  --query 'Subnets[].SubnetId' --output text | tr '\t' ' ')
need "$SUBNETS" "no subnets in $VPC"
read -ra SUBNET_ARR <<< "$SUBNETS"   # AWS CLI --subnet-ids/--subnets take space-separated values
echo "VPC=$VPC"
echo "SUBNETS=$SUBNETS"

echo "### security groups ###"
get_or_create_sg() {
  local name="$1" desc="$2" id
  id=$(aws ec2 describe-security-groups \
    --filters Name=group-name,Values="$name" Name=vpc-id,Values="$VPC" --region "$REGION" \
    --query 'SecurityGroups[0].GroupId' --output text 2>/dev/null)
  if [ "$id" = "None" ] || [ -z "$id" ]; then
    id=$(aws ec2 create-security-group --group-name "$name" --description "$desc" \
      --vpc-id "$VPC" --region "$REGION" --query 'GroupId' --output text)
  fi
  echo "$id"
}
TASK_SG=$(get_or_create_sg "${PROJECT}-task-sg" "TestRobin Fargate task")
RDS_SG=$(get_or_create_sg "${PROJECT}-rds-sg" "TestRobin RDS")
ALB_SG=$(get_or_create_sg "${PROJECT}-alb-sg" "TestRobin ALB")
need "$TASK_SG" "task SG"; need "$RDS_SG" "rds SG"; need "$ALB_SG" "alb SG"
echo "TASK_SG=$TASK_SG  RDS_SG=$RDS_SG  ALB_SG=$ALB_SG"

# Ingress contract: internet -> ALB:80 only. ALB -> task:8080 only. task -> RDS:5432 only.
# The task is NOT exposed to the internet directly (no 0.0.0.0/0 on :8080) — all inbound
# traffic goes through the ALB (REQ-587: a public 8080 rule bypasses the ALB).
# NOTE (REQ-587): the '|| echo already open' idiom below is for idempotency; bash
# can't cheaply distinguish a duplicate-rule error from permission-denied, so if a rule
# never appears, check IAM perms out-of-band rather than trusting the "already open" line.
aws ec2 authorize-security-group-ingress --group-id "$ALB_SG" --protocol tcp --port 80 \
  --cidr 0.0.0.0/0 --region "$REGION" >/dev/null 2>&1 && echo "alb :80 opened" || echo "alb :80 already open"
aws ec2 authorize-security-group-ingress --group-id "$TASK_SG" --region "$REGION" \
  --ip-permissions "IpProtocol=tcp,FromPort=8080,ToPort=8080,UserIdGroupPairs=[{GroupId=$ALB_SG}]" \
  >/dev/null 2>&1 && echo "task :8080 from ALB opened" || echo "task :8080 from ALB already open"
aws ec2 authorize-security-group-ingress --group-id "$RDS_SG" --region "$REGION" \
  --ip-permissions "IpProtocol=tcp,FromPort=5432,ToPort=5432,UserIdGroupPairs=[{GroupId=$TASK_SG}]" \
  >/dev/null 2>&1 && echo "rds :5432 from task opened" || echo "rds :5432 already open"

echo "### internal secrets (generated once, never overwritten) ###"
put_secret_once() {
  local name="$1" value="$2"
  if aws ssm get-parameter --name "$name" --region "$REGION" >/dev/null 2>&1; then
    echo "exists: $name"
  else
    aws ssm put-parameter --name "$name" --type SecureString --value "$value" --region "$REGION" >/dev/null \
      || die "could not put $name"
    echo "created: $name"
  fi
}
put_secret_update() {  # for DERIVED values (e.g. DATABASE_URL): always reflect current infra
  local name="$1" value="$2"
  aws ssm put-parameter --name "$name" --type SecureString --value "$value" --overwrite --region "$REGION" >/dev/null \
    || die "could not put $name"
  echo "set: $name"
}
put_secret_once "/${PROJECT}/RUNROBIN_JWT_SECRET" "$(openssl rand -hex 32)"
put_secret_once "/${PROJECT}/RDS_PASSWORD" "$(openssl rand -base64 30 | tr -dc 'A-Za-z0-9' | head -c 32)"
# seed login password: generated so a fresh account has a working login. To match an existing
# (e.g. GCP) deployment's login, overwrite it: aws ssm put-parameter --name /testrobin/RUNROBIN_SEED_PASSWORD --type SecureString --overwrite --value <PW> --region us-east-2
put_secret_once "/${PROJECT}/RUNROBIN_SEED_PASSWORD" "$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)"

echo "### RDS subnet group ###"
aws rds create-db-subnet-group --db-subnet-group-name "${PROJECT}-subnets" \
  --db-subnet-group-description "TestRobin" --subnet-ids "${SUBNET_ARR[@]}" --region "$REGION" \
  >/dev/null 2>&1 && echo "subnet group created" || echo "subnet group exists"

echo "### RDS instance (db.t4g.micro, postgres 16) ###"
if aws rds describe-db-instances --db-instance-identifier "${PROJECT}-db" --region "$REGION" >/dev/null 2>&1; then
  echo "RDS instance exists"
else
  DBPW=$(aws ssm get-parameter --name "/${PROJECT}/RDS_PASSWORD" --with-decryption \
    --region "$REGION" --query 'Parameter.Value' --output text)
  need "$DBPW" "RDS password param"
  if aws rds create-db-instance \
    --db-instance-identifier "${PROJECT}-db" \
    --db-instance-class db.t4g.micro \
    --engine postgres --engine-version 16 \
    --master-username runrobin --master-user-password "$DBPW" \
    --allocated-storage 20 --db-name runrobin \
    --vpc-security-group-ids "$RDS_SG" --db-subnet-group-name "${PROJECT}-subnets" \
    --no-publicly-accessible --no-multi-az --backup-retention-period 1 \
    --region "$REGION" >/dev/null; then
    echo "RDS creating (async, ~5-10 min)"
  else
    die "RDS create failed"
  fi
fi

echo "### wait for RDS + derive DATABASE_URL ###"
echo "(waiting for RDS to become available — first create can take ~5-10 min)"
aws rds wait db-instance-available --db-instance-identifier "${PROJECT}-db" --region "$REGION" \
  || die "RDS did not become available; re-run setup-aws.sh once it is up"
ENDPOINT=$(aws rds describe-db-instances --db-instance-identifier "${PROJECT}-db" --region "$REGION" \
  --query 'DBInstances[0].Endpoint.Address' --output text)
need "$ENDPOINT" "RDS endpoint"
DBPW=$(aws ssm get-parameter --name "/${PROJECT}/RDS_PASSWORD" --with-decryption \
  --region "$REGION" --query 'Parameter.Value' --output text)
need "$DBPW" "RDS password param"
# password is alnum-only (no URL-special chars) by construction above.
# DERIVED from the live RDS endpoint -> put_secret_update (not _once) so a re-created RDS
# with a new endpoint is reflected on re-run (REQ-587).
put_secret_update "/${PROJECT}/DATABASE_URL" "postgresql://runrobin:${DBPW}@${ENDPOINT}:5432/runrobin"

echo "### IAM execution role (ECR pull, CloudWatch logs, SSM/KMS for secret injection) ###"
TRUST='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ecs-tasks.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam create-role --role-name "${PROJECT}-exec-role" --assume-role-policy-document "$TRUST" >/dev/null 2>&1 \
  && echo "exec role created" || echo "exec role exists"
aws iam attach-role-policy --role-name "${PROJECT}-exec-role" \
  --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy >/dev/null 2>&1 \
  || die "could not attach AmazonECSTaskExecutionRolePolicy (IAM perms? role missing?)"
# kms:Decrypt scoped to SSM-via-service only (REQ-587: '*' resource is over-broad).
# SSM's managed key has a dynamic ARN, so we constrain by kms:ViaService instead of a key ARN.
SSM_POL='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["ssm:GetParameters","ssm:GetParameter"],"Resource":"arn:aws:ssm:'"$REGION"':'"$ACCOUNT"':parameter/'"$PROJECT"'/*"},{"Effect":"Allow","Action":["kms:Decrypt"],"Resource":"*","Condition":{"StringEquals":{"kms:ViaService":"ssm.'"$REGION"'.amazonaws.com"}}}]}'
if aws iam put-role-policy --role-name "${PROJECT}-exec-role" --policy-name "${PROJECT}-ssm-read" \
  --policy-document "$SSM_POL" >/dev/null 2>&1; then echo "ssm-read policy set"; else die "could not set ssm-read policy"; fi

echo "### ALB ###"
# Two availability zones is the fewest an ALB accepts. Each zone costs one public IPv4
# address, so a third zone is paid for and adds nothing for a single task (REQ-587).
# --- ALB subnets (REQ-587) ---
# stdin: "zone<TAB>subnet" lines. stdout: one subnet for each of the first two zones.
# AWS refuses two subnets of the same zone, so the choice is by zone, not by position.
alb_subnets() { sort | awk -F'\t' '!seen[$1]++ && n < 2 { print $2; n++ }'; }
# --- end ALB subnets ---
ALB_SUBNETS=$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC" --region "$REGION" \
  --query 'Subnets[].[AvailabilityZone,SubnetId]' --output text | alb_subnets | tr '\n' ' ')
read -ra ALB_SUBNET_ARR <<< "$ALB_SUBNETS"
[ "${#ALB_SUBNET_ARR[@]}" -eq 2 ] || die "an ALB needs subnets in two availability zones; found ${#ALB_SUBNET_ARR[@]} zone(s) in $VPC"
ALB_ARN=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" \
  --query 'LoadBalancers[0].LoadBalancerArn' --output text 2>/dev/null)
if [ "$ALB_ARN" = "None" ] || [ -z "$ALB_ARN" ]; then
  ALB_ARN=$(aws elbv2 create-load-balancer --name "${PROJECT}-alb" --type application \
    --scheme internet-facing --subnets "${ALB_SUBNET_ARR[@]}" --security-groups "$ALB_SG" --region "$REGION" \
    --query 'LoadBalancers[0].LoadBalancerArn' --output text)
fi
need "$ALB_ARN" "ALB arn"
ALB_DNS=$(aws elbv2 describe-load-balancers --load-balancer-arns "$ALB_ARN" --region "$REGION" \
  --query 'LoadBalancers[0].DNSName' --output text)
need "$ALB_DNS" "ALB dns"
echo "ALB_ARN=$ALB_ARN"
echo "ALB_DNS=$ALB_DNS"

echo "### target group (ip targets for Fargate awsvpc) ###"
TG_ARN=$(aws elbv2 describe-target-groups --names "${PROJECT}-tg" --region "$REGION" \
  --query 'TargetGroups[0].TargetGroupArn' --output text 2>/dev/null)
if [ "$TG_ARN" = "None" ] || [ -z "$TG_ARN" ]; then
  TG_ARN=$(aws elbv2 create-target-group --name "${PROJECT}-tg" --protocol HTTP --port 8080 \
    --vpc-id "$VPC" --target-type ip --health-check-path /health \
    --health-check-interval-seconds 30 --healthy-threshold-count 2 --region "$REGION" \
    --query 'TargetGroups[0].TargetGroupArn' --output text)
fi
need "$TG_ARN" "target group arn"
echo "TG_ARN=$TG_ARN"

# TODO(REQ-587): add an HTTPS:443 listener + ACM cert BEFORE the testrobin.ai DNS cutover.
# HTTP:80 only is acceptable for the engineering test phase, NOT for production traffic
# (JWTs/data would transit in plaintext). Do not point production DNS at this listener as-is.
echo "### HTTP:80 listener -> target group ###"
LISTENER=$(aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --region "$REGION" \
  --query "Listeners[?Port==\`80\`].ListenerArn" --output text 2>/dev/null)
if [ -z "$LISTENER" ]; then
  if aws elbv2 create-listener --load-balancer-arn "$ALB_ARN" --protocol HTTP --port 80 \
    --default-actions "Type=forward,TargetGroupArn=$TG_ARN" --region "$REGION" >/dev/null; then
    echo "listener created"
  else die "could not create listener"; fi
else echo "listener exists"; fi

echo ""
echo "### EXTERNAL secrets you MUST set (setup cannot generate these) ###"
echo "deploy-fargate.sh pre-flight will refuse to deploy until each exists:"
for k in OPENAI_API_KEY COLDVAULT_API_KEY REDPILL_API_KEY DASHSCOPE_API_KEY MOONSHOT_API_KEY; do
  if aws ssm get-parameter --name "/${PROJECT}/$k" --region "$REGION" >/dev/null 2>&1; then
    echo "  OK:      /${PROJECT}/$k"
  else
    echo "  MISSING: /${PROJECT}/$k  ->  aws ssm put-parameter --name /${PROJECT}/$k --type SecureString --value <VALUE> --region $REGION"
  fi
done

echo ""
echo "### foundation IDs (note these) ###"
echo "VPC=$VPC"
echo "TASK_SG=$TASK_SG"
echo "RDS_SG=$RDS_SG"
echo "ALB_SG=$ALB_SG"
echo "SUBNETS=$SUBNETS"
echo "EXEC_ROLE=${PROJECT}-exec-role"
echo "TG_ARN=$TG_ARN"
echo "ALB_DNS=$ALB_DNS"
echo "### setup-aws.sh done (ALB up; RDS up; DATABASE_URL stored; set the EXTERNAL secrets above, then run deploy-fargate.sh) ###"
