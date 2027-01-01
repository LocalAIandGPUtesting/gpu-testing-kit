# Undervolt sweep — `undervolt_sweep.py`

Measures a local LLM's tokens/s, power, temperature and output correctness at
stock core voltage and at undervolt steps, on Windows, without MSI Afterburner.
Every claim is relative to a **same-day reference** (stock core behaviour, configured memory offset and power limit) measured minutes apart.

This doc matches the current script. For interleaved step order and the
memory / core-clock sweeps, use `bench_suite.py` (see `SUITE.md`).

## Before you run

1. Install `simple-nvidia-undervolt` (vuplea) from
   <https://github.com/vuplea/simple-nvidia-undervolt/releases>. Put it on PATH,
   next to the script, or pass `--tool PATH`. **Pin the release you tested** (this kit ran against 1.0.11+9ad9d92db) —
   the tool's behaviour has changed between releases. Skip this for `--manual`.
2. Set the power limit yourself, e.g. `python gpu-tune.py apply --pl <max>`
   (run `gpu-tune.py status` first to see the allowed range). The script checks
   the limit and stops if it differs from `--power-limit`; it never changes it.
   The default 187 W is the RTX 3060 example — **set your card's value**.
3. Close MSI Afterburner before a tool-mode run (it can re-apply its own curve
   and fight the tool). The script warns and stops unless `--allow-afterburner`.
4. HWiNFO64 running, **Shared Memory Support enabled**, Sensors window open.
   The free edition stops publishing after ~12 h per session — restart it for
   long soaks. Set its sensor polling period to ≤ 1000 ms for full 1 Hz data.
5. Strata running with your model, and nothing else sending it requests.
   Override the model/endpoint with `--model`, `--api-url`, `--api-key`.
6. Open an **Administrator** terminal (tool mode needs admin).

## Run

Preview only — changes nothing, sends no requests:

    python undervolt_sweep.py --dry-run

Full sweep (defaults: steps 5/10/15 %, memory +500, count x3):

    python undervolt_sweep.py --steps 8 --mem-offset 700 --recheck-baseline

Manual mode (pauses so you apply each setting yourself):

    python undervolt_sweep.py --manual

### Key options

    --steps 5 10 15        undervolt percentages
    --peak-mv 1081         fix reference peak voltage (default: measured in baseline)
    --core-mhz 1950        core clock target (default: baseline under-load median)
    --mem-offset 500       memory offset MHz
    --mem-base 7501        factory base memory clock (default: queried from the card)
    --mem-clock-factor 4   HWiNFO real->effective memory factor (4 on GDDR6; GDDR6X differs)
    --mem-tol 300          memory gate tolerance (300 covers the ~200 MHz landing-short)
    --power-limit 187      required PL in W (set per card)
    --runs 3               counting runs per step (the trustworthy speed signal)
    --realistic-tokens 2000   output allowance for prose/code/decode (default 2000)
    --realistic-runs 2     prose/code runs per step
    --long-runs 1          runs per long-context length
    --long-decode-tokens 1500   decode after a long context (longer averages out draft luck)
    --contexts 4096 16384 32768
    --recheck-baseline     re-measure stock at the end (A/B/A); warns on >3% drift
    --factory-baseline     use zero reference memory offset and require factory power limit
    --max-gpu-temp 85      stop the sweep on a sampled GPU core-temperature violation
    --hwinfo-gpu-group    exact NVIDIA sensor group if identification is ambiguous
    --busy-load 80 / --busy-clock 1800   busy-sample filters (lower --busy-clock on slower cards)
    --no-idle-check        skip the pre-run GPU-busy warning
    --skip-realistic / --skip-correctness / --skip-long
    --thinking             leave thinking on (default requests it off)
    --strict-voltage       stop if the voltage cap is not seen under load

## What it does

1. **Baseline:** stock core voltage, memory at `--mem-offset`. Measures your
   under-load **peak voltage** and **median core clock** (used as the targets).
2. **Undervolt steps:** cap = peak × (1 − pct/100), core clock held at target,
   memory held. Each step: apply → settle → a short streamed generation verifies
   under load that memory landed (within `--mem-tol`), the PL is right, and (for
   undervolt steps) voltage stays near the cap → known-answer gate → one discarded warmup → measured workloads.
