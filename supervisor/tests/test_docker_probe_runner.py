"""DockerProbeRunner restart policies for reboot tolerance (#146).

JIT workers are started with ``restart_policy: unless-stopped`` so a worker
container that dies (OOM, crash) — or the host rebooting under an
``unless-stopped`` daemon policy — comes back without supervisor
intervention. The policy is set in ``start_worker`` itself, so this pins it
at the docker-client boundary with a fake client (no live docker needed).
"""

from typing import Any

from supervisor.docker_manager import DockerProbeRunner


class _FakeContainers:
    def __init__(self):
        self.runs: list[dict] = []

    def get(self, name):
        # Nothing pre-existing: the start path must not depend on state.
        raise KeyError(name)

    def run(self, **kwargs):
        self.runs.append(kwargs)
        return object()


class _FakeDockerClient:
    def __init__(self):
        self.containers = _FakeContainers()


def _runner() -> Any:
    # Bypass __init__ (which needs the docker package + a live daemon); Any
    # keeps the fake client duck-typed against the docker SDK's types.
    runner = object.__new__(DockerProbeRunner)
    runner.client = _FakeDockerClient()
    return runner


def test_start_worker_uses_unless_stopped_restart_policy():
    runner = _runner()
    runner.start_worker(
        "audiobook-worker-prep",
        "audiobook-prep:dev",
        {"NODE_ID": "prep-1"},
        False,
        ["/var/lib/audiobook:/var/lib/audiobook"],
        [],
    )
    (kwargs,) = runner.client.containers.runs
    assert kwargs["restart_policy"] == {"Name": "unless-stopped"}
    # The rest of the start contract is unchanged.
    assert kwargs["name"] == "audiobook-worker-prep"
    assert kwargs["network_mode"] == "host"
    assert kwargs["detach"] is True


def test_start_worker_restart_policy_survives_extra_devices():
    # The policy is assigned before the gpu/devices branches, so extras must
    # not displace it; pin the plain path with extra_devices.
    runner = _runner()
    runner.start_worker(
        "audiobook-worker-tts",
        "audiobook-tts:dev",
        {},
        False,
        [],
        ["/dev/nvidia0:/dev/nvidia0"],
    )
    (kwargs,) = runner.client.containers.runs
    assert kwargs["restart_policy"] == {"Name": "unless-stopped"}
    assert kwargs["devices"] == ["/dev/nvidia0:/dev/nvidia0"]