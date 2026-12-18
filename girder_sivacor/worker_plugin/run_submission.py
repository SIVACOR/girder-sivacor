import datetime
import errno
import hashlib
import io
import json
import logging
import os
import pathlib
import posixpath
import secrets
import shutil
import stat
import tarfile
import tempfile
import traceback
import zipfile
from functools import wraps
from importlib.metadata import version
from zoneinfo import ZoneInfo

import docker
import posix1e
import randomname
from celery.signals import celeryd_after_setup, worker_ready
from girder.constants import AccessType
from girder_client import HttpError
from girder_worker.app import app
from girder_worker.utils import JobStatus
from tro_utils import TROAttributeType, TRPAttribute
from tro_utils.models.hashing import Hasher
from tro_utils.tro_utils import TRO

from .. import sivacorignore
from ..errors import FailureCode, SubmissionError, classify, failure_record
from ..settings import (
    ALWAYS_CLAIMED,
    CLAIMED_ON_REQUEST,
    CONTAINER_RUN,
    PROCEDURE_ROLE_KEY,
    PRUNING_CLAIMS,
    WORKSPACE_PRUNING,
    PluginSettings,
)
from ..statuses import CANCELING, FAILED
from ..telemetry import size_bucket
from .girder_api import GirderApi, dump_to_zip
from .lib import (
    CancelWatcher,
    ProgressBeat,
    _redis_client_sync,
    find_named_files,
    get_project_dir,
    is_julia,
    is_r,
    performance_data_name,
    prefetch_images,
    reap_orphaned_containers,
    recorded_run,
    zip_symlink,
)
from .routing import (
    DISPATCH_QUEUE,
    LOCAL_QUEUE,
    configured_worker_queue,
    instance_id_of,
    is_ephemeral_worker,
    pin_chain,
    stop_accepting_submissions,
    worker_queue,
)

IGNORE_DIRS = [".git", "__pycache__"]
logger = logging.getLogger(__name__)


def timestamp():
    zone = ZoneInfo("America/Chicago")
    return f"[{datetime.datetime.now().astimezone(zone).replace(microsecond=0).isoformat()}]"


def report(api, job_id, message, status=JobStatus.RUNNING):
    """Append a timestamped line to the submission's Girder job log."""
    api.update_job(job_id, log=f"{timestamp()} {message}\n", status=status)


def report_failure(api, job_id, failure, exc, step=None):
    """Mark the job failed, without letting that replace ``exc``.

    Reporting is itself a REST call and has its own ways to fail -- most
    routinely, a job the user cancelled rejects the transition to ERROR. The
    original exception is the one worth propagating.

    Two writes, to two audiences, and the split is the point. The log line is
    the researcher's: it quotes their filenames and their Stata output, and it
    is deleted with the submission. The failure record is the operator's: it is
    kept on ``meta``, survives the submission (see
    :mod:`girder_sivacor.chain`), and holds the class, the frames and -- only
    for the types :data:`~girder_sivacor.errors.PLATFORM_EXCEPTIONS` names --
    the message. Before girder-sivacor#129 there was one stream carrying both,
    which meant it could be neither dropped nor kept.
    """
    try:
        report(api, job_id, f"{failure}: \n\t{exc}", status=JobStatus.ERROR)
    except Exception:
        logger.exception("Could not mark job %s as failed", job_id)
    record_failure(api, job_id, exc, step)


def record_failure(api, job_id, exc, step=None):
    """Send the structured traceback. Never fails the submission.

    Best effort on the same grounds as :func:`report_outcome`: it is called
    from inside an ``except`` that is already handling the researcher's real
    problem, and a post-mortem field must never be allowed to raise a fresh
    exception out of an error path.
    """
    try:
        record = failure_record(exc, traceback.format_tb(exc.__traceback__))
        if step:
            record["step"] = step
        api.record_failure(job_id, record)
    except Exception:
        logger.warning(
            "Could not record the traceback of job %s", job_id, exc_info=True
        )


def report_outcome(api, job_id, exc, step=None):
    """Tell the server which failure code this run ended with (09-A2b).

    Without it every failed submission falls to the house at accrual, because an
    unstamped outcome is not billable (09-U13). That is the safe direction, so
    this is best effort in the strongest sense: it is called from inside an
    ``except`` that is already handling the researcher's real problem, and a
    counter must not be allowed to replace it -- least of all by raising a fresh
    exception out of an error path.
    """
    try:
        api.record_outcome(job_id, *classify(exc), step=step)
    except Exception:
        logger.warning(
            "Could not report the outcome of job %s; its instance's SU will "
            "fall to the house",
            job_id,
            exc_info=True,
        )


def build_execution_record(submission, status, step=None, exc=None):
    """Assemble the anonymous record of how this submission went.

    Deliberately derived only from what the pipeline accumulated in
    ``submission`` under ``telemetry_*`` keys. Nothing is read back off the
    job or folder here, because everything on those is either an identifier or
    reachable from one, and the whole value of these records is that they hold
    neither. The server re-filters this against an allow-list before storing
    it -- see :func:`girder_sivacor.telemetry.sanitize_record`.
    """
    record = {
        "status": status,
        "stack_version": _stack_version(),
        "stages": submission.get("telemetry_stages") or [],
        "package_size_bucket": size_bucket(submission.get("telemetry_package_bytes")),
        # Top-level, not per stage, because one submission gets one volume --
        # the same reason resources.disk_gb is workflow-level. Contrast
        # requested_memory_gb, which the worker records per stage beside the cap
        # that stage was actually given.
        "requested_disk_gb": submission.get("telemetry_requested_disk_gb"),
        "worker": submission.get("telemetry_worker") or {},
        "total_duration_seconds": _elapsed_since(submission.get("telemetry_started")),
    }
    if exc is not None:
        code, detail = classify(exc)
        record["error"] = {
            "step": step,
            "code": code.value,
            "detail": detail,
            # 1-based, and the number of the stage row the failure belongs to,
            # so a record no longer leaves the reader to assume it was the last
            # row. None for a failure outside any stage's execution.
            "stage": submission.get("telemetry_stage"),
        }
    return record


def _stack_version():
    try:
        return version("girder_sivacor")
    except Exception:
        return None


def _elapsed_since(started_iso):
    if not started_iso:
        return None
    try:
        started = datetime.datetime.fromisoformat(started_iso)
    except ValueError:
        return None
    return (datetime.datetime.now(datetime.UTC) - started).total_seconds()


def record_execution(api, submission, status, step=None, exc=None):
    """Send the execution record to the server. Never fails the submission.

    Best effort on the same grounds as the heartbeat: this is reporting data,
    and losing one record is not a reason to turn a finished run into a failed
    one -- least of all on the path that is *already* handling a failure.
    """
    try:
        api.record_execution(build_execution_record(submission, status, step, exc))
    except Exception:
        logger.warning("Could not record execution telemetry", exc_info=True)


def discard_workspace(submission):
    """Delete the scratch directories of a submission that will not continue.

    While the worker shared Girder's database this was a side effect of the
    ``jobs.job.update.after`` handler. That handler now runs on the server,
    which cannot see these paths, so every exit from the pipeline has to do it
    itself.
    """
    for key in ("tmp_dir", "workspace_dir"):
        if path := submission.get(key):
            shutil.rmtree(path, ignore_errors=True)


def settle_canceling_folder(api, submission):
    """Write the terminal folder status a cancel deliberately left pending.

    ``notifications.set_submission_status`` marks a cancelled submission's
    folder :data:`~girder_sivacor.statuses.CANCELING` the moment Girder accepts
    the revoke, which is what stops the user deleting it out from under the
    write-back. Something then has to write the terminal status, and the worker
    is the only party that knows when the write-back is actually finished --
    so this runs at every exit from the chain, after the last upload.

    Best effort, and here that is more than prudence. The likeliest way for
    this to fail is that the folder is already gone, which happens when the
    submission reached a genuinely terminal state and the user deleted it --
    nothing left to settle, and nothing wrong. ``/sivacor/reap`` covers the
    other way to miss it: a worker that dies before reaching here.
    """
    folder_id = submission.get("folder_id")
    if not folder_id:
        # ``prepare_submission`` never ran, so no folder carries a status.
        return
    try:
        folder = api.folder(folder_id)
        if ((folder or {}).get("meta") or {}).get("status") != CANCELING:
            # Only ever overwrite the transitional value. This is also reached
            # for a job that errored, and -- through submission_task's
            # pre-flight check -- for one that left RUNNING some other way;
            # neither of those statuses is ours to rewrite.
            return
        api.set_folder_metadata(folder_id, {"status": FAILED})
    except Exception:
        logger.warning(
            "Could not settle the status of submission folder %s",
            folder_id,
            exc_info=True,
        )


def _classify_vanished_submission(api, submission, exc):
    """Rewrite an HTTP failure that was really the submission being deleted.

    A researcher who cancels a run and then deletes it can get the delete in
    before the worker has finished writing the run's results back: the
    write-back takes about twelve seconds and they need three. The worker's
    next upload is answered ``No such folder``, ``girder_client`` raises
    ``HttpError``, and until 2026-09-04 that reached the permanent record as
    ``UNEXPECTED``/``HttpError`` -- the code reserved for defects, filed
    against a run in which nothing malfunctioned.

    Nothing about the *outcome* changes here: once the folder is gone no retry
    can succeed and the chain has to stop either way. What changes is that the
    event becomes countable apart from real bugs, which is the whole point.

    Decided by asking Girder whether the folder still exists, not by matching
    the text of its error. That message is not ours to depend on, and the
    question -- did this submission stop existing? -- has an authoritative
    answer one GET away. Anything else, including a folder that is still there,
    is left exactly as it was raised.
    """
    if not isinstance(exc, HttpError):
        return exc
    folder_id = submission.get("folder_id")
    if not folder_id or api.folder_exists(folder_id):
        return exc
    return SubmissionError(
        FailureCode.SUBMISSION_DELETED,
        "The submission was deleted while this run's results were being "
        "written back, so there is nowhere left to store them.",
    )


