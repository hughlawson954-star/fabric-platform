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
import shutil
import subprocess
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from api import monitor, snapshots, ztp
from api.monitor import router as monitor_router, _hosts

REPO = Path(__file__).resolve().parent.parent
FABRICS = REPO / "fabrics"
DCIS = REPO / "dci"          # data centre interconnects: each joins two fabrics
EDGES = REPO / "edge"        # edges: a fabric's border switch to a firewall and the untrusted zone
CORPS = REPO / "corps"       # corporations: named groups of fabrics shown together on the operations page
NETAUTO_BIN = Path.home() / "netauto" / "bin"
ANSIBLE = NETAUTO_BIN / "ansible-playbook"

# Playbooks the API may run. day0 needs no sudo: it writes only to /srv/tftp and
# /srv/fabric-dhcp, which hugh owns (one-time setup), and checks every name, MAC and IP first.
PLAYBOOKS = ["day0", "underlay", "overlay", "tcam", "tenant", "validate"]
# Arista EOS fabrics (platform: eos in fabric.yaml), from the Arista fabric designer, over eAPI
EOS_PLAYBOOKS = ["eos_fabric", "eos_validate", "eos_day0"]
TESTS = REPO / "tests"      # test centre plans; an EOS plan holds the EOS switch login
DCI_PLAYBOOKS = ["dci", "dci_validate", "eos_dci", "eos_dci_validate", "eos_day0"]
EDGE_PLAYBOOKS = ["edge", "edge_validate", "eos_edge", "eos_edge_validate"]

# Files day0 writes outside the repo (see playbooks/day0.yaml)
TFTP_DIR = Path(os.environ.get("FABRIC_TFTP_DIR", "/srv/tftp"))
DHCP_DIR = Path(os.environ.get("FABRIC_DHCP_DIR", "/srv/fabric-dhcp"))
LEASES = Path(os.environ.get("FABRIC_LEASES", "/var/lib/misc/dnsmasq.leases"))
KNOWN_HOSTS = Path.home() / ".ssh" / "known_hosts"
HOSTNAME = re.compile(r"^[A-Za-z0-9-]{1,63}$")
IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

# Fabric names: lower case, digits, - and _
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")

# Files the designer may write, relative to fabrics/<name>/
ALLOWED = [
    re.compile(r"^inventory\.yaml$"),
    re.compile(r"^host_vars/[A-Za-z0-9_-]+\.yaml$"),
    re.compile(r"^group_vars/[a-z0-9_]+/fabric\.yaml$"),
    re.compile(r"^group_vars/[a-z0-9_]+/endpoints\.yaml$"),   # host ports, from the designer
    re.compile(r"^design\.json$"),            # the designer's form, so the fabric can be opened again
]

# Files the DCI page may write, relative to dci/<name>/
DCI_ALLOWED = [
    re.compile(r"^inventory\.yaml$"),
    re.compile(r"^host_vars/[A-Za-z0-9_-]+\.yaml$"),
    re.compile(r"^group_vars/[a-z0-9_]+/dci\.yaml$"),
    re.compile(r"^design\.json$"),
]

# Files the edge page may write, relative to edge/<name>/
EDGE_ALLOWED = [
    re.compile(r"^inventory\.yaml$"),
    re.compile(r"^host_vars/[A-Za-z0-9_-]+\.yaml$"),
    re.compile(r"^group_vars/[a-z0-9_]+/edge\.yaml$"),
    re.compile(r"^design\.json$"),
]

