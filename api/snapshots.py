"""Configuration snapshots: save a device's running configuration on demand (one device, a site, a DCI or
an edge) and before every deploy; list them with the change since the one before; show one or the
difference between two; restore one (dry run first).

Snapshots are kept on automation1 only, outside the Git repository, readable by its owner only
(FABRIC_SNAPSHOTS, default ~/.local/state/fabric-platform/snapshots/<device>/<id>.cfg + .json).
Running configs hold password hashes and keys, so the API masks those before anything reaches the
browser; the stored files stay complete, so a restore puts them back exactly.

Devices are read through Ansible with the same inventories, logins and vault as the playbooks:
NX-OS (cisco.nxos), Arista EOS (arista.eos) and ASA firewalls (cisco.asa). NX-OS snapshots also save
a checkpoint file on the switch's bootflash, which is what an NX-OS restore rolls back to.
"""
import asyncio
import datetime
import difflib
import json
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

import yaml
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

REPO = Path(__file__).resolve().parent.parent
NETAUTO_BIN = Path(os.environ.get("FABRIC_NETAUTO_BIN", str(Path.home() / "netauto" / "bin")))
SNAPS = Path(os.environ.get("FABRIC_SNAPSHOTS", str(Path.home() / ".local/state/fabric-platform/snapshots")))
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
SNAP_ID = re.compile(r"^\d{8}-\d{6}(-\d+)?$")
TIMEOUT = 180

router = APIRouter(prefix="/api/snapshots")
_lock = asyncio.Lock()
run_lock: asyncio.Lock | None = None       # main.py hands over its playbook lock, so a restore never overlaps a deploy

MODULES = {"nxos": "cisco.nxos.nxos_command", "eos": "arista.eos.eos_command", "asa": "cisco.asa.asa_command"}

# Lines that change on every read, or that only describe the file: left out of deltas and diffs
VOLATILE = re.compile(r"^(!\s*(Time|Command|Running configuration last done|Startup config saved|device:|boot system)|"
                      r"!Time:|!Command:|!Running configuration|: Saved|: Serial Number|: Hardware|: end\s*$|"
                      r"Cryptochecksum:|ASA Version|\s*$)", re.I)
# Secrets: the value after these words is masked before text leaves the server
SECRET = re.compile(r"(?i)\b(password|secret|key-string|pre-shared-key|authentication-key|passphrase|community|"
                    r"auth (?:md5|sha\S*)|priv (?:aes\S*|des\S*)|key \d+|md5|sha512|pbkdf2|encrypted)\b.*$")


