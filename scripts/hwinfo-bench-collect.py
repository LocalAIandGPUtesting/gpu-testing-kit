"""hwinfo-bench-collect.py - HWiNFO64 telemetry collector for Strata benchmarks.

Self-contained (stdlib only). Merges the best of the earlier versions found
on this machine and fixes their weak spots:

  * hwinfo_reader.py (KIMI NPU test / npu-hybrid-lab)  -> shared-memory
    reader, layout verified on HWiNFO 8.60 (Global\\HWiNFO_SENS_SM2)
  * hwinfo_sample.py (npu-hybrid-lab)                  -> GPU-centric sensor
    set incl. measured clocks and performance-limit sensors
  * hwinfo_sample_ext.py (KIMI sidecar)                -> threaded sampling,
    tags, PCH/SSD/iGPU/NPU extras
  * telemetry/hwinfo.py (npu-hybrid-lab packaged)      -> mean/min/max stats
  * ram-test hwinfo_dump.py                            -> phase column + local time

New behaviour over all previous versions:
  * WAITS for HWiNFO instead of dying (--wait seconds of retries)
  * recovers from transient mapping loss instead of stopping
  * phase tagging via a file the parent writes -> one collector process can
    serve a whole benchmark, rows attributed per phase
  * per-phase aggregation (mean of key sensors) + derived stress metrics
    (peak power/temp, clocks under load, throttle hits, PCIe error delta)
  * never fails the parent: exits 0 and records degraded status in summary
  * --list mode dumps matching sensor labels for re-tuning on new machines
  * rows flushed to disk every ~30 s (a kill no longer loses the whole capture)
  * reports effective Hz (distinct HWiNFO polls / elapsed) so a slow HWiNFO
    polling period is visible instead of silently halving the resolution

Clock convention: gpu_core_clock_mhz / gpu_mem_clock_mhz here are HWiNFO's
"(measured)" sensors. Memory is the REAL clock (~1875-2000 MHz on a 3060);
undervolt_sweep.py and nvidia-smi report the EFFECTIVE data rate (~7501-8001
MHz = real x4 on GDDR6). The factor is memory-type dependent (GDDR6X differs),
so do not compare this column to the sweep's mem numbers without converting.

Usage:
    python hwinfo-bench-collect.py --out run.csv [--summary run.json]
        [--interval 1.0] [--duration 900] [--wait 60]
        [--tag-file phase.txt] [--stop-file stop.txt]
    python hwinfo-bench-collect.py --list        # discovery only
"""
import ctypes
import csv
import json
import platform
import struct
import sys
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------
# Shared-memory reader (from hwinfo_reader.py; layout reverse-engineered on
# this machine, HWiNFO 8.60-6120). Both known signatures accepted ("HWiS"
# on 8.60, "SiWH" in some reference readers). ctypes restypes are set
# explicitly: MapViewOfFile returns a 64-bit pointer.
# --------------------------------------------------------------------------
_k32 = ctypes.windll.kernel32 if platform.system() == "Windows" else None
if _k32 is not None:
    _k32.OpenFileMappingW.restype = wintypes.HANDLE
    _k32.MapViewOfFile.restype = ctypes.c_void_p
    _k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
_PRW = 0x04
_MAP_NAMES = ["Global\\HWiNFO_SENS_SM2", "Local\\HWiNFO_SENS_SM2"]
_SIGNATURES = (b"HWiS", b"SiWH")


class SharedMemoryError(RuntimeError):
    pass


def _cstr(buf: bytes, offset: int, length: int) -> str:
    raw = buf[offset:offset + length]
    nul = raw.find(b"\x00")
    if nul != -1:
        raw = raw[:nul]
    return raw.decode("cp1252", errors="replace").strip()


def _map(name: str, length: int):
    handle = _k32.OpenFileMappingW(_PRW, False, name)
    if not handle:
        raise SharedMemoryError("open failed: " + name)
    addr = _k32.MapViewOfFile(handle, _PRW, 0, 0, length)
    if not addr:
        _k32.CloseHandle(handle)
        raise SharedMemoryError("MapViewOfFile failed: " + name)
    data = bytes((ctypes.c_char * length).from_address(addr)[:length])

    def cleanup():
        _k32.UnmapViewOfFile(addr)
        _k32.CloseHandle(handle)

    return data, cleanup


