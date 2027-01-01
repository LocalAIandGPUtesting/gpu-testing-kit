"""Hardware-independent validation and measurement helpers."""
import math


def count_prefix_ok(text, finish_reason, target=20000):
    """Validate the fixed 1..20000 workload, allowing token-limit truncation."""
    lines = text.strip("\r\n").splitlines()
    if not 2 <= len(lines) <= target:
        return False
    for index, line in enumerate(lines, 1):
        if line == str(index):
            continue
        if (index == len(lines) and index > 2 and finish_reason == "length"
                and line.isascii() and line.isdigit() and str(index).startswith(line)):
            continue
        return False
    return (len(lines) == target and lines[-1] == str(target)) or finish_reason == "length"


def estimate_energy(rows, start, end, key, max_gap=2.5):
    """Integrate sampled watts across a request, including low-load periods.

    Returns approximate joules or None when the one-Hz samples are insufficient.
    Use monotonic times; interpolate within samples and allow at most 1.1 s
    nearest-sample approximation at the boundaries.
    """
    if end <= start:
        return None
    samples = []
    for row in rows:
        try:
            t, p = float(row["monotonic_s"]), float(row[key])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(t) and math.isfinite(p) and p >= 0:
            samples.append((t, p))
    samples = sorted(dict(samples).items())
    if len(samples) < 2:
        return None
    if samples[0][0] - start > 1.1 or end - samples[-1][0] > 1.1:
        return None
    if not any(start <= t <= end for t, _ in samples):
        return None

    def power_at(t):
        if t <= samples[0][0]:
            return samples[0][1]
        if t >= samples[-1][0]:
            return samples[-1][1]
        for (t0, p0), (t1, p1) in zip(samples, samples[1:]):
            if t0 <= t <= t1:
                return p0 + (p1 - p0) * (t - t0) / (t1 - t0)
        raise AssertionError("sample interpolation failed")

    if any(t1 - t0 > max_gap and t0 < end and t1 > start
           for (t0, _), (t1, _) in zip(samples, samples[1:])):
        return None
    points = [(start, power_at(start))]
    points.extend((t, p) for t, p in samples if start < t < end)
    points.append((end, power_at(end)))
    return sum((t1 - t0) * (p0 + p1) / 2
               for (t0, p0), (t1, p1) in zip(points, points[1:]))


def step_status(step, completed, failures, skip_correctness):
    if step in failures:
        return "failed"
    if step not in completed:
        return "incomplete"
    return "unverified" if skip_correctness else "passed"