def submission_task(failure):
    """Wrap a pipeline step in its Girder job bookkeeping.

    Each step used to open with a job lookup and close with a near-identical
    ``except`` clause that logged ``failure`` and re-raised. Doing it once here
    also gives the two exits from a submission -- a job that is no longer
    running, and a step that raised -- a single place to drop the workspace.

    The wrapped function is called as ``func(task, api, submission, ...)``.
    """

    def decorator(func):
        @wraps(func)
        def inner(task, submission, *args, **kwargs):
            api = GirderApi.for_task(task)
            job_id = submission["job_id"]
            if api.job(job_id)["status"] != JobStatus.RUNNING:
                return abandon(task, api, submission)
            try:
                return func(task, api, submission, *args, **kwargs)
            except Exception as exc:
                # Before anything is reported: a step that failed only because
                # the submission was deleted underneath it is not a defect, and
                # this is the one place that can still tell.
                failed_with = _classify_vanished_submission(api, submission, exc)
                report_failure(api, job_id, failure, failed_with, func.__name__)
                # After report_failure, which is what transitions the job to
                # ERROR and so fires the hook that creates the attribution row.
                # Stamping first would write onto a row that does not exist yet.
                report_outcome(api, job_id, failed_with, func.__name__)
                # func.__name__ rather than the `failure` prose: the step name
                # is kept forever, so it has to be a stable identifier we chose,
                # not a sentence someone may reword later.
                record_execution(api, submission, "failed", func.__name__, failed_with)
                discard_workspace(submission)
                if failed_with is exc:
                    raise
                raise failed_with from exc

        return inner

    return decorator


def abandon(task, api, submission):
    """Drop the rest of the chain and clean up after a cancelled submission.

    Settling the folder status is the second half of the 2026-09-04 delete
    guard: the cancel left it transitional on purpose, and this is the moment
    the worker is provably finished with the folder -- the chain is being torn
    down and the last upload has already happened.
    """
    if task.request.chain:
        task.request.chain = None
    discard_workspace(submission)
    settle_canceling_folder(api, submission)
    return {"job_id": str(submission["job_id"])}


def safe_tar_extract(tar, path):
    root = os.path.abspath(path)
    for member in tar.getmembers():
        target = os.path.abspath(os.path.join(root, member.name))
        if not target.startswith(root):
            raise SubmissionError(
                FailureCode.UNSAFE_ARCHIVE,
                "Attempted Path Traversal in Tar File: " + member.name,
                detail="path_traversal",
            )

        if member.issym() or member.islnk():
            raise SubmissionError(
                FailureCode.UNSAFE_ARCHIVE,
                "Tar File contains unsafe links: " + member.name,
                detail="unsafe_link",
            )

    tar.extractall(root, members=tar.getmembers(), filter="data")


def _create_submission_folder(api, user_id):
    # Logic to create submission directory based on fileId and image_tag
    settings = api.settings(
        [
            PluginSettings.SUBMISSION_COLLECTION_NAME,
            PluginSettings.EDITORS_GROUP_NAME,
        ]
    )
    root_collection = api.find_or_create_collection(
        settings[PluginSettings.SUBMISSION_COLLECTION_NAME]
    )
    editors_group = api.find_or_create_group(
        settings[PluginSettings.EDITORS_GROUP_NAME]
    )
    api.grant_group_access(
        root_collection["_id"], editors_group["_id"], AccessType.READ
    )

    submission_folder = api.create_folder(
        root_collection["_id"], randomname.get_name(), public=False
    )
    api.set_folder_metadata(submission_folder["_id"], {"creator_id": str(user_id)})
    api.grant_user_access(submission_folder["_id"], user_id, AccessType.READ)
    return submission_folder


def _matlab_perms(target_path, uid=1001):
    for is_default in [False, True]:
        try:
            acl_type = (
                posix1e.ACL_TYPE_DEFAULT if is_default else posix1e.ACL_TYPE_ACCESS
            )
            acl = (
                posix1e.ACL(filedef=target_path)
                if is_default
                else posix1e.ACL(file=target_path)
            )

            # Check if ACL is empty without using len()
            entries = list(acl)

            # If creating a Default ACL for the first time,
            # you MUST include the base (minimal) entries.
            if is_default and not entries:
                access_acl = posix1e.ACL(file=target_path)
                for entry in access_acl:
                    if entry.tag_type in [
                        posix1e.ACL_USER_OBJ,
                        posix1e.ACL_GROUP_OBJ,
                        posix1e.ACL_OTHER,
                    ]:
                        new_e = acl.append()
                        new_e.tag_type = entry.tag_type
                        new_e.permset = entry.permset

            # Now find or add user {uid}
            found = False
            for entry in acl:
                if entry.tag_type == posix1e.ACL_USER and entry.qualifier == uid:
                    new_entry = entry
                    found = True
                    break

            if not found:
                new_entry = acl.append()
                new_entry.tag_type = posix1e.ACL_USER
                new_entry.qualifier = uid

            new_entry.permset.clear()
            for perm in [posix1e.ACL_READ, posix1e.ACL_WRITE, posix1e.ACL_EXECUTE]:
                new_entry.permset.add(perm)

            acl.calc_mask()
            acl.applyto(target_path, acl_type)

        except OSError:
            if is_default:
                continue
            raise


def _support_email(api):
    """The deployment's support address, read once per submission (#152).

    From ``/system/public_settings`` because a remote worker has no Mongo, and
    here rather than where it is quoted because those are failure paths -- the
    worst place for another API call. Best-effort: None makes
    ``lib.support_email`` fall back to the default, which is never worth
    failing a submission over.
    """
    try:
        return api.public_settings().get(PluginSettings.SUPPORT_EMAIL)
    except Exception:
        logger.warning("Could not read the support address", exc_info=True)
        return None


@app.task(queue=DISPATCH_QUEUE, bind=True)
def prepare_submission(
    task,
    userId,
    fileId,
    stages,
    job_id,
    requested_memory_gb=None,
    requested_disk_gb=None,
):
    # Both resource figures default so that a chain published by an older server
    # -- one already on the broker when this worker was upgraded -- still runs.
    # They are carried as arguments rather than read off the job because
    # build_execution_record must not read the job at all; see its docstring.
    #
    # requested_disk_gb is None for "no scratch volume", which is every
    # submission until an approved user asks for one. Nothing in the pipeline
    # acts on it yet: C1 records the request, C2 creates the volume.
    # Create a submission directory
    api = GirderApi.for_task(task)
    # Every later step works out of a directory on this machine, so claim the
    # rest of the chain for this worker before doing anything else.
    queue = worker_queue(task)
    pin_chain(task, queue)
    # Tell the server this worker is now spent, BEFORE the slow work below. The
    # autoscaler counts instances that have not claimed anything as available
    # capacity, so every second this goes unrecorded is a second it may refuse to
    # create the instance the next submission needs (D8 / P3.5).
    api.claim(job_id, queue)
    # Record the same fact where *this worker* can read it back after a restart.
    # Written before the cancel below, because the cancel is the perishable half:
    # it dies with the process, and a RECOVERY restart mid-chain would otherwise
    # rejoin the dispatch queue and reserve a submission it cannot start. See
    # _decline_dispatch_if_spent.
    if instance_id := instance_id_of(queue):
        _mark_spent(instance_id)
    # ...and, if this instance exists only to serve one submission, stop taking new
    # ones now. Best-effort: failing to cancel the consumer means the controller may
    # over-count headroom, which is worth a warning but never worth failing a
    # submission that is otherwise fine.
    try:
        stop_accepting_submissions(app, task)
    except Exception:
        logger.warning("Failed to stop consuming the dispatch queue", exc_info=True)
    # Everything the execution record needs that is known before the run
    # starts. Carried on the submission dict so each step hands it to the next.
    telemetry = {
        "telemetry_started": datetime.datetime.now(datetime.UTC).isoformat(),
        "telemetry_requested_memory_gb": requested_memory_gb,
        "telemetry_requested_disk_gb": requested_disk_gb,
    }
    try:
        submission_folder = _create_submission_folder(api, userId)
        # The TRS profile version submit_job pinned. Read off the job, not taken
        # as an argument, so the chain's signature stays one an older worker
        # accepts. None for a job submitted before versions existed, which
        # _run_tro answers with the setting, as every chain did before.
        job_meta = api.job(job_id).get("meta", {})
        trs_version = job_meta.get("trs_version")
        # Read off the job for the same reason as the version above. Absent
        # on a job submitted before it was a choice, which means off.
        keyed_hashing = wants_keyed_hashing(job_meta)
        # Move file to the submission directory
        fobj = api.file(fileId)
        telemetry["telemetry_package_bytes"] = fobj.get("size")
        api.annotate_item_type(fobj, "submission_file")
        api.move_item(fobj["itemId"], submission_folder["_id"])
        api.set_folder_metadata(
            submission_folder["_id"],
            {
                "stages": stages,
                "status": "submitted",
                "job_id": str(job_id),
                # On the folder as well as the job because this is what the UI
                # reads: the workflow exporter builds its YAML from the
                # submission folder's metadata, and the size has to round-trip.
                "requested_memory_gb": requested_memory_gb,
                # Likewise on the folder for the exporter's round-trip.
                #
                # **None here removes the key rather than storing it**, because
                # Girder's metadata PUT treats null as a delete. So the folder
                # carries this only for a submission that asked for a volume,
                # while the *job* document stores None -- the two are written by
                # different mechanisms and do not behave the same way. That
                # asymmetry is fine, and is arguably what you want: the exporter
                # builds its YAML from the folder, and a submission with no
                # volume should export no disk_gb at all rather than an explicit
                # null a re-import would have to interpret.
                "requested_disk_gb": requested_disk_gb,
                # Outlives the job, which retention deletes first. (None removes
                # the key, as above.)
                "trs_version": trs_version,
                # For the exporter's round-trip, like the size above.
                "keyed_hashing": keyed_hashing,
            },
        )
        report(api, job_id, f"New submission: '{submission_folder['name']}' created.")
        return {
            "folder_id": str(submission_folder["_id"]),
            "file_id": str(fobj["_id"]),
            "job_id": str(job_id),
            "stages": stages,
            "queue": queue,
            "support_email": _support_email(api),
            "trs_version": trs_version,
            "keyed_hashing": keyed_hashing,
            **telemetry,
        }
    except Exception as exc:
        report_failure(
            api, job_id, "Failed to prepare submission", exc, "prepare_submission"
        )
        # This step is not wrapped by submission_task, so it needs its own
        # stamp -- the head of the chain does its own job bookkeeping.
        report_outcome(api, job_id, exc, "prepare_submission")
        record_execution(api, telemetry, "failed", "prepare_submission", exc)
        raise


