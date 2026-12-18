import base64
import functools
import json
import logging
import math
import os
import queue
import re
import shlex
import shutil
import socket
import stat
import tempfile
import time
import zipfile
from pathlib import Path
from threading import Event, Thread
from typing import NamedTuple

import cpuinfo
import docker
import numpy as np
import pandas as pd
import redis
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from girder_worker.utils import JobStatus

from ..errors import FailureCode, SubmissionError

# The last module here to get one. Everything else in the plugin has logged
# through a module logger since it was written; this file was calling the root
# logger's convenience functions, so its lines arrived unattributed and
# `logging.getLogger("girder_sivacor.worker_plugin.lib").setLevel(...)` -- the
# ordinary way to turn one noisy module up or down -- did nothing at all.
logger = logging.getLogger(__name__)

MASTER_KEY_HEX = os.environ.get(
    "MASTER_KEY_HEX", "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
)
_master_key = bytes.fromhex(MASTER_KEY_HEX)
MASTER_AES = AESGCM(_master_key)
MASK = "***SECRET_REDACTED***"

#: Seconds between liveness pings during an image pull. Cheap enough to be
#: frequent; the server's staleness threshold is a large multiple of it.
HEARTBEAT_INTERVAL = 60

#: Seconds between check-ins while a user's container runs. The same request is
#: both the liveness heartbeat and the cancel channel (see
#: :class:`CancelWatcher`), so this is also the worst-case delay between a user
#: pressing Cancel and the container being stopped. Shorter than
#: :data:`HEARTBEAT_INTERVAL` for that reason and no other: the reaper is happy
#: with anything well under ``sivacor.heartbeat_timeout``, but a researcher
#: watching a spinner is not.
CHECKIN_INTERVAL = 10

#: Seconds between walks of the workspace to sample its peak size. Deliberately
#: NOT tied to the check-in: the walk is ~0.4s over a 100k-file tree, which is
#: nothing once a minute and a meaningful tax six times more often.
DISK_SAMPLE_INTERVAL = 60


class NpEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        return super().default(obj)


def decrypt_job_secrets(encrypted_secrets_b64, wrapped_job_key_b64):
    """
    Unwraps the job key and decrypts the secrets.
    """
    # Decode and extract nonces (first 12 bytes)
    key_payload = base64.b64decode(wrapped_job_key_b64)
    job_key = MASTER_AES.decrypt(key_payload[:12], key_payload[12:], None)

    secrets_payload = base64.b64decode(encrypted_secrets_b64)
    job_aes = AESGCM(job_key)
    decrypted_json = job_aes.decrypt(secrets_payload[:12], secrets_payload[12:], None)

    return json.loads(decrypted_json.decode("utf-8"))


def get_project_dir(submission):
    return os.path.join(submission["workspace_dir"], "project")


#: Labels stamped on every analysis container so a restarted worker can identify
#: its own leftovers. Scoped by queue rather than just by job: in a dev setup two
#: workers can share one docker socket, and a sweep must never touch a container
#: belonging to the other one.
ORPHAN_LABEL_QUEUE = "org.sivacor.worker_queue"
ORPHAN_LABEL_JOB = "org.sivacor.job_id"


def worker_queue_name() -> str:
    """This worker's private queue name, as the deployment sets it.

    Mirrors ``routing.worker_queue`` but without a celery task in hand -- the
    startup sweep runs before any task exists. Falls back to the hostname, which
    is what routing derives from the celery node name.
    """
    return os.environ.get("SIVACOR_WORKER_QUEUE") or f"sivacor.{socket.gethostname()}"


def reap_orphaned_containers() -> list[str]:
    """Kill analysis containers left behind by a previous incarnation.

    Called once at worker startup. Anything still carrying *this* worker's queue
    label at that moment is by definition an orphan: a fresh worker process has
    no task in flight, so it cannot legitimately own a running container. That
    reasoning is what makes this safe without asking Girder anything -- which
    matters, because the worker has no database and no standing credential.

    Best-effort by design: a docker daemon that is unreachable, or a container
    that vanishes mid-sweep, must not stop the worker from starting.
    """
    queue = worker_queue_name()
    reaped: list[str] = []
    try:
        cli = docker.from_env()
        stale = cli.containers.list(
            all=True, filters={"label": f"{ORPHAN_LABEL_QUEUE}={queue}"}
        )
    except Exception:
        logger.warning("Orphan sweep skipped: docker unavailable", exc_info=True)
        return reaped

    for container in stale:
        job_id = (container.labels or {}).get(ORPHAN_LABEL_JOB, "unknown")
        try:
            if container.status == "running":
                logger.warning(
                    "Killing orphaned analysis container %s (job %s) left by a "
                    "previous worker incarnation",
                    container.name,
                    job_id,
                )
                container.kill()
            container.remove(force=True)
            reaped.append(container.name)
        except docker.errors.NotFound:
            pass
        except Exception:
            logger.warning(
                "Could not reap orphaned container %s", container.name, exc_info=True
            )
    if reaped:
        logger.warning("Orphan sweep reaped %d container(s): %s", len(reaped), reaped)
    return reaped


@functools.lru_cache
def _redis_client_sync() -> redis.Redis:
    url = os.environ.get("GIRDER_NOTIFICATION_REDIS_URL", "redis://localhost:6379")
    return redis.Redis.from_url(url)


class LogPublisher(Thread):
    def __init__(self, container_name, channel, known_secrets):
        super().__init__()
        self.container_name = container_name
        self.channel = channel
        self.client = docker.from_env()
        self._stop_event = Event()
        self.known_secrets = known_secrets
        self.daemon = True  # Allows Python to exit even if this thread is running

    def run(self):
        try:
            container = self.client.containers.get(self.container_name)
            log_stream = container.logs(
                stream=True, follow=True, timestamps=True, tail=0
            )
            print(
                f"Starting log publisher for {self.container_name} on Redis channel {self.channel}"
            )

            for log_line_bytes in log_stream:
                if self._stop_event.is_set():
                    break

                log_line = log_line_bytes.decode("utf-8").strip()
                for secret in self.known_secrets:
                    log_line = log_line.replace(secret, MASK)
                # Use the synchronous client for publishing
                _redis_client_sync().publish(self.channel, log_line)
        except Exception as e:
            print(f"Error in Log Publisher: {e}")
            time.sleep(5)

    def stop(self):
        self._stop_event.set()


class DockerStatsCollectorThread(Thread):
    def __init__(self, container, output_path):
        super().__init__()
        self.daemon = True
        self.container = container
        self.output_path = output_path
        self._stopped = Event()
        #: Readings actually recorded. ``recorded_run`` uses this to say *why* a
        #: metric is missing instead of silently emitting NaN.
        self.samples = 0

    def stop(self):
        """Stop recording, for a container that will not stop by itself.

        Its output directory is about to be deleted, and a write into it would
        put a misleading traceback in the job log.
        """
        self._stopped.set()

    def container_finished(self, ts):
        try:
            if ts == "0001-01-01T00:00:00Z":
                self.container.reload()
            return self.container.attrs["State"]["Status"] not in ("created", "running")
        except docker.errors.NotFound:
            return True

    def run(self):
        with open(self.output_path + ".csv", mode="w") as fp:
            header = (
                "Timestamp,CPU %,Memory Usage,Memory Limit,Network RX,Network TX,"
                "Block IO Read,Block IO Write,PIDs,CPU Seconds\n"
            )
            fp.write(header)
        # stream=True yields its first reading within milliseconds; stream=False
        # blocks 1-2s because it waits for the two CPU readings a delta needs. That
        # delay meant a container finishing inside the window was never sampled at
        # all -- measured: a 1s container produced zero rows, 3s produced one. So
        # any submission whose stage was quick got no metrics and, worse, an empty
        # CSV that made the aggregation emit NaN into a signed TRO artifact.
        #
        # The tradeoff is that the first reading has no precpu baseline, so its
        # CPU% is 0.0 -- exactly what `docker stats` prints on its first line.
        # Memory, network and block IO are all real from the very first sample.
        try:
            stream = self.container.stats(stream=True, decode=True)
        except docker.errors.NotFound:
            return
        for d in stream:
            if self._stopped.is_set():
                break
            # Metrics are best-effort: a malformed reading must not raise in a
            # daemon thread, where it would surface only as an unhandled-exception
            # warning and silently stop collection for the rest of the run.
            if not isinstance(d, dict):
                logger.warning("Ignoring unexpected docker stats payload: %r", type(d))
                continue
            ts = d.get("read")

            # Readings after the container exits keep arriving on a ~1s cadence
            # with the zero timestamp and empty payloads, so the stream ending is
            # not a reliable stop signal -- check the container itself.
            if not ts or ts == "0001-01-01T00:00:00Z":
                if self.container_finished(ts):
                    break
                continue

            self.samples += 1
            mem_usage, mem_limit = self.calculate_memory(d)
            bytes_in, bytes_out = self.calculate_network_bytes(d)
            blkio_rd, blkio_wr = self.calculate_blkio_bytes(d)
            cpu_percent = self.calculate_cpu_percent(d)
            line = (
                f"{ts} - {cpu_percent:.2f}%, {mem_usage} / {mem_limit},"
                f" {bytes_in} / {bytes_out}, {blkio_rd} / {blkio_wr},"
                f" {d.get('pids_stats', {}).get('current', 0)}\n"
            )
            try:
                self._write(d, ts, line, cpu_percent)
            except OSError:
                # Told to stop between the check above and here, and the
                # directory went with it. Anything else is a real failure.
                if self._stopped.is_set():
                    break
                raise

    def _write(self, d, ts, line, cpu_percent):
        """Append one reading to the text and CSV logs."""
        with open(self.output_path, mode="a") as fp:
            fp.write(line)
        with open(self.output_path + ".csv", mode="a") as fp:
            mem_usage, mem_limit = self.calculate_memory(d, convert=False)
            bytes_in, bytes_out = self.calculate_network_bytes(d, convert=False)
            blkio_rd, blkio_wr = self.calculate_blkio_bytes(d, convert=False)
            csv_line = (
                f'"{ts}",{cpu_percent:.2f},{mem_usage},{mem_limit},'
                f"{bytes_in},{bytes_out},{blkio_rd},{blkio_wr},"
                f"{d.get('pids_stats', {}).get('current', 0)},"
                f"{self.calculate_cpu_seconds(d):.3f}\n"
            )
            fp.write(csv_line)

    @staticmethod
    def convert_size(size_bytes, binary=True):
        if size_bytes == 0:
            return "0B"
        if binary:
            suffix = "i"
            base = 1024
        else:
            suffix = ""
            base = 1000
        size_name = (
            "B",
            f"K{suffix}B",
            f"M{suffix}B",
            f"G{suffix}B",
            f"T{suffix}B",
            f"P{suffix}B",
        )
        i = math.floor(math.log(size_bytes, base))
        p = math.pow(base, i)
        s = round(size_bytes / p, 2)
        return f"{s} {size_name[i]}"

    @staticmethod
    def calculate_cpu_seconds(d):
        """Cumulative CPU time the container has consumed, in seconds.

        A **counter**, not a rate, and that is the point. ``CPU %`` is sampled over
        ~1 s windows, so the aggregation can only keep its maximum -- which answers
        "did this ever touch N cores" and not "did this use the machine". On
        2026-08-12 a stage recorded `max_cpu_percent 906` (≈9 cores for one second of
        990) while `top` showed one core busy; both were true, and nothing recorded
        could tell the two readings apart. Mean cores is ``cpu_seconds_total /
        duration_seconds``, and it is the number a researcher optimising their code
        actually needs.

        Being cumulative also makes it robust in a way an average of percentages is
        not: no dependence on sample spacing, no first-sample special case, and the
        aggregation is a ``max()`` over the column because a counter only rises.
        """
        return (
            float(
                d.get("cpu_stats", {}).get("cpu_usage", {}).get("total_usage", 0) or 0
            )
            / 1e9
        )

    @staticmethod
    def calculate_cpu_percent(d):
        cpu_count = d.get("cpu_stats", {}).get("online_cpus", 1)
        cpu_percent = 0.0
        cpu_delta = float(d["cpu_stats"]["cpu_usage"]["total_usage"]) - float(
            d["precpu_stats"]["cpu_usage"]["total_usage"]
        )
        try:
            system_delta = float(d["cpu_stats"]["system_cpu_usage"]) - float(
                d["precpu_stats"]["system_cpu_usage"]
            )
        except KeyError:
            system_delta = 0.0
        if system_delta > 0.0:
            cpu_percent = cpu_delta / system_delta * 100.0 * cpu_count
        return cpu_percent

    def calculate_blkio_bytes(self, d, convert=True):
        bytes_stats = d.get("blkio_stats", {}).get("io_service_bytes_recursive")
        if not bytes_stats:
            return 0, 0
        rd = wr = 0
        for s in bytes_stats:
            if s["op"] == "Read":
                rd += s["value"]
            elif s["op"] == "Write":
                wr += s["value"]
        if not convert:
            return rd, wr
        return self.convert_size(rd, binary=False), self.convert_size(wr, binary=False)

    def calculate_network_bytes(self, d, convert=True):
        networks = d.get("networks")
        if not networks:
            return 0, 0
        rx = tx = 0
        for data in networks.values():
            rx += data["rx_bytes"]
            tx += data["tx_bytes"]
        if not convert:
            return rx, tx
        return self.convert_size(rx, binary=False), self.convert_size(tx, binary=False)

    def calculate_memory(self, d, convert=True):
        memory = d.get("memory_stats")
        if not memory:
            return 0, 0
        if not convert:
            return memory.get("usage", 0), memory.get("limit", 0)
        return self.convert_size(
            memory.get("usage", 0), binary=True
        ), self.convert_size(memory.get("limit", 0), binary=True)