def _parse_header(buf: bytes) -> dict:
    if buf[0:4] not in _SIGNATURES:
        raise SharedMemoryError(f"Unexpected signature {buf[0:4]!r}")
    version, revision = struct.unpack_from("<II", buf, 4)
    poll_time = struct.unpack_from("<q", buf, 12)[0]
    off_s, size_s, num_s, off_r, size_r, num_r = \
        struct.unpack_from("<IIIIII", buf, 20)
    if not (200 <= size_r <= 8192 and 200 <= size_s <= 4096
            and 0 <= num_r <= 500_000 and 0 <= num_s <= 50_000
            and off_r >= 44 and off_s >= 44):
        raise SharedMemoryError("Header offsets implausible")
    return {"version": version, "revision": revision,
            "poll_time": poll_time, "offset_sensors": off_s,
            "size_sensor": size_s, "num_sensors": num_s,
            "offset_readings": off_r, "size_reading": size_r,
            "num_readings": num_r}


def _read_full():
    last = None
    for name in _MAP_NAMES:
        try:
            head, cleanup = _map(name, 64)
        except SharedMemoryError as exc:
            last = exc
            continue
        try:
            header = _parse_header(head)
        finally:
            cleanup()
        needed = max(
            header["offset_readings"]
            + header["num_readings"] * header["size_reading"],
            header["offset_sensors"]
            + header["num_sensors"] * header["size_sensor"], 64)
        buf, cleanup = _map(name, needed)
        try:
            return header, buf
        finally:
            cleanup()
    raise SharedMemoryError(
        "HWiNFO shared memory not reachable. Start HWiNFO with Shared "
        "Memory Support (SensorsSM=1 in the INI) and the Sensors window.") \
        from last


def read_sensors() -> dict:
    if platform.system() != "Windows":
        return {"ok": False, "error": "Windows only", "readings": []}
    try:
        header, buf = _read_full()
    except SharedMemoryError as exc:
        return {"ok": False, "error": str(exc), "readings": []}
    off_s, size_s = header["offset_sensors"], header["size_sensor"]
    groups = {}
    for i in range(header["num_sensors"]):
        groups[i] = _cstr(buf, off_s + i * size_s + 8, 128)
    off_r, size_r = header["offset_readings"], header["size_reading"]
    readings = []
    for i in range(header["num_readings"]):
        base = off_r + i * size_r
        treading, group_index, _rid = struct.unpack_from("<III", buf, base)
        label = _cstr(buf, base + 12, 128)
        unit = _cstr(buf, base + 268, 16)
        value, vmin, vmax, vavg = struct.unpack_from(
            "<dddd", buf, base + 284)
        readings.append({"sensor": groups.get(group_index, ""),
                         "label": label, "type": treading,
                         "value": value, "unit": unit})
    return {"ok": True, "poll_time_epoch": header["poll_time"],
            "num_readings": len(readings), "readings": readings}


