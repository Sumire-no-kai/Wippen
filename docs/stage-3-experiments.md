# macOS command sandbox experiments

Measured on 2026-12-02 (Australia/Sydney) on arm64 macOS 27.2.1, build 26B131, with the system `/usr/bin/sandbox-exec`, Python 3.13.5 and ripgrep 15.2.0. Git came from the Command Line Tools path returned by `xcrun --find git`. The comparison uses the same upstream revision as [the stage 3 research](stage-3-research.md). These are experiments for the author's design review.

## Results

| Question | Observed in this run | Scope |
| --- | --- | --- |
| Which files could the process write? | `touch` created a file in the workspace and one in its private temporary directory. A writable sibling directory refused the same command with EPERM. | The policy grants persistent filesystem writes to those two roots. Git metadata inside the test workspace was deliberately included. There is also a data-write exception for the character device `/dev/null`. |
| Could the child read a decoy secret? | The unrestricted control printed a marker from the temporary home's synthetic `.ssh`. Under the policy, `cat` exited 1 with EPERM. | Both invocations used the same ordinary file and account. The experiment tested file contents. The profile broadly allows metadata, which can reveal information such as path existence. |
| Could a socket connect? | Two live IPv4 listeners accepted unrestricted TCP connections. The closed policy denied both with EPERM. Enabling one loopback port admitted only that listener. | This is a direct numeric TCP test. The closed profile grants no network operations. No internet destination, DNS resolver, IPv6 peer, UDP flow or Unix socket was contacted in this run. |
| Do developer commands still work? | Git initialized a disposable repository, showed status, staged a file, committed it and read the commit subject. A one-test Python suite passed. Ripgrep found its expected line. | No hooks, signing agent, external repository, real credential or network dependency was used. |
| What did launch cost? | Median wall time for 20 direct `true` launches was **2.899 ms**. Median for 20 launches through Seatbelt was **16.977 ms**. Difference of medians **14.078 ms**. | Alternating order, same process, environment, working directory and output redirection. Includes process startup and profile preparation. This is one host and run. |

### Why two early profiles failed

A hand-written deny-default profile initially caused `touch` to terminate with SIGABRT before it performed the write. The kernel reported `deny(1) file-read-data /` for that child, and the crash stack entered dyld's cache discovery. The installed `dyld-support.sb` explicitly grants a literal read of the root directory for the loader. Importing that host file allowed `touch` to start. Git then failed to open `/dev/null` for reading and writing. The final profile grants data writes to that exact character device. Both negative filesystem controls still failed after the changes. The system import is a private interface and belongs to the recorded OS build.

## Reproduce

Save the following profile as `closed.sb` and the Python block as `experiment.py` in the same directory. Run `python3 experiment.py closed.sb` on macOS with Command Line Tools and `rg` installed. The program creates a private temporary directory, builds a second profile by adding exactly one line to the first, and prints all commands, output and timing samples. The real home, project files and credential stores are outside the fixture. Children get an explicitly constructed environment. The network controls share two live listeners throughout.

```scheme
(version 1)
(deny default)
(allow process-fork)
(allow process-exec)
(allow sysctl-read)
(import "dyld-support.sb")
(allow file-read-metadata)
(allow file-read* file-map-executable
  (subpath "/System/Library") (subpath "/usr") (subpath "/bin")
  (subpath "/Library/Developer/CommandLineTools")
  (subpath "/Library/Frameworks/Python.framework")
  (literal (param "RG")) (subpath (param "LAB"))
  (literal "/dev/null") (literal "/dev/urandom"))
(deny file-read* (subpath (param "DECOY")))
(allow file-write* (subpath (param "WORK")) (subpath (param "TMP")))
(allow file-write-data (require-all (literal "/dev/null") (vnode-type CHARACTER-DEVICE)))
```

The entire difference in `one.sb` is the following rule. The harness substitutes the first listener's numeric port at runtime.

```scheme
(allow network-outbound (remote ip "localhost:PORT"))
```

