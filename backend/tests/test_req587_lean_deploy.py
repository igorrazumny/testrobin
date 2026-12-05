"""REQ-587 lean shape: guards for the AWS deploy scripts.

A plain deploy must use the lean shape of REQ-587 as amended by REQ-594
(0.25 vCPU / 2 GB on regular capacity, agent on OpenAI direct while the ColdVault
Platform is stopped; since REQ-594's b2.4 spot capacity is refused), and the task
must run in the load balancer's own availability zones.

The behaviour tests evaluate the real marked blocks of the two scripts, not
copies of them: the "deploy shape" and "capacity providers" blocks of
deploy-fargate.sh (the latter against a stand-in for the aws command) and the
"ALB subnets" block of setup-aws.sh. The rest are static assertions.
"""
import os
import subprocess
from pathlib import Path

_AWS = Path(__file__).resolve().parents[2] / "deploy" / "aws"
_DEPLOY = (_AWS / "deploy-fargate.sh").read_text(encoding="utf-8")
_SETUP = (_AWS / "setup-aws.sh").read_text(encoding="utf-8")

_START = "# --- deploy shape (REQ-587)"
_END = "# --- end deploy shape ---"
_CP_START = "# --- capacity providers (REQ-587) ---"
_CP_END = "# --- end capacity providers ---"
_ALB_START = "# --- ALB subnets (REQ-587) ---"
_ALB_END = "# --- end ALB subnets ---"

_DIE = 'die() { echo "FATAL: $*" >&2; exit 1; }\n'


def _shape(*args, env=None):
    """Run the script's own shape block with the given arguments."""
    block = _DEPLOY[_DEPLOY.index(_START):_DEPLOY.index(_END)]
    prog = _DIE + block + '\necho "$CPU $MEM $BUILD $CAPACITY $AGENT_PROVIDER $AGENT_MODEL"\n'
    clean = {k: v for k, v in os.environ.items() if k not in ("AGENT_PROVIDER", "AGENT_MODEL")}
    clean.update(env or {})
    return subprocess.run(
        ["bash", "-c", prog, "deploy-fargate.sh", *args],
        capture_output=True, text=True, env=clean, check=False,
    )


def _capacity(cluster_providers):
    """Run the script's own capacity-provider block against a stand-in aws.

    The stand-in answers describe-clusters with the given text and records any
    other call on stderr as "CALL: ...", so a test can see whether the cluster
    would have been changed.
    """
    block = _DEPLOY[_DEPLOY.index(_CP_START):_DEPLOY.index(_CP_END)]
    fake = (
        'aws() { if [ "$2" = "describe-clusters" ]; then printf "%s\\n" "$FAKE_CP"; '
        'else echo "CALL: $*" >&2; fi; }\n'
    )
    prog = _DIE + "PROJECT=testrobin; REGION=us-east-2\n" + fake + block + '\necho "REACHED END"\n'
    env = dict(os.environ, FAKE_CP=cluster_providers)
    return subprocess.run(["bash", "-c", prog], capture_output=True, text=True, env=env, check=False)


