"""Arista zero-touch provisioning: hands each booting switch the first-boot config eos_day0.yaml wrote for it.

DHCP (dnsmasq, tag eos-ztp) gives the switch its management IP and the boot file
http://<automation1>:8000/api/ztp/eos. The switch asks for it from that IP, and gets the config written for
that IP only (~/.local/state/fabric-platform/ztp/<ip>.cfg): a switch cannot fetch another switch's file.
EOS saves what it gets as startup-config and reboots with it.
"""
import datetime
import json
import os
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

ZTP = Path(os.environ.get("FABRIC_ZTP_DIR", str(Path.home() / ".local/state/fabric-platform/ztp")))
IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
router = APIRouter(prefix="/api/ztp")
on_fetch = None            # main.py hooks this to the event log


def _log(ip: str, what: str):
    ZTP.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(ZTP / "served.jsonl", "a") as f:
        f.write(json.dumps({"t": datetime.datetime.now().isoformat(timespec="seconds"), "ip": ip, "what": what}) + "\n")


@router.get("/eos", response_class=PlainTextResponse)
def eos(request: Request):
    ip = request.client.host if request.client else ""
    if not IPV4.match(ip):
        raise HTTPException(400, "Unknown client address")
    f = ZTP / f"{ip}.cfg"
    if not f.exists():
        _log(ip, "refused: no ZTP config for this address")
        raise HTTPException(404, f"No ZTP config for {ip}: run eos_day0 for its fabric first")
    text = f.read_text()
    m = re.search(r"^hostname (\S+)", text, re.M)
    _log(ip, f"served {m.group(1) if m else '?'}")
    if on_fetch:
        on_fetch(m.group(1) if m else ip, ip)
    return PlainTextResponse(text)


@router.get("/status")
def status():
    """Which first-boot configs are ready and which switches fetched theirs (no config contents)."""
    ready = []
    for f in sorted(ZTP.glob("*.cfg")) if ZTP.exists() else []:
        m = re.search(r"^hostname (\S+)", f.read_text(), re.M)
        ready.append({"ip": f.stem, "hostname": m.group(1) if m else None,
                      "written": datetime.datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds")})
    served = []
    if (ZTP / "served.jsonl").exists():
        for line in (ZTP / "served.jsonl").read_text().splitlines()[-200:]:
            try:
                served.append(json.loads(line))
            except ValueError:
                continue
    return {"ready": ready, "served": list(reversed(served))[:50]}