# Folders written by a page rather than by the fabric designer: kind -> (folder, allowed files, playbooks, label)
KINDS = {
    "dci": (DCIS, DCI_ALLOWED, DCI_PLAYBOOKS, "DCI"),
    "edge": (EDGES, EDGE_ALLOWED, EDGE_PLAYBOOKS, "edge"),
}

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
    login = []          # (source file, name to save it as)
    if body.copy_from and body.copy_from.startswith("tests:"):
        # The EOS login from a test centre plan: its eos connection.yaml and the vault beside it
        plan = body.copy_from[6:]
        if not NAME.match(plan):
            raise HTTPException(400, "Bad test plan name")
        conn = TESTS / plan / "group_vars" / "eos" / "connection.yaml"
        vault = next((v for v in (TESTS / plan / "group_vars" / "all" / "vault.yaml",
                                  TESTS / plan / "group_vars" / "eos" / "vault.yaml") if v.exists()), None)
        if not conn.exists():
            raise HTTPException(400, f"Test plan {plan} has no EOS login (group_vars/eos/connection.yaml)")
        login = [(conn, "connection.yaml")] + ([(vault, "vault.yaml")] if vault else [])
    elif body.copy_from:
        source = fabric_dir(body.copy_from)
        if source == d or not list(source.glob("group_vars/*/connection.yaml")):
            raise HTTPException(400, f"Cannot copy credentials from {body.copy_from}")
        src = next(source.glob("group_vars/*/connection.yaml")).parent
        login = [(src / f, f) for f in ("connection.yaml", "vault.yaml") if (src / f).exists()]
    for rel, text in body.files.items():
        path = d / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text.endswith("\n") else text + "\n")
    created = []
    if groups:
        # A new fabric needs credentials and an endpoints file before its playbooks can run
        g = d / "group_vars" / groups[0]
        for src_file, f in login:
            if not (g / f).exists():
                (g / f).write_bytes(src_file.read_bytes())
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
                "bgp_asn": hv.get("bgp_asn"), "border": bool(hv.get("border")),
                "p2p": [l.get("ip") for l in hv.get("p2p_links") or [] if l.get("ip")],
                "ports": [l.get("port") for l in hv.get("p2p_links") or [] if l.get("port")],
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
            "platform": (fab.get("fabric") or {}).get("platform") or "nxos",
            "underlay": (fab.get("fabric") or {}).get("underlay"),
            "bgp_asn": (fab.get("fabric") or {}).get("bgp_asn"),
            "vrfs": fab.get("tenant_vrfs") or [], "networks": fab.get("tenant_networks") or [],
            "switches": switches, "design": design,
            "has_credentials": bool(list(d.glob("group_vars/*/connection.yaml"))),
        })
    def designs(root: Path) -> list:
        out = []
        if root.exists():
            for d in sorted(p for p in root.iterdir() if (p / "design.json").exists()):
                try:
                    out.append({"name": d.name, "design": json.loads((d / "design.json").read_text())})
                except ValueError:
                    continue
        return out
    return {"fabrics": fabrics, "dcis": designs(DCIS), "edges": designs(EDGES), "corps": _corps()}


@app.post("/api/fabrics/{name}/run/{playbook}")
async def run_playbook(name: str, playbook: str, check: bool = True, limit: str | None = None):
    d = fabric_dir(name)
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No fabric called {name}")
    eos = _platform(d) == "eos"
    if playbook not in (EOS_PLAYBOOKS if eos else PLAYBOOKS):
        raise HTTPException(404, f"Unknown playbook {playbook} for {'an Arista' if eos else 'an NX-OS'} fabric")
    if limit is not None:
        hosts = _hosts(yaml.safe_load((d / "inventory.yaml").read_text()) or {})
        if limit not in hosts:
            raise HTTPException(400, f"{limit} is not a switch in {name}")
    return _run(f"fabrics/{name}/inventory.yaml", playbook, check, limit)


def _platform(d: Path) -> str:
    for f in d.glob("group_vars/*/fabric.yaml"):
        p = ((yaml.safe_load(f.read_text()) or {}).get("fabric") or {}).get("platform")
        if p:
            return p
    return "nxos"


class EosRender(BaseModel):
    fabric: dict
    host: dict
    template: str = "eos_fabric"      # or eos_edge_asa: the firewall of an Arista edge


@app.post("/api/eos/render")
def eos_render(body: EosRender):
    """The config eos_fabric sends to one switch, from the designer's values (nothing is saved)."""
    try:
        import jinja2
    except ImportError:
        raise HTTPException(501, "The config preview needs Jinja2 in the API's Python: ~/fabapi/bin/pip install jinja2")
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(REPO / "templates")), trim_blocks=True,
                             undefined=jinja2.StrictUndefined, autoescape=False)
    try:
        if body.template not in ("eos_fabric", "eos_edge_asa"):
            raise HTTPException(400, "Unknown template")
        return {"config": env.get_template(f"{body.template}.j2").render(**body.fabric, **body.host)}
    except jinja2.TemplateError as e:
        raise HTTPException(400, f"Template error: {e}")


