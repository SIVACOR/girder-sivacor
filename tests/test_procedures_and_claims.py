"""What TROV 0.2 adds to a signed declaration: procedures, commands, TRO claims.

Every performance names the operating procedure it followed, found by its
``sivacor:role`` rather than its ``@id`` (13-D3 of
``development_notes/13_trov_0_2_plan.md``), and each execution performance the
command it ran. The TRO-level claims are derived from the finished declaration
in the sign step (13-D7), so these tests read the *signed* declaration: what a
verifier holds.
"""

import json
import os
import zipfile

import pytest
from girder.models.file import File
from girder.models.setting import Setting
from girder.settings import SettingDefault
from pytest_girder.assertions import assertStatusOk

from girder_sivacor.settings import PluginSettings

from .conftest import get_submission_folder, submit_sivacor_job, upload_test_file

DOCS = "https://docs.sivacor.org/docs/system/"
CONTAINER_RUN = "https://sivacor.org/trs/procedure/container-run"
PRUNING = "https://sivacor.org/trs/procedure/workspace-pruning"

#: Writes one file pruning keeps and one the default ``*.tmp`` rule removes.
MAIN_R = 'writeLines("kept", "output.txt")\nwriteLines("scratch", "scratch.tmp")\n'


def _stage(isolated):
    return {
        "image_name": "rocker/r-ver",
        "image_tag": "4.3.1",
        "main_file": "main.R",
        "network_isolation": isolated,
    }


def _upload(uploads_folder, user, tmp_path, files):
    # Kept until the test ends: the upload is read again when the workspace
    # is created.
    path = os.path.join(tmp_path, "package.zip")
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return upload_test_file(uploads_folder, user, path)


def _signed_graph(server, user, submission_collection, fobj, stages):
    resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)
    resp = get_submission_folder(server, user, resp.json["_id"], submission_collection)
    assertStatusOk(resp)
    tro_file = File().load(resp.json[0]["meta"]["tro_file_id"], force=True)
    with File().open(tro_file) as f:
        return json.loads(f.read())["@graph"][0]


def _ref(value):
    return value["@id"] if isinstance(value, dict) else value


def _list(value):
    return value if isinstance(value, list) else [value]


def _claims(graph):
    return {a["@type"]: a for a in _list(graph.get("trov:hasAttribute", []))}


FIXTURES = (
    "server",
    "db",
    "user",
    "eagerWorkerTasks",
    "fsAssetstore",
    "patched_gpg",
    "uploads_folder",
    "submission_collection",
)


@pytest.mark.plugin("sivacor")
@pytest.mark.usefixtures(*FIXTURES)
def test_performances_name_their_procedure_and_command(
    server, user, uploads_folder, submission_collection
):
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    stages = [dict(_stage(False), image_tag="4.3.1")]
    graph = _signed_graph(server, user, submission_collection, fobj, stages)
    assert graph["trov:vocabularyVersion"] == "0.2"

    run, prune = graph["trov:hasPerformance"]
    assert _ref(run["trov:procedure"]) == CONTAINER_RUN
    # The argv the container ran, quoted so it round-trips through shlex.
    assert run["trov:command"] == "/usr/local/bin/R --no-save --no-restore -f main.R"

    assert _ref(prune["trov:procedure"]) == PRUNING
    assert prune["rdfs:comment"].startswith("SIVACOR Workspace pruning step")
    assert "trov:command" not in prune
    # The link to the docs moved onto the procedure, declared once in the TRS.
    assert "rdfs:seeAlso" not in prune
    procedures = {
        p["@id"]: p for p in graph["trov:wasAssembledBy"]["trov:hasOperatingProcedure"]
    }
    assert procedures[PRUNING]["rdfs:seeAlso"] == {
        "@id": f"{DOCS}#trs-procedure-workspace-pruning"
    }
    assert procedures[CONTAINER_RUN]["sivacor:role"] == "container-run"
    # TRACE 0.2 forbids null anywhere in a declaration; this run asked for no
    # volume, so RequestedDiskGB is null in its performance data file.
    assert "sivacor:RequestedDiskGB" not in run
    assert "null" not in json.dumps(graph)


