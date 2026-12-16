"""Session discovery, multi-instance routing, HTTP JSON-RPC client, and crash telemetry cache."""

from __future__ import annotations

import collections
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class DebugBridgeError(RuntimeError):
    """Structured error raised when communicating with an in-game UnrealPythonDebug bridge."""

    def __init__(self, code: int, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": False, "error_code": self.code, "error": self.message}
        if self.hint:
            payload["hint"] = self.hint
        return payload


@dataclass
class DebugSession:
    session_id: str
    host: str
    port: int
    token: str
    pid: int = 0
    project: str = ""
    project_dir: str = ""
    build_target: str = "Unknown"
    platform: str = "Unknown"
    started_utc: str = ""
    source: str = "discovery"
    file_path: str = ""
    online: bool = False
    last_seen_ts: float = 0.0
    cached_logs: collections.deque[dict[str, Any]] = field(default_factory=lambda: collections.deque(maxlen=500))
    cached_exceptions: collections.deque[dict[str, Any]] = field(default_factory=lambda: collections.deque(maxlen=100))

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def to_summary(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "host": self.host,
            "port": self.port,
            "pid": self.pid,
            "project": self.project,
            "build_target": self.build_target,
            "platform": self.platform,
            "started_utc": self.started_utc,
            "source": self.source,
            "online": self.online,
            "cached_log_count": len(self.cached_logs),
            "cached_exception_count": len(self.cached_exceptions),
        }


def resolve_default_saved_dir() -> Path:
    env_dir = os.environ.get("UPY_DEBUG_SAVED_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()

    # Walk up from this file to locate a .uproject directory if inside Plugins/UnrealPython/Tools/UnrealPythonMCP.
    here = Path(__file__).resolve()
    for parent in here.parents:
        if any(parent.glob("*.uproject")):
            return parent / "Saved" / "UnrealPythonDebug"

    cwd = Path.cwd().resolve()
    for parent in (cwd, *cwd.parents):
        if any(parent.glob("*.uproject")):
            return parent / "Saved" / "UnrealPythonDebug"

    return cwd / "Saved" / "UnrealPythonDebug"


class SessionManager:
    """Manages local auto-discovered and remote UnrealPythonDebug sessions."""

    def __init__(self, saved_dir: Path | None = None, permission_mode: str = "debug") -> None:
        self.saved_dir: Path = (saved_dir or resolve_default_saved_dir()).resolve()
        self.permission_mode: str = permission_mode.lower()
        self._sessions: dict[str, DebugSession] = {}
        self._default_session_id: str = ""
        self._rpc_id: int = 0

    def check_permission(self, required_level: str, tool_name: str) -> None:
        levels = {"readonly": 0, "debug": 1, "full": 2}
        current = levels.get(self.permission_mode, 1)
        needed = levels.get(required_level, 1)
        if current < needed:
            raise DebugBridgeError(
                -32040,
                f"Tool '{tool_name}' requires permission mode '{required_level}', but server is running in '{self.permission_mode}' mode.",
                f"Restart unreal-python-mcp with --mode {required_level} to enable this tool.",
            )

    def _http_request(
        self,
        session: DebugSession,
        method: str,
        path: str,
        body_obj: dict[str, Any] | None = None,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        url = f"{session.base_url}{path}"
        headers = {"Accept": "application/json"}
        if session.token:
            headers["Authorization"] = f"Bearer {session.token}"

        data: bytes | None = None
        if body_obj is not None:
            data = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            if exc.code == 401:
                raise DebugBridgeError(-32041, "Unauthorized: Bearer token rejected by UnrealPythonDebug bridge.", "Verify token matches Saved/UnrealPythonDebug/session_*.json.") from exc
            raise DebugBridgeError(-32042, f"HTTP {exc.code} from {url}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            session.online = False
            raise DebugBridgeError(
                -32043,
                f"Failed to reach UnrealPythonDebug session '{session.session_id}' at {session.base_url}: {exc}",
                "The game/PIE instance may have stopped or crashed. Call runtime_list_sessions to refresh active sessions, or query cached logs.",
            ) from exc

    def _probe_health(self, session: DebugSession, timeout_sec: float = 1.5) -> bool:
        try:
            data = self._http_request(session, "GET", "/health", timeout_sec=timeout_sec)
            if data.get("ok"):
                session.online = True
                session.last_seen_ts = time.time()
                return True
        except DebugBridgeError:
            session.online = False
        return False

    def refresh_sessions(self) -> list[DebugSession]:
        discovered_ids: set[str] = set()
        if self.saved_dir.is_dir():
            for path in sorted(self.saved_dir.glob("session_*.json")):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                sid = str(raw.get("session_id") or "")
                host = str(raw.get("host") or "127.0.0.1")
                port = int(raw.get("port") or 0)
                token = str(raw.get("token") or "")
                if not sid or port <= 0:
                    continue
                discovered_ids.add(sid)
                existing = self._sessions.get(sid)
                if existing is None:
                    existing = DebugSession(
                        session_id=sid,
                        host=host,
                        port=port,
                        token=token,
                        pid=int(raw.get("pid") or 0),
                        project=str(raw.get("project") or ""),
                        project_dir=str(raw.get("project_dir") or ""),
                        build_target=str(raw.get("build_target") or "Unknown"),
                        platform=str(raw.get("platform") or "Unknown"),
                        started_utc=str(raw.get("started_utc") or ""),
                        source="discovery",
                        file_path=str(path),
                    )
                    self._sessions[sid] = existing
                else:
                    existing.host = host
                    existing.port = port
                    existing.token = token
                    existing.file_path = str(path)

        # Probe health of all known sessions.
        for session in list(self._sessions.values()):
            self._probe_health(session)

        # Remove stale discovery sessions that are offline AND have no cached crash telemetry AND file deleted.
        for sid, session in list(self._sessions.items()):
            if session.source == "discovery" and not session.online and sid not in discovered_ids:
                if not session.cached_logs and not session.cached_exceptions:
                    self._sessions.pop(sid, None)

        return sorted(self._sessions.values(), key=lambda s: (not s.online, -s.last_seen_ts, s.session_id))

    def connect_remote(
        self,
        host: str,
        port: int,
        token: str = "",
        alias: str = "",
    ) -> DebugSession:
        sid = alias.strip() or f"remote-{host}-{port}"
        session = DebugSession(
            session_id=sid,
            host=host.strip() or "127.0.0.1",
            port=int(port),
            token=token,
            source="remote",
            platform="Remote",
        )
        if not self._probe_health(session, timeout_sec=3.0):
            raise DebugBridgeError(
                -32044,
                f"Could not connect to remote UnrealPythonDebug bridge at {session.base_url}.",
                "Verify the game is running with UnrealPythonDebug enabled and port forwarding (e.g. adb forward) is active.",
            )
        health = self._http_request(session, "GET", "/health", timeout_sec=3.0)
        if not alias and health.get("session_id"):
            session.session_id = str(health["session_id"])
        if health.get("pid"):
            session.pid = int(health["pid"])
        self._sessions[session.session_id] = session
        self._default_session_id = session.session_id
        return session

    def resolve_session(self, session_id: str = "") -> DebugSession:
        sessions = self.refresh_sessions()
        if session_id:
            target = self._sessions.get(session_id)
            if target is None:
                raise DebugBridgeError(
                    -32045,
                    f"Session '{session_id}' not found.",
                    "Call runtime_list_sessions to view available session IDs.",
                )
            return target

        if self._default_session_id and self._default_session_id in self._sessions:
            cand = self._sessions[self._default_session_id]
            if cand.online:
                return cand

        online = [s for s in sessions if s.online]
        if online:
            self._default_session_id = online[0].session_id
            return online[0]

        if sessions:
            return sessions[0]

        raise DebugBridgeError(
            -32046,
            f"No active UnrealPythonDebug sessions discovered in '{self.saved_dir}'.",
            "Start Unreal Editor / PIE / Standalone game with UnrealPython enabled (and -DisablePython), or call runtime_connect_remote.",
        )

    def _cache_telemetry(self, session: DebugSession, method: str, result: dict[str, Any]) -> None:
        if method == "log.query":
            for entry in result.get("entries", []):
                session.cached_logs.append(entry)
        elif method == "python.get_exceptions":
            for exc in result.get("exceptions", []):
                session.cached_exceptions.append(exc)

    def call_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        session_id: str = "",
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        session = self.resolve_session(session_id)
        if not session.online:
            if method == "log.query" and session.cached_logs:
                return {
                    "cached_after_disconnect": True,
                    "session_id": session.session_id,
                    "entries": list(session.cached_logs),
                    "count": len(session.cached_logs),
                }
            if method == "python.get_exceptions" and session.cached_exceptions:
                return {
                    "cached_after_disconnect": True,
                    "session_id": session.session_id,
                    "exceptions": list(session.cached_exceptions),
                    "count": len(session.cached_exceptions),
                }
            raise DebugBridgeError(
                -32043,
                f"Session '{session.session_id}' is currently offline.",
                "Restart PIE/Game or call runtime_list_sessions to select an online session.",
            )

        self._rpc_id += 1
        req_params = dict(params or {})
        req_params.setdefault("timeout_sec", timeout_sec)
        payload = {
            "jsonrpc": "2.0",
            "id": self._rpc_id,
            "method": method,
            "params": req_params,
        }

        envelope = self._http_request(session, "POST", "/rpc", body_obj=payload, timeout_sec=timeout_sec + 2.0)
        if "error" in envelope and envelope["error"] is not None:
            err = envelope["error"]
            hint = ""
            if isinstance(err.get("data"), dict):
                hint = str(err["data"].get("hint") or "")
            raise DebugBridgeError(int(err.get("code", -32000)), str(err.get("message", "Unknown RPC error")), hint)

        result = envelope.get("result", {})
        if isinstance(result, dict):
            self._cache_telemetry(session, method, result)
            result.setdefault("session_id", session.session_id)
        return result