# A real deploy first snapshots every device it is about to change (the snapshots page can put them back).
# Read-only playbooks, dry runs and day0 (which writes files on automation1 only) take none.
SNAP_BEFORE_DEPLOY = os.environ.get("FABRIC_SNAPSHOT_BEFORE_DEPLOY", "1") != "0"


def _snap_first(playbook: str, check: bool) -> bool:
    return SNAP_BEFORE_DEPLOY and not check and not playbook.endswith("day0") and not playbook.endswith("validate")


def _run(inventory: str, playbook: str, check: bool, limit: str | None = None):
    if run_lock.locked():
        raise HTTPException(409, "Another playbook is already running")

    cmd = [str(ANSIBLE), "-i", inventory, f"playbooks/{playbook}.yaml"]
    if limit and playbook.endswith("day0"):
        # day0 runs on automation1 itself, so --limit would leave it nothing to run on: name the switch instead
        cmd += ["-e", json.dumps({"only": limit})]
    elif limit:
        cmd += ["--limit", limit]
    if check:
        cmd.append("--check")
    env = {**os.environ,
           "PATH": f"{NETAUTO_BIN}:{os.environ.get('PATH', '')}",
           "ANSIBLE_FORCE_COLOR": "0",
           "PYTHONUNBUFFERED": "1"}

    async def stream():
        async with run_lock:
            if _snap_first(playbook, check):
                yield "Snapshot of each device before the deploy (undo from the Snapshots page):\n"
                try:
                    res = await asyncio.to_thread(snapshots.before_deploy, str(Path(inventory).parent), limit, playbook)
                    for r in res:
                        yield f"  {r['device']}: " + (f"saved {r['id']}" if r["ok"] else f"not saved ({r['error']})") + "\n"
                except Exception as e:      # a snapshot problem never blocks the deploy itself
                    yield f"  snapshots not taken: {e}\n"
                yield "\n"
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
    return _commit(f"fabrics/{name}", body)


def _commit(rel: str, body: Commit):
    msg = body.message.strip()
    if not msg or len(msg) > 200 or "\n" in msg:
        raise HTTPException(400, "The commit message must be one line of 1-200 characters")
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


# ---------- DCIs and edges: generated folders joining fabric switches to other devices ----------
def kind_dir(kind: str, name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, f"Bad {KINDS[kind][3]} name")
    return KINDS[kind][0] / name


def dci_dir(name: str) -> Path:
    return kind_dir("dci", name)


def _list(kind: str):
    root = KINDS[kind][0]
    return sorted(p.name for p in root.iterdir() if (p / "design.json").exists()) if root.exists() else []


def _get(kind: str, name: str):
    d = kind_dir(kind, name)
    if not (d / "design.json").exists():
        raise HTTPException(404, f"No {KINDS[kind][3]} called {name}")
    files = {str(p.relative_to(d)): p.read_text() for p in sorted(d.rglob("*"))
             if p.suffix in (".yaml", ".json") and p.name != "vault.yaml"}
    return {"name": name, "files": files}


