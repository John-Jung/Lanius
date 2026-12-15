"""Compare two ways for the Fuzzer tab to follow a running Fuzzer run.

Starts a real engine and a local target on 127.0.0.1, runs the same Fuzzer
job twice, and follows each run with a client that behaves like the UI:

  reread:  on every fuzzer.result event, read the whole run (at most six
           connections, like a browser). This is what the tab did before.
  events:  merge results from the events, and read the run once when it
           finishes (or again if the event count shows a dropped event).

It reports how long the run took, when the client had every result, how
many full reads it made and how many bytes they returned. It opens no
connections beyond 127.0.0.1 and removes its temporary data on exit.

Example:
    engine/.venv/bin/python scripts/benchmark_fuzzer_results.py --requests 3000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "benchmark-token"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Target(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        body = b"x" * 512
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


async def follow_run(
    api: str, target_port: int, *, strategy: str, requests: int, concurrency: int
) -> dict[str, float | int]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    limits = httpx.Limits(max_connections=6)
    async with httpx.AsyncClient(base_url=api, headers=headers, timeout=300, limits=limits) as client:
        while True:
            try:
                if (await client.get("/api/status")).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)

        reads = 0
        read_bytes = 0
        seen: set[int] = set()
        in_flight: set[asyncio.Task[None]] = set()

        async def read_run(run_id: str) -> None:
            nonlocal reads, read_bytes
            response = await client.get(f"/api/fuzzer/runs/{run_id}")
            reads += 1
            read_bytes += len(response.content)
            seen.update(item["index"] for item in response.json()["results"])

        ws_url = api.replace("http://", "ws://") + "/ws"
        protocols = ["lanius", f"lanius-auth-{TOKEN}"]
        async with websockets.connect(ws_url, subprotocols=protocols, max_size=None) as stream:
            await stream.recv()  # hello
            started = time.perf_counter()
            response = await client.post("/api/fuzzer/runs", json={
                "url": f"http://127.0.0.1:{target_port}",
                "template": f"GET /item?q={{{{x}}}} HTTP/1.1\nHost: 127.0.0.1:{target_port}\n\n",
                "payload_sets": [[f"p{index}" for index in range(requests)]],
                "concurrency": concurrency,
            })
            response.raise_for_status()
            run_id = response.json()["id"]
            last_resync = 0.0
            while True:
                event = json.loads(await stream.recv())
                kind, data = event["type"], event["data"]
                if kind == "fuzzer.result" and data["run_id"] == run_id:
                    if strategy == "reread":
                        task = asyncio.create_task(read_run(run_id))
                        in_flight.add(task)
                        task.add_done_callback(in_flight.discard)
                    else:
                        seen.add(data["result"]["index"])
                        lost = data.get("completed", 0) > len(seen)
                        if lost and time.monotonic() - last_resync > 2:
                            last_resync = time.monotonic()
                            await read_run(run_id)
                elif kind == "fuzzer.finished" and data["id"] == run_id:
                    finished = time.perf_counter()
                    break
            if in_flight:
                await asyncio.gather(*in_flight)
            await read_run(run_id)
            caught_up = time.perf_counter()
    return {
        "run_seconds": finished - started,
        "caught_up_seconds": caught_up - started,
        "reads": reads,
        "read_mb": read_bytes / 1e6,
        "results": len(seen),
    }


def run_engine(data: Path) -> tuple[subprocess.Popen[bytes], str]:
    api_port, proxy_port = free_port(), free_port()
    env = dict(
        os.environ,
        LANIUS_DATA_DIR=str(data / "data"),
        LANIUS_MITM_CONFDIR=str(data / "mitm"),
        LANIUS_API_TOKEN=TOKEN,
        LANIUS_LOG_LEVEL="warning",
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "app.main", "--api-port", str(api_port),
         "--proxy-port", str(proxy_port), "--db", str(data / "project.sqlite")],
        cwd=ROOT / "engine",
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return process, f"http://127.0.0.1:{api_port}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--requests", type=int, default=1_000)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument(
        "--strategies", nargs="+", choices=("reread", "events"), default=["reread", "events"],
        help="reread grows with the square of --requests; use events alone for large runs",
    )
    args = parser.parse_args()
    if args.requests < 1 or args.concurrency < 1:
        parser.error("requests and concurrency must be positive")

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, daemon=True).start()
    rows = {}
    try:
        for strategy in args.strategies:
            with tempfile.TemporaryDirectory(prefix="lanius_fuzzer_benchmark_") as directory:
                process, api = run_engine(Path(directory))
                try:
                    rows[strategy] = asyncio.run(follow_run(
                        api, target.server_address[1], strategy=strategy,
                        requests=args.requests, concurrency=args.concurrency,
                    ))
                finally:
                    process.kill()
                    process.wait()
    finally:
        target.shutdown()
        target.server_close()

    print(f"{args.requests} requests, concurrency {args.concurrency}")
    for name, row in rows.items():
        print(
            f"{name:7} run {row['run_seconds']:7.2f}s | all results {row['caught_up_seconds']:7.2f}s"
            f" | full reads {row['reads']:6} | read {row['read_mb']:9.1f} MB | results {row['results']}"
        )
    if {"reread", "events"} <= rows.keys():
        reread, events = rows["reread"], rows["events"]
        print(f"run time: {reread['run_seconds'] / events['run_seconds']:.2f}x faster,"
              f" all results: {reread['caught_up_seconds'] / events['caught_up_seconds']:.2f}x faster")


if __name__ == "__main__":
    main()
