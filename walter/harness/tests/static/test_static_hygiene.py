"""What the served files may and may not contain (sections 14 and 17).

The page runs under `default-src 'self'` with no inline script or style, builds DOM nodes only, and loads
nothing from another origin. These checks read the files; they do not run them.
"""

import hashlib
import re
from pathlib import Path

import pytest

# Ways to turn a string into markup or code. None may appear in a script, not even in a comment.
BANNED = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
          "createContextualFragment", "DOMParser", "setHTML", "javascript:")
SPEC_FILES = ("index.html", "app.css", "js/main.js", "js/api.js", "js/dom.js", "js/fmt.js", "js/state.js",
              "js/reduce.js", "js/sse.js", "js/md.js", "js/views/sidebar.js", "js/views/chat.js",
              "js/views/transcript.js", "js/views/composer.js", "js/views/admin.js")
# The theme of walter/traces/console/app/static, copied: the fonts byte for byte, the tokens value for value.
FONTS = {
    "inter-latin-wght-normal.woff2": "3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62",
    "jetbrains-mono-latin-wght-normal.woff2": "18be452724bfdc236c074ca94a249a7f41a86752c7d04ab258ce9ed5651f6a7e",
    "orbitron-latin-500-normal.woff2": "c13360768270c65d6c97701b100a88993885671dfdfd2a400aa58ea0195381ea",
    "orbitron-latin-700-normal.woff2": "ee6acc5ad5349018f9ca71fab8118144160e110838931874150a1ac3f97db38d",
    "orbitron-latin-900-normal.woff2": "ce87e6a1b1955bbc7b1d2d1c30fb5b53af5e34edb5b93a33e28068054892ef74",
    "LICENSE-inter.txt": "3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345",
    "LICENSE-jetbrains-mono.txt": "403581b69dac5cff4079205e01c6b467e56af449ecbd7247693ddb1baafa005b",
    "LICENSE-orbitron.txt": "075b0137b7a19be521031442001478342ebafc1923f01092b8dc51afc4341041",
}
TOKENS = {
    "--cp-bg": "#07070d", "--cp-panel": "#0f0f1a", "--cp-panel-2": "#161627", "--cp-border": "#2a2a45",
    "--cp-text": "#e6e6f0", "--cp-muted": "#8a8aa8", "--cp-cyan": "#00f0ff", "--cp-magenta": "#ff2a6d",
    "--cp-yellow": "#fcee0a", "--cp-green": "#39ff14", "--cp-red": "#ff3b3b", "--cp-purple": "#b026ff",
}
EXTERNAL = re.compile(r"(?:[a-z][a-z0-9+.-]*:)?//[a-z0-9\[]", re.I)   # scheme://host and //host
IMPORT = re.compile(r"""^(?:import|export)\b[^;\n]*?(["'])([^"'\n]+)\1;?\s*$""", re.M)
SERVED = (".html", ".css", ".js", ".svg", ".woff2", ".txt")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_static_spec_files_exist(static_dir):
    missing = [name for name in SPEC_FILES if not (static_dir / name).is_file()]
    assert not missing, missing


def test_static_only_expected_kinds_of_file(static_dir):
    odd = [str(p.relative_to(static_dir)) for p in static_dir.rglob("*") if p.is_file() and p.suffix not in SERVED]
    assert not odd, odd
    assert not list(static_dir.rglob("package.json")), "no build step, no package file"


def test_static_no_markup_or_code_from_strings(static_dir, scripts):
    for path in [*scripts, static_dir / "index.html"]:
        text = _text(path)
        for word in BANNED:
            assert word not in text, f"{path.name}: {word}"
        assert not re.search(r"\beval\b", text), f"{path.name}: eval"
        assert not re.search(r"\bFunction\s*\(", text), f"{path.name}: Function("
        assert not re.search(r"set(?:Timeout|Interval)\(\s*[\"'`]", text), f"{path.name}: a timer with a string"


def test_static_scripts_build_no_forms_and_set_no_inline_style(scripts):
    # form-action is 'none'; a style attribute would need 'unsafe-inline'
    for path in scripts:
        text = _text(path)
        assert not re.search(r"""el\(\s*["']form["']""", text), f"{path.name}: a form element"
        assert not re.search(r"""setAttribute\(\s*["']style["']""", text), f"{path.name}: a style attribute"
        assert not re.search(r"""["']style["']\s*:""", text), f"{path.name}: a style attribute"
        assert ".cssText" not in text, f"{path.name}: cssText"
        assert not re.search(r"""createElement\(\s*["'](?:script|style|iframe|object|embed|img|link)["']""", text), path.name


