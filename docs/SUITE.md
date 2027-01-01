# Benchmark suite — `bench_suite.py`

Wraps `undervolt_sweep.py` and adds a **memory-offset
sweep**, a **core-clock sweep**, and **step-order control** so temperature drift
doesn't ride along with the tuning effect. Same workloads, telemetry, correctness
checks and output format as the undervolt sweep.

## Sweeps

    python bench_suite.py undervolt --dry-run     # stock voltage, then -5/-10/-15 %
    python bench_suite.py memory    --dry-run     # offsets 0,+100,+200,+300,+400,+500,+700
    python bench_suite.py core      --dry-run     # clocks 1500,1650,1800,1950,2050 MHz
    python bench_suite.py all       --dry-run     # all three, stops on first failure

Drop `--dry-run` to run for real (Administrator terminal).

## Step order (the drift control)

    --order sequential     # baseline first, then steps in order (default)
    --order interleaved    # baseline first, then alternate candidate extremes
    --order random         # baseline first, then seeded candidate shuffle
    --order-seed 1         # reproducible random order

Every row records `order_index`, so you can reconstruct the actual sequence.
A short reference probe (no benchmark rows) measures voltage/clock first.
Every measured sequence now starts with the baseline, regardless of candidate order.
Add `--recheck-baseline` to re-measure the same reference at the end (A/B/A for one
candidate); a >3% count-speed move logs a drift warning, and comparisons with
detected workload drift or acceptance drift are ineligible.

For a full factory-reference comparison, clear external locks and tuning first
and use `--factory-baseline` (requires the card's default power limit and uses zero
reference memory offset). Otherwise the reference is a stock-core profile at
the selected memory offset and power limit.

## Core-clock sweep safety

- Clocks **≤ stock** are locked with `nvidia-smi -lgc <c>,<c>` (released with
  `-rgc` before the next step and on restore).
- Clocks **> stock** are an **OVERCLOCK** — the script warns and applies them via
  the curve tool at the measured peak voltage. Treat these as riskier.
- The busy-sample clock filter scales to the target (`max(900, --busy-clock-frac ×
  target)`), so slower targets still yield busy samples.

## Shared options

Same flags as the undervolt sweep (`--model`, `--api-url`, `--api-key`,
`--mem-base`, `--mem-clock-factor`, `--mem-tol 300`, `--power-limit`,
`--abort-similarity-long`, `--long-decode-tokens 1500`, `--runs`, etc.), plus:

    --mem-offsets 0 100 200 300 400 500 700   # memory sweep ladder
    --core-clocks 1500 1650 1800 1950 2050    # core sweep ladder
    --busy-clock-frac 0.85                    # busy filter = frac x target clock
    --clock-tol 60 / --strict-clock           # core-clock target verification

## Output

`<outdir>/<sweep>_<session>/`: `suite_runs.csv` (one row per request, with `sweep`,
`order_index`, `mem_offset_target`, `mem_target_mhz`, `busy_clock_min_mhz`),
`suite_summary.csv` / `.txt` (per step/workload/context, with min/max spread,
QA speed blanked, per-workload acceptance-drift flags), `outputs/`, `telemetry/`,
`suite_log.txt`. Recovery runs on normal exit, handled error and Ctrl+C; the sweep also registers an exit handler. Recovery releases locks it applied, resets memory/core offsets and checks the power limit. It cannot reconstruct arbitrary prior tuning or guarantee cleanup after a driver/system crash.

## Notes

- The summary's statistical safeguards (min/max spread, QA blanking,
  acceptance-drift flag, drift warning) match the standalone sweep.
- The v0.2 final-polish fields are produced by **both** entry points
  identically: the per-request `truncated` / `code_syntax_ok` columns, and the
  summary's `truncated_runs`, `task_completion`, `code_syntax_pass`,
  `prompt_tokens_min/median/max`, `prompt_tokens_n`, `prompt_read_median`,
  `prompt_reused_max`, `prompt_reused_n`, `prefill_cache_state`,
  `context_diff_pct` and `context_mismatch`. Realistic output allowance
  defaults to 2000 tokens here too (`--realistic-tokens` overrides it). See
  [RELIABILITY.md](RELIABILITY.md) for definitions.
- `bench_suite.py sidecar` dispatches to a separate `sidecar_bench.py` (NPU/iGPU
  work) that is **not part of this kit** — it's external to the GPU-tuning path.
- See [RELIABILITY.md](RELIABILITY.md) for new validity fields, request energy estimates, and validation procedure.
- See [UNDERVOLT.md](../scripts/UNDERVOLT.md) for prerequisites, per-card notes and honesty guidance.