class CancelWatcher:
    """Answers "has this submission been cancelled?" -- from Girder, tolerantly.

    Girder is the authority on cancellation: ``jobs.cancel`` moves the
    submission job out of ``RUNNING`` before anything else happens, and
    :func:`~girder_sivacor.worker_plugin.run_submission.submission_task`
    already reads that status over HTTP as its pre-flight. This asks the same
    question, on the same transport, for the one place that used to ask it a
    different way: ``recorded_run``'s poll loop.

    **What it replaces, and why.** That loop used to evaluate
    ``girder_worker``'s ``task.canceled`` once a second. That property is not
    local state -- it is a synchronous ``inspect().revoked()`` broadcast over
    the celery pidbox, i.e. a round trip through the redis broker, per second,
    for the whole run. It went wrong in both directions:

    * **Silently, when the broker connection was merely deaf.** ``revoked()``
      returns ``None``, ``_revoked_tasks`` turns that into ``[]``, and the
      answer is "not cancelled" -- so a cancelled run kept going for 30 hours
      (``2026-09-03-cancel-during-wedge.md``).
    * **Loudly, when the broker connection was reset.** The read raises, and
      nothing in that loop caught it, so a healthy 60-hour run was destroyed by
      one TCP RST -- the tenth time that had happened
      (``2026-09-06-broker-blip-kills-run.md``).

    Reading the cancel off Girder fixes both, because it stops routing a
    control signal through a connection whose failure is the thing being
    signalled about. Same argument as ``/sivacor/claim``, which is recorded
    server-side rather than read back with ``celery inspect`` for exactly this
    reason.

    **Three properties this class exists to guarantee:**

    1. *It never raises.* A check-in that fails leaves the answer unchanged and
       is retried on the next tick. There is no failure of this class that is
       worth destroying a run over -- which is the whole lesson of 2026-09-06,
       and the same rule every other remote call in the loop already follows.
    2. *An unreachable server is not a cancellation.* "I could not ask" and
       "the answer is no" are the same return value here, deliberately: the
       only safe default is to keep running. If Girder is really gone the
       reaper settles the submission from the other side.
    3. *The answer latches.* Once cancelled, always cancelled -- so the poll
       loop, the exit-code branch and the failure classification downstream of
       it cannot disagree with each other, and a blip after the cancel cannot
       resurrect a run that has already been stopped.

    It is also its own heartbeat: the check-in *is*
    ``POST /sivacor/heartbeat/:id``, whose response carries the job status. So
    this costs no requests that the run was not already making -- it makes them
    :data:`CHECKIN_INTERVAL` apart instead of :data:`HEARTBEAT_INTERVAL`, and
    reads the reply.
    """

    #: Consecutive failures logged in full before the log starts skipping. An
    #: outage should be obvious in the log, not the only thing in it.
    NOISY_FAILURES = 3
    #: After that, one line per this many failures.
    QUIET_EVERY = 30
    #: First retry delay after a failed check-in, doubling up to ``interval``.
    #: Faster than the normal cadence because a missed check-in is also a missed
    #: heartbeat, and the reaper is counting; capped there because a long outage
    #: must not cost more traffic than a healthy run.
    RETRY_BACKOFF_BASE = 2
    #: Doublings before the backoff stops growing. Only ever reached when
    #: ``interval`` is large; it exists so the arithmetic stays bounded.
    _MAX_BACKOFF_STEPS = 16

    def __init__(self, api, job_id, interval=CHECKIN_INTERVAL):
        self.api = api
        self.job_id = job_id
        self.interval = interval
        self._canceled = False
        self._failures = 0
        #: None until the first check-in, so it happens immediately rather than
        #: one interval into the run. Not 0.0: time.monotonic()'s epoch is not
        #: guaranteed, and a test that patches it should not have to know that.
        self._next_checkin = None
        #: False once a server has answered without a status, so the fallback
        #: below is attempted once per run rather than on every check-in.
        self._status_in_response = True

    @property
    def canceled(self):
        """The latched answer. Pure -- never performs I/O, never raises."""
        return self._canceled

    def poll(self):
        """Check in if it is time to, and return the latched answer.

        Safe to call as often as the caller likes; the interval is enforced in
        here rather than by the caller, so the 1Hz container-status loop can
        just ask every time round.
        """
        if self._canceled:
            return True
        now = time.monotonic()
        if self._next_checkin is not None and now < self._next_checkin:
            return False

        status = self._ask()
        if status is None:
            self._note_failure()
        else:
            self._note_success(status)

        # Measured from before the request, not after it, so the cadence does
        # not drift out by however long the server took to answer -- and so a
        # request that hangs past the interval is retried at once rather than
        # having its own latency added to the wait.
        self._next_checkin = now + self._delay()
        return self._canceled

    def _ask(self):
        """Return the job's status, or ``None`` if the server did not answer.

        ``GirderApi.heartbeat`` already swallows its own exceptions; the guard
        here is deliberate belt-and-braces. This method is the reason the class
        exists, and "some future caller made it raise again" is exactly the
        regression that must not be possible.
        """
        try:
            response = self.api.heartbeat(self.job_id)
            if response is None:
                return None
            status = response.get("status")
            if status is not None:
                return status
            # A server too old to answer with the status. Fall back to the job
            # document, once, so a cancel still lands during a rolling upgrade.
            if self._status_in_response:
                self._status_in_response = False
                logger.info(
                    "Server does not report status on check-in; falling back to "
                    "GET /job for job %s",
                    self.job_id,
                )
            return (self.api.job(self.job_id) or {}).get("status")
        except Exception:
            logger.warning(
                "Could not check in for job %s", self.job_id, exc_info=True
            )
            return None

    def _note_success(self, status):
        if self._failures:
            logger.info(
                "Check-in for job %s recovered after %d consecutive failures",
                self.job_id,
                self._failures,
            )
            self._failures = 0
        if status != JobStatus.RUNNING:
            # Anything other than RUNNING means the server has stopped
            # expecting this run -- a cancel, or a failure recorded elsewhere.
            # Either way there is nothing left to finish, and the same
            # predicate submission_task uses for its pre-flight.
            logger.info(
                "Job %s is no longer RUNNING (status %s); stopping the run",
                self.job_id,
                status,
            )
            self._canceled = True

    def _note_failure(self):
        self._failures += 1
        if self._failures <= self.NOISY_FAILURES:
            logger.warning(
                "Check-in %d for job %s failed; assuming NOT cancelled and "
                "retrying in %ds",
                self._failures,
                self.job_id,
                self._delay(),
            )
        elif self._failures % self.QUIET_EVERY == 0:
            logger.warning(
                "Still cannot reach Girder for job %s: %d consecutive check-ins "
                "have failed. The run continues; the server-side reaper will "
                "settle it if this is permanent.",
                self.job_id,
                self._failures,
            )

    def _delay(self):
        """Seconds until the next check-in: backoff after a failure."""
        if not self._failures:
            return self.interval
        # The exponent is capped, not just the result. ``_failures`` counts a
        # whole outage -- 21,600 of them in a two-day one -- and evaluating
        # ``2 ** 21599`` to then throw it away in min() is a real cost on a
        # loop that runs every second.
        steps = min(self._failures - 1, self._MAX_BACKOFF_STEPS)
        return min(self.interval, self.RETRY_BACKOFF_BASE * 2**steps)


def aggregate_container_stats(dstats_path, performance_data):
    """Fold the stats collector's CSV into ``performance_data`` in place.

    Extracted from ``recorded_run`` so the failure path can call it too: when a
    run is torn down by something other than its container finishing, this is the
    last chance to read that CSV, because it lives in the
    ``tempfile.TemporaryDirectory`` that the unwinding is about to delete.

    Never raises. On the success path a bad read would be worth hearing about,
    but on the failure path an exception here would replace the real cause with
    a pandas error, so both callers get the tolerant version.
    """
    try:
        if not os.path.isfile(dstats_path + ".csv"):
            return
        df = pd.read_csv(dstats_path + ".csv")
        # The header is written when the collector starts, so the file exists
        # even when no reading was ever taken. Aggregating that empty frame
        # yields NaN, and json.dumps happily writes a bare `NaN` literal --
        # invalid JSON, inside a file that gets hashed into a signed TRO and
        # read back by strict parsers years later. Say what is missing instead.
        if df.empty:
            performance_data["MetricsUnavailable"] = (
                "container exited before Docker emitted a stats reading"
            )
            return
        performance_data.update(
            {
                "MaxCPUPercent": float(df["CPU %"].max()),
                "MaxMemoryUsage": int(df["Memory Usage"].max()),
            }
        )
        # max() of a cumulative counter is its final value, which is also
        # correct if the last row is truncated or the rows are unordered.
        # Guarded on the column: a CSV written by an older worker image does
        # not have it, and a KeyError here would lose the whole aggregation.
        if "CPU Seconds" in df.columns:
            performance_data["CPUSecondsTotal"] = float(df["CPU Seconds"].max())
    except Exception:
        logger.warning(
            "Could not aggregate container stats from %s", dstats_path, exc_info=True
        )


def measured_stage_telemetry(performance_data, exit_code=None):
    """The measured half of a ``telemetry_stages`` row.

    Split from the static half so a stage that died can publish whatever was
    measured before it did, without having to invent the rest.
    """
    return {
        "exit_code": exit_code,
        "max_cpu_percent": performance_data.get("MaxCPUPercent"),
        # The denominator-free primitive: divide by duration_seconds for mean
        # cores. Kept as seconds rather than a precomputed mean so the two can
        # never disagree, and so it stays meaningful when duration is unknown.
        "cpu_seconds_total": performance_data.get("CPUSecondsTotal"),
        "max_memory_bytes": performance_data.get("MaxMemoryUsage"),
        "max_disk_bytes": performance_data.get("MaxDiskUsage"),
        "image_size_bytes": performance_data.get("ImageSize"),
    }


class LogRelay:
    """Relays container output into the job log -- tolerantly.

    ``recorded_run``'s poll loop drains the container's stdout into the job log
    with ``print()``. Under ``girder_worker`` that is not a local write: the
    task's stdout is teed into ``girder_worker.utils.JobManager``, which buffers
    the bytes and ``PUT``s them to Girder, and whose ``_flush`` ends in
    ``raise_for_status()``. Every progress line the researcher's code prints is
    therefore an HTTP request that can fail.

    **Why this class exists.** On 2026-09-18 one of those requests came back
    ``502 Bad Gateway`` -- generated by Traefik, for a request the backend never
    saw -- and nothing caught it. It unwound out of the poll loop, whose only
    handler is ``docker.errors.NotFound``, out of the enclosing
    ``tempfile.TemporaryDirectory`` (so the stats thread then died on a deleted
    path, which is the misleading traceback that reaches the job log first), and
    tore down the chain. A run 20 h in, 8 of 27 sub-runs done and nothing wrong
    with it, was destroyed by one unretried write of a progress line. See
    ``2026-09-18-log-flush-502-kills-run.md``.

    That is the same failure as ``2026-09-06-broker-blip-kills-run.md`` through
    a different channel -- there a celery RPC over redis, here a ``PUT`` to
    Girder. :class:`CancelWatcher` was written for the first one and asserts in
    its own docstring that "every other remote call in the loop already follows"
    the never-raise rule. The ``print()`` one line above it did not. This closes
    that gap, and the two classes should be read together.

    **This class covers one call site of ``_flush``, and the docstring above
    used to read as though it covered the only one.** That is the same mistake
    ``CancelWatcher`` made before 2026-09-18, one incident later:
    ``JobManager.updateStatus`` flushes too, before writing a chain task's
    status, and on 2026-10-16 that flush -- or the status ``PUT`` after it --
    threw and the status was lost for good while the run finished perfectly.
    Nothing here could have helped: it is a different call site, reached once
    per stage at completion rather than from this loop.
    :mod:`girder_sivacor.worker_plugin.job_status` holds the fix and the full
    audit of every ``_flush`` call site, which is what should be read before
    assuming any particular one is covered.

    **The contract, deliberately the same as CancelWatcher's:**

    1. *It never raises.* A progress line is the least important thing in the
       loop. There is no failure of it worth destroying a run over.
    2. *A failed write loses nothing.* ``JobManager.write`` appends to its
       buffer *before* attempting the flush, and ``_flush`` clears the buffer
       only *after* ``raise_for_status()`` returns. A line whose flush failed is
       still buffered and goes up with the next flush that succeeds -- which is
       why this class must not re-print the line itself, as that would duplicate
       it rather than recover it.
    3. *A failing write does not spin.* Draining stops at the first failure and
       resumes on the next pass, so an outage costs one attempt per loop
       iteration rather than one per queued line.
    """

    #: Consecutive failures logged in full before the log starts skipping. An
    #: outage should be obvious in the log, not the only thing in it.
    NOISY_FAILURES = 3
    #: After that, one line per this many failures.
    QUIET_EVERY = 30

    def __init__(self, job_id):
        self.job_id = job_id
        self._failures = 0

    @property
    def failures(self):
        """Consecutive failed writes; 0 once one has succeeded again."""
        return self._failures

    def drain(self, log_queue):
        """Write everything queued so far. Never raises.

        Stops at the first failed write, leaving the rest queued for the next
        call rather than retrying each line against a server that has just
        refused one.
        """
        while True:
            try:
                line = log_queue.get_nowait()
            except queue.Empty:
                return
            if not self._emit(line):
                return

    def _emit(self, line):
        """Write one line. Returns False if the write failed. Never raises."""
        try:
            print(line, flush=True)
        except Exception as exc:
            self._note_failure(exc)
            return False
        self._note_success()
        return True

    def _note_success(self):
        if self._failures:
            self._log(
                logger.info,
                "Job log writing for job %s recovered after %d consecutive "
                "failures",
                self.job_id,
                self._failures,
            )
            self._failures = 0

    def _note_failure(self, exc):
        self._failures += 1
        if self._failures <= self.NOISY_FAILURES:
            self._log(
                logger.warning,
                "Could not write to the job log for job %s (failure %d: %s); "
                "the line stays buffered and the run continues",
                self.job_id,
                self._failures,
                exc,
            )
        elif self._failures % self.QUIET_EVERY == 0:
            self._log(
                logger.warning,
                "Still cannot write to the job log for job %s: %d consecutive "
                "failures. The run continues; output is buffered and the "
                "check-in is what the server is judging liveness by.",
                self.job_id,
                self._failures,
            )

    @staticmethod
    def _log(emit, *args):
        """Report a write failure without being able to cause one.

        Logging is not a safe operation here. ``girder_worker`` tees *stderr*
        as well as stdout into the same :class:`JobManager`, so a handler
        writing there goes out over the very HTTP connection that just failed --
        and ``exc_info`` formatting renders the traceback through ``print``
        besides. Either can raise from inside the ``except`` that is supposed to
        be containing the failure, which would defeat the whole class. So: no
        ``exc_info`` (the exception is interpolated as text instead), and
        nothing escapes.
        """
        try:
            emit(*args)
        except Exception:
            pass


#: Docker Hub namespaces the Stata images are published under. Upstream moved
#: them from ``dataeditors`` to ``sscng`` in 2026-11
#: (SIVACOR/sivacor-repo-choice#7), and the old namespace is no longer
#: recognised: the allow-list names only ``sscng``, so a ``dataeditors`` image
#: is refused at submission anyway, and the submission UI rewrites the old
#: name on import (``movedImageName`` in aea-sivacor). A set rather than a
#: single string so that the next move is a one-line change here.
STATA_NAMESPACES = frozenset({"sscng"})


def is_stata(image_reference: str) -> bool:
    """Whether this is a Stata image, in a namespace it is published under.

    The one definition: the license mount, the main-file quoting, the entrypoint
    and the exit-0 ``r(NNN)`` check all key on it, and a second spelling of it
    is how a namespace move breaks some of those and not others.
    """
    repo = str(image_reference).rsplit("/", 1)[-1]
    return image_family(image_reference) in STATA_NAMESPACES and repo.startswith(
        "stata"
    )


def is_matlab(image_reference: str) -> bool:
    return image_reference.startswith("dynare")


def is_julia(image_reference: str) -> bool:
    """Whether this is one of our Julia images.

    Registry-qualified, unlike every other family here, because these are the
    only images SIVACOR builds and publishes itself (10-D14 in
    development_notes/10_julia_support_plan.md). The bare ``julia`` prefix spans
    every per-line repo -- ``julia1.10``, ``julia1.11``, ``julia1.13`` -- the
    same way one Stata namespace spans stata15 through
    stata19_5-mp-i-python.
    """
    return image_reference.startswith("ghcr.io/sivacor/julia")


def is_r(image_reference: str) -> bool:
    return image_reference.startswith("rocker/")


def image_software(image_reference: str) -> list[str]:
    """What a researcher would say this image runs, for labelling it in a picker.

    Built on the same predicates that pick the entrypoint, so the label cannot
    disagree with how the image is actually run: an image none of them
    recognise gets ``[]``, and :func:`_infer_run_command` would refuse it with
    ``NO_ENTRYPOINT`` too.

    ``python`` is the one entry with no run-time meaning -- an ``-i-python``
    image is still run through ``stata-mp``, and nothing in the worker cares
    that Python is installed beside it. It is here only so the label says so.
    """
    if is_stata(image_reference):
        software = ["stata"]
        if image_reference.endswith("-i-python"):
            software.append("python")
        return software
    if is_r(image_reference):
        return ["r"]
    if is_matlab(image_reference):
        return ["matlab"]
    if is_julia(image_reference):
        return ["julia"]
    return []


def performance_data_name(stage_num: int) -> str:
    """Filename for a stage's performance data in the submission folder.

    One stage, one container, one of these. SIVACOR briefly ran Julia stages as
    two containers and needed a phase suffix here to keep the second from
    overwriting the first's metrics; environment setup is an ordinary stage of
    the researcher's own now, and an ordinary stage already has its own number.
    """
    return f"performance_data_stage_{stage_num}.json"


