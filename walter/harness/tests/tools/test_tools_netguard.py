import asyncio

import httpx
import pytest

from web_harness.contracts import EgressDenied
from web_harness.tools import netguard

NONE = frozenset()


def vet(url, table=None, allow=NONE, resolver_cls=None):
    resolver = resolver_cls(table or {})
    return asyncio.run(netguard.vet(url, allow_private=allow, resolver=resolver)), resolver


def denied(url, table=None, allow=NONE, resolver_cls=None):
    with pytest.raises(EgressDenied) as info:
        vet(url, table, allow, resolver_cls)
    assert info.value.code == "url_not_allowed" and info.value.status == 400
    return info.value.message


def test_public_https_host_is_resolved_once_and_returned_as_target(resolver_cls, public_ip):
    target, resolver = vet("https://Docs.Example.com/a/b?x=1#frag", {"docs.example.com": [public_ip]},
                           resolver_cls=resolver_cls)
    assert target == {"scheme": "https", "host": "docs.example.com", "port": 443, "ip": public_ip,
                      "path_and_query": "/a/b?x=1"}
    assert resolver.calls == [("docs.example.com", 443)]


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "172.16.0.9", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "240.0.0.1", "255.255.255.255", "192.0.2.1", "198.18.0.1",
])
def test_every_non_global_range_is_refused(address, resolver_cls):
    assert "not public" in denied("https://internal.example.com/", {"internal.example.com": [address]},
                                  resolver_cls=resolver_cls)


def test_mixed_public_and_private_answers_are_refused(resolver_cls, public_ip):
    table = {"rebind.example.com": [public_ip, "10.0.0.5"]}
    assert "not public" in denied("https://rebind.example.com/", table, resolver_cls=resolver_cls)
    table = {"rebind.example.com": ["192.168.0.1", public_ip]}
    assert "not public" in denied("https://rebind.example.com/", table, resolver_cls=resolver_cls)


def test_a_host_without_an_a_record_is_refused(resolver_cls):
    assert "no IPv4 address" in denied("https://v6only.example.com/", {}, resolver_cls=resolver_cls)


def test_an_aaaa_answer_from_a_resolver_is_refused(resolver_cls):
    table = {"odd.example.com": ["2001:db8::1"]}
    assert "not an IPv4" in denied("https://odd.example.com/", table, resolver_cls=resolver_cls)


@pytest.mark.parametrize("url", ["https://[::1]/", "https://[2001:db8::1]:8443/x", "https://[::ffff:10.0.0.1]/"])
def test_ipv6_literals_are_refused_without_a_lookup(url, resolver_cls):
    with pytest.raises(EgressDenied):
        _, resolver = vet(url, resolver_cls=resolver_cls)
    resolver = resolver_cls({})
    with pytest.raises(EgressDenied):
        asyncio.run(netguard.vet(url, allow_private=NONE, resolver=resolver))
    assert resolver.calls == []


@pytest.mark.parametrize("url", [
    "https://8.8.8.8/", "https://127.0.0.1/", "https://2130706433/", "https://0x7f.0.0.1/", "https://127.1/",
    "https://017700000001/", "https://10.0.0.1:8443/mcp",
])
def test_ip_literals_and_their_disguises_are_refused(url, resolver_cls):
    resolver = resolver_cls({})
    with pytest.raises(EgressDenied):
        asyncio.run(netguard.vet(url, allow_private=NONE, resolver=resolver))
    assert resolver.calls == []


@pytest.mark.parametrize("url", [
    "http://docs.example.com/", "ftp://docs.example.com/", "file:///etc/passwd", "gopher://docs.example.com/",
    "docs.example.com/mcp", "", "https://", "https://alice:secret@docs.example.com/", "https://alice@docs.example.com/",
    "https://docs.example.com:0/", "https://docs.example.com:99999/", "https://docs.example.com:abc/",
    "https://docs.example.com/a b", "https://docs.example.com/\r\nX: y", "https://-bad.example.com/",
    "https://d\u00f6cs.example.com/", "https://" + "a" * 2100 + ".example.com/",
])
def test_bad_urls_are_refused(url, resolver_cls, public_ip):
    denied(url, {"docs.example.com": [public_ip]}, resolver_cls=resolver_cls)


def test_allow_private_admits_http_a_private_address_and_an_ip_literal_for_that_host_and_port_only(resolver_cls):
    allow = frozenset({"127.0.0.1:9900", "searx.internal:8080"})
    target, resolver = vet("http://127.0.0.1:9900/mcp", allow=allow, resolver_cls=resolver_cls)
    assert target == {"scheme": "http", "host": "127.0.0.1", "port": 9900, "ip": "127.0.0.1", "path_and_query": "/mcp"}
    assert resolver.calls == []
    target, _ = vet("http://searx.internal:8080/search?q=x", {"searx.internal": ["10.0.0.7"]}, allow, resolver_cls)
    assert target["ip"] == "10.0.0.7" and target["scheme"] == "http"
    denied("http://127.0.0.1:9901/mcp", allow=allow, resolver_cls=resolver_cls)  # another port
    denied("https://127.0.0.1/mcp", allow=allow, resolver_cls=resolver_cls)
    denied("http://searx.internal/", {"searx.internal": ["10.0.0.7"]}, allow, resolver_cls)
    denied("https://other.internal:8080/", {"other.internal": ["10.0.0.7"]}, allow, resolver_cls)


