"""Tool policy (ARCHITECTURE.md 11.2): data classes, taint, and the nine rules of `decide`.

Pure functions of the run's context, the tool's spec and three privacy settings. Tool results never reach
this module: they cannot change policy, grant approval or alter settings.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from ..contracts import CONFIDENTIAL, EXTERNAL, HOSTILE, INTERNAL, PRIVATE, SENSITIVE_CLASSES, limit, norm_url
from .builtin import WEB_FETCH

ASK_EXFILTRATION = "this conversation holds private data; these arguments would leave the system"
ASK_EGRESS = "the model wants to open a URL that neither you nor a search result gave it"
ASK_POLICY = "this tool needs approval for every call"
# rules 4 and 5: the classes after which nothing may leave the system unseen (v2: `confidential` too)
SENSITIVE = SENSITIVE_CLASSES

RULES = ("not_offered", "admin_only", "frontier", "tainted", "exfiltration", "egress", "policy",
         "needs_approval", "none", "trusted_input")  # fmt: skip


def privacy_of(settings) -> dict:
    """The three settings policy depends on, read once per decision."""
    return {
        "private_tools": settings.get("privacy.private_tools"),
        "private_to_frontier": bool(settings.get("privacy.private_to_frontier")),
        "hostile_to_frontier": bool(settings.get("privacy.hostile_to_frontier")),
    }


def _result(action: str, reason: str, rule: str) -> dict:
    return {"action": action, "reason": reason, "rule": rule}


def _taint(ctx: dict) -> set[str]:
    return set(ctx.get("taint") or ())


def _static_denial(ctx: dict, spec: dict, privacy: dict) -> tuple[str, str] | None:
    """Rules 2 to 4: (reason, rule) when the tool is denied whatever its arguments."""
    cls = spec.get("data_class")
    if cls == PRIVATE and not ctx.get("is_admin") and privacy.get("private_tools") != "everyone":
        return "admin_only", "admin_only"
    if ctx.get("trusted_input_only") and cls != INTERNAL:  # no setting of privacy opens it; the model index does
        return "trusted_input_only", "trusted_input"
    if ctx.get("frontier_bound"):
        if cls == CONFIDENTIAL:  # no setting opens it (D22)
            return "frontier_confidential", "frontier"
        if cls == PRIVATE and not privacy.get("private_to_frontier"):
            return "frontier_private", "frontier"
        if cls == HOSTILE and not privacy.get("hostile_to_frontier"):
            return "frontier_hostile", "frontier"
    if spec.get("kind") == "onboarded" and _taint(ctx) & set(SENSITIVE):
        return "tainted", "tainted"
    return None


def _exfiltration(ctx: dict, spec: dict) -> bool:
    return bool(spec.get("open_world")) and bool(_taint(ctx) & set(SENSITIVE))


def _egress(ctx: dict, spec: dict, arguments: dict) -> dict | None:
    """Rule 6: a web_fetch of a URL that neither the user nor a search of this run supplied."""
    if spec.get("name") != WEB_FETCH or spec.get("kind") != "harness":
        return None
    url = arguments.get("url") if isinstance(arguments, dict) else None
    url = url if isinstance(url, str) else ""
    wanted = norm_url(url)
    known = {norm_url(u) for u in (ctx.get("known_urls") or ()) if isinstance(u, str)}
    known.discard(None)
    if wanted is not None and wanted in known:
        return None
    try:
        query = urlsplit(url.strip()).query
    except ValueError:
        query = url
    if len(query) > limit("FETCH_UNKNOWN_QUERY_CHARS"):
        return _result("deny", "url_query_too_long", "egress")
    if EXTERNAL in _taint(ctx):
        return _result("ask", ASK_EGRESS, "egress")
    return None


def decide(ctx: dict, spec: dict | None, arguments: dict, privacy: dict) -> dict:
    """The rules of 11.2 in order; the first that applies decides.

    `spec` is the ToolSpec from the list this run was given, or None when the tool is not in it.
    """
    if spec is None:  # 1
        return _result("deny", "not_offered", "not_offered")
    denial = _static_denial(ctx, spec, privacy)  # 2, 3, 4
    if denial:
        return _result("deny", *denial)
    if _exfiltration(ctx, spec):  # 5
        result = _result("ask", ASK_EXFILTRATION, "exfiltration")
    else:
        result = _egress(ctx, spec, arguments)  # 6
        if result is None:
            if spec.get("policy") == "ask":  # 7
                result = _result("ask", ASK_POLICY, "policy")
            else:  # 8
                result = _result("run", "", "none")
    if result["action"] == "ask" and not ctx.get("interactive"):  # 9
        return _result("deny", "needs_approval", "needs_approval")
    return result


def withhold_reason(ctx: dict, spec: dict, privacy: dict) -> str | None:
    """Why `list_tools` does not offer a tool at the taint the run starts with, or None.

    Rules 2 to 4 for any arguments; for a run with nobody to ask also rules 5 and 7.
    """
    denial = _static_denial(ctx, spec, privacy)
    if denial:
        return denial[0]
    if not ctx.get("interactive") and (_exfiltration(ctx, spec) or spec.get("policy") == "ask"):
        return "needs_approval"
    return None


def frontier_block(taint, privacy: dict) -> str | None:
    """The first class in the taint that may not go to a frontier model, or None.

    `confidential` is answered first and whatever the settings say: nothing in `privacy` is read for it.
    """
    held = set(taint or ())
    if CONFIDENTIAL in held:
        return CONFIDENTIAL
    if PRIVATE in held and not privacy.get("private_to_frontier"):
        return PRIVATE
    if HOSTILE in held and not privacy.get("hostile_to_frontier"):
        return HOSTILE
    return None
