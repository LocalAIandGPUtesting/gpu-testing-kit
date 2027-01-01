#!/usr/bin/env python3
r"""analyze_bench.py - turn benchmark runs into Excel workbooks with charts,
and compare each run with earlier runs of the same kind.

Supported run folders in C:\LocalAI\Reports (written by these scripts):
  undervolt_<YYYYmmdd-HHMMSS>\   undervolt_sweep.py   (undervolt_runs.csv)
                                or bench_suite.py undervolt (suite_runs.csv)
  memory_<YYYYmmdd-HHMMSS>\     bench_suite.py memory (suite_runs.csv)
  core_<YYYYmmdd-HHMMSS>\       bench_suite.py core   (suite_runs.csv)
  sidecar_<YYYYmmdd-HHMMSS>\    sidecar_bench.py      (sidecar_windows.csv,
                                                       sidecar_results.json)

    python analyze_bench.py                 newest run
    python analyze_bench.py <run folder>    a specific run (folder or a file in it)
    python analyze_bench.py --all           every run not analysed yet

Needs openpyxl:  python -m pip install openpyxl
See ANALYZER.md.
"""
import argparse
import csv
import json
import math
import re
import statistics
import sys
from datetime import datetime
from pathlib import Path

REPORTS = Path(r"C:\LocalAI\Reports")
RUN_RE = re.compile(r"^(undervolt|memory|core|sidecar)_(\d{8}-\d{6})$")
OUTPUT_NAME = "analysis.xlsx"

try:
    import openpyxl
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.chart.series import SeriesLabel
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    HAVE_OPENPYXL = True
except ImportError:
    HAVE_OPENPYXL = False


# ------------------------------------------------------------------ helpers

def fnum(x):
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x) if not isinstance(x, bool) else float(x)
    s = str(x).strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def median(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


def mean(vals):
    vals = [v for v in vals if v is not None]
    return statistics.mean(vals) if vals else None


def spread_pct(vals):
    """(max - min) / median * 100, the lab's spread formula."""
    vals = [v for v in vals if v is not None]
    if len(vals) < 2:
        return None
    m = statistics.median(vals)
    return (max(vals) - min(vals)) / abs(m) * 100.0 if m else None


def pct(new, base):
    if new is None or base in (None, 0):
        return None
    return (new - base) / base * 100.0


def r3(x, n=3):
    return round(x, n) if isinstance(x, (int, float)) else None


def read_csv(path):
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))
    except (OSError, csv.Error, UnicodeDecodeError):
        return []


def truthy_one(x):
    return str(x).strip() in ("1", "1.0", "True", "true")


# ------------------------------------------------------------------ discovery

def classify(folder):
    """Return (kind, source) or None."""
    name = folder.name
    m = RUN_RE.match(name)
    if not m:
        return None
    prefix = m.group(1)
    if prefix == "sidecar":
        if (folder / "sidecar_windows.csv").exists() or (folder / "sidecar_results.json").exists():
            return "sidecar", "sidecar_bench.py"
        return None
    if (folder / "suite_runs.csv").exists():
        return prefix, "bench_suite.py"
    if (folder / "undervolt_runs.csv").exists():
        return "undervolt", "undervolt_sweep.py"
    # aborted before the first row: folder exists but no rows yet
    if (folder / "suite_log.txt").exists():
        return prefix, "bench_suite.py"
    if (folder / "undervolt_log.txt").exists():
        return "undervolt", "undervolt_sweep.py"
    if (folder / "sidecar_log.txt").exists():
        return "sidecar", "sidecar_bench.py"
    return None


def list_runs(reports):
    runs = []
    if not reports.exists():
        return runs
    for d in reports.iterdir():
        if d.is_dir():
            c = classify(d)
            if c:
                runs.append({"folder": d, "kind": c[0], "source": c[1],
                             "stamp": RUN_RE.match(d.name).group(2)})
    runs.sort(key=lambda r: (r["stamp"], r["folder"].name))
    return runs


def resolve_target(arg):
    p = Path(arg)
    if p.is_file():
        p = p.parent
    return p


def log_status(folder):
    for name in ("suite_log.txt", "undervolt_log.txt", "sidecar_log.txt"):
        p = folder / name
        if p.exists():
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return None, name
            for ln in reversed(lines):
                m = re.search(r"=== (.+?) === results:", ln)
                if m:
                    return m.group(1), name
            return "no end status in log (still running or killed)", name
    return None, None


# ------------------------------------------------------------------ sweep runs

SWEEP_METRICS = [
    ("decode_tok_s", "Decode tok/s"),
    ("prefill_tok_s", "Prefill tok/s"),
    ("power_avg_w", "GPU power avg W"),
    ("power_peak_w", "GPU power peak W"),
    ("tok_per_watt", "Decode tok/s per W"),
    ("voltage_avg_v", "Core voltage avg V"),
    ("temp_max_c", "GPU temp max C"),
    ("hotspot_max_c", "Hotspot max C"),
    ("clock_median_mhz", "Core clock median MHz"),
]


CPU_TABLE_COLS = [
    ("cpu_total_usage_avg_pct", "CPU total usage avg %"),
    ("cpu_total_usage_max_pct", "CPU total usage max %"),
    ("cpu_max_core_usage_avg_pct", "CPU max-core usage avg %"),
    ("cpu_max_core_usage_max_pct", "CPU max-core usage max %"),
    ("cpu_clock_avg_mhz", "CPU core clock avg MHz"),
    ("cpu_eff_clock_avg_mhz", "CPU effective clock avg MHz"),
    ("cpu_pkg_power_avg_w", "CPU package power avg W"),
    ("cpu_pkg_power_peak_w", "CPU package power peak W"),
    ("cpu_pkg_temp_avg_c", "CPU package temp avg C"),
    ("cpu_pkg_temp_max_c", "CPU package temp max C"),
    ("ram_used_avg_mb", "RAM used avg MB"),
    ("ram_used_max_mb", "RAM used max MB"),
]


def _maxof(rs, key):
    vals = [fnum(r.get(key)) for r in rs if fnum(r.get(key)) is not None]
    return max(vals) if vals else None


def has_cpu_data(d):
    return any(t.get(c) is not None for t in d.get("table", []) for c, _ in CPU_TABLE_COLS)


def step_sort_key(kind, step, pct_val, order):
    if step == "baseline":
        return (-1e9, order)
    v = fnum(pct_val)
    if kind == "undervolt" and v is not None:
        v = abs(v)
    return (v if v is not None else 1e8, order)


