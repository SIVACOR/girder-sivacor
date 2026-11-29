"""Every TRS profile is an immutable version, and a submission is pinned to one.

What goes wrong without it is silent: a well-formed declaration naming the
wrong profile still signs and still uploads. Two shapes of that are pinned
here -- a profile edited while a submission runs reaching that submission's
later TRO steps, and a profile change leaving no record of what was claimed
before it (TRACE issue #48).
"""

import copy
import hashlib
import json
from unittest import mock

import pytest
from girder.exceptions import ValidationException
from girder.models.setting import Setting
from girder.settings import SettingDefault
from girder_jobs.models.job import Job
from pytest_girder.assertions import assertStatus, assertStatusOk

from girder_sivacor import tro_profile
from girder_sivacor.models.trs_version import TrsVersion, canonical_bytes
from girder_sivacor.rest import build_submission_chain
from girder_sivacor.settings import REQUIRED_CAPABILITIES, PluginSettings
from girder_sivacor.worker_plugin.run_submission import _run_tro

from .conftest import submit_sivacor_job, upload_test_file

OURS = {
    "@id": "https://trs.example.org/",
    "schema:name": "Example Verification Service",
    "trov:hasCapability": [
        {"@id": cap.value, "@type": cap.value} for cap in REQUIRED_CAPABILITIES
    ],
}
EDITED = dict(OURS, **{"schema:name": "Renamed Verification Service"})

