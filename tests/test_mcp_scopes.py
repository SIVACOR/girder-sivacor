"""The scopes an MCP client is granted, and the endpoints its tools call.

An MCP token never carries ``core.user_auth`` (mcp-auth D3). An endpoint that
names no scope therefore sees no user behind one -- and a *public* endpoint
then answers with its anonymous view rather than an error. These tests use
tokens shaped like girder-mcp-auth's: narrow scopes, implied ones spelled out
(Girder checks scopes literally), and the ``mcp`` sub-document (mcp-auth D2).
See 12-D8 and 12-P0 in development_notes/12_mcp_server_plan.md.
"""

import json
from unittest import mock

import pytest
from girder import events
from girder.constants import TokenScope
from girder.models.setting import Setting
from girder.models.token import Token
from girder.models.user import User
from girder_jobs.constants import (
    REST_CREATE_JOB_TOKEN_SCOPE,
    REST_LIST_JOB_TOKEN_SCOPE,
    JobStatus,
)
from girder_jobs.models.job import Job
from girder_mcp_auth.scopes import mcp_scopes
from girder_plugin_worker.event_handlers import attachJobInfoSpec
from pytest_girder.assertions import assertStatus, assertStatusOk

from girder_sivacor.rest import USER_VOLUME_QUOTA_FIELD
from girder_sivacor.settings import PluginSettings

from .conftest import upload_test_file

#: What girder-mcp-auth puts on a token granted ``sivacor`` (expand_scopes).
SIVACOR = [
    "sivacor",
    TokenScope.DATA_WRITE,
    TokenScope.DATA_READ,
    REST_LIST_JOB_TOKEN_SCOPE,
]
#: A token for some other server on the same Girder: core scopes only.
DATA_ONLY = [TokenScope.DATA_WRITE, TokenScope.DATA_READ]

STAGES = [
    {"image_name": "rocker/r-ver", "image_tag": "4.3.1", "main_file": "main.R"}
]


def mcp_token(user, scopes):
    token = Token().createToken(user=user, days=1, scope=scopes)
    token["mcp"] = {"clientId": "https://client.example/", "resource": "x"}
    return Token().save(token)


def submit(server, token, fobj, secrets=()):
    with mock.patch("celery.canvas._chain.apply_async"):
        return server.request(
            path="/sivacor/submit_job",
            method="POST",
            token=token,
            params={"id": str(fobj["_id"])},
            body=json.dumps({"stages": STAGES, "env_secrets": list(secrets)}),
            type="application/json",
        )


@pytest.mark.plugin("sivacor")
def test_scopes_are_offered_to_mcp_clients(server):
    offered = mcp_scopes()
    assert set(offered["sivacor"].implies) == {
        TokenScope.DATA_WRITE,
        REST_LIST_JOB_TOKEN_SCOPE,
    }
    assert "sivacor.read" not in offered and "sivacor.submit" not in offered


@pytest.mark.plugin("sivacor")
def test_volume_quota_sees_the_user_behind_the_token(server, user):
    """Without a scope the answer was the anonymous one: 0, with no error."""
    Setting().set(PluginSettings.VOLUMES_ENABLED, True)
    User().collection.update_one(
        {"_id": user["_id"]}, {"$set": {USER_VOLUME_QUOTA_FIELD: 100}}
    )

    unscoped = mcp_token(user, [TokenScope.USER_INFO_READ])
    resp = server.request(path="/sivacor/volume_quota", token=unscoped)
    assertStatusOk(resp)
    assert resp.json["max_gb"] == 0

    resp = server.request(path="/sivacor/volume_quota", token=mcp_token(user, SIVACOR))
    assertStatusOk(resp)
    assert resp.json["max_gb"] == 100


@pytest.mark.plugin("sivacor")
def test_an_mcp_token_submits_and_says_so(server, user, fsAssetstore, uploads_folder):
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    resp = submit(server, mcp_token(user, SIVACOR), fobj)
    assertStatusOk(resp)
    assert Job().load(resp.json["_id"], force=True)["meta"]["submitted_via"] == "mcp"


@pytest.mark.plugin("sivacor")
def test_a_session_submission_is_not_marked_mcp(
    server, user, fsAssetstore, uploads_folder
):
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    session = Token().createToken(user=user, days=1)
    resp = submit(server, session, fobj)
    assertStatusOk(resp)
    assert Job().load(resp.json["_id"], force=True)["meta"]["submitted_via"] == "api"


@pytest.mark.plugin("sivacor")
def test_a_token_without_the_scope_cannot_submit(
    server, user, fsAssetstore, uploads_folder
):
    """Core data scopes alone, as another MCP server on this Girder would hold."""
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    assertStatus(submit(server, mcp_token(user, DATA_ONLY), fobj), 401)
    assert Job().collection.count_documents({"type": "sivacor_submission"}) == 0


