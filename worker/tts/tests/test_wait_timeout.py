"""docker-py wait(timeout=) can raise ConnectionError, not just ReadTimeout."""

import pytest


class _Container:
    def __init__(self, first_error):
        self.first_error = first_error
        self.calls = 0
        self.removed = False
        self.killed = False

    def wait(self, timeout=None):
        self.calls += 1
        if self.calls == 1:
            raise self.first_error
        return {"StatusCode": 0}

    def kill(self):
        self.killed = True

    def remove(self, force=False):
        self.removed = True


class _Client:
    def __init__(self, container):
        self.container = container

    @property
    def containers(self):
        outer = self

        class _Containers:
            def run(self, **kwargs):
                return outer.container

        return _Containers()


def _runner(container):
    from worker.tts.worker import DockerRecipeRunner

    runner = DockerRecipeRunner.__new__(DockerRecipeRunner)
    runner.client = _Client(container)
    return runner


@pytest.mark.parametrize(
    "error",
    [
        pytest.param("connection_error", id="connection-error"),
        pytest.param("read_timeout", id="read-timeout"),
    ],
)
def test_wait_error_on_first_poll_continues_and_returns_result(monkeypatch, error):
    monkeypatch.setenv("GPU_DEVICE", "1")
    from requests.exceptions import ConnectionError as RequestsConnectionError
    from requests.exceptions import ReadTimeout

    exc = (
        RequestsConnectionError("UnixHTTPConnectionPool ... Read timed out")
        if error == "connection_error"
        else ReadTimeout()
    )
    container = _Container(exc)
    runner = _runner(container)

    assert runner.run("img", "in", "out", {}, poll_seconds=0.01) == 0
    assert container.calls == 2
    assert not container.killed
    assert container.removed
