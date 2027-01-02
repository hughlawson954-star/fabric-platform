"""Fabric monitoring (Phase 4, part 1): live switch, link and session state over NX-API,
and over eAPI for Arista EOS fabrics (platform: eos in fabric.yaml).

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
from collections import deque
from pathlib import Path

import httpx
import yaml
from fastapi import APIRouter, HTTPException

REPO = Path(__file__).resolve().parent.parent
FABRICS = REPO / "fabrics"
DCIS = REPO / "dci"
EDGES = REPO / "edge"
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

# The DCI view: switch health, the DCI interfaces and the eBGP session in every tenant VRF
DCI_COMMANDS = {
    "version": "show version",
    "resources": "show system resources",
    "interfaces": "show interface brief",
    "bgp_vrf": "show bgp vrf all ipv4 unicast summary",
}

PING_HISTORY = 120          # samples kept per ping pair (one per status read: about an hour at 30 s)
IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
VRF = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")

router = APIRouter()
_pings: dict[tuple, deque] = {}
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
    key = str(d)
    if key in _creds:
        return _creds[key]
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
                                 f"Check: ansible {hosts[0]} -i {d.relative_to(REPO)}/inventory.yaml -m ping")
    _creds[key] = (user, password)
    return _creds[key]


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


async def _nxapi_retry(client: httpx.AsyncClient, host: str, auth: tuple[str, str], commands: dict = COMMANDS) -> dict:
    """One retry after a short pause for timeouts and dropped connections (not for a refused password)."""
    try:
        return await _nxapi(client, host, auth, commands)
    except (httpx.TimeoutException, httpx.TransportError):
        await asyncio.sleep(2)
        return await _nxapi(client, host, auth, commands)


async def _nxapi(client: httpx.AsyncClient, host: str, auth: tuple[str, str], commands: dict = COMMANDS) -> dict:
    COMMANDS_ = commands
    port = f":{NXAPI_PORT}" if NXAPI_PORT else ""
    body = [{"jsonrpc": "2.0", "method": "cli", "params": {"cmd": c, "version": 1}, "id": i + 1}
            for i, c in enumerate(COMMANDS_.values())]
    url, headers = f"{NXAPI_SCHEME}://{host}{port}/ins", {"content-type": "application/json-rpc"}
    r = await client.post(url, json=body, auth=auth, headers=headers)
    if r.status_code == 401:
        r.raise_for_status()
    if r.status_code != 200:
        # NX-API rejects the whole batch if one command is invalid on this switch, for example
        # 'show ip ospf neighbors' before OSPF is configured. Ask each command on its own instead.
        out = {}
        for i, (key, cmd) in enumerate(COMMANDS_.items()):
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
    for i, key in enumerate(COMMANDS_):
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


def _keep(key: str, res, now: float):
    """Remember good answers; after one failed read return the last good one (and how old it is)."""
    stale = None
    if isinstance(res, Exception):
        _fails[key] = _fails.get(key, 0) + 1
        last = _last_good.get(key)
        if _fails[key] < FAILS_BEFORE_DOWN and last and now - last[0] < STALE_LIMIT:
            stale = {"age": round(now - last[0]), "error": _why(res)}
            res = last[1]
    else:
        _fails[key] = 0
        _last_good[key] = (now, res)
    return res, stale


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
        entry = {"name": n, "role": role, "mgmt": sw["mgmt"], "border": bool(sw.get("border"))}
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


# ---------- Arista EOS fabrics, over eAPI ----------
EAPI_PORT = os.environ.get("FABRIC_EAPI_PORT", "")
EOS_COMMANDS = {
    "version": "show version",
    "cpu": "show processes top once",
    "interfaces": "show interfaces description",
    "underlay": "show ip bgp summary",
    "bgp": "show bgp evpn summary",
    "vteps": "show vxlan vtep",
    "vxlan": "show interfaces Vxlan1",
}
EOS_LABELS = {"os": "EOS", "ospf": "Underlay BGP Established", "ospf_short": "Underlay",
              "ospf_detail": "Underlay BGP sessions", "ospf_link": "up, but underlay BGP not Established",
              "bgp": "BGP EVPN sessions", "nve_peers": "VXLAN VTEPs seen", "nve_short": "VTEPs",
              "vnis": "Tenant VRFs on VXLAN", "vni_short": "VRFs", "degraded": "Up, underlay BGP not Established"}


def _platform(d: Path) -> str:
    for f in d.glob("group_vars/*/fabric.yaml"):
        p = ((yaml.safe_load(f.read_text()) or {}).get("fabric") or {}).get("platform")
        if p:
            return p
    return "nxos"


def _tenant_vrfs(d: Path) -> list:
    for f in d.glob("group_vars/*/fabric.yaml"):
        v = (yaml.safe_load(f.read_text()) or {}).get("tenant_vrfs")
        if v:
            return [x["name"] for x in v]
    return []


def _eapi_url(host: str) -> str:
    return f"https://{host}{':' + EAPI_PORT if EAPI_PORT else ''}/command-api"


async def _eapi(client: httpx.AsyncClient, host: str, auth: tuple[str, str], commands: dict = EOS_COMMANDS) -> dict:
    """All the commands in one eAPI call. EOS stops a batch at the first command it rejects
    (for example show vxlan vtep on a spine), so then each command is asked on its own."""
    url = _eapi_url(host)

    async def run(cmds):
        r = await client.post(url, auth=auth, json={"jsonrpc": "2.0", "method": "runCmds", "id": 1,
                                                    "params": {"version": 1, "cmds": cmds, "format": "json"}})
        if r.status_code == 401:
            r.raise_for_status()
        r.raise_for_status()
        return r.json()

    j = await run(list(commands.values()))
    if "result" in j:
        return dict(zip(commands, j["result"]))
    out = {}
    for key, cmd in commands.items():
        try:
            one = await run([cmd])
            out[key] = (one.get("result") or [None])[0]
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                raise
            out[key] = None
    if all(v is None for v in out.values()):
        raise httpx.HTTPStatusError("eAPI answered with errors only", request=None, response=httpx.Response(500))
    return out


async def _eapi_retry(client, host, auth, commands=EOS_COMMANDS):
    try:
        return await _eapi(client, host, auth, commands)
    except (httpx.TimeoutException, httpx.TransportError):
        await asyncio.sleep(2)
        return await _eapi(client, host, auth, commands)


def _eos_parse(raw: dict, links: list) -> dict:
    v = raw.get("version") or {}
    up = _f(v.get("uptime"))
    mem_t, mem_f = _f(v.get("memTotal")), _f(v.get("memFree"))
    cpu = (((raw.get("cpu") or {}).get("cpuInfo") or {}).get("%Cpu(s)") or {})
    idle = _f(cpu.get("idle"))
    port_of = {l["peer_ip"]: l["port"] for l in links}
    under = (((raw.get("underlay") or {}).get("vrfs") or {}).get("default") or {}).get("peers") or {}
    evpn = (((raw.get("bgp") or {}).get("vrfs") or {}).get("default") or {}).get("peers") or {}
    vx = (((raw.get("vxlan") or {}).get("interfaces") or {}).get("Vxlan1")) or {}
    vx_up = str(vx.get("lineProtocolStatus", "")).lower() == "up"
    return {
        "version": v.get("version"),
        "uptime": f"{int(up // 86400)}d {int(up % 86400 // 3600)}h {int(up % 3600 // 60)}m" if up is not None else None,
        "cpu_pct": round(100 - idle, 1) if idle is not None else None,
        "mem_pct": round(100 * (mem_t - mem_f) / mem_t, 1) if mem_t and mem_f is not None else None,
        "interfaces": {n: {"state": "up" if str(i.get("lineProtocolStatus", "")).lower() == "up" else
                           str(i.get("interfaceStatus", "down")).lower(), "reason": i.get("description", "")}
                       for n, i in ((raw.get("interfaces") or {}).get("interfaceDescriptions") or {}).items()},
        # The underlay is eBGP here; it fills the same slot as OSPF on NX-OS so the page shows both the same way
        "ospf": [{"rid": ip, "state": p.get("peerState"),
                  "intf": port_of.get(ip, "-")} for ip, p in under.items()],
        "bgp": [{"peer": ip, "state": p.get("peerState"), "prefixes": p.get("prefixReceived")} for ip, p in evpn.items()],
        "nve_peers": [{"ip": ip, "state": "Up"} for ip in ((raw.get("vteps") or {}).get("vteps") or [])],
        "vnis": [{"vni": vni, "type": f"L3 ({vrf})", "state": "Up" if vx_up else "Down", "flags": ""}
                 for vrf, vni in (vx.get("vrfToVniMap") or {}).items()],
    }


async def _poll_eos(d: Path) -> dict:
    design = _design(d)
    auth = _credentials(d)
    vrfs = _tenant_vrfs(d)
    order = {"spine": 0, "leaf": 1, "gateway": 2}
    names = sorted(design, key=lambda n: (order.get(design[n].get("role"), 3), n))
    async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
        results = await asyncio.gather(*[_eapi_retry(client, design[n]["mgmt"], auth) for n in names],
                                       return_exceptions=True)
    switches = []
    for n, res in zip(names, results):
        sw = design[n]
        role = sw.get("role", "unknown")
        entry = {"name": n, "role": role, "mgmt": sw["mgmt"], "border": False}   # the edge marks its own leaf
        res, stale = _keep(n, res, time.time())
        if stale:
            entry["stale"] = stale
        if isinstance(res, Exception):
            err = _why(res).replace("NX-API", "eAPI")
            entry.update(reachable=False, status="down", problems=[f"Not reachable over eAPI: {err}"])
            switches.append(entry)
            continue
        links = sw.get("p2p_links") or []
        peers = sw.get("evpn_peers") or []
        st = _eos_parse(res, links)
        entry.update(reachable=True, **st)
        problems = []
        for l in links:
            i = _iface(st, l["port"])
            if not i or i["state"] != "up":
                problems.append(f"{l['port']} to {l['peer']} is {i['state'] if i else 'missing'}")
        want_u = {l["peer_ip"] for l in links}
        est_u = sum(1 for o in st["ospf"] if o["rid"] in want_u and o["state"] == "Established")
        want_e = {p["ip"] for p in peers}
        est_e = sum(1 for b in st["bgp"] if b["peer"] in want_e and b["state"] == "Established")
        entry["expected"] = {"ospf": len(want_u), "bgp": len(want_e)}
        entry["counts"] = {"ospf": est_u, "bgp": est_e}
        for o in st["ospf"]:
            if o["rid"] in want_u and not o["state"] == "Established":
                problems.append(f"Underlay BGP to {o['rid']} ({o['intf']}) is {o['state']}")
        missing = want_u - {o["rid"] for o in st["ospf"]}
        if missing:
            problems.append("No underlay BGP session to " + ", ".join(sorted(missing)))
        if est_e < len(want_e):
            down = sorted(want_e - {b["peer"] for b in st["bgp"] if b["state"] == "Established"})
            names_down = [next((p["name"] for p in peers if p["ip"] == ip), ip) for ip in down]
            problems.append(f"BGP EVPN {est_e} of {len(want_e)} Established (not: {', '.join(names_down)})")
        if role in ("leaf", "gateway"):
            vni_up = sum(1 for v in st["vnis"] if v["state"] == "Up")
            # Which VTEPs a switch sees depends on the routes in use, so they are shown, not judged
            entry["expected"].update(nve_peers=len(st["nve_peers"]), vnis=len(vrfs))
            entry["counts"].update(nve_peers=len(st["nve_peers"]), vnis=vni_up)
            if vni_up < len(vrfs):
                problems.append(f"Tenant VRFs on Vxlan1: {vni_up} of {len(vrfs)} up")
        entry["fabric_ports"] = [l["port"] for l in links]
        entry["problems"] = problems
        entry["status"] = "degraded" if problems else "ok"
        switches.append(entry)

    # Links once each. A link to a switch outside this fabric (a DCI router) is judged from this end only.
    by = {s["name"]: s for s in switches}
    links, seen = [], set()
    for s in switches:
        for l in design[s["name"]].get("p2p_links") or []:
            key = tuple(sorted([(s["name"], l["port"]), (l["peer"], l["peer_port"])]))
            if key in seen:
                continue
            seen.add(key)
            ends = []
            for name, port in ((s["name"], l["port"]), (l["peer"], l["peer_port"])):
                sw = by.get(name)
                if sw is None:
                    continue                      # outside this fabric
                if not sw.get("reachable"):
                    ends.append(None)
                    continue
                i = _iface(sw, port)
                ok = any(o["intf"] == port and o["state"] == "Established" for o in sw["ospf"])
                ends.append((bool(i and i["state"] == "up"), ok))
            if None in ends:
                state, why = "unknown", "a switch is not reachable"
            elif not all(e[0] for e in ends):
                state, why = "down", "interface down"
            elif not all(e[1] for e in ends):
                state, why = "degraded", EOS_LABELS["ospf_link"]
            else:
                state, why = "up", ""
            links.append({"a": s["name"], "a_port": l["port"], "b": l["peer"], "b_port": l["peer_port"],
                          "state": state, "reason": why + ("" if l["peer"] in by else " (outside this fabric: checked from this end)").strip()})

    def got(k):
        return sum(sw.get("counts", {}).get(k, 0) for sw in switches)
    vx = [n for n in names if design[n].get("role") in ("leaf", "gateway")]
    expect = {
        "ospf": sum(len(sw.get("p2p_links") or []) for sw in design.values()),
        "bgp": sum(len(sw.get("evpn_peers") or []) for sw in design.values()),
        "nve_peers": got("nve_peers"),
        "vnis": len(vx) * len(vrfs),
    }
    summary = {
        "switches": (sum(1 for s in switches if s.get("reachable")), len(switches)),
        "healthy": sum(1 for s in switches if s.get("status") == "ok"),
        "links": (sum(1 for l in links if l["state"] == "up"), len(links)),
        **{k: (got(k), expect[k]) for k in expect},
    }
    return {"fabric": d.name, "platform": "eos", "labels": EOS_LABELS, "polled_at": time.time(),
            "summary": summary, "switches": switches, "links": links}


# ---------- DCI ----------
def _dci_dir(name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, "Bad DCI name")
    d = DCIS / name
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No DCI called {name}")
    return d


def _bgp_vrf(raw) -> dict:
    """{(vrf, neighbor ip): {state, prefixes, uptime, asn}} from 'show bgp vrf all ipv4 unicast summary'."""
    out = {}
    for v in _rows(raw, "ROW_vrf"):
        vrf = v.get("vrf-name-out")
        for n in _rows(v, "ROW_neighbor"):
            out[(vrf, n.get("neighborid"))] = {"state": n.get("state"), "prefixes": n.get("prefixreceived"),
                                               "uptime": n.get("time"), "asn": n.get("neighboras")}
    return out


async def _poll_dci(d: Path) -> dict:
    design = _design(d)
    meta = {}
    for f in sorted(d.glob("group_vars/*/dci.yaml")):
        meta.update((yaml.safe_load(f.read_text()) or {}).get("dci") or {})
    auth = _credentials(d)
    names = sorted(design, key=lambda n: (design[n].get("dci_role") == "core", n))
    async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
        results = await asyncio.gather(*[_nxapi_retry(client, design[n]["mgmt"], auth, DCI_COMMANDS) for n in names],
                                       return_exceptions=True)
    now = time.time()
    switches, state = [], {}
    for n, res in zip(names, results):
        sw = design[n]
        res, stale = _keep(f"dci:{d.name}:{n}", res, now)
        entry = {"name": n, "role": sw.get("dci_role", "unknown"), "mgmt": sw["mgmt"], "asn": sw.get("bgp_asn")}
        if stale:
            entry["stale"] = stale
        if isinstance(res, Exception):
            entry.update(reachable=False, status="down", problems=[f"Not reachable over NX-API: {_why(res)}"])
            switches.append(entry)
            continue
        st = _parse(res)
        bgp = _bgp_vrf(res.get("bgp_vrf"))
        state[n] = (st, bgp)
        ports = sorted({l["port"] for l in sw.get("dci_links") or []})
        subs = [f"{l['port']}.{l['dot1q']}" for l in sw.get("dci_links") or []]
        entry.update(reachable=True, version=st["version"], uptime=st["uptime"], cpu_pct=st["cpu_pct"],
                     mem_pct=st["mem_pct"],
                     interfaces={k: v for k, v in st["interfaces"].items()
                                 if _port(k) in {_port(p) for p in ports + subs}},
                     sessions=[{"vrf": l["vrf"], "peer": l["peer"], "peer_ip": l["peer_ip"],
                                **(bgp.get((l["vrf"], l["peer_ip"])) or {"state": "not configured"})}
                               for l in sw.get("dci_links") or []])
        problems = []
        for p in ports + subs:
            i = _iface(st, p)
            if not i or i["state"] != "up":
                problems.append(f"{p} is {i['state'] if i else 'missing'}" + (f" ({i['reason']})" if i and i.get("reason") else ""))
        for x in entry["sessions"]:
            if str(x["state"]).lower() != "established":
                problems.append(f"eBGP {x['vrf']} to {x['peer']} ({x['peer_ip']}) is {x['state']}")
            elif str(x.get("prefixes") or "0") == "0":
                problems.append(f"eBGP {x['vrf']} to {x['peer']} is up but receives no routes")
        entry["problems"] = problems
        entry["status"] = "degraded" if problems else "ok"
        switches.append(entry)

    # One entry per DCI link (border switch to DCI switch), with a row per tenant
    links = []
    for b in [n for n in names if design[n].get("dci_role") == "border"]:
        bl = design[b].get("dci_links") or []
        if not bl:
            continue
        core = bl[0]["peer"]
        cl = [l for l in design.get(core, {}).get("dci_links") or [] if l["peer"] == b]
        bport, cport = bl[0]["port"], (cl[0]["port"] if cl else "?")
        tenants = []
        for l in bl:
            c = next((x for x in cl if x["vrf"] == l["vrf"]), None)
            row = {"vrf": l["vrf"], "dot1q": l["dot1q"], "a_ip": l["ip"], "b_ip": l["peer_ip"],
                   "a_sub": f"{bport}.{l['dot1q']}", "b_sub": f"{cport}.{l['dot1q']}"}
            for side, sw_name, ip_peer, sub in (("a", b, l["peer_ip"], row["a_sub"]), ("b", core, l["ip"], row["b_sub"])):
                if sw_name in state:
                    st, bgp = state[sw_name]
                    i = _iface(st, sub)
                    row[f"{side}_if"] = i["state"] if i else "missing"
                    row[f"{side}_bgp"] = bgp.get((l["vrf"], ip_peer)) or {"state": "not configured"}
                else:
                    row[f"{side}_if"] = "unknown"
                    row[f"{side}_bgp"] = {"state": "unknown"}
            tenants.append(row)
        ends = []
        for sw_name, port in ((b, bport), (core, cport)):
            if sw_name not in state:
                ends.append(None)
                continue
            i = _iface(state[sw_name][0], port)
            ends.append(bool(i and i["state"] == "up"))
        est = sum(1 for t in tenants for k in ("a_bgp", "b_bgp") if str(t[k].get("state")).lower() == "established")
        if None in ends:
            st_, why = "unknown", "a switch is not reachable"
        elif not all(ends):
            st_, why = "down", "interface down"
        elif est < 2 * len(tenants):
            st_, why = "degraded", f"{est} of {2 * len(tenants)} eBGP session ends Established"
        else:
            st_, why = "up", ""
        links.append({"a": b, "a_port": bport, "b": core, "b_port": cport, "state": st_, "reason": why,
                      "tenants": tenants})

    pings = await _dci_pings(d, design, auth, {s["name"] for s in switches if s.get("reachable")}, now)
    for p in pings:
        sw = next(s for s in switches if s["name"] == p["src"])
        if p.get("error"):
            sw.setdefault("problems", []).append(f"Ping {p['vrf']} to {p['dst']} ({p['dst_ip']}): {p['error']}")
        elif p.get("loss"):
            sw.setdefault("problems", []).append(f"Ping {p['vrf']} to {p['dst']}: {p['loss']:g}% loss")
        if sw.get("problems") and sw.get("status") == "ok":
            sw["status"] = "degraded"

    sessions = [x for s in switches for x in s.get("sessions") or []]
    expected = sum(len(design[n].get("dci_links") or []) for n in names)
    summary = {
        "switches": (sum(1 for s in switches if s.get("reachable")), len(switches)),
        "healthy": sum(1 for s in switches if s.get("status") == "ok"),
        "links": (sum(1 for l in links if l["state"] == "up"), len(links)),
        "rtt": max((p["avg"] for p in pings if p.get("avg") is not None), default=None),
        "subifs": (sum(1 for l in links for t in l["tenants"] for k in ("a_if", "b_if") if t[k] == "up"),
                   sum(2 * len(l["tenants"]) for l in links)),
        "sessions": (sum(1 for x in sessions if str(x.get("state")).lower() == "established"), expected),
        "prefixes": sum(int(x.get("prefixes") or 0) for x in sessions if str(x.get("prefixes") or "").isdigit()),
    }
    return {"kind": "dci", "dci": d.name, "name": meta.get("name", d.name), "mode": meta.get("mode"),
            "sites": meta.get("sites") or [], "vrfs": meta.get("vrfs") or [], "polled_at": now,
            "summary": summary, "switches": switches, "links": links, "pings": pings}


async def _ascii(client: httpx.AsyncClient, host: str, auth: tuple[str, str], cmd: str) -> str:
    """One command as plain text over NX-API (ping has no JSON output)."""
    port = f":{NXAPI_PORT}" if NXAPI_PORT else ""
    r = await client.post(f"{NXAPI_SCHEME}://{host}{port}/ins", auth=auth,
                          headers={"content-type": "application/json-rpc"},
                          json=[{"jsonrpc": "2.0", "method": "cli_ascii", "params": {"cmd": cmd, "version": 1}, "id": 1}])
    r.raise_for_status()
    x = r.json()
    x = x[0] if isinstance(x, list) else x
    if "error" in x:
        raise RuntimeError((x["error"].get("data") or {}).get("msg") or x["error"].get("message") or "NX-API error")
    return str((x.get("result") or {}).get("msg") or "")


def _parse_ping(text: str) -> dict:
    out = {"sent": None, "recv": None, "loss": None, "min": None, "avg": None, "max": None}
    # NX-OS: "5 packets transmitted, 5 packets received, 0.00% packet loss"; EOS: "5 packets transmitted, 5 received, 0% packet loss"
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received, ([\d.]+)% packet loss", text)
    if m:
        out.update(sent=int(m[1]), recv=int(m[2]), loss=float(m[3]))
    m = re.search(r"min/avg/max(?:/mdev)? = ([\d.]+)/([\d.]+)/([\d.]+)", text)
    if m:
        out.update(min=float(m[1]), avg=float(m[2]), max=float(m[3]))
    return out


async def _dci_pings(d: Path, design: dict, auth, reachable: set, now: float) -> list:
    """Border to border round trip in every tenant, across the DCI: from one border switch's DCI
    address to the other's, in the tenant VRF. Both directions."""
    borders = sorted(n for n in design if design[n].get("dci_role") == "border")
    pairs = []
    for src, dst in ((a, b) for a in borders for b in borders if a != b):
        for l in design[src].get("dci_links") or []:
            peer = next((x for x in design[dst].get("dci_links") or [] if x["vrf"] == l["vrf"]), None)
            if peer and VRF.match(str(l["vrf"])) and IPV4.match(str(l["ip"])) and IPV4.match(str(peer["ip"])):
                pairs.append((src, dst, l["vrf"], l["ip"], peer["ip"]))

    async def one(src, dst, vrf, sip, dip):
        res = {"src": src, "dst": dst, "vrf": vrf, "src_ip": sip, "dst_ip": dip}
        if src not in reachable:
            res["error"] = f"{src} is not reachable"
        else:
            try:
                async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
                    text = await _ascii(client, design[src]["mgmt"], auth,
                                        f"ping {dip} vrf {vrf} source {sip} count 5 timeout 1")
                res.update(_parse_ping(text))
                if res["sent"] is None:
                    res["error"] = "could not read the ping result"
            except Exception as e:
                res["error"] = _why(e)
        h = _pings.setdefault((d.name, src, dst, vrf), deque(maxlen=PING_HISTORY))
        h.append({"t": round(now), "avg": res.get("avg"), "loss": res.get("loss") if "error" not in res else 100.0})
        res["history"] = list(h)
        return res

    return list(await asyncio.gather(*[one(*p) for p in pairs]))


