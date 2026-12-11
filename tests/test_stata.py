import os
import tarfile
import tempfile

import pytest
from girder.models.file import File
from girder_jobs.constants import JobStatus
from girder_jobs.models.job import Job
from pytest_girder.assertions import assertStatusOk

from .conftest import (
    assert_submission_metadata,
    get_submission_folder,
    submit_sivacor_job,
    upload_test_file,
)


@pytest.mark.plugin("sivacor")
@pytest.mark.parametrize(
    "testFile", ["test_stata.tar.gz", "sivacor-test-stata-scenario-A.zip"]
)
def test_simple_run(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
    testFile,
):
    """Test a successful Stata submission workflow."""
    image_name = "sscng/stata18_5-mp"
    image_tag = "2025-02-26"
    main_file = "main.do"
    stages = [
        {"image_name": image_name, "image_tag": image_tag, "main_file": main_file}
    ]

    # Upload test file
    assert uploads_folder is not None
    fobj = upload_test_file(uploads_folder, user, testFile)

    # Submit SIVACOR Stata job
    resp = submit_sivacor_job(server, user, fobj, stages)
    assertStatusOk(resp)
    job = resp.json

    # Verify job completion
    job = Job().load(job["_id"], force=True)
    assert job["status"] == JobStatus.SUCCESS

    # Get submission folder and verify metadata
    resp = get_submission_folder(server, user, job["_id"], submission_collection)
    assertStatusOk(resp)
    assert len(resp.json) == 1

    submission_folder = resp.json[0]
    expected_files = [
        "tro_file_id",
        "stdout_file_id",
        "stderr_file_id",
        "tsr_file_id",
        "replpack_file_id",
    ]
    assert_submission_metadata(
        submission_folder["meta"],
        user,
        job["_id"],
        stages,
        "completed",
        expected_files,
    )

    # Verify stdout content
    stdout = File().load(submission_folder["meta"]["stdout_file_id"], force=True)
    with File().open(stdout) as f:
        stdout_content = f.read()
    stdout_content = stdout_content.decode("utf-8")
    assert "(1978 automobile data)" in stdout_content
    # Stata runs with -q: the banner, with the licensee and serial number,
    # must not reach the job log or the archived .log.
    assert "Serial number" not in stdout_content
    assert "Licensed to" not in stdout_content


@pytest.mark.plugin("sivacor")
def test_error_detection(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """Test error detection in Stata submission workflow."""
    image_name = "sscng/stata18_5-mp"
    image_tag = "2025-02-26"
    main_file = "fail.do"
    stages = [
        {"image_name": image_name, "image_tag": image_tag, "main_file": main_file}
    ]

    # Upload test file
    assert uploads_folder is not None
    fobj = upload_test_file(uploads_folder, user, "test_stata.tar.gz")

    # Submit SIVACOR Stata job (expecting failure)
    resp = submit_sivacor_job(server, user, fobj, stages, exception=True)
    assertStatusOk(resp)
    job = resp.json

    # Verify job failed
    job = Job().load(job["_id"], force=True)
    assert job["status"] == JobStatus.ERROR

    # Get submission folder and verify metadata
    resp = get_submission_folder(server, user, job["_id"], submission_collection)
    assertStatusOk(resp)
    assert len(resp.json) == 1

    submission_folder = resp.json[0]
    metadata = submission_folder["meta"]

    # Basic metadata assertions
    assert_submission_metadata(
        metadata,
        user,
        job["_id"],
        stages,
        "failed",
        ["stdout_file_id", "stderr_file_id", "tro_file_id"],
    )

    # Verify missing files for failed jobs
    for key in ["tsr_file_id", "replpack_file_id"]:
        assert key not in metadata

    # Verify stdout error content
    stdout = File().load(metadata["stdout_file_id"], force=True)
    with File().open(stdout) as f:
        stdout_content = f.read()
    assert "command command_does_not_exist is unrecognized" in stdout_content.decode(
        "utf-8"
    )


@pytest.mark.plugin("sivacor")
def test_dual_stdout(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """Test error detection in Stata submission workflow."""
    image_name = "sscng/stata18_5-mp"
    image_tag = "2025-02-26"
    main_file = "main.do"
    stages = [
        {"image_name": image_name, "image_tag": image_tag, "main_file": main_file}
    ]

    # Upload test file
    assert uploads_folder is not None
    fobj = upload_test_file(uploads_folder, user, "dual_output.zip")

    resp = submit_sivacor_job(server, user, fobj, stages, exception=False)
    assertStatusOk(resp)
    job = resp.json

    # Verify job succeed
    job = Job().load(job["_id"], force=True)
    assert job["status"] == JobStatus.SUCCESS

    # Get submission folder and verify metadata
    resp = get_submission_folder(server, user, job["_id"], submission_collection)
    assertStatusOk(resp)
    assert len(resp.json) == 1

    submission_folder = resp.json[0]
    metadata = submission_folder["meta"]

    # Verify stdout contains both stdout from docker and STATA
    stdout = File().load(metadata["stdout_file_id"], force=True)
    with File().open(stdout) as f:
        stdout_content = f.read()

    stdout_content_decoded = stdout_content.decode("utf-8")
    assert "optimization converged" in stdout_content_decoded
    assert "Additional log content from main.log" in stdout_content_decoded


@pytest.mark.plugin("sivacor")
def test_secrets(
    server,
    db,
    user,
    eagerWorkerTasks,
    fsAssetstore,
    patched_gpg,
    uploads_folder,
    submission_collection,
):
    """Test if secrets are properly passed to the Stata job."""
    image_name = "sscng/stata18_5-mp"
    image_tag = "2025-02-26"
    main_file = "check_secrets.do"
    stages = [
        {"image_name": image_name, "image_tag": image_tag, "main_file": main_file}
    ]
    secrets = [{"key": "SECRET", "value": "my_secret_value"}]
    with (
        tempfile.NamedTemporaryFile(suffix=".tar.gz") as temp_archive,
        tempfile.TemporaryDirectory() as temp_dir,
    ):
        with open(os.path.join(temp_dir, main_file), "w") as f:
            f.write("local x : env SECRET\n")
            f.write('display "`x\'"fail.do\n')

        with tarfile.open(temp_archive.name, "w:gz") as tar:
            tar.add(temp_dir, arcname=".")

        # Upload the modified archive
        fobj = upload_test_file(uploads_folder, user, temp_archive.name)

    resp = submit_sivacor_job(server, user, fobj, stages, secrets=secrets)
    assertStatusOk(resp)
    job = resp.json

    # Verify job failed due to command failure (since the secret value will cause an unrecognized command)
    # but the secret value should not appear in the stdout, nor job logs
    resp = server.request(
        path=f"/job/{job['_id']}",
        method="GET",
        user=user,
    )
    assertStatusOk(resp)
    job = resp.json
    assert job["status"] == JobStatus.ERROR

    log_content = "".join(job["log"])
    assert "my_secret_value" not in log_content
    assert "SECRET_REDACTED" in log_content

    # Get submission folder and verify metadata
    resp = get_submission_folder(server, user, job["_id"], submission_collection)
    assertStatusOk(resp)
    assert len(resp.json) == 1

    submission_folder = resp.json[0]
    metadata = submission_folder["meta"]

    # Verify stdout does not contain the secret value but contains the expected output
    stdout = File().load(metadata["stdout_file_id"], force=True)
    with File().open(stdout) as f:
        stdout_content = f.read()
    assert "my_secret_value" not in stdout_content.decode("utf-8")
    assert "SECRET_REDACTED" in stdout_content.decode("utf-8")
