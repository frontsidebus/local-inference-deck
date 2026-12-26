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
              "js/reduce.js", "js/sse.js", "js/md.js", "js/words.js", "js/views/sidebar.js", "js/views/chat.js",
              "js/views/transcript.js", "js/views/composer.js", "js/views/admin.js",
              "css/inspect.css", "css/v2.css", "css/files.css")
# The style sheets the page links after app.css, in that order (16.3): the cascade of the layout checks.
SHEETS = ("app.css", "css/inspect.css", "css/v2.css", "css/files.css")
# dom.svg (16.3): what a drawing may be made of, and what must never be on either list.
SVG_TAGS = {"svg", "g", "path", "rect", "circle", "line", "polyline", "polygon", "text", "tspan", "title", "desc"}
SVG_ATTR = {"viewBox", "preserveAspectRatio", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "width",
            "height", "d", "points", "transform", "dx", "dy", "text-anchor", "role", "tabindex", "focusable", "id",
            "class", "text"}
SVG_BANNED_TAGS = {"a", "use", "image", "foreignObject", "script", "style", "animate", "set", "marker", "pattern"}
SVG_BANNED_ATTR = {"href", "xlink:href", "style", "fill", "stroke"}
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
# A view of another module is loaded where it is opened, through a loader a test can replace (16.2):
# `load = (path) => import(path)`. The path it is given is a string literal that names a script.
DYNAMIC_IMPORT = re.compile(r"\bimport\s*\(")
LOADER = re.compile(r"\(\s*([A-Za-z_$][\w$]*)\s*\)\s*=>\s*import\(\s*\1\s*\)")
SCRIPT_PATH = re.compile(r"""(["'`])((?:\.{1,2}/|/static/js/)[A-Za-z0-9_./-]+\.js)\1""")
SERVED = (".html", ".css", ".js", ".svg", ".woff2", ".txt")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _all_css(static_dir: Path) -> str:
    """Every style sheet, in the order the page links them."""
    return "\n".join(_text(static_dir / name) for name in SHEETS)


def _script_refs(static_dir: Path, path: Path) -> list[Path]:
    """The scripts a script names: its static imports, and the paths it hands to a loader. A loader's path
    is relative to the file that holds the `import()`, which is the same file or main.js."""
    text = _text(path)
    out = [(path.parent / spec).resolve() for _, spec in IMPORT.findall(text)]
    for _, spec in SCRIPT_PATH.findall(text):
        if spec.startswith("/static/"):
            out.append((static_dir / spec[len("/static/"):]).resolve())
            continue
        here, top = (path.parent / spec).resolve(), (static_dir / "js" / spec).resolve()
        out.append(here if here.is_file() or not top.is_file() else top)
    return out


def test_static_spec_files_exist(static_dir):
    missing = [name for name in SPEC_FILES if not (static_dir / name).is_file()]
    assert not missing, missing


def test_static_page_links_every_style_sheet_in_order(static_dir, sheets):
    """The checks below read every sheet under static/ wherever they read app.css: so every sheet there is
    one the page links, and the order of the links is the order the layout checks cascade in."""
    html = _text(static_dir / "index.html")
    linked = re.findall(r'<link rel="stylesheet" href="/static/([^"]+)">', html)
    assert tuple(linked) == SHEETS, linked
    assert {str(p.relative_to(static_dir)) for p in sheets} == set(SHEETS), "a style sheet the page does not link"
    assert sheets[0] == static_dir / "app.css"


def test_static_page_holds_the_svg_namespace_element(static_dir, scripts):
    """dom.svg reads the namespace from one hidden, empty element of the page; no script holds the URL."""
    html = _text(static_dir / "index.html")
    assert html.count("<svg") == 1
    assert '<svg id="svg-ns" aria-hidden="true" class="hidden"></svg>' in html
    assert "xmlns" not in html
    assert re.search(r"^\.hidden \{ display: none !important; \}$", _text(static_dir / "app.css"), re.M)
    dom = _text(static_dir / "js" / "dom.js")
    assert '$("#svg-ns")' in dom and ".namespaceURI" in dom
    for path in scripts:
        text = _text(path)
        assert "w3.org" not in text and "xmlns" not in text, f"{path.name}: a namespace URL"
        if "createElementNS" in text:
            assert path.name == "dom.js", f"{path.name} makes a namespaced element itself"
    assert dom.count("createElementNS(") == 1 and "document.createElementNS(svgNs(), tag)" in dom