#: Ends every refusal that can only happen after the run.
_AFTER_RUN = "The run finished, but nothing was pruned or published."


# Paths in these messages are the researcher's: they go to the job log, never
# into a detail, which is kept forever.


def read_ignore_file(project_dir, source):
    """The bytes of the ``.sivacorignore`` at ``source`` (package-relative).

    A stage can leave a link or a special file there, so neither is followed:
    ``O_NOFOLLOW``, ``O_NONBLOCK`` so a FIFO cannot hang the open, and the
    type checked on the descriptor opened. A file over the limit is refused.
    """
    path = pathlib.Path(project_dir) / source
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        # ELOOP is O_NOFOLLOW meeting a symlink; ENXIO is opening a socket.
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise _unreadable(source, "it is a link or a special file") from None
        raise _unreadable(source, exc.strerror) from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise _unreadable(source, "it is a link or a special file")
        try:
            data = handle.read(sivacorignore.IGNORE_FILE_READ_LIMIT + 1)
        except OSError as exc:
            raise _unreadable(source, exc.strerror) from None
    if len(data) > sivacorignore.IGNORE_FILE_READ_LIMIT:
        raise SubmissionError(
            FailureCode.IGNORE_FILE_INVALID,
            f"{sivacorignore.printable(source)} is larger than "
            f"{sivacorignore.IGNORE_FILE_READ_LIMIT // (1024 * 1024)} MB, so its "
            "rules for pruning the replication package were not read. A "
            ".sivacorignore holds patterns, not file lists: replace long lists "
            "of paths with the directories or wildcards that cover them.",
        )
    return data


def _unreadable(source, reason):
    return SubmissionError(
        FailureCode.IGNORE_FILE_UNREADABLE,
        f"{sivacorignore.printable(source)} could not be read ({reason}), so "
        f"the rules for pruning the replication package cannot be read. "
        f"{_AFTER_RUN} Make sure your code does not replace .sivacorignore or "
        "change its permissions.",
    )


def _rules_at(project_dir, source):
    """``(rules, pin)`` for the ``.sivacorignore`` at ``source``, or the
    defaults; ``pin`` is its path and sha256, or ``None``."""
    data = read_ignore_file(project_dir, source) if source else b""
    try:
        rules = sivacorignore.Rules.from_text(source, sivacorignore.decode(data))
    except sivacorignore.InvalidPattern as exc:
        raise SubmissionError(
            FailureCode.IGNORE_FILE_INVALID,
            f"Line {exc.lineno} of {sivacorignore.printable(source)}, "
            f"'{sivacorignore.printable(exc.pattern)}', is not a valid pattern: "
            f"{exc.reason}, so it would remove nothing.",
        ) from None
    pin = {"path": source, "sha256": hashlib.sha256(data).hexdigest()} if source else None
    return rules, pin


def _refuse_violations(rules, main_file_paths):
    violations = sivacorignore.find_violations(rules, main_file_paths)
    if not violations:
        return
    listed = "\n".join(f"  - {v}" for v in violations)
    raise SubmissionError(
        FailureCode.IGNORE_FILE_INVALID,
        ".sivacorignore would delete files that must stay in the replication "
        "package: the main file of every stage, which the certificate says was "
        "run, and .sivacorignore itself, which records what was removed.\n"
        f"{listed}\n"
        "Narrow those patterns, or add a negation such as '!main.do' after "
        "them (a negation cannot rescue a file inside an ignored directory -- "
        "ignore the directory's other contents instead).",
    )


def protected_files_check(project_dir, stages):
    """Refuse an extracted package whose ``.sivacorignore`` would delete a
    main file or itself, before any image is pulled. Returns its pin."""
    project_dir = pathlib.Path(project_dir)
    main_files = [stage["main_file"] for stage in stages]
    found = find_named_files(project_dir, [*main_files, sivacorignore.IGNORE_FILENAME])
    source = sivacorignore.choose_ignore_file(found.pop(sivacorignore.IGNORE_FILENAME))
    rules, pin = _rules_at(project_dir, source)
    # Which copy a stage runs is not known yet, so every one is protected. A
    # name found twice fails as MAIN_FILE_AMBIGUOUS before it runs instead.
    _refuse_violations(rules, [p[0] for p in found.values() if len(p) == 1])
    return pin


def _is_listed_file(project_dir, relative):
    """Whether ``os.walk`` would list ``relative`` as a file: no symlinked
    directory on the way, and not a directory or a link to one itself."""
    path = project_dir
    for part in pathlib.PurePosixPath(relative).parent.parts:
        path = path / part
        try:
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                return False
        except OSError:
            return False
    path = project_dir / relative
    return os.path.lexists(path) and not os.path.isdir(path)


def _governing_after_run(project_dir, resolved, pinned):
    """The pinned ``.sivacorignore``, or one beside or above a main file the
    stages ran, whichever governs. One anywhere else belongs to a dependency
    the run fetched (``renv/library``, a clone), not to the researcher."""
    directories = {""}
    for path in resolved:
        directory = posixpath.dirname(path)
        while directory not in directories:
            directories.add(directory)
            directory = posixpath.dirname(directory)
    candidates = [posixpath.join(d, sivacorignore.IGNORE_FILENAME) for d in directories]
    if pinned:
        candidates.append(pinned["path"])
    return sivacorignore.choose_ignore_file(
        [c for c in candidates if _is_listed_file(project_dir, c)]
    )


def prune_rules(project_dir, resolved, pinned):
    """The uploaded rules, refused if the run changed them or they would
    delete a main file the stages ran (``resolved``): an earlier stage can
    write a later one's. ``pinned`` is :func:`protected_files_check`'s."""
    project_dir = pathlib.Path(project_dir)
    source = _governing_after_run(project_dir, resolved, pinned)
    rules, pin = _rules_at(project_dir, source)
    if pin != pinned:
        raise _ignore_file_changed(pinned, pin)
    _refuse_violations(rules, resolved)
    return rules


def _ignore_file_changed(pinned, found):
    def name(pin):
        return sivacorignore.printable(pin["path"])

    if pinned is None:
        what = f"the package had no .sivacorignore, and the run created {name(found)}"
    elif found is None or found["path"] != pinned["path"]:
        what = f"{name(pinned)} was removed, moved or replaced"
        if found is not None:
            what += f", and {name(found)} would now take its place"
    else:
        what = f"{name(pinned)} was modified"
    return SubmissionError(
        FailureCode.IGNORE_FILE_INVALID,
        "The rules for pruning the replication package are the .sivacorignore "
        f"it was uploaded with, and the run changed them: {what}. "
        f"{_AFTER_RUN} Make sure your code does not create, edit, move or "
        "delete .sivacorignore files beside your own code.",
    )


def _prune(project_dir, rules):
    """Delete what ``rules`` match; the package-relative paths deleted.

    Removed directories are not descended into, so judging each entry with
    :meth:`Rules.excluded_by` agrees with :meth:`Rules.pruned_by`. A symlink
    is judged as a file, as git judges one, and unlinked, never followed.
    """
    project_dir = pathlib.Path(project_dir)
    removed = []
    for root, dirs, files in os.walk(project_dir / rules.base, topdown=True):
        root_path = pathlib.Path(root)
        kept_dirs = []
        for d in dirs:
            dir_p = root_path / d
            relative = dir_p.relative_to(project_dir).as_posix()
            link = dir_p.is_symlink()
            if rules.excluded_by(relative, is_dir=not link):
                _delete(project_dir, dir_p, tree=not link)
                removed.append(relative if link else relative + "/")
            else:
                kept_dirs.append(d)
        dirs[:] = kept_dirs
        for f in files:
            file_p = root_path / f
            relative = file_p.relative_to(project_dir).as_posix()
            if rules.excluded_by(relative):
                _delete(project_dir, file_p, tree=False)
                removed.append(relative)
    return removed


def _rmtree(path):
    """``shutil.rmtree``, raising with the full path of the first failure;
    which failure it re-raises differs between Python patch releases."""
    failures = []

    def onexc(function, failed, exc):
        failures.append(failed)
        raise exc

    try:
        shutil.rmtree(path, onexc=onexc)
    except OSError as exc:
        if failures:
            exc.filename = failures[0]
        raise


def _owned(st):
    return st.st_uid == os.geteuid()


