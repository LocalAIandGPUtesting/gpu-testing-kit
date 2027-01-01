# Quickstart — from a fresh Windows machine to a verified tune

For someone with a different NVIDIA card. The worked example is an RTX 3060;
**every number in the scripts is a default you can override**, not a requirement.

## 1. Install

- Windows 11, recent NVIDIA driver, Python 3.11+.
- `python -m pip install -r docs/requirements.txt` (from the repository root)  (nvidia-ml-py 12.x for `gpu-tune.py`).
- HWiNFO64: enable **Settings → Shared Memory Support**, then open the **Sensors**
  window. Set the sensor polling period to ≤ 1000 ms. Free edition stops after
  ~12 h per session — restart it for long soaks.
- `simple-nvidia-undervolt.exe` from
  <https://github.com/vuplea/simple-nvidia-undervolt/releases> (pin the release).
- Strata (or another OpenAI-compatible local server) running with your model.

## 2. Open an elevated terminal

Start → type `cmd` → **Run as administrator**. NVML/NVAPI tuning needs admin.

If PowerShell blocks scripts, run them via:

    powershell -ExecutionPolicy Bypass -File .\bench-strata.ps1 -Runs 5

## 3. The path, in order

1. **Baseline first.** `gpu-tune.py status` (allowed power-limit range), then
   `bench-strata.ps1` on stock settings. Record tok/s, power, clocks.
2. **Fixed power limit.** Record the chosen limit; use the factory limit for `--factory-baseline`. Don't change it during the sweep.
3. **Undervolt sweep.** Preview: `python undervolt_sweep.py --dry-run`. Then:
   `python undervolt_sweep.py --steps 8 --mem-offset 700 --power-limit <your PL> --recheck-baseline`.
   It measures peak voltage and core clock, checks known answers before performance, and resets the core curve and memory offset to zero at the end. It checks command success and unchanged power limit, not full curve readback. Prior custom tuning must be reapplied separately.
4. **Order matters.** Power limit (NVML) first, *then* the curve tool. Reversing
   can wipe the curve you just wrote.
5. **Interleave for honest deltas.** `python bench_suite.py undervolt --order interleaved --recheck-baseline`
   measures the reference first, alternates candidate extremes, and rechecks the reference at the end.
6. **Verify.** Known-answer suite + a long run (`bench-strata.ps1 -Runs 16` or
   `sustained_inference_test.py`), then `analyze-load.py <csv>` and
   `make-power-chart.py <csv> out.html "your title"`.

For the v0.2 development version, follow [the hardware validation checklist](RELIABILITY.md) before using the full sweep.

## 4. Persist at logon (optional)

Edit `gpu-tune.bat`: the **PY / TOOL / LOG paths** *and* the per-card values
(`--pl`, `--peak-mv`, `--mhz`, `--mem-offset`). Then create a scheduled task that
runs elevated (so there's no UAC prompt every boot):

    schtasks /Create /TN "GPU tune at logon" /TR "\"C:\path\to\gpu-tune.bat\"" /SC ONLOGON /RL HIGHEST /F

`/RL HIGHEST` runs it with highest privileges. The `.bat` also self-elevates if
launched manually. The curve tool is always called with `--no-persist`, so the
scheduled task is the *only* thing re-applying at logon — don't also let the tool
persist its own task (that would create two competing tasks).

## 5. If anything goes wrong

- **Reboot** — tuning does not survive a reboot without the logon task.
- `python gpu-tune.py reset` — clears NVML locks/offsets, restores default PL.
- `simple-nvidia-undervolt clear` — resets the curve, memory offset and voltage
  boost (and removes the tool's own logon task if it made one).
- Save your work before sweeps; an unstable undervolt can crash the driver.

## 6. Before you publish your own results

- Report n and the min/max spread; single-digit-% deltas at n=1 are noise.
- Compare against a same-day baseline, and watch the acceptance-drift flags.
- Scrub logs/telemetry/charts for usernames, machine names and API keys.
- Keep original example files unchanged: they are historical evidence. Run fresh experiments for the new schema.