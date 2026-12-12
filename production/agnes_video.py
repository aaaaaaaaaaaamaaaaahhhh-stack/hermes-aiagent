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
POLL_ATTEMPTS = 90
POLL_INTERVAL_SECONDS = 10
MAX_VIDEO_BYTES = 250 * 1024 * 1024
MAX_REDIRECTS = 5


class AgnesGenerationError(RuntimeError):
    pass


def _configured_api_key(api_key: str | None) -> str:
    if api_key is not None:
        return api_key.strip()
    environment_key = os.environ.get("AGNES_API_KEY", "").strip()
    if environment_key:
        return environment_key

    secret_file = Path.home() / ".secret"
    try:
        lines = secret_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise AgnesGenerationError("could not read the Agnes secret file") from exc

    for line in lines:
        assignment = line.strip()
        if assignment.startswith("export "):
            assignment = assignment[len("export "):].lstrip()
        name, separator, value = assignment.partition("=")
        if separator and name.strip() == "AGNES_API_KEY":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            return value.strip()
    return ""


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


def _download_response(url: str):
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _validate_download_url(current)
        try:
            response = requests.get(
                current, stream=True, timeout=(20, 180), allow_redirects=False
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
                f"Agnes video download returned HTTP {response.status_code}"
            ) from exc
        return response
    raise AgnesGenerationError("Agnes download exceeded the redirect limit")


def _download_video(url: str, output_path: Path) -> None:
    response = _download_response(url)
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
        with os.fdopen(fd, "wb") as stream:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise AgnesGenerationError("Agnes video exceeds the download size limit")
                stream.write(chunk)
        if size == 0:
            raise AgnesGenerationError("Agnes returned an empty video")
        os.replace(temporary_path, output_path)
        temporary_path = None
    except (OSError, ValueError, requests.RequestException) as exc:
        raise AgnesGenerationError(f"Agnes video download failed: {type(exc).__name__}") from exc
    finally:
        response.close()
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def generate_video(prompt: str, output_path: str | Path, *,
                   api_key: str | None = None, sleep=time.sleep) -> Path:
    """Generate and download one 12-second 9:16 video, failing for caller fallback."""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise AgnesGenerationError("Agnes prompt is empty")
    api_key = _configured_api_key(api_key)
    if not api_key:
        raise AgnesGenerationError("AGNES_API_KEY is not configured")

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        response = requests.post(
            f"{BASE_URL}/v1/videos",
            headers=headers,
            json={
                "model": MODEL,
                "prompt": prompt,
                "seconds": "12",
                "mode": "text",
                "size": "720P",
                "aspect_ratio": "9:16",
            },
            timeout=(20, 120),
        )
        response.raise_for_status()
        submission = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AgnesGenerationError(
            f"Agnes submission failed: {type(exc).__name__}"
        ) from exc
    if not isinstance(submission, dict):
        raise AgnesGenerationError("Agnes returned an invalid submission response")
    video_id = submission.get("video_id") or submission.get("id")
    if not isinstance(video_id, str) or not video_id.strip():
        raise AgnesGenerationError("Agnes submission returned no video ID")

    result: dict | None = None
    for attempt in range(POLL_ATTEMPTS):
        if attempt:
            sleep(POLL_INTERVAL_SECONDS)
        try:
            status_response = requests.get(
                f"{BASE_URL}/agnesapi",
                headers=headers,
                params={"video_id": video_id, "model_name": MODEL},
                timeout=(20, 60),
            )
            status_response.raise_for_status()
            data = status_response.json()
        except (requests.RequestException, ValueError) as exc:
            raise AgnesGenerationError(
                f"Agnes status check failed: {type(exc).__name__}"
            ) from exc
        if not isinstance(data, dict):
            raise AgnesGenerationError("Agnes returned an invalid status response")
        status = str(data.get("status", "")).strip().lower()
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
    try:
        _download_video(video_url, output_path)
    except AgnesGenerationError:
        raise
    return output_path
