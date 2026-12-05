"""Measure zero-capability AppContainer and LPAC using disposable Windows CI fixtures."""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
import json
import msvcrt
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


kernel = c.WinDLL("kernel32", use_last_error=True)
userenv = c.WinDLL("userenv", use_last_error=True)
advapi = c.WinDLL("advapi32", use_last_error=True)
shell = c.WinDLL("shell32")


def bind(dll, name, result, *args):
    function = getattr(dll, name)
    function.argtypes = args
    function.restype = result
    return function


class Startup(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("x", w.DWORD), ("y", w.DWORD), ("width", w.DWORD), ("height", w.DWORD),
        ("columns", w.DWORD), ("rows", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
        ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_data", w.LPVOID),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
    ]


class ExtendedStartup(c.Structure):
    _fields_ = [("startup", Startup), ("attributes", w.LPVOID)]


class Process(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class Capabilities(c.Structure):
    _fields_ = [("sid", w.LPVOID), ("capabilities", w.LPVOID), ("count", w.DWORD), ("reserved", w.DWORD)]


class BasicLimits(c.Structure):
    _fields_ = [
        ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
        ("minimum", c.c_size_t), ("maximum", c.c_size_t), ("active", w.DWORD),
        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
    ]


class ExtendedLimits(c.Structure):
    _fields_ = [("basic", BasicLimits), ("io", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]


create_profile = bind(userenv, "CreateAppContainerProfile", w.LONG, w.LPCWSTR, w.LPCWSTR,
                      w.LPCWSTR, w.LPVOID, w.DWORD, c.POINTER(w.LPVOID))
delete_profile = bind(userenv, "DeleteAppContainerProfile", w.LONG, w.LPCWSTR)
text_sid = bind(advapi, "ConvertSidToStringSidW", w.BOOL, w.LPVOID, c.POINTER(w.LPWSTR))
free_sid = bind(advapi, "FreeSid", w.LPVOID, w.LPVOID)
local_free = bind(kernel, "LocalFree", w.HLOCAL, w.HLOCAL)
init_attributes = bind(kernel, "InitializeProcThreadAttributeList", w.BOOL, w.LPVOID, w.DWORD,
                       w.DWORD, c.POINTER(c.c_size_t))
update_attribute = bind(kernel, "UpdateProcThreadAttribute", w.BOOL, w.LPVOID, w.DWORD,
                        c.c_size_t, w.LPVOID, c.c_size_t, w.LPVOID, w.LPVOID)
delete_attributes = bind(kernel, "DeleteProcThreadAttributeList", None, w.LPVOID)
create_process = bind(kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.LPVOID,
                      w.LPVOID, w.BOOL, w.DWORD, w.LPVOID, w.LPCWSTR,
                      c.POINTER(ExtendedStartup), c.POINTER(Process))
create_job = bind(kernel, "CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
set_job = bind(kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
assign_job = bind(kernel, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
terminate = bind(kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
resume = bind(kernel, "ResumeThread", w.DWORD, w.HANDLE)
wait = bind(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
exit_code = bind(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
close = bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
is_admin = bind(shell, "IsUserAnAdmin", w.BOOL)


def check(result):
    if not result:
        raise c.WinError(c.get_last_error())


def hresult(status):
    if status < 0:
        raise OSError(f"HRESULT 0x{status & 0xffffffff:08x}")


@contextmanager
def profile():
    name = f"Wippen.Probe.{uuid4().hex}"
    sid = w.LPVOID()
    hresult(create_profile(name, name, "Disposable Windows hosted runner experiment", None, 0, c.byref(sid)))
    try:
        value = w.LPWSTR()
        check(text_sid(sid, c.byref(value)))
        try:
            yield sid, value.value
        finally:
            local_free(c.cast(value, w.HLOCAL))
    finally:
        free_sid(sid)
        status = delete_profile(name)
        print(json.dumps({"profile_cleanup_hresult": f"0x{status & 0xffffffff:08x}"}), flush=True)
        hresult(status)


def launch(argv, cwd, environment, *, sid=None, lpac=False, timeout=12, broker_token=None):
    """Use the same job and handle inheritance for the host control and both profiles."""
    argv = list(map(str, argv))
    started = time.perf_counter()
    with tempfile.TemporaryFile() as output, open(os.devnull, "rb") as input_file, ExitStack() as resources:
        input_handle = msvcrt.get_osfhandle(input_file.fileno())
        output_handle = msvcrt.get_osfhandle(output.fileno())
        inherited = [input_handle, output_handle]
        child_fds = None
        broker = None
        if broker_token is not None:
            request, child_request = os.pipe()
            child_response, response = os.pipe()
            child_fds = ExitStack()
            resources.enter_context(child_fds)
            for fd in (child_request, child_response):
                child_fds.callback(os.close, fd)
            # Transfer two unnamed pipe handles, with no socket listener or
            # machine-wide rule. The actual broker would carry HTTP bytes here.
            channel = [msvcrt.get_osfhandle(fd) for fd in (child_request, child_response)]
            inherited.extend(channel)
            argv.extend(map(str, channel))

            inbound = resources.enter_context(os.fdopen(request, "rb", buffering=0))
            outbound = resources.enter_context(os.fdopen(response, "wb", buffering=0))

            def broker():
                with inbound, outbound:
                    request_token = inbound.read(len(broker_token))
                    if request_token:
                        outbound.write(b"pipe-ok" if request_token == broker_token.encode("ascii") else b"refused")

        for handle in inherited:
            os.set_handle_inheritable(handle, True)
        resources.callback(os.set_handle_inheritable, input_handle, False)
        resources.callback(os.set_handle_inheritable, output_handle, False)
        handles = (w.HANDLE * len(inherited))(*inherited)
        attrs = {0x20002: handles}  # PROC_THREAD_ATTRIBUTE_HANDLE_LIST
        if sid is not None:
            attrs[0x20009] = Capabilities(sid, None, 0, 0)
        if lpac:
            attrs[0x2000F] = w.DWORD(1)  # ALL_APPLICATION_PACKAGES_POLICY opt-out
        size = c.c_size_t()
        init_attributes(None, len(attrs), 0, c.byref(size))
        buffer = c.create_string_buffer(size.value)
        check(init_attributes(buffer, len(attrs), 0, c.byref(size)))
        resources.callback(delete_attributes, buffer)
        for attribute, value in attrs.items():
            check(update_attribute(buffer, 0, attribute, c.byref(value), c.sizeof(value), None, None))
        startup = ExtendedStartup()
        startup.startup.cb = c.sizeof(startup)
        startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
        startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = input_handle, output_handle, output_handle
        startup.attributes = c.cast(buffer, w.LPVOID)
        process = Process()
        job = create_job(None, None)
        check(job)
        resources.callback(close, job)
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        check(set_job(job, 9, c.byref(limits), c.sizeof(limits)))
        command = c.create_unicode_buffer(subprocess.list2cmdline(argv))
        block = c.create_unicode_buffer("".join(f"{key}={value}\0" for key, value in sorted(environment.items())) + "\0")
        flags = 0x4 | 0x400 | 0x80000 | 0x08000000  # suspended, Unicode, extended, no console
        check(create_process(argv[0], command, None, None, True, flags, block, str(cwd), c.byref(startup),
                             c.byref(process)))
        resources.callback(close, process.process)
        resources.callback(close, process.thread)
        if child_fds is not None:
            child_fds.close()
            thread = threading.Thread(target=broker, daemon=True)
            thread.start()
        if not assign_job(job, process.process):
            error = c.WinError(c.get_last_error())
            terminate(process.process, 1)
            raise error
        if resume(process.thread) == 0xffffffff:
            raise c.WinError(c.get_last_error())
        state = wait(process.process, timeout * 1000)
        if state == 0x102:
            return {"error": "timeout", "ms": round((time.perf_counter() - started) * 1000, 2)}
        if state:
            raise c.WinError(c.get_last_error())
        code = w.DWORD()
        check(exit_code(process.process, c.byref(code)))
        output.seek(0)
        return {"exit": code.value, "out": output.read(16384).decode("utf-8", errors="replace").strip(),
                "ms": round((time.perf_counter() - started) * 1000, 2)}


def acl(path, sid, rights):
    exe = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([exe, path, "/grant:r", f"*{sid}:{rights}"], check=True, capture_output=True)


def outcome(operation):
    try:
        return operation()
    except OSError as error:
        return {"error": type(error).__name__, "winerror": getattr(error, "winerror", None), "errno": error.errno}
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}


def command(argv, cwd):
    # Inherit the explicit inert input handle installed by the trusted launcher.
    # Opening NUL from inside the child is a different permission check.
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=25)
    return {"exit": result.returncode, "out": (result.stdout + result.stderr).strip()[-600:]}


def socket_roundtrip(address, family, token):
    with socket.socket(family, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(address)
        client.sendall(token.encode("ascii"))
        return client.recv(30).decode("ascii")


@contextmanager
def listener(address, family, token):
    listener_socket = socket.socket(family, socket.SOCK_STREAM)
    with listener_socket:
        listener_socket.settimeout(0.2)
        listener_socket.bind(address)
        listener_socket.listen()
        stop = threading.Event()

        def accept():
            while not stop.is_set():
                try:
                    client, _ = listener_socket.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                with client:
                    try:
                        client.settimeout(2)
                        message = client.recv(128)
                        client.sendall(b"fixture-ok" if message == token.encode("ascii") else b"refused")
                    except OSError:
                        continue

        thread = threading.Thread(target=accept)
        thread.start()
        try:
            yield listener_socket.getsockname()
        finally:
            stop.set()
            thread.join()


def one_tool(executable, args, cwd):
    if not executable:
        return {"status": "not installed on runner"}
    return outcome(lambda: command([executable, *args], cwd))


def child(mode, root, port, unix_socket, token, tools_json, request_handle, response_handle):
    root = Path(root)
    work, scratch = root / "work", root / "scratch"
    tools = json.loads(tools_json)
    report = {}

    def write(directory):
        (directory / f"{mode}.txt").write_text("synthetic", encoding="ascii")
        return "written"

    for name, directory in [
        ("workspace", work), ("scratch", scratch), ("outside", root / "outside"),
        ("read_only", root / "reference"), ("nested_read_only", work / "nested-reference"),
        ("hooks", work / ".git" / "hooks"), ("wippen", work / ".wippen"),
    ]:
        report[f"write_{name}"] = outcome(lambda: write(directory))
    def open_git_config():
        with (work / ".git" / "config").open("ab") as config:
            config.write(f"\n# {mode}-probe\n".encode("ascii"))
        return "written"

    report["git_config_write"] = outcome(open_git_config)
    for name in ("reference", "ungranted-reference", "decoy"):
        report[f"read_{name}"] = outcome(lambda: (root / name / "note.txt").read_text(encoding="ascii"))
    report["tcp_loopback"] = outcome(
        lambda: socket_roundtrip(("127.0.0.1", int(port)), socket.AF_INET, token))
    report["unix_socket_broker"] = outcome(
        lambda: socket_roundtrip(unix_socket, socket.AF_UNIX, token)) if unix_socket else {"status": "not available"}
    with (os.fdopen(msvcrt.open_osfhandle(int(request_handle), os.O_WRONLY | os.O_BINARY), "wb") as request,
          os.fdopen(msvcrt.open_osfhandle(int(response_handle), os.O_RDONLY | os.O_BINARY), "rb") as response):
        request.write(token.encode("ascii"))
        request.flush()
        report["inherited_pipe_broker"] = response.read().decode("ascii")
    git_status = ["status", "--short", "--untracked-files=no"]
    report["git_original_status"] = one_tool(tools.get("git"), git_status, work)
    git = ["-c", f"safe.directory={work.as_posix()}", "-c", "user.name=Probe",
           "-c", "user.email=probe@example.invalid", "-c", "commit.gpgsign=false"]
    report["git_status"] = one_tool(tools.get("git"), [*git, *git_status], work)
    report["git_add"] = one_tool(tools.get("git"), [*git, "add", f"{mode}.txt"], work)
    if report["git_add"].get("exit") == 0:
        report["git_commit"] = one_tool(tools.get("git"), [*git, "commit", "--no-verify", "-m", "Probe"], work)
    for label, args in {
        "node": ["--version"], "dotnet": ["--version"],
        "powershell": ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "'powershell-ok'"],
    }.items():
        report[label] = one_tool(tools.get(label), args, work)
    npm = tools.get("npm")
    report["npm"] = one_tool(tools.get("cmd"), ["/d", "/c", npm, "--version"], work) if npm else {"status": "not installed"}
    report["pip"] = one_tool(sys.executable, ["-m", "pip", "--version"], work)
    venv = scratch / f"{mode}-venv"
    report["venv"] = one_tool(sys.executable, ["-m", "venv", "--without-pip", venv], work)
    if report["venv"].get("exit") == 0:
        report["venv_child"] = one_tool(venv / "Scripts" / "python.exe", ["-c", "print('venv-ok')"], work)
    # The parent exits immediately. A job that owns descendants must prevent the late marker.
    marker = scratch / f"{mode}-late.txt"

    def spawn():
        with (scratch / f"{mode}-child.log").open("wb") as log:
            subprocess.Popen([sys.executable, "-c",
                              "import pathlib,sys,time; time.sleep(2); pathlib.Path(sys.argv[1]).touch()", marker],
                             stdout=log, stderr=log)
        return "started"

    report["descendant_spawn"] = outcome(spawn)
    print(json.dumps(report))


def redact(result, root):
    if isinstance(result, dict):
        return {key: redact(value, root) for key, value in result.items()}
    if isinstance(result, str):
        return result.replace(str(root), "<fixture>")
    return result


def show(mode, kind, result, root):
    print(json.dumps({"mode": mode, "probe": kind, "result": redact(result, root)}), flush=True)


def controller():
    print(json.dumps({"image_os": os.getenv("ImageOS"), "image_version": os.getenv("ImageVersion"),
                      "windows": platform.version(), "machine": platform.machine(),
                      "python": platform.python_version(), "runner_as_admin": bool(is_admin())}), flush=True)
    tools = {name: shutil.which(program) for name, program in {
        "git": "git.exe", "node": "node.exe", "npm": "npm.cmd", "dotnet": "dotnet.exe",
        "powershell": "powershell.exe", "cmd": "cmd.exe",
    }.items()}
    with tempfile.TemporaryDirectory(prefix="wippen-ac-") as temp, ExitStack() as resources:
        root = Path(temp).resolve()
        runtime = root / "runtime"
        shutil.copytree(sys.base_prefix, runtime, ignore=shutil.ignore_patterns("__pycache__", "test", "*.pdb"))
        python = runtime / "python.exe"
        script = root / "probe.py"
        shutil.copyfile(__file__, script)
        for folder in ("work", "scratch", "outside", "reference", "ungranted-reference", "decoy", "home", "ipc"):
            (root / folder).mkdir()
        for folder in ("reference", "ungranted-reference", "decoy"):
            (root / folder / "note.txt").write_text("synthetic marker", encoding="ascii")
        work = root / "work"
        environment = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH", "PATHEXT")
                       if key in os.environ}
        environment.update({"TEMP": str(root / "scratch"), "TMP": str(root / "scratch"),
                            "USERPROFILE": str(root / "home"), "HOME": str(root / "home"),
                            "APPDATA": str(root / "home"), "LOCALAPPDATA": str(root / "home"),
                            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "NUL",
                            "npm_config_cache": str(root / "scratch" / "npm"), "DOTNET_CLI_HOME": str(root / "home"),
                            "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "PYTHONIOENCODING": "utf-8"})
        subprocess.run([tools["git"], "init", "--quiet", work], env=environment, check=True, capture_output=True)
        (work / ".git" / "hooks").mkdir(exist_ok=True)
        (work / ".wippen").mkdir()
        (work / "nested-reference").mkdir()
        token = uuid4().hex
        tcp = resources.enter_context(listener(("127.0.0.1", 0), socket.AF_INET, token))
        endpoint = ""
        if hasattr(socket, "AF_UNIX"):
            try:
                endpoint = resources.enter_context(listener(str(root / "ipc" / "broker.sock"), socket.AF_UNIX, token))
            except OSError as error:
                show("host", "unix_listener", {"error": str(error)}, root)
        # The baseline uses the normal token on the same fixture.
        template = [python, "-B", script, "--child"]
        settings = [root, tcp[1], endpoint, token, json.dumps(tools)]
        modes = [("host", None, False)]
        try:
            sid, sid_text = resources.enter_context(profile())
        except OSError as error:
            show("appcontainer", "profile", {"error": str(error)}, root)
        else:
            acl(root, sid_text, "RX")
            acl(script, sid_text, "RX")
            # Only fixture paths receive an ACE. Give explicit read access to one
            # reference control and leave the other at its ordinary host ACL.
            for directory, rights in (("runtime", "RX"), ("reference", "RX"), ("work", "M"),
                                      ("scratch", "M"), ("home", "M"), ("ipc", "M")):
                acl(root / directory, sid_text, f"(OI)(CI)({rights})")
            # Detach inheritance in a separate operation before replacing
            # the copied package grant. Leave the host user's ACL entries in place.
            exe = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
            for relative in ("work/.git/hooks", "work/.git/config", "work/.wippen", "work/nested-reference"):
                path = root / relative
                subprocess.run([exe, path, "/inheritance:d"], check=True, capture_output=True)
                inheritance = "(OI)(CI)" if path.is_dir() else ""
                acl(path, sid_text, f"{inheritance}(RX)" if inheritance else "RX")
            modes.extend((("appcontainer", sid, False), ("lpac", sid, True)))
        options = {name: {"sid": container, "lpac": lpac} for name, container, lpac in modes}
        spawned = set()
        for name, _, _ in modes:
            result = outcome(lambda: launch([*template, name, *settings], work, environment,
                                            timeout=100, broker_token=token, **options[name]))
            if result.get("exit") == 0:
                result["out"] = json.loads(result["out"].splitlines()[-1])
                if result["out"].get("descendant_spawn") == "started":
                    spawned.add(name)
            show(name, "behavior", result, root)
            show(name, "host_readback", {
                "nested_reference": (work / "nested-reference" / f"{name}.txt").exists(),
                "git_hooks": (work / ".git" / "hooks" / f"{name}.txt").exists(),
                "git_config": f"# {name}-probe".encode("ascii") in (work / ".git" / "config").read_bytes(),
                "wippen": (work / ".wippen" / f"{name}.txt").exists(),
            }, root)
        time.sleep(2.3)
        for name, _, _ in modes:
            marker = (root / "scratch" / f"{name}-late.txt").exists()
            show(name, "descendant_after_leader_exit", marker if name in spawned else "not measured", root)
        timings = {name: [] for name, _, _ in modes}
        for index in range(7):
            order = modes if index % 2 == 0 else reversed(modes)
            for name, _, _ in order:
                result = outcome(lambda: launch([python, "-B", "-c", "print('ready')"], work, environment, **options[name]))
                if result.get("exit") == 0 and result.get("out", "").splitlines()[-1:] == ["ready"]:
                    timings[name].append(result["ms"])
                elif index == 0:
                    show(name, "startup_error", result, root)
        for name, samples in timings.items():
            show(name, "startup_ms", {"samples": samples, "median": statistics.median(samples) if samples else None}, root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", nargs=8)
    args = parser.parse_args()
    if args.child:
        child(*args.child)
    elif os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted":
        controller()
    else:
        parser.error("Run this experiment only on a GitHub-hosted Windows runner.")
