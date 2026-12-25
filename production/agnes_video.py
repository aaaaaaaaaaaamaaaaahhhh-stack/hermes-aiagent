"""Bounded client for Agnes AI's text-to-video API."""
from __future__ import annotations

import ipaddress
import os
import socket
import tempfile
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests


BASE_URL = "https://apihub.agnes-ai.com"
MODEL = "agnes-video-2.5-flash"
MAX_VIDEO_BYTES = 250 * 1024 * 1024
MAX_REDIRECTS = 5
SUBMISSION_RETRIES = 240
QUEUE_RETRY_INTERVAL_SECONDS = 1
RETRYABLE_SUBMISSION_STATUSES = {429, 502, 503, 504}
DOWNLOAD_ATTEMPTS = 2
DOWNLOAD_RETRY_INTERVAL_SECONDS = 5
POLL_ATTEMPTS = 36
POLL_INTERVAL_SECONDS = 50
MAX_CYCLE_SECONDS = 40 * 60


class AgnesGenerationError(RuntimeError):
    pass


def _configured_api_key(api_key: str | None) -> str:
    if api_key is not None:
        return api_key.strip()
    return os.environ.get("AGNES_API_KEY", "").strip()


def _validate_download_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise AgnesGenerationError("Agnes returned a non-HTTPS download URL")
    try:
        addresses = {
            ipaddress.ip_address(item[4][0])
            for item in socket.getaddrinfo(parsed.hostname, parsed.port or 443)
        }
    except socket.gaierror as exc:
        raise AgnesGenerationError("Agnes download host could not be resolved") from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise AgnesGenerationError("Agnes returned a non-public download host")


def _download_response(url: str, deadline: float | None = None):
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _validate_download_url(current)
        try:
            remaining = None
            if deadline is not None:
                remaining = max(1.0, deadline - time.monotonic())
                if remaining <= 1.0:
                    raise AgnesGenerationError("Agnes download exceeded the 40-minute cycle limit")
            response = requests.get(
                current, stream=True,
                timeout=(20, min(180, max(1, int(remaining)))) if remaining is not None else (20, 180),
                allow_redirects=False
            )
        except requests.RequestException as exc:
            raise AgnesGenerationError(
                f"Agnes video download request failed: {type(exc).__name__}"
            ) from exc
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise AgnesGenerationError("Agnes download redirect omitted its destination")
            current = urljoin(current, location)
            continue
        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            response.close()
            raise AgnesGenerationError(
                f"Agnes download returned HTTP {response.status_code}"
            ) from exc
        return response
    raise AgnesGenerationError("Agnes download exceeded the redirect limit")


def _submission_error(response) -> tuple[str, int | None]:
    """Extract only the provider error code and HTTP status for retry decisions."""
    status = getattr(response, "status_code", None)
    code = ""
    try:
        payload = response.json()
    except (AttributeError, ValueError, requests.RequestException):
        payload = None
    if isinstance(payload, dict):
        code = str(payload.get("code") or "").strip().lower()
    return code, status


