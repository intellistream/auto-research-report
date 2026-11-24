"""Fail-closed user-mode networking for the standalone public research service.

The privileged wrapper only supervises two local child processes. Service code
runs in a separate user/network/mount namespace and a minimal filesystem.
"""

import argparse
import ctypes
import importlib.util
import ipaddress
import json
import os
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

SERVICE_ROOT = Path("/root/research-query-public")
DEFAULT_CONFIG = SERVICE_ROOT / "config/inner-supervisord.conf"
SLIRP = "/usr/bin/slirp4netns"
NFT = "/usr/sbin/nft"
IP = "/usr/sbin/ip"
CLEAN_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin", "HOME": str(SERVICE_ROOT), "LANG": "C.UTF-8"}
CLONE_NEWUSER = 0x10000000
CLONE_NEWNET = 0x40000000
CLONE_NEWNS = 0x00020000
# The API allows 660s for graceful shutdown after a bounded 600s query.
# Supervisor templates are checked against these nested grace periods in tests.
API_STOP_SECONDS = 690
NAMESPACE_STOP_SECONDS = API_STOP_SECONDS + 30
PREVIOUS_NAMESPACE_WAIT_SECONDS = NAMESPACE_STOP_SECONDS + 10
OUTER_STOP_SECONDS = NAMESPACE_STOP_SECONDS + 30
BLOCKED_NETWORKS = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
)


def checked(command, **kwargs):
    return subprocess.run(
        command,
        env=CLEAN_ENV,
        check=True,
        timeout=20,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **kwargs,
    )


def host_ipv4_addresses():
    records = json.loads(checked([IP, "-j", "-4", "address", "show"]).stdout)
    return sorted(
        {
            str(ipaddress.IPv4Address(item["local"]))
            for record in records
            for item in record.get("addr_info", [])
            if item.get("family") == "inet"
        }
    )


def firewall_rules(host_addresses):
    """Only the namespace's own loopback, DNS and public web egress are allowed."""
    networks = [ipaddress.IPv4Network(item) for item in BLOCKED_NETWORKS]
    networks.extend(
        ipaddress.IPv4Network(f"{ipaddress.IPv4Address(item)}/32") for item in host_addresses
    )
    blocked = ", ".join(str(item) for item in ipaddress.collapse_addresses(networks))
    return f"""table inet research_public {{
 set blocked_ipv4 {{ type ipv4_addr; flags interval; elements = {{ {blocked} }}; }}
 chain input {{
  type filter hook input priority 0; policy drop;
  iifname "lo" accept
  ct state established,related accept
 }}
 chain forward {{ type filter hook forward priority 0; policy drop; }}
 chain output {{
  type filter hook output priority 0; policy drop;
  oifname "lo" accept
  meta nfproto ipv6 reject
  ip daddr 10.0.2.3 udp dport 53 accept
  ip daddr @blocked_ipv4 reject
  tcp dport {{ 80, 443, 7844 }} accept
  reject
 }}
}}
"""


def set_parent_death_signal(expected_parent):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "cannot set parent death signal")
    if os.getppid() != expected_parent:
        raise RuntimeError("supervisor parent exited")


def no_core_dumps():
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def close_extra_fds(keep=()):
    keep = {0, 1, 2, *keep}
    for entry in Path("/proc/self/fd").iterdir():
        number = int(entry.name)
        if number not in keep:
            try:
                os.close(number)
            except OSError:
                pass


def read_byte(fd, timeout=45):
    if not select.select([fd], [], [], timeout)[0]:
        raise TimeoutError("namespace handshake timed out")
    value = os.read(fd, 1)
    if not value:
        raise RuntimeError("namespace handshake closed")
    return value


def protected_config(path):
    if path != DEFAULT_CONFIG or path.is_symlink():
        raise ValueError("unexpected inner supervisor configuration")
    info = path.stat()
    import pwd

    owner = pwd.getpwnam("researchquerysandbox").pw_uid
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o077:
        raise ValueError("inner supervisor configuration is not protected")
    return path


