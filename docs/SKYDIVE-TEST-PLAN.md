# GPU Testing Kit v0.2 — Skydive acceptance-test protocol

**Status:** development branch; not released.  
**Target:** Windows 11, one NVIDIA RTX 3060 12 GB, Intel Core Ultra 5 250K Plus, 32 GB DDR5, local Strata and HWiNFO.  
**Repository:** https://github.com/LocalAIandGPUtesting/gpu-testing-kit  
**Test branch:** `v0.2-reliability` (draft PR #1).  
**Code under test:** reliability changes through commit `ee31c7f38ea6e26ccd7256e12873eb9d86eac1b7`. A later documentation-only commit containing this protocol is expected. Record the actual checked-out SHA in the report. Do not silently test master or a different revision.

## 1. Assignment and operating rules

Skydive: execute this protocol in order on the owner's local test PC. You are the test operator, not a developer. Do not edit the program, weaken checks, change Git branches mid-test, merge the pull request, publish a release, install unapproved software, change logon jobs, or overwrite existing research. Report failures as evidence instead of improvising fixes.

- Begin with the read-only/software checks in phases A–B. No hardware writes in those phases.
- For each later phase, show the exact proposed command, the hardware settings it may apply, the estimated duration and the recovery action. Wait for affirmative approval from the owner before starting that phase. Never treat one approval as permission to try new voltage, clock, memory, power or thermal settings.
- Use only this exact target card and settings the owner confirms have already been tested on it. The historical numbers in this plan are **examples, not safe universal settings**. If the configuration, driver, tool or hardware has changed, pause and ask.
- The owner must remain present during any live tuning experiment, including the Ctrl+C test. Do not leave exploratory tuning unattended. Do not override UAC, driver safety mechanisms, benchmark thresholds, or sensor checks to make a test pass.
- Do not run another AI workload, game, download, update or stress test during a measured run. Keep the desktop quiet. Start the benchmark in its own terminal; minimize or stop Skydive interaction during the timed requests (so the screen-control system adds as little overhead as possible), while the owner watches temperature and progress. Resume Skydive after completion. Do not close the benchmark terminal just to stop Skydive.
- Save work first. Ensure the owner has a backup of the prior known-good tune and knows how to restore it. The new sweep resets the memory offset to zero on recovery and leaves the configured power limit and existing logon task unchanged. It **cannot** reconstruct an arbitrary prior curve. Do not claim that the prior tune was automatically restored.
- If the user cannot approve, a dependency is absent, or a prerequisite fails, mark the affected phase BLOCKED and report why. Do not invent a result.

### Immediate stop conditions

Stop initiating new requests/settings and alert the owner for a repeated API error, failed QA/count gate, sensor disappearance, temperature beyond the approved threshold, driver reset/display instability, unexpected card identity/settings, prolonged stalled request, unexpected UAC prompt, or nonzero exit code on a live test. A thermal check after a non-streamed request is not an immediate hardware cutoff. Monitor HWiNFO while testing. Use a single Ctrl+C for a responsive terminal and allow the script's recovery to run. If the process hangs or the driver crashes, stop further tests and get the owner's help with the known-good manual reset/reboot procedure. Do not repeatedly kill/restart or increase settings. If recovery fails, no further live tuning until the owner has manually verified the machine is safe.

### Result classifications

- PASS: all required criteria actually observed, with evidence.
- FAIL: a test ran and violated its acceptance criteria (a fail is useful).
- BLOCKED: prerequisite or approval missing, hardware/software unavailable, or unsafe to continue.
- NOT RUN: deliberately deferred.
- DIAGNOSTIC: script completed but results cannot support a performance claim (drift, unmatched metrics, incomplete telemetry, non-comparable output lengths). Explain the reason.

A software PASS and a performance improvement are separate decisions. A slower candidate, or a deliberately rejected incorrect candidate, is not necessarily a software defect. Never describe numerical performance gains if the comparison is ineligible.

## 2. Evidence and working folders

Use a **fresh separate checkout**, under an owner-approved folder, not the current working copy. If Git is installed, from that folder:

```powershell
git clone --branch v0.2-reliability --single-branch https://github.com/LocalAIandGPUtesting/gpu-testing-kit.git GPU-Testing-Kit-v02-test
Set-Location GPU-Testing-Kit-v02-test
git branch --show-current
git rev-parse HEAD
git status --short
```

If Git is not installed, download the ZIP of the **v0.2-reliability** branch via GitHub, extract into a separate new folder, and record its branch and download date; ask permission before installing Git. Record that a ZIP lacks a locally verifiable commit ID unless it was downloaded from a pinned commit. Confirm the branch and that existing project files/reports were not modified.

Create a timestamped results folder outside either copy of the repository. Example (PowerShell, adjust location with the owner):

```powershell
$Results = Join-Path $HOME ("GPU-Kit-v02-validation-" + (Get-Date -Format yyyyMMdd-HHmmss))
New-Item -ItemType Directory -Path $Results
Start-Transcript -Path (Join-Path $Results "session-transcript.txt")
```

Use the transcript or separate timestamped console logs (do not record tokens/passwords/API keys). Run commands individually, from the test repository root. Immediately after each native Python or Git command, capture `$LASTEXITCODE` before another native command. Keep each phase's original evidence local, including the kit's generated logs, summary CSVs, raw run CSVs, output files and telemetry. Use `--outdir "$Results"` for live sweeps. Never copy the owner's unrelated historical experiments into a public repository.

Before and after each live phase, collect read-only snapshots with timestamps:

```powershell
Get-Date -Format o
nvidia-smi --query-gpu=name,driver_version,power.limit,enforced.power.limit,power.default_limit,clocks.current.graphics,clocks.current.memory,temperature.gpu --format=csv
python scripts/gpu-tune.py status
```

If a query is unsupported, record the exact error and use the available read-only status display; do not guess values. Idle clocks and temperatures naturally change; they are not proof that a configured offset changed. Record the observed restoration status, tool exit and applied/enforced power limit; obtain a safe readback of configured offsets/locks if supported. An arbitrary V/F curve is not fully verifiable with the current tooling.

## 3. Phase A — source and software tests (no GPU changes)

### A01: Environment inventory

Record:

- Windows version, Python version and actual Python executable, branch and commit/ZIP identifier, NVIDIA driver and GPU name/VRAM, CPU, RAM configuration.
- Strata version/build, served model ID, quantization and context limit (if available), inference configuration and whether speculative decoding is enabled; do not record the API key.
- HWiNFO version, sensor polling interval, shared-memory availability and exact NVIDIA sensor group, plus whether CPU package power is available.
- Undervolt tool version, executable path (redact personal paths in any shareable report), and current/known-good GPU profile. A known profile must be confirmed by the owner, not inferred solely from idle clocks.

Run `python --version` and `python -m pip show nvidia-ml-py`. Python 3.11+ is required. If a dependency is missing, ask before installing from the project's requirements; no changes to the known-good environment.

### A02: Regression tests

```powershell
python -m unittest discover -s tests -v
```

**PASS:** 17 tests pass on the original v0.2 implementation (or all tests on a recorded later, reviewed revision); exit code 0. Record actual test count, failures, error messages and elapsed time. These tests simulate incorrect QA/count output, drift, recovery failures, ambiguous hardware/sensors, metrics matching and request-energy calculation. They must not apply settings to the actual GPU.

### A03: Compile check

```powershell
python -m compileall -q scripts tests
```

**PASS:** no syntax/import-compilation errors; exit code 0. This does not prove hardware runtime compatibility.

### A04: Invalid input rejection (read-only)

```powershell
python scripts/bench_suite.py undervolt --steps 0 --dry-run
```

**PASS:** parser rejects zero undervolt step with a nonzero exit code and explanatory message. This is an intentionally expected failure, not a hardware fault. No GPU writes.

### A05: Read-only plans

```powershell
python scripts/bench_suite.py undervolt --steps 8 --order interleaved --recheck-baseline --dry-run
python scripts/bench_suite.py all --order random --order-seed 1 --recheck-baseline --dry-run
python scripts/undervolt_sweep.py --factory-baseline --steps 8 --recheck-baseline --dry-run
```

**PASS:** plans print without applying settings or sending inference requests; all measured sweep types start with baseline, one-candidate order is baseline → uv8 → baseline-check, and factory reference is labelled with zero memory offset and factory power-limit requirement. Dry-run may report missing tools/sensors/admin rights; distinguish a correctly printed warning from actual readiness. Verify no new inference jobs or profile writes. Do not treat the exit code alone as a readiness check.

**Gate A:** A02–A05 pass; report A01 missing information before progressing.

## 4. Phase B — real hardware/API preflight (read-only)

### B01: Read-only hardware identity and telemetry

Start the existing HWiNFO installation and the Sensors window with shared memory enabled, and Strata with the intended known model. Do not alter GPU tuning or power. Confirm one NVIDIA GPU from the status command; Intel graphics can be active, but its sensors must not be mistaken for the RTX 3060. Confirm the temperature, core load, voltage, memory clock and board power sensors are present in the NVIDIA group; CPU package power may be optional. If ambiguous, report the sensor group names and use only an exact verified NVIDIA group via `--hwinfo-gpu-group` in the dry-run and subsequent approved commands.

### B02: Approved candidate dry run

Ask for the owner's actual known-good curve tool path and the existing, previously tested profile. Set a local PowerShell variable (not a guess):

```powershell
$ToolPath = "C:\path\confirmed-by-owner\simple-nvidia-undervolt.exe"
Test-Path -LiteralPath $ToolPath
```

Only if the owner confirms the historical setup matches the actual machine, the example preview is:

```powershell
python scripts/bench_suite.py undervolt --steps 8 --core-mhz 2050 --mem-offset 700 --power-limit 187 --order interleaved --recheck-baseline --skip-realistic --skip-long --runs 3 --tool "$ToolPath" --outdir "$Results" --dry-run
```

The numbers refer to the published RTX 3060 experiment: stock-core reference at memory +700 and 187 W; candidate requests 8% reduction from the measured reference peak voltage and 2050 MHz, holding memory/power constant. **Do not proceed based solely on those example numbers.** The live voltage cap is calculated from that run's measured reference unless an independently confirmed peak is provided. If a fixed cap is important, obtain approval for the recorded safe reference peak and exact candidate; do not assume a dry-run estimate is the actual cap. Review and record the approved maximum temperature (the software default is 85 °C; respect the owner's more conservative limit if specified). Confirm HWiNFO is working, the driver and actual power limits match the experiment, no other tuning software is competing, and the user has a recovery plan. If these conditions cannot be verified, BLOCKED.

