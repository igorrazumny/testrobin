#!/usr/bin/env bash
# REQ-594 phase 2, step 5, the database plan's step 2 (the step 5 db plan, sections 2, 3
# and 6): the database that sleeps. This script makes the AWS side only: the cluster, its one writer, its security
# group and the master's parameter. The application's role and its database inside the cluster are a later change
# (plan section 14); the app is not touched and nothing points at this cluster yet.
#   (no argument)  sets it up; safe to repeat. One Aurora PostgreSQL cluster `testrobin`, the engine version of
#                  today's database, encrypted at rest, 7 days of backups, deletion protection on, Serverless v2
#                  from 0 to 2 capacity units, pausing after 10 minutes without connections; one writer
#                  `testrobin-1`, serverless, not publicly reachable; a security group that admits port 5432 from
#                  the app's task security group and from nothing else; the master's connection string in the
#                  SSM parameter /testrobin/DATABASE_ADMIN_URL, which no task of the app is given. All four are read
#                  before anything is made. What is read back: the cluster's and the writer's state (available), the
#                  port, each setting named above, that the storage key is AWS's own, that the parameter group is
#                  applied on the writer and not only wanted, and that nothing which would keep the cluster from
#                  pausing (plan section 3) is there. Not read back: the admin parameter's value (only that it is a
#                  SecureString). A cluster that exists is touched only if it is this setup's own, unused one:
#                  as this setup makes it, and not tagged as used in production. Creating the writer takes about
#                  ten minutes.
#   --status       only reads: each part says "as set up", "NOT as set up" with what was found, "missing", or
#                  "unreadable" with the cause. A failed read is never reported as missing.
#   --remove       the way back before the move; it takes the role's parameter /testrobin/DATABASE_URL_NEXT too. Refuses once the cluster carries the tag that the move puts on
#                  it (used in production), or when its tags cannot be read: after the move the cluster may hold
#                  data that is needed, whatever the app's parameter says. No script removes that tag.
set -euo pipefail
REGION=us-east-2
PROJECT=testrobin
CLUSTER="$PROJECT"
WRITER="${PROJECT}-1"
ENGINE=aurora-postgresql
VERSION=16.13                         # the engine version of today's database (inventory, 2026-11-18)
FAMILY_GROUP="default.aurora-postgresql16"   # the default parameter group: no logical replication, no Babelfish
SUBNETS="${PROJECT}-subnets"
GROUP="${PROJECT}-aurora-sg"
ADMIN="${PROJECT}_admin"
ADMIN_PARAM="/${PROJECT}/DATABASE_ADMIN_URL"
NEXT_PARAM="/${PROJECT}/DATABASE_URL_NEXT"   # the role's string for this cluster, made by setup-database-role.sh; goes with the cluster
USED_TAG="${PROJECT}:used-in-production"
MIN_ACU=0; MAX_ACU=2; PAUSE_S=600; BACKUP_DAYS=7; PORT=5432
export AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""

die() { echo "FATAL: $*" >&2; exit 1; }
need() { [ -n "${1:-}" ] && [ "$1" != "None" ] || die "${2:-empty value}"; }

ACTION=setup
[ $# -le 1 ] || die "too many arguments (usage: setup-database.sh [--status|--remove])"
case "${1:-}" in
  "") ;;
  --status) ACTION=status ;;
  --remove) ACTION=remove ;;
  *) die "unknown argument: $1 (usage: setup-database.sh [--status|--remove])" ;;
esac
for t in aws python3; do command -v "$t" >/dev/null || die "$t is needed"; done

WORK=$(mktemp -d) || die "mktemp"
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

ACCOUNT=$(aws sts get-caller-identity --query Account --output text) || die "aws is not configured"
need "$ACCOUNT" "AWS account id"
CLUSTER_ARN="arn:aws:rds:${REGION}:${ACCOUNT}:cluster:${CLUSTER}"

cause() { grep -m 1 '[^[:space:]]' "$1" | head -c 300; }   # the CLI writes a blank line before every error
# The service's own code for a failed call, read from the start of the first line with text, never looked for
# anywhere else in a message (which can carry any text).
error_code_is() {  # $1 the file with the CLI's stderr, $2 the code (a regular expression), $3 the operation
  local first
  first=$(grep -m 1 '[^[:space:]]' "$1") || return 1
  [[ "$first" =~ ^(aws:\ \[ERROR\]:\ )?An\ error\ occurred\ \(($2)\)\ when\ calling\ the\ $3\ operation ]]
}

