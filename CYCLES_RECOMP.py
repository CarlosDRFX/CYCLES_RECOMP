# -*- coding: utf-8 -*-
"""Cycles Recomp: descompone un EXR multilayer de Blender Cycles y lo recompone.

Uso: selecciona el Read en Nuke y ejecuta cycles_recomp.create().

Beauty = [(DiffDir + DiffInd) * DiffCol
       + (GlossDir + GlossInd) * GlossCol] * AO   (AO: single mix control)
       + (TransDir + TransInd) * TransCol
       + (SSSDir + SSSInd) * SSSCol          (solo Blender antiguos)
       + VolumeDir + VolumeInd + Emit + Env
"""
import re

import nuke

# clave interna -> nombres posibles (Blender <=4.x y 5.x), sin espacios ni simbolos
PASSES = {
    "diff_dir": ("diffdir", "diffusedirect"),
    "diff_ind": ("diffind", "diffuseindirect"),
    "diff_col": ("diffcol", "diffusecolor"),
    "gloss_dir": ("glossdir", "glossydirect"),
    "gloss_ind": ("glossind", "glossyindirect"),
    "gloss_col": ("glosscol", "glossycolor"),
    "trans_dir": ("transdir", "transmissiondirect"),
    "trans_ind": ("transind", "transmissionindirect"),
    "trans_col": ("transcol", "transmissioncolor"),
    "sss_dir": ("subsurfacedir", "subsurfacedirect"),
    "sss_ind": ("subsurfaceind", "subsurfaceindirect"),
    "sss_col": ("subsurfacecol", "subsurfacecolor"),
    "vol_dir": ("volumedir", "volumedirect"),
    "vol_ind": ("volumeind", "volumeindirect"),
    "emit": ("emit", "emission"),
    "env": ("env", "environment"),
    "ao": ("ao", "ambientocclusion"),
    "combined": ("combined",),
}

# (titulo de la pestana, [pases de luz], pase de color o None)
BLOCKS = [
    ("Diffuse", ["diff_dir", "diff_ind"], "diff_col"),
    ("Glossy", ["gloss_dir", "gloss_ind"], "gloss_col"),
    ("Transmission", ["trans_dir", "trans_ind"], "trans_col"),
    ("SSS", ["sss_dir", "sss_ind"], "sss_col"),
    ("Volume", ["vol_dir", "vol_ind"], None),
    ("Emission_Env", ["emit", "env"], None),
]

LABELS = {
    "diff_dir": "Diffuse Direct", "diff_ind": "Diffuse Indirect",
    "diff_col": "Diffuse Color", "gloss_dir": "Glossy Direct",
    "gloss_ind": "Glossy Indirect", "gloss_col": "Glossy Color",
    "trans_dir": "Transmission Direct", "trans_ind": "Transmission Indirect",
    "trans_col": "Transmission Color", "sss_dir": "SSS Direct",
    "sss_ind": "SSS Indirect", "sss_col": "SSS Color",
    "vol_dir": "Volume Direct", "vol_ind": "Volume Indirect",
    "emit": "Emission", "env": "Environment",
}

GRADE_KNOBS = [
    ("white", "gain"), ("multiply", "multiply"), ("add", "offset"),
    ("gamma", "gamma"), ("blackpoint", "blackpoint"), ("mix", "mix"),
]


