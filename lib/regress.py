"""Skill regression testing: skill + form.toml as a test case.

A *test* is a self-contained snapshot of what to run:
  name, skill_id, script (run.sh text), form (basename + toml text),
  mutation policy, profile, compare rules, timeout.

Running a test executes the script in a scratch dir laid out like a real
skill (<run_dir>/<skill_id>/run.sh + forms/<basename>.toml) with a `bsession`
shim on PATH. lib.cli sees BSESSION_TEST_RUN and records every primitive it
executes as a step (cmd, args, exit code, duration, output head).

A run is judged against the test's *baseline* (a promoted known-good run):
  - the step-status sequence (cmd + ok/fail) must match
  - the run's exit code must match
  - the result (last JSON-object line of stdout): keys in compare.keys must be
    equal, keys in compare.patterns must match the regex, every other key the
    baseline had must still be present (its value may drift).
Page text, refs and timings are deliberately ignored.

Non-reentrant operations:
  - mutation = "readonly" | "mutating"; mutating tests run only when the
    caller passes allow_mutation=true, and never as part of run-all.
  - each test defaults to its own profile `test-<name>` (cookies isolated
    from real skills); one run per profile at a time (profile lock).

Storage lives in state.db (tables regress_*). Export/import covers test
definitions, forms and baselines — not run history or browser profiles.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from lib import state

EXPORT_VERSION = 1
MUTATION_POLICIES = ("readonly", "mutating")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
OUTPUT_HEAD = 400
RESERVED_NAMES = {"export", "import", "run-all"}
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RegressError(Exception):
    """Client error (bad input / not found / conflict). `status` is the HTTP code."""

    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ── Storage ─────────────────────────────────────────────────────────

def _db():
    os.makedirs(state.STATE_DIR, exist_ok=True)
    db = sqlite3.connect(os.path.join(state.STATE_DIR, "state.db"), timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS regress_tests (
        name TEXT PRIMARY KEY,
        description TEXT,
        skill_id TEXT NOT NULL,
        script TEXT NOT NULL,
        form_name TEXT NOT NULL,
        form_content TEXT NOT NULL,
        mutation TEXT NOT NULL DEFAULT 'readonly',
        profile TEXT,
        compare TEXT NOT NULL DEFAULT '{}',
        timeout INTEGER NOT NULL DEFAULT 600,
        created_at REAL, updated_at REAL
    );
    CREATE TABLE IF NOT EXISTS regress_baselines (
        test_name TEXT PRIMARY KEY,
        steps TEXT NOT NULL,
        result TEXT,
        exit_code INTEGER NOT NULL,
        source_run TEXT,
        created_at REAL
    );
    CREATE TABLE IF NOT EXISTS regress_runs (
        id TEXT PRIMARY KEY,
        test_name TEXT NOT NULL,
        profile TEXT,
        status TEXT NOT NULL,
        verdict TEXT,
        diffs TEXT,
        exit_code INTEGER,
        result TEXT,
        stdout TEXT, stderr TEXT,
        started_at REAL, finished_at REAL
    );
    CREATE INDEX IF NOT EXISTS regress_runs_test ON regress_runs(test_name, started_at);
    CREATE TABLE IF NOT EXISTS regress_steps (
        run_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        cmd TEXT NOT NULL,
        args TEXT,
        exit_code INTEGER,
        status TEXT,
        duration REAL,
        output TEXT,
        PRIMARY KEY (run_id, seq)
    );
    CREATE TABLE IF NOT EXISTS regress_locks (
        profile TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        acquired_at REAL
    );
    """)
    return db


def _test_row_to_dict(r, with_baseline=True, db=None):
    d = {
        "name": r["name"], "description": r["description"] or "",
        "skill_id": r["skill_id"], "script": r["script"],
        "form": {"name": r["form_name"], "content": r["form_content"]},
        "mutation": r["mutation"], "profile": r["profile"] or default_profile(r["name"]),
        "compare": json.loads(r["compare"] or "{}"), "timeout": r["timeout"],
        "created_at": r["created_at"], "updated_at": r["updated_at"],
    }
    if with_baseline:
        d["baseline"] = get_baseline(r["name"], db=db)
    return d