def _save(kind: str, name: str, body: FabricFiles):
    d, allowed, _, label = kind_dir(kind, name), KINDS[kind][1], None, KINDS[kind][3]
    for rel, text in body.files.items():
        if not any(p.match(rel) for p in allowed):
            raise HTTPException(400, f"Not allowed to write {rel}")
        try:
            json.loads(text) if rel.endswith(".json") else yaml.safe_load(text)
        except (ValueError, yaml.YAMLError) as e:
            raise HTTPException(400, f"{rel} is not valid: {e}")
    groups = [rel.split("/")[1] for rel in body.files if rel.startswith("group_vars/")]
    if len(set(groups)) != 1:
        raise HTTPException(400, "Expected exactly one group_vars folder")
    g = d / "group_vars" / groups[0]
    source = None
    if not (g / "connection.yaml").exists():
        if not body.copy_from:
            raise HTTPException(400, f"A new {label} needs copy_from: the fabric to copy the switch login from")
        source = next(fabric_dir(body.copy_from).glob("group_vars/*/connection.yaml"), None)
        if not source:
            raise HTTPException(400, f"Fabric {body.copy_from} has no connection.yaml")
    # The folder is fully generated: switch files no longer in the design are removed
    removed = []
    for old in (d / "host_vars").glob("*.yaml") if (d / "host_vars").exists() else []:
        rel = f"host_vars/{old.name}"
        if rel not in body.files:
            old.unlink()
            removed.append(rel)
    for rel, text in body.files.items():
        path = d / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text.endswith("\n") else text + "\n")
    created = []
    if source:
        for f in ("connection.yaml", "vault.yaml"):
            if (source.parent / f).exists():
                (g / f).write_bytes((source.parent / f).read_bytes())
                created.append(f"group_vars/{groups[0]}/{f}")
    return {"saved": sorted(body.files), "created": created, "removed": removed}


def _krun(kind: str, name: str, playbook: str, check: bool):
    d = kind_dir(kind, name)
    if playbook not in KINDS[kind][2]:
        raise HTTPException(404, f"Unknown playbook {playbook}")
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No {KINDS[kind][3]} called {name}")
    if kind in ("edge", "dci"):
        # An Arista edge or DCI runs the eos_ playbooks only, an NX-OS one the others
        meta = {}
        for f in d.glob(f"group_vars/*/{kind}.yaml"):
            meta.update((yaml.safe_load(f.read_text()) or {}).get(kind) or {})
        if (meta.get("platform") == "eos") != playbook.startswith("eos_"):
            raise HTTPException(404, f"Unknown playbook {playbook} for this {KINDS[kind][3]}")
    return _run(f"{d.parent.name}/{name}/inventory.yaml", playbook, check)


@app.get("/api/dci")
def list_dci():
    return _list("dci")


@app.get("/api/dci/{name}")
def get_dci(name: str):
    return _get("dci", name)


@app.put("/api/dci/{name}")
def save_dci(name: str, body: FabricFiles):
    return _save("dci", name, body)


@app.post("/api/dci/{name}/run/{playbook}")
async def run_dci(name: str, playbook: str, check: bool = True):
    return _krun("dci", name, playbook, check)


@app.post("/api/dci/{name}/commit")
def commit_dci(name: str, body: Commit):
    dci_dir(name)
    return _commit(f"dci/{name}", body)


@app.get("/api/edge")
def list_edge():
    return _list("edge")


@app.get("/api/edge/{name}")
def get_edge(name: str):
    return _get("edge", name)


@app.put("/api/edge/{name}")
def save_edge(name: str, body: FabricFiles):
    return _save("edge", name, body)


@app.post("/api/edge/{name}/run/{playbook}")
async def run_edge(name: str, playbook: str, check: bool = True):
    return _krun("edge", name, playbook, check)


@app.post("/api/edge/{name}/commit")
def commit_edge(name: str, body: Commit):
    kind_dir("edge", name)
    return _commit(f"edge/{name}", body)


# ---------- Deleting a fabric or a DCI, with everything that belongs to it ----------
def _switches(d: Path) -> list[dict]:
    try:
        hosts = _hosts(yaml.safe_load((d / "inventory.yaml").read_text()) or {})
    except (OSError, yaml.YAMLError):
        return []
    return [{"name": n, "mgmt": v.get("ansible_host"), "mac": str(v.get("mac") or "").lower() or None}
            for n, v in hosts.items() if v.get("ansible_host")]


def _known(ip: str) -> bool:
    if not IPV4.match(str(ip)) or not KNOWN_HOSTS.exists():
        return False
    return subprocess.run(["ssh-keygen", "-F", ip, "-f", str(KNOWN_HOSTS)], capture_output=True).returncode == 0


def _leases(macs: set) -> list[str]:
    try:
        return [l for l in LEASES.read_text().splitlines() if len(l.split()) > 1 and l.split()[1].lower() in macs]
    except OSError:
        return []


def _tracked(rel: str) -> bool:
    return bool(git("ls-files", "--", rel).stdout.strip())


