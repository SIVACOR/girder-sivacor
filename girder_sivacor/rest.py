import datetime
import logging
import math
import os
from zoneinfo import ZoneInfo

from bson.errors import InvalidId
from girder.api import access
from girder.api.describe import Description, autoDescribeRoute
from girder.api.rest import Resource, boundHandler, filtermodel, setResponseHeader
from girder.constants import AccessType, TokenScope
from girder.exceptions import AccessException, RestException, ValidationException
from girder.models.assetstore import Assetstore
from girder.models.collection import Collection
from girder.models.file import File
from girder.models.folder import Folder
from girder.models.group import Group
from girder.models.setting import Setting
from girder.models.token import Token
from girder.models.user import User
from girder.utility.assetstore_utilities import getAssetstoreAdapter
from girder.utility.filesystem_assetstore_adapter import FilesystemAssetstoreAdapter
from girder_jobs.constants import (
    REST_CREATE_JOB_TOKEN_SCOPE,
    REST_LIST_JOB_TOKEN_SCOPE,
    JobStatus,
)
from girder_jobs.models.job import Job
from girder_plugin_worker.utils import getWorkerApiUrl

from . import alerts, chain, image_tags, tro_profile, usage
from .errors import FailureCode
from .models.execution_record import ExecutionRecord
from .models.trs_version import TrsVersion
from .settings import PluginSettings, support_email
from .statuses import CANCELING, DELETABLE, FAILED
from .telemetry import safe_step, sanitize_failure, sanitize_record
from .utils import encrypt_job_secrets
from .worker_plugin.lib import image_software
from .worker_plugin.routing import DISPATCH_QUEUE, instance_id_of
from .worker_plugin.run_submission import (
    create_workspace,
    execute_workflow,
    fetch_images,
    finalize_job,
    prepare_submission,
    prune_workspace,
    run_tro,
    sign_tro,
    upload_workspace,
    wants_keyed_hashing,
)

logger = logging.getLogger(__name__)

#: Lets a reporting job (``runtime-stats``) read the execution records with a
#: key that can do nothing else. Registered as an *admin* scope on purpose:
#: Girder lets any user put any non-admin scope on their own API key, so a
#: non-admin scope would have opened the endpoints to every account. This way
#: the account is still an admin's, but a leaked key reads anonymous records
#: and stops there.
EXECUTION_RECORDS_READ_SCOPE = "sivacor.execution_records.read"
TokenScope.describeScope(
    EXECUTION_RECORDS_READ_SCOPE,
    "Read SIVACOR execution records",
    "Allows reading the anonymous per-run execution records, for reporting. "
    "Grants no access to submissions, users or anything else.",
    admin=True,
)

#: The one scope an MCP client is granted (12-D8 of
#: development_notes/12_mcp_server_plan.md), registered with girder-mcp-auth in
#: the plugin's load(). Every endpoint an MCP tool calls names it, or a core
#: scope it implies: an endpoint without a scope answers an MCP token as if
#: nobody were logged in (a public one silently, with the anonymous view).
SIVACOR_SCOPE = "sivacor"

#: How long the token handed to the worker stays valid. It has to outlive the
#: longest replication run, but it grants admin access, so not by much.
WORKER_TOKEN_DAYS = 7

#: The job statuses nothing will move a job out of again.
TERMINAL_STATUSES = (JobStatus.SUCCESS, JobStatus.ERROR, JobStatus.CANCELED)

#: How quiet a RUNNING chain job has to be before its successor's terminal
#: status is allowed to settle it.
#:
#: There is a real race to leave room for, and it is the other way round from
#: the obvious one: a chain publishes its successor from the task *body*, while
#: the predecessor's own status is written afterwards from ``task_success``. So
#: a short successor can finish before its predecessor is marked SUCCESS, and
#: without a grace period this sweep would "reconcile" a job whose correct
#: status was already on the wire. Ten minutes is the reaper's own cadence, so
#: a lost status heals within twenty.
RECONCILE_GRACE = datetime.timedelta(minutes=10)


def worker_sizes():
    """The size catalogue, as the operator configured it.

    Sorted by ``memory_gb`` so "the smallest" is well defined however the
    setting was written.

    ``su_per_hour`` is filled from ``vcpus`` when absent, which the validator
    also does on write. The duplication is deliberate and it is not belt and
    braces: a catalogue written *before* the field existed is never re-validated
    until someone writes it again, so production would otherwise hand the
    accrual an entry with no rate at all. Defaulting here means every reader
    sees a rate, and the validator's copy means every *newly written* catalogue
    stores one explicitly rather than relying on this. 09-U3.
    """
    sizes = [
        {**entry, "su_per_hour": entry.get("su_per_hour", entry["vcpus"])}
        for entry in Setting().get(PluginSettings.WORKER_SIZES) or []
    ]
    return sorted(sizes, key=lambda entry: entry["memory_gb"])


def default_worker_size():
    """The size a submission gets when it does not ask for one.

    Derived -- the smallest ungated entry -- rather than configured, so there is
    no second field that can contradict the catalogue. The validator guarantees
    at least one ungated entry exists.
    """
    catalogue = worker_sizes()
    if not catalogue:
        # The validator refuses an empty catalogue, so this is a deployment
        # whose setting was written before it existed. Say which setting, rather
        # than raising an IndexError that reads as a bug in the submission path.
        raise ValidationException(
            f"No worker sizes are configured ({PluginSettings.WORKER_SIZES})."
        )
    for entry in catalogue:
        if not entry["gated"]:
            return entry["memory_gb"]
    # Likewise unreachable while the validator holds. Falling back to the
    # smallest rung beats refusing every submission on the deployment.
    return catalogue[0]["memory_gb"]


def may_select_gated_sizes(user):
    """Whether ``user`` is allowed to ask for a ``gated`` rung (S5 guard 2).

    Membership of the group named by ``sivacor.worker_size_group_name``, or site
    admin. Admins bypass because they can add themselves to that group anyway,
    so refusing them buys nothing and takes away the operator's ability to
    exercise a gated rung while testing it.

    Fails closed: an anonymous caller, a missing group, or a user who is not a
    member all get ``False``, because the gated rungs are the expensive ones.
    """
    if user is None:
        return False
    if user.get("admin"):
        return True
    group_name = Setting().get(PluginSettings.WORKER_SIZE_GROUP_NAME)
    group = Group().findOne({"name": group_name})
    if group is None:
        # Refusing everyone is the safe direction, but to the researcher it
        # looks exactly like not being a member -- and to an operator who
        # mistyped the setting it looks like a broken gate. Say which it is
        # here, since nothing user-facing can.
        logger.warning(
            "No group named %r (%s), so no user may select a gated worker size.",
            group_name,
            PluginSettings.WORKER_SIZE_GROUP_NAME,
        )
        return False
    return group["_id"] in (user.get("groups") or [])


def _gated_access(user, catalogue):
    """``may_select_gated_sizes``, asked only when the catalogue gates anything.

    Skipping it matters: the check is a database lookup, and on a deployment
    whose catalogue is entirely ungated -- which is every deployment until the
    upper rungs are added -- it would log a missing-group warning on every
    submission, for a group nobody has any reason to have created.
    """
    if not any(entry["gated"] for entry in catalogue):
        return False
    return may_select_gated_sizes(user)


def resolve_worker_size(workflow, user):
    """Return the ``memory_gb`` a workflow asked for, validated.

    Raises :class:`ValidationException` naming the selectable sizes, rather than
    saying "invalid": the catalogue is a published contract -- an exported
    workflow carries a bare number -- so a submission rejected because a rung
    was withdrawn has to be told what it may ask for instead.

    ``user`` is required rather than defaulted, even though ``None`` is a
    meaningful value here: a caller that forgets to pass it would otherwise
    silently refuse every gated rung, which is the safe direction but is also
    invisible.
    """
    requested = (workflow.get("resources") or {}).get("memory_gb")
    if requested is None:
        return default_worker_size()
    catalogue = worker_sizes()
    # Once per call, not once per entry: it is a database lookup, and both the
    # message and the refusal below have to agree about the answer.
    gated_ok = _gated_access(user, catalogue)
    selectable = [
        entry["memory_gb"] for entry in catalogue if gated_ok or not entry["gated"]
    ]
    match = next(
        (entry for entry in catalogue if entry["memory_gb"] == requested), None
    )
    if match is None:
        raise ValidationException(
            f"Unknown worker size: {requested} GB. "
            f"Available sizes: {', '.join(str(size) for size in selectable)}."
        )
    if match["gated"] and not gated_ok:
        raise ValidationException(
            f"The {requested} GB worker is not self-service. "
            f"Contact {support_email()} to request it. "
            f"Available sizes: {', '.join(str(size) for size in selectable)}."
        )
    return requested


def targeted_assignment():
    """Whether the fleet controller, rather than a shared queue, routes work."""
    return bool(Setting().get(PluginSettings.TARGETED_ASSIGNMENT))


#: Field on the Girder user document holding that user's scratch-volume ceiling,
#: in GB. Absent or ``0`` means *not approved*, which is every user until an
#: administrator says otherwise.
#:
#: **One field carries all three of the feature's access rules** -- off by
#: default, approved users only, and a per-user maximum -- which is why it is a
#: field and not a group. ``sivacor.worker_size_group_name`` gates a *boolean*
#: capability, and a Girder group has no per-member payload, so a group cannot
#: express "Alice may have 200 GB, Bob 50". See V3 in
#: development_notes/05_cinder_volumes_plan.md.
#:
#: camelCase to match the other plugin-owned user fields (``lastJobId``,
#: ``lastProjectId``); a dotted key would be a Mongo field-name hazard.
USER_VOLUME_QUOTA_FIELD = "sivacorMaxVolumeGb"

#: Volume sizes are rounded up to a multiple of this, in GB.
#:
#: Cinder accepts any whole number of gigabytes, so this is for legibility, not
#: for the API: a reservation spent in 10 GB units is one an operator can reason
#: about against :attr:`PluginSettings.VOLUME_TOTAL_GB`, where a ledger of 37s
#: and 113s is not. Rounding *up* so the researcher never gets less than they
#: asked for.
VOLUME_GRANULARITY_GB = 10


def volumes_enabled():
    """Whether this deployment offers scratch volumes at all."""
    return bool(Setting().get(PluginSettings.VOLUMES_ENABLED))


def volume_total_gb():
    """This deployment's reserved slice of the Cinder gigabytes quota."""
    return int(Setting().get(PluginSettings.VOLUME_TOTAL_GB) or 0)


def user_volume_quota(user):
    """The scratch-volume ceiling for ``user``, in GB. ``0`` means not approved.

    Fails closed on every uncertain input -- anonymous, a missing field, a
    negative or non-integer value someone wrote straight into Mongo. The
    resource being guarded is a shared quota that production's assetstore draws
    on, so "we could not establish a ceiling" has to mean zero.

    **Site admins are not special here, unlike the worker-size gate.** There, an
    admin bypasses because they could add themselves to the group anyway, so
    refusing them only cost the operator the ability to test a gated rung. A
    ceiling is a *number*, and there is no equivalent "they could grant it to
    themselves anyway" argument that produces one -- an admin who wants a volume
    sets their own field, which is the same operator action as for anyone else,
    and leaves a record of what was granted. It also means the value an admin
    tests with is the value a researcher would get.
    """
    if not user:
        return 0
    value = user.get(USER_VOLUME_QUOTA_FIELD)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


#: Terminal job statuses, i.e. the point after which the volume is on its way out.
_TERMINAL_JOB_STATUSES = (JobStatus.SUCCESS, JobStatus.ERROR, JobStatus.CANCELED)


def _naive_utc(value):
    """Girder writes job timestamps as naive UTC; normalise anything else to match."""
    if not isinstance(value, datetime.datetime):
        return None
    return value.replace(tzinfo=None) if value.tzinfo else value


def _volume_hours(job, now):
    """Hours a submission's volume plausibly existed for.

    Measured from the job's first RUNNING stamp (falling back to ``created``) to
    its first terminal stamp (falling back to ``updated``, or to *now* while it
    is still in flight).

    **This brackets the submission, not the volume, and the error is known in
    both directions.** The volume is created moments before its instance and so
    starts a little *after* RUNNING -- under targeted assignment `submit_job`
    marks the job RUNNING and leaves the placement to the controller, which can
    take until ``sivacor.assignment_timeout`` -- and it is destroyed at the
    *reap*, up to ~20 minutes after the run ends (10 min boot grace + 5 idle +
    the timer; measured at ~18 min in CV4). So a figure here is good to within a
    reap tail, which is what "who is spending the storage grant" needs. It is
    not a billing record and must not be presented as one.
    """
    stamps = job.get("timestamps") or []

    def first(statuses):
        times = [
            _naive_utc(stamp.get("time"))
            for stamp in stamps
            if stamp.get("status") in statuses and _naive_utc(stamp.get("time"))
        ]
        return min(times) if times else None

    start = first((JobStatus.RUNNING,)) or _naive_utc(job.get("created"))
    end = first(_TERMINAL_JOB_STATUSES)
    if end is None:
        end = (
            now
            if job.get("status") in ACTIVE_JOB_STATUSES
            else _naive_utc(job.get("updated"))
        )
    if start is None or end is None or end <= start:
        return 0.0
    return (end - start).total_seconds() / 3600.0


