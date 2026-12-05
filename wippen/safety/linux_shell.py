"""Translate the session's resolved scope into a live bubblewrap mount namespace."""

from contextlib import ExitStack, contextmanager
import errno
import os
from pathlib import Path
import platform
import struct
from tempfile import TemporaryFile

from ..core.tool_registry import ToolError
from ..tools.workspace import ShellScope
from .mount_targets import mount_target, runtime_directory


def _socket_filter(stream):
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
    for number in (socket_nr, 425):  # socket, io_uring_setup
        program.extend([(equal, 0, 1, number), (ret, 0, 0, deny)])
    program.append((ret, 0, 0, 0x7FFF0000))  # SECCOMP_RET_ALLOW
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
def linux_launch(scope: ShellScope, temp: Path, directory: Path, command: str):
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
        _socket_filter(instructions)
        inherited.append(instructions.fileno())
        argv.extend(("--seccomp", str(instructions.fileno()), "--chdir", str(directory), "--", "/bin/sh", "-c", command))
        yield argv, tuple(inherited)