**Gate B:** Show the owner the dry-run, prerequisites, proposed exact live command, estimated time, non-persistent tune/reset behavior and any warnings. Obtain approval for phase C separately. Do not change settings to satisfy preflight automatically.

## 5. Phase C — first supervised A/B/A repeat (known profile only)

### C01: Short validated count and QA test

Use an Administrator terminal opened with the owner's permission, then enter the **approved** B02 command without `--dry-run`. Do not use `--skip-correctness`. If the owner wants the cap strictly verified, add `--strict-voltage` to both preview and live command; a strict rejection is valid evidence and must not be worked around. For a new installation, run with conservative owner-approved temperature/tolerance values; never increase tolerances simply because verification fails.

This run intentionally skips prose/code and long context to isolate core tuning and obtain three count repetitions per measured configuration.

**Software acceptance:**

- Log shows reference probe, measured baseline → uv8 → baseline-check in that order.
- Each measured configuration passes all five QA questions before speed runs; count-prefix checks pass on every measured count row. Warmups are not included in measured medians.
- Required power-limit checks agree with the approved reference; actual clocks, memory and voltage are recorded and sensible. A requested cap is not proof of an achieved cap.
- Summary CSV contains each of the three count groups (n=3), reference profile, step status, recovery status and comparison eligibility. Raw runs record duration, output token count and count-prefix check.
- Recovery command reports success, memory offset reset to zero is requested, core curve reset is requested, the power limit remains unchanged, and exit code is 0. Check the post-run state as described in section 2.

