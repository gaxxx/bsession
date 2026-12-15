"""HTTP routes for skill regression tests (mounted by lib/api.py).

  GET    /tests                         list tests (+ has_baseline, last_run)
  POST   /tests                         create; body = test spec, or
                                        {"name", "from_skill": {"dir", "form"}, ...};
                                        "overwrite": true to replace
  GET    /tests/export[?names=a,b]      bundle: definitions + forms + baselines
  POST   /tests/import                  {"bundle": {...}, "overwrite": false}
  POST   /tests/run-all                 {"allow_mutation": false} — sequential, blocking
  GET    /tests/<name>                  full definition + baseline
  DELETE /tests/<name>
  POST   /tests/<name>/run              {"allow_mutation": false, "wait": false}
  POST   /tests/<name>/baseline         {"run_id": "..."}  (default: latest finished run)
  GET    /tests/<name>/runs[?limit=N]
  GET    /runs/<run_id>                 run + per-step records + diffs
"""

from urllib.parse import unquote

from lib import regress


def handle(method, path, body, qs):
    """Return (status, json) for a /tests or /runs path, or None if not ours."""
    parts = [unquote(p) for p in path.strip("/").split("/")]
    if parts[0] not in ("tests", "runs"):
        return None
    try:
        return _route(method, parts, body or {}, qs)
    except regress.RegressError as e:
        return e.status, {"error": str(e)}


def _route(method, parts, body, qs):
    if parts[0] == "runs":
        if method == "GET" and len(parts) == 2:
            return 200, regress.get_run(parts[1])
        return 404, {"error": "not found"}

    if len(parts) == 1:
        if method == "GET":
            return 200, {"tests": regress.list_tests()}
        if method == "POST":
            spec = dict(body)
            overwrite = bool(spec.pop("overwrite", False))
            src = spec.pop("from_skill", None)
            if src:
                spec = regress.spec_from_skill_dir(src.get("dir", ""), src.get("form", "default"),
                                                   **spec)
            return 201, regress.save_test(spec, overwrite=overwrite)
        return 405, {"error": "method not allowed"}

    sub = parts[1]
    if sub == "export" and method == "GET" and len(parts) == 2:
        names = [n for n in qs.get("names", [""])[0].split(",") if n] or None
        return 200, regress.export_tests(names)
    if sub == "import" and method == "POST" and len(parts) == 2:
        bundle = body.get("bundle", body)
        return 200, regress.import_tests(bundle, overwrite=bool(body.get("overwrite", False)))
    if sub == "run-all" and method == "POST" and len(parts) == 2:
        return 200, regress.run_all(allow_mutation=bool(body.get("allow_mutation", False)))

    name = sub
    if len(parts) == 2:
        if method == "GET":
            return 200, regress.get_test(name)
        if method == "DELETE":
            regress.delete_test(name)
            return 200, {"deleted": name}
        return 405, {"error": "method not allowed"}

    action = parts[2]
    if action == "run" and method == "POST":
        run = regress.run_test(name, allow_mutation=bool(body.get("allow_mutation", False)),
                               wait=bool(body.get("wait", False)))
        return (200 if run["status"] != "running" else 202), run
    if action == "baseline" and method == "POST":
        return 200, regress.promote_baseline(name, body.get("run_id"))
    if action == "runs" and method == "GET":
        return 200, {"runs": regress.list_runs(name, int(qs.get("limit", ["20"])[0]))}
    return 404, {"error": "not found"}
