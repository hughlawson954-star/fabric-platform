"""Fabric monitoring (Phase 4, part 1): live switch, link and session state over NX-API.

Read-only. Every command sent to a switch is a fixed 'show' command in this file.
Credentials are asked from Ansible itself (ansible_user / ansible_password for the first switch),
so they are always the ones the playbooks use. They stay in memory on automation1 and are never
sent to the browser.
"""
import asyncio
import base64
import json
import os
import re
import subprocess
import time
from pathlib import Path

import httpx
import yaml
from fastapi import APIRouter, HTTPException

REPO = Path(__file__).resolve().parent.parent
FABRICS = REPO / "fabrics"
NETAUTO_BIN = Path.home() / "netauto" / "bin"
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")

# NX-API on the switches: HTTPS with the switch's self-signed certificate (lab only)
NXAPI_SCHEME = os.environ.get("FABRIC_NXAPI_SCHEME", "https")
NXAPI_PORT = os.environ.get("FABRIC_NXAPI_PORT", "")
CACHE_SECONDS = 15          # many browsers refreshing at once still poll each switch at most every 15 s
TIMEOUT = 30               # a busy Nexus 9000v can take a while to answer
FAILS_BEFORE_DOWN = 2      # one missed answer shows the last good data, marked stale
STALE_LIMIT = 180          # never show data older than this as current

COMMANDS = {
    "version": "show version",
    "resources": "show system resources",
    "interfaces": "show interface brief",
    "ospf": "show ip ospf neighbors",
    "bgp": "show bgp l2vpn evpn summary",
    "nve_peers": "show nve peers",
    "nve_vni": "show nve vni",
}

router = APIRouter()
_cache: dict[str, tuple[float, dict]] = {}
_locks: dict[str, asyncio.Lock] = {}
_creds: dict[str, tuple[str, str]] = {}
_last_good: dict[str, tuple[float, dict]] = {}   # switch -> (time, raw NX-API answer)
_fails: dict[str, int] = {}                      # switch -> failed reads in a row


# ---------- reading the fabric's files ----------
def _fabric_dir(name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, "Bad fabric name")
    d = FABRICS / name
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No fabric called {name}")
    return d


def _hosts(inv: dict) -> dict:
    """Every host in an inventory, with its vars and group names: {name: {vars}}."""
    out = {}

    def walk(group: dict, groups: list):
        for h, v in (group.get("hosts") or {}).items():
            out.setdefault(h, {"groups": []}).update(v or {})
            out[h]["groups"] += groups
        for g, child in (group.get("children") or {}).items():
            walk(child or {}, groups + [g])

    walk(inv.get("all", inv), [])
    return out


