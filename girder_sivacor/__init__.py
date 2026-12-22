import datetime
import logging
from pathlib import Path
from urllib.parse import urlparse

from bson import ObjectId
from girder import events
from girder.api import access
from girder.api.rest import boundHandler, filtermodel, getCurrentToken
from girder.constants import AccessType, TokenScope
from girder.exceptions import ValidationException
from girder.models.file import File
from girder.models.folder import Folder
from girder.models.setting import Setting
from girder.models.user import User
from girder.plugin import GirderPlugin, getPlugin, registerPluginStaticContent
from girder.utility import mail_utils, setting_utilities
from girder.utility.model_importer import ModelImporter
from girder_jobs.constants import REST_LIST_JOB_TOKEN_SCOPE, JobStatus
from girder_jobs.models.job import Job as JobModel
from girder_mcp_auth.scopes import register_mcp_scope
from girder_oauth.providers import addProvider
from girder_oauth.settings import PluginSettings as OAuthSettings
from tro_utils.models.trs import is_conforming_capability_id, is_conforming_trs_id

from .auth.orcid import ORCID
from .chain import chain_query
from .image_tags import check_image_tags, check_url
from .notifications import (
    _createMessage,
    _sendmail,
    email_urls,
    set_submission_status,
)
from .rest import (
    SIVACOR,
    SIVACOR_SCOPE,
    get_submission_child_jobs,
)
from .settings import PluginSettings, support_email
from .tro_profile import (
    current_version,
    missing_capabilities,
    record_reset_profile,
    record_saved_profile,
    warn_if_misconfigured,
)

logger = logging.getLogger(__name__)


@setting_utilities.validator(PluginSettings.UPLOADS_FOLDER_NAME)
def _validate_uploads_folder_name(doc):
    value = doc.get("value")
    if not isinstance(value, str) or not value:
        raise ValidationException("Uploads folder name must be a non-empty string.")
    return value


@setting_utilities.validator(PluginSettings.PSEUDONYM_SALT)
def _validate_pseudonym_salt(doc):
    value = doc.get("value")
    if not isinstance(value, str) or len(value) < 32:
        raise ValidationException(
            "The pseudonym salt must be a string of at least 32 characters."
        )
    return value


@setting_utilities.validator(PluginSettings.RETENTION_DAYS)
def _validate_retention_days(doc):
    value = doc.get("value")
    if not isinstance(value, float) or value < 0.0:
        raise ValidationException("Retention days must be a non-negative number.")
    return value


@setting_utilities.validator(
    {
        PluginSettings.HEARTBEAT_TIMEOUT,
        PluginSettings.MAX_RUNTIME,
        PluginSettings.ASSIGNMENT_TIMEOUT,
    }
)
def _validate_reaper_thresholds(doc):
    value = doc.get("value")
    # Zero would fail every running submission on the next sweep, so unlike
    # the retention window these have to be strictly positive.
    if not isinstance(value, float) or value <= 0.0:
        raise ValidationException("This setting must be a positive number.")
    return value


@setting_utilities.validator(
    {
        PluginSettings.SUBMISSION_COLLECTION_NAME,
        PluginSettings.EDITORS_GROUP_NAME,
        PluginSettings.WORKER_SIZE_GROUP_NAME,
        PluginSettings.TRO_GPG_FINGERPRINT,
        PluginSettings.TRO_GPG_PASSPHRASE,
        PluginSettings.STATA_LICENSE,
    }
)
def _validate_string_settings(doc):
    value = doc.get("value")
    if not isinstance(value, str) or not value:
        raise ValidationException("This setting must be a non-empty string.")
    return value


@setting_utilities.validator(PluginSettings.MLM_LICENSE_FILE)
def _validate_mlm_license_file(doc):
    # Stripped and refused when blank here, not only by the worker: a value of
    # "   " would otherwise save cleanly and then silently run every MATLAB
    # stage against the default server. There is no "no MATLAB" value (#154).
    value = doc.get("value")
    if not isinstance(value, str) or not value.strip():
        raise ValidationException(
            "This setting must be a license server (port@host) or file path."
        )
    doc["value"] = value.strip()
    return doc["value"]


