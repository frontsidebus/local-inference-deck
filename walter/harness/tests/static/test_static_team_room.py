"""The room the team control takes (css/v2.css): one box of it scrolls, the planned shape is scaled into the
room it has and is not a second scrolling box inside the first, and it stands beside the list where there is
room. The line of a team's frame in the agent map keeps a rim against the edges that cross it (inspect.css)."""

import re


def _rules(text: str) -> dict[str, str]:
    """selector -> declarations, of the rules outside any @media block (enough for these sheets)."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    plain = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", text)
    out: dict[str, str] = {}
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", plain):
        for selector in selectors.split(","):
            out[selector.strip()] = out.get(selector.strip(), "") + body
    return out


def test_the_planned_shape_is_seen_whole_and_does_not_scroll_inside_the_team_control(static_dir):
    rules = _rules((static_dir / "css" / "v2.css").read_text(encoding="utf-8"))
    body, shape = rules[".comp-team-b"], rules[".team-shape"]
    assert "overflow-y: auto" in body and "max-height" in body, "the control's body is the one box that scrolls"
    assert "flex-wrap: wrap" in body, "the shape goes under the list where there is no room beside it"
    assert "overflow" not in shape and "max-height" not in shape, "no scrolling box inside the scrolling box"
    assert "flex:" in shape and "flex:" in rules[".team-main"]
    # the map's own scroll box is switched off here, and the picture takes the width it is given
    scroll, picture = rules[".team-shape .amap-scroll"], rules[".team-shape .amap-svg"]
    assert "max-height: none" in scroll and "overflow: visible" in scroll
    assert "width: 100%" in picture and "height: auto" in picture


def test_the_line_of_a_frame_has_a_rim_and_lies_in_its_own_layer(static_dir):
    rules = _rules((static_dir / "css" / "inspect.css").read_text(encoding="utf-8"))
    label = rules[".gg-label"]
    assert "paint-order: stroke" in label and "stroke: var(--cp-bg)" in label
    assert ".amap-labels" in rules
    script = (static_dir / "js" / "views" / "agentmap.js").read_text(encoding="utf-8")
    assert "groupLayer, edgeLayer, labelLayer, nodeLayer" in script, "the labels are painted after the edges"