def test_static_svg_helper_has_tag_and_attribute_allow_lists(static_dir):
    dom = _text(static_dir / "js" / "dom.js")

    def listed(name: str) -> set[str]:
        found = re.search(rf"const {name} = new Set\(\[(.*?)\]\);", dom, re.S)
        assert found, f"no {name}"
        return set(re.findall(r'"([^"]+)"', found.group(1)))

    tags, attrs, html_attrs = listed("SVG_TAGS"), listed("SVG_ATTR"), listed("ALLOWED_ATTR")
    assert tags == SVG_TAGS, tags ^ SVG_TAGS
    assert attrs == SVG_ATTR, attrs ^ SVG_ATTR
    assert not tags & SVG_BANNED_TAGS and not attrs & SVG_BANNED_ATTR
    assert not {t for t in tags if t.lower().startswith(("animate", "fe"))}
    assert not {a for a in attrs if a.startswith("on") or ":" in a or "href" in a}
    # the two factories keep their lists apart: nothing of SVG reached el, and el gained the file input's two
    assert {"multiple", "accept"} <= html_attrs
    assert not html_attrs & (SVG_ATTR - {"id", "role", "tabindex"}), html_attrs & SVG_ATTR
    assert 'if (!SVG_TAGS.has(tag)) throw new Error("svg element not allowed: " + tag);' in dom
    assert 'if (!SVG_ATTR.has(k) && !ALLOWED_PREFIX.test(k)) throw new Error("svg attribute not allowed: " + k);' in dom
    # the factory is the only way to a drawing: it is exported once, and it writes no markup
    assert dom.count("export function svg(") == 1 and dom.count("export function setAttr(") == 1
    assert dom.count("export function download(") == 1


def test_static_scripts_make_no_blob_or_data_url(scripts):
    for path in scripts:
        text = _text(path)
        assert not re.search(r"""["'`](?:blob|data):""", text), f"{path.name}: a blob: or data: URL"
        for word in ("createObjectURL", "readAsDataURL", "new Blob", "FileReader", "msSaveBlob", "navigator.sendBeacon",
                     "window.open", "XMLHttpRequest", "WebSocket", "importScripts", "new Worker"):
            assert word not in text, f"{path.name}: {word}"


def test_static_download_address_is_built_from_an_id_a_version_and_a_flag(static_dir, scripts):
    import web_harness.contracts as contracts

    dom = _text(static_dir / "js" / "dom.js")
    assert f"const FILE_ID = /{contracts.FILE_ID_RE.pattern}/;" in dom
    body = dom[dom.index("export function download("):]
    body = body[:body.index("\n}\n") + 3]
    assert "FILE_ID.test(id)" in body and "Number.isSafeInteger(version)" in body
    assert body.count(".href =") == 1
    assert 'a.href = "/api/v1/files/" + id + "/content?"' in body
    assert "label" not in body.split(".href =")[1], "the label never reaches the address"
    # nobody else writes the address of a file's content
    for path in scripts:
        if path.name != "dom.js":
            assert "/content?" not in _text(path), f"{path.name} builds a download address itself"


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


def _calls(text: str, name: str) -> list[str]:
    """The arguments of every call `name(...)` of a script, as written, up to the bracket that closes it."""
    out = []
    for m in re.finditer(rf"(?<![\w.]){name}\(", text):
        depth, quote, i = 1, "", m.end()
        while i < len(text) and depth:
            c = text[i]
            if quote:
                if c == "\\":
                    i += 1
                elif c == quote:
                    quote = ""
            elif c in "\"'`":
                quote = c
            else:
                depth += (c in "([{") - (c in ")]}")
            i += 1
        out.append(text[m.end():i - 1])
    return out


CONTROL = re.compile(r"""(?<![\w.])(?:button|checkbox|link|download|field)\(|\bel\(\s*["'](?:button|input|select|textarea|a)["']""")


