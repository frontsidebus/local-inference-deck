"""Live tok/s: LiveTps counts tokens from successive /slots answers; the collector uses it for spark.tps,
the tok/s history and the per-model live_tps, and falls back to the Prometheus rate without /slots."""
import asyncio

import pytest


@pytest.fixture
def m(load_main):
    return load_main()


def slot(task, n, sid=0, processing=True):
    return {"id": sid, "id_task": task, "is_processing": processing,
            "next_token": [{"has_next_token": True, "n_remain": -1, "n_decoded": n}]}


# --- LiveTps -------------------------------------------------------------------------------------
def test_first_sight_counts_nothing_then_increases_count(m):
    lt = m.LiveTps(10)
    lt.observe("a", [slot(1, 500)], 0.0)
    assert lt.tokens() == 0 and lt.rate("a") is None
    lt.observe("a", [slot(1, 580)], 2.0)
    assert lt.tokens() == 80
    assert lt.rate("a") == pytest.approx(40.0)


def test_running_generation_has_a_steady_rate_and_idle_decays_to_zero(m):
    lt = m.LiveTps(10)
    for i in range(8):
        lt.observe("a", [slot(1, 100 + 70 * i)], 2.0 * i)
    assert lt.rate("a") == pytest.approx(35.0)
    for i in range(8, 16):  # finished: n_decoded stays
        lt.observe("a", [slot(1, 590, processing=False)], 2.0 * i)
    assert lt.rate("a") == 0


def test_new_task_counts_its_tokens_and_never_goes_negative(m):
    lt = m.LiveTps(10)
    lt.observe("a", [slot(1, 9000)], 0.0)
    lt.observe("a", [slot(2, 30)], 2.0)      # a new request, 30 tokens in
    assert lt.tokens() == 30
    lt.observe("a", [slot(2, 20)], 4.0)      # a counter that went backwards adds nothing
    assert lt.tokens() == 30
    assert lt.rate("a") >= 0


def test_dict_next_token_and_garbage_are_tolerated(m):
    lt = m.LiveTps(10)
    lt.observe("a", [{"id": 0, "id_task": 1, "next_token": {"n_decoded": 5}}], 0.0)
    lt.observe("a", [{"id": 0, "id_task": 1, "next_token": {"n_decoded": 9}}, {"id": 1}, "x", None,
                     {"id": 2, "id_task": 1, "next_token": [{"n_decoded": "7"}]}], 1.0)
    assert lt.tokens() == 4
    lt.observe("a", {"error": "loading"}, 2.0)
    lt.observe("a", None, 3.0)
    assert lt.tokens() == 4


def test_models_and_slots_are_independent_and_forget_keeps_the_total(m):
    lt = m.LiveTps(10)
    lt.observe("a", [slot(1, 0, sid=0), slot(2, 0, sid=1)], 0.0)
    lt.observe("b", [slot(1, 0)], 0.0)
    lt.observe("a", [slot(1, 10, sid=0), slot(2, 20, sid=1)], 1.0)
    lt.observe("b", [slot(1, 5)], 1.0)
    assert lt.rates() == {"a": pytest.approx(30.0), "b": pytest.approx(5.0)}
    lt.forget(["b"])
    assert lt.tokens() == 35 and "a" not in lt.rates()
    lt.observe("a", [slot(7, 400)], 5.0)     # reloaded: first sight again
    assert lt.tokens() == 35


def test_window_drops_old_samples(m):
    lt = m.LiveTps(10)
    lt.observe("a", [slot(1, 0)], 0.0)
    lt.observe("a", [slot(1, 1000)], 2.0)
    for i in range(2, 12):
        lt.observe("a", [slot(1, 1000)], 2.0 * i)
    assert lt.rate("a") == 0                 # the burst is older than the window


# --- collector -----------------------------------------------------------------------------------
class FakeResp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self._d


class FakeClient:
    def __init__(self):
        self.urls, self.slots = [], {}

    async def get(self, url, **kw):
        self.urls.append(url)
        if url not in self.slots:
            raise RuntimeError("unexpected url " + url)
        d = self.slots[url]
        if isinstance(d, Exception):
            raise d
        return FakeResp(d)


