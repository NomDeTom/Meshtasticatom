"""Pictures of reconciliation at work, from a run's opt-in trace (SFPP_TRACE_OUT) and its topology file.

  catchup.png     objects each archive is missing against the union, over time; absences shaded
  traffic.png     store-and-forward airtime per bin, stacked by message kind
  map-phases.png  the topology in four phases, nodes sized and coloured by their SF++ airtime
  catchup.gif     the same map animated through the absence and the catch-up

Only anonymised indices and local metres are drawn.
"""

import argparse
import json
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib import animation  # noqa: E402

KIND_LABEL = {
    "sr:advert": "adverts", "sr:range_request": "range requests", "sr:range_reply": "range replies",
    "sr:enum_request": "enum requests", "sr:enum_list": "enum lists", "sr:item_request": "item requests",
    "sr:item_frame": "item frames", "sr:push_frame": "pushed frames",
}
KIND_COLOUR = {
    "adverts": "#8da0cb", "range requests": "#66c2a5", "range replies": "#1b9e77",
    "enum requests": "#fc8d62", "enum lists": "#e78ac3", "item requests": "#a6d854",
    "item frames": "#e5c494", "pushed frames": "#d95f02", "other": "#b3b3b3",
}


def load(trace_path):
    meta, tx, held, events = None, [], [], []
    for line in open(trace_path):
        row = json.loads(line)
        if row["e"] == "meta":
            meta = row
        elif row["e"] == "tx":
            if row.get("push"):
                row["kind"] = "sr:push_frame"
            tx.append(row)
        elif row["e"] == "held":
            held.append(row)
        else:
            events.append(row)
    return meta, tx, held, events


def absences(events):
    spans, open_at = [], {}
    for e in sorted(events, key=lambda r: r["t"]):
        if e["e"] == "down":
            open_at[e["node"]] = e["t"]
        elif e["e"] == "up" and e["node"] in open_at:
            spans.append((e["node"], open_at.pop(e["node"]) / 3.6e6, e["t"] / 3.6e6))
    return spans


def plot_catchup(meta, held, events, out):
    fig, ax = plt.subplots(figsize=(10, 4.2))
    t = np.array([h["t"] for h in held]) / 3.6e6
    away = {n for n, _, _ in absences(events)}
    for node, a, b in absences(events):
        ax.axvspan(a, b, color="#fde0dd", zorder=0)
        ax.text((a + b) / 2, 0.97, f"archive {node} away", transform=ax.get_xaxis_transform(),
                ha="center", va="top", fontsize=9, color="#c51b8a")
    for arch in meta["archives"]:
        y = [h["missing"][str(arch)] for h in held]
        if arch in away:
            ax.plot(t, y, color="#c51b8a", lw=2.4, label=f"archive {arch} (away)", zorder=3)
        else:
            ax.plot(t, y, color="#636363", lw=0.9, alpha=0.6, zorder=2)
    ax.plot([], [], color="#636363", lw=0.9, alpha=0.6, label="the other archives")
    ax.set_xlabel("hours into the run")
    ax.set_ylabel("objects missing vs. the union")
    ax.set_title("Store-and-forward catch-up: what each archive is missing")
    ax.set_xlim(0, meta["duration_ms"] / 3.6e6)
    ax.set_ylim(bottom=0)
    ax.legend(loc="upper left", frameon=False, fontsize=9)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(out, dpi=150)
    plt.close(fig)


def plot_traffic(meta, tx, events, out, bin_min=10):
    hours = meta["duration_ms"] / 3.6e6
    nbin = int(np.ceil(hours * 60 / bin_min))
    by_kind = defaultdict(lambda: np.zeros(nbin))
    for r in tx:
        k = KIND_LABEL.get(r["kind"], "other")
        i = min(int(r["t"] / 60000 / bin_min), nbin - 1)
        by_kind[k][i] += (r["end"] - r["t"]) / 1000.0
    x = (np.arange(nbin) + 0.5) * bin_min / 60
    fig, ax = plt.subplots(figsize=(10, 4.2))
    order = [k for k in KIND_COLOUR if k in by_kind]
    bottom = np.zeros(nbin)
    for k in order:
        ax.bar(x, by_kind[k], width=bin_min / 60, bottom=bottom, color=KIND_COLOUR[k], label=k, linewidth=0)
        bottom += by_kind[k]
    for _, a, b in absences(events):
        ax.axvspan(a, b, color="#fde0dd", zorder=0)
    ax.set_xlabel("hours into the run")
    ax.set_ylabel(f"SF++ airtime per {bin_min} min (s, all nodes)")
    ax.set_title("What the store-and-forward traffic is doing")
    ax.set_xlim(0, hours)
    ax.legend(ncol=4, frameon=False, fontsize=8, loc="upper left")
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(out, dpi=150)
    plt.close(fig)


def _base_map(ax, topo):
    nodes = topo["nodes"]
    xy = np.array([[n["x"], n["y"]] for n in nodes]) / 1000.0
    seen = set()
    for link in topo["links"]:
        pair = (min(link["a"], link["b"]), max(link["a"], link["b"]))
        if pair in seen:
            continue
        seen.add(pair)
        ax.plot(xy[list(pair), 0], xy[list(pair), 1], color="#d9d9d9", lw=0.4, zorder=1)
    ax.set_aspect("equal")
    ax.set_xticks([]); ax.set_yticks([])
    for side in ax.spines.values():
        side.set_visible(False)
    return xy