def _route_rows(raw) -> list:
    """Routes from 'show ip route vrf X' JSON: prefix and its next hops."""
    routes = []
    for p in _rows(raw, "ROW_prefix"):
        paths = []
        for x in _rows(p, "ROW_path"):
            paths.append({"via": x.get("ipnexthop"), "ifname": x.get("ifname"), "proto": x.get("clientname"),
                          "type": x.get("type") or x.get("subtype"), "pref": x.get("pref"), "metric": x.get("metric"),
                          "uptime": x.get("uptime"), "best": x.get("ubest") in (True, "true"),
                          "encap": x.get("encap"), "segid": x.get("segid"), "vrf": x.get("vrf")})
        routes.append({"prefix": p.get("ipprefix"), "paths": paths})
    return routes


@router.get("/api/dci/{name}/routes/{switch}")
async def dci_routes(name: str, switch: str):
    """The routing table of every DCI tenant VRF on one switch of the DCI. Read-only."""
    d = _dci_dir(name)
    design = _design(d)
    if switch not in design:
        raise HTTPException(404, f"{switch} is not part of DCI {name}")
    vrfs = sorted({str(l["vrf"]) for l in design[switch].get("dci_links") or [] if VRF.match(str(l["vrf"]))})
    cmds = {v: f"show ip route vrf {v}" for v in vrfs}
    auth = _credentials(d)
    try:
        async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
            raw = await _nxapi_retry(client, design[switch]["mgmt"], auth, cmds)
    except Exception as e:
        raise HTTPException(502, f"Could not read {switch}: {_why(e)}")
    return {"switch": switch, "read_at": time.time(),
            "vrfs": [{"vrf": v, "routes": _route_rows(raw.get(v))} for v in vrfs]}