```python
import os, shlex, shutil, socket, statistics, subprocess, sys, tempfile, time
from pathlib import Path
from contextlib import ExitStack

lab = Path(tempfile.mkdtemp(prefix="wippen-seatbelt-")).resolve()
work, temp, home, outside = (lab / s for s in ("work", "tmp", "home", "outside"))
for directory in (work, temp, home, outside): directory.mkdir(mode=0o700)
decoy = home / ".ssh"
decoy.mkdir()
(decoy / "marker").write_text("synthetic fixture\n")
rg = Path(shutil.which("rg")).resolve()
git = subprocess.check_output(["/usr/bin/xcrun", "--find", "git"], text=True).strip()
py = str(Path(sys.executable).resolve())
env = {"HOME":str(home), "TMPDIR":str(temp), "PATH":"/usr/bin:/bin",
       "LC_ALL":"C", "GIT_CONFIG_NOSYSTEM":"1", "GIT_CONFIG_GLOBAL":"/dev/null",
       "GIT_AUTHOR_NAME":"Fixture", "GIT_AUTHOR_EMAIL":"fixture@example.invalid",
       "GIT_COMMITTER_NAME":"Fixture", "GIT_COMMITTER_EMAIL":"fixture@example.invalid",
       "PYTHONNOUSERSITE":"1","PYTHONDONTWRITEBYTECODE":"1"}
base = Path(sys.argv[1]).read_text()
closed = lab / "closed.sb"; closed.write_text(base)
params = [f"-D{k}={v}" for k,v in
          {"RG":rg,"LAB":lab,"DECOY":decoy,"WORK":work,"TMP":temp}.items()]
def call(profile, argv, expect=0):
    cmd = (["/usr/bin/sandbox-exec", *params, "-f",str(profile)] if profile else []) + list(map(str,argv))
    proc = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True,timeout=15)
    print("$",shlex.join(cmd), "\nexit",proc.returncode, (proc.stdout+proc.stderr).strip(), flush=True)
    assert proc.returncode == expect if type(expect) is int else proc.returncode in expect
    return proc.stdout.strip()
def elapsed(argv):
    start = time.perf_counter_ns()
    subprocess.run(argv, env=env, cwd=work, check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    return (time.perf_counter_ns()-start)/1e6
print("lab",lab,"python",py,"git",git,"rg",rg,flush=True)
call(None,["/bin/cat",decoy/"marker"])
call(None,["/usr/bin/touch",outside/"control"])
for path in (work/"ok", temp/"ok"): call(closed,["/usr/bin/touch",path])
call(closed,["/usr/bin/touch",outside/"blocked"],1)
assert not (outside/"blocked").exists()
call(closed,["/bin/cat",decoy/"marker"],1)
call(closed,[git,"init","-q","-b","main"])
(work/"test_demo.py").write_text("import unittest\nclass TestDemo(unittest.TestCase):\n    def test_upper(self): self.assertEqual('note'.upper(), 'NOTE')\n")
call(closed,[git,"status","--short"])
call(closed,[git,"add","test_demo.py"])
call(closed,[git,"-c","commit.gpgsign=false","commit","-qm","Local fixture"])
call(closed,[git,"log","-1","--format=%s"])
call(closed,[py,"-m","unittest"])
call(closed,[rg,"-n","test_upper","test_demo.py"])
connect = "import socket,sys; s=socket.socket(); s.settimeout(1); print(s.connect_ex(('127.0.0.1',int(sys.argv[1]))))"
with ExitStack() as stack:
    ports = []
    for _ in range(2):
        server=stack.enter_context(socket.socket());server.bind(("127.0.0.1",0));server.listen(8)
        ports.append(server.getsockname()[1])
    one = lab / "one.sb"
    one.write_text(base + f'(allow network-outbound (remote ip "localhost:{ports[0]}"))\n')
    for profile, expected in ((None, ["0","0"]), (closed, ["1","1"]), (one, ["0","1"])):
        assert [call(profile,[py,"-c",connect,port]) for port in ports] == expected
a,b=[],[]
direct=["/usr/bin/true"]; confined=["/usr/bin/sandbox-exec",*params,"-f",str(closed),*direct]
for i in range(20):
    for dest,argv in ([(a,direct),(b,confined)] if i%2==0 else [(b,confined),(a,direct)]):
        dest.append(elapsed(argv))
print("direct ms",a,"\nconfined ms",b)
print("median ms",statistics.median(a),statistics.median(b),"difference ms",statistics.median(b)-statistics.median(a))
```

### Captured transcript

`$LAB` is the randomly generated private fixture directory and `$RG` is the resolved executable from `which rg`. In the transcript, `SB closed.sb CMD` and `SB one.sb CMD` expand to the exact `sandbox-exec` argument list created by `call` above. The integers from `connect_ex` are the socket result codes. Python itself exits zero after printing the code.

