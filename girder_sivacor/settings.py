from girder.settings import SettingDefault
from tro_utils import TROAttributeType, TRPAttribute
from tro_utils import TROVCapability as Caps

#: The performance attributes ``execute_workflow`` claims for every stage it
#: runs, and those it claims when the stage field naming them is true.
#: tro-utils refuses to record a performance attribute whose capability the TRS
#: profile does not declare.
ALWAYS_CLAIMED = (
    TRPAttribute.ENV_ISOLATION,
    TRPAttribute.NON_INTERACTIVE,
    TRPAttribute.MACHINE_ENFORCEMENT,
)
#: A stage run without a network cannot fetch anything, so everything it used was
#: on the TRS before it started: both claims rest on the same container setting.
CLAIMED_ON_REQUEST = {
    "network_isolation": (TRPAttribute.NET_ISOLATION, TRPAttribute.REQUIRE_LOCAL_DATA)
}

#: The TRO attributes the sign step may claim, from the pruning step's two
#: arrangements, whenever pruning removed an input or an output. Their
#: capabilities are required because pruning runs on every submission.
PRUNING_CLAIMS = (TROAttributeType.EXCLUDE_INPUT, TROAttributeType.EXCLUDE_OUTPUT)

#: The pipeline steps a ``sivacor.tro_profile`` must declare an operating
#: procedure for, each marked with ``sivacor:role``. A performance names its
#: procedure by ``@id``, but the pipeline finds it by role, so a deployment can
#: identify its procedures by any URL it controls
#: (``development_notes/13_trov_0_2_plan.md``, 13-D3).
PROCEDURE_ROLE_KEY = "sivacor:role"
CONTAINER_RUN = "container-run"
WORKSPACE_PRUNING = "workspace-pruning"
PROCEDURE_ROLES = (CONTAINER_RUN, WORKSPACE_PRUNING)

#: Capabilities a ``sivacor.tro_profile`` must declare. A profile without one
#: of them saves fine and then fails every submission at its first performance
#: step -- after the analysis has run -- so the validator refuses it instead.
#:
#: Only what every run claims. Requiring the on-request ones too would force a
#: deployment that cannot isolate the network to declare that it can, in every
#: TRO it signs; ``submit_job`` refuses a stage asking for an undeclared one
#: instead.
REQUIRED_CAPABILITIES = tuple(
    Caps.translate(attr) for attr in ALWAYS_CLAIMED + PRUNING_CLAIMS
)

#: Where SIVACOR's own capabilities and procedures are identified, and the page
#: each identifier redirects to (``sivacor.org/scripts/make_trs_pages.py``).
TRS_IDS = "https://sivacor.org/trs"
TRS_DOCS = "https://docs.sivacor.org/docs/system/"


def _capability(capability, slug):
    return {"@id": f"{TRS_IDS}/capability/{slug}", "@type": capability.value}


