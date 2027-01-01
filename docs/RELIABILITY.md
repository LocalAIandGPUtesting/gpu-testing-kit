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
| comparison_eligible | 1 only for eligible comparisons with a passed reference and step, successful recovery, no detected workload/acceptance drift, no truncated output in the candidate, reference or recheck for that workload, no context-size mismatch, and completed recheck if requested. 0 is diagnostic only; percentage deltas are blanked. Check individual metric availability and sample counts as well. |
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

## v0.2 final polish — task completion and context reporting

Two reporting fixes were added after the independent review of the Phase E
validation data. Both entry points (`undervolt_sweep.py` and `bench_suite.py`)
produce the new fields through the shared helpers; existing CSV column names
and meanings are unchanged, and all raw measurements are preserved.

### FIX 1 — truncated realistic responses and task-completion status

The E04 review found that all six realistic code responses had hit the 700-token
output limit and most failed a Python syntax check, yet the rows were still
marked comparison-eligible. The long-term objective is measuring *successful
task completion* time and energy, not only tokens per second, so:

- Realistic workloads (`prose`, `code`, `longctx_decode`) now record a `truncated`
  flag on each request row when the API reports `finish_reason=length`.
- The summary reports `truncated_runs` (e.g. `2/2`) and a `task_completion`
  status per step/workload:
  - `truncated` — at least one response hit the token limit;
  - `completed-unverified` — responses ended normally but correctness was not
    independently verified (`finish_reason=stop` does **not** prove a correct
    answer; similarity is diagnostic only);
  - `verified` — every reported QA answer passed its known-answer check, or
    every measured count prefix passed with the step correctness gate passed;
  - `failed` / `unverified` — a counting or known-answer check failed or
    verification was incomplete/skipped;
  - `termination-unverified` — a realistic response did not report `stop`
    or `length`; `invalid-code` — a normally stopped code response failed
    static syntax checking. Both suppress the affected and reference comparisons;
  - `not-applicable` — task completion does not apply to that workload.
- Truncated output suppresses that workload's comparison: percentage changes are
  blanked and the rows become diagnostic, while timing, power, energy and the
  generated text are all preserved. A truncated candidate makes only *that*
  candidate ineligible; a truncated baseline (or baseline recheck) makes all
  candidates for that workload ineligible.
- The counting benchmark's token limit and the one-token long-context prefill
  are intentional limits, not truncations, and remain fully eligible.
- Generated code answers are statically checked with `ast.parse`
  (`code_syntax_ok` on the request row, `code_syntax_pass` in the summary).
  A single complete Markdown Python code fence is removed before parsing.
  Syntax validity does not establish functional correctness. Generated code
  is never executed.
- The default realistic output allowance rose from 700 to **2000 tokens** in
  both entry points; `--realistic-tokens` still overrides it. The longer budget
  can increase run duration. If 2000 tokens still truncates, report the
  limitation — do not keep raising the budget without owner approval.

### FIX 2 — requested versus actual context

The E05 review found 2587-token prompts described against a 4096-token target
(≈37 % short): the context generator estimates ≈3.3 characters per token and
does not match the model's tokenizer. The estimate is kept (no new tokenizer
dependency), but the reporting is now truthful:

- `context_target` remains in the data but means the *requested* target.
- The summary reports the API's actual prompt token counts:
  `prompt_tokens_min`, `prompt_tokens_median`, `prompt_tokens_max`,
  `prompt_tokens_n` (number of measured prompts), `prompt_read_median`
  (newly processed tokens), `prompt_reused_max` and `prompt_reused_n`
  (maximum reused tokens and number of readings), where the API exposes them;
  `prefill_cache_state` (`cold`, `cached`, `mixed` or `unknown`),
  `context_diff_pct` (actual vs requested, percent) and `context_mismatch`
  (1 when any measured prompt differs from its target by more than 10 %).
- Missing token-count information stays blank (`""`) plus a
  `prompt token counts unavailable` flag including usable sample count —
  never invented zero. A partial group cannot confirm target agreement.
- A mismatch or missing prompt counts in a candidate, baseline or required
  recheck keeps raw data but prevents the affected requested-context
  comparison. Mixed cache states or comparisons of known cold versus cached
  groups are also diagnostic. Unknown cache state is reported, not assumed
  cold. An observation at the actual measured context size may be reported
  separately with these qualifications.
- Additional context is never silently generated to reach the target.
  Tokenizer-aware context generation is a future development item.

### Energy scope (unchanged, restated)

GPU plus CPU-package joules are **component energy**, not whole-system
electricity. CPU-package readings can include other package activity, not
exclusively AI work. The validated test configuration ran an RTX 3060 headless
(no monitor) with the Intel iGPU driving a 4K display, while Strata used both
CPU and GPU resources (CPU-side MoE processing). This documents that validated
setup, not a requirement for every installation.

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
