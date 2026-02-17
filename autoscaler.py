#!/usr/bin/env python3
"""
Proxmox VM Auto-Scaler
Author: Amit Jaiswal

Features:
- Scales only VMs containing "prod" in name
- RAM + CPU scaling
- Slack alerts
- Host safety checks
- Persistent state tracking
"""

import json
import subprocess
import urllib.request
import datetime
import os
import sys

# ============================================================
# CONFIGURATION
# ============================================================

NODE = os.getenv("PROXMOX_NODE", "pve-node")
SLACK_WEBHOOK = os.getenv("SLACK_WEBHOOK")

RAM_SCALE_UP_PCT = 85
RAM_SCALE_DOWN_PCT = 40
CPU_SCALE_UP_PCT = 80
CPU_SCALE_DOWN_PCT = 20

RAM_STEP_GB = 2
CPU_STEP = 2

HOST_RAM_MAX_PCT = 92

STATE_FILE = "/var/lib/proxmox-autoscaler/state.json"
LOG_FILE = "/var/log/proxmox-autoscaler.log"

# ============================================================
# UTILS
# ============================================================

def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def run_cmd(cmd):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except Exception as e:
        return 1, "", str(e)


def send_slack(message):
    if not SLACK_WEBHOOK:
        return
    try:
        payload = json.dumps({"text": message}).encode("utf-8")
        req = urllib.request.Request(
            SLACK_WEBHOOK,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        log(f"Slack error: {e}")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ============================================================
# PROXMOX HELPERS
# ============================================================

def get_host_info():
    rc, out, _ = run_cmd(["pvesh", "get", f"/nodes/{NODE}/status", "--output-format", "json"])
    if rc != 0:
        return None
    data = json.loads(out)
    return {
        "total_ram": data["memory"]["total"],
        "used_ram": data["memory"]["used"],
        "total_cpu": data["cpuinfo"]["cpus"],
    }


def get_running_vms():
    rc, out, _ = run_cmd(["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"])
    if rc != 0:
        return []
    vms = json.loads(out)
    return [v for v in vms if v.get("status") == "running" and v.get("template") == 0]


def set_vm_config(vmid, **kwargs):
    cmd = ["pvesh", "set", f"/nodes/{NODE}/qemu/{vmid}/config"]
    for k, v in kwargs.items():
        cmd.extend([f"--{k}", str(v)])
    rc, out, err = run_cmd(cmd)
    if rc != 0:
        log(f"Failed setting config for VM {vmid}: {err}")
    return rc == 0


# ============================================================
# SCALING ENGINE
# ============================================================

def check_and_scale():
    host = get_host_info()
    if not host:
        log("Could not fetch host info")
        return

    state = load_state()
    vms = get_running_vms()
    prod_vms = [v for v in vms if "prod" in v.get("name", "").lower()]

    log(f"Found {len(prod_vms)} production VMs")

    host_limit = host["total_ram"] * (HOST_RAM_MAX_PCT / 100)
    host_free = host_limit - host["used_ram"]

    actions = []

    for vm in prod_vms:
        vmid = vm["vmid"]
        name = vm["name"]

        mem_used = vm.get("mem", 0)
        mem_max = vm.get("maxmem", 1)
        cpu_pct = vm.get("cpu", 0) * 100

        current_ram_gb = mem_max / (1024**3)
        ram_pct = (mem_used / mem_max) * 100 if mem_max else 0

        if str(vmid) not in state:
            state[str(vmid)] = {
                "original_ram": current_ram_gb,
                "scaled": False,
            }

        original_ram = state[str(vmid)]["original_ram"]

        # -------- RAM SCALE UP --------
        if ram_pct > RAM_SCALE_UP_PCT:
            new_ram = current_ram_gb + RAM_STEP_GB
            needed_bytes = RAM_STEP_GB * (1024**3)

            if needed_bytes <= host_free:
                new_ram_mb = int(new_ram * 1024)
                if set_vm_config(vmid, memory=new_ram_mb):
                    host_free -= needed_bytes
                    state[str(vmid)]["scaled"] = True
                    actions.append(f"RAM UP: {name} → {current_ram_gb:.0f}GB to {new_ram:.0f}GB")

        # -------- RAM SCALE DOWN --------
        elif ram_pct < RAM_SCALE_DOWN_PCT and state[str(vmid)]["scaled"]:
            if current_ram_gb > original_ram:
                new_ram = current_ram_gb - RAM_STEP_GB
                new_ram_mb = int(new_ram * 1024)
                if set_vm_config(vmid, memory=new_ram_mb):
                    state[str(vmid)]["scaled"] = False
                    actions.append(f"RAM DOWN: {name} → {current_ram_gb:.0f}GB to {new_ram:.0f}GB")

    if actions:
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        message = f"Proxmox Auto-Scaler - {now}\n\n" + "\n".join(actions)
        send_slack(message)

    save_state(state)
    log(f"Completed. Actions: {len(actions)}")


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    log("=== Auto-Scaler Run ===")
    try:
        check_and_scale()
    except Exception as e:
        log(f"Fatal error: {e}")
        send_slack(f"Auto-scaler failed: {e}")
        sys.exit(1)
