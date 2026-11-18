"""REQ-594 phase 2 step 5, the database plan's step 2: deploy/aws/setup-database.sh makes the cluster that sleeps.

The script runs as itself against a stand-in aws that records every call, keeps what exists in a state file and
answers a missing thing the way the real services were seen to answer on 2026-11-18 (read-only probes of the
account): DBClusterNotFoundFault from DescribeDBClusters, DBInstanceNotFound from DescribeDBInstances,
ParameterNotFound from GetParameter, an empty list for a security group looked up by name, for proxies, integrations
and global databases. A failed read is a refusal whose message carries those very words.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "setup-database.sh"
ACCOUNT = "123456789012"
ARN = f"arn:aws:rds:us-east-2:{ACCOUNT}:cluster:testrobin"
PARAM = "/testrobin/DATABASE_ADMIN_URL"

_FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"
def env(name): return os.environ.get(name, "")
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(a) + "\n")
P = os.path.join(D, "state.json")
state = json.load(open(P)) if os.path.exists(P) else {}
def save(): json.dump(state, open(P, "w"))
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def fail(code, op, text):   # as the CLI: nothing on stdout, a blank line, then the error
    sys.stderr.write(f"\naws: [ERROR]: An error occurred ({code}) when calling the {op} operation: {text}\n"); sys.exit(254)
def doc(): return json.load(open(arg("--cli-input-json")[len("file://"):]))
assert os.environ.get("AWS_DEFAULT_REGION") == "us-east-2", "every call is made in the project's region"
if cmd in env("FAKE_READ_FAIL").split(","):
    fail("AccessDenied", "Some", "denied: DBClusterNotFoundFault DBInstanceNotFound ParameterNotFound not found")
if cmd in env("FAKE_WRITE_FAIL").split(","):
    fail("ThrottlingException", "Some", "Rate exceeded")
if cmd == "sts get-caller-identity": print(ACCT)
elif cmd == "rds describe-db-subnet-groups": print("vpc-1")
elif cmd == "ecs describe-services": print(env("FAKE_TASK_GROUPS") or "sg-task")
elif cmd == "ec2 describe-security-groups":
    assert "Name=group-name,Values=testrobin-aurora-sg" in a and "Name=vpc-id,Values=vpc-1" in a, a
    print(json.dumps([state["group"]] if "group" in state else []))
elif cmd == "ec2 create-security-group":
    assert arg("--vpc-id") == "vpc-1" and arg("--group-name") == "testrobin-aurora-sg", a
    import re   # as EC2 answered the first live run on 2026-11-18: a description outside this set is refused
    if not re.fullmatch(r"[a-zA-Z0-9. _\-:/()#,@\[\]+=&;{}!$*]{0,255}", arg("--description") or ""):
        fail("InvalidParameterValue", "CreateSecurityGroup", "Invalid security group description. Valid descriptions are strings less than 256 characters from the following set:  a-zA-Z0-9. _-:/()#,@[]+=&;{}!$*")
    state["group"] = {"GroupId": "sg-new", "IpPermissions": []}; save()
elif cmd == "ec2 authorize-security-group-ingress":
    assert arg("--group-id") == "sg-new" and arg("--protocol") == "tcp", a
    state["group"]["IpPermissions"].append({"IpProtocol": "tcp", "FromPort": int(arg("--port")), "ToPort": int(arg("--port")),
                                            "UserIdGroupPairs": [{"GroupId": arg("--source-group")}], "IpRanges": []}); save()
elif cmd == "ec2 delete-security-group": del state["group"]; save()
elif cmd == "rds describe-db-clusters":
    if "cluster" not in state: fail("DBClusterNotFoundFault", "DescribeDBClusters", "DBCluster testrobin not found.")
    print(json.dumps(state["cluster"]))
elif cmd == "rds create-db-cluster":
    d = doc(); state["phrases"] = state.get("phrases", []) + [d.pop("MasterUserPassword")]
    state["cluster"] = {
        "Engine": d["Engine"], "EngineVersion": d["EngineVersion"], "StorageEncrypted": d["StorageEncrypted"],
        "BackupRetentionPeriod": d["BackupRetentionPeriod"], "DeletionProtection": d["DeletionProtection"] and not env("FAKE_NO_PROTECTION"),
        "ServerlessV2ScalingConfiguration": d["ServerlessV2ScalingConfiguration"],
        "VpcSecurityGroups": [{"VpcSecurityGroupId": g, "Status": "active"} for g in d["VpcSecurityGroupIds"]],
        "DBSubnetGroup": d["DBSubnetGroupName"], "DBClusterParameterGroup": d["DBClusterParameterGroupName"],
        "MasterUsername": d["MasterUsername"], "DBClusterMembers": [], "Endpoint": "testrobin.cluster-abc.us-east-2.rds.amazonaws.com",
        "Port": int(env("FAKE_PORT") or d["Port"]), "DBClusterIdentifier": d["DBClusterIdentifier"], "Status": "available",
        "KmsKeyId": "arn:aws:kms:us-east-2:123456789012:key/1111"}
    state["created"] = d; save()
elif cmd == "rds modify-db-cluster":
    if "--cli-input-json" in a: state["phrases"] = state.get("phrases", []) + [doc()["MasterUserPassword"]]
    if "--no-deletion-protection" in a: state["cluster"]["DeletionProtection"] = False
    save()
elif cmd == "rds delete-db-cluster":
    assert not state["cluster"]["DeletionProtection"] and "--skip-final-snapshot" in a, a
    del state["cluster"]; save()
elif cmd == "rds describe-db-instances":
    if "writer" not in state: fail("DBInstanceNotFound", "DescribeDBInstances", "DBInstance testrobin-1 not found.")
    print(json.dumps(state["writer"]))
elif cmd == "rds create-db-instance":
    assert "--no-publicly-accessible" in a and arg("--db-cluster-identifier") == "testrobin", a
    state["writer"] = {"DBInstanceClass": env("FAKE_CLASS") or arg("--db-instance-class"), "DBClusterIdentifier": "testrobin",
                       "PubliclyAccessible": False, "Engine": arg("--engine"), "EngineVersion": state["cluster"]["EngineVersion"],
                       "DBInstanceStatus": env("FAKE_WRITER_STATUS") or "available"}
    state["cluster"]["DBClusterMembers"] = [{"DBInstanceIdentifier": arg("--db-instance-identifier"), "IsClusterWriter": True,
                                             "DBClusterParameterGroupStatus": env("FAKE_PARAM_STATUS") or "in-sync"}]; save()
elif cmd == "rds delete-db-instance": del state["writer"]; state.get("cluster", {})["DBClusterMembers"] = []; save()
elif cmd == "rds wait": pass
elif cmd == "ssm get-parameter":
    assert "--with-decryption" not in a, "the parameter's value is never read"
    key = {"/testrobin/DATABASE_ADMIN_URL": "param", "/testrobin/DATABASE_URL_NEXT": "next"}[arg("--name")]
    if key == "next" and env("FAKE_NEXT_UNREADABLE"): fail("AccessDeniedException", "GetParameter", "not authorized")
    if key not in state: fail("ParameterNotFound", "GetParameter", "")
    print(state[key]["Type"])
elif cmd == "ssm put-parameter": state["param"] = doc(); save()
elif cmd == "ssm delete-parameter": del state[{"/testrobin/DATABASE_ADMIN_URL": "param", "/testrobin/DATABASE_URL_NEXT": "next"}[arg("--name")]]; save()
elif cmd == "kms describe-key":
    assert arg("--key-id") == "arn:aws:kms:us-east-2:123456789012:key/1111", a
    print(env("FAKE_KEY_MANAGER") or "AWS")
elif cmd == "rds describe-db-proxies": print(env("FAKE_PROXIES"))
elif cmd == "rds describe-db-proxy-targets": print(env("FAKE_PROXY_TARGETS"))
elif cmd == "rds describe-integrations":
    assert "SourceArn=='arn:aws:rds:us-east-2:123456789012:cluster:testrobin'" in arg("--query"), a
    print(env("FAKE_INTEGRATIONS"))
elif cmd == "rds describe-global-clusters": print(env("FAKE_GLOBALS"))
elif cmd == "rds list-tags-for-resource": print("\t".join(state.get("tags", ["project"])))
else:
    sys.stderr.write(f"fake aws: unexpected call {a}\n"); sys.exit(97)
'''


@pytest.fixture
def aws(tmp_path):
    fake = tmp_path / "bin"; fake.mkdir()
    (fake / "aws").write_text(_FAKE_AWS); (fake / "aws").chmod(0o755)

    class Aws:
        dir = tmp_path

        def run(self, *args, **env):
            full = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path), **env}
            return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=full, timeout=60)

        @property
        def state(self):
            p = tmp_path / "state.json"
            return json.loads(p.read_text()) if p.exists() else {}

        def set(self, **changes):
            s = self.state; s.update(changes); (tmp_path / "state.json").write_text(json.dumps(s))

        def calls(self, *prefix):
            p = tmp_path / "calls.jsonl"
            rows = [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []
            return [c for c in rows if c[:len(prefix)] == list(prefix)]

        def forget(self):
            (tmp_path / "calls.jsonl").unlink(missing_ok=True)
    return Aws()


def test_from_nothing_it_makes_the_group_the_cluster_the_parameter_and_the_writer(aws):
    r = aws.run()
    assert r.returncode == 0, r.stderr
    s = aws.state
    assert s["group"]["IpPermissions"] == [{"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432,
                                            "UserIdGroupPairs": [{"GroupId": "sg-task"}], "IpRanges": []}]
    made = s["created"]
    assert (made["Engine"], made["EngineVersion"], made["MasterUsername"]) == ("aurora-postgresql", "16.13", "testrobin_admin")
    assert made["StorageEncrypted"] is True and made["DeletionProtection"] is True and made["BackupRetentionPeriod"] == 7
    assert made["ServerlessV2ScalingConfiguration"] == {"MinCapacity": 0, "MaxCapacity": 2, "SecondsUntilAutoPause": 600}
    assert made["VpcSecurityGroupIds"] == ["sg-new"] and made["DBSubnetGroupName"] == "testrobin-subnets"
    assert made["DBClusterParameterGroupName"] == "default.aurora-postgresql16" and "DatabaseName" not in made
    assert s["writer"]["DBInstanceClass"] == "db.serverless" and s["writer"]["PubliclyAccessible"] is False
    assert "each read back" in r.stdout and "nothing points at this cluster" in r.stdout


def test_the_masters_phrase_goes_only_into_the_cluster_and_the_parameter(aws):
    r = aws.run()
    assert r.returncode == 0, r.stderr
    s = aws.state
    (phrase,) = s["phrases"]
    assert len(phrase) >= 40
    assert s["param"] == {"Name": PARAM, "Type": "SecureString", "Overwrite": True,
                          "Value": f"postgresql://testrobin_admin:{phrase}@testrobin.cluster-abc.us-east-2.rds.amazonaws.com:5432/postgres"}
    assert phrase not in r.stdout + r.stderr
    assert not any(phrase in word for call in aws.calls() for word in call)      # never on a command line
    assert not [p for p in aws.dir.rglob("*") if p.is_file() and p.name not in ("state.json", "aws") and phrase in p.read_text()]


def test_a_second_run_creates_nothing_and_changes_nothing(aws):
    assert aws.run().returncode == 0
    before = aws.state
    aws.forget()
    r = aws.run()
    assert r.returncode == 0, r.stderr
    assert aws.state == before
    made = [c for c in aws.calls() if c[1].split("-")[0] in ("create", "put", "modify", "authorize", "delete")]
    assert made == []


def test_status_tells_missing_as_set_up_and_not_as_set_up_apart(aws):
    r = aws.run("--status")
    assert r.returncode == 0 and r.stdout.count("missing") == 4
    assert aws.calls("rds", "create-db-cluster") == [] and "group" not in aws.state     # it only reads
    assert aws.run().returncode == 0
    r = aws.run("--status")
    assert r.stdout.count("as set up") == 6 and "NOT" not in r.stdout and "missing" not in r.stdout   # five parts and the key
    s = aws.state; s["cluster"]["BackupRetentionPeriod"] = 1; aws.set(**s)
    r = aws.run("--status")
    assert "cluster:        NOT as set up (" in r.stdout and "backup-days=1" in r.stdout


@pytest.mark.parametrize("read", ["rds describe-db-clusters", "rds describe-db-instances", "ssm get-parameter",
                                  "ec2 describe-security-groups", "rds describe-db-proxies"])
def test_a_read_that_fails_is_unreadable_never_missing(aws, read):
    assert aws.run().returncode == 0
    r = aws.run("--status", FAKE_READ_FAIL=read)
    assert "unreadable" in r.stdout and "missing" not in r.stdout
    aws.forget()
    r = aws.run(FAKE_READ_FAIL=read)                                       # and the setup stops instead of creating
    assert r.returncode != 0 and not [c for c in aws.calls() if c[1].startswith(("create", "put", "modify"))]


def test_a_group_that_admits_anything_else_stops_the_setup_before_the_cluster(aws):
    aws.set(group={"GroupId": "sg-new", "IpPermissions": [
        {"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "UserIdGroupPairs": [{"GroupId": "sg-task"}], "IpRanges": []},
        {"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "UserIdGroupPairs": [], "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]})
    r = aws.run()
    assert r.returncode != 0 and "admits something else" in r.stderr and "cluster" not in aws.state
    assert aws.calls("ec2", "revoke-security-group-ingress") == []          # a rule it did not make is not its to remove


def test_an_app_service_with_two_security_groups_is_refused(aws):
    r = aws.run(FAKE_TASK_GROUPS="sg-task\tsg-other")
    assert r.returncode != 0 and "more than one security group" in r.stderr and aws.state == {}


def test_a_cluster_without_its_parameter_gets_a_new_phrase_and_the_parameter(aws):
    r = aws.run(FAKE_WRITE_FAIL="ssm put-parameter")
    assert r.returncode != 0 and "run this again" in r.stderr and "param" not in aws.state and "writer" not in aws.state
    r = aws.run()
    assert r.returncode == 0, r.stderr
    first, second = aws.state["phrases"]
    assert first != second and f":{second}@" in aws.state["param"]["Value"] and first not in aws.state["param"]["Value"]
    assert len(aws.calls("rds", "create-db-cluster")) == 1                  # the cluster was not made twice


def test_a_parameter_without_a_cluster_is_someone_elses_and_nothing_is_created(aws):
    aws.set(param={"Name": PARAM, "Type": "SecureString", "Value": "x"})
    r = aws.run()
    assert r.returncode != 0 and "belongs to something else" in r.stderr and "cluster" not in aws.state
    assert aws.state["param"]["Value"] == "x"


def test_a_cluster_that_is_not_as_set_up_fails_the_read_back(aws):
    r = aws.run(FAKE_NO_PROTECTION="1")
    assert r.returncode != 0 and "deletion-protection=False" in r.stderr


def test_a_writer_that_is_not_serverless_fails(aws):
    r = aws.run(FAKE_CLASS="db.t4g.medium")
    assert r.returncode != 0 and "class=db.t4g.medium" in r.stderr


@pytest.mark.parametrize("env, word", [
    ({"FAKE_PROXIES": "edge", "FAKE_PROXY_TARGETS": "testrobin"}, "proxy:edge"),
    ({"FAKE_PROXIES": "edge", "FAKE_PROXY_TARGETS": "testrobin-1"}, "proxy:edge"),
    ({"FAKE_INTEGRATIONS": "to-warehouse"}, "integration:to-warehouse"),
    ({"FAKE_GLOBALS": "world"}, "global-database:world"),
])
def test_whatever_would_keep_it_from_pausing_fails_the_setup_and_shows_in_status(aws, env, word):
    r = aws.run(**env)
    assert r.returncode != 0 and "would keep the cluster from pausing" in r.stderr and word in r.stderr
    assert f"NOT as set up ({word})" in aws.run("--status", **env).stdout


def test_a_proxy_of_something_else_is_not_in_the_way(aws):
    r = aws.run(FAKE_PROXIES="other", FAKE_PROXY_TARGETS="another-database")
    assert r.returncode == 0, r.stderr


def test_remove_takes_away_what_was_never_used_and_only_that(aws):
    assert aws.run().returncode == 0
    aws.forget()
    r = aws.run("--remove")
    assert r.returncode == 0, r.stderr
    left = aws.state
    assert not any(k in left for k in ("cluster", "writer", "param", "group"))
    order = [c[1] for c in aws.calls() if c[1].startswith("delete")]
    assert order == ["delete-db-instance", "delete-db-cluster", "delete-parameter", "delete-security-group"]
    assert aws.run("--remove").returncode == 0                              # again, with nothing there


def test_remove_takes_the_roles_parameter_with_the_cluster_and_never_calls_an_unreadable_one_gone(aws):
    """Plan section 15: the string setup-database-role.sh stored names a role that goes with the cluster."""
    assert aws.run().returncode == 0
    aws.set(next={"Type": "SecureString"})
    aws.forget()
    r = aws.run("--remove", FAKE_NEXT_UNREADABLE="1")
    assert r.returncode == 1 and "the next connection string's state is unknown; it was not removed" in r.stderr
    assert "next" in aws.state
    r = aws.run("--remove")
    assert r.returncode == 0 and "removed: the parameter /testrobin/DATABASE_URL_NEXT" in r.stdout and "next" not in aws.state
    assert aws.run().returncode == 0 and "next" not in aws.state           # the setup itself never makes it


@pytest.mark.parametrize("how", ["tagged", "unreadable"])
def test_remove_refuses_a_cluster_used_in_production_or_whose_tags_cannot_be_read(aws, how):
    assert aws.run().returncode == 0
    if how == "tagged":
        aws.set(tags=["project", "testrobin:used-in-production"])
    before = aws.state
    aws.forget()
    r = aws.run("--remove", **({"FAKE_READ_FAIL": "rds list-tags-for-resource"} if how == "unreadable" else {}))
    assert r.returncode != 0 and aws.state == before
    assert not [c for c in aws.calls() if c[1].startswith(("delete", "modify"))]
    assert ("used in production" in r.stderr) if how == "tagged" else ("could not be read" in r.stderr)


def test_the_makefile_runs_it_and_passes_arguments():
    text = (ROOT / "Makefile").read_text()
    assert "setup-database:\n\tbash deploy/aws/setup-database.sh $(ARGS)\n" in text


@pytest.mark.parametrize("args", [["--nope"], ["--status", "--remove"]])
def test_an_unknown_or_extra_argument_is_refused_before_anything_is_asked(aws, args):
    r = aws.run(*args)
    assert r.returncode != 0 and aws.calls() == []


# --- more cases -----------------------------------------------------------------------------------
CHANGES = ("create", "put", "modify", "authorize", "delete")


def a_cluster(aws, **changes):
    """A cluster as this setup makes it before its writer, with its group, and no admin parameter."""
    assert aws.run(FAKE_WRITE_FAIL="ssm put-parameter").returncode != 0
    s = aws.state
    s["cluster"].update(changes)
    aws.set(**s)
    aws.forget()
    return dict(aws.state)


@pytest.mark.parametrize("what, env, word", [
    ({"MasterUsername": "another_admin"}, {}, "not as this setup makes it"),
    ({"DeletionProtection": False}, {}, "not as this setup makes it"),
    ({"Port": 5433}, {}, "not as this setup makes it"),
    ({}, {"FAKE_READ_FAIL": "rds list-tags-for-resource"}, "tags could not be read"),
])
def test_a_cluster_that_is_not_plainly_this_setups_own_keeps_its_masters_phrase(aws, what, env, word):
    before = a_cluster(aws, **what)
    r = aws.run(**env)
    assert r.returncode != 0 and word in r.stderr and "nothing was" in r.stderr
    assert aws.state == before and not [c for c in aws.calls() if c[1].startswith(CHANGES)]


def test_a_cluster_used_in_production_never_gets_a_new_phrase(aws):
    before = a_cluster(aws)
    aws.set(tags=["project", "testrobin:used-in-production"])
    before["tags"] = ["project", "testrobin:used-in-production"]
    r = aws.run()
    assert r.returncode != 0 and "used in production" in r.stderr
    assert aws.state == before and not [c for c in aws.calls() if c[1].startswith(CHANGES)]


def test_a_cluster_without_its_group_is_not_this_setups(aws):
    before = a_cluster(aws)
    s = aws.state; del s["group"]; (aws.dir / "state.json").write_text(json.dumps(s))
    r = aws.run()
    assert r.returncode != 0 and "not this setup's cluster" in r.stderr and "group" not in aws.state
    assert not [c for c in aws.calls() if c[1].startswith(CHANGES)]


def test_the_plain_unfinished_run_is_still_finished(aws):   # the control
    a_cluster(aws)
    r = aws.run()
    assert r.returncode == 0, r.stderr
    assert len(aws.state["phrases"]) == 2 and "writer" in aws.state


@pytest.mark.parametrize("env, word", [
    ({"FAKE_PORT": "5433"}, "port=5433"),
    ({"FAKE_PARAM_STATUS": "pending-reboot"}, "testrobin-1:writer:pending-reboot"),
    ({"FAKE_WRITER_STATUS": "deleting"}, "status=deleting"),
    ({"FAKE_KEY_MANAGER": "CUSTOMER"}, "managed by: CUSTOMER"),
])
def test_what_is_wanted_and_not_yet_so_is_never_read_back_as_set_up(aws, env, word):
    r = aws.run(**env)
    assert r.returncode != 0 and word in r.stderr and "each read back" not in r.stdout
    status = aws.run("--status", **env).stdout
    assert "NOT as set up" in status and status.count("as set up") - status.count("NOT as set up") < 6
    r = aws.run(**env)                                                   # and a second run does not pass it either
    assert r.returncode != 0 and "each read back" not in r.stdout


def test_a_storage_key_that_cannot_be_asked_about_fails_and_reads_unreadable(aws):
    r = aws.run(FAKE_READ_FAIL="kms describe-key")
    assert r.returncode != 0 and "could not be asked about" in r.stderr
    assert "storage key:    unreadable" in aws.run("--status", FAKE_READ_FAIL="kms describe-key").stdout


@pytest.mark.parametrize("read", ["rds describe-db-clusters", "rds describe-db-instances", "ssm get-parameter", "ec2 describe-security-groups"])
def test_from_nothing_a_read_that_fails_leaves_nothing_behind(aws, read):   # the partial setup, reproduced
    r = aws.run(FAKE_READ_FAIL=read)
    assert r.returncode != 0 and "nothing was created or changed" in r.stderr
    assert aws.state == {} and not [c for c in aws.calls() if c[1].startswith(CHANGES)]


def test_the_status_says_that_the_parameters_value_is_not_read(aws):
    assert aws.run().returncode == 0
    assert "its value is never read here" in aws.run("--status").stdout
    assert not [c for c in aws.calls("ssm", "get-parameter") if "--with-decryption" in c]


# --- The key and the writer are part of "is this cluster this setup's own" --------
def test_an_existing_cluster_with_a_key_aws_does_not_manage_keeps_its_masters_phrase(aws):
    before = a_cluster(aws)
    r = aws.run(FAKE_KEY_MANAGER="CUSTOMER")
    assert r.returncode != 0 and "managed by: CUSTOMER" in r.stderr and "nothing was changed" in r.stderr
    assert aws.state == before and not [c for c in aws.calls() if c[1].startswith(CHANGES)]


def test_an_existing_cluster_whose_key_cannot_be_asked_about_keeps_its_masters_phrase(aws):
    before = a_cluster(aws)
    r = aws.run(FAKE_READ_FAIL="kms describe-key")
    assert r.returncode != 0 and "nothing was changed" in r.stderr
    assert aws.state == before and not [c for c in aws.calls() if c[1].startswith(CHANGES)]


@pytest.mark.parametrize("what, word", [({"DBInstanceClass": "db.r6g.large"}, "class=db.r6g.large"), ({"PubliclyAccessible": True}, "public=True")])
def test_an_existing_writer_that_is_not_this_setups_keeps_the_masters_phrase(aws, what, word):
    a_cluster(aws)
    s = aws.state
    s["writer"] = {"DBInstanceClass": "db.serverless", "DBClusterIdentifier": "testrobin", "PubliclyAccessible": False,
                   "Engine": "aurora-postgresql", "EngineVersion": "16.13", "DBInstanceStatus": "available", **what}
    s["cluster"]["DBClusterMembers"] = [{"DBInstanceIdentifier": "testrobin-1", "IsClusterWriter": True, "DBClusterParameterGroupStatus": "in-sync"}]
    aws.set(**s)
    before = aws.state
    r = aws.run()
    assert r.returncode != 0 and word in r.stderr and "nothing was changed" in r.stderr
    assert aws.state == before and not [c for c in aws.calls() if c[1].startswith(CHANGES)]


def test_an_unfinished_run_with_its_own_writer_and_no_parameter_is_finished(aws):   # the control
    a_cluster(aws)
    s = aws.state
    s["writer"] = {"DBInstanceClass": "db.serverless", "DBClusterIdentifier": "testrobin", "PubliclyAccessible": False,
                   "Engine": "aurora-postgresql", "EngineVersion": "16.13", "DBInstanceStatus": "available"}
    s["cluster"]["DBClusterMembers"] = [{"DBInstanceIdentifier": "testrobin-1", "IsClusterWriter": True, "DBClusterParameterGroupStatus": "in-sync"}]
    aws.set(**s)
    r = aws.run()
    assert r.returncode == 0, r.stderr
    assert len(aws.state["phrases"]) == 2 and aws.calls("rds", "create-db-instance") == []


def test_the_groups_description_is_one_ec2_accepts(aws):   # the first live run, 2026-11-18: an apostrophe was refused
    assert aws.run().returncode == 0
    (made,) = aws.calls("ec2", "create-security-group")
    description = made[made.index("--description") + 1]
    assert "'" not in description and description == "TestRobin Aurora: PostgreSQL from the app tasks only"
