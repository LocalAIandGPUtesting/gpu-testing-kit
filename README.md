# GPU Testing Kit — tune, benchmark, verify a local LLM on your NVIDIA card

A practical kit for squeezing real tokens/sec out of a local LLM (Strata engine) on
Windows, without MSI Afterburner: measure a baseline, undervolt + overclock the GPU,
check output correctness and test stability, and re-apply everything at logon.

Everything here was developed on a Core Ultra 5 250K Plus + RTX 3060 12 GB, but the
scripts measure or parameterise per-card values — the numbers below are *this card's*
outcome, not requirements. New here? Read [docs/QUICKSTART.md](docs/QUICKSTART.md) first.

**v0.2 reliability update:** see [validation and changes](docs/RELIABILITY.md), including the v0.2 final-polish section (truncation detection, task-completion status and accurate context reporting). The Windows hardware-validation checklist must be completed before treating this update as production-ready.

## What's inside

| Path | What it is |
|---|---|
| `scripts/undervolt_sweep.py` + `UNDERVOLT.md` | The main tool: baseline measurement, voltage/clock steps, correctness gates, long-context tests, CSV summary |
| `scripts/bench_suite.py` + `docs/SUITE.md` | Undervolt / memory / core sweeps with step-order control — reference first, candidate ordering, optional final reference recheck (`order_index` per row) |
| `scripts/bench-strata.ps1` | Benchmark harness against the local Strata API (runs + warm/cold timing passes, optional HWiNFO telemetry) |
| `scripts/hwinfo-bench-collect.py` | HWiNFO64 telemetry collector (1 Hz CSV; rows flushed every ~30 s, summary at the end) |
| `scripts/hwinfo_reader.py` | HWiNFO shared-memory reader used by the sweep (must sit next to it) |
| `scripts/hwlib.py` | Read-only CPU/RAM/GPU telemetry helpers (must sit next to its importers) |
| `scripts/analyze-load.py` | Working-time stats from a telemetry CSV (`analyze-load.py <csv> --load 80`) |
| `scripts/make-power-chart.py` | Power/temp/clock chart (`make-power-chart.py <csv> out.html ["title"]`) |
| `scripts/gpu-tune.py` | NVML power-limit + clock status/apply/reset (`gpu-tune.py apply --pl 187`) |
| `scripts/gpu-tune.bat` | Logon re-application template — **edit the paths AND the per-card values** |
| `scripts/undervolt-tool.cmd` | Wrapper to call the curve tool through `cmd` (avoids the PowerShell hang) |
| `scripts/analyze_bench.py`, `ANALYZER.md`, `sustained_inference_test.py` | Longer-run analysis and sustained-inference testing |
| `scripts/prompts/` | The benchmark prompts — the sweep loads them from `prompts/` next to the scripts, so keep them there |
| `docs/` | `QUICKSTART.md`, `SUITE.md`, `requirements.txt` |
| `examples/` | One real session: telemetry CSVs, logs, charts, notes |

## Prerequisites

- Windows 11, recent NVIDIA driver, Python 3.11+.
- `pip install -r docs/requirements.txt` (nvidia-ml-py 12.x for `gpu-tune.py`).
- **HWiNFO64**: enable *Settings → Shared Memory Support*, then open the **Sensors**
  window. Set the sensor polling period to ≤ 1000 ms for full 1 Hz data. The free
  edition stops publishing after ~12 h per session — restart it for long soaks.
- **Strata** running with your model loaded (the harness auto-discovers its local
  API). For another OpenAI-compatible server, pass `--api-url` / `--api-key` /
  `--model` to the sweep.
- `simple-nvidia-undervolt.exe` (vuplea) — **linked, not bundled**: grab a release
  from <https://github.com/vuplea/simple-nvidia-undervolt/releases>, **pin the
  version you tested** (this kit ran against 1.0.11+9ad9d92db), and point the scripts at it (`--tool <path>`).
- Administrator rights for the NVML/NVAPI calls (open an elevated terminal).

## The path (what we did, in order)

1. **Baseline first.** Run `bench-strata.ps1` on stock settings and record tokens/sec,
   power and clocks. If scripts are blocked: `powershell -ExecutionPolicy Bypass -File
   .\bench-strata.ps1 ...`. The published example below uses a same-day **stock-core reference**, with memory +700 and 187 W, not factory settings.
2. **Find your power ceiling.** `gpu-tune.py status` prints the allowed PL range;
   choose a fixed power limit for the experiment. Use the factory limit for a factory-reference run. Changing the power limit is a separate experiment.
3. **Undervolt sweep.** `undervolt_sweep.py --dry-run` prints the plan and checks
   (it changes nothing and sends no requests). The *real* run measures your baseline
   and peak voltage itself. Failed known-answer or count-prefix tests stop the sweep; invalid rows retain diagnostics only. Noise in prose/code similarity is not a hardware-failure test.
4. **Order matters.** Power limit first (NVML), *then* the curve tool. Reversing the
   order can wipe the curve you just wrote.
