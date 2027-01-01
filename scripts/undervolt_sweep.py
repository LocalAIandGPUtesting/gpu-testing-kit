#!/usr/bin/env python3
r"""undervolt_sweep.py - GPU core-undervolt sweep for a local LLM: tokens/s, power, correctness.

Kit version (rebased on the v2 sweep). Measures a same-day stock baseline, then
core-voltage undervolt steps, gating every step on correctness and on the
memory/voltage actually landing under load. Per-card values are measured or
parameterised: peak voltage and core-clock target are measured in the baseline;
power limit, memory offset/base and the busy thresholds are flags (defaults are
the RTX 3060 worked example, NOT requirements).

Portability vs the machine-specific original:
  - prompts load from prompts/ (kit layout) or the script folder; a missing
    long-prompt.txt warns loudly instead of silently using a tiny fallback.
  - --model / --api-url / --api-key override the Strata defaults. Full engine
    metrics (decode/prefill tok/s, draft acceptance) need Strata's /metrics.
  - memory base clock is queried from the card (--mem-base to override); the
    real->effective factor is --mem-clock-factor (4 on GDDR6; GDDR6X differs).
  - --mem-tol default 300 (covers the ~200 MHz landing-short); longctx_decode
    uses a lower similarity abort threshold (--abort-similarity-long) because
    stock temp-0 long-context output is intrinsically noisy (0.2-0.5).
  - restore() runs even if the first tool apply fails mid-write.

Statistical safeguards (kept from v2, acceptance flag corrected):
  - --recheck-baseline re-measures stock at the end (A/B/A) and warns on drift.
  - summary carries decode_tok_s_min/max; QA speed columns are blanked.
  - acceptance-drift is flagged PER workload/context (vs that workload's own
    baseline), not against a single global average.

See UNDERVOLT.md for usage.
"""
import argparse
import csv
import ctypes
import difflib
import json
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

LAB = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB))
PROMPTS_DIR = LAB / "prompts"

REPORTS = LAB / "reports"
MODEL = "qwen4-35b-a3b-gsq-rco-iq3_xxs"   # default only; override with --model


def _prompt_path(name):
    """Kit layout keeps prompts in prompts/; also accept the script folder."""
    for d in (PROMPTS_DIR, LAB):
        p = d / name
        if p.exists():
            return p
    return PROMPTS_DIR / name


COUNT_PROMPT_FILE = _prompt_path("exp1_benchmark_prompt.txt")
LONG_PROMPT_FILE = _prompt_path("long-prompt.txt")
TOOL_CANDIDATES = [
    "simple-nvidia-undervolt",
    r"C:\Program Files\simple-nvidia-undervolt\simple-nvidia-undervolt.exe",
    str(LAB / "simple-nvidia-undervolt.exe"),
]

# ---------------------------------------------------------------- prompts

PROSE_PROMPT = (
    "Write a clear, well-structured explanation of about 500 words on how a "
    "city library could reduce its energy use over the next five years. "
    "Use short paragraphs and cover lighting, heating, computers and staff "
    "routines. Do not use bullet points."
)
CODE_PROMPT = (
    "Write a Python module that implements an LRU cache class with get and "
    "put methods using a dictionary and a doubly linked list, plus a small "
    "set of unit tests using unittest. Include docstrings and comments that "
    "explain each part. Output only code."
)
KNOWN_ANSWERS = [
    {"id": "qa_json", "kind": "json",
     "prompt": "Return only a JSON object with ok set to true and count set to the integer 3. No other keys.",
     "expected": {"ok": True, "count": 3}},
    {"id": "qa_sort", "kind": "json",
     "prompt": "Sort these integers in ascending order and remove duplicates: 9, 2, -4, 2, 1. Return only a JSON array.",
     "expected": [-4, 1, 2, 9]},
    {"id": "qa_arith", "kind": "number",
     "prompt": "What is 17 * 23? Reply with only the number.",
     "expected": 391},
    {"id": "qa_ready", "kind": "text",
     "prompt": "Reply with exactly the word READY in uppercase and nothing else.",
     "expected": "READY"},
    {"id": "qa_capital", "kind": "text",
     "prompt": "What is the capital of Australia? Reply with only the city name.",
     "expected": "Canberra"},
]
LONG_TASK = ("\n\nSummarize the passage above in about 300 words, in plain "
             "prose, covering its main points in order.")
PREFILL_FALLBACK = (
    "Inference performance has two distinct phases. Prefill processes the "
    "whole prompt in parallel and is compute bound; decode emits tokens one "
    "at a time and is limited mostly by memory bandwidth. ")

# HWiNFO labels (exact, case-insensitive) -> column name. Taken from the
# voltage logger's mapping and _hwinfo_sample.py on this machine.
HW_LABELS = {
    "gpu core voltage": "voltage_v",
    "gpu core (nvvdd) input power (sum)": "nvvdd_power_w",
    "gpu power": "power_w",
    "gpu clock": "clock_mhz",
    "gpu effective clock": "effective_clock_mhz",
    "gpu memory clock": "mem_clock_real_mhz",
    "gpu temperature": "temp_c",
    "gpu hot spot temperature": "hotspot_c",
    "gpu core load": "core_load_pct",
    "gpu memory controller load": "mem_ctrl_load_pct",
    "performance limit - power": "pl_power",
    "performance limit - thermal": "pl_thermal",
    "performance limit - reliability voltage": "pl_reliability_voltage",
    "performance limit - max operating voltage": "pl_max_operating_voltage",
    "performance limit - utilization": "pl_utilization",
}
HW_COLS = list(HW_LABELS.values())

# CPU telemetry (added 2026-12-28). Labels confirmed from HWiNFO64 shared
# memory on this PC. Optional: a missing CPU sensor leaves the column blank
# and never stops a run. CPU labels are only matched inside CPU sensor
# groups (names start with "CPU ["), except RAM, which is in the System group.
#   cpu_clock_mhz = mean of the per-core "P-core N Clock" / "E-core N Clock"
#   cpu_pkg_temp_c = "CPU Package" temperature, DTS group preferred
CPU_LABELS = {
    "total cpu usage": "cpu_total_usage_pct",
    "max cpu/thread usage": "cpu_max_core_usage_pct",
    "average effective clock": "cpu_eff_clock_mhz",
    "cpu package power": "cpu_pkg_power_w",
}
CPU_CORE_CLOCK_RE = re.compile(r"^[pe]-core \d+ clock$")
CPU_COLS = ["cpu_total_usage_pct", "cpu_max_core_usage_pct", "cpu_clock_mhz",
            "cpu_eff_clock_mhz", "cpu_pkg_power_w", "cpu_pkg_temp_c", "ram_used_mb"]
CPU_RUN_FIELDS = [
    "cpu_total_usage_avg_pct", "cpu_total_usage_max_pct",
    "cpu_max_core_usage_avg_pct", "cpu_max_core_usage_max_pct",
    "cpu_clock_avg_mhz", "cpu_eff_clock_avg_mhz",
    "cpu_pkg_power_avg_w", "cpu_pkg_power_peak_w",
    "cpu_pkg_temp_avg_c", "cpu_pkg_temp_max_c",
    "ram_used_avg_mb", "ram_used_max_mb",
]

