#!/usr/bin/env python3
"""Build a corporation's test plan from the platform's own files (the registry), for Arista EOS and Cisco NX-OS
sites alike, so the tests follow the design: a new site, tenant, link, edge or DCI brings its checks with it.

  python3 tests/generate.py <corp>            writes tests/<corp>/plan.yaml and inventory.yaml
                                              (and, for a new plan only, group_vars with the logins)

What it checks, from what the designers saved:
  underlay   every fabric link: BFD and eBGP (Arista), OSPF or eBGP (NX-OS)
  overlay    every EVPN session in the design; NVE peers between NX-OS leaves; on Arista gateways, the
             other sites' tenant prefixes
  dci        Arista multi-site: DCI routers to every gateway, gateway to gateway across sites;
             NX-OS VRF-lite: each tenant's eBGP session at both ends and a ping across it
  firewall   each firewall's BGP to its leaf and its internet health check; on NX-OS the border's
             sessions to the firewall
  routes     default routes and the other sites' tenant subnets where the design says they must be
  traffic    Arista: every host to every host, allowed or blocked as the site's firewall policy says,
             and the internet; NX-OS: the internet from each tenant (anycast gateways cannot source
             host pings, see the plan's note)
"""
import json
import shutil
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent


class NoAlias(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def _y(p: Path) -> dict:
    try:
        return yaml.safe_load(p.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _hosts(inv: dict) -> dict:
    out = {}

    def walk(g):
        for h, v in (g.get("hosts") or {}).items():
            out.setdefault(h, {}).update(v or {})
        for c in (g.get("children") or {}).values():
            walk(c or {})
    walk(inv.get("all", inv))
    return out


def _folder(d: Path, kind: str) -> dict:
    """A fabric, DCI or edge folder: its settings and every device's host_vars (+ mgmt)."""
    meta = {}
    for f in d.glob(f"group_vars/*/{kind}.yaml"):
        meta.update(_y(f))
    devs = {}
    for h, v in _hosts(_y(d / "inventory.yaml")).items():
        if v.get("ansible_host"):
            devs[h] = {"mgmt": v["ansible_host"], **_y(d / "host_vars" / f"{h}.yaml")}
    return {"name": d.name, "dir": d, "meta": meta, "devices": devs,
            "design": json.loads((d / "design.json").read_text()) if (d / "design.json").exists() else {}}


def _ip(a: str) -> str:
    return str(a).split("/")[0]


def _net(cidr: str) -> str:
    """10.103.1.1/24 -> 10.103.1.0/24"""
    ip, ln = str(cidr).split("/")
    n = int(ln)
    v = sum(int(o) << (24 - 8 * i) for i, o in enumerate(ip.split(".")))
    v &= (0xFFFFFFFF << (32 - n)) & 0xFFFFFFFF
    return ".".join(str((v >> (24 - 8 * i)) & 255) for i in range(4)) + f"/{n}"


def _peer(l: dict) -> str:
    """A link's far end: peer_ip when the design has it, else the other address of the /31 (older NX-OS designs)."""
    if l.get("peer_ip"):
        return _ip(l["peer_ip"])
    a, n = str(l["ip"]).split("/") if "/" in str(l["ip"]) else (str(l["ip"]), "31")
    o = a.split(".")
    last = int(o[3]) ^ 1 if n == "31" else int(o[3]) + (1 if int(o[3]) % 4 == 1 else -1)
    return ".".join(o[:3] + [str(last)])


def _evpn(devs: dict, n: str) -> list:
    """A switch's EVPN peers: as the design lists them, or (older NX-OS designs) spines <-> leaves by loopback0."""
    v = devs[n]
    if v.get("evpn_peers"):
        return [_ip(x["ip"]) for x in v["evpn_peers"]]
    other = "leaf" if v.get("role") == "spine" else "spine"
    return [_ip(o["loopback0"]) for m, o in sorted(devs.items()) if o.get("role") == other and o.get("loopback0")]


def chk(cid, name, device, typ, expect, params=None, describe="", why=""):
    c = {"id": cid.lower().replace(".", "-").replace("/", "-"), "name": name, "device": device, "type": typ,
         "expect": expect, "describe": describe}
    if params:
        c["params"] = params
    if why:
        c["why"] = why
    return c


def build(corp: str) -> tuple[dict, dict]:
    cf = _y(REPO / "corps" / f"{corp}.yaml")
    if not cf:
        raise SystemExit(f"No corporation called {corp} (corps/{corp}.yaml)")
    fabs = [_folder(REPO / "fabrics" / n, "fabric") for n in cf.get("fabrics", []) if (REPO / "fabrics" / n / "inventory.yaml").exists()]
    names = {f["name"] for f in fabs}
    dcis, edges = [], []
    for d in sorted((REPO / "dci").glob("*/inventory.yaml")):
        x = _folder(d.parent, "dci")
        des = x["design"]
        sites = des.get("sites") if des.get("kind") == "multisite" else [des.get("fa"), des.get("fb")]
        if any(s in names for s in sites or []):
            dcis.append(x)
    for d in sorted((REPO / "edge").glob("*/inventory.yaml")):
        x = _folder(d.parent, "edge")
        if (x["meta"].get("edge") or {}).get("fabric") in names:
            edges.append(x)

    plat = {f["name"]: (f["meta"].get("fabric") or {}).get("platform") or "nxos" for f in fabs}
    title = {f["name"]: (f["meta"].get("fabric") or {}).get("name") or f["name"] for f in fabs}
    inv = {"eos": {}, "nxos": {}, "asa": {}}
    for f in fabs:
        for n, v in f["devices"].items():
            inv[plat[f["name"]]][n] = v["mgmt"]
    for x in dcis:
        p = (x["meta"].get("dci") or {}).get("platform") or "nxos"
        for n, v in x["devices"].items():
            inv[p].setdefault(n, v["mgmt"])
    for x in edges:
        for n, v in x["devices"].items():
            if v.get("edge_role") == "firewall":
                inv["asa"][n] = v["mgmt"]

    S = {k: [] for k in ("underlay", "overlay", "dci", "firewall", "routes", "traffic")}

    # ---------- per site ----------
    nets = {}                       # fabric -> [{vrf, gateway, host_ip, leaf}] (Arista)
    gw_of = {}                      # fabric -> (gateways sorted, shared VTEP)
    for f in fabs:
        fn, devs, p = f["name"], f["devices"], plat[f["name"]]
        fy = f["meta"].get("fabric") or {}
        for n, v in sorted(devs.items()):
            links = [_peer(l) for l in v.get("p2p_links") or []]
            if p == "eos":
                S["underlay"].append(chk(f"{n}-bfd", "BFD peers up", n, "bfd", {"up": links, "ignore": []}, describe=f"{len(links)} Up"))
                S["underlay"].append(chk(f"{n}-bgp", "Underlay BGP sessions", n, "bgp", {"established": links, "ignore": []},
                                         describe=f"{len(links)} Established"))
                peers = [x["ip"] for x in v.get("evpn_peers") or []]
                if peers:
                    what = {"spine": "EVPN sessions (route server)", "leaf": "EVPN sessions to the spines",
                            "gateway": "EVPN: spines and remote gateways"}.get(v.get("role"), "EVPN sessions")
                    S["overlay"].append(chk(f"{n}-evpn", what, n, "evpn", {"established": peers}, describe=f"{len(peers)} Established"))
            else:
                if fy.get("underlay") == "ospf":
                    S["underlay"].append(chk(f"{n}-ospf", "OSPF neighbors FULL", n, "nx_ospf", {"full": links},
                                             describe=f"{len(links)} FULL"))
                else:
                    S["underlay"].append(chk(f"{n}-bgp", "Underlay BGP sessions", n, "nx_bgp", {"established": links},
                                             describe=f"{len(links)} Established"))
                peers = _evpn(devs, n)
                if peers:
                    S["overlay"].append(chk(f"{n}-evpn", "EVPN sessions", n, "nx_evpn", {"established": peers},
                                            describe=f"{len(peers)} Established"))
        if p == "eos":
            gws = sorted(n for n, v in devs.items() if v.get("role") == "gateway")
            gw_of[fn] = (gws, _ip(devs[gws[0]]["loopback1"]) if gws else None)
            nets[fn] = [{"vrf": x["vrf"], "gateway": _ip(x["gateway"]), "net": _net(x["gateway"]),
                         "host_ip": x.get("host_ip") or _ip(x["gateway"]).rsplit(".", 1)[0] + ".11",
                         "host": x.get("host"), "leaf": n}
                        for n, v in sorted(devs.items()) if v.get("role") == "leaf" for x in v.get("networks") or []]
        else:
            leaves = {n: v for n, v in devs.items() if v.get("role") == "leaf"}
            for n, v in sorted(leaves.items()):
                others = [_ip(o["loopback1"]) for m, o in leaves.items() if m != n and o.get("loopback1")]
                if others:
                    S["overlay"].append(chk(f"{n}-nve", "NVE peers Up (the other leaves)", n, "nx_nve", {"up": others},
                                            describe=f"{len(others)} Up"))

    eos_fabs = [f["name"] for f in fabs if plat[f["name"]] == "eos"]
    # Arista gateways: the other sites' first tenant prefix, from both of their gateways
    for fn in eos_fabs:
        gws, _ = gw_of[fn]
        for other in eos_fabs:
            if other == fn or not gws or not nets.get(other) or not gw_of[other][0]:
                continue
            first = nets[other][0]
            S["overlay"].append(chk(f"{gws[0]}-prefix-{other}", f"Receives {title[other]} {first['vrf']} prefix from both its gateways",
                                    gws[0], "evpn_prefix", {"next_hop": gw_of[other][1], "min_routes": len(gw_of[other][0])},
                                    {"prefix": first["net"]}, describe=f"{len(gw_of[other][0])} routes via {gw_of[other][1]}"))

    # ---------- DCIs ----------
    for x in dcis:
        p = (x["meta"].get("dci") or {}).get("platform") or "nxos"
        if p == "eos":
            for n, v in sorted(x["devices"].items()):
                links = [l["peer_ip"] for l in v.get("p2p_links") or []]
                S["dci"].append(chk(f"{n}-bfd", "BFD to the gateways", n, "bfd", {"up": links, "ignore": []}, describe=f"{len(links)} Up"))
                S["dci"].append(chk(f"{n}-bgp", "BGP to the gateways", n, "bgp", {"established": links, "ignore": []},
                                    describe=f"{len(links)} Established"))
            for fn in eos_fabs:
                gws, _ = gw_of[fn]
                if not gws:
                    continue
                g0 = gws[0]
                src = _ip(next(f for f in fabs if f["name"] == fn)["devices"][g0]["loopback0"])
                for other in eos_fabs:
                    if other == fn or not gw_of[other][0]:
                        continue
                    og = gw_of[other][0][0]
                    olo = _ip(next(f for f in fabs if f["name"] == other)["devices"][og]["loopback0"])
                    S["dci"].append(chk(f"{g0}-ping-lo-{other}", f"Reach {og}'s loopback", g0, "ping", {"result": "reply"},
                                        {"target": olo, "source": src, "repeat": 3}, describe="replies"))
                    S["dci"].append(chk(f"{g0}-ping-vtep-{other}", f"Reach the {title[other]} gateways' shared VTEP", g0, "ping",
                                        {"result": "reply"}, {"target": gw_of[other][1], "source": src, "repeat": 3}, describe="replies",
                                        why="Sourced from Loopback0: a reply to the shared VTEP could land on the other gateway"))
        else:
            devs = x["devices"]
            for n, v in sorted(devs.items()):
                for l in v.get("dci_links") or []:
                    S["dci"].append(chk(f"{n}-{l['vrf']}-{l['peer_ip']}", f"{l['vrf']}: eBGP to {l['peer']}", n, "nx_bgp_vrf",
                                        {"established": [_ip(l["peer_ip"])]}, {"vrf": l["vrf"]}, describe="Established"))
            borders = sorted(n for n, v in devs.items() if v.get("dci_role") == "border")
            for a in borders:
                for b in borders:
                    if a == b:
                        continue
                    for l in devs[a].get("dci_links") or []:
                        peer = next((y for y in devs[b].get("dci_links") or [] if y["vrf"] == l["vrf"]), None)
                        if peer:
                            S["dci"].append(chk(f"{a}-ping-{b}-{l['vrf']}", f"{l['vrf']}: reach {b} across the DCI", a, "nx_ping",
                                                {"result": "reply"}, {"vrf": l["vrf"], "target": _ip(peer["ip"]), "source": _ip(l["ip"]), "repeat": 3},
                                                describe="replies"))

    # ---------- edges ----------
    policy = {}                     # fabric -> {vrf: {"allow": [...], "internet": bool}}
    fw_of = {}                      # fabric -> firewall edge links by vrf
    for x in edges:
        em = x["meta"].get("edge") or {}
        fab = em.get("fabric")
        fw = next((n for n, v in x["devices"].items() if v.get("edge_role") == "firewall"), None)
        border = next((n for n, v in x["devices"].items() if v.get("edge_role") == "border"), None)
        if fw:
            fv = x["devices"][fw]
            S["firewall"].append(chk(f"{fw}-bgp", f"BGP to {border or 'the leaf'}, one per tenant", fw, "asa_bgp",
                                     {"established": [_ip(l["peer_ip"]) for l in fv.get("edge_links") or []]},
                                     describe=f"{len(fv.get('edge_links') or [])} up"))
            if fv.get("track_ip"):
                S["firewall"].append(chk(f"{fw}-track", "Internet health check", fw, "asa_track", {"state": "Up"}, {"track": 10},
                                         describe="Reachability is Up"))
            policy[fab] = {l["vrf"]: {"allow": l.get("allow") or [], "internet": bool(l.get("internet"))} for l in fv.get("edge_links") or []}
            fw_of[fab] = {l["vrf"]: l for l in fv.get("edge_links") or []}
        if border and plat.get(fab) == "nxos":
            bv = x["devices"][border]
            standby = bool(bv.get("edge_standby"))
            for l in bv.get("edge_links") or []:
                S["firewall"].append(chk(f"{border}-{l['vrf']}-fw", f"{l['vrf']}: eBGP to {fw}", border, "nx_bgp_vrf",
                                         {"established": [_ip(l["peer_ip"])]}, {"vrf": l["vrf"]}, describe="Established"))
                S["routes"].append(chk(f"{border}-{l['vrf']}-default", f"{l['vrf']}: default route", border, "nx_route",
                                       {"via": None if standby else _ip(l["peer_ip"])}, {"vrf": l["vrf"], "prefix": "0.0.0.0/0"},
                                       describe="present" if standby else f"via {_ip(l['peer_ip'])} (the firewall)",
                                       why="A standby site may use the other site's firewall while the primary is up" if standby else ""))
                if l.get("internet") and l.get("source"):
                    S["traffic"].append(chk(f"{border}-{l['vrf']}-internet", f"{l['vrf']} to the internet", border, "nx_ping",
                                            {"result": "reply"}, {"vrf": l["vrf"], "target": em.get("test_ip", "8.8.8.8"),
                                                                  "source": _ip(l["source"]), "repeat": 5},
                                            describe="replies"))

    # ---------- Arista routes and traffic, from the networks, the firewall and its policy ----------
    for fn in eos_fabs:
        devs = next(f for f in fabs if f["name"] == fn)["devices"]
        fwleaf = next((n for n, v in devs.items() if v.get("firewall")), None)
        gws, vtep_gw = gw_of[fn]
        for x in nets.get(fn, []):
            leaf, vrf = x["leaf"], x["vrf"]
            fl = (fw_of.get(fn) or {}).get(vrf)
            if fl:
                via = _ip(fl["ip"]) if leaf == fwleaf else _ip(devs[fwleaf]["loopback1"])
                S["routes"].append(chk(f"{leaf}-{vrf}-default", f"{vrf} default route to the local firewall", leaf, "route",
                                       {"via": via}, {"vrf": vrf, "prefix": "0.0.0.0/0"},
                                       describe=f"via {via} ({'the firewall' if leaf == fwleaf else fwleaf})"))
            for other in eos_fabs:
                if other == fn:
                    continue
                for y in nets.get(other, []):
                    if y["vrf"] == vrf and vtep_gw:
                        S["routes"].append(chk(f"{leaf}-{vrf}-{y['net']}", f"{vrf} route to {title[other]}", leaf, "route",
                                               {"via": vtep_gw}, {"vrf": vrf, "prefix": y["net"]}, describe=f"via {vtep_gw} (own gateways)"))
        pol = policy.get(fn, {})
        for x in nets.get(fn, []):
            leaf, vrf, src = x["leaf"], x["vrf"], x["gateway"]
            for other in eos_fabs:
                for y in nets.get(other, []):
                    if y is x:
                        continue
                    same_site = other == fn
                    if y["vrf"] == vrf:
                        if same_site:
                            continue                 # same tenant, same site: nothing between them to test
                        res, why = "reply", ""
                    elif same_site:
                        ok = y["vrf"] in (pol.get(vrf) or {}).get("allow", [])
                        res, why = ("reply", "Through the local firewall") if ok else ("none", f"{vrf} may not reach {y['vrf']}")
                    elif y["vrf"] in (pol.get(vrf) or {}).get("allow", []):
                        res, why = "none", f"{vrf} to {y['vrf']} only inside a site"
                    else:
                        continue                     # other tenant, other site, never allowed: covered by the local checks
                    where = "" if same_site else f" in {title[other]}"
                    S["traffic"].append(chk(f"{leaf}-{vrf}-{y['host_ip']}", f"{vrf} to {y['vrf']}{where}", leaf, "ping",
                                            {"result": res}, {"vrf": vrf, "target": y["host_ip"], "source": src, "repeat": 5},
                                            describe="replies" if res == "reply" else "no reply (blocked by design)", why=why))
            if vrf in pol:
                res = "reply" if pol[vrf]["internet"] else "none"
                S["traffic"].append(chk(f"{leaf}-{vrf}-internet", f"{vrf} to the internet", leaf, "ping", {"result": res},
                                        {"vrf": vrf, "target": "8.8.8.8", "source": src, "repeat": 5},
                                        describe="replies" if res == "reply" else "no reply (no internet by design)"))

    titles = {"underlay": "Underlay inside each site", "dci": "DCI and reachability between sites", "overlay": "EVPN overlay",
              "firewall": "Firewalls and edges", "routes": "Tenant routes", "traffic": "Traffic between tenants, sites and the internet"}
    steps = [{"id": k, "title": titles[k], "checks": S[k]} for k in ("underlay", "dci", "overlay", "firewall", "routes", "traffic") if S[k]]
    # a check id must be unique within the plan
    seen = {}
    for s in steps:
        for c in s["checks"]:
            n = seen.get(c["id"], 0)
            seen[c["id"]] = n + 1
            if n:
                c["id"] += f"-{n + 1}"
    note = ("Arista pings run from the leaves, sourced from each tenant's gateway, so the firewall rules apply as for a PC on that "
            "subnet; each site's hosts are expected at their design address (.11 unless the design says otherwise)." if eos_fabs else "")
    if any(plat[f["name"]] == "nxos" for f in fabs):
        note += ((" " if note else "") + "NX-OS sites are tested up to the border: their anycast gateways exist on every leaf, so a leaf cannot "
                 "source a ping to a host elsewhere (the reply would land on another leaf); internet and DCI pings run from the borders.").strip()
    plan = {"name": corp, "title": f"{cf.get('title', corp)}: " + ", ".join(title[f['name']] for f in fabs), "corp": corp,
            "sites": [title[f["name"]] for f in fabs], "generated": "from the registry (tests/generate.py)",
            "description": note, "steps": steps}
    return plan, inv


def write(corp: str) -> dict:
    plan, inv = build(corp)
    out = REPO / "tests" / corp
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.yaml").write_text(f"# Generated from the registry by tests/generate.py: rebuild it after a design change.\n"
                                   + yaml.dump(plan, Dumper=NoAlias, sort_keys=False, width=200))
    groups = {g: {"hosts": {h: {"ansible_host": ip} for h, ip in sorted(hs.items())}} for g, hs in inv.items() if hs}
    (out / "inventory.yaml").write_text(f"# {plan['title']}: the devices the tests log in to\n"
                                        + yaml.safe_dump({"all": {"children": groups}}, sort_keys=False))
    created = _logins(corp, out, set(groups))
    n = sum(len(s["checks"]) for s in plan["steps"])
    return {"plan": corp, "checks": n, "steps": {s["id"]: len(s["checks"]) for s in plan["steps"]},
            "devices": {g: len(v["hosts"]) for g, v in groups.items()}, "created": created}


def _logins(corp: str, out: Path, groups: set) -> list:
    """For a group with no login yet: copy one from the platform's own folders (the encrypted vault included).
    Logins already in the plan are kept as they are."""
    gv, created = out / "group_vars", []
    have = lambda g: (gv / g / "connection.yaml").exists() or (g in ("eos", "asa") and (gv / g / "connection.yaml").exists())
    cf = _y(REPO / "corps" / f"{corp}.yaml")
    fabs = [REPO / "fabrics" / n for n in cf.get("fabrics", [])]
    for g in sorted(groups):
        if have(g):
            continue
        src = None
        if g in ("eos", "nxos"):
            for d in fabs:
                fy = {}
                for f in d.glob("group_vars/*/fabric.yaml"):
                    fy.update(_y(f).get("fabric") or {})
                if (fy.get("platform") or "nxos") == g:
                    src = next(d.glob("group_vars/*/connection.yaml"), None)
                    if src:
                        break
        else:   # asa: an edge's login, with the firewall's own settings on top
            for d in sorted((REPO / "edge").glob("*/group_vars/*/connection.yaml")):
                if (_y(next(d.parent.glob("edge.yaml"), d)).get("edge") or {}).get("fabric") in cf.get("fabrics", []):
                    src = d
                    break
        if not src:
            continue
        (gv / g).mkdir(parents=True, exist_ok=True)
        conn = _y(src)
        if g == "asa":
            fw = next((_y(h) for h in (src.parent.parent.parent / "host_vars").glob("*.yaml") if _y(h).get("edge_role") == "firewall"), {})
            conn.update({"ansible_connection": "ansible.netcommon.network_cli", "ansible_network_os": "cisco.asa.asa", "ansible_become": False})
            conn.update({k: v for k, v in fw.items() if k.startswith("ansible_")})
        (gv / g / "connection.yaml").write_text(f"# Login for the {g} devices, copied from {src.relative_to(REPO)}\n"
                                                + yaml.safe_dump(conn, sort_keys=False))
        created.append(f"group_vars/{g}/connection.yaml")
        vault = src.parent / "vault.yaml"
        if vault.exists():
            shutil.copyfile(vault, gv / g / "vault.yaml")
            created.append(f"group_vars/{g}/vault.yaml")
    return created


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python3 tests/generate.py <corporation>")
    print(json.dumps(write(sys.argv[1]), indent=1))
