#!/usr/bin/env python3
"""Zero-dependency 30-minute Hostinger box heartbeat for Katailyst /fleet#hosts.

Reads local container health (default http://127.0.0.1:8080/health) and reports
live status to Katailyst's MCP endpoint via `system.heartbeat({ code, status })`.
Never prints tokens or raw secrets.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_ENV_FILE = Path("/etc/hlt/heartbeat.env")
DEFAULT_MCP_URL = "https://katailyst.com/api/mcp"
DEFAULT_HEALTH_URL = "http://127.0.0.1:8080/health"
MEM_DEGRADED_PCT = 90.0
SWAP_DEGRADED_PCT = 35.0
CPU_STEAL_DEGRADED_PCT = 25.0
OOM_WINDOW_HOURS = 24
CPU_SAMPLE_INTERVAL_S = 0.5
_ISO_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)")


def parse_meminfo(raw: str) -> dict[str, float | None]:
    """Parse Linux /proc/meminfo into memory and swap usage percentages."""
    kb: dict[str, int] = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            kb[key.strip()] = int(parts[0])
    mem_total = kb.get("MemTotal", 0)
    mem_avail = kb.get("MemAvailable", kb.get("MemFree", 0))
    swap_total = kb.get("SwapTotal", 0)
    swap_free = kb.get("SwapFree", 0)
    mem_used_pct = (
        round(((mem_total - mem_avail) / mem_total) * 100.0, 1)
        if mem_total > 0
        else None
    )
    swap_used_pct = (
        round(((swap_total - swap_free) / swap_total) * 100.0, 1)
        if swap_total > 0
        else 0.0
    )
    return {"mem_used_pct": mem_used_pct, "swap_used_pct": swap_used_pct}


def _parse_proc_stat_cpu(raw: str) -> tuple[int, int] | None:
    """Return (steal_jiffies, total_jiffies) from the aggregate `cpu ` line in /proc/stat."""
    for line in raw.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            if len(parts) >= 8 and all(p.isdigit() for p in parts):
                nums = [int(p) for p in parts]
                return nums[7], sum(nums)
            break
    return None


def parse_cpu_steal_pct(raw: str) -> float | None:
    """Compute cumulative CPU steal share from one /proc/stat snapshot."""
    parsed = _parse_proc_stat_cpu(raw)
    if parsed is None:
        return None
    steal, total = parsed
    return round((steal / total) * 100.0, 2) if total > 0 else 0.0


def parse_cpu_steal_delta_pct(before_raw: str, after_raw: str) -> float | None:
    """Compute acute CPU steal share across two /proc/stat snapshots."""
    first = _parse_proc_stat_cpu(before_raw)
    second = _parse_proc_stat_cpu(after_raw)
    if first is None or second is None:
        return None
    delta_steal = second[0] - first[0]
    delta_total = second[1] - first[1]
    if delta_total <= 0 or delta_steal < 0:
        return 0.0
    return min(100.0, round((delta_steal / delta_total) * 100.0, 2))


def _parse_iso_timestamp(line: str) -> datetime | None:
    match = _ISO_TS_RE.match(line.strip())
    if not match:
        return None
    token = match.group(1).replace(",", ".").replace(" ", "T")
    if token.endswith("Z"):
        token = f"{token[:-1]}+00:00"
    elif re.search(r"[+-]\d{4}$", token):
        token = f"{token[:-2]}:{token[-2:]}"
    try:
        dt = datetime.fromisoformat(token)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def count_oom_kills(
    kernel_log: str,
    *,
    now: datetime | None = None,
    window_hours: int = OOM_WINDOW_HOURS,
) -> int:
    """Count definitive kernel OOM-killer events (`Out of memory: Killed process`) within the rolling window."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=window_hours)
    count = 0
    for line in kernel_log.splitlines():
        if "out of memory: killed process" not in line.lower():
            continue
        ts = _parse_iso_timestamp(line)
        if ts is not None and ts < cutoff:
            continue
        count += 1
    return count


