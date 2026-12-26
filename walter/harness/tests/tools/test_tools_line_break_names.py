"""`$` also matches in front of a final line break: the patterns of the tools module end in `\\Z`, so a name,
a header or a session id with a line break at its end is not taken for a good one."""

import pytest

from web_harness.contracts import ToolAdminError
from web_harness.tools import mcp_client, netguard, registry


def test_no_tools_pattern_matches_in_front_of_a_final_line_break():
    good = {
        mcp_client._SESSION_RE: "sess-1", netguard._LABEL_RE: "docs", netguard._NUMERIC_LABEL_RE: "0x7f",
        registry._HEADER_RE: "X-Docs-Key", registry._HEADER_VALUE_RE: "Bearer abc", registry._SLUG_RE: "docs-search",
    }  # fmt: skip
    for pattern, value in good.items():
        assert pattern.match(value) and not pattern.match(value + "\n"), pattern.pattern
        assert not pattern.pattern.endswith("$")


@pytest.mark.parametrize("header", ["X-Docs-Key\n", "X-Docs-Token\n", "Authorization\n", "X-API-Key\n"])
def test_a_header_name_that_ends_in_a_line_break_is_refused(header):
    assert registry.check_header({"header": header.strip(), "value": "s3cret"}) == (header.strip(), "s3cret")
    with pytest.raises(ToolAdminError) as info:
        registry.check_header({"header": header, "value": "s3cret"})
    assert info.value.code == "bad_header"
    with pytest.raises(ToolAdminError):
        registry.check_header({"header": header.strip(), "value": "s3cret\n"})


def test_a_stored_slug_that_ends_in_a_line_break_is_not_loaded():
    with pytest.raises(ValueError):
        registry.Registry._from_stored({"slug": "docs\n", "name": "Docs", "url": "https://docs.example.com/mcp"})