def test_static_dom_helper_has_an_attribute_allow_list(static_dir, scripts):
    dom = _text(static_dir / "js" / "dom.js")
    listed = re.search(r"const ALLOWED_ATTR = new Set\(\[(.*?)\]\);", dom, re.S)
    assert listed, "no allow-list"
    allowed = set(re.findall(r'"([^"]+)"', listed.group(1)))
    assert not {a for a in allowed if a.startswith("on")}, "an event handler attribute"
    assert not allowed & {"style", "href", "src", "srcset", "action", "formaction", "srcdoc", "xlink:href", "ping",
                          "background", "poster", "data", "code", "codebase", "http-equiv", "content", "is"}
    assert 'if (!ALLOWED_ATTR.has(k) && !ALLOWED_PREFIX.test(k)) throw new Error("attribute not allowed: " + k);' in dom
    assert "const ALLOWED_PREFIX = /^(?:aria|data)-[a-z0-9-]+$/;" in dom
    # every attribute a view names in an element literal is on the list (the node suites run most of them)
    named = set()
    for path in scripts:
        for body in re.findall(r"""\bel\(\s*"[a-z0-9]+",\s*\{([^{}]*)\}""", _text(path)):
            body = re.sub(r"\.\.\.[A-Za-z_.]+", "", body)
            named |= set(re.findall(r"""(?:^|,)\s*"?([A-Za-z-]+)"?\s*:""", body))
    named -= {"class", "text"}
    assert named, "no attributes found"
    bad = {n for n in named if n not in allowed and not re.fullmatch(r"(?:aria|data)-[a-z0-9-]+", n)}
    assert not bad, bad
    # the only places that give an anchor its address check for https (or an in-app route) first
    for path in (static_dir / "js").rglob("*.js"):
        text = _text(path)
        if ".href =" in text:
            assert path.name in ("dom.js", "md.js"), f"{path.name} sets an href itself"
    assert 'url.protocol === "https:"' in _text(static_dir / "js" / "md.js")
    assert 'url.protocol !== "https:"' in dom


def test_static_index_has_no_inline_script_style_or_handler(static_dir):
    html = _text(static_dir / "index.html")
    scripts_ = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S | re.I)
    assert scripts_, "no script"
    for attrs, body in scripts_:
        assert re.search(r'\bsrc="/static/[^"]+"', attrs), "a script without src"
        assert 'type="module"' in attrs
        assert not body.strip(), "inline script"
    assert not re.search(r"<style\b", html, re.I)
    assert not re.search(r"\sstyle\s*=", html, re.I)
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)
    assert not re.search(r"<(?:img|iframe|object|embed|form|base)\b", html, re.I)


@pytest.mark.parametrize("name", ["index.html", "app.css"])
def test_static_no_external_url(static_dir, name):
    text = _text(static_dir / name)
    found = EXTERNAL.findall(text)
    assert not found, found
    assert "data:" not in text, "data: is not in the policy"
    assert "@import" not in text


def test_static_scripts_name_no_other_origin(static_dir, scripts):
    for path in scripts:
        for line in _text(path).splitlines():
            for m in re.finditer(r"https?://[^\s\"'`)]*", line):
                raise AssertionError(f"{path.name}: {m.group(0)}")
    # the icon is an SVG file, whose namespace is the one URL in the tree; it loads nothing
    icon = _text(static_dir / "favicon.svg")
    assert EXTERNAL.findall(icon) == ["http://w"], "only the SVG namespace"
    assert "<script" not in icon and "href" not in icon and " on" not in icon


