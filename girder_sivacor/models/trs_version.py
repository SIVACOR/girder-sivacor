"""Every TRS profile this deployment has declared, immutable and numbered.

``sivacor.tro_profile`` is a mutable setting, which is fine for editing and
wrong for anything a TRO has to refer to later: once it changes, nothing says
what the system claimed about itself when an older TRO was signed. So every
value it takes is also recorded here, as the next version, and a submission is
pinned to the version current when it was submitted (TRACE issue #48).

Rows are inserted, never updated. The setting stays the place to edit the
profile; this collection is the log of what it was.

``sha256`` is taken over :func:`canonical_bytes`, the same serialization
tro-utils signs a declaration in, so a version can later be signed and
timestamped the way a TRO is without being re-encoded first.
"""

import datetime
import hashlib
import json

from girder.models.model_base import Model
from pymongo.errors import DuplicateKeyError


def canonical_bytes(profile):
    """The bytes a version's digest covers: tro-utils' signing serialization."""
    return json.dumps(profile, indent=2, sort_keys=True).encode("utf-8")


class TrsVersion(Model):
    def initialize(self):
        self.name = "sivacor_trs_version"
        # Unique, because record() numbers a version as latest + 1: two servers
        # recording at once must not both become version N.
        self.ensureIndices([("version", {"unique": True})])

    def validate(self, doc):
        return doc

    def latest(self):
        return self.findOne({}, sort=[("version", -1)])

    def record(self, profile):
        """Return the version holding ``profile``, recording it if it is new.

        Only the latest version is compared: a profile reverted to an earlier
        value is a new version, because what the system claims *now* has
        changed. Key order is not a change, since the digest sorts keys.
        """
        digest = hashlib.sha256(canonical_bytes(profile)).hexdigest()
        while True:
            latest = self.latest()
            if latest is not None and latest["sha256"] == digest:
                return latest
            doc = {
                "version": latest["version"] + 1 if latest else 1,
                "sha256": digest,
                "profile": profile,
                "created": datetime.datetime.now(datetime.UTC),
            }
            # insert_one rather than save(): save() re-raises a duplicate key
            # as a generic ValidationException, which is not the error to retry.
            try:
                self.collection.insert_one(doc)
                return doc
            except DuplicateKeyError:
                # Another server took this number first; re-read, since it may
                # have recorded the very same profile.
                continue

    def find_version(self, version):
        return self.findOne({"version": version})
