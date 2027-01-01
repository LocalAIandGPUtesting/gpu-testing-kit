# Undervolt sweep for Strata (undervolt_sweep.py)

New files, nothing existing in Hardware-Lab was changed:

- C:\LocalAI\Hardware-Lab\undervolt_sweep.py
- C:\LocalAI\Hardware-Lab\UNDERVOLT.md (this file)

It measures Strata tokens/s, power, temperature and output correctness at
stock core voltage and at core voltage -5 %, -10 % and -15 %, with memory
held at +500 (8001 MHz) and the power limit at 187 W.

## Before you run it

1. Install simple-nvidia-undervolt (download the exe from
   https://github.com/vuplea/simple-nvidia-undervolt/releases) and either put
   it on PATH, put it in C:\LocalAI\Hardware-Lab, or pass --tool PATH.
   It is NOT installed on this PC at the time of writing. Skip this if you
   use --manual.
2. Set the power limit to 187 W (110 %) yourself, e.g. in Afterburner. The
   script checks it and stops if it is not 187 W. It never changes it.
3. Close MSI Afterburner before a tool-mode run. Afterburner can re-apply its
   own curve or offsets and fight the tool. If it is running, the script
   warns and stops unless you pass --allow-afterburner.
4. HWiNFO64 running, Shared Memory Support on, Sensors window open.
5. Strata running with qwen4-35b-a3b-gsq-rco-iq3_xxs, and nothing else
   sending it requests (close chats/agents) while the sweep runs.
6. Open an Administrator terminal (tool mode needs admin).

## Run

Preview only (changes nothing, sends no requests to Strata):

    cd C:\LocalAI\Hardware-Lab
    python undervolt_sweep.py --dry-run

Full sweep with the tool:

    python undervolt_sweep.py

Manual mode (the script pauses before each step and you apply the setting
yourself, e.g. in Afterburner's curve editor):

    python undervolt_sweep.py --manual

Useful options:

    --steps 5 10 15          undervolt percentages
    --peak-mv 1081           fix the reference peak voltage (default: measured in baseline)
    --core-mhz 1950          core clock target (default: baseline under-load median)
    --runs 3                 counting runs per step
    --realistic-runs 2       prose and code runs per step
    --long-runs 1            runs per long-context length per step
    --contexts 4096 16384 32768
    --count-tokens 6000      length of the counting generation
    --thinking               leave thinking on (default asks for thinking off)
    --skip-realistic / --skip-correctness / --skip-long
    --strict-voltage         stop if the voltage cap is not seen under load

## What it does

Steps:

1. Baseline: stock core voltage, memory +500.
   Command: simple-nvidia-undervolt --mem-offset 500 --no-persist
   (a memory-only tune resets the curve to stock first, then sets memory).
2. -5 %, -10 %, -15 % of the under-load peak core voltage, core clock held
   at the target:
   simple-nvidia-undervolt --mv <cap> --mhz <target> --mem-offset 500 --no-persist
   With the observed peak of 1.081 V the caps are 1027, 973 and 919 mV.
3. At the end, and on any error, crash or Ctrl+C: restore stock voltage and
   keep memory +500 with
   simple-nvidia-undervolt --mem-offset 500 --no-persist

--no-persist is always passed, so nothing is re-applied at logon.

Each step: apply, settle, a short streamed generation to check under load
that memory is ~8001 MHz and the power limit is still 187 W (and, for
undervolt steps, that voltage stays near the cap), one discarded warmup,
then the measured workloads.

Workloads (every row is labelled with workload and context_target):

- count: the existing fixed counting prompt (exp1_benchmark_prompt.txt).
- prose: a fixed prose-writing prompt.
- code: a fixed Python code-writing prompt.
- qa_*: five questions with known answers (JSON output, sorting, arithmetic,
  exact word, capital city).
- longctx_prefill: cold prefill at ~4k, ~16k, ~32k tokens. A random nonce at
  the start defeats the prefix cache; reused tokens are checked and flagged
  if above 64.
- longctx_decode: decode of up to 400 tokens after that long context.

The model's configured context is 131072 (--max-context), so 32k fits.
Note --kv-resident 16384: above 16k some KV cache is not resident, so 32k
results may behave differently.

All requests use temperature 0 and seed 1. Thinking is requested off by
default (chat_template_kwargs enable_thinking false) so outputs are short
and comparable; use --thinking to keep the server default.

## Results

Folder: C:\LocalAI\Reports\undervolt_<date-time>\

- undervolt_runs.csv: one row per request, appended as it finishes. Includes
  workload, context_target, step, engine decode_tok_s, prefill_tok_s, reused,
  drafts accepted/offered and acceptance rate, hit rate, busy-only averages
  of voltage, board power, NVVDD core power, clock, effective clock,
  temperature, hotspot max, fraction of busy samples with each performance
  limit flag set, decode tokens per joule, similarity to the baseline output,
  known-answer pass, flags.
- undervolt_summary.csv / undervolt_summary.txt: per step, workload and
  context: median decode tok/s, median prefill tok/s, average and peak power,
  tokens per joule, temperatures, and % change vs baseline.
- outputs\: the text of every response.
- telemetry\: 1 Hz HWiNFO samples for every request.
- undervolt_log.txt

"Busy" means GPU core load >= 80 % and core clock > 1800 MHz, so idle time
before and after a request is not averaged in.

Correctness: each step's count/prose/code/long-context outputs are compared
with the baseline output using a similarity ratio from 0 to 1
(difflib SequenceMatcher). 1.0 means identical. Small numeric differences
lower it slightly; they are not treated as failures. Known-answer questions
are checked against the expected answer. The sweep only stops for a
correctness reason if similarity drops below 0.5 (possible instability),
or if output is empty or decode speed is implausible.

## simple-nvidia-undervolt notes (from its README and source)

- --mv <n> is the voltage cap in mV; --mhz <n> is the clock at the cap.
- --mem-offset <n> is base_MHz + n, relative to the factory base memory
  clock, written as the P0 memory offset "that MSI Afterburner programs into
  the driver". Its source notes a +440 offset reads as +440 on the memory
  clock the driver reports. On this card Afterburner +500 gave 8001 vs 7501
  base on nvidia-smi, so --mem-offset 500 should equal Afterburner +500.
  The script still verifies ~8001 MHz under load at every step.
- The tool says the boost settles one step below the cap and the realized
  clock can differ by a bin or two, and the curve shifts slightly with
  temperature. Check the recorded voltage and clock rather than assuming
  the requested values.
- Tuning and clear need administrator rights.
- clear resets the curve, the memory offset and voltage boost, so the
  script does not use clear for restore; it uses the memory-only tune,
  which resets to stock and then re-applies memory +500.

## Caveats

- Not yet run. Only --dry-run has been tried.
- Undervolting can crash the driver or the system. Results are not saved
  for a request that was running when that happens, but finished rows are
  already appended.
- If the terminal window is closed with the X button, the restore may not
  run. If that happens, run as admin:
  simple-nvidia-undervolt --mem-offset 500 --no-persist
- Closing the verification stream relies on Strata stopping generation when
  the client disconnects. If it does not, the check generation can run on
  for a while; the next request then waits in the queue.
- Estimated runtime with defaults: about 30-35 minutes for 4 steps.

## Suite

bench_suite.py runs this undervolt sweep plus a memory sweep and a
core-clock sweep, with optional interleaved or random step order.
See SUITE.md. This file and undervolt_sweep.py are otherwise unchanged.