@pytest.mark.plugin("sivacor")
def test_secrets_never_arrive_through_mcp(server, user, fsAssetstore, uploads_folder):
    """Refused by Girder, not only by the MCP server: the token works here
    directly (mcp-auth D10)."""
    fobj = upload_test_file(uploads_folder, user, "with_space_R.zip")
    secret = {"key": "API_TOKEN", "value": "s3cret"}
    resp = submit(server, mcp_token(user, SIVACOR), fobj, secrets=[secret])
    assertStatus(resp, 400)
    assert "web interface" in resp.json["message"]
    assert Job().collection.count_documents({"type": "sivacor_submission"}) == 0


@pytest.mark.plugin("sivacor")
def test_an_mcp_token_cancels_its_own_submission(server, user, admin):
    job = Job().createJob(
        title="Run", type="sivacor_submission", public=False, user=user
    )
    Job().updateJob(job, status=JobStatus.QUEUED)
    token = mcp_token(user, SIVACOR)

    # The core endpoint needs a full session, which is why this one exists.
    resp = server.request(path=f"/job/{job['_id']}/cancel", method="PUT", token=token)
    assertStatus(resp, 401)

    resp = server.request(
        path=f"/sivacor/job/{job['_id']}/cancel", method="PUT", token=token
    )
    assertStatusOk(resp)
    assert Job().load(job["_id"], force=True)["status"] == JobStatus.CANCELED


@pytest.mark.plugin("sivacor")
def test_cancel_is_for_submissions_and_their_owners(server, user, admin):
    other = Job().createJob(title="Other", type="other", public=False, user=user)
    token = mcp_token(user, SIVACOR)
    resp = server.request(
        path=f"/sivacor/job/{other['_id']}/cancel", method="PUT", token=token
    )
    assertStatus(resp, 400)

    theirs = Job().createJob(
        title="Run", type="sivacor_submission", public=False, user=admin
    )
    resp = server.request(
        path=f"/sivacor/job/{theirs['_id']}/cancel", method="PUT", token=token
    )
    assertStatus(resp, 403)


@pytest.mark.plugin("sivacor")
def test_an_mcp_token_reads_child_jobs(server, user):
    job = Job().createJob(
        title="Run", type="sivacor_submission", public=False, user=user
    )
    resp = server.request(
        path=f"/job/{job['_id']}/children", token=mcp_token(user, SIVACOR)
    )
    assertStatusOk(resp)
    assert resp.json == []



@pytest.mark.plugin("sivacor")
def test_no_job_response_to_mcp_carries_its_token(server, user, admin):
    """jobInfoSpec holds a live jobs.job_<id> token that can PUT /job/:id, and
    what an MCP client reads lands in its LLM provider's transcript. Dropped for
    MCP tokens only: girder_worker reads it out of POST /job's response to
    publish every chain step after the head."""
    spec = {"headers": {"Girder-Token": "live"}, "url": "http://girder/x"}
    job = Job().createJob(
        title="Run", type="sivacor_submission", public=False, user=user
    )
    Job().updateJob(job, status=JobStatus.QUEUED, otherFields={"jobInfoSpec": spec})
    head = Job().createJob(
        title="Head",
        type="celery",
        public=False,
        user=user,
        args=[None, None, None, str(job["_id"])],
    )
    Job().updateJob(head, otherFields={"jobInfoSpec": spec})
    token = mcp_token(user, SIVACOR)

    resp = server.request(path=f"/job/{job['_id']}", token=token)
    assertStatusOk(resp)
    assert "jobInfoSpec" not in resp.json

    resp = server.request(
        path="/job", token=token, params={"types": '["sivacor_submission"]'}
    )
    assertStatusOk(resp)
    assert [j["_id"] for j in resp.json] == [str(job["_id"])]
    assert "jobInfoSpec" not in resp.json[0]

    resp = server.request(path=f"/job/{job['_id']}/children", token=token)
    assertStatusOk(resp)
    assert [child["_id"] for child in resp.json] == [str(head["_id"])]
    assert "jobInfoSpec" not in resp.json[0]

    # Not hidden outright: a session still sees it.
    resp = server.request(path=f"/job/{job['_id']}", user=user)
    assertStatusOk(resp)
    assert resp.json["jobInfoSpec"] == spec

    resp = server.request(
        path=f"/sivacor/job/{job['_id']}/cancel", method="PUT", token=token
    )
    assertStatusOk(resp)
    assert "jobInfoSpec" not in resp.json


@pytest.mark.plugin("sivacor")
def test_the_worker_still_gets_each_steps_token(server, admin):
    """What girder_worker's nongirder_context does for every chain step after
    the head, with the token the chain is built with (rest.py)."""
    worker = Token().createToken(
        user=admin,
        days=1,
        scope=[TokenScope.USER_AUTH, REST_CREATE_JOB_TOKEN_SCOPE],
    )
    # The worker plugin attaches it on save in production; it is not loaded here.
    with events.bound("model.job.save.after", "test", attachJobInfoSpec):
        resp = server.request(
            path="/job",
            method="POST",
            token=worker,
            params={"title": "Step", "type": "celery", "args": "[]", "kwargs": "{}"},
        )
    assertStatusOk(resp)
    assert resp.json["jobInfoSpec"]["headers"]["Girder-Token"]