def _dci_platform(d: Path) -> str:
    for f in d.glob("group_vars/*/dci.yaml"):
        p = ((yaml.safe_load(f.read_text()) or {}).get("dci") or {}).get("platform")
        if p:
            return p
    return "nxos"


@router.get("/api/dci/{name}/status")
async def dci_status(name: str, fresh: bool = False):
    d = _dci_dir(name)
    key = "dci:" + name
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if hit and not fresh and time.time() - hit[0] < CACHE_SECONDS:
            data = hit[1]
        else:
            if _dci_platform(d) == "eos":
                # An Arista DCI (routers joining every site's gateways) is read like an Arista fabric
                data = await _poll_eos(d)
                data.update(dci=name, multisite=True)
                data["summary"]["sessions"] = data["summary"]["ospf"]
            else:
                data = await _poll_dci(d)
            _cache[key] = (time.time(), data)
            _observe(key, _dci_facts(data))
    return {**data, "age": round(time.time() - data["polled_at"], 1)}


# ---------- Edge: a fabric's border switch, the firewall (ASAv) and the untrusted zone ----------
# The border switch is read over NX-API like any switch. The ASA has no NX-API, so it is read through
# Ansible (cisco.asa.asa_command), with exactly the login and settings the edge playbooks use.
FW_COMMANDS = ["show version", "show cpu usage", "show memory", "show interface ip brief", "show bgp summary",
               "show nat", "show xlate count", "show conn count"]
