"""REQ-594 clause 6, step 6 part 3, the disposable half: make edge-fixture (deploy/aws/edge_fixture_run.py), TC-REQ-594-76.

The command is loaded as it is. The aws command is a stand-in for IAM, CloudWatch Logs, Lambda and CloudFront that
keeps what was made, refuses a second thing of the same name as the services do, and answers "does not exist" in the
shapes read live on 2026-12-01 (NoSuchEntity, ResourceNotFoundException, NoSuchDistribution).
"""
import base64
import copy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "123456789012"


def load():
    spec = importlib.util.spec_from_file_location("edge_fixture_run", ROOT / "deploy" / "aws" / "edge_fixture_run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run = load()


def said(code, operation, text="refused"):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: {text}\n"


class Aws:
    def __init__(self):
        self.account = ACCOUNT
        self.roles, self.logs, self.functions, self.urls, self.policies, self.oacs, self.dists = {}, {}, {}, {}, {}, {}, {}
        self.calls, self.fail, self.clock, self.serial, self.late, self.zips, self.configs = [], {}, 0.0, 0, [], {}, {}
        self.assumable_after, self.deploy_looks, self.simulate, self.made_dists = 0, 0, "implicitDeny", 0
        self.foreign = {"role": "testrobin-wake", "oac": "testrobin-wake", "dist": "EXAMPLEDIST001"}
        self.roles["testrobin-wake"] = {"RoleId": "AROAWAKE", "trust": {}, "Description": "wake", "inline": {"testrobin-wake": {}}, "attached": []}
        self.oacs["EXAMPLEOAC0001"] = {"Id": "EXAMPLEOAC0001", "Name": "testrobin-wake", "Description": "wake", "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "lambda"}
        self.dists["EXAMPLEDIST001"] = {"etag": "E1", "status": "Deployed", "looks": 0, "config": {"Comment": "TestRobin app edge (REQ-574 phase A)", "CallerReference": "app", "Enabled": True}}

    def next(self):
        self.serial += 1
        return self.serial

    def land(self):
        """Requests that got no answer and were not applied yet arrive now."""
        late, self.late = self.late, []
        return [self.aws(*args) for args in late]

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail and self.fail[cmd]:
            answer = self.fail[cmd].pop(0)
            if answer == "late":                       # no answer now; the request arrives when land() is called
                if "--zip-file" in args:               # what the request carried is kept: its files are gone by then
                    self.zips[after("--function-name")] = Path(after("--zip-file").removeprefix("fileb://")).read_bytes()
                if cmd == "cloudfront create-distribution":
                    self.configs["create"] = json.loads(Path(after("--distribution-config").removeprefix("file://")).read_text())
                self.late.append(tuple(args))
                self.calls.pop()
                return 1, "", "TimeoutExpired"
            if answer is not None:
                return answer
        ok = lambda body=None: (0, json.dumps(body) if body is not None else "", "")   # noqa: E731
        if cmd == "sts get-caller-identity":
            return ok({"Account": self.account})
        if cmd == "iam get-role":
            role = self.roles.get(after("--role-name"))
            return ok({"Role": {"Arn": f"arn:aws:iam::{ACCOUNT}:role/{after('--role-name')}", "RoleId": role["RoleId"], "Description": role["Description"],
                                "AssumeRolePolicyDocument": role["trust"]}}) if role else said("NoSuchEntity", "GetRole")
        if cmd == "iam create-role":
            if after("--role-name") in self.roles:
                return said("EntityAlreadyExists", "CreateRole")
            self.roles[after("--role-name")] = {"RoleId": f"AROA{self.next():04d}", "trust": json.loads(after("--assume-role-policy-document")),
                                                "Description": after("--description"), "inline": {}, "attached": []}
            return ok({})
        if cmd == "iam put-role-policy":
            self.roles[after("--role-name")]["inline"][after("--policy-name")] = json.loads(after("--policy-document"))
            return ok()
        if cmd == "iam get-role-policy":
            doc = self.roles[after("--role-name")]["inline"].get(after("--policy-name"))
            return ok({"PolicyDocument": doc}) if doc is not None else said("NoSuchEntity", "GetRolePolicy")
        if cmd == "iam list-role-policies":
            return ok({"PolicyNames": sorted(self.roles[after("--role-name")]["inline"])})
        if cmd == "iam list-attached-role-policies":
            return ok({"AttachedPolicies": self.roles[after("--role-name")]["attached"]})
        if cmd == "iam simulate-principal-policy":
            names = args[args.index("--action-names") + 1:args.index("--resource-arns")]
            return ok({"EvaluationResults": [{"EvalActionName": a, "EvalDecision": self.simulate if a == "s3:GetObject" else "implicitDeny"} for a in names]})
        if cmd == "iam delete-role-policy":
            role = self.roles.get(after("--role-name"))
            return (ok() if role and role["inline"].pop(after("--policy-name"), None) is not None else said("NoSuchEntity", "DeleteRolePolicy"))
        if cmd == "iam delete-role":
            return ok() if self.roles.pop(after("--role-name"), None) is not None else said("NoSuchEntity", "DeleteRole")
        if cmd == "logs create-log-group":
            if after("--log-group-name") in self.logs:
                return said("ResourceAlreadyExistsException", "CreateLogGroup")
            self.logs[after("--log-group-name")] = {"logGroupName": after("--log-group-name"), "creationTime": 1796166000000 + self.next()}
            return ok()
        if cmd == "logs put-retention-policy":
            self.logs[after("--log-group-name")]["retentionInDays"] = int(after("--retention-in-days"))
            return ok()
        if cmd == "logs delete-log-group":
            return ok() if self.logs.pop(after("--log-group-name"), None) else said("ResourceNotFoundException", "DeleteLogGroup")
        if cmd == "logs describe-log-groups":
            return ok({"logGroups": [g for name, g in sorted(self.logs.items()) if name.startswith(after("--log-group-name-prefix"))]})
        if cmd == "lambda get-function-configuration":
            f = self.functions.get(after("--function-name"))
            return ok(f) if f else said("ResourceNotFoundException", "GetFunctionConfiguration")
        if cmd == "lambda create-function":
            name = after("--function-name")
            if name in self.functions:
                return said("ResourceConflictException", "CreateFunction")
            if self.assumable_after > 0:
                self.assumable_after -= 1
                return said("InvalidParameterValueException", "CreateFunction", "The role defined for the function cannot be assumed by Lambda.")
            data = self.zips.get(name) or Path(after("--zip-file").removeprefix("fileb://")).read_bytes()
            self.functions[name] = {"FunctionName": name, "FunctionArn": f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:{name}", "State": "Active", "LastUpdateStatus": "Successful",
                                    "CodeSha256": base64.b64encode(hashlib.sha256(data).digest()).decode(), "Role": after("--role"), "Handler": after("--handler"),
                                    "Runtime": after("--runtime"), "Environment": json.loads(after("--environment")), "Timeout": int(after("--timeout")),
                                    "MemorySize": int(after("--memory-size")), "Architectures": [after("--architectures")], "PackageType": "Zip",
                                    "LastModified": f"2026-12-01T22:00:{self.next():02d}.000+0000", "RevisionId": f"rev-{self.next()}",
                                    "TracingConfig": {"Mode": "PassThrough"}, "SnapStart": {"ApplyOn": "None", "OptimizationStatus": "Off"}, "EphemeralStorage": {"Size": 512}}
            return ok(self.functions[name])
        if cmd == "lambda delete-function":
            return ok() if self.functions.pop(after("--function-name"), None) else said("ResourceNotFoundException", "DeleteFunction")
        if cmd == "lambda get-function-url-config":
            name = after("--function-name")
            return ok({"FunctionUrl": f"https://{self.urls[name]}/", "AuthType": "AWS_IAM", "InvokeMode": "BUFFERED"}) if name in self.urls else said("ResourceNotFoundException", "GetFunctionUrlConfig")
        if cmd == "lambda create-function-url-config":
            name = after("--function-name")
            if name in self.urls:
                return said("ResourceConflictException", "CreateFunctionUrlConfig")
            assert after("--auth-type") == "AWS_IAM"
            self.urls[name] = f"u{self.next()}abcdefgh.lambda-url.us-east-2.on.aws"
            return ok({})
        if cmd == "lambda delete-function-url-config":
            return ok() if self.urls.pop(after("--function-name"), None) else said("ResourceNotFoundException", "DeleteFunctionUrlConfig")
        if cmd == "lambda get-policy":
            statements = self.policies.get(after("--function-name"))
            return ok({"Policy": json.dumps({"Version": "2012-10-17", "Statement": list(statements.values())})}) if statements else said("ResourceNotFoundException", "GetPolicy")
        if cmd == "lambda add-permission":
            name, sid = after("--function-name"), after("--statement-id")
            statements = self.policies.setdefault(name, {})
            if sid in statements:
                return said("ResourceConflictException", "AddPermission")
            condition = {"ArnLike": {"AWS:SourceArn": after("--source-arn")}}
            condition.update({"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}} if "--function-url-auth-type" in args else {"Bool": {"lambda:InvokedViaFunctionUrl": "true"}})
            statements[sid] = {"Sid": sid, "Effect": "Allow", "Principal": {"Service": after("--principal")}, "Action": after("--action"),
                               "Resource": self.functions[name]["FunctionArn"], "Condition": condition}
            self.functions[name]["RevisionId"] = f"rev-{self.next()}"      # the service renews the revision when a permission is added
            return ok({})
        if cmd == "lambda remove-permission":
            statements = self.policies.get(after("--function-name"), {})
            return ok() if statements.pop(after("--statement-id"), None) else said("ResourceNotFoundException", "RemovePermission")
        if cmd == "cloudfront list-origin-access-controls":
            assert "--no-paginate" in args
            return ok({"OriginAccessControlList": {"IsTruncated": False, "Quantity": len(self.oacs), "Items": list(self.oacs.values())}})
        if cmd == "cloudfront create-origin-access-control":
            config = json.loads(after("--origin-access-control-config"))
            if any(o["Name"] == config["Name"] for o in self.oacs.values()):
                return said("OriginAccessControlAlreadyExists", "CreateOriginAccessControl")
            ident = f"EOAC{self.next():04d}"
            self.oacs[ident] = {"Id": ident, **config}
            return ok({})
        if cmd == "cloudfront get-origin-access-control":
            return ok({"ETag": "EO1", "OriginAccessControl": self.oacs[after("--id")]}) if after("--id") in self.oacs else said("NoSuchOriginAccessControl", "GetOriginAccessControl")
        if cmd == "cloudfront delete-origin-access-control":
            return ok() if self.oacs.pop(after("--id"), None) else said("NoSuchOriginAccessControl", "DeleteOriginAccessControl")
        if cmd == "cloudfront list-distributions":
            assert "--no-paginate" in args
            return ok({"DistributionList": {"IsTruncated": False, "Items": [{"Id": i, "Comment": d["config"]["Comment"]} for i, d in self.dists.items()]}})
        if cmd == "cloudfront create-distribution":
            config = self.configs.get("create") or json.loads(Path(after("--distribution-config").removeprefix("file://")).read_text())
            if any(d["config"].get("CallerReference") == config["CallerReference"] for d in self.dists.values()):
                return said("DistributionAlreadyExists", "CreateDistribution")     # as AWS documents it for a reused caller reference
            ident = f"EFIX{sum(1 for i in self.dists if i.startswith('EFIX')) + 1 + self.made_dists:08d}"
            self.made_dists += 1
            given = dict(config, ViewerCertificate={"CloudFrontDefaultCertificate": True, "CertificateSource": "cloudfront", "SSLSupportMethod": "vip", "MinimumProtocolVersion": "TLSv1"})
            given["DefaultCacheBehavior"] = json.loads(json.dumps(given["DefaultCacheBehavior"]))
            given["DefaultCacheBehavior"]["AllowedMethods"]["Items"].reverse()         # CloudFront's own order
            self.dists[ident] = {"etag": "E1", "status": "InProgress", "looks": self.deploy_looks, "config": given}
            return ok({"Distribution": {"Id": ident}})
        if cmd == "cloudfront get-distribution":
            d = self.dists.get(after("--id"))
            if not d:
                return said("NoSuchDistribution", "GetDistribution")
            if d["status"] == "InProgress":
                d["looks"] -= 1
                if d["looks"] < 0:
                    d["status"] = "Deployed"
            ident = after("--id")
            return ok({"ETag": d["etag"], "Distribution": {"Id": ident, "Status": d["status"], "ARN": f"arn:aws:cloudfront::{ACCOUNT}:distribution/{ident}",
                                                          "DomainName": f"d{ident.lower()}.cloudfront.net", "DistributionConfig": d["config"]}})
        if cmd == "cloudfront update-distribution":
            d = self.dists[after("--id")]
            if after("--if-match") != d["etag"]:
                return said("PreconditionFailed", "UpdateDistribution")
            given = json.loads(Path(after("--distribution-config").removeprefix("file://")).read_text())
            if given.get("ViewerCertificate") != d["config"].get("ViewerCertificate"):      # as met live on 2026-12-02: an update must carry
                return said("InvalidViewerCertificate", "UpdateDistribution")              # CloudFront's own full form of the certificate block
            d.update(config=json.loads(Path(after("--distribution-config").removeprefix("file://")).read_text()), etag=f"E{int(d['etag'][1:]) + 1}", status="InProgress", looks=self.deploy_looks)
            return ok({})
        if cmd == "cloudfront delete-distribution":
            d = self.dists.get(after("--id"))
            if not d:
                return said("NoSuchDistribution", "DeleteDistribution")
            if d["config"].get("Enabled") or d["status"] != "Deployed":
                return said("DistributionNotDisabled", "DeleteDistribution")
            if after("--if-match") != d["etag"]:
                return said("PreconditionFailed", "DeleteDistribution")
            del self.dists[after("--id")]
            return ok()
        raise AssertionError(f"unexpected call: {args}")

    def mine(self):
        """Everything that is not the account's own, by kind."""
        return {"roles": sorted(r for r in self.roles if r != self.foreign["role"]), "logs": sorted(self.logs), "functions": sorted(self.functions),
                "urls": sorted(self.urls), "policies": sorted(k for k, v in self.policies.items() if v),
                "oacs": sorted(o["Name"] for o in self.oacs.values() if o["Name"] != self.foreign["oac"]),
                "dists": sorted(i for i in self.dists if i != self.foreign["dist"])}

    def changes(self):
        verbs = ("create-", "put-", "delete-", "add-", "remove-", "update-")
        return [c for c in self.calls if c[1].startswith(verbs)]

    def sleep(self, seconds):
        self.clock += seconds


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = Aws()
    monkeypatch.setattr(run.aws_, "aws", w.aws)           # the one function every call of the command goes through
    monkeypatch.setattr(run.time, "sleep", w.sleep)
    monkeypatch.setattr(run.time, "monotonic", lambda: w.clock)
    monkeypatch.setattr(run.time, "time", lambda: 1796166000.0 + w.clock)
    monkeypatch.setattr(run, "STATE", tmp_path / "edge-fixture.json")
    w.state = tmp_path / "edge-fixture.json"
    return w


def go(world, capsys, *argv):
    code = run.main(list(argv))
    return code, capsys.readouterr().out


def record(world):
    return json.loads(world.state.read_text())


def name_of(world):
    return f"testrobin-edge-fixture-{record(world)['run']}"


def dist_of(world):
    (ident,) = world.mine()["dists"]
    return ident


def test_create_makes_one_runs_resources_verified_and_journalled(world, capsys):
    code, out = go(world, capsys, "--create")
    r, name = record(world), name_of(world)
    assert code == 0 and "DONE: run " in out and "as intended and Deployed in one reading" in out and (r["account"], r["region"]) == (ACCOUNT, "us-east-2")
    assert world.mine() == {"roles": [name], "logs": [f"/aws/lambda/{name}"], "functions": [name], "urls": [name], "policies": [name], "oacs": [name], "dists": [dist_of(world)]}
    role = world.roles[name]
    assert list(role["inline"]) == [name] and role["attached"] == [] and role["Description"] == f"REQ-594 edge fixture {r['run']} (disposable)"
    assert role["inline"][name]["Statement"] == [{"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                                                  "Resource": f"arn:aws:logs:us-east-2:{ACCOUNT}:log-group:/aws/lambda/{name}:*"}]
    f = world.functions[name]
    zipped, facts = run.package()
    assert f["CodeSha256"] == base64.b64encode(hashlib.sha256(zipped).digest()).decode() and f["Environment"] == {"Variables": {"FIXTURE_RUN": r["run"]}}
    assert r["resources"]["function"]["package"] == facts and r["resources"]["role"]["id"] == role["RoleId"] and r["resources"]["oac"]["id"].startswith("EOAC")
    config = world.dists[dist_of(world)]["config"]
    assert config["Aliases"] == {"Quantity": 0} and config["WebACLId"] == "" and config["CustomErrorResponses"] == {"Quantity": 0}
    assert config["Origins"]["Items"][0]["DomainName"] == world.urls[name] and config["CacheBehaviors"]["Items"][0]["PathPattern"] == "/_wake/page"
    assert config["DefaultCacheBehavior"]["CachePolicyId"] == run.CACHING_DISABLED and set(world.policies[name]) == {"cloudfront-url", "cloudfront-invoke"}
    # every request is in the record with its outcome, in the order it went out, and none is left unresolved
    ops = r["ops"]
    assert [o["operation"] for o in ops] == ["CreateRole", "PutRolePolicy", "CreateLogGroup", "PutRetentionPolicy", "CreateFunction", "CreateFunctionUrlConfig",
                                           "CreateOriginAccessControl", "CreateDistribution", "AddPermission", "AddPermission"]
    assert all(o["outcome"] == "done" for o in ops) and [o["seq"] for o in ops] == list(range(1, 11)) and run.open_ops(r) == []


def test_a_second_create_sends_nothing(world, capsys):
    go(world, capsys, "--create")
    before, changes = copy.deepcopy(world.mine()), len(world.changes())
    code, out = go(world, capsys, "--create")
    assert code == 0 and world.mine() == before and len(world.changes()) == changes


@pytest.mark.parametrize("stop_at, operation", [("iam create-role", "CreateRole"), ("iam put-role-policy", "PutRolePolicy"), ("lambda create-function", "CreateFunction"),
                                                ("lambda create-function-url-config", "CreateFunctionUrlConfig"), ("cloudfront create-origin-access-control", "CreateOriginAccessControl"),
                                                ("cloudfront create-distribution", "CreateDistribution"), ("lambda add-permission", "AddPermission")])
@pytest.mark.parametrize("how", ["refused", "late"])
def test_create_after_a_refusal_or_an_unanswered_request_at_any_point_finishes_the_same_run(world, capsys, stop_at, operation, how):
    world.fail[stop_at] = [said("AccessDenied", operation) if how == "refused" else "late"]
    code, out = go(world, capsys, "--create")
    assert code == 1 and "NOT DONE" in out
    first = record(world)["run"]
    if how == "late":
        sent = len(world.changes())
        code, out = go(world, capsys, "--create")      # An unanswered request is not sent again
        assert code == 1 and len(world.changes()) == sent and ("it is not sent again" in out or "run this again" in out or "run --status" in out)
        world.land()                                   # the unanswered request arrives after all
    code, out = go(world, capsys, "--create")
    name = f"testrobin-edge-fixture-{first}"
    assert code == 0 and record(world)["run"] == first and world.mine()["functions"] == [name] and len(world.mine()["dists"]) == 1 and world.mine()["oacs"] == [name]
    assert run.open_ops(record(world)) == []


def test_an_unanswered_create_is_never_sent_again_and_only_what_it_made_settles_it(world, capsys):
    """A retry that succeeds says nothing about the earlier request, which can then
    arrive after the removal. So there is no retry."""
    world.fail["iam create-role"] = ["late"]
    assert go(world, capsys, "--create")[0] == 1
    for _ in range(2):
        code, out = go(world, capsys, "--create")
        assert code == 1 and "request 1 (CreateRole" in out and "it is not sent again" in out and "--waive 1" in out
    assert [c for c in world.calls if c[:2] == ["iam", "create-role"]] == [] and len(world.late) == 1 and run.blocking(record(world))
    world.land()
    assert go(world, capsys, "--create")[0] == 0
    (made,) = [o for o in record(world)["ops"] if o["operation"] == "CreateRole"]
    assert made["outcome"] == "unknown" and made["settled"].startswith("found") and len([c for c in world.calls if c[:2] == ["iam", "create-role"]]) == 1
    assert go(world, capsys, "--remove")[0] == 0 and world.late == [] and world.mine()["roles"] == []


def test_a_request_that_never_arrives_can_only_be_waived_and_a_waiver_resolves_nothing(world, capsys):
    """Its note on the attestation: elapsed time proves nothing. A waiver is an operator's accepted risk, kept as one."""
    world.fail["lambda create-function"] = ["late"]
    go(world, capsys, "--create")
    world.late.clear()                                 # it never arrives
    (seq,) = [str(o["seq"]) for o in run.blocking(record(world))]
    assert go(world, capsys, "--create")[0] == 1 and len([c for c in world.calls if c[:2] == ["lambda", "create-function"]]) == 0
    code, out = go(world, capsys, "--waive", seq)
    assert code == 1 and "a waiver is taken 900 s after it at the earliest (that time proves nothing" in out
    world.clock += 901
    code, out = go(world, capsys, "--waive", seq)
    assert code == 0 and "recorded as WAIVED, not resolved: it can still arrive" in out and go(world, capsys, "--waive", seq)[0] == 1
    code, out = go(world, capsys, "--create")
    r = record(world)
    assert code == 0 and [o["outcome"] for o in r["ops"] if o["operation"] == "CreateFunction"] == ["unknown", "done"]
    assert [str(o["seq"]) for o in run.open_ops(r)] == [seq] and run.blocking(r) == [] and "settled" not in r["ops"][int(seq) - 1]
    code, out = go(world, capsys, "--status")
    assert f"UNRESOLVED request {seq}: CreateFunction" in out and "WAIVED by the operator" in out
    code, out = go(world, capsys, "--remove")
    assert code == 0 and f"BUT 1 request(s) ({seq}) were WAIVED by an operator and are NOT resolved" in out and record(world)["waived_unresolved"] == [int(seq)]


def test_beside_a_waived_request_no_reading_settles_a_later_unanswered_one(world, capsys):
    """A waiver lets a second request go out; what is then read can be the effect of
    either, so it settles neither, and the second one blocks until it is answered or waived itself."""
    world.fail["iam create-role"] = ["late"]
    assert go(world, capsys, "--create")[0] == 1
    world.clock += 901
    assert go(world, capsys, "--waive", "1")[0] == 0
    world.fail["iam create-role"] = ["late"]
    assert go(world, capsys, "--create")[0] == 1 and len(world.late) == 2
    second = record(world)["ops"][-1]["seq"]
    world.aws(*world.late.pop(0))                      # only the WAIVED request arrives: the role is there
    code, out = go(world, capsys, "--create")
    assert code == 1 and "requests of this run are still unresolved" in out and "settled" not in record(world)["ops"][second - 1]
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "NOT REMOVED" in out and f"request {second} (CreateRole" in out and record(world)["removed"] is False
    # the same for deletes
    w2 = Aws()
    run.aws_.aws = w2.aws
    world.state.unlink()
    assert go(world, capsys, "--create")[0] == 0
    name = name_of(world)
    w2.fail["iam delete-role"] = ["late"]
    assert go(world, capsys, "--remove")[0] == 1
    first = [o for o in record(world)["ops"] if o["operation"] == "DeleteRole"][-1]["seq"]
    world.clock += 901
    assert go(world, capsys, "--waive", str(first))[0] == 0
    w2.fail["iam delete-role"] = ["late"]
    assert go(world, capsys, "--remove")[0] == 1 and len(w2.late) == 2
    second = [o for o in record(world)["ops"] if o["operation"] == "DeleteRole"][-1]["seq"]
    w2.aws(*w2.late.pop(0))                            # the waived delete removes the role
    code, out = go(world, capsys, "--remove")
    assert name not in w2.roles and code == 1 and "NOT REMOVED" in out and f"request {second} (DeleteRole" in out and "settled" not in record(world)["ops"][second - 1]
    world.clock += 901
    assert go(world, capsys, "--waive", str(second))[0] == 0
    code, out = go(world, capsys, "--remove")
    assert code == 0 and f"BUT 2 request(s) ({first}, {second}) were WAIVED" in out


@pytest.mark.parametrize("call, operation, kept", [("lambda create-function", "CreateFunction", ("roles", "logs")), ("iam put-role-policy", "PutRolePolicy", ("roles",))])
def test_what_an_open_create_would_need_is_kept_also_after_its_own_thing_was_taken_away(world, capsys, call, operation, kept):
    """Request A waived, request B unanswered; A lands; --remove takes away
    what A made, and B can still arrive: the role (and for a function its log group) must still be there for it."""
    world.fail[call] = ["late"]
    assert go(world, capsys, "--create")[0] == 1
    first = record(world)["ops"][-1]["seq"]
    world.clock += 901
    assert go(world, capsys, "--waive", str(first))[0] == 0
    world.fail[call] = ["late"]
    assert go(world, capsys, "--create")[0] == 1 and len(world.late) == 2
    second = record(world)["ops"][-1]["seq"]
    world.aws(*world.late.pop(0))                      # the waived one arrives
    go(world, capsys, "--create")
    code, out = go(world, capsys, "--remove")
    assert code == 1 and f"NOT REMOVED: request {second} ({operation}" in out and "which is therefore kept" in out
    assert all(world.mine()[kind] for kind in kept) and record(world)["removed"] is False
    world.land()                                       # B arrives: what it needed was there
    assert go(world, capsys, "--remove")[0] == 1       # still unanswered and unwaived: a reading settles nothing beside a waived one
    world.clock += 901
    assert go(world, capsys, "--waive", str(second))[0] == 0
    code, out = go(world, capsys, "--remove")
    assert code == 0 and f"BUT 2 request(s) ({first}, {second}) were WAIVED" in out and world.mine()["roles"] == [] and world.mine()["functions"] == []


def test_an_unanswered_delete_is_never_sent_again_and_only_its_things_absence_settles_it(world, capsys):
    """A second delete that succeeds leaves the first one free to delete a later role of the same name."""
    go(world, capsys, "--create")
    name = name_of(world)
    world.fail["iam delete-role"] = ["late"]
    assert go(world, capsys, "--remove")[0] == 1
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "(DeleteRole" in out and "what it deletes is still there: it is not sent again" in out and record(world)["removed"] is False
    assert [c for c in world.calls if c[:2] == ["iam", "delete-role"]] == [] and name in world.roles
    world.land()
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "no request of the run is unresolved" in out and world.late == [] and len([c for c in world.calls if c[:2] == ["iam", "delete-role"]]) == 1


def test_an_unanswered_update_is_settled_by_its_reading_or_keeps_the_removal_open(world, capsys):
    """A retention whose answer was lost after it applied is settled by the reading that shows it; one that
    did not apply stays open through --remove, which then does not say REMOVED."""
    real, state = world.aws, {}

    def lost_after_applying(*args):
        if list(args[:2]) == ["logs", "put-retention-policy"] and not state.get("done"):
            state["done"] = True
            real(*args)
            return 1, "", "TimeoutExpired"
        return real(*args)
    run.aws_.aws = lost_after_applying
    assert go(world, capsys, "--create")[0] == 1
    assert go(world, capsys, "--create")[0] == 0 and run.open_ops(record(world)) == [] and len([c for c in world.calls if c[:2] == ["logs", "put-retention-policy"]]) == 1
    assert go(world, capsys, "--remove")[0] == 0
    w2 = Aws()
    run.aws_.aws = w2.aws
    world.state.unlink()
    w2.fail["logs put-retention-policy"] = [(1, "", "TimeoutExpired")]       # unanswered, and it did not apply
    assert go(world, capsys, "--create")[0] == 1
    code, out = go(world, capsys, "--create")
    assert code == 1 and "(PutRetentionPolicy" in out and "it is not sent again" in out and len([c for c in w2.calls if c[:2] == ["logs", "put-retention-policy"]]) == 1
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "NOT REMOVED" in out and "(PutRetentionPolicy" in out and record(world)["removed"] is False
    assert w2.mine() == {"roles": [], "logs": [], "functions": [], "urls": [], "policies": [], "oacs": [], "dists": []}      # what was there is gone all the same


def test_an_unanswered_create_of_the_distribution_keeps_everything_it_would_depend_on(world, capsys):
    """The removal's last warning came after the function and the access control were deleted."""
    world.fail["cloudfront create-distribution"] = ["late"]
    assert go(world, capsys, "--create")[0] == 1
    before, sent = copy.deepcopy(world.mine()), len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "NOT REMOVED: request" in out and "(CreateDistribution" in out and "nothing it would depend on was taken away" in out
    assert world.mine() == before and len(world.changes()) == sent and before["functions"] and before["oacs"]
    world.land()
    assert go(world, capsys, "--remove")[0] == 0 and world.mine()["dists"] == [] and world.mine()["functions"] == []


def test_a_refused_create_is_no_evidence_of_ownership(world, capsys, monkeypatch):
    """After AccessDenied a role of the expected look under the run's name was adopted and written to."""
    monkeypatch.setattr(run.secrets, "token_hex", lambda n: "0a0b0c0d")
    name = "testrobin-edge-fixture-0a0b0c0d"
    world.fail["iam create-role"] = [said("AccessDenied", "CreateRole")]
    assert go(world, capsys, "--create")[0] == 1
    world.roles[name] = {"RoleId": "AROALOOKALIKE", "trust": run.TRUST, "Description": "REQ-594 edge fixture 0a0b0c0d (disposable)", "inline": {}, "attached": []}
    before = copy.deepcopy(world.roles[name])
    code, out = go(world, capsys, "--create")
    assert code == 1 and "holds no request that made it" in out and world.roles[name] == before and not [c for c in world.calls if c[1] == "put-role-policy"]
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "is not the one this run made" in out and name in world.roles


def test_already_exists_is_a_refusal_and_not_a_way_to_adopt_what_appeared_meanwhile(world, capsys, monkeypatch):
    """A role that somebody makes between this run's reading and its create: the create is refused, and the role, though
    it looks like the run's, is not written to now or later."""
    monkeypatch.setattr(run.secrets, "token_hex", lambda n: "0a0b0c0d")
    name, real = "testrobin-edge-fixture-0a0b0c0d", world.aws

    def raced(*args):
        if list(args[:2]) == ["iam", "create-role"]:
            world.roles[name] = {"RoleId": "AROARACED", "trust": run.TRUST, "Description": "REQ-594 edge fixture 0a0b0c0d (disposable)", "inline": {}, "attached": []}
            return said("EntityAlreadyExists", "CreateRole")
        return real(*args)
    run.aws_.aws = raced
    code, out = go(world, capsys, "--create")
    assert code == 1 and "CreateRole was refused (EntityAlreadyExists)" in out
    code, out = go(world, capsys, "--create")
    assert code == 1 and "holds no request that made it" in out and world.roles[name]["inline"] == {} and not [c for c in world.calls if c[1] == "put-role-policy"]


@pytest.mark.parametrize("stop_at, operation, plant, why", [
    ("lambda create-function-url-config", "CreateFunctionUrlConfig", lambda w, n: w.urls.update({n: "uforeign.lambda-url.us-east-2.on.aws"}), "has a URL and this run's record holds no request that made it"),
    ("lambda add-permission", "AddPermission", lambda w, n: w.policies.setdefault(n, {}).update({"cloudfront-url": {"Sid": "cloudfront-url", "Effect": "Allow"}}), "no request of this run made: cloudfront-url"),
])
def test_a_url_or_a_right_on_the_runs_function_that_no_request_of_the_run_made_is_foreign(world, capsys, stop_at, operation, plant, why):
    """Owning the function does not prove who made what is attached to it."""
    world.fail[stop_at] = [said("AccessDenied", operation)]
    assert go(world, capsys, "--create")[0] == 1
    plant(world, name_of(world))
    sent = len(world.changes())
    code, out = go(world, capsys, "--create")
    assert code == 1 and why in out and len(world.changes()) == sent


@pytest.mark.parametrize("plant, why", [
    (lambda w, n: w.roles.update({n: {"RoleId": "AROAFOREIGN", "trust": run.TRUST, "Description": "somebody's", "inline": {}, "attached": []}}), "a role named"),
    (lambda w, n: w.logs.update({f"/aws/lambda/{n}": {"logGroupName": f"/aws/lambda/{n}", "creationTime": 1}}), "a log group named"),
    (lambda w, n: w.oacs.update({"EOACX": {"Id": "EOACX", "Name": n, "Description": "x", "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "lambda"}}), "an origin access control named"),
    (lambda w, n: w.functions.update({n: {"FunctionName": n, "FunctionArn": f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:{n}", "State": "Active", "LastUpdateStatus": "Successful"}}), "a function named"),
    (lambda w, n: w.dists.update({"EFOREIGN": {"etag": "E1", "status": "Deployed", "looks": 0, "config": {"Comment": "REQ-594 edge fixture 0a0b0c0d (disposable)", "CallerReference": "edge-fixture-0a0b0c0d", "Enabled": True}}}), "the distribution EFOREIGN carries this run's comment"),
])
def test_a_thing_found_under_the_runs_name_without_the_runs_request_is_foreign_and_untouched(world, capsys, monkeypatch, plant, why):
    """A name in the record is a plan, not ownership."""
    monkeypatch.setattr(run.secrets, "token_hex", lambda n: "0a0b0c0d")
    name = "testrobin-edge-fixture-0a0b0c0d"
    plant(world, name)
    planted = {"a role named": lambda: world.roles.get(name), "a log group named": lambda: world.logs.get(f"/aws/lambda/{name}"),
               "an origin access control named": lambda: [o for o in world.oacs.values() if o["Name"] == name],
               "a function named": lambda: world.functions.get(name), "the distribution EFOREIGN carries this run's comment": lambda: world.dists.get("EFOREIGN")}[why]
    before = copy.deepcopy(planted())
    code, out = go(world, capsys, "--create")
    assert code == 1 and why in out and "holds no request that made it" in out and planted() == before       # the foreign thing is as it was
    made_after = [c[1] for c in world.changes()]
    assert {"a role named": not made_after, "a log group named": "put-retention-policy" not in made_after and "create-function" not in made_after,
            "an origin access control named": "create-distribution" not in made_after,
            "a function named": "create-function" not in made_after and "create-function-url-config" not in made_after,
            "the distribution EFOREIGN carries this run's comment": "create-distribution" not in made_after and "add-permission" not in made_after}[why]


@pytest.mark.parametrize("bend, why", [
    (lambda w, n: w.roles[n]["inline"][n]["Statement"].append({"Effect": "Allow", "Action": "*", "Resource": "*"}), "the role's policy is not the one this run writes"),
    (lambda w, n: w.roles[n]["inline"].update(other={}), "the role holds a policy this run did not put there"),
    (lambda w, n: w.roles[n]["attached"].append({"PolicyName": "AdministratorAccess"}), "the role holds a policy this run did not put there"),
    (lambda w, n: w.roles[n].update(RoleId="AROAOTHER"), "the role under the run's name is not the one this run made"),
    (lambda w, n: w.functions[n].update(CodeSha256="other"), "the function is not the one this run packaged and made (CodeSha256)"),
    (lambda w, n: w.functions[n].update(Layers=[{"Arn": "arn:aws:lambda:us-east-2:1:layer:x:1"}]), "the function is not the one this run packaged and made (Layers)"),
    (lambda w, n: w.functions[n].update(VpcConfig={"VpcId": "vpc-1"}), "(VpcConfig)"),
    (lambda w, n: w.functions[n].update(Environment={"Variables": {"FIXTURE_RUN": record(w)["run"], "EXTRA": "1"}}), "(Environment)"),
    (lambda w, n: w.functions[n].update(Timeout=900), "(Timeout)"),
    (lambda w, n: w.policies[n].update({"extra": {"Sid": "extra", "Effect": "Allow"}}), "a statement this run did not make: extra"),
    (lambda w, n: w.policies[n]["cloudfront-url"]["Condition"]["ArnLike"].update({"AWS:SourceArn": "arn:aws:cloudfront::123456789012:distribution/EXAMPLEDIST001"}), "not exactly the distribution's two rights"),
    (lambda w, n: w.dists[dist_of(w)]["config"].update(WebACLId="arn:aws:wafv2:x"), "config.WebACLId"),
    (lambda w, n: w.dists[dist_of(w)]["config"]["Aliases"].update(Quantity=1, Items=["app.testrobin.ai"]), "config.Aliases"),
    (lambda w, n: w.dists[dist_of(w)]["config"]["DefaultCacheBehavior"].update(CachePolicyId="another"), "config.DefaultCacheBehavior.CachePolicyId"),
    (lambda w, n: w.dists[dist_of(w)]["config"]["DefaultCacheBehavior"].update(ResponseHeadersPolicyId="67f7725c"), "config.DefaultCacheBehavior.ResponseHeadersPolicyId (not in the intent)"),
    (lambda w, n: w.dists[dist_of(w)]["config"].update(ContinuousDeploymentPolicyId="cdp-1"), "config.ContinuousDeploymentPolicyId"),
    (lambda w, n: w.dists[dist_of(w)]["config"]["Origins"]["Items"][0]["OriginShield"].update(Enabled=True, OriginShieldRegion="us-east-2"), "config.Origins.Items[0].OriginShield"),
    (lambda w, n: w.oacs[record(w)["resources"]["oac"]["id"]].update(SigningBehavior="never"), "the origin access control is not there after its create, or is not the one"),
])
def test_what_does_not_read_exactly_as_made_is_refused_and_never_repaired(world, capsys, bend, why):
    """Active extras are differences, and nothing is written onto a thing that was not verified."""
    go(world, capsys, "--create")
    bend(world, name_of(world))
    changes = len(world.changes())
    code, out = go(world, capsys, "--create")
    assert code == 1 and why in out and len(world.changes()) == changes       # not one request went out


def test_the_final_reading_must_be_as_intended_and_deployed_at_once(world, capsys):
    """Deployed in one reading and the configuration in a later one is not 'as intended and Deployed'."""
    world.deploy_looks = 2
    real, state = world.aws, {"n": 0}

    def changed_at_the_end(*args):
        if list(args[:2]) == ["cloudfront", "get-distribution"]:
            state["n"] += 1
            if state["n"] == 3:                        # the reading that would say Deployed: somebody changed it meanwhile
                d = world.dists[dist_of(world)]
                d["config"]["Comment"], d["etag"], d["status"], d["looks"] = "changed", "E9", "InProgress", 5
        return real(*args)
    run.aws_.aws = changed_at_the_end
    code, out = go(world, capsys, "--create")
    assert code == 1 and "is not the one intended: config.Comment" in out and "DONE: run" not in out and "created" not in record(world)


def test_a_role_that_allows_more_than_its_log_stops_everything_before_the_function(world, capsys):
    world.simulate = "allowed"
    code, out = go(world, capsys, "--create")
    assert code == 1 and "the role is NOT limited to its own log: ['s3:GetObject']" in out and world.mine()["functions"] == [] and world.mine()["dists"] == []


def test_a_role_that_cannot_be_assumed_yet_is_waited_for_and_each_try_is_its_own_request(world, capsys):
    world.assumable_after = 3
    code, out = go(world, capsys, "--create")
    tries = [o for o in record(world)["ops"] if o["operation"] == "CreateFunction"]
    assert code == 0 and world.clock >= 15 and [o["outcome"] for o in tries] == ["refused"] * 3 + ["done"]


def test_a_record_of_another_account_changes_nothing(world, capsys):
    """Regression case."""
    world.fail["lambda create-function"] = [said("AccessDenied", "CreateFunction")]
    go(world, capsys, "--create")
    world.account, changes = "111111111111", len(world.changes())
    for argv in (["--create"], ["--remove"]):
        code, out = go(world, capsys, *argv)
        assert code == 1 and f"is of account {ACCOUNT}" in out and "this caller is 111111111111" in out and len(world.changes()) == changes


def test_remove_takes_everything_away_by_dependency_and_a_removed_record_authorises_nothing_more(world, capsys):
    go(world, capsys, "--create")
    name, world.deploy_looks, changes = name_of(world), 2, len(world.changes())
    code, out = go(world, capsys, "--remove")
    order = [c[1] for c in world.changes()[changes:]]
    assert code == 0 and "REMOVED: run " in out and all(v == [] for v in world.mine().values()) and record(world)["removed"] is True
    assert order == ["update-distribution", "delete-distribution", "remove-permission", "remove-permission", "delete-function-url-config", "delete-function",
                     "delete-log-group", "delete-role-policy", "delete-role", "delete-origin-access-control"]
    assert "testrobin-wake" in world.roles and "EXAMPLEDIST001" in world.dists and "EXAMPLEOAC0001" in world.oacs
    # a new role of the old name appears afterwards; a second --remove sends nothing at all
    world.roles[name] = {"RoleId": "AROANEW", "trust": run.TRUST, "Description": "somebody's new role", "inline": {name: {}}, "attached": []}
    calls = len(world.calls)
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "authorises nothing more and nothing is sent" in out and len(world.calls) == calls and name in world.roles
    calls = len(world.calls)
    code, out = go(world, capsys, "--create")
    assert code == 1 and "is of a run that was removed" in out and len(world.changes()) == len([c for c in world.calls[:calls] if c in world.changes()])


def test_another_generation_under_the_runs_name_is_not_deleted(world, capsys):
    go(world, capsys, "--create")
    name = name_of(world)
    world.roles[name]["RoleId"] = "AROAREPLACED"
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "is not the one this run made (another id or description); it is not deleted" in out and name in world.roles
    assert world.mine()["functions"] == [] and world.mine()["dists"] == []      # what was the run's and came before it is gone


@pytest.mark.parametrize("replace, why, kept, untouched", [
    (lambda w, n: w.functions[n].update(CodeSha256="another"), "is not the one this run made (another generation, or one it never verified)", "functions", ("delete-function", "remove-permission", "delete-function-url-config", "delete-log-group", "delete-role")),
    (lambda w, n: w.logs[f"/aws/lambda/{n}"].update(creationTime=-1), "for log is not the one this run made (another generation); it is not deleted", "logs", ("delete-log-group",)),
    (lambda w, n: w.oacs[record(w)["resources"]["oac"]["id"]].update(Description="somebody's"), "for oac is not the one this run made (another generation); it is not deleted", "oacs", ("delete-origin-access-control",)),
])
def test_another_generation_of_the_function_the_log_or_the_access_control_is_not_deleted(world, capsys, replace, why, kept, untouched):
    """The removal's other steps: what is under the run's name now must be the thing the run recorded."""
    go(world, capsys, "--create")
    replace(world, name_of(world))
    before = len(world.changes())
    code, out = go(world, capsys, "--remove")
    sent = [c[1] for c in world.changes()[before:]]
    assert code == 1 and why in out and world.mine()[kept] and not [c for c in sent if c in untouched]


def test_each_step_of_the_removal_waits_for_the_one_before_it(world, capsys):
    """A function that is still there after its delete was answered keeps its log group and its role."""
    go(world, capsys, "--create")
    world.fail["lambda delete-function"] = [(0, "", "")]
    changes = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "the function" in out and "its log group and its role were not touched" in out
    assert not {"delete-log-group", "delete-role-policy", "delete-role"} & {c[1] for c in world.changes()[changes:]} and len(world.mine()["roles"]) == 1
    world.fail["cloudfront delete-distribution"] = [(0, "", "")]
    w2_changes = len(world.changes())
    assert go(world, capsys, "--remove")[0] == 0 and all(v == [] for v in world.mine().values()) and len(world.changes()) > w2_changes


def test_a_distribution_that_is_still_there_keeps_everything_behind_it(world, capsys):
    go(world, capsys, "--create")
    world.fail["cloudfront delete-distribution"] = [(0, "", "")]
    changes = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "not removed: the distribution" in out and "nothing behind it was touched" in out
    assert not {"remove-permission", "delete-function", "delete-role", "delete-origin-access-control"} & {c[1] for c in world.changes()[changes:]}


def test_an_unanswered_create_keeps_the_removal_from_going_on_until_what_it_makes_is_found(world, capsys):
    """CreateRole gets no answer; --remove finds nothing; the request arrives afterwards."""
    world.fail["iam create-role"] = ["late"]
    assert go(world, capsys, "--create")[0] == 1
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "NOT REMOVED" in out and "request 1 (CreateRole" in out and "can still arrive" in out and record(world)["removed"] is False
    code, out = go(world, capsys, "--status")
    assert "UNRESOLVED request 1: CreateRole for role" in out
    world.land()                                       # now it arrives: the role exists
    name = name_of(world)
    assert name in world.roles
    code, out = go(world, capsys, "--remove")          # found, so the request is settled by what it made, and that is taken away
    assert code == 0 and "REMOVED" in out and name not in world.roles


def test_remove_after_an_interrupted_create_takes_away_what_there_is(world, capsys):
    world.fail["cloudfront create-origin-access-control"] = [said("AccessDenied", "CreateOriginAccessControl")]
    assert go(world, capsys, "--create")[0] == 1
    assert go(world, capsys, "--remove")[0] == 0 and all(v == [] for v in world.mine().values())


def test_without_a_record_nothing_is_removed_and_nothing_is_adopted(world, capsys):
    world.roles["testrobin-edge-fixture-deadbeef"] = {"RoleId": "AROAX", "trust": {}, "Description": "x", "inline": {}, "attached": []}
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "nothing is adopted by name" in out and world.calls == [] and "testrobin-edge-fixture-deadbeef" in world.roles


def test_status_writes_nothing_and_shows_every_kind_also_a_distribution_whose_id_was_never_recorded(world, capsys):
    """CreateDistribution applied, its answer lost: the record has no id, and --status still finds it."""
    assert "no run" in go(world, capsys, "--status")[1] and world.changes() == [] and not world.state.exists()
    real = world.aws

    def applied_and_lost(*args):
        answer = real(*args)
        return (1, "", "TimeoutExpired") if list(args[:2]) == ["cloudfront", "create-distribution"] and answer[0] == 0 else answer
    run.aws_.aws = applied_and_lost
    real_find = run.find_distribution
    run.find_distribution = lambda n: None             # ...and the listing does not show it yet during this run
    assert go(world, capsys, "--create")[0] == 1 and "id" not in record(world)["resources"].get("distribution", {})
    run.find_distribution = real_find
    before, changes = world.state.read_text(), len(world.changes())
    code, out = go(world, capsys, "--status")
    assert code == 0 and f"distribution: {dist_of(world)}: " in out and "log group: there" in out and "function URL: there" in out and "role: there" in out
    assert "UNRESOLVED request" in out and "CreateDistribution" in out and world.state.read_text() == before and len(world.changes()) == changes
    run.aws_.aws = world.aws
    assert go(world, capsys, "--create")[0] == 0 and len(world.mine()["dists"]) == 1      # the same one is found and finished, no second one


def test_two_commands_at_once_and_other_arguments(world, capsys):
    import fcntl
    world.state.parent.mkdir(exist_ok=True)
    with open(world.state.with_suffix(".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, out = go(world, capsys, "--create")
    assert code == 1 and "another make edge-fixture is running" in out and world.changes() == []
    for argv in ([], ["--trial"], ["--create", "--remove"], ["--attest"]):
        assert run.main(argv) == 1 and "usage: edge_fixture_run.py" in capsys.readouterr().err
    assert "edge-fixture:\n\tpython3 -I deploy/aws/edge_fixture_run.py $(ARGS)\n" in (ROOT / "Makefile").read_text()
    text = (ROOT / "deploy" / "aws" / "edge_fixture_run.py").read_text()
    assert 'os.environ["AWS_MAX_ATTEMPTS"] = "1"' in text


def test_every_call_goes_through_the_one_function_a_stand_in_replaces(world, capsys, monkeypatch):
    """On 2026-12-01 changes had a path of their own (a subprocess call in this file) that an older stand-in did not
    replace, and ten real roles were made. The file starts no process itself, and with only aws_.aws replaced a whole
    create and remove reach nothing else."""
    text = (ROOT / "deploy" / "aws" / "edge_fixture_run.py").read_text()
    assert "subprocess" not in text and "Popen" not in text and "os.system" not in text
    import subprocess

    def forbidden(*args, **kwargs):
        raise AssertionError(f"a real process was started: {args[0][:3] if args else kwargs}")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    assert go(world, capsys, "--create")[0] == 0 and go(world, capsys, "--status")[0] == 0 and go(world, capsys, "--remove")[0] == 0


def test_a_distribution_that_is_not_as_intended_gets_no_right_on_the_function(world, capsys):
    world.fail["lambda add-permission"] = [said("AccessDenied", "AddPermission")]
    assert go(world, capsys, "--create")[0] == 1                    # everything but the rights is there
    world.dists[dist_of(world)]["config"]["DefaultCacheBehavior"]["ResponseHeadersPolicyId"] = "67f7725c"
    changes = len(world.changes())
    code, out = go(world, capsys, "--create")
    assert code == 1 and "ResponseHeadersPolicyId (not in the intent)" in out and len(world.changes()) == changes and world.policies.get(name_of(world), {}) == {}


def test_a_request_is_in_the_record_before_it_goes_out(world, capsys):
    real, seen = world.aws, []

    def at_the_request(*args):
        if args[1].startswith(("create-", "put-", "add-")):
            last = record(world)["ops"][-1]
            seen.append((last["operation"], last["outcome"], args[1]))
        return real(*args)
    run.aws_.aws = at_the_request
    assert go(world, capsys, "--create")[0] == 0
    assert len(seen) == 10 and all(outcome == "sending" for _, outcome, _ in seen)
    assert [s[0] for s in seen][:3] == ["CreateRole", "PutRolePolicy", "CreateLogGroup"]


def test_a_distribution_with_the_runs_comment_and_another_reference_is_not_the_runs(world, capsys, monkeypatch):
    monkeypatch.setattr(run.secrets, "token_hex", lambda n: "0a0b0c0d")
    world.dists["EOTHER000001"] = {"etag": "E1", "status": "Deployed", "looks": 0,
                                   "config": {"Comment": "REQ-594 edge fixture 0a0b0c0d (disposable)", "CallerReference": "somebody-else", "Enabled": True}}
    code, out = go(world, capsys, "--create")
    assert code == 1 and "carries this run's comment and not its caller reference" in out and world.dists["EOTHER000001"]["config"]["Enabled"] is True
    assert "create-distribution" not in [c[1] for c in world.changes()]
