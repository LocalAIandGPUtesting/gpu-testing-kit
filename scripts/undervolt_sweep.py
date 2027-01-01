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
    no longer aborts on a similarity threshold because
    stock temp-0 long-context output is intrinsically noisy (0.2-0.5). Similarity
    is now diagnostic only; counting uses exact sequence validation.
  - restore() runs even if the first tool apply fails mid-write.

Statistical safeguards (kept from v2, acceptance flag corrected):
  - --recheck-baseline re-measures stock at the end (A/B/A) and warns on drift.
  - summary carries decode_tok_s_min/max; QA speed columns are blanked.
  - acceptance-drift is flagged PER workload/context (vs that workload's own
    baseline), not against a single global average.

See UNDERVOLT.md for usage.
"""
import argparse
import ast
import csv
import ctypes
import difflib
import json
import math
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
from benchmark_reliability import count_prefix_ok, estimate_energy, step_status

LAB = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB))
PROMPTS_DIR = LAB / "prompts"

REPORTS = LAB / "reports"
MODEL = "qwen4-35b-a3b-gsq-rco-iq3_xxs"   # default only; override with --model

# Workloads that represent a realistic task: hitting the token limit means the
# task was truncated, not completed. Counting (intentional token-limit runs)
# and prefill-only (intentional 1-token) workloads are excluded.
REALISTIC_WORKLOADS = ("prose", "code", "longctx_decode")
CONTEXT_MISMATCH_TOLERANCE = 0.10   # flag when any measured prompt differs >10% from target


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
] + CPU_RUN_FIELDS + ["reference_profile", "configured_power_limit_w", "request_gpu_energy_j",
                      "request_cpu_package_energy_j", "request_telemetry_samples", "count_prefix_pass",
                      "truncated", "code_syntax_ok"]

SUMMARY_FIELDS = ["reference_profile", "configured_power_limit_w", "step_status", "recovery_status",
                  "comparison_eligible", "wall_s_median", "wall_s_min", "wall_s_max",
                  "output_tokens_median", "decode_metrics_n",
                  "request_gpu_energy_j_median", "request_gpu_energy_j_n",
                  "request_cpu_package_energy_j_median", "request_cpu_package_energy_j_n",
                  # FIX 1: realistic-response truncation and task-completion status
                  "truncated_runs", "task_completion", "code_syntax_pass",
                  # FIX 2: requested vs actual context reporting
                  "prompt_tokens_min", "prompt_tokens_median", "prompt_tokens_max",
                  "prompt_reused_max", "prefill_cache_state",
                  "context_diff_pct", "context_mismatch", "prompt_tokens_n", "prompt_read_median",
                  "prompt_reused_n"]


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
    lines = out.splitlines()
    if len(lines) != 1:
        raise StopSweep("Multiple NVIDIA GPUs detected; automatic tuning is unsupported. Use a single NVIDIA GPU.")
    first = lines[0]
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


def generated_python_syntax_ok(text):
    """Parse Python source, accepting a single complete Markdown code fence."""
    source = text.replace("\r\n", "\n").strip()
    fenced = re.fullmatch(r"```(?:python|py)?[ \t]*\n(.*?)\n```[ \t]*", source,
                          flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        source = fenced.group(1)
    if not source.strip():
        return False
    try:
        ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return False
    return True


def fnum(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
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

    def resolve(self, gpu_group=None):
        self.mapping = {}  # do not inherit stale mappings from a previous probe
        res = self.h.read_sensors()
        if not res.get("ok"):
            raise StopSweep("HWiNFO shared memory not reachable: %s. Start "
                            "HWiNFO64 with Shared Memory Support and the "
                            "Sensors window open." % res.get("error"))
        candidates = {r["sensor"] for r in res["readings"]
                      if r["label"].strip().lower() == "gpu core load"
                      and "nvidia" in r["sensor"].lower()}
        if gpu_group:
            candidates = {g for g in candidates if g == gpu_group}
        if len(candidates) != 1:
            raise StopSweep("Cannot identify exactly one NVIDIA HWiNFO GPU group. "
                            "Check sensor names and use --hwinfo-gpu-group if needed.")
        group = next(iter(candidates))
        for r in res["readings"]:
            lab = r["label"].strip().lower()
            col = HW_LABELS.get(lab)
            if r["sensor"] == group and col and col not in self.mapping:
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
        row = {"t": time.time(), "monotonic_s": time.monotonic()}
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
            try:
                row = self.sample_once()
                if row:
                    self.rows.append(row)
            except Exception as exc:
                self.error = str(exc)
                break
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


def request_record(metrics, t_start, wall_s=None, completion_tokens=None, request_id=None):
    """Use an exact response ID when present, otherwise require a unique timed match.

    Never silently substitute the newest record. Strata versions lacking an
    identifiable record still yield client wall time and response usage.
    """
    recs = metrics.get("requests") or []
    if not recs:
        return {}, "no request records in /metrics"
    def tokens_match(r):
        return completion_tokens is None or fnum(r.get("output_tokens")) == fnum(completion_tokens)
    if request_id:
        exact = [r for r in recs if request_id in (r.get("id"), r.get("request_id"))]
        if exact:
            if len(exact) == 1 and tokens_match(exact[0]):
                return exact[0], ""
            return {}, "ambiguous or token-mismatched request ID"
    timed = []
    for r in recs:
        t = _rec_epoch(r.get("time"))
        if t is not None and t_start - 1 <= t <= t_start + (wall_s or 0) + 2 and tokens_match(r):
            timed.append(r)
    if len(timed) == 1:
        return timed[0], ""
    return {}, "no unique timestamp/token match for engine metrics"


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
        self.restore_ok = None
        self.completed_steps = set()
        self.failed_steps = {}
        self.active_step = None
        self.initial_gpu_state = {}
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
        lines.append("  power limit: must be %s (never changed by this script)" %
                     ("factory default, detected at runtime" if a.factory_baseline else "%d W" % a.power_limit))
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
        lines.append("  reference: " + self.reference_profile())
        lines.append("  recovery: reset core curve and memory offset to zero; power limit unchanged")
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
    def reference_profile(self):
        offset = 0 if getattr(self, "sweep", None) == "memory" else self.a.mem_offset
        if self.a.factory_baseline:
            return "factory-reference (reset requested; factory power limit required)"
        return "stock-core; memory offset %+d MHz; configured power limit %s W" % (
            offset, self.a.power_limit)

    def prepare_gpu(self):
        # Observable snapshot, not a recoverable arbitrary V/F curve.
        vals = smi_query(["power.limit", "enforced.power.limit", "power.default_limit",
                          "clocks.current.graphics", "clocks.current.memory"])
        self.initial_gpu_state = dict(zip(
            ["power_limit_w", "enforced_power_limit_w", "default_power_limit_w",
             "current_core_mhz", "current_memory_mhz"], vals))
        if self.a.factory_baseline:
            if vals[2] is None:
                raise StopSweep("Factory power limit unavailable; cannot verify factory reference")
            self.a.power_limit = vals[2]
        if self.a.factory_baseline:
            self.log("Factory reference assumes existing external clock locks/tuning were cleared "
                     "before the run; full curve readback is unavailable.")
        self.log("reference profile: " + self.reference_profile())
        self.log("initial observable GPU state: " + json.dumps(self.initial_gpu_state))
        self.log("Recovery resets the core curve and memory offset to zero; power limit unchanged. "
                 "A previously customised curve cannot be reconstructed.")

    def record_failure(self, reason):
        if self.active_step and self.active_step not in self.completed_steps:
            self.failed_steps[self.active_step] = reason

    def annotate_summary(self, rows):
        """Retain raw measurements, but suppress invalid comparisons."""
        lookup = {(r["step"], r["workload"], r["context_target"]): r for r in rows}
        # Capture the unmodified deltas before clearing invalid rows in place.
        drift_by_workload = {}
        for r in rows:
            if r["step"] == "baseline-check":
                key = "prefill_change_pct" if r["kind"] == "prefill" else "decode_change_pct"
                changes = [fnum(r.get(key))]
                drift_by_workload[(r["workload"], r["context_target"])] = any(
                    x is not None and abs(x) > 3.0 for x in changes)
        for row in rows:
            name = row["step"]
            row["reference_profile"] = self.reference_profile()
            row["configured_power_limit_w"] = self.a.power_limit
            row["step_status"] = step_status(name, self.completed_steps, self.failed_steps,
                                             self.a.skip_correctness)
            if row["workload"] == "count" and row.get("task_completion") == "verified" \
                    and row["step_status"] != "passed":
                row["task_completion"] = "unverified"
            row["recovery_status"] = "command-and-power-checked" if self.restore_ok is True else "failed-or-unverified"
            if name in self.failed_steps:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), self.failed_steps[name]]))
            baseline = lookup.get(("baseline", row["workload"], row["context_target"]))
            baseline_ok = baseline is not None and step_status(
                "baseline", self.completed_steps, self.failed_steps, self.a.skip_correctness) == "passed"
            check = lookup.get(("baseline-check", row["workload"], row["context_target"]))
            check_valid = (not self.a.recheck_baseline or
                           (check is not None and "baseline-check" in self.completed_steps))
            drift_bad = drift_by_workload.get((row["workload"], row["context_target"]), False)
            if drift_bad:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), "baseline drift >3% for workload"]))
            acceptance_bad = "acceptance-drift" in str(row.get("flags", ""))
            # FIX 1: truncated realistic responses suppress misleading comparisons.
            # A truncated baseline/recheck reference invalidates every candidate
            # comparison for that workload; a truncated candidate only suppresses
            # its own comparison.
            trunc_bad = row.get("task_completion") == "truncated"
            ref_trunc = any(ref is not None and ref.get("task_completion") == "truncated"
                            for ref in (baseline, check))
            if trunc_bad:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), "truncated realistic output"]))
            if ref_trunc:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), "truncated reference output"]))
            other_incomplete = {"termination-unverified", "invalid-code"}
            task_bad = row.get("task_completion") in other_incomplete
            ref_task_bad = any(ref is not None and ref.get("task_completion") in other_incomplete
                               for ref in (baseline, check))
            if task_bad:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), row["task_completion"]]))
            if ref_task_bad:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), "incomplete or invalid reference output"]))
            # Context comparisons require measured target agreement for every
            # relevant step and reference. Missing/partial evidence is not a pass.
            has_target = bool(str(row.get("context_target") or "").strip())
            ctx_bad = has_target and str(row.get("context_mismatch", "")) != "0"
            ref_ctx_bad = has_target and any(
                ref is not None and str(ref.get("context_mismatch", "")) != "0"
                for ref in (baseline, check))
            if str(row.get("context_mismatch", "")) == "1":
                row["flags"] = "; ".join(filter(None, [row.get("flags"),
                                                       "context mismatch >10% vs target"]))
            if ref_ctx_bad:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), "reference context mismatch or missing evidence"]))
            # Explicit mixed cold/cached inputs or differing known cache states
            # cannot support a like-for-like context comparison.
            states = {ref.get("prefill_cache_state") for ref in (row, baseline, check) if ref is not None}
            cache_bad = has_target and ("mixed" in states or {"cold", "cached"} <= states)
            if cache_bad:
                row["flags"] = "; ".join(filter(None, [row.get("flags"), "inconsistent context cache state"]))
            valid = (self.restore_ok is True and row["step_status"] == "passed" and baseline_ok
                     and check_valid and not drift_bad and not acceptance_bad
                     and not trunc_bad and not ref_trunc and not task_bad and not ref_task_bad
                     and not ctx_bad and not ref_ctx_bad and not cache_bad)
            row["comparison_eligible"] = int(valid)
            if valid and baseline and (row["decode_metrics_n"] != row["n"]
                                       or baseline["decode_metrics_n"] != baseline["n"]):
                row["decode_change_pct"] = ""
                row["tpj_change_pct"] = ""
            if not valid:
                for key in ("decode_change_pct", "prefill_change_pct", "power_change_pct", "tpj_change_pct"):
                    row[key] = ""

    def add_request_summary(self, row, requests):
        row["output_tokens_median"] = r1(median([fnum(r.get("output_tokens")) for r in requests]))
        row["decode_metrics_n"] = sum(fnum(r.get("decode_tok_s")) is not None for r in requests)
        for key in ("wall_s", "request_gpu_energy_j", "request_cpu_package_energy_j"):
            vals = [fnum(r.get(key)) for r in requests]
            vals = [v for v in vals if v is not None]
            row[key + "_median"] = r1(median(vals), 3)
            if key == "wall_s":
                row["wall_s_min"] = r1(min(vals), 3) if vals else ""
                row["wall_s_max"] = r1(max(vals), 3) if vals else ""
            else:
                row[key + "_n"] = len(vals)
        self.summarise_task_and_context(row, requests)

    def summarise_task_and_context(self, row, requests):
        """FIX 1 + FIX 2 per-group reporting, shared by both entry points.

        Missing token information stays unavailable (blank), never zero."""
        # --- FIX 1: truncation counts, task-completion status, code syntax.
        workload = requests[0]["workload"]
        kind = requests[0].get("kind")
        syntax = [fnum(r.get("code_syntax_ok")) for r in requests]
        syntax = [v for v in syntax if v in (0, 1)]
        row["code_syntax_pass"] = ("%d/%d" % (sum(syntax), len(syntax))) if syntax else ""
        if workload in REALISTIC_WORKLOADS:
            n_trunc = sum(r.get("finish_reason") == "length" or str(r.get("truncated")) == "1"
                          for r in requests)
            row["truncated_runs"] = "%d/%d" % (n_trunc, len(requests))
            if n_trunc:
                row["task_completion"] = "truncated"
            elif not all(r.get("finish_reason") == "stop" for r in requests):
                row["task_completion"] = "termination-unverified"
            elif workload == "code" and 0 in syntax:
                row["task_completion"] = "invalid-code"
            else:
                # Normal termination and syntax do not prove correctness.
                row["task_completion"] = "completed-unverified"
        elif workload == "count" or kind == "correctness":
            key = "count_prefix_pass" if workload == "count" else "known_answer_pass"
            checks = [fnum(r.get(key)) for r in requests]
            row["task_completion"] = ("failed" if 0 in checks else
                                      "verified" if all(v == 1 for v in checks) else "unverified")
        elif kind == "prefill":
            row["task_completion"] = "not-applicable"
        else:
            row["task_completion"] = ""
        # --- FIX 2: actual prompt tokens, cold vs cached, target discrepancy.
        ptoks = [fnum(r.get("prompt_tokens")) for r in requests]
        ptoks = [v for v in ptoks if v is not None and v >= 0]
        row["prompt_tokens_n"] = len(ptoks)
        row["prompt_tokens_min"] = int(min(ptoks)) if ptoks else ""
        row["prompt_tokens_median"] = r1(median(ptoks), 1) if ptoks else ""
        row["prompt_tokens_max"] = int(max(ptoks)) if ptoks else ""
        # Preserve integer CSV representation for integral medians.
        if ptoks and float(median(ptoks)).is_integer():
            row["prompt_tokens_median"] = int(median(ptoks))
        read = [fnum(r.get("prompt_read")) for r in requests]
        read = [v for v in read if v is not None and v >= 0]
        row["prompt_read_median"] = r1(median(read), 1) if read else ""
        reused = [fnum(r.get("reused")) for r in requests]
        reused = [v for v in reused if v is not None and v >= 0]
        row["prompt_reused_n"] = len(reused)
        row["prompt_reused_max"] = int(max(reused)) if reused else ""
        if 0 in reused and any(v > 0 for v in reused):
            row["prefill_cache_state"] = "mixed"
        elif len(reused) != len(requests):
            row["prefill_cache_state"] = "unknown"
        else:
            row["prefill_cache_state"] = "cached" if max(reused) > 0 else "cold"
        target = fnum(requests[0].get("context_target"))
        if target and target > 0:
            if ptoks:
                row["context_diff_pct"] = r1((median(ptoks) - target) / target * 100.0, 1)
                worst = max(abs(v - target) / target for v in ptoks)
                if worst > CONTEXT_MISMATCH_TOLERANCE:
                    row["context_mismatch"] = 1
                elif len(ptoks) == len(requests):
                    row["context_mismatch"] = 0
            if len(ptoks) != len(requests):
                row["flags"] = "; ".join(filter(None, [row.get("flags"),
                                                       "prompt token counts unavailable (%d/%d measured)" %
                                                       (len(ptoks), len(requests))]))

    def mem_base_clock(self):
        """Factory base memory clock (the tool's --mem-offset reference).
        Queried from the card instead of hardcoding the 3060's 7501 MHz."""
        if self.a.mem_base:
            return float(self.a.mem_base)
        if getattr(self, "_mem_base", None) is None:
            try:
                self._mem_base = smi_query(["clocks.max.memory"])[0]
                if not self._mem_base:
                    raise StopSweep("memory base unavailable; supply --mem-base")
            except Exception:
                if not self.a.dry_run:
                    raise StopSweep("memory base unavailable; supply --mem-base")
                return 7501.0  # illustrative dry-run value only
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
        if (pl is None or abs(pl - self.a.power_limit) > 0.6
                or enf is None or abs(enf - self.a.power_limit) > 0.6):
            raise StopSweep("Configured/enforced power limits (%s/%s W) do not match expected %s W. "
                            "Check GPU settings and rerun; the sweep never changes the power limit."
                            % (pl, enf, self.a.power_limit))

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
        self.tuned = True
        print("\n>>> MANUAL STEP: " + text)
        print(">>> Press Enter when done, or type 'abort' to stop: ", end="", flush=True)
        ans = input().strip().lower()
        if ans == "abort":
            raise StopSweep("aborted by user at manual step")

    def restore(self, reason):
        if self.restored:
            return bool(self.restore_ok)
        if not self.tuned:
            self.restored = True
            self.restore_ok = True
            return True
        self.restored = True
        self.restore_ok = False
        try:
            if self.a.manual:
                print("\n>>> RESTORE (%s): reset core curve and memory offset to zero; "
                      "leave power limit unchanged. Type 'restored' when done." % reason)
                if input().strip().lower() != "restored":
                    raise StopSweep("manual recovery not confirmed")
            else:
                cmd = [self.tool_name(), "--mem-offset", "0", "--no-persist"]
                self.log("restore (%s): %s" % (reason, self.cmd_str(cmd)))
                rc, out = run_cmd(cmd, timeout=120)
                self.log("    restore exit %d: %s" % (rc, out.splitlines()[-1] if out else ""))
                if rc != 0:
                    raise StopSweep("curve reset command failed")
            self.check_power_limit("after restore")
            self.restore_ok = True
            self.log("Recovery: reset command/confirmation and power limit checked; "
                     "full voltage-curve readback is not available.")
        except Exception as exc:
            self.log("RESTORE FAILED: %s. Reset the GPU and verify settings before reuse." % exc)
        return self.restore_ok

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
        try:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline and th.is_alive():
                if sampler.error:
                    break
                temps = [fnum(r.get("temp_c")) for r in sampler.rows]
                if any(t is not None and t >= self.a.max_gpu_temp for t in temps):
                    break
                time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        finally:
            holder["cancel"] = True
            resp = holder.get("resp")
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            th.join(timeout=30)
            try:
                time.sleep(2.0)
            finally:
                sampler.stop()
                sampler.join(timeout=3)
        if "e" in err:
            raise StopSweep("verification generation failed: %s" % err["e"])
        temps = [fnum(r.get("temp_c")) for r in sampler.rows]
        if sampler.error or not any(t is not None for t in temps):
            raise StopSweep("GPU temperature telemetry unavailable during verification")
        if any(t is not None and t >= self.a.max_gpu_temp for t in temps):
            raise StopSweep("GPU temperature threshold reached during verification")
        if th.is_alive():
            raise StopSweep("verification request did not stop; refusing to continue")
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
        if target_mv and not volt and self.a.strict_voltage:
            raise StopSweep("strict voltage verification: sensor samples unavailable")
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
                    "run_index": run_index, "discarded": int(discarded),
                    "reference_profile": self.reference_profile(),
                    "configured_power_limit_w": self.a.power_limit})
        sampler = Sampler(self.hw)
        sampler.start()
        t0 = time.time()
        m0 = time.monotonic()
        text = ""
        try:
            resp = self.strata.chat(messages, max_tokens, self.a.seed, self.a.thinking)
        except BaseException as exc:
            sampler.stop()
            sampler.join(timeout=3)
            row["error"] = "request failed: %s" % exc
            self.append_row(row)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise StopSweep("Strata request failed (%s/%s): %s" % (step["name"], workload, exc))
        m1 = time.monotonic()
        wall = m1 - m0
        try:
            time.sleep(1.2)
        finally:
            sampler.stop()
            sampler.join(timeout=3)
        choice = (resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        text, reasoning = answer_text(msg)
        usage = resp.get("usage") or {}
        try:
            rec, note = request_record(self.strata.metrics(), t0, wall,
                                       usage.get("completion_tokens"), resp.get("id"))
            if note:
                row["flags"] = note + "; engine metrics excluded"
                rec = {}
        except Exception as exc:
            rec = {}
            row["flags"] = "metrics unavailable: %s" % exc
        busy = busy_rows([r for r in sampler.rows if m0 <= r["monotonic_s"] <= m1],
                         self.a.busy_load, self.a.busy_clock)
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
            "wall_s": r1(wall, 3),
            "drafts_accepted": rec.get("drafts_accepted", ""),
            "drafts_offered": rec.get("drafts_offered", ""),
            "draft_accept_rate": r1(da / do, 4) if (da is not None and do) else "",
            "hit_rate": rec.get("hit_rate", ""), "pcie_share": rec.get("pcie_share", ""),
            "finish_reason": choice.get("finish_reason", ""),
            "reasoning_chars": len(reasoning),
            # FIX 1: truncation flag for realistic workloads only. Counting runs
            # and 1-token prefill intentionally hit the token limit; those are
            # not incomplete tasks, so the flag stays blank for them.
            "truncated": (int(choice.get("finish_reason") == "length")
                          if workload in REALISTIC_WORKLOADS and choice.get("finish_reason") in ("stop", "length")
                          else ""),
            "reference_profile": self.reference_profile(),
            "configured_power_limit_w": self.a.power_limit,
            "request_telemetry_samples": sum(m0 <= r["monotonic_s"] <= m1 for r in sampler.rows),
        })
        if row["truncated"] == 1:
            row["flags"] = "; ".join(filter(None, [row.get("flags"), "truncated realistic output"]))
            self.log("WARNING: %s response reached the token limit (truncated at %s tokens)"
                     % (workload, otok))
        # Static check only; accept a single complete Markdown Python fence.
        if workload == "code" and text.strip():
            row["code_syntax_ok"] = int(generated_python_syntax_ok(text))
        row["request_gpu_energy_j"] = r1(estimate_energy(sampler.rows, m0, m1, "power_w"), 3)
        row["request_cpu_package_energy_j"] = r1(estimate_energy(sampler.rows, m0, m1, "cpu_pkg_power_w"), 3)

        for k, v in s.items():
            if k in row:
                row[k] = r1(v, 3 if "voltage" in k or k.endswith("_frac") else 1)
        if s.get("mem_clock_real_median_mhz"):
            row["mem_clock_eff_median_mhz"] = r1(s["mem_clock_real_median_mhz"] * self.a.mem_clock_factor, 0)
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
            w.writerow(["epoch_s", "seconds_from_request_start", "in_request"] + HW_COLS + CPU_COLS)
            for r in sampler.rows:
                w.writerow([r1(r["t"], 3), r1(r["monotonic_s"] - m0, 3),
                            int(m0 <= r["monotonic_s"] <= m1)] + [r.get(c) if r.get(c) is not None else ""
                                             for c in HW_COLS + CPU_COLS])
        row["telemetry_file"] = str(tf)
        temps = [fnum(r.get("temp_c")) for r in sampler.rows]
        temps = [t for t in temps if t is not None]
        if sampler.error or not temps:
            row["error"] = "GPU temperature telemetry unavailable during request"
            self.append_row(row)
            raise StopSweep(row["error"])
        if max(temps) >= self.a.max_gpu_temp:
            row["error"] = "GPU temperature threshold reached during request"
            self.append_row(row)
            raise StopSweep(row["error"])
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

    def check_count(self, row, text):
        ok = count_prefix_ok(text, row.get("finish_reason"))
        row["count_prefix_pass"] = int(ok)
        if not ok:
            row["flags"] = "; ".join(filter(None, [row.get("flags"), "invalid counting sequence"]))
        return ok

    def check_qa(self, step, is_baseline):
        if self.a.skip_correctness:
            return
        failures = []
        for q in KNOWN_ANSWERS:
            row, text = self.do_request(step, [{"role": "user", "content": q["prompt"]}],
                                        self.a.qa_tokens, q["id"], "correctness", None, 1, False)
            ok = check_known(q["kind"], q["expected"], text)
            row["known_answer_pass"] = int(bool(ok))
            key = (q["id"], None)
            if is_baseline:
                self.baseline_outputs[key] = text
            base = self.baseline_outputs.get(key)
            if base is not None:
                row["similarity_vs_baseline"] = r1(similarity(text, base), 4)
                row["exact_vs_baseline"] = int(text == base)
            if not ok:
                failures.append(q["id"])
                row["flags"] = "; ".join(filter(None, [row.get("flags"), "known answer mismatch"]))
            self.append_row(row)
            self.log("%s %s: %s | answer %r" % (step["name"], q["id"], "PASS" if ok else "MISMATCH", text[:60]))
        if failures:
            raise StopSweep("known-answer failure: %s; configuration invalid (not proof of hardware fault)"
                            % ", ".join(failures))

    # ---- a step
    def run_step(self, step, is_baseline):
        a = self.a
        name = step["name"]
        self.active_step = name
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
        if is_baseline and name == "baseline":
            if self.peak_mv is None:
                if v["volt_max"] is None:
                    raise StopSweep("could not measure core voltage in baseline; pass --peak-mv")
                self.peak_mv = int(round(v["volt_max"] * 1000))
                self.log("baseline under-load peak voltage: %d mV" % self.peak_mv)
            if a.core_mhz is None:
                self.base_clock = int(round(v["clock"])) if v["clock"] else 1950
                self.log("baseline under-load median core clock: %d MHz (used as --mhz target)" % self.base_clock)
            self.compute_step_mv()

        self.check_qa(step, name == "baseline")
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
                if name == "baseline" and idx == 1:
                    self.baseline_outputs[key] = text
                base = self.baseline_outputs.get(key)
                if base is not None:
                    sim = (1.0 if text == base else None) if workload == "count" else similarity(text, base)
                    row["similarity_vs_baseline"] = r1(sim, 4)
                    row["exact_vs_baseline"] = int(text == base)
            count_ok = self.check_count(row, text) if workload == "count" else True
            flags = self.plausibility(row, text, kind)
            if flags:
                row["flags"] = "; ".join([x for x in [row["flags"]] + flags if x])
            self.append_row(row)
            if not count_ok:
                raise StopSweep("invalid counting sequence in " + name)
            self.log("%s %s%s run %d: decode %s tok/s | prefill %s | power %s W | %s V | clk %s | drafts %s/%s | sim %s%s"
                     % (name, workload, ("@" + str(ctx)) if ctx else "", idx, row["decode_tok_s"],
                        row["prefill_tok_s"], row["power_avg_w"], row["voltage_avg_v"],
                        row["clock_median_mhz"], row["drafts_accepted"], row["drafts_offered"],
                        row["similarity_vs_baseline"], (" | FLAGS: " + "; ".join(flags)) if flags else ""))
            hard = [f for f in flags if f.startswith("implausible") or f == "empty output"]
            if hard:
                raise StopSweep("implausible output in %s/%s: %s" % (name, workload, "; ".join(hard)))
            return row

        for i in range(1, a.runs + 1):
            measured(self.count_messages(), a.count_tokens, "count", "decode", None, i)
        if not a.skip_realistic:
            for i in range(1, a.realistic_runs + 1):
                measured([{"role": "user", "content": PROSE_PROMPT}], a.realistic_tokens, "prose", "decode", None, i)
            for i in range(1, a.realistic_runs + 1):
                measured([{"role": "user", "content": CODE_PROMPT}], a.realistic_tokens, "code", "decode", None, i)
        if not a.skip_long:
            for ctx in self.build_contexts():
                for i in range(1, a.long_runs + 1):
                    measured([{"role": "user", "content": self.long_text(ctx, "")}], 1,
                             "longctx_prefill", "prefill", ctx, i)
                for i in range(1, a.long_runs + 1):
                    measured([{"role": "user", "content": self.long_text(ctx, LONG_TASK)}],
                             a.long_decode_tokens, "longctx_decode", "decode", ctx, i)

        self.completed_steps.add(name)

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
        fields += SUMMARY_FIELDS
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
            self.add_request_summary(row, rs)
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
        self.annotate_summary(out_rows)
        path = self.out / "undervolt_summary.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in out_rows:
                w.writerow({k: r.get(k, "") for k in fields})
        lines = ["Undervolt sweep summary (session %s)" % self.session,
                 "peak voltage reference: %s mV (%s); core clock target: %s MHz" % (self.peak_mv, self.peak_source, self.base_clock),
                 "reference: " + self.reference_profile(),
                 "Invalid/unverified rows retain diagnostics only; see CSV step_status and comparison_eligible.",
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
        trunc = [r for r in out_rows if r.get("task_completion") == "truncated"]
        if trunc:
            lines.append("")
            lines.append("TRUNCATED realistic responses (token limit reached — task not completed;")
            lines.append("comparisons suppressed, raw timings/energies preserved):")
            for r in trunc:
                lines.append("  %-9s %-16s truncated %s runs" % (
                    r["step"], r["workload"], r.get("truncated_runs", "?")))
        ctx_rows = [r for r in out_rows if str(r["context_target"]).strip()]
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
                print("  - power limit now: %s W (need %s)" %
                      (pl, "factory default" if a.factory_baseline else "%d W" % a.power_limit))
            except Exception as exc:
                print("  - power limit: could not read (%s)" % exc)
            try:
                import hwinfo_reader
                probe = Sampler(hwinfo_reader)
                missing = probe.resolve(a.hwinfo_gpu_group)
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
        self.prepare_gpu()
        self.check_power_limit("start")
        import hwinfo_reader
        self.hw = hwinfo_reader
        probe = Sampler(self.hw)
        missing = probe.resolve(a.hwinfo_gpu_group)
        if missing:
            self.log("WARNING: HWiNFO sensors not found: %s" % ", ".join(missing))
            if "temp_c" in missing:
                raise StopSweep("GPU core temperature sensor required for thermal protection")
            if "voltage_v" in missing and self.peak_mv is None:
                raise StopSweep("GPU core voltage sensor not found and no --peak-mv given")
        initial_reading = probe.sample_once()
        temp = fnum(initial_reading.get("temp_c")) if initial_reading else None
        if temp is None or temp >= a.max_gpu_temp:
            raise StopSweep("GPU temperature missing or above threshold before tuning")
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
            self.record_failure(status)
            self.log(status)
        except StopSweep as exc:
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
            self.write_summary()
        except Exception as exc:
            status = "summary failed"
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
    p.add_argument("--realistic-tokens", type=int, default=2000,
                   help="output allowance for prose/code workloads (default 2000; raise only with owner approval if 2000 still truncates)")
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
    p.add_argument("--abort-similarity", type=float, default=0.5, help="legacy option; count uses exact prefix validation, prose/code similarity is diagnostic only")
    p.add_argument("--abort-similarity-long", type=float, default=0.2, help="legacy option; long-context similarity is diagnostic only")
    p.add_argument("--no-idle-check", action="store_true", help="skip the pre-run GPU-busy warning")
    p.add_argument("--recheck-baseline", action="store_true",
                   help="re-measure stock at the end (A/B/A); warns if the final baseline drifts")
    p.add_argument("--outdir", default=str(REPORTS))
    add_reliability_args(p)
    return validate_args(p, p.parse_args(argv))


def add_reliability_args(parser):
    parser.add_argument("--factory-baseline", action="store_true",
                        help="zero reference memory offset and require the card's factory power limit")
    parser.add_argument("--max-gpu-temp", type=float, default=85.0,
                        help="stop after a request if sampled GPU core temp reaches this threshold (not a live cutoff)")
    parser.add_argument("--hwinfo-gpu-group", default=None,
                        help="exact HWiNFO NVIDIA GPU sensor group if automatic selection is ambiguous")


def validate_args(parser, args):
    if args.factory_baseline:
        args.mem_offset = 0
    if not 0 < args.max_gpu_temp <= 100:
        parser.error("--max-gpu-temp must be between 0 and 100 C")
    if args.runs < 1 or args.warmups < 0 or args.realistic_runs < 1 or args.long_runs < 1:
        parser.error("run counts must be positive (warmups may be zero)")
    if any(not 0 < abs(pct) < 100 for pct in args.steps) or len(set(map(abs, args.steps))) != len(args.steps):
        parser.error("--steps must contain unique nonzero percentages smaller than 100")
    if args.mem_clock_factor <= 0 or args.verify_seconds <= 0 or args.settle < 0:
        parser.error("memory clock factor and verification duration must be positive; settle nonnegative")
    if any(v <= 0 for v in (args.count_tokens, args.realistic_tokens, args.qa_tokens, args.long_decode_tokens)):
        parser.error("token limits must be positive")
    return args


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
    except StopSweep as exc:
        sw.restore("preflight failed")
        sw.log("STOP: %s" % exc)
        return 2
    except BaseException as exc:  # last-resort restore
        sw.restore("unhandled %r" % exc)
        raise


if __name__ == "__main__":
    sys.exit(main())