def test_static_no_list_of_controls_is_filled(scripts):
    """`fill` takes every child out: a control in it loses the keyboard, a press on its way and an open
    dropdown at every draw. A view keeps its controls and puts them with `keyed` or `place` (dom.js)."""
    assert _calls('fill(a, b(")"), [c]); xfill(no)', "fill") == ['a, b(")"), [c]']
    assert CONTROL.search('x, button("Go", go)') and CONTROL.search('x, el("select", {})')
    seen = 0
    for path in scripts:
        if path.parent.name != "views":
            continue
        for call in _calls(_text(path), "fill"):
            seen += 1
            assert not CONTROL.search(call), f"{path.name}: fill({call[:120]}"
    assert seen, "no call of fill was read"


def test_static_views_switch_controls_through_the_helper(scripts):
    """A control that is switched off drops the keyboard for good: `dom.setDisabled` gives it back."""
    for path in scripts:
        if path.name != "dom.js":
            assert not re.search(r"\.disabled\s*=[^=]", _text(path)), f"{path.name}: use setDisabled"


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
    for path in scripts:
        text = _text(path)
        if re.search(r"\.href\s*=[^=]", text):
            assert path.name in ("dom.js", "md.js"), f"{path.name} sets an href itself"
        for how in (r"""setAttribute(?:NS)?\([^)]*["'](?:xlink:)?href["']""", r"""["']href["']\s*:""", r"\[\s*[\"']href[\"']\s*\]\s*=",
                    r"location\.(?:href|assign|replace)\b", r"\.src\s*=[^=]", r"\.action\s*=[^=]"):
            assert not re.search(how, text), f"{path.name}: {how}"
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


@pytest.mark.parametrize("name", ["index.html", *SHEETS])
def test_static_no_external_url(static_dir, name):
    text = _text(static_dir / name)
    found = EXTERNAL.findall(text)
    assert not found, found
    assert "data:" not in text, "data: is not in the policy"
    assert "@import" not in text
    assert "expression(" not in text and "behavior:" not in text and "-moz-binding" not in text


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
    for name in SHEETS:
        urls = re.findall(r"url\(\s*[\"']?([^\"')]+)[\"']?\s*\)", _text(static_dir / name))
        assert len(urls) >= 5 or name != "app.css"
        for ref in urls:
            assert ref.startswith("/static/fonts/"), f"{name}: {ref}"
            assert (static_dir / ref[len("/static/"):]).is_file(), f"{name}: {ref}"
    for path in scripts:
        for _, spec in IMPORT.findall(_text(path)):
            assert spec.startswith("."), f"{path.name}: import of {spec}"
        for ref in _script_refs(static_dir, path):
            assert ref.is_file(), f"{path.name}: {ref.name} does not exist"
            assert (static_dir / "js") in ref.parents, f"{path.name}: {ref} leaves static/js"


def test_static_every_dynamic_import_goes_through_an_injectable_loader(static_dir, scripts):
    """`import()` appears only as the default of a loader parameter, `(path) => import(path)`, so a test can
    hand a view stand-ins for the modules it opens; what a loader is given is a literal path of a script."""
    for path in scripts:
        text = re.sub(r"/\*.*?\*/", "", _text(path), flags=re.S)
        text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))
        assert len(DYNAMIC_IMPORT.findall(text)) == len(LOADER.findall(text)), f"{path.name}: an import() outside a loader"
        assert not re.search(r"\bimport\s*\(\s*[\"'`]", text), f"{path.name}: an import() of a fixed path"
        assert "import.meta" not in text, path.name
    # the reader itself: what counts as a loader and what does not
    assert LOADER.findall("load = (path) => import(path)") == ["path"]
    assert not LOADER.findall('const m = await import("./views/files.js")')
    assert not LOADER.findall("(a) => import(b)")


def test_static_every_script_is_reachable_from_main(static_dir, scripts):
    seen, todo = set(), [static_dir / "js" / "main.js"]
    while todo:
        path = todo.pop().resolve()
        if path in seen:
            continue
        seen.add(path)
        todo.extend(_script_refs(static_dir, path))
    assert {p.resolve() for p in scripts} == seen, {p.name for p in scripts} ^ {p.name for p in seen}