# --------------------------------------------------------------------------
# Sensor whitelist: (csv column, needle in "label sensor" lowercased,
# exact-label match, preferred sensor/group needle).
# GPU columns from hwinfo_sample.py (verified on this machine); the rest
# from hwinfo_sample_ext.py / telemetry. Pass 2 drops the group needle so
# the collector also works if HWiNFO names the groups differently.
# --------------------------------------------------------------------------
WANTED = [
    ("gpu_temp_c",            "gpu temperature", False, "dgpu"),
    ("gpu_hotspot_c",         "gpu hot spot temperature", False, "dgpu"),
    ("gpu_power_w",           "gpu power", False, "dgpu"),
    ("gpu_core_clock_mhz",    "gpu clock (measured)", False, "dgpu"),
    ("gpu_mem_clock_mhz",     "gpu memory clock (measured)", False, "dgpu"),
    ("gpu_core_load_pct",     "gpu core load", False, "dgpu"),
    ("gpu_mem_ctrl_load_pct", "gpu memory controller load", False, "dgpu"),
    ("gpu_mem_usage_pct",     "gpu memory usage", False, "dgpu"),
    ("perf_limit_power",      "performance limit - power", False, "dgpu"),
    ("perf_limit_thermal",    "performance limit - thermal", False, "dgpu"),
    ("pcie_correctable",      "correctable error count", False, "dgpu"),
    ("pcie_nonfatal",         "non-fatal error count", False, "dgpu"),
    ("pcie_fatal",            "fatal error count", True, "dgpu"),
    ("pcie_recovery",         "recovery count", False, "dgpu"),
    ("cpu_pkg_power_w",       "cpu package power", False, None),
    ("cpu_pkg_temp_c",        "cpu package", True, None),
    ("cpu_avg_eff_clock_mhz", "average effective clock", False, None),
    ("cpu_total_usage_pct",   "total cpu usage", False, None),
    ("dram_power_w",          "total power", False, "dimm"),   # summed
    ("ram_used_mb",           "physical memory used", False, None),
    ("pch_temp_c",            "pch temperature", True, None),
    ("ssd_temp_c",            "drive temperature", False, None),
    ("igpu_temp_c",           "gpu core temperature", False, "igpu"),
    ("igpu_usage_pct",        "d3d usage", False, "igpu"),
    ("npu_engine_usage_pct",  "d3d usage", False, "npu"),   # 8.70 label: "NPU D3D Usage"
    ("npu_clock_mhz",         "npu clock", False, "npu"),
]
COLS = [c for c, _, _, _ in WANTED]
KEY_COLS = ["gpu_power_w", "gpu_temp_c", "gpu_core_clock_mhz",
            "gpu_mem_clock_mhz", "gpu_core_load_pct", "cpu_pkg_power_w",
            "perf_limit_power",
            # memory picture: VRAM usage, memory-controller load, RAM, DIMM power
            "gpu_mem_usage_pct", "gpu_mem_ctrl_load_pct",
            "ram_used_mb", "dram_power_w"]


def resolve(readings):
    """Map columns to sensor keys. Two passes: group-needle constrained
    first, then unconstrained fallback. dram_power_w collects ALL matches
    (both DIMM sticks) and is summed per sample."""
    picks, dram_keys = {}, []
    for constrained in (True, False):
        for col, needle, exact, sensor_needle in WANTED:
            if col in picks or col == "dram_power_w":
                continue
            for r in readings:
                hay = (r["label"] + " " + r["sensor"]).lower()
                hit = (r["label"].strip().lower() == needle) if exact \
                    else (needle in hay)
                if not hit:
                    continue
                if constrained and (sensor_needle is None
                                    or sensor_needle not in r["sensor"].lower()):
                    continue
                picks[col] = r["sensor"] + "|" + r["label"]
                break
    for col, needle, exact, sensor_needle in WANTED:
        if col != "dram_power_w":
            continue
        for r in readings:
            hay = (r["label"] + " " + r["sensor"]).lower()
            hit = (needle in hay) if not exact \
                else (r["label"].strip().lower() == needle)
            if hit and (sensor_needle is None
                        or sensor_needle in r["sensor"].lower()):
                dram_keys.append(r["sensor"] + "|" + r["label"])
    return picks, dram_keys


def _stats(vals):
    if not vals:
        return None
    return {"mean": round(sum(vals) / len(vals), 2),
            "min": round(min(vals), 2),
            "max": round(max(vals), 2), "n": len(vals)}


