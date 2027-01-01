r"""Read HWiNFO64 shared-memory sensor readings (sensors window, live).

Section Global\HWiNFO_SENS_SM2. Layout reverse-engineered empirically on
this machine (HWiNFO 8.60-6120); both known signatures accepted ("HWiS"
on 8.60, "SiWH" in some reference readers). Stdlib only.

    header  : sig[4] ver[4] rev[4] poll_time(epoch int64) at +12, then
              6 DWORDs at +20: off_sensors size_sensor num_sensors
              off_readings size_reading num_readings
    group   : name at +8 (128 B); entries indexed 0..N-1, the readings'
              second DWORD selects the group
    reading : type[4] groupIndex[4] id[4]; label at +12 (128 B);
              unit at +268 (16 B); value/min/max/avg doubles at +284

Requirements: HWiNFO running with "Shared Memory Support" enabled in
Settings, then the Sensors window started. Free edition stops publishing
after ~12 h per session (restart HWiNFO to resume).

ctypes restypes are set explicitly: MapViewOfFile returns a 64-bit
pointer and the default c_int restype truncates it (hard crash on x64).
"""
import ctypes
import platform
import struct
from ctypes import wintypes

_k32 = ctypes.windll.kernel32 if platform.system() == "Windows" else None
if _k32 is not None:
    _k32.OpenFileMappingW.restype = wintypes.HANDLE
    _k32.MapViewOfFile.restype = ctypes.c_void_p
    _k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
_PRW = 0x04

_MAP_NAMES = ["Global\\HWiNFO_SENS_SM2", "Local\\HWiNFO_SENS_SM2"]
_SIGNATURES = (b"HWiS", b"SiWH")
_READING_TYPES = {0: "none", 1: "temperature", 2: "voltage", 3: "fan",
                  4: "current", 5: "power", 6: "clock", 7: "usage",
                  8: "other"}


class SharedMemoryError(RuntimeError):
    pass


def _cstr(buf: bytes, offset: int, length: int) -> str:
    raw = buf[offset:offset + length]
    nul = raw.find(b"\x00")
    if nul != -1:
        raw = raw[:nul]
    return raw.decode("cp1252", errors="replace").strip()


def _map(name: str, length: int):
    """Map the section read-only; returns (bytes, cleanup-callable)."""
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
        raise SharedMemoryError(
            f"Unexpected signature {buf[0:4]!r} (expected one of "
            f"{_SIGNATURES!r})")
    version, revision = struct.unpack_from("<II", buf, 4)
    poll_time = struct.unpack_from("<q", buf, 12)[0]
    off_s, size_s, num_s, off_r, size_r, num_r = \
        struct.unpack_from("<IIIIII", buf, 20)
    if not (200 <= size_r <= 8192 and 200 <= size_s <= 4096
            and 0 <= num_r <= 500_000 and 0 <= num_s <= 50_000
            and off_r >= 44 and off_s >= 44):
        raise SharedMemoryError(
            "Header offsets implausible: %r"
            % ((off_s, size_s, num_s, off_r, size_r, num_r),))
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
        "HWiNFO shared memory not reachable. Start HWiNFO, tick Settings "
        "-> Main Settings -> Shared Memory Support, then open the Sensors "
        "window afterwards. Free edition stops after ~12 h per session.") \
        from last


def read_sensors(name_filter: str | None = None) -> dict:
    """All live readings; optional case-insensitive substring filter on
    the parent group name or the reading label."""
    if platform.system() != "Windows":
        return {"ok": False, "error": "Windows only", "readings": []}
    try:
        header, buf = _read_full()
    except SharedMemoryError as exc:
        return {"ok": False, "error": str(exc), "readings": []}

    off_s, size_s = header["offset_sensors"], header["size_sensor"]
    groups = {}
    for i in range(header["num_sensors"]):
        base = off_s + i * size_s
        groups[i] = _cstr(buf, base + 8, 128)

    off_r, size_r = header["offset_readings"], header["size_reading"]
    readings = []
    needle = name_filter.lower() if name_filter else None
    for i in range(header["num_readings"]):
        base = off_r + i * size_r
        treading, group_index, _rid = struct.unpack_from("<III", buf, base)
        label = _cstr(buf, base + 12, 128)
        unit = _cstr(buf, base + 268, 16)
        # value/min/max/avg doubles sit immediately after the unit field
        value, vmin, vmax, vavg = struct.unpack_from(
            "<dddd", buf, base + 284)
        group = groups.get(group_index, "")
        if needle and needle not in label.lower() \
                and needle not in group.lower():
            continue
        readings.append({"sensor": group, "label": label,
                         "type": _READING_TYPES.get(treading, "other"),
                         "value": value, "unit": unit,
                         "min": vmin, "max": vmax, "avg": vavg})
    return {"ok": True, "poll_time_epoch": header["poll_time"],
            "num_groups": header["num_sensors"],
            "num_readings": len(readings),
            "total_readings": header["num_readings"],
            "readings": readings}