def _yaml(p: Path) -> dict:
    try:
        return yaml.safe_load(p.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _hosts(inv: dict) -> dict:
    out = {}

    def walk(g: dict):
        for h, v in (g.get("hosts") or {}).items():
            out.setdefault(h, {}).update(v or {})
        for c in (g.get("children") or {}).values():
            walk(c or {})
    walk(inv.get("all", inv))
    return out


def _meta(d: Path, kind: str) -> dict:
    m = {}
    for f in d.glob(f"group_vars/*/{kind}.yaml"):
        m.update(_yaml(f).get(kind) or {})
    return m


def devices() -> dict:
    """Every device the platform knows: name -> {folder, mgmt, platform, site, group}.
    A switch that appears in several folders (a border leaf in its fabric, a DCI and an edge) is read
    through its fabric."""
    out = {}

    def add(name, folder, mgmt, platform, site, group):
        if name not in out and NAME.match(name):
            out[name] = {"name": name, "folder": folder, "mgmt": mgmt, "platform": platform, "site": site, "group": group}

    for d in sorted((REPO / "fabrics").glob("*/inventory.yaml")):
        d = d.parent
        fab = {}
        for f in d.glob("group_vars/*/fabric.yaml"):
            fab.update(_yaml(f).get("fabric") or {})
        plat = fab.get("platform") or "nxos"
        for h, v in _hosts(_yaml(d / "inventory.yaml")).items():
            if v.get("ansible_host"):
                add(h, f"fabrics/{d.name}", v["ansible_host"], plat, d.name, f"fabric:{d.name}")
    for kind, root in (("dci", "dci"), ("edge", "edge")):
        for d in sorted((REPO / root).glob("*/inventory.yaml")):
            d = d.parent
            meta = _meta(d, kind)
            plat = meta.get("platform") or "nxos"
            for h, v in _hosts(_yaml(d / "inventory.yaml")).items():
                if not v.get("ansible_host"):
                    continue
                hv = _yaml(d / "host_vars" / f"{h}.yaml")
                p = "asa" if hv.get("edge_role") == "firewall" or "asa" in str(hv.get("ansible_network_os", "")) else plat
                site = meta.get("fabric") or d.name
                add(h, f"{root}/{d.name}", v["ansible_host"], p, site, f"{kind}:{d.name}")
    return out


# ---------- taking snapshots ----------
def _adhoc(folder: str, hosts: list[str], module: str, args: dict) -> dict:
    """Run one Ansible module on some hosts of a folder's inventory; {host: result}."""
    env = {**os.environ, "ANSIBLE_NOCOLOR": "1", "ANSIBLE_DEPRECATION_WARNINGS": "0", "ANSIBLE_LOAD_CALLBACK_PLUGINS": "1",
           "ANSIBLE_STDOUT_CALLBACK": "json", "PATH": f"{NETAUTO_BIN}:{os.environ.get('PATH', '')}"}
    r = subprocess.run([str(NETAUTO_BIN / "ansible"), ",".join(hosts), "-i", f"{folder}/inventory.yaml",
                        "-m", module, "-a", json.dumps(args)],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=TIMEOUT)
    try:
        return json.loads(r.stdout[r.stdout.index("{"):])["plays"][0]["tasks"][0]["hosts"]
    except Exception:
        # Ansible's raw output is never passed on: on some errors it can contain a password
        return {h: {"failed": True, "msg": f"no answer from Ansible (exit code {r.returncode})"} for h in hosts}


def _new_id(dev: str) -> str:
    base = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    sid, n = base, 1
    while (SNAPS / dev / f"{sid}.cfg").exists():
        n += 1
        sid = f"{base}-{n}"
    return sid


def take(names: list[str], reason: str, by: str = "manual") -> list[dict]:
    """Snapshot these devices now. Returns one result per device (ok or the error)."""
    all_dev = devices()
    unknown = [n for n in names if n not in all_dev]
    if unknown:
        raise HTTPException(404, f"Unknown device(s): {', '.join(unknown)}")
    SNAPS.mkdir(parents=True, exist_ok=True, mode=0o700)
    groups: dict[tuple, list[str]] = {}
    for n in names:
        d = all_dev[n]
        groups.setdefault((d["folder"], d["platform"]), []).append(n)
    results = []
    for (folder, plat), hosts in groups.items():
        res = _adhoc(folder, hosts, MODULES[plat], {"commands": ["show running-config"]})
        for h in hosts:
            r = res.get(h) or {"failed": True, "msg": "no result"}
            if r.get("failed") or r.get("unreachable") or not r.get("stdout"):
                results.append({"device": h, "ok": False, "error": str(r.get("msg") or "failed").splitlines()[0][:200]})
                continue
            text = str(r["stdout"][0]).rstrip() + "\n"
            sid = _new_id(h)
            ddir = SNAPS / h
            ddir.mkdir(parents=True, exist_ok=True, mode=0o700)
            cfg = ddir / f"{sid}.cfg"
            cfg.write_text(text)
            os.chmod(cfg, 0o600)
            meta = {"id": sid, "device": h, "site": all_dev[h]["site"], "group": all_dev[h]["group"], "platform": plat,
                    "folder": folder, "mgmt": all_dev[h]["mgmt"], "taken_at": datetime.datetime.now().isoformat(timespec="seconds"),
                    "reason": reason[:120], "by": by, "lines": len(_norm(text)), "checkpoint": None}
            if plat == "nxos":
                # The switch keeps its own copy, which is what a restore rolls back to (atomic, native)
                chk = f"fp_{h.replace('-', '_')}_{sid.replace('-', '_')}.chk"
                cr = _adhoc(folder, [h], "cisco.nxos.nxos_rollback", {"checkpoint_file": chk}).get(h) or {}
                meta["checkpoint"] = None if cr.get("failed") else f"bootflash:{chk}"
                if cr.get("failed"):
                    meta["checkpoint_error"] = str(cr.get("msg") or "failed").splitlines()[0][:200]
            (ddir / f"{sid}.json").write_text(json.dumps(meta, indent=1))
            results.append({"device": h, "ok": True, "id": sid, "lines": meta["lines"],
                            "checkpoint": meta["checkpoint"], "checkpoint_error": meta.get("checkpoint_error")})
    return results


# ---------- reading them ----------
def _norm(text: str) -> list[str]:
    return [l.rstrip() for l in text.splitlines() if not VOLATILE.match(l)]


@lru_cache(maxsize=512)
def _lines(path: str, mtime: float) -> tuple:
    return tuple(_norm(Path(path).read_text()))


def _load(dev: str, sid: str) -> tuple[dict, Path]:
    if not NAME.match(dev) or not SNAP_ID.match(sid):
        raise HTTPException(400, "Bad device or snapshot id")
    p = SNAPS / dev / f"{sid}.cfg"
    if not p.exists():
        raise HTTPException(404, f"No snapshot {sid} of {dev}")
    try:
        meta = json.loads((SNAPS / dev / f"{sid}.json").read_text())
    except (OSError, ValueError):
        meta = {"id": sid, "device": dev}
    return meta, p


def _norm_of(p: Path) -> tuple:
    return _lines(str(p), p.stat().st_mtime)


def mask(text: str) -> str:
    """Everything after a secret's keyword is hidden, to the end of the line (hashes, keys, communities)."""
    return "\n".join(SECRET.sub(lambda m: m.group(1) + " <masked>", l) for l in text.splitlines())


def _delta(a: tuple, b: tuple) -> dict:
    add = rem = 0
    for op in difflib.ndiff(a, b):
        if op.startswith("+ "):
            add += 1
        elif op.startswith("- "):
            rem += 1
    return {"added": add, "removed": rem}


def history(device: str | None = None, group: str | None = None) -> list[dict]:
    out = []
    if not SNAPS.exists():
        return out
    for ddir in sorted(p for p in SNAPS.iterdir() if p.is_dir()):
        if device and ddir.name != device:
            continue
        snaps = []
        for j in sorted(ddir.glob("*.json")):
            try:
                m = json.loads(j.read_text())
            except ValueError:
                continue
            if (ddir / f"{m.get('id')}.cfg").exists():
                snaps.append(m)
        snaps.sort(key=lambda m: m["id"])
        prev = None
        for m in snaps:
            if group and m.get("group") != group and m.get("site") != group:
                prev = m
                continue
            row = dict(m)
            if prev:
                row["previous"] = prev["id"]
                row["delta"] = _delta(_norm_of(ddir / f"{prev['id']}.cfg"), _norm_of(ddir / f"{m['id']}.cfg"))
            else:
                row["previous"], row["delta"] = None, None
            out.append(row)
            prev = m
    out.sort(key=lambda r: (r["id"], r["device"]), reverse=True)
    return out


# ---------- API ----------
class Take(BaseModel):
    devices: list[str] = []
    group: str | None = None        # fabric:<name>, dci:<name>, edge:<name> or site:<name>: every device in it
    reason: str = ""


@router.get("/devices")
def list_devices():
    devs = devices()
    latest = {}
    for r in history():
        latest.setdefault(r["device"], r)
    return {"devices": [{**d, "latest": latest.get(n)} for n, d in sorted(devs.items(), key=lambda x: (x[1]["site"], x[0]))],
            "store": str(SNAPS)}


@router.post("")
async def take_snapshots(body: Take):
    devs = devices()
    names = list(dict.fromkeys(body.devices))
    if body.group:
        kind, _, val = body.group.partition(":")
        names += [n for n, d in devs.items() if (d["group"] == body.group) or (kind == "site" and d["site"] == val)]
        names = list(dict.fromkeys(names))
    if not names:
        raise HTTPException(400, "Pick at least one device, or a site")
    if _lock.locked():
        raise HTTPException(409, "Snapshots are already being taken")
    async with _lock:
        res = await asyncio.to_thread(take, names, body.reason.strip() or "manual snapshot", "manual")
    return {"results": res}


@router.get("")
def list_snapshots(device: str | None = None, group: str | None = None):
    return {"snapshots": history(device, group)}


@router.get("/{device}/{sid}")
def show(device: str, sid: str):
    meta, p = _load(device, sid)
    return {**meta, "config": mask(p.read_text())}


@router.get("/{device}/{sid}/diff")
def diff(device: str, sid: str, against: str | None = None):
    """Difference from another snapshot of the same device (default: the one before), volatile lines left out."""
    meta, p = _load(device, sid)
    if not against:
        ids = sorted(j.stem for j in (SNAPS / device).glob("*.cfg"))
        i = ids.index(sid)
        if i == 0:
            return {"device": device, "from": None, "to": sid, "diff": "", "delta": None, "note": "This is the first snapshot of this device."}
        against = ids[i - 1]
    _, q = _load(device, against)
    a, b = _norm_of(q), _norm_of(p)
    text = "\n".join(difflib.unified_diff(list(a), list(b), f"{device} {against}", f"{device} {sid}", lineterm="", n=3))
    return {"device": device, "from": against, "to": sid, "diff": mask(text), "delta": _delta(a, b)}


@router.delete("/{device}/{sid}")
def delete(device: str, sid: str):
    meta, p = _load(device, sid)
    p.unlink()
    (SNAPS / device / f"{sid}.json").unlink(missing_ok=True)
    note = f" The checkpoint {meta['checkpoint']} stays on the switch." if meta.get("checkpoint") else ""
    return {"deleted": sid, "note": note.strip()}


@router.post("/{device}/{sid}/restore")
async def restore(device: str, sid: str, check: bool = True):
    """Put a snapshot back. check=true (default) is a dry run: nothing changes.
    EOS: the whole config is replaced in a config session (atomic; the dry run shows the exact difference).
    NX-OS: rollback to the checkpoint file saved on the switch with the snapshot (atomic, native).
    ASA: the snapshot's lines that are missing are added; lines on the firewall that the snapshot lacks are
    listed, not removed (the ASA has no atomic config replace)."""
    meta, p = _load(device, sid)
    plat = meta.get("platform")
    folder = meta.get("folder") or (devices().get(device) or {}).get("folder")
    if plat not in MODULES or not folder or not (REPO / folder / "inventory.yaml").exists():
        raise HTTPException(400, f"Cannot restore {device}: its platform or inventory is unknown")
    if plat == "nxos" and not meta.get("checkpoint"):
        raise HTTPException(400, f"This NX-OS snapshot has no checkpoint on the switch "
                                 f"({meta.get('checkpoint_error') or 'not saved'}), so it cannot be rolled back to")
    lock = run_lock or _lock
    if lock.locked():
        raise HTTPException(409, "A playbook is already running")
    # A clean copy to apply: the ASA's and EOS's own header and checksum lines are dropped
    work = SNAPS / ".restore"
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    src = work / f"{device}_{sid}.cfg"
    src.write_text("\n".join(l for l in p.read_text().splitlines() if not (plat == "asa" and VOLATILE.match(l))) + "\n")
    os.chmod(src, 0o600)
    cmd = [str(NETAUTO_BIN / "ansible-playbook"), "-i", f"{folder}/inventory.yaml", "playbooks/snapshot_restore.yaml",
           "--limit", device, "-e", json.dumps({"snap_file": str(src), "snap_platform": plat,
                                                "snap_checkpoint": (meta.get("checkpoint") or "").replace("bootflash:", "")})]
    if check:
        cmd.append("--check")
    env = {**os.environ, "PATH": f"{NETAUTO_BIN}:{os.environ.get('PATH', '')}", "ANSIBLE_FORCE_COLOR": "0", "PYTHONUNBUFFERED": "1"}

    async def stream():
        async with lock:
            yield f"Restore {device} to its snapshot of {meta.get('taken_at', sid)} ({'dry run' if check else 'for real'})\n$ "
            yield " ".join(cmd[:4] + ["--limit", device] + (["--check"] if check else [])) + "\n\n"
            if not check:
                yield "Taking a snapshot of the current config first, so this restore can be undone...\n"
                r = await asyncio.to_thread(take, [device], f"before restoring {sid}", "restore")
                yield (f"  saved as {r[0]['id']}\n\n" if r[0]["ok"] else f"  could not: {r[0]['error']} (going on)\n\n")
            proc = await asyncio.create_subprocess_exec(*cmd, cwd=REPO, env=env, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT)
            async for line in proc.stdout:
                yield line.decode(errors="replace")
            rc = await proc.wait()
            src.unlink(missing_ok=True)
            yield f"\n[finished, exit code {rc}]\n"
    return StreamingResponse(stream(), media_type="text/plain")


def before_deploy(folder: str, limit: str | None, playbook: str) -> list[dict]:
    """Snapshot every device a deploy is about to change (main.py calls this before a real run)."""
    devs = devices()
    inv = _hosts(_yaml(REPO / folder / "inventory.yaml"))
    names = [h for h, v in inv.items() if v.get("ansible_host") and h in devs and (not limit or h == limit)]
    # Only devices read through this folder's kind of access: a border leaf in an edge is read via its fabric
    return take(names, f"before {playbook}", "deploy") if names else []
