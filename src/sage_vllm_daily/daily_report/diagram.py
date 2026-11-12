"""Fill A/V/P labels in the immutable master; standard library only."""

import argparse
import copy
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", NS)
_LABEL = re.compile(r"([AVP])([1-9][0-9]*)")
_DISPLAY_LABEL = re.compile(r"([AVP])([1-9][0-9]*)(?:–\1([1-9][0-9]*))?")
# Fixed positions; these never come from model output.
SLOTS = {
    "startup": (1150, [142], 1600, 40),
    "scheduling": (1150, [460], 1600, 40),
    "prefill": (1150, [710, 765], 1600, 40),
    "pd_transfer": (1665, [940], 620, 40),
    "decode": (690, [1220, 1285], 700, 40),
    "speculative": (1610, [1220, 1285], 700, 40),
    "output_return": (1150, [1616], 1600, 40),
    "resource_reclaim": (1150, [1930], 1600, 40),
}


def weighted_width(s, size):
    return sum(1 if ord(c) > 127 else 0.66 for c in s) * size


def compact_labels(labels):
    ranges = []
    for label in labels:
        prefix, raw_number = _LABEL.fullmatch(label).groups()
        number = int(raw_number)
        if ranges and ranges[-1][0] == prefix and number == ranges[-1][2] + 1:
            ranges[-1][2] = number
        else:
            ranges.append([prefix, number, number])
    return [
        f"{prefix}{first}" if first == last else f"{prefix}{first}–{prefix}{last}"
        for prefix, first, last in ranges
    ]


def expand_display_labels(tokens, limit):
    """Verify compact ranges against a bounded number of actual entries."""
    labels = []
    for token in tokens:
        match = _DISPLAY_LABEL.fullmatch(token)
        if not match:
            raise ValueError("Invalid displayed diagram number")
        prefix, first, last = match.groups()
        start, end = int(first), int(last or first)
        if end < start or len(labels) + end - start + 1 > limit:
            raise ValueError("Diagram range differs from delivered positions")
        labels.extend(f"{prefix}{number}" for number in range(start, end + 1))
    return labels


def rows_for(value, slot):
    if not isinstance(value, list):
        raise ValueError(slot + ": expected an array")
    if value and all(isinstance(x, list) for x in value):
        rows = value
    elif all(isinstance(x, str) for x in value):
        rows = [value] if value else []
    else:
        raise ValueError(slot + ": use labels or an array of label rows")
    labels = [x for row in rows for x in row]
    if any(not isinstance(x, str) or not _LABEL.fullmatch(x) for x in labels):
        raise ValueError(slot + ": invalid A/V/P label")
    if len(labels) != len(set(labels)):
        raise ValueError(slot + ": duplicate label within one position")
    _, ys, width, size = SLOTS[slot]
    if len(rows) == 1 and len(ys) > 1 and len(labels) > 5:
        split = len(labels) // 2
        rows = [labels[:split], labels[split:]]
    if len(rows) > len(ys):
        raise ValueError(slot + ": too many text rows; master was not modified")
    if all(weighted_width("  ".join(row), size) <= width for row in rows):
        return rows
    # Preserve the same sequence and font size, using ranges only on crowded days.
    wrapped = [[]]
    for label in compact_labels(labels):
        if weighted_width("  ".join([*wrapped[-1], label]), size) > width:
            wrapped.append([])
        wrapped[-1].append(label)
    if len(wrapped) > len(ys) or any(
        weighted_width("  ".join(row), size) > width for row in wrapped
    ):
        raise ValueError(slot + ": labels do not fit the fixed area; master was not modified")
    return wrapped


def static_tree(root):
    root = copy.deepcopy(root)
    for slot in SLOTS:
        target = root.find('.//*[@id="ids-' + slot + '"]')
        if target is None:
            raise ValueError("Missing master slot: " + slot)
        target.text = None
        for child in list(target):
            target.remove(child)
    return ET.tostring(root, encoding="unicode")


def fill(master, numbers, output):
    master, numbers, output = map(Path, (master, numbers, output))
    if output.resolve() in {master.resolve(), numbers.resolve()}:
        raise ValueError("Output must not overwrite the master or input")
    if output.exists():
        raise ValueError("Output exists; choose a new file name")
    values = json.loads(numbers.read_text(encoding="utf-8-sig"))
    if not isinstance(values, dict) or set(values) - set(SLOTS):
        raise ValueError("Unknown diagram position")
    tree = ET.parse(master)
    root = tree.getroot()
    before = static_tree(root)
    for slot, (x, ys, width, size) in SLOTS.items():
        rows = rows_for(values.get(slot, []), slot)
        target = root.find('.//*[@id="ids-' + slot + '"]')
        target.text = None
        for child in list(target):
            target.remove(child)
        for row, y in zip(rows, ys):
            child = ET.SubElement(target, "{" + NS + "}tspan", {"x": str(x), "y": str(y)})
            child.text = "  ".join(row)
    if before != static_tree(root):
        raise AssertionError("Fixed diagram content changed")
    output.parent.mkdir(parents=True, exist_ok=True)
    tree.write(output, encoding="utf-8", xml_declaration=True)
    print("Saved " + str(output) + "; fixed nodes, text and connections unchanged.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--master", type=Path, required=True)
    p.add_argument("--numbers", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    fill(args.master, args.numbers, args.output)


def rasterize(svg, output, *, font_files=None):
    """Use the same master with explicitly available CJK fonts; never redraw."""
    import os

    import resvg_py

    candidates = [
        Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
        Path("/mnt/c/Windows/Fonts/msyh.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ]
    fonts = [str(f) for f in (font_files or [p for p in candidates if p.is_file()])]
    if not fonts or any(not Path(f).is_file() for f in fonts):
        raise ValueError("diagram requires a CJK font file; pass --font-file")
    Path(output).write_bytes(
        resvg_py.svg_to_bytes(
            svg_path=str(svg), font_files=fonts, sans_serif_family="Microsoft YaHei"
        )
    )
    return [Path(f).name for f in fonts]
