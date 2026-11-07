"""REQ-573 (amended 2026-11-07), clauses 1, 6 and 7: the evidence record knows who initiated a run,
what executed it (TestRobin's version, the execution-configuration id, the browser), the script as
run and the application under test; the configuration id resolves in the log, never in the report,
to the model (backend/execution_config.py, backend/evidence.py, backend/headless_driver.py).
"""
import hashlib
import json

from backend import execution_config
from backend.evidence import EvidenceRecord


def test_the_configuration_id_is_a_digest_of_what_decides_an_execution(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "openai")
    monkeypatch.setenv("AGENT_MODEL", "some-model-name")
    monkeypatch.setenv("COMPILE_MODEL", "some-compile-model")
    d = execution_config.describe()
    assert d["agent_model"] == "some-model-name" and d["compile_model"] == "some-compile-model"
    assert set(d) >= {"testrobin_version", "agent_provider", "agent_model", "compile_provider", "compile_model",
                      "agent_system_prompt", "max_step_iters", "screenshot_max_edge", "generate_overview"}
    cid = execution_config.config_id()
    assert len(cid) == 12 and int(cid, 16) >= 0  # a hex digest, nothing of the model in it
    assert cid == execution_config.config_id(d) == hashlib.sha256(
        json.dumps(d, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    monkeypatch.setenv("AGENT_MODEL", "another-model")
    assert execution_config.config_id() != cid  # another model, another configuration
    line = execution_config.startup_line()
    assert line.startswith("REQ-573: execution configuration ") and "another-model" in line
    assert execution_config.config_id() in line


def test_the_record_carries_the_initiator_the_executor_and_the_application():
    rec = EvidenceRecord("run-1", "Buy a backpack", "script", initiated_by="demo@testrobin.ai", mode="headless",
                         config_id="abc123def456", testrobin_version="2026.11.07", script_text="Open https://x\nClick 'Go'",
                         app_name="Practice shop", app_url="https://www.saucedemo.com/")
    rec.browser = "Chromium 141.0, viewport 1280x1024"
    d = rec.to_dict()
    assert d["initiated_by"] == "demo@testrobin.ai" and d["mode"] == "headless"
    assert d["executed_by"] == "TestRobin automation, version 2026.11.07, configuration abc123def456"
    assert d["browser"] == "Chromium 141.0, viewport 1280x1024"
    assert d["config_id"] == "abc123def456" and d["testrobin_version"] == "2026.11.07"
    assert d["script_sha256"] == hashlib.sha256(b"Open https://x\nClick 'Go'").hexdigest()
    assert (d["app_name"], d["app_url"]) == ("Practice shop", "https://www.saucedemo.com/")


def test_an_older_record_says_nothing_it_does_not_know():
    rec = EvidenceRecord("run-2", "Old", "f.csv")
    d = rec.to_dict()
    assert (d["initiated_by"], d["mode"], d["browser"], d["config_id"], d["script_sha256"]) == ("", "", "", "", "")
    assert d["executed_by"] == "TestRobin automation, version dev"


def test_the_headless_driver_names_its_browser():
    from backend.headless_driver import HeadlessDriver
    driver = HeadlessDriver(run_id="r")
    try:
        assert driver.describe() == f"Chromium unknown version, viewport {driver.vw}x{driver.vh}"
        driver._browser = type("B", (), {"version": "141.0.7390.37"})()
        assert driver.describe() == f"Chromium 141.0.7390.37, viewport {driver.vw}x{driver.vh}"
    finally:
        from backend import headless_driver
        headless_driver.RESERVED.discard(driver)
