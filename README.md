# Fabric automation platform

Design, build and operate Cisco Nexus 9000v VXLAN EVPN data centre fabrics from a browser, with the
configuration generated from a design, deployed by Ansible and kept in Git. Built as a home lab in GNS3:
two data centres joined by a DCI, and an internet edge with Cisco ASAv firewalls in active/standby.

![Operations map: two data centres, the DCI and both firewall edges on one screen](docs/ops-map.png)

## What it does

| Part | What it does |
| --- | --- |
| **Fabric designer** (`web/index.html`) | Spine-leaf fabric from a few parameters (presets from Mini 1×2 to Pod 4×16): IP and cabling plans, tenants and VLANs, host ports, border switches, config preview, then the inventory and variables for Ansible |
| **Fabric playbooks** | `day0` (POAP over dnsmasq), `underlay` (OSPF), `overlay` (BGP EVPN), `tcam`, `tenant` (L2/L3 VNIs, anycast gateway, ARP suppression), `validate` |
| **DCI designer** (`web/dci.html`) | VRF-lite interconnect between two fabrics' border switches: one subinterface and one eBGP session per tenant VRF |
| **Edge designer** (`web/edge.html`) | A firewall edge per site: ASAv subinterfaces per tenant, tenant-to-tenant policy, PAT to the internet, sites behind a DCI, primary or standby role, internet health check |
| **API** (`api/main.py`) | FastAPI service: saves designs, runs playbooks with streamed output, commits to Git, registry, corporations, deletes a fabric, DCI or edge with everything that belongs to it |
| **Operations** (`web/ops.html`, `api/monitor.py`) | Live state read over NX-API (switches) and Ansible (ASAv): switches, links, OSPF and BGP sessions, DC-to-DC and internet round trips, routing tables, firewall policy hit counts, NAT, which firewall each tenant is using, and an event log of every failover |

### Active/standby firewalls across the DCI

One firewall carries both sites; the other is a hot spare. The standby's border switch gives its own
firewall's default route local preference 50 and prepends its AS path, so the primary's route always wins
while it exists. Each firewall advertises its default route only while an SLA-tracked health check of its
internet gateway succeeds. Losing either the primary firewall or its internet link moves both sites to the
standby within seconds, and traffic returns to the primary on its own. Tested with repeated failovers in
both directions.

## Screenshots

**Fabric designer:** fabric size, naming, underlay and overlay, addressing and tenants. The plan, cabling,
switch configs and Ansible files update as you type.

![Fabric designer](docs/fabric-designer.png)

**DCI designer:** joins two fabrics' border switches through a DCI switch, with a subinterface and an eBGP
session per tenant on each link.

![DCI designer](docs/dci-designer.png)

**Edge designer:** a site's border switch to its ASAv firewall and the internet, with the firewall's role,
internet health check, link addressing and tenant policy. The checks warn about anything that would stop
failover from working.

![Edge designer](docs/edge-designer.png)

**Registry:** every fabric, DCI, edge and corporation on automation1, with a delete for each that removes
everything that belongs to it.

![Registry](docs/registry.png)

## Lab

![GNS3 topology: DCA and DCB (1 spine, 2 leaves and a border gateway each), DCI-01 between them, a firewall per site to the internet, and the management network](docs/gns3-topology.png)

Each data centre has one spine, two leaves and a border gateway (BGW). DCI-01 joins the two border
gateways with VRF-lite. Each border gateway also connects to its site's ASAv firewall
(DCA-BGFW-01 primary, DCB-BGFW-01 standby), and both firewalls reach the internet through the
`WWW` switch. Red lines are the out-of-band management network (MGMT1 and MGMT2 to MGMTNET);
PC1, PC2 and PC3 are test hosts in TENANT-A and TENANT-B.

| Component | Version |
| --- | --- |
| Switches | Cisco Nexus 9000v 10.5(5) |
| Firewalls | Cisco ASAv 9.24(1) |
| Emulator | GNS3 2.2 (GNS3 VM on Proxmox, plus remote compute servers) |
| Automation server | Ubuntu, Python 3, ansible-core 2.19+, `cisco.nxos`, `cisco.asa` (installed from GitHub), FastAPI, dnsmasq |

## Repository layout

```
web/         designer, DCI and edge designers, registry, operations pages
api/         main.py (designs, playbook runs, Git, registry), monitor.py (live status, event log)
playbooks/   day0, underlay, overlay, tcam, tenant, validate, dci, dci_validate, edge, edge_validate
templates/   Jinja2 templates for NX-OS and ASA configuration
fabrics/     one folder per fabric, written by the designer (inventory, group_vars, host_vars)
dci/         one folder per DCI
edge/        one folder per edge
corps/       corporations: named groups of sites shown together on the operations page
```

## Running it

1. Two Python virtual environments on the automation server: one for Ansible (`cisco.nxos`, `cisco.asa`,
   `ansible-pylibssh` or `paramiko`), one for the API (`fastapi`, `uvicorn`, `httpx`, `pyyaml`).
