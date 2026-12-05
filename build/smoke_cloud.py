#!/usr/bin/env python3
"""Smoke test of the cloud images under QEMU/KVM: smoke_cloud.py DIRECTORY [--logs DIR] [--only CASE ...]

DIRECTORY is the cloud stage's output (the .xz images). Each case boots one image on a larger disk with a synthetic
NoCloud seed and a throwaway SSH key, and checks first-boot provisioning over SSH from the LAN side: the interfaces, the
accounts, the administrator's login (console menu, commands, scp and sftp), the services, the grown root, the guest agent
(with and without its virtio channel) and that nothing answers on the WAN side. A machine with one network card must
become a single-interface appliance: Secure Shell from private networks only, no WebUI and nothing open to every source.

Needs qemu-system-x86_64, qemu-img, OVMF, /dev/kvm, ssh, scp, sftp, ssh-keygen and xorriso (or cloud-localds,
genisoimage). The guest reaches no network: both cards are user-mode networks that only forward ports from this machine.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import contextlib
from dataclasses import dataclass
import json
import lzma
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import smoke  # noqa: E402
from stages import CLOUD_SIZE_GIB  # noqa: E402
import vm  # noqa: E402

# The console menu, or the hidden-entry screen it shows first while the administrator has no password.
CONSOLE = r"Set the administrator password|Appliance overview"
# The note of CloudConfiguration::singleInterface. QEMU's forwarded connections come from 10.0.2.2, a private source.
ONE_CARD = r"FreeSense cloud: One network interface: Secure Shell is accepted from 10\.0\.0\.0/8"
BOOT_TIMEOUT, SSH_TIMEOUT = 600, 300
# Each machine gets a disk this much larger than its image: the first boot must grow the root into it.
GROW_GIB = 16
CHANNEL = "org.qemu.guest_agent.0"
PACKAGES = ("FreeSense-cloud-init", "FreeSense-pkg-Qemu-Guest-Agent", "FreeSense-pkg-Open-VM-Tools")
HOSTNAME, TIMEZONE = "fs-smoke.example.test", "Europe/Copenhagen"
# The WAN is what QEMU's DHCP gives its first client; the LAN is static, as the System needs it.
WAN_ADDRESS, LAN_ADDRESS, WAN_DNS = "10.0.2.15", "10.0.3.1", "10.0.2.3"
WAN_MAC, LAN_MAC = "52:54:00:12:34:01", "52:54:00:12:34:02"


@dataclass(frozen=True)
class Case:
    name: str
    filesystem: str
    format: str
    uefi: bool
    # virtio, or sata as a VMware-like disk whose device name differs: the image must boot by label.
    disk: str = "virtio"
    agent: bool = False
    cards: int = 2
    second_boot: bool = False
    # Network config version 1 as Proxmox's Cloud-Init drive writes it, instead of version 2.
    proxmox: bool = False
    # A WAN with a static address and gateway. Only these cases have a default route: QEMU's DHCP server names no router
    # on a restricted network, and without a default route the System does not forward.
    static_wan: bool = False


CASES = (
    Case("bios-ufs-qcow2-agent", "ufs", "qcow2", False, agent=True, second_boot=True),
    Case("uefi-ufs-vmdk", "ufs", "vmdk", True, disk="sata", static_wan=True),
    Case("bios-zfs-raw", "zfs", "raw", False, disk="sata", static_wan=True),
    Case("uefi-zfs-qcow2-agent", "zfs", "qcow2", True, agent=True, proxmox=True),
    Case("uefi-ufs-raw-one-card", "ufs", "raw", True, cards=1, proxmox=True),
)


def image_file(directory: Path, filesystem: str, form: str) -> Path:
    found = sorted(directory.glob(f"*-{filesystem}.{form}.xz"))
    if len(found) != 1:
        raise ValueError(f"expected one {filesystem} {form} image in {directory}, found {len(found)}")
    return found[0]


def unpack(packed: Path, target: Path) -> Path:
    """Decompress, leaving holes for runs of zeros."""
    empty = bytes(1 << 20)
    with lzma.open(packed) as source, target.open("wb") as stream:
        while block := source.read(1 << 20):
            if block == empty:
                stream.seek(len(block), 1)
            else:
                stream.write(block)
        stream.truncate()
    return target


def meta_data(instance: str) -> str:
    return f"instance-id: {instance}\nlocal-hostname: fs-smoke\n"


# What Proxmox adds to every user data by default: the default user and a package upgrade. Neither may happen.
PROXMOX_USER_DATA = "manage_etc_hosts: true\nchpasswd:\n  expire: False\nusers:\n  - default\npackage_upgrade: true\n"


def user_data(public_key: str, proxmox: bool = False) -> str:
    return (f"#cloud-config\nfqdn: {HOSTNAME}\ntimezone: {TIMEZONE}\nssh_authorized_keys:\n  - {public_key}\n"
            + (PROXMOX_USER_DATA if proxmox else ""))


def network_config(cards: int, static_wan: bool = False) -> str:
    """Network config version 2. The LAN comes first, so that the default route alone must make the other card the WAN."""
    address = f"    addresses: [{WAN_ADDRESS}/24]\n" if static_wan else "    dhcp4: true\n"
    wan = (f"  uplink:\n    match:\n      macaddress: \"{WAN_MAC}\"\n{address}"
           f"    nameservers:\n      addresses: [{WAN_DNS}]\n    routes:\n      - to: default\n        via: 10.0.2.2\n")
    if cards == 1:
        return "version: 2\nethernets:\n" + wan
    lan = f"  inside:\n    match:\n      macaddress: \"{LAN_MAC}\"\n    addresses: [{LAN_ADDRESS}/24]\n"
    return "version: 2\nethernets:\n" + lan + wan


def proxmox_network_config(cards: int = 2) -> str:
    """Version 1 in the layout of Proxmox's nocloud_network(). The static LAN comes first and neither card names a
    gateway, as with `ip=dhcp` on one card and a bare static address on the other: the DHCP card must become the WAN.
    With one card only the DHCP card is described."""
    def card(name: str, mac: str, subnet: str) -> str:
        return f"    - type: physical\n      name: {name}\n      mac_address: '{mac}'\n      subnets:\n      {subnet}"

    inside = card("eth1", LAN_MAC, f"- type: static\n        address: '{LAN_ADDRESS}'\n        netmask: '255.255.255.0'\n")
    return ("version: 1\nconfig:\n"
            + (inside if cards == 2 else "")
            + card("eth0", WAN_MAC, "- type: dhcp4\n")
            + f"    - type: nameserver\n      address:\n      - '{WAN_DNS}'\n      search:\n      - 'example.test'\n")


def seed(directory: Path, files: dict) -> Path:
    paths = {}
    for name, text in files.items():
        paths[name] = directory / name
        paths[name].write_text(text, encoding="utf-8", newline="\n")
    target = directory / "cidata.iso"
    if shutil.which("cloud-localds"):
        command = ["cloud-localds", "--network-config", str(paths["network-config"]), str(target), str(paths["user-data"]),
                   str(paths["meta-data"])]
    else:
        maker = ["xorriso", "-as", "mkisofs"] if shutil.which("xorriso") else [shutil.which("genisoimage") or "mkisofs"]
        command = [*maker, "-quiet", "-output", str(target), "-volid", "cidata", "-joliet", "-rock",
                   *[str(path) for path in paths.values()]]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return target


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    try:
        for entry in sockets:
            entry.bind(("127.0.0.1", 0))
        return [entry.getsockname()[1] for entry in sockets]
    finally:
        for entry in sockets:
            entry.close()


def ports_of(cards: int) -> dict:
    names = ("wan-ssh", "wan-https", "lan-ssh", "lan-https")[:cards * 2]
    return dict(zip(names, free_ports(len(names))))


def arguments(case: Case, disk: Path, cidata: Path, ports: dict, store: Path | None, firmware: str | None,
              channel: Path | None) -> list[str]:
    command = ["qemu-system-x86_64", "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "3072",
               "-display", "none", "-monitor", "none", "-no-reboot", "-serial", "stdio"]
    if case.uefi:
        command += ["-drive", f"if=pflash,format=raw,readonly=on,file={firmware}", "-drive", f"if=pflash,format=raw,file={store}"]
    device = "virtio-blk-pci" if case.disk == "virtio" else "ide-hd"
    command += ["-drive", f"if=none,id=disk,format=qcow2,file={disk}", "-device", f"{device},drive=disk,bootindex=1",
                "-drive", f"if=none,id=seed,media=cdrom,format=raw,readonly=on,file={cidata}", "-device", "ide-cd,drive=seed,bus=ide.2"]
    # restrict=on: the guest reaches nothing; only the forwarded ports below go in.
    forward = "".join(f",hostfwd=tcp:127.0.0.1:{ports[name]}-{WAN_ADDRESS}:{port}"
                      for name, port in (("wan-ssh", 22), ("wan-https", 443)))
    command += ["-netdev", f"user,id=wan,restrict=on{forward}", "-device", f"virtio-net-pci,netdev=wan,mac={WAN_MAC},romfile="]
    if case.cards == 2:
        forward = "".join(f",hostfwd=tcp:127.0.0.1:{ports[name]}-{LAN_ADDRESS}:{port}"
                          for name, port in (("lan-ssh", 22), ("lan-https", 443)))
        command += ["-netdev", f"user,id=lan,restrict=on,net=10.0.3.0/24,host=10.0.3.2,dns=10.0.3.3,dhcpstart=10.0.3.100{forward}",
                    "-device", f"virtio-net-pci,netdev=lan,mac={LAN_MAC},romfile="]
    if channel is not None:
        command += ["-device", "virtio-serial-pci", "-chardev", f"socket,id=qga,path={channel},server=on,wait=off",
                    "-device", f"virtserialport,chardev=qga,name={CHANNEL}"]
    return command


class Machine(smoke.Machine):
    """The serial console of one virtual machine; expect() and stop() are the installer smoke test's."""

    def __init__(self, command: list[str], log: Path):
        self.log, self.text, self.position = log, "", 0
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()