# --- reading: 0 present (the answer is in $WORK/<name>.json), 1 absent by the service's own word, 2 unknown ----------
cluster_state() {
  if aws rds describe-db-clusters --db-cluster-identifier "$CLUSTER" --query 'DBClusters[0]' --output json \
      >"$WORK/cluster.json" 2>"$WORK/read.err"; then return 0; fi
  if error_code_is "$WORK/read.err" DBClusterNotFoundFault DescribeDBClusters; then return 1; fi
  echo "could not tell whether the cluster ${CLUSTER} exists: $(cause "$WORK/read.err")" >&2; return 2
}
writer_state() {
  if aws rds describe-db-instances --db-instance-identifier "$WRITER" --query 'DBInstances[0]' --output json \
      >"$WORK/writer.json" 2>"$WORK/read.err"; then return 0; fi
  if error_code_is "$WORK/read.err" DBInstanceNotFound DescribeDBInstances; then return 1; fi
  echo "could not tell whether the writer ${WRITER} exists: $(cause "$WORK/read.err")" >&2; return 2
}
group_state() {   # by name within the database's network; an empty list is the service's word for none
  aws ec2 describe-security-groups --filters "Name=group-name,Values=${GROUP}" "Name=vpc-id,Values=${VPC}" \
      --query 'SecurityGroups' --output json >"$WORK/group.json" 2>"$WORK/read.err" \
    || { echo "could not tell whether the security group ${GROUP} exists: $(cause "$WORK/read.err")" >&2; return 2; }
  case "$(python3 -I -c 'import json, sys; print(len(json.load(open(sys.argv[1]))))' "$WORK/group.json")" in
    0) return 1 ;;
    1) return 0 ;;
    *) echo "more than one security group is named ${GROUP}" >&2; return 2 ;;
  esac
}
param_state() {   # the parameter's type only: its value is never read here
  if aws ssm get-parameter --name "$ADMIN_PARAM" --query Parameter.Type --output text >"$WORK/param.txt" 2>"$WORK/read.err"; then return 0; fi
  if error_code_is "$WORK/read.err" ParameterNotFound GetParameter; then return 1; fi
  echo "could not tell whether the parameter ${ADMIN_PARAM} exists: $(cause "$WORK/read.err")" >&2; return 2
}
next_param_state() {   # the application's next connection string (setup-database-role.sh makes it): its existence only
  if aws ssm get-parameter --name "$NEXT_PARAM" --query Parameter.Type --output text >"$WORK/next.txt" 2>"$WORK/read.err"; then return 0; fi
  if error_code_is "$WORK/read.err" ParameterNotFound GetParameter; then return 1; fi
  echo "could not tell whether the parameter ${NEXT_PARAM} exists: $(cause "$WORK/read.err")" >&2; return 2
}
state_of() { local rc=0; "$1" || rc=$?; echo "$rc"; }

# The network: the subnet group that exists already says which VPC; the app's service says which security group
# its tasks carry. Both are read, neither is assumed.
network() {
  VPC=$(aws rds describe-db-subnet-groups --db-subnet-group-name "$SUBNETS" --query 'DBSubnetGroups[0].VpcId' --output text) \
    || die "the subnet group ${SUBNETS} could not be read"
  need "$VPC" "the subnet group ${SUBNETS} names no VPC"
  TASK_GROUPS=$(aws ecs describe-services --cluster "$PROJECT" --services "$PROJECT" \
    --query 'services[0].networkConfiguration.awsvpcConfiguration.securityGroups' --output text) \
    || die "the app's service could not be read"
  need "$TASK_GROUPS" "the app's service names no security group"
  [ "$(wc -w <<<"$TASK_GROUPS" | tr -d ' ')" = 1 ] || die "the app's service names more than one security group (${TASK_GROUPS}): this setup admits exactly one"
  TASK_GROUP="$TASK_GROUPS"
}

# What each part looks like, as one line, and what that line is when it is as this setup makes it.
found() {  # $1 = which
  case "$1" in
    group) python3 -I - "$WORK/group.json" <<'PY'