def identity_maps():
    import grp
    import pwd

    sandbox = pwd.getpwnam("researchquerysandbox")
    if sandbox.pw_uid in (0, 65535) or sandbox.pw_gid in (0, 65535):
        raise ValueError("sandbox account cannot use a reserved identity")
    users = {0: sandbox.pw_uid, 65535: 0}
    groups = {0: sandbox.pw_gid, 65535: 0}
    for name in ("researchquerypublic", "researchquerytunnel", "researchquerypublisher"):
        account = pwd.getpwnam(name)
        group = grp.getgrgid(account.pw_gid)
        if account.pw_uid in users or group.gr_gid in groups:
            raise ValueError("service identity collides with sandbox mapping")
        users[account.pw_uid] = account.pw_uid
        groups[group.gr_gid] = group.gr_gid
    if len(set(users.values())) != len(users) or len(set(groups.values())) != len(groups):
        raise ValueError("host identities overlap in sandbox mapping")
    return (
        "".join(f"{inner} {outer} 1\n" for inner, outer in sorted(users.items())),
        "".join(f"{inner} {outer} 1\n" for inner, outer in sorted(groups.items())),
        sandbox.pw_uid,
    )


def drop_outer_root_identity(parent_pid):
    os.setgroups([])
    os.setresgid(0, 0, 0)
    os.setresuid(0, 0, 0)
    # Changing real/effective/saved IDs clears PDEATHSIG on Linux.
    set_parent_death_signal(parent_pid)


def no_new_privileges():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "cannot restrict process privileges")