def _read_recent_kernel_log(window_hours: int = OOM_WINDOW_HOURS) -> str:
    """Prefer bounded journalctl kernel logs; fall back to ISO-timestamped dmesg."""
    for cmd in (
        ["journalctl", "-k", "--since", f"{window_hours} hours ago", "--output=short-iso", "--no-pager"],
        ["dmesg", "--time-format=iso"],
    ):
        try:
            return subprocess.check_output(
                cmd,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            )
        except Exception:
            continue
    return ""


def collect_host_metrics(
    *,
    meminfo_path: Path = Path("/proc/meminfo"),
    stat_path: Path = Path("/proc/stat"),
    cpu_sample_interval: float = CPU_SAMPLE_INTERVAL_S,
) -> dict[str, Any]:
    """Read Linux host RAM, swap, acute CPU steal, and rolling 24h OOM-kill counts (fail-soft off Linux)."""
    metrics: dict[str, Any] = {
        "mem_used_pct": None,
        "swap_used_pct": None,
        "cpu_steal_pct": None,
        "oom_kills": 0,
    }
    try:
        if meminfo_path.is_file():
            metrics.update(parse_meminfo(meminfo_path.read_text(encoding="utf-8", errors="ignore")))
    except OSError:
        pass
    try:
        if stat_path.is_file():
            before = stat_path.read_text(encoding="utf-8", errors="ignore")
            if cpu_sample_interval > 0:
                time.sleep(cpu_sample_interval)
                after = stat_path.read_text(encoding="utf-8", errors="ignore")
                metrics["cpu_steal_pct"] = parse_cpu_steal_delta_pct(before, after)
            else:
                metrics["cpu_steal_pct"] = parse_cpu_steal_pct(before)
    except (OSError, ValueError):
        pass
    metrics["oom_kills"] = count_oom_kills(_read_recent_kernel_log(OOM_WINDOW_HOURS))
    return metrics


def load_env_file(path: Path = DEFAULT_ENV_FILE) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def probe_local_health(url: str = DEFAULT_HEALTH_URL, timeout: float = 5.0) -> dict[str, Any]:
    if not url:
        return {"reachable": False, "status": "unconfigured"}
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return {
                "reachable": resp.status == 200,
                "http_status": resp.status,
                "status": body.get("status", "unknown"),
                "mode": body.get("mode", "unknown"),
                "agent": body.get("agent"),
                "agent_ref": body.get("agent_ref"),
            }
    except Exception as exc:
        return {"reachable": False, "status": "unreachable", "error": type(exc).__name__}