def _take_back_permissions(directories):
    """Add ``u+rwx`` to each of ``directories`` the worker owns, and below,
    never following a link: a stage runs as the worker and can lock what it
    made (``chmod -w``, ``mkdtemp``, ``umask 077``)."""
    pending = list(directories)
    while pending:
        directory = pending.pop()
        try:
            st = os.lstat(directory)
            if not stat.S_ISDIR(st.st_mode) or not _owned(st):
                continue
            if st.st_mode & 0o700 != 0o700:
                os.chmod(directory, stat.S_IMODE(st.st_mode) | 0o700)
            with os.scandir(directory) as entries:
                pending.extend(
                    e.path for e in entries if e.is_dir(follow_symlinks=False)
                )
        except OSError:
            continue


def _delete(project_dir, path, tree):
    """Remove ``path`` (a whole tree if ``tree``), retrying a permission error
    after :func:`_take_back_permissions`. What still cannot go is not the
    worker's -- a MATLAB stage runs as another uid -- so the house pays."""
    remove = _rmtree if tree else os.unlink
    try:
        remove(path)
        return
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM):
            raise
    _take_back_permissions([path.parent, path] if tree else [path.parent])
    try:
        remove(path)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM):
            raise
        # The entry it failed on, which may be deep inside a pruned directory.
        failed = pathlib.Path(exc.filename or path)
        try:
            where = failed.relative_to(project_dir).as_posix()
        except ValueError:
            where = failed.name
        raise SubmissionError(
            FailureCode.PRUNE_BLOCKED,
            f"{sivacorignore.printable(where)} could not be removed "
            f"({exc.strerror}), so the files .sivacorignore names could not "
            f"all be pruned. {_AFTER_RUN} This is not charged to you; if your "
            "code makes files or directories private or read-only, leaving "
            "them writable avoids it.",
        ) from None


@app.task(queue=DISPATCH_QUEUE, bind=True)
@submission_task("Failed to create workspace")
def create_workspace(task, api, submission):
    report(api, submission["job_id"], "Creating workspace from source folder.")

    submission["tmp_dir"] = f"/tmp/tmp-{submission['folder_id']}"
    os.makedirs(submission["tmp_dir"], exist_ok=False)
    # add sticky bit to tmp_dir
    os.chmod(submission["tmp_dir"], 0o1777)

    workspace_dir = f"/tmp/workspace-{submission['folder_id']}"
    submission["workspace_dir"] = workspace_dir
    project_dir = get_project_dir(submission)
    os.makedirs(project_dir, exist_ok=False)
    # Give read/write/execute permissions to myself
    _matlab_perms(project_dir, uid=os.getuid())
    # Give read/write/execute permissions to Matlab user
    _matlab_perms(project_dir, uid=1001)
    # Ensure R library directory for user install.packages exists
    for stage in submission.get("stages", []):
        if is_r(stage["image_name"]):
            os.makedirs(os.path.join(workspace_dir, "R", "library"), exist_ok=True)
        # The Julia depot, for the same reason and in the same place: a sibling
        # of project/, never inside it. Arrangements are built by walking
        # project_dir, so a depot under it would hash every package a stage
        # installs into the TRO composition and ship them inside the
        # researcher's replication package. HOME is /workspace in the container,
        # so ~/.julia lands here.
        #
        # It is also what makes a setup stage worth writing: the depot is part
        # of the workspace, so packages a `Pkg.instantiate()` stage downloads
        # are still there for the stage that runs the analysis.
        if is_julia(stage["image_name"]):
            os.makedirs(os.path.join(workspace_dir, ".julia"), exist_ok=True)

    fobj = api.file(submission["file_id"])
    temp_filename = os.path.join(workspace_dir, fobj["name"])

    # Downloading and unpacking a multi-gigabyte package is silent to the
    # server for its whole duration. ProgressBeat makes it visible, so
    # the autoscaler does not think the instance is stalled and kill it.
    downloaded = 0
    extracted_members = 0
    beat = ProgressBeat(
        api,
        submission["job_id"],
        log_message=lambda: (
            f"Still preparing the workspace ({downloaded / 1024**3:.1f} GiB "
            f"downloaded, {extracted_members} files unpacked)"
        ),
    )

    try:
        # Chunked rather than api.download_file(): girder_client's downloadFile
        # takes no progress callback, and the iterator it does expose is the
        # only seam this has. Same CHUNK_SIZE as every other read.
        with open(temp_filename, "wb") as dest:
            for chunk in api.file_chunks(fobj["_id"]):
                dest.write(chunk)
                downloaded += len(chunk)
                beat.tick()
        # File is either a zip or tar archive; extract accordingly
        extracted = False
        try:
            if zipfile.is_zipfile(temp_filename):
                with zipfile.ZipFile(temp_filename, "r") as zip_ref:
                    # Per member rather than extractall() for the same reason as
                    # the download: it is the only place a tick can go.
                    # ZipFile.extract() sanitizes member paths exactly as
                    # extractall() does -- both route through _extract_member --
                    # so this is not a weakening of the zip-slip guard.
                    for member in zip_ref.infolist():
                        zip_ref.extract(member, project_dir)
                        extracted_members += 1
                        beat.tick()
                extracted = True
                print("Extracted as a zip file.")
        except zipfile.BadZipFile:
            print("Not a zip file, trying tar...")

        try:
            if tarfile.is_tarfile(temp_filename) and not extracted:
                with tarfile.open(temp_filename, "r:*") as tar_ref:
                    safe_tar_extract(tar_ref, project_dir)
                extracted = True
                print("Extracted as a tar file.")
        except tarfile.TarError as e:
            print(f"Not a tar file either... Reason: {e}")
            raise SubmissionError(
                FailureCode.UNSUPPORTED_ARCHIVE,
                "Unsupported file format for workspace creation.",
            )
    finally:
        if os.path.exists(temp_filename):
            os.remove(temp_filename)

    submission["ignore_file"] = protected_files_check(
        project_dir, submission.get("stages", [])
    )
    return submission


@app.task(queue=DISPATCH_QUEUE, bind=True)
@submission_task("Failed to fetch analysis images")
def fetch_images(task, api, submission):
    """Fetch every image this submission needs, once, before stage 1.

    A step of its own rather than a few lines inside ``create_workspace``,
    because it is the step most likely to fail and the one whose failure a
    reader most needs to find: it gets its own entry in the job tree, its own
    duration, and its own name in the permanent execution record, so "failed
    before any stage ran" becomes countable instead of being folded into
    workspace creation.

    It runs *before* the initial arrangement rather than after. Pulling touches
    no workspace file, so the TRO is unaffected either way -- but hashing the
    whole workspace is real work, and there is no reason to do it for a
    submission whose images cannot be fetched.

    See :func:`~girder_sivacor.worker_plugin.lib.prefetch_images` for why the
    pull moved here from ``recorded_run``.
    """
    report(api, submission["job_id"], "Fetching analysis images.")
    if not prefetch_images(
        docker.from_env(), api, submission, CancelWatcher(api, submission["job_id"])
    ):
        # Cancelled between images. Same exit as a cancelled container run: the
        # chain is dropped, the workspace goes, and the folder's transitional
        # `canceling` status is settled here because this worker is provably
        # finished with it.
        return abandon(task, api, submission)
    return submission


#: The keyed algorithm every arrangement of a submission that opted in to
#: keyed hashing is hashed with, and the plain one the final arrangement adds.
#: See :func:`_hasher`.
KEYED_ALGORITHM = "hmac-sha256"
PLAIN_ALGORITHM = "sha256"


def wants_keyed_hashing(doc):
    """Whether a workflow, job ``meta`` or submission dict opted in.

    The one definition of the default, which is off: submit_job reads the
    workflow with it, prepare_submission the job, and ``_run_tro`` the
    submission dict. The schema deliberately states no default, because
    jsonschema validation would not apply it and a published one would look
    authoritative. Absent and ``None`` are off, so a job or a chain an older
    server published stays on plain sha256.
    """
    return bool(doc.get("keyed_hashing"))


def _create_hmac_key(api, submission):
    """Make this submission's HMAC key and store it beside its declaration.

    256 random bits, written as 64 hex characters with **no** trailing
    newline: tro-utils keys with a key file's bytes as they are, so this is
    what makes ``--hmac-key-file`` and ``--hmac-key "$(cat ...)"`` agree.

    The key lives in the submission folder, not on the submission dict. That
    dict travels through the broker and is recorded as ``args`` on every chain
    job in Mongo; a Girder file has the access of the folder holding it, which
    is already the access of the researcher's (possibly restricted) upload, and
    it goes when the submission does. Only the file id rides the chain, and its
    presence is what tells later steps to hash with the key.
    """
    key = secrets.token_hex(32).encode()
    fobj = api.upload_bytes(
        submission["folder_id"],
        key,
        f"tro-{submission['job_id']}.hmac.key",
        mime_type="text/plain",
        item_type="tro_hmac_key",
    )
    submission["hmac_key_file_id"] = str(fobj["_id"])
    api.set_folder_metadata(
        submission["folder_id"], {"hmac_key_file_id": submission["hmac_key_file_id"]}
    )


