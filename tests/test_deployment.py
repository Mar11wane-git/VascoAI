"""Deployment checks that run before anything is deployed: the Vercel configuration, what gets uploaded,
the entry point, the built frontend, Python dependencies, documented settings and the CI workflows.
(After a deploy, scripts/smoke_test.py checks the live site.)"""
import ast
import fnmatch
import json
import pathlib
import re
import sys

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
VERCEL = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))


# ----------------------------- vercel.json -----------------------------

def test_vercel_function_settings():
    from backend import hosting
    from backend.agent import runner
    funcs = VERCEL["functions"]
    for path, cfg in funcs.items():
        assert (ROOT / path).is_file(), f"vercel.json configures {path}, which does not exist"
        assert 60 <= cfg["maxDuration"] <= 300, "Hobby plan: at most 300 s"
    max_s = funcs["index.py"]["maxDuration"]
    # Everything the app waits for ends before Vercel stops the function.
    assert runner.AGENT_TIMEOUT_S + 30 <= max_s or hosting.FUNCTION_MAX_S == 0
    assert hosting._env_int("FUNCTION_MAX_DURATION_S", max_s) == max_s
    assert VERCEL["regions"] == ["iad1"], "next to the Neon database (us-east-1)"


def test_hashed_assets_are_cached_and_the_page_is_not():
    rules = {h["source"]: {x["key"]: x["value"] for x in h["headers"]} for h in VERCEL["headers"]}
    assert "immutable" in rules["/static/assets/(.*)"]["Cache-Control"]
    assert not any(src in ("/", "/(.*)", "/index.html") for src in rules), "index.html must never be cached"


# ----------------------------- what is uploaded -----------------------------

def _ignored(path: str, patterns):
    for p in patterns:
        p = p.rstrip("/")
        if fnmatch.fnmatch(path, p) or path.startswith(p + "/") or fnmatch.fnmatch(path.split("/")[0], p):
            return True
    return False


IGNORE = [line.strip() for line in (ROOT / ".vercelignore").read_text(encoding="utf-8").splitlines()
          if line.strip() and not line.startswith("#")]


@pytest.mark.parametrize("path", ["index.py", "requirements.txt", "vercel.json", "backend/main.py",
                                  "backend/agent/runner.py", "frontend/index.html"])
def test_needed_files_are_uploaded(path):
    assert not _ignored(path, IGNORE), f"{path} is excluded by .vercelignore"


@pytest.mark.parametrize("path", [".env", ".env.local", "tests/test_api.py", "react-app/src/App.jsx",
                                  ".venv/x", "backups/x.vbak", "vasco-llm/train.py", "scripts/smoke_test.py",
                                  ".github/workflows/ci.yml", "dump.sql"])
def test_secrets_and_dev_files_are_not_uploaded(path):
    assert _ignored(path, IGNORE), f"{path} would be uploaded to Vercel"


# ----------------------------- entry point and frontend -----------------------------

def test_entry_point_exposes_the_app():
    from fastapi import FastAPI
    sys.path.insert(0, str(ROOT))
    import index
    assert isinstance(index.app, FastAPI)


def test_built_frontend_is_complete():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    refs = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)
    assert any(r.endswith(".js") for r in refs) and any(r.endswith(".css") for r in refs)
    for ref in refs:
        assert (ROOT / "frontend" / ref.removeprefix("/static/")).is_file(), f"index.html points to missing {ref}"
    # Lazy chunks imported by the entry bundle exist too.
    entry = next(r for r in refs if "/assets/index-" in r and r.endswith(".js"))
    code = (ROOT / "frontend" / entry.removeprefix("/static/")).read_text(encoding="utf-8")
    for chunk in set(re.findall(r'"\./([\w-]+\.js)"', code)):
        assert (ROOT / "frontend/assets" / chunk).is_file(), f"missing lazy chunk {chunk}"


# ----------------------------- dependencies and settings -----------------------------

IMPORT_TO_PACKAGE = {"bs4": "beautifulsoup4", "PIL": "pillow", "docx": "python-docx", "dotenv": "python-dotenv",
                     "argon2": "argon2-cffi", "edge_tts": "edge-tts", "multipart": "python-multipart"}
COMES_WITH = {"starlette": "fastapi", "pydantic": "fastapi", "anyio": "httpx", "httpx2": "anthropic"}


def _third_party_imports():
    names = set()
    for p in (ROOT / "backend").rglob("*.py"):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names.add(node.module.split(".")[0])
    return {n for n in names if n not in sys.stdlib_module_names and n != "backend"}


def test_every_import_is_in_requirements():
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    declared = {re.split(r"[<>=\[ ]", line.strip())[0] for line in req.splitlines() if line.strip()}
    for name in _third_party_imports():
        package = COMES_WITH.get(name) or IMPORT_TO_PACKAGE.get(name, name)
        assert package.lower() in declared, f"backend imports {name} but requirements.txt lacks {package}"


PLATFORM_VARS = {"PATH", "SYSTEMROOT", "VERCEL", "VERCEL_DEPLOYMENT_ID", "VERCEL_GIT_COMMIT_SHA", "GIT_COMMIT"}


def test_every_setting_is_documented():
    used = set()
    for p in (ROOT / "backend").rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        used |= set(re.findall(r'os\.(?:getenv|environ\.get)\(\s*["\']([A-Z0-9_]+)["\']', text))
        used |= set(re.findall(r'_env_int\(\s*["\']([A-Z0-9_]+)["\']', text))
    doc = (ROOT / ".env.example").read_text(encoding="utf-8")
    missing = sorted(v for v in used - PLATFORM_VARS if not re.search(rf"^#?\s*{v}\s*=", doc, re.M))
    assert not missing, f"settings read by the code but absent from .env.example: {missing}"


# ----------------------------- CI/CD -----------------------------

def _workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_workflows_are_valid():
    for f in (ROOT / ".github/workflows").glob("*.yml"):
        wf = yaml.safe_load(f.read_text(encoding="utf-8"))
        assert wf.get("jobs"), f.name
        assert wf.get("permissions") == {"contents": "read"}, f"{f.name}: least privilege"
        for job in wf["jobs"].values():
            assert "timeout-minutes" in job or "uses" in job, f"{f.name}: every job needs a timeout"


def test_deploy_needs_the_full_ci_and_checks_the_site():
    deploy = _workflow("deploy.yml")
    on = deploy.get("on", deploy.get(True))  # YAML reads a bare `on:` key as True
    assert list(on) == ["workflow_dispatch"], "deploys only when started by hand"
    assert deploy["jobs"]["checks"]["uses"] == "./.github/workflows/ci.yml"
    assert deploy["jobs"]["deploy"]["needs"] == "checks"
    steps = " ".join(str(s.get("run", "")) for s in deploy["jobs"]["deploy"]["steps"])
    assert "smoke_test.py" in steps and "--prod" in steps


def test_ci_runs_every_suite():
    ci = _workflow("ci.yml")
    text = json.dumps(ci)
    for needle in ("pytest", "npm test", "npm run build", "VASCO_TEST_DATABASE_URL", "smoke_test.py", "ruff",
                   "load_test.py", "e2e_browser.py", "--cov-fail-under"):
        assert needle in text, f"CI no longer runs {needle}"
