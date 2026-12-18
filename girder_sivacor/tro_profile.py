"""Who this deployment says it is in every TRO it signs (issue #153).

``sivacor.tro_profile`` defaults to SIVACOR's own profile. A deployment that
never sets it signs TROs, with its own GPG key, that name SIVACOR as the
Trusted Research System -- a misstatement of who certified the run, made in an
artifact designed to be relied on later. So the profile is editable on the
plugin's config page, and a deployment whose profile names SIVACOR is told so,
there and in the log at startup.

"Names SIVACOR" is read from what lands in the declaration -- the identifier's
host -- rather than by comparing against today's default. Copies of older
defaults are stored on real deployments (production's own among them), and
they are the ones most likely to be signing as SIVACOR unnoticed.

Every value the setting takes is also recorded as an immutable, numbered
version (:mod:`girder_sivacor.models.trs_version`), and a submission is pinned
to the version current when it was submitted, so the profile a TRO declares is
one that can be looked up later.
"""

import logging
import os
from urllib.parse import urlparse

from girder.models.setting import Setting
from girder.settings import SettingKey
from tro_utils import TROVCapability
from tro_utils.models.trs import TrustedResearchSystem

from .models.trs_version import TrsVersion
from .settings import (
    CLAIMED_ON_REQUEST,
    PROCEDURE_ROLE_KEY,
    PROCEDURE_ROLES,
    REQUIRED_CAPABILITIES,
    PluginSettings,
)

logger = logging.getLogger(__name__)

#: The deployment the built-in profile describes.
BUILTIN_DOMAIN = "sivacor.org"

#: Where a profile identifies its TRS, in the order tro-utils prefers them.
#: ``trov:url`` is the pre-schema.org spelling, still in older stored copies.
_IDENTIFYING_KEYS = ("@id", "schema:url", "trov:url")


def _host(iri):
    if not isinstance(iri, str):
        return None
    return urlparse(iri).hostname


def _on_sivacor(host):
    return bool(host) and (host == BUILTIN_DOMAIN or host.endswith("." + BUILTIN_DOMAIN))


def identified_host(profile):
    """The host of the first identifier in ``profile`` that has one."""
    for key in _IDENTIFYING_KEYS:
        if host := _host(profile.get(key)):
            return host
    return None


def names_sivacor(profile):
    return _on_sivacor(identified_host(profile))


def _owned_ids(profile):
    """The ``@id`` of every capability and procedure ``profile`` declares."""
    ids = []
    for key in ("trov:hasCapability", "trov:hasOperatingProcedure"):
        entries = profile.get(key, [])
        if isinstance(entries, list):
            ids += [e.get("@id") for e in entries if isinstance(e, dict)]
    return ids


def sivacor_owned_ids(profile):
    """Capability and procedure ids in ``profile`` that SIVACOR's domain hosts.

    Separate from :func:`names_sivacor`: a deployment that moved its TRS
    ``@id`` but kept these would still sign TROs citing SIVACOR's description
    of how a capability is enforced, for runs SIVACOR never supervised.
    """
    return [iri for iri in _owned_ids(profile) if _on_sivacor(_host(iri))]


def conformance_problems(profile):
    """What tro-utils would refuse about ``profile``, as one message, or None.

    The same check tro-utils runs when the first TRO step loads the profile,
    so a profile it would refuse is caught when it is saved, not after a
    submission's analysis has run.
    """
    try:
        TrustedResearchSystem.from_profile(profile)
    except ValueError as err:
        return str(err)
    return None


def procedure_problems(profile):
    """Why the pipeline could not find its procedures in ``profile``.

    Each role in :data:`PROCEDURE_ROLES` must be carried by exactly one
    procedure, and no procedure may carry another: a misspelled role would
    otherwise pass as a procedure no step follows, while the step it was
    meant for found none.
    """
    procedures = profile.get("trov:hasOperatingProcedure", [])
    if not isinstance(procedures, list):
        procedures = [procedures]
    roles = [p.get(PROCEDURE_ROLE_KEY) for p in procedures if isinstance(p, dict)]
    problems = []
    for role in PROCEDURE_ROLES:
        count = roles.count(role)
        if count != 1:
            problems.append(
                f"{'no' if count == 0 else count} operating procedures with "
                f"{PROCEDURE_ROLE_KEY} {role!r}; exactly one is needed"
            )
    if unknown := sorted({str(r) for r in roles if r not in PROCEDURE_ROLES}):
        problems.append(
            f"{PROCEDURE_ROLE_KEY} {', '.join(unknown)} is not one of "
            f"{', '.join(PROCEDURE_ROLES)}"
        )
    return problems


def _declared(profile):
    capabilities = profile.get("trov:hasCapability", [])
    if not isinstance(capabilities, list):
        return set()
    return {cap.get("@type") for cap in capabilities if isinstance(cap, dict)}


def missing_capabilities(profile):
    """Capabilities every run claims that ``profile`` does not declare."""
    declared = _declared(profile)
    return [cap.value for cap in REQUIRED_CAPABILITIES if cap.value not in declared]


