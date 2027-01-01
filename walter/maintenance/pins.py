#!/usr/bin/env python3
"""Container image pins: read them, change them, and keep a deploy from undoing what the update window installed.

The repo pins every image by digest. The update window (spark-maintenance) may install a newer image before the
repo's pin catches up. It records that as an override: "where the repo says digest A, run image B".
walter/deploy.sh applies the overrides to the rendered files, so a deploy in between does not go back to A. Once the
repo's pin is no longer A, the repo is newer than the override, and the override is ignored.

  pins.py overlay DIR --overrides FILE     rewrite the image refs of every compose.yaml under DIR (deploy.sh)
  pins.py repin DIR --refs FILE            pin a repo checkout (compose templates, Dockerfiles) to a JSON list of refs
  pins.py list < compose.yaml              its pins, as JSON

python3 stdlib only.
"""
import argparse
import json
import re
import sys
from pathlib import Path

REF = re.compile(r"(?P<name>[a-z0-9][\w./-]*?)(?::(?P<tag>\w[\w.-]{0,127}))?@(?P<digest>sha256:[0-9a-f]{64})")
REF_LINE = re.compile(r"^(?P<head>\s*image:\s*[\"']?|\s*ARG\s+\w+=)(?P<ref>[^\"'\s#]+)")


def split(ref):
    """'repo:tag@sha256:…' -> (key, tag or None, digest). key names the registry, as the update checker does."""
    m = REF.fullmatch(ref)
    if not m:
        raise ValueError("not a digest-pinned image: %r" % ref)
    name = m["name"]
    first = name.split("/", 1)[0]
    if "/" not in name or not ("." in first or ":" in first or first == "localhost"):
        name = "docker.io/" + name
    return name.replace("docker.io/library/", "docker.io/"), m["tag"], m["digest"]


def refs(text):
    """Every digest-pinned ref of `image:` lines and Dockerfile ARGs, in order."""
    out = []
    for line in text.splitlines():
        m = REF_LINE.match(line)
        if m and REF.fullmatch(m["ref"]):
            out.append(m["ref"])
    return out


def replace(text, base, new):
    """Every pin of new's repository that has digest `base` becomes `new`. -> (text, count)
    The repo writes some images without a tag and names it in a comment above: that comment follows."""
    key, tag, digest = split(new)
    if not tag:
        raise ValueError("the new image needs a tag: %r" % new)
    lines, n = text.splitlines(keepends=True), 0
    for i, line in enumerate(lines):
        m = REF_LINE.match(line)
        if not m or not REF.fullmatch(m["ref"]):
            continue
        k, old_tag, d = split(m["ref"])
        if k != key or d != base or d == digest:
            continue
        name = REF.fullmatch(m["ref"])["name"]
        bare = old_tag is None
        lines[i] = line[:m.start("ref")] + name + ("" if bare else ":" + tag) + "@" + digest + line[m.end("ref"):]
        n += 1
        if bare:
            last = re.escape(name.rsplit("/", 1)[-1])
            for j in range(i, max(-1, i - 4), -1):
                if "#" in lines[j]:
                    head, comment = lines[j].split("#", 1)
                    comment, c = re.subn(r"(\b%s:)\w[\w.-]*.*" % last, lambda x: x[1] + tag, comment, count=1)
                    if c:
                        lines[j] = head + "#" + comment
                        break
    return "".join(lines), n


def comment_tag(text, ref):
    """The tag a comment near a digest-only ref names ('# …/litellm:v1.2.3 (…)'), or None."""
    lines = text.splitlines()
    at = next(n for n, line in enumerate(lines) if ref in line)
    last = re.escape(ref.split("@")[0].rsplit("/", 1)[-1])
    for line in reversed(lines[max(0, at - 3):at + 1]):
        m = re.search(r"#.*\b%s:(\w[\w.-]*)" % last, line)
        if m:
            return m[1]
    return None


def tagged(text):
    """Every pin of a compose file as 'repo:tag@digest', with the tag from the comment where the ref has none."""
    out = []
    for ref in refs(text):
        name, digest = ref.split("@")
        tag = split(ref)[1] or comment_tag(text, ref)
        if tag:
            out.append("%s:%s@%s" % (REF.fullmatch(ref)["name"], tag, digest))
    return out


def load_overrides(path):
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return []
    out = []
    for o in data["overrides"]:
        split(o["ref"])
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", o["base"]):
            raise ValueError("bad base digest in %s" % path)
        out.append({"base": o["base"], "ref": o["ref"]})
    return out


def rewrite(files, changes):
    """Apply changes ([{base, ref}]) to the files. -> [(path, ref)] of what changed."""
    done = []
    for f in files:
        text = old = f.read_text()
        for c in changes:
            text, n = replace(text, c["base"], c["ref"])
            if n:
                done.append((f, c["ref"]))
        if text != old:
            f.write_text(text)
    return done


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("overlay")
    a.add_argument("dir", type=Path)
    a.add_argument("--overrides", required=True)
    b = sub.add_parser("repin")
    b.add_argument("dir", type=Path)
    b.add_argument("--refs", required=True)
    sub.add_parser("list", help="the pins of a compose file on stdin, as a JSON list")
    args = ap.parse_args(argv)
    if args.cmd == "list":
        print(json.dumps(tagged(sys.stdin.read())))
        return 0
    if args.cmd == "overlay":
        files = sorted(args.dir.rglob("compose.yaml"))
        changes = load_overrides(args.overrides)
    else:
        files = sorted(p for pat in ("compose.yaml.tmpl", "compose.yaml", "Dockerfile")
                       for p in (args.dir / "walter").rglob(pat) if "staging" not in p.parts)
        new = {split(r)[0]: r for r in json.loads(Path(args.refs).read_text())}
        changes = [{"base": base, "ref": new[key]} for key, base in sorted(
            {split(r)[::2] for f in files for r in refs(f.read_text())}) if key in new]
    for path, ref in rewrite(files, changes):
        print("  pin      %s: %s" % (path.relative_to(args.dir), ref))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError) as e:
        sys.exit("pins: %s" % e)
