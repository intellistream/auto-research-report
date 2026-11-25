"""Build a private, minimal filesystem before starting the public service processes.

Only call this in a disposable private user/mount namespace. Mounts never propagate
to the Coder workspace. Service processes must subsequently drop their IDs and
capabilities and set no_new_privs before handling any untrusted requests.
"""

import json
import os
import re
import runpy
import stat
import subprocess
import sys
from functools import partial
from pathlib import Path

SERVICE_ROOT = Path("/root/research-query-public")
MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_NOEXEC = 8
MS_REMOUNT = 32
MS_BIND = 4096
MS_REC = 16384
MS_PRIVATE = 1 << 18
RESERVED = {
    "bin",
    "config",
    "current",
    "fonts",
    "logs",
    "publisher",
    "releases",
    "run",
    "sandbox-root",
    "tunnel-home",
    "venv",
    "backups",
}


def mount(source, target, filesystem=None, flags=0, data=None):
    # This workspace's AppArmor policy permits the system mount helper. Do not
    # replace it with a direct mount syscall or disable the host security profile.
    command = ["/usr/bin/mount"]
    if flags == MS_REC | MS_PRIVATE:
        command += ["--make-rprivate", str(target)]
    elif flags == MS_BIND:
        command += ["--bind", str(source), str(target)]
    else:
        options = []
        for bit, name in (
            (MS_REMOUNT, "remount"),
            (MS_BIND, "bind"),
            (MS_RDONLY, "ro"),
            (MS_NOSUID, "nosuid"),
            (MS_NODEV, "nodev"),
            (MS_NOEXEC, "noexec"),
        ):
            if flags & bit:
                options.append(name)
        if data:
            options.append(data)
        if options:
            command += ["-o", ",".join(options)]
        if filesystem:
            command += ["-t", filesystem, str(source)]
        command.append(str(target))
    inherited = ()
    if source is not None and str(source).startswith("/proc/self/fd/"):
        descriptor = str(source).removeprefix("/proc/self/fd/")
        if not descriptor.isascii() or not descriptor.isdecimal():
            raise ValueError("invalid inherited namespace descriptor")
        inherited = (int(descriptor),)
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,
        timeout=15,
        pass_fds=inherited,
    )
    if result.returncode:
        raise OSError(result.returncode, "private filesystem mount failed", str(target))


def public_paths(service_root):
    """Fail before mounting if the fixed release or data escaped the service tree."""
    root = Path(service_root)
    if root != SERVICE_ROOT or root.is_symlink():
        raise ValueError("unexpected public service root")
    release = (root / "current").resolve(strict=True)
    if not release.is_relative_to(root / "releases") or not release.is_dir():
        raise ValueError("public release must stay in releases")
    settings = root / "config/service.json"
    info = settings.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("public configuration must be a protected regular file")
    config = json.loads(settings.read_text(encoding="utf-8"))
    if config.get("RESEARCH_PUBLIC_MODE") != "1" or config.get("RESEARCH_WEB_DIR"):
        raise ValueError("sandbox requires a standalone public API")
    data = Path(config.get("RESEARCH_DATA_DIR", ""))
    if not data.is_absolute() or data.is_symlink():
        raise ValueError("public data must be an absolute directory")
    data = data.resolve(strict=True)
    if (
        not data.is_relative_to(root)
        or data == root
        or data.relative_to(root).parts[0] in RESERVED
        or not data.is_dir()
    ):
        raise ValueError("public data must stay in its dedicated directory")
    # Validate before any mount, without reading the tunnel account's secret.
    helper = runpy.run_path(str(Path(__file__).resolve().with_name("run_research_tunnel.py")))
    helper["load_config"](root / "config/tunnel.json", read_token=False)
    return release, data


