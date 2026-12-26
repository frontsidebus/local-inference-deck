"""Run the acceptance steps of `scenario.py` against the demo that `run.sh` started, and print one PASS or
FAIL line per step (ARCHITECTURE.md, sections 15.3 and 18). The exit status is 0 when every step passed.

`run.sh --check` calls it; by hand, with the demo running in another terminal:

    python3 check.py --run-dir <the directory run.sh printed>

For step 14 it stops `mcp-telemetry` through its pid file and starts it again with the launcher `run.sh`
wrote; for step 17 it restarts the app the same way. `--seed` only switches the web tools on for a demo in
the browser and runs no step.

The steps wait in real time where the app's clocks demand it: the six turns a minute of one user, the 30
seconds after which a model or a server that was down is tried again, the 20 seconds of a gateway restart
and the five minutes between the trials of a probe hold. A whole run takes about twelve minutes
(measured: 735 seconds), nearly all of it these waits.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scenario  # noqa: E402

DEFAULT_PORT_BASE = 47400
START_TIMEOUT_S = 20.0


def ports(base: int) -> dict[str, int]:
    return {"gateway": base, "upstreams": base + 1, "app": base + 100, "mcp-traces": base + 110,
            "mcp-telemetry": base + 111}  # fmt: skip


def url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


async def healthy(client: httpx.AsyncClient) -> bool:
    try:
        return (await client.get("/healthz", timeout=2.0)).status_code == 200
    except httpx.HTTPError:
        return False


async def amain(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    port = ports(args.port_base)
    secret = (run_dir / "run-secrets" / "edge-auth").read_text(encoding="utf-8").strip()

    def client(name: str, **kw) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=url(port[name]), trust_env=False, timeout=kw.get("timeout", 30.0))

    async with client("app") as edge, client("gateway") as gateway, client("mcp-traces") as traces, \
            client("mcp-telemetry") as telemetry:  # fmt: skip
        probes = {"mcp-telemetry": telemetry, "app": edge}

        async def stop(name: str) -> None:
            """Stop one of run.sh's processes through its pid file."""
            pid = int((run_dir / "pids" / f"{name}.pid").read_text().strip())
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + START_TIMEOUT_S
            while await healthy(probes[name]):
                if time.monotonic() > deadline:
                    raise scenario.Failed(f"{name} did not stop")
                await asyncio.sleep(0.2)
            while True:  # the port is free only once the process is gone
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                if time.monotonic() > deadline:
                    raise scenario.Failed(f"{name} did not end")
                await asyncio.sleep(0.2)

        async def start(name: str) -> None:
            """Start it again with the launcher run.sh wrote: the same environment, the same state."""
            if await healthy(probes[name]):
                return
            with open(run_dir / "logs" / f"{name}.log", "ab") as log:
                process = subprocess.Popen(["bash", str(run_dir / "start" / f"{name}.sh")], stdout=log,
                                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)  # fmt: skip
            (run_dir / "pids" / f"{name}.pid").write_text(f"{process.pid}\n")  # run.sh stops what this file names
            deadline = time.monotonic() + START_TIMEOUT_S
            while not await healthy(probes[name]):
                if time.monotonic() > deadline:
                    raise scenario.Failed(f"{name} did not start again")
                await asyncio.sleep(0.2)

        async def stop_telemetry() -> None:
            await stop("mcp-telemetry")

        async def start_telemetry() -> None:
            await start("mcp-telemetry")

        async def restart_app() -> None:
            await stop("app")  # the launcher is "app.sh"
            await start("app")

        demo = scenario.Demo(
            edge=edge, secret=secret, upstream_url=url(port["upstreams"]), gateway=gateway,
            services={"mcp-traces": traces, "mcp-telemetry": telemetry}, secrets_dir=run_dir / "secrets",
            stop_telemetry=stop_telemetry, start_telemetry=start_telemetry, restart_app=restart_app,
            metrics_token_file=run_dir / "run-secrets" / "metrics.token",
            external_token_file=run_dir / "run-secrets" / "mcp-ext-sectel.token",
            say=lambda line: print(line, flush=True),
        )  # fmt: skip
        if args.seed:
            await demo.settings(search__provider="searxng", search__searxng_url=demo.upstream_url,
                                search__fetch_enabled=True)  # fmt: skip
            return 0
        results = await scenario.run_steps(demo, lambda line: print(line, flush=True))
    failed = [r["n"] for r in results if r["status"] != "PASS"]
    print(f"{len(results) - len(failed)} of {len(results)} steps passed" + (f"; failed: {failed}" if failed else ""))
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="The demo's acceptance check.")
    parser.add_argument("--run-dir", required=True, help="the temporary directory of run.sh")
    parser.add_argument("--port-base", type=int, default=int(os.environ.get("DEMO_PORT_BASE") or DEFAULT_PORT_BASE))
    parser.add_argument("--seed", action="store_true", help="switch the web tools on and run no step")
    sys.exit(asyncio.run(amain(parser.parse_args())))


if __name__ == "__main__":
    main()