def _submit_video(headers: dict, prompt: str, sleep, deadline: float | None = None) -> dict:
    request = {
        "model": MODEL,
        "prompt": prompt,
        "seconds": "12",
        "mode": "text",
        "size": "720P",
        "aspect_ratio": "9:16",
    }
    for attempt in range(SUBMISSION_RETRIES + 1):
        if deadline is not None and time.monotonic() >= deadline:
            raise AgnesGenerationError("Agnes submission exceeded the 40-minute cycle limit")
        try:
            request_timeout = 120
            if deadline is not None:
                request_timeout = max(1, min(120, int(deadline - time.monotonic())))
            response = requests.post(
                f"{BASE_URL}/v1/videos", headers=headers, json=request,
                timeout=(20, request_timeout),
            )
            response.raise_for_status()
            submission = response.json()
        except (requests.RequestException, ValueError) as exc:
            code, status = _submission_error(getattr(exc, "response", None))
            retryable = code == "video_queue_full" or status in RETRYABLE_SUBMISSION_STATUSES
            if retryable and attempt < SUBMISSION_RETRIES:
                print(
                    f"AGNES_SUBMISSION_RETRY={attempt + 1}/{SUBMISSION_RETRIES}; "
                    f"code={code or status}; delay={QUEUE_RETRY_INTERVAL_SECONDS}s",
                    flush=True,
                )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AgnesGenerationError("Agnes submission exceeded the 40-minute cycle limit")
                    sleep(min(QUEUE_RETRY_INTERVAL_SECONDS, remaining))
                else:
                    sleep(QUEUE_RETRY_INTERVAL_SECONDS)
                continue
            reason = code or (f"HTTP {status}" if status else type(exc).__name__)
            raise AgnesGenerationError(f"Agnes submission failed: {reason}") from exc

        if isinstance(submission, dict) and str(submission.get("code") or "").strip().lower() == "video_queue_full":
            if attempt < SUBMISSION_RETRIES:
                print(
                    f"AGNES_SUBMISSION_RETRY={attempt + 1}/{SUBMISSION_RETRIES}; "
                    f"code=video_queue_full; delay={QUEUE_RETRY_INTERVAL_SECONDS}s",
                    flush=True,
                )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AgnesGenerationError("Agnes submission exceeded the 40-minute cycle limit")
                    sleep(min(QUEUE_RETRY_INTERVAL_SECONDS, remaining))
                else:
                    sleep(QUEUE_RETRY_INTERVAL_SECONDS)
                continue
            raise AgnesGenerationError(
                f"Agnes submission failed: video_queue_full after {SUBMISSION_RETRIES} retries"
            )
        if not isinstance(submission, dict):
            raise AgnesGenerationError("Agnes returned an invalid submission response")
        return submission
    raise AgnesGenerationError(f"Agnes submission exhausted {SUBMISSION_RETRIES} retries")