FW_SHOW = {"route": "show route", "nat": "show nat detail", "xlate": "show xlate", "conn": "show conn",
           "bgp": "show bgp", "acl": "show access-list"}


def _edge_dir(name: str) -> Path:
    if not NAME.match(name):
        raise HTTPException(400, "Bad edge name")
    d = EDGES / name
    if not (d / "inventory.yaml").exists():
        raise HTTPException(404, f"No edge called {name}")
    return d


def _asa(d: Path, host: str, commands: list[str]) -> list[str]:
    """Run show commands on the ASA through Ansible; returns one text block per command."""
    env = {**os.environ, "ANSIBLE_NOCOLOR": "1", "ANSIBLE_DEPRECATION_WARNINGS": "0", "ANSIBLE_LOAD_CALLBACK_PLUGINS": "1",
           "ANSIBLE_STDOUT_CALLBACK": "json", "PATH": f"{NETAUTO_BIN}:{os.environ.get('PATH', '')}"}
    r = subprocess.run([str(NETAUTO_BIN / "ansible"), host, "-i", str(d / "inventory.yaml"),
                        "-m", "cisco.asa.asa_command", "-a", json.dumps({"commands": commands})],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=TIMEOUT * 2)
    try:
        res = json.loads(r.stdout[r.stdout.index("{"):])["plays"][0]["tasks"][0]["hosts"][host]
    except Exception:
        raise RuntimeError(f"no answer from Ansible (exit code {r.returncode})")
    if res.get("failed") or res.get("unreachable"):
        msg = str(res.get("msg") or "failed")
        raise RuntimeError(msg.splitlines()[0][:200])
    return [str(x) for x in res.get("stdout") or []]