def stata_license_mount_source(api, submission, host_tmp_root: str) -> str:
    """Host path to bind at ``/usr/local/stata/stata.lic``, materializing it if needed.

    Two deployments, two answers:

    * ``STATA_LICENSE_HOSTPATH`` set (the manager, dev boxes, the test suite) --
      return it untouched. The host has the file; this is the long-standing
      behaviour and nothing about it changes.
    * unset (an ephemeral worker) -- fetch the license from the
      ``sivacor.stata_license`` setting using the admin-scoped token already on
      this task, write it into the submission's tmp dir, and return the
      corresponding *host* path.

    **Do not "improve" this by checking ``os.path.exists`` on the env var.** That
    path names the *host* filesystem, and this code runs inside the worker
    container, which does not mount it -- on the manager the same directory is
    visible as ``/srv/data``, on a worker not at all. So the check would report
    False on a perfectly licensed manager and break Stata there. Only the docker
    daemon resolves the bind source, which is exactly why a missing file surfaces
    as a container-create 400 rather than anything catchable here.

    The license lands in ``tmp_dir``, never ``workspace_dir``: arrangements are
    built by walking the workspace, so writing it there would hash a vendor
    license into the TRO composition and ship it inside the researcher's
    replication package.
    """
    if configured := os.environ.get("STATA_LICENSE_HOSTPATH"):
        return configured

    from ..settings import PluginSettings

    settings = api.settings([PluginSettings.STATA_LICENSE])
    license_text = (settings.get(PluginSettings.STATA_LICENSE) or "").strip()
    if not license_text:
        raise SubmissionError(
            FailureCode.NO_STATA_LICENSE,
            "A Stata image was requested but this deployment has no Stata "
            f"license: set the '{PluginSettings.STATA_LICENSE}' Girder setting, "
            "or STATA_LICENSE_HOSTPATH on the worker.",
        )

    # tmp_dir is a path inside THIS container; host_tmp_root translates it for
    # the docker daemon. Same two-view trick as the mounts in recorded_run.
    container_path = os.path.join(submission["tmp_dir"], "stata.lic")
    with open(container_path, "w") as fp:
        fp.write(license_text if license_text.endswith("\n") else license_text + "\n")
    os.chmod(
        container_path, 0o644
    )  # read-only mount, but the container's uid must read it
    logger.info("Materialized Stata license for submission %s", submission["job_id"])
    return os.path.join(host_tmp_root, container_path.lstrip("/"))


def matlab_license_file(api) -> str:
    """``MLM_LICENSE_FILE`` for a MATLAB stage, from ``sivacor.mlm_license_file``.

    Read at run time with the task's token, like the Stata license, so a fleet
    worker booted from the shared cloud-init template gets the deployment's
    value with no template change (issue #154).

    An empty or missing value falls back to the default rather than meaning
    "this deployment has no MATLAB": a server that predates the setting
    returns nothing for it, and leaving the variable unset would break every
    dynare run there instead of keeping the behaviour it always had.
    """
    from ..settings import DEFAULT_MLM_LICENSE_FILE, PluginSettings

    settings = api.settings([PluginSettings.MLM_LICENSE_FILE])
    value = (settings.get(PluginSettings.MLM_LICENSE_FILE) or "").strip()
    return value or DEFAULT_MLM_LICENSE_FILE


def container_environment(api, image_reference, home_dir, user_env) -> dict:
    """The analysis container's environment.

    Only MATLAB stages get ``MLM_LICENSE_FILE`` (issue #154); it used to be set
    for every image. ``user_env`` is applied last, so a stage that sets its own
    ``MLM_LICENSE_FILE`` still wins.
    """
    environment = {
        "TMPDIR": "/tmp",
        "TEMP": "/tmp",
        "TMP": "/tmp",
        "HOME": home_dir,
        "R_LIBS": os.path.join(home_dir, "R", "library"),
        "R_LIBS_USER": os.path.join(home_dir, "R", "library"),
    }
    if is_matlab(image_reference):
        environment["MLM_LICENSE_FILE"] = matlab_license_file(api)
    environment.update(user_env)
    return environment


def recorded_environment(environment, user_env) -> dict:
    """The container environment as the signed TRO records it.

    The stage's secrets are masked, and so is the MATLAB license server: it is
    deployment infrastructure, possibly an internal host or a file path, and
    nothing a reader of the TRO needs to reproduce the research (#154).
    """
    return {
        k: (MASK if k in user_env or k == "MLM_LICENSE_FILE" else v)
        for k, v in environment.items()
    }


def secrets_to_mask(user_env) -> list[str]:
    """The secret values to replace with :data:`MASK` in the run's logs.

    Never "": replacing it would put a mask between every character of every
    line. submit_job refuses an empty secret, but a submission queued before
    it did can still arrive with one.
    """
    return [secret for secret in user_env.values() if secret]


def stata_error(log_content: str) -> str | None:
    # if any of the lines contains r([0-9]+); return True
    regex = r"r\(\d+\);"
    if result := re.search(regex, log_content):
        # find a line that contains r([0-9]+); and return the previous line as error message
        line_start = log_content[: result.start() - 1].rfind("\n")
        error_message = log_content[line_start : result.start()].strip()
        return error_message + " " + result.group(0)
    elif "License is invalid" in log_content:
        return "License is invalid"
    elif log_content.startswith("Cannot find license file"):
        return "Cannot find license file"
    elif "Your license has expired" in log_content:
        return "License has expired"


#: The fixed diagnoses :func:`stata_error` can return that are not an ``r(NNN)``.
#: They are our own strings, so they are safe to keep in a permanent record
#: verbatim -- unlike the numeric case, whose message carries the failing line.
_STATA_FIXED_DIAGNOSES = (
    "License is invalid",
    "Cannot find license file",
    "License has expired",
)


def stata_error_code(stata_err: str | None) -> str | None:
    """Reduce a :func:`stata_error` message to something safe to keep forever.

    The numeric case is the reason this exists. ``stata_error`` prepends the
    *line before* ``r(NNN);``, which is generally the failing command -- often
    a ``use`` of the researcher's dataset, complete with its path. That belongs
    in the job log, where the researcher can act on it, and nowhere else. The
    return code alone is the part that aggregates, and Stata's return codes are
    a documented, finite set.
    """
    if not stata_err:
        return None
    if match := re.search(r"r\(\d+\)", stata_err):
        return match.group(0)
    if stata_err in _STATA_FIXED_DIAGNOSES:
        return stata_err
    return None


#: How long :func:`stop_container` waits for a container to be gone after
#: docker's own stop (SIGTERM, then SIGKILL after 10 s) has failed or timed out.
STOP_EXIT_GRACE_S = 10


def exited_within(container, seconds) -> bool:
    """Whether ``container`` has exited, waiting up to ``seconds`` for it.

    A container that is gone counts as exited. Any other docker or transport
    error counts as not exited: the caller is deciding whether it is safe to
    wait on the container, and "unknown" is not.
    """
    try:
        container.wait(timeout=seconds)
        return True
    except docker.errors.NotFound:
        return True
    except (requests.exceptions.RequestException, docker.errors.DockerException):
        return False


def stop_container(container: docker.models.containers.Container) -> bool:
    """Stop ``container``; ``True`` once it has exited. Never raises.

    The poll loop calls this to end a run -- a cancel, an OOM kill, a full disk
    -- and then hands over to the teardown that uploads the researcher's logs.
    So an exception here would skip that teardown, and a container reported
    stopped that is not would hang it: the teardown waits on the container's
    log and stats streams and on ``container.wait()``, and nothing heartbeats
    while it does. Hence: fall back to SIGKILL, bound the wait, and say
    honestly whether it worked.

    ``False`` is a process the kernel cannot kill -- one stuck in an
    uninterruptible wait, say -- and the teardown must then not block on it.
    """
    try:
        container.stop()
    except docker.errors.NotFound:
        logger.warning(f"Container {container.id} was already gone.")
        return True
    except (requests.exceptions.RequestException, docker.errors.DockerException):
        logger.warning(
            "Stopping container %s failed; killing it", container.id, exc_info=True
        )
        try:
            container.kill()
        except docker.errors.NotFound:
            return True
        except (requests.exceptions.RequestException, docker.errors.DockerException):
            logger.exception("Killing container %s failed", container.id)
    if exited_within(container, STOP_EXIT_GRACE_S):
        return True
    logger.error(f"Unable to stop container: {container.id}")
    return False


def remove_container(container, force=False):
    """Remove an analysis container. Never raises.

    One that cannot be removed is left for the orphan sweep at the next worker
    start -- not a reason to lose the failure being reported.
    """
    try:
        container.remove(force=force)
    except docker.errors.NotFound:
        pass
    except (requests.exceptions.RequestException, docker.errors.DockerException):
        logger.exception("Could not remove container %s", container.id)


def find_named_files(project_dir, names):
    """``{name: [package-relative paths]}`` for every file named one of
    ``names``: how the worker finds a main file, and so what it protects."""
    found = {name: [] for name in names}
    for root, _, files in os.walk(project_dir):
        relative_root = Path(root).relative_to(project_dir).as_posix()
        prefix = "" if relative_root == "." else relative_root + "/"
        for name in files:
            if name in found:
                found[name].append(prefix + name)
    return found


class RunCommand(NamedTuple):
    entrypoint: list
    command: str
    sub_dir: str
    home_dir: str
    #: Package-relative, for ``prune_workspace`` to protect.
    main_file: str


def _infer_run_command(submission, stage):
    project_dir = get_project_dir(submission)
    entrypoint = ["/bin/sh", "-c"]

    # check if project_dir contains a single folder
    items = os.listdir(project_dir)
    try:
        items.remove("R")  # We now inject it...
    except ValueError:
        pass

    # Determine entrypoint based on image
    image_name = stage["image_name"]
    home_dir = "/workspace"
    if is_r(image_name):
        entrypoint = ["/usr/local/bin/R", "--no-save", "--no-restore", "-f"]
    elif is_stata(image_name):
        # -q drops the startup banner, which names the licensee and the
        # license serial number. In batch mode the banner opens the .log that
        # lands in the workspace, so without -q it would be hashed into the
        # TRO and shipped in the archive, where no later redaction can reach it.
        entrypoint = ["/usr/local/stata/stata-mp", "-q", "-b", "do"]
    elif is_matlab(image_name):
        entrypoint = ["/usr/local/bin/matlab", "-batch"]
        home_dir = "/home/matlab"
    elif is_julia(image_name):
        # --startup-file=no keeps a stray startup.jl out of a certified run.
        # --project=@. is Julia's own upward search from the working directory,
        # which is the main file's, as it is for every other stack. SIVACOR used
        # to do that search itself and move the working directory to whatever it
        # found; @. reaches the same environment without SIVACOR having an
        # opinion about the researcher's layout, and picks up the default depot
        # when there is no Project.toml at all.
        entrypoint = [
            "/usr/local/julia/bin/julia",
            "--startup-file=no",
            "--project=@.",
        ]
    else:
        raise SubmissionError(
            FailureCode.NO_ENTRYPOINT,
            "Cannot infer the entrypoint for submission",
        )

    # Find the main file, by walking into subdirectories if needed
    found = find_named_files(
        Path(project_dir).resolve(), [stage["main_file"], "renv.lock"]
    )
    relative_paths = [Path(p) for p in found[stage["main_file"]]]
    renv_paths = [Path(p) for p in found["renv.lock"]]

    if len(relative_paths) == 0:
        raise SubmissionError(
            FailureCode.MAIN_FILE_MISSING,
            f"Cannot infer run command for submission. No {stage['main_file']} found.",
        )
    elif len(relative_paths) > 1:
        # The paths are what makes this actionable -- the researcher has to know
        # which copies to remove -- so they stay in the message. Only the count
        # is kept in the permanent record.
        listed = ", ".join(str(path) for path in sorted(relative_paths))
        raise SubmissionError(
            FailureCode.MAIN_FILE_AMBIGUOUS,
            f"Cannot infer run command for submission. Multiple "
            f"{stage['main_file']} files found: {listed}",
            detail=len(relative_paths),
        )

    sub_dir = ""
    # If renv.lock is found override sub_dir and command to use it. Julia is
    # excluded rather than merely ordered after: an renv.lock in a Julia package
    # is someone else's file, and letting it move the working directory would
    # move the environment `--project=@.` finds.
    if not is_julia(image_name) and len(renv_paths) == 1:
        print(
            "Found renv.lock, adjusting command to use its location as working directory."
        )
        sub_dir = str(renv_paths[0].parent)
        command = (
            relative_paths[0].parent.relative_to(renv_paths[0].parent)
            / relative_paths[0].name
        ).as_posix()
    else:
        if len(relative_paths[0].parts) > 1:
            sub_dir = str(relative_paths[0].parent)
        command = str(relative_paths[0].name)

    if is_matlab(image_name):
        # For MATLAB, the command is just the main file name without extension
        command = os.path.splitext(command)[0]

    if is_stata(image_name):
        command = f"'\"{command}\"'"
    elif " " in command:
        command = f'"{command}"'

    return RunCommand(
        entrypoint, command, sub_dir, home_dir, relative_paths[0].as_posix()
    )


#: Abort a run when free space on the workspace filesystem drops below this.
#: Overridable per host with ``SIVACOR_DISK_FLOOR_BYTES``.
#:
#: **This is a floor for a *shared* filesystem, and that is its whole
#: justification.** With no scratch volume, ``/var/lib/docker`` and the workspace
#: are one filesystem: a runaway payload does not merely fail its own run, it
#: wedges the whole VM -- the docker daemon starts failing, celery cannot write,
#: and the submission has to be cleaned up by the server-side reaper instead of
#: failing cleanly. Stopping at a floor converts that into one failed job with an
#: explanatory message.
#:
#: On a workspace that has its own filesystem -- a Cinder scratch volume -- none
#: of that follows: filling it fails one run and wedges nothing, which is the
#: outcome the floor exists to manufacture. See :func:`disk_floor_bytes`, and
#: open item 3 of ``development_notes/05_cinder_volumes_plan.md``.
DISK_FLOOR_BYTES = int(
    os.environ.get("SIVACOR_DISK_FLOOR_BYTES", str(5 * 1024**3))
)

#: Container-visible path whose filesystem backs the docker image store.
#:
#: ``cli.info()['DockerRootDir']`` names a *host* path that does not exist inside
#: the worker container, so it cannot be measured directly. ``/`` can: the worker
#: container's own root is an overlay whose ``statvfs`` passes through to the
#: filesystem holding ``/var/lib/docker`` (verified against the host's ``df``).
#:
#: This rests on one standing decision -- **never move ``/var/lib/docker`` onto
#: the scratch volume** (05_cinder_volumes_plan.md's "Do not" block), since the
#: volume is per-submission and the image store is per-VM. The override exists for
#: a host that has moved it anyway.
IMAGE_STORE_PATH = os.environ.get("SIVACOR_IMAGE_STORE_PATH", "/")

#: On a workspace with its own filesystem, reserve this share of it rather than
#: the full :data:`DISK_FLOOR_BYTES`.
#:
#: A constant 5 GiB is 25% of a 20 GB volume and half of a 10 GB one, taken from
#: the researcher's own allowance to guard a hazard that filesystem does not have.
#: A share keeps the reserve proportional, and it is capped by the constant so
#: this can only ever *lower* a floor, never raise one.
WORKSPACE_FLOOR_SHARE = float(os.environ.get("SIVACOR_WORKSPACE_FLOOR_SHARE", "0.1"))

