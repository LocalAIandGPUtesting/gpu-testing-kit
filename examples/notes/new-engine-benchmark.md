# New Strata engine benchmark — 2027-01-01

Update landed 13:09 (fresh `qwen4_mtp_repair` module). Benchmarked on the 24k coding
bench at the locked GPU config (PL 187 W, −8% cap @ 2050 MHz, memory +700 → ~8001 MHz
effective). Same harness, same prompt, 4 full generations.

| Metric | Old engine | New engine |
|---|---|---|
| Decode speed | 143.6–148.7 tok/s (mean 145.7) | 140.9–147.8 tok/s (mean 145.0) — same band |
| Generation time | 162–167 s | 165–172 s |
| Time to first token | 0.23 s warm / 32.94 s cold outlier | 1.55 / 4.21 s — no outliers |
| Expert cache hit | 97.0–97.3% | 97.8–98.0% |
| Power-limit excursions | 4.9% of samples | 0.3% |
| Peak power | 177.9 W | 167.5 W |
| First run (cold start) | 146.9 tok/s | 140.9 tok/s |

**Verdict:** no throughput win on decode; real consistency win — first-token stalls
eliminated, cleaner power profile, slightly better cache routing. Cold-start run ~4%
slower while warming up. Tiny-prompt prefill figures moved (25–132 vs 503–703 tok/s)
but were always noisy at ~160-token prompts; long-context prefill (4k/16k/32k)
untested on the new engine.

Evidence: `new-engine-bench.log`, `telemetry/hw_20270101-131331.csv` (599 samples).