def _hasher(api, submission, final):
    """The hashes an arrangement records, or ``None`` for plain sha256.

    Keyed hashing is opt-in per submission (see :func:`wants_keyed_hashing`);
    without it there is no key and every arrangement is plain sha256. With
    it, every arrangement is hashed with ``hmac-sha256`` only, so a file
    present in the workspace at some point -- restricted data, before ``.sivacorignore``
    removes it -- is never recorded under a hash anyone can recompute without
    the key. Low-entropy data could otherwise be recovered from its sha256 by
    guessing. The final arrangement, taken after pruning, adds ``sha256``, so
    the published package can be verified by anyone; a file that survives
    unchanged to the end therefore carries both hashes in every arrangement it
    appears in, since hashes belong to the artifact, not the arrangement.

    The key id is the job id, already the declaration's file name. A chain
    that did not opt in, or whose first arrangement predates keyed hashing,
    has no key, and stays on sha256 throughout: tro-utils refuses an
    arrangement that shares no algorithm with the artifacts already recorded.
    """
    if not (file_id := submission.get("hmac_key_file_id")):
        return None
    key = io.BytesIO()
    api.download_file(file_id, key)
    algorithms = (KEYED_ALGORITHM, PLAIN_ALGORITHM) if final else (KEYED_ALGORITHM,)
    return Hasher(
        algorithms=algorithms, hmac_key=key.getvalue(), key_id=submission["job_id"]
    )


def _procedure_id(tro, role):
    """The ``@id`` of the procedure the declaration's TRS marks with ``role``.

    Read from the declaration rather than the setting, so a performance names
    a procedure of the profile the submission is pinned to. The profile's
    validator requires each role exactly once (13-D3 of
    ``development_notes/13_trov_0_2_plan.md``).
    """
    trs = tro.data["@graph"][0]["trov:wasAssembledBy"]
    procedures = trs.get("trov:hasOperatingProcedure", [])
    if not isinstance(procedures, list):
        procedures = [procedures]
    for procedure in procedures:
        if procedure.get(PROCEDURE_ROLE_KEY) == role:
            return procedure["@id"]
    raise RuntimeError(
        f"The TRS profile declares no operating procedure with "
        f"{PROCEDURE_ROLE_KEY} {role!r}"
    )


def _add_tro_attributes(tro):
    """Claim what the finished declaration shows about the TRO as a whole.

    Derived from the declaration alone, never from the workspace, so a claim
    cannot disagree with the record it is signed with -- and the sign step,
    which calls this, stays workspace-free on the manager (13-D7).

    * ``trov:IdentifiesAllInputData`` when every execution performance claims
      ``trov:RequiredInputDataLocalBeforeRun``: nothing was reachable but the
      workspace, which the arrangements hash. Warranted by those claims.
    * ``trov:InputsExcluded`` / ``trov:OutputsExcluded`` when pruning removed
      a path that was in the first arrangement / one that was not.
    """
    container_run = _procedure_id(tro, CONTAINER_RUN)
    pruning = _procedure_id(tro, WORKSPACE_PRUNING)
    performances = tro.list_performances()

    local_data = TRPAttribute.REQUIRE_LOCAL_DATA.value
    runs = [p for p in performances if _procedure_of(p) == container_run]
    warrants = [
        next(
            (a["@id"] for a in _performance_attributes_of(run) if a["@type"] == local_data),
            None,
        )
        for run in runs
    ]
    if runs and all(warrants):
        tro.add_attribute(TROAttributeType.IDENTIFIES_ALL_INPUT, warranted_by=warrants)

    prune = next((p for p in performances if _procedure_of(p) == pruning), None)
    if prune is None:
        return
    before = tro.get_arrangement_path_hash_map(_arrangement_of(prune, "accessed"))
    after = tro.get_arrangement_path_hash_map(_arrangement_of(prune, "contributed"))
    initial = tro.get_arrangement_path_hash_map("arrangement/0")
    removed = set(before) - set(after)
    for claim, found in zip(
        PRUNING_CLAIMS, (removed & set(initial), removed - set(initial))
    ):
        if found:
            tro.add_attribute(claim)


def _procedure_of(performance):
    procedure = performance.get("trov:procedure")
    return procedure.get("@id") if isinstance(procedure, dict) else procedure


def _performance_attributes_of(performance):
    attributes = performance.get("trov:hasPerformanceAttribute", [])
    return attributes if isinstance(attributes, list) else [attributes]


def _arrangement_of(performance, direction):
    key = {
        "accessed": "trov:accessedArrangement",
        "contributed": "trov:contributedToArrangement",
    }[direction]
    (binding,) = performance[key]
    return binding["trov:arrangement"]["@id"]


def _plural(count, noun):
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _run_tro(task, api, submission, action, inumber, condition, stage_index=None):
    """Body shared by :func:`run_tro` and :func:`sign_tro`.

    Split out so the signing action can be its own celery task on
    :data:`LOCAL_QUEUE` -- see :data:`~.routing.UNPINNED_TASKS`. Everything here
    reaches Girder over REST and, for ``action == "sign"``, touches no workspace
    path, so it runs equally well on the manager or on the worker.
    """
    report(
        api,
        submission["job_id"],
        f"Running TRO utilities in the workspace. ({action})",
    )
    # ``condition`` is no longer read. Its one value, "is_pruned", skipped the
    # final arrangement when pruning removed nothing -- which, with keyed
    # hashing, would leave the published package hashed only with a key the
    # public does not have. Chains published by an older server still pass
    # it, so the parameter stays and is ignored.

    folder_id = submission["folder_id"]
    submission_folder = api.folder(folder_id)
    # Neither GPG setting is needed unless we are signing. Since tro-utils 0.4.6
    # the keyring is only touched by attach_public_key(), which runs from
    # request_timestamp() -- so a non-signing step needs no fingerprint, no
    # passphrase, and no keyring at all. Asking for them unconditionally would
    # ship the TRS signing credential to every remote worker, 4 + 2N times per
    # submission, for nothing.
    #
    # tro-utils reads the profile only when it creates the declaration, i.e. on
    # the first TRO step -- after that the TRS block is fixed in the file -- so
    # it is fetched only then.
    starts_declaration = submission.get("troId") is None
    pinned = submission.get("trs_version")
    setting_keys = (
        [PluginSettings.TRO_PROFILE] if starts_declaration and pinned is None else []
    )
    if action == "sign":
        setting_keys += [
            PluginSettings.TRO_GPG_FINGERPRINT,
            PluginSettings.TRO_GPG_PASSPHRASE,
        ]
    settings = api.settings(setting_keys) if setting_keys else {}

    tro_file = f"/tmp/tro-{submission['job_id']}.jsonld"
    tro_obj = None
    if submission.get("troId") is not None:
        tro_obj = api.file(submission["troId"])
        api.download_file(tro_obj["_id"], tro_file)

    with tempfile.NamedTemporaryFile(delete=True) as profile:
        if starts_declaration:
            profile.write(json.dumps(_trs_profile(api, pinned, settings)).encode())
            profile.seek(0)
        tro = TRO(
            filepath=tro_file,
            # Both None for every non-signing action. trs_signature() raises a
            # clear RuntimeError for either one missing, so a mis-routed sign step
            # fails loudly rather than silently producing an unsigned TRO.
            gpg_fingerprint=settings.get(PluginSettings.TRO_GPG_FINGERPRINT),
            gpg_passphrase=settings.get(PluginSettings.TRO_GPG_PASSPHRASE),
            profile=profile.name if starts_declaration else None,
            extra_context={"sivacor": "https://vocabulary.sivacor.org/0.1/"},
            # No tro_creator: the TRS that assembles and signs the TRO is its
            # creator, which tro-utils writes as a reference to the TRS @id.
            # The former "SIVACOR/tro_utils" credited an unidentified third
            # organization; the tool is already recorded as trov:createdWith.
            tro_name=submission_folder["name"],
            tro_description="SIVACOR Run",
        )

    meta = {}
    project_dir = get_project_dir(submission)
    if action == "add_arrangement":
        arrangements = tro.list_arrangements()
        # After pruning, the last arrangement of every chain. Recognised by its
        # number rather than a new argument so a chain an older server
        # published is labelled the same way.
        final = stage_index is None and inumber == len(submission.get("stages", [])) + 1
        if not arrangements:
            # The first TRO step, so the key is made here: nothing has been
            # hashed yet, and a chain that dies before this point needs none.
            # Only when the submission asked for it -- no key, no keyed hash.
            if wants_keyed_hashing(submission):
                _create_hmac_key(api, submission)
            tro.add_arrangement(
                project_dir,
                comment="Before executing workflow",
                ignore_dirs=IGNORE_DIRS,
                hasher=_hasher(api, submission, final=False),
            )
        elif final:
            tro.add_arrangement(
                project_dir,
                comment="After pruning workspace",
                ignore_dirs=IGNORE_DIRS,
                resolve_symlinks=False,
                hasher=_hasher(api, submission, final=True),
            )
        else:
            # The step number is the STAGE, passed explicitly rather than read
            # off the arrangement counter. The two are equal again now that a
            # stage means one performance, but a wrong comment in a signed
            # document is worth no less care than a wrong number, and the
            # fallback keeps a chain published by an older server meaning what
            # it meant.
            step = inumber if stage_index is None else stage_index + 1
            tro.add_arrangement(
                project_dir,
                comment=f"After executing workflow step {step}",
                ignore_dirs=IGNORE_DIRS,
                resolve_symlinks=False,
                hasher=_hasher(api, submission, final=False),
            )
    elif action == "prune_performance":
        runs = submission.get("runs", [])
        run = runs[-1] if runs else {}
        # Counted from the two arrangements the performance links, so the
        # comment cannot disagree with what the declaration records -- including
        # when nothing was removed, which is now recorded rather than skipped.
        removed = set(tro.get_arrangement_path_hash_map(f"arrangement/{inumber}"))
        removed -= set(tro.get_arrangement_path_hash_map(f"arrangement/{inumber + 1}"))
        tro.add_performance(
            _run_instant(run["run_start_time"]),
            _run_instant(run["run_end_time"]),
            comment=(
                "SIVACOR Workspace pruning step "
                f"({_plural(len(removed), 'file')} removed)"
            ),
            accessed_arrangement=(f"arrangement/{inumber}", "/workspace"),
            modified_arrangement=(f"arrangement/{inumber + 1}", "/workspace"),
            attrs=run.get("run_attrs", []),
            # The procedure carries the link to the docs describing the step,
            # once, in the TRS -- not a per-performance rdfs:seeAlso.
            procedure=_procedure_id(tro, WORKSPACE_PRUNING),
        )
    elif action == "add_performance":
        stages = submission.get("stages", [])
        index = inumber if stage_index is None else stage_index
        main_file = stages[index].get("main_file", "unknown")
        runs = submission.get("runs", [])
        run = runs[-1] if runs else {}
        extra_attributes = _performance_attributes(api, folder_id, index + 1)

        comment = f"SIVACOR workflow execution ({main_file}) step {index + 1}"
        tro.add_performance(
            _run_instant(run["run_start_time"]),
            _run_instant(run["run_end_time"]),
            comment=comment,
            accessed_arrangement=(f"arrangement/{inumber}", "/workspace"),
            modified_arrangement=(f"arrangement/{inumber + 1}", "/workspace"),
            attrs=run.get("run_attrs", []),
            extra_attributes=extra_attributes,
            procedure=_procedure_id(tro, CONTAINER_RUN),
            command=run.get("command"),
        )
    elif action == "sign":
        # First, so the signature covers the claims: request_timestamp() saves
        # the declaration before hashing it. A failed timestamp uploads nothing,
        # and the retry derives them again from the declaration it downloads.
        _add_tro_attributes(tro)
        tro.request_timestamp()

        for meta_key, filename, nice_name in zip(
            ("sig_file_id", "tsr_file_id"),
            (tro.sig_filename, tro.tsr_filename),
            ("tro_signature", "tro_timestamp"),
        ):
            fobj = api.upload_file(
                folder_id, filename, mime_type="text/plain", item_type=nice_name
            )
            meta[meta_key] = str(fobj["_id"])
            os.remove(filename)

    tro.save()
    if tro_obj:
        api.replace_file(tro_obj["_id"], tro.tro_filename)
    else:
        tro_obj = api.upload_file(
            folder_id,
            tro.tro_filename,
            mime_type="application/ld+json",
            item_type="tro_declaration",
        )
        submission["troId"] = str(tro_obj["_id"])
    os.remove(tro.tro_filename)
    meta["tro_file_id"] = str(tro_obj["_id"])
    api.set_folder_metadata(folder_id, meta)

    return submission