3. **Recover** on completion, handled failure or Ctrl+C: reset the curve and memory offset to zero; keep the existing power limit. Check tool exit status and power readback. An arbitrary previous custom tune cannot be reconstructed, and a hard crash may bypass recovery. `--no-persist` leaves existing logon jobs unchanged.

Workloads: `count` (fixed counting prompt — the reliable decode signal), `prose`,
`code`, five `qa_*` known-answer questions (correctness only), `longctx_prefill`
(cold, random nonce defeats the prefix cache) and `longctx_decode` at each context.
All requests use temperature 0 and seed 1.

## Reading the results honestly

- **Speed comes from `count`.** Keep `--runs 3` or higher. Known-answer QA is
  correctness-only: its speed columns are blanked because a 10-token answer's
  tok/s is ramp-up noise.
- **Read the spread.** Summaries carry `decode_tok_s_min` / `decode_tok_s_max`.
  If baseline and tuned ranges overlap, the delta is within noise.
- **Watch draft acceptance.** A decode row whose acceptance differs from *its own
  workload's* baseline by > 0.03 is flagged `acceptance-drift vs baseline` — treat
  that row's comparison is ineligible (it may be speculative-decoding luck, not
  clocks). Raise `--long-decode-tokens` so acceptance averages out.
- **Drift control.** `--recheck-baseline` re-measures stock at the end; if it moved
  > 3% from the first baseline the log carries a `DRIFT WARNING`.
- **Similarity is noisy.** Two identical temp-0 requests diverge (0.2–0.5) even at
  stock, especially long-context prose. Compare against your own same-day baseline,
  never an absolute number. Count outputs and known-answer questions are the
  reliable correctness signal. Similarity is diagnostic only. Every completed counting line must match the expected sequence; a token-limited valid prefix is allowed.
- **Truncation is recorded, not assumed.** Prose, code and long-context decode
  responses that hit the token limit are flagged (`truncated` per row;
  `truncated_runs` and `task_completion` in the summary) and lose comparison
  eligibility — their raw timings/energies are still preserved. A normally
  stopped response is not declared correct on its own; only count/QA gates say
  "verified". The count limit and the one-token prefill are intentional, not
  truncations. Failed/skipped checks are not verified. Generated code is
  syntax-checked with `ast.parse` (one complete Markdown code fence allowed),
  never run. Invalid syntax and unverified termination are diagnostic.
- **Context targets are estimates.** `--contexts` sizes are requested targets
  (≈3.3 chars/token estimate). The summary reports the API's actual prompt token
  counts and flags a `context_mismatch` when any prompt is >10 % off its target;
  such comparisons stay diagnostic. Missing/partial counts in a candidate
  or reference also block the requested-context comparison. Mixed or known
  incompatible cache states are diagnostic; unknown cache state is not
  assumed cold. Missing token counts stay blank, not zero.

## Per-card notes

- **Memory offsets can land short.** On the example card/driver the measured clock
  sits ~200 MHz below the configured offset (+500 → 7801, +700 → 8001 running).
  Verify under load with nvidia-smi/HWiNFO and raise the offset until the *measured*
  clock hits target; `--mem-tol 300` accommodates this. On error-correcting memory
  (GDDR6X) an overcooked offset can lose throughput silently — confirm tok/s and
  correctness, not just the clock.
- **Peak voltage and PL are per-card.** The 1081 mV / 187 W defaults are the 3060's.
  The sweep measures yours; the `.bat` logon template must be edited to your values.
- **Busy filter.** `--busy-clock 1800` suits the 3060; lower it on slower cards or
  you get "no busy samples".

## Caveats

- Undervolting can crash the driver or system. Finished rows are already appended;
  a request running at crash time is not saved.
- Closing the terminal with the X button may skip restore. If so, run as admin:
  `simple-nvidia-undervolt --mem-offset 0 --no-persist`, or reboot after checking any existing logon task. Never assume reboot clears tuning that a scheduled task reapplies. `gpu-tune.py reset` also clears NVML knobs.
- Engine per-request metrics (decode/prefill tok/s, draft acceptance) come from
  Strata's `/metrics`; ambiguous or missing request records are excluded rather than guessed. Other compatible servers may have blank engine metrics. See [RELIABILITY.md](../docs/RELIABILITY.md).