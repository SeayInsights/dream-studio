# Protected check execution

On Windows, Studio-managed named checks, generated properties, and mutation checks
use contained WSL bubblewrap runs by default. The harness stages a read-only source
snapshot and starts the check without network or access to Windows mounts. Missing
WSL, bubblewrap, cgroup containment, or required test dependencies fails the run.
Docker remains an explicit option on Windows and the default elsewhere. For Docker
checks, the harness copies the source into a temporary image;
it does not mount the checkout, the Studio home, the Docker socket, or the host
filesystem. The runtime is non-root, read-only, without network or capabilities.
The harness inspects these settings before starting the test. A missing Docker
engine, image, or required setting fails verification. `ds verified-run start
--check-image IMAGE` selects an image with the target project's dependencies;
the default image contains Python 3.12, pytest, and Hypothesis and is built on
first use.

The Windows live probes in
`tests/install_checks/test_verified_run_protected_evidence.py` and
`tests/install_checks/test_verified_run_provider_container.py` check both the
test-code and provider-process boundaries. The managed Claude Code adapter copies
ordinary workspace files into a contained provider runtime, runs the CLI there,
and imports validated regular files after it exits. On Windows, that runtime
defaults to WSL bubblewrap; Docker remains an explicit option. The default Docker
provider recipe pins Claude Code 2.1.331. Studio rebuilds a
locally tagged default image unless its recipe label matches the shipped recipe,
then resolves the tag once to an image ID, runs `claude --version` in that image
and refuses any other version, because a label is only a claim a local image
can carry. Every later container is created from that ID, so retagging after
validation cannot change what runs. The local Docker image store remains a
trusted prerequisite. The run fails closed if the boundary cannot start or
cleanup cannot be confirmed.
Provider stdout capture is capped at 4 MiB, 10,000 lines, and 256 KiB per
line; exceeding a cap stops the run. Stderr is held to that same 4 MiB
budget and then the run stops. The record keeps at most the final 3,500
characters of stderr, and only when the turn failed or timed out. The
provider container is created with logging driver `none`, so the Docker
daemon does not keep a second copy of either stream.

The receipt signer in `core/verified_runs/receipts.py` binds a payload digest to
an exact work order and commit. Its key is stored outside the run workspace.
That still does **not** make a matching artifact generator string independent
evidence. The feature admission flags `verified_independent_ai_review` and
`verified_real_run` remain closed until Studio owns and binds the observed
check and separate reviewer result to the exact tree. The Docker bridge permits
network egress and does not yet restrict destinations to provider APIs; this
remains a control gap, especially for host services exposed on the bridge.

The remaining harness path is to restrict provider egress to its model API,
run a separate reviewer under the same containment rule, and bind the checks
and review to the exact tree. Studio retains sole authority to admit or promote.
A separate service
identity is an optional stronger boundary if an unattended decision must also
resist arbitrary processes running as the operator; it is not required merely
to separate a contained provider child from the Studio parent.

Isolation also does not prove that provider-written tests assert the right
behavior. The test can be weak or manipulate pytest's output. Contract review,
independent review, and the exact-tree binding remain necessary evidence.
