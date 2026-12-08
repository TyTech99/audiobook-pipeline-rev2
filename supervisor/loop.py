from __future__ import annotations

import logging
import time

from supervisor.config import hours_active
from supervisor.coordinator_client import CoordinatorClient, IdentityMismatch
from supervisor.docker_manager import DockerManager
from supervisor.hardware import detect_hardware

logger = logging.getLogger("supervisor.loop")


def run_loop(client: CoordinatorClient, docker: DockerManager, sleep, stop, hardware=None) -> None:
    """Register, then heartbeat until stop() is true. SIGTERM is the caller's stop flag."""
    try:
        client.check_identity()
    except IdentityMismatch:
        raise
    info = hardware if hardware is not None else detect_hardware()
    client.register(info)
    logger.info("Registered with coordinator, entering main loop")
    while not stop():
        body = client.heartbeat()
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