@setting_utilities.validator(PluginSettings.TRO_PROFILE)
def _validate_tro_profile(doc):
    """Check the TRS profile at write time, @id included.

    The @id is what identifies the TRS in every declaration that mentions it,
    so tro-utils (>=0.5.0) requires an absolute IRI, or a compact IRI whose
    prefix is not trov, and refuses to save a declaration carrying anything
    else. Checking here is the difference between an admin seeing the
    complaint while editing the setting and a submission failing several
    stages in, after the workers have already done the work.

    A profile stating no @id is allowed: tro-utils then derives one from the
    TRS's schema:url, falling back to a placeholder that says the TRS is
    unidentified. Deriving it is fine, silently mis-identifying it is not.
    """
    value = doc.get("value")
    if not isinstance(value, dict):
        raise ValidationException("TRO profile must be a dictionary.")
    if "@id" in value and not is_conforming_trs_id(value["@id"]):
        raise ValidationException(
            "TRO profile @id must identify the TRS the same way in every "
            "declaration, so it has to be an absolute IRI "
            "(e.g. 'https://sivacor.org/') or a compact IRI whose prefix is "
            f"not 'trov' (e.g. 'ex:trs'); got {value['@id']!r}."
        )
    # Each capability is referenced by trov:warrantedBy from every performance
    # attribute claiming it, so a relative id here ends up repeated through the
    # whole declaration -- and is what an external validator rejects.
    for capability in value.get("trov:hasCapability", []):
        if not isinstance(capability, dict) or "@type" not in capability:
            raise ValidationException(
                "Each trov:hasCapability entry must be an object with a "
                f"@type; got {capability!r}."
            )
        capability_id = capability.get("@id", capability["@type"])
        if not is_conforming_capability_id(capability_id):
            raise ValidationException(
                "A capability @id must name the capability the same way in "
                "every declaration, so it has to be a compact or absolute "
                "IRI -- usually the capability's own term, e.g. "
                f"'{capability['@type']}'; got {capability_id!r}."
            )
    # tro-utils matches a claimed attribute to a capability by @type, and
    # refuses the performance when none matches -- which would fail every
    # submission after its analysis had already run.
    if missing := missing_capabilities(value):
        raise ValidationException(
            "The TRO profile must declare every capability SIVACOR's runs "
            "claim, or every submission fails when its run is recorded; "
            f"missing {', '.join(missing)}."
        )
    return value


@setting_utilities.validator(PluginSettings.IMAGE_TAGS)
def _validate_image_tags(doc):
    check_image_tags(doc.get("value"))


@setting_utilities.validator(PluginSettings.IMAGE_TAGS_URL)
def _validate_image_tags_url(doc):
    # Assigned back, not returned: Setting.validate ignores a validator's
    # return value, so returning the stripped URL would store "   " as set.
    doc["value"] = check_url(doc.get("value"))


