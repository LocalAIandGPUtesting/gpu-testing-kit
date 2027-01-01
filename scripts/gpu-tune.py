# gpu-tune.py - apply/reset GPU tuning knobs via NVML. Must run ELEVATED.
#
# Usage:
#   python gpu-tune.py status
#   python gpu-tune.py apply [--pl W] [--mem-offset MHz] [--core-offset MHz]
#                            [--gfx-lock min,max] [--pstates N]
#   python gpu-tune.py reset [--pl W | --pl-default]
#
# Notes:
#   - Undervolt = per-P-state clock offsets (SetClockOffsets struct), the
#     proven RTX 3060 recipe (jacklul/nvml-scripts nvml-undervolt.py).
#   - Memory OC is a MEM-type clock offset (like Afterburner's memory slider);
#     discrete SetMemoryLockedClocks is available too but coarse
#     ([405, 810, 5001, 7301, 7501] on this card).
import argparse
import ctypes
import sys

import pynvml as n


class ClockOffset(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint), ("type", ctypes.c_uint),
                ("pstate", ctypes.c_uint), ("clockOffsetMHz", ctypes.c_int)]


def init():
    n.nvmlInit()
    if n.nvmlDeviceGetCount() != 1:
        n.nvmlShutdown()
        raise SystemExit("Exactly one NVIDIA GPU is required; refusing ambiguous tuning.")
    return n.nvmlDeviceGetHandleByIndex(0)


def set_power_limit(h, watts):
    lo, hi = n.nvmlDeviceGetPowerManagementLimitConstraints(h)
    w = int(watts)
    w = max(lo // 1000, min(hi // 1000, w))
    n.nvmlDeviceSetPowerManagementLimit(h, w * 1000)
    return w


def set_offsets(h, gpu_off=0, mem_off=0, pstates=0):
    for clock_type, off in ((n.NVML_CLOCK_GRAPHICS, gpu_off),
                            (n.NVML_CLOCK_MEM, mem_off)):
        for p in range(pstates + 1):
            s = ClockOffset()
            s.version = n.nvmlClockOffset_v1
            s.type = clock_type
            s.pstate = p
            s.clockOffsetMHz = int(off)
            n.nvmlDeviceSetClockOffsets(h, ctypes.byref(s))


def apply_config(h, pl=None, mem_off=None, core_off=None, gfx_lock=None,
                 pstates=0):
    """Deterministic: clear all locks/offsets first, then apply what is given."""
    n.nvmlDeviceResetGpuLockedClocks(h)
    n.nvmlDeviceResetMemoryLockedClocks(h)
    set_offsets(h, 0, 0, pstates)
    applied = []
    if pl is not None:
        applied.append("PL=%dW" % set_power_limit(h, pl))
    if mem_off:
        set_offsets(h, core_off or 0, mem_off, pstates)
        applied.append("memOffset=+%dMHz" % mem_off)
        if core_off:
            applied.append("coreOffset=+%dMHz" % core_off)
    elif core_off:
        set_offsets(h, core_off, 0, pstates)
        applied.append("coreOffset=+%dMHz" % core_off)
    if gfx_lock:
        lo, hi = gfx_lock
        n.nvmlDeviceSetGpuLockedClocks(h, int(lo), int(hi))
        applied.append("gfxLock=%d-%dMHz" % (lo, hi))
    return applied


def reset_all(h, pl_default=True):
    n.nvmlDeviceResetGpuLockedClocks(h)
    n.nvmlDeviceResetMemoryLockedClocks(h)
    set_offsets(h, 0, 0)
    if pl_default:
        n.nvmlDeviceSetPowerManagementLimit(
            h, n.nvmlDeviceGetPowerManagementDefaultLimit(h))


def status(h):
    pl = n.nvmlDeviceGetPowerManagementLimit(h)
    lo, hi = n.nvmlDeviceGetPowerManagementLimitConstraints(h)
    print("PL: %.0f W (allowed %.0f-%.0f W, default %.0f W)"
          % (pl / 1000, lo / 1000, hi / 1000,
             n.nvmlDeviceGetPowerManagementDefaultLimit(h) / 1000))
    print("GPU clock: %d MHz | mem clock: %d MHz | P-state: %d"
          % (n.nvmlDeviceGetClockInfo(h, n.NVML_CLOCK_GRAPHICS),
             n.nvmlDeviceGetClockInfo(h, n.NVML_CLOCK_MEM),
             n.nvmlDeviceGetPerformanceState(h)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["status", "apply", "reset"])
    ap.add_argument("--pl", type=float)
    ap.add_argument("--mem-offset", type=int, default=0)
    ap.add_argument("--core-offset", type=int, default=0)
    ap.add_argument("--gfx-lock", type=str)  # "min,max"
    ap.add_argument("--pstates", type=int, default=0)
    ap.add_argument("--pl-default", action="store_true")
    args = ap.parse_args()

    h = init()
    if args.cmd == "status":
        status(h)
    elif args.cmd == "reset":
        reset_all(h, pl_default=not args.pl or args.pl_default or args.pl is None)
        print("Reset. " + ("" if args.pl is None else "PL set to %g W" % args.pl))
        if args.pl is not None:
            set_power_limit(h, args.pl)
    else:
        lock = None
        if args.gfx_lock:
            lo, hi = (int(x) for x in args.gfx_lock.split(","))
            lock = (lo, hi)
        applied = apply_config(h, pl=args.pl, mem_off=args.mem_offset or None,
                               core_off=args.core_offset or None,
                               gfx_lock=lock, pstates=args.pstates)
        print("Applied: " + (", ".join(applied) if applied else "defaults only"))
        status(h)
    n.nvmlShutdown()


if __name__ == "__main__":
    main()