def summarize(rows, picks, dram_keys, started, interval):
    summary = {"rows": len(rows),
               "duration_s": round(time.time() - started, 1),
               "interval": interval,
               "sensor_map": picks,
               "dram_sticks": len(dram_keys)}
    cols = {}
    for col in COLS:
        vals = [r[col] for r in rows if isinstance(r.get(col), float)]
        st = _stats(vals)
        if st:
            cols[col] = st
    summary["columns"] = cols

    def series(col, cond=None):
        out = []
        for r in rows:
            v = r.get(col)
            if not isinstance(v, float):
                continue
            if cond and not cond(r, v):
                continue
            out.append(v)
        return out

    derived = {}
    pw = series("gpu_power_w")
    if pw:
        derived["gpu_power_peak_w"] = round(max(pw), 1)
    for name, col in (("gpu_temp_peak_c", "gpu_temp_c"),
                      ("gpu_hotspot_peak_c", "gpu_hotspot_c"),
                      ("gpu_mem_usage_peak_pct", "gpu_mem_usage_pct"),
                      ("gpu_mem_ctrl_load_peak_pct", "gpu_mem_ctrl_load_pct"),
                      ("ram_used_peak_mb", "ram_used_mb"),
                      ("cpu_pkg_power_peak_w", "cpu_pkg_power_w")):
        s = series(col)
        if s:
            derived[name] = round(max(s), 1)
    for name, load, clk in (("gpu_core_clock_min_load_mhz", "gpu_core_load_pct",
                             "gpu_core_clock_mhz"),
                            ("gpu_mem_clock_min_load_mhz", "gpu_mem_ctrl_load_pct",
                             "gpu_mem_clock_mhz")):
        s = [r[clk] for r in rows
             if isinstance(r.get(clk), float)
             and isinstance(r.get(load), float) and r[load] > 50]
        if s:
            derived[name] = round(min(s), 1)
    n = len(rows) or 1
    for name, col in (("perf_limit_power_hit_pct", "perf_limit_power"),
                      ("perf_limit_thermal_hit_pct", "perf_limit_thermal")):
        hits = sum(1 for r in rows if isinstance(r.get(col), float) and r[col] > 0)
        derived[name] = round(100.0 * hits / n, 1)
    for name, col in (("pcie_correctable_delta", "pcie_correctable"),
                      ("pcie_fatal_delta", "pcie_fatal"),
                      ("pcie_recovery_delta", "pcie_recovery")):
        s = series(col)
        if len(s) >= 2:
            derived[name] = round(s[-1] - s[0], 1)
    summary["derived"] = derived

    by_tag = {}
    for tag in sorted({r.get("tag") or "" for r in rows}):
        sub = [r for r in rows if (r.get("tag") or "") == tag]
        means = {}
        for col in KEY_COLS:
            vals = [r[col] for r in sub if isinstance(r.get(col), float)]
            if vals:
                means[col] = round(sum(vals) / len(vals), 2)
        entry = {"samples": len(sub), "mean": means}
        if tag:
            by_tag[tag] = entry
        else:
            by_tag["(pre-phase)"] = entry
    summary["by_tag"] = by_tag
    return summary


