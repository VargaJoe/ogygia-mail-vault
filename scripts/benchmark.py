#!/usr/bin/env python3
"""Simple runtime benchmark for Ogygia API endpoints.

Runs against a live server and prints avg/p95/max timings for key UI paths:
- messages list page (no total)
- messages count
- message metadata fetch
- message body/content fetch
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.cookiejar import CookieJar
from typing import Any


@dataclass
class Metric:
    name: str
    values_ms: list[float]

    def add(self, ms: float) -> None:
        self.values_ms.append(ms)

    def summary(self) -> dict[str, float]:
        if not self.values_ms:
            return {"avg": 0.0, "p95": 0.0, "max": 0.0}
        vals = sorted(self.values_ms)
        if len(vals) == 1:
            p95 = vals[0]
        else:
            p95_index = max(0, min(len(vals) - 1, math.ceil(len(vals) * 0.95) - 1))
            p95 = vals[p95_index]
        return {
            "avg": statistics.fmean(vals),
            "p95": p95,
            "max": vals[-1],
        }


class ApiClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[Any, float]:
        url = f"{self.base_url}{path}"
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)

        started = time.perf_counter()
        try:
            with self.opener.open(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {raw}") from exc
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        if not raw:
            return None, elapsed_ms
        try:
            return json.loads(raw), elapsed_ms
        except json.JSONDecodeError:
            return raw, elapsed_ms


def unlock_if_needed(client: ApiClient, password: str, vault_path: str | None) -> None:
    status, _ = client.request("GET", "/api/status")
    if not isinstance(status, dict):
        raise RuntimeError("Unexpected /api/status response")
    if not status.get("locked", True):
        return
    payload: dict[str, Any] = {"password": password}
    if vault_path:
        payload["vault_path"] = vault_path
    client.request("POST", "/api/unlock", payload)


def pick_email_id(client: ApiClient, folder: str, limit: int, override_id: int | None) -> int:
    if override_id is not None:
        return override_id
    qs = urllib.parse.urlencode(
        {
            "folder": folder,
            "limit": max(1, min(limit, 50)),
            "offset": 0,
            "sort": "date_desc",
            "include_total": "false",
        }
    )
    data, _ = client.request("GET", f"/api/messages?{qs}")
    if not isinstance(data, dict):
        raise RuntimeError("Unexpected /api/messages response")
    messages = data.get("messages") or []
    if not messages:
        raise RuntimeError("No messages available to benchmark message-open endpoints.")
    first = messages[0]
    return int(first["id"])


def print_summary(metrics: list[Metric]) -> None:
    print("\nBenchmark summary (ms)")
    print(f"{'metric':32} {'avg':>10} {'p95':>10} {'max':>10} {'n':>6}")
    print("-" * 72)
    for metric in metrics:
        s = metric.summary()
        print(
            f"{metric.name:32} {s['avg']:10.1f} {s['p95']:10.1f} {s['max']:10.1f} {len(metric.values_ms):6d}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark Ogygia API on a running instance")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Base URL of running Ogygia server")
    parser.add_argument("--password", required=True, help="Vault master password")
    parser.add_argument("--vault", default=None, help="Optional vault name/path for unlock")
    parser.add_argument("--folder", default="INBOX", help="Folder to benchmark")
    parser.add_argument("--limit", type=int, default=50, help="Page size for list endpoint")
    parser.add_argument("--runs", type=int, default=15, help="Number of measured runs")
    parser.add_argument("--warmup", type=int, default=3, help="Warmup runs")
    parser.add_argument("--email-id", type=int, default=None, help="Use fixed email id for open/content")
    args = parser.parse_args()

    client = ApiClient(args.base_url)
    unlock_if_needed(client, args.password, args.vault)
    email_id = pick_email_id(client, args.folder, args.limit, args.email_id)

    list_metric = Metric("messages_list_no_total", [])
    count_metric = Metric("messages_count", [])
    open_meta_metric = Metric("open_message_meta", [])
    open_body_metric = Metric("open_message_content", [])

    all_rounds = args.warmup + args.runs
    for i in range(all_rounds):
        qs_list = urllib.parse.urlencode(
            {
                "folder": args.folder,
                "limit": args.limit,
                "offset": 0,
                "sort": "date_desc",
                "include_total": "false",
            }
        )
        _, list_ms = client.request("GET", f"/api/messages?{qs_list}")

        qs_count = urllib.parse.urlencode({"folder": args.folder})
        _, count_ms = client.request("GET", f"/api/messages/count?{qs_count}")

        _, meta_ms = client.request("GET", f"/api/messages/{email_id}?include_content=false")
        _, body_ms = client.request("GET", f"/api/messages/{email_id}/content")

        if i >= args.warmup:
            list_metric.add(list_ms)
            count_metric.add(count_ms)
            open_meta_metric.add(meta_ms)
            open_body_metric.add(body_ms)

    print_summary([list_metric, count_metric, open_meta_metric, open_body_metric])


if __name__ == "__main__":
    main()