@setting_utilities.validator(PluginSettings.WORKER_SIZES)
def _validate_worker_sizes(doc):
    """Check the worker-size catalogue at write time.

    Load-bearing beyond hygiene. A flavour name that does not exist on the
    cloud reaches the controller's ``create_instance``, which raises, and three
    of those trip the circuit breaker and stop the *entire* fleet. A typo in
    this setting must not be able to do that, and catching it here is far
    cheaper than catching it at create time.

    **This normalises as well as validates**, which is unusual for a Girder
    validator and is why it is called out: an entry with no ``su_per_hour``
    gets one, equal to its ``vcpus``. Storing the resolved value rather than
    defaulting at every read means the stored catalogue is the whole truth, so
    an operator reading the setting sees the rate they are being billed at
    instead of an absence they have to know the meaning of. See 09-U3 in
    development_notes/09_user_usage_accounting_plan.md.
    """
    value = doc.get("value")
    if not isinstance(value, list) or not value:
        raise ValidationException("Worker sizes must be a non-empty list.")
    seen = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise ValidationException("Each worker size must be an object.")
        memory_gb = entry.get("memory_gb")
        # bool is an int in python, and True would sort and format as 1.
        if isinstance(memory_gb, bool) or not isinstance(memory_gb, int) or memory_gb <= 0:
            raise ValidationException("memory_gb must be a positive integer.")
        if memory_gb in seen:
            raise ValidationException(f"Duplicate worker size: {memory_gb}.")
        seen.add(memory_gb)
        flavor = entry.get("flavor")
        if not isinstance(flavor, str) or not flavor:
            raise ValidationException("flavor must be a non-empty string.")
        vcpus = entry.get("vcpus")
        if isinstance(vcpus, bool) or not isinstance(vcpus, int) or vcpus <= 0:
            raise ValidationException("vcpus must be a positive integer.")
        if not isinstance(entry.get("gated"), bool):
            raise ValidationException("gated must be a boolean.")
        # Absent means "the m3 rate", which is vcpus. Present means somebody
        # declared it, and it is then held to the same standard as the rest.
        # Floats are allowed where vcpus is not: a GPU flavour's rate need not
        # be a whole number, while a fractional core would be a typo.
        su_per_hour = entry.get("su_per_hour", vcpus)
        if (
            isinstance(su_per_hour, bool)
            or not isinstance(su_per_hour, (int, float))
            or su_per_hour <= 0
        ):
            raise ValidationException("su_per_hour must be a positive number.")
        entry["su_per_hour"] = su_per_hour
    # The default size is derived as the smallest non-gated entry, so a
    # catalogue that gates everything locks every non-member out of submitting
    # at all -- and the failure would look like a broken picker rather than a
    # bad setting.
    if all(entry["gated"] for entry in value):
        raise ValidationException("At least one worker size must be ungated.")
    return value


@setting_utilities.validator(PluginSettings.BANNER_ENABLED)
def _validate_banner_enabled(doc):
    value = doc.get("value")
    if not isinstance(value, bool):
        raise ValidationException("Banner enabled must be a boolean.")
    return value


@setting_utilities.validator(PluginSettings.TARGETED_ASSIGNMENT)
def _validate_targeted_assignment(doc):
    """Strict about the type, because a truthy string arms the whole path.

    This is the one setting that decides whether ``submit_job`` publishes at
    all. ``"false"`` is truthy, and getting it wrong that way stops every
    submission being dispatched while the fleet reports itself idle.
    """
    value = doc.get("value")
    if not isinstance(value, bool):
        raise ValidationException("Targeted assignment must be a boolean.")
    return value


@setting_utilities.validator(PluginSettings.VOLUMES_ENABLED)
def _validate_volumes_enabled(doc):
    """Strict about the type, for the same reason targeted assignment is.

    ``"false"`` is truthy, and getting it wrong that way turns on a feature that
    spends the Cinder quota the assetstore shares.
    """
    value = doc.get("value")
    if not isinstance(value, bool):
        raise ValidationException("Volumes enabled must be a boolean.")
    return value


@setting_utilities.validator(PluginSettings.VOLUME_TOTAL_GB)
def _validate_volume_total_gb(doc):
    """A non-negative whole number of GB, and an ``int`` specifically.

    ``bool`` is an ``int`` in Python, so it is excluded explicitly: ``True``
    would otherwise validate and reserve one gigabyte.

    Zero is allowed and is the default -- it means "enabled but unfunded", which
    refuses requests with a capacity message rather than pretending the feature
    is not there.
    """
    value = doc.get("value")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationException(
            "Volume total GB must be a non-negative whole number of gigabytes."
        )
    return value


@setting_utilities.validator(PluginSettings.MCP_SUBMITS_PER_HOUR)
def _validate_mcp_submits_per_hour(doc):
    """A positive ``int``. Zero would refuse every MCP submission with a rate
    message, when the way to turn MCP off is ``mcp_auth.enabled``."""
    value = doc.get("value")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationException(
            "MCP submits per hour must be a positive whole number."
        )
    return value