#: RAM held back from the analysis container, for everything else on the worker.
#: Overridable per host with ``SIVACOR_MEMORY_HEADROOM_BYTES``.
#:
#: The disk story above, in memory. An analysis container was previously
#: unlimited, so a hungry payload competed with the celery worker that supervises
#: it -- and won. Measured on 2026-08-11: a Stata run peaked at 29.1 GB of the
#: worker's 29.4 GB, held it for three hours with no swap, and celery's
#: MainProcess stopped answering. The analysis finished with ``exit 0``, but
#: nothing was left alive to advance the chain, so the submission was reaped as
#: "no heartbeat" and the completed work was discarded.
#:
#: Capping the container moves the failure inside the cgroup: the kernel kills
#: the *analysis*, the container exits, ``recorded_run`` raises
#: :attr:`~girder_sivacor.errors.FailureCode.OUT_OF_MEMORY`, and the worker
#: survives to report it. One clearly-explained failed submission instead of a
#: silently lost one.
#:
#: 2 GiB is for celery, the docker daemon, and the OS. It is not generous; it is
#: the smallest amount that has to survive for a failure to be *reportable*.
MEMORY_HEADROOM_BYTES = int(
    os.environ.get("SIVACOR_MEMORY_HEADROOM_BYTES", str(2 * 1024**3))
)

#: Do not cap below this. A limit this small cannot run any analysis image, so
#: setting one would convert "this host is too small" into a confusing
#: out-of-memory report against the researcher's code.
MIN_CONTAINER_MEMORY_BYTES = 2 * 1024**3


def container_memory_limit(mem_total) -> int | None:
    """Bytes to allow the analysis container, or ``None`` to leave it unlimited.

    ``None`` on a host too small to spare the headroom: an uncapped run on a tiny
    dev box is the status quo and merely risky, whereas a 0-byte limit would fail
    every submission instantly.
    """
    if not isinstance(mem_total, int) or mem_total <= 0:
        logger.warning("Docker reported no MemTotal; analysis container uncapped")
        return None
    limit = mem_total - MEMORY_HEADROOM_BYTES
    if limit < MIN_CONTAINER_MEMORY_BYTES:
        logger.warning(
            "Host has %.1f GiB total, too little to reserve %.1f GiB; "
            "analysis container uncapped",
            mem_total / 1024**3,
            MEMORY_HEADROOM_BYTES / 1024**3,
        )
        return None
    return limit


def directory_usage(*paths) -> int:
    """Bytes actually occupied on disk by everything under ``paths``.

    ``st_blocks``, not ``st_size``: the question this answers is "how much room
    did this run need", so a sparse file should count what it costs, and the
    per-file rounding up to a block matters for a package of many small files.
    This is what ``du`` reports, and deliberately not what the uploaded-package
    size bucket reports -- that one is the archive's apparent size.

    Hardlinked files are counted once, again matching ``du``. The inode set is
    only populated for files with more than one link, which in a replication
    package is almost none of them.

    Never raises: this runs inside the poll loop of a job that is otherwise
    fine, and a file vanishing mid-walk (the analysis is writing to this tree
    as we read it) is expected, not exceptional.
    """
    total = 0
    seen_inodes = set()
    stack = []

    # Directories occupy blocks of their own, and ``du`` charges for them. A
    # package of many small directories is measurably bigger than the sum of
    # its files, so counting only files under-reports exactly the shape of
    # payload most likely to fill a disk.
    for path in paths:
        if not path:
            continue
        try:
            stat_result = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        total += stat_result.st_blocks * 512
        if stat.S_ISDIR(stat_result.st_mode):
            stack.append(path)

    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        # A symlink is charged for its own inode -- which is
                        # what it costs, and what ``du`` reports -- but never
                        # followed: one pointing at an ancestor would not
                        # terminate, and one pointing into the tree would be
                        # counted twice.
                        is_dir = entry.is_dir(follow_symlinks=False)
                        stat_result = entry.stat(follow_symlinks=False)
                        if stat_result.st_nlink > 1:
                            inode = (stat_result.st_dev, stat_result.st_ino)
                            if inode in seen_inodes:
                                continue
                            seen_inodes.add(inode)
                        total += stat_result.st_blocks * 512
                        if is_dir:
                            stack.append(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def workspace_usage(submission) -> int:
    """Disk occupied by one submission's scratch directories."""
    return directory_usage(submission.get("workspace_dir"), submission.get("tmp_dir"))


def support_email(submission) -> str:
    """Where this submission's failure messages send the researcher.

    Read from the public settings by ``prepare_submission`` (issue #152). A
    submission that started before that, or whose read failed, falls back to
    the default.
    """
    from ..settings import DEFAULT_SUPPORT_EMAIL

    return submission.get("support_email") or DEFAULT_SUPPORT_EMAIL


# Both disk messages below point at the support address rather than naming
# `resources.disk_gb`, and that is deliberate.
#
# Extra scratch disk is granted per user, and for almost every account the allowance is
# zero -- so naming the field would tell the reader to set something the server will
# refuse. That is the mistake worker sizing made in the other direction: its OOM message
# told researchers to "choose a larger worker size" and shipped an image ahead of the
# picker, naming a control that did not yet exist.
#
# C4 shipped on 2026-08-22, so "there is no UI" is no longer the reason -- but the
# wording does not change, and the reason it does not is worth keeping: the control
# renders *disabled* for an unapproved account and names this same address itself. The
# route is the answer for the reader who has no allowance, and the reader who has one
# already has a control. Both are served by naming the address rather than the field.
#
# The earlier wording here ended "is the only thing that changes this today". True when
# written, false the moment anyone is approved -- and a hedge like "today" still reads as
# a factual claim and does not expire on its own. Naming the request route instead is
# true before C4 and stays true after it.


def workspace_has_own_filesystem(path) -> bool:
    """Whether ``path`` is on a different filesystem from the image store.

    True exactly when a scratch volume is mounted under the workspace. Asked of
    the filesystem rather than of the submission's ``requested_disk_gb`` on
    purpose: what matters is where the bytes actually land, and a worker whose
    layout differs for any other reason should get the same answer.

    Falls back to ``False`` -- i.e. treat the disk as shared, which is the
    conservative direction -- if either path cannot be stat'ed.
    """
    try:
        return os.stat(path).st_dev != os.stat(IMAGE_STORE_PATH).st_dev
    except OSError:
        logger.warning("Could not compare filesystems for %s", path, exc_info=True)
        return False


def disk_floor_bytes(submission) -> int:
    """Free space to keep on this submission's workspace filesystem.

    :data:`DISK_FLOOR_BYTES` when the workspace shares the image store's
    filesystem, because there the floor protects the *VM*. On a scratch volume it
    protects nothing structural -- filling it fails one run cleanly -- so the
    reserve becomes a share of the volume, capped by the constant.

    **What a floor on a volume does and does not buy.** It does leave room for
    ``upload_workspace``, which writes a zip of the project *inside* the
    project's own filesystem (``07_workspace_disk_waste.md``) -- and that peak is
    proportional to the package, which is why a proportional reserve fits it
    better than a constant. It does not *guarantee* that upload: a nearly-full
    20 GB volume needs more headroom than any floor here reserves. The floor is
    not what protects that step, and this docstring is the place that says so.
    """
    if not workspace_has_own_filesystem(submission.get("workspace_dir") or "/tmp"):
        return DISK_FLOOR_BYTES
    total = _workspace_disk_total(submission)
    if not total:
        return DISK_FLOOR_BYTES
    return min(DISK_FLOOR_BYTES, int(total * WORKSPACE_FLOOR_SHARE))


def _workspace_disk_total(submission) -> int | None:
    """Total bytes of the filesystem holding the workspace, or ``None``.

    The disk counterpart of ``MemTotal``, written into ``performance_data`` so a
    peak can be read as a fraction of what was available. On a volume-backed run
    this is the volume; otherwise it is the worker's root disk.

    Same defensive shape as :func:`disk_shortfall`: a run must never fail because
    a *reporting* call could not be made.
    """
    path = submission.get("workspace_dir") or "/tmp"
    try:
        return shutil.disk_usage(path).total
    except OSError:
        logger.warning("Could not determine size of %s", path, exc_info=True)
        return None


def disk_shortfall(submission) -> str | None:
    """Return an explanatory message if the workspace filesystem is nearly full.

    Checked from ``recorded_run``'s existing poll loop rather than by a separate
    watchdog, so it costs nothing extra. Returns ``None`` while there is room.

    The path checked is inside the worker container, but the numbers are the
    host's: the workspace is a bind mount, so ``statvfs`` reports the backing
    filesystem -- which is the scratch volume when there is one, and otherwise
    the one holding ``/var/lib/docker``.
    """
    path = submission.get("workspace_dir") or "/tmp"
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        # Never fail a run because the check itself could not run.
        logger.warning("Could not determine free space for %s", path, exc_info=True)
        return None
    floor = disk_floor_bytes(submission)
    if free >= floor:
        return None
    head = (
        f"Ran out of disk space: {free / 1024**3:.1f} GiB free on the workspace "
        f"filesystem, below the {floor / 1024**3:.1f} GiB floor. "
    )
    granted = submission.get("telemetry_requested_disk_gb")
    if granted:
        # This submission *has* extra scratch disk, so telling it to ask for
        # extra scratch disk would be nonsense -- the same stale-copy failure as
        # naming a control that does not exist, in the other direction. Name the
        # size it was given, because that is the number to raise.
        return head + (
            f"This ran with {granted} GB of extra scratch disk and filled it. The "
            "replication package plus everything your code writes must fit there. "
            "Reduce the size of the package, or contact "
            f"{support_email(submission)} about a larger allowance."
        )
    return head + (
        "The replication package plus its outputs and the analysis image must fit in "
        "the worker's disk. Reduce the size of the package, or contact "
        f"{support_email(submission)} about extra scratch disk."
    )


#: Multiplier from a registry manifest's *compressed* layer total to bytes on
#: disk. Overridable per host with ``SIVACOR_IMAGE_ON_DISK_MULTIPLIER``.
#:
#: A manifest reports the size of each compressed layer blob; what lands in
#: ``/var/lib/docker`` is those layers extracted, and every layer that rewrites a
#: file from a lower one is stored in full again.
#:
#: **3.5, raised from 2.5 on 2026-08-22 because 2.5 was measured to be an
#: UNDER-estimate.** Measured on a purpose-built `m3.medium` running
#: `Featured-Ubuntu24` and `apt-get install docker.io` exactly as
#: ``worker-cloud-init.sh`` does -- so, a worker in every respect that matters:
#:
#: ===================================  ==========  =========  =====
#: image                                compressed  footprint  ratio
#: ===================================  ==========  =========  =====
#: ``dynare:6.1-R2024a``                6.16 GiB    21.00 GiB  3.41x
#: ``rocker/r-ver:4.6.1``               0.34 GiB     1.26 GiB  3.69x
#: ``stata19-mp:2026-06-03``            0.52 GiB     1.73 GiB  3.33x
#: ``stata19_5-mp-i-python:2026-06-03`` 0.89 GiB     2.68 GiB  3.01x
#: ===================================  ==========  =========  =====
#:
#: "Footprint" is the **free-space delta on the image store filesystem**, which is
#: the quantity this check actually compares against, corroborated by
#: ``docker system df -v`` (22.5 GB and 1.35 GB). Transient peak equalled the
#: resting footprint -- sampled every 2 s across a 141 s pull -- so there is no
#: extra headroom to reserve for the pull itself.
#:
#: **Why it is so much more than "extracted layers".** Workers run docker.io 29,
#: whose default image store is containerd's (`io.containerd.snapshotter.v1`,
#: confirmed on the same VM). That keeps the compressed blobs in the content store
#: *and* materialises a snapshot per layer, so a rewritten file is stored in the
#: blob, in its own layer's snapshot, and again in the layer above.
#:
#: **The asymmetry that justified 2.5 has flipped.** It said over-estimating
#: refuses a pull that would have fitted while under-estimating "merely lets the
#: pull fail the way it does today" -- true when a failed pull was mislabelled
#: ``image_pull_failed``. Since C0.1, ENOSPC is labelled ``out_of_disk`` correctly,
#: so the cost of under-estimating is now a *correct* failure 141 seconds and a
#: whole image download later, and the cost of over-estimating is a fast refusal.
#: Catching it early is worth more than it used to be.
#:
#: **All three families are now measured** (Stata added 2026-08-22, same
#: method, same gate). 3.5 covers dynare's 3.41 -- the family responsible for every
#: ENOSPC failure here and the one with by far the largest absolute error -- and
#: Stata's 3.01-3.33, with a small margin over each. It sits 0.19 below rocker's
#: 3.69, where that gap is 0.06 GiB of a 1.26 GiB image and cannot decide anything.
#:
#: Note the ratio *falls* as an image grows (3.69 -> 3.33 -> 3.01 -> 3.41), because
#: the per-layer duplication that drives it depends on how much each layer rewrites
#: rather than on total size. So a single multiplier is the right shape here; what it
#: cannot absorb is a family whose *compressed* entry is wrong, which is a separate
#: table and a separate failure -- see :data:`_IMAGE_FAMILY_COMPRESSED_GB`.
IMAGE_ON_DISK_MULTIPLIER = float(
    os.environ.get("SIVACOR_IMAGE_ON_DISK_MULTIPLIER", "3.5")
)

#: Fragments docker uses when a write fails for want of space. Matched
#: case-insensitively against the pull's free-form error string.
#:
#: Matching text is unpleasant and it is the only option: the streaming pull API
#: yields an ``error`` string, not an errno, and the alternative is to keep
#: reporting these as registry failures. Kept narrow on purpose -- a false
#: positive here relabels a genuine registry problem as a disk problem and sends
#: the researcher to shrink a package that was never too big.
_OUT_OF_SPACE_FRAGMENTS = (
    "no space left on device",
    "not enough space",
    "insufficient space",
    "write /var/lib/docker",  # the ENOSPC path docker reports on layer registration
)


def _is_out_of_space(error_text) -> bool:
    """Whether a pull's error string says the disk filled, rather than the registry.

    See :data:`_OUT_OF_SPACE_FRAGMENTS` for why this is textual.
    """
    if not error_text:
        return False
    lowered = str(error_text).lower()
    return any(fragment in lowered for fragment in _OUT_OF_SPACE_FRAGMENTS)


#: Compressed registry size per image family, in GiB, read from Docker Hub
#: 2026-08-21. Multiplied by :data:`IMAGE_ON_DISK_MULTIPLIER` to estimate what a
#: cold pull costs on disk.
#:
#: Measured, not guessed: ``dynare/dynare:6.1-R2024a`` 6.2, ``:5.5-R2023a`` 6.3,
#: ``rocker/geospatial:4.3.2`` 1.5, ``rocker/r-ver:4.6.1`` 0.3,
#: ``dataeditors/stata19-mp:2026-06-03`` 0.5, ``dataeditors/stata16:2023-06-13``
#: 0.4 (Stata was then published as ``dataeditors``). Each entry below takes the
#: **largest** tag seen in that family, because the check's job is to catch the
#: case that will not fit.
#:
#: **The spread is the point, and it is why only one family has ever caused this
#: failure.** dynare is ~5x a Stata image on disk: 6.2 GiB against ~1.2 GiB. All
#: four of the production pull failures this check was written for were dynare, and
#: a Stata pull essentially cannot cause one.
#:
#: **Refined 2026-08-22 (C5.3), and the multiplier survives the scrutiny.** Measured
#: unpack ratios, same tag on both sides: dynare 6.16 GiB compressed -> 6.21 GiB
#: unpacked (**1.01x** -- an already-compressed MATLAB runtime), rocker/r-ver 2.58x,
#: Stata 2.26-2.82x. Taken alone that made 2.5x look 2.5x too pessimistic for
#: dynare, and a per-family ratio looked like the fix.
#:
#: **It is not, because the fleet keeps both copies.** Workers install docker.io 29,
#: whose default image store is containerd's: compressed blobs stay in the content
#: store *and* the unpacked snapshot is created, so a resting footprint is roughly
#: compressed + unpacked -- ~12.4 GiB for dynare, not 6.2. That is why
#: ``ImageSize`` (which reports only the content-store half; see recorded_run) reads
#: so much smaller than the disk it costs, and it is independent corroboration of
#: pull_image's long-standing "~15 GB" figure rather than a refutation of it.
#:
#: **The measurement was then taken, and it says 3.41x for dynare** -- 6.16 GiB
#: compressed becomes a **21 GiB** footprint, because the containerd store keeps the
#: blobs *and* a snapshot per layer. So neither reading above was right: 2.5x was not
#: too pessimistic, it was too *optimistic*. :data:`IMAGE_ON_DISK_MULTIPLIER` carries
#: the numbers and how they were obtained.
#:
#: A family with no entry is **not** pre-checked -- see :func:`image_on_disk_estimate`
#: for why guessing high is the worse error. Per-tag figures are available live from
#: ``https://hub.docker.com/v2/repositories/<repo>/tags/<tag>`` (``full_size``) if
#: this table ever proves too coarse; it is deliberately not called at run time,
#: because a registry lookup in the run path is a new way for a run to fail.
_IMAGE_FAMILY_COMPRESSED_GB = {
    "dynare": 6.3,
    "rocker": 1.5,
    # 0.9, not the 0.5 this held until 2026-08-22. The table's own rule is "the
    # largest tag seen in that family", and 0.5 had stopped satisfying it:
    # stata19_5-mp-i-python:2026-06-03 is 0.89 GiB compressed, so the
    # family's biggest image was being estimated at 1.75 GiB against a measured
    # 2.68 GiB footprint. Small in absolute terms against a 5 GiB floor, and the
    # same class of error as the multiplier it multiplies.
    #
    # The cost of the correction is over-estimating the *smaller* Stata images by
    # ~1.3 GiB, which is affordable precisely because Stata footprints are small:
    # the check has ~6 GiB of slack in the cases where a Stata pull is decided.
    #
    # Measured under ``dataeditors``, the namespace Stata was published under
    # then (see STATA_NAMESPACES); rechecked 2026-11-07 under ``sscng``, where
    # the same tag is 0.89 GiB too.
    "sscng": 0.9,
    # SIVACOR's own Julia images, keyed on the namespace after image_family()
    # strips the ``ghcr.io`` host -- see that function for why the host must go.
    #
    # Measured 2026-09-16 from the registry manifests, largest tag in the family:
    # julia1.13:1.13.0-20260916 is 0.343 GiB compressed, julia1.11 0.333,
    # julia1.10 0.209. Rounded up, because the rule above is "the largest tag"
    # and the check exists to catch what will not fit.
    #
    # **Julia has the highest unpack ratio of any family here, and the shared
    # multiplier under-estimates it.** 0.343 GiB compressed unpacks to 1.163 GiB
    # (3.39x, against dynare's 1.01x and rocker's 2.58x -- Julia ships a great
    # many small source files, which compress far better than a MATLAB runtime).
    # With the containerd store keeping both copies, a worker's resting
    # footprint is ~1.51 GiB, i.e. 4.39x compressed, where
    # IMAGE_ON_DISK_MULTIPLIER estimates 3.5x = 1.40 GiB.
    #
    # Left alone deliberately. The shortfall is ~0.1 GiB against a 5 GiB floor,
    # it errs in the safe direction (under-estimating lets a pull proceed; the
    # docstring on image_on_disk_estimate explains why over-estimating is the
    # worse mistake), and Julia is by a wide margin the smallest family -- 1.5
    # GiB against dynare's 21. It would matter only if these images ever grew,
    # which they would if a package cache were baked back in.
    "sivacor": 0.4,
}


def image_family(image_reference: str) -> str:
    """The namespace key :data:`_IMAGE_FAMILY_COMPRESSED_GB` is keyed by.

    A bare Docker Hub reference starts with its namespace -- ``sscng``,
    ``rocker``, ``dynare`` -- but a registry-qualified one starts with the
    *host*, so ``ghcr.io/sivacor/julia1.11`` would key on ``ghcr.io``: a
    registry, not a family. An entry under that key would then claim to know the
    size of every GHCR image SIVACOR ever adds, whatever it contained.

    A leading host is a first segment carrying a ``.`` or a ``:``, which is how
    the OCI spec itself tells a registry from a namespace.
    """
    parts = str(image_reference).split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0]):
        parts = parts[1:]
    return parts[0].lower()


