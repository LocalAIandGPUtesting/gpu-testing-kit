# Benchmark suite — `bench_suite.py`

Wraps `undervolt_sweep.py` (imported, not modified) and adds a **memory-offset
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
    --order interleaved    # lowest, highest, 2nd-lowest, 2nd-highest, ...
    --order random         # seeded shuffle
    --order-seed 1         # reproducible random order

Every row records `order_index`, so you can reconstruct the actual sequence.
A short **reference probe** (stock voltage, memory +500, no benchmark rows) runs
first whatever the order, to measure peak voltage and stock core clock. If a step
runs before the baseline, its similarity is back-filled from the saved outputs
afterwards (`compare_with_baseline`).

Add `--recheck-baseline` to re-measure stock at the very end (A/B/A); a > 3% move
from the first baseline logs a `DRIFT WARNING`.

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
`suite_log.txt`. Restore runs on exit, error, Ctrl+C and via `atexit`.

## Notes

- The summary's statistical safeguards (min/max spread, QA blanking,
  acceptance-drift flag, drift warning) match the standalone sweep.
- `bench_suite.py sidecar` dispatches to a separate `sidecar_bench.py` (NPU/iGPU
  work) that is **not part of this kit** — it's external to the GPU-tuning path.
- See `UNDERVOLT.md` for prerequisites, per-card notes and honesty guidance.