RUN_FIELDS = [
    "session", "time", "step", "step_pct", "target_mv", "core_target_mhz",
    "workload", "kind", "context_target", "run_index", "discarded",
    "prompt_tokens", "output_tokens", "reused", "prompt_read", "prompt_ms",
    "prefill_tok_s", "decode_ms", "decode_tok_s", "wall_s",
    "drafts_accepted", "drafts_offered", "draft_accept_rate",
    "hit_rate", "pcie_share", "finish_reason", "reasoning_chars",
    "busy_samples", "voltage_avg_v", "voltage_max_v", "power_avg_w",
    "power_peak_w", "nvvdd_avg_w", "nvvdd_peak_w", "clock_avg_mhz",
    "clock_median_mhz", "clock_min_mhz", "effective_clock_avg_mhz",
    "mem_clock_real_median_mhz", "mem_clock_eff_median_mhz",
    "temp_avg_c", "temp_max_c", "hotspot_max_c",
    "pl_power_frac", "pl_thermal_frac", "pl_reliability_voltage_frac",
    "pl_max_operating_voltage_frac", "pl_utilization_frac",
    "decode_tokens_per_joule", "similarity_vs_baseline", "exact_vs_baseline",
    "known_answer_pass", "flags", "output_file", "telemetry_file", "error",
] + CPU_RUN_FIELDS


class StopSweep(Exception):
    """Raised to abort the sweep safely (restore + report)."""


# ---------------------------------------------------------------- helpers

def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run_cmd(args, timeout=60):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


def smi_query(fields):
    rc, out = run_cmd(["nvidia-smi", "--query-gpu=" + ",".join(fields),
                       "--format=csv,nounits,noheader"])
    if rc != 0 or not out:
        raise StopSweep("nvidia-smi query failed: %s" % out)
    first = out.splitlines()[0]
    vals = []
    for x in first.split(","):
        x = x.strip().split()[0] if x.strip() else ""
        try:
            vals.append(float(x))
        except ValueError:
            vals.append(None)
    return vals


def process_running(image):
    try:
        rc, out = run_cmd(["tasklist", "/FI", "IMAGENAME eq " + image, "/NH"])
    except Exception:
        return False
    return image.lower() in out.lower()


def find_tool(explicit):
    if explicit:
        return explicit if Path(explicit).exists() else None
    for c in TOOL_CANDIDATES:
        w = shutil.which(c)
        if w:
            return w
        if Path(c).exists():
            return c
    return None


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def median(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


def mean(vals):
    vals = [v for v in vals if v is not None]
    return statistics.mean(vals) if vals else None


def r1(x, n=1):
    return round(x, n) if isinstance(x, (int, float)) else ""


def pct_change(new, base):
    if new is None or base in (None, 0):
        return None
    return (new - base) / base * 100.0


# ---------------------------------------------------------------- HWiNFO

class Sampler(threading.Thread):
    """Samples HWiNFO once per second in the background."""

    mapping_template = {}

    def __init__(self, hwinfo_reader):
        super().__init__(daemon=True)
        self.h = hwinfo_reader
        self.rows = []
        self.stop_evt = threading.Event()
        self.mapping = dict(Sampler.mapping_template)
        self.error = None

    def resolve(self):
        res = self.h.read_sensors()
        if not res.get("ok"):
            raise StopSweep("HWiNFO shared memory not reachable: %s. Start "
                            "HWiNFO64 with Shared Memory Support and the "
                            "Sensors window open." % res.get("error"))
        for r in res["readings"]:
            lab = r["label"].strip().lower()
            col = HW_LABELS.get(lab)
            if col and col not in self.mapping:
                self.mapping[col] = (r["sensor"], r["label"])
        missing = [c for c in HW_COLS if c not in self.mapping]
        try:
            self.resolve_cpu(res["readings"])
        except Exception:
            pass
        return missing

    def resolve_cpu(self, readings):
        clocks = []
        pkg_temp = None
        pkg_temp_dts = False
        for r in readings:
            lab = r["label"].strip().lower()
            sensor = str(r["sensor"])
            sl = sensor.lower()
            key = (r["sensor"], r["label"])
            if sl.startswith("cpu"):
                col = CPU_LABELS.get(lab)
                if col and col not in self.mapping:
                    self.mapping[col] = key
                if CPU_CORE_CLOCK_RE.match(lab):
                    clocks.append(key)
                if lab == "cpu package" and "\u00b0" in str(r.get("unit", "")):
                    dts = "dts" in sl
                    if pkg_temp is None or (dts and not pkg_temp_dts):
                        pkg_temp, pkg_temp_dts = key, dts
            elif lab == "physical memory used" and sl.startswith("system"):
                self.mapping.setdefault("ram_used_mb", key)
        if clocks and "_cpu_core_clocks" not in self.mapping:
            self.mapping["_cpu_core_clocks"] = clocks
        if pkg_temp is not None and "cpu_pkg_temp_c" not in self.mapping:
            self.mapping["cpu_pkg_temp_c"] = pkg_temp

    def cpu_missing(self):
        out = [c for c in CPU_COLS if c not in self.mapping]
        if "_cpu_core_clocks" in self.mapping and "cpu_clock_mhz" in out:
            out.remove("cpu_clock_mhz")
        return out

    def sample_once(self):
        res = self.h.read_sensors()
        if not res.get("ok"):
            self.error = res.get("error")
            return None
        vals = {}
        for r in res["readings"]:
            vals[(r["sensor"], r["label"])] = r["value"]
        row = {"t": time.time()}
        for col in HW_COLS:
            key = self.mapping.get(col)
            row[col] = vals.get(key) if key else None
        try:
            for col in CPU_COLS:
                if col == "cpu_clock_mhz":
                    continue
                key = self.mapping.get(col)
                row[col] = fnum(vals.get(key)) if key else None
            clocks = [fnum(vals.get(k)) for k in self.mapping.get("_cpu_core_clocks", [])]
            row["cpu_clock_mhz"] = mean(clocks)
        except Exception:
            for col in CPU_COLS:
                row.setdefault(col, None)
        return row

    def run(self):
        while not self.stop_evt.is_set():
            row = self.sample_once()
            if row:
                self.rows.append(row)
            self.stop_evt.wait(1.0)

    def stop(self):
        self.stop_evt.set()


def busy_rows(rows, load_min, clock_min):
    out = []
    for r in rows:
        load = fnum(r.get("core_load_pct"))
        clk = fnum(r.get("clock_mhz"))
        if load is not None and clk is not None and load >= load_min and clk > clock_min:
            out.append(r)
    return out


def summarize_busy(rows):
    s = {"busy_samples": len(rows)}
    if not rows:
        return s
    col = lambda c: [fnum(r.get(c)) for r in rows]
    s["voltage_avg_v"] = mean(col("voltage_v"))
    v = [x for x in col("voltage_v") if x is not None]
    s["voltage_max_v"] = max(v) if v else None
    s["power_avg_w"] = mean(col("power_w"))
    p = [x for x in col("power_w") if x is not None]
    s["power_peak_w"] = max(p) if p else None
    s["nvvdd_avg_w"] = mean(col("nvvdd_power_w"))
    n = [x for x in col("nvvdd_power_w") if x is not None]
    s["nvvdd_peak_w"] = max(n) if n else None
    s["clock_avg_mhz"] = mean(col("clock_mhz"))
    s["clock_median_mhz"] = median(col("clock_mhz"))
    c = [x for x in col("clock_mhz") if x is not None]
    s["clock_min_mhz"] = min(c) if c else None
    s["effective_clock_avg_mhz"] = mean(col("effective_clock_mhz"))
    s["mem_clock_real_median_mhz"] = median(col("mem_clock_real_mhz"))
    s["temp_avg_c"] = mean(col("temp_c"))
    t = [x for x in col("temp_c") if x is not None]
    s["temp_max_c"] = max(t) if t else None
    hs = [x for x in col("hotspot_c") if x is not None]
    s["hotspot_max_c"] = max(hs) if hs else None
    for flag in ("pl_power", "pl_thermal", "pl_reliability_voltage",
                 "pl_max_operating_voltage", "pl_utilization"):
        vals = [x for x in col(flag) if x is not None]
        s[flag + "_frac"] = (sum(1 for x in vals if x >= 0.5) / len(vals)) if vals else None
    try:
        def vals_of(c):
            return [x for x in col(c) if x is not None]
        s["cpu_total_usage_avg_pct"] = mean(col("cpu_total_usage_pct"))
        s["cpu_total_usage_max_pct"] = max(vals_of("cpu_total_usage_pct"), default=None)
        s["cpu_max_core_usage_avg_pct"] = mean(col("cpu_max_core_usage_pct"))
        s["cpu_max_core_usage_max_pct"] = max(vals_of("cpu_max_core_usage_pct"), default=None)
        s["cpu_clock_avg_mhz"] = mean(col("cpu_clock_mhz"))
        s["cpu_eff_clock_avg_mhz"] = mean(col("cpu_eff_clock_mhz"))
        s["cpu_pkg_power_avg_w"] = mean(col("cpu_pkg_power_w"))
        s["cpu_pkg_power_peak_w"] = max(vals_of("cpu_pkg_power_w"), default=None)
        s["cpu_pkg_temp_avg_c"] = mean(col("cpu_pkg_temp_c"))
        s["cpu_pkg_temp_max_c"] = max(vals_of("cpu_pkg_temp_c"), default=None)
        s["ram_used_avg_mb"] = mean(col("ram_used_mb"))
        s["ram_used_max_mb"] = max(vals_of("ram_used_mb"), default=None)
    except Exception:
        pass
    return s


# ---------------------------------------------------------------- Strata

class Strata:
    def __init__(self, model=None, url=None, key=None):
        self.model = model or MODEL
        if url and key:
            self.url, self.key = url, key
        else:
            import sustained_inference_test as sit
            self.url, self.key, _cli = sit._find_strata()
        if not (self.url and self.key):
            raise StopSweep("Could not find the running Strata server (ready file / API key). "
                            "Pass --api-url and --api-key to point at another server.")
        self.url = self.url.rstrip("/")

    def _req(self, path, body=None, timeout=1800):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.url + path, data=data,
            headers={"Authorization": "Bearer " + self.key,
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def chat(self, messages, max_tokens, seed, thinking, timeout=1800):
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens,
                "temperature": 0, "seed": seed, "stream": False}
        if not thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}
            body["reasoning_effort"] = "none"
        return self._req("/v1/chat/completions", body, timeout)

    def metrics(self):
        return self._req("/metrics", None, 15)


