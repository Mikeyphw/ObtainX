# FINAL-ACCEPTANCE-02 — Resumable evidence sessions

The host-side Python tool extends FINAL-ACCEPTANCE-01 without modifying the app, release gate or required workflows. It never installs, signs, dispatches or publishes anything. Use the exact clean checkout of the signed candidate, independently supplied certificate SHA-256, and private owned 0700 state parent outside the checkout. Every command revalidates candidate and current hosted provenance. Source or candidate change requires a new session.

`python3 -B -P scripts/ci/final_acceptance_session.py --help` lists the actual arguments. Use common arguments `--head SHA --candidate DIR --expected-cert SHA256 --session DIR` before each action. `init` creates the session; `status` resumes and verifies its journal. `guide --output FILE` exports eleven device lanes, provider inventory/checks, historical promise IDs and reference digests. `template device --output FILE` (also `provider` and `audit`) exports the current matrices with session/candidate bindings. Output parents must be owned mode 0700, output files exclusive mode 0600. Interrupted initialization without committed genesis is refused; use a new directory.

## Observations

`probe-device --lane physical-system --serial SERIAL --ack I_AUTHORIZE_READ_ONLY_DEVICE_PROBE --apk app-arm64-v8a-normal-release.apk` verifies SDK, ABI, emulator flags, user-0 package path and exact installed base APK bytes against the verified signed candidate. It rechecks profile/path/device state, records a salted serial fingerprint, and never changes the device. Permission denial, split candidate, incompatible lane, drift or digest mismatch refuses. Runtime behavior cannot be inferred from this probe.

Perform separately authorized fixture tests using the actual production app and guide. Use the existing device and provider observation schemas in `r12_device_evidence.py` and `final_acceptance_campaign.py`. Include `session_id`, `device_probe_sha256` and exact `candidate_package_state` from the private probe event in each observation. PASS/FAIL rows also require the probe hash; provider rows require a `live-providers` probe. Observations must follow the probe timestamp and contain distinct diagnostic receipts or sanitized logs, not assertion-only screenshots. All lane checks must be present for a PASS/FAIL row. Unavailable fixtures remain pending or unsupported.

`probe-provider` takes `--provider-repo`, `--branch`, `--workflow`, `--run-id`, `--run-attempt`, `--artifact-id`, `--provider-head`, `--ack I_AUTHORIZE_PINNED_PROVIDER_PROBE`, optional `--download-verify`. It uses the existing exact pinned provider route, rechecking identity after the optional bounded download. Private identifiers remain in private events. Host GitHub Actions evidence is not signed-app provider acceptance.

## Import and resume

Copy a template to an incoming file, retain identity fields, replace only rows to import. `import device --matrix FILE --evidence-dir DIR` (also `provider`/`audit`) validates the resulting matrix using existing validators. Use sanitized files with simple basenames, exact SHA-256 references. Source evidence is read without following symlinks and copied to private exclusive storage. `--supersede 'specific review reason'` corrects reviewed rows while preserving and revalidating historical evidence. Reviewed rows cannot regress to pending. Independent current rows cannot reuse evidence bytes. Identical imports adopt the committed event without duplication.

The session uses a private nonblocking lock, exclusive atomic publication, contiguous digest-chained events, bounded files/storage, and cleanup of uncommitted owned staging evidence after committed snapshots are verified. Missing events, changed evidence, stale candidates and concurrent owners refuse. The hash chain is not a signature or protection against a malicious owner rewriting the whole session; independently retain the returned tip hash. A crash after publication is reconciled by reopening, not by promoting pending files.

Export complete matrices with `template` for independent review with the original campaign and the private session `evidence` directory. Dashboard counts are recorded statuses, not acceptance. Physical/device/provider acceptance, linguistic checks, semantic review of 139 promises, release-mode builds, signing and publication remain independent gates.

## Termux compatibility

Atomic no-replace publication uses Linux/Android `renameat2(RENAME_NOREPLACE)` where available, with a hard-link fallback on compatible systems. If neither safe primitive is available the operation refuses, never overwrites an existing entry, and removes the uncommitted staging file. Native apply runs the acceptance-session, acceptance-campaign and R12 contract tests; the comprehensive repository suite remains an independent hosted/source qualification gate.
