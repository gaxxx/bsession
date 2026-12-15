# tests/test_regress.py — skill regression tests: recording, baselines, diffs,
# mutation policy, profile locks, export/import, HTTP routes.
#
# Scripts only use browser-free primitives (form get/dump, wait) so the full
# path (run.sh → bsession shim → lib.cli tracing → state.db) runs without Chrome.
import importlib
import json
import os
import sys
import threading
import urllib.request

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
export BSESSION_FORM="$1"
CITY=$(bsession form get city)
bsession wait 0
bsession form get no_such_key 2>/dev/null || true
python3 -c 'import json,sys; print(json.dumps({"city": sys.argv[1], "fetched_at": sys.argv[2]}))' "$CITY" "$RANDOM"
"""

FORM = 'city = "Seattle"\n'


@pytest.fixture
def rg(tmp_path, monkeypatch):
    monkeypatch.setenv("BSESSION_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BSESSION_TEST_DIR", str(tmp_path / "runs"))
    from lib import state, regress
    importlib.reload(state)
    importlib.reload(regress)
    return regress


def _mk(rg, **kw):
    spec = {"name": "demo", "skill_id": "demo-skill", "script": SCRIPT,
            "form": {"name": "seattle", "content": FORM},
            "compare": {"keys": ["city"]}}
    spec.update(kw)
    return rg.save_test(spec, overwrite=True)


def test_run_records_steps_and_needs_baseline(rg):
    t = _mk(rg)
    assert t["profile"] == "test-demo"
    run = rg.run_test("demo")
    assert run["status"] == "finished" and run["exit_code"] == 0
    assert run["verdict"] == "no_baseline"
    assert [s["cmd"] for s in run["steps"]] == ["form get", "wait", "form get"]
    assert run["steps"][0]["status"] == "ok" and run["steps"][0]["output"].strip() == "Seattle"
    # a tolerated failure (|| true) is still recorded as a failed step
    assert run["steps"][2]["status"] == "fail" and run["steps"][2]["exit_code"] == 2
    assert run["result"]["city"] == "Seattle"


def test_baseline_pass_tolerates_volatile_fields(rg):
    _mk(rg)
    first = rg.run_test("demo")
    rg.promote_baseline("demo")  # latest finished run
    assert rg.get_baseline("demo")["source_run"] == first["id"]
    again = rg.run_test("demo")
    # fetched_at differs between runs ($RANDOM) but is presence-only → pass
    assert again["verdict"] == "pass", again["diffs"]


def test_value_change_and_step_change_fail(rg):
    _mk(rg)
    rg.run_test("demo"); rg.promote_baseline("demo")

    _mk(rg, form={"name": "seattle", "content": 'city = "Austin"\n'})
    r = rg.run_test("demo")
    assert r["verdict"] == "fail"
    assert {"kind": "result_value", "key": "city", "baseline": "Seattle", "actual": "Austin"} in r["diffs"]

    _mk(rg, form={"name": "seattle", "content": 'town = "x"\n'})  # form get city now fails
    r = rg.run_test("demo")
    assert r["verdict"] == "fail"
    kinds = {d["kind"] for d in r["diffs"]}
    assert "exit_code" in kinds and "step" in kinds
    step = next(d for d in r["diffs"] if d["kind"] == "step")
    assert step["seq"] == 1 and step["actual"] == {"cmd": "form get", "status": "fail"}


def test_patterns_and_ignore(rg):
    _mk(rg, compare={"patterns": {"city": "^Sea"}, "ignore": ["fetched_at"]})
    rg.run_test("demo"); rg.promote_baseline("demo")
    assert rg.run_test("demo")["verdict"] == "pass"
    _mk(rg, form={"name": "seattle", "content": 'city = "Boston"\n'},
        compare={"patterns": {"city": "^Sea"}})
    r = rg.run_test("demo")
    assert [d["kind"] for d in r["diffs"]] == ["result_pattern"]


def test_mutation_policy(rg):
    _mk(rg, mutation="mutating")
    with pytest.raises(rg.RegressError) as e:
        rg.run_test("demo")
    assert e.value.status == 403
    assert rg.run_test("demo", allow_mutation=True)["status"] == "finished"
    summary = rg.run_all()
    assert summary["results"][0]["verdict"] == "skipped"


def test_profile_lock_blocks_concurrent_runs(rg):
    _mk(rg)
    run_id = rg.start_run("demo")
    with pytest.raises(rg.RegressError) as e:
        rg.start_run("demo")
    assert e.value.status == 409
    rg.execute_run(run_id)
    rg.execute_run(rg.start_run("demo"))  # lock released


def test_stale_run_recovery(rg):
    _mk(rg)
    run_id = rg.start_run("demo")
    rg.recover_stale_runs()
    assert rg.get_run(run_id)["status"] == "error"
    rg.execute_run(rg.start_run("demo"))


def test_timeout(rg):
    _mk(rg, script="sleep 5\n", timeout=1)
    r = rg.run_test("demo")
    assert r["verdict"] == "error" and r["diffs"][0]["kind"] == "timeout"


def test_export_import_roundtrip(rg, tmp_path, monkeypatch):
    _mk(rg)
    rg.run_test("demo"); rg.promote_baseline("demo")
    bundle = json.loads(json.dumps(rg.export_tests()))
    t = bundle["tests"][0]
    assert t["form"]["content"] == FORM and t["baseline"]["steps"]
    assert "runs" not in t

    # fresh state.db
    monkeypatch.setenv("BSESSION_STATE_DIR", str(tmp_path / "state2"))
    from lib import state
    importlib.reload(state)
    rep = rg.import_tests(bundle)
    assert rep["imported"] == ["demo"]
    assert rg.list_runs("demo") == []
    assert rg.run_test("demo")["verdict"] == "pass"
    assert rg.import_tests(bundle)["skipped"][0]["name"] == "demo"
    assert rg.import_tests(bundle, overwrite=True)["imported"] == ["demo"]


def test_validation(rg):
    for bad in ({"name": "../x", "script": "x"}, {"name": "export", "script": "x"},
                {"name": "ok", "script": ""}, {"name": "ok", "script": "x", "mutation": "maybe"},
                {"name": "ok", "script": "x", "form": {"content": "not = = toml"}},
                {"name": "ok", "script": "x", "compare": {"patterns": {"a": "("}}}):
        with pytest.raises(rg.RegressError):
            rg.save_test(bad)


def test_spec_from_skill_dir(rg, tmp_path):
    sd = tmp_path / "my-skill"
    (sd / "forms").mkdir(parents=True)
    (sd / "run.sh").write_text(SCRIPT)
    (sd / "forms" / "seattle.toml").write_text(FORM)
    t = rg.save_test(rg.spec_from_skill_dir(str(sd), "seattle", name="from-dir"))
    assert t["skill_id"] == "my-skill" and t["form"]["name"] == "seattle"


def test_redaction_and_cmd_name(rg):
    assert rg.redact_argv(["fill", "e1", "hunter2"]) == ["fill", "e1", "<redacted>"]
    assert rg.redact_argv(["type", "e1", "--value-env", "PW"]) == ["type", "e1", "--value-env", "PW"]
    assert rg.redact_argv(["--profile", "p", "fill", "e1", "pw"])[-1] == "<redacted>"
    assert rg.redact_argv(["nav", "https://x"]) == ["nav", "https://x"]
    assert rg.cmd_name(["--profile", "p", "bypass", "cloudflare"]) == "bypass cloudflare"


def test_parse_result_pretty_json(rg):
    assert rg.parse_result('noise\n{\n  "a": 1\n}\n') == {"a": 1}
    assert rg.parse_result('x\n{"a": 2}\ntrailing') == {"a": 2}
    assert rg.parse_result("nothing") is None


def test_http_routes(rg):
    from lib import api, regress_api
    importlib.reload(regress_api)
    importlib.reload(api)
    srv = api.ThreadingHTTPServer(("127.0.0.1", 0), api.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        spec = {"name": "web", "script": SCRIPT, "form": {"name": "seattle", "content": FORM},
                "compare": {"keys": ["city"]}}
        assert call("POST", "/tests", spec)[0] == 201
        assert call("POST", "/tests", spec)[0] == 409
        code, run = call("POST", "/tests/web/run", {"wait": True})
        assert code == 200 and run["verdict"] == "no_baseline"
        assert call("POST", "/tests/web/baseline", {"run_id": run["id"]})[0] == 200
        code, run = call("POST", "/tests/web/run", {})          # async
        assert code == 202 and run["status"] == "running"
        for _ in range(100):
            code, r = call("GET", f"/runs/{run['id']}")
            if r["status"] != "running":
                break
            threading.Event().wait(0.1)
        assert r["verdict"] == "pass" and len(r["steps"]) == 3
        assert call("GET", "/tests")[1]["tests"][0]["last_run"]["verdict"] == "pass"
        assert len(call("GET", "/tests/web/runs")[1]["runs"]) == 2
        bundle = call("GET", "/tests/export")[1]
        assert call("DELETE", "/tests/web")[0] == 200
        assert call("GET", "/tests/web")[0] == 404
        assert call("POST", "/tests/import", {"bundle": bundle})[1]["imported"] == ["web"]
        assert call("GET", "/tests/web")[1]["baseline"] is not None
        assert call("POST", "/tests/run-all", {})[1]["summary"] == {"pass": 1}
        assert call("GET", "/health")[1] == {"status": "ok"}
    finally:
        srv.shutdown()
