"""Girder access for remote celery workers.

SIVACOR tasks used to reach into ``girder.models`` directly, which pinned every
worker to the server's MongoDB and assetstore. Everything in here goes through
the REST API instead, so a worker only needs to be able to talk HTTP to Girder.

The API URL and the token ride along in the celery message headers that
``girder_worker`` attaches to every task (see
``girder_worker.app.girder_before_task_publish``); :func:`SIVACOR.submit_job`
seeds them with an admin-scoped token so the worker can act on the submission
collection.
"""

import io
import json
import logging
import os

from girder_client import GirderClient, HttpError

logger = logging.getLogger(__name__)

#: Read/write granularity when shuffling file contents around. Girder used to
#: hand us ``SettingKey.FILEHANDLE_MAX_SIZE`` for this; a remote worker has no
#: business asking the server how big its own buffers should be.
CHUNK_SIZE = 8 * 1024 * 1024


def _request_value(task, name):
    """Read a ``girder_worker`` header off a celery task request.

    Real workers get message headers promoted onto ``task.request`` by celery.
    Eager tasks (i.e. the test suite) never go through the publish path, so
    there the headers are only reachable as a plain dict.
    """
    value = getattr(task.request, name, None)
    if value is None:
        value = (getattr(task.request, "headers", None) or {}).get(name)
    return value


