#!/usr/bin/env python3
r"""bench_suite.py - Strata GPU tuning benchmark suite.

Sweeps:
  undervolt  stock voltage, then core voltage -5/-10/-15 % (same as undervolt_sweep.py)
  memory     memory offsets 0, +100, +200, +300, +400, +500, +700, core stock
  core       core clocks 1500, 1650, 1800, 1950, 2050 MHz, memory at --mem-offset

All sweeps reuse the workloads, telemetry, correctness checks and output
format of undervolt_sweep.py (imported, not modified).

    python bench_suite.py undervolt --dry-run
    python bench_suite.py memory --dry-run
    python bench_suite.py core --dry-run
    python bench_suite.py all --dry-run
    python bench_suite.py sidecar --dry-run   (see SIDECAR.md)

See SUITE.md.
"""
import argparse
import atexit
import csv
import random
import sys
import time
from datetime import datetime
from pathlib import Path

LAB = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB))
import undervolt_sweep as uv  # noqa: E402

EXTRA_FIELDS = ["sweep", "order_index", "mem_offset_target", "mem_target_mhz",
                "busy_clock_min_mhz"]


class SuiteSweep(uv.Sweep):
    def __init__(self, args, sweep):
        super().__init__(args)
        self.sweep = sweep
        self.out = Path(args.outdir) / ("%s_%s" % (sweep, self.session))
        self.stock_clock = None
        self.locked = False
        self.order_index = 0
        self.reference_done = False
        self.planned = []
        self.original_busy_clock = args.busy_clock

    # ---- logging goes to suite_log.txt
    def log(self, msg):
        line = time.strftime("%H:%M:%S ") + msg
        self.log_lines.append(line)
        print(line, flush=True)
        if not self.a.dry_run:
            self.out.mkdir(parents=True, exist_ok=True)
            with open(self.out / "suite_log.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n")

    # ---- commands
    def mem_cmd(self, offset):
        # memory-only tune: resets the core curve to stock, then sets the offset.
        # --mem-offset 0 = factory base (7501 MHz).
        return [self.tool_name(), "--mem-offset", str(offset), "--no-persist"]

    def oc_cmd(self, mhz):
        return [self.tool_name(), "--mv", str(self.peak_mv or 1081), "--mhz", str(int(mhz)),
                "--mem-offset", str(self.a.mem_offset), "--no-persist"]

    def lock_cmd(self, mhz):
        return ["nvidia-smi", "-lgc", "%d,%d" % (int(mhz), int(mhz))]

    def restore_cmd(self):
        return self.mem_cmd(self.a.mem_offset)

    # ---- steps
    def make_steps(self):
        a = self.a
        steps = []
        if self.sweep == "undervolt":
            steps.append({"name": "baseline", "pct": 0, "mv": None, "kind": "uv_base"})
            for p in a.steps:
                p = -abs(p)
                mv = int(round(self.peak_mv * (1 + p / 100.0))) if self.peak_mv else None
                steps.append({"name": "uv%d" % abs(p), "pct": p, "mv": mv, "kind": "uv"})
        elif self.sweep == "memory":
            offs = list(dict.fromkeys(a.mem_offsets))
            if 0 not in offs:
                offs.insert(0, 0)
            for o in offs:
                steps.append({"name": "baseline" if o == 0 else "mem+%d" % o, "pct": o,
                              "mv": None, "kind": "mem", "mem_offset": o})
        elif self.sweep == "core":
            steps.append({"name": "baseline", "pct": 0, "mv": None, "kind": "core_base"})
            for c in a.core_clocks:
                steps.append({"name": "core%d" % c, "pct": c, "mv": None, "kind": "core",
                              "clock": c})
        self.steps = steps
        return steps

    def order_steps(self, steps):
        """Always measure the reference first, then order only the candidates."""
        reference = [st for st in steps if st["name"] == "baseline"]
        candidates = [st for st in steps if st["name"] != "baseline"]
        mode = self.a.order
        if mode == "sequential":
            return reference + candidates
        if mode == "random":
            random.Random(self.a.order_seed).shuffle(candidates)
            return reference + candidates
        # Alternate candidate extremes, not reference and candidate blocks.
        ordered = sorted(candidates, key=lambda st: st["pct"])
        out, lo, hi = [], 0, len(ordered) - 1
        while lo <= hi:
            out.append(ordered[lo])
            if lo != hi:
                out.append(ordered[hi])
            lo += 1
            hi -= 1
        return reference + out

    def step_desc(self, st):
        if st["kind"] == "uv_base":
            return "stock voltage, memory +%d: " % self.a.mem_offset + self.cmd_str(self.restore_cmd())
        if st["kind"] == "uv":
            mv = st["mv"] if st["mv"] else "peak*%.2f" % (1 + st["pct"] / 100.0)
            return "cap %s mV @ %s MHz, memory +%d%s" % (
                mv, self.base_clock or "~1950", self.a.mem_offset,
                (": " + self.cmd_str(self.tune_cmd(st["mv"], self.base_clock or 1950))) if st["mv"] else " (mV filled in from the reference probe)")
        if st["kind"] == "mem":
            return "memory +%d (expect ~%d MHz), core stock: %s" % (
                st["mem_offset"], self.mem_base_clock() + st["mem_offset"], self.cmd_str(self.mem_cmd(st["mem_offset"])))
        if st["kind"] == "core_base":
            return "stock core clock (unlocked), stock voltage, memory +%d: %s" % (self.a.mem_offset, self.cmd_str(self.restore_cmd()))
        if st["kind"] == "core":
            c = st["clock"]
            stock = self.stock_clock
            if stock is None:
                return ("%d MHz: lock '%s' if <= stock (~1950), otherwise OVERCLOCK '%s'"
                        % (c, self.cmd_str(self.lock_cmd(c)), self.cmd_str(self.oc_cmd(c))))
            if c <= stock:
                return "%d MHz: lock: %s" % (c, self.cmd_str(self.lock_cmd(c)))
            return "%d MHz: OVERCLOCK: %s" % (c, self.cmd_str(self.oc_cmd(c)))
        return ""

    def per_step_seconds(self):
        a = self.a
        tps = 140.0
        per = a.warmups * (min(a.count_tokens, 1500) / tps + 8)
        per += a.runs * (a.count_tokens / tps + 8)
        if not a.skip_realistic:
            per += 2 * a.realistic_runs * (a.realistic_tokens / 100.0 + 8)
        if not a.skip_correctness:
            per += len(uv.KNOWN_ANSWERS) * 12
        if not a.skip_long:
            for c in self.build_contexts():
                per += a.long_runs * (c / 1800.0 + 6)
                per += a.long_runs * (c / 1800.0 + a.long_decode_tokens / 110.0 + 8)
        per += a.verify_seconds + a.settle + 45
        return per

    def plan(self):
        a = self.a
        steps = self.make_steps()
        ordered = self.order_steps(steps)
        self.planned = ordered
        L = []
        L.append("%s sweep plan (session %s)" % (self.sweep, self.session))
        L.append("  mode: %s" % ("manual (you apply each setting)" if a.manual else "tool"))
        L.append("  power limit: must be %s (never changed by this script)" %
                 ("factory default, detected at runtime" if a.factory_baseline else "%d W" % a.power_limit))
        L.append("  reference: " + self.reference_profile())
        if self.sweep == "undervolt":
            L.append("  peak voltage reference: %s" % ("%d mV" % self.peak_mv if self.peak_mv else "measured in reference probe"))
            L.append("  core clock target: %s" % ("%d MHz" % a.core_mhz if a.core_mhz else "reference under-load median"))
        if self.sweep == "memory":
            L.append("  core: stock voltage and clock; memory offsets: %s" % [s["mem_offset"] for s in steps])
        if self.sweep == "core":
            L.append("  memory +%d throughout; clocks: %s plus an unlocked stock baseline" % (a.mem_offset, a.core_clocks))
            L.append("  clocks <= stock: nvidia-smi -lgc <c>,<c>; clocks > stock: overclock via --mv <peak> --mhz <c>")
            L.append("  busy-sample clock filter: max(900, %.2f x target clock)" % a.busy_clock_frac)
        L.append("  reference probe first (stock voltage, memory +%d, no benchmark rows) to measure peak voltage and stock core clock" % a.mem_offset)
        L.append("  step order (%s): %s" % (a.order, " -> ".join(s["name"] for s in ordered)))
        if a.recheck_baseline:
            L.append("  + baseline-check: stock again at the very end (A/B/A drift control)")
        for s in ordered:
            L.append("    %-10s %s" % (s["name"], self.step_desc(s)))
        L.append("  recovery: release core clock lock if set, reset core curve and memory offset to zero; power limit unchanged")
        L.append("  per step: %d discarded warmup; count x %d%s%s%s" % (
            a.warmups, a.runs,
            "" if a.skip_realistic else "; prose x %d; code x %d" % (a.realistic_runs, a.realistic_runs),
            "" if a.skip_correctness else "; %d known-answer questions" % len(uv.KNOWN_ANSWERS),
            "" if a.skip_long else "; cold prefill + decode at %s x %d" % (self.build_contexts(), a.long_runs)))
        n = len(steps) + int(a.recheck_baseline)
        total = self.per_step_seconds() * n + 120
        L.append("  estimated runtime: ~%d min (%d measured steps x ~%.1f min), rough"
                 % (round(total / 60), n, self.per_step_seconds() / 60))
        L.append("  output folder: %s" % self.out)
        return L

    # ---- reference probe
    def reference_probe(self):
        a = self.a
        self.log("=== reference probe (stock voltage, memory +%d) ===" % a.mem_offset)
        if a.manual:
            self.manual_pause("Set core voltage/clock to STOCK, memory +%d, power limit %d W." % (a.mem_offset, a.power_limit))
            self.tuned = True
        else:
            self.apply_tool(self.restore_cmd(), "reference: stock + memory +%d" % a.mem_offset)
        self.check_power_limit("reference")
        saved = a.busy_clock
        a.busy_clock = 900.0   # low floor so slower cards still yield busy samples in the probe
        try:
            v = self.verify_under_load("reference", None, None)
        finally:
            a.busy_clock = saved
        if self.peak_mv is None:
            if v["volt_max"] is None:
                raise uv.StopSweep("could not measure core voltage; pass --peak-mv")
            self.peak_mv = int(round(v["volt_max"] * 1000))
            self.log("reference under-load peak voltage: %d mV" % self.peak_mv)
        self.stock_clock = int(round(v["clock"])) if v["clock"] else 1950
        if self.sweep == "undervolt" and a.core_mhz is None:
            self.base_clock = self.stock_clock
        if self.sweep != "undervolt":
            self.base_clock = self.stock_clock
        self.log("reference under-load median core clock (stock): %d MHz" % self.stock_clock)
        self.reference_done = True

    # ---- applying a step
    def release_lock(self, why):
        if not self.locked:
            return True
        self.log("release core clock lock (%s): nvidia-smi -rgc" % why)
        rc, out = uv.run_cmd(["nvidia-smi", "-rgc"])
        self.log("    exit %d: %s" % (rc, out.splitlines()[-1] if out else ""))
        if rc == 0:
            self.locked = False
        return rc == 0

    def apply_step(self, st):
        a = self.a
        k = st["kind"]
        if a.manual:
            if k == "core" and st["clock"] <= (self.stock_clock or 1950):
                self.locked = True
            self.manual_pause("Apply step %s: %s. Keep power limit %d W." % (st["name"], self.step_desc(st), a.power_limit))
            self.tuned = True
            return
        if not self.release_lock("before " + st["name"]):
            raise uv.StopSweep("could not release the previous core clock lock")
        if k in ("uv_base", "core_base"):
            self.apply_tool(self.restore_cmd(), "%s: stock voltage/clock + memory +%d" % (st["name"], a.mem_offset))
        elif k == "uv":
            if st["mv"] is None:
                st["mv"] = int(round(self.peak_mv * (1 + st["pct"] / 100.0)))
            self.apply_tool(self.tune_cmd(st["mv"], self.base_clock),
                            "apply %s: %d mV @ %d MHz" % (st["name"], st["mv"], int(self.base_clock)))
        elif k == "mem":
            self.apply_tool(self.mem_cmd(st["mem_offset"]),
                            "apply %s: memory +%d, core stock" % (st["name"], st["mem_offset"]))
        elif k == "core":
            c = st["clock"]
            # start from stock curve + the configured memory offset (clears any previous overclock)
            self.apply_tool(self.restore_cmd(), "%s: reset to stock curve + memory +%d" % (st["name"], a.mem_offset))
            if c <= self.stock_clock:
                cmd = self.lock_cmd(c)
                self.log("lock core clock %d MHz: %s" % (c, self.cmd_str(cmd)))
                self.locked = True  # attempt cleanup if the command partially applies
                rc, out = uv.run_cmd(cmd)
                self.log("    exit %d: %s" % (rc, out.splitlines()[-1] if out else ""))
                if rc != 0:
                    raise uv.StopSweep("nvidia-smi -lgc failed for %d MHz (needs admin?)" % c)
                self.locked = True
                time.sleep(a.settle)
            else:
                self.log("WARNING: %d MHz is above the stock under-load clock (%d MHz): this is an OVERCLOCK."
                         % (c, self.stock_clock))
                self.apply_tool(self.oc_cmd(c), "overclock core to %d MHz at %d mV" % (c, self.peak_mv))

    def expected_mem(self, st):
        base = self.mem_base_clock()
        if st["kind"] == "mem":
            return base + st["mem_offset"]
        return base + self.a.mem_offset   # core/undervolt sweeps hold memory at --mem-offset

    def target_core(self, st):
        if st["kind"] == "core":
            return st["clock"]
        return None

    def set_busy_filter(self, st):
        tgt = self.target_core(st)
        if tgt:
            self.a.busy_clock = max(900.0, self.a.busy_clock_frac * tgt)
        else:
            self.a.busy_clock = self.original_busy_clock

    def verify_step(self, st):
        name = st["name"]
        rows = self.short_load(self.a.verify_seconds)
        self.check_power_limit("verify " + name)
        if len(rows) < 3:
            raise uv.StopSweep("verification: only %d busy samples from HWiNFO (filter load >= %s, clock > %s)"
                               % (len(rows), self.a.busy_load, round(self.a.busy_clock)))
        mem_real = uv.median([uv.fnum(r.get("mem_clock_real_mhz")) for r in rows])
        smi_mem = uv.smi_query(["clocks.current.memory"])[0]
        eff = mem_real * self.a.mem_clock_factor if mem_real else None
        expect = self.expected_mem(st)
        volt = [uv.fnum(r.get("voltage_v")) for r in rows if uv.fnum(r.get("voltage_v")) is not None]
        clk = uv.median([uv.fnum(r.get("clock_mhz")) for r in rows])
        self.log("verify %s: memory HWiNFO ~%s effective (expect %d), nvidia-smi %s; core clock median %s; "
                 "voltage median %s V max %s V; busy samples %d"
                 % (name, uv.r1(eff, 0), expect, smi_mem, uv.r1(clk), uv.r1(uv.median(volt), 3),
                    uv.r1(max(volt), 3) if volt else "", len(rows)))
        mem_ok = (eff is not None and abs(eff - expect) <= self.a.mem_tol) or \
                 (smi_mem is not None and abs(smi_mem - expect) <= self.a.mem_tol)
        if not mem_ok:
            raise uv.StopSweep("memory clock under load is not ~%d MHz (effective) at step %s" % (expect, name))
        tgt_mv = st.get("mv") if st["kind"] == "uv" else None
        if tgt_mv and not volt and self.a.strict_voltage:
            raise uv.StopSweep("strict voltage verification: sensor samples unavailable")
        if tgt_mv and volt and max(volt) * 1000 > tgt_mv + self.a.volt_tol_mv:
            self.log("WARNING: voltage under load reached %.0f mV, above the %d mV cap." % (max(volt) * 1000, tgt_mv))
            if self.a.strict_voltage:
                raise uv.StopSweep("voltage cap not observed under load")
        tgt = self.target_core(st)
        if tgt and clk is None and self.a.strict_clock:
            raise uv.StopSweep("strict core clock verification: sensor samples unavailable")
        if tgt and clk is not None:
            diff = clk - tgt
            if abs(diff) > self.a.clock_tol:
                self.log("WARNING: core clock under load is %.0f MHz, target %d MHz (%+.0f). "
                         "The target was not reached." % (clk, tgt, diff))
                if self.a.strict_clock:
                    raise uv.StopSweep("core clock target %d not reached (%.0f)" % (tgt, clk))
            else:
                self.log("core clock target %d MHz reached (median %.0f)" % (tgt, clk))
        return {"clock": clk, "volt_max": max(volt) if volt else None}

    # ---- one step's workloads (same as undervolt_sweep.run_step, generalised)
    def run_step(self, st, is_baseline=None):
        a = self.a
        name = st["name"]
        is_ref = name == "baseline"
        self.active_step = name
        self.order_index += 1
        self.log("=== step %s (order %d) ===" % (name, self.order_index))
        self.apply_step(st)
        self.check_power_limit(name)
        self.set_busy_filter(st)
        self.verify_step(st)
        step = dict(st)
        step["order_index"] = self.order_index
        self.check_qa(step, is_ref)

        for w in range(a.warmups):
            row, text = self.do_request(step, self.count_messages(), min(a.count_tokens, 1500),
                                        "count", "decode", None, w + 1, True)
            self.append_row(row)
            self.log("warmup %d discarded: decode %s tok/s" % (w + 1, row["decode_tok_s"]))

        def measured(messages, max_tokens, workload, kind, ctx, idx):
            row, text = self.do_request(step, messages, max_tokens, workload, kind, ctx, idx, False)
            key = (workload, ctx)
            if kind == "decode" and workload in ("count", "prose", "code", "longctx_decode"):
                if is_ref and idx == 1:
                    self.baseline_outputs[key] = text
                base = self.baseline_outputs.get(key)
                if base is not None:
                    sim = (1.0 if text == base else None) if workload == "count" else uv.similarity(text, base)
                    row["similarity_vs_baseline"] = uv.r1(sim, 4)
                    row["exact_vs_baseline"] = int(text == base)
            count_ok = self.check_count(row, text) if workload == "count" else True
            flags = self.plausibility(row, text, kind)
            if flags:
                row["flags"] = "; ".join([x for x in [row["flags"]] + flags if x])
            self.append_row(row)
            if not count_ok:
                raise uv.StopSweep("invalid counting sequence in " + name)
            self.log("%s %s%s run %d: decode %s tok/s | prefill %s | power %s W | %s V | clk %s | drafts %s/%s | sim %s%s"
                     % (name, workload, ("@" + str(ctx)) if ctx else "", idx, row["decode_tok_s"],
                        row["prefill_tok_s"], row["power_avg_w"], row["voltage_avg_v"],
                        row["clock_median_mhz"], row["drafts_accepted"], row["drafts_offered"],
                        row["similarity_vs_baseline"], (" | FLAGS: " + "; ".join(flags)) if flags else ""))
            hard = [f for f in flags if f.startswith("implausible") or f == "empty output"]
            if hard:
                raise uv.StopSweep("implausible output in %s/%s: %s" % (name, workload, "; ".join(hard)))
            return row

        for i in range(1, a.runs + 1):
            measured(self.count_messages(), a.count_tokens, "count", "decode", None, i)
        if not a.skip_realistic:
            for i in range(1, a.realistic_runs + 1):
                measured([{"role": "user", "content": uv.PROSE_PROMPT}], a.realistic_tokens, "prose", "decode", None, i)
            for i in range(1, a.realistic_runs + 1):
                measured([{"role": "user", "content": uv.CODE_PROMPT}], a.realistic_tokens, "code", "decode", None, i)
        if not a.skip_long:
            for ctx in self.build_contexts():
                for i in range(1, a.long_runs + 1):
                    measured([{"role": "user", "content": self.long_text(ctx, "")}], 1,
                             "longctx_prefill", "prefill", ctx, i)
                for i in range(1, a.long_runs + 1):
                    measured([{"role": "user", "content": self.long_text(ctx, uv.LONG_TASK)}],
                             a.long_decode_tokens, "longctx_decode", "decode", ctx, i)

        self.completed_steps.add(name)

    # ---- rows: add suite columns
    def do_request(self, step, *args, **kwargs):
        row, text = super().do_request(step, *args, **kwargs)
        row["sweep"] = self.sweep
        row["order_index"] = step.get("order_index", "")
        if step.get("kind") == "mem":
            row["mem_offset_target"] = step["mem_offset"]
            row["mem_target_mhz"] = self.mem_base_clock() + step["mem_offset"]
        else:
            row["mem_offset_target"] = self.a.mem_offset
            row["mem_target_mhz"] = self.mem_base_clock() + self.a.mem_offset
        row["busy_clock_min_mhz"] = round(self.a.busy_clock)
        if step.get("kind") == "core":
            row["core_target_mhz"] = step["clock"]
        return row, text

    def append_row(self, row):
        self.rows.append(row)
        path = self.out / "suite_runs.csv"
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=uv.RUN_FIELDS + EXTRA_FIELDS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(row)

    # ---- after all steps: compare with baseline even if baseline ran later
    def compare_with_baseline(self):
        base_rows = {}
        for r in self.rows:
            if r["step"] == "baseline" and str(r.get("discarded")) != "1" and str(r.get("run_index")) == "1":
                base_rows[(r["workload"], str(r["context_target"]))] = r
        changed = 0
        for r in self.rows:
            if r.get("similarity_vs_baseline") not in ("", None):
                continue
            if str(r.get("discarded")) == "1" or r["kind"] == "prefill" or r["workload"] == "count":
                continue
            b = base_rows.get((r["workload"], str(r["context_target"])))
            if not b or not r.get("output_file") or not b.get("output_file"):
                continue
            try:
                t = Path(r["output_file"]).read_text(encoding="utf-8")
                bt = Path(b["output_file"]).read_text(encoding="utf-8")
            except OSError:
                continue
            r["similarity_vs_baseline"] = uv.r1(uv.similarity(t, bt), 4)
            r["exact_vs_baseline"] = int(t == bt)
            changed += 1
        if changed:
            path = self.out / "suite_runs.csv"
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=uv.RUN_FIELDS + EXTRA_FIELDS, extrasaction="ignore")
                w.writeheader()
                for r in self.rows:
                    w.writerow(r)
            self.log("filled %d baseline comparisons after the run (baseline was not first)" % changed)

    def write_summary(self):
        groups = {}
        for r in self.rows:
            if str(r.get("discarded")) == "1" or r.get("error"):
                continue
            groups.setdefault((r["step"], r["workload"], str(r["context_target"])), []).append(r)
        fields = ["sweep", "step", "step_pct", "target_mv", "workload", "kind", "context_target", "n",
                  "decode_tok_s_median", "decode_tok_s_min", "decode_tok_s_max", "decode_change_pct",
                  "prefill_tok_s_median",
                  "prefill_change_pct", "power_avg_w", "power_peak_w", "power_change_pct",
                  "nvvdd_avg_w", "decode_tokens_per_joule", "tpj_change_pct",
                  "voltage_avg_v", "clock_median_mhz", "effective_clock_avg_mhz",
                  "mem_clock_eff_median_mhz", "temp_max_c", "hotspot_max_c",
                  "pl_power_frac", "pl_thermal_frac", "draft_accept_rate",
                  "similarity_min", "known_answer_pass", "flags",
                  "cpu_total_usage_avg_pct", "cpu_max_core_usage_max_pct",
                  "cpu_clock_avg_mhz", "cpu_eff_clock_avg_mhz",
                  "cpu_pkg_power_avg_w", "cpu_pkg_power_peak_w",
                  "cpu_pkg_temp_max_c", "ram_used_avg_mb"]
        fields += uv.SUMMARY_FIELDS
        base, out_rows = {}, []
        base_acc = {}
        order = [s["name"] for s in self.steps]

        def mx(rs, k):
            v = [uv.fnum(r.get(k)) for r in rs if uv.fnum(r.get(k)) is not None]
            return max(v) if v else None

        def col(rs, k):
            return [uv.fnum(r.get(k)) for r in rs]

        for (step, wl, ctx), rs in sorted(groups.items(), key=lambda kv: (
                kv[0][1], kv[0][2], order.index(kv[0][0]) if kv[0][0] in order else 99)):
            decs = [x for x in col(rs, "decode_tok_s") if x is not None]
            dec = uv.median(decs)
            pre = uv.median(col(rs, "prefill_tok_s"))
            pw = uv.mean(col(rs, "power_avg_w"))
            tpj = uv.median(col(rs, "decode_tokens_per_joule"))
            sims = [x for x in col(rs, "similarity_vs_baseline") if x is not None]
            ka = [r["known_answer_pass"] for r in rs if r["known_answer_pass"] != ""]
            row = {"sweep": self.sweep, "step": step, "step_pct": rs[0]["step_pct"],
                   "target_mv": rs[0]["target_mv"], "workload": wl, "kind": rs[0]["kind"],
                   "context_target": ctx, "n": len(rs),
                   "decode_tok_s_median": uv.r1(dec),
                   "decode_tok_s_min": uv.r1(min(decs)) if decs else "",
                   "decode_tok_s_max": uv.r1(max(decs)) if decs else "",
                   "prefill_tok_s_median": uv.r1(pre),
                   "power_avg_w": uv.r1(pw), "power_peak_w": uv.r1(mx(rs, "power_peak_w")),
                   "nvvdd_avg_w": uv.r1(uv.mean(col(rs, "nvvdd_avg_w"))),
                   "decode_tokens_per_joule": uv.r1(tpj, 3),
                   "voltage_avg_v": uv.r1(uv.mean(col(rs, "voltage_avg_v")), 3),
                   "clock_median_mhz": uv.r1(uv.median(col(rs, "clock_median_mhz")), 0),
                   "effective_clock_avg_mhz": uv.r1(uv.mean(col(rs, "effective_clock_avg_mhz")), 0),
                   "mem_clock_eff_median_mhz": uv.r1(uv.median(col(rs, "mem_clock_eff_median_mhz")), 0),
                   "temp_max_c": uv.r1(mx(rs, "temp_max_c")), "hotspot_max_c": uv.r1(mx(rs, "hotspot_max_c")),
                   "pl_power_frac": uv.r1(uv.mean(col(rs, "pl_power_frac")), 3),
                   "pl_thermal_frac": uv.r1(uv.mean(col(rs, "pl_thermal_frac")), 3),
                   "draft_accept_rate": uv.r1(uv.mean(col(rs, "draft_accept_rate")), 4),
                   "similarity_min": uv.r1(min(sims), 4) if sims else "",
                   "cpu_total_usage_avg_pct": uv.r1(uv.mean(col(rs, "cpu_total_usage_avg_pct"))),
                   "cpu_max_core_usage_max_pct": uv.r1(mx(rs, "cpu_max_core_usage_max_pct")),
                   "cpu_clock_avg_mhz": uv.r1(uv.mean(col(rs, "cpu_clock_avg_mhz")), 0),
                   "cpu_eff_clock_avg_mhz": uv.r1(uv.mean(col(rs, "cpu_eff_clock_avg_mhz")), 0),
                   "cpu_pkg_power_avg_w": uv.r1(uv.mean(col(rs, "cpu_pkg_power_avg_w"))),
                   "cpu_pkg_power_peak_w": uv.r1(mx(rs, "cpu_pkg_power_peak_w")),
                   "cpu_pkg_temp_max_c": uv.r1(mx(rs, "cpu_pkg_temp_max_c")),
                   "ram_used_avg_mb": uv.r1(uv.mean(col(rs, "ram_used_avg_mb")), 0),
                   "known_answer_pass": ("%d/%d" % (sum(int(x) for x in ka), len(ka))) if ka else "",
                   "flags": "; ".join(sorted(set(f for r in rs for f in str(r["flags"]).split("; ") if f)))}
            if step == "baseline":
                base[(wl, ctx)] = (dec, pre, pw, tpj)
                accs = [x for x in col(rs, "draft_accept_rate") if x is not None]
                if accs:
                    base_acc[(wl, ctx)] = uv.mean(accs)
            if rs[0]["kind"] == "correctness":
                # short known-answer runs: speed figures are noise, not signal
                for k in ("decode_tok_s_median", "decode_tok_s_min", "decode_tok_s_max",
                          "decode_change_pct", "prefill_tok_s_median", "prefill_change_pct"):
                    row[k] = ""
            self.add_request_summary(row, rs)
            out_rows.append((row, (wl, ctx), dec, pre, pw, tpj))
        final = []
        for row, key, dec, pre, pw, tpj in out_rows:
            b = base.get(key)
            if b:
                # correctness rows: speed is noise — keep the blanking from the
                # first loop (do NOT repopulate the speed change columns here).
                if row.get("kind") != "correctness":
                    row["decode_change_pct"] = uv.r1(uv.pct_change(dec, b[0]))
                    row["prefill_change_pct"] = uv.r1(uv.pct_change(pre, b[1]))
                row["power_change_pct"] = uv.r1(uv.pct_change(pw, b[2]))
                row["tpj_change_pct"] = uv.r1(uv.pct_change(tpj, b[3]))
            final.append(row)
        # acceptance-drift flag, per workload/context (vs that workload's own baseline)
        for row in final:
            rate = uv.fnum(row.get("draft_accept_rate"))
            ba = base_acc.get((row["workload"], row["context_target"]))
            if rate is not None and ba is not None and row.get("kind") == "decode" \
                    and abs(rate - ba) > 0.03:
                row["flags"] = "; ".join([x for x in [row["flags"],
                    "acceptance-drift vs baseline (%+.3f)" % (rate - ba)] if x])
        # A/B/A drift control: judge drift on the trustworthy count signal only.
        # (QA speed is ramp-up noise and would raise false drift alarms.)
        for row in final:
            if row["step"] == "baseline-check" and row["workload"] == "count":
                ch = uv.fnum(row.get("decode_change_pct"))
                if ch is not None and abs(ch) > 3.0:
                    self.log("DRIFT WARNING: count baseline-check decode is %+.1f%% from baseline - "
                             "session may be drift-contaminated; treat the deltas with care" % ch)
        self.annotate_summary(final)
        path = self.out / "suite_summary.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in final:
                w.writerow({k: r.get(k, "") for k in fields})
        ref = {"undervolt": "stock voltage", "memory": "memory +0", "core": "stock unlocked core clock"}[self.sweep]
        lines = ["%s sweep summary (session %s)" % (self.sweep, self.session),
                 "peak voltage reference: %s mV; stock core clock: %s MHz; order: %s" % (self.peak_mv, self.stock_clock, self.a.order),
                  "reference: " + self.reference_profile(),
                  "Invalid/unverified rows retain diagnostics only; see CSV step_status and comparison_eligible.",
                 "grouped per workload; changes are vs the baseline step (%s)" % ref, ""]
        lines.append("%-16s %-7s %-10s %3s %8s %7s %8s %7s %7s %7s %7s %6s %6s %6s %6s %s" % (
            "workload", "ctx", "step", "n", "decode", "d%", "prefill", "p%", "W avg", "W peak",
            "tok/J", "clk", "mem", "sim", "hot", "known"))
        for r in final:
            lines.append("%-16s %-7s %-10s %3s %8s %7s %8s %7s %7s %7s %7s %6s %6s %6s %6s %s" % (
                r["workload"], r["context_target"], r["step"], r["n"], r["decode_tok_s_median"],
                r.get("decode_change_pct", ""), r["prefill_tok_s_median"], r.get("prefill_change_pct", ""),
                r["power_avg_w"], r["power_peak_w"], r["decode_tokens_per_joule"], r["clock_median_mhz"],
                r["mem_clock_eff_median_mhz"], r["similarity_min"], r["hotspot_max_c"], r["known_answer_pass"]))
        trunc = [r for r in final if r.get("task_completion") == "truncated"]
        if trunc:
            lines.append("")
            lines.append("TRUNCATED realistic responses (token limit reached — task not completed;")
            lines.append("comparisons suppressed, raw timings/energies preserved):")
            for r in trunc:
                lines.append("  %-16s %-9s truncated %s runs" % (
                    r["workload"], r["step"], r.get("truncated_runs", "?")))
        ctx_rows = [r for r in final if str(r["context_target"]).strip()]
        if ctx_rows:
            lines.append("")
            lines.append("context report — context_target is the ESTIMATED request (~3.3 chars/token,")
            lines.append("not a tokenizer measurement); actual prompt tokens come from API usage:")
            for r in ctx_rows:
                lines.append("  %-16s %-9s target %s | actual prompt tokens min/med/max %s/%s/%s"
                             " | diff %s%% | mismatch(>10%%) %s | cache %s | reused max %s | prompt evidence %s/%s | new tokens median %s | eligible %s"
                             % (r["step"], r["workload"], r["context_target"],
                                r.get("prompt_tokens_min", ""), r.get("prompt_tokens_median", ""),
                                r.get("prompt_tokens_max", ""), r.get("context_diff_pct", ""),
                                r.get("context_mismatch", ""), r.get("prefill_cache_state", ""),
                                r.get("prompt_reused_max", ""), r.get("prompt_tokens_n", ""), r["n"],
                                r.get("prompt_read_median", ""), r.get("comparison_eligible", "")))
        txt = "\n".join(lines) + "\n"
        (self.out / "suite_summary.txt").write_text(txt, encoding="utf-8")
        print("\n" + txt)
        self.log("summary written: %s" % path)

    # ---- restore
    def restore(self, reason):
        if self.restored:
            return bool(self.restore_ok)
        try:
            lock_ok = self.release_lock("restore: " + reason)
        except Exception as exc:
            lock_ok = False
            self.log("RESTORE FAILED: core lock release: %s" % exc)
        curve_ok = super().restore(reason)
        self.restore_ok = bool(lock_ok and curve_ok)
        if not lock_ok:
            self.log("RESTORE FAILED: core clock lock was not released; verify/reset manually")
        return self.restore_ok

    # ---- main
    def run(self):
        a = self.a
        if a.dry_run:
            print("DRY RUN - nothing is changed, no GPU tuning, no requests to Strata.\n")
            self.tool = uv.find_tool(a.tool)
            for ln in self.plan():
                print(ln)
            print("\nchecks a real run would do first:")
            print("  - admin rights: %s" % ("yes" if uv.is_admin() else "NO - open an Administrator terminal"))
            print("  - simple-nvidia-undervolt: %s" % (self.tool or "NOT FOUND"))
            print("  - MSI Afterburner running: %s" % ("YES - close it or expect it to fight the tuning" if uv.process_running("MSIAfterburner.exe") else "no"))
            try:
                print("  - power limit now: %s W (need %s)" %
                      (uv.smi_query(["power.limit"])[0], "factory default" if a.factory_baseline else "%d W" % a.power_limit))
            except Exception as exc:
                print("  - power limit: could not read (%s)" % exc)
            try:
                import hwinfo_reader
                missing = uv.Sampler(hwinfo_reader).resolve(a.hwinfo_gpu_group)
                print("  - HWiNFO sensors missing: %s" % (", ".join(missing) if missing else "none"))
            except BaseException as exc:
                print("  - HWiNFO: %s" % exc)
            return 0

        if not a.manual:
            if not uv.is_admin():
                print("ERROR: run this from an Administrator terminal, or use --manual.")
                return 2
            self.tool = uv.find_tool(a.tool)
            if not self.tool:
                print("ERROR: simple-nvidia-undervolt not found. Pass --tool PATH or use --manual.")
                return 2
        if uv.process_running("MSIAfterburner.exe"):
            self.log("WARNING: MSI Afterburner is running and can overwrite the tuning.")
            if not a.manual and not a.allow_afterburner:
                print("Stopping. Close MSI Afterburner, or re-run with --allow-afterburner, or use --manual.")
                return 2
        self.prepare_gpu()
        self.check_power_limit("start")
        import hwinfo_reader
        self.hw = hwinfo_reader
        probe = uv.Sampler(self.hw)
        missing = probe.resolve(a.hwinfo_gpu_group)
        if missing:
            self.log("WARNING: HWiNFO sensors not found: %s" % ", ".join(missing))
            if "temp_c" in missing:
                raise uv.StopSweep("GPU core temperature sensor required for thermal protection")
            if "voltage_v" in missing and self.peak_mv is None:
                raise uv.StopSweep("GPU core voltage sensor not found and no --peak-mv given")
        initial_reading = probe.sample_once()
        temp = uv.fnum(initial_reading.get("temp_c")) if initial_reading else None
        if temp is None or temp >= a.max_gpu_temp:
            raise uv.StopSweep("GPU temperature missing or above threshold before tuning")
        self.strata = uv.Strata(a.model, a.api_url, a.api_key)
        uv.Sampler.mapping_template = dict(probe.mapping)
        self.log("model: %s | memory base: %.0f MHz (x%g factor)"
                 % (self.strata.model, self.mem_base_clock(), a.mem_clock_factor))
        self.idle_check()
        try:
            cpu_missing = probe.cpu_missing()
            self.log("CPU telemetry (HWiNFO): %s" % ("all sensors found" if not cpu_missing
                                                    else "not found, left blank: " + ", ".join(cpu_missing)))
        except Exception:
            pass
        self.out.mkdir(parents=True, exist_ok=True)
        if not uv.COUNT_PROMPT_FILE.exists():
            raise uv.StopSweep("counting prompt file missing: %s" % uv.COUNT_PROMPT_FILE)
        atexit.register(self.restore, "process exit")
        status = "completed"
        try:
            # Always start with a short reference probe (stock voltage, memory at --mem-offset)
            # so the peak voltage and stock core clock are known before any step,
            # whatever the step order. It records no benchmark rows.
            self.reference_probe()
            if self.sweep == "undervolt" and self.base_clock is None:
                self.base_clock = a.core_mhz or self.stock_clock
            steps = self.make_steps()
            for ln in self.plan():
                self.log(ln)
            for st in self.order_steps(steps):
                self.run_step(st)
            if a.recheck_baseline:
                kind = {"memory": "mem", "core": "core_base"}.get(self.sweep, "uv_base")
                rc = {"name": "baseline-check", "pct": 0, "mv": None, "kind": kind}
                if kind == "mem":
                    rc["mem_offset"] = 0
                self.log("=== end-of-session stock re-run (drift check) ===")
                self.run_step(rc)
        except KeyboardInterrupt:
            status = "interrupted (Ctrl+C)"
            self.record_failure(status)
            self.log(status)
        except uv.StopSweep as exc:
            status = "stopped: %s" % exc
            self.record_failure(status)
            self.log("STOP: %s" % exc)
        except Exception as exc:
            status = "crashed: %r" % exc
            self.record_failure(status)
            self.log("CRASH: %r" % exc)
        finally:
            if not self.restore(status):
                status = "recovery failed"
        try:
            self.compare_with_baseline()
            self.write_summary()
        except Exception as exc:
            status = "summary failed"
            self.log("summary failed: %s" % exc)
        self.log("=== %s === results: %s" % (status, self.out))
        return 0 if status == "completed" else 1


