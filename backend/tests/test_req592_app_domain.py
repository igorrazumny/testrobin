"""REQ-592 criterion 4 (phase 1 of REQ-594): guards for deploy/aws/setup-app-domain.sh.

The real script runs against stand-ins for aws and curl that record every call
(and the contents of every file:// argument), so each test sees exactly which
certificate, listener and DNS changes the script would make. Nothing reaches AWS.
describe-rules answers with realistic AWS JSON, so the script's own rule check runs
over the shapes AWS really returns: host-header conditions with and without the
top-level Values, and condition types that keep their values elsewhere.
"""
import json
import os
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "deploy" / "aws" / "setup-app-domain.sh"
_MAKEFILE = (_ROOT / "Makefile").read_text(encoding="utf-8")

_FAKE_AWS = r"""#!/usr/bin/env bash
printf 'AWS %s\n' "$*" >> "$FAKE_LOG"
for a in "$@"; do
  case "$a" in file://*) { printf 'FILE '; cat "${a#file://}"; printf '\n'; } >> "$FAKE_LOG" ;; esac
done
case "$1 $2" in
  "route53 list-hosted-zones-by-name") echo "/hostedzone/ZTEST" ;;
  "elbv2 describe-load-balancers") printf 'arn:alb\tfake-alb.us-east-2.elb.amazonaws.com\tZALB\n' ;;
  "elbv2 describe-listeners") case "$*" in *'`80`'*) echo "arn:l80" ;; *) echo "arn:l443" ;; esac ;;
  "acm list-certificates") echo "${FAKE_CERT:-None}" ;;
  "acm request-certificate") echo "arn:cert:new" ;;
  "acm describe-certificate")
    case "$*" in
      *ResourceRecord*) printf '_v.app.testrobin.ai.\t_x.acm-validations.aws.\n' ;;
      *) echo "${FAKE_CERT_STATUS:-ISSUED}" ;;
    esac ;;
  "route53 change-resource-record-sets") echo "/change/C1" ;;
  "route53 wait") ;;
  "elbv2 describe-listener-certificates")
    if [ -f "$FAKE_DIR/attached" ]; then echo 1; else echo "${FAKE_ON:-0}"; fi ;;
  "elbv2 add-listener-certificates") touch "$FAKE_DIR/attached" ;;
  "elbv2 describe-rules") cat "$FAKE_RULES" ;;
  "elbv2 create-rule") echo "{}" ;;
  "elbv2 delete-rule") ;;
  "route53 list-resource-record-sets")
    case "$*" in
      *'length('*) echo "${FAKE_RR_COUNT:-2}" ;;
      *) echo '{"Changes":[{"Action":"DELETE","ResourceRecordSet":{"Name":"app.testrobin.ai.","Type":"A"}}]}' ;;
    esac ;;
  *) echo "UNEXPECTED aws $*" >&2; exit 99 ;;
esac
"""

_FAKE_CURL = r"""#!/usr/bin/env bash
printf 'CURL %s\n' "$*" >> "$FAKE_LOG"
case "$*" in
  *"/health"*) [ "${FAKE_HEALTH:-up}" = up ] || exit 6; echo '{"status":"ok","db_mode":true}' ;;
  *"/auth/login"*) printf '%s' "${FAKE_LOGIN:-401}" ;;
  *"http://app.testrobin.ai/"*) printf '%s' "${FAKE_REDIR:-301 https://app.testrobin.ai/}" ;;
  *"https://app.testrobin.ai/"*) printf '%s' "${FAKE_ROOT:-200}" ;;
  *) echo "UNEXPECTED curl $*" >&2; exit 99 ;;
esac
"""


_REDIRECT = {"Type": "redirect", "Order": 1, "RedirectConfig": {
    "Protocol": "HTTPS", "Port": "443", "Host": "#{host}", "Path": "/#{path}",
    "Query": "#{query}", "StatusCode": "HTTP_301"}}
_FORWARD = {"Type": "forward", "Order": 1, "TargetGroupArn": "arn:tg"}


def _host_rule(arn, priority, hosts, action, top_level_values=True):
    """A rule as describe-rules returns it; newer rules may lack the top-level Values."""
    cond = {"Field": "host-header", "HostHeaderConfig": {"Values": hosts}}
    if top_level_values:
        cond["Values"] = hosts
    return {"RuleArn": arn, "Priority": priority, "IsDefault": False,
            "Conditions": [cond], "Actions": [action]}


_DEFAULT = {"RuleArn": "arn:rule:default", "Priority": "default", "IsDefault": True,
            "Conditions": [], "Actions": [_FORWARD]}
_ARCH = _host_rule("arn:rule:arch", "10", ["architecture.testrobin.ai"], _REDIRECT)
_HEADER = {"RuleArn": "arn:rule:hdr", "Priority": "12", "IsDefault": False,
           "Conditions": [{"Field": "http-header",
                           "HttpHeaderConfig": {"HttpHeaderName": "X-Probe", "Values": ["1"]}}],
           "Actions": [{"Type": "fixed-response", "Order": 1,
                        "FixedResponseConfig": {"StatusCode": "204"}}]}