def _asa_parse(out: list[str]) -> dict:
    ver, cpu, mem, ifs, bgp, nat, xlate, conn = (out + [""] * 8)[:8]
    st = {"version": None, "uptime": None, "cpu_pct": None, "mem_pct": None, "interfaces": {}, "bgp": {},
          "nat": [], "xlate": None, "conn": None}
    m = re.search(r"Software Version (\S+)", ver)
    st["version"] = m and m[1]
    m = re.search(r"^\S+ up (.+)$", ver, re.M)
    st["uptime"] = m and m[1].strip()
    m = re.search(r"5 seconds = (\d+)%", cpu)
    st["cpu_pct"] = m and int(m[1])
    m = re.search(r"Used memory:.*\((\d+)%\)", mem)
    st["mem_pct"] = m and int(m[1])
    for line in ifs.splitlines()[1:]:
        p = line.split()
        if len(p) >= 6:
            st["interfaces"][p[0]] = {"ip": p[1], "state": " ".join(p[4:-1]), "protocol": p[-1]}
    for line in bgp.splitlines():
        p = line.split()
        if len(p) >= 10 and re.match(r"^\d+\.\d+\.\d+\.\d+$", p[0]):
            last = p[-1]
            st["bgp"][p[0]] = {"asn": p[2], "uptime": p[-2], "state": "Established" if last.isdigit() else last,
                               "prefixes": int(last) if last.isdigit() else 0}
    cur = None
    for line in nat.splitlines():
        m = re.match(r"^\s*\d+ \((\S+)\) to \((\S+)\) (.*)$", line)
        if m:
            cur = {"from": m[1], "to": m[2], "rule": m[3].strip(), "translate": 0, "untranslate": 0}
            st["nat"].append(cur)
            continue
        m = re.search(r"translate_hits = (\d+), untranslate_hits = (\d+)", line)
        if m and cur:
            cur["translate"], cur["untranslate"] = int(m[1]), int(m[2])
    for key, text in (("xlate", xlate), ("conn", conn)):
        m = re.search(r"(\d+) in use", text)
        st[key] = m and int(m[1])
    return st


def _acl_rows(text: str) -> list:
    """Top-level lines of 'show access-list X' with their hit counts (the expanded child lines are skipped)."""
    rows = []
    for line in text.splitlines():
        m = re.match(r"^access-list (\S+) line (\d+) extended (permit|deny) (.*?)\s*\(hitcnt=(\d+)\)", line)
        if m:
            rows.append({"acl": m[1], "line": int(m[2]), "action": m[3], "rule": m[4], "hits": int(m[5])})
    return rows


def _default_nh(body) -> str | None:
    """Next hop of the best 0.0.0.0/0 path in a 'show ip route 0.0.0.0/0 vrf X' NX-API body."""
    def rows(x):
        return x if isinstance(x, list) else [x] if x else []
    try:
        for v in rows(body["TABLE_vrf"]["ROW_vrf"]):
            for a in rows(v["TABLE_addrf"]["ROW_addrf"]):
                for p in rows(a["TABLE_prefix"]["ROW_prefix"]):
                    paths = rows(p["TABLE_path"]["ROW_path"])
                    best = [x for x in paths if str(x.get("ubest")).lower() == "true"] or paths
                    if best:
                        return best[0].get("ipnexthop")
    except (KeyError, TypeError):
        return None
    return None


def _eos_bgp_vrf(raw) -> dict:
    """{(vrf, neighbor ip): {state, prefixes, uptime, asn}} from EOS 'show ip bgp summary vrf all'."""
    out = {}
    for vrf, v in ((raw or {}).get("vrfs") or {}).items():
        for ip, n in (v.get("peers") or {}).items():
            up = _f(n.get("upDownTime"))
            out[(vrf, ip)] = {"state": n.get("peerState"), "prefixes": n.get("prefixReceived"), "asn": n.get("asn"),
                              "uptime": time.strftime("%H:%M:%S", time.gmtime(time.time() - up)) if up and n.get("peerState") == "Established" else None}
    return out


def _eos_default_nh(raw, vrf) -> str | None:
    try:
        r = raw["vrfs"][vrf]["routes"]["0.0.0.0/0"]
        return (r.get("vias") or [{}])[0].get("nexthopAddr")
    except (KeyError, TypeError, IndexError):
        return None


async def _eapi_text(client, host, auth, cmd) -> str:
    r = await client.post(_eapi_url(host), auth=auth, json={"jsonrpc": "2.0", "method": "runCmds", "id": 1,
                                                          "params": {"version": 1, "cmds": [cmd], "format": "text"}})
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(str(j["error"].get("message", "eAPI error"))[:200])
    return j["result"][0].get("output", "")