**Evidence/measurement acceptance:**

- Preserve the actual requested voltage and the measured maximum/median voltage, measured core/memory clocks, busy-sample power, peak GPU temperature and hotspot.
- Record min/median/max decode rate and request wall time, output token counts and `decode_metrics_n` per count group. Record GPU/CPU-package joules and counts of usable estimates. For a clean count result we expect three usable timing/energy measurements per group where sensors and matched engine metrics exist. Missing values must remain blank, not zero. Clearly distinguish engine timing unavailable from software failure.
- Compare like-for-like output lengths. A shorter answer can appear faster without improving throughput.
- If reference recheck count speed moves >3%, draft acceptance changes >0.03, comparisons are ineligible, or timings cannot be matched, mark the affected performance claim DIAGNOSTIC. Record warnings and exact spreads; don't assert a statistically established gain from three repeats.
- The original reference was not factory stock. Do not call this a factory comparison.

**Gate C:** Save evidence, compare GPU state, and ask the owner to confirm recovery. If any software or recovery issue occurred, stop before subsequent live phases. If a diagnostic-only performance issue occurred but recovery and correctness passed, report it and discuss whether to repeat.

## 6. Phase D — cancellation, recovery and factory-reference checks

Do not deliberately crash the GPU, overheat it, force bad voltages or corrupt an AI output. Negative-path hardware behavior is covered by simulated tests (A02), not dangerous physical experiments.

