"""Prepare one opt-in offline shell launch. All sandbox executables have trusted absolute paths."""

from contextlib import ExitStack, contextmanager
from dataclasses import replace
import os
import socket
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from ..core.tool_registry import ToolError
from ..tools.workspace import ENV_TEMPLATES, ReadError, ShellScope, Workspace


def sandbox_problem() -> str | None:
    """Exercise the platform launch boundary once with a fixed, harmless command."""
    if sys.platform == "darwin":
        backend = "/usr/bin/sandbox-exec"
        argv = [backend, "-p", "(version 1) (deny default) (allow process-exec file-read*)", "/usr/bin/true"]
        failure = "Seatbelt could not start a confined process"
    elif sys.platform == "linux":
        backend = "/usr/bin/bwrap"
        argv = [backend, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
                "--cap-drop", "ALL", "--ro-bind", "/", "/", "--", "/bin/true"]
        failure = "bubblewrap could not start with the required user namespaces"
    else:
        return "this platform has no supported shell sandbox"
    if not os.access(backend, os.X_OK):
        return f"{backend} is missing or not executable"
    try:
        probe = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=3, env={})
    except (OSError, subprocess.TimeoutExpired):
        return failure
    return failure if probe.returncode else None


def _seatbelt(scope: ShellScope, temp: Path, command: str, port: int | None = None) -> list[str]:
    # Pass paths as sandbox parameters. Quotes or parentheses in a workspace
    # name must never become part of the profile language.
    params = []
    rules = [
        "(version 1)", "(deny default)", '(import "dyld-support.sb")',
        "(allow process-fork process-exec sysctl-read file-read* file-map-executable)",
        '(allow file-write-data (require-all (literal "/dev/null") (vnode-type CHARACTER-DEVICE)))',
        "(allow signal (target same-sandbox))",
        "(deny syscall-unix (syscall-number SYS_setsid SYS_setpgid))",
    ]

    def restriction(operation, path, match="subpath"):
        key = f"P{len(params)}"
        params.extend(["-D", f"{key}={path}"])
        rules.append(f'({operation} ({match} (param "{key}")))')

    # Outside an explicit write grant, deny-default already protects the host.
    # A read-only ancestor can contain a writable primary (the reverse cannot).
    roots = [(path, "allow file-write*") for path in scope.writable]
    roots += [(path, "deny file-write*") for path in scope.read_only]
    for path, operation in sorted(roots, key=lambda item: len(item[0].parts)):
        restriction(operation, path)
    restriction("allow file-write*", temp)
    for path in scope.protected:
        restriction("deny file-write*", path)
    for path in scope.private:
        restriction("deny file-read-data file-map-executable file-write*", path)
    # Protect directory identities as well as their contents. Renaming a
    # parent must not move a protected subtree out from under its path rule.
    for path in set(scope.protected + scope.private + scope.read_only):
        for parent in path.parents:
            if any(parent.is_relative_to(root) for root in scope.writable):
                restriction("deny file-write-unlink", parent, "literal")
    # Seatbelt regexes are case-sensitive even on common case-insensitive
    # volumes. Match the same mixed-case template spellings as the file reader.
    def spelling(name):
        return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else "[.]" for c in name)

    templates = "|".join(spelling(name) for name in ENV_TEMPLATES)
    params.extend(["-D", f"SCRATCH={temp}"])
    # Refs and reflogs can legitimately contain components named config or
    # hooks. Workspace supplies physical control paths. The regex also reaches
    # Git control names in existing nested repositories.
    rules.extend([
        '(deny file-write* (regex #"/[.][wW][iI][pP][pP][eE][nN](/|$)"))',
        '(deny file-write* (require-all (require-not (subpath (param "SCRATCH"))) '
        '(require-any (regex #"/[.][gG][iI][tT]$") '
        '(regex #"/[.][gG][iI][tT]/(worktrees/[^/]+/)?'
        f'(hooks|config|config[.]worktree|commondir|gitdir|{spelling("modules")})(/|$)"))))',
        '(deny file-read-data file-map-executable file-write* (regex #"/[.][eE][nN][vV]([.][^/]*)?/"))',
        '(deny file-read-data file-map-executable file-write* (require-all '
        '(regex #"/[.][eE][nN][vV]([.][^/]*)?$") '
        f'(require-not (regex #"/({templates})$"))))',
    ])
    if port is not None:
        rules.append(f'(allow network-outbound (remote tcp "localhost:{port}"))')
        # System clients such as curl may need the trust evaluator for TLS.
        rules.append('(allow mach-lookup (global-name "com.apple.TrustEvaluationAgent"))')
    return ["/usr/bin/sandbox-exec", *params, "-p", "\n".join(rules), "/bin/sh", "-c", command]


@contextmanager
def offline_launch(workspace: Workspace, directory: Path, command: str, *, port=None, proxy_password=None, transfer=None,
                   read_only: bool = False):
    """Own the private scratch directory until the launcher and its subprocesses finish."""
    try:
        scope = workspace.shell_scope(expand_names=sys.platform == "linux")
        if read_only:
            # Reuse the same privacy masks and backend. The hook only needs
            # its ordinary read access and private scratch, so it gets no
            # writable workspace roots, Git administration, or broker.
            scope = replace(scope, writable=(), scan_roots=(), git_entries=frozenset())
        with TemporaryDirectory(prefix="wippen-shell-") as tmp:
            temp = Path(tmp).resolve()
            environment = {"HOME": str(Path.home()), "PATH": os.environ.get("PATH", os.defpath),
                           "TMPDIR": str(temp), "XDG_CACHE_HOME": str(temp), "LANG": "C"}
            if sys.platform == "darwin":
                if port is not None:
                    proxy = f"http://wippen:{proxy_password}@127.0.0.1:{port}"
                    environment.update(dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), proxy))
                yield _seatbelt(scope, temp, command, port), environment, (), None
            elif sys.platform == "linux":
                from .linux_shell import linux_launch

                with linux_launch(scope, temp, directory, command, transfer=transfer) as (argv, descriptors, lifetime):
                    yield argv, environment, descriptors, lifetime
            else:
                raise ToolError("The offline shell backend is unavailable on this platform.")
    except (OSError, ReadError, RuntimeError, ValueError) as exc:
        raise ToolError("The offline shell boundary could not be established or closed.") from exc


@contextmanager
def managed_launch(workspace: Workspace, directory: Path, command: str, managed):
    """Start the exact same confined process boundary for shell and stdio MCP."""
    with ExitStack() as resources:
        port, transfer = None, None
        if managed is not None:
            if sys.platform == "darwin":
                _, port = managed.open(authenticate=True)
                # Seatbelt's loopback rule covers both families. Reserve the
                # IPv6 peer so another host service cannot occupy that port.
                ipv6 = resources.enter_context(socket.socket(socket.AF_INET6, socket.SOCK_STREAM))
                ipv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                ipv6.bind(("::1", port))
            elif sys.platform == "linux":
                from .linux_proxy_listener import linux_proxy_listener

                transfer = resources.enter_context(linux_proxy_listener())
        launch = resources.enter_context(offline_launch(
            workspace, directory, command, port=port,
            proxy_password=managed.password if managed is not None else None, transfer=transfer,
        ))
        yield (*launch, transfer)