def _download_video(url: str, output_path: Path, deadline: float | None = None) -> None:
    print(f"AGNES_DOWNLOAD_STARTED=destination={output_path}", flush=True)
    response = _download_response(url, deadline)
    temporary_path: str | None = None
    try:
        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                declared_size = int(content_length)
            except ValueError as exc:
                raise AgnesGenerationError("Agnes returned an invalid content length") from exc
            if declared_size > MAX_VIDEO_BYTES:
                raise AgnesGenerationError("Agnes video exceeds the download size limit")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_path = tempfile.mkstemp(
            prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent
        )
        size = 0
        last_progress_log = 0
        with os.fdopen(fd, "wb") as stream:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if deadline is not None and time.monotonic() >= deadline:
                    raise AgnesGenerationError("Agnes download exceeded the 40-minute cycle limit")
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise AgnesGenerationError("Agnes video exceeds the download size limit")
                stream.write(chunk)
                if size - last_progress_log >= 10 * 1024 * 1024:
                    if content_length:
                        percent = min(100.0, size * 100.0 / int(content_length))
                        print(
                            f"AGNES_DOWNLOAD_PROGRESS={size}/{content_length} bytes ({percent:.1f}%)",
                            flush=True,
                        )
                    else:
                        print(f"AGNES_DOWNLOAD_PROGRESS={size} bytes", flush=True)
                    last_progress_log = size
        if size == 0:
            raise AgnesGenerationError("Agnes returned an empty video")
        os.replace(temporary_path, output_path)
        temporary_path = None
        print(f"AGNES_DOWNLOAD_COMPLETE={size} bytes; path={output_path}", flush=True)
    except (OSError, ValueError, requests.RequestException) as exc:
        detail = str(exc).strip()
        reason = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
        raise AgnesGenerationError(f"Agnes video download failed: {reason}") from exc
    finally:
        response.close()
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def generate_video(prompt: str, output_path: str | Path, *,
                   api_key: str | None = None, sleep=None) -> Path:
    """Generate and download one 12-second 9:16 video, failing for caller fallback."""
    if sleep is None:
        sleep = time.sleep
    deadline = time.monotonic() + MAX_CYCLE_SECONDS
    prompt = str(prompt or "").strip()
    if not prompt:
        raise AgnesGenerationError("Agnes prompt is empty")
    api_key = _configured_api_key(api_key)
    if not api_key:
        raise AgnesGenerationError("AGNES_API_KEY is not configured")

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    print(
        f"AGNES_SUBMISSION_STARTED=model={MODEL}; duration=12s; size=720P; aspect_ratio=9:16",
        flush=True,
    )
    submission = _submit_video(headers, prompt, sleep, deadline)
    video_id = submission.get("video_id") or submission.get("id")
    if not isinstance(video_id, str) or not video_id.strip():
        raise AgnesGenerationError("Agnes submission returned no video ID")
    print("AGNES_SUBMISSION_ACCEPTED=true; starting status polling", flush=True)

    result: dict | None = None
    for attempt in range(POLL_ATTEMPTS):
        if time.monotonic() >= deadline:
            raise AgnesGenerationError("Agnes polling exceeded the 40-minute cycle limit")
        if attempt:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgnesGenerationError("Agnes polling exceeded the 40-minute cycle limit")
            sleep(min(POLL_INTERVAL_SECONDS, remaining))
        try:
            status_timeout = max(1, min(60, int(deadline - time.monotonic())))
            status_response = requests.get(
                f"{BASE_URL}/agnesapi",
                headers=headers,
                params={"video_id": video_id, "model_name": MODEL},
                timeout=(20, status_timeout),
            )
            status_response.raise_for_status()
            data = status_response.json()
        except requests.RequestException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            retryable = (
                isinstance(exc, (requests.ConnectionError, requests.Timeout))
                or status_code in RETRYABLE_SUBMISSION_STATUSES
            )
            if retryable and attempt + 1 < POLL_ATTEMPTS:
                print(
                    f"AGNES_POLL_RETRY={attempt + 1}/{POLL_ATTEMPTS - 1}; "
                    f"status={status_code or type(exc).__name__}; "
                    f"delay={POLL_INTERVAL_SECONDS}s",
                    flush=True,
                )
                continue
            raise AgnesGenerationError(
                f"Agnes status check failed: HTTP {status_code}"
                if status_code else f"Agnes status check failed: {type(exc).__name__}"
            ) from exc
        except ValueError as exc:
            raise AgnesGenerationError("Agnes status check returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise AgnesGenerationError("Agnes returned an invalid status response")
        status = str(data.get("status", "")).strip().lower()
        print(f"AGNES_POLL={attempt + 1}/{POLL_ATTEMPTS}; status={status or 'unknown'}", flush=True)
        if status in {"completed", "success", "succeeded"}:
            result = data
            break
        if status in {"failed", "error", "cancelled"}:
            raise AgnesGenerationError(f"Agnes generation ended with status {status}")
    if result is None:
        raise AgnesGenerationError("Agnes generation timed out")

    video_url = result.get("video_url") or result.get("url")
    if not isinstance(video_url, str) or not video_url.strip():
        raise AgnesGenerationError("Agnes completion response contained no video URL")
    output_path = Path(output_path).resolve()
    print("AGNES_GENERATION_COMPLETE=true; beginning video download", flush=True)
    download_error: AgnesGenerationError | None = None
    for attempt in range(DOWNLOAD_ATTEMPTS):
        if time.monotonic() >= deadline:
            raise AgnesGenerationError("Agnes download exceeded the 40-minute cycle limit")
        try:
            _download_video(video_url, output_path, deadline)
            download_error = None
            break
        except AgnesGenerationError as exc:
            download_error = exc
            if attempt + 1 < DOWNLOAD_ATTEMPTS:
                detail = str(exc).strip()
                print(
                    f"AGNES_DOWNLOAD_RETRY={attempt + 1}/{DOWNLOAD_ATTEMPTS}; "
                    f"reason={detail or type(exc).__name__}; "
                    f"delay={DOWNLOAD_RETRY_INTERVAL_SECONDS}s",
                    flush=True,
                )
                sleep(DOWNLOAD_RETRY_INTERVAL_SECONDS)
    if download_error is not None:
        raise download_error
    return output_path