### D01: Safe interrupt recovery

After separate approval, use a **baseline-only memory sweep** with `--mem-offsets 0 --mem-offset 0` so there is no overclock candidate. Set the fixed power limit to the owner's verified current setting (historical 187 W is not automatic permission). Preview first with `--dry-run`; example command shape:

```powershell
python scripts/bench_suite.py memory --mem-offsets 0 --mem-offset 0 --power-limit <verified-watts> --skip-realistic --skip-long --runs 3 --tool "$ToolPath" --outdir "$Results" --dry-run
```

Replace the placeholder with the actual value, then proceed only with the separately approved real command. During the measured **reference** count request, have the owner issue Ctrl+C once. Allow the cleanup handler to finish; do not force-kill. Capture the terminal, exit code and post-run power/offset evidence.

**PASS:** interruption is captured, nonzero exit (expected), no candidate applied, recovery command succeeds and the observed power limit is unchanged. Completed raw rows remain available; partial or interrupted step is not eligible for performance comparison. If no row was completed before interrupt, there may be no summary for that workload; log and recovery status must still be retained. A hard crash remains outside guaranteed recovery.

### D02: Factory-reference baseline

Only after D01 is satisfactory and the owner confirms a known-good rollback profile, ask the owner to reset external curve/offsets and clear any external locks using their trusted method, and confirm the manufacturer's default power limit. This step changes the machine's prior state and requires explicit approval; Skydive must not silently do it. Check factory/default limit readback and actual sensor values. If the tool cannot fully read back the curve, state that limitation.

Preview a **factory-reference baseline-only** run:

```powershell
python scripts/bench_suite.py memory --mem-offsets 0 --factory-baseline --recheck-baseline --skip-realistic --skip-long --runs 3 --tool "$ToolPath" --outdir "$Results" --dry-run
```

Then, only after approval and verified factory power limit, run without dry-run. No tuning candidate is present. Expected order is baseline → baseline-check, not A/B/A. Confirm zero reference memory offset, factory-reference label, detected configured/enforced factory power limit, passed QA/count and reset/recovery.