def test_pin_carries_the_ip_in_the_url_and_the_name_in_host_and_sni(public_ip):
    target = {"scheme": "https", "host": "docs.example.com", "port": 443, "ip": public_ip, "path_and_query": "/mcp?a=1"}
    assert netguard.pin(target) == (f"https://{public_ip}:443/mcp?a=1",
                                    {"Host": "docs.example.com", "Connection": "close"},
                                    {"sni_hostname": "docs.example.com"})
    target = {"scheme": "https", "host": "docs.example.com", "port": 8443, "ip": public_ip, "path_and_query": "/"}
    assert netguard.pin(target)[1] == {"Host": "docs.example.com:8443", "Connection": "close"}
    plain = {"scheme": "http", "host": "127.0.0.1", "port": 9900, "ip": "127.0.0.1", "path_and_query": "/"}
    assert netguard.pin(plain) == ("http://127.0.0.1:9900/", {"Host": "127.0.0.1:9900", "Connection": "close"}, {})


# --- two host names on one address -------------------------------------------------------------------
# A pinned request has the address in its URL, and httpx pools connections by (scheme, address, port). These
# tests run real httpx clients, with their own connection pools, over a fake network that records which TLS
# server name each connection was opened for and which requests then travelled on it.
SECRET = "Bearer " + "-".join(["made", "up", "secret"])


def two_hosts(router, resolver_cls, public_ip, net_cls, http, *, keep_alive_header=False):
    """GET a.example.com, then b.example.com with a secret header; both names have the same address."""
    router.add("a.example.com", lambda request: httpx.Response(200, text="page of a"))
    router.add("b.example.com", lambda request: httpx.Response(200, text="page of b"))
    resolver = resolver_cls({"a.example.com": [public_ip], "b.example.com": [public_ip]})
    net = net_cls(router)
    net.install(http)

    async def get(host, headers=None):
        target = await netguard.vet(f"https://{host}/", allow_private=NONE, resolver=resolver)
        url, pinned, extensions = netguard.pin(target)
        if keep_alive_header:
            pinned = {**pinned, "Connection": "keep-alive"}
        response = await http.send(http.build_request("GET", url, headers={**(headers or {}), **pinned},
                                                      extensions=extensions))  # fmt: skip
        return response.text

    async def go():
        async with http:
            return [await get("a.example.com"), await get("b.example.com", {"Authorization": SECRET}),
                    await get("a.example.com")]

    assert asyncio.run(go()) == ["page of a", "page of b", "page of a"]
    return net


def check_no_wire_is_shared(net, public_ip):
    assert [(w.address, w.tls_name, w.hosts) for w in net.wires] == [
        ((public_ip, 443), "a.example.com", ["a.example.com"]),
        ((public_ip, 443), "b.example.com", ["b.example.com"]),
        ((public_ip, 443), "a.example.com", ["a.example.com"]),
    ]
    assert all(w.verified and w.closed for w in net.wires)  # the certificate is checked against the name, every time
    carried = [w.tls_name for w in net.wires if any(r.headers.get("authorization") == SECRET for r in w.requests)]
    assert carried == ["b.example.com"]


def test_a_pinned_request_never_rides_a_connection_opened_for_another_host(router, resolver_cls, public_ip, net_cls):
    net = two_hosts(router, resolver_cls, public_ip, net_cls, netguard.pinned_client())
    check_no_wire_is_shared(net, public_ip)


def test_each_half_of_the_connection_rule_holds_alone(router, resolver_cls, public_ip, net_cls):
    # `pin` alone, on a client that would keep connections
    net = two_hosts(router, resolver_cls, public_ip, net_cls, httpx.AsyncClient(trust_env=False))
    check_no_wire_is_shared(net, public_ip)
    # `pinned_client` alone, with requests that ask to keep the connection
    net = two_hosts(router, resolver_cls, public_ip, net_cls, netguard.pinned_client(), keep_alive_header=True)
    check_no_wire_is_shared(net, public_ip)


def test_without_the_rule_the_pool_would_mix_the_hosts(router, resolver_cls, public_ip, net_cls):
    """The control: the fake network shows the defect the rule is for. A client that keeps connections,
    and requests that do not close them: the request for b, with its secret, goes out on the connection
    whose certificate was checked for a."""
    net = two_hosts(router, resolver_cls, public_ip, net_cls, httpx.AsyncClient(trust_env=False), keep_alive_header=True)
    assert [(w.tls_name, w.hosts) for w in net.wires] == [("a.example.com", ["a.example.com", "b.example.com", "a.example.com"])]


def test_request_connects_to_the_vetted_address_with_host_and_sni_and_no_redirect(resolver_cls, public_ip):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example.com/"}, content=b"x" * 50)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await netguard.request(http, "GET", "https://docs.example.com/page?q=1", allow_private=NONE,
                                          resolver=resolver_cls({"docs.example.com": [public_ip]}),
                                          max_bytes=20, timeout_s=5)

    response, body, more = asyncio.run(go())
    assert len(seen) == 1  # the redirect was not followed
    request = seen[0]
    assert request.url.host == public_ip and request.url.raw_path == b"/page?q=1" and request.url.scheme == "https"
    assert request.headers["host"] == "docs.example.com"
    assert request.extensions["sni_hostname"] == "docs.example.com"
    assert response.status_code == 302 and body == b"x" * 20 and more is True


def test_request_refuses_before_anything_is_sent(resolver_cls):
    sent = []

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: sent.append(r))) as http:
            await netguard.request(http, "GET", "https://meta.example.com/", allow_private=NONE,
                                   resolver=resolver_cls({"meta.example.com": ["169.254.169.254"]}),
                                   max_bytes=10, timeout_s=5)

    with pytest.raises(EgressDenied):
        asyncio.run(go())
    assert sent == []
