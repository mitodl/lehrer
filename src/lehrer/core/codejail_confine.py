"""Run codejail's jailed code under Landlock and seccomp.

codejail starts the sandbox interpreter as
``sudo -u <sandbox user> TMPDIR=tmp <python_bin> -E -B jailed_code [args]`` with
the run's own directory as its working directory. Point ``python_bin`` at this
script, installed with a ``#!<sandbox python> -IB`` line, and it confines its
own process, then runs ``jailed_code`` in it as ``__main__``. Confining the
process that runs the code, rather than exec'ing an interpreter after
confining, is what lets exec be denied outright: an exec'd interpreter could
otherwise exec itself again.

What jailed code keeps:

* Read access to the interpreter's ``sys.path``, ``sys.prefix``, the shared
  library directories and the run's directory.
* Read and write access to ``$TMPDIR`` (codejail's ``tmp`` in the run's
  directory), ``/dev/null`` and read access to ``/dev/urandom``.
* fork and threads, bounded by codejail's ``NPROC`` limit.
* Unix sockets, which codejail-service's ``api_tests`` expect, bound inside
  ``$TMPDIR`` only. Landlock (through ABI 7) doesn't check ``connect()`` to a
  pathname socket, so jailed code can still connect to any Unix socket the
  sandbox user may write to; the container shouldn't expose one.

What it loses:

* Every other path (``/``, ``/etc``, ``/proc``, ``/tmp``, the run's parent
  directory), through Landlock.
* exec of any file, through Landlock and seccomp.
* TCP bind and connect (Landlock ABI 4+) and creating any socket but a Unix
  one (seccomp).
* Signals to, and abstract Unix sockets of, processes outside its own
  Landlock domain, so concurrent runs can't reach each other. This needs
  ABI 6 (Linux 6.12); on ABI 4 and 5 a run can signal another run of the same
  sandbox user.
* ptrace and cross-process memory access, new namespaces, io_uring (which
  creates sockets without the socket syscall), bpf, perf events,
  userfaultfd, the kernel keyring and System V IPC, through seccomp. System V
  IPC ids are shared by every process of the sandbox user in the container's
  IPC namespace, and its objects outlive the run that made them. POSIX
  message queues are already out of reach through Landlock.

Denials return EACCES where codejail-service's checks look for
``PermissionError: [Errno 13]`` and EPERM elsewhere. The script needs only the
standard library, refuses to run on a kernel below Landlock ABI 4 or on an
architecture it has no syscall table for, and exits non-zero without running
the code when any step fails, so a failed confinement fails the run instead of
running it unconfined.
"""

import ctypes
import errno
import os
import platform
import runpy
import struct
import sys
import sysconfig
from typing import NamedTuple

MIN_LANDLOCK_ABI = 4

SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
LANDLOCK_RULE_PATH_BENEATH = 1

FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
FS_REFER = 1 << 13  # ABI 2
FS_TRUNCATE = 1 << 14  # ABI 3
FS_IOCTL_DEV = 1 << 15  # ABI 5
NET_BIND_TCP = 1 << 0  # ABI 4
NET_CONNECT_TCP = 1 << 1  # ABI 4
SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0  # ABI 6
SCOPE_SIGNAL = 1 << 1  # ABI 6

# Rights Landlock accepts on a rule for a file rather than a directory.
FILE_RIGHTS = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE | FS_IOCTL_DEV
READ = FS_READ_FILE | FS_READ_DIR
READ_WRITE = (
    READ
    | FS_WRITE_FILE
    | FS_REMOVE_DIR
    | FS_REMOVE_FILE
    | FS_MAKE_DIR
    | FS_MAKE_REG
    | FS_MAKE_SOCK
    | FS_MAKE_FIFO
    | FS_MAKE_SYM
    | FS_REFER
    | FS_TRUNCATE
)

PR_SET_SECCOMP = 22
PR_SET_NO_NEW_PRIVS = 38
SECCOMP_MODE_FILTER = 2
SECCOMP_RET_KILL_PROCESS = 0x80000000
SECCOMP_RET_ERRNO = 0x00050000
SECCOMP_RET_ALLOW = 0x7FFF0000
BPF_LD_W_ABS = 0x20
BPF_JEQ_K = 0x15
BPF_JGE_K = 0x35
BPF_JSET_K = 0x45
BPF_RET_K = 0x06
# Offsets into struct seccomp_data, little-endian: the low half of an argument
# is at 16 + 8 * index.
SECCOMP_DATA_NR = 0
SECCOMP_DATA_ARCH = 4
SECCOMP_DATA_ARG0_LOW = 16