def default_profile(name):
    return f"test-{name}"


def _validate(spec):
    name = spec.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise RegressError("name must match " + NAME_RE.pattern)
    if name in RESERVED_NAMES:
        raise RegressError(f"name '{name}' is reserved")
    script = spec.get("script")
    if not isinstance(script, str) or not script.strip():
        raise RegressError("script (run.sh text) is required")
    form = spec.get("form") or {}
    fname = form.get("name") or "default"
    if not NAME_RE.match(fname):
        raise RegressError("form.name must match " + NAME_RE.pattern)
    content = form.get("content", "")
    if not isinstance(content, str):
        raise RegressError("form.content must be TOML text")
    try:
        import tomllib
        tomllib.loads(content)
    except Exception as e:
        raise RegressError(f"form.content is not valid TOML: {e}")
    skill_id = spec.get("skill_id") or name
    if not NAME_RE.match(skill_id):
        raise RegressError("skill_id must match " + NAME_RE.pattern)
    mutation = spec.get("mutation", "readonly")
    if mutation not in MUTATION_POLICIES:
        raise RegressError(f"mutation must be one of {MUTATION_POLICIES}")
    profile = spec.get("profile")
    if profile is not None and (not isinstance(profile, str) or not NAME_RE.match(profile)):
        raise RegressError("profile must match " + NAME_RE.pattern)
    compare = spec.get("compare") or {}
    if not isinstance(compare, dict):
        raise RegressError("compare must be an object")
    for k in ("keys", "ignore"):
        if k in compare and not (isinstance(compare[k], list)
                                 and all(isinstance(x, str) for x in compare[k])):
            raise RegressError(f"compare.{k} must be a list of strings")
    pats = compare.get("patterns", {})
    if not isinstance(pats, dict):
        raise RegressError("compare.patterns must be an object {key: regex}")
    for k, p in pats.items():
        try:
            re.compile(p)
        except re.error as e:
            raise RegressError(f"compare.patterns[{k}] is not a valid regex: {e}")
    timeout = int(spec.get("timeout", 600))
    if not 1 <= timeout <= 3600:
        raise RegressError("timeout must be 1..3600 seconds")
    return {
        "name": name, "description": spec.get("description", ""), "skill_id": skill_id,
        "script": script, "form_name": fname, "form_content": content,
        "mutation": mutation, "profile": profile,
        "compare": json.dumps(compare), "timeout": timeout,
    }


def spec_from_skill_dir(skill_dir, form_name, **overrides):
    """Build a test spec by snapshotting an existing skill dir (run.sh + forms/<form>.toml)."""
    skill_dir = os.path.realpath(skill_dir)
    run_sh = os.path.join(skill_dir, "run.sh")
    form_path = os.path.join(skill_dir, "forms", f"{form_name}.toml")
    for p in (run_sh, form_path):
        if not os.path.isfile(p):
            raise RegressError(f"not found: {p}", 404)
    spec = {
        "skill_id": os.path.basename(skill_dir),
        "script": open(run_sh).read(),
        "form": {"name": form_name, "content": open(form_path).read()},
    }
    spec.update(overrides)
    return spec