import json, sys
g = json.load(open(sys.argv[1]))[0]
rules = []
for p in g.get("IpPermissions", []):
    who = sorted(x["GroupId"] for x in p.get("UserIdGroupPairs", []))
    other = bool(p.get("IpRanges") or p.get("Ipv6Ranges") or p.get("PrefixListIds"))
    rules.append("{}:{}-{}:{}{}".format(p.get("IpProtocol"), p.get("FromPort"), p.get("ToPort"), ",".join(who), ":and-addresses" if other else ""))
print(" ".join(sorted(rules)) or "no-rule")
PY
      ;;
    cluster) python3 -I - "$WORK/cluster.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
s = c.get("ServerlessV2ScalingConfiguration") or {}
# a member's parameter status says whether the group's settings are applied on it ("in-sync") or only wanted
members = sorted("{}:{}:{}".format(m.get("DBInstanceIdentifier"), "writer" if m.get("IsClusterWriter") else "reader",
                                   m.get("DBClusterParameterGroupStatus")) for m in c.get("DBClusterMembers", []))
print(" ".join([
    "status={}".format(c.get("Status")),
    "port={}".format(c.get("Port")),
    "engine={}:{}".format(c.get("Engine"), c.get("EngineVersion")),
    "encrypted={}".format(c.get("StorageEncrypted")),
    "backup-days={}".format(c.get("BackupRetentionPeriod")),
    "deletion-protection={}".format(c.get("DeletionProtection")),
    "capacity={:g}-{:g}".format(float(s.get("MinCapacity", -1)), float(s.get("MaxCapacity", -1))),
    "pause-after={}".format(s.get("SecondsUntilAutoPause")),
    "groups={}".format(",".join(sorted(g.get("VpcSecurityGroupId", "?") for g in c.get("VpcSecurityGroups", [])))),
    "subnets={}".format(c.get("DBSubnetGroup")),
    "parameters={}".format(c.get("DBClusterParameterGroup")),
    "master={}".format(c.get("MasterUsername")),
    "members={}".format(",".join(members) or "none"),
]))
PY
      ;;
    writer) python3 -I - "$WORK/writer.json" <<'PY'
import json, sys
i = json.load(open(sys.argv[1]))
print("status={} class={} cluster={} public={} engine={}:{}".format(i.get("DBInstanceStatus"), i.get("DBInstanceClass"),
      i.get("DBClusterIdentifier"), i.get("PubliclyAccessible"), i.get("Engine"), i.get("EngineVersion")))
PY
      ;;
    param) cat "$WORK/param.txt" ;;
  esac
}
wanted() {  # $1 = which; "members" depends on whether the writer exists yet, so the cluster's line is compared whole
  case "$1" in
    group) echo "tcp:${PORT}-${PORT}:${TASK_GROUP}" ;;
    cluster) echo "status=available port=${PORT} engine=${ENGINE}:${VERSION} encrypted=True backup-days=${BACKUP_DAYS} deletion-protection=True capacity=${MIN_ACU}-${MAX_ACU} pause-after=${PAUSE_S} groups=${GROUP_ID:-?} subnets=${SUBNETS} parameters=${FAMILY_GROUP} master=${ADMIN} members=${MEMBERS-${WRITER}:writer:in-sync}" ;;
    writer) echo "status=available class=db.serverless cluster=${CLUSTER} public=False engine=${ENGINE}:${VERSION}" ;;
    param) echo SecureString ;;
  esac
}
# The key the cluster's storage is encrypted with: the plan asks for AWS's own key for RDS, at no cost. "AWS" when
# KMS says AWS manages that key; anything else, or a key that cannot be asked about, is said as it is.
key_manager() {
  local key
  key=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("KmsKeyId") or "")' "$WORK/cluster.json")
  [ -n "$key" ] || { echo "no-key"; return 0; }
  aws kms describe-key --key-id "$key" --query 'KeyMetadata.KeyManager' --output text 2>"$WORK/read.err"
}
group_id() { python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))[0]["GroupId"])' "$WORK/group.json"; }

