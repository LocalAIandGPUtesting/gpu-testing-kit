# v0.2 — reliability and hardware validation

This update is deliberately limited to the GPU sweep path. NPU/iGPU scheduling
and other inference backends are future work. Original example measurements are
preserved as historical evidence; results must be reproduced on the new code.

## Changes you should notice

- Known-answer failures stop the sweep before measuring speed. The counting
  test also checks every number (including truncated output prefixes). A failed
  answer does not by itself prove hardware failure: stock must pass first.
- Natural-language similarity is informational. The older similarity options
  are accepted for command-line compatibility but no longer abort a test.
- Reference settings are stated in logs and CSV output. The reference
  normally retains the requested memory offset and fixed power limit.
  `--factory-baseline` uses zero reference memory offset and checks the
  actual factory default power limit (the sweep never sets it). Clear any
  existing external clock locks and tuning first; the tool cannot independently
  read back the entire configured voltage/frequency curve.
- All suite order modes measure the reference first. Interleaved alternates
  candidate extremes; random shuffles candidates with the supplied seed.
  `--recheck-baseline` adds a measured final reference. With a single
  candidate this is A/B/A (not A/B/A/B).
- The sweep captures observable initial GPU state, requests a zero-offset
  curve reset during recovery, releases core locks it applied, checks command
  success and checks configured/enforced power limits. It does **not** restore
  an arbitrary prior tune. It deliberately leaves the power limit and existing
  logon jobs unchanged. A failed recovery means a nonzero exit code.
- NVIDIA selection is conservative: refuse more than one NVIDIA GPU rather
  than tune the wrong one. HWiNFO sensor readings must come from one NVIDIA
  GPU group. If the name is ambiguous, identify the exact group in HWiNFO and
  use `--hwinfo-gpu-group "exact name"`.
- The configurable `--max-gpu-temp` (default 85 C) checks the core temperature
  before tuning and during the short verification workload. During a measured
  non-streamed API request, the check is made when the request returns. This
  is **not** an instantaneous hardware cutoff; driver/hardware protections
  still matter. A hard driver crash, killed process or stalled server can
  prevent safe recovery.
- Strata engine timings are accepted only for an identified request (exact
  ID if available, otherwise unique timestamp/token match). No ambiguous newest
  record fallback is used. Leave the server idle except for the benchmark.

## Reading new CSV columns

| Field | Meaning |
|---|---|
| reference_profile | Factory-reference request or stock-core reference at the configured memory offset and power limit. |
| step_status | passed = requested workload completed and correctness gate passed; failed = test stopped in this step; incomplete = step not completed; unverified = QA intentionally skipped. |
| recovery_status | Reset command/confirmation and power limits checked, or failure/unverified; not a complete hardware readback. |
| comparison_eligible | 1 only for eligible comparisons with a passed reference and step, successful recovery, no detected workload/acceptance drift, and completed recheck if requested. 0 is diagnostic only; percentage deltas are blanked. Check individual metric availability and sample counts as well. |
| wall_s_median/min/max | Client elapsed time for a single request, from request start until the response is received. Not a whole agent task. Compare like-for-like output lengths. |
| output_tokens_median | Median response completion tokens, for checking comparable work. |
| decode_metrics_n | Number of runs with matched engine decode timings. |
| request_gpu_energy_j_median / _n | Approximate GPU joules integrated over the request, including idle/low-load samples; number of usable estimates. |
| request_cpu_package_energy_j_median / _n | Approximate CPU-package joules and usable sample count; excludes other system components. |

The old busy-sample power and estimated decode tokens/joule columns remain for
continuity. They do not measure whole-system energy. The new estimates integrate
one-Hz hardware readings over the client wall-clock request interval using
monotonic timestamps; short requests, unavailable sensors and long sampling
gaps can leave energy blank. Samples also record their offset from request
start and whether they fall inside the request. Use a wall-socket power meter
if whole-machine energy is required.

## Software checks (no GPU required)

From the repository root, with Python 3.11 or newer:

    python -m unittest discover -s tests -v
    python scripts/bench_suite.py undervolt --steps 8 --order interleaved --recheck-baseline --dry-run
    python scripts/undervolt_sweep.py --factory-baseline --dry-run

Tests simulate API replies and hardware commands: they do not apply settings.
The dry run reads hardware information if available, never changes settings
or sends inference requests.

## Windows validation before release

Use a separate checkout of the development branch. Keep the current known-good
kit, tuning profile and experiment reports backed up. Save your work. Verify
that the original setup can be restored manually and that any scheduled logon
tuning is understood. Do not run a sweep on production workloads.

1. Run the software checks above. Start HWiNFO and Strata; stop unrelated work.
   Check that dry-run reports the intended card, reference, planned order and
   correct paths. For a factory-reference experiment first reset existing
   tuning and confirm the default power limit; don't use example values
   blindly.
2. On the previously tested RTX 3060 setup, preview a short repeat of the
   historical stock-core reference and known tuned setting. Enter the actual
   configured power limit, memory offset and tool path:

       python scripts/bench_suite.py undervolt --steps 8 --core-mhz 2050 --mem-offset 700 --power-limit 187 --order interleaved --recheck-baseline --skip-realistic --skip-long --runs 3 --dry-run

   The numerical values are the owner's historical example, **not advice for
   another card**. Proceed with the same command excluding `--dry-run` only
   after verifying the settings and prerequisites for that particular card.
3. Confirm the log records reference → uv8 → baseline-check, QA results,
   appropriate power and clocks, and resets the memory offset to zero at exit.
   Check measured voltage/cap and sensor names rather than assuming exact
   settings. Review the new summary's step status, eligible comparisons,
   wall-time and energy estimates; blank metrics may indicate an engine
   timestamp or telemetry compatibility issue.
4. Repeat a deliberately read-only dry run and test Ctrl+C during a supervised
   run on the reference configuration. Verify recovery and the exit code; use
   the documented manual reset if needed. Do not deliberately force unstable
   clocks or overheating just to exercise error handling.
5. Re-run a factory-reference comparison separately and then longer workloads.
   Confirm that returned outputs are correctly formed and report min/max,
   repetitions, and measured settings. Do not merge the development branch
   until the Windows results and rollback have been reviewed.

The automated tests cover software logic only. Real NVML, NVAPI, HWiNFO and
Strata behaviour requires an actual Windows/NVIDIA machine.
