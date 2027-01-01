# GPU Testing Kit — tune, benchmark, verify a local LLM on your NVIDIA card

A practical kit for squeezing real tokens/sec out of a local LLM (Strata engine) on
Windows, without MSI Afterburner: measure a baseline, undervolt + overclock the GPU,
prove it's still *correct*, prove it's *stable*, and re-apply everything at logon.

Everything here was developed on a Core Ultra 5 250K Plus + RTX 3060 12 GB, but the
scripts derive per-card values themselves — the numbers below are *this card's*
outcome, not requirements.

## What's inside

| Path | What it is |
|---|---|
| `scripts/undervolt_sweep.py` + `UNDERVOLT.md` | The main tool: baseline measurement, voltage/clock steps, correctness gates, long-context tests, CSV summary |
| `scripts/bench-strata.ps1` | 24k-token benchmark harness against the local Strata API (runs + warm/cold timing passes, optional HWiNFO telemetry) |
| `scripts/hwinfo-bench-collect.py` | HWiNFO64 telemetry collector (1 Hz CSV; writes at the end — the file appearing late is normal) |
| `scripts/hwinfo_reader.py` | HWiNFO sensor-name resolution used by `undervolt_sweep.py` (imported at runtime — must sit next to it) |
| `scripts/hwlib.py` | Shared helpers imported by `sustained_inference_test.py` and the sweep's Strata client (must sit next to them) |
| `scripts/analyze-load.py` | Working-time stats from a telemetry CSV (`analyze-load.py <csv> --load 80`) |
| `scripts/make-power-chart.py` | Power/temp/clock chart (`make-power-chart.py <csv> <out.html>`, positional args only) |
| `scripts/gpu-tune.py` | NVML power-limit + clock status/apply (`gpu-tune.py apply --pl 187`) |
| `scripts/gpu-tune.bat` | Logon re-application template (edit the paths to your machine) |
| `scripts/analyze_bench.py`, `ANALYZER.md`, `sustained_inference_test.py` | Longer-run analysis and sustained-inference testing |
| `scripts/bench_suite.py` | Step-order control wrapping the undervolt/memory/core sweeps — `--order interleaved` gives A/B/A/B (seeded, `order_index` recorded per row) |
| `scripts/prompts/` | The benchmark prompts used for every number in this kit — the sweep loads them from the `prompts/` folder next to the scripts, so keep them there |
| `examples/` | One complete real session: telemetry CSVs, logs, sweep summaries, charts, notes |

## Prerequisites

- Windows 11, recent NVIDIA driver, Python 3.11+, HWiNFO64 installed
- Strata (local LLM app) with its API reachable on localhost
- `simple-nvidia-undervolt.exe` (vuplea) — **linked, not bundled**: grab the release
  from the project page and point the scripts at it (`--tool <path>`)
- Administrator rights for the NVML/NVAPI calls

## The path (what we did, in order)

1. **Baseline first.** Run `bench-strata.ps1` on stock settings and record tokens/sec,
   power and clocks. Every claim below is relative to a *same-day stock baseline*,
   measured minutes apart — that's the only honest comparison.
2. **Find your power ceiling.** `gpu-tune.py status` prints the allowed PL range;
   raise it (`apply --pl <max>`) — more headroom lets the card hold clock instead of
   trading it for power.
3. **Undervolt sweep.** `undervolt_sweep.py --dry-run` prints the plan (it measures
   your baseline and peak voltage itself). Then run it for real. It gates every step
   on correctness, so a "faster" config that starts answering differently never wins.
4. **Order matters.** Power limit first (NVML), *then* the curve tool. Reversing the
   order can wipe the curve you just wrote.
5. **Persist it.** A scheduled task at logon runs `gpu-tune.bat` (self-elevating).
   At a real logon the GPU is cold and the apply lands exactly on target; applied
   warm it can land one driver bin higher — harmless (still below stock peak).
6. **Verify.** Correctness suite (known-answer questions) + a long sustained run
   (`bench-strata.ps1 -Runs 16` or `sustained_inference_test.py`), then
   `analyze-load.py` and `make-power-chart.py` on the telemetry.

