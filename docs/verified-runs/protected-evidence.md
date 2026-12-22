# Protected check execution

Studio-managed named checks, generated properties, and mutation checks now run in
disposable Docker containers. The harness copies the source into a temporary image;
it does not mount the checkout, the Studio home, the Docker socket, or the host
filesystem. The runtime is non-root, read-only, without network or capabilities.
The harness inspects these settings before starting the test. A missing Docker
engine, image, or required setting fails verification. `ds verified-run start
--check-image IMAGE` selects an image with the target project's dependencies;
the default image contains Python 3.12, pytest, and Hypothesis and is built on
first use.

The Windows live probe in
`tests/install_checks/test_verified_run_protected_evidence.py` confirmed that
code in the container could not read or change a host sentinel. The Codex native
Windows sandbox on this machine still fails with `CryptUnprotectData`; this
Docker boundary applies to checks, not to a provider process.

The receipt signer in `core/verified_runs/receipts.py` binds a payload digest to
an exact work order and commit. Its key is stored outside the run workspace.
It does **not** establish a protected producer against a separate process with
the operator's OS account: that process can read the key. Accordingly the
feature admission flags `verified_independent_ai_review` and
`verified_real_run` remain closed until a producer with a separate authority
identity issues the receipts. A matching artifact generator string is still
only a recorded claim.

Isolation also does not prove that provider-written tests assert the right
behavior. The test can be weak or manipulate pytest's output. Contract review,
independent review, and the exact-tree binding remain necessary evidence.
