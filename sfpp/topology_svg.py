"""Draw a pair-fit topology file as an SVG map: who can hear whom, and where the model disagrees.

Reads only the topology JSON (anonymised indices, local metres), so the map can be shared like the
file. Links are drawn once per pair, by kind:

  measured            observer link, coloured by SNR
  recorded            a recorded hop
  silent but audible  never recorded, but the fit says it is more likely audible than not
  unknown             a node outside the fit, filled from the model mean

A recorded hop the model also predicts is blue; one whose model mean is below the floor is red: the
observation forces it, the model alone would not have predicted it.
"""

import argparse
import json
import math
import sys
from pathlib import Path

KIND_STYLE = {
    "unknown, model mean": ("#9aa5b1", 0.6, "3 3"),
    "silent but audible": ("#e08a00", 1.0, "5 3"),
    "recorded": ("#2c7fb8", 1.0, None),
    "measured": (None, 2.0, None),
}
ROLE_STYLE = {"archive": ("#111111", 5.0), "REPEATER": ("#2c7fb8", 3.2), "ROOM": ("#7b3294", 3.2),
              "CLIENT": ("#8c8c8c", 2.6)}


def _snr_colour(snr):
    """Red at the floor, through amber, to green at +10 dB."""
    t = max(0.0, min(1.0, (snr + 10.0) / 20.0))
    r = int(round(215 * (1 - t) + 26 * t)); g = int(round(48 * (1 - t) + 150 * t)); b = int(round(39 * (1 - t) + 65 * t))
    return f"#{r:02x}{g:02x}{b:02x}"


def render(topology, width=1100.0, floor_db=None, title=None, max_height=1500.0):
    nodes = topology["nodes"]
    floor_db = topology.get("radio_model", {}).get("floor_db", -10.0) if floor_db is None else floor_db
    xs = [n["x"] for n in nodes]; ys = [n["y"] for n in nodes]
    pad = 40.0
    span = max(max(xs) - min(xs), max(ys) - min(ys)) or 1.0
    scale = min((width - 2 * pad) / max(max(xs) - min(xs), 1.0), (max_height - 2 * pad - 70) / max(max(ys) - min(ys), 1.0))
    height = (max(ys) - min(ys)) * scale + 2 * pad + 70

    def px(n):
        return pad + (n["x"] - min(xs)) * scale, 70 + pad + (max(ys) - n["y"]) * scale

    seen = set(); lines = []; counts = {}; disagree = 0
    order = ["unknown, model mean", "silent but audible", "recorded", "measured"]
    links = sorted(topology["links"], key=lambda l: order.index(l.get("kind", "recorded")) if l.get("kind") in order else 2)
    for link in links:
        pair = (min(link["a"], link["b"]), max(link["a"], link["b"]))
        if pair in seen:
            continue
        seen.add(pair)
        kind = link.get("kind", "recorded")
        counts[kind] = counts.get(kind, 0) + 1
        colour, w, dash = KIND_STYLE.get(kind, KIND_STYLE["recorded"])
        if kind == "measured":
            colour = _snr_colour(link["snr"])
        (x1, y1), (x2, y2) = px(nodes[pair[0]]), px(nodes[pair[1]])
        forced = kind in ("measured", "recorded") and link.get("model_mean_snr", 0.0) < floor_db
        if forced:
            disagree += 1
            if kind == "recorded":
                colour = "#d7301f"  # proven, but the model alone puts it below the floor
        opacity = 0.45 if kind == "unknown, model mean" else 0.8
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        lines.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{colour}" '
                     f'stroke-width="{w}" stroke-opacity="{opacity}"{dash_attr}/>')

    marks = []
    for n in nodes:
        style = "archive" if n.get("archive") else n.get("role", "REPEATER")
        colour, r = ROLE_STYLE.get(style, ROLE_STYLE["REPEATER"])
        x, y = px(n)
        hollow = not n.get("fitted", True)
        fill = "white" if hollow else colour
        marks.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{fill}" stroke="{colour}" stroke-width="1.2"/>')
        if n.get("archive"):
            marks.append(f'<text x="{x + 6:.1f}" y="{y - 6:.1f}" font-size="11" fill="#111">{n["index"]}</text>')

    km = 10.0 if span > 30000 else 5.0
    bar = km * 1000 * scale
    radio = topology.get("radio_model", {})
    head = title or "uk-mesh-region topology"
    clutter = radio.get("clutter_m")
    sub = (f'{radio.get("selected", "")}; clutter {"-" if clutter is None else f"{clutter:g} m"}; floor {floor_db} dB. '
           f'{len(nodes)} nodes, {len(seen)} links: ' + ", ".join(f"{k} {v}" for k, v in counts.items())
           + f"; {disagree} proven links the model alone puts below the floor.")
    legend_y = 46
    legend = []
    x = pad
    for label, (colour, w, dash) in (("measured (SNR colour)", ("#1a9641", 2.0, None)), ("recorded hop", KIND_STYLE["recorded"]),
                                     ("silent but audible", KIND_STYLE["silent but audible"]),
                                     ("node outside fit, model", KIND_STYLE["unknown, model mean"]),
                                     ("recorded, model says no", ("#d7301f", 1.0, None))):
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        legend.append(f'<line x1="{x:.0f}" y1="{legend_y}" x2="{x + 26:.0f}" y2="{legend_y}" stroke="{colour}" stroke-width="{w}"{dash_attr}/>'
                      f'<text x="{x + 32:.0f}" y="{legend_y + 4}" font-size="11" fill="#333">{label}</text>')
        x += 32 + 7.2 * len(label) + 18
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
           f'viewBox="0 0 {width:.0f} {height:.0f}" font-family="sans-serif">',
           f'<rect width="100%" height="100%" fill="white"/>',
           f'<text x="{pad}" y="20" font-size="15" font-weight="bold" fill="#111">{head}</text>',
           f'<text x="{pad}" y="35" font-size="10.5" fill="#444">{sub}</text>',
           *legend, *lines, *marks,
           f'<line x1="{pad}" y1="{height - 16:.0f}" x2="{pad + bar:.0f}" y2="{height - 16:.0f}" stroke="#111" stroke-width="2"/>',
           f'<text x="{pad}" y="{height - 21:.0f}" font-size="11" fill="#111">{km:.0f} km</text>',
           "</svg>"]
    return "\n".join(svg), {"links": len(seen), "by_kind": counts, "forced_by_observation": disagree,
                            "width": round(width), "height": round(height)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("topology")
    ap.add_argument("--out", required=True)
    ap.add_argument("--title")
    args = ap.parse_args(argv)
    text, summary = render(json.loads(Path(args.topology).read_text()), title=args.title)
    Path(args.out).write_text(text)
    print(json.dumps(summary))


if __name__ == "__main__":
    sys.exit(main())