## Per-card notes (learned the hard way — read these)

- **Memory offsets land short.** On this card/driver the *measured* memory clock sits
  ~200 MHz below the configured offset: +500 → 7801 running, +700 → 8001 running.
  Don't trust the configured number — verify with nvidia-smi/HWiNFO under load and
  raise the offset until the *measured* clock hits your target. The sweep's memory
  gate needs a matching tolerance (`--mem-tol 300`).
- **Peak voltage is per-card.** The 1081 mV reference and the 993 mV cap here are
  this card's. The sweep measures yours; use what it reports.
- **Prose/code similarity is intrinsically noisy.** Two identical temp-0 requests
  diverge (0.3–0.5 similarity) even at stock voltage. Compare similarity against your
  own same-day baseline, never against an absolute number. Count outputs and
  known-answer questions are the reliable correctness signal.
- **Invoke the undervolt tool through a `.cmd` wrapper** with an elevated `cmd /c` —
  called directly from PowerShell it hangs waiting on input. UAC prompts can be
  declined; just retry.
- **Telemetry CSVs flush at the end** of a collection window. "File not on disk yet"
  is not a failure — check the collector process instead.

## Statistics & honesty (built in after an external code review)

- **Speed comes from the count workload.** `--runs` defaults to 3 — keep it (or raise
  it) on the trustworthy signal. Known-answer QA is correctness-only in the summary:
  its speed columns are blanked, because a 10-token answer's tok/s is noise.
- **Watch draft acceptance.** Any decode row whose acceptance differs from baseline by
  more than ~3 points is flagged `acceptance-drift vs baseline` — treat that row's
  speed delta with suspicion. For meaningful long-context decode, raise
  `--long-decode-tokens` (400 → 1500+) so acceptance averages out.
- **Drift control: `--recheck-baseline`.** Re-measures stock at the end (A/B/A). If the
  final baseline differs from the first by more than ~3%, the log carries a
  `DRIFT WARNING` — the session is contaminated and the deltas need care.
- **Interleave instead of blocks.** Block ordering lets temperature drift ride along
  with the tuning effect. `bench_suite.py --order interleaved` alternates steps
  (lowest/highest/2nd-lowest/…) with a seeded, recorded order.
- **Read the spread, not just the median.** Summaries carry `decode_tok_s_min` and
  `decode_tok_s_max` per step so you can see overlap yourself.
- **The bench harness is self-describing.** `bench-strata.ps1` stamps GPU state
  (driver, power limit, clocks, temp) into `telemetry/gpu-state_*.txt`, samples 5 s
  of GPU idle first and warns if something else is using the card, and auto-extends
  the telemetry window when `-TeleDuration` would truncate the run.

## Before you reuse: machine-specific paths

Several shipped files still contain the paths of the machine that built this kit
(`C:\Users\ME\...`, `C:\LocalAI\...`): `bench-strata.ps1`, `gpu-tune.bat`,
`undervolt_sweep.py`, `analyze_bench.py`, `sustained_inference_test.py`,
`ANALYZER.md`, `UNDERVOLT.md`. Search for `Users\ME` and `LocalAI` and point them
at your own installs. The one you *must* edit for logon re-application is
`gpu-tune.bat` (Python, tool and log paths).

## What this machine's example shows (RTX 3060 12 GB)

- **Speed:** +3–7% over stock on code/count/prose/prefill; **power −9 to −16%**;
  **tokens/joule +13–25%**; hotspot −6 to −10 °C.
- **Correctness:** 5/5 known-answer questions at stock *and* at the locked config
  (both memory offsets tested) — `examples/reports/`.
- **Stability:** 53-minute soak, 18 full 24k generations, zero drift, zero crashes —
  `examples/telemetry/hw_20270101-100847.csv`, `examples/charts/power-pattern-soak.html`.
- **Engine update A/B:** decode unchanged, first-token stalls eliminated, fewer power
  excursions — `examples/notes/new-engine-benchmark.md`.
- **RAM speed:** DDR5-7000 vs 5600 was worth ~1–3% decode — capacity mattered more.

Open any `examples/charts/*.html` in a browser to see the raw traces behind the claims.