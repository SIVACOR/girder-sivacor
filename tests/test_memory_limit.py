"""Capping the analysis container's memory, and reporting it when the cap bites.

An analysis container used to be unlimited, which made the researcher's payload a
competitor of the celery worker supervising it -- and on 2026-08-11 the payload
won. A Stata run peaked at 29.1 GB of the worker's 29.4 GB, held it for three
hours with no swap, and celery's MainProcess stopped answering. The analysis
itself finished with ``exit 0``; nothing was left alive to advance the chain, so
the submission was reaped as "no heartbeat" and the completed work was thrown
away. Three submissions were lost that way over two days.

The cap moves that failure inside the cgroup, where it is survivable and can be
explained. Two things have to hold for that to be an improvement rather than a
new way to fail, and both are tested here:

* the cap must never be so small that it fails submissions a host could have run
  (:func:`container_memory_limit` returning ``None`` beats returning nonsense);
* an OOM kill must be reported *as* an OOM kill. Docker exits 137 for any
  SIGKILL, and the container's own logs say nothing, because the process is
  killed without warning -- so this is the one failure whose cause is invisible
  from inside the container and has to be read from the daemon.

That last reading is not always available. On a cgroup v2 host the daemon can
miss the OOM event for a container that dies quickly and report
``OOMKilled: false`` for a kill the kernel certainly performed -- which is how
CI failed on 2026-09-16 while this file passed on a cgroup v1 workstation. So
the diagnosis has two routes, the flag and a bare exit of 137, and both are
tested here.
"""

import os
import tarfile
import tempfile
from unittest import mock

import pytest
from girder_jobs.constants import JobStatus
from pytest_girder.assertions import assertStatusOk

from girder_sivacor.errors import FailureCode
from girder_sivacor.worker_plugin.lib import (
    MEMORY_HEADROOM_BYTES,
    MIN_CONTAINER_MEMORY_BYTES,
    container_memory_limit,
)

from .conftest import (
    get_submission_folder,
    submit_sivacor_job,
    upload_test_file,
)

GIB = 1024**3


def single_file_package(uploads_folder, user, main_file, source):
    """Upload a replication package holding one script, and return its file."""
    with (
        tempfile.NamedTemporaryFile(suffix=".tar.gz") as temp_archive,
        tempfile.TemporaryDirectory() as temp_dir,
    ):
        with open(os.path.join(temp_dir, main_file), "w") as f:
            f.write(source)
        with tarfile.open(temp_archive.name, "w:gz") as tar:
            tar.add(temp_dir, arcname=".")
        return upload_test_file(uploads_folder, user, temp_archive.name)


# --- how much to allow -------------------------------------------------------


@pytest.mark.parametrize(
    "flavor,total",
    [
        ("m3.large", 61440 * 1024**2),
        ("m3.medium", 31529943040),  # the MemTotal docker reported on 2026-08-11
    ],
)
def test_cap_is_total_minus_headroom(flavor, total):
    """The whole machine, less what has to survive to report a failure."""
    assert container_memory_limit(total) == total - MEMORY_HEADROOM_BYTES


def test_the_headroom_is_actually_reserved():
    """Regression guard for the bug this exists to prevent.

    The 2026-08-11 wedge needed only ~300 MB more than the box had. Whatever the
    headroom is set to, what matters is that the difference is left unallocated.
    """
    total = 32 * GIB
    assert total - container_memory_limit(total) == MEMORY_HEADROOM_BYTES


def test_a_host_too_small_to_spare_the_headroom_is_left_uncapped():
    """``None``, not a tiny cap.

    A cap below what any analysis image needs would convert "this host is too
    small" into an out-of-memory report against the researcher's code -- blaming
    the submission for a property of the worker. An uncapped run on a small dev
    box is merely the old behaviour.
    """
    assert container_memory_limit(3 * GIB) is None


