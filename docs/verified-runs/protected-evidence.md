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
That does **not** protect it from the current provider process, which runs with
the operator's OS account and can read the key and evidence store. A matching
artifact generator string is still only a recorded claim. The feature admission
flags `verified_independent_ai_review` and `verified_real_run` remain closed.

The harness path is to contain the whole provider process, including any tools
and subprocesses it starts, so it cannot write the target checkout, Studio's
evidence store, or the receipt key. Studio must run the checks, launch a separate
reviewer under the same containment rule, bind their observed results to the
exact tree, and retain sole authority to admit or promote through the harness.
The provider still needs controlled
network access to its model API. A live probe must demonstrate the file and
promotion boundary before either flag can become verified. A separate service
identity is an optional stronger boundary if an unattended decision must also
resist arbitrary processes running as the operator; it is not required merely
to separate a contained provider child from the Studio parent.

Isolation also does not prove that provider-written tests assert the right
behavior. The test can be weak or manipulate pytest's output. Contract review,
independent review, and the exact-tree binding remain necessary evidence.