def image_on_disk_estimate(cli, image_reference) -> tuple[int, str] | None:
    """Estimate what pulling ``image_reference`` will add to the disk.

    Returns ``(bytes, how)`` where ``how`` names the basis, so the researcher-facing
    message can say which it was -- an estimate presented as a measurement is worse
    than no estimate. ``None`` means no basis could be established, and the caller
    must then let the pull proceed: a check that cannot run must never fail a run,
    the same rule :func:`disk_shortfall` follows.

    Zero is a meaningful answer, not a missing one: an image already present locally
    costs nothing to "pull". That case matters more than it looks -- a worker part
    way through a multi-stage submission already has the image, and refusing its
    second stage for want of space it does not need would be a regression invented
    by this check.

    **An unknown family returns ``None`` rather than a default.** The two ways to be
    wrong are not symmetric. Guessing high refuses a pull that would have fitted,
    which the researcher experiences as being wrongly told their package is too big
    -- and there is no way for them to disprove it. Guessing low, or declining to
    guess, merely leaves the pull to fail as it does today, which
    :func:`_is_out_of_space` now labels correctly anyway. So this check only ever
    speaks up about families whose size is known.
    """
    try:
        cli.images.get(image_reference)
    except docker.errors.ImageNotFound:
        pass
    except Exception:
        logger.warning(
            "Could not check whether %s is present locally",
            image_reference,
            exc_info=True,
        )
    else:
        return 0, "already present locally"

    family = image_family(image_reference)
    compressed_gb = _IMAGE_FAMILY_COMPRESSED_GB.get(family)
    if compressed_gb is None:
        logger.info(
            "No recorded size for image family %r, so the pull is not pre-checked",
            family,
        )
        return None
    return (
        int(compressed_gb * 1024**3 * IMAGE_ON_DISK_MULTIPLIER),
        (
            f"{compressed_gb:g} GiB compressed for {family} images, "
            f"at {IMAGE_ON_DISK_MULTIPLIER:g}x on disk"
        ),
    )


#: How often to put a progress line in the job log while a long step runs.
#: Deliberately much coarser than the heartbeat: each one is an updateJob, which
#: fires ``jobs.job.update.after`` server-side, whereas the heartbeat writes
#: straight to the collection.
PROGRESS_LOG_INTERVAL = 120


def distinct_images(stages) -> list[str]:
    """The ``image:tag`` references a submission needs, deduplicated, in order.

    By reference and not by stage: a submission with eight stages and two
    distinct images needs two pulls, and the whole point of front-loading is
    that it stops asking the registry the same question eight times.

    Order is first-appearance rather than sorted, so the job log reads in the
    order the researcher wrote their workflow.
    """
    seen = {}
    for stage in stages or []:
        reference = f"{stage['image_name']}:{stage['image_tag']}"
        seen.setdefault(reference, None)
    return list(seen)


def image_set_shortfall(cli, submission, image_references) -> str | None:
    """Explain why this submission's images cannot all be pulled here.

    **Why this exists as a separate check from** :func:`disk_shortfall`. That
    one runs inside ``recorded_run``'s poll loop, which does not exist until a
    container is running -- so a pull that exhausts the disk could never reach
    it, and surfaced instead as ``IMAGE_PULL_FAILED`` naming the image. Four
    production submissions failed that way on 2026-08-20/21, all of them
    ``>5GB`` packages pulling a ~15 GB dynare image onto a 60 GB root disk
    already holding their extracted workspace. The record said the image could
    not be fetched, which reads as *our* registry problem and sent nobody to
    look at disk. See ``development_notes/05_cinder_volumes_plan.md`` C0.1. The
    permanent consequence of that misattribution: ``out_of_disk`` had never been
    recorded, so any before/after comparison across C0 has to read the *old*
    side as ``image_pull_failed`` on large packages.

    **The sum is what this adds over the per-image check it replaced.** Checking
    one image at a time against free space *at that moment* passes a set that
    never fitted: for a submission whose workspace shares the root filesystem --
    most of them -- the workspace has grown by stage 6, so the free space a
    later pull sees is smaller than what stage 1 saw. Four checks pass and the
    fifth fails, for a reason that was knowable before the run started.

    **An unknown family contributes nothing to the sum, which makes this a
    lower bound.** :func:`image_on_disk_estimate` returns ``None`` for a family
    it has no recorded size for, on purpose, and the two ways to be wrong are
    not symmetric: guessing high refuses a pull that would have fitted, which
    the researcher experiences as being wrongly told their package is too big
    and has no way to disprove. Guessing low leaves the pull to fail as it does
    today, which :func:`_is_out_of_space` labels correctly anyway. So an unknown
    image makes this check quieter, never louder -- a submission with one still
    runs, exactly as it does per-stage today.

    Returns ``None`` to proceed, including when nothing could be established.
    """
    needed = 0
    bases = []
    for reference in image_references:
        estimate = image_on_disk_estimate(cli, reference)
        if estimate is None:
            logger.info(
                "No recorded size for %s, so it is left out of the pre-check sum",
                reference,
            )
            continue
        size, how = estimate
        if not size:
            continue  # already present locally; costs nothing to "pull"
        needed += size
        bases.append(f"{reference} ({how})")
    if not needed:
        return None

    # **The images land where the image store is, not where the workspace is**,
    # and on a volume-backed submission those are different filesystems.
    # Checking the workspace there would read the volume's free space -- large
    # and nearly empty -- and clear a set that has to fit on the root disk.
    # That blindness would only show up for exactly the submissions the volume
    # feature exists for. See open item 3 of 05_cinder_volumes_plan.md.
    workspace = submission.get("workspace_dir") or "/tmp"
    shared = not workspace_has_own_filesystem(workspace)
    measured = workspace if shared else IMAGE_STORE_PATH
    try:
        free = shutil.disk_usage(measured).free
    except OSError:
        logger.warning("Could not determine free space for %s", measured, exc_info=True)
        return None

    floor = disk_floor_bytes(submission) if shared else 0
    if free >= needed + floor:
        return None

    # The message names the sum and then its parts. One image's figure alone
    # would be the wrong number to act on -- it is the total that does not fit,
    # and a researcher told only about the largest image would shrink the wrong
    # thing.
    detail = "; ".join(bases)
    head = (
        f"Not enough disk space for this submission's analysis images: "
        f"{free / 1024**3:.1f} GiB free, but the {len(bases)} image(s) it uses "
        f"need about {needed / 1024**3:.1f} GiB together"
    )
    if shared:
        return (
            f"{head} plus a {floor / 1024**3:.1f} GiB working reserve, on the "
            f"workspace filesystem. Sizes: {detail}. The replication package, "
            "its outputs and the analysis images all share this worker's disk, "
            "and together they do not fit. Reduce the size of the package -- "
            "or, if this work genuinely needs more room than one worker has, "
            f"contact {support_email(submission)} about extra scratch disk."
        )
    # The scratch volume is not the constraint here and the package is not the
    # problem, so neither is mentioned: the software images alone do not fit the
    # worker's own disk, which is nothing the researcher can act on.
    return (
        f"{head}, on the worker's own disk. Sizes: {detail}. Your extra scratch "
        "disk holds the replication package and is not what is short -- the "
        "software images are unpacked onto the worker itself. Please contact "
        f"{support_email(submission)}."
    )


class ProgressBeat:
    """Rate-limited liveness ticker for a long, quiet pipeline step.

    **Why every long step needs one.** The server's liveness signal is
    ``max(meta.heartbeat, job.updated, job.created)`` measured against
    ``sivacor.heartbeat_timeout`` (30 min on production). Only
    :func:`recorded_run` ticks ``meta.heartbeat``, so every step *outside* a
    container run is silent for its whole duration, and a step that outlasts the
    threshold is reaped as a lost worker.

    **Ticks are driven by progress, never by a clock of their own.** This is a
    deliberate constraint, not an implementation detail: :meth:`tick` is called
    from inside the work, e.g. a file written, a chunk uploaded, so a step that
    stops making progress stops beating and is still reaped on schedule. A
    background thread beating on process liveness would cover the same steps
    with one line, and would also mean a worker wedged mid-step never gets
    reaped at all, burning to ``sivacor.max_runtime`` (168 h) instead of failing
    in 30 minutes.

    Call :meth:`tick` as often as is convenient -- it is a monotonic clock read
    until an interval has elapsed, so a per-chunk or per-file call site is fine.

    :param log_message: optional zero-argument callable returning the progress
        line for the job log. Called only when a line is actually due, so it may
        be as expensive as formatting a count. ``None`` means heartbeat only.
    """

    def __init__(
        self,
        api,
        job_id,
        log_message=None,
        interval=HEARTBEAT_INTERVAL,
        log_interval=PROGRESS_LOG_INTERVAL,
    ):
        self.api = api
        self.job_id = job_id
        self.log_message = log_message
        self.interval = interval
        self.log_interval = log_interval
        self._last_beat = self._last_log = time.monotonic()

    def tick(self):
        """Beat if the interval has elapsed. Never raises."""
        now = time.monotonic()
        if now - self._last_beat >= self.interval:
            self._last_beat = now
            try:
                self.api.heartbeat(self.job_id)
            except Exception:
                # Best effort on purpose: a submission that is running fine must
                # not be killed because one ping lost a race with a proxy
                # restart. Missing several in a row is what the reaper acts on.
                logger.warning("Heartbeat during a long step failed", exc_info=True)
        if self.log_message is not None and now - self._last_log >= self.log_interval:
            self._last_log = now
            try:
                self.api.update_job(self.job_id, log=self.log_message() + "\n")
            except Exception:
                logger.warning("Progress report during a long step failed", exc_info=True)

    def on_upload_progress(self, _info):
        """Adapter for ``girder_client``'s ``progressCallback``.

        It passes a ``{"current": ..., "total": ...}`` dict once per 64 MiB
        chunk; the figures are already in the log line the caller supplies, so
        they are discarded here rather than threaded through.
        """
        self.tick()


#: Seconds to wait between image-pull attempts. One entry per *retry*, so a
#: pull is attempted ``len() + 1`` times and the worst case adds 50 s of sleep.
#:
#: **Sized against the liveness contract, not against the registry.** The
#: server reaps on ``max(meta.heartbeat, job.updated, job.created)`` versus
#: ``sivacor.heartbeat_timeout`` (30 min on production), and a retry *sleep* is
#: by definition not progress, so :class:`ProgressBeat` cannot tick through one
#: without breaking its own rule. Two honest options existed and the cheap one
#: was taken: keep the total short enough that no beat is needed. 50 s is 2.8 %
#: of the threshold, which leaves the constraint intact rather than arguing an
#: exception to it -- see :func:`pull_image` for the argument.
#:
#: A transient fault that outlives a minute is not transient. Raising this is
#: not a free knob: it trades the reaper's guarantee for a longer wait on a
#: failure that is, by then, probably not going to clear.
PULL_RETRY_BACKOFF = (5, 15, 30)

#: Failures that another attempt cannot fix, matched against the registry's or
#: daemon's own text. Textual for the same reason
#: :data:`_OUT_OF_SPACE_FRAGMENTS` is: docker reports these as free-form strings
#: and there is no structured field to read.
#:
#: ``toomanyrequests`` is here, which is the one entry worth arguing about. A
#: rate limit *is* transient in principle, but Docker Hub's anonymous window is
#: six hours against a 50-second budget -- so retrying cannot clear it and only
#: delays telling someone what is wrong. If SIVACOR ever pulls from a registry
#: with a seconds-long limit, this is the line to revisit.
_PERMANENT_PULL_FRAGMENTS = (
    "manifest unknown",
    "repository does not exist",
    "pull access denied",
    "unauthorized",
    "authentication required",
    "requested access to the resource is denied",
    "toomanyrequests",
)