async def _poll_edge(d: Path) -> dict:
    design = _design(d)
    meta = {}
    for f in sorted(d.glob("group_vars/*/edge.yaml")):
        meta.update((yaml.safe_load(f.read_text()) or {}).get("edge") or {})
    border = next((n for n in design if design[n].get("edge_role") == "border"), None)
    role = meta.get("role") or "primary"
    fw = next((n for n in design if design[n].get("edge_role") == "firewall"), None)
    auth = _credentials(d)
    links = (design.get(border) or {}).get("edge_links") or []
    fwl = {l["vrf"]: l for l in (design.get(fw) or {}).get("edge_links") or []}
    track_ip = (design.get(fw) or {}).get("track_ip")
    acl_names = [f"{l['vrf']}_IN" for l in links if VRF.match(str(l["vrf"]))]
    eos = meta.get("platform") == "eos"
    api = "eAPI" if eos else "NX-API"

    async def read_border_eos():
        cmds = {k: EOS_COMMANDS[k] for k in ("version", "cpu", "interfaces")}
        cmds["bgp_vrf"] = "show ip bgp summary vrf all"
        cmds.update({f"default:{l['vrf']}": f"show ip route vrf {l['vrf']} 0.0.0.0/0" for l in links if VRF.match(str(l["vrf"]))})
        async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
            return await _eapi_retry(client, design[border]["mgmt"], auth, cmds)

    async def ping_eos(host, p):
        """EOS: the ping runs on the leaf that holds the tenant's gateway, sourced from it (so NAT applies)."""
        res = {"src": host, "dst": "internet", "vrf": p["vrf"], "src_ip": p.get("source"), "dst_ip": meta.get("test_ip", "8.8.8.8")}
        try:
            if not (IPV4.match(str(res["src_ip"])) and IPV4.match(str(res["dst_ip"])) and VRF.match(str(p["vrf"]))):
                raise RuntimeError("no source or test address")
            async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
                text = await _eapi_text(client, design[host]["mgmt"], auth,
                                        f"ping vrf {p['vrf']} {res['dst_ip']} source {res['src_ip']} repeat 5 timeout 1")
            res.update(_parse_ping(text))
            if res["sent"] is None:
                res["error"] = "could not read the ping result"
        except Exception as e:
            res["error"] = _why(e).replace("NX-API", "eAPI") if not isinstance(e, RuntimeError) else str(e)
        return res

    async def read_border():
        cmds = {**DCI_COMMANDS, **{f"default:{l['vrf']}": f"show ip route 0.0.0.0/0 vrf {l['vrf']}"
                                   for l in links if VRF.match(str(l["vrf"]))}}
        async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
            return await _nxapi_retry(client, design[border]["mgmt"], auth, cmds)

    async def read_fw():
        cmds = FW_COMMANDS + [f"show access-list {a}" for a in acl_names] + (["show track 10"] if track_ip else [])
        return await asyncio.to_thread(_asa, d, fw, cmds)

    async def ping(l):
        res = {"src": border, "dst": "internet", "vrf": l["vrf"], "src_ip": l.get("source"), "dst_ip": meta.get("test_ip", "8.8.8.8")}
        try:
            if not (IPV4.match(str(res["src_ip"])) and IPV4.match(str(res["dst_ip"]))):
                raise RuntimeError("no source or test address")
            async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
                text = await _ascii(client, design[border]["mgmt"], auth,
                                    f"ping {res['dst_ip']} vrf {l['vrf']} source {res['src_ip']} count 5 timeout 1")
            res.update(_parse_ping(text))
            if res["sent"] is None:
                res["error"] = "could not read the ping result"
        except Exception as e:
            res["error"] = _why(e) if not isinstance(e, RuntimeError) else str(e)
        return res

    if eos:
        inet = {l["vrf"] for l in links if l.get("internet")}
        pjobs = [ping_eos(h, p) for h in design for p in design[h].get("edge_pings") or [] if p.get("vrf") in inet]
        out = await asyncio.gather(read_border_eos(), read_fw(), *pjobs, return_exceptions=True)
    else:
        out = await asyncio.gather(read_border(), read_fw(), *[ping(l) for l in links if l.get("internet")],
                                   return_exceptions=True)
    now = time.time()
    braw, fraw, pings = out[0], out[1], list(out[2:])
    braw, bstale = _keep(f"edge:{d.name}:{border}", braw, now)
    fraw, fstale = _keep(f"edge:{d.name}:{fw}", fraw, now)

    switches = []
    # border switch
    b = {"name": border, "role": "border", "mgmt": design[border]["mgmt"], "asn": design[border].get("bgp_asn")}
    if bstale:
        b["stale"] = bstale
    bst, bbgp = None, {}
    if isinstance(braw, Exception):
        b.update(reachable=False, status="down", problems=[f"Not reachable over {api}: {_why(braw).replace('NX-API', api)}"])
    else:
        bst, bbgp = (_eos_parse(braw, []), _eos_bgp_vrf(braw.get("bgp_vrf"))) if eos else (_parse(braw), _bgp_vrf(braw.get("bgp_vrf")))
        b.update(reachable=True, version=bst["version"], uptime=bst["uptime"], cpu_pct=bst["cpu_pct"], mem_pct=bst["mem_pct"])
    switches.append(b)
    # firewall
    f = {"name": fw, "role": "firewall", "mgmt": design[fw]["mgmt"], "asn": design[fw].get("bgp_asn")}
    if fstale:
        f["stale"] = fstale
    fst, acls = None, []
    if isinstance(fraw, Exception):
        f.update(reachable=False, status="down", problems=[f"Not reachable through Ansible: {fraw}"])
    else:
        fst = _asa_parse(fraw[:len(FW_COMMANDS)])
        for t in fraw[len(FW_COMMANDS):len(FW_COMMANDS) + len(acl_names)]:
            acls += _acl_rows(t)
        if track_ip:
            m = re.search(r"Reachability is (\w+)", fraw[-1] if len(fraw) > len(FW_COMMANDS) + len(acl_names) else "")
            f["track"] = {"target": track_ip, "state": m[1].lower() if m else "unknown"}
        f.update(reachable=True, version=fst["version"], uptime=fst["uptime"], cpu_pct=fst["cpu_pct"], mem_pct=fst["mem_pct"],
                 xlate=fst["xlate"], conn=fst["conn"])
    switches.append(f)

    # one row per tenant: border subinterface, eBGP both ends, firewall interface, NAT, ping
    tenants, problems_b, problems_f = [], [], []
    outside = (fst or {}).get("interfaces", {}).get(str(design[fw].get("outside_port")))
    for l in links:
        v, fl = l["vrf"], fwl.get(l["vrf"], {})
        sub = f"{l['port']}.{l['dot1q']}"
        bi = _iface(bst, sub) if bst else None
        bs = bbgp.get((v, l["peer_ip"])) if bst else None
        fi = (fst or {}).get("interfaces", {}).get(f"{design[fw].get('inside_port')}.{l['dot1q']}")
        fs = (fst or {}).get("bgp", {}).get(l["ip"])
        rules = [n for n in (fst or {}).get("nat", []) if n["from"] == fl.get("nameif")]   # local tenant + sites behind a DCI
        nat = {"translate": sum(n["translate"] for n in rules), "untranslate": sum(n["untranslate"] for n in rules),
               "rules": len(rules)} if rules else None
        pg = next((p for p in pings if isinstance(p, dict) and p["vrf"] == v), None)
        row = {"vrf": v, "nameif": fl.get("nameif"), "dot1q": l["dot1q"], "b_sub": sub, "b_ip": l["ip"], "f_ip": l["peer_ip"],
               "b_if": bi["state"] if bi else ("unknown" if not bst else "missing"),
               "f_if": (fi["state"] + "/" + fi["protocol"]) if fi else ("unknown" if not fst else "missing"),
               "b_bgp": bs or {"state": "unknown" if not bst else "not configured"},
               "f_bgp": fs or {"state": "unknown" if not fst else "not configured"},
               "internet": bool(l.get("internet")), "allow": fl.get("allow") or [],
               "nat": nat, "ping": {k: pg.get(k) for k in ("sent", "recv", "loss", "min", "avg", "max", "error")} if pg else None}
        # Which default route the border is using: this firewall, or one from across the DCI (active/standby)
        if bst:
            nh = _eos_default_nh(braw.get(f"default:{v}"), v) if eos else _default_nh(braw.get(f"default:{v}"))
            row["default"] = {"nh": nh, "via": "none" if not nh else "this firewall" if nh == l["peer_ip"] else "other site"}
        tenants.append(row)
        if bst:
            if not bi or bi["state"] != "up":
                problems_b.append(f"{sub} ({v}) is {bi['state'] if bi else 'missing'}")
            if str(row["b_bgp"].get("state")).lower() != "established":
                problems_b.append(f"eBGP {v} to {fw} is {row['b_bgp'].get('state')}")
            elif str(row["b_bgp"].get("prefixes") or "0") == "0":
                problems_b.append(f"eBGP {v} to {fw} is up but no default route is received")
            via = (row.get("default") or {}).get("via")
            if via == "none":
                problems_b.append(f"{v} has no default route: no firewall is reachable")
            elif role == "primary" and via == "other site":
                problems_b.append(f"{v} is using a default route from another site ({row['default']['nh']}), not {fw}: check the other edge's role")
            elif role == "standby" and via == "this firewall":
                problems_b.append(f"Standby {fw} is carrying {v}: the primary firewall's default route is gone (failover)")
        if fst and (not fi or not fi["state"].startswith("up") or fi["protocol"] != "up"):
            problems_f.append(f"Interface {row['nameif']} is {row['f_if']}")
        if pg and (pg.get("error") or pg.get("loss")):
            problems_b.append(f"{v} to the internet ({pg['dst_ip']}): " + (pg.get("error") or f"{pg['loss']:g}% loss"))
    if fst:
        if not outside or outside["ip"] in ("unassigned", "") or outside["protocol"] != "up":
            problems_f.append("The outside interface has no address or is down (check the GNS3 NAT cable and DHCP)")
        f["outside"] = outside
        tr = f.get("track")
        if tr and tr["state"] != "up":
            problems_f.append(f"Internet health check to {tr['target']} is {tr['state']}: {fw} has withdrawn its default route")
    for sw, pr in ((b, problems_b), (f, problems_f)):
        if sw.get("reachable"):
            sw["problems"] = pr
            sw["status"] = "degraded" if pr else "ok"

    # ping history per tenant
    hist = []
    for p in pings:
        if not isinstance(p, dict):
            continue
        h = _pings.setdefault((f"edge:{d.name}", p["src"], "internet", p["vrf"]), deque(maxlen=PING_HISTORY))
        h.append({"t": round(now), "avg": p.get("avg"), "loss": p.get("loss") if "error" not in p else 100.0})
        hist.append({**p, "history": list(h)})

    sess = [x for t in tenants for x in (t["b_bgp"], t["f_bgp"])]
    summary = {
        "switches": (sum(1 for s in switches if s.get("reachable")), len(switches)),
        "healthy": sum(1 for s in switches if s.get("status") == "ok"),
        "sessions": (sum(1 for x in sess if str(x.get("state")).lower() == "established"), len(sess)),
        "internet": (sum(1 for p in hist if p.get("recv")), sum(1 for t in tenants if t["internet"])),
        "rtt": max((p["avg"] for p in hist if p.get("avg") is not None), default=None),
        "xlate": f.get("xlate"), "conn": f.get("conn"),
        "denied": sum(a["hits"] for a in acls if a["action"] == "deny"),
    }
    summary["active"] = sum(1 for t in tenants if (t.get("default") or {}).get("via") == "this firewall")
    return {"kind": "edge", "edge": d.name, "name": meta.get("name", d.name), "fabric": meta.get("fabric"), "role": role,
            "platform": "eos" if eos else "nxos",
            "polled_at": now, "summary": summary, "switches": switches, "tenants": tenants, "pings": hist, "acls": acls}


