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
    """Two servers recording at once: the loser re-reads and takes the next.

    Relies on nothing but _id uniqueness, which Mongo enforces with no index
    of ours -- Girder creates those best-effort, and may not have yet.
    """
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


def _store_behind_the_events(profile):
    """Change the stored profile without firing a setting event."""
    Setting().collection.insert_one({"key": PluginSettings.TRO_PROFILE, "value": profile})
    Setting()._get.invalidate(Setting(), PluginSettings.TRO_PROFILE)


@pytest.mark.plugin("sivacor")
def test_plugin_load_records_a_profile_that_reached_no_event(server):
    """A default changed by a release, say: load calls current_version()."""
    _store_behind_the_events(OURS)
    assert tro_profile.current_version()["profile"] == OURS


@pytest.mark.plugin("sivacor")
def test_a_submission_pins_the_latest_version_without_recording(server):
    """Recording at submit would race the save handler.

    An admin saving Q between submit's read of the setting and its insert has
    Q recorded first, and then the stale P on top: P, Q, P, Q for one change.
    """
    TrsVersion().record(OURS)
    _store_behind_the_events(EDITED)
    assert tro_profile.pinned_version()["profile"] == OURS
    assert _profiles() == [OURS]


@pytest.mark.plugin("sivacor")
def test_an_empty_log_is_filled_in_at_submit(server):
    """A fresh database whose plugin load has not recorded anything yet."""
    _store_behind_the_events(OURS)
    assert tro_profile.pinned_version()["profile"] == OURS
    assert _profiles() == [OURS]


ENV_KEY = "GIRDER_SETTING_SIVACOR_TRO_PROFILE"


@pytest.mark.plugin("sivacor")
def test_a_save_the_environment_overrides_is_not_a_version(server, monkeypatch):
    """The stored row never takes effect, so it is not what the TRS declares."""
    monkeypatch.setenv(ENV_KEY, json.dumps(OURS))
    Setting().set(PluginSettings.TRO_PROFILE, EDITED)
    assert _profiles() == [OURS]
    assert tro_profile.current_version()["version"] == 1


@pytest.mark.plugin("sivacor")
def test_an_unset_the_environment_overrides_is_not_a_version(server, monkeypatch):
    monkeypatch.setenv(ENV_KEY, json.dumps(OURS))
    Setting().set(PluginSettings.TRO_PROFILE, EDITED)
    Setting().unset(PluginSettings.TRO_PROFILE)
    assert _profiles() == [OURS]


# --- reading one back --------------------------------------------------------


@pytest.mark.plugin("sivacor")
def test_a_version_can_be_read_back_without_an_account(server):
    """A verifier holding a TRO follows its sivacor:trsVersion here."""
    doc = TrsVersion().record(OURS)
    resp = server.request(path=f"/sivacor/trs/{doc['version']}")
    assertStatusOk(resp)
    assert resp.json["profile"] == OURS
    assert resp.json["sha256"] == doc["sha256"]
    assert resp.json["version"] == doc["version"]


@pytest.mark.plugin("sivacor")
def test_a_missing_version_is_a_404(server):
    assertStatus(server.request(path="/sivacor/trs/999"), 404)


@pytest.mark.plugin("sivacor")
def test_the_current_version_is_public(server):
    """What a submission made now would declare, readable before submitting."""
    for profile in (OURS, EDITED):
        TrsVersion().record(profile)
    resp = server.request(path="/sivacor/trs")
    assertStatusOk(resp)
    assert resp.json["version"] == 2
    assert resp.json["profile"] == EDITED


@pytest.mark.plugin("sivacor")
def test_the_history_is_public_newest_first_and_without_profiles(server):
    for profile in (OURS, EDITED, OURS):
        TrsVersion().record(profile)
    resp = server.request(path="/sivacor/trs/versions")
    assertStatusOk(resp)
    assert resp.json["count"] == 3
    assert [row["version"] for row in resp.json["versions"]] == [3, 2, 1]
    assert all(set(row) == {"version", "sha256", "created"} for row in resp.json["versions"])