_OWN = _host_rule("arn:rule:app", "11", ["app.testrobin.ai"], _REDIRECT)
_SHARED = _host_rule("arn:rule:shared", "11", ["testrobin.ai", "app.testrobin.ai"], _REDIRECT)
_APP_FORWARD = _host_rule("arn:rule:appfwd", "11", ["app.testrobin.ai"], _FORWARD)

_CHANGES = ("request-certificate", "change-resource-record-sets", "add-listener-certificates",
            "create-rule", "delete-rule")


def _run(tmp_path, *args, rules=None, **fake):
    """Run the script with the stand-ins first on PATH; return (result, call log)."""
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(json.dumps({"Rules": rules or [_DEFAULT, _ARCH]}), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("aws", _FAKE_AWS), ("curl", _FAKE_CURL)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
               FAKE_LOG=str(log), FAKE_DIR=str(tmp_path), FAKE_RULES=str(rules_file),
               SETUP_TRIES="2", SETUP_PAUSE="0")
    env.update(fake)
    result = subprocess.run(["bash", str(_SCRIPT), *args], capture_output=True, text=True,
                            env=env, check=False)
    return result, log.read_text(encoding="utf-8")


_ALIAS_A = ('"Name":"app.testrobin.ai.","Type":"A","AliasTarget":{"HostedZoneId":"ZALB",'
            '"DNSName":"fake-alb.us-east-2.elb.amazonaws.com."')
_ALIAS_AAAA = _ALIAS_A.replace('"Type":"A"', '"Type":"AAAA"')


def test_unknown_argument_stops_before_any_call(tmp_path):
    r, log = _run(tmp_path, "--bogus")
    assert r.returncode != 0
    assert "unknown argument" in r.stderr
    assert log == ""


def test_too_many_arguments_stop_before_any_call(tmp_path):
    r, log = _run(tmp_path, "--remove", "--remove")
    assert r.returncode != 0
    assert log == ""


def test_new_name_gets_certificate_listener_redirect_records_and_is_verified(tmp_path):
    # An unrelated http-header rule keeps its values in HttpHeaderConfig, not in Values.
    r, log = _run(tmp_path, rules=[_DEFAULT, _ARCH, _HEADER])
    assert r.returncode == 0, r.stderr
    assert "AWS acm request-certificate --domain-name app.testrobin.ai --validation-method DNS" in log
    assert ('{"Action":"UPSERT","ResourceRecordSet":{"Name":"_v.app.testrobin.ai.","Type":"CNAME",'
            '"TTL":300,"ResourceRecords":[{"Value":"_x.acm-validations.aws."}]}}') in log
    assert "--hosted-zone-id ZTEST " in log
    assert ("AWS elbv2 add-listener-certificates --listener-arn arn:l443 --region us-east-2 "
            "--certificates CertificateArn=arn:cert:new") in log
    # 10 and 12 are taken, so the new rule takes 11.
    assert "AWS elbv2 create-rule --listener-arn arn:l80 --region us-east-2 --priority 11" in log
    assert '[{"Field":"host-header","Values":["app.testrobin.ai"]}]' in log
    assert '"RedirectConfig":{"Protocol":"HTTPS","Port":"443","StatusCode":"HTTP_301"}' in log
    assert _ALIAS_A in log and _ALIAS_AAAA in log
    # The name is published only after the certificate is on the listener, and it is
    # looked up only once Route 53 serves it (no cached "no such name").
    assert log.index("add-listener-certificates") < log.index(_ALIAS_A)
    wait = "AWS route53 wait resource-record-sets-changed --id /change/C1"
    assert log.index(_ALIAS_A) < log.index(wait) < log.index("CURL ")
    for checked in ("https://app.testrobin.ai/health", "https://app.testrobin.ai/auth/login",
                    "http://app.testrobin.ai/"):
        assert checked in log
    assert "verified" in r.stdout


def test_existing_certificate_is_reused(tmp_path):
    r, log = _run(tmp_path, FAKE_CERT="arn:cert:old")
    assert r.returncode == 0, r.stderr
    assert "request-certificate" not in log
    assert "--certificates CertificateArn=arn:cert:old" in log


def test_certificate_already_on_listener_is_not_added_again(tmp_path):
    r, log = _run(tmp_path, FAKE_CERT="arn:cert:old", FAKE_ON="1")
    assert r.returncode == 0, r.stderr
    assert "add-listener-certificates" not in log


def test_new_rule_skips_priorities_in_use(tmp_path):
    www = _host_rule("arn:rule:www", "11", ["www.testrobin.ai"], _REDIRECT)
    r, log = _run(tmp_path, rules=[_DEFAULT, _ARCH, www])
    assert r.returncode == 0, r.stderr
    assert "--priority 12" in log


def test_own_redirect_rule_is_adopted_not_duplicated(tmp_path):
    r, log = _run(tmp_path, rules=[_DEFAULT, _ARCH, _OWN, _HEADER])
    assert r.returncode == 0, r.stderr
    assert "create-rule" not in log
    assert "already present" in r.stdout