def test_the_floor_is_inclusive():
    """A host with exactly enough is capped, not rejected.

    Guards the boundary in both directions: one byte less must not be capped.
    """
    exactly_enough = MIN_CONTAINER_MEMORY_BYTES + MEMORY_HEADROOM_BYTES
    assert container_memory_limit(exactly_enough) == MIN_CONTAINER_MEMORY_BYTES
    assert container_memory_limit(exactly_enough - 1) is None


@pytest.mark.parametrize("reported", [None, 0, -1, "62914560", 3.5, True])
def test_unusable_memory_readings_leave_the_container_uncapped(reported):
    """``docker info`` is not guaranteed to answer, and must not be guessed at.

    ``True`` is in here on purpose: ``isinstance(True, int)`` is ``True`` in
    Python, so a bool would otherwise sail through as a 1-byte host.
    """
    assert container_memory_limit(reported) is None


# --- what happens when it bites ---------------------------------------------


#: R allocates inside the interpreter, which is PID 1 under the ``rocker``
#: entrypoint, so the kernel's victim and the container's init are the same
#: process. One allocation, comfortably past the cap: a slow grower can be
#: reclaimed instead of killed, which would make this flake.
_R_HOG = "x <- numeric(150e6)\ncat(length(x))\n"

#: ``set max_memory .`` removes Stata's *own* ceiling, and it is the whole point
#: of this case. Left in place, Stata can refuse the allocation itself and print
#: ``r(909); op. sys. refuses to provide memory`` -- a real failure mode, but a
#: different one, routed through the ``stata_err`` branch with
#: ``State.OOMKilled`` never set. Each ``generate double`` over 50M observations
#: is 400 MB, so the second crosses the 1 GiB cap this case is given.
_STATA_HOG = """\
set max_memory .
set obs 50000000
forvalues i = 1/20 {
    quietly generate double v`i' = `i'
}
"""


@pytest.mark.plugin("sivacor")
@pytest.mark.parametrize(
    "image_name,image_tag,main_file,source,cap",
    [
        pytest.param(
            "rocker/r-ver", "4.3.1", "main.R", _R_HOG, 256 * 1024**2, id="rocker"
        ),
        # Stata is here because its process tree had to be checked rather than
        # assumed, and because it is the family with no fallback diagnosis.
        # Verified by hand against stata18_5-mp:2025-02-26 (then dataeditors) on
        # 2026-08-13: OOMKilled=true, exit 137, dead 1.3 s in -- and the Stata
        # log stops mid-loop with no ``r(NNN);`` at all. So for Stata the daemon
        # flag is not merely the *best* diagnosis, it is the only one: without
        # it, stata_error() finds nothing, the generic non-zero branch fires,
        # and the researcher is sent to a log that simply stops. The cap is
        # 1 GiB rather than 256 MiB because Stata needs headroom to get as far
        # as reading its license.
        pytest.param(
            "sscng/stata18_5-mp",
            "2025-02-26",
            "main.do",
            _STATA_HOG,
            1024 * 1024**2,
            id="stata",
        ),
    ],
)
def test_an_oom_killed_analysis_is_reported_as_one(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
    image_name,
    image_tag,
    main_file,
    source,
    cap,
):
    """A killed container must not surface as "check stdout/stderr".

    It exits 137 like any SIGKILL and writes nothing on the way out, so without
    reading ``State.OOMKilled`` off the daemon the researcher is told to consult
    a log that cannot explain it. The cap is forced small here rather than
    allocating ~60 GB to reach the real one.

    Parametrized over image family because the claim is about a *process tree*,
    not about R: the kernel kills a process, and Docker only reports
    ``OOMKilled`` when that maps onto the container. An entrypoint that forked
    would break this silently, in the one direction nothing else can catch.

    This says nothing about *which* route produced the diagnosis, and cannot:
    which one fires depends on the host's cgroup version and on how quickly the
    payload dies. The flag is what makes it certain; the fallback below is what
    makes it arrive.
    """
    stages = [
        {"image_name": image_name, "image_tag": image_tag, "main_file": main_file}
    ]
    fobj = single_file_package(uploads_folder, user, main_file, source)

    with mock.patch(
        "girder_sivacor.worker_plugin.lib.container_memory_limit",
        return_value=cap,
    ):
        resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)

    # Re-fetch: the submit response is the job as created, so its status is
    # always RUNNING no matter how the chain ends.
    resp = server.request(path=f"/job/{resp.json['_id']}", method="GET", user=user)
    assertStatusOk(resp)
    job = resp.json

    assert job["status"] == JobStatus.ERROR

    log = "".join(job["log"])
    # The message has to name memory and the actual limit. "Error executing
    # recorded run. Check stdout/stderr for details." -- the generic non-zero
    # branch -- would be a false lead here.
    assert "memory" in log.lower()
    assert "GiB" in log
    assert "Check stdout/stderr" not in log
    # Killed whole, so not described as partial -- even though docker sets the
    # flag a moment before it reports the exit, and a poll can land in between.
    assert "unknown state" not in log

    resp = get_submission_folder(server, user, job["_id"], submission_collection)
    assertStatusOk(resp)
    assert resp.json[0]["meta"]["status"] == "failed"