def _is_retryable_pull_failure(error_text, status_code) -> bool:
    """Whether a failed pull is worth attempting again.

    **The default is yes, and that asymmetry is the whole design.** Guessing
    wrong in the retry direction costs a researcher under a minute. Guessing
    wrong the other way costs them the entire run: SIVACOR does not checkpoint
    and resume -- a TRO certifies one supervised in-situ execution, and a
    resumed run is two with an unsupervised gap no ``trov:TRSCapability``
    covers -- so a pull that dies at stage 5 throws away stages 1 to 4 as well.
    On 2026-10-12 that was 50 h 39 m and 199.9 CPU-hours against one failed DNS
    lookup. A minute versus fifty hours is not a close call, so this declines to
    retry only what it can affirmatively name as permanent.

    A 4xx is the daemon saying the request itself is wrong -- an unknown tag, a
    private package nobody logged in for -- and no number of attempts makes it
    right. 408 is the exception: a request timeout is the server saying *try
    again*. Anything else, including every 5xx, is assumed worth another go.
    """
    if status_code is not None and 400 <= status_code < 500 and status_code != 408:
        return False
    lowered = str(error_text or "").lower()
    return not any(fragment in lowered for fragment in _PERMANENT_PULL_FRAGMENTS)


def _pull_failure(image_reference, error_text) -> SubmissionError:
    """Build the right :class:`SubmissionError` for a failed pull.

    Returns rather than raises, so the caller can ``raise ... from exc`` and
    keep the daemon's traceback attached -- the frames are what a post-mortem
    reads, and they are the only record of *which* remote call failed.

    **Disk is tested first, and that order is the whole point.** A daemon error
    that is really ENOSPC must report ``OUT_OF_DISK``; calling it a registry
    problem is exactly the misattribution C0.1 was written to end (see
    :func:`image_set_shortfall`), and it would be a poor trade to close that
    door and reopen it as a window.

    Both ways a pull can fail come through here -- an event carrying ``error``
    and a raised ``APIError`` -- so there is one classification rather than two
    that can drift apart.
    """
    if _is_out_of_space(error_text):
        # No detail: OUT_OF_DISK has no entry in telemetry's _DETAIL_VALIDATORS,
        # so one would be dropped server-side anyway. The free-space figure would
        # be defensible there -- it is a machine fact of the same class as
        # OUT_OF_MEMORY's cap -- but adding it is a deliberate telemetry change
        # with a privacy argument attached, and not part of C0.
        return SubmissionError(
            FailureCode.OUT_OF_DISK,
            f"Ran out of disk space while pulling {image_reference}. The "
            "replication package, its outputs and the analysis image all "
            "share this worker's disk, and together they did not fit. "
            f"Docker reported: {error_text}",
        )
    # Infrastructure, not user error: a registry timeout, a rate limit or a
    # worker that cannot resolve DNS must not read as "your replication package
    # is broken" -- so the message says so outright rather than leaving the
    # researcher to infer it from a stack of registry jargon.
    #
    # The daemon's and registry's own text is free-form and goes no further than
    # the job log; the record keeps the image reference, which is allow-listed.
    return SubmissionError(
        FailureCode.IMAGE_PULL_FAILED,
        f"Failed to pull the analysis image {image_reference}. This is a "
        "problem with our infrastructure or with the image registry, not with "
        f"your replication package. Docker reported: {error_text}",
        detail=image_reference,
    )


def _note(api, job_id, message):
    """Write one line to the job log. Never raises.

    ``api.update_job`` is a Girder ``PUT`` ending in ``raise_for_status()``, so
    an unguarded call is a remote call on the run's critical path -- which is
    the shape of the 2026-09-18 incident, where a 502 on a log flush killed a
    healthy run. Narration is never worth a submission, and it would be a poor
    joke for the retry loop below to die reporting that it had recovered.
    """
    try:
        api.update_job(job_id, log=message + "\n")
    except Exception:
        logger.warning("Could not write a pull line to the job log", exc_info=True)


def _attempt_pull(cli, beat, image_reference, layers):
    """Run one pull to completion. Returns ``None``, or a failure triple.

    A failure is ``(text, status_code, exc)``: the text docker gave, the
    daemon's HTTP status when it raised rather than streamed, and the original
    exception so the caller can chain it. Returning rather than raising is what
    keeps the status, and the status is what tells a 404 apart from a 500.

    ``layers`` is **mutated in place**, not returned, because
    :func:`pull_image`'s progress line closes over it: a fresh set per attempt
    would leave the job log reporting "0 layers seen" for the whole pull. It is
    cleared on entry, so a retry counts from zero rather than accumulating.
    """
    layers.clear()
    try:
        for event in cli.api.pull(image_reference, stream=True, decode=True):
            if not isinstance(event, dict):
                continue
            if event.get("error"):
                return event["error"], None, None
            if event.get("id"):
                layers.add(event["id"])

            beat.tick()
    except docker.errors.APIError as exc:
        return str(exc), exc.status_code, exc
    return None


def pull_image(cli, api, submission, image_reference, beat=None):
    """Pull an image while keeping the submission visibly alive.

    ``images.pull()`` blocks and emits nothing. Analysis images are pulled on
    demand rather than baked into the worker image, and a cold dynare pull is
    **21 GiB on disk** (measured 2026-08-22; this docstring said ~15 GB, which was
    itself an under-estimate -- see :data:`IMAGE_ON_DISK_MULTIPLIER`), so that
    silence can run for many minutes. Meanwhile the
    server's liveness signal is ``max(meta.heartbeat, job.updated,
    job.created)`` measured against ``sivacor.heartbeat_timeout`` (default 30
    min) -- so a large enough pull races the reaper, and losing that race shows
    up to the researcher as their own submission failing.

    Streaming the low-level API gives progress events to tick the heartbeat on;
    :class:`ProgressBeat` is the shared rate-limiter, and the same one now
    guards ``create_workspace`` and ``upload_workspace``.

    Three traps this deliberately handles:

    * ``cli.api.pull(stream=True)`` does **not** raise on a *registry* failure
      the way ``images.pull()`` does -- it yields an event carrying ``error``.
      Left unchecked, a failed pull would look like success here and resurface
      as a confusing ImageNotFound from ``containers.create`` further down.
    * **It does raise on a *daemon* failure, and that is the other half.**
      ``docker/api/image.py`` ends ``pull()`` with ``self._raise_for_status()``,
      so any 4xx/5xx from the daemon becomes an ``APIError`` out of the
      generator's **first iteration** -- before any event, before any
      ``beat.tick()``, and before the branch above could ever see it. For as
      long as that went uncaught the whole family was unreachable: the exception
      escaped to ``submission_task``'s generic handler and ``errors.classify()``
      recorded it as ``unexpected``/``APIError``, the code reserved for *our own
      defects*, with only the class name kept. On 2026-10-12 that cost a run
      50 h 39 m and 199.9 CPU-hours and told the researcher nothing true about
      why; the one earlier instance could not even be compared against it. Only
      ``APIError`` is caught, not ``DockerException`` -- "the daemon answered
      with an error" is a pull failure, while a docker-py bug or a broken socket
      is a platform defect and ``unexpected`` is the honest code for those.
    * a heartbeat is best-effort; a failed ping must not fail the run, or a
      transient Girder blip would kill a pull that is going fine.

    All three live *inside* this function on purpose. The pull is expected to
    move to the front of the run (#130), and a fix sitting around the call site
    in :func:`recorded_run` would not survive the move.

    **Transient failures are retried** on :data:`PULL_RETRY_BACKOFF`, and two
    decisions about that are worth stating rather than leaving to be inferred.

    *The backoff does not tick the heartbeat.* :class:`ProgressBeat`'s rule is
    that ticks are driven by progress and never by a clock, so that a step which
    stops progressing stops beating and is still reaped on schedule. A sleep is
    not progress. Rather than argue an exception for this one case, the retry
    budget is kept small enough not to need one: 50 s of sleep against a 30-min
    threshold, so even a sequence of instant failures -- the 2026-10-12 DNS
    failure took 7.9 s -- stays under 80 s of silence. The constraint survives
    intact, which is worth more than three extra attempts.

    *Cancellation is not observed inside a single pull.*
    :class:`CancelWatcher` is consulted every ``CHECKIN_INTERVAL`` while a
    container runs, and a pull has no container, so a cancel pressed during one
    is not acted on until that image finishes. :func:`prefetch_images` closes
    most of the window by polling *between* images; what is left is one image's
    pull, which is the irreducible part without teaching the docker client to
    abort a transfer.

    ``beat`` lets a caller supply its own :class:`ProgressBeat` so that a run of
    pulls shares one. :func:`prefetch_images` does that: a sequence of fast
    no-op pulls followed by a slow one must not lose its liveness between them,
    and a fresh beat per image restarts the interval each time.
    """
    job_id = submission["job_id"]
    layers = set()
    if beat is None:
        beat = ProgressBeat(
            api,
            job_id,
            log_message=lambda: (
                f"Still pulling {image_reference} ({len(layers)} layers seen)"
            ),
        )

    attempts = len(PULL_RETRY_BACKOFF) + 1
    for attempt in range(1, attempts + 1):
        failure = _attempt_pull(cli, beat, image_reference, layers)
        if failure is None:
            msg = f"Pulled {image_reference} ({len(layers)} layers)"
            if attempt > 1:
                # Say so. A pull that silently took three tries is a registry
                # problem nobody will ever investigate.
                msg += f", on attempt {attempt} of {attempts}"
            _note(api, job_id, msg)
            logger.info(msg)
            return

        text, status_code, exc = failure
        # The event path and the exception path classify identically -- see
        # _pull_failure, which also explains why disk is tested before registry.
        error = _pull_failure(image_reference, text)

        # Three ways to stop. Out of disk is deterministic and a second attempt
        # burns the partial pull again; a permanent failure cannot be fixed by
        # repetition; and the budget is the budget.
        last = attempt == attempts
        if (
            error.code is FailureCode.OUT_OF_DISK
            or not _is_retryable_pull_failure(text, status_code)
            or last
        ):
            if last and attempt > 1:
                _note(
                    api,
                    job_id,
                    f"Giving up on {image_reference} after {attempts} attempts.",
                )
            # `from exc` deliberately: the daemon's frames are the only record
            # of which remote call failed, and a post-mortem reads them. The
            # streamed-event path has no exception to chain.
            if exc is not None:
                raise error from exc
            raise error

        delay = PULL_RETRY_BACKOFF[attempt - 1]
        _note(
            api,
            job_id,
            f"Could not pull {image_reference} (attempt {attempt} of "
            f"{attempts}); retrying in {delay}s. Docker reported: {text}",
        )
        logger.warning(
            "Pull of %s failed on attempt %d/%d; retrying in %ds",
            image_reference,
            attempt,
            attempts,
            delay,
        )
        time.sleep(delay)


def assert_image_present(cli, image_reference):
    """Fail legibly if an image fetched before the run has gone missing.

    Every image is pulled once up front, so by the time a stage runs this is
    expected to be free and silent. It is here for the case where it is not --
    an operator pruning a busy worker, a daemon restart that loses the store --
    because the alternative is an ``ImageNotFound`` raised out of
    ``containers.create``, which points nowhere near the cause.

    ``IMAGE_PULL_FAILED`` rather than a code of its own: the detail validator
    already accepts an image reference, the researcher's situation is identical
    (an image we were supposed to supply is not there), and a new permanent
    enum member for a case nobody has yet observed is not worth the telemetry
    churn. The message is what distinguishes it, and the message says the image
    was fetched and then vanished.
    """
    try:
        cli.images.get(image_reference)
    except docker.errors.ImageNotFound as exc:
        raise SubmissionError(
            FailureCode.IMAGE_PULL_FAILED,
            f"The analysis image {image_reference} was fetched successfully "
            "before this run started but is no longer on the worker. This is a "
            "problem with our infrastructure, not with your replication "
            "package.",
            detail=image_reference,
        ) from exc


def prefetch_images(cli, api, submission, checkin=None) -> bool:
    """Fetch every image this submission needs, once, before any stage runs.

    Returns ``False`` if the submission was cancelled part way through, in
    which case the caller abandons the chain; ``True`` once every image is on
    the worker.

    **Why this is not done lazily per stage.** On 2026-10-12 a production
    submission ran 50 h 39 m, completed 4 of 8 stages with every one exit 0,
    and died 7.9 s into stage 5 when the worker's docker daemon could not
    resolve ``registry-1.docker.io``. The image was already on that worker,
    pulled for stages 1 and 3, so the best possible outcome of the manifest
    ``HEAD`` that ended the run was *"up to date"*. There is no resume -- a TRO
    certifies one supervised in-situ execution -- so a failure's cost is the
    run's full elapsed time, which makes *where in the run a failure can occur*
    a design parameter rather than an implementation detail.

    Three things follow from doing it here:

    * a registry or DNS failure lands at minute zero, where it costs seconds
      rather than 199.9 CPU-hours;
    * the disk pre-check becomes a sum computed once, against the free space
      that actually exists before the workspace has grown -- see
      :func:`image_set_shortfall`;
    * each stage's recorded ``ImageRepoDigests`` is identical **by
      construction**. ``rocker`` and Stata tags are mutable upstream,
      unlike the immutable-tag discipline SIVACOR holds itself to for its own
      images (10-D11), and re-pulling before each stage is the only thing that
      can make two stages of one run record different digests for the same
      declared image.

    The pull stays inside the supervised run; it moves earlier, not outside, so
    nothing about what the TRS warrants changes.

    ``checkin`` is consulted **between** images, which is as much of the
    cancellation gap as can be closed without teaching docker to abort a
    transfer in flight. Front-loading makes that gap matter more than it did --
    every image is fetched in one uninterrupted run rather than one per stage --
    so a cancel pressed during a cold two-image fetch now waits for at most one
    image instead of all of them.
    """
    job_id = submission["job_id"]
    references = distinct_images(submission.get("stages"))
    if not references:
        return True

    if shortfall := image_set_shortfall(cli, submission, references):
        raise SubmissionError(FailureCode.OUT_OF_DISK, shortfall)

    total = len(references)
    # One beat for the whole run of pulls, not one per image: a fresh beat
    # restarts its interval, so a sequence of fast no-op pulls followed by a
    # slow one would reset the clock just before the only part that needs it.
    progress = {"index": 0, "reference": None}
    beat = ProgressBeat(
        api,
        job_id,
        log_message=lambda: (
            f"Still fetching analysis images "
            f"({progress['index']} of {total}: {progress['reference']})"
        ),
    )

    for index, reference in enumerate(references, start=1):
        if checkin is not None and checkin.poll():
            _note(api, job_id, "Cancelled while fetching analysis images.")
            return False
        progress["index"] = index
        progress["reference"] = reference
        _note(api, job_id, f"Fetching analysis image {index} of {total}: {reference}")
        pull_image(cli, api, submission, reference, beat=beat)

    _note(api, job_id, _free_space_note(submission))
    return True


def _free_space_note(submission) -> str:
    """One line saying what is left after the images have landed.

    Asked for on #130 by the AEA side, and it is the figure an operator wants
    when a later stage runs out anyway: it says whether the images or the
    researcher's own outputs were what filled the disk.
    """
    workspace = submission.get("workspace_dir") or "/tmp"
    shared = not workspace_has_own_filesystem(workspace)
    measured = workspace if shared else IMAGE_STORE_PATH
    try:
        free = shutil.disk_usage(measured).free
    except OSError:
        return "All analysis images are ready."
    where = "the workspace filesystem" if shared else "the worker's own disk"
    return (
        f"All analysis images are ready. {free / 1024**3:.1f} GiB free on "
        f"{where}."
    )


#: How long a container flagged ``OOMKilled`` while still running is given to
#: exit by itself before the kill is treated as partial. An OOM kill of PID 1
#: -- the interpreter, in every image family -- ends the container, but docker
#: reports the exit a moment after it sets the flag, and a poll can land in
#: between. Milliseconds in practice; seconds so a loaded host is not misread.
OOM_EXIT_GRACE_S = 5