def ssh_banner(port: int, timeout: float = 8) -> bool:
    """QEMU accepts a forwarded connection itself; only what the guest sends proves that it is open."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            return connection.recv(4) == b"SSH-"
    except OSError:
        return False


def tls_answers(port: int, timeout: float = 8) -> bool:
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            with context.wrap_socket(connection):
                return True
    except (OSError, ssl.SSLError):
        return False


def ssh_options(key: Path) -> list[str]:
    return ["-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=no", "-o",
            "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR", "-i", str(key)]


def ssh_command(key: Path, port: int, user: str, remote: str) -> list[str]:
    return ["ssh", *ssh_options(key), "-p", str(port), f"{user}@127.0.0.1", remote]


def guest(key: Path, port: int, script: str, timeout: int = 300) -> tuple[int, str]:
    """Run a script as root. It goes over standard input, so nothing in it shows in a process list."""
    try:
        result = subprocess.run(ssh_command(key, port, "root", "/bin/sh -s"), input=script, capture_output=True, text=True,
                                errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return result.returncode, result.stdout + result.stderr


def configured(expression: str) -> str:
    """A shell command that is true when the XPath expression holds in the guest's configuration."""
    code = ('$d = new DOMDocument; $d->load("/cf/conf/freesense/config.xml"); '
            'exit((new DOMXPath($d))->evaluate($argv[1]) ? 0 : 1);')
    return f"/usr/local/bin/php -r '{code}' 'boolean({expression})'"