@pytest.mark.plugin("sivacor")
@pytest.mark.usefixtures(*FIXTURES)
def test_an_isolated_run_that_pruned_both_kinds_claims_all_three(
    server, user, uploads_folder, submission_collection, tmp_path
):
    fobj = _upload(uploads_folder, user, tmp_path, {"main.R": MAIN_R, "notes.tmp": "input\n"})
    graph = _signed_graph(server, user, submission_collection, fobj, [_stage(True)])

    run = graph["trov:hasPerformance"][0]
    local = [
        a
        for a in _list(run["trov:hasPerformanceAttribute"])
        if a["@type"] == "trov:RequiredInputDataLocalBeforeRun"
    ]
    assert len(local) == 1

    claims = _claims(graph)
    assert set(claims) == {
        "trov:IdentifiesAllInputData",
        "trov:InputsExcluded",
        "trov:OutputsExcluded",
    }
    # Warranted by the run's own claim, not by a capability.
    assert [_ref(w) for w in _list(claims["trov:IdentifiesAllInputData"]["trov:warrantedBy"])] == [
        local[0]["@id"]
    ]
    capabilities = {
        c["@type"]: c["@id"] for c in graph["trov:wasAssembledBy"]["trov:hasCapability"]
    }
    assert _ref(claims["trov:InputsExcluded"]["trov:warrantedBy"]) == (
        capabilities["trov:CanExcludeInputs"]
    )
    assert _ref(claims["trov:OutputsExcluded"]["trov:warrantedBy"]) == (
        capabilities["trov:CanExcludeOutputs"]
    )


@pytest.mark.plugin("sivacor")
@pytest.mark.usefixtures(*FIXTURES)
def test_a_networked_run_that_pruned_nothing_claims_nothing(
    server, user, uploads_folder, submission_collection, tmp_path
):
    fobj = _upload(uploads_folder, user, tmp_path, {"main.R": 'writeLines("x", "out.txt")\n'})
    graph = _signed_graph(server, user, submission_collection, fobj, [_stage(False)])

    run = graph["trov:hasPerformance"][0]
    types = {a["@type"] for a in _list(run["trov:hasPerformanceAttribute"])}
    assert "trov:RequiredInputDataLocalBeforeRun" not in types
    assert "trov:InternetIsolation" not in types
    assert _claims(graph) == {}


@pytest.mark.plugin("sivacor")
@pytest.mark.usefixtures(*FIXTURES)
def test_a_deployment_on_another_domain_names_its_own_procedures(
    server, user, uploads_folder, submission_collection
):
    """The decisive case for finding procedures by role (13-D3).

    Its ids are fragments of its own docs page: no path convention, nothing
    to host. The pipeline still finds each by ``sivacor:role``.
    """
    profile = json.loads(json.dumps(SettingDefault.defaults[PluginSettings.TRO_PROFILE]))
    profile["@id"] = profile["schema:url"] = "https://trs.example.edu/"
    for capability in profile["trov:hasCapability"]:
        capability["@id"] = capability["@id"].replace(
            "https://sivacor.org/trs/capability/",
            "https://trs.example.edu/docs/system/#",
        )
    for procedure in profile["trov:hasOperatingProcedure"]:
        procedure["@id"] = f"https://trs.example.edu/docs/system/#{procedure['sivacor:role']}"
    Setting().set(PluginSettings.TRO_PROFILE, profile)

    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    graph = _signed_graph(server, user, submission_collection, fobj, [_stage(False)])

    run, prune = graph["trov:hasPerformance"]
    assert _ref(run["trov:procedure"]) == "https://trs.example.edu/docs/system/#container-run"
    assert _ref(prune["trov:procedure"]) == (
        "https://trs.example.edu/docs/system/#workspace-pruning"
    )