def _trs_profile(api, pinned, settings):
    """The TRS block a new declaration starts from.

    For a pinned submission, the version's profile plus the version number and
    digest, so a verifier holding only the TRO can find the version it
    declares: the job and folder that also carry the pin are deleted with the
    submission. The digest covers the profile *without* the ``sivacor:`` keys
    added here.
    """
    if pinned is None:
        trs_profile = settings[PluginSettings.TRO_PROFILE]
    else:
        trs = api.trs_version(pinned)
        trs_profile = trs["profile"]
        trs_profile["sivacor:trsVersion"] = trs["version"]
        trs_profile["sivacor:trsProfileSha256"] = trs["sha256"]
    trs_profile["sivacor:stackVersion"] = version("girder_sivacor")
    return trs_profile


@app.task(queue=DISPATCH_QUEUE, bind=True)
@submission_task("Failed to run TRO utilities")
def run_tro(task, api, submission, action, inumber, condition, stage_index=None):
    return _run_tro(task, api, submission, action, inumber, condition, stage_index)


@app.task(queue=LOCAL_QUEUE, bind=True)
@submission_task("Failed to sign TRO")
def sign_tro(task, api, submission):
    """Sign and timestamp the declaration -- on the manager, not the worker.

    Signing is the one step that needs the TRS *private* key, so it is the one
    step that must not run on an ephemeral, fully-automated VM: a compromised
    worker holding that key could mint TROs indistinguishable from real ones.
    :data:`LOCAL_QUEUE` is consumed only by the manager's co-located worker,
    which is where the keyring lives.

    It can run there because the action is workspace-free: it downloads the
    declaration from Girder like every other ``run_tro`` action, and unlike
    ``add_arrangement`` it never walks the workspace directory. The chain
    therefore bounces worker -> manager -> worker, with ``upload_workspace``
    resuming on the worker that still holds the files.

    :data:`~.routing.UNPINNED_TASKS` is what keeps ``pin_chain`` from dragging
    this step back onto the worker's private queue.
    """
    return _run_tro(task, api, submission, "sign", 0, None)


def _run_instant(value):
    """Parse a stored run timestamp as an unambiguous instant.

    Runs recorded since timezone-aware timestamps landed carry an offset.
    Submissions already in flight at that point do not, and tro-utils >=0.5.0
    would read an offset-less value as local time -- i.e. as whatever zone the
    host running this TRO step happens to be in, which is not necessarily the
    host that recorded the run. Pinning the legacy case to UTC keeps the
    declaration the same wherever the step runs.

    Args:
        value: An ISO 8601 timestamp from ``submission["runs"]``.

    Returns:
        A timezone-aware :class:`datetime.datetime`.
    """
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=datetime.UTC)
    return parsed


def _performance_attributes(api, folder_id, stage_num):
    """Read back the performance data recorded_run uploaded for a stage."""
    item = api.find_child_item(folder_id, performance_data_name(stage_num))
    if not item:
        return None
    files = api.item_files(item["_id"])
    if not files:
        return None
    data = json.loads(b"".join(api.file_chunks(files[0]["_id"])))
    # Namespace the bare keys; anything already prefixed is left alone. A None
    # is left out: TRACE 0.2 forbids null in a declaration (value-not-null),
    # and in the TRO absent already says what None says in the file -- e.g.
    # RequestedDiskGB for a run that asked for no volume.
    return {
        f"sivacor:{key}": value
        for key, value in data.items()
        if ":" not in key and value is not None
    }


@app.task(queue=DISPATCH_QUEUE, bind=True)
@submission_task("Failed to execute workflow")
def execute_workflow(task, api, submission, stage, env_vars):
    # recorded_run sets this once it knows which stage it is running, and it
    # only means "a failure now belongs to that stage" while this step is
    # running. Cleared on both edges, so a stage that fails before recorded_run
    # gets that far is not blamed on the previous one, and a later step's
    # failure (a TRO write, the prune) is not blamed on the last stage.
    submission.pop("telemetry_stage", None)
    report(api, submission["job_id"], "Executing workflow on workspace.")

    # Placeholder for actual workflow execution logic
    # UTC, not naive local: this is serialised into submission["runs"] and read
    # back by whichever host runs the TRO step, which is not necessarily this
    # one. tro-utils >=0.5.0 reads an offset-less timestamp as local time, so a
    # naive value recorded here would land in a signed declaration shifted by
    # the difference between the two hosts' zones.
    start_time = datetime.datetime.now(datetime.UTC)
    ret = recorded_run(api, submission, stage, env_vars)
    if ret["StatusCode"] == -123:
        print("Termination requested, stopping execution.")
        # recorded_run has already uploaded this stage's performance data,
        # stdout, stderr and dockerstats -- a cancelled run still writes all of
        # it, which is why the folder cannot be marked terminal any earlier
        # than here.
        return abandon(task, api, submission)

    if ret["StatusCode"] != 0:
        raise SubmissionError(
            FailureCode.NONZERO_EXIT,
            f"Workflow execution failed with code {ret['StatusCode']}",
            detail=ret["StatusCode"],
        )
    end_time = datetime.datetime.now(datetime.UTC)
    # recorded_run appended this stage's metrics; only it knows the wall-clock
    # span including the image pull.
    if telemetry_stages := submission.get("telemetry_stages"):
        telemetry_stages[-1]["duration_seconds"] = (
            end_time - start_time
        ).total_seconds()

    if submission.get("runs") is None:
        submission["runs"] = []
    # Every capability these need is required of sivacor.tro_profile by its
    # validator, so a claim added here must be added to the lists it reads.
    attrs = [attr.value for attr in ALWAYS_CLAIMED]
    attrs += [
        attr.value
        for field, requested in CLAIMED_ON_REQUEST.items()
        if stage.get(field, False)
        for attr in requested
    ]
    submission["runs"].append(
        {
            "run_start_time": start_time.isoformat(),
            "run_end_time": end_time.isoformat(),
            "run_attrs": attrs,
            # Recorded by recorded_run, which alone knows it; trov:command.
            "command": submission.pop("run_command", None),
        }
    )

    submission.pop("telemetry_stage", None)
    return submission


@app.task(queue=DISPATCH_QUEUE, bind=True)
@submission_task("Failed to prune workspace")
def prune_workspace(task, api, submission):
    logger.info(f"Pruning workspace for submission {submission['folder_id']}")
    # UTC for the same reason as in execute_workflow above.
    start_time = datetime.datetime.now(datetime.UTC)
    project_dir = pathlib.Path(get_project_dir(submission))
    # The last moment before anything is deleted. Refusing loses the run's
    # outputs, but publishing files the researcher asked to have removed is
    # not an option either.
    rules = prune_rules(
        project_dir,
        resolved=list(submission.get("main_file_paths", {}).values()),
        # A KeyError, so UNEXPECTED, if an older release created the workspace.
        pinned=submission["ignore_file"],
    )
    if rules.source:
        logger.info(
            f"Found custom .sivacorignore at {rules.source}, applying user patterns."
        )
    else:
        logger.info("No custom .sivacorignore found, using default ignore patterns.")
    removed_paths = _prune(project_dir, rules)

    end_time = datetime.datetime.now(datetime.UTC)
    if removed_paths:
        logger.info(
            "Pruned the following paths from the workspace:\n - "
            + "\n - ".join(removed_paths)
        )
    submission["runs"].append(
        {
            "run_start_time": start_time.isoformat(),
            "run_end_time": end_time.isoformat(),
            "run_attrs": [],
        }
    )
    return submission


