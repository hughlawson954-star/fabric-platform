"""Test centre API: run a test plan (tests/<plan>/plan.yaml) through playbooks/run_tests.yaml and report.

Standalone for now (api/tests_main.py, port 8001). To add it to the platform later, main.py only needs:
    from api.tests_api import router as tests_router
    app.include_router(tests_router)
"""
import asyncio
import datetime
import json
import os
import re
import shutil
from pathlib import Path

import yaml
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

REPO = Path(__file__).resolve().parent.parent
TESTS = REPO / "tests"
NETAUTO_BIN = Path(os.environ.get("FABRIC_NETAUTO_BIN", str(Path.home() / "netauto" / "bin")))
ANSIBLE = NETAUTO_BIN / "ansible-playbook"
RUNS = Path(os.environ.get("FABRIC_TEST_RUNS", str(Path.home() / ".local/state/fabric-platform/test-runs")))
KEEP = 50                                   # runs kept on disk; older ones are removed
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
RUN_ID = re.compile(r"^[a-z0-9_-]{1,31}-\d{8}-\d{6}$")
STEP = re.compile(r"^[a-z0-9_-]{1,40}$")

router = APIRouter(prefix="/api/tests")
_active: dict[str, asyncio.subprocess.Process] = {}


def _plan_dir(name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, "Bad plan name")
    d = TESTS / name
    if not (d / "plan.yaml").exists():
        raise HTTPException(404, f"No test plan called {name}")
    return d


def _load(d: Path) -> dict:
    import sys
    if str(TESTS) not in sys.path:
        sys.path.insert(0, str(TESTS))
    from testkit import load_plan     # adds each check's command
    return load_plan(d)


@router.get("/plans")
def plans():
    out = []
    for d in sorted(p for p in TESTS.iterdir() if (p / "plan.yaml").exists()):
        try:
            p = _load(d)
        except Exception as ex:          # a broken plan is listed, not hidden
            out.append({"name": d.name, "title": d.name, "error": str(ex)})
            continue
        devices = sorted({c["device"] for s in p["steps"] for c in s["checks"]})
        out.append({"name": p["name"], "title": p.get("title", p["name"]), "description": p.get("description", ""),
                    "sites": p.get("sites", []), "devices": len(devices),
                    "has_vault": any(d.glob("group_vars/*/vault.yaml")), "generated": bool(p.get("generated")),
                    "steps": [{"id": s["id"], "title": s["title"], "checks": len(s["checks"])} for s in p["steps"]]})
    return out


# ---------- plans built from the registry (tests/generate.py) ----------
@router.get("/corps")
def corps():
    """The corporations a plan can be built for, and whether one exists already."""
    out = []
    for f in sorted((REPO / "corps").glob("*.yaml")):
        try:
            c = yaml.safe_load(f.read_text()) or {}
        except yaml.YAMLError:
            continue
        out.append({"name": f.stem, "title": c.get("title", f.stem), "fabrics": c.get("fabrics", []),
                    "has_plan": (TESTS / f.stem / "plan.yaml").exists()})
    return out


class GenBody(BaseModel):
    corp: str


@router.post("/generate")
async def generate(body: GenBody):
    """(Re)build tests/<corp>/plan.yaml and inventory.yaml from the fabrics, edges and DCIs of a corporation.
    Logins already in the plan folder are kept; a new plan copies them from the platform's own folders."""
    if not NAME.match(body.corp) or not (REPO / "corps" / f"{body.corp}.yaml").exists():
        raise HTTPException(404, f"No corporation called {body.corp}")
    if _active:
        raise HTTPException(409, "A test run is going: build the plan when it has finished")
    import sys
    if str(TESTS) not in sys.path:
        sys.path.insert(0, str(TESTS))
    import importlib
    import generate as gen
    importlib.reload(gen)                 # pick up a newer generate.py without a restart
    try:
        return await asyncio.to_thread(gen.write, body.corp)
    except SystemExit as e:
        raise HTTPException(400, str(e))


@router.get("/plans/{name}")
def plan(name: str):
    return _load(_plan_dir(name))


