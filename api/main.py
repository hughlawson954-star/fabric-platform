"""Fabric platform API (Phase 3).

Serves the designer (web/) and the operations page (web/ops.html), saves fabrics,
runs the fabric playbooks, commits fabric changes to Git and reports live switch status.
Run from the repo root:
    ~/fabapi/bin/uvicorn api.main:app --host 0.0.0.0 --port 8000
"""
import asyncio
import json
import os
import re
import subprocess
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from api.monitor import router as monitor_router, _hosts

REPO = Path(__file__).resolve().parent.parent
FABRICS = REPO / "fabrics"
NETAUTO_BIN = Path.home() / "netauto" / "bin"
ANSIBLE = NETAUTO_BIN / "ansible-playbook"

# Playbooks the API may run. day0 needs no sudo: it writes only to /srv/tftp and
# /srv/fabric-dhcp, which hugh owns (one-time setup), and checks every name, MAC and IP first.
PLAYBOOKS = ["day0", "underlay", "overlay", "tcam", "tenant", "validate"]

# Fabric names: lower case, digits, - and _
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")

# Files the designer may write, relative to fabrics/<name>/
ALLOWED = [
    re.compile(r"^inventory\.yaml$"),
    re.compile(r"^host_vars/[A-Za-z0-9_-]+\.yaml$"),
    re.compile(r"^group_vars/[a-z0-9_]+/fabric\.yaml$"),
    re.compile(r"^design\.json$"),            # the designer's form, so the fabric can be opened again
]

app = FastAPI(title="Fabric platform API")
run_lock = asyncio.Lock()


def fabric_dir(name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, "Bad fabric name")
    return FABRICS / name


@app.get("/api/health")
def health():
    return {"status": "ok", "ansible_found": ANSIBLE.exists()}


@app.get("/api/fabrics")
def list_fabrics():
    return sorted(p.name for p in FABRICS.iterdir() if (p / "inventory.yaml").exists())


@app.get("/api/fabrics/{name}")
def get_fabric(name: str):
    d = fabric_dir(name)
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No fabric called {name}")
    files = {
        str(p.relative_to(d)): p.read_text()
        for p in sorted(d.rglob("*"))
        if p.suffix in (".yaml", ".json") and p.name != "vault.yaml"   # never send secrets to the browser
    }
    return {"name": name, "files": files}


class FabricFiles(BaseModel):
    files: dict[str, str]
    copy_from: str | None = None   # for a new fabric: copy connection.yaml and vault.yaml from this one


@app.put("/api/fabrics/{name}")
def save_fabric(name: str, body: FabricFiles):
    d = fabric_dir(name)
    # Check every file before writing any of them
    for rel, text in body.files.items():
        if not any(p.match(rel) for p in ALLOWED):
            raise HTTPException(400, f"Not allowed to write {rel}")
        try:
            json.loads(text) if rel.endswith(".json") else yaml.safe_load(text)
        except (ValueError, yaml.YAMLError) as e:
            raise HTTPException(400, f"{rel} is not valid: {e}")
    groups = [rel.split("/")[1] for rel in body.files if rel.startswith("group_vars/")]
    source = None
    if body.copy_from:
        source = fabric_dir(body.copy_from)
        if source == d or not list(source.glob("group_vars/*/connection.yaml")):
            raise HTTPException(400, f"Cannot copy credentials from {body.copy_from}")
    for rel, text in body.files.items():
        path = d / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text.endswith("\n") else text + "\n")
    created = []
    if groups:
        # A new fabric needs credentials and an endpoints file before its playbooks can run
        g = d / "group_vars" / groups[0]
        if source:
            src = next(source.glob("group_vars/*/connection.yaml")).parent
            for f in ("connection.yaml", "vault.yaml"):
                if (src / f).exists() and not (g / f).exists():
                    (g / f).write_bytes((src / f).read_bytes())
                    created.append(f"group_vars/{groups[0]}/{f}")
        if not (g / "endpoints.yaml").exists():
            (g / "endpoints.yaml").write_text("# Host ports: switch name -> list of {port, vlan, description}\nendpoints: {}\n")
            created.append(f"group_vars/{groups[0]}/endpoints.yaml")
    missing = [] if (d / "group_vars" / (groups[0] if groups else "-") / "connection.yaml").exists() else ["connection.yaml"]
    return {"saved": sorted(body.files), "created": created, "missing": missing}