def parse_args(argv):
    p = argparse.ArgumentParser(description="Strata GPU tuning benchmark suite (see SUITE.md)")
    p.add_argument("sweep", choices=["undervolt", "memory", "core", "all"])
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--manual", action="store_true")
    p.add_argument("--tool")
    p.add_argument("--allow-afterburner", action="store_true")
    p.add_argument("--model", default=uv.MODEL, help="model id served by the API")
    p.add_argument("--api-url", default=None, help="override the auto-discovered Strata API url")
    p.add_argument("--api-key", default=None, help="override the auto-discovered API key")
    p.add_argument("--order", choices=["sequential", "interleaved", "random"], default="sequential")
    p.add_argument("--order-seed", type=int, default=1)
    p.add_argument("--steps", type=int, nargs="+", default=[5, 10, 15])
    p.add_argument("--peak-mv", type=int, default=None)
    p.add_argument("--core-mhz", type=int, default=None)
    p.add_argument("--mem-offset", type=int, default=500)
    p.add_argument("--mem-base", type=int, default=None, help="factory base memory clock MHz (default: queried from card)")
    p.add_argument("--mem-clock-factor", type=float, default=4.0, help="HWiNFO real->effective memory factor (4 on GDDR6)")
    p.add_argument("--mem-offsets", type=int, nargs="+", default=[0, 100, 200, 300, 400, 500, 700])
    p.add_argument("--core-clocks", type=int, nargs="+", default=[1500, 1650, 1800, 1950, 2050])
    p.add_argument("--busy-clock-frac", type=float, default=0.85)
    p.add_argument("--clock-tol", type=float, default=60.0)
    p.add_argument("--strict-clock", action="store_true")
    p.add_argument("--power-limit", type=int, default=187)
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--realistic-runs", type=int, default=2)
    p.add_argument("--long-runs", type=int, default=1)
    p.add_argument("--warmups", type=int, default=1)
    p.add_argument("--count-tokens", type=int, default=6000)
    p.add_argument("--realistic-tokens", type=int, default=2000,
                   help="output allowance for prose/code workloads (default 2000; raise only with owner approval if 2000 still truncates)")
    p.add_argument("--qa-tokens", type=int, default=1500)
    p.add_argument("--long-decode-tokens", type=int, default=1500, help="decode length after a long context (longer averages out draft luck)")
    p.add_argument("--contexts", type=int, nargs="+", default=[4096, 16384, 32768])
    p.add_argument("--max-context", type=int, default=131072)
    p.add_argument("--skip-realistic", action="store_true")
    p.add_argument("--skip-correctness", action="store_true")
    p.add_argument("--skip-long", action="store_true")
    p.add_argument("--thinking", action="store_true")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--settle", type=float, default=5.0)
    p.add_argument("--verify-seconds", type=float, default=25.0)
    p.add_argument("--mem-tol", type=float, default=300.0, help="memory gate tolerance MHz (300 covers the ~200 MHz landing-short)")
    p.add_argument("--volt-tol-mv", type=int, default=25)
    p.add_argument("--strict-voltage", action="store_true")
    p.add_argument("--busy-load", type=float, default=80.0)
    p.add_argument("--busy-clock", type=float, default=1800.0)
    p.add_argument("--min-decode", type=float, default=20.0)
    p.add_argument("--max-decode", type=float, default=400.0)
    p.add_argument("--abort-similarity", type=float, default=0.5, help="legacy option; count uses exact prefix validation, prose/code similarity is diagnostic only")
    p.add_argument("--abort-similarity-long", type=float, default=0.2, help="legacy option; long-context similarity is diagnostic only")
    p.add_argument("--recheck-baseline", action="store_true", help="re-measure stock at the end (A/B/A); warns on drift")
    p.add_argument("--no-idle-check", action="store_true", help="skip the pre-run GPU-busy warning")
    p.add_argument("--outdir", default=str(uv.REPORTS))
    uv.add_reliability_args(p)
    args = uv.validate_args(p, p.parse_args(argv))
    if any(c <= 0 for c in args.core_clocks) or len(set(args.core_clocks)) != len(args.core_clocks):
        p.error("--core-clocks must contain unique positive clocks")
    if not 0 < args.busy_clock_frac <= 1:
        p.error("--busy-clock-frac must be in (0, 1]")
    return args


def run_one(args, sweep):
    import signal
    sw = SuiteSweep(argparse.Namespace(**vars(args)), sweep)
    if args.dry_run:
        return sw.run()

    def on_term(signum, frame):
        raise KeyboardInterrupt()
    for s in ("SIGTERM", "SIGBREAK"):
        try:
            signal.signal(getattr(signal, s), on_term)
        except Exception:
            pass
    try:
        return sw.run()
    except uv.StopSweep as exc:
        sw.restore("preflight failed")
        sw.log("STOP: %s" % exc)
        return 2
    except BaseException as exc:
        sw.restore("unhandled %r" % exc)
        raise


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] == "sidecar":
        # NPU/iGPU sidecar benchmark (sidecar_bench.py). Does not touch GPU settings.
        import sidecar_bench
        return sidecar_bench.main(argv[1:])
    args = parse_args(argv)
    if args.sweep == "all":
        rc = 0
        for s in ("undervolt", "memory", "core"):
            rc = run_one(args, s) or rc
            print()
            if rc and not args.dry_run:
                break
        return rc
    return run_one(args, args.sweep)


if __name__ == "__main__":
    sys.exit(main())