# What would keep the cluster from pausing and lives outside it (plan section 3): a proxy in front of it, a
# zero-ETL integration reading from it, a global database it belongs to. Each list is read; a list that cannot be
# read is unknown, not empty. (Logical replication and Babelfish are settings of a parameter group: the cluster
# keeps the default one, which has neither, and that is read back with the cluster. A provisioned instance would
# show as a member that is not the one serverless writer.)
outside() {  # prints "none", or what was found; fails when a list could not be read
  local proxies integrations
  local globals hits="" p t i targets
  proxies=$(aws rds describe-db-proxies --query 'DBProxies[].DBProxyName' --output text 2>"$WORK/read.err") || return 1
  for p in $proxies; do
    targets=$(aws rds describe-db-proxy-targets --db-proxy-name "$p" --query 'Targets[].RdsResourceId' --output text 2>"$WORK/read.err") || return 1
    for t in $targets; do [ "$t" = "$CLUSTER" ] || [ "$t" = "$WRITER" ] && hits="${hits} proxy:${p}"; done
  done
  integrations=$(aws rds describe-integrations --query "Integrations[?SourceArn=='${CLUSTER_ARN}'].IntegrationName" --output text 2>"$WORK/read.err") || return 1
  for i in $integrations; do hits="${hits} integration:${i}"; done
  globals=$(aws rds describe-global-clusters --query "GlobalClusters[?GlobalClusterMembers[?DBClusterArn=='${CLUSTER_ARN}']].GlobalClusterIdentifier" --output text 2>"$WORK/read.err") || return 1
  for i in $globals; do hits="${hits} global-database:${i}"; done
  echo "${hits# }" | grep -q '[^[:space:]]' && echo "${hits# }" || echo none
}

line() { printf '%-16s%s\n' "$1" "$2"; }
report() {  # $1 label, $2 which, $3 state; prints one line; returns 1 when it is not as set up
  case "$3" in
    1) line "$1" "missing"; return 1 ;;
    2) line "$1" "unreadable (see above)"; return 1 ;;
  esac
  local got; got=$(found "$2")
  if [ "$got" = "$(wanted "$2")" ]; then line "$1" "as set up"; else line "$1" "NOT as set up (${got})"; return 1; fi
}

if [ "$ACTION" = status ]; then
  network
  s=$(state_of group_state); [ "$s" = 0 ] && GROUP_ID=$(group_id)
  report "security group:" group "$s" || true
  report "cluster:" cluster "$(state_of cluster_state)" || true
  if [ -s "$WORK/cluster.json" ] && [ "$(state_of cluster_state)" = 0 ]; then
    if k=$(key_manager); then [ "$k" = AWS ] && line "storage key:" "as set up" || line "storage key:" "NOT as set up (managed by ${k})"
    else line "storage key:" "unreadable ($(cause "$WORK/read.err"))"; fi
  fi
  report "writer:" writer "$(state_of writer_state)" || true
  report "admin parameter:" param "$(state_of param_state)" || true
  line "" "(the parameter's type is read; its value is never read here: the next change's task proves that it connects)"
  if out=$(outside); then
    [ "$out" = none ] && line "nothing in the way of pausing:" " as set up" || line "in the way of pausing:" " NOT as set up (${out})"
  else
    line "in the way of pausing:" " unreadable ($(cause "$WORK/read.err"))"
  fi
  exit 0
fi

used_in_production() {  # 0 the tag is there, 1 it is not, 2 unknown
  local tags
  tags=$(aws rds list-tags-for-resource --resource-name "$CLUSTER_ARN" --query 'TagList[].Key' --output text 2>"$WORK/read.err") \
    || { echo "could not read the cluster's tags: $(cause "$WORK/read.err")" >&2; return 2; }
  for t in $tags; do [ "$t" = "$USED_TAG" ] && return 0; done
  return 1
}

