"""Declarative panel layouts: presets are trees of rows/columns; hidden or cramped panels reflow."""
from __future__ import annotations

BOXES = ("cpu", "mem", "net", "burn", "limits", "proc", "agents", "health", "fans")
BOX_NAMES = {"cpu": "CPU", "mem": "Memory", "net": "Network & disk", "burn": "Token burn", "limits": "Limits",
             "proc": "Processes", "agents": "Agents", "health": "Session health", "fans": "Fans"}
MIN_H = {"cpu": 6, "mem": 7, "net": 8, "burn": 6, "limits": 4, "proc": 6, "agents": 9, "health": 3, "fans": 5}
MIN_W = 28
# First to go when space runs out.
DROP_ORDER = ("fans", "net", "limits", "health", "mem", "burn", "agents", "proc", "cpu")


def _l(box, weight=1.0):
    return ("box", weight, box)


def _row(weight, *children):
    return ("row", weight, list(children))


def _col(weight, *children):
    return ("col", weight, list(children))


# Weight "split"/"rest" share a row by the user's split percentage; "cpu" is the CPU panel's fixed height.
PRESETS = {
    "balanced": _col(1, _l("cpu", "cpu"), _row(1, _l("mem"), _l("net"), _l("burn", 2), _l("limits", 1.6)),
                     _row(2, _l("proc", "split"), _col("rest", _l("agents", 3), _l("health", 1.5), _l("fans", 2)))),
    "processes": _col(1, _l("cpu", "cpu"),
                      _row(1, _col("split", _row(3, _l("mem"), _l("net")), _l("burn", 2), _l("limits", 2),
                                   _l("agents", 3), _l("health", 1.5), _l("fans", 2)),
                           _l("proc", "rest"))),
    "agents": _col(1, _l("cpu", "cpu"),
                   _row(1, _col("split", _row(2, _l("mem"), _l("net")), _l("burn", 2), _l("proc", 3)),
                        _col("rest", _l("agents", 3), _l("health", 2), _l("limits", 2), _l("fans", 2)))),
    "stacked": _col(1, _l("cpu", "cpu"), _l("burn", 1), _l("limits", 1), _l("proc", 2), _l("agents", 2),
                    _l("health", 1), _l("fans", 1)),
    "lists": _col(1, _l("cpu", "cpu"), _row(1, _l("proc", "split"),
                                            _col("rest", _l("agents", 3), _l("health", 1.5), _l("limits", 2),
                                                 _l("fans", 2)))),
    "telemetry": _col(1, _l("cpu", "cpu"), _row(1, _l("mem"), _l("net")),
                      _row(1, _l("burn", 3), _l("limits", 2), _l("fans", 2))),
    "studio": _col(1, _l("cpu", "cpu"),
                   _row(1, _col("split", _row(3, _l("mem"), _l("net")), _l("burn", 2), _l("limits", 2)),
                        _col("rest", _l("proc", 2), _l("agents", 2), _l("health", 1), _l("fans", 1.5)))),
}


def boxes_in(node) -> list[str]:
    kind, _, body = node
    return [body] if kind == "box" else [b for child in body for b in boxes_in(child)]


def _prune(node, keep: set[str]):
    kind, weight, body = node
    if kind == "box":
        return node if body in keep else None
    children = [c for c in (_prune(child, keep) for child in body) if c is not None]
    if not children:
        return None
    return children[0] if len(children) == 1 and weight == 1 else (kind, weight, children)


def _min(node, axis: str) -> int:
    """Minimum size along `axis` ("h" rows or "w" columns)."""
    kind, _, body = node
    if kind == "box":
        return MIN_H[body] if axis == "h" else MIN_W
    sizes = [_min(c, axis) for c in body]
    along = (kind == "col") == (axis == "h")
    return sum(sizes) if along else max(sizes)


def _weights(children, split: int) -> list:
    out = []
    for kind, weight, body in children:
        if weight == "split":
            out.append(split / 100)
        elif weight == "rest":
            out.append((100 - split) / 100)
        else:
            out.append(weight)
    return out


def _place(node, x, y, w, h, split, cpu_h, out, fit=None):
    kind, _, body = node
    if kind == "box":
        out.append((body, x, y, w, h))
        return
    fit = fit or {}
    along_h = kind == "col"
    total = h if along_h else w
    fixed = [cpu_h if c[1] == "cpu" else None for c in body]
    free = total - sum(f for f in fixed if f is not None)
    weights = _weights(body, split)
    flex = [i for i, f in enumerate(fixed) if f is None]
    mins = [_min(c, "h" if along_h else "w") for c in body]
    sizes = list(fixed)
    wsum = sum(weights[i] for i in flex) or 1
    # Proportional shares, then lift any child below its minimum by borrowing from the largest.
    for i in flex:
        sizes[i] = int(free * weights[i] / wsum)
    if flex:
        sizes[flex[-1]] += free - sum(sizes[i] for i in flex)
    for i in flex:
        while sizes[i] < mins[i]:
            donor = max((j for j in flex if j != i and sizes[j] > mins[j]), key=lambda j: sizes[j] - mins[j], default=None)
            if donor is None:
                break
            sizes[donor] -= 1
            sizes[i] += 1
    if along_h:  # panels with little to show (health, limits) shrink to their content; neighbours get the rows
        capped = {i for i in flex if body[i][0] == "box" and body[i][2] in fit}
        takers = [i for i in flex if i not in capped]
        lists = [i for i in takers if body[i][0] == "box" and body[i][2] in ("agents", "proc")]
        takers = lists or takers  # freed rows go to the scrolling lists, which always have more to show
        spare = 0
        for i in capped:
            want = max(mins[i], fit[body[i][2]])
            if sizes[i] > want and takers:
                spare += sizes[i] - want
                sizes[i] = want
        for n in range(spare):
            sizes[takers[n % len(takers)]] += 1
    pos = y if along_h else x
    for child, size in zip(body, sizes):
        if along_h:
            _place(child, x, pos, w, size, split, cpu_h, out, fit)
        else:
            _place(child, pos, y, size, h, split, cpu_h, out, fit)
        pos += size


def plan(preset: str, w: int, h: int, hidden: set[str], split: int = 50, cpu_h: int = 10, fit=None):
    """[(box, x, y, w, h)] for the preset, dropping hidden panels and then whatever does not fit. `fit` caps a
    panel's height at the rows its content needs; the rows it does not need go to its column neighbours."""
    keep = set(BOXES) - set(hidden)
    tree = PRESETS.get(preset, PRESETS["balanced"])
    while keep:
        node = _prune(tree, keep)
        if node is None:
            return []
        has_cpu = "cpu" in keep
        others = _min(node, "h") - (MIN_H["cpu"] if has_cpu else 0)  # CPU always sits in the top-level column
        cpu = min(cpu_h, h - others) if has_cpu else 0
        if (not has_cpu or cpu >= MIN_H["cpu"]) and others + cpu <= h and _min(node, "w") <= w:
            out: list = []
            _place(node, 0, 0, w, h, split, cpu, out, fit)
            return out
        keep.discard(next(b for b in DROP_ORDER if b in keep))
    return []
