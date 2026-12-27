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
from collections import deque
from pathlib import Path

import httpx
import yaml
from fastapi import APIRouter, HTTPException

REPO = Path(__file__).resolve().parent.parent
FABRICS = REPO / "fabrics"
DCIS = REPO / "dci"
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
    m = re.search(r"(\d+) packets transmitted, (\d+) packets received, ([\d.]+)% packet loss", text)
    if m:
        out.update(sent=int(m[1]), recv=int(m[2]), loss=float(m[3]))
    m = re.search(r"min/avg/max = ([\d.]+)/([\d.]+)/([\d.]+)", text)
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
            data = await _poll_dci(d)
            _cache[key] = (time.time(), data)
    return {**data, "age": round(time.time() - data["polled_at"], 1)}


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