def test_static_every_referenced_file_exists(static_dir, scripts):
    html = _text(static_dir / "index.html")
    refs = re.findall(r'\b(?:href|src)="([^"#][^"]*)"', html)
    assert refs
    for ref in refs:
        assert ref.startswith("/static/"), f"index.html: {ref}"
        assert (static_dir / ref[len("/static/"):]).is_file(), f"index.html: {ref}"
    css = _text(static_dir / "app.css")
    urls = re.findall(r"url\(\s*[\"']?([^\"')]+)[\"']?\s*\)", css)
    assert len(urls) >= 5
    for ref in urls:
        assert ref.startswith("/static/fonts/"), f"app.css: {ref}"
        assert (static_dir / ref[len("/static/"):]).is_file(), f"app.css: {ref}"
    for path in scripts:
        assert not re.search(r"\bimport\s*\(", _text(path)), f"{path.name}: a dynamic import"
        for _, spec in IMPORT.findall(_text(path)):
            assert spec.startswith("."), f"{path.name}: import of {spec}"
            assert (path.parent / spec).resolve().is_file(), f"{path.name}: {spec}"
            assert static_dir in (path.parent / spec).resolve().parents, f"{path.name}: {spec} leaves static/"


def test_static_every_script_is_reachable_from_main(static_dir, scripts):
    seen, todo = set(), [static_dir / "js" / "main.js"]
    while todo:
        path = todo.pop().resolve()
        if path in seen:
            continue
        seen.add(path)
        todo.extend(path.parent / spec for _, spec in IMPORT.findall(_text(path)))
    assert {p.resolve() for p in scripts} == seen


def test_static_ids_the_scripts_look_up_are_in_the_page(static_dir, scripts):
    html = _text(static_dir / "index.html")
    ids = set(re.findall(r'\bid="([^"]+)"', html))
    wanted = set()
    for path in scripts:
        wanted |= set(re.findall(r"""\$\(\s*["']#([A-Za-z0-9_-]+)["']""", _text(path)))
    assert wanted, "main.js looks nothing up"
    assert wanted <= ids, wanted - ids
    assert {"view", "sidebar", "banner", "budget-pill", "status-pill", "viewer"} <= ids
    assert "SPARK<span class=\"slash\">//</span>HARNESS" in html


def test_static_fonts_and_licences(static_dir):
    fonts = static_dir / "fonts"
    assert {p.name for p in fonts.iterdir()} == set(FONTS)
    for name, digest in FONTS.items():
        assert hashlib.sha256((fonts / name).read_bytes()).hexdigest() == digest, name
    css = _text(static_dir / "app.css")
    for name in FONTS:
        if name.endswith(".woff2"):
            assert f'url("/static/fonts/{name}")' in css, name


def test_static_theme_tokens(static_dir):
    css = _text(static_dir / "app.css")
    for name, value in TOKENS.items():
        assert re.search(rf"{re.escape(name)}:\s*{re.escape(value)};", css), name
    for family in ('"Orbitron"', '"Inter"', '"JetBrains Mono"'):
        assert family in css
    assert "color-scheme: dark" in css
    assert "expression(" not in css and "behavior:" not in css


def test_static_classes_used_by_the_views_are_styled(static_dir, scripts):
    """A class a view sets and the style sheet never mentions is a typo on one side or the other."""
    css = _text(static_dir / "app.css")
    styled = set(re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)", css))
    used = set()
    for path in scripts:
        for value in re.findall(r"""class:\s*"([^"]+)\"""", _text(path)):
            used |= set(value.split())
    used = {c for c in used if not c.endswith("-")}
    unstyled = sorted(used - styled)
    assert not unstyled, unstyled


