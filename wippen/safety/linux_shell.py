"""Translate the session's resolved scope into a live bubblewrap mount namespace."""

from contextlib import ExitStack, contextmanager
import errno
import os
from pathlib import Path
import platform
import struct
from tempfile import TemporaryFile

from ..core.tool_registry import ToolError
from ..tools.workspace import ShellScope, Workspace, is_environment_path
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


def _walk_error(error):
    raise error


def _workspace_masks(workspace, scope):
    protected = set(scope.protected)
    private = set(scope.private)
    # Bind mounts describe names visible at launch. Discover existing nested
    # repository controls and environment files without traversing Git objects.
    for root in workspace.roots:
        for base, directories, files in os.walk(root.path, onerror=_walk_error):
            parent = Path(base)
            for name in (*directories, *files):
                path = parent / name
                if is_environment_path(path):
                    private.update((path, path.resolve()))
                elif name.casefold() == ".wippen":
                    protected.update((path, path.resolve()))
                elif name == ".git" and parent != root.path:
                    if path.is_dir():
                        admin = path.resolve()
                    else:
                        admin = workspace._git_pointer(path, prefix="gitdir: ")
                    pointer = admin / "commondir"
                    common = workspace._git_pointer(pointer) if pointer.is_file() else admin
                    for control in workspace._checkout_controls(path, admin, common):
                        protected.update((control, control.resolve()))
            directories[:] = [name for name in directories if name != ".git"
                              and parent / name not in protected and parent / name not in private]
    return protected, private


def _first_target(path):
    # The first missing component blocks the whole remainder. A concurrent
    # launcher may already have installed a regular file at that component.
    for parent in reversed(path.parents):
        if not parent.is_dir():
            return parent
    return path


@contextmanager
def linux_launch(workspace: Workspace, scope: ShellScope, temp: Path, directory: Path, command: str):
    runtime = runtime_directory()
    protected, private = _workspace_masks(workspace, scope)
    private.add(runtime)
    roots = {path: "--bind" for path in scope.writable}
    roots.update({path: "--ro-bind" for path in scope.read_only})
    roots[temp] = "--bind"

    def writable(path):
        return next((roots[p] == "--bind" for p in (path, *path.parents) if p in roots), False)

    argv = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
            "--die-with-parent", "--new-session", "--cap-drop", "ALL",
            "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev"]
    inherited = []
    masks = {}
    pins = {}
    with ExitStack() as stack:
        # The same file can be reached from several rules. A privacy mask wins
        # over a read-only bind, and an already masked parent covers its children.
        for original in sorted(protected | private, key=lambda p: (len(p.parts), p)):
            path = _first_target(original.resolve())
            secret = original in private
            if path == Path("/") or any(root.is_relative_to(path) for root in (temp, directory)) and secret:
                raise ToolError("A private location overlaps the shell's working or temporary directory.")
            if writable(original) and original != original.resolve():
                # The target alone cannot pin a writable symlink directory entry.
                # Refuse a scope whose mutable alias could change after launch.
                raise ToolError("A protected path crosses a writable symbolic link.")
            if any(p in masks and (masks[p] or not secret) for p in path.parents):
                continue
            if not path.exists() and not writable(path):
                continue  # Its read-only parent already prevents creation.
            if writable(path):
                if path.name == "commondir" and not path.exists():
                    raise ToolError("A missing Git common-directory pointer needs a Git-compatible mount target.")
                stack.enter_context(mount_target(runtime, path))
            masks[path] = masks.get(path, False) or secret
            for parent in path.parents:
                if writable(parent) and parent not in roots:
                    pins[parent] = "--bind"

        # Pin before applying more specific masks. Rebinding a parent after a
        # child mask would cover that mask with the unprotected host contents.
        mounts = {**pins, **roots}
        for path in sorted(set(mounts) | set(masks), key=lambda p: (len(p.parts), p)):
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