@setting_utilities.validator(PluginSettings.DOCS_URL)
def _validate_docs_url(doc):
    """An http(s) URL with a host. Never blank: every email links to it."""
    value = doc.get("value")
    value = value.strip() if isinstance(value, str) else ""
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValidationException("Docs URL must be an http(s) URL with a host.")
    doc["value"] = value
    return value


@setting_utilities.validator(PluginSettings.SUPPORT_EMAIL)
def _validate_support_email(doc):
    value = doc.get("value")
    if not isinstance(value, str) or not mail_utils.validateEmailAddress(value):
        raise ValidationException("Support email must be a valid email address.")
    return value


@setting_utilities.validator(PluginSettings.BANNER_MESSAGE)
def _validate_banner_message(doc):
    value = doc.get("value")
    if not isinstance(value, str):
        raise ValidationException("Banner message must be a string.")
    return value


@setting_utilities.validator({"oauth.orcid_client_id", "oauth.orcid_client_secret"})
def validateOrcidSettings(doc):
    pass


@setting_utilities.default({"oauth.orcid_client_id", "oauth.orcid_client_secret"})
def defaultOrcidSettings():
    return ""


def create_uploads_folder(event: events.Event) -> None:
    user = event.info
    folderModel = ModelImporter.model("folder")
    uploads_folder_name = Setting().get(PluginSettings.UPLOADS_FOLDER_NAME)
    uploads_folder = folderModel.findOne(
        {
            "parentId": user["_id"],
            "parentCollection": "user",
            "name": uploads_folder_name,
        }
    )
    if not uploads_folder:
        uploads_folder = folderModel.createFolder(
            parent=user,
            name=uploads_folder_name,
            parentType="user",
            public=False,
            creator=user,
        )
    folderModel.setUserAccess(uploads_folder, user, level=AccessType.ADMIN, save=True)


def send_approval_email(event: events.Event) -> None:
    user = event.info["user"]
    context = {
        "user": user,
        **email_urls(),
        "support_email": support_email(),
        "current_year": datetime.datetime.now().year,
    }
    text_content = (
        f"Hello Admin,\n\n"
        "Someone has registered a new account that needs admin approval.\n"
        f"Login: {user['login']}\n"
        f"Email: {user['email']}\n"
        f"Name: {user['firstName']} {user['lastName']}"
    )
    rendered_html = mail_utils.renderTemplate("account_approval.mako", context)
    to = [u["email"] for u in User().getAdmins()]
    msg, recipients = _createMessage(
        "Account pending approval", text_content, rendered_html, to, None
    )
    events.trigger("_sendmail", info={"message": msg, "recipients": recipients})
    event.preventDefault()


def send_approved_email(event: events.Event) -> None:
    user = event.info["user"]
    context = {
        "user": user,
        **email_urls(),
        "support_email": support_email(),
        "current_year": datetime.datetime.now().year,
    }
    text_content = (
        f"Hello {user['firstName']} {user['lastName']},\n\n"
        "Your account has been approved. You may now login."
    )
    rendered_html = mail_utils.renderTemplate("account_approved.mako", context)
    to = [user["email"]]
    msg, recipients = _createMessage(
        "SIVACOR account approved", text_content, rendered_html, to, None
    )
    events.trigger("_sendmail", info={"message": msg, "recipients": recipients})
    event.preventDefault()


@access.public(scope=TokenScope.DATA_READ)
@filtermodel(model=Folder)
@boundHandler
def search_with_job_id(self, event):
    params = event.info["params"]
    jobId = params.get("jobId")
    if jobId:
        parentType = params.get("parentType")
        parentId = params.get("parentId")
        if not parentType or not parentId:
            raise ValidationException(
                "Both parentType and parentId must be provided when filtering by jobId."
            )
        query = {
            "parentCollection": parentType,
            "parentId": ObjectId(parentId),
            "meta.job_id": jobId,
        }
        user = self.getCurrentUser()
        folders = [
            Folder().filter(obj, user)
            for obj in Folder().findWithPermissions(
                query,
                sort=[("created", -1)],
                user=self.getCurrentUser(),
                level=AccessType.READ,
                limit=1,
                offset=0,
            )
        ]
        event.preventDefault().addResponse(folders)