def volume_usage():
    """Per-user scratch-volume accounting: C5.2 of 05_cinder_volumes_plan.md.

    The precondition for approving a second account, because the first question a
    second approved user creates is "who is spending the storage grant" -- and
    until this existed there was no way to answer it.

    **Derived from job documents rather than from a ledger, deliberately.** A
    permanent per-user record of who used how much storage would be a *new*
    store of personal data, and the one store that outlives a submission here
    (``sivacor_execution_record``) is lawful precisely because it carries no
    identifier at all. Rather than argue that exception open, this reads what is
    already there and inherits the submissions' own retention: the figures below
    reach back exactly as far as ``sivacor.retention_days``, and no further. An
    operator who needs a longer history should export this, not make the server
    remember it.

    Approved accounts with no volume submissions are listed too, with zeroes. An
    allowance nobody has spent is still an allowance against the quota, and
    leaving it out would make the grant look smaller than it is.
    """
    # Naive UTC, to match what pymongo hands back: Girder writes aware UTC
    # timestamps, but reads them from Mongo without a timezone, so a job just
    # written and a job loaded later disagree about tzinfo. _naive_utc settles
    # that for the stored values; this is the same convention for "now".
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    users = {}

    def slot(user_id, user=None):
        key = str(user_id)
        if key not in users:
            user = user or User().load(user_id, force=True)
            users[key] = {
                "user_id": key,
                "login": (user or {}).get("login"),
                "ceiling_gb": user_volume_quota(user),
                "submissions": 0,
                "gb_hours": 0.0,
                "largest_gb": 0,
                "live_gb": 0,
                "last_at": None,
            }
        return users[key]

    for user in User().find({USER_VOLUME_QUOTA_FIELD: {"$gt": 0}}):
        slot(user["_id"], user)

    jobs = Job().collection.find(
        {
            "type": "sivacor_submission",
            "meta.requested_disk_gb": {"$exists": True, "$ne": None},
        },
        # Never pull kwargs: they carry the submission's encrypted secrets, and
        # an aggregation has no business holding them even in memory.
        projection={
            "userId": 1,
            "status": 1,
            "created": 1,
            "updated": 1,
            "timestamps": 1,
            "meta.requested_disk_gb": 1,
        },
    )
    for job in jobs:
        if not job.get("userId"):
            continue
        gb = (job.get("meta") or {}).get("requested_disk_gb")
        if not isinstance(gb, int) or isinstance(gb, bool) or gb <= 0:
            continue
        entry = slot(job["userId"])
        entry["submissions"] += 1
        entry["gb_hours"] += gb * _volume_hours(job, now)
        entry["largest_gb"] = max(entry["largest_gb"], gb)
        if job.get("status") in ACTIVE_JOB_STATUSES:
            entry["live_gb"] += gb
        created = _naive_utc(job.get("created"))
        if created and (entry["last_at"] is None or created > entry["last_at"]):
            entry["last_at"] = created

    rows = []
    for entry in users.values():
        entry["gb_hours"] = round(entry["gb_hours"], 2)
        entry["last_at"] = entry["last_at"].isoformat() + "Z" if entry["last_at"] else None
        rows.append(entry)
    # Biggest spender first: the operator's question is who, not when.
    rows.sort(key=lambda row: (-row["gb_hours"], row["login"] or ""))

    return {
        "enabled": volumes_enabled(),
        # Reported because it is the quietest way for this feature to be off:
        # every configuration below is right, the researcher is approved, and
        # resolve_volume_gb still refuses every request, because the fleet only
        # reads a submission's requested size when it places that submission
        # itself. An operator looking at approvals has no other way to see it.
        "targeted_assignment": targeted_assignment(),
        "deployment_gb": volume_total_gb(),
        "granularity_gb": VOLUME_GRANULARITY_GB,
        # The window these figures cover, so a small total is not mistaken for a
        # quiet month when it is really a short retention window.
        "retention_days": Setting().get(PluginSettings.RETENTION_DAYS),
        "users": rows,
        "totals": {
            "approved_users": sum(1 for row in rows if row["ceiling_gb"] > 0),
            "granted_gb": sum(row["ceiling_gb"] for row in rows),
            "submissions": sum(row["submissions"] for row in rows),
            "gb_hours": round(sum(row["gb_hours"] for row in rows), 2),
            # What is out right now, against the deployment's reservation: the
            # one figure that says whether the next request can be honoured.
            "live_gb": sum(row["live_gb"] for row in rows),
        },
    }


def resolve_volume_gb(workflow, user):
    """Return the scratch-volume size this workflow may have, in GB, or ``None``.

    ``None`` means *no volume*, and it is what a workflow that does not mention
    ``resources.disk_gb`` gets. It is deliberately distinct from ``0``: the
    absent case must take a code path with no volume in it at all, which is what
    makes this feature inert by default and hard to regress into.

    Raises :class:`ValidationException` for the four refusals in V8. Each names
    a different thing because they are different problems: two of them the
    researcher can do nothing about, and one -- over their own ceiling -- they
    can act on alone, so it names the ceiling rather than saying "too large".

    ``user`` is required rather than defaulted, for the same reason
    :func:`resolve_worker_size`'s is: a caller that forgot it would silently
    refuse everyone, which is the safe direction but an invisible one.
    """
    requested = (workflow.get("resources") or {}).get("disk_gb")
    if requested is None:
        return None

    # Shape first, so a nonsense value is not reported as a permissions problem.
    # The schema already bounds this; submit_job re-checks because the root
    # object has no additionalProperties: False, so an unvalidated field would
    # otherwise be silently ignored rather than rejected.
    if isinstance(requested, bool) or not isinstance(requested, int) or requested <= 0:
        raise ValidationException(
            "resources.disk_gb must be a positive whole number of gigabytes."
        )

    if not volumes_enabled():
        raise ValidationException(
            "Extra scratch disk is not available on this deployment."
        )

    # **The fleet cannot honour this unless it is placing submissions itself.** The
    # volume's size comes from this submission's own record, and the controller only
    # reads that when it assigns; demand derived from queue *depth* carries no
    # submission at all, so on the shared-queue path a volume is never created however
    # large a disk was asked for. Accepting the request anyway is the exact shape of
    # promise-silently-broken that one-setting-for-two-processes exists to prevent, so
    # it is refused here rather than discovered as an out_of_disk failure an hour later.
    #
    # A capacity message, not a permissions one: the researcher did nothing wrong and
    # can do nothing about it.
    if not targeted_assignment():
        raise ValidationException(
            "Extra scratch disk cannot be provided on this deployment right now. "
            f"Contact {support_email()}."
        )

    ceiling = user_volume_quota(user)
    if ceiling <= 0:
        raise ValidationException(
            f"Extra scratch disk needs approval. Contact {support_email()} to "
            "request it."
        )

    # Round before comparing, or a request of ceiling-minus-one is accepted and
    # then silently rounded past the ceiling it was checked against.
    granted = (
        math.ceil(requested / VOLUME_GRANULARITY_GB) * VOLUME_GRANULARITY_GB
    )

    if granted > ceiling:
        raise ValidationException(
            f"{requested} GB of extra scratch disk is more than your "
            f"{ceiling} GB limit. Ask for {ceiling} GB or less, or contact "
            f"{support_email()} to raise it."
        )

    reservation = volume_total_gb()
    if granted > reservation:
        # A capacity message, not a permissions one: this user *is* approved for
        # the size they asked for, and the deployment is what cannot supply it.
        # Telling an approved user to "request access" would send them to ask
        # for something they already have.
        raise ValidationException(
            f"{requested} GB of extra scratch disk is more than this deployment "
            f"currently has available ({reservation} GB). Contact "
            f"{support_email()}."
        )
    return granted


def stored_blob_size(file):
    """Bytes actually on disk for ``file``, or ``None`` if that is unknowable.

    ``None`` is returned for every case where the question does not apply or
    cannot be answered: a ``linkUrl`` file with no blob, a non-filesystem
    assetstore whose size only a network round trip could give, a document with
    no ``path``, or a ``stat`` that failed for a reason other than the blob
    being absent. Callers must treat ``None`` as "no opinion" rather than as
    zero -- see :func:`verify_upload_complete` for why that direction.
    """
    if file.get("linkUrl") and not file.get("assetstoreId"):
        return None
    if not file.get("assetstoreId") or not file.get("path"):
        return None

    assetstore = Assetstore().load(file["assetstoreId"])
    if not assetstore:
        return None
    adapter = getAssetstoreAdapter(assetstore)
    if not isinstance(adapter, FilesystemAssetstoreAdapter):
        return None

    try:
        return os.path.getsize(adapter.fullPath(file))
    except FileNotFoundError:
        # A definite answer, and the one case where the absence is the finding:
        # there is no blob at all.
        return 0
    except OSError:
        logger.warning(
            "Could not stat the blob for file %s; skipping the size check",
            file["_id"],
            exc_info=True,
        )
        return None


def verify_upload_complete(file):
    """Refuse a submission whose stored bytes disagree with its file document.

    Girder's chunked upload can finalise a file whose blob is *shorter* than the
    ``size`` on its document: two concurrent ``POST /file/chunk`` requests for
    one upload let the aborted one's rollback delete bytes the other had already
    written, while the ``received`` counter it finalises on keeps the advanced
    value. Full mechanism, evidence and the upstream fix:
    ``development_notes/08_girder_upload_race_plan.md``.

    Nothing else notices. The download route builds ``Content-Length`` from the
    document and streams from disk, so the *client* is the first thing to see a
    problem -- which in practice meant ``create_workspace`` dying on the worker
    with ``ChunkedEncodingError`` after a fleet instance had been created, an
    image pulled, and half an hour spent. Twice, in production, on 2026-09-02.

    So this runs at submit time instead: one ``stat``, before any job document
    exists, turning a 30-minute round trip and an unreadable error into an
    immediate message that names the actual remedy. Re-uploading **does** fix
    it -- the corrupt blob is stored under a hash matching neither the stored
    bytes nor the intended content, so a fresh upload gets a fresh path rather
    than deduplicating onto the bad one (open item 1 in that plan).

    Fails **open** when the size cannot be established: this is a detector for
    one specific corruption, not an access check, and a deployment on an
    assetstore it cannot stat must keep accepting submissions. The download is
    still there to fail if something really is wrong.
    """
    declared = file.get("size")
    if not isinstance(declared, int):
        return
    stored = stored_blob_size(file)
    if stored is None or stored == declared:
        return

    logger.error(
        "Refusing submission for file %s: document says %d bytes, blob has %d "
        "(short by %d). See development_notes/08_girder_upload_race_plan.md",
        file["_id"],
        declared,
        stored,
        declared - stored,
    )
    # The researcher's own file sizes, in a message only they see -- and the
    # numbers are the point: "incomplete" alone reads as a server excuse, while
    # a byte count that is visibly short of their file makes the remedy obvious.
    raise ValidationException(
        f"'{file['name']}' did not upload completely: the server stored "
        f"{stored:,} of {declared:,} bytes. This is a known fault in the "
        "upload, not in your package. Delete the uploaded file and upload it "
        "again -- a fresh upload stores a fresh copy. If it happens twice for "
        f"the same file, contact {support_email()}."
    )


def _trs_version_document(doc):
    """A recorded TRS profile version as the public routes return it."""
    return {key: doc[key] for key in ("version", "sha256", "created", "profile")}