@app.task(queue=DISPATCH_QUEUE, bind=True)
@submission_task("Failed to upload executed replication package")
def upload_workspace(task, api, submission):
    # Upload the modified workspace back to Girder as a zip file
    # called 'executed_replication_package.zip'
    report(
        api,
        submission["job_id"],
        "Uploading executed replication package to Girder.",
    )

    folder_id = submission["folder_id"]
    folder_meta = api.folder(folder_id).get("meta", {})

    submission_fobj = api.file(submission["file_id"])
    zip_basename = (
        pathlib.Path(submission_fobj["name"]).stem + f"-{submission['job_id']}.zip"
    )
    project_dir = get_project_dir(submission)

    # The whole step is one silent stretch to the server: one log line above,
    # then a walk of the entire workspace and a multi-gigabyte upload.
    # Hence the ProgressBeat to keep the job alive.
    zipped = 0
    beat = ProgressBeat(
        api,
        submission["job_id"],
        log_message=lambda: (
            f"Still packaging the replication package ({zipped} files archived)"
        ),
    )

    zip_path = os.path.join(submission["workspace_dir"], zip_basename)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for root, dirs, files in os.walk(project_dir):
            # ignore contents of dirs from IGNORE_DIRS
            dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
            for file in files:
                if file == zip_basename:
                    continue
                file_path = os.path.join(root, file)
                arcname = os.path.relpath(file_path, submission["workspace_dir"])
                if os.path.islink(file_path):
                    zip_symlink(zipf, file_path, arcname=arcname)
                else:
                    zipf.write(file_path, arcname)
                zipped += 1
                beat.tick()

        # Store TRO files in a separate 'tro/' directory within the zip
        for key in ("tro_file_id", "sig_file_id", "tsr_file_id"):
            if fobj := api.file(folder_meta.get(key)):
                dump_to_zip(api.file_chunks(fobj["_id"]), zipf, "tro/" + fobj["name"])
                beat.tick()

        # Store stdout and stderr logs
        for key in ("stderr_file_id", "stdout_file_id"):
            if fobj := api.file(folder_meta.get(key)):
                dump_to_zip(api.file_chunks(fobj["_id"]), zipf, fobj["name"])
                beat.tick()

    # The upload is the longer half and has no loop of its own: girder_client's
    # progressCallback, once per 64 MiB chunk, is the only place to utilize
    # ProgressBeat.
    fobj = api.upload_file(
        folder_id,
        zip_path,
        mime_type="application/zip",
        item_type="replicated_package",
        progress=beat.on_upload_progress,
    )
    os.remove(zip_path)
    api.set_folder_metadata(folder_id, {"replpack_file_id": str(fobj["_id"])})
    submission["replpack_file_id"] = str(fobj["_id"])

    return submission


@app.task(queue=DISPATCH_QUEUE, bind=True)
def finalize_job(task, submission):
    api = GirderApi.for_task(task)
    discard_workspace(submission)
    if api.job(submission["job_id"])["status"] == JobStatus.RUNNING:
        report(
            api,
            submission["job_id"],
            "Submission job finalized successfully.",
            status=JobStatus.SUCCESS,
        )
        # Only on the transition we just made. A job that was already out of
        # RUNNING was cancelled or reaped, and the reaper writes its own record
        # -- recording here too would double-count it.
        record_execution(api, submission, "completed")
    else:
        # The last step of the chain, and the only one submission_task does not
        # wrap -- so nothing else here would settle a folder left CANCELING by
        # a revoke that arrived during upload_workspace. Without this the
        # submission is undeletable until /sivacor/reap notices, 10 minutes to
        # half an hour later.
        settle_canceling_folder(api, submission)
    return submission


@worker_ready.connect
def _sweep_orphaned_containers(sender=None, **kwargs):
    """Kill analysis containers a previous incarnation of this worker left behind.

    A container is a *sibling* started through the docker socket, so killing the
    worker -- or losing its VM -- leaves the analysis running with nobody to
    collect its output. Verified in the P0 kill test: the R container was still
    burning a core after the job had been failed and the worker had restarted.

    Startup is the one moment when this is unambiguous: a fresh worker process has
    no task in flight, so any container still bearing its queue label must be a
    leftover. No Girder query needed, which matters because the worker has neither
    a database nor a standing credential.
    """
    try:
        reap_orphaned_containers()
    except Exception:
        logger.warning("Orphan container sweep failed", exc_info=True)


#: How long a readiness marker outlives the worker that wrote it. Only garbage
#: collection: it must stay comfortably above the controller's ``max_lifetime``
#: (30 h) so a marker can never expire out from under an instance that is still
#: running, which would make a healthy worker look like it never provisioned.
READY_MARKER_TTL_SECONDS = 48 * 60 * 60

#: Redis key prefix for readiness markers, read by ``sivacor-autoscaler``.
READY_KEY_PREFIX = "sivacor:ready:"

#: Redis key prefix for spent markers -- "this instance has already claimed a
#: submission". Written at claim time, read at startup by
#: :func:`_decline_dispatch_if_spent`.
SPENT_KEY_PREFIX = "sivacor:spent:"

#: How long a spent marker lives. Generously long on purpose, because the two
#: errors are not symmetric: an over-long marker is collected when the key expires
#: on an instance OpenStack has already deleted, and costs nothing, while one that
#: expires *under a running submission* re-arms the bug this marker exists to
#: prevent. It must therefore exceed the controller's ``max_lifetime``, which
#: production currently sets to 180 h -- not the 30 h the readiness marker's
#: comment assumes (see the incident write-up's pre-existing hazards).
SPENT_MARKER_TTL_SECONDS = 14 * 24 * 60 * 60


def _mark_spent(instance: str) -> None:
    """Record durably that this instance has claimed a submission.

    ``api.claim()`` already records the same fact server-side, and the controller
    reads *that*. This marker exists for the worker's own benefit at startup, and it
    has to be readable by a worker that holds no Girder credential -- which is the
    entire reason it lives in Redis next to D9's readiness marker rather than being
    re-read from Girder. See :func:`_decline_dispatch_if_spent`.

    Best effort. Failing to write it means a *restarted* worker may take a
    submission it cannot start, which the controller's unclaimed-demand signal now
    covers; failing the submission over it would be a much worse trade.
    """
    try:
        _redis_client_sync().set(
            f"{SPENT_KEY_PREFIX}{instance}",
            datetime.datetime.now(datetime.UTC).isoformat(),
            ex=SPENT_MARKER_TTL_SECONDS,
        )
    except Exception:
        logger.warning(
            "Could not write the spent marker for instance %s; if this worker is "
            "restarted mid-chain it may accept a submission it cannot start",
            instance,
            exc_info=True,
        )


@celeryd_after_setup.connect
def _decline_dispatch_if_spent(sender=None, instance=None, **kwargs):
    """Never consume the dispatch queue on a worker that has already claimed.

    ``stop_accepting_submissions`` drops the dispatch consumer the moment a
    submission is claimed, which is what keeps a busy ephemeral worker out of the
    controller's capacity count. But ``cancel_consumer`` is a **runtime control
    message: its effect lives in the worker process and dies with it.**

    Observed in production 2026-08-12. A worker 9.5 h into a four-stage submission
    wedged; the new ``RECOVER_TICKS`` supervisor correctly restarted its celery
    container at 04:39:36Z and the chain resumed three seconds later. The restarted
    process subscribed to everything in ``--queues``, dispatch queue included, and
    because the chain was mid-flight ``prepare_submission`` never ran again to
    re-issue the cancel. Nine hours later that worker reserved the next submission's
    head task, could not start it (``--concurrency=1``, still busy), and -- because a
    reserved message is no longer in the Redis list -- the controller saw
    ``depth=0`` and created nothing. The submission sat untouched until it was
    cancelled by hand.

    **Deselecting here rather than cancelling later is the point.**
    ``routing.stop_accepting_submissions`` documents why a post-hoc cancel cannot win:
    the first messages arrive in the worker's *initial prefetch*, milliseconds after
    ``ready`` and before any task code exists to call it. ``celeryd_after_setup``
    fires before the consumer starts, so a spent worker never subscribes at all and
    there is no race to lose.

    The private queue is untouched -- the whole purpose of a restart mid-chain is to
    consume the queued next step -- so recovery still works exactly as designed.
    """
    if not is_ephemeral_worker():
        # The manager's static worker is long-lived and serves many submissions.
        return
    queue = configured_worker_queue()
    instance_id = instance_id_of(queue) if queue else None
    if not instance_id:
        return
    try:
        spent = bool(_redis_client_sync().exists(f"{SPENT_KEY_PREFIX}{instance_id}"))
    except Exception:
        # Fall through to consuming. A worker that cannot reach Redis has bigger
        # problems, and refusing work on a *failed probe* would turn a Redis blip
        # into an instance that can never serve anything -- the phantom D9 exists
        # to catch. Over-counted headroom is the milder error, and the controller's
        # unclaimed-demand signal catches its consequence.
        logger.warning(
            "Could not read the spent marker for instance %s; consuming %s as usual",
            instance_id,
            DISPATCH_QUEUE,
            exc_info=True,
        )
        return
    if not spent:
        return
    if instance is None:
        logger.warning(
            "Instance %s is spent but no worker instance was supplied; cannot "
            "decline %s",
            instance_id,
            DISPATCH_QUEUE,
        )
        return
    instance.app.amqp.queues.deselect(DISPATCH_QUEUE)
    logger.warning(
        "Instance %s already claimed a submission; not consuming %s after this "
        "restart. Its private queue is unaffected, so the interrupted chain resumes.",
        instance_id,
        DISPATCH_QUEUE,
    )