def collector(m, tmp_path, running):
    key = tmp_path / "key"
    key.write_text("k\n")
    m.LLAMA_SWAP_KEY_FILE = str(key)
    c = m.Collector()
    c.client = FakeClient()
    c.client.slots[m.LLAMA_SWAP + "/running"] = {"running": running}
    return c


def test_only_ready_loopback_models_are_polled(m, tmp_path):
    c = collector(m, tmp_path, [
        {"model": "a", "state": "ready", "proxy": "http://127.0.0.1:10001", "cmd": ""},
        {"model": "b", "state": "starting", "proxy": "http://127.0.0.1:10002", "cmd": ""},
        {"model": "c", "state": "ready", "proxy": "http://10.0.0.9:80", "cmd": ""},
        {"model": "d", "state": "ready", "proxy": "http://127.0.0.1:10004/x", "cmd": ""},
        {"model": "e", "state": "ready", "cmd": ""},
    ])
    c.client.slots["http://127.0.0.1:10001/slots"] = [slot(1, 0)]
    asyncio.run(c.refresh_running())
    assert c.proxies == {"a": "http://127.0.0.1:10001"}
    asyncio.run(c.refresh_live())
    assert c.client.urls == [m.LLAMA_SWAP + "/running", "http://127.0.0.1:10001/slots"]
    assert all("proxy" not in r and "cmd" not in r for r in c.running)


def test_snapshot_uses_the_live_rate_and_falls_back_to_prometheus(m, tmp_path, monkeypatch):
    c = collector(m, tmp_path, [{"model": "a", "state": "ready", "proxy": "http://127.0.0.1:10001", "cmd": ""}])
    c.fast = {"tps_total": [{"metric": {}, "value": [0, "123.4"]}]}
    asyncio.run(c.refresh_running())
    clock = [100.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: clock[0])
    url = "http://127.0.0.1:10001/slots"
    for n in (0, 80, 160):
        c.client.slots[url] = [slot(1, n)]
        asyncio.run(c.refresh_live())
        clock[0] += 2.0
    snap = c.build()
    assert snap["spark"]["tps"] == pytest.approx(40.0)
    assert [x["live_tps"] for x in snap["models"] if x["id"] == "a"] == [40.0]
    # /slots unreachable: the Prometheus rate again
    c.client.slots[url] = RuntimeError("down")
    asyncio.run(c.refresh_live())
    assert c.live_ok is False
    assert c.build()["spark"]["tps"] == pytest.approx(123.4)


def test_nothing_running_is_a_live_zero(m, tmp_path):
    c = collector(m, tmp_path, [])
    c.fast = {"tps_total": [{"metric": {}, "value": [0, "55"]}]}
    asyncio.run(c.refresh_running())
    asyncio.run(c.refresh_live())
    assert c.build()["spark"]["tps"] == 0


def test_history_points_are_measured_here_and_replace_prometheus_after_the_first(m, tmp_path, monkeypatch):
    c = collector(m, tmp_path, [{"model": "a", "state": "ready", "proxy": "http://127.0.0.1:10001", "cmd": ""}])
    asyncio.run(c.refresh_running())
    mono, wall = [0.0], [1_000_000.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(m.time, "time", lambda: wall[0])
    url = "http://127.0.0.1:10001/slots"
    n = 0
    for _ in range(1 + 2 * m.HIST_STEP // 2 + 1):   # 2 s polls over a bit more than two steps
        c.client.slots[url] = [slot(1, n)]
        asyncio.run(c.refresh_live())
        n += 60
        mono[0] += 2.0
        wall[0] += 2.0
    assert len(c.tps_hist) == 2
    assert all(v == pytest.approx(30.0) for _, v in c.tps_hist)

    async def fake_range(q, start, end):
        t0 = c.tps_hist[0][0]
        return [{"metric": {}, "values": [[t0 - 30, "0"], [t0 - 15, "300"], [t0, "300"], [t0 + 15, "0"]]}]

    c.prom_range = fake_range
    asyncio.run(c.refresh_history())
    tps = c.history["series"]["tps"]
    t0 = c.tps_hist[0][0]
    assert tps == [[t0 - 30, 0], [t0 - 15, 300], *c.tps_hist]
