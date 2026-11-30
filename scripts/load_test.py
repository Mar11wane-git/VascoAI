"""
Load test: many signed-in users using Vasco at once (everything except asking the AI, which would spend
provider quota). Reports throughput and latency per endpoint, and fails when errors or slowness pass the
thresholds.

    python scripts/load_test.py http://127.0.0.1:8000 --users 30 --duration 30

It creates one account per simulated user, so it refuses to run against anything but a local server unless
--allow-remote is given. Start that server with TRUST_PROXY=true: each user then gets its own IP
(X-Forwarded-For), as in real life, instead of all of them sharing the per-IP sign-up limit.
"""
from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import sys
import time
import uuid
from collections import defaultdict
from typing import Dict, List, Tuple
from urllib.parse import urlparse

import httpx

PASSWORD = "Vasco-Load-Pw-2026!"

# (weight, name, method, path) — a mix close to what the web app does.
ACTIONS = [
    (15, "auth/me", "POST", "/api/auth/me"),
    (20, "profile", "GET", "/api/profile"),
    (20, "conversations", "GET", "/api/conversations"),
    (10, "conversations?since", "GET", "/api/conversations?since={since}"),
    (15, "save conversation", "PUT", "/api/conversations/{conv}"),
    (8, "models", "GET", "/api/models"),
    (5, "health", "GET", "/api/health"),
    (4, "upload/config", "GET", "/api/upload/config"),
    (3, "usage", "GET", "/api/profile/usage"),
]


class Stats:
    def __init__(self):
        self.times: Dict[str, List[float]] = defaultdict(list)
        self.errors: Dict[str, int] = defaultdict(int)
        self.limited: Dict[str, int] = defaultdict(int)
        self.samples: Dict[str, str] = {}

    def add(self, name: str, seconds: float, status: int, detail: str = "") -> None:
        self.times[name].append(seconds)
        if status == 429:
            self.limited[name] += 1
        elif status == 0 or status >= 500:
            self.errors[name] += 1
            self.samples.setdefault(name, f"{status} {detail[:120]}")


def pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


async def make_user(base: str, i: int) -> Tuple[httpx.AsyncClient, str]:
    ip = f"10.{(i >> 8) & 255}.{i & 255}.{random.randint(2, 250)}"
    c = httpx.AsyncClient(base_url=base, timeout=30, headers={"X-Forwarded-For": ip, "User-Agent": "vasco-load"})
    r = await c.post("/api/auth/register", json={"name": f"Load {i}", "password": PASSWORD,
                                                  "email": f"load.{uuid.uuid4().hex[:12]}@example.com"})
    if r.status_code != 200:
        await c.aclose()
        hint = " (start the server with TRUST_PROXY=true)" if r.status_code == 429 else ""
        raise SystemExit(f"Sign-up of user {i} failed: HTTP {r.status_code} {r.text[:120]}{hint}")
    return c, ip


async def user_loop(c: httpx.AsyncClient, stats: Stats, until: float, n: int) -> None:
    weights = [a[0] for a in ACTIONS]
    convs = [f"load_{n}_{k}" for k in range(3)]
    since = int(time.time() * 1000)
    while time.perf_counter() < until:
        _, name, method, path = random.choices(ACTIONS, weights)[0]
        conv = random.choice(convs)
        url = path.format(conv=conv, since=since)
        body = None
        if method == "PUT":
            body = {"title": f"Charge {conv}", "messages": [
                {"role": "user", "content": "Salam, " + "bla " * random.randint(5, 200)},
                {"role": "assistant", "content": "واخا، " + "نص " * random.randint(5, 200), "status": "done"}]}
        t = time.perf_counter()
        try:
            r = await c.request(method, url, json=body)
            stats.add(name, time.perf_counter() - t, r.status_code, r.text if r.status_code >= 500 else "")
        except httpx.HTTPError as e:
            stats.add(name, time.perf_counter() - t, 0, type(e).__name__)
        await asyncio.sleep(random.uniform(0.05, 0.3))  # a person, not a tight loop


async def main_async(args) -> int:
    host = urlparse(args.base).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote:
        print("Refused: this creates accounts. Run it against a local server, or pass --allow-remote.")
        return 2
    print(f"Load test: {args.users} users for {args.duration}s on {args.base}")
    users = []
    for i in range(args.users):  # sign-ups one by one (Argon2 is meant to be slow)
        users.append(await make_user(args.base, i))
    stats = Stats()
    started = time.perf_counter()
    until = started + args.duration
    await asyncio.gather(*(user_loop(c, stats, until, i) for i, (c, _) in enumerate(users)))
    elapsed = time.perf_counter() - started
    for c, _ in users:
        await c.aclose()

    total = sum(len(v) for v in stats.times.values())
    errors = sum(stats.errors.values())
    limited = sum(stats.limited.values())
    every = [s for v in stats.times.values() for s in v]
    print(f"\n{'endpoint':<22}{'req':>6}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}{'5xx':>6}{'429':>6}")
    for _, name, _, _ in ACTIONS:
        v = stats.times.get(name, [])
        print(f"{name:<22}{len(v):>6}{pct(v, 50) * 1000:>9.0f}{pct(v, 95) * 1000:>9.0f}{pct(v, 99) * 1000:>9.0f}"
              f"{stats.errors[name]:>6}{stats.limited[name]:>6}")
    p95 = pct(every, 95) * 1000
    rate = errors / total if total else 1.0
    print(f"\n{total} requests in {elapsed:.0f}s = {total / elapsed:.1f} req/s · p50 "
          f"{statistics.median(every) * 1000 if every else 0:.0f} ms · p95 {p95:.0f} ms · "
          f"errors {errors} ({rate:.2%}) · rate-limited {limited}")
    for name, sample in stats.samples.items():
        print(f"  first error on {name}: {sample}")

    failed = []
    if rate > args.max_error_rate:
        failed.append(f"error rate {rate:.2%} > {args.max_error_rate:.2%}")
    if p95 > args.p95_ms:
        failed.append(f"p95 {p95:.0f} ms > {args.p95_ms} ms")
    if limited:
        failed.append(f"{limited} requests rate-limited (normal use must never hit the limits)")
    print("Result:", "OK" if not failed else "FAILED — " + "; ".join(failed))
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("base", nargs="?", default="http://127.0.0.1:8000")
    ap.add_argument("--users", type=int, default=20)
    ap.add_argument("--duration", type=int, default=20, help="seconds")
    ap.add_argument("--p95-ms", type=int, default=1500)
    ap.add_argument("--max-error-rate", type=float, default=0.01)
    ap.add_argument("--allow-remote", action="store_true")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
