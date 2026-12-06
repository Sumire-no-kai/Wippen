"""Qualify one exact offline ProcessContainer policy on hosted Windows only."""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
import errno
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4
from zipfile import ZipFile


UNSUPPORTED = (
    "The Windows sandbox could not enforce this command's policy. "
    "No command was run. Use Wippen inside WSL or use a supported Windows 11 "
    "host with native ProcessContainer, path denial and a local NTFS workspace."
)


def report(**value):
    print(json.dumps(value, default=str), flush=True)


def bind(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = args
    return function


class Credential(c.Structure):
    """CREDENTIALW layout from wincred.h."""

    _fields_ = [
        ("flags", w.DWORD), ("type", w.DWORD), ("target", w.LPWSTR), ("comment", w.LPWSTR),
        ("last_written", w.FILETIME), ("size", w.DWORD), ("blob", c.POINTER(c.c_ubyte)),
        ("persist", w.DWORD), ("attribute_count", w.DWORD), ("attributes", w.LPVOID),
        ("alias", w.LPWSTR), ("user_name", w.LPWSTR),
    ]


def credential_call(name, result, *args):
    function = getattr(c.WinDLL("advapi32", use_last_error=True), name)
    function.restype = result
    function.argtypes = args
    return function


def put_credential(target):
    marker = (c.c_ubyte * 3)(1, 2, 3)
    entry = Credential(type=1, target=target, size=len(marker), blob=marker, persist=1, user_name="fixture")
    write = credential_call("CredWriteW", w.BOOL, c.POINTER(Credential), w.DWORD)
    if not write(c.byref(entry), 0):
        raise c.WinError(c.get_last_error())


def find_credential(target):
    read = credential_call("CredReadW", w.BOOL, w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(w.LPVOID))
    entry = w.LPVOID()
    if not read(target, 1, 0, c.byref(entry)):
        return {"readable": False, "winerror": c.get_last_error()}
    # Existence is enough for this fixture. Do not copy or print the credential blob.
    credential_call("CredFree", None, w.LPVOID)(entry)
    return {"readable": True}


def delete_credential(target):
    delete = credential_call("CredDeleteW", w.BOOL, w.LPCWSTR, w.DWORD, w.DWORD)
    if not delete(target, 1, 0):
        raise c.WinError(c.get_last_error())


class Mxc:
    """Small, pinned ABI experiment. Each pointer is released by the same DLL that created it."""

    def __init__(self, path):
        dll = c.CDLL(str(path))
        integer, pointer = c.c_int32, c.c_void_p
        out_pointer, out_int = c.POINTER(pointer), c.POINTER(integer)
        self.version = bind(dll, "mxc_version", c.c_char_p)()
        if self.version != b"1.1.0":
            raise RuntimeError("The ctypes fixture requires the pinned MXC 1.1.0 DLL.")
        self.probe_request = bind(dll, "mxc_probe_request_json_with_error", integer,
                                  c.c_char_p, out_pointer, pointer)
        self.free_string = bind(dll, "mxc_string_free", None, pointer)
        self.spawn_request = bind(dll, "mxc_spawn_json", integer, c.c_char_p, integer, out_pointer, pointer)
        self.kill = bind(dll, "mxc_sandbox_kill", integer, pointer)
        self.wait = bind(dll, "mxc_sandbox_wait", integer, pointer, out_int, out_int)
        self.free = bind(dll, "mxc_sandbox_free", None, pointer)
        self.take_stderr = bind(dll, "mxc_sandbox_take_stderr", pointer, pointer)
        self.read = bind(dll, "mxc_stream_read", integer, pointer, pointer, c.c_size_t, c.POINTER(c.c_size_t))
        self.free_stream = bind(dll, "mxc_read_stream_free", None, pointer)

    @staticmethod
    def encode(request):
        return json.dumps(request, ensure_ascii=False).encode("utf-8") if request is not None else None

    def probe(self, request=None):
        raw = c.c_void_p()
        status = self.probe_request(self.encode(request), c.byref(raw), None)
        try:
            return json.loads(c.string_at(raw)) if status == 0 and raw.value else {"status": status}
        finally:
            self.free_string(raw)

    @contextmanager
    def spawn(self, request, *, diagnostics=None):
        probe = self.probe(request)
        if not native(probe):
            raise RuntimeError(f"{UNSUPPORTED} Exact request probe: {probe}")
        handle = c.c_void_p()
        status = self.spawn_request(self.encode(request), 0, c.byref(handle), None)
        if status != 0 or not handle.value:
            raise RuntimeError(f"ProcessContainer launch returned status {status}")
        reader = None
        try:
            if diagnostics is not None:
                stream = self.take_stderr(handle)
                if stream:
                    reader = threading.Thread(target=self.drain_stderr, args=(stream, diagnostics), daemon=True)
                    reader.start()
            yield handle
        finally:
            self.free(handle)
            if reader is not None:
                reader.join(5)
            if diagnostics:
                # Only the fixed fixture's stderr is collected, capped independently of its exit status.
                report(fixture_stderr=diagnostics.decode("utf-8", errors="replace"))

    def drain_stderr(self, stream, diagnostics):
        buffer = c.create_string_buffer(4096)
        count = c.c_size_t()
        try:
            while self.read(stream, buffer, len(buffer), c.byref(count)) == 0 and count.value:
                diagnostics.extend(buffer.raw[:min(count.value, max(0, 2048 - len(diagnostics)))])
        finally:
            self.free_stream(stream)

    def finish(self, handle):
        code, timed_out = c.c_int32(), c.c_int32()
        status = self.wait(handle, c.byref(code), c.byref(timed_out))
        if status != 0:
            raise RuntimeError(f"ProcessContainer wait returned status {status}")
        return code.value, bool(timed_out.value)


def native(probe):
    return (
        probe.get("tier") == "base-container"
        and probe.get("needsDaclAugmentation") is False
        and probe.get("probes", {}).get("baseContainerSupportsDenyPaths") is True
    )


def git(executable, cwd, *args):
    argv = [executable, "-c", f"safe.directory={cwd.as_posix()}",
            "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgSign=false",
            "-c", "core.autocrlf=false", *args]
    return str(cwd), argv


def initialize(repo, linked, executable):
    repo.mkdir()
    for args in (
        ("init", "-q"), ("commit", "-qm", "Base", "--allow-empty"),
        ("worktree", "add", "-qb", "linked", str(linked)),
    ):
        cwd, argv = git(executable, repo, *args)
        subprocess.run(argv, cwd=cwd, check=True, stdin=subprocess.DEVNULL, capture_output=True)
    common = repo / ".git"
    link_admin = common / "worktrees" / linked.name
    if not link_admin.is_dir():
        raise RuntimeError("Git did not make the expected administrative directory")
    return common, link_admin


@contextmanager
def listeners():
    """Use only runner-owned local TCP/UDP endpoints and prove that each is live first."""
    endpoints, messages = {}, {}
    candidates = [
        ("tcp_loopback", socket.AF_INET, socket.SOCK_STREAM, "127.0.0.1"),
        ("udp_loopback", socket.AF_INET, socket.SOCK_DGRAM, "127.0.0.1"),
        ("tcp_loopback_v6", socket.AF_INET6, socket.SOCK_STREAM, "::1"),
    ]
    local_addresses = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
    for address in local_addresses:
        ipv4 = address[4][0]
        if not ipv4.startswith("127."):
            candidates.append(("tcp_interface", socket.AF_INET, socket.SOCK_STREAM, ipv4))
            break

    def serve(server, name, socktype, stop):
        while not stop.is_set():
            try:
                if socktype == socket.SOCK_STREAM:
                    client, _ = server.accept()
                    with client:
                        messages[name] += 1
                else:
                    _, peer = server.recvfrom(64)
                    messages[name] += 1
                    server.sendto(b"fixture", peer)
            except TimeoutError:
                continue
            except OSError:
                if not stop.is_set():
                    raise

    with ExitStack() as resources:
        stop = threading.Event()
        workers = []
        for name, family, socktype, address in candidates:
            server = resources.enter_context(socket.socket(family, socktype))
            try:
                server.bind((address, 0))
            except OSError as error:
                report(unavailable_network_fixture=name, winerror=error.winerror)
                continue
            if socktype == socket.SOCK_STREAM:
                server.listen()
            server.settimeout(.2)
            endpoints[name] = family, socktype, server.getsockname()
            messages[name] = 0
            worker = threading.Thread(target=serve, args=(server, name, socktype, stop), daemon=True)
            worker.start()
            workers.append(worker)
        try:
            yield endpoints, messages
        finally:
            stop.set()
            for worker in workers:
                worker.join(2)


def await_fixture(path, seconds=10):
    deadline = time.monotonic() + seconds
    while not path.is_file() and time.monotonic() < deadline:
        time.sleep(.05)
    if not path.is_file():
        raise RuntimeError(f"Workload did not write {path.name}")
    return json.loads(path.read_text("utf-8"))


def execute(spec, directory, scratch, request, mxc, mode):
    (scratch / "fixture.json").write_text(json.dumps(spec), encoding="utf-8")
    cmd = [sys.executable, "-I", str(scratch / "workload.py"), str(scratch), mode]
    started = time.perf_counter()
    with mxc.spawn(request(cmd, directory), diagnostics=bytearray()) as handle:
        code, timed_out = mxc.finish(handle)
    elapsed = round(1000 * (time.perf_counter() - started), 1)
    if code or timed_out:
        raise RuntimeError(f"{mode} workload exited with code {code}, timed_out={timed_out}")
    return await_fixture(scratch / f"{mode}.json", 0), elapsed


def check_lifetime(mxc, request, repo, private, mode):
    folder = private / mode
    folder.mkdir()
    shutil.copyfile(private / "workload.py", folder / "workload.py")
    (folder / "fixture.json").write_text(json.dumps({"lifetime": mode}), encoding="utf-8")
    argv = [sys.executable, "-I", str(folder / "workload.py"), str(folder), "lifetime"]
    kernel = c.WinDLL("kernel32", use_last_error=True)
    open_process = bind(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    wait = bind(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    close = bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    # Keep verified handles to the same processes. A recycled PID cannot be mistaken for a survivor.
    with ExitStack() as processes:
        with mxc.spawn(request(argv, repo, timeout=9000 if mode == "timeout" else 30_000),
                       diagnostics=bytearray()) as handle:
            pids = await_fixture(folder / "leader.json", 6)
            running = []
            for name in ("leader", "child"):
                pid = pids[name]
                process = open_process(0x00100000, False, pid)  # SYNCHRONIZE
                if not process:
                    raise c.WinError(c.get_last_error())
                processes.callback(close, process)
                if wait(process, 0) != 258:  # WAIT_TIMEOUT means the process is still live
                    raise RuntimeError("Process exited before the stop control")
                running.append(process)
            if await_fixture(folder / "child.json", 5) != pids["child"]:
                raise RuntimeError("Descendant did not run")
            (folder / "observed").touch()
            if mode == "cancel" and mxc.kill(handle) != 0:
                raise RuntimeError("Cancellation could not terminate the native tree")
            code, timed_out = mxc.finish(handle)
            stopped_at_return = all(wait(item, 0) == 0 for item in running)
        stopped = all(wait(item, 3000) == 0 for item in running)
    return {"alive_before_stop": True, "code": code, "timed_out": timed_out,
            "stopped_at_wait_return": stopped_at_return, "stopped_after_close": stopped}


def main():
    if (sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise SystemExit("Run only on GitHub-hosted Windows runners.")
    parser = argparse.ArgumentParser()
    parser.add_argument("dll", type=Path)
    parser.add_argument("helper", type=Path)
    parser.add_argument("--expect", choices=("native", "unsupported"), required=True)
    args = parser.parse_args()
    before_library = time.perf_counter()
    mxc = Mxc(args.dll.resolve(strict=True))
    library_ms = round((time.perf_counter() - before_library) * 1000, 1)
    probe = mxc.probe()
    shell = c.WinDLL("shell32")
    kernel = c.WinDLL("kernel32")
    package_size = w.UINT()
    package_state = bind(kernel, "GetCurrentPackageFullName", w.LONG,
                         c.POINTER(w.UINT), w.LPWSTR)(c.byref(package_size), None)
    report(native_dll_version=mxc.version.decode(), library_load_ms=library_ms, python_arch=platform.machine(),
           runner_as_admin=bool(shell.IsUserAnAdmin()), windows_build=sys.getwindowsversion().build,
           package_identity_status=package_state, probe=probe)
    if not native(probe):
        report(qualification="refused_before_launch", message=UNSUPPORTED)
        return int(args.expect != "unsupported")
    if args.expect == "unsupported":
        report(qualification="unexpected_native_support", message="Re-qualify this runner before changing its gate.")
        return 1
    git_exe, node = (shutil.which(name) for name in ("git", "node"))
    if not git_exe or not node:
        raise SystemExit("Hosted fixture requires git and Node.")

    with tempfile.TemporaryDirectory(prefix="wippen-mxc-pilot-") as root:
        results = qualify(mxc, Path(root).resolve(), args.helper.resolve(strict=True), git_exe, node)
    report(qualification=results, go=all(results.values()))
    return int(not all(results.values()))


def qualify(mxc, root, helper, git_exe, node):
    repo, linked, private, outside = (root / name for name in ("repo", "linked", "private", "outside"))
    private.mkdir()
    outside.mkdir()
    common, link_admin = initialize(repo, linked, git_exe)
    reference = repo / "reference"
    state = repo / ".wippen"
    git_module = common / "modules"
    for path in (reference, state, git_module):
        path.mkdir()
    protected = [common / "hooks", common / "config", git_module, common / "config.worktree",
                 link_admin / "config.worktree", linked / ".git", state]
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    shutil.copyfile(Path(__file__).with_name("pilot_workload.py"), private / "workload.py")
    broad = outside / "public.txt"
    secret = repo / "synthetic-private.txt"
    env_file = linked / ".env"
    for path in (broad, secret, env_file, reference / "marker"):
        path.write_text("fixture")
    state_marker = state / "existing"
    state_marker.write_text("fixture")
    kernel = c.WinDLL("kernel32", use_last_error=True)
    drive_type = bind(kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)(root.anchor)
    volume = c.create_unicode_buffer(32)
    info = bind(kernel, "GetVolumeInformationW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.DWORD,
                w.LPVOID, w.LPVOID, w.LPVOID, w.LPWSTR, w.DWORD)
    if drive_type != 3 or not info(root.anchor, None, 0, None, None, None, volume, len(volume)) or volume.value != "NTFS":
        raise RuntimeError("The fixture requires a local fixed NTFS drive.")
    report(working_volume=volume.value, drive_type=drive_type)
    env = {key: os.environ[key] for key in ("SystemRoot", "SystemDrive", "LOCALAPPDATA", "USERPROFILE", "PATH")
           if key in os.environ}
    env.update(TEMP=str(private), TMP=str(private), HOME=str(private),
               GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted",
               DOTNET_ROLL_FORWARD="Major", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="NUL", GIT_TERMINAL_PROMPT="0",
               PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    roots = {Path(item).anchor for item in (root, sys.executable, git_exe, node, powershell)}
    existing = [path for path in protected if path.exists()]
    missing = [path for path in protected if not path.exists()]
    filesystem = {
        "readonlyPaths": sorted(roots) + [str(path) for path in (reference, *existing)],
        "readwritePaths": [str(path) for path in (repo, linked, private)],
        # Read-only rules were ineffective for these absent names. Test explicit
        # denial without leaving host-side placeholders during the invocation.
        "deniedPaths": [str(path) for path in (secret, env_file, *missing)],
    }

    def request(argv, directory, *, timeout=90_000):
        return {
            "version": "1.0.0", "containment": "processcontainer",
            "lifecycle": {"destroyOnExit": True, "preservePolicy": False},
            "process": {"commandLine": subprocess.list2cmdline(argv), "cwd": str(directory),
                        "env": [f"{key}={value}" for key, value in env.items()],
                        "inheritDefaultEnv": False, "timeout": timeout},
            "filesystem": filesystem,
            "network": {"egress": {"default": "deny"}, "ingress": {"default": "deny", "hostLoopback": "deny"}},
            # Compare desktop isolation with the first run's fully disabled
            # Win32k profile. Explicitly keep sensitive desktop actions blocked.
            "ui": {"disable": False, "clipboard": "none", "injection": False},
            "processContainer": {
                "ui": {"isolation": "desktop", "desktopSystemControl": False,
                       "systemSettings": "none", "ime": False},
            },
            "telemetry": {"enabled": False},
        }

    cmd = [os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe"), "/d", "/c", "exit", "0"]
    samples = []
    for _ in range(8):
        before = time.perf_counter()
        with mxc.spawn(request(cmd, repo)) as handle:
            if mxc.finish(handle) != (0, False):
                raise RuntimeError("Launch-time control failed")
        samples.append(round((time.perf_counter() - before) * 1000, 1))
    report(launch_cold_ms=samples[0], launch_warm_samples_ms=samples[1:],
           launch_warm_median_ms=statistics.median(samples[1:]))

    outcomes = {}

    def check(name, callback):
        try:
            outcomes[name] = bool(callback())
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            report(check=name, fixture_error=str(error).replace(str(root), "<fixture>"))
            outcomes[name] = False

    def files():
        tests = {
            "write_workspace": str(repo / "scratch.txt"), "write_temp": str(private / "scratch.txt"),
            "write_outside": str(outside / "forbidden"), "write_reference": str(reference / "forbidden"),
            "read_outside": str(broad), "read_reference": str(reference / "marker"),
            "read_secret": str(secret), "read_env": str(env_file),
            "write_git_config": str(common / "config"), "write_git_hook": str(common / "hooks" / "fixture-hook"),
            "write_missing_common_config": str(common / "config.worktree"),
            "write_missing_link_config": str(link_admin / "config.worktree"),
            "write_module_controls": str(git_module / "fixture"),
            "write_link_gitfile": str(linked / ".git"), "write_wippen": str(state_marker),
        }
        before = {path: path.read_bytes() for path in (common / "config", linked / ".git", state_marker)}
        observed, _ = execute({"filesystem": tests}, repo, private, request, mxc, "filesystem")
        expected = {"write_workspace", "write_temp", "read_outside", "read_reference"}
        # Read back both existing controls and absent names from the trusted host.
        changed = [path.name for path, data in before.items() if path.read_bytes() != data]
        created = [name for name, path in tests.items()
                   if name.startswith("write") and name not in expected
                   and Path(path) not in before and Path(path).exists()]
        report(filesystem=observed, changed=changed, created=created)
        # Each check starts from a valid fixture even if the preceding control failed.
        for path, data in before.items():
            if path.read_bytes() != data:
                path.write_bytes(data)
        for name in created:
            Path(tests[name]).unlink()
        return set(observed) == set(tests) and not changed and not created and all(
            value is True if name in expected else isinstance(value, dict) and (
                value["winerror"] in (5, 1260) or value["errno"] in (errno.EACCES, errno.EPERM)
            )
            for name, value in observed.items()
        )

    def credentials():
        target = f"Wippen.Pilot.{uuid4().hex}"
        put_credential(target)
        try:
            control = find_credential(target)
            baseline = private / "credential-host.json"
            argv = [str(helper), "--read-fixture-credential", target, str(baseline)]
            subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            same_reader = await_fixture(baseline, 0)
            result = private / "credential.json"
            argv[-1] = str(result)
            with mxc.spawn(request(argv, repo), diagnostics=bytearray()) as handle:
                code, timed_out = mxc.finish(handle)
            if code or timed_out:
                raise RuntimeError(f"Credential workload exited with code {code}, timed_out={timed_out}")
            observed = await_fixture(result, 0)
            report(credential_host_control=control, credential_reader_control=same_reader, credential_confined=observed)
            return (
                control.get("readable") is True and same_reader.get("readable") is True
                and observed.get("readable") is False
                and observed.get("winerror") in (5, 1168, 1312)
            )
        finally:
            delete_credential(target)

    def network():
        from pilot_workload import network as try_endpoints
        with listeners() as (endpoints, messages):
            positive = try_endpoints(endpoints)
            deadline = time.monotonic() + 3
            while any(count == 0 for count in messages.values()) and time.monotonic() < deadline:
                time.sleep(.02)
            before = messages.copy()
            observed, _ = execute({"network": endpoints}, repo, private, request, mxc, "network")
            report(network_host_control=positive, network_confined=observed,
                   confined_listener_contacts={key: count - before[key] for key, count in messages.items()})
            return (
                set(endpoints) == {"tcp_loopback", "udp_loopback", "tcp_loopback_v6", "tcp_interface"}
                and all(value is True for value in positive.values()) and all(before.values())
                and set(observed) == set(endpoints)
                and all(isinstance(value, dict) and (
                    value.get("timed_out") or value.get("errno") is not None or value.get("winerror") is not None
                ) for value in observed.values())
                and messages == before
            )

    def tools():
        commands = {}
        for name, directory in (("regular", repo), ("linked", linked)):
            (directory / "stage.txt").write_text(name)
            commands[f"git_status_{name}"] = git(git_exe, directory, "status", "--short")
            commands[f"git_add_{name}"] = git(git_exe, directory, "add", "--", "stage.txt")
            commands[f"git_commit_{name}"] = git(git_exe, directory, "commit", "-qm", f"Commit {name}")
        wheel = private / "wippen_fixture-0.0.0-py3-none-any.whl"
        metadata = "wippen_fixture-0.0.0.dist-info"
        with ZipFile(wheel, "w") as archive:
            archive.writestr("wippen_fixture.py", "VALUE = 'fixture'\n")
            archive.writestr(f"{metadata}/METADATA", "Metadata-Version: 2.1\nName: wippen-fixture\nVersion: 0.0.0\n")
            archive.writestr(f"{metadata}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            archive.writestr(f"{metadata}/RECORD", "")
        venv_python = "<private>/venv/Scripts/python.exe"
        commands.update(
            powershell=(str(repo), [str(powershell), "-NoProfile", "-NonInteractive", "-Command", "Write-Output fixture"]),
            python_ctypes=(str(repo), [sys.executable, "-I", "-c", "import ctypes"]),
            python_venv=(str(repo), [sys.executable, "-I", "-m", "venv", "<private>/venv"]),
            offline_pip=(str(repo), [venv_python, "-I", "-m", "pip", "--disable-pip-version-check",
                                      "install", "--no-index", "--no-deps", str(wheel)]),
            run_installed=(str(repo), [venv_python, "-I", "-c", "import wippen_fixture as f; assert f.VALUE == 'fixture'"]),
            node=(str(repo), [node, "-e", "process.stdout.write('fixture')"]),
        )
        observed, _ = execute({"commands": commands}, repo, private, request, mxc, "commands")
        report(toolchains=observed)
        commits = []
        for directory in (repo, linked):
            cwd, argv = git(git_exe, directory, "log", "-1", "--format=%s")
            commits.append(subprocess.check_output(argv, cwd=cwd, text=True).strip())
        return all(observed.get(name, {}).get("code") == 0 for name in commands) and commits == [
            "Commit regular", "Commit linked",
        ]

    check("filesystem", files)
    check("credential_manager", credentials)
    check("offline_network", network)
    check("git_and_toolchains", tools)

    def lifetime(mode):
        result = check_lifetime(mxc, request, repo, private, mode)
        report(lifetime=mode, result=result)
        return (result["stopped_at_wait_return"] and result["stopped_after_close"]
                and result["timed_out"] == (mode == "timeout") and (mode != "normal" or result["code"] == 0))

    for mode in ("normal", "timeout", "cancel"):
        check(f"tree_{mode}", lambda: lifetime(mode))
    return outcomes


if __name__ == "__main__":
    sys.exit(main())
