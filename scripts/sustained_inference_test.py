"""sustained_inference_test.py - idle vs sustained-inference telemetry.

Samples CPU/RAM/GPU and Strata's tokens/s about once per second through an
idle baseline and a long active-inference phase, then writes a raw CSV, a
comparison + performance-limits report, and an SVG time-series chart.
Read-only: no hardware settings are changed; Strata is only queried.

Usage:
    python sustained_inference_test.py                 # 30 s idle + 180 s active
    python sustained_inference_test.py --duration 300
    python sustained_inference_test.py --strata        # auto tokens/s
    python sustained_inference_test.py --tokens 112 --noninteractive
    python sustained_inference_test.py --quick         # smoke test

Outputs (default --outdir C:\\LocalAI\\Reports):
    sustained_run_<stamp>.csv          every sample, timestamped
    sustained_run_<stamp>_report.txt   idle-vs-active + limits analysis
    sustained_run_<stamp>_chart.svg    tokens/s, GPU util, CPU util over time
"""

import argparse
import csv
import glob
import json
import os
import statistics
import sys
import time
import urllib.request
from datetime import datetime

import hwlib

COLUMNS = [
    "timestamp", "phase", "gpu_index",
    "gpu_util_pct", "mem_ctrl_util_pct",
    "power_draw_w", "gpu_temp_c",
    "clock_sm_mhz", "clock_mem_mhz",
    "vram_used_mib", "vram_total_mib",
    "cpu_pct", "cpu_clock_mhz",
    "ram_used_gb", "ram_avail_gb", "ram_total_gb",
    "tokens_per_s",
]

METRICS = [
    ("gpu_util_pct", "%"), ("mem_ctrl_util_pct", "%"),
    ("power_draw_w", "W"), ("gpu_temp_c", "C"),
    ("clock_sm_mhz", "MHz"), ("clock_mem_mhz", "MHz"),
    ("vram_used_mib", "MiB"), ("vram_total_mib", "MiB"),
    ("cpu_pct", "%"), ("cpu_clock_mhz", "MHz"),
    ("ram_used_gb", "GB"), ("ram_avail_gb", "GB"), ("ram_total_gb", "GB"),
]

# Metrics correlated against tokens/s (Requirement: Section 3).
CORRELATED = [
    ("gpu_util_pct", "%"), ("mem_ctrl_util_pct", "%"),
    ("power_draw_w", "W"), ("cpu_pct", "%"), ("ram_avail_gb", "GB"),
]