def _rec_epoch(v):
    t = fnum(v)
    if t is not None:
        return t / 1000.0 if t > 1e12 else t
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def request_record(metrics, t_start, wall_s=None, completion_tokens=None):
    """The finished-request record for the request we just sent.

    Picks the newest record whose time is at/after t_start. If record times
    are missing or on another clock, falls back to the newest record (the
    list is newest-first) and marks it, and flags a completion-token
    mismatch so a wrong match is visible in the results.
    """
    recs = metrics.get("requests") or []
    if not recs:
        return {}, "no request records in /metrics"
    timed = []
    for r in recs:
        t = _rec_epoch(r.get("time"))
        if t is not None and t_start - 2 <= t <= t_start + (wall_s or 0) + 30:
            timed.append((t, r))
    note = ""
    if timed:
        rec = max(timed, key=lambda x: x[0])[1]
    else:
        rec = recs[0]
        note = "request record matched by newest-first fallback"
    if completion_tokens is not None and rec.get("output_tokens") is not None:
        try:
            if int(rec["output_tokens"]) != int(completion_tokens):
                note = (note + "; " if note else "") + \
                    "record output_tokens %s != response %s" % (rec["output_tokens"], completion_tokens)
        except (TypeError, ValueError):
            pass
    return rec, note


# ---------------------------------------------------------------- text compare

THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def answer_text(msg):
    content = msg.get("content") or ""
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    if "<think>" in content:
        reasoning += "".join(THINK_RE.findall(content))
        content = THINK_RE.sub("", content)
    return content.strip(), reasoning


def similarity(a, b):
    if a is None or b is None:
        return None
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def extract_json(text):
    text = text.strip()
    text = re.sub(r"^~~~(?:json)?|~~~$", "", text.replace(chr(96) * 3 + "json", "").replace(chr(96) * 3, "")).strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"(\{.*\}|\[.*\])", text, re.S)
        if m:
            try:
                return json.loads(m.group(1))
            except Exception:
                return None
    return None


def check_known(kind, expected, text):
    t = text.strip()
    if kind == "json":
        return extract_json(t) == expected
    if kind == "number":
        nums = re.findall(r"-?\d+(?:\.\d+)?", t.replace(",", ""))
        return bool(nums) and abs(float(nums[-1]) - float(expected)) < 1e-9 and len(t) <= 40
    if kind == "text":
        return t.strip(" .!\n").lower() == str(expected).lower()
    return None


# ---------------------------------------------------------------- sweep

