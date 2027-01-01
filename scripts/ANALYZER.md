# Benchmark results analyzer (analyze_bench.py)

New file in C:\LocalAI\Hardware-Lab: analyze_bench.py. It does not touch
analyze_reports.py or any benchmark script. It only reads run folders and
writes analysis.xlsx inside the run folder it analyses.

## What it reads

Run folders in C:\LocalAI\Reports:

| Folder | Written by | Data files |
|---|---|---|
| undervolt_<YYYYmmdd-HHMMSS> | undervolt_sweep.py | undervolt_runs.csv, undervolt_log.txt |
| undervolt_<...>, memory_<...>, core_<...> | bench_suite.py | suite_runs.csv, suite_log.txt |
| sidecar_<...> | sidecar_bench.py | sidecar_windows.csv, sidecar_results.json, sidecar_strata_runs.csv, sidecar_calls.csv, sidecar_log.txt |

bench_suite.py all writes three separate folders (undervolt_, memory_,
core_), and each is analysed as its own run.

The end status (completed, interrupted, stopped, crashed) is read from the
run's log file.

## Commands

    cd C:\LocalAI\Hardware-Lab
    python analyze_bench.py                          newest run
    python analyze_bench.py C:\LocalAI\Reports\core_20261227-202000
    python analyze_bench.py C:\LocalAI\Reports\core_20261227-202000\suite_runs.csv
    python analyze_bench.py --all                    every run without analysis.xlsx
    python analyze_bench.py --all --force            redo every run
    python analyze_bench.py --list                   list recognised runs

Options:

    --reports PATH        reports folder (default C:\LocalAI\Reports)
    --output-dir PATH     write analysis.xlsx here instead of in the run folder
    --compare-last N      compare with at most N earlier runs of the same kind (default 5)
    --no-compare

## Workbook contents

Sweep runs (undervolt, memory, core):

- Summary: run info, status, notes (partial or aborted runs, missing
  baseline, request errors), failed correctness checks, and a per-step table
  for the count workload: decode tok/s, change vs baseline, repeat spread,
  GPU power, tok/s per watt, voltage, temperatures, known answers passed,
  and whether the decode change vs baseline is within repeat spread.
  Charts: decode tok/s vs step, GPU power vs step, tok/s per watt vs step,
  temperature vs step, core voltage vs step.
- Steps: every step x workload x context, with medians and spreads.
- Charts: decode tok/s by step for all workloads, known answers passed and
  failed per step, minimum output similarity vs baseline.
- Comparison: matching step + workload + context against earlier runs of the
  same kind (undervolt_sweep.py and bench_suite.py undervolt runs count as
  the same kind): current, each earlier run, previous run, earlier mean,
  change %, noise band and verdict. Chart: decode tok/s by step, one line
  per run. A first run says there is nothing to compare with.
- Raw: the request rows as written.

Sidecar runs:

- Summary: run info, recorded power limit, notes, correctness gate results,
  and the change vs baseline table (same baselines as sidecar_bench.py) with
  repeat spread, noise band and verdict. Chart: percent change vs baseline
  by setup for Strata decode tok/s, NPU rerank latency, iGPU embed latency
  and CPU package power.
- Setups: median per setup and spread across repeats. Charts: Strata decode
  tok/s by setup, sidecar latency by setup, GPU and CPU package power by
  setup.
- Correctness: sidecar gate results per worker, Strata known answers per
  setup (chart).
- Comparison: matching setup + metric against earlier sidecar runs, with
  change, noise band and verdict. Chart: Strata decode tok/s by setup, one
  line per run.
- Raw windows, Raw Strata requests, Raw sidecar calls.

## Noise rule

Spread is (max - min) / median, in %.

- Within a run, the noise band for a change vs baseline is the larger repeat
  spread of the two steps (or setups) being compared.
- Between runs, the noise band is the largest of the repeat spreads of the
  matching step in the current and earlier runs and, when there are two or
  more earlier runs, the spread of that step across the earlier runs only.
  The current run's value is not included in that across-run spread, so a
  real change between runs cannot widen its own noise band.
- If the change is no bigger than the band, the verdict is
  "within spread (noise)". Otherwise it is "beyond spread".
- If there is only one measurement and no spread can be estimated, the
  verdict is "spread unknown (single measurement)".

## Correctness

- Sweeps: known-answer rows with known_answer_pass = 0, and outputs whose
  similarity to baseline is below 0.9, are listed on the Summary sheet.
- Sidecar: worker correctness gates that failed or were not evaluated,
  Strata known-answer misses, Strata outputs below 0.9 similarity, and
  sidecar call errors.

## Missing data and partial runs

Missing columns are treated as blank. A run stopped early is analysed with
the rows it has, and its status is shown. Steps that exist only in earlier
runs still appear in the comparison with the current value blank. If the
sidecar windows CSV is missing, the windows are read from
sidecar_results.json.

## Dependency

Needs openpyxl. On this PC, neither the system Python
(C:\Users\ME\AppData\Local\Programs\Python\Python311\python.exe, 3.11.9)
nor the npu-hybrid-lab venv has openpyxl (checked 27 Dec 2026). Install it
once with:

    python -m pip install openpyxl

Without openpyxl the script writes analysis_fallback.csv with the computed
tables, prints the install command, and exits with code 3.

## Status

Tested on a separate machine with synthetic runs in the exact output
formats, including partial runs, a failed known answer, a failed sidecar
gate, missing columns, a first run, and --all. Not yet run on a real run on
the PC.