class RunBody(BaseModel):
    steps: list[str] | None = None


@router.post("/plans/{name}/run")
async def run(name: str, body: RunBody):
    d = _plan_dir(name)
    if _active:
        raise HTTPException(409, f"A test run is already going: {next(iter(_active))}")
    steps = body.steps or []
    known = {s["id"] for s in _load(d)["steps"]}
    bad = [s for s in steps if not STEP.match(s) or s not in known]
    if bad:
        raise HTTPException(400, f"Unknown steps: {', '.join(bad)}")
    rid = f"{name}-{datetime.datetime.now():%Y%m%d-%H%M%S}"
    rdir = RUNS / rid
    if rdir.exists():
        raise HTTPException(409, "A run started this second already; try again")
    rdir.mkdir(parents=True)
    cmd = [str(ANSIBLE), "-i", f"tests/{name}/inventory.yaml", "playbooks/run_tests.yaml", "-f", "20",
           "-e", f"test_plan={name}", "-e", f"test_run={rdir}"]
    if steps:
        cmd += ["-e", "test_steps=" + ",".join(steps)]
    env = {**os.environ, "PATH": f"{NETAUTO_BIN}:{os.environ.get('PATH', '')}",
           "ANSIBLE_FORCE_COLOR": "0", "PYTHONUNBUFFERED": "1"}
    log = open(rdir / "log.txt", "wb")
    log.write(("$ " + " ".join(cmd) + "\n\n").encode())
    log.flush()
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=REPO, env=env, stdout=log, stderr=asyncio.subprocess.STDOUT)
    _active[rid] = proc
    (rdir / "status.json").write_text(json.dumps({"status": "running", "plan": name, "steps": steps,
                                                  "started": _now()}))

    async def wait():
        rc = await proc.wait()
        log.write(f"\n[finished, exit code {rc}]\n".encode())
        log.close()
        st = json.loads((rdir / "status.json").read_text())
        st.update(status="done" if (rdir / "report.json").exists() else "failed", rc=rc, finished=_now())
        (rdir / "status.json").write_text(json.dumps(st))
        _active.pop(rid, None)
        _prune()

    asyncio.create_task(wait())
    return {"run": rid}


def _run_dir(rid: str) -> Path:
    if not RUN_ID.match(rid):
        raise HTTPException(400, "Bad run id")
    d = RUNS / rid
    if not (d / "status.json").exists():
        raise HTTPException(404, f"No run {rid}")
    return d


def _status(d: Path) -> dict:
    st = json.loads((d / "status.json").read_text())
    if st["status"] == "running" and d.name not in _active:
        st["status"] = "failed"          # the API restarted while it ran
    rep = d / "report.json"
    if rep.exists():
        r = json.loads(rep.read_text())
        st["summary"], st["title"] = r["summary"], r.get("title")
    return {"id": d.name, **st}


@router.get("/runs")
def runs(plan: str | None = None):
    if not RUNS.exists():
        return []
    out = []
    for d in sorted(RUNS.iterdir(), reverse=True):
        if (d / "status.json").exists() and (not plan or d.name.startswith(plan + "-")):
            try:
                out.append(_status(d))
            except (json.JSONDecodeError, KeyError):
                continue
    return out


@router.get("/runs/{rid}")
def run_detail(rid: str):
    d = _run_dir(rid)
    st = _status(d)
    rep = d / "report.json"
    st["report"] = json.loads(rep.read_text()) if rep.exists() else None
    return st


@router.get("/runs/{rid}/log")
def run_log(rid: str, since: int = 0):
    d = _run_dir(rid)
    data = (d / "log.txt").read_bytes() if (d / "log.txt").exists() else b""
    return {"text": data[since:].decode(errors="replace"), "next": len(data), "running": rid in _active}


def _prune():
    old = sorted((p for p in RUNS.iterdir() if p.is_dir()), reverse=True)[KEEP:]
    for p in old:
        if p.name not in _active:
            shutil.rmtree(p, ignore_errors=True)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")