def build_submission_chain(job, file, stages, secrets):
    """Assemble the celery chain that runs one submission.

    Split out of :meth:`SIVACOR.submit_job` so the fleet controller can build
    the same chain at assignment time, once it has picked an instance, and
    publish it straight to that instance's private queue. There must be exactly
    one builder: a second copy in another repo is a scheduling policy that can
    drift, which is the thing S2/S3 exist to prevent. See P2 in
    development_notes/03_worker_sizing_plan.md.

    Builds only -- the caller publishes. Under targeted assignment the claim and
    the publish have to be ordered against each other (claim first, always: the
    other order publishes the chain twice if the tick dies between them), and
    that ordering belongs where the claim is.
    """
    # The worker has no database of its own; it reaches back over REST as
    # an administrator. girder_worker copies these headers from a running
    # task onto the next one it publishes, but the chain is built here, so
    # set them on every step rather than relying on that.
    admin = User().findOne({"admin": True})
    # REST_CREATE_JOB_TOKEN_SCOPE is not optional. girder_worker's
    # girder_before_task_publish POSTs to /job to record a child job for every
    # step it publishes, and that endpoint is
    # @access.token(scope=REST_CREATE_JOB_TOKEN_SCOPE, required=True) -- which a
    # plain USER_AUTH token does not satisfy even for an administrator. Without
    # it every step logs "Failed to post job: HTTP error 403 ... Invalid token
    # scope" and carries on, so the submission still runs but no child job is
    # ever created: GET /job/:id/children comes back empty, per-step progress
    # vanishes from the UI, and the reaper has no child jobs to settle.
    worker_token = str(
        Token().createToken(
            user=admin,
            days=WORKER_TOKEN_DAYS,
            scope=[TokenScope.USER_AUTH, REST_CREATE_JOB_TOKEN_SCOPE],
        )["_id"]
    )
    api_url = getWorkerApiUrl()

    def step(signature, title):
        return signature.set(
            girder_job_title=title,
            girder_api_url=api_url,
            girder_client_token=worker_token,
        )

    # Every step below passes its arguments POSITIONALLY, and must keep doing
    # so. The same girder_before_task_publish that needs the scope above builds
    # its POST /job query string with `'args': json.dumps(task_args)` but a bare
    # `'kwargs': task_kwargs` (girder_worker/context/nongirder_context.py), and
    # requests serializes a dict query param by iterating it -- i.e. by its
    # keys. One keyword argument anywhere in the chain therefore produces
    # `?...&kwargs=stage_index&kwargs=phase` and a 400 "Parameter kwargs
    # must not be specified multiple times", with the same consequences as the
    # 403 above and one worse detail: it strikes mid-chain, so the job tree is
    # truncated from the first keyword-bearing step onward rather than empty,
    # and every step after it runs with no job manager and so has nowhere to log
    # the warning. An empty kwargs dict is dropped by requests, which is why the
    # chain worked until `stage_index` and a since-removed `phase` arrived with
    # Julia support.
    workflow = step(
        prepare_submission.s(
            str(job["userId"]),
            str(file["_id"]),
            stages,
            str(job["_id"]),
            job.get("meta", {}).get("requested_memory_gb"),
            job.get("meta", {}).get("requested_disk_gb"),
        ),
        f"Moving {file['name']} to submission collection",
    )
    workflow |= step(create_workspace.s(), "Create Workspace")
    # Every distinct image, once, before any stage runs -- and before the
    # initial arrangement, because hashing the whole workspace is real work and
    # there is no reason to do it for a submission whose images cannot be
    # fetched. Pulling touches no workspace file, so the TRO is unaffected by
    # the order. See lib.prefetch_images for why this is not lazy per stage.
    workflow |= step(fetch_images.s(), "Fetch Analysis Images")
    workflow |= step(run_tro.s("add_arrangement", 0, None), "Record initial arrangement")
    # One stage, one performance, one before/after pair -- so the stage index is
    # also the arrangement number, and nothing here decides to insert a step the
    # researcher did not ask for. A stage that has to install dependencies is a
    # stage they wrote; see `development_notes/10_julia_support_plan.md`.
    for i, stage in enumerate(stages):
        workflow |= step(
            execute_workflow.s(stage, secrets), "Execute SIVACOR Workflow"
        )
        workflow |= step(
            run_tro.s("add_arrangement", i + 1, None, i),
            "Record final arrangement",
        )
        workflow |= step(
            run_tro.s("add_performance", i, None, i),
            "Record user workflow TRP",
        )
    workflow |= step(prune_workspace.s(), "Prune Workspace")
    # Recorded even when pruning removed nothing: for a submission that opted
    # in to keyed hashing, the final arrangement is the only one hashed with
    # plain sha256 as well as the submission's HMAC key, so it is what lets
    # anyone verify the published package. The prune TRP's comment says how
    # many files went, zero included.
    workflow |= step(
        run_tro.s("add_arrangement", len(stages) + 1, None),
        "Record final pruned arrangement",
    )
    workflow |= step(
        run_tro.s("prune_performance", len(stages), None),
        "Record workspace prune TRP",
    )
    # Signing runs on the manager, not on the worker holding the workspace --
    # sign_tro is declared on LOCAL_QUEUE and is exempt from pin_chain. See
    # routing.UNPINNED_TASKS.
    workflow |= step(sign_tro.s(), "Sign TRO")
    workflow |= step(upload_workspace.s(), "Upload Replicated Package")
    workflow |= step(finalize_job.s(), "Finalize Job Submission")
    return workflow