ADMINISTRATOR = '/freesense/system/user[uid="0"]/bcrypt-hash'


def disk_gib(case: Case) -> int:
    return CLOUD_SIZE_GIB[case.filesystem] + GROW_GIB


def checks_script(case: Case, instance: str) -> str:
    """One `ok NAME` or `FAIL NAME` line for each check, and END when all have run."""
    zfs = case.filesystem == "zfs"
    # More than the image itself can hold, so only a grown root passes.
    wanted = CLOUD_SIZE_GIB[case.filesystem] + GROW_GIB // 2
    checks = {
        "cloud-instance": configured(f'/freesense/cloudinit/instance_id="{instance}"'),
        "cloud-init-done": "cloud-init status --wait >/dev/null; rc=$?; [ $rc -eq 0 ] || [ $rc -eq 2 ]",
        "hostname": f"[ \"$(hostname)\" = {HOSTNAME} ]",
        "timezone": f"cmp -s /etc/localtime /usr/share/zoneinfo/{TIMEZONE}",
        "wan-address": f"ifconfig vtnet0 | grep -q 'inet {WAN_ADDRESS} '",
        "lan-address": f"ifconfig vtnet1 | grep -q 'inet {LAN_ADDRESS} '",
        "roles": configured('/freesense/interfaces/wan/if="vtnet0" and /freesense/interfaces/lan/if="vtnet1"'),
        "dns-server": configured(f'/freesense/system/dnsserver="{WAN_DNS}"'),
        "administrator-locked": configured(f'{ADMINISTRATOR}="*"'),
        "administrator-shell": "grep -q '^admin:.*:/etc/rc[.]initial$' /etc/master.passwd && test -x /etc/rc.initial",
        "root-has-no-password": "grep -Eq '^root:([*]|[*]LOCKED[*][*]?):' /etc/master.passwd",
        "no-cloud-account": "! pw usershow freebsd",
        "no-empty-password": "! awk -F: '!/^#/ && NF > 1 && $2 == \"\"' /etc/master.passwd | grep -q .",
        "ssh-keys-only": "sshd -T -f /etc/ssh/sshd_config.freesense | grep -qi '^passwordauthentication no'",
        "host-keys-made": "test -s /etc/ssh/ssh_host_ed25519_key",
        "host-id-made": "test -s /etc/hostid",
        "first-boot-done": "test ! -e /firstboot",
        "packet-filter": "pfctl -si | grep -q 'Status: Enabled'",
        "resolver": "sockstat -46l | grep -q 'unbound.*:53 '",
        "disk-recovered": "! gpart show | grep -q CORRUPT",
        "root-grown": (f"[ \"$(zpool list -Hp -o size zroot)\" -gt $(({wanted} * 1073741824)) ]" if zfs else
                       f"[ \"$(df -k / | awk 'NR == 2 {{ print $2 }}')\" -gt $(({wanted} * 1048576)) ]"),
        "packages": " && ".join(f"pkg info -e {name}" for name in PACKAGES),
        "no-agent-setting": "! grep -Eq 'qemu_guest_agent|vmware_guest' /etc/rc.conf",
        "qemu-agent": "pgrep -q qemu-ga" if case.agent else "! pgrep -q qemu-ga",
        "vmware-tools-off": "! pgrep -q vmtoolsd",
    }
    if case.static_wan:
        checks["forwarding"] = "[ \"$(sysctl -n net.inet.ip.forwarding)\" = 1 ]"
        checks["default-route"] = "route -n get default | grep -q 'gateway: 10[.]0[.]2[.]2'"
    if case.cards == 1:
        del checks["lan-address"]
        checks["roles"] = configured('count(/freesense/interfaces/*)=1 and /freesense/interfaces/wan/if="vtnet0" '
                                     'and /freesense/interfaces/wan/single')
        checks["webui-off"] = (configured('/freesense/lan_webui/mode="disabled"')
                               + " && ! sockstat -46l | grep -Eq ':(80|443) '")
        checks["management-private-only"] = (
            "pfctl -sr | grep -Eq '^pass in .*from 10[.]0[.]0[.]0/8 to .*port = (ssh|22) '"
            " && ! pfctl -sr | grep -E '^pass in .*from any ' | grep -Eq 'port = (ssh|http|https|22|80|443) '")
    if zfs:
        checks["pool-healthy"] = "zpool status -x zroot | grep -q healthy"
        checks["boot-environments"] = "bectl check"
    lines = ["export PATH=/sbin:/bin:/usr/sbin:/usr/bin:/usr/local/sbin:/usr/local/bin"]
    for name, command in checks.items():
        lines.append(f"if ( {command} ) >/dev/null 2>&1; then echo 'ok {name}'; else echo 'FAIL {name}'; fi")
    return "\n".join([*lines, "echo END", ""])


