"""REQ-594 clause 6, the certificate plan's section 5 (the step 2 cert plan): before a
deploy gives the service the TLS pair, the pair is proved in a task of its own.

  prove_tls_pair.py <image>     the image the deploy is about to give the service, by its digest:
                                <account>.dkr.ecr.us-east-2.amazonaws.com/testrobin@sha256:<digest>

One disposable task of that image gets /testrobin/ORIGIN_TLS_PAIR injected by the execution role, exactly as the
app's task would, loads it as the app loads it (backend/serve.py's tls_files: the value parses, and the key belongs
to the first certificate in it) and exits. Only its exit code 0, with its own line saying the pair loaded, is a
proof. This shows with the real value that ECS's injection keeps the PEM whole, which AWS does not document. It is
a proof about the pair stored when this task started: the deploy looks at the pair's metadata before and after it,
and a pair stored later is not proved by it (deploy-fargate.sh states the rule). The task prints no part of the pair.

The task is run by the cutover step's runner (end_legacy_runs.py's run_task), under its rules: the task is known by
its own ARN, what it made in ECS and the logs is removed only when it is seen STOPPED, and a start whose answer was
lost keeps everything (make end-legacy-runs ARGS=--cleanup removes it later). Standard library only.
"""
import importlib.util
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PARAM = "ORIGIN_TLS_PAIR"
PROGRAM = r'''import sys
try:
    from backend import serve
    path = serve.tls_files()
except SystemExit as stop:
    print("PROOF pair: does not load (" + str(stop) + ")")
    print("PROOF done rc=1")
    sys.exit(1)
print("PROOF pair: loaded as the app loads it" if path else "PROOF pair: not given to the task")
print("PROOF done rc=" + ("0" if path else "1"))
sys.exit(0 if path else 1)
'''
LOADED = "PROOF pair: loaded as the app loads it"


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


step = load("end_legacy_runs")


def prove(image, pause=None):
    """0 when a task of this image loaded the injected pair; raises the step's Refused otherwise."""
    more = {} if pause is None else {"pause": pause}
    account = step.must("reading the account", "sts", "get-caller-identity", "--query", "Account", "--output", "text")
    # exactly the app's repository, by digest: a sibling repository, a nested one or a tag is refused, so the pair is
    # injected only into the very image the deploy names for the service
    if not re.fullmatch(re.escape(f"{account}.dkr.ecr.{step.REGION}.amazonaws.com/{step.PROJECT}") + r"@sha256:[0-9a-f]{64}", image):
        raise step.Refused("the image is not the app's repository in this account's registry, named by its digest; no task was started")
    state = {}
    code, lines = step.run_task(account, "tlsproof", image, ["python", "-u", "-c"], PROGRAM, {},
                                {PARAM: f"/{step.PROJECT}/{PARAM}"}, None, state=state, **more)
    if code != 0 or LOADED not in lines or "PROOF done rc=0" not in lines:
        raise step.Refused("the TLS pair is NOT proved: its task did not load it (see the task's lines above); the service "
                           "was not given the pair")
    step.say("PROVED: a task of this image loaded the injected TLS pair as the app loads it"
             + ("" if state.get("settled") else "; something of that task is left, see above"))
    return 0


def main(argv):
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: prove_tls_pair.py <image>", file=sys.stderr)
        return 1
    try:
        return prove(argv[0])
    except step.Refused as refused:
        step.say(f"NOT PROVED: {refused}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