def load_sweep(run):
    folder = run["folder"]
    raw_name = "suite_runs.csv" if (folder / "suite_runs.csv").exists() else "undervolt_runs.csv"
    rows = read_csv(folder / raw_name)
    notes = []
    if not rows:
        notes.append("no request rows found (%s missing or empty)" % raw_name)
    status, logname = log_status(folder)
    if status and status != "completed":
        notes.append("run status: %s" % status)
    elif status is None:
        notes.append("no log file with an end status")

    steps = []
    step_pct = {}
    for r in rows:
        s = r.get("step", "")
        if s and s not in step_pct:
            steps.append(s)
            step_pct[s] = r.get("step_pct", "")
    ordered = sorted(steps, key=lambda s: step_sort_key(run["kind"], s, step_pct[s], steps.index(s)))

    groups = {}
    errors = 0
    for r in rows:
        if r.get("error"):
            errors += 1
        if truthy_one(r.get("discarded")) or r.get("error"):
            continue
        key = (r.get("step", ""), r.get("workload", ""), str(r.get("context_target", "") or ""))
        groups.setdefault(key, []).append(r)
    if errors:
        notes.append("%d request(s) recorded an error" % errors)

    table = []
    for (step, wl, ctx), rs in groups.items():
        dec_vals = [fnum(r.get("decode_tok_s")) for r in rs if r.get("kind") == "decode"]
        pre_vals = [fnum(r.get("prefill_tok_s")) for r in rs if r.get("kind") == "prefill"]
        pw = [fnum(r.get("power_avg_w")) for r in rs]
        dec = median(dec_vals)
        pavg = mean(pw)
        tpj = median([fnum(r.get("decode_tokens_per_joule")) for r in rs])
        if tpj is None and dec is not None and pavg:
            tpj = dec / pavg
        sims = [fnum(r.get("similarity_vs_baseline")) for r in rs]
        sims = [s for s in sims if s is not None]
        ka = [r.get("known_answer_pass") for r in rs if str(r.get("known_answer_pass", "")).strip() != ""]
        peaks = [fnum(r.get("power_peak_w")) for r in rs if fnum(r.get("power_peak_w")) is not None]
        tmax = [fnum(r.get("temp_max_c")) for r in rs if fnum(r.get("temp_max_c")) is not None]
        hmax = [fnum(r.get("hotspot_max_c")) for r in rs if fnum(r.get("hotspot_max_c")) is not None]
        table.append({
            "step": step, "step_pct": step_pct.get(step, ""), "workload": wl, "context": ctx,
            "kind": rs[0].get("kind", ""), "n": len(rs),
            "decode_tok_s": dec, "decode_spread_pct": spread_pct(dec_vals),
            "prefill_tok_s": median(pre_vals), "prefill_spread_pct": spread_pct(pre_vals),
            "power_avg_w": pavg, "power_spread_pct": spread_pct(pw),
            "power_peak_w": max(peaks) if peaks else None,
            "tok_per_watt": tpj,
            "tok_per_watt_spread_pct": spread_pct([fnum(r.get("decode_tokens_per_joule")) for r in rs]),
            "voltage_avg_v": mean([fnum(r.get("voltage_avg_v")) for r in rs]),
            "temp_max_c": max(tmax) if tmax else None,
            "hotspot_max_c": max(hmax) if hmax else None,
            "clock_median_mhz": median([fnum(r.get("clock_median_mhz")) for r in rs]),
            # CPU telemetry (runs from 2026-12-28 on; blank for older runs)
            "cpu_total_usage_avg_pct": mean([fnum(r.get("cpu_total_usage_avg_pct")) for r in rs]),
            "cpu_total_usage_max_pct": _maxof(rs, "cpu_total_usage_max_pct"),
            "cpu_max_core_usage_avg_pct": mean([fnum(r.get("cpu_max_core_usage_avg_pct")) for r in rs]),
            "cpu_max_core_usage_max_pct": _maxof(rs, "cpu_max_core_usage_max_pct"),
            "cpu_clock_avg_mhz": mean([fnum(r.get("cpu_clock_avg_mhz")) for r in rs]),
            "cpu_eff_clock_avg_mhz": mean([fnum(r.get("cpu_eff_clock_avg_mhz")) for r in rs]),
            "cpu_pkg_power_avg_w": mean([fnum(r.get("cpu_pkg_power_avg_w")) for r in rs]),
            "cpu_pkg_power_peak_w": _maxof(rs, "cpu_pkg_power_peak_w"),
            "cpu_pkg_temp_avg_c": mean([fnum(r.get("cpu_pkg_temp_avg_c")) for r in rs]),
            "cpu_pkg_temp_max_c": _maxof(rs, "cpu_pkg_temp_max_c"),
            "ram_used_avg_mb": mean([fnum(r.get("ram_used_avg_mb")) for r in rs]),
            "ram_used_max_mb": _maxof(rs, "ram_used_max_mb"),
            "mem_clock_mhz": median([fnum(r.get("mem_clock_eff_median_mhz")) for r in rs]),
            "similarity_min": min(sims) if sims else None,
            "known_pass": sum(1 for x in ka if truthy_one(x)) if ka else None,
            "known_total": len(ka) if ka else None,
            "flags": "; ".join(sorted(set(f for r in rs for f in str(r.get("flags", "")).split("; ") if f))),
        })
    order_index = {s: i for i, s in enumerate(ordered)}
    table.sort(key=lambda t: (t["workload"], t["context"], order_index.get(t["step"], 99)))

    # correctness notes
    fails = []
    for r in rows:
        if truthy_one(r.get("discarded")):
            continue
        kp = str(r.get("known_answer_pass", "")).strip()
        if kp != "" and not truthy_one(kp):
            fails.append("known answer failed: step %s, %s" % (r.get("step"), r.get("workload")))
        sim = fnum(r.get("similarity_vs_baseline"))
        if sim is not None and sim < 0.9 and r.get("kind") != "prefill":
            fails.append("output differs from baseline: step %s, %s%s, similarity %.3f" % (
                r.get("step"), r.get("workload"),
                ("@" + str(r.get("context_target"))) if r.get("context_target") else "", sim))
    return {"rows": rows, "raw_name": raw_name, "table": table, "steps": ordered,
            "status": status, "notes": notes, "correctness": fails,
            "columns": list(rows[0].keys()) if rows else []}


# ------------------------------------------------------------------ sidecar runs

SIDE_METRICS = [
    ("strata_decode_tok_s_median", "Strata decode tok/s"),
    ("strata_prefill_tok_s_median", "Strata prefill tok/s"),
    ("npu_lat_median_ms", "NPU rerank latency median ms"),
    ("npu_lat_p95_ms", "NPU rerank latency p95 ms"),
    ("npu_calls_per_s", "NPU rerank calls/s"),
    ("igpu_lat_median_ms", "iGPU embed latency median ms"),
    ("igpu_lat_p95_ms", "iGPU embed latency p95 ms"),
    ("igpu_calls_per_s", "iGPU embed calls/s"),
    ("gpu_power_avg_w", "GPU power avg W"),
    ("cpu_pkg_power_avg_w", "CPU package power avg W"),
]
SIDE_SETUPS = ["strata", "npu", "igpu", "both", "strata_npu", "strata_igpu", "strata_both"]
SIDE_BASE = {"strata": (True, False, False), "strata_npu": (True, True, False),
             "strata_igpu": (True, False, True), "strata_both": (True, True, True),
             "npu": (False, True, False), "igpu": (False, False, True), "both": (False, True, True)}