def failed_checks(output: str) -> list[str]:
    lines = output.splitlines()
    if "END" not in lines:
        raise ValueError("the checks did not finish in the guest: " + output[-500:])
    return [line[5:] for line in lines if line.startswith("FAIL ")]


def password_script(password: str) -> str:
    """Set the administrator password through its owner, as the console does, and start the management service again."""
    code = ('require "/usr/local/FreeSense/autoload.php"; '
            '$store = new \\FreeSense\\Config\\ConfigurationStore("/cf/conf/freesense"); '
            '(new \\FreeSense\\Auth\\Accounts\\AccountService($store, new \\FreeSense\\Auth\\Accounts\\AccountOs()))'
            '->resetAdministratorPassword(getenv("FS_SMOKE_PASSWORD"));')
    return (f"set -e\nFS_SMOKE_PASSWORD='{password}' /usr/local/bin/php -r '{code}'\n"
            "service freesense_management restart\n")


DIAGNOSTICS = """cloud-init status --long 2>&1; tail -n 40 /var/log/cloud-init.log 2>&1; ifconfig -a; netstat -rn4
sockstat -46l; pfctl -sr 2>&1 | head -60; ps axww | grep -E 'sshd|nginx|unbound|qemu-ga'; tail -n 60 /var/log/messages 2>&1
"""


