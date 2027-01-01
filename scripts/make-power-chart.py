# make-power-chart.py - SVG time-series chart (power / temp / clocks) from an hw_*.csv.
# Usage: python make-power-chart.py telemetry\hw_<stamp>.csv out.html ["optional title"]
import csv
import sys


def f(row, key):
    try:
        return float(row[key])
    except (ValueError, TypeError, KeyError):
        return None


def polyline(xs, ys, x0, w, y0, h, ymin, ymax, color):
    pts = []
    for x, y in zip(xs, ys):
        if y is None:
            continue
        px = x0 + (x - xs[0]) / max(xs[-1] - xs[0], 1) * w
        py = y0 + h - (max(min(y, ymax), ymin) - ymin) / max(ymax - ymin, 1e-9) * h
        pts.append("%.1f,%.1f" % (px, py))
    return '<polyline fill="none" stroke="%s" stroke-width="1.5" points="%s"/>' % (color, " ".join(pts))


def panel(title, xs, series, y0, h, color_map, unit):
    vals = [v for s in series for v in s[1] if v is not None]
    ymin, ymax = (min(vals), max(vals)) if vals else (0, 1)
    pad = (ymax - ymin) * 0.1 or 1
    ymin -= pad
    ymax += pad
    w = 1060
    svg = ['<text x="10" y="%d" font-size="14" font-weight="bold" fill="#ddd">%s</text>' % (y0 - 6, title)]
    for label, ys in series:
        svg.append(polyline(xs, ys, 60, w, y0, h, ymin, ymax, color_map[label]))
    svg.append('<text x="14" y="%d" font-size="11" fill="#888">%.1f %s</text>' % (y0 + 12, ymax, unit))
    svg.append('<text x="14" y="%d" font-size="11" fill="#888">%.1f %s</text>' % (y0 + h, ymin, unit))
    return "\n".join(svg), (ymin, ymax)


def main():
    src, out = sys.argv[1], sys.argv[2]
    title = sys.argv[3] if len(sys.argv) > 3 else "GPU power / temperature / clock pattern"
    rows = list(csv.DictReader(open(src, encoding="utf-8")))
    t0 = f(rows[0], "epoch_ms")
    xs = [(f(r, "epoch_ms") - t0) / 1000.0 for r in rows]

    def series(keys):
        return [(k, [f(r, k) for r in rows]) for k in keys]

    parts = []
    svg, _ = panel("GPU power (W)", xs, series(["gpu_power_w"]), 40, 160,
                   {"gpu_power_w": "#4fc3f7"}, "W")
    parts.append(svg)
    svg, _ = panel("GPU temperature (C)", xs, series(["gpu_temp_c", "gpu_hotspot_c"]), 250, 140,
                   {"gpu_temp_c": "#81c784", "gpu_hotspot_c": "#ff8a65"}, "C")
    parts.append(svg)
    svg, _ = panel("Core / memory clock (MHz)", xs, series(["gpu_core_clock_mhz", "gpu_mem_clock_mhz"]), 440, 140,
                   {"gpu_core_clock_mhz": "#ba68c8", "gpu_mem_clock_mhz": "#ffd54f"}, "MHz")
    parts.append(svg)

    html = """<!doctype html><html><head><meta charset="utf-8"><title>GPU power pattern</title>
<style>body{background:#1e1e2e;color:#ddd;font-family:Segoe UI,Arial;margin:16px}
.legend{margin:8px 0;font-size:13px}.legend span{margin-right:18px}
.dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px}</style></head><body>
<h2>""" + title + """</h2>
<div class="legend">
<span><i class="dot" style="background:#4fc3f7"></i>GPU power</span>
<span><i class="dot" style="background:#81c784"></i>GPU temp</span>
<span><i class="dot" style="background:#ff8a65"></i>Hotspot</span>
<span><i class="dot" style="background:#ba68c8"></i>Core clock</span>
<span><i class="dot" style="background:#ffd54f"></i>Mem clock</span>
</div>
<svg width="1160" height="620" xmlns="http://www.w3.org/2000/svg">
<rect width="1160" height="620" fill="#161622"/>
""" + "\n".join(parts) + """
<text x="60" y="610" font-size="11" fill="#888">elapsed seconds (0 = capture start)</text>
</svg></body></html>"""
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(html)
    print("wrote", out, "(%d samples)" % len(rows))


if __name__ == "__main__":
    main()