if [ "$ACTION" = remove ]; then
  network
  c=$(state_of cluster_state); [ "$c" != 2 ] || die "the cluster's state is unknown; nothing was removed"
  if [ "$c" = 0 ]; then
    u=$(state_of used_in_production)
    [ "$u" != 0 ] || die "the cluster ${CLUSTER} is tagged ${USED_TAG}: it was used in production and is not removed by this script"
    [ "$u" != 2 ] || die "the cluster's tags could not be read; nothing was removed"
  fi
  w=$(state_of writer_state); [ "$w" != 2 ] || die "the writer's state is unknown; nothing was removed"
  if [ "$w" = 0 ]; then
    [ "$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("DBClusterIdentifier"))' "$WORK/writer.json")" = "$CLUSTER" ] \
      || die "the instance ${WRITER} is not in the cluster ${CLUSTER}; nothing was removed"
    aws rds delete-db-instance --db-instance-identifier "$WRITER" --skip-final-snapshot >/dev/null || die "the writer could not be deleted"
    aws rds wait db-instance-deleted --db-instance-identifier "$WRITER" || die "the writer's deletion did not finish"
    echo "removed: the writer ${WRITER}"
  fi
  if [ "$c" = 0 ]; then
    aws rds modify-db-cluster --db-cluster-identifier "$CLUSTER" --no-deletion-protection --apply-immediately >/dev/null || die "deletion protection could not be lifted"
    aws rds delete-db-cluster --db-cluster-identifier "$CLUSTER" --skip-final-snapshot >/dev/null || die "the cluster could not be deleted"
    aws rds wait db-cluster-deleted --db-cluster-identifier "$CLUSTER" || die "the cluster's deletion did not finish"
    echo "removed: the cluster ${CLUSTER} (never used in production; no snapshot kept)"
  fi
  p=$(state_of param_state); [ "$p" != 2 ] || die "the parameter's state is unknown; it was not removed"
  if [ "$p" = 0 ]; then aws ssm delete-parameter --name "$ADMIN_PARAM" >/dev/null || die "the parameter could not be deleted"; echo "removed: the parameter ${ADMIN_PARAM}"; fi
  n=$(state_of next_param_state); [ "$n" != 2 ] || die "the next connection string's state is unknown; it was not removed"
  if [ "$n" = 0 ]; then aws ssm delete-parameter --name "$NEXT_PARAM" >/dev/null || die "the parameter ${NEXT_PARAM} could not be deleted"; echo "removed: the parameter ${NEXT_PARAM} (the role it named went with the cluster)"; fi
  g=$(state_of group_state); [ "$g" != 2 ] || die "the security group's state is unknown; it was not removed"
  if [ "$g" = 0 ]; then aws ec2 delete-security-group --group-id "$(group_id)" >/dev/null || die "the security group could not be deleted"; echo "removed: the security group ${GROUP}"; fi
  echo "nothing of this setup is left. The old database and the app were never touched."
  exit 0
fi

# --- setup ---------------------------------------------------------------------------------------------------------------
network
# Everything is read before anything is made: a state nobody can tell stops the setup with nothing created.
g=$(state_of group_state); [ "$g" != 2 ] || die "the security group's state is unknown; nothing was created or changed"
c=$(state_of cluster_state); [ "$c" != 2 ] || die "the cluster's state is unknown; nothing was created or changed"
p=$(state_of param_state); [ "$p" != 2 ] || die "the admin parameter's state is unknown; nothing was created or changed"
w=$(state_of writer_state); [ "$w" != 2 ] || die "the writer's state is unknown; nothing was created or changed"
if [ "$c" = 0 ]; then
  # An earlier run may have stopped while the cluster or its writer was still being made: wait for them (a read),
  # then read again, so that what is compared is what is there and not what is on its way.
  aws rds wait db-cluster-available --db-cluster-identifier "$CLUSTER" || die "the cluster ${CLUSTER} exists and is not available; nothing was changed"
  if [ "$w" = 0 ]; then
    aws rds wait db-instance-available --db-instance-identifier "$WRITER" || die "the writer ${WRITER} exists and is not available; nothing was changed"
    [ "$(state_of writer_state)" = 0 ] || die "the writer cannot be read again; nothing was changed"
  fi
  [ "$(state_of cluster_state)" = 0 ] || die "the cluster cannot be read again; nothing was changed"
  # A cluster of this name that exists is this setup's own, unused one only if it says so itself: it is as this setup
  # makes it (before or after its writer), and it does not carry the tag of use in production. Otherwise nothing of it
  # is changed, its master's phrase least of all: a missing parameter alone proves nothing.
  u=$(state_of used_in_production)
  [ "$u" != 2 ] || die "the cluster's tags could not be read; nothing was created or changed"
  [ "$g" = 0 ] || die "the cluster ${CLUSTER} exists and the security group ${GROUP} does not: this is not this setup's cluster; nothing was changed"
  GROUP_ID=$(group_id)
  shape=$(found cluster)
  if [ "$w" = 1 ]; then MEMBERS=none; else MEMBERS="${WRITER}:writer:in-sync"; fi
  [ "$shape" = "$(wanted cluster)" ] || die "the cluster ${CLUSTER} exists and is not as this setup makes it; nothing was changed: ${shape} (wanted: $(wanted cluster))"
  unset MEMBERS
  # The same holds for whose key encrypts it and for its writer: checked here, before anything is changed, and again
  # after the setup.
  k=$(key_manager) || die "the cluster's storage key could not be asked about; nothing was changed: $(cause "$WORK/read.err")"
  [ "$k" = AWS ] || die "the cluster ${CLUSTER} exists and its storage key is not AWS's own (managed by: ${k}); nothing was changed"
  if [ "$w" = 0 ]; then
    [ "$(found writer)" = "$(wanted writer)" ] || die "the writer ${WRITER} exists and is not as this setup makes it; nothing was changed: $(found writer)"
  fi
  if [ "$u" = 0 ]; then
    [ "$p" = 0 ] || die "the cluster ${CLUSTER} was used in production and its admin parameter is missing: its master's phrase is not set anew by this script; nothing was changed"
  fi