class Sweep:
    def __init__(self, args):
        self.a = args
        self.session = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.out = Path(args.outdir) / ("undervolt_" + self.session)
        self.log_lines = []
        self.rows = []
        self.baseline_outputs = {}
        self.tool = None
        self.tuned = False          # True once we changed GPU tuning
        self.restored = False
        self.strata = None
        self.hw = None
        self.peak_mv = args.peak_mv
        self.peak_source = "parameter" if args.peak_mv else "measured in baseline"
        self.base_clock = args.core_mhz
        self.steps = []
        self.context_limit = args.max_context

    # ---- logging
    def log(self, msg):
        line = time.strftime("%H:%M:%S ") + msg
        self.log_lines.append(line)
        print(line, flush=True)
        if not self.a.dry_run:
            self.out.mkdir(parents=True, exist_ok=True)
            with open(self.out / "undervolt_log.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n")

    # ---- plan
    def build_contexts(self):
        ctxs = []
        for c in self.a.contexts:
            if c + self.a.long_decode_tokens + 64 > self.context_limit:
                self.log("context %d skipped: exceeds configured context %d"
                         % (c, self.context_limit))
                continue
            ctxs.append(c)
        return ctxs

    def plan(self):
        a = self.a
        pcts = [0] + [-abs(p) for p in a.steps]
        lines = []
        lines.append("Undervolt sweep plan (session %s)" % self.session)
        lines.append("  mode: %s" % ("manual (you apply each setting)" if a.manual else "tool (simple-nvidia-undervolt)"))
        lines.append("  memory: +%d MHz (expect ~%d MHz effective under load)" % (a.mem_offset, self.mem_base_clock() + a.mem_offset))
        lines.append("  power limit: must be %d W (never changed by this script)" % a.power_limit)
        peak = self.peak_mv if self.peak_mv else 1081
        lines.append("  peak voltage reference: %s" % (
            "%d mV (parameter)" % self.peak_mv if self.peak_mv
            else "measured during baseline (1.081 V = 1081 mV observed earlier)"))
        lines.append("  core clock target: %s" % (
            "%d MHz" % a.core_mhz if a.core_mhz else "baseline under-load median core clock"))
        for p in pcts:
            if p == 0:
                lines.append("  step baseline: stock voltage, memory +%d" % a.mem_offset)
                if not a.manual:
                    lines.append("      %s" % self.cmd_str(self.restore_cmd()))
            else:
                mv = int(round(peak * (1 + p / 100.0)))
                lines.append("  step %d%%: cap %d mV%s" % (p, mv, "" if self.peak_mv else " (if baseline peak is 1081 mV)"))
                if not a.manual:
                    lines.append("      %s" % self.cmd_str(self.tune_cmd(mv, a.core_mhz or 1950)))
        lines.append("  restore at end / on error: stock voltage, memory +%d kept" % a.mem_offset)
        if a.recheck_baseline:
            lines.append("  step baseline-check: stock again at end (drift control - compare with baseline)")
        if not a.manual:
            lines.append("      %s" % self.cmd_str(self.restore_cmd()))
        ctxs = self.build_contexts()
        lines.append("  per step: %d discarded warmup; workloads:" % a.warmups)
        lines.append("    count  (fixed counting prompt, max %d tokens) x %d" % (a.count_tokens, a.runs))
        if not a.skip_realistic:
            lines.append("    prose  (fixed prose prompt, max %d tokens) x %d" % (a.realistic_tokens, a.realistic_runs))
            lines.append("    code   (fixed code prompt, max %d tokens) x %d" % (a.realistic_tokens, a.realistic_runs))
        if not a.skip_correctness:
            lines.append("    known-answer questions x %d, plus output comparison of count/prose/code vs baseline" % len(KNOWN_ANSWERS))
        if not a.skip_long:
            lines.append("    longctx_prefill (cold, random prefix) at %s x %d" % (ctxs, a.long_runs))
            lines.append("    longctx_decode  (decode after that context, max %d tokens) x %d" % (a.long_decode_tokens, a.long_runs))
        lines.append("  thinking: %s; temperature 0; seed %d" % ("kept as server default" if a.thinking else "requested off", a.seed))
        lines.append("  estimated runtime: %s" % self.estimate(len(pcts) + (1 if a.recheck_baseline else 0), ctxs))
        lines.append("  output folder: %s" % self.out)
        return lines

    def estimate(self, n_steps, ctxs):
        a = self.a
        tps = 140.0
        per = a.warmups * (min(a.count_tokens, 1500) / tps + 8)
        per += a.runs * (a.count_tokens / tps + 8)
        if not a.skip_realistic:
            per += 2 * a.realistic_runs * (a.realistic_tokens / 100.0 + 8)
        if not a.skip_correctness:
            per += len(KNOWN_ANSWERS) * 12
        if not a.skip_long:
            for c in ctxs:
                per += a.long_runs * (c / 1800.0 + 6)                 # cold prefill
                per += a.long_runs * (c / 1800.0 + a.long_decode_tokens / 110.0 + 8)  # decode
        per += 75  # apply, settle, verify
        total = per * n_steps
        return "~%d min total (%d steps x ~%.1f min), rough" % (round(total / 60), n_steps, per / 60)

    def tool_name(self):
        return self.tool or "simple-nvidia-undervolt"

    def cmd_str(self, args):
        return " ".join('"%s"' % x if " " in x else x for x in args)

    def restore_cmd(self):
        return [self.tool_name(), "--mem-offset", str(self.a.mem_offset), "--no-persist"]

    def tune_cmd(self, mv, mhz):
        return [self.tool_name(), "--mv", str(mv), "--mhz", str(int(mhz)),
                "--mem-offset", str(self.a.mem_offset), "--no-persist"]

    # ---- GPU state
    def mem_base_clock(self):
        """Factory base memory clock (the tool's --mem-offset reference).
        Queried from the card instead of hardcoding the 3060's 7501 MHz."""
        if self.a.mem_base:
            return float(self.a.mem_base)
        if getattr(self, "_mem_base", None) is None:
            try:
                self._mem_base = smi_query(["clocks.max.memory"])[0] or 7501.0
            except Exception:
                self._mem_base = 7501.0
        return self._mem_base

    def idle_check(self):
        """Warn (non-fatal) if the GPU is busy before the sweep starts."""
        if self.a.no_idle_check:
            return
        busy = []
        for _ in range(5):
            try:
                u = smi_query(["utilization.gpu"])[0]
            except Exception:
                return
            if u is not None and u > 10:
                busy.append(int(u))
            time.sleep(1.0)
        if busy:
            self.log("WARNING: GPU looks busy before the sweep (util %s%%). Close "
                     "chats/agents or the results will be contaminated." % busy)

    def check_power_limit(self, where):
        pl, enf = (smi_query(["power.limit", "enforced.power.limit"]) + [None, None])[:2]
        self.log("power limit (%s): set %s W, enforced %s W" % (where, pl, enf))
        if pl is None or abs(pl - self.a.power_limit) > 0.6:
            raise StopSweep("Power limit is %s W, expected %d W. Set it to %d W "
                            "yourself (e.g. gpu-tune.py apply --pl <max>) and "
                            "re-run. This script never changes the power limit."
                            % (pl, self.a.power_limit, self.a.power_limit))

    def apply_tool(self, cmd, what):
        self.log("%s: %s" % (what, self.cmd_str(cmd)))
        # Mark intent BEFORE the call: if the tool fails mid-write and leaves a
        # partial curve, restore() must still run (it skips when tuned=False).
        self.tuned = True
        rc, out = run_cmd(cmd, timeout=120)
        for ln in out.splitlines()[-12:]:
            self.log("    | " + ln)
        if rc != 0:
            raise StopSweep("%s failed (exit %d)" % (what, rc))
        time.sleep(self.a.settle)

    def manual_pause(self, text):
        print("\n>>> MANUAL STEP: " + text)
        print(">>> Press Enter when done, or type 'abort' to stop: ", end="", flush=True)
        ans = input().strip().lower()
        if ans == "abort":
            raise StopSweep("aborted by user at manual step")

    def restore(self, reason):
        if self.restored or not self.tuned:
            return
        self.restored = True
        try:
            if self.a.manual:
                print("\n>>> RESTORE (%s): put the core voltage back to stock and keep "
                      "memory +%d. Press Enter when done." % (reason, self.a.mem_offset))
                try:
                    input()
                except Exception:
                    pass
            else:
                cmd = self.restore_cmd()
                self.log("restore (%s): %s" % (reason, self.cmd_str(cmd)))
                rc, out = run_cmd(cmd, timeout=120)
                self.log("    restore exit %d: %s" % (rc, out.splitlines()[-1] if out else ""))
                if rc != 0:
                    self.log("    RESTORE FAILED - run the command above yourself as admin.")
        except Exception as exc:
            self.log("restore error: %s" % exc)

    # ---- verification under load
    def short_load(self, seconds):
        """Generate while sampling; returns busy HWiNFO rows."""
        sampler = Sampler(self.hw)
        sampler.start()
        err = {}
        holder = {}

        def gen():
            try:
                body = {"model": self.strata.model, "messages": [{"role": "user", "content":
                        "Count from 1 to 3000, one number per line, no other text."}],
                        "max_tokens": 3000, "temperature": 0, "seed": self.a.seed,
                        "stream": True}
                if not self.a.thinking:
                    body["chat_template_kwargs"] = {"enable_thinking": False}
                    body["reasoning_effort"] = "none"
                req = urllib.request.Request(
                    self.strata.url + "/v1/chat/completions",
                    data=json.dumps(body).encode(),
                    headers={"Authorization": "Bearer " + self.strata.key,
                             "Content-Type": "application/json"})
                resp = urllib.request.urlopen(req, timeout=600)
                holder["resp"] = resp
                for _ in resp:          # drain stream until closed or finished
                    if holder.get("cancel"):
                        break
                resp.close()
            except Exception as exc:
                if not holder.get("cancel"):
                    err["e"] = exc
        th = threading.Thread(target=gen, daemon=True)
        th.start()
        time.sleep(seconds)
        holder["cancel"] = True
        resp = holder.get("resp")
        if resp is not None:
            try:
                resp.close()            # client disconnect -> server stops generating
            except Exception:
                pass
        th.join(timeout=30)
        time.sleep(2.0)
        sampler.stop()
        sampler.join(timeout=3)
        if "e" in err:
            raise StopSweep("verification generation failed: %s" % err["e"])
        return busy_rows(sampler.rows, self.a.busy_load, self.a.busy_clock)

    def verify_under_load(self, step_name, target_mv, clock_target):
        rows = self.short_load(self.a.verify_seconds)
        self.check_power_limit("verify " + step_name)
        if len(rows) < 3:
            raise StopSweep("verification: only %d busy samples from HWiNFO" % len(rows))
        mem_real = median([fnum(r.get("mem_clock_real_mhz")) for r in rows])
        smi_mem = smi_query(["clocks.current.memory"])[0]
        eff = mem_real * self.a.mem_clock_factor if mem_real else None
        expect = self.mem_base_clock() + self.a.mem_offset
        volt = [fnum(r.get("voltage_v")) for r in rows if fnum(r.get("voltage_v")) is not None]
        clk = median([fnum(r.get("clock_mhz")) for r in rows])
        self.log("verify %s: memory HWiNFO %.0f MHz real (~%.0f effective), nvidia-smi %s; "
                 "core clock median %s; voltage median %s V max %s V; busy samples %d"
                 % (step_name, mem_real or 0, eff or 0, smi_mem, r1(clk),
                    r1(median(volt), 3), r1(max(volt), 3) if volt else "", len(rows)))
        mem_ok = (eff is not None and abs(eff - expect) <= self.a.mem_tol) or \
                 (smi_mem is not None and abs(smi_mem - expect) <= self.a.mem_tol)
        if not mem_ok:
            raise StopSweep("memory clock under load is not ~%d MHz (effective). "
                            "Is memory +%d applied?" % (expect, self.a.mem_offset))
        if target_mv and volt:
            vmax = max(volt) * 1000
            if vmax > target_mv + self.a.volt_tol_mv:
                self.log("WARNING: voltage under load reached %.0f mV, above the %d mV cap "
                         "(+%d mV tolerance). The cap may not be applied." % (vmax, target_mv, self.a.volt_tol_mv))
                if self.a.strict_voltage:
                    raise StopSweep("voltage cap not observed under load")
        return {"mem_eff": eff, "clock": clk, "volt_max": max(volt) if volt else None,
                "volt_median": median(volt)}

    # ---- one request with telemetry
    def do_request(self, step, messages, max_tokens, workload, kind, context_target,
                   run_index, discarded):
        row = {k: "" for k in RUN_FIELDS}
        row.update({"session": self.session, "time": now(), "step": step["name"],
                    "step_pct": step["pct"], "target_mv": step.get("mv") or "",
                    "core_target_mhz": r1(self.base_clock, 0), "workload": workload,
                    "kind": kind, "context_target": context_target or "",
                    "run_index": run_index, "discarded": int(discarded)})
        sampler = Sampler(self.hw)
        sampler.start()
        t0 = time.time()
        m0 = time.monotonic()
        text = ""
        try:
            resp = self.strata.chat(messages, max_tokens, self.a.seed, self.a.thinking)
        except Exception as exc:
            sampler.stop()
            row["error"] = "request failed: %s" % exc
            self.append_row(row)
            raise StopSweep("Strata request failed (%s/%s): %s" % (step["name"], workload, exc))
        wall = time.monotonic() - m0
        time.sleep(1.2)
        sampler.stop()
        sampler.join(timeout=3)
        choice = (resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        text, reasoning = answer_text(msg)
        usage = resp.get("usage") or {}
        try:
            rec, note = request_record(self.strata.metrics(), t0, wall,
                                       usage.get("completion_tokens"))
            if note:
                row["flags"] = note
        except Exception as exc:
            rec = {}
            row["flags"] = "metrics unavailable: %s" % exc
        busy = busy_rows(sampler.rows, self.a.busy_load, self.a.busy_clock)
        s = summarize_busy(busy)
        ptok = rec.get("prompt_tokens", usage.get("prompt_tokens"))
        otok = rec.get("output_tokens", usage.get("completion_tokens"))
        pms = fnum(rec.get("prompt_ms"))
        pread = fnum(rec.get("prompt_read"))
        prefill = (pread / (pms / 1000.0)) if (pms and pread) else None
        da, do = fnum(rec.get("drafts_accepted")), fnum(rec.get("drafts_offered"))
        row.update({
            "prompt_tokens": ptok, "output_tokens": otok,
            "reused": rec.get("reused", ""), "prompt_read": rec.get("prompt_read", ""),
            "prompt_ms": rec.get("prompt_ms", ""), "prefill_tok_s": r1(prefill),
            "decode_ms": rec.get("decode_ms", ""), "decode_tok_s": rec.get("decode_tok_s", ""),
            "wall_s": r1(wall),
            "drafts_accepted": rec.get("drafts_accepted", ""),
            "drafts_offered": rec.get("drafts_offered", ""),
            "draft_accept_rate": r1(da / do, 4) if (da is not None and do) else "",
            "hit_rate": rec.get("hit_rate", ""), "pcie_share": rec.get("pcie_share", ""),
            "finish_reason": choice.get("finish_reason", ""),
            "reasoning_chars": len(reasoning),
        })
        for k, v in s.items():
            if k in row:
                row[k] = r1(v, 3 if "voltage" in k or k.endswith("_frac") else 1)
        if s.get("mem_clock_real_median_mhz"):
            row["mem_clock_eff_median_mhz"] = r1(s["mem_clock_real_median_mhz"] * 4, 0)
        dec_ms = fnum(rec.get("decode_ms"))
        if kind == "decode" and s.get("power_avg_w") and dec_ms and fnum(otok):
            row["decode_tokens_per_joule"] = r1(fnum(otok) / (s["power_avg_w"] * dec_ms / 1000.0), 3)
        # save outputs + telemetry
        tag = "%s_%s_%s_r%s%s" % (step["name"], workload, context_target or "short",
                                  run_index, "_warmup" if discarded else "")
        self.out.mkdir(parents=True, exist_ok=True)
        of = self.out / "outputs" / (tag + ".txt")
        of.parent.mkdir(parents=True, exist_ok=True)
        of.write_text(text, encoding="utf-8")
        row["output_file"] = str(of)
        tf = self.out / "telemetry" / (tag + ".csv")
        tf.parent.mkdir(parents=True, exist_ok=True)
        with open(tf, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["epoch_s"] + HW_COLS + CPU_COLS)
            for r in sampler.rows:
                w.writerow([r1(r["t"], 3)] + [r.get(c) if r.get(c) is not None else ""
                                             for c in HW_COLS + CPU_COLS])
        row["telemetry_file"] = str(tf)
        return row, text

    def append_row(self, row):
        self.rows.append(row)
        path = self.out / "undervolt_runs.csv"
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=RUN_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)

    def plausibility(self, row, text, kind):
        flags = []
        if kind == "decode":
            d = fnum(row.get("decode_tok_s"))
            if d is None:
                flags.append("no decode_tok_s")
            elif d < self.a.min_decode or d > self.a.max_decode:
                flags.append("implausible decode_tok_s %s" % d)
            if not text and not row.get("reasoning_chars"):
                flags.append("empty output")
        if kind == "prefill":
            pr = fnum(row.get("prefill_tok_s"))
            if pr is None:
                flags.append("no prefill timing")
            reused = fnum(row.get("reused"))
            if reused is not None and reused > 64:
                flags.append("prefill not cold: %d prompt tokens reused" % int(reused))
        if not row.get("busy_samples"):
            flags.append("no busy HWiNFO samples")
        return flags

    # ---- prompt builders
    def count_messages(self):
        return [{"role": "user", "content": COUNT_PROMPT_FILE.read_text(encoding="utf-8")}]

    def long_corpus(self):
        if LONG_PROMPT_FILE.exists():
            return LONG_PROMPT_FILE.read_text(encoding="utf-8")
        if not getattr(self, "_warned_fallback", False):
            self._warned_fallback = True
            self.log("WARNING: long-prompt.txt not found at %s; using a tiny repeated "
                     "fallback corpus. Long-context results will NOT match the published "
                     "session. Put long-prompt.txt in prompts/." % LONG_PROMPT_FILE)
        return PREFILL_FALLBACK

    def long_text(self, target_tokens, tail):
        # ~3.3 chars/token for this prose; the actual count is recorded from usage.
        need = int(target_tokens * 3.3)
        base = self.long_corpus()
        reps = max(1, need // max(1, len(base)) + 1)
        body = "\n\n".join(base for _ in range(reps))[:need]
        nonce = uuid.uuid4().hex
        return nonce + "\n" + body + tail

    # ---- a step
    def run_step(self, step, is_baseline):
        a = self.a
        name = step["name"]
        self.log("=== step %s ===" % name)
        if a.manual:
            if is_baseline:
                self.manual_pause("Set core voltage to STOCK, memory +%d, power limit %d W."
                                  % (a.mem_offset, a.power_limit))
            else:
                self.manual_pause("Apply core voltage cap %d mV at %d MHz, memory +%d, power limit %d W."
                                  % (step["mv"], int(self.base_clock), a.mem_offset, a.power_limit))
            self.tuned = True
        else:
            if is_baseline:
                self.apply_tool(self.restore_cmd(), "baseline: stock voltage + memory +%d" % a.mem_offset)
            else:
                self.apply_tool(self.tune_cmd(step["mv"], self.base_clock),
                                "apply %s: %d mV @ %d MHz" % (name, step["mv"], int(self.base_clock)))
        self.check_power_limit(name)
        v = self.verify_under_load(name, None if is_baseline else step["mv"], self.base_clock)
        if is_baseline:
            if self.peak_mv is None:
                if v["volt_max"] is None:
                    raise StopSweep("could not measure core voltage in baseline; pass --peak-mv")
                self.peak_mv = int(round(v["volt_max"] * 1000))
                self.log("baseline under-load peak voltage: %d mV" % self.peak_mv)
            if a.core_mhz is None:
                self.base_clock = int(round(v["clock"])) if v["clock"] else 1950
                self.log("baseline under-load median core clock: %d MHz (used as --mhz target)" % self.base_clock)
            self.compute_step_mv()

        # warmup (discarded)
        for w in range(a.warmups):
            row, text = self.do_request(step, self.count_messages(), min(a.count_tokens, 1500),
                                        "count", "decode", None, w + 1, True)
            self.append_row(row)
            self.log("warmup %d discarded: decode %s tok/s" % (w + 1, row["decode_tok_s"]))

        outputs = {}

        def measured(messages, max_tokens, workload, kind, ctx, idx):
            row, text = self.do_request(step, messages, max_tokens, workload, kind, ctx, idx, False)
            key = (workload, ctx)
            if kind == "decode" and workload in ("count", "prose", "code", "longctx_decode"):
                if is_baseline and idx == 1:
                    self.baseline_outputs[key] = text
                base = self.baseline_outputs.get(key)
                if base is not None:
                    sim = similarity(text, base)
                    row["similarity_vs_baseline"] = r1(sim, 4)
                    row["exact_vs_baseline"] = int(text == base)
            flags = self.plausibility(row, text, kind)
            if flags:
                row["flags"] = "; ".join([x for x in [row["flags"]] + flags if x])
            self.append_row(row)
            self.log("%s %s%s run %d: decode %s tok/s | prefill %s | power %s W | %s V | clk %s | drafts %s/%s | sim %s%s"
                     % (name, workload, ("@" + str(ctx)) if ctx else "", idx, row["decode_tok_s"],
                        row["prefill_tok_s"], row["power_avg_w"], row["voltage_avg_v"],
                        row["clock_median_mhz"], row["drafts_accepted"], row["drafts_offered"],
                        row["similarity_vs_baseline"], (" | FLAGS: " + "; ".join(flags)) if flags else ""))
            hard = [f for f in flags if f.startswith("implausible") or f == "empty output"]
            if hard:
                raise StopSweep("implausible output in %s/%s: %s" % (name, workload, "; ".join(hard)))
            # Long-context prose is intrinsically noisy (stock temp-0 runs land
            # at 0.2-0.5 similarity), so it gets a lower abort threshold than
            # the structured count/prose/code workloads.
            sim_thr = a.abort_similarity_long if workload == "longctx_decode" else a.abort_similarity
            if kind == "decode" and row["similarity_vs_baseline"] != "" and \
                    fnum(row["similarity_vs_baseline"]) is not None and \
                    fnum(row["similarity_vs_baseline"]) < sim_thr:
                raise StopSweep("output diverged strongly from baseline (similarity %s < %s) in %s/%s - "
                                "possible instability" % (row["similarity_vs_baseline"], sim_thr, name, workload))
            return row

        for i in range(1, a.runs + 1):
            measured(self.count_messages(), a.count_tokens, "count", "decode", None, i)
        if not a.skip_realistic:
            for i in range(1, a.realistic_runs + 1):
                measured([{"role": "user", "content": PROSE_PROMPT}], a.realistic_tokens, "prose", "decode", None, i)
            for i in range(1, a.realistic_runs + 1):
                measured([{"role": "user", "content": CODE_PROMPT}], a.realistic_tokens, "code", "decode", None, i)
        if not a.skip_correctness:
            for q in KNOWN_ANSWERS:
                row, text = self.do_request(step, [{"role": "user", "content": q["prompt"]}],
                                            a.qa_tokens, q["id"], "correctness", None, 1, False)
                ok = check_known(q["kind"], q["expected"], text)
                row["known_answer_pass"] = int(bool(ok))
                if is_baseline:
                    self.baseline_outputs[(q["id"], None)] = text
                base = self.baseline_outputs.get((q["id"], None))
                if base is not None:
                    row["similarity_vs_baseline"] = r1(similarity(text, base), 4)
                    row["exact_vs_baseline"] = int(text == base)
                if not ok:
                    row["flags"] = "known answer mismatch"
                self.append_row(row)
                self.log("%s %s: %s | answer %r" % (name, q["id"], "PASS" if ok else "MISMATCH", text[:60]))
        if not a.skip_long:
            for ctx in self.build_contexts():
                for i in range(1, a.long_runs + 1):
                    measured([{"role": "user", "content": self.long_text(ctx, "")}], 1,
                             "longctx_prefill", "prefill", ctx, i)
                for i in range(1, a.long_runs + 1):
                    measured([{"role": "user", "content": self.long_text(ctx, LONG_TASK)}],
                             a.long_decode_tokens, "longctx_decode", "decode", ctx, i)

    def compute_step_mv(self):
        self.steps = [{"name": "baseline", "pct": 0, "mv": None}]
        for p in self.a.steps:
            p = -abs(p)
            mv = int(round(self.peak_mv * (1 + p / 100.0)))
            self.steps.append({"name": "uv%d" % abs(p), "pct": p, "mv": mv})
        if self.a.recheck_baseline:
            self.steps.append({"name": "baseline-check", "pct": 0, "mv": None})
        self.log("steps: " + ", ".join("%s%s" % (s["name"], (" (%d mV)" % s["mv"]) if s["mv"] else "")
                                       for s in self.steps))

    # ---- summary
    def write_summary(self):
        groups = {}
        for r in self.rows:
            if str(r.get("discarded")) == "1" or r.get("error"):
                continue
            groups.setdefault((r["step"], r["workload"], str(r["context_target"])), []).append(r)
        fields = ["step", "step_pct", "target_mv", "workload", "kind", "context_target", "n",
                  "decode_tok_s_median", "decode_tok_s_min", "decode_tok_s_max", "decode_change_pct",
                  "prefill_tok_s_median",
                  "prefill_change_pct", "power_avg_w", "power_peak_w", "power_change_pct",
                  "nvvdd_avg_w", "decode_tokens_per_joule", "tpj_change_pct",
                  "voltage_avg_v", "clock_median_mhz", "effective_clock_avg_mhz",
                  "temp_max_c", "hotspot_max_c", "pl_power_frac", "pl_thermal_frac",
                  "draft_accept_rate", "similarity_min", "known_answer_pass", "flags"]
        base = {}
        base_acc = {}
        out_rows = []
        order = [s["name"] for s in self.steps]
        for (step, wl, ctx), rs in sorted(groups.items(), key=lambda kv: (order.index(kv[0][0]) if kv[0][0] in order else 99, kv[0][1], kv[0][2])):
            dec = median([fnum(r["decode_tok_s"]) for r in rs])
            decs = [fnum(r["decode_tok_s"]) for r in rs if fnum(r["decode_tok_s"]) is not None]
            pre = median([fnum(r["prefill_tok_s"]) for r in rs])
            pw = mean([fnum(r["power_avg_w"]) for r in rs])
            tpj = median([fnum(r["decode_tokens_per_joule"]) for r in rs])
            sims = [fnum(r["similarity_vs_baseline"]) for r in rs if fnum(r["similarity_vs_baseline"]) is not None]
            ka = [r["known_answer_pass"] for r in rs if r["known_answer_pass"] != ""]
            row = {
                "step": step, "step_pct": rs[0]["step_pct"], "target_mv": rs[0]["target_mv"],
                "workload": wl, "kind": rs[0]["kind"], "context_target": ctx, "n": len(rs),
                "decode_tok_s_median": r1(dec),
                "decode_tok_s_min": r1(min(decs)) if decs else "",
                "decode_tok_s_max": r1(max(decs)) if decs else "",
                "prefill_tok_s_median": r1(pre),
                "power_avg_w": r1(pw), "power_peak_w": r1(max([fnum(r["power_peak_w"]) for r in rs if fnum(r["power_peak_w"]) is not None], default=None)),
                "nvvdd_avg_w": r1(mean([fnum(r["nvvdd_avg_w"]) for r in rs])),
                "decode_tokens_per_joule": r1(tpj, 3),
                "voltage_avg_v": r1(mean([fnum(r["voltage_avg_v"]) for r in rs]), 3),
                "clock_median_mhz": r1(median([fnum(r["clock_median_mhz"]) for r in rs]), 0),
                "effective_clock_avg_mhz": r1(mean([fnum(r["effective_clock_avg_mhz"]) for r in rs]), 0),
                "temp_max_c": r1(max([fnum(r["temp_max_c"]) for r in rs if fnum(r["temp_max_c"]) is not None], default=None)),
                "hotspot_max_c": r1(max([fnum(r["hotspot_max_c"]) for r in rs if fnum(r["hotspot_max_c"]) is not None], default=None)),
                "pl_power_frac": r1(mean([fnum(r["pl_power_frac"]) for r in rs]), 3),
                "pl_thermal_frac": r1(mean([fnum(r["pl_thermal_frac"]) for r in rs]), 3),
                "draft_accept_rate": r1(mean([fnum(r["draft_accept_rate"]) for r in rs]), 4),
                "similarity_min": r1(min(sims), 4) if sims else "",
                "known_answer_pass": ("%d/%d" % (sum(int(x) for x in ka), len(ka))) if ka else "",
                "flags": "; ".join(sorted(set(f for r in rs for f in str(r["flags"]).split("; ") if f))),
            }
            if step == "baseline":
                base[(wl, ctx)] = (dec, pre, pw, tpj)
                accs = [fnum(r["draft_accept_rate"]) for r in rs if fnum(r["draft_accept_rate"]) is not None]
                if accs:
                    base_acc[(wl, ctx)] = mean(accs)
            b = base.get((wl, ctx))
            if b:
                row["decode_change_pct"] = r1(pct_change(dec, b[0]))
                row["prefill_change_pct"] = r1(pct_change(pre, b[1]))
                row["power_change_pct"] = r1(pct_change(pw, b[2]))
                row["tpj_change_pct"] = r1(pct_change(tpj, b[3]))
            if rs[0]["kind"] == "correctness":
                # short known-answer runs: speed figures are noise, not signal
                for k in ("decode_tok_s_median", "decode_tok_s_min", "decode_tok_s_max",
                          "decode_change_pct", "prefill_tok_s_median", "prefill_change_pct"):
                    row[k] = ""
            out_rows.append(row)
        for row in out_rows:
            rate = fnum(row.get("draft_accept_rate"))
            ba = base_acc.get((row["workload"], row["context_target"]))
            if rate is not None and ba is not None and row.get("kind") == "decode" \
                    and abs(rate - ba) > 0.03:
                row["flags"] = "; ".join([x for x in [row["flags"],
                    "acceptance-drift vs baseline (%+.3f)" % (rate - ba)] if x])
        for row in out_rows:
            if row["step"] == "baseline-check" and row["workload"] == "count":
                ch = fnum(row.get("decode_change_pct"))
                if ch is not None and abs(ch) > 3.0:
                    self.log("DRIFT WARNING: count baseline-check decode is %+.1f%% from baseline - "
                             "session may be drift-contaminated; treat the deltas with care" % ch)
        path = self.out / "undervolt_summary.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in out_rows:
                w.writerow({k: r.get(k, "") for k in fields})
        lines = ["Undervolt sweep summary (session %s)" % self.session,
                 "peak voltage reference: %s mV (%s); core clock target: %s MHz" % (self.peak_mv, self.peak_source, self.base_clock),
                 "changes are vs the baseline step for the same workload and context", ""]
        hdr = "%-9s %-16s %-7s %3s %8s %7s %8s %7s %7s %7s %7s %6s %6s %6s %s" % (
            "step", "workload", "ctx", "n", "decode", "d%", "prefill", "p%", "W avg", "W peak", "tok/J", "sim", "tmax", "hot", "known")
        lines.append(hdr)
        for r in out_rows:
            lines.append("%-9s %-16s %-7s %3s %8s %7s %8s %7s %7s %7s %7s %6s %6s %6s %s" % (
                r["step"], r["workload"], r["context_target"], r["n"], r["decode_tok_s_median"],
                r.get("decode_change_pct", ""), r["prefill_tok_s_median"], r.get("prefill_change_pct", ""),
                r["power_avg_w"], r["power_peak_w"], r["decode_tokens_per_joule"], r["similarity_min"],
                r["temp_max_c"], r["hotspot_max_c"], r["known_answer_pass"]))
        txt = "\n".join(lines) + "\n"
        (self.out / "undervolt_summary.txt").write_text(txt, encoding="utf-8")
        print("\n" + txt)
        self.log("summary written: %s" % path)

    # ---- main
    def run(self):
        a = self.a
        if a.dry_run:
            print("DRY RUN - nothing is changed, no GPU tuning, no requests to Strata.\n")
            self.tool = find_tool(a.tool)
            for ln in self.plan():
                print(ln)
            print("\nchecks a real run would do first:")
            print("  - admin rights (tool mode): %s" % ("yes" if is_admin() else "NO - open an Administrator terminal"))
            print("  - simple-nvidia-undervolt: %s" % (self.tool or "NOT FOUND - install it or use --manual / --tool PATH"))
            print("  - MSI Afterburner running: %s" % ("YES - close it or expect it to fight the tool" if process_running("MSIAfterburner.exe") else "no"))
            try:
                pl = smi_query(["power.limit"])[0]
                print("  - power limit now: %s W (need %d W)" % (pl, a.power_limit))
            except Exception as exc:
                print("  - power limit: could not read (%s)" % exc)
            try:
                import hwinfo_reader
                probe = Sampler(hwinfo_reader)
                missing = probe.resolve()
                print("  - HWiNFO sensors missing: %s" % (", ".join(missing) if missing else "none"))
            except BaseException as exc:
                print("  - HWiNFO: %s" % exc)
            print("  - counting prompt file: %s" % ("found" if COUNT_PROMPT_FILE.exists() else "MISSING"))
            return 0

        if not a.manual:
            if not is_admin():
                print("ERROR: run this from an Administrator terminal (tuning needs admin), or use --manual.")
                return 2
            self.tool = find_tool(a.tool)
            if not self.tool:
                print("ERROR: simple-nvidia-undervolt not found. Install it, pass --tool PATH, or use --manual.")
                return 2
        if process_running("MSIAfterburner.exe"):
            self.log("WARNING: MSI Afterburner is running. It can overwrite the voltage curve or "
                     "memory offset set here. Close Afterburner unless you are using --manual with it.")
            if not a.manual and not a.allow_afterburner:
                print("Stopping. Close MSI Afterburner, or re-run with --allow-afterburner, or use --manual.")
                return 2
        self.check_power_limit("start")
        import hwinfo_reader
        self.hw = hwinfo_reader
        probe = Sampler(self.hw)
        missing = probe.resolve()
        if missing:
            self.log("WARNING: HWiNFO sensors not found: %s" % ", ".join(missing))
            if "voltage_v" in missing and self.peak_mv is None:
                raise StopSweep("GPU core voltage sensor not found and no --peak-mv given")
        self.sampler_template = probe
        self.strata = Strata(a.model, a.api_url, a.api_key)
        Sampler.mapping_template = dict(probe.mapping)
        try:
            rc, out = run_cmd(["nvidia-smi", "--query-gpu=driver_version",
                               "--format=csv,noheader,nounits"])
            driver = out.splitlines()[0].strip() if rc == 0 and out else "?"
        except Exception:
            driver = "?"
        self.log("model: %s | driver: %s | memory base: %.0f MHz (x%g factor)"
                 % (self.strata.model, driver, self.mem_base_clock(),
                    self.a.mem_clock_factor))
        self.idle_check()

        self.out.mkdir(parents=True, exist_ok=True)
        for ln in self.plan():
            self.log(ln)
        if not COUNT_PROMPT_FILE.exists():
            raise StopSweep("counting prompt file missing: %s" % COUNT_PROMPT_FILE)
        status = "completed"
        try:
            self.compute_step_mv() if self.peak_mv is not None else None
            baseline = {"name": "baseline", "pct": 0, "mv": None}
            self.run_step(baseline, True)
            for st in self.steps[1:]:
                self.run_step(st, st["pct"] == 0)
        except KeyboardInterrupt:
            status = "interrupted (Ctrl+C)"
            self.log(status)
        except StopSweep as exc:
            status = "stopped: %s" % exc
            self.log("STOP: %s" % exc)
        except Exception as exc:
            status = "crashed: %r" % exc
            self.log("CRASH: %r" % exc)
        finally:
            self.restore(status)
        try:
            self.write_summary()
        except Exception as exc:
            self.log("summary failed: %s" % exc)
        self.log("=== %s === results: %s" % (status, self.out))
        return 0 if status == "completed" else 1


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Strata GPU core-undervolt sweep (see UNDERVOLT.md)")
    p.add_argument("--dry-run", action="store_true", help="print the plan and commands; change nothing, send no requests")
    p.add_argument("--manual", action="store_true", help="pause so you can apply each setting yourself")
    p.add_argument("--tool", help="path to simple-nvidia-undervolt.exe")
    p.add_argument("--allow-afterburner", action="store_true", help="continue even if MSI Afterburner is running")
    p.add_argument("--model", default=MODEL, help="model id served by the API (default: the kit's example model)")
    p.add_argument("--api-url", default=None, help="override the auto-discovered Strata API url")
    p.add_argument("--api-key", default=None, help="override the auto-discovered API key (use with --api-url)")
    p.add_argument("--steps", type=int, nargs="+", default=[5, 10, 15], help="undervolt percentages (default 5 10 15)")
    p.add_argument("--peak-mv", type=int, default=None, help="under-load peak voltage in mV (default: measure in baseline)")
    p.add_argument("--core-mhz", type=int, default=None, help="core clock target (default: baseline under-load median)")
    p.add_argument("--mem-offset", type=int, default=500, help="memory offset MHz (default 500 = 3060 example)")
    p.add_argument("--mem-base", type=int, default=None, help="factory base memory clock MHz (default: queried from card)")
    p.add_argument("--mem-clock-factor", type=float, default=4.0, help="HWiNFO real->effective memory factor (4 on GDDR6; GDDR6X differs)")
    p.add_argument("--power-limit", type=int, default=187, help="required power limit W (default 187 = 3060 example; set per card)")
    p.add_argument("--runs", type=int, default=3, help="measured counting runs per step")
    p.add_argument("--realistic-runs", type=int, default=2, help="prose and code runs per step")
    p.add_argument("--long-runs", type=int, default=1, help="long-context runs per length per step")
    p.add_argument("--warmups", type=int, default=1)
    p.add_argument("--count-tokens", type=int, default=6000)
    p.add_argument("--realistic-tokens", type=int, default=700)
    p.add_argument("--qa-tokens", type=int, default=1500)
    p.add_argument("--long-decode-tokens", type=int, default=1500, help="decode length after a long context (longer averages out draft-acceptance luck)")
    p.add_argument("--contexts", type=int, nargs="+", default=[4096, 16384, 32768])
    p.add_argument("--max-context", type=int, default=131072, help="model's configured context")
    p.add_argument("--skip-realistic", action="store_true")
    p.add_argument("--skip-correctness", action="store_true")
    p.add_argument("--skip-long", action="store_true")
    p.add_argument("--thinking", action="store_true", help="leave thinking at the server default (on)")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--settle", type=float, default=5.0)
    p.add_argument("--verify-seconds", type=float, default=25.0)
    p.add_argument("--mem-tol", type=float, default=300.0, help="memory gate tolerance MHz (300 covers the ~200 MHz landing-short seen on this card/driver)")
    p.add_argument("--volt-tol-mv", type=int, default=25)
    p.add_argument("--strict-voltage", action="store_true", help="stop if the voltage cap is not observed")
    p.add_argument("--busy-load", type=float, default=80.0)
    p.add_argument("--busy-clock", type=float, default=1800.0, help="min core clock MHz to count a sample as busy (lower this on slower cards)")
    p.add_argument("--min-decode", type=float, default=20.0)
    p.add_argument("--max-decode", type=float, default=400.0)
    p.add_argument("--abort-similarity", type=float, default=0.5, help="abort threshold for count/prose/code similarity")
    p.add_argument("--abort-similarity-long", type=float, default=0.2, help="abort threshold for longctx_decode (noisier; stock temp-0 lands 0.2-0.5)")
    p.add_argument("--no-idle-check", action="store_true", help="skip the pre-run GPU-busy warning")
    p.add_argument("--recheck-baseline", action="store_true",
                   help="re-measure stock at the end (A/B/A); warns if the final baseline drifts")
    p.add_argument("--outdir", default=str(REPORTS))
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    sw = Sweep(args)
    if args.dry_run:
        return sw.run()

    def on_term(signum, frame):
        raise KeyboardInterrupt()
    try:
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGBREAK, on_term)
    except Exception:
        pass
    try:
        return sw.run()
    except BaseException as exc:  # last-resort restore
        sw.restore("unhandled %r" % exc)
        raise


if __name__ == "__main__":
    sys.exit(main())