def running_containers() -> list[str]:
    try:
        out = subprocess.check_output(
            ["docker", "ps", "--format", "{{.Names}}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        return [line.strip() for line in out.splitlines() if line.strip()]
    except Exception:
        return []


def _finite_number(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val)
    return None


def resolve_status(
    health: dict[str, Any],
    containers: list[str],
    metrics: dict[str, Any] | None = None,
) -> tuple[str, str]:
    if metrics:
        oom_raw = metrics.get("oom_kills")
        oom_kills = int(oom_raw) if isinstance(oom_raw, int) and not isinstance(oom_raw, bool) and oom_raw >= 0 else 0
        mem_pct = _finite_number(metrics.get("mem_used_pct"))
        swap_pct = _finite_number(metrics.get("swap_used_pct"))
        steal_pct = _finite_number(metrics.get("cpu_steal_pct"))
        if oom_kills > 0:
            return "degraded", f"host_oom_kills:{min(1000, oom_kills)}"
        if mem_pct is not None and mem_pct >= MEM_DEGRADED_PCT:
            return "degraded", f"host_memory_pressure:{min(100.0, mem_pct)}%"
        if swap_pct is not None and swap_pct >= SWAP_DEGRADED_PCT:
            return "degraded", f"host_swap_thrash:{min(100.0, swap_pct)}%"
        if steal_pct is not None and steal_pct >= CPU_STEAL_DEGRADED_PCT:
            return "degraded", f"host_cpu_steal:{min(100.0, steal_pct)}%"
    if health.get("reachable") and health.get("status") in {"ok", "healthy"}:
        return "healthy", str(health.get("mode") or "health_ok")
    if not health.get("reachable") and any("hermes" in name.lower() for name in containers):
        return "healthy", "docker_hermes_running"
    return "degraded", str(health.get("error") or health.get("status") or "unhealthy")


def build_heartbeat_payload(
    *,
    system_code: str,
    health: dict[str, Any],
    containers: list[str],
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    status, reason = resolve_status(health, containers, metrics)
    arguments: dict[str, Any] = {
        "code": system_code,
        "status": status,
    }
    clean_note = str(reason).strip()[:160] if reason else ""
    if status == "degraded" and clean_note:
        arguments["note"] = clean_note
    if metrics:
        compact_metrics: dict[str, int | float] = {}
        for key in ("mem_used_pct", "swap_used_pct", "cpu_steal_pct"):
            val = _finite_number(metrics.get(key))
            if val is not None and 0.0 <= val <= 100.0:
                compact_metrics[key] = val
        oom_val = metrics.get("oom_kills")
        if isinstance(oom_val, int) and not isinstance(oom_val, bool) and oom_val >= 0:
            compact_metrics["oom_kills"] = min(1000, oom_val)
        compact_metrics["containers"] = min(500, max(0, len(containers)))
        arguments["metrics"] = compact_metrics
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "system.heartbeat",
            "arguments": arguments,
        },
    }


def _mcp_body_has_error(body: str) -> str | None:
    """Detect JSON-RPC or MCP tool errors across JSON and SSE responses."""
    text = body.strip()
    if not text:
        return "empty_response"
    candidates: list[str] = []
    if text.startswith("{"):
        candidates.append(text)
    else:
        for line in text.splitlines():
            if line.startswith("data:"):
                candidates.append(line[5:].strip())
    for raw in candidates:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if parsed.get("error"):
                return "jsonrpc_error"
            result = parsed.get("result")
            if isinstance(result, dict) and result.get("isError") is True:
                return "mcp_tool_error"
            return None
    if '"isError":true' in text or '"isError": true' in text:
        return "mcp_tool_error"
    if '"error":' in text:
        return "jsonrpc_error"
    return None


def send_heartbeat(
    *,
    mcp_url: str,
    token: str,
    payload: dict[str, Any],
    timeout: float = 20.0,
) -> tuple[bool, int, str]:
    req = urllib.request.Request(
        mcp_url,
        data=json.dumps(payload, allow_nan=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            if resp.status < 200 or resp.status >= 300:
                return False, resp.status, f"http_{resp.status}"
            err = _mcp_body_has_error(body)
            if err:
                return False, resp.status, err
            return True, resp.status, "recorded"
    except urllib.error.HTTPError as exc:
        return False, exc.code, f"http_{exc.code}"
    except Exception as exc:
        return False, 0, type(exc).__name__


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    cli_args = parser.parse_args()

    env = {**load_env_file(), **os.environ}
    code = (env.get("HLT_SYSTEM_CODE") or env.get("HLT_SYSTEM_SLUG") or "").strip()
    token = (env.get("KATAILYST_HEARTBEAT_TOKEN") or env.get("KATAILYST2_MCP_TOKEN") or "").strip()
    if not code:
        print(json.dumps({"error": "missing_system_code"}))
        return 1

    mcp_url = (env.get("KATAILYST_MCP_URL") or DEFAULT_MCP_URL).strip()
    health_url = (env.get("HLT_HEALTH_URL") or DEFAULT_HEALTH_URL).strip()
    health = probe_local_health(health_url)
    containers = running_containers()
    metrics = collect_host_metrics()
    status, reason = resolve_status(health, containers, metrics)
    payload = build_heartbeat_payload(
        system_code=code, health=health, containers=containers, metrics=metrics
    )

    out: dict[str, Any] = {
        "code": code,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "check": reason,
        "containers": len(containers),
        "metrics": metrics,
        "mode": "dry_run" if cli_args.dry_run else "send",
    }
    if cli_args.dry_run:
        print(json.dumps(out))
        return 0 if status == "healthy" else 1
    if not token:
        out["error"] = "missing_token"
        print(json.dumps(out))
        return 1

    ok, http_code, result = send_heartbeat(mcp_url=mcp_url, token=token, payload=payload)
    out["http"] = http_code
    out["heartbeat"] = result
    print(json.dumps(out))
    return 0 if (ok and status == "healthy") else 1


if __name__ == "__main__":
    raise SystemExit(main())