def _users_of(fabric: str) -> list[str]:
    """DCIs and edges built on this fabric."""
    out = []
    for kind, (root, _, _, label) in KINDS.items():
        if not root.exists():
            continue
        for d in sorted(p for p in root.iterdir() if (p / "design.json").exists()):
            try:
                ds = json.loads((d / "design.json").read_text())
            except ValueError:
                continue
            if fabric in (ds.get("fa"), ds.get("fb"), ds.get("fabric")):
                out.append(f"{label} {d.name}")
    return out


def _fabric_plan(name: str) -> dict:
    d = fabric_dir(name)
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No fabric called {name}")
    fab = {}
    for f in sorted(d.glob("group_vars/*/fabric.yaml")):
        fab.update(yaml.safe_load(f.read_text()) or {})
    title = str((fab.get("fabric") or {}).get("name") or name)
    sws = _switches(d)
    design = {}
    if (d / "design.json").exists():
        try:
            design = json.loads((d / "design.json").read_text())
        except ValueError:
            design = {}
    tftp = [str(TFTP_DIR / f"conf_{s['name'].lower()}.cfg") for s in sws
            if HOSTNAME.match(s["name"]) and (TFTP_DIR / f"conf_{s['name'].lower()}.cfg").exists()]
    dhcp = DHCP_DIR / f"{title.lower()}.hosts"
    macs = {s["mac"] for s in sws if s["mac"]}
    return {
        "kind": "fabric", "name": name, "title": title, "folder": f"fabrics/{name}",
        "files": sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()),
        "in_git": _tracked(f"fabrics/{name}"),
        "switches": sws,
        "tftp": tftp,
        "dhcp": str(dhcp) if HOSTNAME.match(title.lower()) and dhcp.exists() else None,
        "known_hosts": [s["mgmt"] for s in sws if _known(s["mgmt"])],
        "leases": _leases(macs),
        "released": {"mgmt": [s["mgmt"] for s in sws], "macs": sorted(macs),
                     "pools": {k: design.get(k) for k in ("mgmt", "lo0", "lo1", "p2p") if design.get(k)},
                     "bgp_asn": (fab.get("fabric") or {}).get("bgp_asn"),
                     "vrfs": [v.get("name") for v in fab.get("tenant_vrfs") or []]},
        "blocked_by": _users_of(name),
    }


def _kind_plan(kind: str, name: str) -> dict:
    """What deleting a DCI or an edge removes. The device it owns (the DCI switch, the firewall) is freed;
    the fabric's border switches are only borrowed."""
    d = kind_dir(kind, name)
    if not (d / "design.json").exists():
        raise HTTPException(404, f"No {KINDS[kind][3]} called {name}")
    sws = _switches(d)
    hv = {s["name"]: (yaml.safe_load((d / "host_vars" / f"{s['name']}.yaml").read_text()) or {})
          if (d / "host_vars" / f"{s['name']}.yaml").exists() else {} for s in sws}
    owned = [s for s in sws if hv[s["name"]].get("dci_role") == "core" or hv[s["name"]].get("edge_role") == "firewall"]
    try:
        design = json.loads((d / "design.json").read_text())
    except ValueError:
        design = {}
    return {
        "kind": kind, "name": name, "title": design.get("name") or name, "folder": f"{d.parent.name}/{name}",
        "files": sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()),
        "in_git": _tracked(f"{d.parent.name}/{name}"),
        "switches": sws,
        "known_hosts": [s["mgmt"] for s in owned if _known(s["mgmt"])],
        "released": {"mgmt": [s["mgmt"] for s in owned],
                     "pools": {"links": design.get("pool")},
                     "bgp_asn": design.get("asn") or design.get("fw_asn")},
        "left_on_switches": [s["name"] for s in sws],
        "blocked_by": [],
    }


def _dci_plan(name: str) -> dict:
    return _kind_plan("dci", name)


class Delete(BaseModel):
    confirm: str
    push: bool = False


