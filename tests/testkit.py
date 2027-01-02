#!/usr/bin/env python3
"""Test engine for the fabric platform.

A test plan (tests/<plan>/plan.yaml) lists steps, and each step lists checks: which device, what kind of
check, and what to expect. This file does the two parts that are not Ansible's job:

  prepare   turn the plan into one command list per device (commands.json), for playbooks/run_tests.yaml
  evaluate  score what the devices answered (raw/<device>.json) against the plan, into report.json

Ansible logs in and runs the commands in between. Usage (from the repo root):
  python3 tests/testkit.py prepare  --plan tests/sarista --run /tmp/run1 [--steps underlay,dci]
  python3 tests/testkit.py evaluate --plan tests/sarista --run /tmp/run1
"""
import argparse
import datetime
import json
import re
import sys
from pathlib import Path

import yaml

# ---------- check types ----------
# Each type says which command it needs on its device, and in which format (json for EOS, text otherwise).

def _cmd(check: dict) -> tuple[str, str]:
    t, p = check["type"], check.get("params", {})
    if t == "bfd":
        return "show bfd peers", "json"
    if t == "bgp":
        return "show ip bgp summary", "json"
    if t == "evpn":
        return "show bgp evpn summary", "json"
    if t == "route":
        return f"show ip route vrf {p['vrf']} {p['prefix']}", "json"
    if t == "evpn_prefix":
        return f"show bgp evpn route-type ip-prefix {p['prefix']}", "json"
    if t == "ping":
        vrf = f"vrf {p['vrf']} " if p.get("vrf") else ""
        return f"ping {vrf}{p['target']} source {p['source']} repeat {p.get('repeat', 5)}", "text"
    if t == "asa_bgp":
        return "show bgp summary", "text"
    if t == "asa_track":
        return f"show track {p.get('track', 10)}", "text"
    # Cisco NX-OS (json from NX-API or "| json" over SSH, as the connection gives it)
    if t == "nx_ospf":
        return "show ip ospf neighbors", "json"
    if t == "nx_bgp":
        return "show bgp ipv4 unicast summary", "json"
    if t == "nx_evpn":
        return "show bgp l2vpn evpn summary", "json"
    if t == "nx_bgp_vrf":
        return f"show bgp vrf {p['vrf']} ipv4 unicast summary", "json"
    if t == "nx_nve":
        return "show nve peers", "json"
    if t == "nx_route":
        return f"show ip route {p['prefix']} vrf {p['vrf']}", "json"
    if t == "nx_ping":
        return f"ping {p['target']} vrf {p['vrf']} source {p['source']} count {p.get('repeat', 5)}", "text"
    raise ValueError(f"unknown check type {t}")


def _walk(o, key):
    """Every value stored under `key`, anywhere in a JSON answer."""
    if isinstance(o, dict):
        for k, v in o.items():
            if k == key:
                yield v
            yield from _walk(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v, key)


def _strings(o):
    if isinstance(o, dict):
        for v in o.values():
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)
    elif isinstance(o, str):
        yield o


def _peers(out) -> dict:
    """BGP summary (EOS json): peer address -> state."""
    peers = {}
    for vrf in (out.get("vrfs") or {}).values():
        for ip, p in (vrf.get("peers") or {}).items():
            peers[ip] = p.get("peerState", "?")
    return peers


def _bfd(out) -> dict:
    """BFD peers (EOS json): peer address -> up/down. Tolerant of the layout differences between releases."""
    peers = {}
    for vrf in (out.get("vrfs") or {}).values():
        for fam in ("ipv4Neighbors", "ipv6Neighbors"):
            for ip, n in (vrf.get(fam) or {}).items():
                states = [str(s).lower() for s in _walk(n, "status")]
                peers[ip] = "up" if states and all(s == "up" for s in states) else (states[0] if states else "?")
    return peers


def _rows(o, key) -> list:
    """NX-OS json: every ROW_<x> entry under `key`, anywhere (one row comes as a dict, many as a list)."""
    out = []
    for v in _walk(o, key):
        out += v if isinstance(v, list) else [v]
    return [r for r in out if isinstance(r, dict)]


def _nx_peers(out) -> dict:
    return {r.get("neighborid"): str(r.get("state", "?")) for r in _rows(out, "ROW_neighbor") if r.get("neighborid")}