#: How long the parent outlives its killed child. Not a timing bound: the test
#: tells the poll loop's catch from the post-exit backstop by the message, which
#: only the loop marks as partial. This only has to comfortably exceed the
#: kill plus one poll plus OOM_EXIT_GRACE_S, and is what a regression costs.
_PARENT_SLEEP_S = 30

#: A forked child allocates past the cap while the parent -- the container's
#: first process -- sleeps. The kernel kills the child, which is the larger, and
#: the container keeps running: #163's shape, a MATLAB parpool losing workers
#: while ``MATLAB -batch`` lived on. The parent's line after the sleep must never
#: be reached.
_R_CHILD_HOG = f"""\
cat("parent started\\n")
p <- parallel::mcparallel({{ x <- numeric(150e6); length(x) }})
Sys.sleep({_PARENT_SLEEP_S})
cat("parent survived\\n")
"""


@pytest.mark.plugin("sivacor")
def test_an_oom_kill_inside_a_running_container_fails_the_run(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """A partial OOM fails the run while the container is still alive.

    Before #163 the only OOM check sat after ``container.wait()``, so a kill that
    took a child and spared the first process went unnoticed until the container
    exited -- which, for the MATLAB run that prompted this, was never. Here the
    parent would eventually exit and the backstop would report a plain OOM, so
    what tells the two apart is the partial-kill sentence, and the parent's last
    line never being printed. Not wall-clock time: that would include the image
    pull.

    And nothing is certified: a run part of which the kernel killed is not one a
    TRO can vouch for. But the run is torn down like any other that ends -- the
    researcher's output and performance data are kept, and the container is
    removed -- rather than abandoned mid-loop, which an earlier draft of this
    fix did by raising from inside it.
    """
    import docker
    from girder.models.file import File

    from girder_sivacor.models.execution_record import ExecutionRecord
    from girder_sivacor.worker_plugin.lib import ORPHAN_LABEL_JOB

    cap = 256 * 1024**2
    main_file = "main.R"
    stages = [
        {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": main_file}
    ]
    fobj = single_file_package(uploads_folder, user, main_file, _R_CHILD_HOG)

    with mock.patch(
        "girder_sivacor.worker_plugin.lib.container_memory_limit",
        return_value=cap,
    ):
        resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)

    resp = server.request(path=f"/job/{resp.json['_id']}", method="GET", user=user)
    assertStatusOk(resp)
    job = resp.json
    assert job["status"] == JobStatus.ERROR

    log = "".join(job["log"])
    assert "parent survived" not in log
    # The same explanation the post-exit check gives, plus why a run that may
    # still have looked busy was stopped.
    assert f"({cap / 1024**3:.1f} GiB)" in log
    assert "unknown state" in log
    assert "Check stdout/stderr" not in log

    patched_gpg.return_value.sign.assert_not_called()

    resp = get_submission_folder(server, user, job["_id"], submission_collection)
    assertStatusOk(resp)
    folder = resp.json[0]
    assert folder["meta"]["status"] == "failed"

    # The researcher's log is uploaded: the message tells them to look at it.
    stdout_id = folder["meta"].get("stdout_file_id")
    assert stdout_id, "stdout was not uploaded"
    with File().open(File().load(stdout_id, force=True)) as handle:
        assert b"parent started" in handle.read()
    names = {
        item["name"]
        for item in server.request(
            path="/item", params={"folderId": folder["_id"], "limit": 100}, user=user
        ).json
    }
    assert "performance_data_stage_1.json" in names

    # Removed now, not left for the next worker start's orphan sweep.
    leftovers = docker.from_env().containers.list(
        all=True, filters={"label": f"{ORPHAN_LABEL_JOB}={job['_id']}"}
    )
    assert not leftovers, [c.name for c in leftovers]

    [record] = ExecutionRecord().find({})
    assert record["error"]["code"] == FailureCode.OUT_OF_MEMORY.value
    assert record["error"]["detail"] == cap
    # The stage row survives the in-loop teardown, measured half included.
    [row] = record["stages"]
    assert row["max_memory_bytes"]
    # Whatever stopping the container exited with, it is not the analysis's.
    assert row["exit_code"] is None


_R_PRINTS_THEN_SLEEPS = """\
cat("before the disk filled\\n")
Sys.sleep(30)
cat("after the disk filled\\n")
"""


@pytest.mark.plugin("sivacor")
def test_a_run_stopped_for_disk_is_torn_down_like_any_other(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """The other failure the poll loop stops a run for, with the same teardown.

    It lives here rather than beside the disk tests because it is the same
    mechanism as the partial OOM above: until #163's review, ``OUT_OF_DISK`` was
    raised from inside the loop, and so skipped uploading the researcher's
    output and removing the container -- which, on a disk that is already full,
    is the one thing that should not be left behind.
    """
    import docker
    from girder.models.file import File

    from girder_sivacor.models.execution_record import ExecutionRecord
    from girder_sivacor.worker_plugin.lib import ORPHAN_LABEL_JOB

    main_file = "main.R"
    stages = [
        {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": main_file}
    ]
    fobj = single_file_package(
        uploads_folder, user, main_file, _R_PRINTS_THEN_SLEEPS
    )

    shortfall = "Ran out of disk space: 0.4 GiB free, below the 2.0 GiB floor."
    with mock.patch(
        "girder_sivacor.worker_plugin.lib.disk_shortfall", return_value=shortfall
    ):
        resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)

    job = server.request(
        path=f"/job/{resp.json['_id']}", method="GET", user=user
    ).json
    assert job["status"] == JobStatus.ERROR
    log = "".join(job["log"])
    assert shortfall in log
    assert "after the disk filled" not in log

    folder = get_submission_folder(
        server, user, job["_id"], submission_collection
    ).json[0]
    stdout_id = folder["meta"].get("stdout_file_id")
    assert stdout_id, "stdout was not uploaded"
    with File().open(File().load(stdout_id, force=True)) as handle:
        assert b"before the disk filled" in handle.read()

    leftovers = docker.from_env().containers.list(
        all=True, filters={"label": f"{ORPHAN_LABEL_JOB}={job['_id']}"}
    )
    assert not leftovers, [c.name for c in leftovers]

    [record] = ExecutionRecord().find({})
    assert record["error"]["code"] == FailureCode.OUT_OF_DISK.value
    # Our own SIGTERM's exit status, not the analysis's: not kept.
    assert record["stages"][0]["exit_code"] is None


@pytest.mark.plugin("sivacor")
def test_a_failing_teardown_does_not_replace_why_the_run_was_stopped(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """The teardown after a stop can fail -- on a full disk, most likely, which
    is the very thing the run was stopped for. It used to come out as an
    ``OSError`` in the permanent record instead of ``out_of_disk``.
    """
    import docker

    from girder_sivacor.models.execution_record import ExecutionRecord
    from girder_sivacor.worker_plugin.lib import ORPHAN_LABEL_JOB

    main_file = "main.R"
    stages = [
        {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": main_file}
    ]
    fobj = single_file_package(
        uploads_folder, user, main_file, _R_PRINTS_THEN_SLEEPS
    )

    shortfall = "Ran out of disk space: 0.4 GiB free, below the 2.0 GiB floor."
    with (
        mock.patch(
            "girder_sivacor.worker_plugin.lib.disk_shortfall", return_value=shortfall
        ),
        # Named only in the teardown, so this fails it and nothing else.
        mock.patch(
            "girder_sivacor.worker_plugin.lib.performance_data_name",
            side_effect=OSError(28, "No space left on device"),
        ),
    ):
        resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)

    job = server.request(
        path=f"/job/{resp.json['_id']}", method="GET", user=user
    ).json
    assert job["status"] == JobStatus.ERROR
    assert shortfall in "".join(job["log"])

    [record] = ExecutionRecord().find({})
    assert record["error"]["code"] == FailureCode.OUT_OF_DISK.value
    assert record["stages"], "the stage row must survive a failed teardown"

    leftovers = docker.from_env().containers.list(
        all=True, filters={"label": f"{ORPHAN_LABEL_JOB}={job['_id']}"}
    )
    assert not leftovers, [c.name for c in leftovers]


@pytest.mark.plugin("sivacor")
def test_a_container_that_would_not_stop_does_not_wedge_the_teardown(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """The teardown for a container ``stop_container`` gave up on.

    A process in an uninterruptible wait cannot be produced on demand, so
    ``stop_container`` is made to report failure after really stopping the
    container. What is under test is the teardown that follows: it must not
    wait on the container (``container.wait()`` and the stream threads would
    never return, with no heartbeat going out), must still report why the run
    was stopped, and must force the container out.
    """
    import docker

    from girder_sivacor.models.execution_record import ExecutionRecord
    from girder_sivacor.worker_plugin import lib

    real_stop = lib.stop_container

    def stop_but_report_stuck(container):
        real_stop(container)
        return False

    main_file = "main.R"
    stages = [
        {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": main_file}
    ]
    fobj = single_file_package(
        uploads_folder, user, main_file, _R_PRINTS_THEN_SLEEPS
    )

    shortfall = "Ran out of disk space: 0.4 GiB free, below the 2.0 GiB floor."
    with (
        mock.patch.object(lib, "disk_shortfall", return_value=shortfall),
        mock.patch.object(lib, "stop_container", stop_but_report_stuck),
        mock.patch.object(
            docker.models.containers.Container, "wait", autospec=True
        ) as wait,
    ):
        resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)

    job = server.request(
        path=f"/job/{resp.json['_id']}", method="GET", user=user
    ).json
    assert job["status"] == JobStatus.ERROR
    assert shortfall in "".join(job["log"])
    # Never waited on without a bound: stop_container's own wait has one, the
    # teardown's would not have.
    assert all(call.kwargs.get("timeout") for call in wait.call_args_list)

    [record] = ExecutionRecord().find({})
    assert record["error"]["code"] == FailureCode.OUT_OF_DISK.value
    assert record["stages"][0]["exit_code"] is None

    leftovers = docker.from_env().containers.list(
        all=True, filters={"label": f"{lib.ORPHAN_LABEL_JOB}={job['_id']}"}
    )
    assert not leftovers, [c.name for c in leftovers]


#: Exit 137 and nothing else to go on -- the state the daemon reports for an OOM
#: kill it failed to observe. It has to be produced this way rather than by a
#: real kill: PID 1 of a pid namespace ignores a SIGKILL sent from inside it, so
#: the analysis cannot kill itself, and on a cgroup v1 host a genuine OOM always
#: carries the flag, so the fallback would never be the thing under test.
_R_EXITS_137 = 'quit(save = "no", status = 137)\n'


@pytest.mark.plugin("sivacor")
def test_a_bare_137_is_reported_as_memory_without_the_daemon_flag(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """A bare 137 carries the diagnosis when the daemon's flag does not.

    Under cgroup v2 the daemon learns of an OOM kill by observing
    ``memory.events`` on a cgroup that is already being torn down, so a
    container that dies a second in can have its exit processed first and report
    ``OOMKilled: false``. That is not hypothetical: it is how the ``rocker`` case
    above failed in CI on 2026-09-16 -- stdout cut off mid-allocation, reported
    as "check stdout/stderr" -- while the ``stata`` case, which lives eight times
    as long, was flagged correctly in the same run, and while a cgroup v1
    workstation could not reproduce either.

    Nothing else in the pipeline SIGKILLs a running analysis: a cancel is
    latched to -123 before the exit code is read, and the orphan sweep only
    touches containers left by a previous worker incarnation. So 137 is taken as
    an OOM kill, and the cost of that is the case this test is written as -- a
    payload that exits 137 by itself is told it ran out of memory. That is the
    deliberate trade: a wrong diagnosis for code that chose a suggestive exit
    code, against no diagnosis at all for every OOM on a cgroup v2 host.
    """
    main_file = "main.R"
    stages = [
        {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": main_file}
    ]
    fobj = single_file_package(uploads_folder, user, main_file, _R_EXITS_137)

    with mock.patch(
        "girder_sivacor.worker_plugin.lib.container_memory_limit",
        return_value=256 * 1024**2,
    ):
        resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)

    resp = server.request(path=f"/job/{resp.json['_id']}", method="GET", user=user)
    assertStatusOk(resp)
    job = resp.json

    assert job["status"] == JobStatus.ERROR
    log = "".join(job["log"])
    # The cap has to be quoted here too: an inferred OOM is reported as the same
    # failure, because the researcher's next move is the same either way.
    assert "memory" in log.lower()
    assert "GiB" in log
    assert "Check stdout/stderr" not in log


@pytest.mark.plugin("sivacor")
def test_a_run_within_its_cap_is_untouched(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """The cap must be invisible to a submission that fits inside it.

    Worth its own test because the cheapest way to make the test above pass is a
    limit low enough to kill everything.
    """
    main_file = "main.R"
    stages = [
        {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": main_file}
    ]
    with (
        tempfile.NamedTemporaryFile(suffix=".tar.gz") as temp_archive,
        tempfile.TemporaryDirectory() as temp_dir,
    ):
        with open(os.path.join(temp_dir, main_file), "w") as f:
            f.write("x <- numeric(1e6)\ncat(length(x))\n")
        with tarfile.open(temp_archive.name, "w:gz") as tar:
            tar.add(temp_dir, arcname=".")
        fobj = upload_test_file(uploads_folder, user, temp_archive.name)

    with mock.patch(
        "girder_sivacor.worker_plugin.lib.container_memory_limit",
        return_value=512 * 1024**2,
    ):
        resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)

    resp = server.request(path=f"/job/{resp.json['_id']}", method="GET", user=user)
    assertStatusOk(resp)
    assert resp.json["status"] == JobStatus.SUCCESS


# --- the pieces, without docker -----------------------------------------------


def _waits(*outcomes):
    """A container whose ``wait(timeout=...)`` returns or raises ``outcomes``."""
    container = mock.Mock(id="c")
    container.wait.side_effect = list(outcomes)
    return container


def test_a_flagged_container_that_exits_in_the_grace_was_killed_whole():
    """Docker sets ``OOMKilled`` a moment before it reports PID 1's exit.

    A poll in that moment sees a running, flagged container; it must not be
    called a partial kill, or an ordinary OOM is misdescribed.
    """
    from girder_sivacor.worker_plugin.lib import exited_within

    assert exited_within(_waits({"StatusCode": 137}), 5)


def test_a_flagged_container_still_running_after_the_grace_is_partial():
    import requests

    from girder_sivacor.worker_plugin.lib import exited_within

    assert not exited_within(_waits(requests.exceptions.ReadTimeout()), 5)
    assert not exited_within(_waits(requests.exceptions.ConnectionError()), 5)


def test_a_vanished_container_has_exited():
    import docker

    from girder_sivacor.worker_plugin.lib import exited_within

    assert exited_within(_waits(docker.errors.NotFound("gone")), 5)


@pytest.mark.parametrize(
    "stop_failure",
    ["timeout", "api_error"],
)
def test_a_failed_stop_falls_back_to_a_kill_and_never_raises(stop_failure):
    """``stop_container`` once spun forever on a ReadTimeout, and let any other
    docker error escape the poll loop -- skipping the teardown that uploads the
    researcher's logs and reporting a docker error instead of the OOM.
    """
    import docker
    import requests

    from girder_sivacor.worker_plugin.lib import stop_container

    container = _waits({"StatusCode": 137})
    container.stop.side_effect = {
        "timeout": requests.exceptions.ReadTimeout(),
        "api_error": docker.errors.APIError("conflict"),
    }[stop_failure]
    assert stop_container(container) is True
    container.kill.assert_called_once()


def test_a_container_that_cannot_be_killed_is_reported_stuck_not_waited_on():
    """A process in an uninterruptible wait outlives SIGKILL.

    ``False`` is what tells the teardown not to block on the container, whose
    streams and ``wait()`` would otherwise never return -- with no heartbeat
    going out, so the job would be reaped as having lost its worker.
    """
    import requests

    from girder_sivacor.worker_plugin.lib import stop_container

    container = _waits(requests.exceptions.ReadTimeout())
    container.stop.side_effect = requests.exceptions.ReadTimeout()
    container.kill.side_effect = requests.exceptions.ReadTimeout()
    assert stop_container(container) is False
    # Bounded: one wait, with a timeout.
    assert container.wait.call_args.kwargs["timeout"] > 0


def test_a_container_gone_before_it_could_be_stopped_has_stopped():
    import docker

    from girder_sivacor.worker_plugin.lib import stop_container

    container = _waits()
    container.stop.side_effect = docker.errors.NotFound("gone")
    assert stop_container(container) is True
    container.wait.assert_not_called()

    container = _waits()
    container.stop.side_effect = docker.errors.APIError("conflict")
    container.kill.side_effect = docker.errors.NotFound("gone")
    assert stop_container(container) is True


@pytest.mark.parametrize("failure", ["not_found", "api_error", "timeout"])
def test_removing_a_container_never_raises(failure):
    """A container that cannot be removed is the orphan sweep's to clear, and
    must not replace the failure the run is being reported with."""
    import docker
    import requests

    from girder_sivacor.worker_plugin.lib import remove_container

    container = mock.Mock(id="c")
    container.remove.side_effect = {
        "not_found": docker.errors.NotFound("gone"),
        "api_error": docker.errors.APIError("in use"),
        "timeout": requests.exceptions.ReadTimeout(),
    }[failure]
    remove_container(container, force=True)
    container.remove.assert_called_once_with(force=True)


def _stats_thread(tmp_path, readings):
    """A collector over ``readings``, with the arithmetic stubbed out."""
    from girder_sivacor.worker_plugin.lib import DockerStatsCollectorThread

    container = mock.Mock()
    container.stats.return_value = iter(readings)
    thread = DockerStatsCollectorThread(container, str(tmp_path / "dockerstats"))
    thread.calculate_memory = mock.Mock(return_value=(0, 0))
    thread.calculate_network_bytes = mock.Mock(return_value=(0, 0))
    thread.calculate_blkio_bytes = mock.Mock(return_value=(0, 0))
    thread.calculate_cpu_percent = mock.Mock(return_value=0.0)
    return thread


_READING = {"read": "2026-11-25T00:00:00Z"}


def test_a_stopped_stats_thread_records_nothing_more(tmp_path):
    """Its directory is deleted after a container that would not stop is given
    up on; the thread outlives that, and must not write there."""
    thread = _stats_thread(tmp_path, [_READING, _READING])
    with mock.patch.object(thread, "_write") as write:
        write.side_effect = lambda *args: thread.stop()
        thread.run()
    write.assert_called_once()


def test_a_write_racing_the_deletion_ends_the_thread_quietly(tmp_path):
    """Told to stop between the check and the write: a traceback in the job
    log here would read as a second failure."""
    thread = _stats_thread(tmp_path, [_READING])

    def deleted_under_it(*args):
        thread.stop()
        raise FileNotFoundError("dockerstats")

    with mock.patch.object(thread, "_write", side_effect=deleted_under_it):
        thread.run()


def test_a_write_failure_while_running_is_still_an_error(tmp_path):
    thread = _stats_thread(tmp_path, [_READING])
    with (
        mock.patch.object(thread, "_write", side_effect=OSError("disk")),
        pytest.raises(OSError),
    ):
        thread.run()


@pytest.mark.parametrize("partial", [False, True])
def test_an_uncapped_oom_message_is_coherent_and_says_what_to_do(partial):
    from girder_sivacor.worker_plugin.lib import out_of_memory_error

    error = out_of_memory_error(None, {}, partial=partial)
    message = str(error)
    assert error.code is FailureCode.OUT_OF_MEMORY
    # "Stopped by the kernel" beside "only some processes were killed" was the
    # contradiction; neither half may claim the whole analysis was killed now.
    assert "by the kernel" not in message
    assert "Reduce the memory your code needs" in message
    assert ("unknown state" in message) is partial


@pytest.mark.parametrize("partial", [False, True])
def test_a_capped_oom_message_quotes_the_cap_either_way(partial):
    from girder_sivacor.worker_plugin.lib import out_of_memory_error

    message = str(out_of_memory_error(GIB, {}, partial=partial))
    assert "(1.0 GiB)" in message
    assert "choose a larger worker size" in message
    assert ("unknown state" in message) is partial


# --- what is kept about it ---------------------------------------------------


def test_the_limit_survives_the_telemetry_allow_list():
    """``mem_limit_bytes`` is what makes ``max_memory_bytes`` interpretable.

    Without it a flavor change silently re-baselines every comparison against
    older records: "peaked at 29 GB" means something different on a 30 GB worker
    than on a 61 GB one.
    """
    from girder_sivacor.telemetry import sanitize_record

    record = sanitize_record(
        {
            "status": "failed",
            "stages": [
                {
                    "image_name": "rocker/r-ver",
                    "image_tag": "4.3.1",
                    "max_memory_bytes": 58 * GIB,
                    "mem_limit_bytes": 59 * GIB,
                }
            ],
            "error": {
                "step": "execute_workflow",
                "code": FailureCode.OUT_OF_MEMORY.value,
                "detail": 59 * GIB,
            },
        },
        "2026-08-11",
    )

    assert record["stages"][0]["mem_limit_bytes"] == 59 * GIB
    assert record["error"]["code"] == "out_of_memory"
    assert record["error"]["detail"] == 59 * GIB


@pytest.mark.parametrize(
    "detail", ["/home/jane/confidential.dta", -1, 3.7, None, "59 GiB"]
)
def test_only_a_byte_count_is_kept_as_the_failure_detail(detail):
    """The detail is a machine fact or it is nothing.

    Same reasoning as every other validator in telemetry.py: a field that
    accepts free text is a field that will eventually carry a path.
    """
    from girder_sivacor.telemetry import sanitize_record

    record = sanitize_record(
        {
            "status": "failed",
            "stages": [],
            "error": {
                "step": "execute_workflow",
                "code": FailureCode.OUT_OF_MEMORY.value,
                "detail": detail,
            },
        },
        "2026-08-11",
    )
    assert record["error"]["detail"] is None
