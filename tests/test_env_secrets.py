"""Environment secrets are refused at submit when they cannot be a variable.

2026-12-07: a blank secret row reached a worker, which booted and pulled a
6 GB image before Docker refused the container with "invalid environment
variable: =". Refused at submit, the same mistake costs nothing.
"""

import jsonschema
import pytest
from girder_jobs.models.job import Job
from pytest_girder.assertions import assertStatus, assertStatusOk

from girder_sivacor.rest import stage_schema
from girder_sivacor.worker_plugin.lib import secrets_to_mask

from .conftest import submit_sivacor_job, upload_test_file

STAGES = [
    {
        "image_name": "sscng/stata18_5-mp",
        "image_tag": "2025-02-26",
        "main_file": "main.do",
    }
]

BAD_SECRETS = [
    pytest.param({"key": "", "value": ""}, id="blank row"),
    pytest.param({"key": "", "value": "s3cret"}, id="no name"),
    # Docker accepts this one and sets A to "B=s3cret"
    pytest.param({"key": "A=B", "value": "s3cret"}, id="name with ="),
    pytest.param({"key": "API TOKEN", "value": "s3cret"}, id="name with a space"),
    pytest.param({"key": "1TOKEN", "value": "s3cret"}, id="name starts with a digit"),
    pytest.param({"key": "API_TOKEN", "value": ""}, id="no value"),
]


@pytest.mark.plugin("sivacor")
@pytest.mark.parametrize("secret", BAD_SECRETS)
def test_a_bad_secret_is_refused_before_a_job_exists(
    server, db, user, fsAssetstore, uploads_folder, secret
):
    fobj = upload_test_file(uploads_folder, user, "test_stata.tar.gz")
    resp = submit_sivacor_job(server, user, fobj, STAGES, secrets=[secret])
    assertStatus(resp, 400)
    assert Job().collection.count_documents({"type": "sivacor_submission"}) == 0


@pytest.mark.plugin("sivacor")
def test_a_good_secret_is_accepted(server, db, user, fsAssetstore, uploads_folder):
    fobj = upload_test_file(uploads_folder, user, "test_stata.tar.gz")
    secrets = [{"key": "_API_TOKEN2", "value": "s3cret"}]
    resp = submit_sivacor_job(server, user, fobj, STAGES, secrets=secrets)
    assertStatusOk(resp)


@pytest.mark.parametrize("secret", BAD_SECRETS)
def test_the_served_schema_refuses_it_too(secret):
    """The UI validates an imported workflow with this schema."""
    workflow = {"stages": STAGES, "env_secrets": [secret]}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(workflow, stage_schema)


def test_an_empty_secret_is_never_masked():
    """Masking "" would put the mask between every character of a line."""
    assert secrets_to_mask({"API_TOKEN": "s3cret", "EMPTY": ""}) == ["s3cret"]
