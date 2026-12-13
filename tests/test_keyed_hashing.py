"""Keyed hashing, opt-in per submission: every arrangement is hashed with a
per-submission HMAC key and the last adds sha256. Without the opt-in, every
arrangement is plain sha256 and no key is made.

The point is restricted data that ``.sivacorignore`` removes before publishing:
its plain sha256 must appear nowhere in the declaration, because a low-entropy
file can be recovered from one by guessing. The published package must still be
verifiable by anyone, so the final arrangement -- recorded even when pruning
removed nothing -- carries sha256 too. The key itself is a separate download and
never part of the replication package researchers share.
"""

import hashlib
import hmac
import json
import os
import re
import shutil
import zipfile
from unittest import mock

import pytest
from girder.models.file import File
from girder.models.item import Item
from girder_jobs.models.job import Job
from pytest_girder.assertions import assertStatusOk
from tro_utils.tro_utils import TRO

from girder_sivacor.worker_plugin.run_submission import _run_tro

from .conftest import get_submission_folder, submit_sivacor_job, upload_test_file

RESTRICTED = b"id,income\n1,52000\n"
STAGES = [{"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": "main.R"}]


def _read(file_id):
    with File().open(File().load(file_id, force=True)) as f:
        return f.read()


def _run(server, user, submission_collection, fobj, tmp_path, keyed_hashing=True):
    resp = submit_sivacor_job(server, user, fobj, STAGES, keyed_hashing=keyed_hashing)
    assertStatusOk(resp)
    job = resp.json
    assert job["status"] == 2
    resp = get_submission_folder(server, user, job["_id"], submission_collection)
    assertStatusOk(resp)
    meta = resp.json[0]["meta"]
    declaration = tmp_path / "tro.jsonld"
    declaration.write_bytes(_read(meta["tro_file_id"]))
    replpack = tmp_path / "replpack.zip"
    replpack.write_bytes(_read(meta["replpack_file_id"]))
    return job, meta, declaration, replpack


def _hashes(graph):
    return [
        h
        for artifact in graph["trov:hasComposition"]["trov:hasArtifact"]
        for h in (
            artifact["trov:hash"]
            if isinstance(artifact["trov:hash"], list)
            else [artifact["trov:hash"]]
        )
    ]


def _assert_plain_sha256(meta, declaration, replpack):
    # No key, anywhere.
    assert "hmac_key_file_id" not in meta
    assert meta["keyed_hashing"] is False
    assert Item().findOne({"meta.type": "tro_hmac_key"}) is None

    graph = json.loads(declaration.read_text())["@graph"][0]
    assert {h["trov:hashAlgorithm"] for h in _hashes(graph)} == {"sha256"}

    tro = TRO(filepath=str(declaration))
    upload = os.path.join(os.path.dirname(__file__), "data", "with_space_R.zip")
    assert tro.check_replication_package("arrangement/0", upload).is_valid
    final = tro.check_replication_package(
        "arrangement/2", str(replpack), subpath="project/"
    )
    assert final.is_valid, final


@pytest.mark.plugin("sivacor")
# None omits the field from the workflow altogether.
@pytest.mark.parametrize("keyed_hashing", [None, False])
def test_a_submission_that_does_not_opt_in_is_plain_sha256(
    keyed_hashing,
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
    tmp_path,
):
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    job, meta, declaration, replpack = _run(
        server, user, submission_collection, fobj, tmp_path, keyed_hashing
    )
    assert Job().load(job["_id"], force=True)["meta"]["keyed_hashing"] is False
    _assert_plain_sha256(meta, declaration, replpack)


@pytest.mark.plugin("sivacor")
def test_a_job_from_before_the_choice_is_plain_sha256(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
    tmp_path,
):
    """A job an older server created has no meta.keyed_hashing at all."""
    create = Job.createJob

    def older_server(self, *args, otherFields=None, **kwargs):
        del otherFields["meta"]["keyed_hashing"]
        return create(self, *args, otherFields=otherFields, **kwargs)

    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    with mock.patch.object(Job, "createJob", older_server):
        job, meta, declaration, replpack = _run(
            server, user, submission_collection, fobj, tmp_path, keyed_hashing=True
        )
    assert "keyed_hashing" not in Job().load(job["_id"], force=True)["meta"]
    _assert_plain_sha256(meta, declaration, replpack)


# --- a submission dict as an older chain carries it -------------------------


def _add_arrangement(submission, inumber=0, stage_index=None, existing=()):
    """Drive _run_tro's add_arrangement with tro-utils stubbed.

    Returns the api mock and the ``hasher`` tro-utils was handed.
    """
    api = mock.MagicMock()
    api.upload_bytes.return_value = {"_id": "key-1"}

    def download_file(file_id, out):
        # The declaration goes to a path; only the key comes back in a buffer.
        if file_id == "key-1":
            out.write(b"0" * 64)

    api.download_file.side_effect = download_file
    tro = mock.MagicMock()
    tro.list_arrangements.return_value = list(existing)
    submission = {
        "job_id": "job-1",
        "folder_id": "folder-1",
        "workspace_dir": "/nonexistent/workspace",
        "stages": STAGES,
        # An existing declaration, so no TRS profile is fetched.
        "troId": "tro-1",
        **submission,
    }
    with (
        mock.patch("girder_sivacor.worker_plugin.run_submission.TRO", return_value=tro),
        mock.patch("girder_sivacor.worker_plugin.run_submission.os.remove"),
    ):
        _run_tro(
            mock.MagicMock(),
            api,
            submission,
            "add_arrangement",
            inumber,
            None,
            stage_index,
        )
    return api, tro.add_arrangement.call_args.kwargs["hasher"]