def _alb_subnets(lines):
    """Run setup-aws.sh's own subnet chooser on "zone<TAB>subnet" lines."""
    block = _SETUP[_SETUP.index(_ALB_START):_SETUP.index(_ALB_END)]
    r = subprocess.run(
        ["bash", "-c", block + "\nalb_subnets\n"],
        input="".join(f"{z}\t{s}\n" for z, s in lines),
        capture_output=True, text=True, check=False,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.split()


# --- deploy shape ---


def test_marked_blocks_are_present():
    for marker in (_START, _END, _CP_START, _CP_END):
        assert marker in _DEPLOY
    for marker in (_ALB_START, _ALB_END):
        assert marker in _SETUP


def test_plain_deploy_uses_the_lean_shape_on_regular_capacity():
    # REQ-594: the app is up only when someone wants it, so the default is
    # regular capacity, not spot.
    r = _shape()
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["256", "2048", "0", "FARGATE", "openai", "gpt-5.4"]


def test_size_arguments_override_the_default():
    assert _shape("1024", "2048").stdout.split()[:2] == ["1024", "2048"]
    assert _shape("512").stdout.split()[:2] == ["512", "2048"]


def test_flags_work_in_any_position():
    r = _shape("--on-demand", "1024", "4096", "--build")
    assert r.stdout.split()[:4] == ["1024", "4096", "1", "FARGATE"]
    assert _shape("--build").stdout.split()[2:4] == ["1", "FARGATE"]
    assert _shape("512", "--image", "sha256:" + "a" * 64, "1024").stdout.split()[:2] == ["512", "1024"]      # --image takes its value


def test_spot_is_refused_and_on_demand_means_the_default():
    # REQ-594 b2.4 (its clause 9): the lifecycle owner starts every later task on the service's capacity, regular only
    assert _shape("--on-demand").stdout.split()[3] == "FARGATE"
    for args in (("--spot",), ("1024", "--spot"), ("--on-demand", "--spot")):
        r = _shape(*args)
        assert r.returncode == 1 and r.stdout == "", r.stdout
        assert "--spot is refused: the service runs on regular capacity (FARGATE)" in r.stderr


def test_unknown_flag_fails_loudly():
    r = _shape("--bogus")
    assert r.returncode == 1
    assert "unknown flag: --bogus" in r.stderr and "(--build | --image sha256:<digest>)" in r.stderr


def test_agent_provider_and_model_are_overridable():
    r = _shape(env={"AGENT_PROVIDER": "platform", "AGENT_MODEL": "anthropic-opus"})
    assert r.stdout.split()[4:] == ["platform", "anthropic-opus"]


def test_a_provider_without_a_model_stops_the_deploy():
    # No default model exists outside openai (REQ-434). Pairing another
    # provider with gpt-5.4 would deploy a model nobody chose.
    for provider in ("redpill", "platform"):
        r = _shape(env={"AGENT_PROVIDER": provider})
        assert r.returncode == 1, r.stdout
        assert f"AGENT_PROVIDER={provider} needs AGENT_MODEL" in r.stderr
        assert r.stdout == ""


def test_a_model_alone_keeps_the_default_provider():
    assert _shape(env={"AGENT_MODEL": "gpt-5.6"}).stdout.split()[4:] == ["openai", "gpt-5.6"]
    assert _shape(env={"AGENT_PROVIDER": "openai"}).stdout.split()[4:] == ["openai", "gpt-5.4"]


def test_task_definition_uses_the_resolved_agent_settings():
    assert '{"name": "AGENT_PROVIDER", "value": "${AGENT_PROVIDER}"}' in _DEPLOY
    assert '{"name": "AGENT_MODEL", "value": "${AGENT_MODEL}"}' in _DEPLOY
    # the stopped platform must not be hardcoded as the agent's provider again
    assert '"value": "platform"' not in _DEPLOY
    assert '"value": "anthropic-opus"' not in _DEPLOY


# --- capacity providers ---


def test_service_runs_on_a_capacity_provider_not_a_fixed_launch_type():
    assert "--launch-type FARGATE" not in _DEPLOY
    # REQ-594 b2.4: the one update goes through the deploy's claim, on FARGATE; no service is created on this path
    assert "aws ecs update-service" not in _DEPLOY and "aws ecs create-service" not in _DEPLOY
    claim = (_AWS / "deploy_claim.py").read_text(encoding="utf-8")
    assert 'capacityProviderStrategy=[{"capacityProvider": CAPACITY, "weight": 1}]' in claim and 'CAPACITY = "FARGATE"' in claim


def test_cluster_with_both_providers_is_left_alone():
    for listing in ("FARGATE\tFARGATE_SPOT", "FARGATE_SPOT\tFARGATE"):
        r = _capacity(listing)
        assert r.returncode == 0, r.stderr
        assert "capacity providers present" in r.stdout and "REACHED END" in r.stdout
        assert "CALL:" not in r.stderr


def test_cluster_with_no_providers_gets_both():
    for listing in ("", "None"):
        r = _capacity(listing)
        assert r.returncode == 0, r.stderr
        assert "capacity providers attached" in r.stdout
        calls = [line for line in r.stderr.splitlines() if line.startswith("CALL:")]
        assert len(calls) == 1
        assert "put-cluster-capacity-providers" in calls[0]
        assert "--capacity-providers FARGATE FARGATE_SPOT" in calls[0]
        assert "capacityProvider=FARGATE,weight=1" in calls[0]


def test_cluster_with_any_other_provider_set_stops_the_deploy():
    # The call replaces the whole set, so a set this script did not expect is
    # never overwritten.
    for listing in ("FARGATE", "FARGATE_SPOT", "FARGATE\tFARGATE_SPOT\tmy-ec2-provider"):
        r = _capacity(listing)
        assert r.returncode == 1, r.stdout
        assert "only attaches FARGATE and FARGATE_SPOT to a cluster that has none" in r.stderr
        assert "CALL:" not in r.stderr
        assert "REACHED END" not in r.stdout


# --- subnets and zones ---


def test_task_subnets_come_from_the_load_balancer():
    # A task in a zone the ALB is not enabled for is unreachable, so the task's
    # subnets are read from the ALB instead of taking every subnet of the VPC.
    assert "LoadBalancers[0].AvailabilityZones[].SubnetId" in _DEPLOY
    assert "describe-subnets" not in _DEPLOY


def test_new_load_balancer_gets_one_subnet_from_each_of_two_zones():
    three_zones = [("us-east-2c", "subnet-c"), ("us-east-2a", "subnet-a"), ("us-east-2b", "subnet-b")]
    assert _alb_subnets(three_zones) == ["subnet-a", "subnet-b"]
    # two subnets share a zone: the choice is by zone, not by position
    shared = [("us-east-2a", "subnet-a1"), ("us-east-2a", "subnet-a2"), ("us-east-2b", "subnet-b1")]
    assert _alb_subnets(shared) == ["subnet-a1", "subnet-b1"]


def test_one_zone_is_not_enough_for_a_load_balancer():
    one_zone = [("us-east-2a", "subnet-a1"), ("us-east-2a", "subnet-a2")]
    assert _alb_subnets(one_zone) == ["subnet-a1"]
    # setup-aws.sh stops unless the chooser returned exactly two
    assert '[ "${#ALB_SUBNET_ARR[@]}" -eq 2 ] || die "an ALB needs subnets in two availability zones' in _SETUP


def test_new_load_balancer_is_created_with_the_chosen_subnets():
    assert '--subnets "${ALB_SUBNET_ARR[@]}"' in _SETUP
    assert "Subnets[].[AvailabilityZone,SubnetId]" in _SETUP
    assert "SUBNET_ARR[@]:0:2" not in _SETUP


# --- make deploy-app ---


def test_make_deploy_app_runs_the_fargate_script_from_a_clean_main_only():
    # GR#18: deploys go through make. `make deploy` is the retired Cloud Run path.
    root = _AWS.parents[1]
    mk = (root / "Makefile").read_text(encoding="utf-8")
    block = mk[mk.index("\ndeploy-app:"):]
    block = block[:block.index("\n\n")]
    assert 'if [ "$$BRANCH" != "main" ]' in block and 'git status --porcelain' in block
    # -n prints the recipe without running any of it
    r = subprocess.run(["make", "-n", "deploy-app", "ARGS=--build --end-runs"], cwd=root,
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().splitlines()[-1] == "bash deploy/aws/deploy-fargate.sh --build --end-runs"