2. Start the API from the repository folder:
   ```bash
   uvicorn api.main:app --host 0.0.0.0 --port 8000
   ```
   It serves the pages too: open `http://<server>:8000/` for the designer and `/ops.html` for operations.
   In the lab it runs as a systemd service (`fabric-api`).
3. Design a fabric, save it, then run the playbooks from the page, or by hand:
   ```bash
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/day0.yaml -K
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/underlay.yaml
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/overlay.yaml
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/tcam.yaml
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/tenant.yaml
   ansible-playbook -i fabrics/<name>/inventory.yaml playbooks/validate.yaml
   ```
   Every playbook supports `--check` (dry run) and is idempotent: a repeat run reports no changes.
4. DCIs and edges follow the same pattern: `playbooks/dci.yaml`, `playbooks/edge.yaml`, each with a
   `_validate` playbook.

Optional settings for the operations monitor: `FABRIC_WATCH_SECONDS` (background reads, default 30,
0 turns them off), `FABRIC_EVENT_LOG` (event log file, default
`~/.local/state/fabric-platform/events.jsonl`).

## Arista ZTP (zero-touch first boot)

Give each switch its Management1 MAC in the Arista designer (Switches table, and the DCI routers' table), Save, then
run `eos_day0`. It writes each switch's first-boot config (hostname, management address, admin login as a salted
SHA-512 hash from the vault, eAPI on) to `~/.local/state/fabric-platform/ztp/<ip>.cfg`, readable by hugh only, and its
DHCP reservation, tagged `eos-ztp`, to `/srv/fabric-dhcp/<fabric>-ztp.hosts`. A switch that boots with no
startup-config gets its address and the boot file `http://<automation1>:8000/api/ztp/eos` from dnsmasq; the API gives
each switch only the config written for its own address. EOS saves it, reboots, and is then reachable over eAPI for
`eos_fabric` or `eos_dci`.

Pick one switch in the designer's Switches list to prepare only that one (from the command line:
`-e only=AP-LEAF-01`, not `--limit`, because the play runs on automation1 itself). The DHCP reservations always
cover every switch with a MAC, so preparing one never drops the others.

One-time setup on automation1 (the rest, `/srv/fabric-dhcp`, is already there for NX-OS POAP):
```
echo 'dhcp-option-force=tag:eos-ztp,option:bootfile-name,"http://10.50.99.10:8000/api/ztp/eos"' | sudo tee /etc/dnsmasq.d/arista-ztp.conf
sudo sed -i 's/^dhcp-option=option:tftp-server,/dhcp-option=tag:!eos-ztp,option:tftp-server,/' /etc/dnsmasq.d/ztp.conf
sudo dnsmasq --test && sudo systemctl restart dnsmasq && systemctl is-active dnsmasq
echo 'hugh ALL=(root) NOPASSWD: /usr/bin/systemctl restart dnsmasq' | sudo tee /etc/sudoers.d/fabric-dnsmasq >/dev/null
sudo chmod 0440 /etc/sudoers.d/fabric-dnsmasq && sudo visudo -cf /etc/sudoers.d/fabric-dnsmasq
```
The last two lines let the platform (running as hugh) restart dnsmasq, and do nothing else: that one command,
no password. `eos_day0` uses it whenever the reservations file changes, because dnsmasq re-reads a changed
file but keeps the entries it already had, so a corrected MAC would otherwise leave the old one in place.
The second line stops dnsmasq sending the TFTP server (option 66) to Arista ZTP switches. EOS fetches the boot
file over TFTP from that server whenever it is sent, so without this it asks TFTP for a file named after the URL
and never reaches the platform. NX-OS POAP still gets it. Don't leave backup copies (such as `ztp.conf.bak`) in
`/etc/dnsmasq.d`: dnsmasq reads every file there, so the duplicate settings stop it starting.

To run ZTP again on a built switch (console):
```
dir flash: | include zerotouch        ! a switch built by hand has zerotouch-config from `zerotouch disable`
delete flash:zerotouch-config         ! while that file exists, EOS never starts ZTP
write erase
reload                                ! answer no to saving the config
```
On the console, ZTP shows the DHCP offer (with `Boot File: http://...`), the download, then a reboot. The
designer's ZTP line, or `curl -s localhost:8000/api/ztp/status`, shows when each switch fetched its config.
Then run `eos_fabric` (or `eos_dci`) for that switch. The snapshot the deploy takes first holds only the
first-boot config: to go back to the switch as it was, restore the snapshot from before the `write erase`.

## Credentials

There are no passwords in this repository. Device logins are kept in Ansible Vault files, which are
not published, and the API never sends credentials to the browser. To run it, create a
`vault.yaml` per fabric, DCI and edge (`ansible-vault create`) with the variables that
`connection.yaml` refers to.

## Status

Built and tested: fabric designer and playbooks, API, operations dashboard with overview map,
corporations and event log, VRF-lite DCI, firewall edges with active/standby failover.
Planned: faster failover (BFD or shorter BGP timers), EVPN Multi-Site, a stretched fabric, replacing a switch.