5. **Persist it.** Create a logon task that runs elevated (no UAC prompt each boot):
   `schtasks /Create /TN "GPU tune" /TR "\"C:\path\to\gpu-tune.bat\"" /SC ONLOGON /RL HIGHEST /F`.
   The `.bat` self-elevates if launched manually. The curve tool is always called with
   `--no-persist`, so this task is the *only* thing re-applying at logon — don't also
   let the tool persist its own task. At a cold logon the apply lands on target; applied
   warm it can land one driver bin higher (still below stock peak).
6. **Verify.** Known-answer suite + a long run (`bench-strata.ps1 -Runs 16` or
   `sustained_inference_test.py`), then `analyze-load.py` and `make-power-chart.py`.

## Per-card notes (learned the hard way — read these)

- **Memory offsets land short.** On this card/driver the *measured* memory clock sits
  ~200 MHz below the configured offset: +500 → 7801 running, +700 → 8001 running.
  Verify with nvidia-smi/HWiNFO under load and raise the offset until the *measured*
  clock hits target; the gate needs a matching tolerance (`--mem-tol 300`). On
  error-correcting memory (GDDR6X) an overcooked offset can lose throughput silently —
  confirm tok/s and correctness, not just the clock.
- **Peak voltage is per-card.** The 1081 mV reference here is this card's; the sweep
  measures yours. The tool bins the cap to the nearest curve anchor (995 mV requested
  → 993 mV written), so read the recorded voltage rather than assuming the request.
- **Prose/code similarity is intrinsically noisy.** Two identical temp-0 requests
  diverge (0.2–0.5 similarity) even at stock. Compare against your own same-day
  baseline, never an absolute number. Count outputs and known-answer questions are the
  reliable correctness signal.
- **Invoke the curve tool through `cmd`**, not directly from PowerShell (it can hang
  waiting on input). Use the shipped `undervolt-tool.cmd` wrapper from an elevated
  terminal. If a UAC prompt is declined the tuning was **not** applied — re-run and accept.
- **Telemetry is flushed incrementally** (~30 s) by the collector, so a kill no longer
  loses the capture; the per-phase summary is written at the end.

## Statistics & honesty (built in after an external code review)

- **Speed comes from the count workload.** `--runs` defaults to 3 — keep it (or raise
  it). Known-answer QA is correctness-only: its speed columns are blanked, because a
  10-token answer's tok/s is noise.
- **Watch draft acceptance.** A decode row whose acceptance differs from *its own
  workload's* baseline by > ~3 points is flagged `acceptance-drift vs baseline` — treat
  that row's comparison is ineligible. Raise `--long-decode-tokens` (→ 1500+) so
  acceptance averages out.
- **Drift control: `--recheck-baseline`.** Re-measures the reference at the end (A/B/A for one candidate); a >3% count-speed move logs a `DRIFT WARNING`. Relevant drifting comparisons are suppressed.
- **Reference first.** `bench_suite.py --order interleaved` alternates candidate extremes (lowest/highest/2nd-lowest/…), after the measured reference; `--order random` has a seed. Pair either with `--recheck-baseline`.
- **Read the spread, not just the median.** Summaries carry `decode_tok_s_min`/`max` per
  step so you can see overlap yourself.
- **The cap lands approximately.** The tool may settle a bin high; for confidence in a
  published tune run with `--strict-voltage` so an over-cap landing stops the sweep.
- **The harness is self-describing.** `bench-strata.ps1` stamps GPU state into
  `telemetry/gpu-state_*.txt`, samples 5 s of GPU idle first and warns if busy, and
  auto-extends the telemetry window so long soaks aren't truncated.

## Results and recovery (v0.2)

- `reference_profile` identifies the reference settings; `--factory-baseline` requires a factory power limit and zero memory offset. Clear external locks/tuning first. It requests a reset but cannot read back the complete V/F curve.
- `step_status` and `comparison_eligible` distinguish completed checks from failed, incomplete or unverified results. See [RELIABILITY.md](docs/RELIABILITY.md) for precise meanings.
- Summaries include client request duration (median/min/max), output token count and estimated GPU and CPU-package joules. These energy columns use all available request-window samples, not only busy samples; they are not wall-socket energy.
- **Task completion vs token rate (v0.2 final polish).** Realistic prose, code and
  long-context decode rows record a `truncated` flag (API `finish_reason=length`);
  the summary reports `truncated_runs` and a `task_completion` status:
  `truncated`, `completed-unverified` (finished normally, not independently
  verified), `verified` (observed count or known-answer checks passed),
  `failed`, `unverified`, `termination-unverified`, `invalid-code`, or
  `not-applicable`.
  Truncated realistic output keeps its raw measurements but loses comparison
  eligibility; a truncated reference also blocks candidate claims for that
  workload. The counting token limit and the one-token prefill are intentional,
  not truncations. Generated code gets a static `ast.parse` check
  (`code_syntax_ok`; accepts one complete Markdown Python code fence) —
  generated code is never executed. Other termination or syntax failures
  also suppress comparisons; similarity remains
  diagnostic only.