def agent_ping(path: Path, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(10)
                client.connect(str(path))
                client.sendall(b'{"execute": "guest-ping"}\n')
                line = client.makefile("rb").readline()
                if json.loads(line.lstrip(b"\xff")) == {"return": {}}:
                    return
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise ValueError("the guest agent did not answer over its virtio channel")
        time.sleep(3)


def wait_ssh(machine: Machine, key: Path, port: int) -> None:
    deadline = time.monotonic() + SSH_TIMEOUT
    while guest(key, port, "true\n", 30)[0] != 0:
        if machine.process.poll() is not None:
            raise ValueError("the machine stopped before SSH answered")
        if time.monotonic() >= deadline:
            raise ValueError("SSH did not answer")
        time.sleep(5)


def require_closed(ports: dict, side: str) -> None:
    if ssh_banner(ports[f"{side}-ssh"]):
        raise ValueError(f"SSH answers on the {side.upper()}")
    if tls_answers(ports[f"{side}-https"]):
        raise ValueError(f"HTTPS answers on the {side.upper()}")


def admin_menu(command: list[str], timeout: float = 120) -> None:
    """Sign in with a terminal, wait for the console menu and leave it with 0."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = bytearray()

    def read() -> None:
        while block := process.stdout.read1(4096):
            output.extend(block)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def seen() -> str:
        return vm.clean(bytes(output).decode("utf-8", errors="replace"))

    try:
        deadline = time.monotonic() + timeout
        while "Logout" not in seen():
            if process.poll() is not None or time.monotonic() >= deadline:
                raise ValueError("ssh admin@ did not open the console menu: " + seen()[-400:])
            time.sleep(0.2)
        process.stdin.write(b"0\r")
        process.stdin.flush()
        status = process.wait(timeout=max(1, deadline - time.monotonic()))
        reader.join(10)
        if status != 0 or "Session closed" not in seen():
            raise ValueError(f"option 0 of the console menu did not end the SSH session (status {status})")
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("the console menu did not answer over SSH: " + seen()[-400:]) from None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        reader.join(10)
        # A session that ended by itself may leave unsent input behind.
        with contextlib.suppress(OSError):
            process.stdin.close()
        process.stdout.close()


def admin_login(key: Path, port: int, directory: Path, run=subprocess.run) -> None:
    """The administrator signs in with the key of the seed: a command, files in both directions and the console menu."""
    def checked(name: str, command: list[str], expected: int = 0, **options) -> str:
        result = run(command, capture_output=True, text=True, errors="replace", timeout=90, **options)
        if result.returncode != expected:
            raise ValueError(f"ssh admin@: {name} ended with status {result.returncode}: {(result.stderr or '')[-300:]}")
        return result.stdout

    # A command runs in /bin/sh without the menu, and its status comes back.
    if checked("a command", ssh_command(key, port, "admin", "id -u; echo menu-free"), stdin=subprocess.DEVNULL) != "0\nmenu-free\n":
        raise ValueError("ssh admin@ with a command did not answer with the command's output alone")
    checked("an exit status", ssh_command(key, port, "admin", "exit 7"), 7, stdin=subprocess.DEVNULL)
    sent, returned = directory / "sent", directory / "returned"
    sent.write_bytes(secrets.token_bytes(4096))
    remote = "/root/smoke-transfer"
    # sftp uses the subsystem, scp -O the older protocol: both go through the login shell.
    checked("sftp", ["sftp", *ssh_options(key), "-P", str(port), "-b", "-", "admin@127.0.0.1"],
            input=f"put {sent.as_posix()} {remote}\n")
    checked("scp", ["scp", "-O", *ssh_options(key), "-P", str(port), f"admin@127.0.0.1:{remote}", str(returned)],
            stdin=subprocess.DEVNULL)
    if not returned.is_file() or returned.read_bytes() != sent.read_bytes():
        raise ValueError("the file copied with sftp and scp differs")
    checked("removing the test file", ssh_command(key, port, "admin", f"rm {remote}"), stdin=subprocess.DEVNULL)


def shut_down(machine: Machine, key: Path, port: int) -> None:
    guest(key, port, "shutdown -p now\n", 60)
    machine.stop(wait=180)


def verify(case: Case, machine: Machine, key: Path, ports: dict, instance: str, channel: Path | None, log: Path) -> None:
    lan = ports["lan-ssh"]
    try:
        status, output = guest(key, lan, checks_script(case, instance), 600)
        failed = failed_checks(output)
        if failed:
            raise ValueError("checks failed: " + ", ".join(failed))
        if channel is not None:
            agent_ping(channel)
        admin_login(key, lan, key.parent)
        admin_menu(["ssh", "-tt", *ssh_options(key), "-p", str(lan), "admin@127.0.0.1"])
        if not ssh_banner(lan):
            raise ValueError("the SSH probe does not see SSH on the LAN")
        require_closed(ports, "wan")
        # Without a password there is no WebUI. With one it listens for the LAN, and still not for the WAN.
        status, output = guest(key, lan, password_script("Smoke-" + secrets.token_hex(12)))
        if status != 0:
            raise ValueError("setting the administrator password failed: " + output[-800:])
        deadline = time.monotonic() + 90
        while not tls_answers(ports["lan-https"]):
            if time.monotonic() >= deadline:
                raise ValueError("the WebUI does not answer on the LAN after the password was set")
            time.sleep(5)
        require_closed(ports, "wan")
        # The probe of the WAN means something only if it can succeed: without the packet filter SSH answers there.
        guest(key, lan, "pfctl -d\n", 60)
        try:
            if not ssh_banner(ports["wan-ssh"]):
                raise ValueError("the WAN probe cannot reach the guest at all, so it proves nothing")
        finally:
            guest(key, lan, "pfctl -e\n", 60)
    except ValueError:
        with log.with_suffix(".guest.log").open("w", encoding="utf-8") as stream:
            stream.write(guest(key, lan, DIAGNOSTICS, 120)[1])
        raise


def verify_single(case: Case, machine: Machine, key: Path, ports: dict, instance: str, log: Path) -> None:
    """One card: the only side is the WAN. Secure Shell answers the private source, HTTPS does not."""
    port = ports["wan-ssh"]
    try:
        status, output = guest(key, port, checks_script(case, instance), 600)
        failed = failed_checks(output)
        if failed:
            raise ValueError("checks failed: " + ", ".join(failed))
        admin_login(key, port, key.parent)
        admin_menu(["ssh", "-tt", *ssh_options(key), "-p", str(port), "admin@127.0.0.1"])
        if tls_answers(ports["wan-https"]):
            raise ValueError("HTTPS answers on a single-interface machine")
    except ValueError:
        with log.with_suffix(".guest.log").open("w", encoding="utf-8") as stream:
            stream.write(guest(key, port, DIAGNOSTICS, 120)[1])
        raise


def run_case(case: Case, images: Path, directory: Path, log: Path) -> None:
    base = unpack(image_file(images, case.filesystem, case.format), directory / f"base.{case.format}")
    disk = directory / "disk.qcow2"
    # A larger disk than the image: the first boot must grow the root. An overlay does this for every format.
    information = subprocess.run(["qemu-img", "info", "-f", case.format, "--output=json", str(base)], check=True,
                                 capture_output=True, text=True).stdout
    if json.loads(information)["virtual-size"] != CLOUD_SIZE_GIB[case.filesystem] << 30:
        raise ValueError(f"the {case.filesystem} {case.format} image is not {CLOUD_SIZE_GIB[case.filesystem]} GiB")
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", case.format, "-b", str(base), str(disk),
                    f"{disk_gib(case)}G"], check=True)
    key = directory / "id"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "smoke", "-f", str(key)], check=True)
    instance = "smoke-" + secrets.token_hex(6)
    cidata = seed(directory, {"user-data": user_data(key.with_suffix(".pub").read_text(encoding="ascii").strip(), case.proxmox),
                              "meta-data": meta_data(instance),
                              "network-config": proxmox_network_config(case.cards) if case.proxmox
                              else network_config(case.cards, case.static_wan)})
    code, store = None, None
    if case.uefi:
        code, variables = vm.firmware()
        store = directory / "vars.fd"
        shutil.copyfile(variables, store)
    ports = ports_of(2)
    side = "lan" if case.cards == 2 else "wan"
    # A socket path is limited to about 100 bytes: it does not go below the logs folder.
    sockets = Path(tempfile.mkdtemp(prefix="fsqga."))
    channel = sockets / "qga.sock" if case.agent else None
    command = arguments(case, disk, cidata, ports, store, code, channel)
    machine = Machine(command, log)
    try:
        if case.cards == 1:
            machine.expect(ONE_CARD, BOOT_TIMEOUT, "the note of a single-interface machine")
        machine.expect(CONSOLE, BOOT_TIMEOUT, "the console")
        wait_ssh(machine, key, ports[f"{side}-ssh"])
        if case.cards == 1:
            verify_single(case, machine, key, ports, instance, log)
            shut_down(machine, key, ports["wan-ssh"])
            return
        verify(case, machine, key, ports, instance, channel, log)
        shut_down(machine, key, ports["lan-ssh"])
        if case.second_boot:
            # The same instance again: nothing is set up twice and the password set above stays.
            machine = Machine(command, log)
            machine.expect(r"Appliance overview", BOOT_TIMEOUT, "the console of the second boot")
            wait_ssh(machine, key, ports["lan-ssh"])
            status, output = guest(key, ports["lan-ssh"], (
                configured(f'count(//cloudinit/instance_id)=1 and //cloudinit/instance_id="{instance}"') + " && "
                + configured(f'starts-with({ADMINISTRATOR}, "$2")') + " && echo SAME\n"))
            if status != 0 or "SAME" not in output:
                raise ValueError("the second boot set the instance up again or lost the password")
            require_closed(ports, "wan")
            shut_down(machine, key, ports["lan-ssh"])
    finally:
        machine.stop()
        shutil.rmtree(sockets, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--logs", type=Path, default=Path("smoke-logs"))
    parser.add_argument("--only", action="append", help="run only these cases")
    args = parser.parse_args()
    images, logs = args.directory.resolve(), args.logs.resolve()
    logs.mkdir(parents=True, exist_ok=True)
    cases = [case for case in CASES if not args.only or case.name in args.only]
    if not cases:
        parser.error("no case has that name")
    for tool in ("qemu-system-x86_64", "qemu-img", "ssh", "scp", "sftp", "ssh-keygen"):
        if not shutil.which(tool):
            sys.exit(f"FAIL: missing host program: {tool}")
    failed = []
    for case in cases:
        started = time.monotonic()
        log = logs / f"smoke-cloud-{case.name}.log"
        log.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(prefix="freesense-smoke.", dir=logs) as directory:
            try:
                run_case(case, images, Path(directory), log)
                print(f"  cloud smoke {case.name}: ok in {time.monotonic() - started:.0f} s", flush=True)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                failed.append(case.name)
                print(f"  cloud smoke {case.name}: FAILED: {error}", flush=True)
                if log.is_file():
                    tail = vm.clean(log.read_text(encoding="utf-8", errors="replace")).splitlines()[-30:]
                    print("\n".join(f"    | {line[:200]}" for line in tail), flush=True)
    if failed:
        sys.exit(f"FAIL: {len(failed)} of {len(cases)} cloud smoke cases: {', '.join(failed)}")


if __name__ == "__main__":
    main()
