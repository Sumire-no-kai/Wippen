"""Translate the session's resolved scope into a live bubblewrap mount namespace."""

from contextlib import ExitStack, contextmanager
import errno
import json
import os
from pathlib import Path
import platform
import selectors
import socket
import struct
from tempfile import TemporaryFile
from time import monotonic

from ..core.tool_registry import ToolError
from ..tools.workspace import ShellScope
from .git_entries import quarantine_git_entries
from .mount_targets import mount_target, runtime_directory


class LinuxSandboxLifetime:
    """Keep execution blocked until Wippen holds a handle to the namespace init."""

    def __init__(self, stack: ExitStack, scope: ShellScope, excluded: set[Path]):
        self.stack = stack
        self.scope = scope
        self.excluded = excluded
        self.info_read, self.info_write = self._pipe()
        self.gate_read, self.gate_write = self._pipe()
        self.pidfd = None
        self.stopped = False

    def _pipe(self):
        read, write = os.pipe()
        return tuple(self.stack.enter_context(os.fdopen(fd, mode, buffering=0))
                     for fd, mode in ((read, "rb"), (write, "wb")))

    @property
    def descriptors(self) -> tuple[int, int]:
        return self.info_write.fileno(), self.gate_read.fileno()

    def arm(self, deadline):
        self.info_write.close()
        self.gate_read.close()
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(self.info_read, selectors.EVENT_READ)
            while True:
                if not selector.select(max(0, deadline - monotonic())):
                    return False
                chunk = self.info_read.read(4096)
                if not chunk:
                    break
                data.extend(chunk)
        if data:
            pid = json.loads(data)["child-pid"]
            # Bubblewrap keeps its own child blocked until the gate closes.
            # pidfd pins the process identity even after its numeric PID exits.
            self.pidfd = os.pidfd_open(pid)
            self.stack.callback(os.close, self.pidfd)
            self.gate_write.close()
        return True

    def confirm_stopped(self):
        if self.pidfd is None:
            return
        # The outer monitor can report status before PID 1 exits. The kernel
        # signals this fd only once namespace init and its descendants are gone.
        with selectors.DefaultSelector() as selector:
            selector.register(self.pidfd, selectors.EVENT_READ)
            if not selector.select(5):
                raise ToolError(
                    "Could not confirm the Linux sandbox exited. "
                    "Do not run host Git in the workspace until you have inspected it."
                )
        self.stopped = True

    def reconcile(self, report):
        if self.stopped:
            quarantine_git_entries(self.scope, self.excluded, report)
        elif self.pidfd is not None:
            raise ToolError("The Git entry check could not start before the Linux sandbox exited. "
                            "Do not run host Git in the workspace until you have inspected it.")

def _socket_filter(stream, *, proxy=False):
    # A network namespace isolates IP and abstract Unix sockets. Filesystem
    # sockets (including a host session bus) also need a syscall boundary.
    # BPF reads seccomp_data.arch and .nr. Restrict execution to the native ABI
    # so compatibility syscall tables cannot silently change the meaning of nr.
    abi = {"x86_64": (0xC000003E, 41), "aarch64": (0xC00000B7, 198)}.get(platform.machine())
    if abi is None:
        raise ToolError("The offline socket filter is unavailable for this Linux architecture.")
    arch, socket_nr = abi
    load, equal, at_least, ret = 0x20, 0x15, 0x35, 0x06
    deny = 0x00050000 | errno.EPERM
    program = [
        (load, 0, 0, 4), (equal, 1, 0, arch), (ret, 0, 0, deny),
        (load, 0, 0, 0), (at_least, 0, 1, 0x40000000), (ret, 0, 0, deny),
    ]
    # An asynchronous socket can also be submitted through an io_uring ring.
    allow = 0x7FFF0000
    program.extend([(equal, 0, 1, 425), (ret, 0, 0, deny)])  # io_uring_setup
    if proxy:
        # Only IPv4 TCP is needed to reach the namespace's local listener.
        # Its isolated network namespace has no routes outside loopback.
        program.extend([
            (equal, 0, 6, socket_nr),
            (load, 0, 0, 16), (equal, 0, 3, socket.AF_INET),
            (load, 0, 0, 24), (0x54, 0, 0, 0xF),
            (equal, 1, 0, socket.SOCK_STREAM), (ret, 0, 0, deny),
        ])
    else:
        program.extend([(equal, 0, 1, socket_nr), (ret, 0, 0, deny)])
    program.append((ret, 0, 0, allow))
    stream.write(b"".join(struct.pack("=HBBI", *instruction) for instruction in program))
    stream.seek(0)


def _first_target(path):
    # The first missing component blocks the whole remainder. A concurrent
    # launcher may already have installed a regular file at that component.
    for parent in reversed(path.parents):
        if not parent.is_dir():
            return parent
    return path