def _credentials(d: Path) -> tuple[str, str]:
    """Ask Ansible for ansible_user and ansible_password, exactly as the playbooks resolve them
    (group_vars, host_vars, vault, templates and precedence all included)."""
    if d.name in _creds:
        return _creds[d.name]
    hosts = [h for h, v in _hosts(yaml.safe_load((d / "inventory.yaml").read_text()) or {}).items()
             if v.get("ansible_host")]
    if not hosts:
        raise HTTPException(500, "No switches in the inventory")
    env = {**os.environ, "ANSIBLE_NOCOLOR": "1", "ANSIBLE_DEPRECATION_WARNINGS": "0",
           "PATH": f"{NETAUTO_BIN}:{os.environ.get('PATH', '')}"}
    r = subprocess.run(
        [str(NETAUTO_BIN / "ansible"), hosts[0], "-i", str(d / "inventory.yaml"),
         "-m", "ansible.builtin.debug", "-a", "msg={{ {'u': ansible_user | default('admin'), 'p': ansible_password | b64encode} }}"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    try:
        # Ad hoc output is "HOST | SUCCESS => { ...json... }"
        msg = json.loads(r.stdout[r.stdout.index("=>") + 2:])["msg"]
        # Ansible hides passwords in its output, so the password is asked for base64-encoded
        user, password = str(msg["u"]), base64.b64decode(msg["p"]).decode()
    except Exception:
        # Never echo Ansible's output here: on some errors it could contain the password
        raise HTTPException(500, f"Could not get the switch credentials from Ansible (exit code {r.returncode}). "
                                 f"Check: ansible {hosts[0]} -i fabrics/{d.name}/inventory.yaml -m ping")
    _creds[d.name] = (user, password)
    return _creds[d.name]


def _design(d: Path) -> dict:
    """Switches from the inventory plus their host_vars (role, links, peers)."""
    hosts = _hosts(yaml.safe_load((d / "inventory.yaml").read_text()) or {})
    switches = {}
    for name, v in hosts.items():
        if not v.get("ansible_host"):
            continue
        hv_file = d / "host_vars" / f"{name}.yaml"
        hv = yaml.safe_load(hv_file.read_text()) if hv_file.exists() else {}
        switches[name] = {"name": name, "mgmt": v["ansible_host"], **(hv or {})}
    return switches


# ---------- talking to a switch ----------
def _rows(data, key: str) -> list:
    """All ROW_<x> entries under key anywhere in NX-API JSON (one row comes back as a dict, many as a list)."""
    found = []
    if isinstance(data, dict):
        for k, v in data.items():
            if k == key:
                found += v if isinstance(v, list) else [v]
            else:
                found += _rows(v, key)
    elif isinstance(data, list):
        for item in data:
            found += _rows(item, key)
    return found


async def _nxapi_retry(client: httpx.AsyncClient, host: str, auth: tuple[str, str]) -> dict:
    """One retry after a short pause for timeouts and dropped connections (not for a refused password)."""
    try:
        return await _nxapi(client, host, auth)
    except (httpx.TimeoutException, httpx.TransportError):
        await asyncio.sleep(2)
        return await _nxapi(client, host, auth)


async def _nxapi(client: httpx.AsyncClient, host: str, auth: tuple[str, str]) -> dict:
    port = f":{NXAPI_PORT}" if NXAPI_PORT else ""
    body = [{"jsonrpc": "2.0", "method": "cli", "params": {"cmd": c, "version": 1}, "id": i + 1}
            for i, c in enumerate(COMMANDS.values())]
    url, headers = f"{NXAPI_SCHEME}://{host}{port}/ins", {"content-type": "application/json-rpc"}
    r = await client.post(url, json=body, auth=auth, headers=headers)
    if r.status_code == 401:
        r.raise_for_status()
    if r.status_code != 200:
        # NX-API rejects the whole batch if one command is invalid on this switch, for example
        # 'show ip ospf neighbors' before OSPF is configured. Ask each command on its own instead.
        out = {}
        for i, (key, cmd) in enumerate(COMMANDS.items()):
            one = await client.post(url, auth=auth, headers=headers, json=[
                {"jsonrpc": "2.0", "method": "cli", "params": {"cmd": cmd, "version": 1}, "id": 1}])
            if one.status_code == 401:
                one.raise_for_status()
            try:
                x = one.json()
                x = x[0] if isinstance(x, list) else x
                out[key] = (x.get("result") or {}).get("body") if one.status_code == 200 else None
            except ValueError:
                out[key] = None
        if all(v is None for v in out.values()):
            r.raise_for_status()      # nothing worked: report the original error
        return out
    replies = r.json()
    replies = replies if isinstance(replies, list) else [replies]
    by_id = {x.get("id"): x for x in replies}
    out = {}
    for i, key in enumerate(COMMANDS):
        x = by_id.get(i + 1, {})
        out[key] = (x.get("result") or {}).get("body") if "result" in x else None
    return out


def _port(name) -> str:
    """One spelling for interface names: NX-OS writes Eth1/1 in some outputs and Ethernet1/1 in others."""
    n = str(name or "").strip().lower().replace(" ", "")
    for long, short in (("ethernet", "eth"), ("loopback", "lo"), ("port-channel", "po")):
        if n.startswith(long):
            return short + n[len(long):]
    return n


def _why(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 401:
        return "NX-API refused the username or password"
    if isinstance(e, httpx.HTTPStatusError):
        return f"NX-API answered HTTP {e.response.status_code}"
    if isinstance(e, httpx.TimeoutException):
        return f"no answer within {TIMEOUT} s ({e.__class__.__name__})"
    return f"{e.__class__.__name__}: {e}" if str(e) else e.__class__.__name__


def _iface(st: dict, port: str):
    """An interface's state by design name, whatever spelling the switch used."""
    want = _port(port)
    return next((v for k, v in (st.get("interfaces") or {}).items() if _port(k) == want), None)


def _f(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _parse(raw: dict) -> dict:
    v = raw.get("version") or {}
    res = raw.get("resources") or {}
    idle = _f(res.get("cpu_state_idle"))
    mem_t, mem_u = _f(res.get("memory_usage_total")), _f(res.get("memory_usage_used"))
    return {
        "version": v.get("nxos_ver_str") or v.get("sys_ver_str"),
        "uptime": (f"{v.get('kern_uptm_days', 0)}d {v.get('kern_uptm_hrs', 0)}h {v.get('kern_uptm_mins', 0)}m"
                   if v else None),
        "cpu_pct": round(100 - idle, 1) if idle is not None else None,
        "mem_pct": round(100 * mem_u / mem_t, 1) if mem_t and mem_u is not None else None,
        "interfaces": {r.get("interface"): {"state": str(r.get("state", "")).lower(),
                                            "reason": r.get("state_rsn_desc") or r.get("state_rsn") or ""}
                       for r in _rows(raw.get("interfaces"), "ROW_interface") if r.get("interface")},
        "ospf": [{"rid": r.get("rid"), "state": str(r.get("state", "")).upper(), "intf": r.get("intf")}
                 for r in _rows(raw.get("ospf"), "ROW_nbr")],
        "bgp": [{"peer": r.get("neighborid"), "state": r.get("state"),
                 "prefixes": r.get("prefixreceived")}
                for r in _rows(raw.get("bgp"), "ROW_neighbor")],
        "nve_peers": [{"ip": r.get("peer-ip"), "state": r.get("peer-state")}
                      for r in _rows(raw.get("nve_peers"), "ROW_nve_peers")],
        "vnis": [{"vni": r.get("vni"), "state": r.get("vni-state"), "type": r.get("type"),
                  "flags": r.get("flags") or ""}
                 for r in _rows(raw.get("nve_vni"), "ROW_nve_vni")],
    }


# ---------- putting it together ----------
async def _poll(d: Path) -> dict:
    design = _design(d)
    auth = _credentials(d)
    names = sorted(design, key=lambda n: (design[n].get("role") != "spine", n))  # spines first
    leaves = [n for n in names if design[n].get("role") == "leaf"]

    async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
        results = await asyncio.gather(*[_nxapi_retry(client, design[n]["mgmt"], auth) for n in names],
                                       return_exceptions=True)

    switches = []
    for n, res in zip(names, results):
        sw = design[n]
        role = sw.get("role", "unknown")
        entry = {"name": n, "role": role, "mgmt": sw["mgmt"]}
        now = time.time()
        if isinstance(res, Exception):
            _fails[n] = _fails.get(n, 0) + 1
            last = _last_good.get(n)
            if _fails[n] < FAILS_BEFORE_DOWN and last and now - last[0] < STALE_LIMIT:
                # One missed answer: keep showing the last good data, clearly marked
                entry["stale"] = {"age": round(now - last[0]), "error": _why(res)}
                res = last[1]
        else:
            _fails[n] = 0
            _last_good[n] = (now, res)
        if isinstance(res, Exception):
            err = _why(res)
            entry.update(reachable=False, status="down", problems=[f"Not reachable over NX-API: {err}"])
            switches.append(entry)
            continue
        st = _parse(res)
        entry.update(reachable=True, **st)
        links = sw.get("p2p_links") or []
        peers = sw.get("evpn_peers") or []
        problems = []
        for l in links:
            i = _iface(st, l["port"])
            if not i or i["state"] != "up":
                problems.append(f"{l['port']} to {l['peer']} is {i['state'] if i else 'missing'}"
                                + (f" ({i['reason']})" if i and i.get("reason") else ""))
        full = sum(1 for o in st["ospf"] if o["state"].startswith("FULL"))
        est = sum(1 for b in st["bgp"] if str(b["state"]).lower() == "established")
        entry["expected"] = {"ospf": len(links), "bgp": len(peers)}
        entry["counts"] = {"ospf": full, "bgp": est}
        if full < len(links):
            problems.append(f"OSPF {full} of {len(links)} neighbors FULL")
        if est < len(peers):
            problems.append(f"BGP EVPN {est} of {len(peers)} sessions Established")
        if role == "leaf":
            want = len(leaves) - 1
            up = sum(1 for p in st["nve_peers"] if str(p["state"]).lower() == "up")
            vni_up = sum(1 for v in st["vnis"] if str(v["state"]).lower() == "up")
            entry["expected"].update(nve_peers=want, vnis=len(st["vnis"]))
            entry["counts"].update(nve_peers=up, vnis=vni_up)
            if up < want:
                problems.append(f"NVE {up} of {want} peers Up")
            if not st["vnis"]:
                problems.append("No VNIs (is nve1 missing?)")
            elif vni_up < len(st["vnis"]):
                problems.append(f"VNIs {vni_up} of {len(st['vnis'])} Up")
        entry["fabric_ports"] = [l["port"] for l in links]
        entry["problems"] = problems
        entry["status"] = "degraded" if problems else "ok"
        switches.append(entry)

    # Links, once each, from the spine's side; up only if both ends are up and OSPF is FULL on both
    by = {s["name"]: s for s in switches}
    links, seen = [], set()
    for s in switches:
        for l in design[s["name"]].get("p2p_links") or []:
            key = tuple(sorted([(s["name"], l["port"]), (l["peer"], l["peer_port"])]))
            if key in seen:
                continue
            seen.add(key)
            a, b = s, by.get(l["peer"], {})
            ends = []
            for sw, port in ((a, l["port"]), (b, l["peer_port"])):
                if not sw.get("reachable"):
                    ends.append(None)
                    continue
                i = _iface(sw, port)
                ospf = any(_port(o["intf"]) == _port(port) and o["state"].startswith("FULL") for o in sw["ospf"])
                ends.append((i and i["state"] == "up", ospf))
            if None in ends:
                state, why = "unknown", "a switch is not reachable"
            elif not all(e[0] for e in ends):
                state, why = "down", "interface down"
            elif not all(e[1] for e in ends):
                state, why = "degraded", "up, but OSPF not FULL"
            else:
                state, why = "up", ""
            links.append({"a": s["name"], "a_port": l["port"], "b": l["peer"], "b_port": l["peer_port"],
                          "state": state, "reason": why})

    def got(k):
        return sum(sw.get("counts", {}).get(k, 0) for sw in switches)

    expect = {  # from the design, so an unreachable switch still counts as missing sessions
        "ospf": sum(len(sw.get("p2p_links") or []) for sw in design.values()),
        "bgp": sum(len(sw.get("evpn_peers") or []) for sw in design.values()),
        "nve_peers": len(leaves) * max(len(leaves) - 1, 0),
        "vnis": sum(sw.get("expected", {}).get("vnis", 0) for sw in switches),
    }
    summary = {
        "switches": (sum(1 for s in switches if s.get("reachable")), len(switches)),
        "healthy": sum(1 for s in switches if s.get("status") == "ok"),
        "links": (sum(1 for l in links if l["state"] == "up"), len(links)),
        **{k: (got(k), expect[k]) for k in expect},
    }
    return {"fabric": d.name, "polled_at": time.time(), "summary": summary,
            "switches": switches, "links": links}


@router.get("/api/fabrics/{name}/status")
async def fabric_status(name: str, fresh: bool = False):
    d = _fabric_dir(name)
    lock = _locks.setdefault(name, asyncio.Lock())
    async with lock:
        hit = _cache.get(name)
        if hit and not fresh and time.time() - hit[0] < CACHE_SECONDS:
            data = hit[1]
        else:
            data = await _poll(d)
            _cache[name] = (time.time(), data)
    return {**data, "age": round(time.time() - data["polled_at"], 1)}