@access.public
@boundHandler
def add_public_settings(self, event):
    """Expose selected SIVACOR settings to unauthenticated clients.

    Bound to ``rest.get.system/public_settings.after`` so that the frontend can
    read them (e.g. the maintenance banner) without authenticating.
    """
    settings = event.info["returnVal"]
    public_settings = [
        PluginSettings.BANNER_ENABLED,
        PluginSettings.BANNER_MESSAGE,
        PluginSettings.UPLOADS_FOLDER_NAME,
        # So a client finds submission folders under the collection the server
        # uses, instead of assuming the default name. Folder access is still
        # Girder's to check; the name grants nothing.
        PluginSettings.SUBMISSION_COLLECTION_NAME,
        PluginSettings.SUPPORT_EMAIL,
        PluginSettings.DOCS_URL,
        # Read-only here, like every key in this list: the UI uses it to tell
        # whether a queued submission is waiting for the fleet to assign it.
        PluginSettings.TARGETED_ASSIGNMENT,
    ]
    settings.update({key: Setting().get(key) for key in public_settings})


def cancel_jobs(event):
    job = event.info
    if job["type"] != "sivacor_submission":
        return

    q = dict(
        chain_query(job["_id"]),
        status={
            "$in": [
                JobStatus.INACTIVE,
                JobStatus.QUEUED,
                JobStatus.RUNNING,
            ]
        },
    )
    for child_job in JobModel().find(q):
        JobModel().cancelJob(child_job)


def register_mcp_scopes(info):
    """Offer SIVACOR to MCP clients (12-D8 of
    development_notes/12_mcp_server_plan.md).

    One scope, implying the core ones its tools need, so the consent page names
    one thing a researcher recognises rather than four Girder internals -- which
    is why its description says what the implied scopes open, too. Not split
    into read and submit: nobody connects only to look, and a split would put a
    second consent screen in the middle of every first submission.

    The implied core.data.write is not confined to Uploads: Girder's POST
    /folder and POST /folder/:id/copy take ``public`` under that scope alone,
    so a holder can create a public folder and put a package in it. The
    description says so rather than promise a boundary Girder does not draw.
    """
    getPlugin("mcp_auth").load(info)
    register_mcp_scope(
        REST_LIST_JOB_TOKEN_SCOPE,
        "Read your jobs",
        "See your jobs, their progress and their logs.",
    )
    register_mcp_scope(
        SIVACOR_SCOPE,
        "Run SIVACOR submissions",
        "Upload replication packages, submit them to run in your name, watch "
        "and cancel them, and download their results. This includes creating "
        "and changing files and folders anywhere in your account that you can "
        "write to, and those folders may be made public. Cannot delete a "
        "submission or set secrets.",
        implies=(TokenScope.DATA_WRITE, REST_LIST_JOB_TOKEN_SCOPE),
    )


#: Every route returning job documents that an MCP token can reach: the ones
#: its tools call (12 plan, "Tools") and core's other jobs.rest.list_job routes.
MCP_JOB_ROUTES = (
    "get.job",
    "get.job/all",
    "get.job/:id",
    "get.job/:id/children",
    "post.sivacor/submit_job",
    "put.sivacor/job/:id/cancel",
)


def strip_job_tokens_for_mcp(event):
    """Drop ``jobInfoSpec`` from job documents returned to an MCP token.

    girder_plugin_worker stores a live Girder-Token there (a 7-day
    ``jobs.job_<id>`` token, enough to PUT /job/:id and so rewrite the job's log
    or status), and girder_jobs exposes it at READ. What an MCP client reads
    lands in its LLM provider's transcript (12-D5), so it must not carry one.

    Only for MCP tokens, not hidden outright: girder_worker publishes every
    chain step after the head through POST /job and takes the new step's
    jobInfoSpec from the response (``nongirder_context.create_task_job``).
    """
    if "mcp" not in (getCurrentToken() or {}):
        return
    val = event.info["returnVal"]
    for job in val if isinstance(val, list) else [val]:
        if isinstance(job, dict):
            job.pop("jobInfoSpec", None)