fi
echo "### the security group (${GROUP}) ###"
if [ "$g" = 1 ]; then
  # EC2 takes only a-zA-Z0-9. _-:/()#,@[]+=&;{}!$* in a group's description (its own words, 2026-11-18): no apostrophe
  aws ec2 create-security-group --group-name "$GROUP" --vpc-id "$VPC" \
    --description "TestRobin Aurora: PostgreSQL from the app tasks only" >/dev/null || die "the security group could not be created"
  [ "$(state_of group_state)" = 0 ] || die "the security group was created and cannot be read back"
  echo "created"
else
  echo "present"
fi
GROUP_ID=$(group_id); need "$GROUP_ID" "the security group has no id"
if [ "$(found group)" = no-rule ]; then
  aws ec2 authorize-security-group-ingress --group-id "$GROUP_ID" --protocol tcp --port "$PORT" --source-group "$TASK_GROUP" >/dev/null \
    || die "the rule could not be added"
  [ "$(state_of group_state)" = 0 ] || die "the security group cannot be read back"
fi
# A rule this setup did not make is never removed by it: the setup stops, and a person looks.
[ "$(found group)" = "$(wanted group)" ] || die "the security group ${GROUP} admits something else than port ${PORT} from ${TASK_GROUP}: $(found group)"
echo "admits port ${PORT} from the app's task security group (${TASK_GROUP}) and from nothing else: read back"

echo "### the cluster (${CLUSTER}) ###"
new_phrase() { python3 -I -c 'import secrets; print(secrets.token_urlsafe(33))' >"$WORK/phrase"; }
if [ "$c" = 1 ]; then
  [ "$p" = 1 ] || die "the parameter ${ADMIN_PARAM} exists while the cluster does not: it belongs to something else; nothing was created"
  new_phrase
  python3 -I - "$WORK/phrase" >"$WORK/create.json" <<PY
import json, sys
print(json.dumps({
    "DBClusterIdentifier": "${CLUSTER}", "Engine": "${ENGINE}", "EngineVersion": "${VERSION}",
    "MasterUsername": "${ADMIN}", "MasterUserPassword": open(sys.argv[1]).read().strip(),
    "DBSubnetGroupName": "${SUBNETS}", "VpcSecurityGroupIds": ["${GROUP_ID}"], "Port": ${PORT},
    "StorageEncrypted": True, "BackupRetentionPeriod": ${BACKUP_DAYS}, "DeletionProtection": True,
    "DBClusterParameterGroupName": "${FAMILY_GROUP}",
    "ServerlessV2ScalingConfiguration": {"MinCapacity": ${MIN_ACU}, "MaxCapacity": ${MAX_ACU}, "SecondsUntilAutoPause": ${PAUSE_S}},
    "Tags": [{"Key": "project", "Value": "${PROJECT}"}],
}))
PY
  aws rds create-db-cluster --cli-input-json "file://${WORK}/create.json" >/dev/null || die "the cluster could not be created"
  rm -f "$WORK/create.json"
  echo "created; waiting until it is available"
  aws rds wait db-cluster-available --db-cluster-identifier "$CLUSTER" || die "the cluster did not become available"
  [ "$(state_of cluster_state)" = 0 ] || die "the cluster was created and cannot be read back"
