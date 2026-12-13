"""Small, local event recorder for Hermes YouTube production cycles.

This module deliberately records execution metadata and bounded summaries rather than
prompts, credentials, or complete tool payloads. Child Hermes processes use
``emit_from_env``; the orchestrator owns lifecycle, live terminal display, and reports.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


EVENT_FILE_ENV = "HERMES_YOUTUBE_ACTIVITY_FILE"
REPORT_FILE_ENV = "HERMES_YOUTUBE_ACTIVITY_REPORT"
CYCLE_ID_ENV = "HERMES_YOUTUBE_CYCLE_ID"
_WRITE_LOCK = threading.Lock()
_SECRET_KEY = re.compile(r"(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|authorization|cookie|credential)")
_SECRET_VALUE = re.compile(
    r"(?i)(\b(?:[A-Z0-9_]*(?:API[_-]?)?KEY|[A-Z0-9_]*(?:ACCESS[_-]?|REFRESH[_-]?)?TOKEN|[A-Z0-9_]*SECRET|PASSWORD|AUTHORIZATION|COOKIE)\b\s*[:=]\s*)(?:Bearer\s+)?([^\s,;]+)"
)
_ENV_ASSIGNMENT = re.compile(r"(?im)(\b[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)\b\s*=\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_QUERY_SECRET = re.compile(r"(?i)([?&](?:key|token|api_key|access_token)=)[^&\s]+")
_TOKEN_SHAPES = re.compile(r"\b(?:AIza[0-9A-Za-z_-]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|ya29\.[A-Za-z0-9._-]{16,})\b")
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_YOUTUBE_ID_CONTEXT = re.compile(
    r"(?i)(?:video[_ ]?id\s*[:=]\s*|youtu\.be/|youtube\.com/(?:shorts/|watch\?v=))([A-Za-z0-9_-]{11})"
)
_PROJECT_PATH = str(Path(__file__).resolve().parent) + "/"
_MAX_STRING = 320
_MAX_ITEMS = 12


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def safe_text(value: Any, limit: int = _MAX_STRING) -> str:
    """Redact common secrets and personal contact details, then bound the string."""
    text = str(value)
    text = _SECRET_VALUE.sub(r"\1[REDACTED]", text)
    text = _ENV_ASSIGNMENT.sub(r"\1[REDACTED]", text)
    text = _BEARER.sub("Bearer [REDACTED]", text)
    text = _QUERY_SECRET.sub(r"\1[REDACTED]", text)
    text = _TOKEN_SHAPES.sub("[REDACTED_TOKEN]", text)
    text = _EMAIL.sub("[REDACTED_EMAIL]", text)
    if len(text) > limit:
        text = text[:limit] + f"…[truncated {len(text) - limit} chars]"
    return text


def safe_details(value: Any, *, depth: int = 0) -> Any:
    """Return bounded JSON-safe details without values under sensitive keys."""
    if depth > 4:
        return "[depth limit]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Path):
        return safe_text(str(value))
    if isinstance(value, str):
        return safe_text(value)
    if isinstance(value, dict):
        result = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_ITEMS:
                result["_truncated_fields"] = len(value) - _MAX_ITEMS
                break
            label = safe_text(key, 80)
            result[label] = "[REDACTED]" if _SECRET_KEY.search(label) else safe_details(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        sequence = list(value)
        return [safe_details(item, depth=depth + 1) for item in sequence[:_MAX_ITEMS]] + (
            [f"[truncated {len(sequence) - _MAX_ITEMS} items]"] if len(sequence) > _MAX_ITEMS else []
        )
    return safe_text(f"<{type(value).__name__}>")


def new_event(
    cycle_id: str,
    stage: str,
    action: str,
    status: str,
    details: Any = None,
    *,
    source: str,
    duration_s: float | None = None,
    error: Any = None,
) -> dict[str, Any]:
    allowed = {"STARTED", "SUCCESS", "FAILED", "SKIPPED", "REPORTED", "INFO", "WARNING"}
    normalized_status = str(status).upper()
    if normalized_status not in allowed:
        raise ValueError(f"unsupported activity status: {status}")
    event: dict[str, Any] = {
        "timestamp": _utc_now(),
        "cycle_id": safe_text(cycle_id, 80),
        "event_id": uuid.uuid4().hex,
        "stage": safe_text(stage, 80),
        "action": safe_text(action, 100),
        "status": normalized_status,
        "details": safe_details(details or {}),
        "source": safe_text(source, 120),
    }
    if duration_s is not None:
        event["duration_s"] = round(max(0.0, float(duration_s)), 3)
    if error is not None:
        event["error"] = safe_text(error, 1800)
    return event


def _format_event(event: dict[str, Any]) -> str:
    stamp = str(event.get("timestamp", ""))
    if "T" in stamp:
        stamp = stamp.split("T", 1)[1].replace("Z", " UTC")
    details = event.get("details") or {}
    extra = ""
    if details:
        extra = " | " + json.dumps(details, ensure_ascii=False, separators=(",", ":"))
    if event.get("error"):
        extra += " | error=" + safe_text(event["error"], 220)
    if event.get("duration_s") is not None:
        extra += f" | duration={event['duration_s']}s"
    return f"[{stamp}] {event.get('stage')} {event.get('action')} {event.get('status')}{extra}"


def append_event(event_path: str | Path, report_path: str | Path | None, event: dict[str, Any]) -> bool:
    """Append an event and its readable line under one inter-process lock."""
    event_path = Path(event_path)
    report = Path(report_path) if report_path else None
    try:
        event_path.parent.mkdir(parents=True, exist_ok=True)
        encoded = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with _WRITE_LOCK:
            fd = os.open(event_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                os.write(fd, encoded)
                os.fsync(fd)
                if report is not None:
                    report.parent.mkdir(parents=True, exist_ok=True)
                    rfd = os.open(report, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    try:
                        os.write(rfd, (_format_event(event) + "\n").encode("utf-8"))
                        os.fsync(rfd)
                    finally:
                        os.close(rfd)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
        return True
    except Exception as exc:
        message = f"ACTIVITY_LOGGING_FAILED: {type(exc).__name__}: {safe_text(exc, 180)}"
        stream = getattr(sys, "__stderr__", None) or sys.stderr
        try:
            stream.write(message + "\n")
            stream.flush()
        except Exception:
            pass
        return False


def emit_from_env(
    stage: str,
    action: str,
    status: str,
    details: Any = None,
    *,
    source: str,
    duration_s: float | None = None,
    error: Any = None,
) -> bool:
    """Hook/plugin entry point. It is intentionally a no-op outside a monitored cycle."""
    event_path = os.environ.get(EVENT_FILE_ENV)
    cycle_id = os.environ.get(CYCLE_ID_ENV)
    if not event_path or not cycle_id:
        return False
    event = new_event(cycle_id, stage, action, status, details, source=source,
                      duration_s=duration_s, error=error)
    return append_event(event_path, os.environ.get(REPORT_FILE_ENV), event)


def summarize_tool_result(tool_name: str, result: Any, args: Any = None) -> dict[str, Any]:
    """Summarize an observed tool result without retaining its payload."""
    raw = result if isinstance(result, str) else json.dumps(safe_details(result), ensure_ascii=False, default=str)
    parsed: Any = result
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            parsed = None
    details: dict[str, Any] = {"tool": safe_text(tool_name, 100), "result_chars": len(raw)}
    if isinstance(parsed, dict):
        for key in ("status", "count", "total", "matches", "results_count", "duration", "width", "height", "video_id", "publish_at"):
            if key in parsed and isinstance(parsed[key], (str, int, float, bool)):
                details[key] = safe_details(parsed[key])
    if isinstance(parsed, list):
        details["result_items"] = len(parsed)
    public_args = args if isinstance(args, dict) else {}
    for key in ("query", "keyword", "search_query", "title", "topic"):
        value = public_args.get(key)
        if isinstance(value, str) and value.strip():
            details[key] = safe_text(value, 120)
            break
    if "terminal" in tool_name.lower() and isinstance(public_args.get("command"), str):
        command = public_args["command"].lower()
        operations = (
            ("FOOTAGE", ("pexels", "footage_search", "footage_downloader")),
            ("NARRATION", ("edge_tts", "edge-tts", "narration")),
            ("RENDER", ("ffmpeg", "video_editor", "render")),
            ("QUALITY", ("ffprobe", "quality", "validate")),
            ("PUBLISHING", ("schedule_video", "publish_youtube", "upload")),
            ("ANALYTICS", ("analytics", "channel_stats", "performance")),
            ("LEARNING", ("update_learning", "growth_strategy", "creator_script_learner")),
        )
        for label, needles in operations:
            if any(needle in command for needle in needles):
                details["operation"] = label
                break
    paths = sorted(set(re.findall(re.escape(_PROJECT_PATH) + r"[A-Za-z0-9_./-]+", raw)))
    if paths:
        details["project_paths"] = [safe_text(path, 200) for path in paths[:4]]
    ids = sorted(set(_YOUTUBE_ID_CONTEXT.findall(raw)))
    if ids:
        details["youtube_ids"] = ids[:4]
    http_codes = sorted(set(re.findall(r"\bHTTP\s+(\d{3})\b", raw, flags=re.I)))
    if http_codes:
        details["http_statuses"] = http_codes[:4]
    if isinstance(result, str) and result.lstrip().startswith(("Error executing tool", "Error:", "ERROR:")):
        details["result_error"] = safe_text(result, 220)
    return details


def load_events(event_path: str | Path) -> list[dict[str, Any]]:
    events = []
    with Path(event_path).open(encoding="utf-8") as stream:
        for line in stream:
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    events.append(value)
            except json.JSONDecodeError:
                continue
    return events


def build_report(event_path: str | Path, final_status: str | None = None) -> str:
    """Render a chronological, event-derived report."""
    events = load_events(event_path)
    if not events:
        return "Hermes production activity report\nNo execution events were recorded.\n"
    first = datetime.fromisoformat(events[0]["timestamp"].replace("Z", "+00:00"))
    last = datetime.fromisoformat(events[-1]["timestamp"].replace("Z", "+00:00"))
    duration = max(0.0, (last - first).total_seconds())
    api_events = [e for e in events if e.get("stage") == "model" and e.get("action") == "request_started"]
    route_events = [e for e in events if e.get("stage") == "model" and e.get("action") == "route_selected"]
    fallback_events = [e for e in events if e.get("stage") == "model" and e.get("action") == "provider_fallback_observed"]
    retry_events = [e for e in events if e.get("stage") == "model" and e.get("action") == "retry_started"]
    tool_events = [e for e in events if e.get("stage") in {"research", "execution", "footage", "narration", "render", "publishing", "analytics", "learning", "quality", "metadata"} and e.get("action") == "tool_result"]
    counts = {status: sum(1 for e in tool_events if e.get("status") == status) for status in ("SUCCESS", "FAILED", "SKIPPED")}
    lines = [
        "Hermes YouTube cycle activity report",
        f"Cycle ID: {events[0].get('cycle_id', 'unknown')}",
        f"Started: {events[0].get('timestamp', 'unknown')}",
        f"Last recorded event: {events[-1].get('timestamp', 'unknown')}",
        f"Observed duration: {duration:.3f}s",
        f"Final status: {final_status or 'UNKNOWN / NOT FINALIZED'}",
        f"Model requests started: {len(api_events)}",
        "Observed model routes: " + (", ".join(
            f"{e.get('details', {}).get('provider', 'unknown')}/{e.get('details', {}).get('model', 'unknown')}"
            for e in route_events
        ) or "none"),
        f"Provider fallback transitions: {len(fallback_events)}; retries started: {len(retry_events)}",
        f"Observed tool results: success={counts['SUCCESS']} failed={counts['FAILED']} skipped={counts['SKIPPED']}",
        f"Recorded failures: {sum(1 for e in events if e.get('status') == 'FAILED')}; recorded skips: {sum(1 for e in events if e.get('status') == 'SKIPPED')}",
        "",
        "Stage summaries (derived only from recorded events):",
    ]
    by_stage: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_stage.setdefault(str(event.get("stage", "unknown")), []).append(event)
    for stage, stage_events in sorted(by_stage.items()):
        latest = stage_events[-1]
        lines.append(f"- {stage}: {len(stage_events)} events; last={latest.get('action')} {latest.get('status')}")
    lines.extend([
        "",
        "Chronology (observed execution events; model-reported claims are labeled REPORTED):",
    ])
    lines.extend(_format_event(event) for event in events)
    return "\n".join(lines) + "\n"


class CycleActivity:
    """Parent-process cycle owner with immediate terminal display and durable files."""

    def __init__(self, cycles_dir: str | Path):
        self.cycles_dir = Path(cycles_dir)
        self.cycles_dir.mkdir(parents=True, exist_ok=True)
        previous = self._read_previous_cycle_state()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.cycle_id = f"{stamp}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.event_path = self.cycles_dir / f"cycle_{self.cycle_id}.jsonl"
        self.report_path = self.cycles_dir / f"cycle_{self.cycle_id}_report.txt"
        self.manifest_path = (
            Path(__file__).resolve().parent / "growth_workspace" / "cycles"
            / self.cycle_id / "project.json"
        )
        self._seen_event_ids: set[str] = set()
        self._read_offset = 0
        self._started_monotonic = __import__("time").monotonic()
        fd = os.open(self.event_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        with self.report_path.open("x", encoding="utf-8") as report:
            os.chmod(self.report_path, 0o600)
            report.write(
                "Hermes YouTube cycle activity report\n"
                "State: OPEN; if no cycle-finished event exists, the prior run was interrupted or is still active.\n\n"
            )
        self._write_latest_pointer()
        self.emit("cycle", "started", "STARTED", {"cycle_id": self.cycle_id}, source="orchestrator")
        if previous and not previous.get("finished"):
            self.emit(
                "monitor", "previous_cycle_unfinalized", "INFO",
                {"previous_cycle_id": previous.get("cycle_id"),
                 "last_event": previous.get("last_event"),
                 "meaning": "previous log has no terminal event; its final outcome is unknown"},
                source="activity_monitor",
            )

    def _read_previous_cycle_state(self) -> dict[str, Any] | None:
        pointer = self.cycles_dir / "latest_cycle.json"
        try:
            data = json.loads(pointer.read_text(encoding="utf-8"))
            name = Path(str(data.get("jsonl", ""))).name
            path = self.cycles_dir / name
            events = load_events(path)
            if not events:
                return {"cycle_id": data.get("cycle_id"), "finished": False, "last_event": None}
            finished = any(e.get("stage") == "cycle" and e.get("action") == "finished" for e in events)
            last = events[-1]
            return {"cycle_id": data.get("cycle_id"), "finished": finished,
                    "last_event": f"{last.get('stage')}.{last.get('action')} {last.get('status')}"}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def _write_latest_pointer(self) -> None:
        pointer = self.cycles_dir / "latest_cycle.json"
        data = {"cycle_id": self.cycle_id, "jsonl": self.event_path.name, "report": self.report_path.name}
        fd, temp_name = tempfile.mkstemp(prefix=".latest_cycle_", dir=self.cycles_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as temp:
                json.dump(data, temp, indent=2)
                temp.write("\n")
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp_name, pointer)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def emit(self, stage: str, action: str, status: str, details: Any = None, *, source: str = "orchestrator", duration_s: float | None = None, error: Any = None) -> dict[str, Any] | None:
        self.drain_child_events()
        event = new_event(self.cycle_id, stage, action, status, details, source=source, duration_s=duration_s, error=error)
        if append_event(self.event_path, self.report_path, event):
            self.drain_child_events()
            return event
        return None

    def child_environment(self) -> dict[str, str]:
        env = os.environ.copy()
        env[EVENT_FILE_ENV] = str(self.event_path)
        env[REPORT_FILE_ENV] = str(self.report_path)
        env[CYCLE_ID_ENV] = self.cycle_id
        env["HERMES_ENABLE_PROJECT_PLUGINS"] = "1"
        env["HERMES_YOUTUBE_CANONICAL_MANIFEST"] = str(
            Path(__file__).resolve().parent / "growth_workspace" / "cycles"
            / self.cycle_id / "project.json"
        )
        return env

    def drain_child_events(self) -> int:
        shown = 0
        try:
            with self.event_path.open("rb") as stream:
                stream.seek(self._read_offset)
                while True:
                    line = stream.readline()
                    if not line or not line.endswith(b"\n"):
                        break
                    self._read_offset = stream.tell()
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    event_id = str(event.get("event_id", ""))
                    if event_id and event_id not in self._seen_event_ids:
                        print(_format_event(event), flush=True)
                        self._seen_event_ids.add(event_id)
                        shown += 1
        except Exception as exc:
            stream = getattr(sys, "__stderr__", None) or sys.stderr
            stream.write(f"ACTIVITY_EVENT_READ_FAILED: {type(exc).__name__}: {safe_text(exc, 180)}\n")
            stream.flush()
        return shown

    def finalize(self, status: str, *, details: Any = None, error: Any = None) -> None:
        duration = __import__("time").monotonic() - self._started_monotonic
        self.drain_child_events()
        self.emit("cycle", "finished", status, details or {}, duration_s=duration, error=error)
        try:
            report = build_report(self.event_path, final_status=status)
            temp_path = self.report_path.with_suffix(self.report_path.suffix + ".tmp")
            temp_path.write_text(report, encoding="utf-8")
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.report_path)
        except Exception as exc:
            stream = getattr(sys, "__stderr__", None) or sys.stderr
            stream.write(f"ACTIVITY_REPORT_FINALIZATION_FAILED: {type(exc).__name__}: {safe_text(exc)}\n")
            stream.flush()


def infer_tool_status(status: Any, error_message: Any = None) -> str:
    """Map Hermes' terminal hook outcome to a status that cannot mask failures."""
    value = str(status or "").lower()
    if value in {"blocked", "cancelled", "skipped", "abandoned"}:
        return "SKIPPED"
    if value in {"error", "timeout", "failed", "failure"} or error_message:
        return "FAILED"
    return "SUCCESS" if value in {"ok", "success", ""} else "FAILED"