class SIVACORPlugin(GirderPlugin):
    DISPLAY_NAME = "SIVACOR"

    def load(self, info):
        from girder.api.v1.folder import Folder as FolderResource

        events.unbind("_sendmail", "core.email")
        events.bind("_sendmail", "sivacor", _sendmail)
        events.bind("email.approval", "sivacor", send_approval_email)
        events.bind("email.approved", "sivacor", send_approved_email)
        events.bind("model.user.save.created", "sivacor", create_uploads_folder)
        events.bind("rest.get.folder.before", "sivacor", search_with_job_id)
        events.bind(
            "rest.get.system/public_settings.after", "sivacor", add_public_settings
        )
        ModelImporter.model("user").exposeFields(
            level=AccessType.READ, fields=("lastJobId", "lastProjectId")
        )
        # sivacor-girderfs mounts a Girder folder read-only into an analysis
        # container and needs each blob's content hash *as metadata* -- hashing
        # a mounted dataset by reading it defeats the point of not copying it.
        # Girder computes sha512 at upload but exposes it at no access level
        # (girder/models/file.py:37-41), so widen that here.
        #
        # The split: sha512 is a hash of data the caller can already download in
        # full, and 'imported' is a boolean selecting which storage layout
        # applies -- neither is sensitive. 'path' is an absolute host path for
        # imported files, i.e. infrastructure layout, so site admins only.
        #
        # exposeFields is global to this Girder instance: every File response
        # site-wide grows these fields, including the ones aea-sivacor consumes.
        # That is accepted, but it is a site-wide change made from a plugin.
        File().exposeFields(level=AccessType.READ, fields=("sha512", "imported"))
        File().exposeFields(level=AccessType.SITE_ADMIN, fields=("path",))

        getPlugin("oauth").load(info)
        OAuthSettings.ORCID_CLIENT_ID = "oauth.orcid_client_id"
        OAuthSettings.ORCID_CLIENT_SECRET = "oauth.orcid_client_secret"
        addProvider(ORCID)
        User().exposeFields(level=AccessType.ADMIN, fields=("oauth"))

        info["apiRoot"].sivacor = SIVACOR()
        getPlugin("jobs").load(info)
        register_mcp_scopes(info)
        for route in MCP_JOB_ROUTES:
            events.bind(f"rest.{route}.after", "sivacor", strip_job_tokens_for_mcp)
        events.bind("jobs.cancel", "sivacor", cancel_jobs)
        # Workers report progress over REST, so this fires here rather than in
        # the worker process as it used to.
        events.bind("jobs.job.update.after", "sivacor", set_submission_status)
        info["apiRoot"].job.route("GET", (":id", "children"), get_submission_child_jobs)

        FolderResource.find.description.param(
            "jobId",
            (
                "Optional job ID to filter folders by those associated with "
                "the given job."
            ),
            required=False,
            dataType="string",
        )
        template_dir = (Path(__file__).parent / "mail_templates").as_posix()
        logger.warning(f"Adding {template_dir} as template directory")
        mail_utils.addTemplateDirectory(template_dir)
        warn_if_misconfigured()
        events.bind("model.setting.save.after", "sivacor.trs", record_saved_profile)
        events.bind("model.setting.remove", "sivacor.trs", record_reset_profile)
        # Recorded at load too, so a deployment that never stored the setting
        # still has its profile as a version before the first submission.
        current_version()
        registerPluginStaticContent(
            plugin="sivacor",
            css=["/style.css"],
            js=["/girder-plugin-sivacor.umd.cjs"],
            staticDir=Path(__file__).parent / "web_client" / "dist",
            tree=info["serverRoot"],
        )