AF_UNIX = 1
# clone() flags that create namespaces. CLONE_NEWTIME (0x80) is left out: in
# clone() that bit belongs to the exit signal, and only clone3 accepts it.
CLONE_NEW_NAMESPACE_FLAGS = 0x7E020000
X32_SYSCALL_BIT = 0x40000000


class SyscallTable(NamedTuple):
    """One architecture's AUDIT_ARCH value and the syscalls the filter checks."""

    audit_arch: int
    socket: int
    clone: int
    clone3: int
    # Denied with EACCES, which codejail-service's checks expect for exec.
    deny_eacces: dict[str, int]
    deny_eperm: dict[str, int]


# aarch64 has no fork or vfork syscall.
ARCHES = {
    "x86_64": SyscallTable(
        audit_arch=0xC000003E,
        socket=41,
        clone=56,
        clone3=435,
        deny_eacces={"execve": 59, "execveat": 322},
        deny_eperm={
            "ptrace": 101,
            "process_vm_readv": 310,
            "process_vm_writev": 311,
            "kcmp": 312,
            "pidfd_getfd": 438,
            "unshare": 272,
            "setns": 308,
            "bpf": 321,
            "perf_event_open": 298,
            "userfaultfd": 323,
            "io_uring_setup": 425,
            "io_uring_enter": 426,
            "io_uring_register": 427,
            "add_key": 248,
            "request_key": 249,
            "keyctl": 250,
            "shmget": 29,
            "shmat": 30,
            "shmctl": 31,
            "shmdt": 67,
            "semget": 64,
            "semop": 65,
            "semctl": 66,
            "semtimedop": 220,
            "msgget": 68,
            "msgsnd": 69,
            "msgrcv": 70,
            "msgctl": 71,
        },
    ),
    "aarch64": SyscallTable(
        audit_arch=0xC00000B7,
        socket=198,
        clone=220,
        clone3=435,
        deny_eacces={"execve": 221, "execveat": 281},
        deny_eperm={
            "ptrace": 117,
            "process_vm_readv": 270,
            "process_vm_writev": 271,
            "kcmp": 272,
            "pidfd_getfd": 438,
            "unshare": 97,
            "setns": 268,
            "bpf": 280,
            "perf_event_open": 241,
            "userfaultfd": 282,
            "io_uring_setup": 425,
            "io_uring_enter": 426,
            "io_uring_register": 427,
            "add_key": 217,
            "request_key": 218,
            "keyctl": 219,
            "shmget": 194,
            "shmat": 196,
            "shmctl": 195,
            "shmdt": 197,
            "semget": 190,
            "semop": 193,
            "semctl": 191,
            "semtimedop": 192,
            "msgget": 186,
            "msgsnd": 189,
            "msgrcv": 188,
            "msgctl": 187,
        },
    ),
}

_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long
# PR_SET_NO_NEW_PRIVS fails with EINVAL unless the unused arguments are zero.
_libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4


class ConfinementError(Exception):
    """Raised when the process can't be confined as required."""


def _check(result: int, what: str) -> int:
    if result < 0:
        err = ctypes.get_errno()
        raise ConfinementError(f"{what}: {os.strerror(err)} (errno {err})")
    return result


def landlock_abi() -> int:
    """Return the kernel's Landlock ABI version, or 0 without Landlock.

    :returns: The ABI version.
    :rtype: int
    """
    abi = _libc.syscall(
        SYS_LANDLOCK_CREATE_RULESET,
        None,
        ctypes.c_size_t(0),
        ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
    )
    if abi < 0 and ctypes.get_errno() in (errno.ENOSYS, errno.EOPNOTSUPP):
        return 0
    return _check(abi, "landlock_create_ruleset(VERSION)")


def handled_access(abi: int) -> tuple[int, int, int]:
    """Return the filesystem, network and scope rights to handle at ``abi``.

    Every right the kernel knows is handled, so anything not granted by a rule
    is denied.

    :param abi: Landlock ABI version.
    :returns: ``(handled_access_fs, handled_access_net, scoped)``.
    :rtype: tuple[int, int, int]
    """
    fs = (FS_MAKE_SYM << 1) - 1
    if abi >= 2:
        fs |= FS_REFER
    if abi >= 3:
        fs |= FS_TRUNCATE
    if abi >= 5:
        fs |= FS_IOCTL_DEV
    net = NET_BIND_TCP | NET_CONNECT_TCP if abi >= 4 else 0
    scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL if abi >= 6 else 0
    return fs, net, scoped