def _node_airtime(tx, t0_h, t1_h, n):
    air = np.zeros(n)
    for r in tx:
        if t0_h * 3.6e6 <= r["t"] < t1_h * 3.6e6:
            air[r["node"]] += (r["end"] - r["t"]) / 1000.0
    return air


def _missing_at(held, t_h):
    best = min(held, key=lambda h: abs(h["t"] / 3.6e6 - t_h))
    return best


def _draw_state(ax, topo, xy, air, snap, away, vmax, title):
    nodes = topo["nodes"]
    archives = [n["index"] for n in nodes if n.get("archive")]
    size = 6 + 260 * np.sqrt(air / max(vmax, 1e-9))
    sc = ax.scatter(xy[:, 0], xy[:, 1], s=size, c=air, cmap="viridis", vmin=0, vmax=vmax,
                    edgecolors="none", zorder=2)
    for a in archives:
        missing = snap["missing"].get(str(a), 0)
        absent = a in snap.get("absent", [])
        colour = "#c51b8a" if a in away else "#111111"
        ax.scatter(xy[a, 0], xy[a, 1], s=90 + 4 * missing, facecolors="none", edgecolors=colour,
                   linewidths=2.2 if a in away else 1.2, linestyle="--" if absent else "-", zorder=3)
        if a in away:
            ax.annotate(f"{missing} missing" + (" (away)" if absent else ""), xy[a], xytext=(8, -12),
                        textcoords="offset points", fontsize=8, color=colour)
    ax.set_title(title, fontsize=10)
    return sc


def plot_phases(meta, topo, tx, held, events, out):
    spans = absences(events)
    away = {n for n, _, _ in spans}
    if spans:
        _, a, b = spans[0]
        phases = [("before", max(0.0, a - 2), a), ("archive away", a, b), ("catch-up", b, b + 2),
                  ("after", b + 2, meta["duration_ms"] / 3.6e6)]
    else:
        h = meta["duration_ms"] / 3.6e6
        phases = [(f"{i * h / 4:.0f}-{(i + 1) * h / 4:.0f} h", i * h / 4, (i + 1) * h / 4) for i in range(4)]
    n = meta["nodes"]
    rates = [(_node_airtime(tx, t0, t1, n) / max(t1 - t0, 1e-9)) for _, t0, t1 in phases]
    vmax = max(float(np.percentile(np.concatenate(rates), 99.5)), 1e-6)
    fig, axes = plt.subplots(1, 4, figsize=(16, 6.2))
    for ax, (name, t0, t1), rate in zip(axes, phases, rates):
        xy = _base_map(ax, topo)
        sc = _draw_state(ax, topo, xy, rate, _missing_at(held, t1), away, vmax,
                         f"{name}\n{t0:.1f}-{t1:.1f} h")
    cb = fig.colorbar(sc, ax=axes, shrink=0.6, pad=0.01)
    cb.set_label("SF++ transmit airtime per node (s per hour)")
    fig.suptitle("Reconciliation on the uk-mesh-region (cal4c): who carries the store-and-forward traffic. "
                 "Rings: archives, sized by objects missing; pink = the archive that was away.", fontsize=11)
    fig.savefig(out, dpi=140, bbox_inches="tight")
    plt.close(fig)


def animate(meta, topo, tx, held, events, out, step_min=10):
    spans = absences(events)
    away = {n for n, _, _ in spans}
    t_start = max(0.0, spans[0][1] - 1) if spans else 0.0
    t_end = min(meta["duration_ms"] / 3.6e6, spans[0][2] + 3) if spans else meta["duration_ms"] / 3.6e6
    frames = np.arange(t_start, t_end, step_min / 60)
    n = meta["nodes"]
    window = 0.5  # hours of activity behind each frame
    rates = [_node_airtime(tx, max(0, t - window), t, n) / window for t in frames]
    vmax = max(float(np.percentile(np.concatenate(rates), 99.5)), 1e-6)
    fig, ax = plt.subplots(figsize=(6.4, 8.2))
    xy = _base_map(ax, topo)

    def draw(i):
        for coll in list(ax.collections):
            coll.remove()
        for txt in list(ax.texts):
            txt.remove()
        t = frames[i]
        snap = _missing_at(held, t)
        status = "archive away" if any(a <= t < b for _, a, b in spans) else (
            "catching up" if any(b <= t < b + 3 for _, _, b in spans) else "steady")
        _draw_state(ax, topo, xy, rates[i], snap, away, vmax, f"t = {t:5.2f} h   ({status})")
        return []

    anim = animation.FuncAnimation(fig, draw, frames=len(frames), interval=180, blit=False)
    anim.save(out, writer=animation.PillowWriter(fps=6))
    plt.close(fig)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("trace")
    ap.add_argument("topology")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--no-gif", action="store_true")
    args = ap.parse_args(argv)
    meta, tx, held, events = load(args.trace)
    topo = json.loads(Path(args.topology).read_text())
    out = Path(args.out_dir); out.mkdir(parents=True, exist_ok=True)
    plot_catchup(meta, held, events, out / "catchup.png")
    plot_traffic(meta, tx, events, out / "traffic.png")
    plot_phases(meta, topo, tx, held, events, out / "map-phases.png")
    if not args.no_gif:
        animate(meta, topo, tx, held, events, out / "catchup.gif")
    print(json.dumps({"tx": len(tx), "snapshots": len(held), "absences": absences(events)}))


if __name__ == "__main__":
    main()