def test_static_ids_the_scripts_look_up_are_in_the_page(static_dir, scripts):
    html = _text(static_dir / "index.html")
    ids = set(re.findall(r'\bid="([^"]+)"', html))
    wanted = set()
    for path in scripts:
        wanted |= set(re.findall(r"""\$\(\s*["']#([A-Za-z0-9_-]+)["']""", _text(path)))
    assert wanted, "main.js looks nothing up"
    assert wanted <= ids, wanted - ids
    assert {"view", "sidebar", "banner", "budget-pill", "status-pill", "viewer", "models-pill", "svg-ns"} <= ids
    assert len(ids) == len(re.findall(r'\bid="', html)), "an id twice"
    # the pill for a model that is off is for every user: hidden until main.js has something to say
    assert re.search(r'<div id="models-pill" class="pill pill-degraded" role="status" hidden>', html)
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
    # the other sheets use the theme, they do not bring their own: a colour there is a token or a mix of tokens
    for name in SHEETS[1:]:
        sheet = _text(static_dir / name)
        assert "@font-face" not in sheet and ":root" not in sheet, name
        for token in re.findall(r"var\((--cp-[a-z0-9-]+)", sheet):
            assert re.search(rf"{re.escape(token)}:", css), f"{name}: {token} is not a token of app.css"


def test_static_classes_used_by_the_views_are_styled(static_dir, scripts):
    """A class a view sets and no style sheet mentions is a typo on one side or the other."""
    css = _all_css(static_dir)
    styled = set(re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)", css))
    used = set()
    for path in scripts:
        for value in re.findall(r"""class:\s*"([^"]+)\"""", _text(path)):
            used |= set(value.split())
    used |= set(" ".join(re.findall(r'\bclass="([^"]+)"', _text(static_dir / "index.html"))).split())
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
    rules = _css_rules(_all_css(static_dir))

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
               for media, sel, _ in _css_rules(_all_css(static_dir)))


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
    assert contracts.ID_RE.pattern == r"^[ctrmkasf]_[0-9a-f]{16}$" and "/^c_[0-9a-f]{16}$/" in state
    assert "const TURN_ID = /^t_[0-9a-f]{16}$/;" in state and 'export const PANELS = ["map", "time"];' in state


def test_static_reduce_event_types_equal_the_contract(static_dir):
    """sse.js and reduce.js subscribe by name: a type missing from the list is silently never delivered (8.3)."""
    import web_harness.contracts as contracts

    reduce = _text(static_dir / "js" / "reduce.js")
    listed = re.search(r"export const EVENT_TYPES = \[(.*?)\];", reduce, re.S)
    assert listed, "no EVENT_TYPES"
    names = re.findall(r'"([^"]+)"', listed.group(1))
    assert len(names) == len(set(names)), "a type twice"
    assert tuple(names) == contracts.EVENT_TYPES
    sse = _text(static_dir / "js" / "sse.js")
    assert 'import { EVENT_TYPES } from "./reduce.js";' in sse
    assert "for (const type of EVENT_TYPES) source.addEventListener(type, onMessage);" in sse
    # every type has a case in one of the two reducers, or is one the Turn does not hold
    for name in names:
        assert f'"{name}"' in reduce[listed.end():], f"reduce.js never reads {name}"


def test_static_words_cover_the_codes_of_the_contract(static_dir):
    """The node suite asks words.js for each code; this holds the list it asks for to the contract's."""
    import web_harness.contracts as contracts

    words = _text(static_dir / "js" / "words.js")
    for group in (contracts.NOTICE_CODES, contracts.WITHHELD_REASONS, contracts.SELECT_REASONS, contracts.SELECT_WHY,
                  contracts.SWARM_STOP_REASONS, contracts.SWARM_PATTERNS, contracts.SWARM_PHASES, contracts.WAITING_FOR,
                  contracts.HOLD_KINDS, contracts.RULES, contracts.INLINE_MODES, contracts.DATA_CLASSES):
        for code in group:
            assert re.search(rf"^\s*(?:[a-z_]+: \"[^\"]*\", )*{re.escape(code)}: \"", words, re.M), code
    assert 'confidential: "local-only"' in words
    assert "local coder:" not in words, "the fallback notice names no model: the event's message does"


def test_static_no_private_name_in_the_served_files(static_dir):
    """The repository is public: the served files name no real host, and an external connection by its slug."""
    banned = "deck" + "head"
    for path in static_dir.rglob("*"):
        if path.is_file() and path.suffix in (".html", ".css", ".js", ".svg", ".txt"):
            assert banned not in _text(path).lower(), path.name