class CycleResumeActivity:
    """Append a separate recovery journal without replacing original cycle history."""

    def __init__(self, cycles_dir: str | Path, cycle_id: str):
        self.cycles_dir = Path(cycles_dir)
        self.cycle_id = cycle_id
        self.is_resume = True
        self.manifest_path = (Path(__file__).resolve().parent / "growth_workspace" / "cycles"
                              / cycle_id / "project.json")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.event_path = self.cycles_dir / f"cycle_{cycle_id}_resume_{stamp}.jsonl"
        self.report_path = self.cycles_dir / f"cycle_{cycle_id}_resume_{stamp}_report.txt"
        self._read_offset = 0
        self._seen_event_ids: set[str] = set()
        self.emit("cycle", "resume_started", "STARTED", {"cycle_id": cycle_id}, source="orchestrator")

    def emit(self, stage: str, action: str, status: str, details=None, *, source="orchestrator",
             duration_s=None, error=None):
        event = new_event(self.cycle_id, stage, action, status, details or {}, source=source,
                          duration_s=duration_s, error=error)
        append_event(self.event_path, self.report_path, event)
        print(_format_event(event), flush=True)
        return event

    def child_environment(self) -> dict[str, str]:
        env = os.environ.copy()
        env[EVENT_FILE_ENV] = str(self.event_path)
        env[REPORT_FILE_ENV] = str(self.report_path)
        env[CYCLE_ID_ENV] = self.cycle_id
        env["HERMES_ENABLE_PROJECT_PLUGINS"] = "1"
        env["HERMES_YOUTUBE_CANONICAL_MANIFEST"] = str(self.manifest_path)
        return env

    def drain_child_events(self) -> int:
        shown = 0
        try:
            with self.event_path.open("rb") as stream:
                stream.seek(self._read_offset)
                while True:
                    line = stream.readline()
                    if not line or not line.endswith(b"\n"):
                        break
                    self._read_offset = stream.tell()
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    event_id = str(event.get("event_id", ""))
                    if event_id and event_id not in self._seen_event_ids:
                        self._seen_event_ids.add(event_id)
                        if event.get("source") != "orchestrator":
                            print(_format_event(event), flush=True)
                            shown += 1
        except OSError:
            return shown
        return shown

    def finalize(self, status: str, *, details=None, error=None):
        self.emit("cycle", "resume_finished", status, details or {}, error=error)