def path_rules(cwd: str, tmpdir: str, search_path: list[str]) -> list[tuple[str, int]]:
    """Return the ``(path, rights)`` Landlock rules for a run.

    :param cwd: The run's directory, which holds ``jailed_code``.
    :param tmpdir: The run's writable temp directory.
    :param search_path: The interpreter's ``sys.path``.
    :returns: Rules for the paths that exist.
    :rtype: list[tuple[str, int]]
    """
    read_paths = {
        sys.prefix,
        sysconfig.get_config_var("LIBDIR"),
        *sysconfig.get_paths().values(),
        *search_path,
        # Shared libraries that extension modules link against.
        "/lib",
        "/lib64",
        "/usr/lib",
        "/usr/lib64",
        "/etc/ld.so.cache",
        "/dev/urandom",
        cwd,
    }
    rules = [
        (path, READ) for path in sorted(p for p in read_paths if p and os.path.isabs(p))
    ]
    rules += [(tmpdir, READ_WRITE), ("/dev/null", FS_READ_FILE | FS_WRITE_FILE)]
    return [(path, rights) for path, rights in rules if os.path.exists(path)]


def apply_landlock(rules: list[tuple[str, int]], abi: int) -> None:
    """Restrict this thread to ``rules`` with every right ``abi`` knows handled.

    :param rules: ``(path, rights)`` pairs to allow.
    :param abi: Landlock ABI version.
    :raises ConfinementError: When a Landlock call fails.
    """
    fs, net, scoped = handled_access(abi)
    ruleset_attr = struct.pack("<QQQ", fs, net, scoped)
    ruleset_fd = _check(
        _libc.syscall(
            SYS_LANDLOCK_CREATE_RULESET,
            ruleset_attr,
            ctypes.c_size_t(len(ruleset_attr)),
            ctypes.c_uint32(0),
        ),
        "landlock_create_ruleset",
    )
    try:
        for path, rights in rules:
            path_fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                allowed = rights & fs
                if not os.path.isdir(path):
                    allowed &= FILE_RIGHTS
                # struct landlock_path_beneath_attr is packed: u64, s32.
                path_beneath = struct.pack("<Qi", allowed, path_fd)
                _check(
                    _libc.syscall(
                        SYS_LANDLOCK_ADD_RULE,
                        ctypes.c_int(ruleset_fd),
                        ctypes.c_int(LANDLOCK_RULE_PATH_BENEATH),
                        path_beneath,
                        ctypes.c_uint32(0),
                    ),
                    f"landlock_add_rule({path})",
                )
            finally:
                os.close(path_fd)
        _check(
            _libc.syscall(
                SYS_LANDLOCK_RESTRICT_SELF,
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(0),
            ),
            "landlock_restrict_self",
        )
    finally:
        os.close(ruleset_fd)


def _ins(code: int, k: int, jt: int = 0, jf: int = 0) -> bytes:
    return struct.pack("<HBBI", code, jt, jf, k)


def seccomp_filter(machine: str) -> bytes:
    """Return the seccomp BPF program for ``machine``.

    :param machine: ``platform.machine()`` of the running kernel.
    :returns: The packed ``struct sock_filter`` array.
    :rtype: bytes
    :raises ConfinementError: When there is no syscall table for ``machine``.
    """
    try:
        table = ARCHES[machine]
    except KeyError:
        msg = f"no seccomp syscall table for architecture {machine!r}"
        raise ConfinementError(msg) from None

    def ret_errno(err: int) -> bytes:
        return _ins(BPF_RET_K, SECCOMP_RET_ERRNO | err)

    program = [
        _ins(BPF_LD_W_ABS, SECCOMP_DATA_ARCH),
        _ins(BPF_JEQ_K, table.audit_arch, jt=1),
        _ins(BPF_RET_K, SECCOMP_RET_KILL_PROCESS),
        _ins(BPF_LD_W_ABS, SECCOMP_DATA_NR),
    ]
    if machine == "x86_64":
        # x32 syscalls share the arch value; none of them is needed.
        program += [
            _ins(BPF_JGE_K, X32_SYSCALL_BIT, jf=1),
            _ins(BPF_RET_K, SECCOMP_RET_KILL_PROCESS),
        ]
    denials = [(nr, errno.EACCES) for nr in table.deny_eacces.values()]
    denials += [(nr, errno.EPERM) for nr in table.deny_eperm.values()]
    # clone3 passes its flags in memory, out of the filter's reach. ENOSYS
    # makes glibc fall back to clone, whose flags it can check.
    denials.append((table.clone3, errno.ENOSYS))
    for nr, err in denials:
        program += [_ins(BPF_JEQ_K, nr, jf=1), ret_errno(err)]
    # Each of the two blocks below returns on both of its paths once its
    # syscall matches, so the accumulator still holds the syscall number
    # whenever one is skipped.
    program += [
        _ins(BPF_JEQ_K, table.socket, jf=4),
        _ins(BPF_LD_W_ABS, SECCOMP_DATA_ARG0_LOW),
        _ins(BPF_JEQ_K, AF_UNIX, jf=1),
        _ins(BPF_RET_K, SECCOMP_RET_ALLOW),
        ret_errno(errno.EACCES),
        _ins(BPF_JEQ_K, table.clone, jf=4),
        _ins(BPF_LD_W_ABS, SECCOMP_DATA_ARG0_LOW),
        _ins(BPF_JSET_K, CLONE_NEW_NAMESPACE_FLAGS, jf=1),
        ret_errno(errno.EPERM),
        _ins(BPF_RET_K, SECCOMP_RET_ALLOW),
        _ins(BPF_RET_K, SECCOMP_RET_ALLOW),
    ]
    return b"".join(program)


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_char_p)]