**PASS:** true factory-reference request can run at the verified factory power limit without imposing the old 187 W example; readback/sensor limitations remain documented. This is not a performance comparison against the +700 stock-core run unless tested separately under a matched controlled design.

If the current power limit does not match default, the factory-reference mode must reject it. This mismatch can be demonstrated with the existing unit test; do not change hardware purely to manufacture a failure.

**Gate D:** Owner verifies actual state after cancellation and factory reference. Reapply the known-good settings only with owner approval before any later phase.

## 7. Phase E — coverage of both entry points and broader workloads

Each live run is optional until the owner approves the exact previously tested settings, readiness and time budget. For full Windows release sign-off, exercise both entry points and all three suite sweep types with safe known configurations; report BLOCKED rather than extrapolating. Historical examples are not required settings.

| ID | Test | Expected coverage |
|---|---|---|
| E01 | Standalone undervolt sweep | `undervolt_sweep.py` with approved voltage, memory and power values, `--recheck-baseline`; same A/B/A correctness/recovery as C01. |
| E02 | Memory sweep | `bench_suite.py memory --mem-offsets 0 <one previously verified offset>` at approved fixed PL, with recheck. Verify measured memory clock, per-step metadata and recovery. |
| E03 | Core-clock sweep | `bench_suite.py core --core-clocks <one previously verified clock>` at approved memory/PL, with recheck. Check core lock/curve path and lock release; do not try untested overclocks. |
| E04 | Realistic tasks | Repeat one approved reference/candidate pair without `--skip-realistic`; run prose/code at the configured lengths. Text similarity differences are diagnostic, not a hardware failure by themselves. Check realistic-workload drift and output length separately. Final polish: verify truncated responses are flagged (`truncated_runs`, `task_completion`), the 2000-token default applies, incomplete responses cannot produce eligible comparisons, and generated code is syntax-checked (`ast.parse`, never executed). |
| E05 | Long context | Repeat an approved pair at a verified model context length; begin with a previously tested small context (e.g. 4096 if supported), `--long-runs 1`. Review RAM/VRAM usage before larger, already-tested contexts. Verify prefill and decode data, no crash, correct recovery. Final polish: verify actual prompt token counts are reported, `context_diff_pct`/`context_mismatch` reflect the estimate gap, mismatched comparisons are diagnostic, cold vs cached prefill is not confused, and the intentional prefill token limit stays valid. |

For every test, preview exact command with `--dry-run`, retain `--recheck-baseline` for any candidate comparison, do not skip correctness, use separate result directories or unique kit session folders, and obtain approval. For performance repeatability, run at least three measured count requests per configuration and perform a second independent approved reference/candidate/reference session if the first comparison is noisy. `--order random` or `--order interleaved` only order candidates **after** the measured reference. A second session may vary the candidate order when multiple safe settings exist, but don't invent new tuning values.

Do not run `bench_suite.py all` live yet: its defaults may apply settings the owner has not approved. Do not run a lengthy soak unattended. A long soak is a later separate stability experiment, not proof of indefinite stability.

## 8. Phase F — deliverables and release gate

### Files to preserve

- Session transcript / command log with timestamps and exit codes.
- All kit-generated logs, raw run CSVs, summary CSVs, outputs and telemetry for the trials. Leave original evidence intact on the PC.
- Pre/post GPU status snapshots and relevant HWiNFO evidence.
- A concise `V02-VALIDATION-REPORT.md` using the template below.
- A shareable ZIP containing the report and relevant **sanitized copies** of logs, raw run and summary CSVs, and representative telemetry. Check for API keys, credential files, private prompts, usernames, personal paths, machine identifiers and unrelated data; redact/exclude as appropriate. Record redactions. For very large telemetry preserve originals locally and include a sample or selected trial files with names/size noted. Never publish data to GitHub automatically.

