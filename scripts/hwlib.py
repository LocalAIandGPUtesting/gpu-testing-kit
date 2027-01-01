"""hwlib.py - shared read-only telemetry helpers for the Hardware Lab.

Every function here only READS hardware state. Nothing in this toolkit
changes BIOS settings, GPU voltage, clocks, power limits, or drivers.
"""

import csv
import shutil
import subprocess
from datetime import datetime

# Column order used by every CSV in this project.
CSV_COLUMNS = [
    "timestamp", "gpu_index",
    "cpu_pct", "ram_used_gb", "ram_total_gb",
    "gpu_util_pct", "mem_ctrl_util_pct",
    "power_draw_w", "gpu_temp_c",
    "clock_gpu_mhz", "clock_mem_mhz",
    "vram_used_mib", "vram_total_mib",
    "tokens_per_s",
]

# nvidia-smi fields we collect (all read-only queries).
GPU_QUERY = ("utilization.gpu,utilization.memory,power.draw,"
             "temperature.gpu,clocks.sm,clocks.mem,memory.used,memory.total")

_total_ram_gb = None


def _run(cmd, timeout=30, env=None):
    """Run a command, return trimmed stdout ('' on failure)."""
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _ps(script):
    """PowerShell one-liner; returns trimmed stdout ('' if unavailable)."""
    if not shutil.which("powershell"):
        return ""
    return _run(["powershell", "-NoProfile", "-Command", script])


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_cpu_warmed = False


def _cpu_fast():
    raw = _ps("(Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor"
              " -Filter \"Name='_Total'\").PercentProcessorTime")
    return _num(raw.splitlines()[0] if raw else None)


def cpu_percent():
    """Total CPU utilisation %, or None if unavailable."""
    global _cpu_warmed
    if not _cpu_warmed:
        # First measurement: blocking Get-Counter is definitive (~1 s, once).
        _cpu_warmed = True
        raw = _ps("(Get-Counter '\\Processor(_Total)\\% Processor Time'"
                  " -SampleInterval 1 -MaxSamples 1).CounterSamples.CookedValue")
        value = _num(raw.splitlines()[0] if raw else None)
        if value is not None:
            return value
    # Fast, non-blocking formatted counter.
    value = _cpu_fast()
    if value is not None:
        return value
    # Fallback: blocking Get-Counter.
    raw = _ps("(Get-Counter '\\Processor(_Total)\\% Processor Time'"
              " -SampleInterval 1 -MaxSamples 1).CounterSamples.CookedValue")
    return _num(raw.splitlines()[0] if raw else None)


def ram_stats():
    """(used_gb, total_gb); None where unavailable."""
    global _total_ram_gb
    if _total_ram_gb is None:
        raw = _ps("(Get-CimInstance Win32_OperatingSystem)"
                  ".TotalVisibleMemorySize")
        value = _num(raw.splitlines()[0] if raw else None)
        if value:
            _total_ram_gb = value / 1024 ** 2
    raw = _ps("(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory")
    value = _num(raw.splitlines()[0] if raw else None)
    free_gb = value / 1024 ** 2 if value is not None else None
    used = (_total_ram_gb - free_gb) if (_total_ram_gb and free_gb) else None
    return used, _total_ram_gb


def ram_available_gb():
    """Physical RAM currently available (free + standby-cached), in GB.

    Windows' FreePhysicalMemory is the 'available' figure the OS shows,
    which includes the standby cache the OS can hand back instantly.
    """
    raw = _ps("(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory")
    value = _num(raw.splitlines()[0] if raw else None)
    return value / 1024 ** 2 if value is not None else None


_clock_available = None  # None = not probed yet; False = class missing


def cpu_clock_mhz():
    """Current CPU clock speed in MHz from the live performance counter,
    or None when the counter/class is unavailable. Non-blocking."""
    global _clock_available
    if _clock_available is False:
        return None
    raw = _ps("(Get-CimInstance Win32_PerfFormattedData_"
              "Counters_ProcessorInformation -Filter \"Name='_Total'\")"
              ".ProcessorFrequency")
    value = _num(raw.splitlines()[0] if raw else None)
    if _clock_available is None:
        _clock_available = value is not None
    return value


def gpu_samples():
    """One dict per GPU from nvidia-smi; [] if no NVIDIA GPU visible."""
    if not shutil.which("nvidia-smi"):
        return []
    raw = _run(["nvidia-smi", f"--query-gpu={GPU_QUERY}",
                "--format=csv,noheader,nounits"])
    samples = []
    for i, line in enumerate(raw.splitlines()):
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 8:
            continue
        samples.append({
            "gpu_index": i,
            "gpu_util_pct": _num(parts[0]),
            "mem_ctrl_util_pct": _num(parts[1]),
            "power_draw_w": _num(parts[2]),
            "gpu_temp_c": _num(parts[3]),
            "clock_gpu_mhz": _num(parts[4]),
            "clock_mem_mhz": _num(parts[5]),
            "vram_used_mib": _num(parts[6]),
            "vram_total_mib": _num(parts[7]),
        })
    return samples


def sample(tokens_per_s=None):
    """One telemetry snapshot as a CSV-ready dict (one per GPU)."""
    cpu = cpu_percent()
    ram_used, ram_total = ram_stats()
    common = {"cpu_pct": cpu, "ram_used_gb": ram_used, "ram_total_gb": ram_total,
              "tokens_per_s": tokens_per_s}
    gpus = gpu_samples()
    if not gpus:
        return [{**common, "timestamp": timestamp(), "gpu_index": ""}]
    return [{**common, "timestamp": timestamp(), **g} for g in gpus]


def append_rows(path, rows):
    """Append rows (dicts) to a CSV file, creating it with headers."""
    import os
    exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS,
                                extrasaction="ignore")
        if not exists:
            writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "") for c in CSV_COLUMNS})