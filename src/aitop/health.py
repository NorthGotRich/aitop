"""Render immutable agenthealth reports. No scoring or session-to-process matching."""

from . import render as R


def fmt(v, name=""):
    """Percentages, durations, dollars and token counts. None stays a dash, never zero."""
    if v is None:
        return "—"
    share = any(
        s in name
        for s in (
            "share",
            "rate",
            "ratio",
            "utilization",
            "overlap",
            "continuity",
            "similarity",
            "completion",
            "headroom",
            "saturation",
        )
    )
    if share and abs(v) <= 5:
        return f"{v:.0%}"
    if "usd" in name:
        return f"${v:,.2f}" if abs(v) >= 1 else f"${v:.4f}".rstrip("0").rstrip(".")
    if name.endswith("_ms"):
        v = v / 1000
        name = "seconds"
    if "seconds" in name or name.endswith("_sec"):
        sign = "-" if v < 0 else ""
        v = abs(v)
        if v < 60:
            return f"{sign}{v:.0f}s" if v >= 10 else f"{sign}{v:.1f}s"
        if v < 3600:
            return f"{sign}{int(v // 60)}m{int(v % 60):02d}s"
        return f"{sign}{v / 3600:.1f}h"
    if "token" in name:
        for scale, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
            if abs(v) >= scale:
                return f"{v / scale:.1f}{suffix}"
        return f"{v:.0f}"
    if abs(v) >= 1e7 or 0 < abs(v) < 0.001:
        return f"{v:.2g}"
    return f"{v:,.3f}".rstrip("0").rstrip(".")


def inspector(cv, state, reports):
    h, w = cv.h - 2, cv.w
    R.box(cv, 1, 0, w, h, "Session health", right="← → session  ↑ ↓ metrics  H back")
    if not reports:
        cv.put(2, 2, "No recent sessions", R.DIM)
        return
    ids = [(r.record.provider, r.record.session_id) for r in reports]
    index = ids.index(state.health_key) if state.health_key in ids else 0
    index = (index + state.health_step) % len(ids)
    state.health_key, state.health_step = ids[index], 0
    report = reports[index]
    row = report.record
    models = " ".join(m for m in report.models if m and m != "?")
    held = f"  {report.status_turns} turns" if report.status_turns else ""
    title = f"{index + 1}/{len(ids)}  {row.provider}  {row.project}  {row.session_id[:8]}  {report.turns} turns"
    if models:
        title += "  " + models
    cv.put(2, 2, R.sanitize(title), R.CYAN, True, maxw=w - 4)
    cv.put(3, 2, R.sanitize(f"{row.status}{held}  {row.cause}"), R.MAIN, maxw=w - 4)
    header_y = 4
    if (loop := getattr(report, "loop", None)) is not None and h >= 7:
        color = R.AMBER if loop.flagged else R.DIM
        cv.put(header_y, 2, R.sanitize(f"Loop evidence ({loop.verdict}): {loop.reason}"), color, maxw=w - 4)
        header_y += 1
    fields = ["Last 5", "Baseline", "Session", "Samples", "Source"]
    n = 5 if w >= 90 else 3 if w >= 63 else 1
    label = min(45, w - 4 - 12 * n)
    cv.put(
        header_y,
        2,
        "Metric".ljust(label) + "".join(s.rjust(12) for s in fields[:n]),
        R.CYAN,
        maxw=w - 4,
    )
    if w >= 122:
        cv.put(header_y, label + 65, "Trend", R.CYAN)
    lines = sorted(
        report.metrics.items(),
        key=lambda item: (not item[0].startswith("classifier."), not item[1].available),
    )
    first_row = header_y + 1
    visible = max(1, h - first_row)
    state.health_offset = max(0, min(state.health_offset, len(lines) - visible))
    for y, (name, m) in enumerate(
        lines[state.health_offset : state.health_offset + visible], first_row
    ):
        if w >= 122 and sum(v is not None for v in m.trend) > 1:
            lo = min(v for v in m.trend if v is not None)
            values = [v - lo if v is not None else None for v in m.trend]
            R.spark(
                cv,
                y,
                label + 65,
                6,
                values,
                max((v for v in values if v is not None), default=0) or 1,
                "cpu",
            )
        values = [
            fmt(m.value, name),
            fmt(m.baseline, name),
            fmt(m.session, name),
            str(m.samples),
            m.source,
        ]
        text = R.ljust(R.clip(name, label), label) + "".join(
            s[:12].rjust(12) for s in values[:n]
        )
        cv.put(y, 2, text, R.MAIN if m.available else R.DIM, maxw=w - 4)