def bind_into(sandbox, source, *, target=None, writable=False, device=False):
    source = Path(source)
    target = sandbox / Path(target or source).relative_to("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        target.mkdir(exist_ok=True)
    else:
        target.touch()
    # Nonrecursive binds exclude host submounts and their unrelated secrets.
    mount(source, target, flags=MS_BIND)
    flags = MS_BIND | MS_REMOUNT | MS_NOSUID
    if not device:
        flags |= MS_NODEV
    if not writable:
        flags |= MS_RDONLY
    if writable:
        flags |= MS_NOEXEC
    mount(None, target, flags=flags)
    if not writable and not os.statvfs(target).f_flag & os.ST_RDONLY:
        raise RuntimeError("read-only bind verification failed")


def runtime_into(sandbox):
    # Coder mounts host NPU drivers under /usr/local. Bind only the standard
    # runtime directories, avoiding both these devices and recursive host mounts.
    for path in (
        "/usr/bin",
        "/usr/sbin",
        "/usr/lib",
        "/usr/lib64",
        "/usr/libexec",
        "/usr/share",
        "/usr/local/bin",
        "/usr/local/lib",
        "/usr/local/lib64",
    ):
        if Path(path).is_dir():
            bind_into(sandbox, path)
    prefix = Path(sys.base_prefix).resolve(strict=True)
    if prefix.parent == Path("/usr/local") and re.fullmatch(r"python3\.\d+\.\d+", prefix.name):
        bind_into(sandbox, prefix)
    elif prefix != Path("/usr"):
        raise ValueError("unsupported protected Python runtime prefix")
    for path in ("/bin", "/sbin", "/lib", "/lib64"):
        source = Path(path)
        if source.is_symlink():
            (sandbox / source.relative_to("/")).symlink_to(os.readlink(source))
        elif source.exists():
            bind_into(sandbox, source)


def prepare_slirp_rootfs(service_root, child_pid, netns_fd=None):
    """Provide a private read-only root in place of slirp's blocked mount sandbox.

    Caller joins the service user namespace and creates its OWN mount namespace,
    preserving the host network for user-mode routing. slirp must still install
    its upstream seccomp filter before reading any guest packets.
    """
    root = Path(service_root)
    if root != SERVICE_ROOT or not isinstance(child_pid, int) or child_pid <= 1:
        raise ValueError("unexpected network sandbox target")
    sandbox = root / "run/slirp-root"
    if sandbox.is_symlink():
        raise ValueError("network sandbox root must not be a symlink")
    sandbox.mkdir(mode=0o700, exist_ok=True)
    mount(None, "/", flags=MS_REC | MS_PRIVATE)
    mount("tmpfs", sandbox, "tmpfs", MS_NOSUID | MS_NODEV, "size=4m,mode=0755")
    os.umask(0o022)
    runtime_into(sandbox)
    for source in ("/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/hosts", "/etc/ld.so.cache"):
        if Path(source).exists():
            bind_into(sandbox, source)
    for source in ("/dev/null", "/dev/urandom", "/dev/net/tun"):
        bind_into(sandbox, source, device=True)
    if not isinstance(netns_fd, int) or netns_fd < 3:
        raise ValueError("a preopened target network namespace is required")
    bind_into(sandbox, f"/proc/self/fd/{netns_fd}", target="/run/target-netns")
    mount(None, sandbox, flags=MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV)
    if not os.statvfs(sandbox).f_flag & os.ST_RDONLY:
        raise RuntimeError("network root read-only verification failed")
    os.chroot(sandbox)
    os.chdir("/")
    os.umask(0o077)


def prepare_rootfs(service_root, resolv_file):
    root = Path(service_root)
    release, data = public_paths(root)
    sandbox = root / "sandbox-root"
    if sandbox.is_symlink():
        raise ValueError("sandbox root must not be a symlink")
    sandbox.mkdir(mode=0o700, exist_ok=True)
    # Protect the host from all following mounts, including accidental remounts.
    mount(None, "/", flags=MS_REC | MS_PRIVATE)
    mount("tmpfs", sandbox, "tmpfs", MS_NOSUID | MS_NODEV, "size=16m,mode=0755")
    # These are empty namespace-private scaffolding directories, not host homes.
    # Runtime secrets and writable directories retain their original bind permissions.
    os.umask(0o022)

    def destination(path):
        return sandbox / Path(path).relative_to("/")

    bind = partial(bind_into, sandbox)
    runtime_into(sandbox)
    for path in (
        "/etc/ssl/certs",
        "/etc/ssl/openssl.cnf",
        "/etc/pki/ca-trust",
        "/etc/pki/tls/certs",
        "/etc/pki/tls/cert.pem",
        "/etc/pki/tls/openssl.cnf",
        "/etc/crypto-policies",
        "/etc/fonts",
        "/etc/passwd",
        "/etc/group",
        "/etc/nsswitch.conf",
        "/etc/hosts",
        "/etc/localtime",
        "/etc/ld.so.cache",
    ):
        if Path(path).exists():
            bind(path)
    bind(resolv_file, target="/etc/resolv.conf")
    for path in ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"):
        bind(path, device=True)
    bind(release)
    bind(root / "venv")
    bind(root / "bin")
    bind(root / "config")
    if (root / "fonts").is_dir():
        bind(root / "fonts")
    for directory in (
        data,
        root / "publisher",
        root / "tunnel-home",
        root / "logs",
        root / "run/inner",
    ):
        bind(directory, writable=True)
    destination(root / "current").symlink_to(str(release))
    for path in ("/tmp", "/var/tmp"):
        target = destination(path)
        target.mkdir(parents=True, exist_ok=True)
        mount("tmpfs", target, "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC, "size=128m,mode=1777")
    mount(None, sandbox, flags=MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV)
    if not os.statvfs(sandbox).f_flag & os.ST_RDONLY:
        raise RuntimeError("service root read-only verification failed")
    # No host /proc, /sys, /run, SSH keys or Kubernetes service account are mounted.
    os.chroot(sandbox)
    os.chdir("/")
    os.umask(0o077)