class GirderApi:
    """The subset of Girder that the submission pipeline actually needs."""

    def __init__(self, api_url, token=None, api_key=None):
        self.client = GirderClient(apiUrl=api_url)
        if token:
            self.client.setToken(token)
        elif api_key:
            self.client.authenticate(apiKey=api_key)
        else:
            raise ValueError("No Girder token or API key available for this worker.")

    @classmethod
    def for_task(cls, task):
        """Build a client from the celery headers attached to ``task``."""
        api_url = _request_value(task, "girder_api_url") or os.environ.get(
            "GIRDER_API_URL"
        )
        if not api_url:
            raise RuntimeError(
                "No Girder API URL available; the task was published without a "
                "girder_api_url header and GIRDER_API_URL is unset."
            )
        return cls(
            api_url,
            token=_request_value(task, "girder_client_token"),
            api_key=os.environ.get("GIRDER_API_KEY"),
        )

    # -- settings ---------------------------------------------------------

    def settings(self, keys):
        """Fetch several system settings in one round trip."""
        return self.client.get("system/setting", parameters={"list": json.dumps(keys)})

    def trs_version(self, version):
        """One recorded version of the TRS profile, as pinned on a submission."""
        return self.client.get(f"sivacor/trs/{version}")

    def public_settings(self):
        """The settings Girder and SIVACOR expose to anyone, admin or not."""
        return self.client.get("system/public_settings")

    # -- jobs -------------------------------------------------------------

    def job(self, job_id, include_log=False):
        return self.client.get(
            f"job/{job_id}", parameters={"includeLog": include_log}
        )

    def update_job(self, job_id, log=None, status=None):
        params = {}
        if log is not None:
            params["log"] = log
        if status is not None:
            params["status"] = status
        return self.client.put(f"job/{job_id}", parameters=params)

    def heartbeat(self, job_id):
        """Check in with the server on behalf of a running submission.

        Tells it this worker is still alive, and returns what it says back --
        ``{"heartbeat": ..., "status": <job status>}``. The status is how a
        running container learns it has been cancelled; see
        :class:`~girder_sivacor.worker_plugin.lib.CancelWatcher`.

        Best effort on purpose: a submission that is running fine should not be
        killed off because one heartbeat request lost a race with a Traefik
        restart. Missing several in a row is what the reaper acts on.

        Returns:
            The response dict, or ``None`` if the server could not be reached.
            ``None`` means *unknown*, never *cancelled* -- callers must not read
            a failed check-in as an answer.
        """
        try:
            return self.client.post(f"sivacor/heartbeat/{job_id}") or {}
        except Exception:
            logger.warning("Heartbeat failed for job %s", job_id, exc_info=True)
            return None

    def claim(self, job_id, queue):
        """Record server-side that ``queue``'s worker has taken this submission.

        The autoscaler reads this to tell a *spent* worker from an available one
        (D8). Best effort, like the heartbeat: failing to record it means the
        controller keeps counting this instance as capacity, which delays the next
        submission -- bad, but never worth failing a submission that is otherwise
        fine. The next tick self-corrects if a later call succeeds.
        """
        try:
            self.client.post(
                f"sivacor/claim/{job_id}", parameters={"queue": queue}
            )
            return True
        except Exception:
            logger.warning(
                "Could not record worker queue %s for job %s", queue, job_id,
                exc_info=True,
            )
            return False

    def record_execution(self, record):
        """Store a permanent, anonymous record of how a submission ran.

        Sent as a JSON body rather than query parameters because the record is
        a nested document. The server re-filters it against an allow-list, so
        this call cannot widen what ends up stored.
        """
        return self.client.post(
            "sivacor/execution_record",
            data=json.dumps(record),
            headers={"Content-Type": "application/json"},
        )

    def record_outcome(self, job_id, code, detail=None, step=None):
        """Tell the server why this submission failed, for usage accounting.

        A separate call from :meth:`record_execution` on purpose. That endpoint
        is anonymous by design and says so; this one names a job, and therefore
        a person. The two carry the same failure code and it would be tempting
        to send it once -- but a reader who trusted the anonymity contract would
        then be wrong, and a refactor honouring it would break billability
        silently.
        """
        parameters = {"code": getattr(code, "value", code)}
        if step is not None:
            parameters["step"] = step
        if detail is not None:
            # Optional on the wire, so a worker newer than its server does not
            # 400 on a parameter the server has never heard of. A server newer
            # than its worker simply gets no detail and collapses alerts on the
            # code alone, which is coarser and still correct.
            parameters["detail"] = str(detail)
        return self.client.put(f"sivacor/outcome/{job_id}", parameters=parameters)

    def record_failure(self, job_id, failure):
        """Put a step's traceback somewhere other than the job log.

        ``failure`` is :func:`girder_sivacor.errors.failure_record`'s output.
        The server re-filters it -- this side builds, it does not decide.

        Sent as a body rather than as parameters because ``frames`` is a list
        and a query string serialises one by iterating it, which is the same
        trap ``build_submission_chain`` documents for ``kwargs``.

        ``json=``, not :meth:`record_execution`'s ``data=`` plus a header:
        girder-client's ``post`` takes ``headers`` but its ``put`` does not.
        The TypeError that raised was swallowed by the caller's best-effort
        ``except``, so until this was fixed no worker-side traceback ever
        reached this field.
        """
        return self.client.put(f"sivacor/failure/{job_id}", json=failure)

    # -- collections, groups and access -----------------------------------

    def _find_collection(self, name):
        # The collection endpoint only offers a text search, which needs a text
        # index and matches loosely, so filter by exact name ourselves. There
        # are only ever a handful of collections.
        for collection in self.client.listCollection():
            if collection["name"] == name:
                return collection
        return None

    def find_or_create_collection(self, name):
        if collection := self._find_collection(name):
            return collection
        return self._create_unique(
            lambda: self.client.createCollection(name, public=True),
            lambda: self._find_collection(name),
        )

    def _find_group(self, name):
        groups = list(
            self.client.listResource("group", {"text": name, "exact": True}, limit=1)
        )
        return groups[0] if groups else None

    def find_or_create_group(self, name):
        if group := self._find_group(name):
            return group
        return self._create_unique(
            lambda: self.client.post(
                "group", parameters={"name": name, "public": True}
            ),
            lambda: self._find_group(name),
        )

    @staticmethod
    def _create_unique(create, find):
        """Create a uniquely-named resource, tolerating a concurrent creator.

        Two submissions starting at once both look, both find nothing, and both
        create; Girder rejects the second with a validation error. Whichever
        one landed first is the answer either way. The model-level calls this
        replaced took ``reuseExisting=True`` and had no such window.
        """
        try:
            return create()
        except HttpError as exc:
            if exc.status != 400:
                raise
            if existing := find():
                return existing
            raise

    def grant_group_access(self, collection_id, group_id, level):
        """Add a group to a collection's ACL, leaving existing entries alone."""
        access = self.client.get(f"collection/{collection_id}/access")
        groups = access.setdefault("groups", [])
        if any(str(entry["id"]) == str(group_id) for entry in groups):
            return
        groups.append({"id": str(group_id), "level": level})
        self.client.put(
            f"collection/{collection_id}/access",
            parameters={"access": json.dumps(access)},
        )

    def grant_user_access(self, folder_id, user_id, level):
        access = self.client.get(f"folder/{folder_id}/access")
        users = access.setdefault("users", [])
        for entry in users:
            if str(entry["id"]) == str(user_id):
                return
        users.append({"id": str(user_id), "level": level})
        self.client.put(
            f"folder/{folder_id}/access", parameters={"access": json.dumps(access)}
        )

    # -- folders and items -------------------------------------------------

    def folder(self, folder_id):
        return self.client.getFolder(folder_id)

    def folder_exists(self, folder_id):
        """Whether Girder still has this folder.

        Exists to tell "the submission was deleted underneath us" apart from
        every other reason an HTTP call can fail. A researcher may cancel a run
        and delete it inside the seconds the write-back takes, and the
        difference between that and a genuine bug is not readable from the
        error Girder returns -- but it is readable from whether the folder is
        still there.

        **A deleted folder is a 400, not a 404.** Girder's ``modelParam``
        raises a *validation* error for an id that resolves to nothing, so the
        body reads ``No such folder: <id>`` under a 400. Both are accepted here
        because relying on which one is a distinction upstream never promised.

        Anything else -- a timeout, a 502, a Traefik restart -- answers
        ``True``. Unknown is deliberately treated as "still there", so a
        transient outage can never be misreported as the user having deleted
        their own submission.
        """
        try:
            self.client.getFolder(folder_id)
            return True
        except HttpError as exc:
            return exc.status not in (400, 404)
        except Exception:
            logger.warning(
                "Could not check whether folder %s still exists",
                folder_id,
                exc_info=True,
            )
            return True

    def create_folder(self, parent_id, name, parent_type="collection", public=False):
        return self.client.createFolder(
            parent_id, name, parentType=parent_type, public=public
        )

    def set_folder_metadata(self, folder_id, metadata):
        return self.client.addMetadataToFolder(folder_id, metadata)

    def item(self, item_id):
        return self.client.getItem(item_id)

    def move_item(self, item_id, folder_id):
        return self.client.put(
            f"item/{item_id}", parameters={"folderId": str(folder_id)}
        )

    def find_child_item(self, folder_id, name):
        items = list(self.client.listItem(folder_id, name=name, limit=1))
        return items[0] if items else None

    def item_files(self, item_id):
        return list(self.client.listFile(item_id))

    def annotate_item_type(self, file_obj, item_type):
        """Tag the item owning ``file_obj`` so editor tooling can find it."""
        item = self.item(file_obj["itemId"])
        if "type" not in item.get("meta", {}):
            self.client.addMetadataToItem(item["_id"], {"type": item_type})

    # -- files -------------------------------------------------------------

    def file(self, file_id):
        if not file_id:
            return None
        try:
            return self.client.getFile(file_id)
        except HttpError as exc:
            if exc.status == 404:
                return None
            raise

    def download_file(self, file_id, dest):
        """Download to a path or an open file-like object."""
        self.client.downloadFile(file_id, dest)

    def file_chunks(self, file_id):
        return self.client.downloadFileAsIterator(file_id, chunkSize=CHUNK_SIZE)

    def upload_file(
        self,
        folder_id,
        path,
        name=None,
        mime_type=None,
        item_type=None,
        progress=None,
    ):
        """Upload a local file, optionally reporting progress as it goes.

        ``progress`` is ``girder_client``'s ``progressCallback``: it is handed a
        ``{"current": ..., "total": ...}`` dict once per 64 MiB chunk. It is the
        only seam this call has -- ``uploadFileToFolder`` otherwise blocks for
        the whole transfer -- and a multi-gigabyte package makes that silence
        long enough for the reaper to fail a healthy submission. See
        :class:`~girder_sivacor.worker_plugin.lib.ProgressBeat`.
        """
        file_obj = self.client.uploadFileToFolder(
            folder_id,
            path,
            filename=name,
            mimeType=mime_type,
            progressCallback=progress,
        )
        if item_type:
            self.annotate_item_type(file_obj, item_type)
        return file_obj

    def upload_bytes(self, folder_id, data, name, mime_type=None, item_type=None):
        file_obj = self.client.uploadStreamToFolder(
            folder_id, io.BytesIO(data), name, len(data), mimeType=mime_type
        )
        if item_type:
            self.annotate_item_type(file_obj, item_type)
        return file_obj

    def replace_file(self, file_id, path):
        """Overwrite an existing file's contents from a local path."""
        size = os.path.getsize(path)
        with open(path, "rb") as fp:
            return self.client.uploadFileContents(file_id, fp, size)


def dump_to_zip(chunks, zipf, arcname):
    """Stream an iterator of byte chunks into a zip archive member."""
    with zipf.open(arcname, "w") as dest:
        for chunk in chunks:
            dest.write(chunk)
