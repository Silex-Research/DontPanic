#!/usr/bin/python3 -ISB
"""Minimal Linux PID 1 on a sealed root. No service manager, shell or persistent logs."""

import ctypes
import errno
import os
import resource
import socket
import subprocess
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, "/runtime")
import bridge  # noqa: E402

SERVER, BRIDGE = 401, 402
CGROUP = Path("/sys/fs/cgroup")
GROUP = CGROUP / "inference"
ENGINE = "/usr/bin/ollama"
STORE = Path("/weights")
check = bridge.check


def command(*args, data=None):
    return subprocess.run(  # noqa: S603 - fixed paths and arguments on the sealed root
        args,
        env={},
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=2,
    ).stdout


def rules():
    # Only the bridge can open a connection to the API. The engine may open
    # connections only to its own ephemeral runner range. No other IP traffic.
    return f"""
table inet private {{
 chain input {{
  type filter hook input priority 0; policy drop;
  iifname "lo" ip saddr 127.0.0.1 ip daddr 127.0.0.1 meta l4proto tcp accept
 }}
 chain output {{
  type filter hook output priority 0; policy drop;
  oifname "lo" ip saddr 127.0.0.1 ip daddr 127.0.0.1 meta l4proto tcp ct state established accept
  oifname "lo" ip daddr 127.0.0.1 meta skuid {BRIDGE} tcp dport 11434 ct state new accept
  oifname "lo" ip daddr 127.0.0.1 meta skuid {SERVER} tcp dport 32768-60999 ct state new accept
 }}
}}
""".encode()


def firewall():
    return command("/usr/sbin/nft", "-n", "list", "ruleset")


def mount(kind, source, target, flags):
    command("/usr/bin/mount", "-n", "-t", kind, "-o", flags, source, target)


def setup():
    check(os.getpid() == 1 and os.getuid() == 0)
    os.umask(0o077)
    null = os.open("/dev/null", os.O_RDWR)
    for fd in range(3):
        os.dup2(null, fd, inheritable=True)
    if null > 2:
        os.close(null)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    mount("proc", "proc", "/proc", "nosuid,nodev,noexec")
    mount("sysfs", "sysfs", "/sys", "nosuid,nodev,noexec")
    mount("cgroup2", "none", str(CGROUP), "nosuid,nodev,noexec")
    mount("tmpfs", "tmpfs", "/run", "nosuid,nodev,noexec,size=512M")
    mount("squashfs", "/dev/vdb", str(STORE), "ro,nosuid,nodev,noexec")
    check(all(os.statvfs(p).f_flag & os.ST_RDONLY for p in ("/", STORE)))
    check(all(Path(f"/sys/block/vd{n}/ro").read_text().strip() == "1" for n in "ab"))
    check(len(Path("/proc/swaps").read_text().splitlines()) == 1)
    check(os.listdir("/sys/class/net") == ["lo"])
    command("/usr/sbin/ip", "link", "set", "lo", "up")
    Path("/proc/sys/net/ipv4/ip_local_port_range").write_text("32768 60999")
    check(not firewall().strip())
    command("/usr/sbin/nft", "-f", "-", data=rules())
    installed = firewall()
    check(installed.count(b"policy drop") == 2 and b"11434" in installed)
    spec = bridge.decode((STORE / "runtime.json").read_bytes(), 131072)
    (CGROUP / "cgroup.subtree_control").write_text("+memory +pids")
    GROUP.mkdir()
    for name, value in {
        "memory.max": spec["profile"]["inference_memory_gib"] << 30,
        "memory.swap.max": 0,
        "memory.oom.group": 1,
        "pids.max": 512,
    }.items():
        (GROUP / name).write_text(str(value))
        check(int((GROUP / name).read_text()) == value)
    for uid in (SERVER, BRIDGE):
        home = f"/run/{uid}"
        os.mkdir(home, 0o700)
        os.chown(home, uid, uid)
    return spec, installed


