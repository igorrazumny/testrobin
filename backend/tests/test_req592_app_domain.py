"""REQ-592 criterion 4 (phase 1 of REQ-594): guards for deploy/aws/setup-app-domain.sh.

The real script runs against stand-ins for aws and curl that record every call
(and the contents of every file:// argument), so each test sees exactly which
certificate, listener and DNS changes the script would make. Nothing reaches AWS.
"""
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
  "elbv2 describe-listener-certificates")
    if [ -f "$FAKE_DIR/attached" ]; then echo 1; else echo "${FAKE_ON:-0}"; fi ;;
  "elbv2 add-listener-certificates") touch "$FAKE_DIR/attached" ;;
  "elbv2 describe-rules")
    case "$*" in *Priority*) printf '10\tdefault\n' ;; *) echo "${FAKE_RULE:-None}" ;; esac ;;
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


def _run(tmp_path, *args, **fake):
    """Run the script with the stand-ins first on PATH; return (result, call log)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("aws", _FAKE_AWS), ("curl", _FAKE_CURL)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
               FAKE_LOG=str(log), FAKE_DIR=str(tmp_path), SETUP_TRIES="2", SETUP_PAUSE="0")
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
    r, log = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "AWS acm request-certificate --domain-name app.testrobin.ai --validation-method DNS" in log
    assert ('{"Action":"UPSERT","ResourceRecordSet":{"Name":"_v.app.testrobin.ai.","Type":"CNAME",'
            '"TTL":300,"ResourceRecords":[{"Value":"_x.acm-validations.aws."}]}}') in log
    assert "--hosted-zone-id ZTEST " in log
    assert ("AWS elbv2 add-listener-certificates --listener-arn arn:l443 --region us-east-2 "
            "--certificates CertificateArn=arn:cert:new") in log
    # Priority 10 is taken by the architecture redirect, so the new rule takes the next free one.
    assert "AWS elbv2 create-rule --listener-arn arn:l80 --region us-east-2 --priority 11" in log
    assert '[{"Field":"host-header","Values":["app.testrobin.ai"]}]' in log
    assert '"RedirectConfig":{"Protocol":"HTTPS","Port":"443","StatusCode":"HTTP_301"}' in log
    assert _ALIAS_A in log and _ALIAS_AAAA in log
    # The name is published only after the certificate is on the listener.
    assert log.index("add-listener-certificates") < log.index(_ALIAS_A)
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


def test_existing_redirect_rule_is_not_duplicated(tmp_path):
    r, log = _run(tmp_path, FAKE_RULE="arn:rule:app")
    assert r.returncode == 0, r.stderr
    assert "create-rule" not in log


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
    r, log = _run(tmp_path, "--remove", FAKE_RULE="arn:rule:app")
    assert r.returncode == 0, r.stderr
    assert '"Action":"DELETE"' in log
    assert "AWS elbv2 delete-rule --rule-arn arn:rule:app" in log
    for absent in ("request-certificate", "add-listener-certificates", "create-rule",
                   '"Action":"UPSERT"', "CURL "):
        assert absent not in log


def test_remove_with_nothing_there_changes_nothing(tmp_path):
    r, log = _run(tmp_path, "--remove", FAKE_RR_COUNT="0")
    assert r.returncode == 0, r.stderr
    assert "change-resource-record-sets" not in log
    assert "delete-rule" not in log


def test_makefile_runs_the_script_with_its_argument():
    assert "\nsetup-app-domain:\n\tbash deploy/aws/setup-app-domain.sh $(ARGS)\n" in _MAKEFILE
