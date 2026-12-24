"""Fabric platform API (Phase 3).

Serves the designer (web/) and runs the fabric playbooks.
Run from the repo root:
    ~/fabapi/bin/uvicorn api.main:app --host 0.0.0.0 --port 8000
"""
import asyncio
import os
import re
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

REPO = Path(__file__).resolve().parent.parent
FABRICS = REPO / "fabrics"
NETAUTO_BIN = Path.home() / "netauto" / "bin"
ANSIBLE = NETAUTO_BIN / "ansible-playbook"

# Playbooks the API may run (day0 needs sudo, so it is not here)
PLAYBOOKS = ["underlay", "overlay", "tcam", "tenant", "validate"]

# Fabric names: lower case, digits, - and _
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")

# Files the designer may write, relative to fabrics/<name>/
ALLOWED = [
    re.compile(r"^inventory\.yaml$"),
    re.compile(r"^host_vars/[A-Za-z0-9_-]+\.yaml$"),
    re.compile(r"^group_vars/[a-z0-9_]+/fabric\.yaml$"),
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
        for p in sorted(d.rglob("*.yaml"))
        if p.name != "vault.yaml"          # never send secrets to the browser
    }
    return {"name": name, "files": files}


class FabricFiles(BaseModel):
    files: dict[str, str]


@app.put("/api/fabrics/{name}")
def save_fabric(name: str, body: FabricFiles):
    d = fabric_dir(name)
    # Check every file before writing any of them
    for rel, text in body.files.items():
        if not any(p.match(rel) for p in ALLOWED):
            raise HTTPException(400, f"Not allowed to write {rel}")
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise HTTPException(400, f"{rel} is not valid YAML: {e}")
    for rel, text in body.files.items():
        path = d / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text.endswith("\n") else text + "\n")
    return {"saved": sorted(body.files)}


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


# The designer, served at / (added last so the /api routes take priority)
app.mount("/", StaticFiles(directory=REPO / "web", html=True), name="web")