@pytest.mark.plugin("sivacor")
def test_the_history_pages(server):
    for profile in (OURS, EDITED, OURS):
        TrsVersion().record(profile)
    resp = server.request(path="/sivacor/trs/versions", params={"limit": 1, "offset": 1})
    assertStatusOk(resp)
    assert resp.json["count"] == 3
    assert [row["version"] for row in resp.json["versions"]] == [2]


@pytest.mark.plugin("sivacor")
def test_the_operator_warnings_stay_admin_only(server, user):
    """The profile is public; what is wrong with the deployment is not."""
    assertStatus(server.request(path="/sivacor/tro_profile"), 401)
    assertStatus(server.request(path="/sivacor/tro_profile", user=user), 403)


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
    job, _ = _submit(server, user, uploads_folder)
    pinned = job["meta"]["trs_version"]
    assert TrsVersion().find_version(pinned)["profile"] == OURS

    # An edit after submission does not move the pin.
    Setting().set(PluginSettings.TRO_PROFILE, EDITED)
    assert Job().load(job["_id"], force=True)["meta"]["trs_version"] == pinned
    assert TrsVersion().find_version(pinned)["profile"] == OURS


@pytest.mark.plugin("sivacor")
def test_the_pin_is_not_a_chain_argument(
    server, admin, user, fsAssetstore, uploads_folder
):
    """A worker on an older image takes six; a seventh fails every submission.

    prepare_submission reads the pin off the job instead, which such a worker
    simply does not do.
    """
    job, fobj = _submit(server, user, uploads_folder)
    chain = build_submission_chain(job, fobj, STAGES, [])
    assert len(chain.tasks[0].args) == 6


# --- the TRO step declaring it -----------------------------------------------


def _run_tro_with(submission, settings, versions):
    """Drive _run_tro with tro-utils stubbed; return (api, profile it was given)."""
    api = mock.MagicMock()
    # Copies, as a real REST response is: _run_tro adds stackVersion in place.
    api.settings.side_effect = lambda keys: {
        key: copy.deepcopy(settings[key]) for key in keys
    }
    api.trs_version.side_effect = lambda version: {
        "version": version,
        "sha256": f"digest-{version}",
        "profile": dict(versions[version]),
    }
    seen = {}

    def tro(**kwargs):
        if kwargs["profile"] is not None:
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
    return api, seen.get("profile")


def test_a_pinned_submission_declares_its_version_not_the_setting():
    api, profile = _run_tro_with(
        {"trs_version": 3},
        settings={PluginSettings.TRO_PROFILE: EDITED},
        versions={3: OURS},
    )
    api.trs_version.assert_called_once_with(3)
    api.settings.assert_not_called()
    assert profile.pop("sivacor:stackVersion")
    # The way back from a TRO to its version, once the job and folder are gone.
    assert profile.pop("sivacor:trsVersion") == 3
    assert profile.pop("sivacor:trsProfileSha256") == "digest-3"
    assert profile == OURS


def test_a_declaration_that_exists_already_fetches_no_profile():
    """tro-utils fixes the TRS block when it creates the declaration."""
    api, profile = _run_tro_with(
        {"trs_version": 3, "troId": "tro-1"},
        settings={PluginSettings.TRO_PROFILE: EDITED},
        versions={3: OURS},
    )
    assert profile is None
    api.trs_version.assert_not_called()
    api.settings.assert_not_called()


def test_an_unpinned_submission_still_reads_the_setting():
    """A chain already on the broker when the server was upgraded."""
    api, profile = _run_tro_with(
        {}, settings={PluginSettings.TRO_PROFILE: EDITED}, versions={}
    )
    api.trs_version.assert_not_called()
    profile.pop("sivacor:stackVersion")
    assert profile == EDITED