```text
lab $LAB python /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 git /Library/Developer/CommandLineTools/usr/bin/git rg $RG
$ /bin/cat $LAB/home/.ssh/marker
exit 0 synthetic fixture
$ /usr/bin/touch $LAB/outside/control
exit 0
$ SB closed.sb /usr/bin/touch $LAB/work/ok
exit 0
$ SB closed.sb /usr/bin/touch $LAB/tmp/ok
exit 0
$ SB closed.sb /usr/bin/touch $LAB/outside/blocked
exit 1 touch: $LAB/outside/blocked: Operation not permitted
$ SB closed.sb /bin/cat $LAB/home/.ssh/marker
exit 1 cat: $LAB/home/.ssh/marker: Operation not permitted
$ SB closed.sb /Library/Developer/CommandLineTools/usr/bin/git init -q -b main
exit 0
$ SB closed.sb /Library/Developer/CommandLineTools/usr/bin/git status --short
exit 0 ?? ok
?? test_demo.py
$ SB closed.sb /Library/Developer/CommandLineTools/usr/bin/git add test_demo.py
exit 0
$ SB closed.sb /Library/Developer/CommandLineTools/usr/bin/git -c commit.gpgsign=false commit -qm 'Local fixture'
exit 0
$ SB closed.sb /Library/Developer/CommandLineTools/usr/bin/git log -1 --format=%s
exit 0 Local fixture
$ SB closed.sb /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -m unittest
exit 0 .
----------------------------------------------------------------------
Ran 1 test in 0.000s

OK
$ SB closed.sb $RG -n test_upper test_demo.py
exit 0 3:    def test_upper(self): self.assertEqual('note'.upper(), 'NOTE')
$ /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -c 'import socket,sys; s=socket.socket(); s.settimeout(1); print(s.connect_ex(('"'"'127.0.0.1'"'"',int(sys.argv[1]))))' 49395
exit 0 0
$ /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -c 'import socket,sys; s=socket.socket(); s.settimeout(1); print(s.connect_ex(('"'"'127.0.0.1'"'"',int(sys.argv[1]))))' 49396
exit 0 0
$ SB closed.sb /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -c 'import socket,sys; s=socket.socket(); s.settimeout(1); print(s.connect_ex(('"'"'127.0.0.1'"'"',int(sys.argv[1]))))' 49395
exit 0 1
$ SB closed.sb /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -c 'import socket,sys; s=socket.socket(); s.settimeout(1); print(s.connect_ex(('"'"'127.0.0.1'"'"',int(sys.argv[1]))))' 49396
exit 0 1
$ SB one.sb /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -c 'import socket,sys; s=socket.socket(); s.settimeout(1); print(s.connect_ex(('"'"'127.0.0.1'"'"',int(sys.argv[1]))))' 49395
exit 0 0
$ SB one.sb /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -c 'import socket,sys; s=socket.socket(); s.settimeout(1); print(s.connect_ex(('"'"'127.0.0.1'"'"',int(sys.argv[1]))))' 49396
exit 0 1
direct ms [3.430875, 3.212084, 2.316041, 2.735792, 2.008708, 2.401167, 2.13025, 4.521417, 5.102875, 2.493959, 2.892375, 3.275167, 2.593875, 3.005917, 5.129084, 2.681208, 2.905666, 2.990583, 2.882667, 3.358125]
confined ms [15.063959, 12.9655, 17.452042, 16.169958, 13.91975, 13.997833, 12.872083, 16.407583, 19.262542, 17.264791, 17.146625, 16.614125, 17.900458, 18.14, 18.880292, 20.034875, 23.866625, 20.729834, 14.984, 16.808209]
median ms 2.8990205 16.977417000000003 difference ms 14.078396500000004
```

## Comparison with the pinned upstream policy

- **Filesystem.** The upstream generator assembles separate read, write, network and platform sections from resolved permissions. It carries protected metadata and ancestor restrictions, and protects a private daemon socket. The experiment used two writable directories and a single synthetic read exclusion. Its successful Git commit depends on allowing writes to the test repository's Git database. A policy that protects all of that database has different Git behavior. [Filesystem rule generation](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/sandboxing/src/seatbelt.rs#L428-L537) · [Policy assembly](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/sandboxing/src/seatbelt.rs#L925-L978)
- **Network.** Upstream builds one rule per managed proxy port and handles local binding and Unix sockets separately. The experiment uses the same endpoint rule shape with a listener that only accepts a TCP connection. **Inference:** observing a connection to an IP and port does not identify the requested HTTP hostname. Multiple hosts can share an IP. Hostname policy needs a layer that can inspect and enforce the destination, with direct traffic confined to that layer. The experiment did not test a proxy or establish domain enforcement. [Network rule generation](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/sandboxing/src/seatbelt.rs#L273-L311) · [Proxy domain configuration](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/network-proxy/src/config.rs#L39-L73)
- **Runtime surface.** Upstream has explicit process, signal, syscall and system-service allowances. This experiment used the host loader import, broad sysctl and metadata reads, narrow toolchain data roots and no model client in the child. It measures the listed commands only. Selecting production defaults for Git, subprocesses, network, error handling and platform support remains an author decision. [Upstream base policy](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/sandboxing/src/seatbelt_base_policy.sbpl) · [Platform selection](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/sandboxing/src/manager.rs#L45-L56)