def collect(out: Path, summary_path, interval, duration, wait,
            tag_file, stop_file):
    started = time.time()
    deadline = started + duration

    # 1) wait for HWiNFO to publish
    res = None
    wait_until = time.time() + wait
    while time.time() < wait_until:
        res = read_sensors()
        if res["ok"]:
            break
        time.sleep(2.0)
    if not (res and res["ok"]):
        summary = {"ok": False, "rows": 0, "degraded": True,
                   "reason": "HWiNFO shared memory not published within "
                             f"{wait}s: {res['error'] if res else 'n/a'}"}
        if summary_path:
            Path(summary_path).write_text(json.dumps(summary, indent=1))
        print("status=unreachable rows=0 (benchmark continues)")
        return 0

    picks, dram_keys = resolve(res["readings"])
    mapped = len(picks) + (1 if dram_keys else 0)
    print(f"status=sampling columns={mapped}/{len(COLS)} "
          f"interval={interval}s")

    # 2) sample until stop-file / duration.
    # Rows are appended to the CSV as they are taken and flushed every ~30 s,
    # so a kill / crash still leaves the data collected so far (the old version
    # held everything in memory and wrote only at the end).
    if interval <= 0:
        interval = 1.0
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    tag = ""
    lost_since = None
    stale_poll = 0
    last_poll = None
    unique_polls = set()
    fh = open(out, "w", newline="", encoding="utf-8")
    w = csv.writer(fh)
    w.writerow(["epoch_ms", "local_time", "tag"] + COLS)
    last_flush = time.time()
    try:
        while True:
            if stop_file and Path(stop_file).exists():
                break
            if time.time() >= deadline:
                break
            if tag_file:
                try:
                    t = Path(tag_file).read_text().strip()
                    if t and t != tag:
                        tag = t
                except OSError:
                    pass

            r = read_sensors()
            if not r["ok"]:
                # transient-loss recovery: retry for up to 30 s before giving up
                lost_since = lost_since or time.time()
                if time.time() - lost_since > 30:
                    print("status=lost (mapping gone >30s)")
                    break
                time.sleep(2.0)
                continue
            lost_since = None
            poll = r["poll_time_epoch"]
            stale_poll = stale_poll + 1 if poll == last_poll else 0
            last_poll = poll
            unique_polls.add(poll)

            vals = {}
            for rd in r["readings"]:
                vals.setdefault((rd["sensor"] + "|" + rd["label"]), rd["value"])
            row = {"epoch_ms": int(time.time() * 1000),
                   "local_time": datetime.now().strftime("%H:%M:%S.%f")[:-3],
                   "tag": tag}
            for col in COLS:
                if col == "dram_power_w":
                    row[col] = round(sum(vals.get(k) or 0.0 for k in dram_keys), 3)
                else:
                    v = vals.get(picks.get(col))
                    row[col] = round(float(v), 3) if v is not None else ""
            rows.append(row)
            w.writerow([row["epoch_ms"], row["local_time"], row["tag"]]
                       + [row[c] for c in COLS])
            if time.time() - last_flush >= 30:
                fh.flush()
                last_flush = time.time()
            time.sleep(interval)
    finally:
        fh.flush()
        fh.close()

    # 3) summary. Effective Hz = distinct HWiNFO poll timestamps / elapsed time.
    # If HWiNFO's own sensor polling period is slower than --interval (its
    # default is 2000 ms), consecutive samples repeat the same poll and the
    # real resolution is lower than requested -- report it instead of hiding it.
    elapsed = max(time.time() - started, 1e-9)
    effective_hz = len(unique_polls) / elapsed
    requested_hz = 1.0 / interval
    low_res = effective_hz < 0.8 * requested_hz
    summary = {"ok": True, "rows": len(rows),
               "degraded": stale_poll > 5 or low_res,
               "effective_hz": round(effective_hz, 3),
               "requested_hz": round(requested_hz, 3),
               "unique_polls": len(unique_polls),
               "sensor_map": picks, "dram_sticks": len(dram_keys)}
    if low_res:
        summary["resolution_note"] = (
            "effective %.2f Hz < requested %.2f Hz: lower HWiNFO's sensor "
            "polling period (Settings -> polling) to <= %d ms for full "
            "resolution." % (effective_hz, requested_hz, int(interval * 1000)))
    full = summarize(rows, picks, dram_keys, started, interval)
    summary.update({k: full[k] for k in ("duration_s", "interval",
                                         "columns", "derived", "by_tag")})
    if summary_path:
        Path(summary_path).write_text(json.dumps(summary, indent=1))
    print(f"status=done rows={len(rows)} effective_hz={effective_hz:.2f} -> {out}")
    if summary_path:
        print(f"summary -> {summary_path}")
    return 0


def main(argv):
    if "--list" in argv:
        res = read_sensors()
        if not res["ok"]:
            print("NOT REACHABLE:", res["error"])
            return 1
        for r in res["readings"]:
            hay = (r["label"] + " " + r["sensor"]).lower()
            if any(n in hay for _, n, _, _ in WANTED):
                print(f"{r['sensor']!s:45} | {r['label']!s:40} "
                      f"| {r['value']} {r['unit']}")
        return 0

    def arg(name, default=None):
        return argv[argv.index(name) + 1] if name in argv else default

    out = Path(arg("--out", "hwinfo_run.csv"))
    summary_path = arg("--summary")
    interval = float(arg("--interval", "1.0"))
    duration = float(arg("--duration", "900"))
    wait = float(arg("--wait", "60"))
    tag_file = arg("--tag-file")
    stop_file = arg("--stop-file")
    return collect(out, summary_path, interval, duration, wait,
                   tag_file, stop_file)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))