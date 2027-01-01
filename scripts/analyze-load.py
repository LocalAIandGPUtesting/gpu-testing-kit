# analyze-load.py - power/temp/clock stats for an hw_*.csv, split by GPU
# working time using load thresholds (not the lagging tag column).
# Usage: python analyze-load.py telemetry\hw_<stamp>.csv [--load 80]
import csv
import sys


def f(row, key):
    try:
        return float(row[key])
    except (ValueError, TypeError, KeyError):
        return None


def stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return {"n": len(vals), "mean": sum(vals) / len(vals),
            "min": min(vals), "max": max(vals)}


def main():
    src = sys.argv[1]
    load_thr = 80.0
    if "--load" in sys.argv:
        load_thr = float(sys.argv[sys.argv.index("--load") + 1])

    rows = list(csv.DictReader(open(src, encoding="utf-8")))
    if not rows:
        print("no rows in %s" % src)
        return
    t0 = f(rows[0], "epoch_ms") or 0.0
    xs = [((f(r, "epoch_ms") or t0) - t0) / 1000.0 for r in rows]

    def col(key):
        return [f(r, key) for r in rows]

    load = col("gpu_core_load_pct")
    power = col("gpu_power_w")
    hot = [(l is not None and l >= load_thr) for l in load]

    working = [p for p, h in zip(power, hot) if h]
    idle = [p for p, h in zip(power, hot) if not h]

    print("samples: %d over %.0f s" % (len(rows), xs[-1] - xs[0]))
    print("working samples (load >= %.0f%%): %d (%.0f s)"
          % (load_thr, len(working), sum(1 for h in hot if h)))
    for label, vals in (("WORKING", working), ("idle/other", idle)):
        s = stats(vals)
        if s:
            print("%-12s power: mean %.1f W | max %.1f W | min %.1f W  (n=%d)"
                  % (label, s["mean"], s["max"], s["min"], s["n"]))

    flags = col("perf_limit_power")
    n_flag = sum(1 for x in flags if x and x > 0)
    n_work_flag = sum(1 for x, h in zip(flags, hot) if x and x > 0 and h)
    print("power-limit flags: %d/%d samples overall, %d during working time"
          % (n_flag, len(rows), n_work_flag))
    for key in ("gpu_temp_c", "gpu_hotspot_c", "gpu_core_clock_mhz", "gpu_mem_clock_mhz"):
        s = stats([v for v, h in zip(col(key), hot) if h])
        if s:
            print("%-22s during work: mean %.1f | max %.1f" % (key, s["mean"], s["max"]))

    # 10-second buckets of power during working time, to show the pattern
    print("\npower during working time, 10 s buckets (mean W):")
    bucket = {}
    for x, p, h in zip(xs, power, hot):
        if h and p is not None:
            bucket.setdefault(int(x // 10), []).append(p)
    for b in sorted(bucket):
        vals = bucket[b]
        bar = "#" * int(sum(vals) / len(vals) / 4)
        print("  %3ds-%3ds  mean %6.1f  max %6.1f  %s"
              % (b * 10, b * 10 + 10, sum(vals) / len(vals), max(vals), bar))


if __name__ == "__main__":
    main()