def _normalize(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_passes(channels):
    """Devuelve {view_layer: {clave: (layer, [canales])}}."""
    layers = {}
    for chan in channels:
        layer = chan.rsplit(".", 1)[0]
        layers.setdefault(layer, []).append(chan)

    aliases = sorted(
        ((alias, key) for key, names in PASSES.items() for alias in names),
        key=lambda item: len(item[0]), reverse=True)

    found = {}
    for layer, chans in layers.items():
        norm = _normalize(layer)
        for alias, key in aliases:
            if norm.endswith(alias):
                view = norm[:-len(alias)] or "default"
                found.setdefault(view, {})[key] = (layer, chans)
                break
    return found


def _choose_view(found):
    # Solo view layers que tengan al menos un pase de luz
    views = sorted(v for v, p in found.items() if set(p) - {"combined"})
    if len(views) <= 1:
        return views[0] if views else None
    panel = nuke.Panel("Cycles Recomp")
    panel.addEnumerationPulldown("View Layer", " ".join(views))
    if not panel.show():
        return False
    return panel.value("View Layer")


def _shuffle(source, layer, name):
    node = nuke.nodes.Shuffle(name=name, inputs=[source])
    node["in"].setValue(layer)
    node["label"].setValue(layer)
    return node


def _grade(source, key):
    node = nuke.nodes.Grade(name="Grade_" + key, inputs=[source])
    node["channels"].setValue("rgb")
    # Los EXR son lineales: no recortar negativos ni valores > 1
    node["black_clamp"].setValue(False)
    node["white_clamp"].setValue(False)
    return node


def _merge(b, a, operation, name):
    node = nuke.nodes.Merge2(name=name, inputs=[b, a])
    node["operation"].setValue(operation)
    node["output"].setValue("rgb")
    return node


def _apply_ao(source, passes, total):
    """Multiplies the Diffuse+Glossy sum by the AO pass (single mix control)."""
    if "ao" not in passes or total is None:
        return total
    ao = _shuffle(source, passes["ao"][0], "Shuffle_ao")
    node = _merge(total, ao, "multiply", "Multiply_AO")
    node["mix"].setValue(0)  # 0 = rebuild matches Combined; raise to apply AO
    return node


def _neutral_rebuild(source, passes):
    """Rebuild without grades, used to compute the residual (own branch)."""
    total = None
    for title, lights, color in BLOCKS:
        block = None
        for key in lights:
            if key not in passes:
                continue
            node = _shuffle(source, passes[key][0], "Neutral_" + key)
            block = node if block is None else _merge(
                block, node, "plus", "NeutralPlus_" + key)
        if block is None:
            continue
        if color in passes:
            node = _shuffle(source, passes[color][0], "Neutral_" + color)
            block = _merge(block, node, "multiply", "NeutralMult_" + title)
        total = block if total is None else _merge(
            total, block, "plus", "NeutralSum_" + title)
    return total


def _add_controls(group, grades, has_combined, has_ao=False):
    for title, _, _ in BLOCKS:
        keys = [k for k in grades if k in _block_keys(title)]
        if not keys:
            continue
        group.addKnob(nuke.Tab_Knob("tab_" + title, title))
        for key in keys:
            group.addKnob(nuke.Text_Knob("div_" + key, LABELS[key]))
            for knob, label in GRADE_KNOBS:
                link = nuke.Link_Knob(key + "_" + knob, label)
                link.makeLink(grades[key].name(), knob)
                group.addKnob(link)

    if has_ao:
        group.addKnob(nuke.Tab_Knob("tab_ao", "AO"))
        ao_mix = nuke.Link_Knob("ao_mix", "AO mix")
        ao_mix.makeLink("Multiply_AO", "mix")
        group.addKnob(ao_mix)

    group.addKnob(nuke.Tab_Knob("tab_output", "Output"))
    view = nuke.Link_Knob("view_output", "view")
    view.makeLink("Switch_output", "which")
    group.addKnob(view)
    group.addKnob(nuke.Text_Knob(
        "help_view", "",
        "0 = rebuild   1 = original Combined   2 = difference"
        if has_combined else "No Combined pass: rebuild only (0)"))
    if has_combined:
        residual = nuke.Link_Knob("residual", "recover residual")
        residual.makeLink("Residual_gate", "value")
        group.addKnob(residual)


def _block_keys(title):
    for name, lights, color in BLOCKS:
        if name == title:
            return lights + ([color] if color else [])
    return []


SQUARE_CONNECTIONS = True   # False = plain diagonal lines, no Dot nodes
NODE_DX = 140   # horizontal spacing between node columns
NODE_W, NODE_H = 80, 22   # fallback node size (used if Nuke can't tell us)
DOT = 12        # size of a Dot node
TRACK = 16      # vertical spacing between parallel connection lines


def _size(node):
    try:
        w, h = node.screenWidth(), node.screenHeight()
    except Exception:
        w = h = 0
    return (w or NODE_W, h or NODE_H)


def _arrow_dx(rank, count, width):
    """Horizontal offset of an input arrow from the centre of its node."""
    if count < 2:
        return 0
    return (rank - (count - 1) / 2.0) * (width / float(count))


def _layout(nodes):
    """Top-down layout with square connections.

    Input on top, Output at the bottom. Every node sits as close as possible
    below the node that feeds it and, when it has several inputs, centered
    under them. Connections that are not already vertical are routed with
    Dot nodes: one Dot under the source (the bus) and one Dot above each
    destination, joined by a horizontal line, so every line is horizontal or
    vertical.
    """
    by_name = dict((n.name(), n) for n in nodes)
    size = dict((k, _size(n)) for k, n in by_name.items())
    ins = {}
    kids = dict((k, []) for k in by_name)
    edges = []   # (source, destination, input slot, rank, connected inputs)
    for name, node in by_name.items():
        conn = []
        for i in range(node.inputs()):
            src = node.input(i)
            if src is not None and src.name() in by_name:
                conn.append((i, src.name()))
        ins[name] = [s for _, s in conn]
        for rank, (slot, s) in enumerate(conn):
            edges.append((s, name, slot, rank, len(conn)))
            kids[s].append(name)

    # Depth from the top (longest path from the Input)
    asap = {}

    def depth(name):
        if name not in asap:
            asap[name] = 1 + max([depth(i) for i in ins[name]] or [-1])
        return asap[name]

    bottom = max(depth(k) for k in by_name)

    # Place every node as close as possible to the node that uses it
    level = {}

    def lowest(name):
        if name not in level:
            if kids[name]:
                level[name] = min(lowest(c) for c in kids[name]) - 1
            else:
                level[name] = bottom
        return level[name]

    for k in by_name:
        lowest(k)

    # Columns: leaves (the Shuffles) get consecutive columns, left to right,
    # in the order the Merges consume them. Everything else is centered
    # under its inputs.
    x = {}
    visited = set()
    column = [0]

    def place(name):
        if name in visited:
            return
        visited.add(name)
        for i in ins[name]:
            place(i)
        if not ins[name]:
            return  # the Input is placed last, over its children
        known = [x[i] for i in ins[name] if i in x]
        if known:
            x[name] = sum(known) / float(len(known))
        else:
            x[name] = column[0] * NODE_DX
            column[0] += 1

    for k in sorted(by_name, key=lambda n: level[n], reverse=True):
        if not kids[k]:
            place(k)
    for k in by_name:
        if not ins[k]:
            kid_x = [x[c] for c in kids[k] if c in x]
            x[k] = sum(kid_x) / float(len(kid_x)) if kid_x else 0

    # Push apart nodes that ended up on top of each other
    rows = {}
    for k in by_name:
        rows.setdefault(level[k], []).append(k)
    for names in rows.values():
        names.sort(key=lambda n: x[n])
        for prev, cur in zip(names, names[1:]):
            if x[cur] < x[prev] + NODE_DX:
                x[cur] = x[prev] + NODE_DX

    def centre(k):
        return x[k] + size[k][0] / 2.0

    # Connections that are not vertical need an elbow
    elbows = {}   # source -> [(destination, slot, target x)]
    for s, d, slot, rank, count in edges:
        target = centre(d) + _arrow_dx(rank, count, size[d][0])
        if abs(target - centre(s)) >= 2:
            elbows.setdefault(s, []).append((d, slot, target))

    if not SQUARE_CONNECTIONS:
        elbows = {}

    # Each source gets its own horizontal line (track) below its row, so the
    # lines of neighbouring sources never overlap
    span = {}
    for s, lst in elbows.items():
        xs = [centre(s)] + [t for _, _, t in lst]
        span[s] = (min(xs), max(xs))
    levels = sorted(set(level.values()))
    track = {}
    n_tracks = {}
    for lvl in levels:
        used = []   # per track: list of (lo, hi)
        for s in sorted([s for s in elbows if level[s] == lvl],
                        key=lambda s: span[s]):
            lo, hi = span[s]
            t = 0
            while t < len(used) and any(
                    lo <= h + DOT and l - DOT <= hi for l, h in used[t]):
                t += 1
            if t == len(used):
                used.append([])
            used[t].append((lo, hi))
            track[s] = t
        n_tracks[lvl] = len(used)

    row_h = max(h for _, h in size.values())
    y_of = {}
    cursor = 0
    for lvl in levels:
        y_of[lvl] = cursor
        cursor += row_h + 50 + n_tracks[lvl] * TRACK

    for k, node in by_name.items():
        node.setXYpos(int(x[k]), int(y_of[level[k]]))

    # Dots: one under the source, one above each destination
    for s, lst in elbows.items():
        line_y = y_of[level[s]] + row_h + 18 + track[s] * TRACK
        bus = nuke.nodes.Dot(inputs=[by_name[s]])
        bus.setXYpos(int(centre(s) - DOT / 2.0), int(line_y - DOT / 2.0))
        for d, slot, target in lst:
            elbow = nuke.nodes.Dot(inputs=[bus])
            elbow.setXYpos(int(target - DOT / 2.0), int(line_y - DOT / 2.0))
            by_name[d].setInput(slot, elbow)


def create():
    try:
        read = nuke.selectedNode()
    except ValueError:
        nuke.message("Select the Read node with the multilayer EXR first.")
        return None

    found = find_passes(read.channels())
    view = _choose_view(found)
    if view is False:
        return None
    if view is None:
        print("Channels found:\n" + "\n".join(read.channels()))
        nuke.message("No Cycles passes found. The channel list is "
                     "printed in the Script Editor.")
        return None
    passes = found[view]
    if not any(k in passes for _, lights, _ in BLOCKS for k in lights):
        nuke.message("This View Layer has no light passes.")
        return None

    # Deselecciona todo para que Nuke no autoconecte el Group
    for node in nuke.selectedNodes():
        node["selected"].setValue(False)

    group = nuke.nodes.Group(name="CyclesRecomp1", inputs=[read])
    group["label"].setValue(view)
    grades = {}
    shuffles = {}
    warnings = []

    group.begin()
    try:
        source = nuke.nodes.Input(name="EXR")
        total = None
        ao_done = False

        for title, lights, color in BLOCKS:
            if title not in ("Diffuse", "Glossy") and not ao_done:
                total, ao_done = _apply_ao(source, passes, total), True
            lights_found = [k for k in lights if k in passes]
            if not lights_found:
                if color in passes:
                    warnings.append(title + ": color pass found but light passes are missing")
                continue
            for key in lights:
                if key not in passes and title != "SSS":
                    warnings.append("Missing " + LABELS[key])

            block = None
            for key in lights_found + ([color] if color in passes else []):
                layer = passes[key][0]
                shuffle = _shuffle(source, layer, "Shuffle_" + key)
                shuffles[key] = shuffle
                grades[key] = _grade(shuffle, key)
                if key == color:
                    block = _merge(block, grades[key], "multiply",
                                   "Multiply_" + title)
                elif block is None:
                    block = grades[key]
                else:
                    block = _merge(block, grades[key], "plus",
                                   "Plus_%s" % key)
            if color and color not in passes:
                warnings.append("Missing " + LABELS[color] + " (light not multiplied by color)")

            total = block if total is None else _merge(
                total, block, "plus", "Plus_" + title)

        if not ao_done:
            total = _apply_ao(source, passes, total)

        has_combined = "combined" in passes
        if has_combined:
            layer = passes["combined"][0]
            combined = _shuffle(source, layer, "Shuffle_combined")
            # residual = Combined - recomposicion SIN grades
            neutral = _neutral_rebuild(source, passes)
            residual = _merge(neutral, combined, "minus", "Residual")
            gate = nuke.nodes.Multiply(name="Residual_gate", inputs=[residual])
            gate["channels"].setValue("rgb")
            gate["value"].setValue(0)
            total = _merge(total, gate, "plus", "Plus_residual")
            difference = _merge(total, combined, "difference", "Difference")
            switch = nuke.nodes.Switch(name="Switch_output",
                                       inputs=[total, combined, difference])
        else:
            switch = nuke.nodes.Switch(name="Switch_output", inputs=[total])

        # Conserva alpha y todos los layers originales (Depth, Cryptomatte...)
        copy = nuke.nodes.Copy(name="Copy_rgb", inputs=[source, switch])
        for i, chan in enumerate(("red", "green", "blue")):
            copy["from%d" % i].setValue("rgba." + chan)
            copy["to%d" % i].setValue("rgba." + chan)
        if has_combined:
            alpha = nuke.nodes.Copy(name="Copy_alpha", inputs=[copy, combined])
            alpha["from0"].setValue("rgba.alpha")
            alpha["to0"].setValue("rgba.alpha")
            copy = alpha
        nuke.nodes.Output(name="Output1", inputs=[copy])
        _layout(nuke.allNodes())
    finally:
        group.end()

    _add_controls(group, grades, has_combined, "ao" in passes)
    group.setXYpos(read.xpos(), read.ypos() + 150)
    if warnings:
        nuke.message("Recomp created with warnings:\n" + "\n".join(warnings))
    return group


if __name__ == "__main__":
    create()