def rootfs_helper():
    helper = Path(__file__).resolve().with_name("research_rootfs.py")
    spec = importlib.util.spec_from_file_location("research_rootfs", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prepare_rootfs(resolv_file):
    rootfs_helper().prepare_rootfs(SERVICE_ROOT, resolv_file)


def restrict_slirp_capabilities(last_cap):
    libc = ctypes.CDLL(None, use_errno=True)
    # TAP configuration only needs namespace-local NET_ADMIN and SYS_ADMIN.
    # The slirp seccomp filter subsequently forbids changing namespaces/mounts.
    for number in range(last_cap + 1):
        if number not in (12, 21) and libc.prctl(24, number, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "cannot restrict slirp capability set")
    if libc.prctl(47, 4, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "cannot clear slirp ambient capabilities")
    if libc.prctl(38, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "cannot restrict slirp privileges")


def check_root_filesystem(addresses, last_cap):
    """Probe isolation without starting services or opening model/database files."""
    import pwd
    import urllib.request

    absent = (
        "/root/.ssh",
        "/root/.config",
        "/root/research-query",
        "/proc",
        "/sys",
        "/run/secrets",
        "/var/run/secrets",
        "/dev/net/tun",
    )
    if any(os.path.lexists(path) for path in absent):
        raise RuntimeError("host-only filesystem path is visible")
    readonly = (
        "/",
        "/usr/bin",
        "/etc/resolv.conf",
        str(SERVICE_ROOT / "config"),
        str(SERVICE_ROOT / "venv"),
    )
    if any(not os.statvfs(path).f_flag & os.ST_RDONLY for path in readonly):
        raise RuntimeError("a protected runtime mount is writable")
    targets = [("127.0.0.1", port) for port in (2113, 6060, 8765)]
    targets += [("10.0.2.2", 2113), ("10.0.2.3", 2113)]
    targets += [
        (address, 22)
        for address in addresses
        if ipaddress.IPv4Address(address).is_private
        and not ipaddress.IPv4Address(address).is_loopback
    ]
    for name in ("researchquerypublic", "researchquerytunnel", "researchquerypublisher"):
        account = pwd.getpwnam(name)
        pid = os.fork()
        if pid == 0:
            try:
                libc = ctypes.CDLL(None, use_errno=True)
                for number in range(last_cap + 1):
                    if libc.prctl(24, number, 0, 0, 0):
                        raise OSError(ctypes.get_errno(), "cannot drop probe capabilities")
                os.setgroups([])
                os.setresgid(account.pw_gid, account.pw_gid, account.pw_gid)
                os.setresuid(account.pw_uid, account.pw_uid, account.pw_uid)
                no_new_privileges()
                for address, port in targets:
                    connection = socket.socket()
                    connection.settimeout(1)
                    try:
                        connection.connect((address, port))
                    except OSError:
                        pass
                    else:
                        raise RuntimeError("host-only network endpoint is reachable")
                    finally:
                        connection.close()
                request = urllib.request.Request(
                    "https://lab.sage.org.ai/auto-research-report-runtime/research-api.json",
                    headers={"User-Agent": "research-isolation-check/1"},
                )
                with urllib.request.urlopen(request, timeout=8) as response:
                    if response.status != 200:
                        raise RuntimeError("public static health request failed")
                    response.read(1)
                os._exit(0)
            except BaseException as error:
                print(
                    f"public sandbox probe failed: {name} ({type(error).__name__})",
                    file=sys.stderr,
                    flush=True,
                )
                os._exit(1)
        _, status = os.waitpid(pid, 0)
        if os.waitstatus_to_exitcode(status):
            raise RuntimeError("service identity isolation probe failed")
    print(
        "public sandbox checks: readonly=true host_paths_hidden=true "
        "three_service_host_network_blocked=true public_https=true",
        flush=True,
    )


def namespace_child(
    parent_pid, ready_fd, go_fd, config, addresses, resolv_file, check, check_rootfs=False
):
    stage = "unshare"
    try:
        set_parent_death_signal(parent_pid)
        no_core_dumps()
        close_extra_fds((ready_fd, go_fd))
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.unshare(CLONE_NEWUSER | CLONE_NEWNET | CLONE_NEWNS):
            raise OSError(ctypes.get_errno(), "cannot create private namespaces")
        os.write(ready_fd, b"U")
        if read_byte(go_fd) != b"M":
            raise RuntimeError("identity mapping was not confirmed")
        # Namespace-root (host sandbox account) preserves local capabilities
        # across trusted mount-helper execs. Never execute helpers as host root.
        drop_outer_root_identity(parent_pid)
        no_new_privileges()
        stage = "private-mounts"
        checked(["/usr/bin/mount", "--make-rprivate", "/"])
        os.write(ready_fd, b"M")
        if read_byte(go_fd) != b"N":
            raise RuntimeError("network setup was not confirmed")
        stage = "firewall"
        checked([IP, "link", "set", "lo", "up"])
        rules = firewall_rules(addresses).encode()
        checked([NFT, "--check", "--file", "-"], input=rules)
        checked([NFT, "--file", "-"], input=rules)
        installed = json.loads(
            checked([NFT, "--json", "list", "table", "inet", "research_public"]).stdout
        )
        chains = {
            item["chain"]["name"]: item["chain"]
            for item in installed["nftables"]
            if "chain" in item
        }
        if any(
            chains.get(name, {}).get("policy") != "drop" for name in ("input", "forward", "output")
        ):
            raise RuntimeError("firewall verification failed")
        if check:
            if check_rootfs:
                stage = "check-root-filesystem"
                last_cap = int(Path("/proc/sys/kernel/cap_last_cap").read_text(encoding="ascii"))
                prepare_rootfs(resolv_file)
                drop_outer_root_identity(parent_pid)
                check_root_filesystem(addresses, last_cap)
            # There is no host listener in this namespace; this touches no host endpoint.
            probe = socket.socket()
            probe.settimeout(1)
            try:
                probe.connect(("127.0.0.1", 2113))
            except OSError:
                pass
            else:
                raise RuntimeError("unexpected debug listener in namespace")
            finally:
                probe.close()
            os.write(ready_fd, b"F")
            os.close(ready_fd)
            os.close(go_fd)
            os._exit(0)
        stage = "root-filesystem"
        prepare_rootfs(resolv_file)
        stage = "sandbox-identity"
        drop_outer_root_identity(parent_pid)
        os.write(ready_fd, b"F")
        os.close(ready_fd)
        os.close(go_fd)
        stage = "inner-supervisor"
        python = SERVICE_ROOT / "venv/bin/python"
        os.execve(
            str(python),
            [str(python), "-I", "-m", "supervisor.supervisord", "-n", "-c", str(config)],
            CLEAN_ENV,
        )
    except BaseException as error:
        # Never include environment, command output, credentials or raw exceptions.
        print(
            f"public isolation child failed: {stage} ({type(error).__name__}, "
            f"errno={getattr(error, 'errno', None)}, target={getattr(error, 'filename', None)})",
            file=sys.stderr,
            flush=True,
        )
        os._exit(1)


def write_state(path, **values):
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(values, output)
        output.write("\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def process_starttime(pid):
    try:
        value = Path(f"/proc/{int(pid)}/stat").read_text(encoding="ascii")
        # comm may contain spaces or parentheses; field22 is index19 after comm.
        fields = value[value.rfind(")") + 2 :].split()
        return None if fields[0] == "Z" else fields[19]
    except (FileNotFoundError, ProcessLookupError):
        return None


def wait_for_previous_namespace(state, stop, timeout=PREVIOUS_NAMESPACE_WAIT_SECONDS):
    """Allow the previous namespace to finish its full nested shutdown grace."""
    if not state.exists():
        return
    info = state.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise ValueError("previous namespace state is not protected")
    previous = json.loads(state.read_text(encoding="utf-8"))
    wrapper_pid = previous["wrapper_pid"]
    wrapper_start = previous.get("wrapper_starttime")
    if wrapper_start and process_starttime(wrapper_pid) == wrapper_start:
        raise RuntimeError("another public namespace wrapper is still alive")
    child_pid = previous["supervisor_pid"]
    child_start = previous.get("supervisor_starttime")
    if not child_start:
        # State without a birth fingerprint is never authority to kill or reuse
        # a running PID. Refuse while it exists; an administrator can inspect it.
        if process_starttime(child_pid) is not None:
            raise RuntimeError("previous namespace has no process fingerprint")
        return
    expected = [
        str(SERVICE_ROOT / "venv/bin/python"),
        "-I",
        "-m",
        "supervisor.supervisord",
        "-n",
        "-c",
        str(DEFAULT_CONFIG),
    ]
    deadline = time.monotonic() + timeout
    announced = False
    while process_starttime(child_pid) == child_start:
        if stop[0]:
            raise RuntimeError("shutdown while waiting for previous namespace")
        directory = Path(f"/proc/{int(child_pid)}")
        try:
            if directory.stat().st_uid != previous.get("supervisor_uid", 0):
                raise RuntimeError("previous namespace owner changed")
            argv = directory.joinpath("cmdline").read_bytes().split(b"\0")
            actual = [item.decode("utf-8", errors="strict") for item in argv if item]
            if previous.get("phase") == "running" and actual and actual != expected:
                raise RuntimeError("previous supervisor command did not match")
        except (FileNotFoundError, ProcessLookupError):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("previous public supervisor has not exited")
        if not announced:
            print("waiting for previous public supervisor to stop gracefully", flush=True)
            announced = True
        time.sleep(0.2)


def terminate_child(pid, timeout):
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            found, _ = os.waitpid(pid, os.WNOHANG)
            if found:
                return
        except ChildProcessError:
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    except (ProcessLookupError, ChildProcessError):
        pass


def run(config, check=False, check_rootfs=False):
    if sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("public namespace wrapper requires Linux root")
    os.environ.clear()
    os.environ.update(CLEAN_ENV)
    os.umask(0o077)
    no_core_dumps()
    close_extra_fds()
    if not check:
        protected_config(config)
    uid_map, gid_map, supervisor_uid = identity_maps()
    addresses = host_ipv4_addresses()
    run_dir = SERVICE_ROOT / "run"
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise ValueError("protected run directory is missing")
    resolv_file = run_dir / (
        f"network-check-{os.getpid()}-resolv.conf" if check else "network-resolv.conf"
    )
    dns_fd = os.open(resolv_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(dns_fd, "w", encoding="ascii") as output:
        output.write("nameserver 10.0.2.3\noptions timeout:2 attempts:2\n")
    os.chmod(resolv_file, 0o644)
    state = run_dir / "network.json"
    stop = [False]
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.__setitem__(0, True))
    import fcntl

    lifecycle_fd = os.open(run_dir / "network.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lifecycle_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    wait_for_previous_namespace(state, stop)
    ready_r, ready_w = os.pipe()
    go_r, go_w = os.pipe()
    parent_pid = os.getpid()
    child = os.fork()
    if child == 0:
        # Inner Supervisor must receive TERM directly, rather than the outer handler.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.close(ready_r)
        os.close(go_w)
        namespace_child(
            parent_pid, ready_w, go_r, config, addresses, resolv_file, check, check_rootfs
        )
        os._exit(1)
    os.close(ready_w)
    os.close(go_r)
    birth = dict(
        wrapper_pid=parent_pid,
        wrapper_starttime=process_starttime(parent_pid),
        supervisor_pid=child,
        supervisor_starttime=process_starttime(child),
        supervisor_uid=supervisor_uid,
    )
    if not check:
        write_state(state, **birth, phase="starting", isolated=False, check=False)
    slirp = None
    userns_fd = None
    netns_fd = None
    slirp_ready_r = slirp_ready_w = None
    try:
        if read_byte(ready_r) != b"U":
            raise RuntimeError("user namespace did not start")
        # Only trusted preparation code temporarily uses inner65535/host0.
        # Inner root becomes a dedicated unprivileged host identity before exec.
        Path(f"/proc/{child}/uid_map").write_text(uid_map, encoding="ascii")
        Path(f"/proc/{child}/gid_map").write_text(gid_map, encoding="ascii")
        # Open while the trusted child still has host0 credentials: dropping to
        # the sandbox account changes proc namespace handle access permissions.
        userns_fd = os.open(f"/proc/{child}/ns/user", os.O_RDONLY | os.O_CLOEXEC)
        netns_fd = os.open(f"/proc/{child}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
        os.write(go_w, b"M")
        if read_byte(ready_r) != b"M":
            raise RuntimeError("private mount namespace did not start")
        slirp_ready_r, slirp_ready_w = os.pipe()

        def slirp_setup():
            # Keep host networking for outbound sockets, but obtain capabilities
            # only in the disposable user namespace for slirp's mount sandbox.
            stage = "user-namespace"
            try:
                libc = ctypes.CDLL(None, use_errno=True)
                if libc.setns(userns_fd, CLONE_NEWUSER):
                    raise OSError(ctypes.get_errno(), "cannot enter slirp user namespace")
                os.close(userns_fd)
                set_parent_death_signal(parent_pid)
                no_core_dumps()
                stage = "mount-namespace"
                if libc.unshare(CLONE_NEWNS):
                    raise OSError(ctypes.get_errno(), "cannot create slirp mount namespace")
                last_cap = int(Path("/proc/sys/kernel/cap_last_cap").read_text(encoding="ascii"))
                stage = "sandbox-identity"
                drop_outer_root_identity(parent_pid)
                no_new_privileges()
                stage = "minimal-filesystem"
                rootfs_helper().prepare_slirp_rootfs(SERVICE_ROOT, child, netns_fd=netns_fd)
                os.close(netns_fd)
                stage = "sandbox-identity"
                drop_outer_root_identity(parent_pid)
                stage = "capabilities"
                restrict_slirp_capabilities(last_cap)
            except BaseException as error:
                print(
                    f"public relay preparation failed: {stage} "
                    f"({type(error).__name__}, errno={getattr(error, 'errno', None)}, "
                    f"target={getattr(error, 'filename', None)})",
                    file=sys.stderr,
                    flush=True,
                )
                raise

        try:
            slirp = subprocess.Popen(
                [
                    SLIRP,
                    "--configure",
                    "--disable-host-loopback",
                    "--enable-seccomp",
                    "--ready-fd",
                    str(slirp_ready_w),
                    "--netns-type=path",
                    "/run/target-netns",
                    "tap0",
                ],
                env=CLEAN_ENV,
                close_fds=True,
                pass_fds=(slirp_ready_w, userns_fd, netns_fd),
                preexec_fn=slirp_setup,
                stdin=subprocess.DEVNULL,
            )
        finally:
            os.close(userns_fd)
            userns_fd = None
            os.close(netns_fd)
            netns_fd = None
        os.close(slirp_ready_w)
        slirp_ready_w = None
        read_byte(slirp_ready_r)
        if slirp.poll() is not None:
            raise RuntimeError("slirp exited during startup")
        os.write(go_w, b"N")
        if read_byte(ready_r) != b"F":
            raise RuntimeError("firewall and filesystem were not confirmed")
        if not check:
            write_state(
                state, **birth, phase="running", slirp_pid=slirp.pid, isolated=True, check=False
            )
        if check:
            _, status = os.waitpid(child, 0)
            child = None
            if os.waitstatus_to_exitcode(status):
                raise RuntimeError("disposable namespace check failed")
            print("public isolated network check passed", flush=True)
            return 0
        print("public isolated network and filesystem ready", flush=True)
        while not stop[0]:
            found, _ = os.waitpid(child, os.WNOHANG)
            if found:
                child = None
                raise RuntimeError("inner supervisor exited")
            if slirp.poll() is not None:
                raise RuntimeError("user-mode network exited")
            time.sleep(0.2)
        return 0
    finally:
        for fd in (ready_r, go_w, slirp_ready_r, slirp_ready_w, userns_fd, netns_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if child is not None:
            terminate_child(child, NAMESPACE_STOP_SECONDS)
        if slirp is not None and slirp.poll() is None:
            slirp.terminate()
            try:
                slirp.wait(timeout=5)
            except subprocess.TimeoutExpired:
                slirp.kill()
                slirp.wait()
        if not check and state.exists():
            try:
                if json.loads(state.read_text()).get("wrapper_pid") == parent_pid:
                    state.unlink()
            except (ValueError, OSError):
                pass
        if check:
            resolv_file.unlink(missing_ok=True)
        os.close(lifecycle_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--check",
        action="store_true",
        help="check a disposable network namespace without starting services",
    )
    parser.add_argument(
        "--check-rootfs",
        action="store_true",
        help="also check the chroot and three service identities without starting services",
    )
    args = parser.parse_args()
    try:
        return run(args.config, args.check or args.check_rootfs, args.check_rootfs)
    except (Exception, KeyboardInterrupt) as error:
        print(f"public isolation refused to start ({type(error).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
