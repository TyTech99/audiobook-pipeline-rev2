from __future__ import annotations

import logging
import time

import httpx

from supervisor.config import hours_active
from supervisor.coordinator_client import CoordinatorClient, IdentityMismatch
from supervisor.docker_manager import DockerManager
from supervisor.hardware import detect_hardware

logger = logging.getLogger("supervisor.loop")


class CoordinatorUnreachable(RuntimeError):
    """The coordinator stayed unreachable past a bounded window (#192)."""


def _transient(exc: Exception) -> bool:
    """Is this error worth retrying, or a real misconfiguration?

    #192: a coordinator restart shows up as a transport error (ConnectError,
    # ReadTimeout) or a 5xx while it comes back. A 4xx is the coordinator
    # answering — a revoked key, a decommissioned node, a bad payload — and
    # retrying it only hides the problem.
    """
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code in (408, 429)
    return False


def _backoff(settings):
    """Yield 2s, 4s, 8s … capped at retry_max_seconds."""
    delay = max(1, settings.retry_initial_seconds)
    cap = max(delay, settings.retry_max_seconds)
    while True:
        yield delay
        delay = min(delay * 2, cap)


def register_with_retry(client: CoordinatorClient, hardware: dict, sleep, stop,
                        pause=None, clock=time.monotonic) -> bool:
    """Register, retrying transient coordinator errors with bounded backoff.

    #192: a transient ReadTimeout during a coordinator restart used to exit the
    process and take the worker host offline. Retries stop once
    ``startup_retry_seconds`` has elapsed, at which point the caller lets the
    process exit and systemd's Restart=always takes over.

    Returns True when registered, False when stop() was requested while
    waiting.
    """
    pause = pause or time.sleep
    settings = client.settings
    window = settings.startup_retry_seconds
    delays = _backoff(settings)
    started = clock()
    attempt = 0
    while True:
        attempt += 1
        try:
            client.check_identity()
            client.register(hardware)
            if attempt > 1:
                logger.info("Registered with coordinator on attempt %d", attempt)
            return True
        except IdentityMismatch:
            raise
        except Exception as exc:  # noqa: BLE001 - classified by _transient
            if not _transient(exc):
                logger.error("Registration failed and will not be retried: %s", exc)
                raise
            elapsed = clock() - started
            if elapsed >= window:
                raise CoordinatorUnreachable(
                    f"coordinator still unreachable after {attempt} registration "
                    f"attempts over {elapsed:.0f}s (window {window}s): {exc}"
                ) from exc
            delay = next(delays)
            logger.warning(
                "Registration attempt %d failed (%s: %s); retrying in %ss",
                attempt, type(exc).__name__, exc, delay,
            )
            pause(delay)
            if stop():
                logger.info("Stop requested during startup retry; not registered")
                return False


def run_loop(client: CoordinatorClient, docker: DockerManager, sleep, stop,
             hardware=None, pause=None, clock=time.monotonic) -> None:
    """Register, then heartbeat until stop() is true. SIGTERM is the caller's stop flag.

    #192: registration retries with backoff, and a failed heartbeat is logged
    and retried on the next tick instead of ending the loop. Only once the
    coordinator has been unreachable longer than ``offline_threshold_seconds``
    does the loop raise, so systemd can restart the supervisor.
    """
    info = hardware if hardware is not None else detect_hardware()
    if not register_with_retry(client, info, sleep, stop, pause=pause, clock=clock):
        return
    logger.info("Registered with coordinator, entering main loop")
    unreachable_since = None
    while not stop():
        try:
            body = client.heartbeat()
        except IdentityMismatch:
            raise
        except Exception as exc:  # noqa: BLE001 - classified by _transient
            if not _transient(exc):
                logger.error("Heartbeat rejected and will not be retried: %s", exc)
                raise
            now = clock()
            if unreachable_since is None:
                unreachable_since = now
            outage = now - unreachable_since
            threshold = client.settings.offline_threshold_seconds
            if outage > threshold:
                raise CoordinatorUnreachable(
                    f"coordinator unreachable for {outage:.0f}s "
                    f"(threshold {threshold}s): {exc}"
                ) from exc
            logger.warning(
                "Heartbeat failed (%s: %s); retrying next tick (unreachable %.0fs of %ss)",
                type(exc).__name__, exc, outage, threshold,
            )
            sleep()
            continue
        if unreachable_since is not None:
            outage = clock() - unreachable_since
            unreachable_since = None
            logger.info("Coordinator reachable again after %.0fs; re-registering", outage)
            try:
                client.register(info)
            except IdentityMismatch:
                raise
            except Exception as exc:  # noqa: BLE001 - the node is still usable
                logger.warning(
                    "Re-registration after outage failed (%s: %s); heartbeat continues",
                    type(exc).__name__, exc,
                )
        command = body.get("command")
        if command == "start_probe":
            logger.info("Starting probe: %s (%s)", body["probe_id"], body["worker_type"])
            docker.start_probe(body["probe_id"], body["worker_type"])
        queue_depths = body.get("queue_depths") or {}
        pinned_pending = body.get("pinned_pending") or {}
        active = hours_active(client.settings.working_hours, body.get("server_time"))
        mode = client.settings.mode
        logger.debug("Queue depths: %s; pinned pending: %s", queue_depths, pinned_pending)
        for worker_type in ("prep", "tts"):
            queue = "prep" if worker_type == "prep" else "convert"
            depth = queue_depths.get(queue, 0)
            pinned = pinned_pending.get(queue, 0)
            # #107: production honours the working window unless a canary job
            # with a bypass is waiting; prototype mode exists only for pinned
            # canary work, so ordinary depth never starts a container there.
            if mode == "prototype":
                should_start = pinned > 0
            else:
                should_start = depth > 0 and (active or pinned > 0)
            if should_start:
                logger.info(
                    "Queue '%s' has %d jobs (%d pinned, hours_active=%s), starting %s worker",
                    queue, depth, pinned, active, worker_type,
                )
                docker.start_worker(worker_type)
        docker.check_idle(queue_depths, time.time())
        docker.check_worker_images(queue_depths)
        sleep()