@worker_ready.connect
def _announce_ready(sender=None, **kwargs):
    """Record that this instance got far enough to consume work (plan D9).

    The controller classifies a live instance as *spent* (has claimed a
    submission) or *available* (has not). A VM that boots but fails to provision
    lands in the second bucket permanently: it never claims, never serves, and so
    absorbs a submission's worth of capacity forever, while being unable to
    reclaim itself because the self-shutdown supervisor is written by the same
    script that failed. Observed 2026-08-02: ``unattended-upgrades`` held the dpkg
    lock, ``worker-cloud-init.sh`` aborted under ``set -e``, and the instance sat
    ACTIVE and useless for an entire run.

    Absence of a marker past a boot deadline is what lets the controller tell that
    apart from "still booting" and from "healthy and idle".

    **Written here, from ``worker_ready``, rather than at the end of cloud-init**,
    because this fires only once celery has actually started *and* connected to the
    broker. A cloud-init marker would prove the script ran, which is strictly
    weaker: a wrong docker GID (P1.3 finding 3, and GID 127 vs the baked 112) or a
    bad broker password produces a completed script and a dead worker -- the
    phantom, with a readiness marker on it.

    **Redis rather than Girder**, unlike the sibling ``claim`` marker, because a
    worker holds no Girder credential until an admin-scoped token arrives with a
    task; ``worker.env`` deliberately omits one (see P2.4). It carries the broker
    password from boot. This is not the broadcast D8 rejected: the marker is a
    durable write-once fact, so nothing needs to be reachable afterwards for it to
    stay true.

    **Not gated on ``is_ephemeral_worker()`` deliberately.** A hand-made debug VM
    launched with ``EPHEMERAL_WORKER=0`` still carries the ``sivacor-worker`` tag
    and so is still visible to the controller's sweep; gating would leave it
    unmarked and get it deleted. Writing unconditionally also puts a harmless
    ``sivacor:ready:static-01`` on the manager, matching how the spent-worker
    signal already treats that name.

    Best effort, like the heartbeat: a worker that cannot write this is still a
    worker, and failing startup over it would turn a Redis blip into a lost VM.
    """
    queue = configured_worker_queue()
    instance = instance_id_of(queue) if queue else None
    if not instance:
        # Nothing to announce: no configured queue means no stable identity the
        # controller could match against an OpenStack instance.
        logger.debug("No configured worker queue; skipping readiness marker")
        return
    try:
        _redis_client_sync().set(
            f"{READY_KEY_PREFIX}{instance}",
            datetime.datetime.now(datetime.UTC).isoformat(),
            ex=READY_MARKER_TTL_SECONDS,
        )
        logger.info("Announced worker readiness for instance %s", instance)
    except Exception:
        logger.warning(
            "Could not announce readiness for instance %s; the controller may "
            "treat this instance as failed once its boot deadline passes",
            instance,
            exc_info=True,
        )


@app.on_after_configure.connect
def setup_periodic_tasks(sender, **kwargs):
    # ``add_periodic_task`` builds the message itself, so the queue has to be
    # named here too -- the task's own default only applies to ``apply_async``.
    sender.add_periodic_task(
        12 * 60 * 60,
        cleanup_submissions.s(),
        name="Clean up old submissions",
        options={"queue": LOCAL_QUEUE},
    )
    sender.add_periodic_task(
        10 * 60,
        reap_stranded_submissions.s(),
        name="Reap stranded submissions",
        options={"queue": LOCAL_QUEUE},
    )
    sender.add_periodic_task(
        10 * 60,
        drain_usage.s(),
        name="Accrue reaped instances' usage",
        options={"queue": LOCAL_QUEUE},
    )
    sender.add_periodic_task(
        24 * 60 * 60,
        send_alert_digest.s(),
        name="Send the daily failure digest",
        options={"queue": LOCAL_QUEUE},
    )
    sender.add_periodic_task(
        10 * 60,
        sweep_unalerted_failures.s(),
        name="Alert on failures that recorded no reason",
        options={"queue": LOCAL_QUEUE},
    )


def _local_admin_token():
    """Mint a short-lived admin token through the model layer.

    Only the co-located worker consumes ``sivacor.maintenance``, and that
    worker has ``GIRDER_MONGO_URI`` and the model layer -- so it can issue its
    own credential instead of being handed a standing API key. Nothing is
    persisted beyond the token itself, which is scoped to a single day because
    it is used for exactly one POST.

    Returns ``None`` on any failure. This is a *fallback*, and the whole point
    of the REST conversion was that a worker need not reach MongoDB: a remote
    worker importing this must degrade to a skip, not raise.
    """
    try:
        from girder.models.token import Token
        from girder.models.user import User

        # Sorted so a multi-admin deployment attributes the sweeps to the same
        # account every time, which matters when reading the job log later.
        admin = User().findOne({"admin": True}, sort=[("created", 1)])
        if admin is None:
            return None
        return Token().createToken(admin, days=1)["_id"]
    except Exception:
        logger.debug("No local Girder model layer for maintenance", exc_info=True)
        return None


def _maintenance_api():
    """Client for a task that has no submission to inherit a token from.

    Periodic tasks arrive without ``girder_client_token`` headers, so the
    credential has to come from somewhere else. Prefer an explicit
    ``GIRDER_API_KEY``; failing that, mint one locally. The caller reports
    having neither as a skip rather than a failure.
    """
    api_url = os.environ.get("GIRDER_API_URL")
    if not api_url:
        return None
    if api_key := os.environ.get("GIRDER_API_KEY"):
        return GirderApi(api_url, api_key=api_key)
    if token := _local_admin_token():
        return GirderApi(api_url, token=token)
    return None


@app.task(queue=LOCAL_QUEUE)
def cleanup_submissions():
    """Trigger the retention sweep.

    The sweep itself runs on the Girder server: it removes jobs by query, which
    has no REST equivalent.
    """
    if not (api := _maintenance_api()):
        logger.info(
            "Skipping submission retention sweep: set GIRDER_API_URL on a "
            "worker (plus GIRDER_API_KEY, unless it can reach MongoDB) to "
            "enable it."
        )
        return
    api.client.post("sivacor/cleanup")


@app.task(queue=LOCAL_QUEUE)
def drain_usage():
    """Ask Girder to accrue the usage of every instance reaped since last time.

    Same shape as the two sweeps below, and an HTTP call for the same reason
    :func:`reap_stranded_submissions` gives: the accrual reads the worker-size
    catalogue through ``Setting().get()``, whose defaults exist only as an
    import side effect of ``girder_sivacor.settings``, and writes counters onto
    user documents. Both are unambiguously wired in the Girder *server*; in a
    celery worker they are a question about what happens to be imported.

    Ten minutes is ample. The rows are durable, so how often this runs affects
    how fresh the numbers are and never whether they are right (09-U18) -- and
    accrual already lags a reap by the ~18 minutes an instance takes to die.
    """
    if not (api := _maintenance_api()):
        logger.info(
            "Skipping usage accrual: set GIRDER_API_URL on a worker (plus "
            "GIRDER_API_KEY, unless it can reach MongoDB) to enable it."
        )
        return
    api.client.post("sivacor/usage/drain")


@app.task(queue=LOCAL_QUEUE)
def sweep_unalerted_failures():
    """Ask Girder to alert on any failure that recorded no reason.

    Ten minutes, not a day: the digest is for failures nobody acts on within
    the hour, and this is the opposite of that. A submission that failed with
    no recorded reason means the classification path itself broke, which is
    the one thing the alerting cannot afford to be slow about.
    """
    if not (api := _maintenance_api()):
        return
    api.client.post("sivacor/alerts/sweep")


@app.task(queue=LOCAL_QUEUE)
def send_alert_digest():
    """Ask Girder to mail the administrators one summary of the day's failures.

    An HTTP call for the same reason :func:`drain_usage` gives: it renders a
    mail template and reads the admin list, both of which are unambiguously
    wired in the Girder *server* and a question about imports in a worker.

    Once a day is the cadence the digest is for. The failures it reports are
    not ones anybody acts on within the hour -- that is precisely why they are
    digested rather than mailed -- and a daily message is one somebody reads.
    """
    if not (api := _maintenance_api()):
        logger.info(
            "Skipping the failure digest: set GIRDER_API_URL on a worker (plus "
            "GIRDER_API_KEY, unless it can reach MongoDB) to enable it."
        )
        return
    api.client.post("sivacor/alerts/digest")


@app.task(queue=LOCAL_QUEUE)
def reap_stranded_submissions():
    """Ask Girder to fail submissions whose worker went away.

    Same shape as :func:`cleanup_submissions`, and for the same reason: the
    sweep is a query over the job collection. It has to be driven from outside
    the submission it might be failing, so it cannot live on the chain.

    .. note::

       This stays an HTTP call even though the only consumer of
       :data:`~.routing.LOCAL_QUEUE` has the model layer and could sweep
       in-process. Failing a submission works by ``updateJob()`` firing
       ``jobs.job.update.after``, and that handler is bound in
       ``SIVACORPlugin.load()`` -- which runs in the Girder *server*, not here:
       a celery worker loads ``girder_worker_plugins`` entry points only, so in
       this process the topic has zero handlers. Sweeping locally would
       transition the job and silently skip the folder status update and the
       user's failure email. The test suite cannot catch that, because
       ``pytest-girder`` loads the full plugin in-process.
    """
    if not (api := _maintenance_api()):
        logger.info(
            "Skipping stranded-submission reap: set GIRDER_API_URL on a "
            "worker (plus GIRDER_API_KEY, unless it can reach MongoDB) to "
            "enable it."
        )
        return
    api.client.post("sivacor/reap")
