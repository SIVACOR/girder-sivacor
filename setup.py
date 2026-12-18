from setuptools import find_packages, setup

with open("README.md") as readme_file:
    readme = readme_file.read()

# >=5.0.19 is load-bearing. 5.0.19 is the first release carrying
# girder/girder#3934 ("Prevent concurrent chunk collisions", fixing #3925),
# which makes concurrent /file/chunk requests for one upload safe: progress is
# advanced with a database update instead of a save of a stale in-memory
# document, and a failed chunk's rollback truncates to the temp file's actual
# size rather than to the `received` its own copy happened to hold. Against
# 5.0.18 an aborted chunk deletes bytes another request wrote and counted, and
# the upload still finalises -- a file document reporting a size its blob
# cannot deliver. tests/test_girder_upload_race.py pins the fixed behaviour;
# see development_notes/08_girder_upload_race_plan.md.
girder_version = "5.0.19"
requirements = [
    "cryptography",
    f"girder>={girder_version}",
    "girder-async-routes>=0.1.3",
    f"girder-oauth>={girder_version}",
    f"girder-jobs>={girder_version}",
    f"girder-plugin-worker>={girder_version}",
    f"girder-user-quota>={girder_version}",
    "pandas",
    "pylibacl",
    "py-cpuinfo",
    "randomname",
    # The floor is load-bearing, not cosmetic. Each release fixed something this
    # plugin depends on:
    #   0.4.6 made tro-utils touch the GPG keyring only when signing, which is
    #   what lets non-signing hosts run without key material. Against 0.4.5 a
    #   host with no keyring raises KeyError(<fingerprint>) from TRO's
    #   constructor, on the first TRO step.
    #   0.5.0 requires the TRS @id to be an absolute IRI (or a compact IRI
    #   whose prefix is not trov) and honours the one our profile declares --
    #   0.4.x dropped a profile's @id on the floor and wrote a bare "trs", so
    #   every declaration this plugin produced identified its TRS by a
    #   reference that only resolves inside that one document.
    #   0.5.1 extends that rule to capabilities, so trov:warrantedBy names one
    #   by a compact or absolute IRI; it also reads schema:url when deriving a
    #   missing TRS @id, and describes the TRS with schema.org properties,
    #   which is the vocabulary our profile now uses.
    #   0.6.0 hashes an arrangement with several algorithms, hmac-sha256 among
    #   them, which every arrangement now uses. It must be on *every* host that
    #   loads a declaration, the manager's sign_tro included: 0.5.x reads one
    #   hash per artifact and re-saving drops the rest, inside a TRO it then
    #   signs.
    #   0.7.0 writes a creator that is the TRS as a bare reference to its @id,
    #   since trov:wasAssembledBy already defines it. We no longer pass a
    #   creator, so against 0.6.x the TRS would be defined twice, with
    #   different properties, which tro-checks rejects (node-defined-once).
    #   0.8.0 writes TROV 0.2: capability ids must be URLs rather than TROV
    #   terms, performances name an operating procedure and a command, and TRO
    #   attributes exist. It refuses to load a TROV 0.1 declaration, so a chain
    #   started on 0.7 cannot be finished on it (13-R2 of
    #   development_notes/13_trov_0_2_plan.md). The rc floor is for the feature
    #   branch only; production waits for 0.8.0 final (13-D4).
    "tro-utils>=0.8.0rc1",
]

setup(
    author="Kacper Kowalik",
    author_email="xarthisius.kk@gmail.com",
    # Declared at last, and the reason is `datetime.UTC` (3.11+): applying
    # ruff's UP017 across the codebase raises the floor, so the floor has to be
    # stated rather than inferred. 3.12 rather than 3.11 because that is what
    # actually runs -- the Dockerfile builds on `python:3.12-slim` and CI tests
    # 3.12 only, so anything lower has never been exercised.
    python_requires=">=3.12",
    classifiers=[
        "Development Status :: 2 - Pre-Alpha",
        "Natural Language :: English",
        "Programming Language :: Python :: 3",
    ],
    description="Girder Plugin implementing SIVACOR",
    install_requires=requirements,
    license="Apache Software License 2.0",
    long_description=readme,
    long_description_content_type="text/x-rst",
    include_package_data=True,
    keywords="girder-plugin",
    name="girder-sivacor",
    packages=find_packages(exclude=["test", "test.*"]),
    url="https://github.com/SIVACOR/girder-sivacor",
    version="0.5.0",
    zip_safe=False,
    entry_points={
        "girder.plugin": ["sivacor = girder_sivacor:SIVACORPlugin"],
        "girder_worker_plugins": [
            "sivacor = girder_sivacor.worker_plugin:SIVACORWorkerPlugin"
        ],
    },
)