def _as_utc(value):
    """Make a Mongo timestamp safe to compare against an aware ``now``.

    Whether pymongo hands back aware datetimes depends on how the client was
    built, and a naive one turns the reaper's comparisons into a TypeError
    rather than a wrong answer -- silent in a periodic task.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.UTC)
    return value


def _iso8601(value):
    """Format a Mongo timestamp as RFC 3339 with a literal ``Z``.

    Girder's own JSON encoder emits ``+00:00`` instead
    (``girder/utility/__init__.py:130``), so anything that has to match the
    manifest's documented ``...Z`` shape has to format itself rather than hand a
    datetime back and let the encoder do it.
    """
    if value is None:
        return None
    return (
        _as_utc(value)
        .astimezone(datetime.UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


#: The manifest schema version. sivacor-girderfs refuses to mount against a
#: version it does not know, so bump this for any incompatible change to the
#: shape emitted by get_fs_manifest -- adding a field is not one.
FS_MANIFEST_VERSION = 1

#: How many items' files to fetch per Mongo query when building a manifest.
#: Trades round trips against the size of a single $in; 1000 puts a 100k-node
#: tree at ~50 queries instead of ~50 000.
_MANIFEST_FILE_BATCH = 1000


stage_schema = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "title": "Workflow",
    "description": "A SIVACOR replication workflow.",
    "type": "object",
    "properties": {
        "stages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "image_name": {"type": "string"},
                    "main_file": {"type": "string"},
                    "image_tag": {"type": "string"},
                    "network_isolation": {"type": "boolean", "default": False},
                },
                "required": ["image_name", "main_file", "image_tag"],
                "additionalProperties": False,
            },
            "minItems": 1,
        },
        # Each becomes a variable in the analysis container, so a bad one has
        # to be refused here, before a worker boots and pulls an image only to
        # fail at container create. Docker refuses an empty name ("invalid
        # environment variable: =", 2026-12-07) but quietly accepts "A=B",
        # setting A to "B=value". A shell-style name rules out both. An empty
        # value is refused too: the worker masks every secret in the logs,
        # and masking "" would mask between every character.
        "env_secrets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_]*$"},
                    "value": {"type": "string", "minLength": 1},
                },
                "required": ["key", "value"],
                "additionalProperties": False,
            },
        },
        # Workflow-level, not per-stage: pin_chain binds every stage of a
        # submission to one machine, so a per-stage size would be a lie this
        # schema was endorsing.
        #
        # Typed only, not an enum of the catalogue's figures. The catalogue is a
        # Girder setting, so an enum here would either be a second hardcoded
        # copy of it or would make this schema dynamic -- and
        # get_workflow_schema serves it verbatim precisely so the UI validates
        # against the same object the server does. The value is checked against
        # the live catalogue in submit_job instead, which is mandatory rather
        # than belt-and-braces: the root object has no additionalProperties
        # False, so an unknown size would otherwise be silently ignored rather
        # than rejected. Clients read the selectable values from
        # GET /sivacor/worker_sizes.
        "resources": {
            "type": "object",
            "properties": {
                "memory_gb": {"type": "integer", "minimum": 1},
                # Absent means no volume, which is every submission until an
                # approved user asks. Deliberately not an enum and not bounded
                # here: the real ceiling is per user (V3), so the schema can
                # only say "a positive whole number of gigabytes" and
                # resolve_volume_gb owns the rest. A bound here would either
                # duplicate the per-user ceiling or contradict it.
                "disk_gb": {"type": "integer", "minimum": 1},
            },
            "additionalProperties": False,
        },
        # Opt-in. When true, every arrangement is hashed with hmac-sha256 under
        # a per-submission key and only the final one adds plain sha256, so
        # data .sivacorignore removes never appears under a hash anyone can
        # recompute. Off, every arrangement is plain sha256 and there is no
        # key. See run_submission._hasher. No "default" here: validation does
        # not apply one, so absent-means-off lives in wants_keyed_hashing.
        "keyed_hashing": {"type": "boolean"},
    },
    "required": ["stages"],
}

# Statuses in which a submission is still in flight. A user is allowed at most
# one submission in one of these states at a time.
ACTIVE_JOB_STATUSES = (JobStatus.INACTIVE, JobStatus.QUEUED, JobStatus.RUNNING)


class SIVACOR(Resource):
    def __init__(self):
        super().__init__()
        self.resourceName = "sivacor"
        self.route("POST", ("submit_job",), self.submit_job)
        self.route("POST", ("cleanup",), self.cleanup_submissions)
        self.route("POST", ("reap",), self.reap_submissions)
        self.route("POST", ("heartbeat", ":id"), self.heartbeat)
        self.route("POST", ("claim", ":id"), self.claim)
        self.route("POST", ("execution_record",), self.record_execution)
        self.route("PUT", ("outcome", ":id"), self.record_outcome)
        self.route("PUT", ("failure", ":id"), self.record_failure)
        self.route("POST", ("redact_orphans",), self.redact_orphans)
        self.route("POST", ("alerts", "digest"), self.send_alert_digest)
        self.route("POST", ("alerts", "sweep"), self.sweep_unalerted)
        self.route("POST", ("usage", "drain"), self.drain_usage)
        self.route("GET", ("usage",), self.get_usage)
        self.route("GET", ("execution_record",), self.list_execution_records)
        self.route(
            "GET", ("execution_record", "summary"), self.summarise_execution_records
        )
        self.route("GET", ("image_tags",), self.get_image_tags)
        self.route("GET", ("image_tags", "status"), self.get_image_tags_status)
        self.route("PUT", ("image_tags", "config"), self.set_image_tags_config)
        self.route("GET", ("image_catalog",), self.get_image_catalog)
        self.route("GET", ("tro_profile",), self.get_tro_profile)
        self.route("PUT", ("tro_profile",), self.set_tro_profile)
        self.route("GET", ("trs",), self.get_current_trs_version)
        self.route("GET", ("trs", "versions"), self.list_trs_versions)
        self.route("GET", ("trs", ":version"), self.get_trs_version)
        self.route("GET", ("worker_sizes",), self.get_worker_sizes)
        self.route("GET", ("volume_quota",), self.get_volume_quota)
        self.route("GET", ("volume_usage",), self.get_volume_usage)
        self.route("GET", ("user", ":id", "volume_quota"), self.get_user_volume_quota)
        self.route("PUT", ("user", ":id", "volume_quota"), self.set_volume_quota)
        self.route("GET", ("upload_integrity",), self.get_upload_integrity)
        self.route("GET", ("workflow_schema",), self.get_workflow_schema)
        self.route("GET", ("fs", "manifest"), self.get_fs_manifest)
        self.route("DELETE", ("submission", ":id"), self.delete_submission)
        self.route("PUT", ("job", ":id", "cancel"), self.cancel_submission)

    @access.user(scope=TokenScope.DATA_READ)
    @autoDescribeRoute(
        Description("Report whether a file's stored bytes match its document.")
        .notes(
            "The only way a client can learn this. A file document's 'size' is "
            "the size the *upload declared*, and that is precisely the value "
            "that is wrong when Girder's chunk-upload race truncates a blob -- "
            "so comparing GET /file/:id against the local file always agrees, "
            "however short the stored copy is. Only the server can compare the "
            "document against the bytes on disk.\n\n"
            "Called by the uploader after its final chunk, so a truncated "
            "upload is caught while the user is still looking at the upload "
            "control, rather than at submit time or -- as happened twice on "
            "2026-09-02 -- half an hour into a run on a worker.\n\n"
            "'stored' is null when the question does not apply or cannot be "
            "answered (a linkUrl file, a non-filesystem assetstore, an "
            "unreadable path). 'complete' is true in that case: this reports a "
            "specific corruption, and 'cannot tell' must not read as 'broken'. "
            "See development_notes/08_girder_upload_race_plan.md."
        )
        .modelParam(
            "id",
            "The ID of the file to check.",
            model=File,
            level=AccessType.READ,
            required=True,
            paramType="query",
        )
    )
    def get_upload_integrity(self, file):
        declared = file.get("size")
        stored = stored_blob_size(file) if isinstance(declared, int) else None
        return {
            "declared": declared,
            "stored": stored,
            "complete": stored is None or stored == declared,
        }

    @access.user(scope=SIVACOR_SCOPE)
    @autoDescribeRoute(
        Description("Submit a job to SIVACOR.")
        .modelParam(
            "id",
            "The ID of the file to process.",
            model=File,
            level=AccessType.ADMIN,
            required=True,
            paramType="query",
        )
        .jsonParam(
            "workflow",
            "The defintion of replication workflow stages to execute.",
            paramType="body",
            requireObject=True,
            required=True,
            schema=stage_schema,
        )
        .errorResponse("You already have a submission in progress.", 409)
        .errorResponse("Too many submissions this hour through an MCP client.", 429)
    )
    @filtermodel(model=Job)
    def submit_job(self, file, workflow):
        # Only one submission per user may be in flight at a time.
        user = self.getCurrentUser()
        if active := self._active_submission(user):
            raise self._active_submission_error(active)

        # girder-mcp-auth marks the tokens it issues (mcp-auth D2). Refused here
        # rather than only in the MCP server, because an MCP token works against
        # this API directly (mcp-auth D10): tool arguments land in the LLM
        # provider's transcript, so a secret must never travel as one (12-D5).
        via_mcp = "mcp" in (self.getCurrentToken() or {})
        if via_mcp and workflow.get("env_secrets"):
            raise RestException(
                "Secrets cannot be submitted through an MCP client, because what "
                "it sends is seen by its language model. Submit this workflow "
                "from the SIVACOR web interface instead.",
                code=400,
            )
        if via_mcp:
            self._check_mcp_submit_rate(user)

        # Before anything is created, and before a worker is asked for: an
        # incomplete upload cannot be run, and finding that out on the worker
        # costs an instance, an image pull and half an hour.
        verify_upload_complete(file)

        stages = workflow.get("stages", [])
        env_secrets = encrypt_job_secrets(workflow.get("env_secrets", []))
        tags = self._get_tags()
        for stage in stages:
            image_name = stage.get("image_name")
            tag = stage.get("image_tag")
            image_reference = f"{image_name}:{tag}"
            if image_name not in tags or tag not in tags.get(image_name, []):
                raise ValidationException(f"Invalid image: {image_reference}")

        # Pinned now, before anything is created, so the TRO declares the
        # profile in force when the researcher submitted rather than whatever
        # it is by the first TRO step -- under targeted assignment that can be
        # well after, past the wait for an instance and the image pulls (TRACE
        # issue #48). prepare_submission reads the pin back off the job.
        trs = tro_profile.pinned_version()
        # A claim the TRS profile does not back fails the submission when its
        # run is recorded, after the analysis has run -- so it is refused here.
        # The profile is not made to declare it instead: that would have a
        # deployment that cannot enforce it say that it can, in every TRO.
        undeclared = tro_profile.undeclared_requests(trs["profile"] or {})
        for stage in stages:
            for field, capability in undeclared.items():
                if stage.get(field, False):
                    raise ValidationException(
                        f"This deployment cannot provide {field.replace('_', ' ')}: "
                        f"its TRS profile does not declare {capability}."
                    )

        # Resolved server-side, before anything is created: an unknown size must
        # never reach the controller, where the flavour it names does not exist,
        # create_instance raises, and three of those trip the circuit breaker
        # and stop the whole fleet.
        # Re-validated here even though the picker only offers what the user may
        # have: the gate is server-side or it is not a gate, and the value can
        # also arrive from an imported workflow file that was exported by
        # somebody who *is* a member.
        requested_memory_gb = resolve_worker_size(workflow, user)
        # Same reasoning as the size above, and the same place: server-side,
        # before anything is created. Unlike the size this can be None, meaning
        # no volume -- which is every submission on a deployment that has not
        # turned the feature on. C1 in development_notes/05_cinder_volumes_plan.md.
        requested_disk_gb = resolve_volume_gb(workflow, user)

        assigned = targeted_assignment()
        other_fields = {
            "meta": {
                # Recorded at submit time, unlike meta.worker_queue, which only
                # exists once a worker has been chosen. The pair is what tells
                # "asked for N" from "ran on a box that had N".
                "requested_memory_gb": requested_memory_gb,
                # None means no volume. Recorded either way so that "did not
                # ask" and "asked and got it" are distinguishable in the job
                # document without inferring from the absence of a field.
                "requested_disk_gb": requested_disk_gb,
                # Which of the two routes this submission took, recorded per
                # submission rather than read from the setting later. The
                # setting can be flipped while this one is in flight, and a
                # submission already published to the dispatch queue must never
                # then be assigned as well -- that is two workers on one
                # workspace. The controller assigns only what is marked here.
                "awaiting_assignment": assigned,
                # Not a chain argument: a worker still on an older image takes
                # six, and would fail every new submission with a seventh.
                # Read off the job instead, such a worker just ignores it.
                "trs_version": trs["version"],
                # Read off the job by prepare_submission, like trs_version and
                # for the same reason: it is not a chain argument.
                "keyed_hashing": wants_keyed_hashing(workflow),
                # On the job, which is deleted with the submission -- never in
                # the execution record, whose lawfulness rests on carrying no
                # more than its allow-list (12-D7). "api" is everything else:
                # the web UI and any session or API-key client.
                "submitted_via": "mcp" if via_mcp else "api",
            }
        }
        if assigned:
            # What the controller needs to build the chain once it has picked an
            # instance. Deliberately not under meta: filtermodel drops unexposed
            # top-level fields, so the secret envelope cannot leave the server
            # in a job document. (It is the same ciphertext that otherwise sits
            # in the broker message, so this is not a new exposure -- but there
            # is no reason to widen it either.)
            other_fields["sivacorChain"] = {
                "fileId": file["_id"],
                "stages": stages,
                "secrets": env_secrets,
            }

        job = Job().createJob(
            title=f"SIVACOR Run for {file['name']} by {user['firstName']} {user['lastName']}",
            type="sivacor_submission",
            public=False,
            user=user,
            otherFields=other_fields,
        )
        # Close the window between the check above and the job creation: two
        # concurrent requests can both pass it, so whoever ends up with the
        # older job wins and the other one is rolled back. Nothing has been
        # dispatched yet, so removing the job is enough to undo it.
        if active := self._active_submission(user, older_than=job["_id"]):
            Job().remove(job)
            raise self._active_submission_error(active)

        User().collection.update_one(
            {"_id": user["_id"]}, {"$set": {"lastJobId": job["_id"]}}
        )
        zone = ZoneInfo("America/Chicago")
        timestamp = f"[{datetime.datetime.now().astimezone(zone).replace(microsecond=0).isoformat()}]"
        job = Job().updateJob(
            job, f"{timestamp} Preparing SIVACOR submission\n", status=JobStatus.RUNNING
        )

        if assigned:
            # Nothing is published: the controller picks an instance and
            # publishes the chain to that instance's private queue. Until it
            # does, the submission is RUNNING with no activity of its own, which
            # the reaper is taught to leave alone.
            return job

        try:
            build_submission_chain(job, file, stages, env_secrets).apply_async(
                queue=DISPATCH_QUEUE
            )
        except Exception:
            logger.exception("Failed to dispatch submission %s", str(job["_id"]))
        return job

    @staticmethod
    def _active_submission(user, older_than=None):
        """Return the user's oldest unfinished submission job, if any.

        :param older_than: only consider jobs created before this job id.
        """
        query = {
            "userId": user["_id"],
            "type": "sivacor_submission",
            "status": {"$in": list(ACTIVE_JOB_STATUSES)},
        }
        if older_than is not None:
            query["_id"] = {"$lt": older_than}
        return Job().findOne(query, sort=[("created", 1)])

    @staticmethod
    def _check_mcp_submit_rate(user):
        """Refuse an MCP submission past 12-D9's hourly limit, with a 429.

        Counted from the user's own job documents, so it holds across restarts
        and however many MCP servers there are, and needs no store of its own.
        No lock either: two concurrent submits can both pass this count, but
        the one-active rule's re-check after createJob lets only one of them
        survive. A submission deleted in the web UI stops counting -- deleting
        needs a full session, which no MCP client has (12-D4).
        """
        limit = Setting().get(PluginSettings.MCP_SUBMITS_PER_HOUR)
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        query = {
            "userId": user["_id"],
            "type": "sivacor_submission",
            "meta.submitted_via": "mcp",
            "created": {"$gte": now - datetime.timedelta(hours=1)},
        }
        if Job().collection.count_documents(query) < limit:
            return
        # A slot opens when the limit-th most recent leaves the window, not the
        # oldest: the window can hold more than the limit after an admin lowers
        # it, or after the race above.
        boundary = next(
            Job()
            .find(query, sort=[("created", -1)], fields=["created"])
            .skip(limit - 1)
            .limit(1),
            None,
        )
        if boundary is None:
            # Deleted in the web UI between the count and this find, so the
            # window is under the limit after all.
            return
        frees_at = _naive_utc(boundary["created"]) + datetime.timedelta(hours=1)
        seconds = max(1, math.ceil((frees_at - now).total_seconds()))
        minutes = math.ceil(seconds / 60)
        setResponseHeader("Retry-After", str(seconds))
        raise RestException(
            f"Submission limit reached: at most {limit} submissions an hour "
            f"through an AI assistant. Try again in about {minutes} "
            f"minute{'s' if minutes != 1 else ''}, or submit from the SIVACOR "
            "web interface.",
            code=429,
        )

    @staticmethod
    def _active_submission_error(job):
        return RestException(
            f"You already have a submission in progress ('{job['title']}'). "
            "Please wait for it to finish, or cancel it, before submitting "
            "a new one.",
            code=409,
            extra=str(job["_id"]),
        )

    @access.admin
    @autoDescribeRoute(
        Description("Remove submissions older than the retention window.").notes(
            "Called periodically by the celery worker. It runs here rather than "
            "on the worker because it deletes jobs by query, which the REST API "
            "cannot express."
        )
    )
    def cleanup_submissions(self):
        root_collection = Collection().findOne(
            {"name": Setting().get(PluginSettings.SUBMISSION_COLLECTION_NAME)}
        )
        if not root_collection:
            return {"removed": 0}

        admin = self.getCurrentUser()
        cutoff_time = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            days=Setting().get(PluginSettings.RETENTION_DAYS)
        )
        removed = 0
        # Materialize the cursor: removing folders while iterating it can make
        # Mongo skip documents.
        folders = list(Folder().childFolders(root_collection, "collection", user=admin))
        for folder in folders:
            if folder["created"] > cutoff_time:
                continue
            if job_id := folder.get("meta", {}).get("job_id"):
                if main_job := Job().load(job_id, force=True):
                    Job().remove(main_job)
                # chain.chain_query, not a second spelling of it: this used to
                # match only {"args.0.job_id": ...} and so left the head of
                # every expired chain behind. See girder-sivacor#129.
                Job().collection.delete_many(chain.chain_query(job_id))
            logger.info(
                "Cleaning up submission folder %s created at %s",
                str(folder["_id"]),
                folder["created"],
            )
            Folder().remove(folder)
            removed += 1
        return {"removed": removed}

    @access.admin
    @autoDescribeRoute(
        Description("Check in on behalf of a running submission.")
        .notes(
            "Called by the worker while a container runs, and the whole "
            "conversation between a running submission and the server. It "
            "carries a signal each way.\n\n"
            "**Up:** a submission can execute for hours without logging "
            "anything, so the job's 'updated' timestamp is not by itself a "
            "liveness signal -- this is what tells /sivacor/reap the worker is "
            "still there.\n\n"
            "**Down:** the response reports the job's current status, which is "
            "how the worker learns it has been cancelled. Deliberately answered "
            "here rather than read off the celery control channel, for the same "
            "reason /sivacor/claim exists: a worker whose broker connection has "
            "died cannot ask the broker anything, and that is exactly when the "
            "answer matters. Costs nothing -- the job is already loaded, and "
            "without its log."
        )
        .modelParam(
            "id",
            "The ID of the submission job.",
            model=Job,
            force=True,
            required=True,
        )
    )
    def heartbeat(self, job):
        now = datetime.datetime.now(datetime.UTC)
        # Straight to the collection rather than through updateJob(): that
        # fires jobs.job.update.after, and re-running the status handler --
        # folder write, possibly an email -- once a minute per submission is
        # not what a heartbeat should cost.
        Job().collection.update_one(
            {"_id": job["_id"]}, {"$set": {"meta.heartbeat": now}}
        )
        # Read from the document the route already loaded, not re-fetched: the
        # write above touches only meta.heartbeat, so this is as current as any
        # second read would be, and one round trip cheaper.
        return {"heartbeat": now, "status": job["status"]}

    @access.admin
    @autoDescribeRoute(
        Description("Record which worker queue a submission was claimed by.")
        .notes(
            "Called once by prepare_submission, right after the chain is pinned. "
            "This is what lets the autoscaler tell a *spent* worker from an "
            "available one: an ephemeral worker stops consuming the dispatch "
            "queue the moment it claims a submission, so counting it as capacity "
            "makes the controller refuse to create the instance the next "
            "submission needs. See D8 in 01_autoscaling_plan.md.\n\n"
            "Deliberately recorded server-side rather than read back over the "
            "broker: 'celery inspect active_queues' would answer the same "
            "question, but a worker whose broker connection has died cannot "
            "answer it -- and that is exactly the case where the number matters."
        )
        .modelParam(
            "id",
            "The ID of the submission job.",
            model=Job,
            force=True,
            required=True,
        )
        .param("queue", "The worker's private queue name.", required=True)
    )
    def claim(self, job, queue):
        # Same reasoning as heartbeat: bypass updateJob() so this cannot trigger
        # the status handler's folder write and email.
        Job().collection.update_one(
            {"_id": job["_id"]}, {"$set": {"meta.worker_queue": queue}}
        )
        return {"worker_queue": queue}

    @access.admin
    @autoDescribeRoute(
        Description("Store an anonymous record of how a submission executed.")
        .notes(
            "Called once by the worker when a submission reaches a terminal "
            "state. These records outlive the submission -- they are what the "
            "deployment can still report on after the user deletes their data "
            "or the retention sweep does.\n\n"
            "Nothing stored here identifies a person: no user, job or folder "
            "id, no filename, no worker instance. The body is not stored as "
            "sent -- it is rebuilt field by field from an allow-list, so a "
            "worker cannot widen what is kept by sending more."
        )
        .jsonParam(
            "record",
            "The execution record, as built by the worker.",
            paramType="body",
            requireObject=True,
        )
    )
    def record_execution(self, record):
        return self.store_execution_record(record)

    @access.admin
    @autoDescribeRoute(
        Description("Record why a submission failed, for usage accounting.")
        .notes(
            "Called by the worker on its failure paths, and used in-process by "
            "the reaper. Sets 'billable' on the submission's attribution row if "
            "the code is one the researcher pays for -- it never clears it, so "
            "this can arrive before or after the job's terminal transition and "
            "cannot un-charge a run.\n\n"
            "**Deliberately separate from /sivacor/execution_record**, which is "
            "anonymous by design and documents that no identity flows through "
            "it. The code alone is the same closed operator vocabulary that "
            "store keeps forever; what makes this endpoint different is that it "
            "names a job, and therefore a person. Folding the two together "
            "would make that contract untrue for a reader who relied on it."
        )
        .modelParam(
            "id",
            "The ID of the submission job.",
            model=Job,
            force=True,
            required=True,
        )
        .param("code", "A FailureCode value.", required=True)
        .param(
            "detail",
            "The short, allow-listed scalar qualifying the code, if any.",
            required=False,
        )
        .param("step", "The pipeline step that failed, if known.", required=False)
    )
    def record_outcome(self, job, code, detail=None, step=None):
        # Validated against the enum rather than accepted as free text, because
        # `code` becomes a Mongo field name in the house bucket's byReason. A
        # code from a newer worker than this server is rejected loudly and the
        # run falls to the house, which is the direction 09-U13 wants to fail.
        try:
            code = FailureCode(code)
        except ValueError:
            raise ValidationException(f"Unknown failure code: {code!r}")
        # The step is stamped rather than passed through, because the alert
        # email is not the only reader: it is the one field that says *where*
        # a failure happened, and a later digest or post-mortem wants it on the
        # job. Validated through telemetry's identifier allow-list, which is the
        # same boundary that lets a step name be kept forever.
        if safe := safe_step(step):
            Job().collection.update_one(
                {"_id": job["_id"]}, {"$set": {"meta.sivacorFailedStep": safe}}
            )
            job.setdefault("meta", {})["sivacorFailedStep"] = safe

        # Before the early return below, and before the stamp: the alert is
        # about the failure, not about the instance, and a submission that never
        # booted one is exactly the kind of failure an operator wants to hear
        # about. This is also the moment the code first exists anywhere the
        # server can see -- the terminal transition has already happened, by
        # design, so notifications.set_submission_status could never have it.
        alerts.consider(job, code, detail)

        instance_id = instance_id_of((job.get("meta") or {}).get("worker_queue") or "")
        if not instance_id:
            # Nothing booted, so there is no attribution row and no SU to argue
            # over. Not an error: the shared-queue path reaches here routinely.
            return {"stamped": False}
        usage.stamp_outcome(instance_id, code)
        return {"stamped": True, "billable": usage.is_billable(code)}

    # @access.token, not @access.admin, and that is the whole reason this is
    # not folded into /sivacor/outcome: girder_worker's failure hook runs with
    # the per-job token out of `jobInfoSpec`, which carries the scope
    # "jobs.job_<id>" and nothing else. The authorization below is Girder's own
    # on PUT /job/:id, copied deliberately -- a caller may write this field for
    # exactly the job its token names.
    @access.token
    @autoDescribeRoute(
        Description("Record the traceback of a failed pipeline step.")
        .modelParam(
            "id",
            "The ID of the job that failed -- usually a chain step.",
            model=Job,
            force=True,
            required=True,
        )
        .jsonParam(
            "failure",
            "The structured failure, as errors.failure_record builds it.",
            paramType="body",
            requireObject=True,
        )
        .notes(
            "**Gives the traceback a field of its own**, which is the whole "
            "point. girder_worker's failure hook appends it to the job's "
            "'log', where it sits in the same stream as the researcher's "
            "container stdout -- so the log cannot be dropped without dropping "
            "the traceback too, and a reader cannot tell the two apart. "
            "2026-09-18 spent a whole section on a red-herring traceback that "
            "arrived first only because two threads shared one log stream.\n\n"
            "Stored on 'meta', which a redacted chain job keeps (see "
            "girder_sivacor.chain), so this outlives the submission while the "
            "log does not.\n\n"
            "The body is not stored as sent: sanitize_failure rebuilds it "
            "field by field, and the exception *message* survives only for the "
            "types errors.PLATFORM_EXCEPTIONS names. A SubmissionError's "
            "message is the researcher's by contract and a ContainerError's is "
            "their container's stderr; both are dropped, and their class name "
            "and frames are not."
        )
    )
    def record_failure(self, job, failure):
        user = self.getCurrentUser()
        if user:
            Job().requireAccess(job, user, level=AccessType.WRITE)
        else:
            self.ensureTokenScopes("jobs.job_" + str(job["_id"]))
        record = sanitize_failure(failure)
        if record is None:
            # Nothing recognisable survived the filter, so there is nothing to
            # store. Not an error: the caller is an exception handler and must
            # not be handed one of its own.
            return {"stored": False}
        Job().collection.update_one(
            {"_id": job["_id"]}, {"$set": {f"meta.{chain.FAILURE_KEY}": record}}
        )
        return {"stored": True}

    @access.admin
    @autoDescribeRoute(
        Description("Redact chain jobs whose submission no longer exists.")
        .param(
            "limit",
            "How many documents to examine in this call.",
            required=False,
            dataType="integer",
            default=500,
        )
        .param(
            "after",
            "Continue from this job id -- the previous call's 'next'.",
            required=False,
        )
        .notes(
            "The backfill for girder-sivacor#129. Pressing Delete used to "
            "remove the submission's folder and job but not its celery chain, "
            "and cleanup_submissions finds work by iterating folders -- so "
            "those chains became permanent. Production held 1,450 of them on "
            "2026-10-14, 89% of every chain job it had, the oldest from "
            "2026-08-05, each with a Girder-Token and most with a log.\n\n"
            "Safe while the platform is live, and safe to call twice: a "
            "redacted document leaves the query, and a chain whose submission "
            "job still exists is counted and left alone. Paged by job id "
            "rather than by offset, so a page that redacts nothing still "
            "advances -- pass the returned 'next' back as 'after' until it is "
            "null.\n\n"
            "Neither the narration nor a traceback can be recovered here: the "
            "submission job that held them is already gone, which is exactly "
            "what the forward path fixes. The creator *is* recovered, from the "
            "log's 'docker:logs:<userId>' line, and kept as a salted "
            "pseudonym -- that line is the only place those 13 accounts "
            "survive, and 'the same account appears in two incidents' is a "
            "question past post-mortems have actually asked."
        )
    )
    def redact_orphans(self, limit, after):
        # Bounded at both ends: this walks a collection with every job in it,
        # so an unbounded limit is a request to hold the whole thing in a
        # cursor. Paging is the intended way to clear a backlog.
        if not 1 <= limit <= 5000:
            raise ValidationException("limit must be between 1 and 5000.")
        try:
            return chain.redact_orphans(limit=limit, after=after or None)
        except InvalidId:
            raise ValidationException(f"Not a job id: {after!r}")

    @access.admin
    @autoDescribeRoute(
        Description("Accrue every reaped instance's usage that is waiting.")
        .notes(
            "Driven from the celery beat every ten minutes. Safe to call by "
            "hand and safe to call twice: each lifetime row is claimed with "
            "find_one_and_delete, so a second caller finds nothing rather than "
            "charging anybody twice.\n\n"
            "Returns how many instances were accrued. Zero is the ordinary "
            "answer on a quiet fleet -- it means no instance has been reaped "
            "since the last run, not that anything is wrong."
        )
    )
    def drain_usage(self):
        return {"accrued": usage.drain()}

    @access.admin
    @autoDescribeRoute(
        Description("Send the daily failure digest to the administrators.").notes(
            "Driven from the celery beat once a day. Reports two things in one "
            "message: the failure codes whose policy is 'digest' -- out of "
            "memory, out of disk, past the runtime ceiling, each the most "
            "expensive outcome in its class and each the researcher's to pay "
            "for -- and the repeats of any code that was already mailed once, "
            "which is what makes collapsing a storm lossless rather than "
            "merely quieter.\n\n"
            "Counts only, with no job ids and no logins: it is built from the "
            "alert counters, which hold no identifier. Sends nothing when "
            "there is nothing to say, because a daily email that usually reads "
            "'nothing happened' trains people to stop opening it.\n\n"
            "Safe to call by hand and safe to call twice: the counters are "
            "claimed with find_one_and_delete, so a second caller finds "
            "nothing rather than reporting the same failures again."
        )
    )
    def send_alert_digest(self):
        return alerts.send_digest()

    @access.admin
    @autoDescribeRoute(
        Description("Alert on failures that never recorded a reason.").notes(
            "Driven from the celery beat every ten minutes. Every path that "
            "fails a submission stamps a code immediately afterwards, so this "
            "normally finds nothing -- it exists for when that second call does "
            "not happen, because report_outcome swallows its own exceptions by "
            "design. A run that failed with no recorded reason is the one state "
            "that must not be the quiet one.\n\n"
            "Bounded at both ends: it ignores anything failed in the last ten "
            "minutes, so it cannot race the stamp it is checking for, and "
            "anything older than a day, so a first run does not consider a "
            "deployment's whole history at once."
        )
    )
    def sweep_unalerted(self):
        return alerts.sweep_undecided()

    @access.admin
    @autoDescribeRoute(
        Description("Cumulative per-user resource usage.").notes(
            "The permanent sibling of /sivacor/volume_usage. That one is "
            "derived from job documents and reaches back exactly "
            "sivacor.retention_days; these counters outlive every submission "
            "behind them, which is what makes them answerable for a quota.\n\n"
            "'house' is listed beside the users on purpose: fleet burn with no "
            "submission behind it, and runs we declined to charge because they "
            "were our own defects, are real SU against the same allocation. "
            "The sum will still be smaller than the ACCESS dashboard's -- see "
            "'What this deliberately does not measure' in "
            "development_notes/09_user_usage_accounting_plan.md, and note the "
            "dashboard lags 12-24 h.\n\n"
            "'pending' counts rows waiting on the next drain. A lifetime count "
            "that only grows means the beat task is not running."
        )
    )
    def get_usage(self):
        return usage.report()

    @staticmethod
    def store_execution_record(payload):
        """Filter and persist one execution record. Returns what was stored."""
        # The date is stamped here, not taken from the payload, and is
        # deliberately only a date: at pilot scale a wall-clock submission time
        # is close enough to an identifier to undo the rest of this.
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        document = sanitize_record(
            payload,
            today,
            allowed_sizes=[entry["memory_gb"] for entry in worker_sizes()],
        )
        ExecutionRecord().save(document)
        return document

    @access.admin(scope=EXECUTION_RECORDS_READ_SCOPE)
    @autoDescribeRoute(
        Description("List anonymous execution records.")
        .notes(
            "Admin-only. Not because the records are sensitive -- they contain "
            "no personal data -- but because they are operational reporting "
            "data with no meaning to a researcher, and an endpoint nobody needs "
            "publicly is better closed. An admin's API key restricted to the "
            "sivacor.execution_records.read scope is enough, so a reporting "
            "job need not hold a full admin token."
        )
        .param("status", "Only records in this terminal state.", required=False)
        .param("errorCode", "Only failures with this code.", required=False)
        .param("imageName", "Only runs that used this image.", required=False)
        .param("since", "Earliest date to include (YYYY-MM-DD).", required=False)
        .param("until", "Latest date to include (YYYY-MM-DD).", required=False)
        .pagingParams(defaultSort="date", defaultSortDir=-1)
    )
    def list_execution_records(
        self, status, errorCode, imageName, since, until, limit, offset, sort
    ):
        query = self._execution_record_query(status, errorCode, imageName, since, until)
        cursor = ExecutionRecord().find(query, limit=limit, offset=offset, sort=sort)
        return {
            # The total is what makes the table's paging honest; a page of
            # results says nothing about how much matched.
            "count": ExecutionRecord().collection.count_documents(query),
            "records": list(cursor),
        }

    @access.admin(scope=EXECUTION_RECORDS_READ_SCOPE)
    @autoDescribeRoute(
        Description("Summarise execution records for reporting.")
        .notes(
            "The aggregation the browse view opens with. Computed in Mongo "
            "rather than by paging every record into the client, which stops "
            "working the moment there are more records than one page. Like "
            "the listing, it also accepts an admin's API key restricted to the "
            "sivacor.execution_records.read scope."
        )
        .param("status", "Only records in this terminal state.", required=False)
        .param("errorCode", "Only failures with this code.", required=False)
        .param("imageName", "Only runs that used this image.", required=False)
        .param("since", "Earliest date to include (YYYY-MM-DD).", required=False)
        .param("until", "Latest date to include (YYYY-MM-DD).", required=False)
    )
    def summarise_execution_records(self, status, errorCode, imageName, since, until):
        query = self._execution_record_query(status, errorCode, imageName, since, until)
        collection = ExecutionRecord().collection

        def grouped(pipeline):
            return list(collection.aggregate([{"$match": query}] + pipeline))

        durations = grouped(
            [
                {
                    "$group": {
                        "_id": None,
                        "avg": {"$avg": "$total_duration_seconds"},
                        "max": {"$max": "$total_duration_seconds"},
                    }
                }
            ]
        )
        return {
            "total": collection.count_documents(query),
            "byStatus": grouped(
                [
                    {"$group": {"_id": "$status", "count": {"$sum": 1}}},
                    {"$sort": {"count": -1}},
                ]
            ),
            "byErrorCode": grouped(
                [
                    {"$match": {"error.code": {"$ne": None}}},
                    {"$group": {"_id": "$error.code", "count": {"$sum": 1}}},
                    {"$sort": {"count": -1}},
                ]
            ),
            # One record can have several stages, so unwind first -- otherwise a
            # two-stage run counts once against whichever image happens to be
            # first, and the totals quietly disagree with byStatus.
            "byImage": grouped(
                [
                    {"$unwind": "$stages"},
                    {
                        "$group": {
                            "_id": {
                                "$concat": [
                                    {"$ifNull": ["$stages.image_name", "unknown"]},
                                    ":",
                                    {"$ifNull": ["$stages.image_tag", "unknown"]},
                                ]
                            },
                            "count": {"$sum": 1},
                            "failed": {
                                "$sum": {
                                    "$cond": [{"$eq": ["$status", "completed"]}, 0, 1]
                                }
                            },
                        }
                    },
                    {"$sort": {"count": -1}},
                ]
            ),
            "byDate": grouped(
                [
                    {
                        "$group": {
                            "_id": "$date",
                            "count": {"$sum": 1},
                            "failed": {
                                "$sum": {
                                    "$cond": [{"$eq": ["$status", "completed"]}, 0, 1]
                                }
                            },
                        }
                    },
                    {"$sort": {"_id": 1}},
                ]
            ),
            # Deliberately mean and max rather than percentiles: $percentile
            # needs MongoDB 7, and this deployment runs 4.4.
            "duration": {
                "avg": durations[0]["avg"] if durations else None,
                "max": durations[0]["max"] if durations else None,
            },
        }

    @staticmethod
    def _execution_record_query(status, errorCode, imageName, since, until):
        query = {}
        if status:
            query["status"] = status
        if errorCode:
            query["error.code"] = errorCode
        if imageName:
            query["stages.image_name"] = imageName
        # 'date' is stored as a YYYY-MM-DD string, which orders lexicographically
        # the same way it orders chronologically -- so a plain range works.
        if since or until:
            bounds = {}
            if since:
                bounds["$gte"] = since
            if until:
                bounds["$lte"] = until
            query["date"] = bounds
        return query

    @access.admin
    @autoDescribeRoute(
        Description("Fail submissions whose worker stopped reporting.").notes(
            "Called periodically by the celery worker. A chain publishes each "
            "step only after the previous one returns, so a worker that dies "
            "mid-submission leaves no message to retry and no step to fail: "
            "the job stays RUNNING forever. Retrying is not an option either, "
            "since the workspace died with the worker -- so fail loudly. "
            "Also settles submissions left mid-cancel by a worker that never "
            "came back, which are reported separately as 'settled': their job "
            "is already terminal, so there is nothing left to fail -- only a "
            "folder status to finish writing.\n\n"
            "And reconciles chain jobs whose own status write was lost, "
            "reported as 'reconciled'. These are the opposite case: the run "
            "succeeded and only the job document is wrong, so they are "
            "finished rather than failed. A job in RUNNING whose successor "
            "has reached a terminal state cannot still be running."
        )
    )
    def reap_submissions(self):
        now = datetime.datetime.now(datetime.UTC)
        stale_after = datetime.timedelta(
            minutes=Setting().get(PluginSettings.HEARTBEAT_TIMEOUT)
        )
        max_runtime = datetime.timedelta(
            hours=Setting().get(PluginSettings.MAX_RUNTIME)
        )
        unassigned_after = datetime.timedelta(
            minutes=Setting().get(PluginSettings.ASSIGNMENT_TIMEOUT)
        )
        # Read once, not per job: the sweep can span many submissions and the
        # catalogue cannot change underneath a single pass in any way that
        # matters. Sizes only, since that is all the comparison below needs.
        catalogue_sizes = {entry["memory_gb"] for entry in worker_sizes()}

        # Materialize the cursor: this loop moves jobs out of the status the
        # query selects on, and Mongo can skip documents that shift under a
        # live cursor. Same reason cleanup_submissions() lists its folders.
        # Job().find() drops the log from the projection, which is what we want
        # -- these documents are only read for their timestamps.
        stranded = list(
            Job().find({"type": "sivacor_submission", "status": JobStatus.RUNNING})
        )

        reaped = []
        for job in stranded:
            created = _as_utc(job["created"])
            meta = job.get("meta", {})
            # Under targeted assignment a submission is RUNNING from the moment
            # it is accepted but genuinely idle until the controller picks an
            # instance for it -- there is no worker to have a heartbeat and no
            # run to overrun. Judging that wait by either of the rules below
            # fails a healthy submission and names the wrong cause; it gets its
            # own, longer bound instead. See P2 in 03_worker_sizing_plan.md.
            assigned_at = meta.get("assigned_at")
            if meta.get("awaiting_assignment") and not assigned_at:
                # A rung withdrawn from the catalogue while this waited. The
                # controller already refuses to downgrade it onto hardware the
                # run was never sized for -- it logs `not in the catalogue` and
                # creates nothing -- but on its own that leaves the submission
                # to age out an hour later as REAPED_NO_WORKER, which names the
                # fleet when the cause is a config edit. Fail it now instead,
                # with the size in the message. Open item 3, answered 2026-08-20.
                #
                # Girder does this rather than the controller because S3 forbids
                # the controller calling updateJob(), and updateJob is what marks
                # the folder failed and emails the researcher.
                requested = meta.get("requested_memory_gb")
                if requested is not None and requested not in catalogue_sizes:
                    self._reap(
                        job,
                        f"the {requested} GB worker size is no longer offered, so "
                        "no machine of that size will be created for this "
                        "submission. Please resubmit choosing one of: "
                        + ", ".join(f"{s} GB" for s in sorted(catalogue_sizes)),
                        FailureCode.SIZE_UNAVAILABLE,
                        now - created,
                        reaped,
                        detail=requested,
                    )
                    continue
                if now - created > unassigned_after:
                    self._reap(
                        job,
                        f"no worker could be assigned to it within "
                        f"{unassigned_after}",
                        FailureCode.REAPED_NO_WORKER,
                        now - created,
                        reaped,
                    )
                continue
            # Any of these counts as a sign of life: the heartbeat covers a
            # long container run, 'updated' covers every step that logs,
            # 'assigned_at' covers the gap between a controller publishing the
            # chain and the first step logging, and 'created' keeps a submission
            # that has not reached its first step from being reaped before it
            # starts.
            last_seen = max(
                _as_utc(t)
                for t in (
                    created,
                    job.get("updated") or created,
                    meta.get("heartbeat") or created,
                    assigned_at or created,
                )
            )
            # An assigned submission's clock starts when it was given a worker,
            # not when it was accepted: the wait was not its run.
            started = _as_utc(assigned_at) if assigned_at else created
            if now - started > max_runtime:
                reason = (
                    f"exceeded the maximum runtime of {max_runtime}; "
                    "started at " + created.isoformat()
                )
                code = FailureCode.REAPED_MAX_RUNTIME
            elif now - last_seen > stale_after:
                reason = (
                    f"no sign of life for {now - last_seen}; the worker "
                    "running it is presumed lost"
                )
                code = FailureCode.REAPED_NO_HEARTBEAT
            else:
                continue

            self._reap(job, reason, code, now - created, reaped)

        return {
            "reaped": reaped,
            "settled": self._settle_canceling_folders(now, stale_after),
            "reconciled": self._reconcile_lost_statuses(now),
        }

    @classmethod
    def _settle_canceling_folders(cls, now, stale_after):
        """Free submissions stuck mid-cancel because their worker never returned.

        ``notifications.set_submission_status`` marks a cancelled submission's
        folder CANCELING, and the worker writes the terminal status once it has
        finished writing back. A worker that dies in between -- lost VM, killed
        process, an exception on the way out -- leaves the folder transitional
        forever, and a transitional folder is one its owner cannot delete. That
        is a *worse* failure than the race the transitional status exists to
        prevent, so it needs a settler outside the worker.

        The sweep above cannot be it: that one selects jobs which are still
        RUNNING, and every submission this concerns has a terminal job status.

        ``heartbeat_timeout`` is reused as the bound rather than something
        tighter matched to the ~12 s a write-back really takes. It already
        means "no worker is coming back for this", which is exactly the
        question being asked, and being early here would re-open the very race
        the transitional status was added to close -- while being late only
        delays a delete the user can retry.
        """
        settled = []
        for folder in list(Folder().find({"meta.status": CANCELING})):
            meta = folder.get("meta", {})
            last_seen = _as_utc(folder["updated"])
            job = cls._load_job(meta.get("job_id"))
            if job is not None:
                if job.get("status") == JobStatus.RUNNING:
                    # The cancel has not landed on the job yet, or something
                    # put it back; either way the sweep above owns it and this
                    # must not race that decision.
                    continue
                last_seen = max(
                    last_seen,
                    _as_utc(job.get("updated") or folder["updated"]),
                    _as_utc(job.get("meta", {}).get("heartbeat") or folder["updated"]),
                )
            if now - last_seen <= stale_after:
                continue
            logger.warning(
                "Settling submission folder %s: still '%s' %s after its worker "
                "was last heard from",
                str(folder["_id"]),
                CANCELING,
                now - last_seen,
            )
            # Straight to the collection, like the handler that wrote CANCELING
            # in the first place: this is not a job transition, so it must not
            # fire jobs.job.update.after and email the user a second time.
            Folder().collection.update_one(
                {"_id": folder["_id"]}, {"$set": {"meta.status": FAILED}}
            )
            settled.append(str(folder["_id"]))
        return settled

    @classmethod
    def _reconcile_lost_statuses(cls, now):
        """Settle chain jobs whose own status write was lost.

        **The rule, and why it is sound:** *a job in RUNNING whose child job
        reached a terminal state cannot still be running.* A celery chain
        publishes its successor from the predecessor's task body, and only when
        that body returns -- so the existence of a child job is already proof
        that the parent's task succeeded, whatever became of the parent's status
        afterwards. Requiring the child to be *terminal* as well is simply the
        conservative reading, and it costs nothing: the next sweep gets it.

        It follows that SUCCESS is the right status even when the child is ERROR
        or CANCELED. The child's own outcome says nothing about the parent; what
        says something is that the child was dispatched at all.

        **What it is for.** A chain task's status is written in exactly one
        place -- ``gw_task_success`` -> ``JobManager.updateStatus`` -- over an
        unprotected network call, in a celery signal handler that fires after
        the chain has already moved on. When that write is lost the run is
        completely unaffected: it finishes, signs its TRO, uploads and emails
        the researcher, while its job document stays RUNNING forever. Nothing
        retries it and, before this, nothing noticed -- not the reaper, not the
        autoscaler, not the alert digest. ``job_status.py`` makes the write much
        harder to lose; this is what catches it when it is lost anyway, and it
        catches the next unguarded call site too, whatever that turns out to be.
        See ``2026-10-16-lost-job-status.md`` and ``girder-sivacor#139``.

        **Chain jobs only.** A ``sivacor_submission`` job is *legitimately*
        RUNNING while the chain jobs beneath it terminate one after another --
        that is what a submission in progress looks like. Applying this rule to
        one would mark a live submission SUCCESS the moment its first step
        finished, which is a far worse bug than the one being fixed. The filter
        on ``type`` is load-bearing; ``test_reconciliation.py`` pins it.

        **No lookback window**, unlike ``alerts.sweep_undecided``, which needs
        one because every historical failure is undecided on first deploy. Here
        the candidate set is bounded by construction: it is the jobs that are
        still RUNNING, and a deployment has a handful at any moment -- three on
        production on 2026-10-17, of which two belonged to a live submission.
        So the first sweep repairs the backlog, which is the wanted behaviour.
        """
        reconciled = []
        # Materialized, and through ``Job().find`` rather than the collection,
        # for the two reasons the sweep above gives: this loop moves jobs out
        # of the status its own query selects on, and ``find`` drops the log
        # from the projection while still returning a document whole enough to
        # hand to ``updateJob``.
        candidates = list(
            Job().find(
                {
                    "type": "celery",
                    "status": JobStatus.RUNNING,
                    "updated": {"$lt": now - RECONCILE_GRACE},
                }
            )
        )
        for job in candidates:
            child = Job().collection.find_one(
                {"parentId": job["_id"], "status": {"$in": list(TERMINAL_STATUSES)}},
                projection={"_id": 1, "status": 1},
            )
            if child is None:
                continue
            logger.warning(
                "Reconciling job %s (%s): it is RUNNING but its successor %s "
                "has already finished, so its own status write was lost",
                str(job["_id"]),
                job.get("title"),
                str(child["_id"]),
            )
            if cls._mark_succeeded(job, child):
                reconciled.append(str(job["_id"]))
                # Counted, not mailed: by now the document is already repaired,
                # so what an operator acts on is the rate rather than any one
                # occurrence. alerts.NON_FAILURE_POLICY has the reasoning.
                alerts.note_lost_status()
        return reconciled

    @staticmethod
    def _mark_succeeded(job, child):
        """Write the status the worker could not, and say so in the job log.

        ``updateJob`` rather than a direct collection write -- the opposite
        choice from ``_fail_stranded``, which touches chain jobs through the
        collection. The reason differs with the direction: that one is failing a
        whole chain at once and must *not* replay the event handler, while this
        one is restating what the worker would have written, and so should look
        exactly like it did -- a timestamp entry, a log line, and the status.
        The log line matters most: a reader of this job must be able to tell
        that its status was inferred ten minutes late rather than reported.

        The update is conditional on the job still being RUNNING, inside
        ``updateJob``'s own query, so a status that arrives between the find and
        the write wins and this raises instead of overwriting it. That is the
        wanted outcome, which is why the exception is swallowed as a no-op.
        """
        stamp = (
            datetime.datetime.now()
            .astimezone(ZoneInfo("America/Chicago"))
            .replace(microsecond=0)
            .isoformat()
        )
        try:
            Job().updateJob(
                job,
                log=(
                    f"[{stamp}] Status reconciled to SUCCESS by /sivacor/reap: "
                    f"this step's successor ({child['_id']}) has already "
                    "finished, so this step returned successfully and the "
                    "write of its own status was lost. The run is unaffected "
                    "(girder-sivacor#139).\n"
                ),
                status=JobStatus.SUCCESS,
            )
            return True
        except ValidationException:
            # Someone wrote a status after the sweep selected this job. Theirs
            # is the reported one and this one is inferred, so theirs wins.
            logger.info(
                "Job %s left RUNNING before it could be reconciled; "
                "the status that arrived wins",
                str(job["_id"]),
            )
        except Exception:
            logger.exception("Could not reconcile job %s", str(job["_id"]))
        return False

    @staticmethod
    def _load_job(job_id):
        """Load a job by an id that may be missing or no longer valid.

        ``Job().load`` raises on a malformed id and the caller here is a
        periodic sweep, where an exception is a silent stall. A job that cannot
        be loaded is treated as gone, which is the answer that lets its folder
        be settled rather than stranded.
        """
        if not job_id:
            return None
        try:
            return Job().load(job_id, force=True)
        except Exception:
            logger.warning("Could not load job %s", job_id, exc_info=True)
            return None

    @classmethod
    def _reap(cls, job, reason, code, elapsed, reaped, detail=None):
        """Fail one submission and note it, however it was selected."""
        logger.warning("Reaping stranded submission %s: %s", job["_id"], reason)
        cls._fail_stranded(job, reason)
        cls._record_reaped(job, code, elapsed, detail)
        cls._stamp_outcome(job, code)
        # The reaper's half of the alert, for the same reason it stamps its own
        # outcome: it is inside Girder holding both the job and the code, so it
        # does not need the round trip the worker does.
        alerts.consider(job, code, detail)
        reaped.append(str(job["_id"]))

    @classmethod
    def _stamp_outcome(cls, job, code):
        """The reaper's half of 09-A2b -- in-process, with no round trip.

        The worker has to send its code over REST because it is on another
        machine; the reaper is already inside Girder holding both the job and
        the code, so it just writes.

        Ordered **after** ``_fail_stranded``, which is what transitions the job
        and so fires the hook that creates the attribution row. Stamping first
        would write a code onto a row that does not exist yet, and the upsert
        that followed would overwrite it. Two of the reaper's four codes --
        ``SIZE_UNAVAILABLE`` and ``REAPED_NO_WORKER`` -- fire before anything
        booted, so there is no row and ``stamp_outcome`` is a no-op.

        Best effort: a reaper that stops sweeping because a counter failed
        strands every other submission it was about to settle.
        """
        try:
            instance_id = instance_id_of(
                (job.get("meta") or {}).get("worker_queue") or ""
            )
            if instance_id:
                usage.stamp_outcome(instance_id, code)
        except Exception:
            logger.warning(
                "Could not stamp the outcome of reaped job %s; its instance's SU "
                "will fall to the house",
                job["_id"],
                exc_info=True,
            )

    @classmethod
    def _record_reaped(cls, job, code, elapsed, detail=None):
        """Write the execution record for a submission the worker lost.

        The worker records its own outcome, but a reaped submission is by
        definition one whose worker is not coming back -- so a run that died
        this way would otherwise be the one kind of failure missing from the
        reporting data, which is the opposite of what you want.
        """
        stages = []
        folder = Folder().findOne({"meta.job_id": str(job["_id"])})
        for stage in (folder or {}).get("meta", {}).get("stages", []) or []:
            stages.append(
                {
                    "image_name": stage.get("image_name"),
                    "image_tag": stage.get("image_tag"),
                    "network_isolation": bool(stage.get("network_isolation", False)),
                }
            )
        try:
            cls.store_execution_record(
                {
                    "status": "reaped",
                    "stages": stages,
                    "total_duration_seconds": elapsed.total_seconds(),
                    "error": {
                        "step": "reaper",
                        "code": code.value,
                        # sanitize_record validates this per code, so an
                        # unexpected value is dropped rather than stored.
                        **({"detail": detail} if detail is not None else {}),
                    },
                }
            )
        except Exception:
            # Same call as the worker's: reporting data is never worth failing
            # the sweep that is cleaning up after a lost worker.
            logger.warning(
                "Could not record execution telemetry for reaped job %s",
                job["_id"],
                exc_info=True,
            )

    @staticmethod
    def _fail_stranded(job, reason):
        """Transition a stranded job to ERROR and settle its children.

        Going through ``updateJob`` is the point: it fires
        ``jobs.job.update.after``, which is what marks the submission folder
        failed and emails the user.
        """
        zone = ZoneInfo("America/Chicago")
        stamp = (
            datetime.datetime.now().astimezone(zone).replace(microsecond=0).isoformat()
        )
        try:
            Job().updateJob(
                job,
                log=f"[{stamp}] Submission abandoned: {reason}.\n",
                status=JobStatus.ERROR,
            )
        except Exception:
            logger.exception("Could not fail stranded submission %s", job["_id"])
            return

        # The per-step celery jobs are stranded too, and nothing else will ever
        # touch them. They carry no submission status of their own, so update
        # the collection directly rather than replaying the event handler.
        Job().collection.update_many(
            dict(
                chain.chain_query(job["_id"]),
                status={
                    "$in": [JobStatus.INACTIVE, JobStatus.QUEUED, JobStatus.RUNNING]
                },
            ),
            {"$set": {"status": JobStatus.ERROR}},
        )

    @access.public
    @autoDescribeRoute(Description("Get available Docker image tags for SIVACOR."))
    def get_image_tags(self):
        tags = self._get_tags()
        return tags

    @access.public
    @autoDescribeRoute(
        Description("Describe what software each allowed Docker image runs.")
        .notes(
            "Keyed by the same images image_tags lists, so a picker can label "
            "them: 'software' names the stacks inside, e.g. ['stata', "
            "'python'], and is empty for an image SIVACOR cannot infer an "
            "entrypoint for.\n\n"
            "A separate endpoint rather than a richer image_tags because the "
            "UI and the API are deployed separately: image_tags' shape is "
            "what every existing client reads, and changing it would break "
            "whichever side was deployed first."
        )
    )
    def get_image_catalog(self):
        return {
            image: {"software": image_software(image)} for image in self._get_tags()
        }

    @access.public(scope=SIVACOR_SCOPE)
    @autoDescribeRoute(
        Description("Get the worker sizes a submission may ask for.")
        .notes(
            "The same catalogue submit_job validates 'resources.memory_gb' "
            "against, so the picker offers exactly what the server accepts. "
            "'default' is the size a submission gets if it asks for none.\n\n"
            "'gated' is a property of the catalogue -- this rung is by request "
            "-- while 'selectable' is the answer for the caller making this "
            "request, so a picker can show a gated rung it cannot choose "
            "rather than hiding the ladder's top half from everyone. Both are "
            "reported because they say different things: an unauthenticated "
            "caller sees 'gated' true and 'selectable' false, and so does a "
            "logged-in non-member.\n\n"
            "'flavor' is deliberately absent: the cloud provider's name for a "
            "machine shape must not become visible to a researcher or "
            "load-bearing in an exported workflow. 'vcpus' is here because the "
            "label needs it; usable memory is not, because it is an "
            "approximation that would go stale in a cache. 'su_per_hour' is "
            "not here either -- it is an allocation-accounting figure with no "
            "meaning to a researcher, and showing a price beside a control "
            "that has no price attached invites a question nobody can answer "
            "until a quota exists."
        )
    )
    def get_worker_sizes(self):
        catalogue = worker_sizes()
        gated_ok = _gated_access(self.getCurrentUser(), catalogue)
        return {
            "sizes": [
                {
                    "memory_gb": entry["memory_gb"],
                    "vcpus": entry["vcpus"],
                    "gated": entry["gated"],
                    "selectable": gated_ok or not entry["gated"],
                }
                for entry in catalogue
            ],
            "default": default_worker_size(),
        }

    @access.public(scope=SIVACOR_SCOPE)
    @autoDescribeRoute(
        Description("Get the caller's own scratch-volume allowance.").notes(
            "'max_gb' is 0 for anyone not approved, which is the default for "
            "every account -- so 0 and 'enabled: false' are both ordinary "
            "answers, not errors.\n\n"
            "Public rather than @access.user so an unauthenticated client gets "
            "the deployment's answer ('enabled') without a login, the way "
            "/sivacor/worker_sizes does. An anonymous caller is never approved, "
            "so 'max_gb' is 0 for them.\n\n"
            "'granularity_gb' is reported because the server rounds a request "
            "*up* to a multiple of it before checking it against 'max_gb'. A "
            "client that does not round the same way can offer a value it will "
            "then be refused for."
        )
    )
    def get_volume_quota(self):
        return {
            "enabled": volumes_enabled(),
            "max_gb": user_volume_quota(self.getCurrentUser()),
            "granularity_gb": VOLUME_GRANULARITY_GB,
            # The deployment's reservation, so a client can explain a refusal it
            # would otherwise have to describe as "too large" with no number.
            "deployment_gb": volume_total_gb(),
        }

    @access.admin
    @autoDescribeRoute(
        Description("Per-user scratch-volume accounting, in GB-hours.").notes(
            "C5.2 of 05_cinder_volumes_plan.md, and the precondition for approving "
            "a second account: it answers 'who is spending the storage grant'.\n\n"
            "Admin-only and deliberately user-attributed -- unlike "
            "/sivacor/execution_record, which is anonymous by design and must "
            "stay that way. Nothing here is stored: it is derived from job "
            "documents on each call, so it reaches back exactly as far as "
            "'sivacor.retention_days' and no further. Export it if you need a "
            "longer history; do not make the server remember one.\n\n"
            "'gb_hours' brackets the *submission*, not the volume: the volume "
            "appears moments before its instance and is destroyed at the reap, "
            "up to ~20 minutes after the run ends. Good to within a reap tail, "
            "which is what a budget question needs -- not a billing record.\n\n"
            "Approved accounts that have spent nothing are listed with zeroes, "
            "because an unspent allowance still stands against the quota.\n\n"
            "Volume gigabytes come out of the storage allocation, not the SU "
            "budget that pays for worker instance-hours (open item 6)."
        )
    )
    def get_volume_usage(self):
        return volume_usage()

    @access.admin
    @autoDescribeRoute(
        Description("Get one user's scratch-volume allowance, in GB.")
        .modelParam("id", "The user to read.", model=User, level=AccessType.ADMIN)
        .notes(
            "The read side of the PUT below, so a client that is looking at one "
            "account does not have to pull the whole /sivacor/volume_usage "
            "report to learn its ceiling -- and, more importantly, cannot "
            "conclude from that report's silence that the ceiling is zero. An "
            "account with no allowance and no volume submissions is absent from "
            "it, which is indistinguishable there from a stale listing.\n\n"
            "'max_gb' is 0 for an account nobody has approved, which is every "
            "account until an administrator says otherwise -- so 0 is an "
            "ordinary answer, not an error."
        )
    )
    def get_user_volume_quota(self, user):
        return {
            "userId": str(user["_id"]),
            "login": user.get("login"),
            "max_gb": user_volume_quota(user),
            "granularity_gb": VOLUME_GRANULARITY_GB,
            "enabled": volumes_enabled(),
            "deployment_gb": volume_total_gb(),
        }

    @access.admin
    @autoDescribeRoute(
        Description("Set a user's scratch-volume allowance, in GB.")
        .modelParam("id", "The user to grant or revoke.", model=User, level=AccessType.ADMIN)
        .param(
            "maxGb",
            "Ceiling in GB. 0 revokes approval.",
            dataType="integer",
            required=True,
        )
        .notes(
            "The only way to approve a user for scratch volumes; nothing else "
            "creates or raises this. Deliberately an explicit endpoint rather "
            "than a field on the user PUT: it spends a shared OpenStack quota "
            "that production's assetstore also draws on, so granting it is an "
            "operator action that should be hard to do by accident.\n\n"
            "Not bounded by 'sivacor.volume_total_gb' here on purpose -- an "
            "operator may reasonably grant a ceiling ahead of funding it, and "
            "submit_job enforces both independently. The refusals read "
            "differently, which is the point: over your own ceiling is "
            "actionable by the researcher, over the deployment's is not."
        )
    )
    def set_volume_quota(self, user, maxGb):
        if maxGb < 0:
            raise ValidationException("maxGb must be zero or more.")
        User().update({"_id": user["_id"]}, {"$set": {USER_VOLUME_QUOTA_FIELD: maxGb}})
        logger.info(
            "Scratch-volume allowance for user %s set to %d GB by an administrator",
            user["_id"],
            maxGb,
        )
        return {"userId": str(user["_id"]), "max_gb": maxGb}

    @access.public
    @autoDescribeRoute(
        Description(
            "Get the JSON schema a replication workflow definition must satisfy."
        ).notes(
            "The same schema submit_job validates its body against, so clients "
            "(e.g. the submission UI importing a workflow from a YAML/JSON file) "
            "can check a definition before submitting it."
        )
    )
    def get_workflow_schema(self):
        return stage_schema

    @staticmethod
    def _get_tags():
        return image_tags.get_tags()

    @access.admin
    @autoDescribeRoute(
        Description("Where the image allow-list currently comes from.").notes(
            "'source' is 'setting' (no URL configured), 'url' (fetched from "
            "sivacor.image_tags_url) or 'fallback' (that fetch failed, and "
            "sivacor.image_tags is being served; 'error' says why)."
        )
    )
    def get_image_tags_status(self):
        return image_tags.status()

    @access.admin
    @autoDescribeRoute(
        Description(
            "Set sivacor.image_tags_url and sivacor.image_tags together."
        )
        .notes(
            "Both are validated before either is saved, unlike PUT "
            "/system/setting with a list, which saves its entries one at a "
            "time. Returns the resulting status."
        )
        .jsonParam(
            "config",
            "{\"url\": <string, empty to never fetch>, \"tags\": {image: [tag]}}",
            paramType="body",
            requireObject=True,
        )
    )
    def set_image_tags_config(self, config):
        image_tags.set_config(config.get("url", ""), config.get("tags"))
        return image_tags.status()

    @access.admin
    @autoDescribeRoute(
        Description("The TRS profile every signed TRO declares.").notes(
            "'warnings' lists what is wrong with the stored profile: that it "
            "names SIVACOR on a deployment that is not sivacor.org, or that it "
            "lacks a capability every run claims. 'required_capabilities' are "
            "those claims' capabilities, which the profile must declare."
        )
    )
    def get_tro_profile(self):
        return tro_profile.status()

    @access.admin
    @autoDescribeRoute(
        Description("Set sivacor.tro_profile.")
        .notes("Validated as the setting is. Returns the resulting status.")
        .jsonParam(
            "profile",
            "The TRS profile, as JSON-LD.",
            paramType="body",
            requireObject=True,
        )
    )
    def set_tro_profile(self, profile):
        tro_profile.set_profile(profile)
        return tro_profile.status()

    # The three routes below are public on purpose (TRACE issue #48): what a
    # TRS claims about itself has to be readable *before* anyone submits, and a
    # verifier holding a TRO has to be able to follow its sivacor:trsVersion
    # back without an account. Nothing here is secret -- every profile is
    # already copied into each TRO the deployment signs. What stays admin-only
    # is GET /sivacor/tro_profile, whose 'warnings' are written for operators.

    @access.public
    @autoDescribeRoute(
        Description("The TRS profile a submission made now would declare.")
        .notes(
            "The latest recorded version, in the same shape as "
            "GET /sivacor/trs/{version}."
        )
    )
    def get_current_trs_version(self):
        return _trs_version_document(tro_profile.pinned_version())

    @access.public
    @autoDescribeRoute(
        Description("Every recorded version of the TRS profile, newest first.")
        .notes(
            "Without the profiles themselves; fetch one with "
            "GET /sivacor/trs/{version}. 'count' is the total, so a page "
            "says how much of the history it covers."
        )
        .pagingParams(defaultSort="_id", defaultSortDir=-1)
    )
    def list_trs_versions(self, limit, offset, sort):
        cursor = TrsVersion().find(
            {}, limit=limit, offset=offset, sort=sort, fields={"profile": False}
        )
        return {
            "count": TrsVersion().collection.count_documents({}),
            "versions": [
                {key: doc[key] for key in ("version", "sha256", "created")}
                for doc in cursor
            ],
        }

    @access.public
    @autoDescribeRoute(
        Description("One recorded version of the TRS profile.")
        .notes(
            "Versions are immutable and numbered from 1; every value "
            "sivacor.tro_profile has taken is one, and a TRO names the one it "
            "declares as sivacor:trsVersion. 'sha256' covers the profile "
            "serialized as tro-utils signs a declaration (sorted keys, "
            "two-space indent) -- the TRO's sivacor:trsProfileSha256."
        )
        .param("version", "The version number.", dataType="integer", paramType="path")
        .errorResponse("No such version.", 404)
    )
    def get_trs_version(self, version):
        doc = TrsVersion().find_version(version)
        if doc is None:
            raise RestException(f"No TRS profile version {version}.", code=404)
        return _trs_version_document(doc)

    # DATA_READ rather than the bare @access.user every other handler here uses,
    # and that is deliberate: sivacor-girderfs authenticates with a DATA_READ
    # API key exchanged for a long-lived token, so an analysis container that
    # somehow reaches the daemon's config still cannot mutate Girder. Do not
    # "tidy" this into consistency with its neighbours.
    @access.user(scope=TokenScope.DATA_READ)
    @autoDescribeRoute(
        Description("Get a complete metadata manifest for a folder subtree.")
        .notes(
            "Serves sivacor-girderfs, which mounts a Girder folder read-only "
            "into an analysis container. It needs the whole subtree up front: "
            "walking it over stock REST costs one request per node, and it "
            "needs every file's content hash without reading the file, since "
            "hashing a mounted dataset defeats the point of mounting it.\n\n"
            "The walk uses the requesting user's own permissions, so a "
            "subfolder they cannot read is simply absent -- the rest of the "
            "tree is still returned.\n\n"
            "Contract, not implementation detail: 'folders', 'items' and "
            "'files' are each sorted by 'id', and stay so between calls. The "
            "client derives inode numbers from manifest order, so an unstable "
            "order would renumber the same folder between mounts. Timestamps "
            "are RFC 3339 UTC with a 'Z' suffix; 'updated' is null on a file "
            "never modified since upload. 'root.parent' is null even when the "
            "folder has a parent in Girder -- a subtree mount must not be told "
            "about anything above it. 'sha512' is '' when Girder never recorded "
            "one (imported and link files), which means the client fetches over "
            "HTTP rather than locating the blob on disk; it is not an error. "
            "Clients must refuse a 'manifestVersion' they do not know."
        )
        .modelParam(
            "folderId",
            "The folder whose subtree to describe.",
            model=Folder,
            level=AccessType.READ,
            required=True,
            paramType="query",
        )
        .param(
            "maxNodes",
            "Refuse trees larger than this many folders, items and files.",
            required=False,
            dataType="integer",
            default=1000000,
        )
        .errorResponse("The subtree exceeds maxNodes.", 413)
    )
    def get_fs_manifest(self, folder, maxNodes):
        user = self.getCurrentUser()
        is_admin = bool(user.get("admin"))

        folders = []
        items = []
        files = []
        seen = 0

        def budget():
            nonlocal seen
            seen += 1
            if seen > maxNodes:
                # Abort during the walk, not after: the guard exists to keep a
                # pathological tree from OOM-ing the web process, which a
                # check on the finished response would not do.
                raise RestException(
                    f"This subtree has more than maxNodes ({maxNodes}) nodes. "
                    "Mount a smaller folder, or raise maxNodes.",
                    code=413,
                )

        # Iterative rather than recursive: nothing bounds Girder's folder depth,
        # and a REST handler should not be able to exhaust the Python stack.
        # Order of traversal does not matter -- every array is sorted at the end.
        budget()
        stack = [(folder, None)]
        while stack:
            current, parent_id = stack.pop()
            folders.append(
                {
                    "id": str(current["_id"]),
                    "parent": parent_id,
                    "name": current["name"],
                    "created": _iso8601(current.get("created")),
                    "updated": _iso8601(
                        current.get("updated") or current.get("created")
                    ),
                }
            )

            # childItems and childFiles take no `user`: items and files are
            # AccessControlMixin resources that inherit the containing folder's
            # ACL (girder/utility/acl_mixin.py), so a READ-permitted folder
            # settles them. Passing user= would not filter -- childItems
            # forwards **kwargs straight into the pymongo query and would
            # corrupt it. childFolders, by contrast, does filter by user, and
            # that is what keeps unreadable branches out of the manifest.
            # Never force=True here: `girder mount` walks that way and thereby
            # exposes the whole database to anyone who can read the mountpoint.
            folder_items = list(Folder().childItems(current))
            for item in folder_items:
                budget()
                items.append(
                    {
                        "id": str(item["_id"]),
                        "folder": str(current["_id"]),
                        "name": item["name"],
                        "created": _iso8601(item.get("created")),
                        "updated": _iso8601(item.get("updated") or item.get("created")),
                    }
                )

            # Files are fetched per batch of items rather than per item.
            # Item().childFiles(item) is exactly File().find({"itemId": id}),
            # so calling it in a loop costs one Mongo round trip per item: at
            # 50 000 items that measured 18.7s of a 26s response, against 0.55s
            # for the same rows fetched with $in (M1-BACKEND-CHANGES.md §7).
            # Identical query, identical access semantics -- files inherit the
            # containing folder's ACL either way -- and the response is
            # byte-for-byte the same, since every array is sorted at the end.
            #
            # Chunked rather than one query per folder so that a single
            # enormous folder cannot pull an unbounded number of file
            # documents into memory before budget() gets a chance to refuse
            # them. The items themselves are already budget-checked above, so
            # this is bounded by maxNodes regardless.
            by_item_id = {item["_id"]: item for item in folder_items}
            item_ids = list(by_item_id)
            for start in range(0, len(item_ids), _MANIFEST_FILE_BATCH):
                chunk = item_ids[start : start + _MANIFEST_FILE_BATCH]
                for file in File().find({"itemId": {"$in": chunk}}):
                    budget()
                    files.append(
                        self._manifest_file(file, by_item_id[file["itemId"]], is_admin)
                    )

            for child in list(Folder().childFolders(current, "folder", user=user)):
                budget()
                stack.append((child, str(current["_id"])))

        for array in (folders, items, files):
            array.sort(key=lambda entry: entry["id"])

        return {
            "manifestVersion": FS_MANIFEST_VERSION,
            "root": {"type": "folder", "id": str(folder["_id"])},
            "generatedAt": _iso8601(datetime.datetime.now(datetime.UTC)),
            "folders": folders,
            "items": items,
            "files": files,
        }

    @staticmethod
    def _manifest_file(file, item, is_admin):
        imported = bool(file.get("imported"))
        return {
            "id": str(file["_id"]),
            "item": str(item["_id"]),
            "name": file["name"],
            # linkUrl files may carry no size at all.
            "size": int(file.get("size") or 0),
            # Client-asserted at upload; deliberately not sniffed here.
            "mimeType": file.get("mimeType"),
            "created": _iso8601(file.get("created")),
            "updated": _iso8601(file.get("updated") or file.get("created")),
            # Set only on upload finalisation, so imported and linkUrl files
            # have none. "" means "cannot be located by hash"; never null.
            "sha512": file.get("sha512") or "",
            "imported": imported,
            # Only an imported file's `path` is an absolute host path. A normal
            # filesystem-assetstore file also has one, but it is relative to the
            # assetstore root and derivable from sha512
            # (filesystem_assetstore_adapter.py:234), so emitting it would just
            # be an absolute-looking value that is not absolute.
            "path": file["path"]
            if (is_admin and imported and "path" in file)
            else None,
            # Non-null means there is no assetstore blob at all.
            "linkUrl": file.get("linkUrl"),
        }

    @access.user(scope=SIVACOR_SCOPE)
    @filtermodel(model=Job)
    @autoDescribeRoute(
        Description("Cancel a SIVACOR submission.")
        .notes(
            "What PUT /job/:id/cancel does, for submissions only. That endpoint "
            "needs a full session, so an MCP client (whose token never carries "
            "one) could not cancel through it; this one takes the sivacor scope. "
            "The submission folder then reads 'canceling' until the worker has "
            "finished with it."
        )
        .modelParam(
            "id",
            "The ID of the submission job.",
            model=Job,
            level=AccessType.WRITE,
            includeLog=False,
        )
        .errorResponse("Not a SIVACOR submission.", 400)
    )
    def cancel_submission(self, job):
        if job["type"] != "sivacor_submission":
            raise RestException("Not a SIVACOR submission.", code=400)
        return Job().cancelJob(job)

    @access.user
    @autoDescribeRoute(
        Description("Delete a SIVACOR submission job and its associated data.")
        .modelParam(
            "id",
            "The ID of the submission job to delete.",
            model=Folder,
            level=AccessType.READ,
            required=True,
        )
        .param(
            "progress",
            "Whether to report progress during deletion.",
            required=False,
            dataType="boolean",
            default=False,
        )
    )
    def delete_submission(self, folder, progress):
        from girder.tasks import deleteFolderTask

        # ensure that user has read access to the folder, but meta confirms he was creator
        user = self.getCurrentUser()
        meta = folder.get("meta", {})
        creator_id = meta.get("creator_id")
        if not (creator_id and str(creator_id) == str(user["_id"])):
            raise AccessException(
                f"You do not have permission to delete '{folder['name']}' submission."
            )
        status = meta.get("status")
        if status == CANCELING:
            # The guard itself needed no change for the 2026-09-03 delete race
            # -- CANCELING is simply not in DELETABLE. Only the message does:
            # "only completed or failed submissions can be deleted" is baffling
            # when the user is looking at a job the UI calls cancelled.
            raise ValidationException(
                "This submission was cancelled and the machine running it is "
                "still saving the run's output. It can be deleted once that "
                "finishes, usually within a few seconds."
            )
        if status not in DELETABLE:
            raise ValidationException(
                "Only completed or failed submissions can be deleted."
            )
        root = self.submission_collection(user)
        if not root or folder["parentId"] != root["_id"]:
            raise ValidationException("Invalid submission folder.")

        # includeLog, which Job().load does *not* do by default
        # (`_computeFields` projects it away): that log is the narration, and
        # loading without it would copy an empty one onto the chain and look
        # like it had worked.
        job = Job().load(meta.get("job_id"), force=True, includeLog=True)
        # Before the job is removed, because its log is the only copy of the
        # platform's narration of this run and the chain is where it has to
        # land. Never raises: a submission the researcher asked to delete must
        # be deleted whatever the bookkeeping does -- failing here would leave
        # the folder, the job and the chain all in place, which is the one
        # outcome worse than losing a post-mortem.
        try:
            chain.redact_chain(
                meta.get("job_id"),
                creator_id=creator_id,
                narration_log=(job or {}).get("log"),
            )
        except Exception:
            logger.exception(
                "Could not redact the chain of submission %s; deleting anyway",
                meta.get("job_id"),
            )
        if job:
            Job().remove(job)
        deleteFolderTask.delay(
            str(folder["_id"]),
            progress,
            str(User().findOne({"admin": True})["_id"]),
        )
        return {"message": f"Marked submission '{folder['name']}' for deletion."}

    @staticmethod
    def submission_collection(user):
        return Collection().filter(
            Collection().findOne(
                {"name": Setting().get(PluginSettings.SUBMISSION_COLLECTION_NAME)}
            ),
            user=user,
        )


@access.public(scope=REST_LIST_JOB_TOKEN_SCOPE)
@autoDescribeRoute(
    Description("Get submission child jobs for a given job.").modelParam(
        "id",
        "The ID of the parent job.",
        model=Job,
        level=AccessType.READ,
        required=True,
    )
)
@filtermodel(model=Job)
@boundHandler
def get_submission_child_jobs(self, job):
    # The head of the chain first -- it is the one step whose job id sits at
    # args[3] rather than args[0]["job_id"] -- then the rest in creation order.
    # Both halves come out of chain.chain_query so that "this submission's
    # chain" has one definition; see girder-sivacor#129.
    query = chain.chain_query(job["_id"])
    head = Job().findOne({"type": "celery", "args.3": str(job["_id"])})
    child_jobs = [head] if head else []
    child_jobs += [
        child
        for child in Job().find(query, sort=[("created", 1)])
        if not head or child["_id"] != head["_id"]
    ]
    return child_jobs
