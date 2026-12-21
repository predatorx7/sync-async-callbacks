#!/usr/bin/env python3
"""Summarize a sync and an async load run.

Reads the k6 summaries and the receiver's callback log, then prints a short
report and writes the same text to `results/report.md`. Uses only the
standard library so it runs without a virtual environment.
"""

import argparse
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"


def percentile(sorted_values: list[float], pct: float) -> float:
    """Return the `pct` percentile of sorted values, interpolating linearly."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct / 100
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (rank - low)


def parse_time(value: Any) -> Optional[float]:
    """Convert a unix number or an ISO 8601 string to unix seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    # Python 3.9 accepts only 3 or 6 fractional digits, so pad to 6.
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def load_json(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        with path.open() as handle:
            return json.load(handle)
    except ValueError:
        raise SystemExit(f"{path} is not valid JSON. Run the k6 script again.")


def counter(summary: dict[str, Any], name: str) -> int:
    metric = summary.get("metrics", {}).get(name)
    if metric is None:
        return 0
    return int(metric.get("values", metric).get("count", 0))


def outcome_lines(summary: dict[str, Any]) -> list[str]:
    accepted = counter(summary, "accepted")
    refused = counter(summary, "refused")
    errors = counter(summary, "errors")
    lines = [
        f"- Total sent: {accepted + refused + errors}",
        f"- Accepted: {accepted}",
        f"- Refused on purpose (429, 503): {refused}",
        f"- Errors: {errors}",
    ]
    dropped = counter(summary, "dropped_iterations")
    if dropped:
        lines.append(
            f"- Not sent because k6 ran out of virtual users: {dropped} "
            "(raise `MAX_VUS`; the load was lighter than planned)"
        )
    return lines


def sync_section(summary: Optional[dict[str, Any]]) -> list[str]:
    lines = ["## Sync", ""]
    if summary is None:
        return lines + ["No sync results. Run `k6 run load/k6/sync.js` first."]
    lines += outcome_lines(summary)
    key = "http_req_duration{endpoint:sync,expected_response:true}"
    values = summary.get("metrics", {}).get(key, {}).get("values")
    if values and "p(50)" in values:
        lines.append(
            "- Latency of accepted requests: "
            f"p50 {values['p(50)']:.0f} ms, p95 {values['p(95)']:.0f} ms, "
            f"p99 {values['p(99)']:.0f} ms"
        )
    else:
        lines.append("- Latency of accepted requests: none (no request was accepted)")
    return lines


def read_callbacks(path: Path) -> list[dict[str, Any]]:
    with path.open() as handle:
        return [json.loads(line) for line in handle if line.strip()]


def fetch_stats(base_url: str) -> Optional[dict[str, Any]]:
    try:
        with urllib.request.urlopen(base_url + "/admin/stats", timeout=3) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def wait_for_drain(base_url: str, expected: int, timeout_s: float) -> str:
    """Poll the receiver until it has `expected` unique callbacks or time runs out."""
    deadline = time.monotonic() + timeout_s
    while True:
        stats = fetch_stats(base_url)
        if stats is None:
            return f"receiver not reachable at {base_url}; skipped the drain wait"
        if stats["unique"] >= expected:
            return f"drained: {stats['unique']} unique callbacks"
        if time.monotonic() >= deadline:
            return f"drain timed out after {timeout_s:.0f} s with {stats['unique']} of {expected}"
        time.sleep(1)


def delay_summary(callbacks: list[dict[str, Any]]) -> tuple[list[float], int]:
    """Return seconds from created_at to arrival for the first valid copy of each id."""
    seen: set[str] = set()
    delays: list[float] = []
    for row in callbacks:
        if not row.get("signature_ok") or row["id"] in seen:
            continue
        seen.add(row["id"])
        created = parse_time(row.get("created_at"))
        if created is not None:
            delays.append(row["received_at"] - created)
    return sorted(delays), len(seen)


def async_section(
    summary: Optional[dict[str, Any]], callbacks_path: Path, drain_note: str
) -> list[str]:
    lines = ["## Async", ""]
    if summary is None:
        return lines + ["No async results. Run `k6 run load/k6/async.js` first."]
    lines += outcome_lines(summary)
    if not callbacks_path.exists():
        return lines + [f"- No callback log at {callbacks_path}. Start the receiver."]
    callbacks = read_callbacks(callbacks_path)
    delays, unique = delay_summary(callbacks)
    accepted = counter(summary, "accepted")
    duplicates = sum(1 for row in callbacks if row.get("duplicate"))
    bad = sum(1 for row in callbacks if not row.get("signature_ok"))
    if delays:
        lines.append(
            "- Time to callback: "
            f"p50 {percentile(delays, 50):.2f} s, p95 {percentile(delays, 95):.2f} s, "
            f"p99 {percentile(delays, 99):.2f} s, max {delays[-1]:.2f} s"
        )
    else:
        lines.append("- Time to callback: none (no callback arrived)")
    lines += [
        f"- Callbacks never received: {max(accepted - unique, 0)} of {accepted} accepted",
        f"- Duplicate deliveries: {duplicates}",
        f"- Bad signatures: {bad}",
        f"- Drain wait: {drain_note}",
    ]
    if unique > accepted:
        lines.append(
            f"- Warning: the log holds {unique} unique callbacks for {accepted} accepted "
            "requests. It probably includes an earlier run; call `POST /admin/reset` "
            "before each async run."
        )
    return lines


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, default=RESULTS)
    parser.add_argument("--receiver-url", default="http://localhost:9000")
    parser.add_argument(
        "--drain-timeout",
        type=float,
        default=60,
        help="seconds to wait for outstanding callbacks (default: 60)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    sync_summary = load_json(args.results_dir / "k6-sync.json")
    async_summary = load_json(args.results_dir / "k6-async.json")
    if sync_summary is None and async_summary is None:
        print(
            f"No k6 summaries in {args.results_dir}. "
            "Run `k6 run load/k6/sync.js` or `k6 run load/k6/async.js` from the repository root.",
            file=sys.stderr,
        )
        return 1

    drain_note = "not needed"
    if async_summary is not None:
        drain_note = wait_for_drain(
            args.receiver_url, counter(async_summary, "accepted"), args.drain_timeout
        )
    parts = [
        "# Load test report",
        "",
        *sync_section(sync_summary),
        "",
        *async_section(async_summary, args.results_dir / "callbacks.jsonl", drain_note),
        "",
    ]
    text = "\n".join(parts)
    print(text)
    (args.results_dir / "report.md").write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
