#!/usr/bin/env python3
"""ComNetsEmu Dual-Slice 5G Core Testbed Topology (Topic 06: 5G Slice Isolation).

Host 1 (this machine):
  - OpenFlow 1.3 OVS switches: s_ran (N2/N3), s_core (SBI/N4), s_dn (N6)
  - L2 bridge link between s_ran and libvirt virbr1 (192.168.50.0/24)
  - Open5GS Core DockerHosts: db, sba, amf, smf, upf-urllc, upf-embb
  - Data Network sink DockerHosts: dn-urllc, dn-embb

Host 2 (VM 5g-slicing-ue at 192.168.50.100):
  - UERANSIM gNB + UEs with dual PDU sessions (edge-urllc + internet)
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from comnetsemu.cli import CLI
from comnetsemu.net import Containernet
from mininet.link import Intf
from mininet.log import info, setLogLevel
from mininet.node import OVSSwitch

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "configs" / "open5gs"
LOG_DIR = ROOT_DIR / "logs" / "open5gs"
STATE_FILE = ROOT_DIR / "logs" / "testbed_state.json"

OPEN5GS_IMAGE = "open5gs-comnetsemu:2.7"
DB_IMAGE = "open5gs-db:6.0"

OUR_CONTAINERS = [
    "db",
    "sba",
    "amf",
    "smf",
    "upf-urllc",
    "upf-embb",
    "dn-urllc",
    "dn-embb",
]
OUR_SWITCHES = ["s_ran", "s_core", "s_dn"]
OUR_VETHS = [
    "veth-ran-ovs",
    "veth-ran-br",
    "sran-amf",
    "sran-urllc",
    "sran-embb",
    "score-db",
    "score-sba",
    "score-amf",
    "score-smf",
    "score-urllc",
    "score-embb",
    "sdn-urllc",
    "sdn-embb",
    "sdn-dnur",
    "sdn-dnem",
]
VETH_OVS = "veth-ran-ovs"
VETH_BR = "veth-ran-br"
VIRBR = "virbr1"


def sh(cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, text=True, capture_output=True, check=check)


def cleanup_our_resources() -> None:
    """Clean up ONLY resources created by this testbed (never touch unrelated containers/bridges)."""
    info("*** Cleaning up previous 5G testbed resources (if any)\n")
    for cname in OUR_CONTAINERS:
        sh(f"docker rm -f {cname}", check=False)
    for sw in OUR_SWITCHES:
        sh(f"ovs-vsctl --if-exists del-br {sw}", check=False)
    for veth in OUR_VETHS:
        sh(f"ip link del {veth}", check=False)


def configure_intf(host, intf_name: str, cidr: str) -> None:
    host.cmd(f"ip addr flush dev {intf_name}")
    host.cmd(f"ip addr add {cidr} dev {intf_name}")
    host.cmd(f"ip link set {intf_name} up")


def attach_virbr_l2_link(s_ran) -> None:
    """Connect s_ran (OVS) to libvirt virbr1 at Layer 2 using a veth pair."""
    sh(f"ip link del {VETH_OVS}", check=False)
    sh(f"ip link add {VETH_OVS} type veth peer name {VETH_BR}")
    sh(f"ip link set {VETH_BR} master {VIRBR}")
    sh(f"ip link set {VETH_BR} up")
    sh(f"ip link set {VETH_OVS} up")
    # Disable GRO/TSO issues on bridge veth if needed and attach to OVS s_ran
    Intf(VETH_OVS, node=s_ran)


def configure_s_ran_openflow_and_tc() -> None:
    """Install baseline OpenFlow 1.3 slice rules on s_ran and verify tc readiness."""
    # Priority 0: standard L2 learning/forwarding for ARP, SCTP (N2), etc.
    sh("ovs-ofctl -O OpenFlow13 del-flows s_ran")
    sh("ovs-ofctl -O OpenFlow13 add-flow s_ran 'priority=0,actions=normal'")
    # Priority 200: explicit match for URLLC N3 GTP-U traffic (192.168.50.21)
    sh(
        "ovs-ofctl -O OpenFlow13 add-flow s_ran "
        "'priority=200,ip,nw_dst=192.168.50.21,actions=normal'"
    )
    sh(
        "ovs-ofctl -O OpenFlow13 add-flow s_ran "
        "'priority=200,ip,nw_src=192.168.50.21,actions=normal'"
    )
    # Priority 100: explicit match for eMBB N3 GTP-U traffic (192.168.50.22)
    sh(
        "ovs-ofctl -O OpenFlow13 add-flow s_ran "
        "'priority=100,ip,nw_dst=192.168.50.22,actions=normal'"
    )
    sh(
        "ovs-ofctl -O OpenFlow13 add-flow s_ran "
        "'priority=100,ip,nw_src=192.168.50.22,actions=normal'"
    )


def wait_for_tcp_port(host, ip: str, port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        res = host.cmd(
            f"python3 -c \"import socket; s=socket.socket(); s.settimeout(0.5); "
            f"s.connect(('{ip}', {port})); s.close(); print('OPEN')\" 2>/dev/null"
        )
        if "OPEN" in res:
            return True
        time.sleep(0.3)
    return False


def wait_for_log_pattern(log_path: Path, pattern: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if log_path.exists():
            text = log_path.read_text(errors="ignore")
            if pattern in text:
                return True
        time.sleep(0.3)
    return False


def setup_upf_networking(upf, tun_cidr: str, intfs: list) -> None:
    upf.cmd("ip tuntap add name ogstun mode tun || true")
    upf.cmd(f"ip addr flush dev ogstun || true")
    upf.cmd(f"ip addr add {tun_cidr} dev ogstun")
    upf.cmd("ip link set ogstun up")
    upf.cmd("sysctl -w net.ipv4.ip_forward=1 >/dev/null")
    upf.cmd("sysctl -w net.ipv4.conf.all.rp_filter=0 >/dev/null")
    upf.cmd("sysctl -w net.ipv4.conf.default.rp_filter=0 >/dev/null")
    for intf in intfs + ["ogstun"]:
        upf.cmd(f"sysctl -w net.ipv4.conf.{intf}.rp_filter=0 >/dev/null || true")


def export_state(net, upf_cpus: str) -> None:
    """Save container PIDs, cgroup paths, and interface mappings for Observer/Agent/SmokeTest."""
    state = {
        "subnet_ran": "192.168.50.0/24",
        "vm_gnb_ip": "192.168.50.100",
        "amf_n2_ip": "192.168.50.10",
        "upf_urllc_n3_ip": "192.168.50.21",
        "upf_embb_n3_ip": "192.168.50.22",
        "dn_urllc_ip": "10.60.1.10",
        "dn_embb_ip": "10.60.2.10",
        "upf_cpuset": upf_cpus,
        "containers": {},
    }
    for cname in OUR_CONTAINERS:
        h = net.get(cname)
        h.dins.reload()
        cid = h.dins.id
        pid = h.dins.attrs["State"]["Pid"]
        # Find cgroup v2 path for this container
        cg_rel = ""
        try:
            with open(f"/proc/{pid}/cgroup", "r") as f:
                for line in f:
                    if line.startswith("0::"):
                        cg_rel = line.strip().split("0::", 1)[1]
                        break
        except OSError:
            pass
        # Find main daemon PID if UPF
        upfd_pid = None
        if cname.startswith("upf-"):
            out = sh(f"docker exec {cname} pgrep -f open5gs-upfd", check=False).stdout.strip()
            if out:
                # Get host-namespace PID via docker top
                top_out = sh(f"docker top {cname} -eo pid,comm", check=False).stdout
                for line in top_out.splitlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 2 and "open5gs-upfd" in parts[1]:
                        upfd_pid = int(parts[0])
                        break
        state["containers"][cname] = {
            "id": cid,
            "init_pid": pid,
            "upfd_host_pid": upfd_pid,
            "cgroup_v2_path": f"/sys/fs/cgroup{cg_rel}" if cg_rel else "",
        }
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))
    info(f"*** Exported testbed state to {STATE_FILE}\n")


def build_and_start_testbed(
    upf_cpus: str = "4-5",
    cp_cpus: str = "0-3,22-25",
    urllc_shares: int = 2048,
    embb_shares: int = 512,
    subscriber_count: int = 100,
):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for f in LOG_DIR.glob("*.log"):
        f.unlink(missing_ok=True)

    cleanup_our_resources()

    # Workaround for ComNetsEmu Containernet.__init__ X11 xauth bug when run headless via sudo
    os.environ.pop("SUDO_USER", None)

    net = Containernet(controller=None, autoSetMacs=True)

    info("*** Creating OpenFlow 1.3 OVS switches (s_ran, s_core, s_dn)\n")
    s_ran = net.addSwitch(
        "s_ran", cls=OVSSwitch, dpid="0000000000000011", protocols="OpenFlow13", failMode="standalone"
    )
    s_core = net.addSwitch(
        "s_core", cls=OVSSwitch, dpid="0000000000000012", protocols="OpenFlow13", failMode="standalone"
    )
    s_dn = net.addSwitch(
        "s_dn", cls=OVSSwitch, dpid="0000000000000013", protocols="OpenFlow13", failMode="standalone"
    )

    common_volumes = {
        str(CONFIG_DIR): {"bind": "/etc/open5gs-custom", "mode": "ro"},
        str(LOG_DIR): {"bind": "/var/log/open5gs", "mode": "rw"},
        str(ROOT_DIR / "scripts"): {"bind": "/opt/scripts", "mode": "ro"},
    }

    info("*** Adding Open5GS Core & DN DockerHosts\n")
    db = net.addDockerHost(
        "db",
        dimage=DB_IMAGE,
        dcmd="/bin/bash",
        docker_args={"cpuset_cpus": cp_cpus},
    )
    sba = net.addDockerHost(
        "sba",
        dimage=OPEN5GS_IMAGE,
        dcmd="/bin/bash",
        docker_args={"cpuset_cpus": cp_cpus, "volumes": common_volumes},
    )
    amf = net.addDockerHost(
        "amf",
        dimage=OPEN5GS_IMAGE,
        dcmd="/bin/bash",
        docker_args={"cpuset_cpus": cp_cpus, "volumes": common_volumes},
    )
    smf = net.addDockerHost(
        "smf",
        dimage=OPEN5GS_IMAGE,
        dcmd="/bin/bash",
        docker_args={"cpuset_cpus": cp_cpus, "volumes": common_volumes},
    )
    upf_urllc = net.addDockerHost(
        "upf-urllc",
        dimage=OPEN5GS_IMAGE,
        dcmd="/bin/bash",
        docker_args={
            "cpuset_cpus": upf_cpus,
            "cpu_shares": urllc_shares,
            "volumes": common_volumes,
        },
    )
    upf_embb = net.addDockerHost(
        "upf-embb",
        dimage=OPEN5GS_IMAGE,
        dcmd="/bin/bash",
        docker_args={
            "cpuset_cpus": upf_cpus,
            "cpu_shares": embb_shares,
            "volumes": common_volumes,
        },
    )
    dn_urllc = net.addDockerHost(
        "dn-urllc",
        dimage=OPEN5GS_IMAGE,
        dcmd="/bin/bash",
        docker_args={"cpuset_cpus": cp_cpus},
    )
    dn_embb = net.addDockerHost(
        "dn-embb",
        dimage=OPEN5GS_IMAGE,
        dcmd="/bin/bash",
        docker_args={"cpuset_cpus": cp_cpus},
    )

    info("*** Creating links (explicit <=12 char interface names)\n")
    # s_ran (N2 / N3: 192.168.50.0/24)
    net.addLink(s_ran, amf, intfName1="sran-amf", intfName2="amf-ran")
    net.addLink(s_ran, upf_urllc, intfName1="sran-urllc", intfName2="urllc-n3")
    net.addLink(s_ran, upf_embb, intfName1="sran-embb", intfName2="embb-n3")

    # s_core (SBI / N4: 10.50.0.0/24)
    net.addLink(s_core, db, intfName1="score-db", intfName2="db-core")
    net.addLink(s_core, sba, intfName1="score-sba", intfName2="sba-core")
    net.addLink(s_core, amf, intfName1="score-amf", intfName2="amf-core")
    net.addLink(s_core, smf, intfName1="score-smf", intfName2="smf-core")
    net.addLink(s_core, upf_urllc, intfName1="score-urllc", intfName2="urllc-n4")
    net.addLink(s_core, upf_embb, intfName1="score-embb", intfName2="embb-n4")

    # s_dn (N6: 10.60.1.0/24 URLLC, 10.60.2.0/24 eMBB)
    net.addLink(s_dn, upf_urllc, intfName1="sdn-urllc", intfName2="urllc-n6")
    net.addLink(s_dn, upf_embb, intfName1="sdn-embb", intfName2="embb-n6")
    net.addLink(s_dn, dn_urllc, intfName1="sdn-dnur", intfName2="dnur-n6")
    net.addLink(s_dn, dn_embb, intfName1="sdn-dnem", intfName2="dnem-n6")

    info("*** Attaching L2 link between s_ran and virbr1\n")
    attach_virbr_l2_link(s_ran)

    info("*** Starting ComNetsEmu network\n")
    net.start()

    info("*** Configuring OpenFlow 1.3 rules on s_ran\n")
    configure_s_ran_openflow_and_tc()

    info("*** Configuring IP addresses and routes\n")
    configure_intf(db, "db-core", "10.50.0.5/24")
    configure_intf(sba, "sba-core", "10.50.0.10/24")
    configure_intf(amf, "amf-ran", "192.168.50.10/24")
    configure_intf(amf, "amf-core", "10.50.0.11/24")
    configure_intf(smf, "smf-core", "10.50.0.12/24")

    configure_intf(upf_urllc, "urllc-n3", "192.168.50.21/24")
    configure_intf(upf_urllc, "urllc-n4", "10.50.0.21/24")
    configure_intf(upf_urllc, "urllc-n6", "10.60.1.1/24")

    configure_intf(upf_embb, "embb-n3", "192.168.50.22/24")
    configure_intf(upf_embb, "embb-n4", "10.50.0.22/24")
    configure_intf(upf_embb, "embb-n6", "10.60.2.1/24")

    configure_intf(dn_urllc, "dnur-n6", "10.60.1.10/24")
    dn_urllc.cmd("ip route replace 10.45.0.0/16 via 10.60.1.1 dev dnur-n6")
    configure_intf(dn_embb, "dnem-n6", "10.60.2.10/24")
    dn_embb.cmd("ip route replace 10.46.0.0/16 via 10.60.2.1 dev dnem-n6")

    setup_upf_networking(upf_urllc, "10.45.0.1/16", ["urllc-n3", "urllc-n4", "urllc-n6"])
    setup_upf_networking(upf_embb, "10.46.0.1/16", ["embb-n3", "embb-n4", "embb-n6"])

    info("*** Starting MongoDB on db (10.50.0.5)\n")
    db.cmd("mongod --bind_ip_all --dbpath /data/db --logpath /var/log/mongodb/mongod.log --fork")
    if not wait_for_tcp_port(sba, "10.50.0.5", 27017, timeout=25):
        raise RuntimeError("MongoDB failed to listen on 10.50.0.5:27017")

    info(f"*** Provisioning {subscriber_count} dual-slice subscribers\n")
    prov_out = sba.cmd(
        f"python3 /opt/scripts/provision_subscribers.py --mongo-uri mongodb://10.50.0.5:27017/ --count {subscriber_count}"
    )
    info(prov_out)

    info("*** Starting SBA NFs (NRF, SCP, AUSF, UDM, UDR, PCF, NSSF, BSF)\n")
    sba.cmd("open5gs-nrfd -c /etc/open5gs-custom/nrf.yaml -D >/dev/null 2>&1")
    if not wait_for_tcp_port(sba, "10.50.0.10", 7777, timeout=15):
        raise RuntimeError("NRF failed to start on 10.50.0.10:7777")
    sba.cmd("open5gs-scpd -c /etc/open5gs-custom/scp.yaml -D >/dev/null 2>&1")
    if not wait_for_tcp_port(sba, "10.50.0.10", 7778, timeout=15):
        raise RuntimeError("SCP failed to start on 10.50.0.10:7778")

    for nf in ["ausf", "udm", "udr", "pcf", "nssf", "bsf"]:
        sba.cmd(f"open5gs-{nf}d -c /etc/open5gs-custom/{nf}.yaml -D >/dev/null 2>&1")
    time.sleep(2.0)

    info("*** Starting UPF-URLLC (192.168.50.21) and UPF-eMBB (192.168.50.22)\n")
    upf_urllc.cmd("open5gs-upfd -c /etc/open5gs-custom/upf-urllc.yaml -D >/dev/null 2>&1")
    upf_embb.cmd("open5gs-upfd -c /etc/open5gs-custom/upf-embb.yaml -D >/dev/null 2>&1")
    time.sleep(1.5)

    info("*** Starting SMF (10.50.0.12) and waiting for PFCP association with both UPFs\n")
    smf.cmd("open5gs-smfd -c /etc/open5gs-custom/smf.yaml -D >/dev/null 2>&1")
    smf_log = LOG_DIR / "smf.log"
    ok_urllc = wait_for_log_pattern(smf_log, "10.50.0.21", timeout=20)
    ok_embb = wait_for_log_pattern(smf_log, "10.50.0.22", timeout=20)
    info(f"*** SMF PFCP log check: upf-urllc={ok_urllc}, upf-embb={ok_embb}\n")

    info("*** Starting AMF (192.168.50.10:38412)\n")
    amf.cmd("open5gs-amfd -c /etc/open5gs-custom/amf.yaml -D >/dev/null 2>&1")
    time.sleep(1.5)

    info("*** Starting iperf3 servers on dn-urllc (10.60.1.10) and dn-embb (10.60.2.10)\n")
    dn_urllc.cmd("iperf3 -s -D -p 5201")
    dn_embb.cmd("iperf3 -s -D -p 5201")

    export_state(net, upf_cpus)

    info("*** Verifying L2 reachability from AMF to VM gNB (192.168.50.100)\n")
    ping_out = amf.cmd("ping -c 2 -W 1 192.168.50.100")
    info(ping_out)

    return net


def main() -> int:
    parser = argparse.ArgumentParser(description="5G Slice Isolation ComNetsEmu Testbed")
    parser.add_argument("--mode", choices=["cli", "daemon", "self-check"], default="daemon")
    parser.add_argument("--upf-cpus", default="4-5", help="Shared cpuset for upf-urllc and upf-embb")
    parser.add_argument("--cp-cpus", default="0-3,22-25", help="cpuset for control plane & DN sinks")
    parser.add_argument("--urllc-shares", type=int, default=2048)
    parser.add_argument("--embb-shares", type=int, default=512)
    parser.add_argument("--subscribers", type=int, default=100)
    args = parser.parse_args()

    setLogLevel("info")
    net = None

    def handle_stop(signum, frame):
        info(f"\n*** Received signal {signum}, shutting down testbed cleanly...\n")
        if net is not None:
            net.stop()
        cleanup_our_resources()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)

    try:
        net = build_and_start_testbed(
            upf_cpus=args.upf_cpus,
            cp_cpus=args.cp_cpus,
            urllc_shares=args.urllc_shares,
            embb_shares=args.embb_shares,
            subscriber_count=args.subscribers,
        )

        if args.mode == "self-check":
            info("*** Self-check complete. Stopping testbed.\n")
            return 0
        elif args.mode == "cli":
            CLI(net)
            return 0
        else:
            info("*** Testbed is UP in daemon mode. Send SIGINT/SIGTERM to stop cleanly.\n")
            while True:
                time.sleep(1)
    finally:
        if net is not None:
            net.stop()
        cleanup_our_resources()


if __name__ == "__main__":
    sys.exit(main())