def save_test(spec, overwrite=False):
    v = _validate(spec)
    now = time.time()
    with _db() as db:
        exists = db.execute("SELECT 1 FROM regress_tests WHERE name=?", (v["name"],)).fetchone()
        if exists and not overwrite:
            raise RegressError(f"test '{v['name']}' exists (pass overwrite=true)", 409)
        if exists:
            db.execute("""UPDATE regress_tests SET description=?, skill_id=?, script=?,
                form_name=?, form_content=?, mutation=?, profile=?, compare=?, timeout=?,
                updated_at=? WHERE name=?""",
                (v["description"], v["skill_id"], v["script"], v["form_name"],
                 v["form_content"], v["mutation"], v["profile"], v["compare"],
                 v["timeout"], now, v["name"]))
        else:
            db.execute("""INSERT INTO regress_tests (name, description, skill_id, script,
                form_name, form_content, mutation, profile, compare, timeout,
                created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (v["name"], v["description"], v["skill_id"], v["script"], v["form_name"],
                 v["form_content"], v["mutation"], v["profile"], v["compare"],
                 v["timeout"], now, now))
    return get_test(v["name"])


def get_test(name):
    with _db() as db:
        r = db.execute("SELECT * FROM regress_tests WHERE name=?", (name,)).fetchone()
        if not r:
            raise RegressError(f"no such test: {name}", 404)
        return _test_row_to_dict(r, db=db)


def list_tests():
    with _db() as db:
        rows = db.execute("SELECT * FROM regress_tests ORDER BY name").fetchall()
        out = []
        for r in rows:
            d = _test_row_to_dict(r, with_baseline=False)
            d.pop("script"); d.pop("form")
            d["has_baseline"] = bool(db.execute(
                "SELECT 1 FROM regress_baselines WHERE test_name=?", (r["name"],)).fetchone())
            last = db.execute("""SELECT id, status, verdict, started_at FROM regress_runs
                WHERE test_name=? ORDER BY started_at DESC LIMIT 1""", (r["name"],)).fetchone()
            d["last_run"] = dict(last) if last else None
            out.append(d)
        return out


def delete_test(name):
    with _db() as db:
        if not db.execute("SELECT 1 FROM regress_tests WHERE name=?", (name,)).fetchone():
            raise RegressError(f"no such test: {name}", 404)
        run_ids = [r[0] for r in db.execute(
            "SELECT id FROM regress_runs WHERE test_name=?", (name,))]
        db.executemany("DELETE FROM regress_steps WHERE run_id=?", [(i,) for i in run_ids])
        db.execute("DELETE FROM regress_runs WHERE test_name=?", (name,))
        db.execute("DELETE FROM regress_baselines WHERE test_name=?", (name,))
        db.execute("DELETE FROM regress_tests WHERE name=?", (name,))


def get_baseline(name, db=None):
    own = db is None
    db = db or _db()
    try:
        r = db.execute("SELECT * FROM regress_baselines WHERE test_name=?", (name,)).fetchone()
    finally:
        if own:
            db.close()
    if not r:
        return None
    return {"steps": json.loads(r["steps"]),
            "result": json.loads(r["result"]) if r["result"] else None,
            "exit_code": r["exit_code"], "source_run": r["source_run"],
            "created_at": r["created_at"]}


def _put_baseline(db, name, steps, result, exit_code, source_run):
    db.execute("""INSERT OR REPLACE INTO regress_baselines
        (test_name, steps, result, exit_code, source_run, created_at) VALUES (?,?,?,?,?,?)""",
        (name, json.dumps(steps), json.dumps(result) if result is not None else None,
         exit_code, source_run, time.time()))


def promote_baseline(name, run_id=None):
    """Make run `run_id` (default: latest finished run) the test's baseline."""
    get_test(name)
    with _db() as db:
        if run_id:
            r = db.execute("SELECT * FROM regress_runs WHERE id=? AND test_name=?",
                           (run_id, name)).fetchone()
        else:
            r = db.execute("""SELECT * FROM regress_runs WHERE test_name=? AND status='finished'
                ORDER BY started_at DESC LIMIT 1""", (name,)).fetchone()
        if not r:
            raise RegressError("no such run for this test", 404)
        if r["status"] != "finished":
            raise RegressError(f"run {r['id']} is {r['status']}, not finished", 409)
        steps = _step_signature(_load_steps(db, r["id"]))
        _put_baseline(db, name, steps, json.loads(r["result"]) if r["result"] else None,
                      r["exit_code"], r["id"])
    return get_baseline(name)


# ── Step recording (called from lib.cli) ────────────────────────────

_REDACT_CMDS = {"fill", "type"}


def _split_globals(argv):
    """Split leading global options (--form X / --profile X) from the subcommand argv."""
    argv, i = list(argv), 0
    while i < len(argv) and argv[i].startswith("--"):
        i += 1 if "=" in argv[i] else 2
    return argv[:i], argv[i:]


def redact_argv(argv):
    """Drop the typed value of fill/type (it may be a secret)."""
    head, rest = _split_globals(argv)
    if rest and rest[0] in _REDACT_CMDS and len(rest) >= 3 and not rest[2].startswith("--"):
        rest[2] = "<redacted>"
    return head + rest


def cmd_name(argv):
    """'form get', 'bypass cloudflare', 'nav', ... — the primitive identity used for diffing."""
    _, rest = _split_globals(argv)
    if not rest:
        return "?"
    if rest[0] in ("form", "session", "captcha", "bypass") and len(rest) > 1:
        return f"{rest[0]} {rest[1]}"
    return rest[0]


def record_step(run_id, argv, exit_code, duration, output):
    try:
        with _db() as db:
            seq = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM regress_steps WHERE run_id=?",
                             (run_id,)).fetchone()[0]
            db.execute("""INSERT INTO regress_steps (run_id, seq, cmd, args, exit_code, status,
                duration, output) VALUES (?,?,?,?,?,?,?,?)""",
                (run_id, seq, cmd_name(argv), json.dumps(redact_argv(argv)), exit_code,
                 "ok" if exit_code == 0 else "fail", round(duration, 3),
                 (output or "")[:OUTPUT_HEAD]))
    except Exception as e:  # recording must never break the skill itself
        print(f"[bsession] step record failed: {e}", file=sys.stderr)