def _css_rules(css: str) -> list[tuple[str, str, dict[str, str]]]:
    """(media query or "", selector, declarations) in source order; at-rules other than @media are left out."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    out: list[tuple[str, str, dict[str, str]]] = []

    def block(text: str, media: str) -> None:
        at = 0
        while (start := text.find("{", at)) >= 0:
            depth, end = 1, start + 1
            while depth:
                depth += {"{": 1, "}": -1}.get(text[end], 0)
                end += 1
            head, body = " ".join(text[at:start].split()), text[start + 1:end - 1]
            if head.startswith("@media"):
                block(body, head[len("@media"):].strip())
            elif not head.startswith("@"):
                pairs = (d.partition(":") for d in body.split(";"))
                declarations = {k.strip(): v.strip() for k, _, v in pairs if k.strip()}
                out.extend((media, selector.strip(), declarations) for selector in head.split(","))
            at = end

    block(css, "")
    return out


def _media_applies(query: str, width: int, height: int) -> bool:
    """Width and height conditions in px, joined by `and` and `,`. Any other feature counts as not met."""
    def feature(text: str) -> bool:
        m = re.fullmatch(r"\(\s*(max|min)-(width|height)\s*:\s*(\d+)px\s*\)", text.strip())
        if not m:
            return False
        have = width if m.group(2) == "width" else height
        return have <= int(m.group(3)) if m.group(1) == "max" else have >= int(m.group(3))
    return any(all(feature(part) for part in alternative.split(" and ")) for alternative in query.split(","))


def _styles_at(static_dir, width: int, height: int):
    """selector -> its declarations in a window of that size (source order decides; every selector the
    checks below ask for has one specificity in the sheet)."""
    rules = _css_rules(_text(static_dir / "app.css"))

    def of(selector: str) -> dict[str, str]:
        style: dict[str, str] = {}
        for media, sel, declarations in rules:
            if sel == selector and (not media or _media_applies(media, width, height)):
                style.update(declarations)
        assert style, f"no rule for {selector}"
        return style
    return of


def _has_rule(static_dir, selector: str, size) -> bool:
    return any(sel == selector and (not media or _media_applies(media, *size))
               for media, sel, _ in _css_rules(_text(static_dir / "app.css")))


def test_static_css_reader_reads_media_queries():
    rules = _css_rules("/* a { x: y } */ @font-face { src: url(a) } .a, .b > c { k: v; w: 1px 2px } "
                       "@media (max-width: 600px), (max-width: 900px) and (max-height: 600px) { .a { k: z } }")
    assert rules == [("", ".a", {"k": "v", "w": "1px 2px"}), ("", ".b > c", {"k": "v", "w": "1px 2px"}),
                     ("(max-width: 600px), (max-width: 900px) and (max-height: 600px)", ".a", {"k": "z"})]
    query = rules[-1][0]
    assert _media_applies(query, 390, 844) and _media_applies(query, 844, 390)
    assert not _media_applies(query, 844, 700) and not _media_applies(query, 1440, 390)
    assert not _media_applies("(prefers-reduced-motion: reduce)", 390, 844)


@pytest.mark.parametrize("size", [(320, 568), (390, 844), (768, 1024), (1440, 1000)])
def test_static_header_cannot_widen_the_page(static_dir, size):
    """A flex item is never narrower than its content unless min-width says so, and a pill is one line of
    text: without min-width 0 on the group, the pill and its text, the budget pill ran 55 px past a 390 px
    window and the whole page scrolled sideways. The model picker of the composer is the same case.
    (A style sheet is read here, not laid out: tests/static has no browser. The sizes were measured by hand.)"""
    of = _styles_at(static_dir, *size)
    assert "wrap" in of(".top-row")["flex-wrap"] and "wrap" in of(".top-right")["flex-wrap"]
    for selector in (".top-right", ".pill", ".pill-text"):
        assert of(selector)["min-width"] == "0", selector
    assert of(".top-right")["max-width"] == "100%" and of(".pill")["max-width"] == "100%"
    assert of(".pill-dot")["flex"] == "none"
    assert of(".comp-model")["min-width"] == "0" and of(".comp-model")["max-width"] == "100%"
    assert of(".comp-model select")["min-width"] == "0"
    assert of("body")["overflow"] == "hidden"


@pytest.mark.parametrize("size", [(320, 568), (360, 640), (390, 844), (768, 1024), (1440, 1000)])
def test_static_model_picker_is_not_capped_below_its_label(static_dir, size):
    """A closed select cuts the text that does not fit it. The picker was capped at 46ch, padding and arrow
    included, and "Claude Fable 5.2 · $8 in / $40 out per Mtok" lost "tok" at 1440 px and " Mtok" at 390 px.
    So: no cap of its own (it is as wide as its longest option, and no wider than its row), and at phone
    width the whole row, without the caption beside it. views.test.mjs holds the option texts to the number
    of characters that then fits a window 360 px wide."""
    of = _styles_at(static_dir, *size)
    picker = of(".comp-model select")
    assert picker["max-width"] in ("100%", "none") and "width" not in picker
    if size[0] <= 600:
        assert of(".comp-model")["flex"] == "1 1 100%" and picker["flex"] == "1 1 auto"
        assert of(".comp-model .cls")["display"] == "none"
    else:
        assert picker["max-width"] == "100%" and "flex" not in picker
        assert not _has_rule(static_dir, ".comp-model .cls", size), "the caption is hidden at phone width only"


@pytest.mark.parametrize("size", [(320, 568), (360, 640), (390, 844), (412, 915)])
def test_static_phone_layout_leaves_the_transcript_its_height(static_dir, size):
    """At phone width the page is one column. The list of conversations must not take a share of the height
    there (it took 26%, and with the header and the composer left about 50 px for the transcript): it is one
    strip that scrolls sideways. The pill text wraps instead of being cut, and the chat head stays one row."""
    of = _styles_at(static_dir, *size)
    assert of(".shell")["flex-direction"] == "column"
    assert of(".sidebar")["max-height"] == "none" and of(".sidebar")["overflow-x"] == "auto"
    assert of(".sidebar")["overflow-y"] == "hidden"
    assert of(".side")["flex-direction"] == "row" and of(".side")["width"] == "max-content"
    assert of(".conv-list")["display"] == "flex" and of(".conv")["flex"] == "none"
    assert of(".pill")["white-space"] == "normal" and of(".pill-text")["overflow"] == "visible"
    assert of(".top-right")["flex"] == "1 1 100%"
    assert of(".brand-sub")["display"] == "none"
    assert of(".chat-head")["flex-wrap"] == "nowrap" and of(".chat-tools")["flex"] == "none"
    assert of(".comp-model")["flex"] == "1 1 100%" and of(".comp-model select")["max-width"] == "none"
    assert int(of(".comp-text")["height"].removesuffix("px")) <= 62
    assert of(".chat-scroll")["flex"] == "1 1 auto" and of(".chat-scroll")["min-height"] == "0"


def test_static_desktop_layout_is_untouched_by_the_phone_rules(static_dir):
    of = _styles_at(static_dir, 1440, 1000)
    assert "flex-direction" not in of(".shell")
    assert of(".sidebar")["width"] == "290px" and "max-height" not in of(".sidebar")
    assert of(".side")["flex-direction"] == "column"
    assert of(".pill")["white-space"] == "nowrap" and of(".pill-text")["text-overflow"] == "ellipsis"
    assert "display" not in of(".brand-sub") and "height" not in of(".comp-text")
    tablet = _styles_at(static_dir, 768, 1024)
    assert tablet(".shell")["flex-direction"] == "column" and tablet(".sidebar")["max-height"] == "26vh"
    assert tablet(".side")["flex-direction"] == "column"
    sideways = _styles_at(static_dir, 844, 390)        # a phone on its side: short, so the strip again
    assert sideways(".side")["flex-direction"] == "row" and sideways(".sidebar")["max-height"] == "none"
    assert sideways(".pill")["white-space"] == "nowrap"


def test_static_admin_status_line_stays_in_view(static_dir):
    """Connections is many screens long. The line that answers a change to a listed server sticks to the top
    of the scrolling page (views.test.mjs checks that it is not an item of the page's grid, where it could
    not leave its row), and the onboarding form has its own line (also there)."""
    of = _styles_at(static_dir, 1440, 1000)
    bar = of(".status-bar")
    assert bar["position"] == "sticky" and bar["top"] == "0" and int(bar["z-index"]) > 0
    assert bar["background"] == "var(--cp-panel-2)", "opaque: the list scrolls under it"
    assert of(".status-bar:empty")["display"] == "none"
    assert "display" not in of(".conn")
    assert of("main.view-admin")["overflow-y"] == "auto"


def test_static_limits_match_contracts(static_dir):
    import web_harness.contracts as contracts

    composer = _text(static_dir / "js" / "views" / "composer.js")
    assert f"TEXT_CHARS = {int(contracts.limit('USER_TEXT_CHARS'))};" in composer
    assert f"TEXT_BYTES = {int(contracts.limit('USER_TEXT_BYTES'))};" in composer
    sse = _text(static_dir / "js" / "sse.js")
    assert "RETRY_MS = 2000;" in sse
    state = _text(static_dir / "js" / "state.js")
    assert contracts.ID_RE.pattern == r"^[ctrmka]_[0-9a-f]{16}$" and "/^c_[0-9a-f]{16}$/" in state