def test_own_rule_without_top_level_values_is_recognized(tmp_path):
    own = _host_rule("arn:rule:app", "11", ["app.testrobin.ai"], _REDIRECT, top_level_values=False)
    r, log = _run(tmp_path, rules=[_DEFAULT, own])
    assert r.returncode == 0, r.stderr
    assert "create-rule" not in log


def test_rule_shared_with_another_host_stops_apply_before_any_change(tmp_path):
    r, log = _run(tmp_path, rules=[_DEFAULT, _ARCH, _SHARED])
    assert r.returncode != 0
    assert "arn:rule:shared" in r.stderr and "nothing was changed" in r.stderr
    for change in _CHANGES:
        assert change not in log


def test_app_redirect_to_another_target_is_not_adopted(tmp_path):
    # Same host, protocol, port and status, but it sends visitors somewhere else.
    elsewhere = dict(_REDIRECT, RedirectConfig=dict(_REDIRECT["RedirectConfig"], Host="example.com"))
    rule = _host_rule("arn:rule:elsewhere", "11", ["app.testrobin.ai"], elsewhere)
    for args in ((), ("--remove",)):
        r, log = _run(tmp_path, *args, rules=[_DEFAULT, rule])
        assert r.returncode != 0
        assert "arn:rule:elsewhere" in r.stderr
        for change in _CHANGES:
            assert change not in log


def test_app_redirect_that_drops_the_path_is_not_adopted(tmp_path):
    to_root = dict(_REDIRECT, RedirectConfig=dict(_REDIRECT["RedirectConfig"], Path="/"))
    rule = _host_rule("arn:rule:root", "11", ["app.testrobin.ai"], to_root)
    r, log = _run(tmp_path, rules=[_DEFAULT, rule])
    assert r.returncode != 0
    assert "arn:rule:root" in r.stderr
    assert "create-rule" not in log


def test_app_rule_with_another_action_stops_apply_before_any_change(tmp_path):
    r, log = _run(tmp_path, rules=[_DEFAULT, _APP_FORWARD])
    assert r.returncode != 0
    assert "arn:rule:appfwd" in r.stderr
    for change in _CHANGES:
        assert change not in log


def test_failed_certificate_stops_before_listener_and_records(tmp_path):
    r, log = _run(tmp_path, FAKE_CERT_STATUS="FAILED")
    assert r.returncode != 0
    assert "certificate status FAILED" in r.stderr
    assert "add-listener-certificates" not in log
    assert _ALIAS_A not in log


def test_unvalidated_certificate_stops_after_the_polls(tmp_path):
    r, log = _run(tmp_path, FAKE_CERT_STATUS="PENDING_VALIDATION")
    assert r.returncode != 0
    assert "still PENDING_VALIDATION" in r.stderr
    assert _ALIAS_A not in log


def test_health_that_never_answers_fails_loudly(tmp_path):
    r, _ = _run(tmp_path, FAKE_HEALTH="down")
    assert r.returncode != 0
    assert "/health did not answer ok" in r.stderr


def test_login_not_refused_by_the_database_fails(tmp_path):
    r, _ = _run(tmp_path, FAKE_LOGIN="500")
    assert r.returncode != 0
    assert "not 401" in r.stderr


def test_start_page_not_200_fails(tmp_path):
    r, _ = _run(tmp_path, FAKE_ROOT="502")
    assert r.returncode != 0
    assert "answered 502, not 200" in r.stderr


def test_plain_http_not_redirected_fails(tmp_path):
    r, _ = _run(tmp_path, FAKE_REDIR="200 ")
    assert r.returncode != 0
    assert "not a redirect to HTTPS" in r.stderr


def test_remove_deletes_the_records_and_the_rule_only(tmp_path):
    r, log = _run(tmp_path, "--remove", rules=[_DEFAULT, _ARCH, _OWN, _HEADER])
    assert r.returncode == 0, r.stderr
    assert '"Action":"DELETE"' in log
    assert "AWS elbv2 delete-rule --rule-arn arn:rule:app" in log
    for absent in ("request-certificate", "add-listener-certificates", "create-rule",
                   '"Action":"UPSERT"', "CURL "):
        assert absent not in log


def test_remove_with_nothing_there_changes_nothing(tmp_path):
    r, log = _run(tmp_path, "--remove", FAKE_RR_COUNT="0", rules=[_DEFAULT, _ARCH, _HEADER])
    assert r.returncode == 0, r.stderr
    assert "change-resource-record-sets" not in log
    assert "delete-rule" not in log


def test_remove_never_deletes_a_rule_shared_with_another_host(tmp_path):
    r, log = _run(tmp_path, "--remove", rules=[_DEFAULT, _ARCH, _SHARED])
    assert r.returncode != 0
    assert "arn:rule:shared" in r.stderr and "nothing was changed" in r.stderr
    # It stops before the DNS change too, so nothing is half removed.
    for change in _CHANGES:
        assert change not in log


def test_makefile_runs_the_script_with_its_argument():
    assert "\nsetup-app-domain:\n\tbash deploy/aws/setup-app-domain.sh $(ARGS)\n" in _MAKEFILE