def _forget_monitoring(d: Path, sws: list[dict], key: str):
    monitor._creds.pop(str(d), None)
    monitor._cache.pop(key, None)
    for k in [k for k in monitor._last_good if k in {s["name"] for s in sws} or str(k).startswith(f"{key}:")]:
        monitor._last_good.pop(k, None)
        monitor._fails.pop(k, None)
    for k in [k for k in monitor._pings if k[0] == d.name]:
        monitor._pings.pop(k, None)


def _delete(plan: dict, body: Delete, d: Path):
    if body.confirm != plan["name"]:
        raise HTTPException(400, f"Type the name ({plan['name']}) to confirm")
    if plan["blocked_by"]:
        raise HTTPException(409, f"Fabric {plan['name']} is used by {', '.join(plan['blocked_by'])}. "
                                 "Delete that first.")
    if run_lock.locked():
        raise HTTPException(409, "A playbook is running; try again when it has finished")
    done, errors = [], []
    for f in plan.get("tftp") or []:
        try:
            Path(f).unlink()
            done.append(f"Removed {f}")
        except OSError as e:
            errors.append(f"Could not remove {f}: {e.strerror}")
    if plan.get("dhcp"):
        try:
            Path(plan["dhcp"]).unlink()
            done.append(f"Removed the DHCP reservations {plan['dhcp']}")
        except OSError as e:
            errors.append(f"Could not remove {plan['dhcp']}: {e.strerror}")
    for ip in plan.get("known_hosts") or []:
        r = subprocess.run(["ssh-keygen", "-R", ip, "-f", str(KNOWN_HOSTS)], capture_output=True, text=True)
        (done if r.returncode == 0 else errors).append(
            f"Removed the saved SSH key of {ip}" if r.returncode == 0 else f"Could not remove the SSH key of {ip}")
    commit = None
    if plan["in_git"]:
        r = git("rm", "-r", "-q", "--", plan["folder"])
        if r.returncode:
            raise HTTPException(500, f"git rm failed: {r.stderr.strip()[-800:]}")
    if d.exists():
        shutil.rmtree(d)          # files that were never committed
    done.append(f"Removed {plan['folder']}/ ({len(plan['files'])} files)")
    if plan["in_git"]:
        # The commit only deletes files. The pre-commit hook checks that vault files are encrypted by
        # reading them, which fails for a deleted file, so skip the hook when every change is a deletion.
        staged = [l.split("\t")[0] for l in git("diff", "--cached", "--name-status", "--", plan["folder"]).stdout.splitlines() if l]
        skip = ["--no-verify"] if staged and all(x == "D" for x in staged) else []
        r = git("commit", "-q", *skip, "-m", f"Delete {plan['kind']} {plan['title']}", "--", plan["folder"])
        if r.returncode:
            errors.append("The files are removed but the commit failed: " + (r.stdout + r.stderr).strip()[-800:])
        else:
            commit = git("log", "-1", "--format=%h %s").stdout.strip()
            done.append(f"Committed {commit}")
            if body.push:
                p = git("push", "-u", "origin", "HEAD", timeout=90)
                (done if p.returncode == 0 else errors).append(
                    "Pushed to GitHub" if p.returncode == 0 else "The push failed: " + p.stderr.strip()[-800:])
    return {"deleted": plan["name"], "done": done, "errors": errors, "commit": commit}


@app.get("/api/fabrics/{name}/delete-plan")
def fabric_delete_plan(name: str):
    return _fabric_plan(name)


@app.delete("/api/fabrics/{name}")
def delete_fabric(name: str, body: Delete):
    plan = _fabric_plan(name)
    d = fabric_dir(name)
    res = _delete(plan, body, d)
    _forget_monitoring(d, plan["switches"], name)
    macs = plan["released"]["macs"]
    res["next"] = ([f"sudo systemctl restart dnsmasq   # dnsmasq forgets removed reservations only on a restart"]
                   + ([f"sudo sed -i '/{m}/Id' {LEASES}   # old lease of {m}" for m in macs if any(m in l.lower() for l in plan['leases'])]))
    return res


@app.get("/api/dci/{name}/delete-plan")
def dci_delete_plan(name: str):
    return _dci_plan(name)


@app.delete("/api/dci/{name}")
def delete_dci(name: str, body: Delete):
    plan = _dci_plan(name)
    d = dci_dir(name)
    res = _delete(plan, body, d)
    _forget_monitoring(d, plan["switches"], "dci:" + name)
    res["next"] = []
    return res


