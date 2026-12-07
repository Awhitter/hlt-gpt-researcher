"""Atomic, cross-process locked persistence for Hermes ``$HERMES_HOME/auth.json`` seats.

Matches Hermes' pinned ``openai-codex`` credential-pool schema (``agent/credential_pool.py``
and ``hermes_cli/auth.py`` at ``29112bef``):
- Coordinates on Hermes' exact ``auth.lock`` file via ``fcntl.flock`` plus an in-process lock.
- Writes atomically using an ``O_EXCL`` ``0o600`` temporary file, ``fsync``, and ``os.replace``.
- Deduplicates ChatGPT seats by ``chatgpt_account_id`` decoded from JWT claims without ever
  logging tokens or emails.
- Fails closed on unreadable or corrupt ``auth.json`` so existing seats are never wiped.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import stat
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

PROVIDER = "openai-codex"
CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
AUTH_STORE_VERSION = 1
AUTH_LOCK_TIMEOUT_SECONDS = 15.0
SOURCE_MANUAL_DEVICE_CODE = "manual:device_code"
AUTH_TYPE_OAUTH = "oauth"

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}


class AuthStoreError(Exception):
    """Structured persistence error mapped into ``PlanDoorError``."""

    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message


def decode_jwt_claims(token: Any) -> dict[str, Any]:
    """Decode a JWT payload without signature verification (read-only metadata extraction)."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    part = token.split(".")[1]
    padded = part + "=" * (-len(part) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        claims = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def extract_chatgpt_account_id(access_token: Any, id_token: Any = None) -> str | None:
    """Safely extract OpenAI's ``chatgpt_account_id`` claim for seat deduplication."""
    for token in (access_token, id_token):
        claims = decode_jwt_claims(token)
        auth_bag = claims.get("https://api.openai.com/auth")
        if isinstance(auth_bag, Mapping):
            account_id = auth_bag.get("chatgpt_account_id")
            if isinstance(account_id, str) and account_id.strip():
                return account_id.strip()
        top_level = claims.get("chatgpt_account_id")
        if isinstance(top_level, str) and top_level.strip():
            return top_level.strip()
    return None


def default_auth_file_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve ``$HERMES_HOME/auth.json`` matching Hermes' auth store location."""
    environ = env if env is not None else os.environ
    hermes_home = (environ.get("HERMES_HOME") or "").strip()
    path = (Path(hermes_home) if hermes_home else Path.home() / ".hermes") / "auth.json"
    # Seat belt matching Hermes (`hermes_cli/auth.py`): under pytest, refuse to touch real ~/.hermes/auth.json.
    if environ.get("PYTEST_CURRENT_TEST"):
        real_home_auth = (Path.home() / ".hermes" / "auth.json").resolve(strict=False)
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            resolved = path
        if resolved == real_home_auth:
            raise AuthStoreError(
                500,
                "auth_store_unsafe_test_path",
                "refusing to write real ~/.hermes/auth.json during tests; set HERMES_HOME to a temp directory",
            )
    return path


def _process_lock_for(path: Path) -> threading.Lock:
    try:
        key = str(path.resolve(strict=False))
    except OSError:
        key = str(path)
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _auth_store_lock(auth_file: Path, *, timeout_seconds: float = AUTH_LOCK_TIMEOUT_SECONDS):
    """Serialize writes across threads AND processes on Hermes' exact ``auth.lock`` file."""
    proc_lock = _process_lock_for(auth_file)
    if not proc_lock.acquire(timeout=timeout_seconds):
        raise AuthStoreError(503, "auth_store_busy", "timed out waiting for auth store lock")
    try:
        lock_path = auth_file.with_suffix(".lock")
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if fcntl is None:
            yield
            return
        with lock_path.open("a+", encoding="utf-8") as handle:
            deadline = time.monotonic() + max(1.0, timeout_seconds)
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise AuthStoreError(503, "auth_store_busy", "timed out waiting for auth store lock")
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        proc_lock.release()


def _load_auth_store(auth_file: Path) -> dict[str, Any]:
    """Load existing ``auth.json`` fail-closed: never wipe unreadable or corrupt files."""
    if not auth_file.exists():
        return {"version": AUTH_STORE_VERSION, "providers": {}, "credential_pool": {}}
    try:
        raw_text = auth_file.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise AuthStoreError(500, "auth_store_read_failed", "could not read Hermes auth store") from exc
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise AuthStoreError(500, "auth_store_corrupt", "Hermes auth store is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise AuthStoreError(500, "auth_store_corrupt", "Hermes auth store root must be an object")
    parsed.setdefault("version", AUTH_STORE_VERSION)
    if parsed.get("providers") is None:
        parsed["providers"] = {}
    elif not isinstance(parsed["providers"], dict):
        raise AuthStoreError(500, "auth_store_corrupt", "Hermes auth store providers field must be an object")
    if parsed.get("credential_pool") is None:
        parsed["credential_pool"] = {}
    elif not isinstance(parsed["credential_pool"], dict):
        raise AuthStoreError(
            500, "auth_store_corrupt", "Hermes auth store credential_pool field must be an object"
        )
    return parsed


def _atomic_write_auth_store(auth_file: Path, store: dict[str, Any]) -> None:
    """Atomically write ``auth.json`` with ``0o600`` permissions via ``O_EXCL`` temp file + rename."""
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    store["version"] = AUTH_STORE_VERSION
    store["updated_at"] = datetime.now(UTC).isoformat()
    payload = json.dumps(store, indent=2) + "\n"
    tmp_path = auth_file.with_name(f"{auth_file.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    try:
        fd = os.open(
            str(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            stat.S_IRUSR | stat.S_IWUSR,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, auth_file)
        try:
            dir_fd = os.open(str(auth_file.parent), os.O_RDONLY)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
    try:
        auth_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _next_unique_id(existing_ids: set[str]) -> str:
    for _ in range(32):
        candidate = uuid.uuid4().hex[:6]
        if candidate not in existing_ids:
            return candidate
    return uuid.uuid4().hex[:12]


def _next_default_label(entries: list[dict[str, Any]]) -> str:
    existing_labels = {
        str(item.get("label") or "").strip().lower()
        for item in entries
        if isinstance(item, dict)
    }
    slot = len(entries) + 1
    while f"{PROVIDER}-oauth-{slot}".lower() in existing_labels:
        slot += 1
    return f"{PROVIDER}-oauth-{slot}"


def _clear_pool_entry_errors(entry: dict[str, Any]) -> None:
    entry["last_status"] = None
    entry["last_status_at"] = None
    entry["last_error_code"] = None
    entry["last_error_reason"] = None
    entry["last_error_message"] = None
    entry["last_error_reset_at"] = None
    entry.pop("failure_reason", None)


def upsert_codex_seat(
    auth_file: Path,
    *,
    access_token: str,
    refresh_token: str | None = None,
    id_token: str | None = None,
    expires_in: int | float | None = None,
    label: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Atomically add or deduplicate-update a ChatGPT OAuth seat in Hermes' ``auth.json``.

    Deduplicates by ``chatgpt_account_id`` decoded from JWT claims. Preserves all other
    seats and providers untouched. Returns ``{"added": bool, "updated": bool, "seatCount": int}``.
    """
    timestamp = now_iso or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    base_url = (os.getenv("HERMES_CODEX_BASE_URL") or "").strip().rstrip("/") or CODEX_BASE_URL
    incoming_account_id = extract_chatgpt_account_id(access_token, id_token)
    clean_refresh = (refresh_token or "").strip() or None

    with _auth_store_lock(auth_file):
        store = _load_auth_store(auth_file)
        pool_map = store["credential_pool"]
        raw_entries = pool_map.get(PROVIDER)
        if raw_entries is not None and not isinstance(raw_entries, list):
            raise AuthStoreError(
                500, "auth_store_corrupt", "Hermes auth store openai-codex pool must be a list"
            )
        entries: list[dict[str, Any]] = [
            dict(item) for item in (raw_entries or []) if isinstance(item, dict)
        ]

        matched_indices: list[int] = []
        if incoming_account_id:
            for idx, existing in enumerate(entries):
                existing_acct = extract_chatgpt_account_id(existing.get("access_token"))
                if existing_acct and hmac.compare_digest(existing_acct, incoming_account_id):
                    matched_indices.append(idx)

        providers_map = store["providers"]
        singleton = providers_map.get(PROVIDER)
        singleton_tokens = singleton.get("tokens") if isinstance(singleton, dict) else None
        singleton_acct = (
            extract_chatgpt_account_id(singleton_tokens.get("access_token"))
            if isinstance(singleton_tokens, dict)
            else None
        )
        singleton_matches_incoming = bool(
            incoming_account_id
            and singleton_acct
            and hmac.compare_digest(singleton_acct, incoming_account_id)
        )
        suppressed = store.get("suppressed_sources")
        device_code_suppressed = (
            isinstance(suppressed, dict)
            and isinstance(suppressed.get(PROVIDER), list)
            and "device_code" in suppressed[PROVIDER]
        )

        updated = False
        matched_singleton = False
        if matched_indices:
            updated = True
            primary_idx = matched_indices[0]
            duplicate_indices = set(matched_indices[1:])
            target = dict(entries[primary_idx])
            if target.get("source") == "device_code":
                matched_singleton = True
            target["auth_type"] = AUTH_TYPE_OAUTH
            target["access_token"] = access_token
            if clean_refresh:
                target["refresh_token"] = clean_refresh
            target["base_url"] = base_url
            target["last_refresh"] = timestamp
            if label:
                target["label"] = label
            elif not str(target.get("label") or "").strip():
                target["label"] = _next_default_label(entries)
            if isinstance(expires_in, (int, float)) and expires_in > 0:
                target["expires_in"] = int(expires_in)
            target.setdefault("request_count", 0)
            _clear_pool_entry_errors(target)
            entries[primary_idx] = target
            if duplicate_indices:
                entries = [item for idx, item in enumerate(entries) if idx not in duplicate_indices]
        else:
            seed_source = SOURCE_MANUAL_DEVICE_CODE
            if singleton_matches_incoming and not device_code_suppressed:
                updated = True
                matched_singleton = True
                seed_source = "device_code"
            existing_ids = {str(item.get("id") or "") for item in entries if item.get("id")}
            priorities = [
                int(item["priority"]) for item in entries if isinstance(item.get("priority"), int)
            ]
            new_entry: dict[str, Any] = {
                "id": _next_unique_id(existing_ids),
                "label": label or _next_default_label(entries),
                "auth_type": AUTH_TYPE_OAUTH,
                "priority": (max(priorities) + 1) if priorities else 0,
                "source": seed_source,
                "access_token": access_token,
                "last_status": None,
                "last_status_at": None,
                "last_error_code": None,
                "last_error_reason": None,
                "last_error_message": None,
                "last_error_reset_at": None,
                "base_url": base_url,
                "last_refresh": timestamp,
                "request_count": 0,
            }
            if clean_refresh:
                new_entry["refresh_token"] = clean_refresh
            if isinstance(expires_in, (int, float)) and expires_in > 0:
                new_entry["expires_in"] = int(expires_in)
            entries.append(new_entry)

        pool_map[PROVIDER] = entries

        # Keep singleton in lockstep only when it represents this exact same ChatGPT account.
        if isinstance(singleton, dict) and (matched_singleton or singleton_matches_incoming):
            new_singleton_tokens: dict[str, Any] = {"access_token": access_token}
            if clean_refresh:
                new_singleton_tokens["refresh_token"] = clean_refresh
            elif isinstance(singleton_tokens, dict) and singleton_tokens.get("refresh_token"):
                new_singleton_tokens["refresh_token"] = singleton_tokens["refresh_token"]
            singleton["tokens"] = new_singleton_tokens
            singleton["last_refresh"] = timestamp
            singleton.setdefault("auth_mode", "chatgpt")
            if label:
                singleton["label"] = label

        if isinstance(suppressed, dict):
            provider_suppressed = suppressed.get(PROVIDER)
            if isinstance(provider_suppressed, list) and SOURCE_MANUAL_DEVICE_CODE in provider_suppressed:
                suppressed[PROVIDER] = [
                    item for item in provider_suppressed if item != SOURCE_MANUAL_DEVICE_CODE
                ]

        if not store.get("active_provider"):
            store["active_provider"] = PROVIDER

        _atomic_write_auth_store(auth_file, store)

    return {
        "added": not updated,
        "updated": updated,
        "seatCount": len(entries),
    }
