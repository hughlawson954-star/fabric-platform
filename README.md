# Fabric automation platform

Design, build, test and operate VXLAN EVPN data centre fabrics from a browser, on **Cisco Nexus (NX-OS)** and
**Arista EOS**. Configuration is generated from a design, deployed by Ansible and kept in Git. New switches
build themselves by zero-touch provisioning, every device's configuration is snapshotted and can be restored,
and a test centre proves the network still matches its design.

Built as a home lab in GNS3, with two corporations:

- **SARISTA (Arista):** three data centres (US, EU, AP) joined by two DCI routers through multi-domain EVPN
  gateways. Each DC has its own ASAv firewall and internet edge. 23 devices.
- **CORP AB (Cisco):** two NX-OS data centres joined by a VRF-lite DCI, with ASAv firewalls in
  active/standby across the DCI.

![Operations page, SARISTA view: three data centres, their firewalls and internet, and the DCI routers, all healthy](docs/sarista-ops.png)

## What it does

| Part | What it does |
| --- | --- |
| **Fabric designer, NX-OS** (`web/index.html`) | Spine-leaf fabric from a few parameters (presets from Mini 1×2 to Pod 4×16): IP and cabling plans, tenants and VLANs, host ports, border switches, config preview, then the inventory and variables for Ansible |
| **Arista fabric designer** (`web/eos.html`) | One site of a multi-site Arista corporation, numbered from its site number: spines, leaves, multi-domain EVPN gateways, the site's firewall and internet edge, and the shared DCI routers. Switch MACs for ZTP |
| **DCI and Edge designers, NX-OS** (`web/dci.html`, `web/edge.html`) | VRF-lite interconnect between two fabrics; a firewall edge per site with tenant policy, PAT to the internet and active/standby across a DCI |
| **Zero-touch provisioning** (`playbooks/eos_day0.yaml`, `api/ztp.py`; NX-OS `day0`) | A blank switch gets its management address and first-boot config from automation1 by itself: Arista ZTP over HTTP, Cisco POAP over TFTP, both through dnsmasq |
| **Deploy** (playbooks) | NX-OS: `underlay`, `overlay`, `tcam`, `tenant`, `dci`, `edge`. Arista: `eos_fabric`, `eos_edge`, `eos_dci`. Every playbook has a dry run (`--check`) and a `_validate` partner |
| **Test centre** (`web/tests.html`, `api/tests_api.py`, `playbooks/run_tests.yaml`) | Builds a corporation's test plan from its saved designs (Arista and Cisco), runs it against the live lab and checks every answer: BGP, OSPF, BFD, EVPN, VTEPs, routes, firewalls, tenant isolation, pings |
| **Snapshots** (`web/snapshots.html`, `api/snapshots.py`) | Save any device's running config, by device, site or corporation; history with deltas; masked diffs; restore (Arista config replace, NX-OS checkpoint rollback, ASA merge). A snapshot is taken automatically before every deploy |
| **Operations** (`web/ops.html`, `api/monitor.py`) | Live state over NX-API (Cisco), eAPI (Arista) and SSH (ASAv): switches, links, OSPF, BGP and EVPN sessions, DCI and internet round trips, routing tables, firewall policy hit counts, NAT, and an event log of every failover. One view per corporation |
| **Registry** (`web/registry.html`) | Every fabric, DCI, edge and corporation, read from the files in Git, with conflict checks between fabrics and a delete that removes everything that belongs to a design |
| **API** (`api/main.py`) | FastAPI service on port 8000: saves designs, runs playbooks with streamed output, commits to Git, serves the pages and the ZTP configs |

Every page shares one menu bar that stays at the top while scrolling, and every output box has a **Copy**
button.

## SARISTA: three Arista data centres

![SARISTA in GNS3: DC-US, DC-EU and DC-AP with DCI-R1 and DCI-R2 between them](docs/sarista-gns3.png)

Each data centre has two spines (EVPN route servers), two leaves and two multi-domain EVPN gateways, with
eBGP underlay, BFD and symmetric IRB for three tenants. Tenants A and B reach each other only through the
local firewall; tenant C is isolated. The gateways join the other sites through DCI-R1 and DCI-R2 and
re-originate routes between the local and remote EVPN domains. Each DC's LEAF-02 connects to an ASAv
firewall with a subinterface and an eBGP session per tenant, and the firewall gives each tenant its
internet access.

Every address and AS number follows from the site number: loopbacks 10.255.*n*.x, VTEPs 10.254.*n*.x, links
10.1*n*.0.0/24, tenant subnets 10.10*n*.*t*.0/24, AS 651*n*0 to 651*n*9. The designer reproduces the original
hand-built configs of all 18 switches, 2 DCI routers and 3 firewalls line for line.

![Arista fabric designer: the plan for DC-AP, with cabling, BGP sessions and tenant networks](docs/arista-designer-plan.png)

![Arista fabric designer: firewall and internet edge, with the tenant policy and the generated ASA config](docs/arista-edge-policy.png)

## CORP AB: two Cisco NX-OS data centres