def _expect_up(found: dict, want: list, ok_word: str, ignore: list) -> tuple[bool, str, str]:
    missing = [ip for ip in want if ip not in found]
    down = [f"{ip} {found[ip]}" for ip in want if ip in found and found[ip].lower() != ok_word.lower()]
    extra = [f"{ip} {s}" for ip, s in found.items() if ip not in want and ip not in ignore and s.lower() != ok_word.lower()]
    up = [ip for ip in want if found.get(ip, "").lower() == ok_word.lower()]
    actual = f"{len(up)} of {len(want)} {ok_word}"
    bits = []
    if missing: bits.append("not configured: " + ", ".join(missing))
    if down: bits.append("not " + ok_word + ": " + ", ".join(down))
    if extra: bits.append("other peers not " + ok_word + ": " + ", ".join(extra))
    return (not missing and not down), actual, "; ".join(bits)


def _score(check: dict, out) -> tuple[str, str, str]:
    """-> (pass|fail, what was found, detail)"""
    t, p, e = check["type"], check.get("params", {}), check.get("expect", {})
    if t == "bfd":
        ok, actual, detail = _expect_up(_bfd(out), e["up"], "up", e.get("ignore", []))
    elif t in ("bgp", "evpn"):
        ok, actual, detail = _expect_up(_peers(out), e["established"], "Established", e.get("ignore", []))
    elif t == "route":
        routes = {}
        for vrf in (out.get("vrfs") or {}).values():
            routes.update(vrf.get("routes") or {})
        r = routes.get(p["prefix"])
        if not r:
            return "fail", "no route", f"{p['prefix']} is not in VRF {p['vrf']}"
        vias = set(_strings(r.get("vias", [])))
        ok = e["via"] in vias
        hops = sorted(v for v in vias if re.match(r"^\d+\.\d+\.\d+\.\d+$", v))
        actual, detail = "via " + (", ".join(hops) or "?"), "" if ok else f"expected via {e['via']}"
    elif t == "evpn_prefix":
        nh, n = set(), 0
        for rt in (out.get("evpnRoutes") or {}).values():
            n += 1
            for path in rt.get("evpnRoutePaths", []):
                if path.get("nextHop"):
                    nh.add(path["nextHop"])
        want, least = e.get("next_hop"), e.get("min_routes", 1)
        ok = n >= least and (not want or want in nh)
        actual = f"{n} route(s), next hop " + (", ".join(sorted(nh)) or "none")
        detail = "" if ok else ("route not received" if not n else
                                f"expected at least {least} route(s)" + (f" via {want}" if want else ""))
    elif t == "ping":
        m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", out)
        if not m:
            return "fail", "no ping result", out.strip()[-200:]
        sent, got = int(m.group(1)), int(m.group(2))
        actual = f"{got}/{sent} replies"
        want = e.get("result", "reply")
        ok = got > 0 if want == "reply" else got == 0
        detail = "" if ok else ("this path should work" if want == "reply" else "this path should be blocked")
    elif t == "asa_bgp":
        rows = {}
        for ln in out.splitlines():
            m = re.match(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+\d+\s+\d+\s+.*\s(\S+)\s*$", ln)
            if m:
                rows[m.group(1)] = "Established" if m.group(2).isdigit() else m.group(2)
        ok, actual, detail = _expect_up(rows, e["established"], "Established", [])
    elif t == "asa_track":
        m = re.search(r"Reachability is (\w+)", out)
        state = m.group(1) if m else "?"
        ok, actual = state.lower() == e.get("state", "up").lower(), f"Reachability is {state}"
        detail = "" if ok else f"expected {e.get('state', 'Up')}"
    elif t == "nx_ospf":
        found = {}
        for r in _rows(out, "ROW_nbr"):
            st = "FULL" if str(r.get("state", "")).upper().startswith("FULL") else str(r.get("state", "?"))
            for k in ("addr", "rid"):
                if r.get(k):
                    found.setdefault(r[k], st)
        ok, actual, detail = _expect_up(found, e["full"], "FULL", list(found))
    elif t in ("nx_bgp", "nx_evpn", "nx_bgp_vrf"):
        ok, actual, detail = _expect_up(_nx_peers(out), e["established"], "Established", e.get("ignore", []))
    elif t == "nx_nve":
        found = {r.get("peer-ip"): str(r.get("peer-state", "?")) for r in _rows(out, "ROW_nve_peers") if r.get("peer-ip")}
        ok, actual, detail = _expect_up(found, e["up"], "Up", e.get("ignore", []))
    elif t == "nx_route":
        hops = sorted({str(r.get("ipnexthop")) for r in _rows(out, "ROW_path") if r.get("ipnexthop")})
        if not _rows(out, "ROW_prefix"):
            return "fail", "no route", f"{p['prefix']} is not in VRF {p['vrf']}"
        want = e.get("via")
        ok = not want or want in hops
        actual, detail = "via " + (", ".join(hops) or "?"), "" if ok else f"expected via {want}"
    elif t == "nx_ping":
        return _score({**check, "type": "ping"}, out)
    else:
        raise ValueError(t)
    return ("pass" if ok else "fail"), actual, detail


# ---------- plan ----------
def load_plan(plan_dir: Path) -> dict:
    plan = yaml.safe_load((plan_dir / "plan.yaml").read_text())
    for s in plan["steps"]:
        for c in s["checks"]:
            c["cmd"], c["fmt"] = _cmd(c)
    return plan


def _selected(plan: dict, steps: list | None) -> list:
    return [s for s in plan["steps"] if not steps or s["id"] in steps]


def prepare(plan_dir: Path, run: Path, steps: list | None) -> dict:
    plan = load_plan(plan_dir)
    cmds: dict[str, list] = {}
    for s in _selected(plan, steps):
        for c in s["checks"]:
            lst = cmds.setdefault(c["device"], [])
            if {"command": c["cmd"], "output": c["fmt"]} not in lst:
                lst.append({"command": c["cmd"], "output": c["fmt"]})
    run.mkdir(parents=True, exist_ok=True)
    (run / "raw").mkdir(exist_ok=True)
    (run / "commands.json").write_text(json.dumps(cmds, indent=1))
    (run / "meta.json").write_text(json.dumps({"plan": plan["name"], "title": plan.get("title", plan["name"]),
                                               "steps": [s["id"] for s in _selected(plan, steps)],
                                               "started": _now()}, indent=1))
    return cmds


def evaluate(plan_dir: Path, run: Path) -> dict:
    plan = load_plan(plan_dir)
    meta = json.loads((run / "meta.json").read_text())
    raw = {}
    for f in (run / "raw").glob("*.json"):
        try:
            raw[f.stem] = json.loads(f.read_text())
        except json.JSONDecodeError as ex:
            raw[f.stem] = {"error": f"unreadable result file: {ex}"}
    report = {"plan": plan["name"], "title": plan.get("title"), "started": meta["started"], "finished": _now(),
              "steps": [], "summary": {"pass": 0, "fail": 0, "error": 0}}
    for s in _selected(plan, meta["steps"]):
        rows = []
        for c in s["checks"]:
            r = raw.get(c["device"])
            row = {"id": c["id"], "name": c["name"], "device": c["device"], "command": c["cmd"],
                   "expect": c.get("describe", ""), "why": c.get("why", "")}
            if r is None:
                row.update(status="error", actual="no answer", detail="the device was not reached (see the log)")
            elif r.get("error"):
                row.update(status="error", actual="no answer", detail=str(r["error"])[-400:])
            else:
                try:
                    out = r["outputs"][[x["command"] for x in r["commands"]].index(c["cmd"])]
                    if c["fmt"] == "json" and isinstance(out, str):
                        out = json.loads(out)
                    st, actual, detail = _score(c, out)
                    row.update(status=st, actual=actual, detail=detail, raw=out if c["fmt"] == "text" else None)
                except (ValueError, KeyError, IndexError, TypeError, AttributeError) as ex:
                    row.update(status="error", actual="unexpected answer", detail=f"{type(ex).__name__}: {ex}")
            report["summary"][row["status"]] += 1
            rows.append(row)
        report["steps"].append({"id": s["id"], "title": s["title"], "checks": rows})
    (run / "report.json").write_text(json.dumps(report, indent=1))
    return report


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def print_report(rep: dict):
    w = sys.stdout.write
    for s in rep["steps"]:
        w(f"\n== {s['title']}\n")
        for c in s["checks"]:
            mark = {"pass": "PASS", "fail": "FAIL", "error": "ERR "}[c["status"]]
            w(f"  {mark}  {c['device']:<12} {c['name']}: {c['actual']}" + (f"  ({c['detail']})" if c.get("detail") else "") + "\n")
    s = rep["summary"]
    w(f"\n{s['pass']} passed, {s['fail']} failed, {s['error']} could not be checked\n")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["prepare", "evaluate"])
    ap.add_argument("--plan", required=True)
    ap.add_argument("--run", required=True)
    ap.add_argument("--steps", default="")
    a = ap.parse_args()
    steps = [x for x in a.steps.split(",") if x] or None
    if a.action == "prepare":
        c = prepare(Path(a.plan), Path(a.run), steps)
        print(f"{sum(len(v) for v in c.values())} commands on {len(c)} devices")
    else:
        rep = evaluate(Path(a.plan), Path(a.run))
        print_report(rep)
        sys.exit(1 if rep["summary"]["fail"] or rep["summary"]["error"] else 0)
