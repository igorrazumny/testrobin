#!/usr/bin/env bash
# TestRobin AWS foundation — faithful Fargate port (REQ-587, bash like deploy-cloudrun.sh).
# Run ONCE. Idempotent: safe to re-run (describe-or-create). The slow part is RDS (~5-10 min).
# Pairs with deploy-fargate.sh (the frequent build+push+resize+redeploy step).
set -uo pipefail

REGION=us-east-2
PROJECT=testrobin
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

echo "### ECR image present? ###"
aws ecr describe-images --repository-name "$PROJECT" --region "$REGION" \
  --query 'imageDetails[].imageTags' --output text 2>/dev/null || echo "(none yet)"

echo "### default VPC + subnets ###"
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --region "$REGION" \
  --query 'Vpcs[0].VpcId' --output text)
SUBNETS=$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC" --region "$REGION" \
  --query 'Subnets[].SubnetId' --output text | tr '\t' ' ')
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
echo "TASK_SG=$TASK_SG  RDS_SG=$RDS_SG"

# task: allow 8080 from anywhere (test phase; login wall protects it). RDS: 5432 from the task SG only.
aws ec2 authorize-security-group-ingress --group-id "$TASK_SG" --protocol tcp --port 8080 \
  --cidr 0.0.0.0/0 --region "$REGION" >/dev/null 2>&1 && echo "task :8080 opened" || echo "task :8080 already open"
aws ec2 authorize-security-group-ingress --group-id "$RDS_SG" --region "$REGION" \
  --ip-permissions "IpProtocol=tcp,FromPort=5432,ToPort=5432,UserIdGroupPairs=[{GroupId=$TASK_SG}]" \
  >/dev/null 2>&1 && echo "rds :5432 from task opened" || echo "rds :5432 already open"

echo "### Parameter Store secrets (generated once, never overwritten) ###"
put_secret_once() {
  local name="$1" value="$2"
  if aws ssm get-parameter --name "$name" --region "$REGION" >/dev/null 2>&1; then
    echo "exists: $name"
  else
    aws ssm put-parameter --name "$name" --type SecureString --value "$value" --region "$REGION" >/dev/null
    echo "created: $name"
  fi
}
put_secret_once "/${PROJECT}/RUNROBIN_JWT_SECRET" "$(openssl rand -hex 32)"
put_secret_once "/${PROJECT}/RDS_PASSWORD" "$(openssl rand -base64 30 | tr -dc 'A-Za-z0-9' | head -c 32)"

echo "### RDS subnet group ###"
aws rds create-db-subnet-group --db-subnet-group-name "${PROJECT}-subnets" \
  --db-subnet-group-description "TestRobin" --subnet-ids $SUBNETS --region "$REGION" \
  >/dev/null 2>&1 && echo "subnet group created" || echo "subnet group exists"

echo "### RDS instance (db.t4g.micro, postgres 16) ###"
if aws rds describe-db-instances --db-instance-identifier "${PROJECT}-db" --region "$REGION" >/dev/null 2>&1; then
  echo "RDS instance exists"
else
  DBPW=$(aws ssm get-parameter --name "/${PROJECT}/RDS_PASSWORD" --with-decryption \
    --region "$REGION" --query 'Parameter.Value' --output text)
  aws rds create-db-instance \
    --db-instance-identifier "${PROJECT}-db" \
    --db-instance-class db.t4g.micro \
    --engine postgres --engine-version 16 \
    --master-username runrobin --master-user-password "$DBPW" \
    --allocated-storage 20 --db-name runrobin \
    --vpc-security-group-ids "$RDS_SG" --db-subnet-group-name "${PROJECT}-subnets" \
    --no-publicly-accessible --no-multi-az --backup-retention-period 1 \
    --region "$REGION" >/dev/null && echo "RDS creating (async, ~5-10 min)"
fi