def out_of_memory_error(mem_limit, submission, partial=False) -> SubmissionError:
    """The one explanation of an OOM kill, however it was caught.

    The post-exit check raises it for every OOM kill, including the ones the
    poll loop noticed while the container was still running and stopped. The
    researcher's next move is the same for both, so the message is too;
    ``partial`` only adds why a run that may still have looked busy was stopped.
    """
    if mem_limit is not None:
        # The cap is quoted from mem_limit rather than derived from the rung
        # that was asked for: the two can differ (a fleet whose default flavour
        # disagrees with the catalogue), and the figure that killed the run is
        # the true one. S1 property 3.
        message = (
            f"The analysis used more memory than this worker allows "
            f"({mem_limit / 1024**3:.1f} GiB) and was stopped."
        )
    else:
        message = "The analysis ran out of memory and was stopped."
    if partial:
        # The researcher's own log may show their code carrying on -- a worker
        # pool re-running its intervals, say -- so say why that was not let
        # continue.
        message += (
            " Some of its processes were killed for lack of memory; the run was "
            "stopped rather than left to continue in an unknown state."
        )
    if mem_limit is not None:
        # "Choose a larger size" replaced "ask support about a larger worker"
        # when the picker shipped (P4.2): a researcher can now do this
        # themselves for the self-service rungs. The request route stays for
        # the gated ones, named with the same words the picker labels them
        # with, so the message and the form agree.
        message += (
            " Reduce the memory your code needs, or choose a larger worker size "
            "when you resubmit. Sizes marked 'by request' need approval -- "
            f"email {support_email(submission)} for one of those."
        )
    else:
        # An uncapped container is a host too small to spare the headroom, so
        # there is no larger size to point at.
        message += " Reduce the memory your code needs."
    return SubmissionError(FailureCode.OUT_OF_MEMORY, message, detail=mem_limit)


