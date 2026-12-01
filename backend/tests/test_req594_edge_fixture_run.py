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
        self.roles, self.logs, self.functions, self.urls, self.policies, self.oacs, self.dists = {}, set(), {}, {}, {}, {}, {}
        self.calls, self.fail, self.clock = [], {}, 0.0
        self.assumable_after, self.deploy_looks, self.simulate = 0, 0, "implicitDeny"
        self.foreign = {"role": "testrobin-wake", "function": "testrobin-wake", "oac": "testrobin-wake", "dist": "EXAMPLEDIST001"}
        self.oacs["EXAMPLEOAC0001"] = {"Id": "EXAMPLEOAC0001", "Name": "testrobin-wake", "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "lambda"}
        self.dists["EXAMPLEDIST001"] = {"etag": "E1", "status": "Deployed", "looks": 0, "config": {"Comment": "TestRobin app edge (REQ-574 phase A)", "Enabled": True}}

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail and self.fail[cmd]:
            answer = self.fail[cmd].pop(0)
            if answer is not None:
                return answer
        ok = lambda body=None: (0, json.dumps(body) if body is not None else "", "")   # noqa: E731
        if cmd == "sts get-caller-identity":
            return ok({"Account": ACCOUNT})
        if cmd == "iam get-role":
            role = self.roles.get(after("--role-name"))
            return ok({"Role": {"Arn": f"arn:aws:iam::{ACCOUNT}:role/{after('--role-name')}", "AssumeRolePolicyDocument": role["trust"]}}) if role else said("NoSuchEntity", "GetRole")
        if cmd == "iam create-role":
            if after("--role-name") in self.roles:
                return said("EntityAlreadyExists", "CreateRole")
            self.roles[after("--role-name")] = {"trust": json.loads(after("--assume-role-policy-document")), "inline": {}, "attached": []}
            return ok({})
        if cmd == "iam put-role-policy":
            self.roles[after("--role-name")]["inline"][after("--policy-name")] = json.loads(after("--policy-document"))
            return ok()
        if cmd == "iam get-role-policy":
            return ok({"PolicyDocument": self.roles[after("--role-name")]["inline"][after("--policy-name")]})
        if cmd == "iam list-role-policies":
            return ok({"PolicyNames": sorted(self.roles[after("--role-name")]["inline"])})
        if cmd == "iam list-attached-role-policies":
            return ok({"AttachedPolicies": self.roles[after("--role-name")]["attached"]})
        if cmd == "iam simulate-principal-policy":
            names = args[args.index("--action-names") + 1:args.index("--resource-arns")]
            return ok({"EvaluationResults": [{"EvalActionName": a, "EvalDecision": self.simulate if a != "s3:GetObject" or self.simulate == "implicitDeny" else "allowed"} for a in names]})
        if cmd == "iam delete-role-policy":
            role = self.roles.get(after("--role-name"))
            return (ok() if role and role["inline"].pop(after("--policy-name"), None) is not None else said("NoSuchEntity", "DeleteRolePolicy"))
        if cmd == "iam delete-role":
            return ok() if self.roles.pop(after("--role-name"), None) is not None else said("NoSuchEntity", "DeleteRole")
        if cmd == "logs create-log-group":
            if after("--log-group-name") in self.logs:
                return said("ResourceAlreadyExistsException", "CreateLogGroup")
            self.logs.add(after("--log-group-name"))
            return ok()
        if cmd == "logs put-retention-policy":
            return ok()
        if cmd == "logs delete-log-group":
            name = after("--log-group-name")
            return ok() if name in self.logs and not self.logs.discard(name) else said("ResourceNotFoundException", "DeleteLogGroup")
        if cmd == "logs describe-log-groups":
            return ok({"logGroups": [{"logGroupName": g} for g in sorted(self.logs) if g.startswith(after("--log-group-name-prefix"))]})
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
            data = Path(after("--zip-file").removeprefix("fileb://")).read_bytes()
            self.functions[name] = {"FunctionArn": f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:{name}", "State": "Active", "LastUpdateStatus": "Successful",
                                    "CodeSha256": base64.b64encode(hashlib.sha256(data).digest()).decode(), "Role": after("--role"), "Handler": after("--handler"),
                                    "Runtime": after("--runtime"), "Environment": json.loads(after("--environment"))}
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
            self.urls[name] = f"u{len(self.urls) + 1}abcdefgh.lambda-url.us-east-2.on.aws"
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
            ident = f"EOAC{len(self.oacs):04d}"
            self.oacs[ident] = {"Id": ident, **{k: config[k] for k in ("Name", "SigningProtocol", "SigningBehavior", "OriginAccessControlOriginType")}}
            return ok({})
        if cmd == "cloudfront get-origin-access-control":
            return ok({"ETag": "EO1", "OriginAccessControl": self.oacs[after("--id")]}) if after("--id") in self.oacs else said("NoSuchOriginAccessControl", "GetOriginAccessControl")
        if cmd == "cloudfront delete-origin-access-control":
            return ok() if self.oacs.pop(after("--id"), None) else said("NoSuchOriginAccessControl", "DeleteOriginAccessControl")
        if cmd == "cloudfront list-distributions":
            assert "--no-paginate" in args
            return ok({"DistributionList": {"IsTruncated": False, "Items": [{"Id": i, "Comment": d["config"]["Comment"]} for i, d in self.dists.items()]}})
        if cmd == "cloudfront create-distribution":
            config = json.loads(Path(after("--distribution-config").removeprefix("file://")).read_text())
            same = [i for i, d in self.dists.items() if d["config"].get("CallerReference") == config["CallerReference"]]
            ident = same[0] if same else f"EFIX{len(self.dists):08d}"
            if not same:
                self.dists[ident] = {"etag": "E1", "status": "InProgress", "looks": self.deploy_looks, "config": dict(config, ViewerCertificate={"CloudFrontDefaultCertificate": True, "CertificateSource": "cloudfront"})}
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
    monkeypatch.setattr(run.aws_, "aws", w.aws)
    monkeypatch.setattr(run.time, "sleep", w.sleep)
    monkeypatch.setattr(run.time, "monotonic", lambda: w.clock)
    monkeypatch.setattr(run, "STATE", tmp_path / "edge-fixture.json")
    w.state = tmp_path / "edge-fixture.json"
    return w


def go(world, capsys, *argv):
    code = run.main(list(argv))
    return code, capsys.readouterr().out


def record(world):
    return json.loads(world.state.read_text())


def test_create_makes_one_runs_resources_verified_and_in_the_record(world, capsys):
    code, out = go(world, capsys, "--create")
    r = record(world)
    name = f"testrobin-edge-fixture-{r['run']}"
    assert code == 0 and "DONE: run " in out and "proved with IAM's simulator" in out and len(r["run"]) == 8
    assert world.mine() == {"roles": [name], "logs": [f"/aws/lambda/{name}"], "functions": [name], "urls": [name], "policies": [name], "oacs": [name], "dists": ["EFIX00000001"]}
    role = world.roles[name]
    assert list(role["inline"]) == [name] and role["attached"] == []
    assert role["inline"][name]["Statement"] == [{"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                                                  "Resource": f"arn:aws:logs:us-east-2:{ACCOUNT}:log-group:/aws/lambda/{name}:*"}]
    f = world.functions[name]
    zipped, facts = run.package()
    assert f["CodeSha256"] == base64.b64encode(hashlib.sha256(zipped).digest()).decode() and f["Environment"] == {"Variables": {"FIXTURE_RUN": r["run"]}}
    assert f["Handler"] == "fixture.handler" and r["resources"]["function"]["package"] == facts and r["resources"]["function"]["verified"] is True
    config = world.dists["EFIX00000001"]["config"]
    assert config["Aliases"] == {"Quantity": 0} and config["WebACLId"] == "" and config["CustomErrorResponses"] == {"Quantity": 0}
    assert config["Origins"]["Items"][0]["DomainName"] == world.urls[name] and config["Origins"]["Items"][0]["OriginAccessControlId"].startswith("EOAC")
    assert config["CacheBehaviors"]["Items"][0]["PathPattern"] == "/_wake/page" and config["DefaultCacheBehavior"]["CachePolicyId"] == run.CACHING_DISABLED
    assert config["DefaultCacheBehavior"]["AllowedMethods"]["Items"] == ["HEAD", "GET"]
    statements = world.policies[name]
    assert set(statements) == {"cloudfront-url", "cloudfront-invoke"}
    assert all(s["Condition"]["ArnLike"]["AWS:SourceArn"] == f"arn:aws:cloudfront::{ACCOUNT}:distribution/EFIX00000001" for s in statements.values())
    # the record named each resource before the request that made it
    order = [c[1] for c in world.changes()]
    assert order[:2] == ["create-role", "put-role-policy"] and order.index("create-function") < order.index("create-distribution") < order.index("add-permission")


def test_a_second_create_makes_nothing_more(world, capsys):
    go(world, capsys, "--create")
    before, changes = copy.deepcopy(world.mine()), len(world.changes())
    code, out = go(world, capsys, "--create")
    made = [c[1] for c in world.changes()[changes:]]
    assert code == 0 and world.mine() == before and set(made) <= {"put-role-policy", "create-log-group", "put-retention-policy"}


@pytest.mark.parametrize("stop_at", ["iam create-role", "lambda create-function", "lambda create-function-url-config", "cloudfront create-origin-access-control",
                                     "cloudfront create-distribution", "lambda add-permission"])
def test_create_after_an_interruption_at_any_point_finishes_the_same_run(world, capsys, stop_at):
    world.fail[stop_at] = [said("InternalFailure", stop_at.split()[1])]
    code, out = go(world, capsys, "--create")
    assert code == 1 and "NOT DONE" in out
    first = record(world)["run"]
    code, out = go(world, capsys, "--create")
    name = f"testrobin-edge-fixture-{first}"
    assert code == 0 and record(world)["run"] == first and world.mine()["functions"] == [name] and len(world.mine()["dists"]) == 1 and world.mine()["oacs"] == [name]


def test_an_answer_lost_after_the_thing_was_made_is_found_by_its_name(world, capsys):
    real = world.aws

    def lost(*args):
        answer = real(*args)
        if list(args[:2]) in (["lambda", "create-function"], ["cloudfront", "create-distribution"], ["iam", "create-role"]) and not seen.get(args[1]):
            seen[args[1]] = True
            return 1, "", "TimeoutExpired"
        return answer
    seen = {}
    run.aws_.aws = lost
    codes = [go(world, capsys, "--create")[0] for _ in range(4)]
    assert codes[-1] == 0 and len(world.mine()["functions"]) == 1 and len(world.mine()["dists"]) == 1 and len(world.mine()["roles"]) == 1


def test_a_role_that_allows_more_than_its_log_stops_everything_before_the_function(world, capsys):
    world.simulate = "allowed"
    code, out = go(world, capsys, "--create")
    assert code == 1 and "the role is NOT limited to its own log" in out and world.mine()["functions"] == [] and world.mine()["dists"] == []


def test_a_role_that_cannot_be_assumed_yet_is_waited_for(world, capsys):
    world.assumable_after = 3
    code, out = go(world, capsys, "--create")
    assert code == 0 and world.clock >= 15


@pytest.mark.parametrize("bend, why", [
    (lambda w, n: w.functions[n].update(CodeSha256="other"), "the function is not the one this run packaged"),
    (lambda w, n: w.functions[n].update(Environment={"Variables": {"FIXTURE_RUN": "deadbeef"}}), "the function is not the one this run packaged"),
    (lambda w, n: w.policies[n].update({"extra": {"Sid": "extra", "Effect": "Allow"}}), "not exactly the distribution's two rights"),
    (lambda w, n: w.policies[n]["cloudfront-url"]["Condition"]["ArnLike"].update({"AWS:SourceArn": "arn:aws:cloudfront::123456789012:distribution/EXAMPLEDIST001"}), "not exactly the distribution's two rights"),
    (lambda w, n: w.dists["EFIX00000001"]["config"].update(WebACLId="arn:aws:wafv2:x"), "the distribution is not the one intended"),
    (lambda w, n: w.dists["EFIX00000001"]["config"]["Aliases"].update(Quantity=1, Items=["app.testrobin.ai"]), "the distribution is not the one intended"),
    (lambda w, n: w.dists["EFIX00000001"]["config"]["DefaultCacheBehavior"].update(CachePolicyId="another"), "config.DefaultCacheBehavior.CachePolicyId"),
    (lambda w, n: w.roles[n]["attached"].append({"PolicyName": "AdministratorAccess"}), "the role does not read back as made"),
])
def test_what_does_not_read_back_as_made_is_refused_and_never_repaired(world, capsys, bend, why):
    go(world, capsys, "--create")
    name = f"testrobin-edge-fixture-{record(world)['run']}"
    bend(world, name)
    changes = len(world.changes())
    code, out = go(world, capsys, "--create")
    assert code == 1 and why in out
    assert not {"create-function", "update-distribution", "create-distribution", "add-permission", "remove-permission"} & {c[1] for c in world.changes()[changes:]}


def test_cloudfronts_own_order_of_the_method_lists_is_not_a_difference(world, capsys):
    go(world, capsys, "--create")
    config = world.dists["EFIX00000001"]["config"]
    config["DefaultCacheBehavior"]["AllowedMethods"]["Items"].reverse()
    config["DefaultCacheBehavior"]["AllowedMethods"]["CachedMethods"]["Items"].reverse()
    assert go(world, capsys, "--create")[0] == 0


def test_remove_takes_everything_away_by_dependency_and_touches_nothing_else(world, capsys):
    go(world, capsys, "--create")
    world.deploy_looks = 2
    changes = len(world.changes())
    code, out = go(world, capsys, "--remove")
    order = [c[1] for c in world.changes()[changes:]]
    assert code == 0 and "REMOVED: run " in out and all(v == [] for v in world.mine().values()) and record(world)["removed"] is True
    assert order == ["update-distribution", "delete-distribution", "remove-permission", "remove-permission", "delete-function-url-config", "delete-function",
                     "delete-log-group", "delete-role-policy", "delete-role", "delete-origin-access-control"]
    assert "testrobin-wake" in [o["Name"] for o in world.oacs.values()] and "EXAMPLEDIST001" in world.dists      # the account's own are untouched
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "REMOVED" in out and all(v == [] for v in world.mine().values())          # a second remove looks again and finds nothing
    assert "testrobin-wake" in [o["Name"] for o in world.oacs.values()] and "EXAMPLEDIST001" in world.dists
    code, out = go(world, capsys, "--create")
    assert code == 1 and "is of a run that was removed" in out


def test_nothing_behind_the_distribution_goes_while_it_can_still_exist(world, capsys):
    go(world, capsys, "--create")
    world.fail["cloudfront delete-distribution"] = [said("InternalFailure", "DeleteDistribution")]
    changes = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and len(world.mine()["functions"]) == 1 and len(world.mine()["roles"]) == 1
    assert "delete-function" not in [c[1] for c in world.changes()[changes:]]
    assert go(world, capsys, "--remove")[0] == 0 and all(v == [] for v in world.mine().values())


def test_remove_after_an_interrupted_create_takes_away_what_there_is(world, capsys):
    world.fail["cloudfront create-origin-access-control"] = [said("InternalFailure", "CreateOriginAccessControl")]
    assert go(world, capsys, "--create")[0] == 1
    assert go(world, capsys, "--remove")[0] == 0 and all(v == [] for v in world.mine().values())


def test_without_a_record_nothing_is_removed_and_nothing_is_adopted(world, capsys):
    world.roles["testrobin-edge-fixture-deadbeef"] = {"trust": {}, "inline": {}, "attached": []}
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "nothing is adopted by name" in out and world.changes() == [] and "testrobin-edge-fixture-deadbeef" in world.roles


def test_status_writes_nothing(world, capsys):
    assert "no run" in go(world, capsys, "--status")[1] and world.changes() == [] and not world.state.exists()
    go(world, capsys, "--create")
    before, changes = world.state.read_text(), len(world.changes())
    code, out = go(world, capsys, "--status")
    assert code == 0 and "Deployed, enabled True" in out and "function: Active" in out and world.state.read_text() == before and len(world.changes()) == changes


def test_two_commands_at_once_and_other_arguments(world, capsys):
    import fcntl
    world.state.parent.mkdir(exist_ok=True)
    with open(world.state.with_suffix(".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, out = go(world, capsys, "--create")
    assert code == 1 and "another make edge-fixture is running" in out and world.changes() == []
    for argv in ([], ["--trial"], ["--create", "--remove"]):
        assert run.main(argv) == 1 and "usage: edge_fixture_run.py" in capsys.readouterr().err
    assert "edge-fixture:\n\tpython3 -I deploy/aws/edge_fixture_run.py $(ARGS)\n" in (ROOT / "Makefile").read_text()


def test_a_distribution_that_is_still_there_after_its_delete_was_answered_keeps_everything_behind_it(world, capsys):
    go(world, capsys, "--create")
    world.fail["cloudfront delete-distribution"] = [(0, "", "")]          # answered, and CloudFront still shows it
    changes = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "not removed: the distribution EFIX00000001" in out and "nothing behind it was touched" in out
    assert not {"remove-permission", "delete-function", "delete-role", "delete-origin-access-control"} & {c[1] for c in world.changes()[changes:]}
    assert go(world, capsys, "--remove")[0] == 0 and all(v == [] for v in world.mine().values())


def test_two_access_controls_of_the_runs_name_are_not_taken_for_one(world, capsys):
    go(world, capsys, "--create")
    name = f"testrobin-edge-fixture-{record(world)['run']}"
    world.oacs["EOACDUP"] = {"Id": "EOACDUP", "Name": name, "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "lambda"}
    code, out = go(world, capsys, "--create")
    assert code == 1 and "the origin access control did not read as one" in out