@router.get("/api/edge/{name}/status")
async def edge_status(name: str, fresh: bool = False):
    d = _edge_dir(name)
    key = "edge:" + name
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if hit and not fresh and time.time() - hit[0] < CACHE_SECONDS:
            data = hit[1]
        else:
            data = await _poll_edge(d)
            _cache[key] = (time.time(), data)
            _observe(key, _edge_facts(data))
    return {**data, "age": round(time.time() - data["polled_at"], 1)}


@router.get("/api/edge/{name}/routes/{switch}")
async def edge_routes(name: str, switch: str):
    """Tenant routing tables on the edge's border switch (NX-API), or the firewall's routing table (text)."""
    d = _edge_dir(name)
    design = _design(d)
    if switch not in design:
        raise HTTPException(404, f"{switch} is not part of edge {name}")
    auth = _credentials(d)
    if design[switch].get("edge_role") == "firewall":
        try:
            text = (await asyncio.to_thread(_asa, d, switch, ["show route"]))[0]
        except Exception as e:
            raise HTTPException(502, f"Could not read {switch}: {e}")
        return {"switch": switch, "read_at": time.time(), "text": text}
    vrfs = sorted({str(l["vrf"]) for l in design[switch].get("edge_links") or [] if VRF.match(str(l["vrf"]))})
    try:
        async with httpx.AsyncClient(verify=False, timeout=TIMEOUT) as client:
            raw = await _nxapi_retry(client, design[switch]["mgmt"], auth, {v: f"show ip route vrf {v}" for v in vrfs})
    except Exception as e:
        raise HTTPException(502, f"Could not read {switch}: {_why(e)}")
    return {"switch": switch, "read_at": time.time(),
            "vrfs": [{"vrf": v, "routes": _route_rows(raw.get(v))} for v in vrfs]}


@router.get("/api/edge/{name}/firewall/{what}")
async def edge_firewall_show(name: str, what: str):
    """One read-only show command on the firewall, from a fixed list (no free-form commands)."""
    d = _edge_dir(name)
    if what not in FW_SHOW:
        raise HTTPException(404, f"Unknown view {what}")
    design = _design(d)
    fw = next((n for n in design if design[n].get("edge_role") == "firewall"), None)
    try:
        text = (await asyncio.to_thread(_asa, d, fw, [FW_SHOW[what]]))[0]
    except Exception as e:
        raise HTTPException(502, f"Could not read {fw}: {e}")
    return {"switch": fw, "command": FW_SHOW[what], "read_at": time.time(), "text": text}


@router.get("/api/fabrics/{name}/status")
async def fabric_status(name: str, fresh: bool = False):
    d = _fabric_dir(name)
    lock = _locks.setdefault(name, asyncio.Lock())
    async with lock:
        hit = _cache.get(name)
        if hit and not fresh and time.time() - hit[0] < CACHE_SECONDS:
            data = hit[1]
        else:
            data = await (_poll_eos(d) if _platform(d) == "eos" else _poll(d))
            _cache[name] = (time.time(), data)
    return {**data, "age": round(time.time() - data["polled_at"], 1)}


# ---------- Event log: what changed on the edges and DCIs, and when ----------
# Every fresh read of an edge or a DCI is compared with the one before it; each change becomes an event
# (a firewall taking over or handing back, a health check, an eBGP session, the internet test, a device).
# A background task reads every edge and DCI every WATCH_SECONDS, so changes are caught with no page open.
# Events are kept in a JSON-lines file, so they survive a restart of the service.
EVENT_FILE = Path(os.environ.get("FABRIC_EVENT_LOG", str(Path.home() / ".local/state/fabric-platform/events.jsonl")))
EVENT_KEEP = 5000
WATCH_SECONDS = int(os.environ.get("FABRIC_WATCH_SECONDS", "30"))
_events: deque = deque(maxlen=EVENT_KEEP)
_last: dict[str, dict] = {}        # scope -> {fact key: value} from the read before
_written = 0


