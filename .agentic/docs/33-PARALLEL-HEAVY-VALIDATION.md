# Bounded parallel heavy validation

AWF 1.9.6 validates exact reviewed candidates without provider mutation.

## Frozen execution identity

Version 4 plans bind candidate, cwd, executables, commands, bounds, resources, determinism, isolation, environment and credential stripping.

Trusted attestation proves reviewed HEAD/tree cleanliness. Isolated Git ignores ambient configuration, attributes and replacements. Execution archives the exact tree; independent path, mode, blob-ID, and content inventories must match. Windows retains its handle/DACL seal through the complete child execution interval. POSIX permissions and pre-exec hashes cannot exclude mutation by the owning UID, so Linux snapshot qualification is governed-skipped with the explicit reason `same-owner snapshot mutation exclusion is unavailable for the complete child execution interval`; it never reports that tree immutable or silently passes. Targets and isolation flags are reviewed and fenced; `shell=False` remains mandatory.

POSIX venv interpreter links must keep every hop and pinned regular target inside the venv or controller base-interpreter prefixes. Leave-and-return chains, parent aliases, arbitrary links and Windows reparse aliases remain refused.

Version 6 binds plan/provider review to repository, PR, reviewer, approved commit and authorization digest; reauthentication precedes dispatch and each locked launch. Clock or authority failure rejects and cancels later launches. Local `APPROVE` authorizes nothing.

## Broker lease and serial fallback

Parallel execution requires:

1. fresh capacity bound to the plan, config, and candidate;
2. configured and observed worker, heavy/GPU, engine, and named-resource capacity;
3. a broker lease bound to the complete request digest;
4. a positive fence covering dispatch, snapshotting, retries, timeouts, startup, cleanup, readers, and terminal barrier;
5. exact release after every partition terminates.

Zero capacity starts no child. All broker-enabled work needs an exact lease. Serial fallback needs a separate grant. Stale-fence release failure blocks work; execution-fence release failure keeps `FAIL`. Capacity observations never grant resources.

Any `parallel_available: false` engine caps dispatch and broker requests to one slot. Partial/failed cleanup cancels queued launches under the gate and retains the lease until termination is established; the run fails.

The broker validates fields, quantities, resources, monotonic fences and engine identity/slots. Microsecond expiry covers acquisition through the request and validation margin. A live guard terminates expired work. OS-locked state is fsynced; malformed state fails closed.

## Process and credential containment

Each target receives a new deterministic environment made only from reviewed normalized values, forced Python user-site and UTF-8 controls, and the reviewed seed/attempt additions. It never inherits the host environment. The bound strip set covers provider/GitHub credentials, Python module-search variables, and validated `execution.child_env_strip_extra`; that config list must exactly equal the plan list. Target values cannot redefine a stripped or forced name.

Native macOS refuses before execution: `HEAVY_VALIDATION_UNSUPPORTED_HOST`; use Windows or Linux. The CLI reports `REJECTED` (exit 2), without PASS, qualification evidence or successful empty workloads. Required checks remain unmet, never silently skipped. `/dev/fd` simulation cannot establish native macOS support.

| macOS capability | Status |
| --- | --- |
| Heavy validation | Unsupported; use Windows or Linux. |
| Release publishing | Unsupported per AWF-189; use Windows or Linux. |
| Other operations | As documented; no broader host qualification implied. |

Supported POSIX children use a new process group. Linux uses sealed `memfd`; its no-memfd fallback rehashes an owner-only, unlinked read-only descriptor before `/dev/fd` execution. On Windows, a trusted launcher accepts one bounded ASCII argv/environment record, enters a kill-on-close Job Object, then starts work. Setup failure prevents workload launch. Timeout/cancellation terminates the tree; incomplete cleanup prevents PASS.

## Evidence and gate consumption

Results record authorization, checkout/snapshot proof, fenced artifacts, input pins, admission/release, determinism, resources/isolation, bounded output and cleanup; sorted partition terminal records and a timestamp-free serial-equivalence digest.

Production requires external result, receipt and controller-held key paths. Exclusive creation, fsync and verification protect canonical results and HMAC-SHA256 receipts; overwrite and tampering fail. Rejections attempt signed evidence.

Consumers require:

- `status` is `PASS`;
- `all_partitions_terminal` is true;
- completed count equals scheduled count;
- every partition is `PASS`;
- process-tree cleanup is complete;
- an acquired lease was released with the same fence;
- the result remains bound to the current candidate tuple.

The result always states `execution_authority: false`.

## Templates and focused regression

Start from:

- `.agentic/templates/heavy-validation-plan.json`
- `.agentic/templates/heavy-validation-review.json`
- `.agentic/templates/heavy-validation-capacity.json`

Replace placeholders; compute independent pins. `run_heavy_validation.py` requires GitHub identity, three result/receipt flags and, for enabled brokers, `--broker-state` plus pinned capacity. Adapters `command`, `python-unittest`, `pytest`, `matlab`, and `wolfram` enforce structured argv. Keep secrets outside checkouts and records.

Run synthetic regression:

```powershell
python -B -m unittest discover -s .agentic/tests -p test_heavy_validation.py -v
```

Regression includes real POSIX venv links, leave-and-return escape refusal, the non-memfd descriptor fallback, the governed POSIX snapshot skip, races, leases, authority, containment, tampering, cancellation, adapters, credentials, caps, and bounds. `self_test.py` records the named POSIX snapshot skip and reason; it is never a silent pass. AWF-256 tests simulated refusal and real-Darwin integration; other hosts explicitly skip native qualification.

Durable lease quarantine, recovery and launch artifact receipts follow [five-slot acceleration](36-FIVE-SLOT-ACCELERATION.md).
