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
from girder.constants import TokenScope
from girder.models.setting import Setting
from girder.models.token import Token
from girder.models.user import User
from girder_jobs.constants import REST_LIST_JOB_TOKEN_SCOPE, JobStatus
from girder_jobs.models.job import Job
from girder_mcp_auth.scopes import mcp_scopes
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