Stop the transcript when testing is over (`Stop-Transcript`). Confirm the report and ZIP exist, can be opened, contain the intended files and no credentials. Don't claim the report has been uploaded until that is verified.

### Standard results report (copy to V02-VALIDATION-REPORT.md)

# GPU Testing Kit v0.2 validation report

**Tester:**  
**Date/time and timezone:**  
**Branch / actual commit (or ZIP source):**  
**Machine / Windows / Python:**  
**NVIDIA GPU and driver:**  
**Strata version / model / quantization / context / speculative decoding:**  
**HWiNFO version / NVIDIA group / poll interval / CPU-package power:**  
**Undervolt tool version:**  
**Owner-confirmed initial profile / default and configured & enforced PL:**  
**Approved safety limit and recovery procedure:**  

## Test matrix

| ID | Result (PASS/FAIL/BLOCKED/NOT RUN/DIAGNOSTIC) | Exit code | Evidence filename | Observation / reason |
|---|---|---:|---|---|
| A01 environment | | | | |
| A02 regression | | | | |
| A03 compile | | | | |
| A04 invalid input | | | | |
| A05 plans | | | | |
| B01 sensors | | | | |
| B02 candidate preview | | | | |
| C01 short A/B/A | | | | |
| D01 Ctrl+C | | | | |
| D02 factory baseline | | | | |
| E01 standalone | | | | |
| E02 memory | | | | |
| E03 core | | | | |
| E04 realistic | | | | |
| E05 long context | | | | |

## Approved run configurations and actual observations

For each live run, record exact command (redact credentials/paths as appropriate), session folder, approval, planned order, actual order, request voltage, measured voltage/core/memory clocks, fixed power limit, temperatures and observed recovery.

| Session / step | QA pass (of 5) | Count prefixes passed / measured | n | Decode tok/s min/median/max | Wall time s min/median/max | Median output tokens | GPU joules median (usable n) | CPU-package joules median (usable n) | Draft acceptance | Step/recovery status | Comparison eligible |
|---|---:|---|---:|---|---|---:|---|---|---|---|---|
| | | | | | | | | | | | | |

Record a row for each measured step: reference, candidate(s), recheck. Include unavailable values as N/A with the reason; do not convert blanks to zeros. Repeat table for realistic and context workloads if tested. For each session list drift percentages, acceptance change, measured settings, and warnings.

## Recovery and safety

- Command success / power readback after each run:
- Memory/core reset requested and any independent readback:
- Ctrl+C outcome:
- Temperature/driver/API/sensor issues:
- Unverified settings, manual restore/reapply required, owner confirmation:

## Defects and next actions

For every FAIL/BLOCKED issue include the exact step, command, expected vs actual behavior, reproducibility, traceback/log excerpt with context, and evidence path. Do not propose unapproved hardware experiments. Note separately any DIAGNOSTIC-only benchmark variation.

## Release recommendation

Choose one: **READY FOR REVIEW / NEEDS FIXES / MORE VALIDATION REQUIRED**. Explain remaining conditions. Automated/software pass alone is insufficient. Do not mark ready if there is an unresolved correctness, recovery, device identification or hardware-validation issue; intended Windows modes must be tested or explicitly scoped out with the owner's agreement. A good result is not a command to merge PR #1.

## Evidence index

List each included file, where the unmodified originals are stored, any redactions, and unavailable items.

## Returning the results to this project chat

Skydive: show a brief status after each gated phase. At the end provide the completed report and sanitized evidence ZIP in the local results folder. Ask the owner to review the files, then return to the **Local AI And GPU Testing – software development conversation** where the v0.2 branch was created. With the owner's permission, attach the report and ZIP to that existing conversation if the desktop app allows it. Otherwise give the owner the exact local paths so they can attach them manually. Do not create a public GitHub issue, commit raw telemetry, send email, or start a different conversation and claim the results were returned to this one. The cloud development assistant will review evidence and fix defects before requesting a release decision.

**End of protocol.** Keep all v0.1/master software and historical experiment data untouched.