def precise_timestamp():
    """Millisecond-resolution timestamp for every measurement."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


# --- Strata integration (read-only) ---------------------------------------

def _find_strata():
    """Locate the running Strata server: (api_url, api_key, cli_path)."""
    local = os.environ.get("LOCALAPPDATA", "")
    url = port = None
    runtime = os.path.join(local, "Strata", "runtime")
    ready = sorted(glob.glob(os.path.join(runtime, "*.ready.json")),
                   key=os.path.getmtime)
    if ready:
        try:
            with open(ready[-1], encoding="utf-8") as f:
                data = json.load(f)
            url, port = data.get("api_url"), data.get("bound_port")
        except (OSError, ValueError):
            pass

    key = None
    inst_dir = os.path.join(os.environ.get("USERPROFILE", ""),
                            ".strata", "data", "native-instances")
    instances = sorted(glob.glob(os.path.join(inst_dir, "*.json")),
                       key=os.path.getmtime, reverse=True)
    for path in instances:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if port and data.get("port") == port and data.get("api_key"):
            key = data["api_key"]
            break
        if key is None and data.get("api_key"):
            key = data["api_key"]

    cli = os.path.join(local, "Programs", "Strata", "control", "strata.py")
    return url, key, cli if os.path.exists(cli) else None


def strata_status():
    """One status snapshot dict, or None if unavailable."""
    url, key, cli = _find_strata()
    if not (url and key and cli):
        return None
    env = os.environ.copy()
    env["STRATA_API_KEY"] = key
    raw = hwlib._run([sys.executable, cli, "status", "--url", url,
                      "--json", "--quiet", "--timeout", "3"],
                     timeout=10, env=env)
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data.get("snapshot") if data.get("ok") else None


def _strata_rate(snapshot, since_epoch):
    """tokens/s from a CLI snapshot: live rate, else newest finished request."""
    rate = (snapshot.get("rates") or {}).get("answer_tok_s")
    if rate:
        return float(rate)
    for req in snapshot.get("recent") or []:
        if req.get("time", 0) >= since_epoch and req.get("decode_ms"):
            return req["output_tokens"] / (req["decode_ms"] / 1000.0)
    return None


def _strata_http_json(path, url, key, timeout=3.0):
    """Authenticated GET against the Strata server; dict or raise."""
    req = urllib.request.Request(url.rstrip("/") + path,
                                 headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _metrics_rate(data, since_epoch):
    """(rate, source) from a /metrics payload; (None, None) if nothing fits.

    Priority order, all measured server counters (never estimated):
      1. live.tok_s          - current request's live decode rate
      2. live.tok_s_mean     - smoothed rate for the current request
      3. hardware.tok_s / hardware.tok_s_mean
      4. newest finished request within `since_epoch`: output_tokens / decode_ms
    """
    live = data.get("live") or {}
    for key, source in (("tok_s", "live"), ("tok_s_mean", "live-smoothed")):
        rate = live.get(key)
        if rate:
            return float(rate), source
    hw = data.get("hardware") or {}
    for key in ("tok_s", "tok_s_mean"):
        rate = hw.get(key)
        if rate:
            return float(rate), "hardware"
    for req in data.get("requests") or []:
        if req.get("time", 0) >= since_epoch and req.get("decode_ms"):
            return (req["output_tokens"] / (req["decode_ms"] / 1000.0),
                    "request-counters")
    return None, None


class StrataRate:
    """Callable returning the current Strata tokens/s, refreshed per sample.

    Primary path: direct authenticated GET /metrics (~15 ms), so every
    telemetry row gets a same-second rate. Fallback: the CLI `status`
    snapshot (slower) when /metrics cannot be reached.
    """

    def __init__(self, since_epoch):
        self.url, self.key, self.cli = _find_strata()
        self.since = since_epoch
        self.direct_ok = bool(self.url and self.key)
        self.sources = {}   # source name -> samples it produced

    def __call__(self):
        rate = source = None
        if self.direct_ok:
            try:
                data = _strata_http_json("/metrics", self.url, self.key)
                rate, source = _metrics_rate(data, self.since)
            except (OSError, ValueError):
                self.direct_ok = False
        if source is None:
            snapshot = strata_status()
            if snapshot:
                rate = _strata_rate(snapshot, self.since)
                source = "cli-snapshot" if rate else None
        if source:
            self.sources[source] = self.sources.get(source, 0) + 1
        return rate


def take_sample(phase, tokens, unavailable):
    """One snapshot; records fields that came back unavailable."""
    cpu = hwlib.cpu_percent()
    cpu_clock = hwlib.cpu_clock_mhz()
    ram_used, ram_total = hwlib.ram_stats()
    ram_avail = hwlib.ram_available_gb()
    base = {"timestamp": precise_timestamp(), "phase": phase,
            "cpu_pct": cpu, "cpu_clock_mhz": cpu_clock,
            "ram_used_gb": ram_used, "ram_avail_gb": ram_avail,
            "ram_total_gb": ram_total, "tokens_per_s": tokens}
    if cpu is None:
        unavailable.add("cpu_pct")
    if cpu_clock is None:
        unavailable.add("cpu_clock_mhz")
    if ram_avail is None:
        unavailable.add("ram_avail_gb")
    gpus = hwlib.gpu_samples()
    if not gpus:
        unavailable.add("all gpu fields (nvidia-smi)")
        return [{**base, "gpu_index": ""}]
    rows = []
    for gpu in gpus:
        row = dict(base)
        row["gpu_index"] = gpu["gpu_index"]
        for key in ("gpu_util_pct", "mem_ctrl_util_pct", "power_draw_w",
                    "gpu_temp_c", "clock_mem_mhz",
                    "vram_used_mib", "vram_total_mib"):
            row[key] = gpu[key]
        # hwlib names the SM clock 'clock_gpu_mhz'; rename for this CSV.
        row["clock_sm_mhz"] = gpu["clock_gpu_mhz"]
        rows.append(row)
        for key in ("gpu_util_pct", "mem_ctrl_util_pct", "power_draw_w",
                    "gpu_temp_c", "clock_sm_mhz", "clock_mem_mhz",
                    "vram_used_mib", "vram_total_mib"):
            if row[key] is None:
                unavailable.add(key)
    return rows


def run_phase(seconds, phase, rows, unavailable, tokens=None):
    """Sample for `seconds` of wall-clock time, ~1 s/sample.

    `tokens` may be a float, None, or a callable returning float/None.
    """
    print(f"Phase '{phase}': sampling for {seconds} s (~1 s/sample)")
    deadline = time.monotonic() + seconds
    n = 0
    while True:
        n += 1
        rate = tokens() if callable(tokens) else tokens
        rows.extend(take_sample(phase, rate, unavailable))
        last = rows[-1]
        rate_txt = f" tok={rate:.1f}/s" if isinstance(rate, float) else ""
        print(f"  [{n:>3}] gpu={last.get('gpu_util_pct')}% "
              f"clk={last.get('clock_sm_mhz')}MHz pwr={last.get('power_draw_w')}W "
              f"temp={last.get('gpu_temp_c')}C vram={last.get('vram_used_mib')}MiB"
              f"{rate_txt}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(1.0, remaining))


def stats(rows, phase, column):
    """(count, avg, peak) for numeric values in one phase."""
    vals = [r[column] for r in rows
            if r["phase"] == phase and isinstance(r.get(column), float)]
    if not vals:
        return 0, None, None
    return len(vals), sum(vals) / len(vals), max(vals)


def clock_trend(rows):
    """Compare idle vs active SM/memory clocks -> (delta, verdict)."""
    _, idle, _ = stats(rows, "idle", "clock_sm_mhz")
    _, active, _ = stats(rows, "active", "clock_sm_mhz")
    if idle is None or active is None:
        return None, "clock data unavailable"
    delta = active - idle
    if delta > max(0.05 * idle, 30.0):
        verdict = f"ROSE by {delta:.0f} MHz on average"
    elif delta < -max(0.05 * idle, 30.0):
        verdict = f"DROPPED by {-delta:.0f} MHz on average"
    else:
        verdict = f"stable ({delta:+.0f} MHz)"
    return delta, verdict


def fmt(value, unit):
    return "n/a" if value is None else f"{value:.2f} {unit}"


def pearson(xs, ys):
    """Pearson r for equal-length pairs; None if not computable."""
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / (sxx * syy) ** 0.5


def r_word(r):
    a = abs(r)
    if a < 0.2:
        strength = "negligible"
    elif a < 0.4:
        strength = "weak"
    elif a < 0.6:
        strength = "moderate"
    elif a < 0.8:
        strength = "strong"
    else:
        strength = "very strong"
    return f"{strength} {'positive' if r > 0 else 'negative'}"


SOURCE_LABELS = {
    "live": "live decode counter (measured)",
    "live-smoothed": "smoothed live counter (measured)",
    "hardware": "server hardware sampler (measured)",
    "request-counters": "request token count / decode time (derived)",
    "cli-snapshot": "status snapshot (measured)",
}


def group_avg(rows, column):
    """Average of `column` over rows where it is a float; None if empty."""
    vals = [r[column] for r in rows if isinstance(r.get(column), float)]
    return sum(vals) / len(vals) if vals else None


def build_analysis(rows, poller=None):
    """tokens/s statistics, correlations, fastest-vs-slowest comparison.

    Returns (report lines, tokens_present)."""
    lines = ["Performance-limits analysis", "=" * 60]
    tok_rows = [r for r in rows if isinstance(r.get("tokens_per_s"), float)]
    vals = [r["tokens_per_s"] for r in tok_rows]

    if poller and poller.sources:
        parts = [f"{SOURCE_LABELS.get(k, k)}: {v} samples"
                 for k, v in sorted(poller.sources.items())]
        lines.append("Rate source: " + "; ".join(parts))

    if not vals:
        lines.append("No tokens/s samples were recorded - analysis skipped.")
        lines.append("=" * 60)
        return lines, False

    # --- tokens/s distribution -------------------------------------------
    mean = sum(vals) / len(vals)
    sd = statistics.stdev(vals) if len(vals) >= 2 else None
    sd_txt = f"{sd:.1f}" if sd is not None else "n/a (needs >= 2 samples)"
    lines.append(f"tokens/s: {len(vals)} samples, avg {mean:.1f}, "
                 f"min {min(vals):.1f}, max {max(vals):.1f}, "
                 f"stdev {sd_txt}")

    # --- correlations vs hardware ----------------------------------------
    lines.append("-" * 60)
    lines.append("Correlation of tokens/s with hardware (paired samples):")
    best = None
    for column, unit in CORRELATED:
        pairs = [(r["tokens_per_s"], r[column]) for r in tok_rows
                 if isinstance(r.get(column), float)]
        r_val = pearson([p[0] for p in pairs], [p[1] for p in pairs])
        if len(pairs) < 2:
            lines.append(f"  tokens/s vs {column:<18} n/a "
                         f"(fewer than 2 paired samples)")
        elif r_val is None:
            lines.append(f"  tokens/s vs {column:<18} n/a "
                         f"(no variation in one of the series)")
        else:
            lines.append(f"  tokens/s vs {column:<18} r = {r_val:+.2f} "
                         f"({r_word(r_val)}, n={len(pairs)})")
            if best is None or abs(r_val) > abs(best[1]):
                best = (column, r_val)
    lines.append("  (correlation is not causation; confirm with the group")
    lines.append("   comparison below before naming a limiter)")

    # --- fastest vs slowest 20% of generation samples --------------------
    lines.append("-" * 60)
    ordered = sorted(tok_rows, key=lambda r: r["tokens_per_s"])
    k = max(1, round(0.2 * len(ordered)))
    slow, fast = ordered[:k], ordered[-k:]
    slow_tok = [r["tokens_per_s"] for r in slow]
    fast_tok = [r["tokens_per_s"] for r in fast]
    lines.append(f"Fastest 20% vs slowest 20% of generation samples "
                 f"({k} of {len(ordered)} each):")
    lines.append(f"  slowest avg {sum(slow_tok) / k:.1f} tok/s, "
                 f"fastest avg {sum(fast_tok) / k:.1f} tok/s")
    lines.append(f"  {'metric':<20} {'slowest avg':>12} "
                 f"{'fastest avg':>12} {'diff':>10}")
    notable = []
    for column, unit in CORRELATED:
        s_avg, f_avg = group_avg(slow, column), group_avg(fast, column)
        if s_avg is None or f_avg is None:
            lines.append(f"  {column:<20} {'n/a':>12} {'n/a':>12} {'n/a':>10}")
            continue
        diff = f_avg - s_avg
        denom = max(abs(s_avg), abs(f_avg), 1e-9)
        rel = abs(diff) / denom
        lines.append(f"  {column:<20} {fmt(s_avg, unit):>12} "
                     f"{fmt(f_avg, unit):>12} {diff:>+9.2f}")
        if rel > 0.15:
            notable.append((column, rel, diff))
    lines.append("-" * 60)
    if best is not None:
        column, r_val = best
        lines.append(f"Closest correlation: tokens/s vs {column} "
                     f"(r = {r_val:+.2f}).")
    if len(vals) >= 4 and sd is not None and sd > 0:
        if notable:
            parts = [f"{c} ({d:+.1f})" for c, _, d in
                     sorted(notable, key=lambda t: -t[1])]
            lines.append("Bigger hardware gaps between the fastest and "
                         "slowest samples: " + ", ".join(parts))
            lines.append("Slower generation coincides with changes in those "
                         "measurements; the largest gap is the prime suspect "
                         "for what limits inference on this system.")
        else:
            lines.append("No correlated metric shifted more than 15% between "
                         "the fastest and slowest samples - generation speed "
                         "stayed stable across the recorded hardware state, "
                         "so nothing in these measurements clearly limits it.")
    else:
        lines.append("Note: tokens/s varied too little (or too few samples "
                     "were recorded) for a firm verdict; treat the comparison "
                     "above as indicative only.")
    lines.append("=" * 60)
    return lines, True


def write_chart_svg(path, rows):
    """tokens/s, GPU util and CPU util over time, as a dependency-free SVG.

    Left axis: tokens/s (scaled to the run). Right axis: utilisation 0-100%.
    Measured values only; missing samples leave gaps in the lines."""
    W, H = 960, 460
    L, R, T, B = 70, 70, 46, 56          # margins
    pw, ph = W - L - R, H - T - B

    stamps = []
    for r in rows:
        try:
            stamps.append(datetime.strptime(r["timestamp"],
                                            "%Y-%m-%d %H:%M:%S.%f"))
        except ValueError:
            stamps.append(None)
    base = next((s for s in stamps if s), None)
    if base is None:
        return False
    t_of = [0.0 if s is None else (s - base).total_seconds() for s in stamps]
    t_max = max(t_of) or 1.0

    def series(column):
        return [(x, r[column]) for x, r in zip(t_of, rows)
                if isinstance(r.get(column), float)]

    tok = series("tokens_per_s")
    gpu = series("gpu_util_pct")
    cpu = series("cpu_pct")

    tok_max = max((v for _, v in tok), default=0.0)
    tok_scale = max(tok_max * 1.2, 1.0)

    def x_px(t):
        return L + t / t_max * pw

    def y_tok(v):
        return T + ph - v / tok_scale * ph

    def y_pct(v):
        return T + ph - v / 100.0 * ph

    def polyline(points, y_fn, color):
        if len(points) < 2:
            pts = " ".join(f"{x_px(x):.1f},{y_fn(v):.1f}" for x, v in points)
            return "" if not pts else (
                f'<g stroke="{color}" fill="none">'
                f'<circle cx="{x_px(points[0][0]):.1f}" '
                f'cy="{y_fn(points[0][1]):.1f}" r="3" '
                f'fill="{color}" stroke="none"/></g>')
        pts = " ".join(f"{x_px(x):.1f},{y_fn(v):.1f}" for x, v in points)
        return f'<polyline points="{pts}" stroke="{color}" ' \
               f'stroke-width="2" fill="none"/>'

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" '
           f'height="{H}" font-family="Consolas, monospace" '
           f'font-size="12">',
           f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
           f'<text x="{L}" y="24" fill="#222">Strata inference over time '
           f'- tokens/s vs hardware</text>']

    # Grid + utilisation axis (right, 0-100%).
    for pct in (0, 25, 50, 75, 100):
        y = y_pct(pct)
        out.append(f'<line x1="{L}" y1="{y:.1f}" x2="{W - R}" y2="{y:.1f}" '
                   f'stroke="#e0e0e0"/>')
        out.append(f'<text x="{W - R + 6}" y="{y + 4:.1f}" '
                   f'fill="#1565c0">{pct}</text>')
    # Time axis.
    step = max(30.0, (t_max / 6 + 29.0) // 30 * 30)
    t = 0.0
    while t <= t_max + 0.01:
        x = x_px(t)
        out.append(f'<line x1="{x:.1f}" y1="{T}" x2="{x:.1f}" '
                   f'y2="{T + ph}" stroke="#eeeeee"/>')
        out.append(f'<text x="{x:.1f}" y="{T + ph + 18}" fill="#555" '
                   f'text-anchor="middle">{t:.0f}s</text>')
        t += step
    # Tokens/s axis labels (left).
    for frac in (0.0, 0.5, 1.0):
        v = tok_scale * frac
        out.append(f'<text x="{L - 6}" y="{y_tok(v) + 4:.1f}" fill="#2e7d32" '
                   f'text-anchor="end">{v:.0f}</text>')
    out.append(f'<text x="{L - 6}" y="{T - 8}" fill="#2e7d32" '
               f'text-anchor="end">tok/s</text>')
    out.append(f'<text x="{W - R + 6}" y="{T - 8}" fill="#1565c0">'
               f'util %</text>')
    out.append(f'<text x="{L + pw / 2}" y="{H - 12}" fill="#555" '
               f'text-anchor="middle">seconds from run start</text>')

    # Idle/active boundary.
    boundary = next((x for x, r in zip(t_of, rows)
                     if r["phase"] == "active"), None)
    if boundary is not None:
        x = x_px(boundary)
        out.append(f'<line x1="{x:.1f}" y1="{T}" x2="{x:.1f}" y2="{T + ph}" '
                   f'stroke="#888" stroke-dasharray="5,4"/>')
        out.append(f'<text x="{x + 5:.1f}" y="{T + 14}" fill="#888">'
                   f'active inference</text>')

    out.append(polyline(gpu, y_pct, "#1565c0"))
    out.append(polyline(cpu, y_pct, "#e65100"))
    out.append(polyline(tok, y_tok, "#2e7d32"))

    # Legend.
    out.append(f'<rect x="{L + 10}" y="{T + 24}" width="16" height="3" '
               f'fill="#2e7d32"/>')
    out.append(f'<text x="{L + 32}" y="{T + 29}" fill="#333">'
               f'tokens/s (left axis, {len(tok)} samples)</text>')
    out.append(f'<rect x="{L + 10}" y="{T + 40}" width="16" height="3" '
               f'fill="#1565c0"/>')
    out.append(f'<text x="{L + 32}" y="{T + 45}" fill="#333">'
               f'GPU utilisation %</text>')
    out.append(f'<rect x="{L + 10}" y="{T + 56}" width="16" height="3" '
               f'fill="#e65100"/>')
    out.append(f'<text x="{L + 32}" y="{T + 61}" fill="#333">'
               f'CPU utilisation %</text>')
    if not tok:
        out.append(f'<text x="{L + 10}" y="{T + ph - 10}" fill="#b00020">'
                   f'No tokens/s samples were recorded.</text>')
    out.append("</svg>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    return True


def build_report(rows, unavailable, tokens, csv_path, poller=None):
    idle_n = sum(1 for r in rows if r["phase"] == "idle")
    active_n = sum(1 for r in rows if r["phase"] == "active")
    lines = ["Sustained inference report",
             f"Generated: {datetime.now():%Y-%m-%d %H:%M:%S}",
             f"Raw data: {csv_path} ({len(rows)} rows: "
             f"{idle_n} idle, {active_n} active)",
             "=" * 60,
             "Idle vs active inference"]
    for column, unit in METRICS:
        i_n, i_avg, i_pk = stats(rows, "idle", column)
        a_n, a_avg, a_pk = stats(rows, "active", column)
        lines.append(f"{column:<20} idle avg {fmt(i_avg, unit):>14} "
                     f"peak {fmt(i_pk, unit):>14} | "
                     f"active avg {fmt(a_avg, unit):>14} "
                     f"peak {fmt(a_pk, unit):>14}")
    lines.append("=" * 60)

    _, a_avg_p, a_pk_p = stats(rows, "active", "power_draw_w")
    lines.append(f"GPU power during active inference: "
                 f"avg {fmt(a_avg_p, 'W')}, peak {fmt(a_pk_p, 'W')}")
    _, verdict = clock_trend(rows)
    lines.append(f"Clock behaviour during generation: {verdict}")

    tok_vals = [r["tokens_per_s"] for r in rows
                if isinstance(r.get("tokens_per_s"), float)]
    if tok_vals:
        lines.append(f"Strata generation speed (auto-recorded): "
                     f"avg {sum(tok_vals) / len(tok_vals):.1f} tok/s, "
                     f"peak {max(tok_vals):.1f} tok/s "
                     f"over {len(tok_vals)} samples")
    elif tokens:
        lines.append(f"Strata generation speed (manual entry): "
                     f"{tokens:g} tokens/s")
    else:
        lines.append("Strata generation speed: not recorded")

    analysis, _ = build_analysis(rows, poller)
    lines.append("")
    lines.extend(analysis)

    lines.append("-" * 60)
    lines.append("Interpretation notes:")
    lines.append(" - gpu_util_pct measures the share of sampling windows in")
    lines.append("   which kernels were resident; it does NOT track tokens/s.")
    lines.append("   Low utilisation can still mean strong throughput.")
    lines.append(" - vram_used_mib is ALLOCATED memory, not actively accessed")
    lines.append("   memory; compare it with mem_ctrl_util_pct, which is the")
    lines.append("   fraction of time the memory controller was busy.")
    lines.append(" - cpu_clock_mhz is the live performance-counter readout;")
    lines.append("   ram_avail_gb is physical RAM the OS can hand back")
    lines.append("   immediately (free + standby cache).")
    if unavailable:
        lines.append(" - Unavailable/unreliable fields seen during the run: "
                     + ", ".join(sorted(unavailable)))
    else:
        lines.append(" - All telemetry fields returned data.")
    lines.append("=" * 60)
    return "\n".join(lines)


def write_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def main():
    parser = argparse.ArgumentParser(
        description="Sustained inference telemetry (idle vs active)")
    parser.add_argument("--idle", type=int, default=30,
                        help="idle baseline seconds (default 30)")
    parser.add_argument("--duration", type=int, default=180,
                        help="active inference seconds, min 120 (default 180)")
    parser.add_argument("--tokens", type=float, default=None,
                        help="tokens/s reported by Strata (skips the prompt)")
    parser.add_argument("--strata", action="store_true",
                        help="auto-record tokens/s from the Strata server")
    parser.add_argument("--noninteractive", action="store_true",
                        help="do not pause for input; assume Strata is busy")
    parser.add_argument("--quick", action="store_true",
                        help="5 s idle + 10 s active smoke test (no prompt)")
    parser.add_argument("--out", default=None,
                        help="CSV path (default sustained_run_<ts>.csv in --outdir)")
    parser.add_argument("--outdir", default=r"C:\LocalAI\Reports",
                        help="output directory for CSV, report and chart "
                             "(default C:\\LocalAI\\Reports)")
    args = parser.parse_args()

    if args.quick:
        idle_secs, active_secs = 5, 10
        args.noninteractive = True
    else:
        if args.duration < 120:
            parser.error("--duration must be >= 120 (use --quick to test)")
        idle_secs = max(args.idle, 5)
        active_secs = args.duration

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.out:
        csv_path = args.out
    else:
        os.makedirs(args.outdir, exist_ok=True)
        csv_path = os.path.join(args.outdir, f"sustained_run_{stamp}.csv")
    report_path = csv_path.rsplit(".", 1)[0] + "_report.txt"
    chart_path = csv_path.rsplit(".", 1)[0] + "_chart.svg"

    rows, unavailable = [], set()
    tokens = args.tokens
    interrupted = False

    poller = None
    if args.strata and tokens is None:
        url, key, cli = _find_strata()
        direct_ok = False
        if url and key:
            try:
                _strata_http_json("/metrics", url, key)
                direct_ok = True
            except (OSError, ValueError):
                pass
        if direct_ok or strata_status() is not None:
            # 30 s lookback so requests already in flight still count.
            poller = StrataRate(time.time() - 30)
            how = "live /metrics polling" if direct_ok else "status snapshots"
            print(f"Auto-recording tokens/s from the Strata server "
                  f"({how}).")
        else:
            print("Strata server not reachable - falling back to manual entry.")

    try:
        print(f"Idle baseline ({idle_secs} s): leave Strata idle. "
              "(Ctrl+C stops early and saves what was collected)")
        run_phase(idle_secs, "idle", rows, unavailable)

        if poller is None:
            if not args.noninteractive:
                input("Start a long generation in Strata now; press Enter once "
                      "it is running... ")
                if tokens is None:
                    raw = input("Enter tokens/s reported by Strata "
                                "(blank to skip): ").strip()
                    if raw:
                        try:
                            tokens = float(raw)
                        except ValueError:
                            print(f"Ignoring non-numeric value: {raw}")
                            tokens = None
        elif poller is not None and not args.noninteractive:
            input("Start a long generation in Strata now; press Enter once "
                  "it is running... ")

        print(f"Active inference ({active_secs} s): keep Strata generating.")
        run_phase(active_secs, "active", rows, unavailable,
                  tokens if tokens is not None else poller)
    except KeyboardInterrupt:
        interrupted = True
        print("\nStopped early (Ctrl+C) - saving collected data.")

    if tokens is not None:
        for row in rows:
            if row["phase"] == "active":
                row["tokens_per_s"] = tokens

    write_csv(csv_path, rows)
    report = build_report(rows, unavailable, tokens, csv_path, poller)
    if interrupted:
        report += (f"\nNote: run was stopped early (Ctrl+C); statistics "
                   f"cover only the {len(rows)} samples collected.")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    chart_ok = write_chart_svg(chart_path, rows)
    print()
    print(report)
    print(f"\nRaw CSV: {csv_path}\nReport:  {report_path}")
    if chart_ok:
        print(f"Chart:   {chart_path}")
    else:
        print("Chart:   not written (no usable timestamps)")
    return 0


if __name__ == "__main__":
    sys.exit(main())