echo "### IAM execution role (ECR pull, CloudWatch logs, SSM/KMS for secret injection) ###"
TRUST='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ecs-tasks.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam create-role --role-name "${PROJECT}-exec-role" --assume-role-policy-document "$TRUST" >/dev/null 2>&1 \
  && echo "exec role created" || echo "exec role exists"
aws iam attach-role-policy --role-name "${PROJECT}-exec-role" \
  --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy >/dev/null 2>&1
SSM_POL='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["ssm:GetParameters","ssm:GetParameter"],"Resource":"arn:aws:ssm:'"$REGION"':'"$ACCOUNT"':parameter/'"$PROJECT"'/*"},{"Effect":"Allow","Action":["kms:Decrypt"],"Resource":"*"}]}'
aws iam put-role-policy --role-name "${PROJECT}-exec-role" --policy-name "${PROJECT}-ssm-read" \
  --policy-document "$SSM_POL" >/dev/null 2>&1 && echo "ssm-read policy set"

echo "### ALB security group ###"
ALB_SG=$(get_or_create_sg "${PROJECT}-alb-sg" "TestRobin ALB")
aws ec2 authorize-security-group-ingress --group-id "$ALB_SG" --protocol tcp --port 80 \
  --cidr 0.0.0.0/0 --region "$REGION" >/dev/null 2>&1 && echo "alb :80 opened" || echo "alb :80 already open"
# allow task :8080 from the ALB SG (in addition to the test-phase 0.0.0.0/0 rule already set)
aws ec2 authorize-security-group-ingress --group-id "$TASK_SG" --region "$REGION" \
  --ip-permissions "IpProtocol=tcp,FromPort=8080,ToPort=8080,UserIdGroupPairs=[{GroupId=$ALB_SG}]" \
  >/dev/null 2>&1 && echo "task :8080 from ALB opened" || echo "task :8080 from ALB already open"

echo "### ALB ###"
ALB_ARN=$(aws elbv2 describe-load-balancers --names "${PROJECT}-alb" --region "$REGION" \
  --query 'LoadBalancers[0].LoadBalancerArn' --output text 2>/dev/null)
if [ "$ALB_ARN" = "None" ] || [ -z "$ALB_ARN" ]; then
  ALB_ARN=$(aws elbv2 create-load-balancer --name "${PROJECT}-alb" --type application \
    --scheme internet-facing --subnets $SUBNETS --security-groups "$ALB_SG" --region "$REGION" \
    --query 'LoadBalancers[0].LoadBalancerArn' --output text)
fi
ALB_DNS=$(aws elbv2 describe-load-balancers --load-balancer-arns "$ALB_ARN" --region "$REGION" \
  --query 'LoadBalancers[0].DNSName' --output text)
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
echo "TG_ARN=$TG_ARN"

echo "### HTTP:80 listener -> target group ###"
LISTENER=$(aws elbv2 describe-listeners --load-balancer-arn "$ALB_ARN" --region "$REGION" \
  --query "Listeners[?Port==\`80\`].ListenerArn" --output text 2>/dev/null)
if [ -z "$LISTENER" ]; then
  aws elbv2 create-listener --load-balancer-arn "$ALB_ARN" --protocol HTTP --port 80 \
    --default-actions "Type=forward,TargetGroupArn=$TG_ARN" --region "$REGION" >/dev/null \
    && echo "listener created"
else echo "listener exists"; fi

echo "### foundation IDs (note these) ###"
echo "VPC=$VPC"
echo "TASK_SG=$TASK_SG"
echo "RDS_SG=$RDS_SG"
echo "ALB_SG=$ALB_SG"
echo "SUBNETS=$SUBNETS"
echo "EXEC_ROLE=${PROJECT}-exec-role"
echo "TG_ARN=$TG_ARN"
echo "ALB_DNS=$ALB_DNS"
echo "### setup-aws.sh done (ALB up; RDS provisioning; ready for deploy-fargate.sh) ###"