def _load_events():
    global _written
    try:
        lines = EVENT_FILE.read_text().splitlines()[-EVENT_KEEP:]
    except OSError:
        return
    for line in lines:
        try:
            _events.append(json.loads(line))
        except ValueError:
            pass
    _written = len(lines)


def _event(scope: str, device: str | None, cat: str, sev: str, text: str):
    global _written
    e = {"t": round(time.time(), 1), "scope": scope, "device": device, "cat": cat, "sev": sev, "text": text}
    _events.append(e)
    try:
        EVENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        if _written >= 2 * EVENT_KEEP:      # trim the file now and then, keeping what is in memory
            EVENT_FILE.write_text("".join(json.dumps(x) + "\n" for x in _events))
            _written = len(_events)
        else:
            with EVENT_FILE.open("a") as f:
                f.write(json.dumps(e) + "\n")
            _written += 1
    except OSError:
        pass


def _observe(scope: str, facts: dict):
    """facts: key -> (value, device, category, {value: (severity, text)} or a function value -> (sev, text))."""
    before = _last.get(scope)
    _last[scope] = {k: v[0] for k, v in facts.items()}
    if before is None:            # first read since the service started: this is the baseline, not a change
        return
    for k, (val, dev, cat, say) in facts.items():
        if k in before and before[k] != val:
            sev, text = say(val, before[k])
            _event(scope, dev, cat, sev, text)


def _up(state) -> str:
    return "up" if str(state).lower() == "established" else str(state or "unknown")


def _reach_facts(data: dict) -> dict:
    return {f"reach:{sw['name']}": (bool(sw.get("reachable")), sw["name"], "device",
            lambda v, o, n=sw["name"]: ("good", f"{n} answers again") if v else
            ("bad", f"{n} is not reachable: " + "; ".join(sw.get("problems") or [])[:200]))
            for sw in data.get("switches", [])}


def _edge_facts(d: dict) -> dict:
    facts = _reach_facts(d)
    role = d.get("role") or "primary"
    fw = next((x for x in d["switches"] if x["role"] == "firewall"), {})
    b = next((x for x in d["switches"] if x["role"] == "border"), {})
    fwn, bn = fw.get("name", "firewall"), b.get("name", "border switch")
    for t in d.get("tenants", []):
        v = t["vrf"]
        if b.get("reachable") and t.get("default"):
            via, nh = t["default"]["via"], t["default"].get("nh")

            def path(val, old, v=v, nh=nh):
                if val == "none":
                    return "bad", f"{v} has no default route: no firewall is reachable"
                if role == "standby":
                    return (("bad", f"Failover: standby {fwn} now carries {v}") if val == "this firewall" else
                            ("good", f"Failback: {v} is back on the primary firewall (via the DCI, {nh})"))
                return (("good", f"{v} is back on {fwn}") if val == "this firewall" else
                        ("bad", f"Failover: {v} now leaves through the other site's firewall (via the DCI, {nh})"))
            facts[f"path:{v}"] = (via, bn, "failover", path)
            facts[f"bgp:{v}"] = (_up(t["b_bgp"].get("state")), bn, "bgp",
                                 lambda val, old, v=v: ("good" if val == "up" else "bad",
                                                        f"eBGP {v} {bn} to {fwn}: {'Established' if val == 'up' else val}"))
        p = t.get("ping")
        if p and t.get("internet") and b.get("reachable"):
            ok = bool(p.get("recv")) and not p.get("error")
            facts[f"inet:{v}"] = (ok, bn, "internet",
                                  lambda val, old, v=v, p=p: ("good", f"{v} reaches the internet again") if val else
                                  ("bad", f"{v} lost the internet: " + (p.get("error") or f"{p.get('loss')}% loss")))
    tr = fw.get("track")
    if tr and fw.get("reachable"):
        facts["track"] = (tr["state"], fwn, "failover",
                          lambda val, old: ("good", f"Internet health check to {tr['target']} is up: {fwn} advertises its default route again")
                          if val == "up" else ("bad", f"Internet health check to {tr['target']} is {val}: {fwn} has withdrawn its default route"))
    return facts


def _dci_facts(d: dict) -> dict:
    facts = _reach_facts(d)
    for l in d.get("links", []):
        a, b = l.get("a"), l.get("b")
        facts[f"link:{a}-{b}"] = (l.get("state"), a, "link",
                                  lambda val, old, a=a, b=b: ("good" if val == "up" else "bad", f"DCI link {a} to {b}: {val}"))
        for t in l.get("tenants", []):
            st = f"{_up(t['a_bgp'].get('state'))}/{_up(t['b_bgp'].get('state'))}"
            facts[f"bgp:{a}-{b}:{t['vrf']}"] = (st, a, "bgp", lambda val, old, a=a, b=b, v=t["vrf"]: (
                "good" if val == "up/up" else "bad",
                f"DCI eBGP {v} {a} to {b}: " + ("Established" if val == "up/up" else val.replace("/", " / "))))
    for p in d.get("pings", []):
        ok = bool(p.get("recv")) and not p.get("error")
        facts[f"ping:{p['src']}-{p['dst']}:{p.get('vrf')}"] = (ok, p["src"], "ping", lambda val, old, p=p: (
            ("good", f"{p['src']} to {p['dst']} ({p.get('vrf')}) answers again") if val else
            ("bad", f"{p['src']} to {p['dst']} ({p.get('vrf')}): " + (p.get("error") or f"{p.get('loss')}% loss"))))
    return facts


@router.get("/api/events")
def events(scope: str = "", limit: int = 300, cat: str = ""):
    """Newest first. scope: comma-separated edge:<name> / dci:<name> (empty: all). cat: failover, ... (empty: all)."""
    want = {x for x in scope.split(",") if x}
    cats = {x for x in cat.split(",") if x}
    out = [e for e in reversed(_events) if (not want or e["scope"] in want) and (not cats or e["cat"] in cats)]
    return {"events": out[:max(1, min(limit, 2000))], "watch_seconds": WATCH_SECONDS}


async def _watch():
    """Read every edge and DCI on a schedule, so their changes are logged with no page open."""
    await asyncio.sleep(10)
    while True:
        for base, status in ((EDGES, edge_status), (DCIS, dci_status)):
            for d in sorted(base.glob("*/inventory.yaml")) if base.exists() else []:
                try:
                    await status(d.parent.name)
                except Exception:
                    pass        # an unreachable device is logged by the read itself; nothing else to do here
        await asyncio.sleep(WATCH_SECONDS)


_started = False


@router.on_event("startup")
async def _start_watch():
    global _started
    if _started:          # FastAPI can run a router's startup handler more than once
        return
    _started = True
    _load_events()
    if WATCH_SECONDS > 0:
        asyncio.create_task(_watch())