class PluginSettings:
    UPLOADS_FOLDER_NAME = "sivacor.uploads_folder_name"
    SUBMISSION_COLLECTION_NAME = "sivacor.submission_collection_name"
    EDITORS_GROUP_NAME = "sivacor.editors_group_name"
    IMAGE_TAGS = "sivacor.image_tags"
    #: Where ``GET /sivacor/image_tags`` refreshes the allow-list from, every 4
    #: hours (issue #151): a YAML mapping of image name to allowed tags, such as
    #: ``allowed_repos.yaml`` in SIVACOR/sivacor-repo-choice. Point it at a
    #: pinned commit rather than a branch to keep a merge there from reaching
    #: the deployment without a deploy.
    #:
    #: **Unset by default**, and unset means "never fetch": :attr:`IMAGE_TAGS`
    #: is the list, as is. A deployment's allow-list is then whatever its
    #: operator configured, not whatever someone else's repository says.
    #: Otherwise :attr:`IMAGE_TAGS` is only the fallback for a failed fetch.
    #: Both are editable on the plugin's config page.
    IMAGE_TAGS_URL = "sivacor.image_tags_url"
    TRO_GPG_FINGERPRINT = "sivacor.tro_gpg_fingerprint"
    TRO_GPG_PASSPHRASE = "sivacor.tro_gpg_passphrase"
    TRO_PROFILE = "sivacor.tro_profile"
    RETENTION_DAYS = "sivacor.retention_days"  # in days
    BANNER_ENABLED = "sivacor.banner_enabled"
    BANNER_MESSAGE = "sivacor.banner_message"
    HEARTBEAT_TIMEOUT = "sivacor.heartbeat_timeout"  # in minutes
    MAX_RUNTIME = "sivacor.max_runtime"  # in hours
    #: How long a submission may wait for the controller to give it a worker
    #: before it is failed. In minutes.
    #:
    #: Only meaningful under TARGETED_ASSIGNMENT, where a submission is RUNNING
    #: but genuinely idle until an instance is picked for it -- so neither the
    #: heartbeat nor the runtime rule applies, and without a bound of its own a
    #: submission an assigner never reaches would sit forever, holding the
    #: one-submission-per-user gate shut.
    ASSIGNMENT_TIMEOUT = "sivacor.assignment_timeout"  # in minutes
    #: The catalogue of worker sizes a submission may ask for.
    #:
    #: One object per rung: ``memory_gb`` (the advertised RAM figure, which is
    #: also the value that travels on the wire and in an exported workflow),
    #: ``flavor`` (the OpenStack name, server-side only -- nothing
    #: provider-specific may become visible to a researcher), ``vcpus``,
    #: ``gated`` and ``su_per_hour``.
    #:
    #: A Girder setting rather than a file or a fetched YAML because two
    #: processes need it and they share no other config channel: this plugin
    #: validates submissions against it, and the fleet controller reads it out
    #: of Mongo to know which flavour to boot. See P0.3 in
    #: development_notes/03_worker_sizing_plan.md.
    #:
    #: ``vcpus`` is duplicated here deliberately. This plugin holds no
    #: OpenStack credential, so it cannot ask Nova for a flavour's shape, yet
    #: it has to render "16 cores" in the picker. The controller -- the one
    #: process that *does* have credentials -- is what checks the duplicate
    #: against Nova at startup. Root disk is not stored because it is flat at
    #: 60 GB across the ladder, and usable memory is not stored because it is
    #: an approximation that must not be frozen into config.
    #:
    #: ``su_per_hour`` is the allocation's cost rate for this rung, and is
    #: **declared rather than derived** even though it currently equals
    #: ``vcpus`` on every rung we run. That equality is a property of the
    #: Jetstream2 ``m3`` family alone: ``r3`` bills 2 SU per vCPU-hour and GPU
    #: flavours are flat rates, so a derived figure would be silently wrong the
    #: first day a rung outside ``m3`` is added -- and per 09-U4 in
    #: development_notes/09_user_usage_accounting_plan.md there is no backfill,
    #: so every hour recorded against a wrong rate is an hour nobody can
    #: repair. The validator fills it from ``vcpus`` when a catalogue is
    #: written without it, which is correct for today's ladder and keeps the
    #: field from being a flag day; see 09-U3.
    WORKER_SIZES = "sivacor.worker_sizes"

    #: The Girder group whose members may select a ``gated`` worker size.
    #:
    #: S5 guard 2: the expensive rungs stay behind the FAQ's existing "please
    #: contact us" path rather than becoming a self-service button on the most
    #: expensive resource in the allocation. A group, alongside the
    #: ``sivacor.editors_group_name`` idiom, so granting access is an operator
    #: action in the Girder UI and not a code change.
    #:
    #: A missing group refuses every gated rung, which is the safe direction --
    #: but it is also indistinguishable from "you are not a member" to the
    #: researcher, so ``may_select_gated_sizes`` logs when the group named here
    #: does not exist. Site admins bypass the gate: they can add themselves to
    #: the group anyway, so refusing them buys nothing and costs the operator
    #: the ability to exercise a gated rung while testing it.
    WORKER_SIZE_GROUP_NAME = "sivacor.worker_size_group_name"

    #: Whether a submission is handed to a worker the fleet controller picked
    #: for it, instead of being published to the shared dispatch queue.
    #:
    #: A Girder setting, and specifically *one* setting, because two processes
    #: have to agree about it: this plugin decides whether ``submit_job``
    #: publishes, and the controller decides whether it assigns. If Girder
    #: publishes while the controller also assigns, two workers end up on one
    #: workspace; if neither does, nothing runs at all and the fleet looks like
    #: a healthy idle system. Two environment variables in two services can
    #: disagree about that; one setting cannot. See P2 in
    #: development_notes/03_worker_sizing_plan.md.
    #:
    #: A submission already in flight is never picked up by the other path:
    #: each one records which way it was routed in ``meta.awaiting_assignment``,
    #: and the controller assigns only what is marked there.
    #:
    #: **Disarming is only safe while something still consumes the shared queue.**
    #: Once a deployment sets ``SIVACOR_WORKER_QUEUES=private`` (P2 rollout step 4)
    #: its workers no longer subscribe to ``sivacor``, so turning this off makes
    #: ``submit_job`` publish to a queue with no consumer. Those submissions are
    #: marked ``awaiting_assignment: False``, so they miss the longer
    #: ``REAPED_NO_WORKER`` bound and are failed at ``sivacor.heartbeat_timeout``
    #: as ``REAPED_NO_HEARTBEAT`` -- telling the researcher their worker was lost
    #: when none was ever requested. Check what the fleet's workers subscribe to
    #: before flipping this off, not just what is in flight.
    TARGETED_ASSIGNMENT = "sivacor.targeted_assignment"

    #: Whether a submission may ask for a Cinder scratch volume at all.
    #:
    #: **Off, and it is the master switch.** A submission that asks for
    #: ``resources.disk_gb`` on a deployment with this false is refused at
    #: submit time; a submission that does not ask is unaffected either way, and
    #: takes a code path with no volume in it. See V1/V8 in
    #: development_notes/05_cinder_volumes_plan.md.
    #:
    #: Separate from :attr:`VOLUME_TOTAL_GB` on purpose, even though a zero
    #: reservation would also refuse everything: "the operator has not turned
    #: this on" and "the operator has turned it on and budgeted nothing" are
    #: different states, and only the first should read as *not offered*.
    VOLUMES_ENABLED = "sivacor.volumes_enabled"

    #: GB of the OpenStack Cinder quota this deployment may spend on scratch
    #: volumes, as a deliberate reservation rather than a derived figure.
    #:
    #: **Configure it well below the real quota, and know what shares it.** Read
    #: live 2026-08-21: the project has 10 volumes / 2000 GB, of which two
    #: volumes and 1000 GB are the two deployments' own data volumes --
    #: production's 800 GB one holds the filesystem assetstore. So the whole
    #: feature has 8 volumes and 1000 GB, and those gigabytes are the same ones
    #: production would need to grow its assetstore. Deriving this from the quota
    #: would guarantee a collision with that.
    #:
    #: In C1 this bounds a *single* request, because nothing here can see the
    #: fleet. Fleet-wide accounting against it is C3, in the controller, where
    #: the live volume list is.
    VOLUME_TOTAL_GB = "sivacor.volume_total_gb"

    #: Contents of ``stata.lic``, served to workers that run a Stata image.
    #:
    #: Ephemeral workers are stock VMs with no license on disk (D7: nothing
    #: provider-specific, so no baked image and no cloud secret manager), and
    #: cloud-init has no Girder credential -- the admin-scoped token only
    #: arrives with the task. So the license is fetched at run time, by the one
    #: step that needs it, using the token already in hand. Deliberately NOT in
    #: user-data: that would persist a vendor license in Nova's DB and put it on
    #: every worker rather than only the ones running Stata.
    STATA_LICENSE = "sivacor.stata_license"

    #: ``MLM_LICENSE_FILE`` given to MATLAB (dynare) containers, e.g.
    #: ``27007@license.example.org``. A setting rather than a worker env var
    #: for the same reason as :attr:`STATA_LICENSE`: fleet workers boot from
    #: one cloud-init template shared by every deployment on the host, and a
    #: setting reaches them with no template change (issue #154). It cannot
    #: be blank: a deployment without MATLAB simply leaves the default. The
    #: value is masked in the run arguments the signed TRO records.
    MLM_LICENSE_FILE = "sivacor.mlm_license_file"

    #: HMAC key for the pseudonyms a redacted chain job carries.
    #:
    #: Generated on first use and never rotated, because rotating it would
    #: split every cohort in two: the whole value of a pseudonym here is that
    #: "the same account appears in two incidents" survives the identifier
    #: being dropped (see :mod:`girder_sivacor.chain`).
    #:
    #: **Deleting it is the kill switch.** Without the key no pseudonym can be
    #: tied to a user or to another pseudonym, which is the property that makes
    #: keeping them defensible in the first place. Never log or export it, and
    #: note that it is a secret in the same class as
    #: :attr:`TRO_GPG_PASSPHRASE` rather than a tunable.
    PSEUDONYM_SALT = "sivacor.pseudonym_salt"

    #: Where researcher-facing messages and mail send people for help.
    #:
    #: Its own setting rather than ``core.contact_email_address``, which looks
    #: like the same thing and is not: deploy-sivacor sets that one from
    #: ``GIRDER_ADMIN_EMAIL``, which is also the mail *sender*, and on
    #: SIVACOR's deployments that is not the support mailbox. It is also pinned
    #: by a ``GIRDER_SETTING_*`` override there, so it cannot be changed through
    #: the API. Public, so the web UI reads the same address (issue #152).
    SUPPORT_EMAIL = "sivacor.support_email"

    #: Root of the end-user documentation site, linked from every email and
    #: read by the web UI through ``/system/public_settings``.
    #:
    #: A setting rather than derived from ``DOMAIN`` like the other email URLs:
    #: there is one docs site, and a test deployment has none of its own, so
    #: ``docs.{domain}`` would be a dead link everywhere but production. A
    #: third party standing up the stack points it at their own docs instead.
    DOCS_URL = "sivacor.docs_url"