@app.get("/api/edge/{name}/delete-plan")
def edge_delete_plan(name: str):
    return _kind_plan("edge", name)


@app.delete("/api/edge/{name}")
def delete_edge(name: str, body: Delete):
    plan = _kind_plan("edge", name)
    d = kind_dir("edge", name)
    res = _delete(plan, body, d)
    _forget_monitoring(d, plan["switches"], "edge:" + name)
    res["next"] = []
    return res


# Monitoring (Phase 4): read-only switch status over NX-API
# ---------- Corporations: a name and a set of fabrics. The operations page shows them together, with
# every DCI that joins two of them and every edge built on one of them. Nothing on a switch changes. ----------
class Corp(BaseModel):
    title: str
    fabrics: list[str]


def corp_file(name: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name):
        raise HTTPException(400, "A corporation name is 1-40 lower-case letters, digits, - or _")
    return CORPS / f"{name}.yaml"


def _corps() -> list[dict]:
    out = []
    if CORPS.exists():
        for f in sorted(CORPS.glob("*.yaml")):
            try:
                c = yaml.safe_load(f.read_text()) or {}
            except yaml.YAMLError:
                continue
            out.append({"name": f.stem, "title": c.get("title") or f.stem, "fabrics": list(c.get("fabrics") or [])})
    return out


@app.get("/api/corps")
def list_corps():
    return _corps()


@app.put("/api/corps/{name}")
def save_corp(name: str, body: Corp):
    f = corp_file(name)
    title = body.title.strip()
    if not title or len(title) > 60 or "\n" in title:
        raise HTTPException(400, "The title is one line of 1-60 characters")
    fabs = list(dict.fromkeys(body.fabrics))
    if not fabs:
        raise HTTPException(400, "Pick at least one site")
    missing = [x for x in fabs if not (FABRICS / x / "inventory.yaml").exists()]
    if missing:
        raise HTTPException(400, f"No such fabric: {', '.join(missing)}")
    CORPS.mkdir(exist_ok=True)
    f.write_text(yaml.safe_dump({"title": title, "fabrics": fabs}, sort_keys=False))
    rel = f"corps/{name}.yaml"
    result = {"saved": rel, "commit": None}
    git("add", "--", rel)
    if git("diff", "--cached", "--quiet", "--", rel).returncode:
        done = git("commit", "-m", f"Corporation {title}: {', '.join(fabs)}", "--", rel)
        if done.returncode:
            result["commit_error"] = (done.stdout + done.stderr).strip()[-800:]
        else:
            result["commit"] = git("log", "-1", "--format=%h %s").stdout.strip()
    return result


@app.delete("/api/corps/{name}")
def delete_corp(name: str):
    f = corp_file(name)
    if not f.exists():
        raise HTTPException(404, f"No corporation {name}")
    rel = f"corps/{name}.yaml"
    if _tracked(rel):
        gone = git("rm", "-q", "--", rel)
        if gone.returncode:
            raise HTTPException(500, gone.stderr.strip())
        # only a deletion is staged here, so the vault hook has nothing to check
        done = git("commit", "--no-verify", "-m", f"Delete corporation {name}", "--", rel)
        if done.returncode:
            raise HTTPException(500, (done.stdout + done.stderr).strip()[-800:])
        return {"deleted": rel, "commit": git("log", "-1", "--format=%h %s").stdout.strip()}
    f.unlink()
    return {"deleted": rel, "commit": None}


app.include_router(monitor_router)


# The designer, served at / (added last so the /api routes take priority)
# Arista zero-touch provisioning: each booting switch fetches its own first-boot config
app.include_router(ztp.router)

# Configuration snapshots (web/snapshots.html); a restore waits for, and blocks, playbook runs
snapshots.run_lock = run_lock
app.include_router(snapshots.router)

# The test centre (web/tests.html), served here too so it no longer needs its own service on port 8001
from api.tests_api import router as tests_router   # noqa: E402
app.include_router(tests_router)

app.mount("/", StaticFiles(directory=REPO / "web", html=True), name="web")