![GNS3 topology: DCA and DCB (1 spine, 2 leaves and a border gateway each), DCI-01 between them, a firewall per site to the internet, and the management network](docs/gns3-topology.png)

Each data centre has one spine, two leaves and a border gateway (BGW), with an OSPF underlay and iBGP EVPN.
DCI-01 joins the two border gateways with VRF-lite. Each border gateway also connects to its site's ASAv
firewall (DCA-BGFW-01 primary, DCB-BGFW-01 standby), and both firewalls reach the internet through the `WWW`
switch.

![Operations map: two data centres, the DCI and both firewall edges on one screen](docs/ops-map.png)

### Active/standby firewalls across the DCI

One firewall carries both sites; the other is a hot spare. The standby's border switch gives its own
firewall's default route local preference 50 and prepends its AS path, so the primary's route always wins
while it exists. Each firewall advertises its default route only while an SLA-tracked health check of its
internet gateway succeeds. Losing either the primary firewall or its internet link moves both sites to the
standby within seconds, and traffic returns to the primary on its own. Tested with repeated failovers in
both directions.

## Test centre

A corporation's test plan is built from its saved designs: SARISTA's has 166 checks and CORP AB's has 50.
A run logs in to every device through Ansible and compares each answer with the design. It reads the
devices and changes nothing on them. The Detail column shows what was found where a check fails; that is
how two stale BGP neighbours in CORP AB were found and removed.

![Test centre: build a plan from the registry, then pick the steps to run](docs/tests-build-plan.png)

![SARISTA plan: 166 of 166 checks passed](docs/tests-sarista-166.png)

![CORP AB plan (NX-OS): 50 of 50 checks passed](docs/tests-corpab-50.png)

## Snapshots and restore

Snapshots are kept on the automation server, outside Git, readable only by the platform's user. The page
masks passwords, keys and SNMP communities before anything reaches the browser. Each snapshot shows how many
lines were added and removed since the one before, and any two can be compared. Restore starts with a dry
run.

![Configuration snapshots, filtered to SARISTA: the AP switches show the change from their first-boot config to the full build](docs/snapshots.png)

## Zero-touch provisioning (Arista)

![A blank Arista switch builds itself from automation1: enter the MAC, run eos_day0, erase and reload; the switch gets DHCP, fetches its config and is deployed](docs/ztp-flow.png)

Give each switch its Management1 MAC in the Arista designer, Save, then run `eos_day0`. It writes each
switch's first-boot config (hostname, management address, admin login as a salted SHA-512 hash from the
vault, eAPI on) to `~/.local/state/fabric-platform/ztp/<ip>.cfg`, and its DHCP reservation, tagged `eos-ztp`,
to `/srv/fabric-dhcp/<fabric>-ztp.hosts`. It then restarts dnsmasq so the reservations load cleanly. A switch
that boots with no startup-config gets its address and the boot file `http://<automation1>:8000/api/ztp/eos`.
The API gives each switch only the config written for its own address. EOS saves it, reboots, and is then
reachable over eAPI for `eos_fabric` or `eos_dci`.

Pick one switch in the designer's Switches list to prepare only that one (from the command line:
`-e only=AP-LEAF-01`, not `--limit`, because the play runs on the automation server itself).

One-time setup on the automation server (`/srv/fabric-dhcp` is already there for NX-OS POAP):
```bash
echo 'dhcp-option-force=tag:eos-ztp,option:bootfile-name,"http://10.50.99.10:8000/api/ztp/eos"' | sudo tee /etc/dnsmasq.d/arista-ztp.conf
sudo sed -i 's/^dhcp-option=option:tftp-server,/dhcp-option=tag:!eos-ztp,option:tftp-server,/' /etc/dnsmasq.d/ztp.conf
sudo dnsmasq --test && sudo systemctl restart dnsmasq && systemctl is-active dnsmasq
echo 'hugh ALL=(root) NOPASSWD: /usr/bin/systemctl restart dnsmasq' | sudo tee /etc/sudoers.d/fabric-dnsmasq >/dev/null
sudo chmod 0440 /etc/sudoers.d/fabric-dnsmasq && sudo visudo -cf /etc/sudoers.d/fabric-dnsmasq
```
- **Line 1** points ZTP switches at the platform.
- **Line 2** stops dnsmasq sending the TFTP server (option 66) to them. Whenever that option is present, EOS
  fetches the boot file over TFTP, asks for a file named after the URL, and never reaches the platform.
  NX-OS POAP still gets the option.
- **The sudo rule** lets the platform restart dnsmasq, and nothing else. dnsmasq re-reads a changed
  reservations file but keeps the entries it already had.
- **Backup files:** don't leave copies such as `ztp.conf.bak` in `/etc/dnsmasq.d`. dnsmasq reads every file
  there and won't start with the duplicate settings.