def recorded_run(api, submission, stage, env_vars):
    cli = docker.from_env()
    info = cli.info()
    cpu_info = cpuinfo.get_cpu_info()
    performance_data = {
        "Architecture": info.get("Architecture"),
        "KernelVersion": info.get("KernelVersion"),
        "OperatingSystem": info.get("OperatingSystem"),
        "OSType": info.get("OSType"),
        "OSVersion": info.get("OSVersion"),
        "MemTotal": info.get("MemTotal"),
        "NCPU": info.get("NCPU"),
        "Processor": cpu_info.get("brand_raw"),
        # What the researcher ASKED for, beside what the machine had (MemTotal) and
        # what the container was given (DockerRunArgs.mem_limit, added below). The
        # three together are the whole memory story for a run, and only the middle
        # one was certified before this.
        #
        # Performance data rather than a TROV attribute, decided 2026-08-20 (open
        # item 2): a signed *claim* about the requested size would need a matching
        # TRS capability under the warrant chain, i.e. a trace-specification change
        # before any code -- and tro_utils raises ValueError for a TRP attribute with
        # no backing capability, so it cannot be added incrementally. The consequence
        # accepted knowingly: the TRO certifies what a run got, never what was asked
        # for, so a submission that should have been 60 and ran on 30 leaves no
        # signed trace of that intent.
        #
        # None for a chain published by a server older than P1, the same reason
        # prepare_submission defaults it.
        "RequestedMemoryGB": submission.get("telemetry_requested_memory_gb"),
        # The disk story, to the same three parts as the memory one above (V7 of
        # 05_cinder_volumes_plan.md): what the extra scratch volume was asked for,
        # what the workspace filesystem actually had, and -- added after the run
        # -- what the run peaked at (MaxDiskUsage).
        #
        # None rather than 0 when no volume was requested, because absent is the
        # shape the whole feature uses for "no volume": submit_job omits the key,
        # prepare_submission defaults it to None, and a 0 here would read as a
        # volume of zero size rather than as the ordinary root-disk run.
        "RequestedDiskGB": submission.get("telemetry_requested_disk_gb"),
        # MemTotal's counterpart, and the number that makes the other two
        # legible: 20 GiB peak means one thing on a 58 GB root disk and another
        # on a 20 GB volume. Read from the workspace path, so on a volume-backed
        # run it is the volume -- which is also the only place the volume's real
        # size (after mkfs overhead) is ever observed.
        "WorkspaceDiskTotal": _workspace_disk_total(submission),
    }
    # Machine shape for the execution record. Kept as a capability class, not
    # an identity: no hostname, no queue name, nothing naming this instance.
    submission["telemetry_worker"] = {
        "arch": info.get("Architecture"),
        "ncpu": info.get("NCPU"),
        "mem_total_bytes": info.get("MemTotal"),
    }
    user_env = {
        _["key"]: _["value"]
        for _ in decrypt_job_secrets(
            env_vars["encrypted_secrets"], env_vars["wrapped_job_key"]
        )
    }
    known_secrets = secrets_to_mask(user_env)

    def logging_worker(log_queue, container):
        for line in container.logs(stream=True):
            line = line.decode("utf-8", errors="ignore").strip()
            for secret in known_secrets:
                line = line.replace(secret, MASK)
            log_queue.put(line, block=False)

    # The run's link to the server: liveness out, cancellation in. Built here
    # rather than in the loop so every later reader of `.canceled` -- the exit
    # code branch and the failure classification at the end -- sees the same
    # latched answer the loop acted on.
    checkin = CancelWatcher(api, submission["job_id"])
    # Same contract, for the other remote call this loop makes. See LogRelay.
    log_relay = LogRelay(submission["job_id"])
    log_queue = queue.Queue()
    logger.info("Starting recorded run")
    api.update_job(submission["job_id"], log="Starting recorded run\n")

    submission_folder = api.folder(submission["folder_id"])
    folder_id = submission_folder["_id"]
    folder_meta = submission_folder.get("meta", {})
    creator_id = folder_meta["creator_id"]
    stage_num = folder_meta["stages"].index(stage) + 1
    # Which stage a failure from here on belongs to; see build_execution_record.
    submission["telemetry_stage"] = stage_num
    mem_limit = container_memory_limit(info.get("MemTotal"))

    # Appended *before* the run rather than after it. This used to be built
    # and appended once, at the end -- so any exception in between left
    # `stages: []` on the execution record, and a run that failed recorded
    # nothing at all about itself. That is what happened to `ferocious-fader`
    # on 2026-09-18: 20 h of compute on a 16 vCPU worker, and the one store
    # that outlives the submission got an empty list, which is precisely the
    # case post-mortem telemetry exists for
    # (``2026-09-18-log-flush-502-kills-run.md``).
    #
    # And before anything else in this function that can fail, not merely
    # before the container: a stage that died at its main-file lookup used to
    # leave no row, so a two-stage run whose *second* main file was missing
    # recorded n_stages: 1, one healthy 40-minute Stata row, and
    # main_file_missing -- read by anyone as Stata losing its own do-file
    # (2026-10-19, `free-auxiliary`). error.stage says which row a failure
    # belongs to; this is what makes sure that row exists.
    #
    # Everything here is known before the container runs; the measured half
    # is filled in below, or salvaged by the handler if the run is torn down.
    stage_telemetry = {
        # The size the submission asked for, recorded beside the cap it
        # actually got: mem_limit_bytes alone cannot say whether a run
        # was sized deliberately or simply landed on whatever was free.
        "requested_memory_gb": submission.get("telemetry_requested_memory_gb"),
        "image_name": stage.get("image_name"),
        "image_tag": stage.get("image_tag"),
        "network_isolation": bool(stage.get("network_isolation", False)),
        # The cap this run was given, so max_memory_bytes can be read as
        # a fraction of what was allowed rather than an absolute number.
        # Without it, a future flavor change silently re-baselines every
        # comparison against older records.
        "mem_limit_bytes": mem_limit,
        **measured_stage_telemetry(performance_data),
    }
    submission.setdefault("telemetry_stages", []).append(stage_telemetry)

    image_reference = stage["image_name"] + ":" + stage["image_tag"]
    host_tmp_root = os.environ.get("DOCKER_HOST_TMP_ROOT", "/")
    source_workspace_dir = os.path.join(
        host_tmp_root, submission["workspace_dir"].lstrip("/")
    )
    target_workspace_dir = "/workspace"
    mounts = [
        docker.types.Mount(
            target=target_workspace_dir,
            source=source_workspace_dir,
            type="bind",
            read_only=False,
        ),
        docker.types.Mount(
            source=os.path.join(host_tmp_root, submission["tmp_dir"].lstrip("/")),
            target="/tmp",
            type="bind",
        ),
    ]
    # Only Stata images get the license. Ungated, this mounted it into *every*
    # container, so a missing license file failed unrelated images (a dynare run
    # died on `bind source path does not exist: .../stata.lic.19`). type="bind"
    # does not auto-create the source the way a legacy -v bind does, so the whole
    # submission fails at container create. Invisible on the manager, where the
    # file exists; guaranteed on a fresh ephemeral worker, where it does not --
    # see stata_license_mount_source for how a worker gets one.
    if is_stata(image_reference):
        stata_license_hostpath = stata_license_mount_source(
            api, submission, host_tmp_root
        )
        mounts.append(
            docker.types.Mount(
                target="/usr/local/stata/stata.lic",
                source=stata_license_hostpath,
                type="bind",
                read_only=True,
            )
        )

    # No pull here any more. Every image this submission needs was fetched once
    # by prefetch_images before stage 1, and the disk was checked against the
    # *sum* of them at the same time -- see that function for why the lazy
    # per-stage pull this replaced put a registry round trip on the critical
    # path 50 hours into a run. All that is left is the cheap local assertion,
    # so an image that vanished between the fetch and now says so plainly
    # instead of surfacing as an ImageNotFound out of containers.create.
    assert_image_present(cli, image_reference)

    entrypoint, command, sub_dir, home_dir, main_file = _infer_run_command(
        submission, stage
    )
    # Keyed by stage, so a stage run again replaces its entry.
    submission.setdefault("main_file_paths", {})[str(stage_num)] = main_file
    project_dir = get_project_dir(submission)
    logger.info(
        "Setting working directory to: "
        + os.path.join(target_workspace_dir, "project", sub_dir)
    )
    logger.info("Running Tale with command: " + " ".join(entrypoint + [command]))
    # The argv the container runs, as one string, for the TRP's trov:command.
    # docker-py shlex-splits a string command, so splitting it here gives the
    # same argv, and joining it quotes each argument so the string round-trips.
    submission["run_command"] = shlex.join(entrypoint + shlex.split(command))
    if is_matlab(image_reference):
        user = "1001:100"
        read_only = False  # Matlab needs write access to its home dir for preferences, so we set
        # the whole container to read-write in this case...
    else:
        user = f"{os.getuid()}:{os.getgid()}"
        read_only = True

    environment = container_environment(api, image_reference, home_dir, user_env)

    container_kwargs = {
        "image": image_reference,
        "entrypoint": entrypoint,
        "command": command,
        "detach": True,
        "mounts": mounts,
        # Exactly what the stage asked for, and nothing else. A stage that has
        # to reach the network -- installing declared dependencies, typically --
        # is a stage the researcher wrote and left unisolated, so the container
        # and the InternetIsolation claim below cannot disagree.
        "network_disabled": stage.get("network_isolation", False),
        "read_only": read_only,
        "working_dir": os.path.join(target_workspace_dir, "project", sub_dir),
        "user": user,
        "environment": environment,
        # Analysis containers are siblings started through the docker socket, not
        # children of this process, so nothing ties their lifetime to the worker.
        # Kill the worker mid-run and the container keeps going -- burning a core
        # with no one left to collect its output. These labels are what lets a
        # restarted worker find and reap its own leftovers; see
        # :func:`reap_orphaned_containers`.
        "labels": {
            ORPHAN_LABEL_QUEUE: worker_queue_name(),
            ORPHAN_LABEL_JOB: str(submission.get("job_id", "")),
        },
    }
    if mem_limit is not None:
        container_kwargs["mem_limit"] = mem_limit
        # Equal to mem_limit, which is how docker spells "no swap for this
        # container". Left unset, docker allows swap up to 2x the limit, and a
        # payload that swaps instead of dying reproduces the original failure in
        # slow motion: the box thrashes, celery stops being scheduled, and the
        # OOM that would have produced a clean error never arrives. The JS2
        # workers have no swap today, so this is insurance against a host that
        # does, not a change in behaviour on the current fleet.
        container_kwargs["memswap_limit"] = mem_limit
        logger.info(
            "Analysis container capped at %.1f GiB of %.1f GiB total",
            mem_limit / 1024**3,
            info["MemTotal"] / 1024**3,
        )
    container = cli.containers.create(**container_kwargs)
    # redact env in container_kwargs since we dump them later
    container_kwargs["environment"] = recorded_environment(
        container_kwargs["environment"], user_env
    )

    # A daemon, like the other two: when the container cannot be stopped its
    # log stream never ends, and a non-daemon thread on it would hold up the
    # worker's own shutdown until the container died.
    logging_thread = Thread(
        target=logging_worker, args=(log_queue, container), daemon=True
    )
    # ignore_cleanup_errors: a stats thread on a container that could not be
    # stopped may still be writing here as it is deleted (it is told to stop,
    # but can be mid-write), and a failed rmtree must not replace the failure
    # being reported.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as container_temp_path:
        dstats_tmppath = os.path.join(container_temp_path, "dockerstats")
        stats_thread = DockerStatsCollectorThread(container, dstats_tmppath)
        publisher = LogPublisher(
            container.name, f"docker:logs:{creator_id}", known_secrets
        )

        # Job output must come from stdout/stderr
        container.start()
        stats_thread.start()
        logging_thread.start()
        publisher.start()

        peak_disk = 0
        # Set when the loop below stops the container to fail the run -- a
        # partial OOM kill, a full disk -- and raised only after the teardown
        # that follows the loop. Breaking out rather than raising there, like a
        # cancel, so the researcher's logs and performance data are still
        # uploaded, the last of the output is drained and the container removed.
        stop_error = None
        # Set when stop_container could not get the container to exit. The
        # teardown must then not wait on anything that ends only when it does.
        stuck = False

        try:
            container = cli.containers.get(container.id)
            last_disk_sample = 0.0
            while container.status == "running":
                log_relay.drain(log_queue)
                # One call, both directions, rate-limited inside the watcher:
                # it tells the server we are alive -- a replication can run for
                # hours without writing a line, and the job log is the only
                # thing that otherwise touches the job, so this is the sole
                # reason the server can tell a slow run from a dead worker --
                # and it reads back whether the run has been cancelled. It
                # cannot raise; see CancelWatcher.
                if checkin.poll():
                    stuck = not stop_container(container)
                    break
                # A memcg OOM kills the highest-scoring *process*, not the
                # container. In a multi-process analysis (a MATLAB parpool, R's
                # parallel, Python or Julia workers) the victim is usually a
                # child, so the container lives on -- degraded, and sometimes
                # wedged for good: #163's MATLAB lost half its pool and its
                # graphics helper, finished on the survivors, then blocked
                # forever on the dead helper, RUNNING with a fresh heartbeat for
                # days. The post-exit check below never runs for a container
                # that never exits.
                #
                # So any kill fails the run, at once. Once the kernel has taken
                # part of an analysis there is no telling what state the rest is
                # in, and "it recovered" is not something a TRO can certify.
                # Docker sets the flag on a running container and it latches
                # (measured on production 2026-11-25: `running OOMKilled=true`
                # five days after the kills), and this container object is
                # re-fetched every pass anyway, so the check costs nothing.
                #
                # Not every kill seen here is partial, though. An ordinary OOM
                # kills PID 1, and docker sets the flag a moment before it
                # reports the exit, so a poll can land in between and see a
                # running, flagged container. A short grace tells the two apart:
                # a container that exits by itself within it was killed whole,
                # and is left to the post-exit check exactly as before #163.
                if (container.attrs.get("State") or {}).get("OOMKilled"):
                    if exited_within(container, OOM_EXIT_GRACE_S):
                        break
                    logger.warning(
                        "OOM kill inside running container %s; stopping it",
                        container.name,
                    )
                    stuck = not stop_container(container)
                    stop_error = out_of_memory_error(
                        mem_limit, submission, partial=True
                    )
                    break
                now = time.monotonic()
                if now - last_disk_sample >= DISK_SAMPLE_INTERVAL:
                    last_disk_sample = now
                    peak_disk = max(peak_disk, workspace_usage(submission))
                    if shortfall := disk_shortfall(submission):
                        stuck = not stop_container(container)
                        stop_error = SubmissionError(
                            FailureCode.OUT_OF_DISK, shortfall
                        )
                        break
                time.sleep(1)
                container = cli.containers.get(container.id)
        except docker.errors.NotFound:
            pass
        except BaseException:
            # The run is being torn down by something that is not its container
            # finishing -- a failed job-log write, a bug. (A cancel, an OOM kill
            # and a full disk break out instead.) Everything below this handler
            # is skipped, and the enclosing
            # TemporaryDirectory is deleted as this frame unwinds, so this is the
            # last moment the stats CSV can be read at all.
            #
            # Best-effort by construction: it only fills in a row that already
            # exists, and both calls swallow their own errors, so a failure here
            # cannot replace the exception being propagated. Re-raised unchanged.
            performance_data["MaxDiskUsage"] = peak_disk
            aggregate_container_stats(dstats_tmppath, performance_data)
            stage_telemetry.update(measured_stage_telemetry(performance_data))
            raise

        # Everything from here to the raise below can fail -- most likely on
        # the very disk the loop just stopped the run for, copying the docker
        # log into the workspace. Such a failure must not replace the reason
        # the run was stopped, or a full disk is recorded as an OSError.
        try:
            # A run shorter than one heartbeat never sampled above, and would report
            # nothing at all. This also catches output written right at the end,
            # which is when a replication package is usually at its largest.
            peak_disk = max(peak_disk, workspace_usage(submission))

            # Both threads stream from the container and end when it does. One that
            # could not be stopped never ends, so they get a bounded join instead --
            # the output already relayed is kept either way, and nothing heartbeats
            # while this blocks.
            join_timeout = STOP_EXIT_GRACE_S if stuck else None
            if stuck:
                # Its CSV lives in a directory deleted at the end of this
                # block; one that outlives the join must stop writing there.
                stats_thread.stop()
            stats_thread.join(join_timeout)
            log_relay.drain(log_queue)
            logging_thread.join(join_timeout)
            publisher.stop()
            publisher.join()

            # The latch, not a fresh question: if the loop above stopped the
            # container because of a cancel, container.wait() would report the
            # SIGKILL as 137 and the classification below would blame the
            # researcher's code for it.
            if checkin.canceled:
                ret = {"StatusCode": -123}
            elif stuck:
                ret = {"StatusCode": None}
            else:
                ret = container.wait()

            container.reload()
            # Read before container.remove() further down, which takes the state with
            # it. Docker sets this when the kernel OOM-killed the container's cgroup;
            # the exit code is an indistinguishable 137, the same as any SIGKILL.
            oom_flagged = bool((container.attrs.get("State") or {}).get("OOMKilled"))
            # The flag is not trustworthy enough to be the only evidence. Under
            # cgroup v2 the daemon learns of the kill by observing
            # ``memory.events:oom_kill`` on a cgroup that is already being torn down,
            # so a container that dies a second into its run can have its exit
            # processed first and report ``OOMKilled: false`` for a kill the kernel
            # certainly performed. Under cgroup v1 the eventfd latches before the
            # exit and the flag is deterministic -- which is why this is invisible on
            # a dev box booted with ``systemd.unified_cgroup_hierarchy=0`` and shows
            # up only in CI. Seen 2026-09-16 on ubuntu-24.04: the R case of
            # test_an_oom_killed_analysis_is_reported_as_one died mid-allocation with
            # its stdout cut off and was reported as "check stdout/stderr", while the
            # Stata case -- which lives ~8 s rather than ~1 s -- was flagged
            # correctly in the same run.
            #
            # So an exit of 137 is taken as the same failure. A cancel is latched to
            # -123 above, and nothing else in this process kills the analysis
            # container: the orphan sweep only touches containers left behind by a
            # *previous* worker incarnation. On this fleet an unordered SIGKILL is
            # the OOM killer. Being wrong here costs a researcher who really did
            # ``kill -9`` their own analysis a misleading diagnosis; being wrong the
            # other way costs every OOM on a cgroup v2 host the only explanation it
            # can ever have, which is the failure this branch exists to prevent.
            #
            # Not asked at all when the loop stopped the container to fail the run:
            # stop_error already says why, and the 137 is our own SIGKILL.
            oom_killed = stop_error is None and (
                oom_flagged or ret["StatusCode"] == 137
            )
            if oom_killed and not oom_flagged:
                logger.warning(
                    "Container exited 137 without the daemon's OOMKilled flag; "
                    "reporting it as an OOM kill. Expected on cgroup v2, where the "
                    "flag is lost for short-lived containers."
                )
            logger.info(f"Container exited with status: {ret['StatusCode']}")
            logger.info("Collecting performance data...")
            performance_data.update(
                {
                    "ImageRepoTags": container.image.attrs.get("RepoTags", []),
                    "ImageRepoDigests": container.image.attrs.get("RepoDigests", []),
                    "StartedAt": container.attrs["State"]["StartedAt"],
                    "FinishedAt": container.attrs["State"]["FinishedAt"],
                }
            )
            performance_data.update({"DockerRunArgs": json.dumps(container_kwargs)})
            # The two halves of "how much disk did this run need": the workspace it
            # grew, and the image it had to have on the machine first. Kept apart
            # because only the first is the researcher's to control, and an analysis
            # image is a gigabyte or more on its own -- reporting the sum would make
            # every Stata run look like a storage hog.
            performance_data["MaxDiskUsage"] = peak_disk
            try:
                # **ImageSize is the COMPRESSED size on this fleet, not the on-disk
                # footprint**, and the difference is a factor of ~2.5 for every family
                # except dynare. Measured 2026-08-22 (C5.3): a rocker/r-ver:4.6.1 run
                # recorded 0.341 GiB, exactly that image's compressed manifest total,
                # while the same image occupies 0.88 GiB unpacked under a classic
                # overlay2 docker.
                #
                # docker's `Size` normally means unpacked. The likely cause is the
                # containerd image store, which accounts the content store rather than
                # the snapshot -- unconfirmed, and one `docker info | grep -i
                # snapshotter` on a worker settles it. The measurement holds either way.
                #
                # **So do not add this to MaxDiskUsage and call it disk used.** C5.3's
                # first pass did exactly that and understated every image by the
                # compression ratio. Worse, the footprint is not even the unpacked size:
                # docker.io 29 defaults to the containerd image store, which keeps the
                # compressed blobs *and* the snapshot, so the disk cost is roughly
                # compressed + unpacked -- about twice this figure for dynare and ~3.5x
                # for the others.
                #
                # The raw figure is kept as-is rather than converted here, because what a
                # run *reports* should be what it observed, not a derived number a later
                # reader cannot check. The conversion belongs wherever a footprint is
                # actually needed, and _IMAGE_FAMILY_COMPRESSED_GB's note says what is
                # still unmeasured about it.
                performance_data["ImageSize"] = cli.images.get(image_reference).attrs[
                    "Size"
                ]
            except Exception:
                logger.warning(
                    "Could not determine size of %s", image_reference, exc_info=True
                )
            aggregate_container_stats(dstats_tmppath, performance_data)
            # Completes the row appended before the run, rather than adding a second
            # one -- the static half is already in it. Same numbers, kept where
            # finalize_job can still reach them: the performance_data file itself
            # lives in the submission folder and is deleted with it, which is
            # precisely the gap the execution record fills.
            #
            # No exit code for a run the loop stopped to fail it: the 137, 143 or 1
            # that stopping produced says nothing about the analysis, and this row
            # is kept forever.
            stage_telemetry.update(
                measured_stage_telemetry(
                    performance_data,
                    None if stop_error is not None else ret.get("StatusCode"),
                )
            )
            api.upload_bytes(
                folder_id,
                # allow_nan=False is a tripwire: a non-finite float here would be
                # written as an invalid JSON literal rather than rejected.
                json.dumps(performance_data, cls=NpEncoder, allow_nan=False).encode(
                    "utf-8"
                ),
                performance_data_name(stage_num),
                mime_type="text/plain",
                item_type="performance_data",
            )
            logger.info("Performance data collected and uploaded.")

            # Dump run std{out,err} and entrypoint used.
            main_file = stage["main_file"]
            log_files = {}
            for stdout, stderr, key in [
                (True, False, "stdout"),
                (False, True, "stderr"),
            ]:
                target_file = os.path.join(container_temp_path, key)
                if key != "dockerstats":
                    with open(target_file, "wb") as fp:
                        fp.write(container.logs(stdout=stdout, stderr=stderr))
                    logger.info(f"Dumped docker {key} to {target_file}")

            logger.info(
                "Checking for extra log files containing stdout content, which may be "
                "generated by R or Stata if the main file is detected in the project."
            )
            main_file_noext = os.path.splitext(main_file)[0]
            extra_logfile = None
            if main_file.endswith(".R"):
                extra_logfile = main_file_noext + ".Rout"
                logger.info(f"Looking for R log file: {extra_logfile}")
            elif main_file.endswith(".do") or is_stata(image_reference):
                extra_logfile = main_file_noext.split(".", 1)[0] + ".log"
                logger.info(f"Looking for Stata log file: {extra_logfile}")
            else:
                logger.info(
                    f"Cannot infer log file for main file {main_file}, skipping..."
                )

            stata_err = None
            if extra_logfile:
                target_file = os.path.join(container_temp_path, "stdout")
                # find .Rout files if stdout is empty and R
                msg = f"\n\n===== Additional log content from {extra_logfile} =====\n\n"
                for root, dirs, files in os.walk(project_dir):
                    for file in files:
                        if file == extra_logfile:
                            with open(os.path.join(root, file), "rb") as fp:
                                with open(target_file, "ab") as out_f:
                                    out_f.write(msg.encode("utf-8"))
                                    shutil.copyfileobj(fp, out_f)
                                if is_stata(image_reference):
                                    fp.seek(0)
                                    log_content = fp.read()
                                    log_content = log_content.decode(
                                        "utf-8", errors="ignore"
                                    )
                                    for secret in known_secrets:
                                        log_content = log_content.replace(secret, MASK)
                                    stata_err = stata_error(log_content)
                            break

            # Download existing log file if present, so we can append to it instead of overwriting
            for key in ["stdout", "stderr", "dockerstats"]:
                target_file = os.path.join(container_temp_path, key)
                if not os.path.isfile(target_file):
                    print(f"{key} file not found, skipping...")
                    continue

                # obfuscate secrets in the log file before uploading,
                # line by line to avoid memory issues with large files
                with (
                    open(target_file, "rb") as fp,
                    open(target_file + ".tmp", "wb") as out_f,
                ):
                    for line in fp:
                        line_decoded = line.decode("utf-8", errors="ignore")
                        for secret in known_secrets:
                            line_decoded = line_decoded.replace(secret, MASK)
                        out_f.write(line_decoded.encode("utf-8"))
                os.replace(target_file + ".tmp", target_file)

                log_file = f"/tmp/{key}-{submission['job_id']}"
                log_obj = api.file(folder_meta.get(f"{key}_file_id"))
                if log_obj:
                    api.download_file(log_obj["_id"], log_file)

                stage_stamp = f"\n\n===== Stage {stage_num} Output =====\n\n"
                with open(target_file, "rb") as fp:
                    logger.info(
                        f"Reading {key} from {target_file} and appending to {log_file}..."
                    )
                    with open(log_file, "ab") as out_f:
                        out_f.write(stage_stamp.encode("utf-8"))
                        shutil.copyfileobj(fp, out_f)

                log_files[key] = target_file
                if log_obj:
                    api.replace_file(log_obj["_id"], log_file)
                    api.annotate_item_type(log_obj, key)
                else:
                    # Keep the job-stamped basename; upload_workspace pulls these
                    # into the zip under the name Girder knows them by.
                    fobj = api.upload_file(
                        folder_id, log_file, mime_type="text/plain", item_type=key
                    )
                    api.set_folder_metadata(folder_id, {f"{key}_file_id": str(fobj["_id"])})
                os.remove(log_file)
        except BaseException as cleanup_error:
            if stop_error is None:
                raise
            logger.exception("Teardown failed after the run was stopped")
            # Best-effort, as in the loop's own handler: the stage row may not
            # have been completed yet, and both calls swallow their own errors.
            performance_data["MaxDiskUsage"] = peak_disk
            aggregate_container_stats(dstats_tmppath, performance_data)
            stage_telemetry.update(measured_stage_telemetry(performance_data))
            remove_container(container, force=True)
            raise stop_error from cleanup_error

    remove_container(container, force=stuck)

    if not checkin.canceled:
        # Before the generic branch: an OOM kill exits 137, which would otherwise
        # be reported as "check stdout/stderr" -- and stdout will say nothing,
        # because the process was killed without warning. This is the one failure
        # whose cause is invisible from inside the container. Reached by either
        # route above, the daemon's flag or the bare 137; the researcher's next
        # move is the same for both, so they get the same message and the
        # distinction is kept in the worker log.
        #
        # A failure the poll loop stopped the run for -- since #163 including an
        # OOM kill seen on a container that outlived OOM_EXIT_GRACE_S -- comes
        # first, raised here rather than there so the logs above are uploaded
        # and the container removed before it.
        if stop_error is not None:
            raise stop_error
        if oom_killed:
            raise out_of_memory_error(mem_limit, submission)
        if ret["StatusCode"] != 0:
            # Classified HERE, not by the caller: recorded_run raises before it
            # returns, so a caller checking StatusCode itself never sees a
            # non-zero one.
            raise SubmissionError(
                FailureCode.NONZERO_EXIT,
                "Error executing recorded run. Check stdout/stderr for details.",
                detail=ret["StatusCode"],
            )
        elif is_stata(image_reference) and stata_err:
            # Stata can fail while still exiting 0, which is why this is a
            # separate branch. The message keeps the failing line for the
            # researcher; the record keeps only the return code.
            raise SubmissionError(
                FailureCode.STATA_ERROR,
                f"Stata returned an error ({stata_err}). Check stdout/stderr for details.",
                detail=stata_error_code(stata_err),
            )

    return ret


def zip_symlink(zip_file, symlink_path, arcname=None):
    """
    Add a symlink to a zip file, preserving the link instead of its target.

    Args:
        zip_file (zipfile.ZipFile): Open zip file object (in write mode).
        symlink_path (str): Path to the symlink on disk.
        arcname (str, optional): Name/path to use for the symlink in the zip.
            Defaults to symlink_path.
    """
    # Validate the path is a symlink
    if not os.path.islink(symlink_path):
        raise ValueError(f"{symlink_path} is not a symlink")

    # Get the symlink target (relative or absolute path)
    target = os.readlink(symlink_path)

    # Define the name/path for the symlink in the zip
    arcname = arcname or symlink_path

    # Create a ZipInfo object for the symlink
    zinfo = zipfile.ZipInfo(arcname)

    # Get original symlink permissions (Unix)
    link_stat = os.lstat(symlink_path)
    link_mode = stat.S_IFLNK | (link_stat.st_mode & 0o777)  # Preserve original perms
    zinfo.external_attr = link_mode << 16

    # Set other metadata (optional but recommended)
    # zinfo.date_time = zipfile.ZipInfo(
    #    date_time=os.path.getmtime(symlink_path)
    # ).date_time
    zinfo.compress_type = (
        zipfile.ZIP_STORED
    )  # Symlinks are small; no compression needed

    # Write the symlink to the zip: content is the target path
    zip_file.writestr(zinfo, target)