@pytest.mark.parametrize(
    "submission", [{}, {"keyed_hashing": None}, {"keyed_hashing": False}]
)
def test_a_first_arrangement_without_the_opt_in_makes_no_key(submission):
    api, hasher = _add_arrangement(submission)
    api.upload_bytes.assert_not_called()
    assert hasher is None


def test_a_first_arrangement_with_the_opt_in_makes_a_key():
    api, hasher = _add_arrangement({"keyed_hashing": True})
    api.upload_bytes.assert_called_once()
    assert hasher is not None


@pytest.mark.parametrize("final", [False, True])
def test_a_later_arrangement_without_a_key_stays_plain(final):
    """A chain whose first arrangement predates keyed hashing has no key.

    Its later steps may run on a worker that knows the flag, but nothing on the
    submission dict says to key, and tro-utils would refuse an arrangement
    sharing no algorithm with those already recorded.
    """
    inumber, stage_index = (2, None) if final else (1, 0)
    api, hasher = _add_arrangement({}, inumber, stage_index, existing=["arrangement/0"])
    api.upload_bytes.assert_not_called()
    api.download_file.assert_called_once()  # the declaration, not a key
    assert hasher is None


@pytest.mark.plugin("sivacor")
def test_an_unpruned_submission_is_keyed_and_publicly_verifiable(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
    tmp_path,
):
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    job, meta, declaration, replpack = _run(
        server, user, submission_collection, fobj, tmp_path
    )

    # The key: 64 hex characters and nothing else, so --hmac-key-file and
    # --hmac-key "$(cat ...)" are the same key.
    key = _read(meta["hmac_key_file_id"])
    assert re.fullmatch(rb"[0-9a-f]{64}", key)
    key_file = File().load(meta["hmac_key_file_id"], force=True)
    assert key_file["name"] == f"tro-{job['_id']}.hmac.key"
    assert Item().load(key_file["itemId"], force=True)["meta"]["type"] == "tro_hmac_key"

    graph = json.loads(declaration.read_text())["@graph"][0]
    # Nothing was pruned, and the final arrangement is recorded anyway.
    arrangements = graph["trov:hasArrangement"]
    assert len(arrangements) == 3
    assert arrangements[-1]["rdfs:comment"] == "After pruning workspace"
    assert graph["trov:hasPerformance"][-1]["rdfs:comment"] == (
        "SIVACOR Workspace pruning step (0 files removed)"
    )
    # Every artifact is keyed under the job id.
    keyed = [h for h in _hashes(graph) if h["trov:hashAlgorithm"] == "hmac-sha256"]
    assert len(keyed) == len(graph["trov:hasComposition"]["trov:hasArtifact"])
    assert {h["trov:hashKeyId"] for h in keyed} == {str(job["_id"])}

    tro = TRO(filepath=str(declaration))
    # Anyone can check the published package against the final arrangement.
    final = tro.check_replication_package(
        "arrangement/2", str(replpack), subpath="project/"
    )
    assert final.is_valid, final
    # The key is a separate download, never inside what gets shared.
    with zipfile.ZipFile(replpack) as zf:
        assert not [n for n in zf.namelist() if n.endswith(".key")]
    # And with the key, the researcher can check what they uploaded.
    upload = os.path.join(os.path.dirname(__file__), "data", "with_space_R.zip")
    initial = tro.check_replication_package(
        "arrangement/0", upload, hmac_key=key, key_id=str(job["_id"])
    )
    assert initial.is_valid, initial


@pytest.mark.plugin("sivacor")
def test_pruned_restricted_data_has_no_plain_hash_in_the_declaration(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
    tmp_path,
):
    source = os.path.join(os.path.dirname(__file__), "data", "with_space_R.zip")
    archive = tmp_path / "restricted.zip"
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(archive, "w") as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info))
        dst.writestr("folder with space/restricted.csv", RESTRICTED)
        dst.writestr("folder with space/.sivacorignore", "restricted.csv\n")
    # A copy, because the upload is named by its absolute path, which
    # create_workspace then downloads to -- and removes.
    upload = str(tmp_path / "upload.zip")
    shutil.copy(archive, upload)
    fobj = upload_test_file(uploads_folder, user, str(archive))
    job, meta, declaration, replpack = _run(
        server, user, submission_collection, fobj, tmp_path
    )

    graph = json.loads(declaration.read_text())["@graph"][0]
    assert graph["trov:hasPerformance"][-1]["rdfs:comment"] == (
        "SIVACOR Workspace pruning step (1 file removed)"
    )
    values = {h["trov:hashValue"] for h in _hashes(graph)}
    # The restricted file was recorded -- under its HMAC only.
    key = _read(meta["hmac_key_file_id"])
    assert hmac.new(key, RESTRICTED, "sha256").hexdigest() in values
    assert hashlib.sha256(RESTRICTED).hexdigest() not in values

    tro = TRO(filepath=str(declaration))
    final = tro.check_replication_package(
        "arrangement/2", str(replpack), subpath="project/"
    )
    assert final.is_valid, final
    # Without the key the initial arrangement cannot be checked; it is the key,
    # not the package, that is missing.
    initial = tro.check_replication_package("arrangement/0", upload)
    assert initial.blocked_by_key
    assert tro.check_replication_package(
        "arrangement/0", upload, hmac_key=key, key_id=str(job["_id"])
    ).is_valid