STAGES = [
    {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": "main.R"}
]


def _default():
    return SettingDefault.defaults[PluginSettings.TRO_PROFILE]


def _profiles():
    return [doc["profile"] for doc in TrsVersion().find({}, sort=[("version", 1)])]


# --- recording versions ------------------------------------------------------


@pytest.mark.plugin("sivacor")
def test_versions_are_numbered_and_an_unchanged_profile_is_not_one(server):
    first = TrsVersion().record(OURS)["version"]
    again = TrsVersion().record(json.loads(json.dumps(OURS)))["version"]
    second = TrsVersion().record(EDITED)["version"]
    assert (first, again, second) == (1, 1, 2)


@pytest.mark.plugin("sivacor")
def test_key_order_is_not_a_change(server):
    TrsVersion().record(OURS)
    assert TrsVersion().record(dict(reversed(list(OURS.items()))))["version"] == 1


@pytest.mark.plugin("sivacor")
def test_a_reverted_profile_is_a_new_version(server):
    """What the system claims *now* changed, even if it claimed it before."""
    for profile in (OURS, EDITED, OURS):
        TrsVersion().record(profile)
    assert _profiles() == [OURS, EDITED, OURS]


@pytest.mark.plugin("sivacor")
def test_the_digest_covers_what_tro_utils_signs(server):
    """Sorted keys, two-space indent: the serialization of TRO.trs_signature."""
    doc = TrsVersion().record(OURS)
    expected = json.dumps(OURS, indent=2, sort_keys=True).encode()
    assert canonical_bytes(OURS) == expected
    assert doc["sha256"] == hashlib.sha256(expected).hexdigest()


@pytest.mark.plugin("sivacor")
def test_a_lost_race_for_a_number_still_records_the_profile(server):
    """Two servers recording at once: the loser re-reads and takes the next."""
    TrsVersion().record(OURS)  # the other server's write, unseen by the read below
    real_latest = TrsVersion.latest
    stale = [None]

    def latest(self):
        return stale.pop() if stale else real_latest(self)

    with mock.patch.object(TrsVersion, "latest", latest):
        doc = TrsVersion().record(EDITED)
    assert doc["version"] == 2
    assert _profiles() == [OURS, EDITED]


@pytest.mark.plugin("sivacor")
def test_saving_the_setting_records_a_version(server):
    Setting().set(PluginSettings.TRO_PROFILE, OURS)
    Setting().set(PluginSettings.TRO_PROFILE, EDITED)
    assert _profiles()[-2:] == [OURS, EDITED]


@pytest.mark.plugin("sivacor")
def test_unsetting_the_setting_records_the_default(server):
    Setting().set(PluginSettings.TRO_PROFILE, OURS)
    Setting().unset(PluginSettings.TRO_PROFILE)
    assert TrsVersion().latest()["profile"] == _default()


@pytest.mark.plugin("sivacor")
def test_a_refused_profile_is_not_a_version(server):
    with pytest.raises(ValidationException):
        Setting().set(PluginSettings.TRO_PROFILE, dict(OURS, **{"@id": "trs"}))
    assert all(profile["@id"] != "trs" for profile in _profiles())


@pytest.mark.plugin("sivacor")
def test_a_profile_that_bypassed_the_events_is_recorded_when_needed(server):
    """A database edit, or a default changed by a release, reaches no event."""
    TrsVersion().collection.delete_many({})
    Setting().collection.insert_one({"key": PluginSettings.TRO_PROFILE, "value": OURS})
    Setting()._get.invalidate(Setting(), PluginSettings.TRO_PROFILE)
    assert tro_profile.current_version()["profile"] == OURS


# --- reading one back --------------------------------------------------------


@pytest.mark.plugin("sivacor")
def test_a_version_can_be_read_back(server, admin):
    doc = TrsVersion().record(OURS)
    resp = server.request(path=f"/sivacor/trs/{doc['version']}", user=admin)
    assertStatusOk(resp)
    assert resp.json["profile"] == OURS
    assert resp.json["sha256"] == doc["sha256"]
    assert resp.json["version"] == doc["version"]


@pytest.mark.plugin("sivacor")
def test_a_missing_version_is_a_404(server, admin):
    assertStatus(server.request(path="/sivacor/trs/999", user=admin), 404)


@pytest.mark.plugin("sivacor")
def test_versions_are_admin_only_for_now(server, user):
    doc = TrsVersion().record(OURS)
    assertStatus(server.request(path=f"/sivacor/trs/{doc['version']}", user=user), 403)


# --- pinning a submission ----------------------------------------------------


def _submit(server, user, uploads_folder):
    """Submit without letting celery run the chain."""
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    with mock.patch("celery.canvas._chain.apply_async"):
        resp = submit_sivacor_job(server, user, fobj, STAGES)
    assertStatusOk(resp)
    return Job().load(resp.json["_id"], force=True), fobj


@pytest.mark.plugin("sivacor")
def test_a_submission_is_pinned_to_the_version_in_force(
    server, admin, user, fsAssetstore, uploads_folder
):
    Setting().set(PluginSettings.TRO_PROFILE, OURS)
    job, fobj = _submit(server, user, uploads_folder)
    pinned = job["meta"]["trs_version"]
    assert TrsVersion().find_version(pinned)["profile"] == OURS

    # An edit after submission does not move the pin, and the chain -- built
    # now, as the controller would under targeted assignment -- carries it.
    Setting().set(PluginSettings.TRO_PROFILE, EDITED)
    chain = build_submission_chain(job, fobj, STAGES, [])
    assert chain.tasks[0].args[6] == pinned
    assert TrsVersion().find_version(pinned)["profile"] == OURS


@pytest.mark.plugin("sivacor")
def test_a_job_from_before_versions_builds_a_chain_without_a_pin(
    server, admin, user, fsAssetstore, uploads_folder
):
    """A job created by an older server, assigned after the upgrade."""
    job, fobj = _submit(server, user, uploads_folder)
    del job["meta"]["trs_version"]
    chain = build_submission_chain(job, fobj, STAGES, [])
    assert chain.tasks[0].args[6] is None


# --- the TRO step declaring it -----------------------------------------------


def _run_tro_with(submission, settings, versions):
    """Drive _run_tro with tro-utils stubbed; return (api, profile it was given)."""
    api = mock.MagicMock()
    # Copies, as a real REST response is: _run_tro adds stackVersion in place.
    api.settings.side_effect = lambda keys: {
        key: copy.deepcopy(settings[key]) for key in keys
    }
    api.trs_version.side_effect = lambda version: {"profile": dict(versions[version])}
    seen = {}

    def tro(**kwargs):
        with open(kwargs["profile"]) as fp:
            seen["profile"] = json.load(fp)
        return mock.MagicMock()

    submission = {
        "job_id": "job-1",
        "folder_id": "folder-1",
        "workspace_dir": "/nonexistent/workspace",
        **submission,
    }
    with (
        mock.patch("girder_sivacor.worker_plugin.run_submission.TRO", side_effect=tro),
        mock.patch("girder_sivacor.worker_plugin.run_submission.os.remove"),
    ):
        _run_tro(mock.MagicMock(), api, submission, "add_arrangement", 0, None)
    return api, seen["profile"]


def test_a_pinned_submission_declares_its_version_not_the_setting():
    api, profile = _run_tro_with(
        {"trs_version": 3},
        settings={PluginSettings.TRO_PROFILE: EDITED},
        versions={3: OURS},
    )
    api.trs_version.assert_called_once_with(3)
    api.settings.assert_not_called()
    assert profile.pop("sivacor:stackVersion")
    assert profile == OURS


def test_an_unpinned_submission_still_reads_the_setting():
    """A chain already on the broker when the server was upgraded."""
    api, profile = _run_tro_with(
        {}, settings={PluginSettings.TRO_PROFILE: EDITED}, versions={}
    )
    api.trs_version.assert_not_called()
    profile.pop("sivacor:stackVersion")
    assert profile == EDITED