def side_baseline(setup, metric):
    st_on, npu_on, igpu_on = SIDE_BASE.get(setup, (False, False, False))
    if metric.startswith("strata"):
        return "strata"
    if metric.startswith("npu") or metric.startswith("igpu"):
        if not st_on:
            return "npu" if metric.startswith("npu") else "igpu"
        if npu_on and igpu_on:
            return "both"
        return "npu" if metric.startswith("npu") else "igpu"
    if st_on:
        return "strata"
    return None


def load_sidecar(run):
    folder = run["folder"]
    notes, windows, results = [], [], {}
    jp = folder / "sidecar_results.json"
    if jp.exists():
        try:
            results = json.loads(jp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            notes.append("sidecar_results.json unreadable: %s" % exc)
    windows = read_csv(folder / "sidecar_windows.csv")
    if not windows and results.get("windows"):
        windows = [{k: ("" if v is None else v) for k, v in w.items()} for w in results["windows"]]
        notes.append("sidecar_windows.csv missing; windows read from sidecar_results.json")
    if not windows:
        notes.append("no window rows found")
    status, _ = log_status(folder)
    if status and status != "completed":
        notes.append("run status: %s" % status)
    elif status is None:
        notes.append("no log file with an end status")

    by = {}
    for w in windows:
        by.setdefault(w.get("setup", ""), []).append(w)
    table = []
    for setup in SIDE_SETUPS + sorted(s for s in by if s not in SIDE_SETUPS):
        if setup not in by:
            continue
        ws = by[setup]
        row = {"setup": setup, "windows": len(ws)}
        for m, _ in SIDE_METRICS:
            vals = [fnum(w.get(m)) for w in ws]
            row[m] = median(vals)
            row[m + "__spread"] = spread_pct(vals)
            row[m + "__vals"] = [v for v in vals if v is not None]
        kp = [fnum(w.get("strata_known_answer_pass")) for w in ws]
        kt = [fnum(w.get("strata_known_answer_total")) for w in ws]
        row["known_pass"] = sum(v for v in kp if v is not None) if any(v is not None for v in kp) else None
        row["known_total"] = sum(v for v in kt if v is not None) if any(v is not None for v in kt) else None
        sims = [fnum(w.get("strata_similarity_min")) for w in ws if fnum(w.get("strata_similarity_min")) is not None]
        row["similarity_min"] = min(sims) if sims else None
        row["power_limit_w"] = median([fnum(w.get("power_limit_w")) for w in ws])
        row["flags"] = "; ".join(sorted(set(f for w in ws for f in str(w.get("flags", "")).split("; ") if f)))
        table.append(row)

    # percent vs baseline, with a noise band from repeat spread
    idx = {r["setup"]: r for r in table}
    changes = []
    for m, label in SIDE_METRICS:
        for r in table:
            if r.get(m) is None:
                continue
            base = side_baseline(r["setup"], m)
            entry = {"metric": m, "label": label, "setup": r["setup"], "median": r[m],
                     "spread_pct": r.get(m + "__spread"), "repeats": len(r.get(m + "__vals", [])),
                     "baseline": "", "baseline_median": None, "change_pct": None,
                     "noise_band_pct": None, "verdict": ""}
            if base and base != r["setup"] and base in idx and idx[base].get(m) is not None:
                b = idx[base]
                entry["baseline"] = base
                entry["baseline_median"] = b[m]
                entry["change_pct"] = pct(r[m], b[m])
                entry["noise_band_pct"] = noise_band(r.get(m + "__spread"), b.get(m + "__spread"),
                                                     len(r.get(m + "__vals", [])), len(b.get(m + "__vals", [])))
                entry["verdict"] = verdict(entry["change_pct"], entry["noise_band_pct"])
            changes.append(entry)

    fails = []
    for role, infos in (results.get("workers") or {}).items():
        for i, info in enumerate(infos, 1):
            g = (info or {}).get("gate") or {}
            if g.get("passed") is False:
                fails.append("%s worker start %d: correctness gate FAILED %s" % (
                    role, i, {k: v for k, v in g.items() if k != "scores"}))
            elif g.get("passed") is None and not g.get("skipped"):
                fails.append("%s worker start %d: correctness gate not evaluated %s" % (role, i, g.get("error", "")))
    for r in table:
        if r.get("known_total") and r.get("known_pass") is not None and r["known_pass"] < r["known_total"]:
            fails.append("Strata known answers in %s: %d/%d passed" % (r["setup"], r["known_pass"], r["known_total"]))
        if r.get("similarity_min") is not None and r["similarity_min"] < 0.9:
            fails.append("Strata output in %s differs from Strata alone: similarity %.3f" % (r["setup"], r["similarity_min"]))
    for w in windows:
        if fnum(w.get("npu_errors")) or fnum(w.get("igpu_errors")):
            fails.append("sidecar errors in window %s (%s)" % (w.get("order_index"), w.get("setup")))
    gates = []
    for role, infos in (results.get("workers") or {}).items():
        for i, info in enumerate(infos, 1):
            g = (info or {}).get("gate") or {}
            gates.append({"role": role, "start": i, "device": info.get("device"),
                          "device_name": info.get("full_device_name"),
                          "passed": g.get("passed"), "detail": json.dumps({k: v for k, v in g.items() if k != "scores"})})
    strata_rows = read_csv(folder / "sidecar_strata_runs.csv")
    calls = read_csv(folder / "sidecar_calls.csv")
    return {"windows": windows, "table": table, "changes": changes, "status": status,
            "notes": notes, "correctness": fails, "gates": gates, "results": results,
            "strata_rows": strata_rows, "calls": calls}


def noise_band(spread_a, spread_b, n_a, n_b):
    """Noise band in %: the larger repeat spread of the two sides.
    With a single measurement on either side, spread can't be estimated."""
    vals = [s for s in (spread_a, spread_b) if s is not None]
    if not vals or n_a < 2 or n_b < 2:
        return None
    return max(vals)


def verdict(change, band):
    if change is None:
        return ""
    if band is None:
        return "spread unknown (single measurement)"
    if abs(change) <= band:
        return "within spread (noise)"
    return "beyond spread"


# ------------------------------------------------------------------ comparison

SPREAD_KEY = {"decode_tok_s": "decode_spread_pct", "power_avg_w": "power_spread_pct",
              "tok_per_watt": "tok_per_watt_spread_pct"}


def compare_sweep(cur, earlier):
    """Match step + workload + context across earlier runs of the same kind."""
    out = []
    cur_t = {(t["step"], t["workload"], t["context"]): t for t in cur["data"]["table"]}
    keys = list(cur_t)
    for e in earlier:
        for t in e["data"]["table"]:
            k = (t["step"], t["workload"], t["context"])
            if k not in cur_t and k not in keys:
                keys.append(k)
    for k in keys:
        c = cur_t.get(k)
        for metric, label in (("decode_tok_s", "Decode tok/s"), ("power_avg_w", "GPU power avg W"),
                              ("tok_per_watt", "Decode tok/s per W")):
            row = {"step": k[0], "workload": k[1], "context": k[2], "metric": label,
                   "current": c.get(metric) if c else None}
            prev_vals = []
            for e in earlier:
                et = {(t["step"], t["workload"], t["context"]): t for t in e["data"]["table"]}
                v = et.get(k, {}).get(metric)
                row[e["folder"].name] = v
                if v is not None:
                    prev_vals.append(v)
            last = None
            for e in reversed(earlier):
                if row.get(e["folder"].name) is not None:
                    last = row[e["folder"].name]
                    break
            row["previous"] = last
            row["previous_mean"] = mean(prev_vals)
            row["change_vs_previous_pct"] = pct(row["current"], last)
            row["change_vs_earlier_mean_pct"] = pct(row["current"], row["previous_mean"])
            sk = SPREAD_KEY.get(metric)
            band_parts = []
            if c is not None and sk and c.get(sk) is not None:
                band_parts.append(c.get(sk))
            # spread of this step across the earlier runs only (needs 2+ earlier
            # runs); the current value is left out so the change being judged
            # does not inflate its own noise band
            run_spread = spread_pct(prev_vals) if len(prev_vals) >= 2 else None
            if run_spread is not None:
                band_parts.append(run_spread)
            # earlier runs' own repeat spread
            for e in earlier:
                et = {(t["step"], t["workload"], t["context"]): t for t in e["data"]["table"]}
                s = et.get(k, {}).get(sk) if sk else None
                if s is not None:
                    band_parts.append(s)
            row["noise_band_pct"] = max(band_parts) if band_parts else None
            if last is None:
                row["verdict"] = ""
            elif row["noise_band_pct"] is None and len(prev_vals) < 2:
                row["verdict"] = "spread unknown (single measurement)"
            else:
                row["verdict"] = verdict(row["change_vs_previous_pct"], row["noise_band_pct"])
            if row["current"] is None and not prev_vals:
                continue
            out.append(row)
    return out


def compare_sidecar(cur, earlier):
    out = []
    cur_idx = {r["setup"]: r for r in cur["data"]["table"]}
    setups = [s for s in SIDE_SETUPS if s in cur_idx or any(s in {t["setup"] for t in e["data"]["table"]} for e in earlier)]
    for m, label in SIDE_METRICS:
        for s in setups:
            c = cur_idx.get(s)
            row = {"setup": s, "metric": label, "current": c.get(m) if c else None}
            prev_vals = []
            for e in earlier:
                et = {t["setup"]: t for t in e["data"]["table"]}
                v = et.get(s, {}).get(m)
                row[e["folder"].name] = v
                if v is not None:
                    prev_vals.append(v)
            last = None
            for e in reversed(earlier):
                if row.get(e["folder"].name) is not None:
                    last = row[e["folder"].name]
                    break
            if row["current"] is None and not prev_vals:
                continue
            row["previous"] = last
            row["previous_mean"] = mean(prev_vals)
            row["change_vs_previous_pct"] = pct(row["current"], last)
            row["change_vs_earlier_mean_pct"] = pct(row["current"], row["previous_mean"])
            band_parts = []
            if c is not None and c.get(m + "__spread") is not None:
                band_parts.append(c[m + "__spread"])
            for e in earlier:
                et = {t["setup"]: t for t in e["data"]["table"]}
                sp = et.get(s, {}).get(m + "__spread")
                if sp is not None:
                    band_parts.append(sp)
            # spread across the earlier runs only (needs 2+ earlier runs); the
            # current value is left out so it does not inflate its own band
            rs = spread_pct(prev_vals) if len(prev_vals) >= 2 else None
            if rs is not None:
                band_parts.append(rs)
            row["noise_band_pct"] = max(band_parts) if band_parts else None
            if last is None:
                row["verdict"] = ""
            elif row["noise_band_pct"] is None:
                row["verdict"] = "spread unknown (single measurement)"
            else:
                row["verdict"] = verdict(row["change_vs_previous_pct"], row["noise_band_pct"])
            out.append(row)
    return out


# ------------------------------------------------------------------ workbook

HDR_FILL = None


def style_header(ws, row, ncols):
    for c in range(1, ncols + 1):
        cell = ws.cell(row=row, column=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="305496")
        cell.alignment = Alignment(wrap_text=True, vertical="top")


def write_table(ws, start_row, headers, rows, start_col=1):
    for j, h in enumerate(headers):
        ws.cell(row=start_row, column=start_col + j, value=h)
    style_header(ws, start_row, start_col + len(headers) - 1)
    for i, r in enumerate(rows, 1):
        for j, v in enumerate(r):
            if isinstance(v, float):
                v = round(v, 4)
            ws.cell(row=start_row + i, column=start_col + j, value=v)
    return start_row + len(rows)


def autosize(ws, max_w=48):
    widths = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is None:
                continue
            widths[cell.column] = max(widths.get(cell.column, 8), min(max_w, len(str(cell.value)) + 2))
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w


def add_line(ws, title, data_ref, cats_ref, anchor, y_title="", x_title=""):
    ch = LineChart()
    ch.title = title
    ch.y_axis.title = y_title
    ch.x_axis.title = x_title
    ch.add_data(data_ref, titles_from_data=True)
    ch.set_categories(cats_ref)
    ch.height = 8
    ch.width = 16
    for s in ch.series:
        s.marker.symbol = "circle"
        s.graphicalProperties.line.width = 22000
    ws.add_chart(ch, anchor)
    return ch


def safe_sheet_name(name):
    return re.sub(r"[\[\]\:\*\?\/\\]", "_", name)[:31]


def build_sweep_workbook(run, earlier, out_path):
    d = run["data"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    kind = run["kind"]
    lines = [
        ("Run", run["folder"].name),
        ("Kind", kind),
        ("Written by", run["source"]),
        ("Folder", str(run["folder"])),
        ("Status", d["status"] or "unknown"),
        ("Steps found", ", ".join(d["steps"])),
        ("Request rows", len(d["rows"])),
        ("Earlier runs of this kind compared", ", ".join(e["folder"].name for e in earlier) or "none (first run of this kind)"),
        ("Analysed", datetime.now().strftime("%Y-%m-%d %H:%M")),
    ]
    ws["A1"] = "Benchmark analysis"
    ws["A1"].font = Font(bold=True, size=14)
    for i, (k, v) in enumerate(lines, 3):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True)
        ws.cell(row=i, column=2, value=v)
    r = 3 + len(lines) + 1
    ws.cell(row=r, column=1, value="Notes").font = Font(bold=True)
    notes = list(d["notes"])
    if "baseline" not in d["steps"]:
        notes.append("baseline step missing (partial run): changes vs baseline are blank")
    for n in notes or ["none"]:
        r += 1
        ws.cell(row=r, column=1, value=n)
    r += 2
    ws.cell(row=r, column=1, value="Correctness").font = Font(bold=True)
    for n in d["correctness"] or ["no failed known answers or large output differences recorded"]:
        r += 1
        ws.cell(row=r, column=1, value=n)

    # headline table: per step, main decode workload (count if present)
    workloads = []
    for t in d["table"]:
        if t["kind"] == "decode" and t["workload"] not in workloads:
            workloads.append(t["workload"])
    main_wl = "count" if "count" in workloads else (workloads[0] if workloads else None)
    r += 2
    ws.cell(row=r, column=1, value="Per step, decode workload '%s' (median over runs in the step)" % main_wl).font = Font(bold=True)
    head = ["step", "decode tok/s", "change vs baseline %", "repeat spread %", "GPU power avg W",
            "power change %", "tok/s per W", "voltage V", "temp max C", "hotspot max C", "known answers"]
    ka_by_step = {}
    for t in d["table"]:
        if t["known_total"]:
            a_, b_ = ka_by_step.get(t["step"], (0, 0))
            ka_by_step[t["step"]] = (a_ + t["known_pass"], b_ + t["known_total"])
    base = {}
    rows_main = [t for t in d["table"] if t["workload"] == main_wl and t["kind"] == "decode"]
    for t in rows_main:
        if t["step"] == "baseline":
            base = t
    body = []
    for t in rows_main:
        body.append([t["step"], t["decode_tok_s"], pct(t["decode_tok_s"], base.get("decode_tok_s")) if base else None,
                     t["decode_spread_pct"], t["power_avg_w"], pct(t["power_avg_w"], base.get("power_avg_w")) if base else None,
                     t["tok_per_watt"], t["voltage_avg_v"], t["temp_max_c"], t["hotspot_max_c"],
                     ("%d/%d" % ka_by_step[t["step"]]) if t["step"] in ka_by_step else ""])
    hdr_row = r + 1
    end = write_table(ws, hdr_row, head, body)
    # noise verdicts for change vs baseline
    vc = len(head) + 1
    ws.cell(row=hdr_row, column=vc, value="decode change verdict")
    style_header(ws, hdr_row, vc)
    base_spread = base.get("decode_spread_pct") if base else None
    for i, t in enumerate(rows_main, 1):
        if t["step"] == "baseline" or not base:
            continue
        band = noise_band(t["decode_spread_pct"], base_spread,
                          2 if t["decode_spread_pct"] is not None else 1,
                          2 if base_spread is not None else 1)
        ws.cell(row=hdr_row + i, column=vc, value=verdict(pct(t["decode_tok_s"], base.get("decode_tok_s")), band))

    # chart data block for the main workload, placed to the right
    if rows_main:
        n = len(rows_main)
        cats = Reference(ws, min_col=1, min_row=hdr_row + 1, max_row=hdr_row + n)
        add_line(ws, "Decode tok/s vs step (%s)" % main_wl,
                 Reference(ws, min_col=2, min_row=hdr_row, max_row=hdr_row + n), cats, "A%d" % (end + 3),
                 "tok/s", "step")
        add_line(ws, "GPU power vs step (%s)" % main_wl,
                 Reference(ws, min_col=5, min_row=hdr_row, max_row=hdr_row + n), cats, "J%d" % (end + 3),
                 "W", "step")
        add_line(ws, "Decode tok/s per watt vs step (%s)" % main_wl,
                 Reference(ws, min_col=7, min_row=hdr_row, max_row=hdr_row + n), cats, "A%d" % (end + 20),
                 "tok/s/W", "step")
        if any(t["voltage_avg_v"] is not None or t["temp_max_c"] is not None for t in rows_main):
            add_line(ws, "Temperature vs step (%s)" % main_wl,
                     Reference(ws, min_col=9, min_row=hdr_row, max_col=10, max_row=hdr_row + n), cats,
                     "J%d" % (end + 20), "C", "step")
            add_line(ws, "Core voltage vs step (%s)" % main_wl,
                     Reference(ws, min_col=8, min_row=hdr_row, max_row=hdr_row + n), cats,
                     "A%d" % (end + 37), "V", "step")
    autosize(ws)

    # Steps sheet: every step x workload x context
    ws2 = wb.create_sheet("Steps")
    cols = ["step", "step_pct", "workload", "context", "kind", "n", "decode_tok_s", "decode_spread_pct",
            "prefill_tok_s", "prefill_spread_pct", "power_avg_w", "power_spread_pct", "power_peak_w", "tok_per_watt",
            "voltage_avg_v", "temp_max_c", "hotspot_max_c", "clock_median_mhz", "mem_clock_mhz",
            "similarity_min", "known_pass", "known_total", "flags"]
    cpu_here = has_cpu_data(d)
    if cpu_here:
        cols = cols + [c for c, _ in CPU_TABLE_COLS]
    write_table(ws2, 1, cols, [[t.get(c) for c in cols] for t in d["table"]])
    ws2.freeze_panes = "A2"
    autosize(ws2)

    # Charts sheet: decode tok/s per workload across steps
    wc = wb.create_sheet("Charts")
    dec_groups = []
    for t in d["table"]:
        if t["kind"] == "decode":
            k = t["workload"] + (("@" + t["context"]) if t["context"] else "")
            if k not in dec_groups:
                dec_groups.append(k)
    wc.cell(row=1, column=1, value="step")
    for j, g in enumerate(dec_groups):
        wc.cell(row=1, column=2 + j, value=g)
    style_header(wc, 1, 1 + len(dec_groups))
    for i, s in enumerate(d["steps"], 1):
        wc.cell(row=1 + i, column=1, value=s)
        for j, g in enumerate(dec_groups):
            for t in d["table"]:
                k = t["workload"] + (("@" + t["context"]) if t["context"] else "")
                if t["step"] == s and k == g and t["kind"] == "decode":
                    wc.cell(row=1 + i, column=2 + j, value=r3(t["decode_tok_s"]))
    if dec_groups and d["steps"]:
        add_line(wc, "Decode tok/s by step, all workloads",
                 Reference(wc, min_col=2, max_col=1 + len(dec_groups), min_row=1, max_row=1 + len(d["steps"])),
                 Reference(wc, min_col=1, min_row=2, max_row=1 + len(d["steps"])),
                 "A%d" % (len(d["steps"]) + 4), "tok/s", "step")
    # correctness chart data
    c0 = 3 + len(dec_groups)
    wc.cell(row=1, column=c0, value="step")
    wc.cell(row=1, column=c0 + 1, value="known answers passed")
    wc.cell(row=1, column=c0 + 2, value="known answers failed")
    wc.cell(row=1, column=c0 + 3, value="min similarity vs baseline")
    style_header(wc, 1, c0 + 3)
    any_corr = False
    for i, s in enumerate(d["steps"], 1):
        ts = [t for t in d["table"] if t["step"] == s]
        kp = sum(t["known_pass"] for t in ts if t["known_total"])
        kt = sum(t["known_total"] for t in ts if t["known_total"])
        sims = [t["similarity_min"] for t in ts if t["similarity_min"] is not None]
        wc.cell(row=1 + i, column=c0, value=s)
        if kt:
            any_corr = True
            wc.cell(row=1 + i, column=c0 + 1, value=kp)
            wc.cell(row=1 + i, column=c0 + 2, value=kt - kp)
        if sims:
            any_corr = True
            wc.cell(row=1 + i, column=c0 + 3, value=min(sims))
    if any_corr and d["steps"]:
        bar = BarChart()
        bar.type = "col"
        bar.grouping = "stacked"
        bar.title = "Correctness: known answers per step"
        bar.add_data(Reference(wc, min_col=c0 + 1, max_col=c0 + 2, min_row=1, max_row=1 + len(d["steps"])),
                     titles_from_data=True)
        bar.set_categories(Reference(wc, min_col=c0, min_row=2, max_row=1 + len(d["steps"])))
        bar.height = 8
        bar.width = 16
        wc.add_chart(bar, "%s%d" % (get_column_letter(c0), len(d["steps"]) + 4))
        add_line(wc, "Minimum output similarity vs baseline",
                 Reference(wc, min_col=c0 + 3, min_row=1, max_row=1 + len(d["steps"])),
                 Reference(wc, min_col=c0, min_row=2, max_row=1 + len(d["steps"])),
                 "%s%d" % (get_column_letter(c0), len(d["steps"]) + 21), "similarity", "step")
    autosize(wc)

    # CPU sheet: only when the run recorded CPU telemetry
    if cpu_here:
        try:
            wcpu = wb.create_sheet("CPU")
            head = ["step", "workload", "context", "kind", "n", "decode tok/s"] + [h for _, h in CPU_TABLE_COLS]
            body = [[t["step"], t["workload"], t["context"], t["kind"], t["n"], t["decode_tok_s"]]
                    + [t.get(c) for c, _ in CPU_TABLE_COLS] for t in d["table"]]
            end = write_table(wcpu, 1, head, body)
            wcpu.freeze_panes = "B2"
            rows_main = [t for t in d["table"] if t["workload"] == main_wl and t["kind"] == "decode"]
            if rows_main:
                top = end + 3
                wcpu.cell(row=top, column=1, value="step")
                wcpu.cell(row=top, column=2, value="decode tok/s")
                wcpu.cell(row=top, column=3, value="CPU total usage avg %")
                wcpu.cell(row=top, column=4, value="CPU max-core usage max %")
                wcpu.cell(row=top, column=5, value="CPU package power avg W")
                wcpu.cell(row=top, column=6, value="CPU effective clock avg MHz")
                style_header(wcpu, top, 6)
                for i, t in enumerate(rows_main, 1):
                    wcpu.cell(row=top + i, column=1, value=t["step"])
                    for j, c in enumerate(("decode_tok_s", "cpu_total_usage_avg_pct",
                                           "cpu_max_core_usage_max_pct", "cpu_pkg_power_avg_w",
                                           "cpu_eff_clock_avg_mhz"), 2):
                        wcpu.cell(row=top + i, column=j, value=r3(t.get(c)))
                cats = Reference(wcpu, min_col=1, min_row=top + 1, max_row=top + len(rows_main))
                add_line(wcpu, "CPU usage vs step (%s)" % main_wl,
                         Reference(wcpu, min_col=3, max_col=4, min_row=top, max_row=top + len(rows_main)),
                         cats, "A%d" % (top + len(rows_main) + 3), "%", "step")
                add_line(wcpu, "CPU package power vs step (%s)" % main_wl,
                         Reference(wcpu, min_col=5, min_row=top, max_row=top + len(rows_main)),
                         cats, "J%d" % (top + len(rows_main) + 3), "W", "step")
            autosize(wcpu)
        except Exception as exc:
            notes_cpu = "CPU sheet failed: %r" % exc
            try:
                wb["Summary"].append([notes_cpu])
            except Exception:
                pass

    # Comparison sheet
    wcmp = wb.create_sheet("Comparison")
    if not earlier:
        wcmp["A1"] = "No earlier %s run to compare with (first run of this kind)." % kind
    else:
        comp = compare_sweep(run, earlier)
        names = [e["folder"].name for e in earlier]
        head = ["step", "workload", "context", "metric", "current"] + names + [
            "previous", "earlier mean", "change vs previous %", "change vs earlier mean %",
            "noise band %", "verdict"]
        body = [[c["step"], c["workload"], c["context"], c["metric"], c["current"]] + [c.get(n) for n in names] + [
            c["previous"], c["previous_mean"], c["change_vs_previous_pct"], c["change_vs_earlier_mean_pct"],
            c["noise_band_pct"], c["verdict"]] for c in comp]
        end = write_table(wcmp, 1, head, body)
        wcmp.cell(row=end + 2, column=1,
                  value="Noise band = largest of: repeat spread within the current and earlier runs, and (with 2+ earlier runs) the spread of this step across the earlier runs only. "
                        "'within spread (noise)' means the change is no bigger than that.")
        # overlay chart data: main workload decode tok/s per step, one column per run
        top = end + 4
        runs_all = earlier + [run]
        wcmp.cell(row=top, column=1, value="step")
        for j, rr in enumerate(runs_all):
            wcmp.cell(row=top, column=2 + j, value=rr["folder"].name)
        style_header(wcmp, top, 1 + len(runs_all))
        steps_all = list(d["steps"])
        for e in earlier:
            for s in e["data"]["steps"]:
                if s not in steps_all:
                    steps_all.append(s)
        for i, s in enumerate(steps_all, 1):
            wcmp.cell(row=top + i, column=1, value=s)
            for j, rr in enumerate(runs_all):
                for t in rr["data"]["table"]:
                    if t["step"] == s and t["workload"] == main_wl and t["kind"] == "decode":
                        wcmp.cell(row=top + i, column=2 + j, value=r3(t["decode_tok_s"]))
        if steps_all:
            add_line(wcmp, "Decode tok/s by step (%s): this run vs earlier runs" % main_wl,
                     Reference(wcmp, min_col=2, max_col=1 + len(runs_all), min_row=top, max_row=top + len(steps_all)),
                     Reference(wcmp, min_col=1, min_row=top + 1, max_row=top + len(steps_all)),
                     "A%d" % (top + len(steps_all) + 3), "tok/s", "step")
    wcmp.freeze_panes = "A2"
    autosize(wcmp)

    # raw
    wr = wb.create_sheet("Raw")
    cols = d["columns"]
    body = []
    for row in d["rows"]:
        vals = []
        for c in cols:
            v = row.get(c, "")
            fv = fnum(v)
            vals.append(fv if fv is not None and c not in ("session", "time", "output_file", "telemetry_file") else v)
        body.append(vals)
    if cols:
        write_table(wr, 1, cols, body)
    else:
        wr["A1"] = "no raw rows"
    wr.freeze_panes = "A2"
    wb.save(out_path)


def build_sidecar_workbook(run, earlier, out_path):
    d = run["data"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    res = d["results"] or {}
    ws["A1"] = "Sidecar benchmark analysis"
    ws["A1"].font = Font(bold=True, size=14)
    lines = [
        ("Run", run["folder"].name),
        ("Kind", "sidecar"),
        ("Written by", run["source"]),
        ("Folder", str(run["folder"])),
        ("Status", d["status"] or "unknown"),
        ("Power limit recorded W", res.get("power_limit_w")),
        ("Windows", len(d["windows"])),
        ("Earlier sidecar runs compared", ", ".join(e["folder"].name for e in earlier) or "none (first sidecar run)"),
        ("Analysed", datetime.now().strftime("%Y-%m-%d %H:%M")),
    ]
    for i, (k, v) in enumerate(lines, 3):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True)
        ws.cell(row=i, column=2, value=v)
    r = 3 + len(lines) + 1
    ws.cell(row=r, column=1, value="Notes").font = Font(bold=True)
    missing = [s for s in SIDE_SETUPS if s not in {t["setup"] for t in d["table"]}]
    notes = list(d["notes"])
    if missing:
        notes.append("setups missing (partial run or subset): %s" % ", ".join(missing))
    for n in notes or ["none"]:
        r += 1
        ws.cell(row=r, column=1, value=n)
    r += 2
    ws.cell(row=r, column=1, value="Correctness").font = Font(bold=True)
    for n in d["correctness"] or ["no failed correctness checks recorded"]:
        r += 1
        ws.cell(row=r, column=1, value=n)

    r += 2
    ws.cell(row=r, column=1, value="Change vs baseline (%), median over repeats").font = Font(bold=True)
    head = ["metric", "setup", "median", "repeats", "repeat spread %", "baseline", "baseline median",
            "change %", "noise band %", "verdict"]
    body = [[c["label"], c["setup"], c["median"], c["repeats"], c["spread_pct"], c["baseline"],
             c["baseline_median"], c["change_pct"], c["noise_band_pct"], c["verdict"]] for c in d["changes"]]
    hdr = r + 1
    end = write_table(ws, hdr, head, body)

    # chart data: percent change vs baseline per setup, selected metrics
    chart_metrics = [("strata_decode_tok_s_median", "Strata decode tok/s change %"),
                     ("npu_lat_median_ms", "NPU rerank latency change %"),
                     ("igpu_lat_median_ms", "iGPU embed latency change %"),
                     ("cpu_pkg_power_avg_w", "CPU package power change %")]
    c0 = 12
    setups_present = [t["setup"] for t in d["table"]]
    ws.cell(row=hdr, column=c0, value="setup")
    for j, (m, label) in enumerate(chart_metrics):
        ws.cell(row=hdr, column=c0 + 1 + j, value=label)
    style_header(ws, hdr, c0 + len(chart_metrics))
    for i, s in enumerate(setups_present, 1):
        ws.cell(row=hdr + i, column=c0, value=s)
        for j, (m, label) in enumerate(chart_metrics):
            for c in d["changes"]:
                if c["metric"] == m and c["setup"] == s and c["change_pct"] is not None:
                    ws.cell(row=hdr + i, column=c0 + 1 + j, value=round(c["change_pct"], 3))
    if setups_present:
        bar = BarChart()
        bar.type = "col"
        bar.title = "Change vs baseline (%) by setup"
        bar.y_axis.title = "% vs baseline"
        bar.add_data(Reference(ws, min_col=c0 + 1, max_col=c0 + len(chart_metrics), min_row=hdr,
                               max_row=hdr + len(setups_present)), titles_from_data=True)
        bar.set_categories(Reference(ws, min_col=c0, min_row=hdr + 1, max_row=hdr + len(setups_present)))
        bar.height = 9
        bar.width = 18
        ws.add_chart(bar, "A%d" % (end + 3))
    autosize(ws)

    # Setups sheet
    ws2 = wb.create_sheet("Setups")
    cols = ["setup", "windows"]
    for m, label in SIDE_METRICS:
        cols += [m, m + "__spread"]
    cols += ["known_pass", "known_total", "similarity_min", "power_limit_w", "flags"]
    heads = [c.replace("__spread", " spread %") for c in cols]
    write_table(ws2, 1, heads, [[t.get(c) for c in cols] for t in d["table"]])
    # absolute-value charts
    n = len(d["table"])
    if n:
        col_of = {c: i + 1 for i, c in enumerate(cols)}
        cats = Reference(ws2, min_col=1, min_row=2, max_row=1 + n)
        add_line(ws2, "Strata decode tok/s by setup",
                 Reference(ws2, min_col=col_of["strata_decode_tok_s_median"], min_row=1, max_row=1 + n),
                 cats, "A%d" % (n + 4), "tok/s", "setup")
        ch = LineChart()
        ch.title = "Sidecar latency median by setup"
        ch.y_axis.title = "ms"
        for m in ("npu_lat_median_ms", "igpu_lat_median_ms"):
            ch.add_data(Reference(ws2, min_col=col_of[m], min_row=1, max_row=1 + n), titles_from_data=True)
        ch.set_categories(cats)
        ch.height = 8
        ch.width = 16
        ws2.add_chart(ch, "J%d" % (n + 4))
        ch2 = LineChart()
        ch2.title = "GPU and CPU package power by setup"
        ch2.y_axis.title = "W"
        for m in ("gpu_power_avg_w", "cpu_pkg_power_avg_w"):
            ch2.add_data(Reference(ws2, min_col=col_of[m], min_row=1, max_row=1 + n), titles_from_data=True)
        ch2.set_categories(cats)
        ch2.height = 8
        ch2.width = 16
        ws2.add_chart(ch2, "A%d" % (n + 21))
    ws2.freeze_panes = "B2"
    autosize(ws2)

    # correctness gates
    wg = wb.create_sheet("Correctness")
    write_table(wg, 1, ["role", "start", "device", "device name", "gate passed", "detail"],
                [[g["role"], g["start"], g["device"], g["device_name"],
                  {True: "PASS", False: "FAIL"}.get(g["passed"], "n/a"), g["detail"]] for g in d["gates"]])
    rr = len(d["gates"]) + 3
    wg.cell(row=rr, column=1, value="setup")
    wg.cell(row=rr, column=2, value="Strata known answers passed")
    wg.cell(row=rr, column=3, value="Strata known answers failed")
    style_header(wg, rr, 3)
    k = 0
    for t in d["table"]:
        if t.get("known_total"):
            k += 1
            wg.cell(row=rr + k, column=1, value=t["setup"])
            wg.cell(row=rr + k, column=2, value=t["known_pass"])
            wg.cell(row=rr + k, column=3, value=t["known_total"] - t["known_pass"])
    if k:
        bar = BarChart()
        bar.type = "col"
        bar.grouping = "stacked"
        bar.title = "Strata known answers per setup"
        bar.add_data(Reference(wg, min_col=2, max_col=3, min_row=rr, max_row=rr + k), titles_from_data=True)
        bar.set_categories(Reference(wg, min_col=1, min_row=rr + 1, max_row=rr + k))
        wg.add_chart(bar, "H2")
    autosize(wg)

    # comparison
    wcmp = wb.create_sheet("Comparison")
    if not earlier:
        wcmp["A1"] = "No earlier sidecar run to compare with (first sidecar run)."
    else:
        comp = compare_sidecar(run, earlier)
        names = [e["folder"].name for e in earlier]
        head = ["setup", "metric", "current"] + names + ["previous", "earlier mean", "change vs previous %",
                                                        "change vs earlier mean %", "noise band %", "verdict"]
        body = [[c["setup"], c["metric"], c["current"]] + [c.get(n) for n in names] + [
            c["previous"], c["previous_mean"], c["change_vs_previous_pct"], c["change_vs_earlier_mean_pct"],
            c["noise_band_pct"], c["verdict"]] for c in comp]
        end = write_table(wcmp, 1, head, body)
        wcmp.cell(row=end + 2, column=1,
                  value="Noise band = largest of: repeat spread within the current and earlier runs, and (with 2+ earlier runs) the spread across the earlier runs only. "
                        "'within spread (noise)' means the change is no bigger than that.")
        top = end + 4
        runs_all = earlier + [run]
        wcmp.cell(row=top, column=1, value="setup")
        for j, rr_ in enumerate(runs_all):
            wcmp.cell(row=top, column=2 + j, value=rr_["folder"].name)
        style_header(wcmp, top, 1 + len(runs_all))
        for i, s in enumerate(setups_present, 1):
            wcmp.cell(row=top + i, column=1, value=s)
            for j, rr_ in enumerate(runs_all):
                for t in rr_["data"]["table"]:
                    if t["setup"] == s and t.get("strata_decode_tok_s_median") is not None:
                        wcmp.cell(row=top + i, column=2 + j, value=r3(t["strata_decode_tok_s_median"]))
        if setups_present:
            add_line(wcmp, "Strata decode tok/s by setup: this run vs earlier sidecar runs",
                     Reference(wcmp, min_col=2, max_col=1 + len(runs_all), min_row=top, max_row=top + len(setups_present)),
                     Reference(wcmp, min_col=1, min_row=top + 1, max_row=top + len(setups_present)),
                     "A%d" % (top + len(setups_present) + 3), "tok/s", "setup")
    autosize(wcmp)

    # raw windows + strata requests + calls
    for title, rows in (("Raw windows", d["windows"]), ("Raw Strata requests", d["strata_rows"]),
                        ("Raw sidecar calls", d["calls"])):
        wr = wb.create_sheet(title)
        if rows:
            cols = list(rows[0].keys())
            body = []
            for row in rows:
                vals = []
                for c in cols:
                    v = row.get(c, "")
                    fv = fnum(v)
                    vals.append(fv if fv is not None and c not in ("session", "time", "window_start", "window_end") else v)
                body.append(vals)
            write_table(wr, 1, cols, body)
        else:
            wr["A1"] = "no rows"
        wr.freeze_panes = "A2"
    wb.save(out_path)


# ------------------------------------------------------------------ fallback

def fallback_csv(run, out_dir):
    """openpyxl missing: write the computed tables as CSV instead of xlsx."""
    out_dir.mkdir(parents=True, exist_ok=True)
    d = run["data"]
    if run["kind"] == "sidecar":
        rows = d["changes"]
        cols = ["label", "setup", "median", "repeats", "spread_pct", "baseline", "baseline_median",
                "change_pct", "noise_band_pct", "verdict"]
    else:
        rows = d["table"]
        cols = list(rows[0].keys()) if rows else []
    p = out_dir / "analysis_fallback.csv"
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([r.get(c) if not isinstance(r.get(c), list) else "" for c in cols])
    return p


# ------------------------------------------------------------------ main

def load_run(run):
    run["data"] = load_sidecar(run) if run["kind"] == "sidecar" else load_sweep(run)
    return run


def analyse(run, all_runs, args):
    load_run(run)
    earlier = []
    if not args.no_compare:
        cands = [r for r in all_runs if r["kind"] == run["kind"] and r["stamp"] < run["stamp"]
                 and r["folder"].resolve() != run["folder"].resolve()]
        if args.compare_last:
            cands = cands[-args.compare_last:]
        for e in cands:
            try:
                earlier.append(load_run(dict(e)))
            except Exception as exc:
                print("  skipping earlier run %s: %s" % (e["folder"].name, exc))
    out_dir = Path(args.output_dir) if args.output_dir else run["folder"]
    out_dir.mkdir(parents=True, exist_ok=True)
    if not HAVE_OPENPYXL:
        p = fallback_csv(run, out_dir)
        print("openpyxl is not installed, so no .xlsx was written. Tables saved to %s" % p)
        print("Install it with:  python -m pip install openpyxl")
        return None
    out = out_dir / OUTPUT_NAME
    if run["kind"] == "sidecar":
        build_sidecar_workbook(run, earlier, out)
    else:
        build_sweep_workbook(run, earlier, out)
    d = run["data"]
    print("%s (%s, %s): %s" % (run["folder"].name, run["kind"], run["source"], out))
    print("  status: %s; earlier runs compared: %s" % (d["status"], ", ".join(e["folder"].name for e in earlier) or "none"))
    for n in d["notes"]:
        print("  note: %s" % n)
    for n in d["correctness"]:
        print("  correctness: %s" % n)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Turn benchmark runs into Excel workbooks with charts (see ANALYZER.md)")
    ap.add_argument("run", nargs="?", help="run folder, or a file inside it (default: newest run)")
    ap.add_argument("--all", action="store_true", help="analyse every run that has no analysis.xlsx yet")
    ap.add_argument("--force", action="store_true", help="with --all, also redo runs that already have analysis.xlsx")
    ap.add_argument("--reports", default=str(REPORTS), help="reports folder (default C:\\LocalAI\\Reports)")
    ap.add_argument("--output-dir", default=None, help="write the workbook here instead of inside the run folder")
    ap.add_argument("--compare-last", type=int, default=5, help="compare with at most this many earlier runs (default 5)")
    ap.add_argument("--no-compare", action="store_true")
    ap.add_argument("--list", action="store_true", help="list recognised runs and exit")
    a = ap.parse_args(argv)

    reports = Path(a.reports)
    runs = list_runs(reports)
    if a.list:
        for r in runs:
            print("%-32s %-10s %-18s %s" % (r["folder"].name, r["kind"], r["source"],
                                           "analysed" if (r["folder"] / OUTPUT_NAME).exists() else ""))
        return 0

    if a.all:
        todo = [r for r in runs if a.force or not (r["folder"] / OUTPUT_NAME).exists()]
        if not todo:
            print("No unprocessed runs in %s" % reports)
            return 0
        rc = 0
        for r in todo:
            try:
                analyse(r, runs, a)
            except Exception as exc:
                rc = 1
                print("FAILED %s: %r" % (r["folder"].name, exc))
        return rc if HAVE_OPENPYXL else 3

    if a.run:
        folder = resolve_target(a.run)
        if not folder.is_absolute() and not folder.exists():
            folder = reports / a.run
        c = classify(folder) if folder.is_dir() else None
        if not c:
            print("Not a recognised benchmark run folder: %s" % folder)
            return 2
        run = {"folder": folder, "kind": c[0], "source": c[1], "stamp": RUN_RE.match(folder.name).group(2)}
        if not any(r["folder"].resolve() == folder.resolve() for r in runs):
            runs.append(run)
    else:
        if not runs:
            print("No benchmark runs found in %s" % reports)
            return 1
        run = runs[-1]
    analyse(run, runs, a)
    return 0 if HAVE_OPENPYXL else 3


if __name__ == "__main__":
    sys.exit(main())