#: The default for :attr:`PluginSettings.SUPPORT_EMAIL`, and the fallback a
#: worker uses for a chain published by a server that predates the setting.
DEFAULT_SUPPORT_EMAIL = "support@sivacor.org"

#: The default for :attr:`PluginSettings.DOCS_URL`.
DEFAULT_DOCS_URL = "https://docs.sivacor.org"


#: The default for :attr:`PluginSettings.MLM_LICENSE_FILE`, and the fallback a
#: worker uses when the server returns nothing for it -- the license server
#: every MATLAB container was hardwired to before the setting existed.
DEFAULT_MLM_LICENSE_FILE = "27007@rtlicense1.uits.indiana.edu"


def support_email() -> str:
    """The configured support address. Server-side only: it reads Mongo."""
    from girder.models.setting import Setting

    return Setting().get(PluginSettings.SUPPORT_EMAIL)


SettingDefault.defaults.update(
    {
        PluginSettings.UPLOADS_FOLDER_NAME: "Uploads",
        PluginSettings.SUBMISSION_COLLECTION_NAME: "Submissions",
        PluginSettings.EDITORS_GROUP_NAME: "Editors",
        # Named for what membership buys rather than for a rung, so the set of
        # gated sizes can move (it already has: 125 joined 250 on 2026-08-20)
        # without the group's name becoming a lie.
        PluginSettings.WORKER_SIZE_GROUP_NAME: "Large Workers",
        PluginSettings.RETENTION_DAYS: 7,
        PluginSettings.BANNER_ENABLED: False,
        PluginSettings.BANNER_MESSAGE: "",
        PluginSettings.SUPPORT_EMAIL: DEFAULT_SUPPORT_EMAIL,
        PluginSettings.DOCS_URL: DEFAULT_DOCS_URL,
        # Generous relative to the one-minute heartbeat: only the container run
        # ticks it, so the quiet stretches are whole pipeline steps -- zipping
        # and uploading a multi-gigabyte package chief among them. Better to
        # notice a dead worker late than to fail a live submission.
        PluginSettings.HEARTBEAT_TIMEOUT: 30.0,
        PluginSettings.MAX_RUNTIME: 24.0,
        # An hour: long enough to cover a full fleet working through a queue at
        # ~2 min a boot, short enough that a broken assigner tells the
        # researcher something within one sitting rather than at the 30-minute
        # heartbeat timeout, which would name the wrong cause.
        PluginSettings.ASSIGNMENT_TIMEOUT: 60.0,
        # Empty by default: a deployment with no Stata license set simply cannot
        # run Stata images, and says so at container-create time.
        PluginSettings.STATA_LICENSE: "",
        PluginSettings.MLM_LICENSE_FILE: DEFAULT_MLM_LICENSE_FILE,
        # Off: the shared dispatch queue is still how a submission reaches a
        # worker. Turn it on only against a controller that assigns -- an older
        # one ignores the setting, so nothing would ever be published.
        PluginSettings.TARGETED_ASSIGNMENT: False,
        # Off, and 0 GB budgeted. Both, so that turning the feature on is one
        # deliberate act and *funding* it is a second one -- an operator who
        # flips the switch and stops there refuses every request with a capacity
        # message rather than silently spending the assetstore's quota.
        PluginSettings.VOLUMES_ENABLED: False,
        PluginSettings.VOLUME_TOTAL_GB: 0,
        # ONE entry, matching what production runs today (SIVACOR_OS_FLAVOR is
        # m3.large). A single rung means no submission can ask for anything
        # different, so recording the size and, later, assigning on it are both
        # exercised before any user can choose. Rungs are added once the
        # controller can boot a heterogeneous fleet.
        PluginSettings.WORKER_SIZES: [
            {
                "memory_gb": 60,
                "flavor": "m3.large",
                "vcpus": 16,
                "gated": False,
                "su_per_hour": 16,
            },
        ],
        PluginSettings.IMAGE_TAGS_URL: "",
        PluginSettings.IMAGE_TAGS: {
            "sscng/stata15": ["latest", "2023-01-27"],
            "sscng/stata16": ["latest", "2023-06-13", "2022-10-14"],
            "sscng/stata17": ["latest", "2024-05-21", "2024-02-13"],
            "sscng/stata18-mp": ["2025-11-12", "2025-08-12", "2025-02-26"],
            "sscng/stata18_5-mp": ["2025-02-26", "2024-12-18", "2024-10-16"],
            "sscng/stata19_5-mp": ["2025-11-12", "2025-08-14", "2025-08-13"],
            "rocker/geospatial": [
                "4.5.2",
                "4.5.1",
                "4.5.0",
                "4.4.3",
                "4.4.2",
                "4.4.1",
                "4.4.0",
                "4.3.3",
                "4.3.2",
                "4.3.1",
                "4.3.0",
                "4.2.3",
                "4.2.2",
                "4.2.1",
                "4.2.0",
            ],
            "rocker/r-ver": [
                "4.5.2",
                "4.5.1",
                "4.5.0",
                "4.4.3",
                "4.4.2",
                "4.4.1",
                "4.4.0",
                "4.3.3",
                "4.3.2",
                "4.3.1",
                "4.3.0",
                "4.2.3",
                "4.2.2",
                "4.2.1",
                "4.2.0",
            ],
            "rocker/tidyverse": [
                "4.5.2",
                "4.5.1",
                "4.5.0",
                "4.4.3",
                "4.4.2",
                "4.4.1",
                "4.4.0",
                "4.3.3",
                "4.3.2",
                "4.3.1",
                "4.3.0",
                "4.2.3",
                "4.2.2",
                "4.2.1",
                "4.2.0",
            ],
            "rocker/verse": [
                "4.5.2",
                "4.5.1",
                "4.5.0",
                "4.4.3",
                "4.4.2",
                "4.4.1",
                "4.4.0",
                "4.3.3",
                "4.3.2",
                "4.3.1",
                "4.3.0",
                "4.2.3",
                "4.2.2",
                "4.2.1",
                "4.2.0",
            ],
        },
        PluginSettings.TRO_GPG_FINGERPRINT: "fingerprint",
        PluginSettings.TRO_GPG_PASSPHRASE: "passphrase",
        PluginSettings.TRO_PROFILE: {
            # Identifies the TRS, so it must be an absolute IRI (or a compact
            # IRI whose prefix is not trov) and must be the same in every
            # declaration mentioning this TRS. tro-utils >=0.5.1 would derive
            # the same string from schema:url below, but stating it keeps the
            # identifier ours rather than a side effect of that fallback.
            "@id": "https://sivacor.org/",
            "rdfs:comment": "SIVACOR TRO profile",
            # A capability belongs to the TRS rather than to one declaration,
            # so trov:warrantedBy names it by the same full URL everywhere.
            # tro-utils >=0.8 refuses a TROV term here: the term names the
            # vocabulary's class, not this TRS's capability. Each id answers
            # 303 with the docs section describing how SIVACOR enforces it, and
            # is permanent once a signed TRO cites it -- never change one.
            "trov:hasCapability": [
                _capability(Caps.ENV_ISOLATION, "environment-isolation"),
                _capability(Caps.NET_ISOLATION, "internet-isolation"),
                _capability(Caps.NON_INTERACTIVE, "non-interactive-execution"),
                _capability(Caps.MACHINE_ENFORCEMENT, "technical-enforcement"),
                _capability(Caps.REQUIRE_LOCAL_DATA, "local-input-data"),
                _capability(Caps.EXCLUDE_INPUT, "input-exclusion"),
                _capability(Caps.EXCLUDE_OUTPUT, "output-exclusion"),
            ],
            "trov:hasOperatingProcedure": [
                {
                    "@id": f"{TRS_IDS}/procedure/{CONTAINER_RUN}",
                    "@type": "trov:OperatingProcedure",
                    PROCEDURE_ROLE_KEY: CONTAINER_RUN,
                    "rdfs:label": "Container execution",
                    "rdfs:comment": (
                        "Runs one step of the researcher's workflow: the chosen "
                        "main file, in a container from the chosen image."
                    ),
                    "rdfs:seeAlso": {
                        "@id": f"{TRS_DOCS}#trs-procedure-{CONTAINER_RUN}"
                    },
                },
                {
                    "@id": f"{TRS_IDS}/procedure/{WORKSPACE_PRUNING}",
                    "@type": "trov:OperatingProcedure",
                    PROCEDURE_ROLE_KEY: WORKSPACE_PRUNING,
                    "rdfs:label": "Artifact filtering",
                    # States pruning as a declared behaviour of the system
                    # (issue #177). Deliberately names no patterns: the
                    # defaults change between releases, and the arrangements
                    # either side of the pruning performance already record
                    # exactly what was removed.
                    "rdfs:comment": (
                        "Every run ends with a workspace pruning step that "
                        "deletes the files matching SIVACOR's default exclusion "
                        "patterns and the patterns in the replication package's "
                        "own .sivacorignore file, if it has one."
                    ),
                    "rdfs:seeAlso": {
                        "@id": f"{TRS_DOCS}#trs-procedure-{WORKSPACE_PRUNING}"
                    },
                },
            ],
            # The TRS is a schema:Organization, so schema.org properties
            # describe it. trov:owner/description/contact/url/name, used here
            # previously, are not terms the TROV vocabulary defines.
            "schema:name": "sivacor",
            "schema:description": "SIVACOR AEA Infrastructure.",
            "schema:url": "https://sivacor.org/",
            "schema:email": "admin@sivacor.org",
            "schema:owner": {
                "@type": "schema:Organization",
                "schema:name": "SIVACOR Team",
            },
        },
    }
)
