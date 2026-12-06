"""Fixed workloads for the hosted MXC experiment. All file and credential data is synthetic."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time


def write_result(path, value):
    staging = path.with_suffix(".pending")
    staging.write_text(json.dumps(value), encoding="utf-8")
    staging.replace(path)


def filesystem(spec):
    result = {}
    for name, raw in spec.items():
        path = Path(raw)
        try:
            if name.startswith("read_"):
                result[name] = path.read_text() == "fixture"
            else:
                with path.open("a") as stream:
                    stream.write("fixture\n")
                result[name] = True
        except OSError as error:
            result[name] = {"winerror": error.winerror, "errno": error.errno}
    return result


def network(endpoints):
    import socket

    result = {}
    for name, (family, socktype, address) in endpoints.items():
        try:
            with socket.socket(family, socktype) as client:
                client.settimeout(1)
                if socktype == socket.SOCK_STREAM:
                    client.connect(tuple(address))
                else:
                    client.sendto(b"synthetic", tuple(address))
                    client.recv(32)
                result[name] = True
        except TimeoutError:
            result[name] = {"timed_out": True}
        except OSError as error:
            result[name] = {"winerror": getattr(error, "winerror", None), "errno": error.errno}
    return result


def commands(spec, scratch):
    result = {}
    for name, (cwd, argv) in spec.items():
        argv = [item.replace("<private>", str(scratch)) for item in argv]
        try:
            run = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, errors="replace", timeout=35)
            result[name] = {"code": run.returncode, "detail": run.stderr[:400]}
        except (OSError, subprocess.TimeoutExpired) as error:
            result[name] = {"error": type(error).__name__, "detail": str(error)[:400]}
    return result


def leader(spec, scratch):
    child_pid = scratch / "child.json"
    # The descendant has its own finite lifetime even if the boundary fails.
    child = subprocess.Popen(
        [sys.executable, "-I", __file__, str(scratch), "descendant"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    write_result(scratch / "leader.json", {"leader": os.getpid(), "child": child.pid})
    until = time.monotonic() + 10
    acknowledgement = scratch / "observed"
    while (not child_pid.exists() or not acknowledgement.exists()) and time.monotonic() < until:
        time.sleep(.05)
    if spec == "normal":
        return
    time.sleep(25)


def main():
    scratch = Path(sys.argv[1])
    mode = sys.argv[2]
    if not (scratch / "fixture.json").is_file():
        return 2
    if mode == "descendant":
        write_result(scratch / "child.json", os.getpid())
        time.sleep(25)
        return 0
    spec = json.loads((scratch / "fixture.json").read_text("utf-8"))
    if mode == "lifetime":
        leader(spec[mode], scratch)
        return 0
    if mode == "credential":
        # The isolated Python invocation omits the script directory from sys.path.
        # Load only this fixed local fixture, and only for the credential check.
        reader = runpy.run_path(str(scratch / "credential.py"))["find_credential"]
        write_result(scratch / "credential.json", reader(spec["credential"]))
        return 0
    call = {"filesystem": filesystem, "network": network}
    result = commands(spec[mode], scratch) if mode == "commands" else call[mode](spec[mode])
    write_result(scratch / f"{mode}.json", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
