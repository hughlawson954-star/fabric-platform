# Test centre

Read-only tests of a built network, run by Ansible and scored against the design.

| Part | File |
| --- | --- |
| Test plans, one folder each | `tests/<plan>/plan.yaml`, `inventory.yaml`, `group_vars/` |
| Engine: command lists and scoring | `tests/testkit.py` |
| Plan builder: a corporation's plan from the registry | `tests/generate.py` |
| Runbook | `playbooks/run_tests.yaml` |
| API | `api/tests_api.py` (router), `api/tests_main.py` (standalone app, port 8001) |
| Page | `web/tests.html` |

## Build a plan from the registry

The test page's **Build plan** (or `python3 tests/generate.py <corporation>`) writes `tests/<corporation>/plan.yaml` and
`inventory.yaml` from the corporation's fabrics, edges and DCIs as the designers saved them, Arista and Cisco alike.
Build it again after a design change. A new plan copies each platform's login from the platform's own folders
(`group_vars/<eos|nxos|asa>/`, the encrypted vaults included); logins already in the plan are kept.

NX-OS sites are tested up to the border: their anycast gateways exist on every leaf, so a leaf cannot source a
ping to a host elsewhere. Internet and DCI pings run from the borders.

## Run from the command line

```
cd ~/lab/fabric-platform
source ~/netauto/bin/activate
ansible-playbook -i tests/sarista/inventory.yaml playbooks/run_tests.yaml -e test_plan=sarista -f 20
ansible-playbook ... -e test_steps=dci,traffic        # only some steps
```

Results go to `~/.local/state/fabric-platform/test-runs/<plan>-<date>-<time>/` (`report.json`, the raw answers
and the log). The page shows the same runs.

## Plan format

```yaml
name: sarista
title: "SARISTA: DC-US and DC-EU"
sites: [US, EU]
steps:
  - id: underlay                 # lower case, used in -e test_steps
    title: Underlay inside each DC
    checks:
      - id: us-spine-01-bgp
        name: Underlay BGP sessions
        device: US-SPINE-01      # must be in inventory.yaml
        type: bgp
        expect: {established: [10.11.0.1, 10.11.0.3], ignore: []}
        describe: 2 Established  # shown as "Expected"
        why: optional note shown when the row is opened
```

| Type | Runs | `params` | `expect` |
| --- | --- | --- | --- |
| `bfd` | `show bfd peers` (EOS) | | `up: [peers]`, `ignore: [peers]` |
| `bgp` | `show ip bgp summary` (EOS) | | `established: [peers]`, `ignore: [peers]` |
| `evpn` | `show bgp evpn summary` (EOS) | | `established: [peers]`, `ignore: [peers]` |
| `route` | `show ip route vrf V P` (EOS) | `vrf`, `prefix` | `via: <next hop or VTEP>` |
| `evpn_prefix` | `show bgp evpn route-type ip-prefix P` (EOS) | `prefix` | `next_hop`, `min_routes` |
| `ping` | `ping [vrf V] T source S repeat N` (EOS) | `vrf`, `target`, `source`, `repeat` | `result: reply` or `none` |
| `asa_bgp` | `show bgp summary` (ASA) | | `established: [neighbors]` |
| `asa_track` | `show track N` (ASA) | `track` | `state: Up` |
| `nx_ospf` | `show ip ospf neighbors` (NX-OS) | | `full: [neighbor addresses]` |
| `nx_bgp` | `show bgp ipv4 unicast summary` (NX-OS) | | `established: [peers]` |
| `nx_evpn` | `show bgp l2vpn evpn summary` (NX-OS) | | `established: [peers]` |
| `nx_bgp_vrf` | `show bgp vrf V ipv4 unicast summary` (NX-OS) | `vrf` | `established: [peers]` |
| `nx_nve` | `show nve peers` (NX-OS) | | `up: [VTEPs]` |
| `nx_route` | `show ip route P vrf V` (NX-OS) | `vrf`, `prefix` | `via: <next hop>` or empty for "present" |
| `nx_ping` | `ping T vrf V source S count N` (NX-OS) | `vrf`, `target`, `source`, `repeat` | `result: reply` or `none` |

`ignore` lists peers that may be down without failing the check (for example, gateways of a DC not built yet).
Peers not listed in either are reported if they are not up, but do not fail the check.

## Credentials

`group_vars/eos/connection.yaml` and `group_vars/asa/connection.yaml` read `vault_eos_password` and
`vault_asa_password` from `group_vars/all/vault.yaml`, which you create from `vault.example.yaml` and encrypt with
`ansible-vault encrypt`. The pre-commit hook refuses it unencrypted. Nothing in this folder sends a password to the page.
