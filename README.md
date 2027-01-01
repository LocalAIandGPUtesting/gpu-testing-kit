# GPU Testing Kit — tune, benchmark, verify a local LLM on your NVIDIA card

A practical kit for squeezing real tokens/sec out of a local LLM (Strata engine) on
Windows, without MSI Afterburner: measure a baseline, undervolt + overclock the GPU,
prove it's still *correct*, prove it's *stable*, and re-apply everything at logon.

Everything here was developed on a Core Ultra 5 250K Plus + RTX 3060 12 GB, but the
scripts measure or parameterise per-card values — the numbers below are *this card's*
outcome, not requirements. New here? Read `docs/QUICKSTART.md` first.

## What's inside

| Path | What it is |
|---|---|
| `scripts/undervolt_sweep.py` + `UNDERVOLT.md` | The main tool: baseline measurement, voltage/clock steps, correctness gates, long-context tests, CSV summary |
| `scripts/bench_suite.py` + `docs/SUITE.md` | Undervolt / memory / core sweeps with step-order control — `--order interleaved` gives A/B/A/B (seeded, `order_index` per row) |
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
   .\bench-strata.ps1 ...`. Every claim below is relative to a *same-day stock baseline*.
2. **Find your power ceiling.** `gpu-tune.py status` prints the allowed PL range;
   raise it (`apply --pl <max>`) — headroom lets the card hold clock instead of
   trading it for power.
3. **Undervolt sweep.** `undervolt_sweep.py --dry-run` prints the plan and checks
   (it changes nothing and sends no requests). The *real* run measures your baseline
   and peak voltage itself, then gates every step on correctness — a "faster" config
   that starts answering differently never wins.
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
  that row's speed delta with suspicion. Raise `--long-decode-tokens` (→ 1500+) so
  acceptance averages out.
- **Drift control: `--recheck-baseline`.** Re-measures stock at the end (A/B/A), judged
  on the count signal; a > ~3% move logs a `DRIFT WARNING`.
- **Interleave instead of blocks.** `bench_suite.py --order interleaved` alternates steps
  (lowest/highest/2nd-lowest/…) with a seeded, recorded order.
- **Read the spread, not just the median.** Summaries carry `decode_tok_s_min`/`max` per
  step so you can see overlap yourself.
- **The cap lands approximately.** The tool may settle a bin high; for confidence in a
  published tune run with `--strict-voltage` so an over-cap landing stops the sweep.
- **The harness is self-describing.** `bench-strata.ps1` stamps GPU state into
  `telemetry/gpu-state_*.txt`, samples 5 s of GPU idle first and warns if busy, and
  auto-extends the telemetry window so long soaks aren't truncated.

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

> Headline numbers come from the clean run of 2027-01-01 (`--runs 3`, interleaved
> order, A/B/A baseline re-check, idle GPU): count 173.4 → 179.1 tok/s, mean power
> 182.3 → 162.5 W. The re-check landed 0.1% from the first baseline pass — no drift.
> Prose/code deltas sat inside the re-check's own noise band (+2.9–4.7%), so quote the
> count row as the headline. Full evidence: `examples/logs/clean-headline-run.log`,
> `examples/reports/clean_headline_summary.csv`. (An earlier single-run session showed
> wider gains, +3–7% speed / −9–16% power; treat those as the optimistic bound.)

- **Speed (count, n=3):** +3.3% over stock; **power −10.8%** (mean 182.3 → 162.5 W);
  **tokens/joule +16.0%**; hotspot −5.5 °C. Traces:
  `examples/charts/power-pattern-clean-baseline.html`,
  `examples/charts/power-pattern-clean-uv8-2050.html`.
- **Correctness:** 5/5 known-answer questions at stock *and* at the locked config
  (both memory offsets tested; the clean run re-confirmed 5/5 at the locked config,
  speed columns blanked on correctness rows) — see `examples/logs/qa700-sweep.log` and
  `examples/logs/qa-long-newengine-sweep.log`.
- **Stability:** 53-minute soak, 18 full 24k generations, zero drift, zero crashes —
  `examples/telemetry/hw_20270101-100847.csv`, `examples/charts/power-pattern-soak.html`.
- **Engine update A/B:** decode unchanged, first-token stalls eliminated, fewer power
  excursions — `examples/notes/new-engine-benchmark.md`.
- **RAM speed:** DDR5-7000 vs 5600 was worth ~1–3% decode *for this MoE setup that spills
  into system RAM* — near zero if your model fits fully in VRAM. Capacity mattered more.

Open any `examples/charts/*.html` in a browser to see the raw traces. Regenerate them
from your own telemetry with `make-power-chart.py <csv> out.html "your title"`.