def _check_write_alias(path, writable_parent):
    """Check each symlink entry, including any hops in its target path."""
    parent = Path(path.anchor)
    remaining = list(reversed(path.parts[1:]))
    hops = 0
    while remaining:
        part = remaining.pop()
        if part == "..":
            parent = parent.parent
            continue
        entry = parent / part
        if not entry.is_symlink():
            parent = entry
            continue
        if writable_parent(parent):
            raise ToolError(f"A protected path crosses a writable symbolic link at {entry}.")
        target = entry.readlink()
        if target.is_absolute():
            parent = Path(target.anchor)
            remaining.extend(reversed(target.parts[1:]))
        else:
            remaining.extend(reversed(target.parts))
        hops += 1
        if hops > 40:
            raise ToolError(f"Too many symbolic links in protected path {path}.")


@contextmanager
def linux_launch(scope: ShellScope, temp: Path, directory: Path, command: str, *, transfer=None):
    runtime = runtime_directory()
    protected, private = set(scope.protected), set(scope.private)
    private.add(runtime)
    roots = {path: "--bind" for path in scope.writable}
    roots.update({path: "--ro-bind" for path in scope.read_only})
    roots[temp] = "--bind"

    def writable(path):
        return next((roots[p] == "--bind" for p in (path, *path.parents) if p in roots), False)

    # Popen already starts a new session. Keep the namespace reaper in that
    # owned process group so timeout/cancellation can kill it with the monitor.
    argv = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
            "--die-with-parent", "--cap-drop", "ALL",
            "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev"]
    inherited = []
    masks = {}
    # A nested read-only grant is itself a mount point. Its writable parents
    # need anchors even when that directory contains no other protected names.
    pins = {parent: "--bind" for root in scope.read_only for parent in root.parents
            if writable(parent) and parent not in roots}

    def mutable_parent(parent):
        return writable(parent) and not any(p in masks for p in (parent, *parent.parents))

    with ExitStack() as stack:
        # The same file can be reached from several rules. A privacy mask wins
        # over a read-only bind, and an already masked parent covers its children.
        for original in sorted(protected | private, key=lambda p: (len(p.parts), p)):
            resolved = original.resolve()
            path = _first_target(resolved)
            secret = original in private
            if path == Path("/") or (secret and any(root.is_relative_to(path) for root in (temp, directory))):
                raise ToolError("A private location overlaps the shell's working or temporary directory.")
            if not secret and original != resolved:
                # A read-only ancestor can pin a link such as an individual
                # hook. Private masks need only cover the physical resource.
                _check_write_alias(original, mutable_parent)
            if any(p in masks and (masks[p] or not secret) for p in path.parents):
                continue
            if not path.exists() and not writable(path):
                continue  # Its read-only parent already prevents creation.
            if writable(path):
                # Git ignores empty directories. A file standing in for
                # .wippen would otherwise be staged by an ordinary git add -A.
                directory_target = path.name in (".wippen", "hooks", "modules")
                if path.name == "commondir" and path not in scope.git_self_pointers:
                    # The read-only bind below must use the registered worktree
                    # pointer. Guessing its destination could redirect host Git.
                    path.stat()
                else:
                    stack.enter_context(mount_target(runtime, path, directory=directory_target,
                                                     git_self_pointer=path in scope.git_self_pointers))
            masks[path] = masks.get(path, False) or secret
            for parent in path.parents:
                if writable(parent) and parent not in roots:
                    pins[parent] = "--bind"

        # Pin before applying more specific masks. Rebinding a parent after a
        # child mask would cover that mask with the unprotected host contents.
        mounts = {**pins, **roots}
        for path in sorted(set(mounts) | set(masks), key=lambda p: (len(p.parts), p)):
            # An explicit grant or ancestor pin below a protected directory
            # must never reintroduce its unmasked host contents.
            if any(masks.get(parent) for parent in path.parents):
                continue
            if path not in masks and any(parent in masks for parent in path.parents):
                continue
            if path in masks and masks[path]:
                if path.is_dir():
                    argv += ["--perms", "0000", "--tmpfs", str(path), "--remount-ro", str(path)]
                else:
                    empty = stack.enter_context(open(os.devnull, "rb"))
                    argv += ["--perms", "0000", "--ro-bind-data", str(empty.fileno()), str(path)]
                    inherited.append(empty.fileno())
            else:
                option = "--ro-bind" if path in masks else mounts[path]
                argv.extend((option, str(path), str(path)))
        instructions = stack.enter_context(TemporaryFile())
        _socket_filter(instructions, proxy=transfer is not None)
        inherited.append(instructions.fileno())
        shell = ["/bin/sh", "-c", command]
        if transfer is not None:
            inherited.append(transfer.child.fileno())
            shell = transfer.wrap(command)
        argv.extend(("--seccomp", str(instructions.fileno()), "--chdir", str(directory), "--", *shell))
        lifetime = LinuxSandboxLifetime(stack, scope, set(masks) | {temp})
        info, gate = lifetime.descriptors
        argv[1:1] = ["--info-fd", str(info), "--block-fd", str(gate)]
        yield argv, (*inherited, info, gate), lifetime