To run ZTP again on a built switch (console):
```
dir flash: | include zerotouch        ! a switch built by hand has zerotouch-config from `zerotouch disable`
delete flash:zerotouch-config         ! while that file exists, EOS never starts ZTP
write erase
reload                                ! answer no to saving the config
```
The snapshot a deploy takes first holds only the first-boot config. To go back to the switch as it was,
restore the snapshot from before the `write erase`.

This is how all six DC-AP switches and both DCI routers were rebuilt from blank. The three problems above
were found along the way:

![Switch console before the fix: ZTP turns the boot URL into a TFTP path and gets File Not Found](docs/ztp-console-tftp.png)

![dnsmasq after the fix: the reply has no option 66, and the switch releases its lease once it has its config](docs/ztp-dhcp.png)

![The platform's ZTP log: AP-LEAF-01's first-boot config served to its own address](docs/ztp-served.png)

## Working with the pages

![The menu bar on the Arista designer: every page as a button, the current one filled in, and the page's own sections underneath](docs/menu-bar.png)

![An output box with its Copy button, after a click](docs/copy-button.png)

**NX-OS designers and registry**

![Fabric designer](docs/fabric-designer.png)

![DCI designer](docs/dci-designer.png)

![Edge designer](docs/edge-designer.png)

![Registry](docs/registry.png)

## Lab

| Component | Version |
| --- | --- |
| Cisco switches | Nexus 9000v 10.5(5) |
| Arista switches and DCI routers | vEOS-lab 4.37.1F |
| Firewalls | Cisco ASAv 9.24(1) |
| Emulator | GNS3 2.2 (GNS3 VM on Proxmox, plus remote compute servers) |
| Automation server | Ubuntu, Python 3, ansible-core 2.19+, `cisco.nxos`, `arista.eos`, `cisco.asa`, FastAPI, dnsmasq |

## Repository layout

```
web/         designers (NX-OS, Arista, DCI, edge), registry, operations, test centre, snapshots;
             sitenav.js (menu bar) and copybox.js (Copy buttons) shared by every page
api/         main.py (designs, playbook runs, Git, registry), monitor.py (live status, event log),
             snapshots.py, ztp.py, tests_api.py
playbooks/   NX-OS: day0, underlay, overlay, tcam, tenant, validate, dci, edge (+ _validate)
             Arista: eos_day0, eos_fabric, eos_validate, eos_edge, eos_dci (+ _validate)
             run_tests, snapshot_restore
templates/   Jinja2 templates for NX-OS, EOS and ASA configuration
fabrics/     one folder per fabric, written by the designers (inventory, group_vars, host_vars)
dci/         one folder per DCI
edge/        one folder per edge
corps/       corporations: named groups of sites shown together on the operations page
tests/       one folder per test plan, built from the registry
```

## Running it

1. Two Python virtual environments on the automation server: one for Ansible (`cisco.nxos`, `arista.eos`,
   `cisco.asa`, `ansible-pylibssh` or `paramiko`), one for the API (`fastapi`, `uvicorn`, `httpx`, `pyyaml`).
2. Start the API from the repository folder:
   ```bash
   uvicorn api.main:app --host 0.0.0.0 --port 8000
   ```
   It serves the pages too: open `http://<server>:8000/`. In the lab it runs as a systemd service
   (`fabric-api`).
3. Design a fabric, save it, then run the playbooks from the page, or by hand. An Arista site:
   ```bash
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/eos_day0.yaml      # first boot files
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/eos_fabric.yaml --check
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/eos_fabric.yaml
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/eos_validate.yaml
   ```
   An NX-OS fabric: `day0`, `underlay`, `overlay`, `tcam`, `tenant`, `validate`, in that order.
   Every deploy has a dry run (`--check`) and is idempotent: a repeat run reports no changes.

Optional settings: `FABRIC_WATCH_SECONDS` (background reads for the operations page, default 30, 0 turns
them off), `FABRIC_EVENT_LOG` (event log file), `FABRIC_SNAPSHOT_BEFORE_DEPLOY` (0 turns off the
automatic snapshot before a deploy).

## Credentials

There are no passwords in this repository. Device logins are kept in Ansible Vault files, which are
encrypted before they are committed, and the API never sends credentials to the browser. ZTP first-boot
configs hold only a salted hash of the admin password, are kept outside Git, and are served only to the
switch they were written for. Snapshots are kept outside Git too. To run the platform, create a `vault.yaml`
per fabric, DCI and edge (`ansible-vault create`) with the variables that `connection.yaml` refers to.

## Status

**Built and tested:**
- NX-OS and Arista designers and playbooks;
- ZTP (Arista) and POAP (NX-OS);
- VRF-lite DCI and multi-domain EVPN DCI;
- firewall edges, with active/standby failover on CORP AB;
- the test centre (SARISTA 166 of 166, CORP AB 50 of 50);
- snapshots and restore on all three platforms;
- the operations dashboard with corporation views and the event log.

**Next:** one corporation designer that scales to 50+ sites and mixes Cisco and Arista per role. It will
have pool-based numbering, DCI routers as EVPN route servers, and sites that can be added without
renumbering. SARISTA will keep its current addressing, and CORP AB will be shown as existing sites.