else
  echo "present"
  if [ "$p" = 1 ]; then   # an earlier run made the cluster and did not get as far as the parameter: its phrase is lost
    new_phrase
    python3 -I - "$WORK/phrase" >"$WORK/modify.json" <<PY
import json, sys
print(json.dumps({"DBClusterIdentifier": "${CLUSTER}", "MasterUserPassword": open(sys.argv[1]).read().strip(), "ApplyImmediately": True}))
PY
    aws rds modify-db-cluster --cli-input-json "file://${WORK}/modify.json" >/dev/null || die "the master's phrase could not be set anew"
    rm -f "$WORK/modify.json"
    echo "the admin parameter was missing: the master's phrase was set anew"
  fi
fi
ENDPOINT=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("Endpoint") or "")' "$WORK/cluster.json")
need "$ENDPOINT" "the cluster has no writer endpoint"
if [ -f "$WORK/phrase" ]; then
  python3 -I - "$WORK/phrase" >"$WORK/param.json" <<PY
import json, sys
phrase = open(sys.argv[1]).read().strip()
print(json.dumps({"Name": "${ADMIN_PARAM}", "Type": "SecureString", "Overwrite": True,
                  "Value": "postgresql://${ADMIN}:" + phrase + "@${ENDPOINT}:${PORT}/postgres"}))
PY
  aws ssm put-parameter --cli-input-json "file://${WORK}/param.json" >/dev/null \
    || die "the admin parameter could not be written; run this again: it sets the master's phrase anew and writes it"
  rm -f "$WORK/param.json" "$WORK/phrase"
  echo "the master's connection string is in ${ADMIN_PARAM} (written, never printed)"
fi
[ "$(state_of param_state)" = 0 ] && [ "$(found param)" = "$(wanted param)" ] || die "the admin parameter is not a SecureString"
# Its value is not read back by this script. When this run wrote it, it holds this cluster's endpoint and the phrase this
# run set. A parameter found from an earlier run is taken as that run left it; the next change's task proves it connects.

echo "### the writer (${WRITER}) ###"
if [ "$w" = 1 ]; then
  aws rds create-db-instance --db-instance-identifier "$WRITER" --db-cluster-identifier "$CLUSTER" --engine "$ENGINE" \
    --db-instance-class db.serverless --no-publicly-accessible --tags "Key=project,Value=${PROJECT}" >/dev/null \
    || die "the writer could not be created"
  echo "created; waiting until it is available (about ten minutes)"
  aws rds wait db-instance-available --db-instance-identifier "$WRITER" || die "the writer did not become available"
  [ "$(state_of writer_state)" = 0 ] || die "the writer was created and cannot be read back"
else
  echo "present"
fi
aws rds wait db-instance-available --db-instance-identifier "$WRITER" || die "the writer is not available"
[ "$(state_of writer_state)" = 0 ] || die "the writer cannot be read back"
[ "$(found writer)" = "$(wanted writer)" ] || die "the writer is not as this setup makes it: $(found writer)"

echo "### read back ###"
[ "$(state_of cluster_state)" = 0 ] || die "the cluster cannot be read back"
[ "$(found cluster)" = "$(wanted cluster)" ] || die "the cluster is not as this setup makes it: $(found cluster) (wanted: $(wanted cluster))"
k=$(key_manager) || die "the storage key could not be asked about: $(cause "$WORK/read.err")"
[ "$k" = AWS ] || die "the cluster's storage is not encrypted with AWS's own key for RDS (the key is managed by: ${k})"
out=$(outside) || die "what stands in the way of pausing could not be read: $(cause "$WORK/read.err")"
[ "$out" = none ] || die "something would keep the cluster from pausing: ${out}"
echo "the cluster: available on port ${PORT}, ${ENGINE} ${VERSION}, encrypted with AWS's own key, its parameter group applied on the writer (in-sync), ${BACKUP_DAYS} days of backups, deletion protection on, ${MIN_ACU} to ${MAX_ACU} capacity units, pausing after ${PAUSE_S} s, one serverless writer that is not publicly reachable, the default parameter group: each read back"
echo "nothing in the way of pausing: no proxy in front of it, no integration reading from it, no global database: each list read"
echo "The app is unchanged and nothing points at this cluster. Next: the application's role and its database inside it (plan section 14), then the rehearsal."