- **Requested vs actual context (v0.2 final polish).** `context_target` is an
  *estimated request*, not a measurement (≈3.3 chars/token, no tokenizer
  dependency). The summary reports the API's actual prompt token counts
  (`prompt_tokens_min/median/max`, `prompt_tokens_n`, `prompt_read_median`,
  `prompt_reused_max`, `prompt_reused_n`), the cache state
  (`prefill_cache_state`: cold/cached/mixed/unknown), the percentage difference from the
  target (`context_diff_pct`) and a `context_mismatch` flag when any measured
  prompt differs from its target by more than 10 %. Missing token information
  stays blank, never invented zero. Missing/partial counts or a >10 %
  mismatch in the candidate or references keep raw data but mark the
  requested-context comparison ineligible/diagnostic. Known incompatible
  cache states are also diagnostic. Tokenizer-aware context
  generation is a future development item.
- The realistic output allowance now defaults to **2000 tokens** in both entry
  points (`--realistic-tokens` still overrides it). A bigger budget can lengthen
  runs; if output still truncates at 2000, report the limitation instead of
  growing the budget without owner approval.
- **Validated test configuration:** the RTX 3060 ran **headless** (no monitor
  attached) while the Intel iGPU drives the 4K display, and Strata uses both CPU
  and GPU resources (CPU-side MoE). The GPU + CPU-package energy columns are
  therefore **component energy, not whole-system electricity** — CPU-package
  readings may include other package activity, not exclusively AI work. This is
  the validated setup, not a requirement for every user.
- Recovery **now resets memory offset to zero**, not the sweep's memory overclock. It checks reset-command success and the unchanged configured/enforced power limits. It cannot reconstruct an arbitrary prior tune.
- The sweeps and direct NVML tuning tool refuse ambiguous multiple-NVIDIA-GPU systems. HWiNFO telemetry must identify one NVIDIA sensor group; the Intel iGPU will not be used as a substitute.

## Before you reuse: machine-specific paths AND values

Some shipped files still carry this machine's paths (`C:\Users\ME\...`, `C:\LocalAI\...`):
`bench-strata.ps1`, `gpu-tune.bat`, `analyze_bench.py`, `sustained_inference_test.py`,
`ANALYZER.md`. Search for `Users\ME` and `LocalAI` and point them at your installs.
For logon re-application you **must** edit `gpu-tune.bat`: the Python/tool/log paths
*and* the per-card tuning values (`--pl`, `--peak-mv`, `--mhz`, `--mem-offset`).

## If anything goes wrong

- **Reboot** — tuning doesn't survive a reboot without the logon task.
- `python gpu-tune.py reset` — clears NVML locks/offsets, restores default PL.
- `undervolt-tool.cmd clear` — resets the curve, memory offset and voltage boost.
- Save your work before sweeps; an unstable undervolt can crash the driver.

## What this machine's example shows (RTX 3060 12 GB)

> Historical measurements from 2027-01-01, before v0.2. The logged measured order
> was tuned → reference → reference recheck, **not** A/B/A. Both configurations
> used memory +700 and a 187 W power limit; the reference used stock core voltage
> and clock behaviour, not full factory settings. Count 173.4 → 179.1 tok/s; the
> recheck was 173.3 tok/s. Prose changed +2.9% vs a +4.7% reference recheck;
> code changed +13.4% vs a +10.0% reference recheck. Neither proves a repeatable
> real-world speed improvement. The count data are promising but need repeating
> with the corrected reference-first method. Full evidence:
> `examples/logs/clean-headline-run.log` and `examples/reports/clean_headline_summary.csv`.

- **Historical count (n=3):** +3.3% vs the stock-core reference; busy-sample GPU
  power −10.8% (182.3 → 162.5 W); estimated decode tokens/joule +16.0%; hotspot
  −5.5 °C. These are not whole-task or whole-system energy measurements.
  Traces: `examples/charts/power-pattern-clean-baseline.html`,
  `examples/charts/power-pattern-clean-uv8-2050.html`.
- **Historical correctness:** 5/5 known-answer questions in each configuration.
  This is a useful check, not proof of universal correctness or stability.
- **Stability:** 53-minute soak, 18 full 24k generations, zero drift, zero crashes —
  `examples/telemetry/hw_20270101-100847.csv`, `examples/charts/power-pattern-soak.html`.
- **Engine update A/B:** decode unchanged, first-token stalls eliminated, fewer power
  excursions — `examples/notes/new-engine-benchmark.md`.
- **RAM speed:** DDR5-7000 vs 5600 was worth ~1–3% decode *for this MoE setup that spills
  into system RAM* — near zero if your model fits fully in VRAM. Capacity mattered more.

Open any `examples/charts/*.html` in a browser to see the raw traces. Regenerate them
from your own telemetry with `make-power-chart.py <csv> out.html "your title"`.