def undeclared_requests(profile):
    """``{stage field: capabilities}`` for each opt-in claim ``profile`` cannot back."""
    declared = _declared(profile)
    undeclared = {}
    for field, attrs in CLAIMED_ON_REQUEST.items():
        missing = [
            capability
            for capability in (TROVCapability.translate(a).value for a in attrs)
            if capability not in declared
        ]
        if missing:
            undeclared[field] = ", ".join(missing)
    return undeclared


def warnings():
    """What is wrong with the stored profile, as sentences for an operator.

    A profile naming SIVACOR is fine on SIVACOR's own domain. Without a server
    root the domain is unknown, and that is warned about too: a quiet answer
    there would be a guess.
    """
    profile = Setting().get(PluginSettings.TRO_PROFILE) or {}
    found = []
    server_host = _host(Setting().get(SettingKey.SERVER_ROOT))
    if names_sivacor(profile) and not _on_sivacor(server_host):
        where = (
            f"this deployment ({server_host}) is not {BUILTIN_DOMAIN}"
            if server_host
            else f"if this deployment is not {BUILTIN_DOMAIN}"
        )
        found.append(
            f"The TRS profile identifies the system as {identified_host(profile)}, "
            "so every TRO this deployment signs names SIVACOR as the Trusted "
            f"Research System. That misstates who certified the run {where}. "
            "Set this deployment's own profile on the SIVACOR plugin's config page."
        )
    # Only for a profile that moved its TRS identity but not these: one still
    # naming SIVACOR is already told to set a profile of its own, above.
    owned = sivacor_owned_ids(profile)
    if owned and not names_sivacor(profile) and not _on_sivacor(server_host):
        found.append(
            f"The TRS profile identifies {_plural_ids(owned)} on {BUILTIN_DOMAIN}, "
            "so every TRO this deployment signs cites SIVACOR's description of "
            "how they are enforced. Identify them by URLs this deployment "
            "controls, describing its own enforcement."
        )
    if missing := missing_capabilities(profile):
        found.append(
            f"The TRS profile does not declare {', '.join(missing)}, which every "
            "run claims, so every submission will fail when its run is recorded, "
            "after its analysis has run."
        )
    # A stored profile that predates tro-utils 0.8 (TROV terms as capability
    # ids, no procedures) saved under the old validator and is refused whole
    # at the first TRO step -- production's is one until 13-R1 re-saves it.
    problems = [conformance_problems(profile)] + procedure_problems(profile)
    if problems := [problem for problem in problems if problem]:
        found.append(
            "Every submission will fail at its first TRO step, because the TRS "
            "profile does not conform: " + "; ".join(problems) + "."
        )
    return found


def _plural_ids(ids):
    if len(ids) == 1:
        return "a capability or procedure"
    return f"{len(ids)} capabilities and procedures"


def warn_if_misconfigured():
    for message in warnings():
        logger.warning(message)


def status():
    """The profile in force and what the config page needs to edit it."""
    return {
        "profile": Setting().get(PluginSettings.TRO_PROFILE),
        "warnings": warnings(),
        "required_capabilities": [cap.value for cap in REQUIRED_CAPABILITIES],
        "procedure_roles": list(PROCEDURE_ROLES),
    }


def set_profile(profile):
    Setting().set(PluginSettings.TRO_PROFILE, profile)


def current_version():
    """Record the profile in force, if it is new, and return its version.

    Called at plugin load, which covers a default that a release changed while
    the setting was never stored. The setting events below cover every change
    made through Girder. A value written straight into the database is not
    seen until the next restart or save.
    """
    return TrsVersion().record(Setting().get(PluginSettings.TRO_PROFILE))


def pinned_version():
    """The version a new submission is pinned to: the latest one recorded.

    Deliberately not :func:`current_version`. Recording here would race the
    save handler: an admin saving Q between this read and the insert would
    have Q recorded first and then the stale P on top of it, leaving the log
    reading P, Q, P, Q for one change. Only an empty log -- a fresh database
    whose plugin load has not recorded yet -- is filled in here.
    """
    return TrsVersion().latest() or current_version()


def record_saved_profile(event):
    """``model.setting.save.after``: record the profile now in force.

    ``Setting().get`` rather than the value just written, because a
    ``GIRDER_SETTING_SIVACOR_TRO_PROFILE`` environment variable overrides the
    stored row: the written value never takes effect, so it is not a version.
    """
    if event.info.get("key") == PluginSettings.TRO_PROFILE:
        _record_quietly(Setting().get(PluginSettings.TRO_PROFILE))


def record_reset_profile(event):
    """``model.setting.remove``: unsetting the profile reverts it to the default.

    Fired before the row is deleted, so ``Setting().get`` would still return
    it; the default is what will be in force -- unless the environment
    overrides the setting, in which case nothing in force changes.
    """
    if event.info.get("key") != PluginSettings.TRO_PROFILE:
        return
    if _overridden_by_environment(PluginSettings.TRO_PROFILE):
        return
    _record_quietly(Setting().getDefault(PluginSettings.TRO_PROFILE))


def _overridden_by_environment(key):
    # The variable Setting._get consults ahead of the database.
    return f"GIRDER_SETTING_{key.replace('.', '_').upper()}" in os.environ


def _record_quietly(profile):
    # The setting is already written by now, so raising would only turn a
    # successful save into a 500. The next save, or the next restart, records
    # it instead.
    try:
        TrsVersion().record(profile)
    except Exception:
        logger.exception("Could not record a new TRS profile version")
