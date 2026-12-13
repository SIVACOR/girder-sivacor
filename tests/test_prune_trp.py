"""The pruning TRP links the docs page that describes it (rdfs:seeAlso)."""

import json

import pytest
from girder.models.file import File
from girder.models.setting import Setting
from pytest_girder.assertions import assertStatusOk

from girder_sivacor.settings import PluginSettings

from .conftest import get_submission_folder, submit_sivacor_job, upload_test_file

STAGES = [{"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": "main.R"}]


def _prune_trp(server, user, submission_collection, uploads_folder):
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    resp = submit_sivacor_job(server, user, fobj, STAGES)
    assertStatusOk(resp)
    resp = get_submission_folder(server, user, resp.json["_id"], submission_collection)
    assertStatusOk(resp)
    tro_file = File().load(resp.json[0]["meta"]["tro_file_id"], force=True)
    with File().open(tro_file) as f:
        # The signed declaration: sign_tro reloads and re-saves it, so this
        # also shows the link survives that round trip.
        graph = json.loads(f.read())["@graph"][0]
    prune = graph["trov:hasPerformance"][-1]
    assert prune["rdfs:comment"].startswith("SIVACOR Workspace pruning step")
    return prune


@pytest.mark.plugin("sivacor")
def test_the_pruning_trp_links_the_docs(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    prune = _prune_trp(server, user, submission_collection, uploads_folder)
    # A node, so JSON-LD reads it as a link rather than a string literal.
    assert prune["rdfs:seeAlso"] == {
        "@id": "https://docs.sivacor.org/docs/system/#trp-artifact-filtering"
    }


@pytest.mark.plugin("sivacor")
def test_a_deployment_links_its_own_docs(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    Setting().set(PluginSettings.DOCS_URL, "https://docs.example.org/")
    prune = _prune_trp(server, user, submission_collection, uploads_folder)
    assert prune["rdfs:seeAlso"] == {
        "@id": "https://docs.example.org/docs/system/#trp-artifact-filtering"
    }