def _load_steps(db, run_id):
    return [dict(r) | {"args": json.loads(r["args"] or "[]")} for r in db.execute(
        "SELECT seq, cmd, args, exit_code, status, duration, output FROM regress_steps "
        "WHERE run_id=? ORDER BY seq", (run_id,))]


def _step_signature(steps):
    return [{"cmd": s["cmd"], "status": s["status"]} for s in steps]


# ── Comparison ──────────────────────────────────────────────────────

def parse_result(stdout):
    """Last stdout line that parses as a JSON object, or None."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                v = json.loads(line)
                if isinstance(v, dict):
                    return v
            except ValueError:
                pass
    # run.sh often pipes `jq` pretty-printed output: try the whole tail block
    s = (stdout or "").rstrip()
    i = s.rfind("\n{")
    for chunk in ([s[i + 1:]] if i >= 0 else []) + [s]:
        try:
            v = json.loads(chunk)
            if isinstance(v, dict):
                return v
        except ValueError:
            pass
    return None


def compare(baseline, steps, result, exit_code, rules):
    """Return list of diffs (empty = pass). Each diff: {kind, ...}."""
    diffs = []
    ignore = set(rules.get("ignore", []))
    if exit_code != baseline["exit_code"]:
        diffs.append({"kind": "exit_code", "baseline": baseline["exit_code"], "actual": exit_code})

    got = _step_signature(steps)
    want = baseline["steps"]
    for i in range(max(len(got), len(want))):
        g = got[i] if i < len(got) else None
        w = want[i] if i < len(want) else None
        if g != w:
            diffs.append({"kind": "step", "seq": i + 1, "baseline": w, "actual": g})
            break  # later steps are usually shifted; first divergence is what matters

    bres = baseline.get("result")
    if bres is not None:
        if result is None:
            diffs.append({"kind": "result_missing"})
        else:
            keys = set(rules.get("keys", []))
            pats = rules.get("patterns", {})
            for k in sorted(set(bres) | keys | set(pats)):
                if k in ignore:
                    continue
                if k not in result:
                    if k in bres or k in keys or k in pats:
                        diffs.append({"kind": "result_key_missing", "key": k})
                    continue
                if k in pats and not re.search(pats[k], str(result[k])):
                    diffs.append({"kind": "result_pattern", "key": k,
                                  "pattern": pats[k], "actual": result[k]})
                elif k in keys and result[k] != bres.get(k):
                    diffs.append({"kind": "result_value", "key": k,
                                  "baseline": bres.get(k), "actual": result[k]})
    return diffs


# ── Locks ───────────────────────────────────────────────────────────

def _acquire_lock(profile, run_id):
    with _db() as db:
        row = db.execute("SELECT run_id FROM regress_locks WHERE profile=?", (profile,)).fetchone()
        if row:
            other = db.execute("SELECT status FROM regress_runs WHERE id=?", (row[0],)).fetchone()
            if other and other[0] == "running":
                raise RegressError(f"profile '{profile}' busy with run {row[0]}", 409)
            db.execute("DELETE FROM regress_locks WHERE profile=?", (profile,))  # stale
        try:
            db.execute("INSERT INTO regress_locks (profile, run_id, acquired_at) VALUES (?,?,?)",
                       (profile, run_id, time.time()))
        except sqlite3.IntegrityError:
            raise RegressError(f"profile '{profile}' busy", 409)


def _release_lock(profile, run_id):
    with _db() as db:
        db.execute("DELETE FROM regress_locks WHERE profile=? AND run_id=?", (profile, run_id))


def recover_stale_runs():
    """Mark runs left 'running' by a dead API process as errored (call at startup)."""
    with _db() as db:
        db.execute("""UPDATE regress_runs SET status='error', verdict='error',
            diffs=?, finished_at=? WHERE status='running'""",
            (json.dumps([{"kind": "aborted", "detail": "API restarted during run"}]), time.time()))
        db.execute("DELETE FROM regress_locks")


# ── Runner ──────────────────────────────────────────────────────────

def _runs_root():
    return os.environ.get("BSESSION_TEST_DIR", "/workspace/.bsession-tests")


def _shim_path(bin_dir):
    shim = os.path.join(bin_dir, "bsession")
    with open(shim, "w") as f:
        f.write(f'#!/bin/sh\nPYTHONPATH="{REPO_ROOT}${{PYTHONPATH:+:$PYTHONPATH}}" '
                f'exec "{sys.executable}" -m lib.cli "$@"\n')
    os.chmod(shim, 0o755)
    return shim


def start_run(name, allow_mutation=False):
    """Create a run row, take the profile lock, return run_id. Raises RegressError."""
    t = get_test(name)
    if t["mutation"] == "mutating" and not allow_mutation:
        raise RegressError(f"test '{name}' is mutating; pass allow_mutation=true to run it", 403)
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    with _db() as db:
        db.execute("""INSERT INTO regress_runs (id, test_name, profile, status, started_at)
            VALUES (?,?,?,?,?)""", (run_id, name, t["profile"], "running", time.time()))
    try:
        _acquire_lock(t["profile"], run_id)
    except RegressError:
        with _db() as db:
            db.execute("DELETE FROM regress_runs WHERE id=?", (run_id,))
        raise
    return run_id


def execute_run(run_id):
    """Execute an already-started run to completion (blocking). Returns get_run()."""
    with _db() as db:
        r = db.execute("SELECT test_name FROM regress_runs WHERE id=?", (run_id,)).fetchone()
    t = get_test(r["test_name"])
    work = os.path.join(_runs_root(), run_id)
    skill_dir = os.path.join(work, t["skill_id"])
    forms_dir = os.path.join(skill_dir, "forms")
    bin_dir = os.path.join(work, "bin")
    stdout = stderr = ""
    exit_code = None
    status, verdict, diffs = "finished", None, []
    try:
        os.makedirs(forms_dir, exist_ok=True)
        os.makedirs(bin_dir, exist_ok=True)
        _shim_path(bin_dir)
        script = os.path.join(skill_dir, "run.sh")
        with open(script, "w") as f:
            f.write(t["script"])
        form_path = os.path.join(forms_dir, f"{t['form']['name']}.toml")
        with open(form_path, "w") as f:
            f.write(t["form"]["content"])

        env = os.environ.copy()
        env.update({
            "PATH": bin_dir + os.pathsep + env.get("PATH", ""),
            "BSESSION_FORM": form_path,
            "BSESSION_PROFILE": t["profile"],
            "BSESSION_TEST_RUN": run_id,
        })
        try:
            p = subprocess.run(["bash", script, form_path], cwd=skill_dir, env=env,
                               capture_output=True, text=True, timeout=t["timeout"])
            stdout, stderr, exit_code = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired as e:
            stdout = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            stderr = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
            status, verdict = "error", "error"
            diffs = [{"kind": "timeout", "seconds": t["timeout"]}]

        result = parse_result(stdout)
        with _db() as db:
            steps = _load_steps(db, run_id)
        if verdict is None:
            base = t["baseline"]
            if base is None:
                verdict = "no_baseline"
            else:
                diffs = compare(base, steps, result, exit_code, t["compare"])
                verdict = "pass" if not diffs else "fail"
    except Exception as e:
        result = None
        status, verdict = "error", "error"
        diffs = [{"kind": "exception", "detail": str(e)}]
    finally:
        _release_lock(t["profile"], run_id)
        shutil.rmtree(work, ignore_errors=True)

    with _db() as db:
        db.execute("""UPDATE regress_runs SET status=?, verdict=?, diffs=?, exit_code=?,
            result=?, stdout=?, stderr=?, finished_at=? WHERE id=?""",
            (status, verdict, json.dumps(diffs), exit_code,
             json.dumps(result) if result is not None else None,
             stdout[-20000:], stderr[-20000:], time.time(), run_id))
    return get_run(run_id)


def run_test(name, allow_mutation=False, wait=True):
    """Start a run; block until done if wait, else run in a background thread."""
    run_id = start_run(name, allow_mutation=allow_mutation)
    if wait:
        return execute_run(run_id)
    threading.Thread(target=execute_run, args=(run_id,), daemon=True).start()
    return get_run(run_id)


def run_all(allow_mutation=False):
    """Run every test sequentially. Mutating tests are skipped unless allowed."""
    out = []
    for t in list_tests():
        if t["mutation"] == "mutating" and not allow_mutation:
            out.append({"test": t["name"], "verdict": "skipped", "reason": "mutating"})
            continue
        try:
            r = run_test(t["name"], allow_mutation=allow_mutation, wait=True)
            out.append({"test": t["name"], "run_id": r["id"], "verdict": r["verdict"],
                        "diffs": r["diffs"]})
        except RegressError as e:
            out.append({"test": t["name"], "verdict": "skipped", "reason": str(e)})
    summary = {}
    for o in out:
        summary[o["verdict"]] = summary.get(o["verdict"], 0) + 1
    return {"summary": summary, "results": out}


def get_run(run_id, with_steps=True):
    with _db() as db:
        r = db.execute("SELECT * FROM regress_runs WHERE id=?", (run_id,)).fetchone()
        if not r:
            raise RegressError(f"no such run: {run_id}", 404)
        d = dict(r)
        d["diffs"] = json.loads(d["diffs"]) if d["diffs"] else []
        d["result"] = json.loads(d["result"]) if d["result"] else None
        if with_steps:
            d["steps"] = _load_steps(db, run_id)
        return d


def list_runs(name, limit=20):
    get_test(name)
    with _db() as db:
        return [dict(r) | {"diffs": json.loads(r["diffs"]) if r["diffs"] else []}
                for r in db.execute("""SELECT id, status, verdict, exit_code, diffs, started_at,
                    finished_at FROM regress_runs WHERE test_name=? ORDER BY started_at DESC
                    LIMIT ?""", (name, int(limit)))]


# ── Export / import ─────────────────────────────────────────────────

def export_tests(names=None):
    tests = []
    with _db() as db:
        rows = db.execute("SELECT * FROM regress_tests ORDER BY name").fetchall()
        for r in rows:
            if names and r["name"] not in names:
                continue
            d = _test_row_to_dict(r, db=db)
            for k in ("created_at", "updated_at"):
                d.pop(k)
            if r["profile"] is None:
                d["profile"] = None  # keep the default derived, not frozen
            if d["baseline"]:
                d["baseline"].pop("source_run", None)
            tests.append(d)
    return {"bsession_tests": EXPORT_VERSION, "exported_at": time.time(), "tests": tests}


def import_tests(bundle, overwrite=False):
    if not isinstance(bundle, dict) or bundle.get("bsession_tests") != EXPORT_VERSION:
        raise RegressError(f"not a bsession test bundle (version {EXPORT_VERSION})")
    report = {"imported": [], "skipped": [], "errors": []}
    for spec in bundle.get("tests", []):
        name = spec.get("name") if isinstance(spec, dict) else None
        try:
            save_test(spec, overwrite=overwrite)
        except RegressError as e:
            (report["skipped"] if e.status == 409 else report["errors"]).append(
                {"name": name, "reason": str(e)})
            continue
        base = spec.get("baseline")
        with _db() as db:
            if base:
                _put_baseline(db, name, base["steps"], base.get("result"),
                              int(base["exit_code"]), None)
            else:
                db.execute("DELETE FROM regress_baselines WHERE test_name=?", (name,))
        report["imported"].append(name)
    return report
