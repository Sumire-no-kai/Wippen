# Container-trusted startup

The one-shot CLI selects this mode with `--container-trusted` or process
environment `WIPPEN_CONTAINER_TRUSTED=1`. The runtime marker is checked before
Wippen reads any configuration or runs any tools. In this mode Wippen does not
load an editable checkout's `.env`, so keys and endpoints come from the
process environment. Authorization stays in the live registry. Audit records
never confer authorization when read back.

Wippen's tool admission still applies its schema, hard path boundaries,
permission mode, deny rules, and pre-tool vetoes. Container-trusted approval
only settles a request for consent. The verified container must provide
isolation for shell commands and stdio tools running at the agent's OS
privilege. Kernel enforcement normally provided by Wippen's shell sandbox
and destination mediation normally provided by its broker are outside this
mode. Use an isolated benchmark container with no host credentials or broad
host mounts. The provider key stays in Wippen's own process environment.
Shell commands do not inherit variables ending in `API_KEY` or `API_TOKEN`,
but without Wippen's sandbox a command running as the same user can read the
key from `/proc`.

## Runtime evidence

Wippen checks Linux only. Each accepted file must be regular, root-owned and
writable only by its owner. A symlink, generic container environment variable,
cgroup spelling or cloud provider name cannot enable approval. Marker evidence
does not attest to mount layout or host isolation.

| Harbor environment | Signal and startup result | Source |
| --- | --- | --- |
| `docker` (Linux) | `/.dockerenv` allows startup. Windows containers are refused. | [Harbor Docker](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/environments/docker/docker.py), [Moby init layer](https://github.com/moby/moby/blob/v28.5.2/daemon/initlayer/setup_unix.go#L17-L54) |
| `podman` | `/run/.containerenv` allows startup. A mount over `/run` can hide it. | [Harbor Podman](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/environments/podman.py), [Podman run, checked 2026-12-07](https://docs.podman.io/en/v5.8.3/markdown/podman-run.1.html) |
| `ec2`, `kata` | Their Docker-backed task can start when it exposes the Docker marker. Harbor runtime probes are pending. | [Harbor EC2](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/environments/ec2.py#L377-L380), [Harbor Kata](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/environments/kata.py#L1-L8), [Moby init layer](https://github.com/moby/moby/blob/v28.5.2/daemon/initlayer/setup_unix.go#L17-L54) |
| `ack`, `aca-sandbox`, `apple-container`, `beam`, `blaxel`, `boxd`, `cua-cloud`, `cwsandbox`, `daytona`, `e2b`, `gke`, `hf-sandbox`, `hyperbrowser`, `islo`, `kernel`, `langsmith`, `modal`, `mosaic`, `novita`, `opensandbox`, `openshift`, `prime`, `runloop`, `runta`, `sail`, `sbx`, `singularity`, `skypilot`, `smol`, `snowflake`, `superserve`, `tensorlake`, `use-computer`, `vercel` | No verified runtime-specific marker. Refuse startup if neither accepted Linux marker is present. | [Harbor v0.28.0 environment enum](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/models/environment_type.py) and [runtime implementations](https://github.com/harbor-framework/harbor/tree/v0.28.0/src/harbor/environments) |

An offline probe exercises the exact startup gate without loading a provider.
Its stderr and session JSONL identify the detected marker.

```sh
wippen --container-trusted --fake --log-dir /tmp/wippen-container-probe "Probe the runtime."
```