# ---------- Registry: every fabric's switches, addresses and numbers, read from the files ----------
@app.get("/api/registry")
def registry():
    fabrics = []
    for d in sorted(p for p in FABRICS.iterdir() if (p / "inventory.yaml").exists()):
        try:
            hosts = _hosts(yaml.safe_load((d / "inventory.yaml").read_text()) or {})
        except yaml.YAMLError:
            continue
        switches = []
        for name, v in hosts.items():
            if not v.get("ansible_host"):
                continue
            hv_file = d / "host_vars" / f"{name}.yaml"
            hv = (yaml.safe_load(hv_file.read_text()) or {}) if hv_file.exists() else {}
            switches.append({
                "name": name, "role": hv.get("role"), "mgmt": v["ansible_host"], "mac": v.get("mac"),
                "loopback0": hv.get("loopback0"), "loopback1": hv.get("loopback1"),
                "bgp_asn": hv.get("bgp_asn"),
                "p2p": [l.get("ip") for l in hv.get("p2p_links") or [] if l.get("ip")],
            })
        fab = {}
        for f in sorted(d.glob("group_vars/*/fabric.yaml")):
            fab.update(yaml.safe_load(f.read_text()) or {})
        design = None
        if (d / "design.json").exists():
            try:
                design = json.loads((d / "design.json").read_text())
            except ValueError:
                design = None
        fabrics.append({
            "name": d.name, "title": (fab.get("fabric") or {}).get("name") or d.name,
            "underlay": (fab.get("fabric") or {}).get("underlay"),
            "bgp_asn": (fab.get("fabric") or {}).get("bgp_asn"),
            "vrfs": fab.get("tenant_vrfs") or [], "networks": fab.get("tenant_networks") or [],
            "switches": switches, "design": design,
            "has_credentials": bool(list(d.glob("group_vars/*/connection.yaml"))),
        })
    return {"fabrics": fabrics}


@app.post("/api/fabrics/{name}/run/{playbook}")
async def run_playbook(name: str, playbook: str, check: bool = True):
    d = fabric_dir(name)
    if playbook not in PLAYBOOKS:
        raise HTTPException(404, f"Unknown playbook {playbook}")
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No fabric called {name}")
    if run_lock.locked():
        raise HTTPException(409, "Another playbook is already running")

    cmd = [str(ANSIBLE), "-i", f"fabrics/{name}/inventory.yaml", f"playbooks/{playbook}.yaml"]
    if check:
        cmd.append("--check")
    env = {**os.environ,
           "PATH": f"{NETAUTO_BIN}:{os.environ.get('PATH', '')}",
           "ANSIBLE_FORCE_COLOR": "0",
           "PYTHONUNBUFFERED": "1"}

    async def stream():
        async with run_lock:
            yield "$ " + " ".join(cmd) + "\n\n"
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=REPO, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            async for line in proc.stdout:
                yield line.decode(errors="replace")
            rc = await proc.wait()
            yield f"\n[finished, exit code {rc}]\n"

    return StreamingResponse(stream(), media_type="text/plain")


# ---------- Git ----------
def git(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_SSH_COMMAND": "ssh -o BatchMode=yes", "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", *args], cwd=REPO, env=env, capture_output=True, text=True, timeout=timeout)


@app.get("/api/git/status")
def git_status():
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    changes = [line for line in git("status", "--porcelain").stdout.splitlines() if line.strip()]
    ahead = git("rev-list", "--count", "@{u}..HEAD")
    return {"branch": branch, "changes": changes,
            "ahead": int(ahead.stdout.strip()) if ahead.returncode == 0 else None}


class Commit(BaseModel):
    message: str
    push: bool = False


@app.post("/api/fabrics/{name}/commit")
def commit_fabric(name: str, body: Commit):
    fabric_dir(name)
    msg = body.message.strip()
    if not msg or len(msg) > 200 or "\n" in msg:
        raise HTTPException(400, "The commit message must be one line of 1-200 characters")
    rel = f"fabrics/{name}"
    added = git("add", "--", rel)
    if added.returncode:
        raise HTTPException(500, added.stderr.strip())
    if git("diff", "--cached", "--quiet", "--", rel).returncode == 0:
        raise HTTPException(409, f"Nothing to commit in {rel}")
    done = git("commit", "-m", msg, "--", rel)
    if done.returncode:
        # e.g. the pre-commit hook refusing an unencrypted vault file
        raise HTTPException(500, (done.stdout + done.stderr).strip()[-1500:])
    result = {"commit": git("log", "-1", "--format=%h %s").stdout.strip(), "pushed": False}
    if body.push:
        pushed = git("push", "-u", "origin", "HEAD", timeout=90)
        result["pushed"] = pushed.returncode == 0
        if pushed.returncode:
            result["push_error"] = pushed.stderr.strip()[-1500:]
    return result


# Monitoring (Phase 4): read-only switch status over NX-API
app.include_router(monitor_router)


# The designer, served at / (added last so the /api routes take priority)
app.mount("/", StaticFiles(directory=REPO / "web", html=True), name="web")