def restrict_sockets():
    # Only the bridge has a preopened vsock listener. Neither process can create one.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7FFF0000))
    check(ctx.value)
    deny = 0x00050000 | errno.EPERM

    class Compare(ctypes.Structure):
        _fields_ = [
            ("arg", ctypes.c_uint),
            ("op", ctypes.c_int),
            ("a", ctypes.c_uint64),
            ("b", ctypes.c_uint64),
        ]

    def forbid(name, *conditions):
        number = lib.seccomp_syscall_resolve_name(name)
        comparisons = (Compare * len(conditions))(*conditions)
        check(
            number >= 0
            and lib.seccomp_rule_add_array(ctx, deny, number, len(conditions), comparisons) == 0
        )

    forbid(b"socket", Compare(0, 1, socket.AF_INET, 0))  # NE
    for call in (b"socketpair", b"io_uring_setup", b"ptrace", b"unshare", b"setns", b"bpf"):
        forbid(call)
    check(lib.seccomp_load(ctx) == 0)
    lib.seccomp_release(ctx)


def drop(uid):
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)
    check(ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) == 0)  # PR_SET_NO_NEW_PRIVS
    home = f"/run/{uid}"
    os.chdir(home)
    os.environ.clear()
    os.environ.update(HOME=home, TMPDIR=home)


def engine_env(spec):
    return dict(
        OLLAMA_HOST="127.0.0.1:11434",
        OLLAMA_MODELS="/weights/store",
        OLLAMA_NUM_PARALLEL="1",
        OLLAMA_MAX_LOADED_MODELS="1",
        OLLAMA_MAX_QUEUE="1",
        OLLAMA_KEEP_ALIVE="0",
        OLLAMA_NO_CLOUD="1",
        OLLAMA_NOPRUNE="1",
        OLLAMA_CONTEXT_LENGTH=str(spec["profile"]["context_tokens"]),
    )


def listeners(tcp, tcp6, api_fds, engine_fds):
    found = set()
    for line in tcp.splitlines()[1:] + tcp6.splitlines()[1:]:
        row = line.split()
        if row[3] != "0A":
            continue
        addr, port = row[1].split(":")
        port = int(port, 16)
        inode = f"socket:[{row[9]}]"
        check(addr == "0100007F" and int(row[7]) == SERVER and port not in found)
        if port == 11434:
            check(inode in api_fds)
        else:
            check(32768 <= port <= 60999 and inode in engine_fds)
        found.add(port)
    return 11434 in found


def inspect_engine(pid, *, starting=False):
    check("oom_kill 0" in (GROUP / "memory.events").read_text().splitlines())
    api, all_fds = set(), set()
    for member in (GROUP / "cgroup.procs").read_text().split():
        proc = Path("/proc") / member
        try:
            executable = os.readlink(proc / "exe")
            if starting and int(member) == pid and executable != ENGINE:
                # The forked child joins the cgroup before dropping privileges and exec.
                return False
            check(executable == ENGINE and proc.stat().st_uid == SERVER)
            for fd in (proc / "fd").iterdir():
                try:
                    name = os.readlink(fd)
                except FileNotFoundError:
                    continue
                all_fds.add(name)
                if int(member) == pid:
                    api.add(name)
        except (FileNotFoundError, ProcessLookupError):
            continue
    return listeners(
        Path("/proc/net/tcp").read_text(), Path("/proc/net/tcp6").read_text(), api, all_fds
    )


def supervise(spec, installed):
    pid = os.fork()
    if not pid:
        (GROUP / "cgroup.procs").write_text(str(os.getpid()))
        drop(SERVER)
        restrict_sockets()
        os.execve(ENGINE, [ENGINE, "serve"], dict(os.environ) | engine_env(spec))  # noqa: S606
    while not inspect_engine(pid, starting=True):
        check(os.waitpid(pid, os.WNOHANG)[0] == 0)
        time.sleep(0.05)
    check(firewall() == installed)
    parent, child = socket.socketpair()
    if not os.fork():
        parent.close()
        drop(BRIDGE)
        listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        listener.bind((socket.VMADDR_CID_ANY, 5200))
        listener.listen(1)
        restrict_sockets()
        import renderer

        def verify():
            child.sendall(b"?")
            check(child.recv(1) == b"+")

        bridge.serve(listener, spec, verify, renderer.counter(spec))
        # Keep the guest alive until the host has consumed the result and stopped it.
        child.close()
        while True:
            time.sleep(1)
    child.close()
    parent.settimeout(0.1)
    while True:
        check(inspect_engine(pid))
        try:
            query = parent.recv(1)
        except TimeoutError:
            continue
        if not query:
            while True:
                time.sleep(1)
        check(query == b"?" and firewall() == installed and inspect_engine(pid))
        parent.sendall(b"+")


if __name__ == "__main__":
    try:
        supervise(*setup())
    finally:
        # No traceback, recovery console, restart or second accept on any failure.
        os._exit(1)