def apply_seccomp(program: bytes) -> None:
    """Install ``program`` as this thread's seccomp filter.

    :param program: Packed ``struct sock_filter`` array.
    :raises ConfinementError: When the kernel refuses the filter.
    """
    fprog = _SockFprog(len(program) // 8, program)
    _check(
        _libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.addressof(fprog), 0, 0),
        "prctl(PR_SET_SECCOMP)",
    )


def confine(cwd: str, tmpdir: str) -> None:
    """Confine this process for a jailed run in ``cwd``.

    Landlock and seccomp apply to the calling thread and what it starts, so
    this refuses to run while the process has other threads.

    :param cwd: The run's directory.
    :param tmpdir: The run's writable temp directory.
    :raises ConfinementError: When any step fails.
    """
    if len(os.listdir("/proc/self/task")) != 1:
        raise ConfinementError("the process has more than one thread")
    abi = landlock_abi()
    if abi < MIN_LANDLOCK_ABI:
        msg = f"Landlock ABI {abi} is below the required {MIN_LANDLOCK_ABI}"
        raise ConfinementError(msg)
    program = seccomp_filter(platform.machine())
    rules = path_rules(cwd, tmpdir, sys.path)
    _check(_libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "prctl(PR_SET_NO_NEW_PRIVS)")
    apply_landlock(rules, abi)
    apply_seccomp(program)


def parse_args(argv: list[str]) -> tuple[str, list[str]]:
    """Split codejail's interpreter arguments into the script and its args.

    The ``-E`` and ``-B`` that codejail passes are accepted and already in
    effect through the script's ``-IB`` interpreter line.

    :param argv: Arguments after the program name.
    :returns: ``(script, script_args)``.
    :rtype: tuple[str, list[str]]
    :raises ConfinementError: On any other option or a missing script.
    """
    args = list(argv)
    while args and args[0] in ("-E", "-B"):
        args.pop(0)
    if not args or args[0].startswith("-"):
        msg = f"expected [-E] [-B] SCRIPT [ARG ...], got {argv!r}"
        raise ConfinementError(msg)
    return args[0], args[1:]


def main() -> None:
    try:
        script, script_args = parse_args(sys.argv[1:])
        cwd = os.getcwd()
        if "TMPDIR" not in os.environ:
            raise ConfinementError("TMPDIR is not set")
        tmpdir = os.path.realpath(os.path.join(cwd, os.environ["TMPDIR"]))
        if os.path.dirname(tmpdir) != os.path.realpath(cwd):
            msg = f"TMPDIR {tmpdir} is not a directory in the run's {cwd}"
            raise ConfinementError(msg)
        confine(cwd, tmpdir)
    except (ConfinementError, OSError) as exc:
        sys.exit(f"codejail-confine: refusing to run unconfined: {exc}")
    script = os.path.abspath(script)
    sys.argv = [script, *script_args]
    sys.path.insert(0, os.path.dirname(script))
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        # Print the traceback `python jailed_code` would, starting at the
        # script's own frame rather than this wrapper's and runpy's, since
        # codejail hands stderr back to the caller.
        tb = exc.__traceback__
        while tb is not None and tb.tb_frame.f_code.co_filename != script:
            tb = tb.tb_next
        # The hook prints exc.__traceback__, whatever tb it is given.
        exc = exc.with_traceback(tb or exc.__traceback__)
        sys.excepthook(type(exc), exc, exc.__traceback__)
        sys.exit(1)


if __name__ == "__main__":
    main()
