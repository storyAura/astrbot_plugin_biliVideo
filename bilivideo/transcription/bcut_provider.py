"""必剪 (BCut) ASR provider.

Cleaned-up version of the original `BcutTranscriber` that emits typed
`TranscriptResult` objects and surfaces failures via `TranscriptionError`.
"""

from __future__ import annotations

import json
import random
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests

from ..core.constants import BCUT_BACKOFF_BASE, BCUT_MAX_RETRIES
from ..core.exceptions import TranscriptionError
from ..core.logging import get_logger
from ..core.types import TranscriptResult, TranscriptSegment

logger = get_logger("BiliVideo/BCut")

API_BASE = "https://member.bilibili.com/x/bcut/rubick-interface"
ENDPOINT_CREATE = f"{API_BASE}/resource/create"
ENDPOINT_COMMIT = f"{API_BASE}/resource/create/complete"
ENDPOINT_TASK = f"{API_BASE}/task"
ENDPOINT_RESULT = f"{API_BASE}/task/result"

_HEADERS = {
    "User-Agent": "Bilibili/1.0.0 (https://www.bilibili.com)",
    "Content-Type": "application/json",
}

# Polling parameters
POLL_INTERVAL_SECONDS = 1.0
POLL_MAX_TRIES = 500


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TranscriptionError("BCut transcription cancelled")


def _host_of(url: str) -> str:
    try:
        return urlparse(url).netloc or "unknown"
    except Exception:
        return "unknown"


def _sleep_backoff(attempt: int, cancel_event: threading.Event | None) -> None:
    """Exponential backoff with jitter; abort promptly on cancel."""

    delay = BCUT_BACKOFF_BASE * (2 ** max(attempt - 1, 0))
    delay += random.uniform(0, BCUT_BACKOFF_BASE)
    deadline = time.monotonic() + delay
    while True:
        _check_cancelled(cancel_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.1))


class BCutTranscriber:
    """Synchronous wrapper around 必剪 ASR.

    Bilibili exposes this for free; the API is HTTP+JSON with multipart
    upload to a presigned URL list. We deliberately stay synchronous so
    callers can run us via `loop.run_in_executor`.
    """

    def transcribe(
        self, file_path: str, cancel_event: threading.Event | None = None
    ) -> TranscriptResult:
        try:
            with requests.Session() as session:
                payload = self._upload(session, file_path, cancel_event)
                _check_cancelled(cancel_event)
                task_id = self._create_task(session, payload["download_url"], cancel_event)
                data = self._await_result(session, task_id, cancel_event)
        except (requests.RequestException, json.JSONDecodeError, KeyError, TimeoutError) as exc:
            raise TranscriptionError(f"BCut ASR failed: {type(exc).__name__}: {exc}") from exc

        result_json = json.loads(data["result"])
        segments: list[TranscriptSegment] = []
        full_pieces: list[str] = []
        for u in result_json.get("utterances", []):
            text = (u.get("transcript") or "").strip()
            if not text:
                continue
            start_ms = float(u.get("start_time", 0))
            end_ms = float(u.get("end_time", 0))
            segments.append(
                TranscriptSegment(
                    start=start_ms / 1000.0,
                    end=end_ms / 1000.0,
                    text=text,
                )
            )
            full_pieces.append(text)

        return TranscriptResult(
            language=result_json.get("language", "zh"),
            full_text=" ".join(full_pieces).strip(),
            segments=tuple(segments),
            raw=result_json,
        )

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    def _upload(
        self,
        session: requests.Session,
        file_path: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        with open(file_path, "rb") as fp:
            data = fp.read()
        if not data:
            raise TranscriptionError("audio file is empty")

        meta = self._post_json(
            session,
            ENDPOINT_CREATE,
            {
                "type": 2,
                "name": "audio.mp3",
                "size": len(data),
                "ResourceFileType": "mp3",
                "model_id": "8",
            },
            stage="resource_create",
            cancel_event=cancel_event,
            allow_retry=True,
        )
        upload_urls = meta["upload_urls"]
        per_size = meta["per_size"]
        in_boss_key = meta["in_boss_key"]
        resource_id = meta["resource_id"]
        upload_id = meta["upload_id"]

        etags: list[str] = []
        for clip, url in enumerate(upload_urls):
            # Large audio means many chunks; without this check a cancelled
            # (timed-out) task would keep uploading for minutes.
            _check_cancelled(cancel_event)
            start = clip * per_size
            end = min((clip + 1) * per_size, len(data))
            etag = self._put_with_retry(
                session,
                url,
                data[start:end],
                stage=f"chunk_put[{clip}]",
                cancel_event=cancel_event,
            )
            etags.append(etag)

        commit = self._post_json(
            session,
            ENDPOINT_COMMIT,
            {
                "InBossKey": in_boss_key,
                "ResourceId": resource_id,
                "Etags": ",".join(etags),
                "UploadId": upload_id,
                "model_id": "8",
            },
            stage="resource_commit",
            cancel_event=cancel_event,
            allow_retry=False,
        )
        return commit

    def _create_task(
        self,
        session: requests.Session,
        download_url: str,
        cancel_event: threading.Event | None = None,
    ) -> str:
        payload = self._post_json(
            session,
            ENDPOINT_TASK,
            {"resource": download_url, "model_id": "8"},
            stage="task_create",
            cancel_event=cancel_event,
            allow_retry=False,
        )
        return payload["task_id"]

    def _await_result(
        self,
        session: requests.Session,
        task_id: str,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        for attempt in range(POLL_MAX_TRIES):
            if cancel_event is not None and cancel_event.is_set():
                raise TranscriptionError("BCut transcription cancelled")
            payload = self._get_json(
                session,
                ENDPOINT_RESULT,
                params={"model_id": 7, "task_id": task_id},
                stage="task_poll",
                cancel_event=cancel_event,
            )
            if payload.get("code") != 0:
                raise TranscriptionError(payload.get("message", "BCut query failed"))
            data = payload["data"]
            state = data.get("state")
            if state == 4:
                return data
            if state == 3:
                raise TranscriptionError(f"BCut task failed (state={state})")
            if attempt and attempt % 30 == 0:
                logger.info(f"BCut polling {attempt}/{POLL_MAX_TRIES}")
            time.sleep(POLL_INTERVAL_SECONDS)
        raise TranscriptionError("BCut task timed out")

    def _put_with_retry(
        self,
        session: requests.Session,
        url: str,
        body: bytes,
        *,
        stage: str,
        cancel_event: threading.Event | None,
    ) -> str:
        host = _host_of(url)
        last_exc: Exception | None = None
        for attempt in range(1, BCUT_MAX_RETRIES + 1):
            _check_cancelled(cancel_event)
            started = time.monotonic()
            try:
                resp = session.put(
                    url,
                    data=body,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=30,
                )
                resp.raise_for_status()
                etag = resp.headers.get("Etag", "").strip('"')
                if attempt > 1:
                    logger.info(
                        f"BCut {stage} succeeded host={host} attempt={attempt} "
                        f"elapsed={time.monotonic() - started:.2f}s"
                    )
                return etag
            except (requests.RequestException, TimeoutError) as exc:
                last_exc = exc
                logger.warning(
                    f"BCut {stage} failed host={host} attempt={attempt}/{BCUT_MAX_RETRIES} "
                    f"elapsed={time.monotonic() - started:.2f}s err={type(exc).__name__}"
                )
                if attempt >= BCUT_MAX_RETRIES:
                    break
                _sleep_backoff(attempt, cancel_event)
        assert last_exc is not None
        raise last_exc

    def _get_json(
        self,
        session: requests.Session,
        url: str,
        *,
        params: dict[str, Any],
        stage: str,
        cancel_event: threading.Event | None,
    ) -> dict[str, Any]:
        host = _host_of(url)
        last_exc: Exception | None = None
        for attempt in range(1, BCUT_MAX_RETRIES + 1):
            _check_cancelled(cancel_event)
            started = time.monotonic()
            try:
                resp = session.get(url, params=params, headers=_HEADERS, timeout=15)
                resp.raise_for_status()
                return resp.json()
            except (requests.RequestException, json.JSONDecodeError, TimeoutError) as exc:
                last_exc = exc
                logger.warning(
                    f"BCut {stage} failed host={host} attempt={attempt}/{BCUT_MAX_RETRIES} "
                    f"elapsed={time.monotonic() - started:.2f}s err={type(exc).__name__}"
                )
                if attempt >= BCUT_MAX_RETRIES:
                    break
                _sleep_backoff(attempt, cancel_event)
        assert last_exc is not None
        raise last_exc

    def _post_json(
        self,
        session: requests.Session,
        url: str,
        body: dict[str, Any],
        *,
        stage: str,
        cancel_event: threading.Event | None = None,
        allow_retry: bool = False,
    ) -> dict[str, Any]:
        """POST JSON to BCut control plane.

        Non-idempotent create/commit/task calls default to `allow_retry=False`.
        """

        host = _host_of(url)
        attempts = BCUT_MAX_RETRIES if allow_retry else 1
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            _check_cancelled(cancel_event)
            started = time.monotonic()
            try:
                resp = session.post(
                    url, data=json.dumps(body), headers=_HEADERS, timeout=15
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise TranscriptionError(payload.get("message", "BCut request failed"))
                return payload["data"]
            except (requests.RequestException, json.JSONDecodeError, TimeoutError) as exc:
                last_exc = exc
                logger.warning(
                    f"BCut {stage} failed host={host} attempt={attempt}/{attempts} "
                    f"elapsed={time.monotonic() - started:.2f}s err={type(exc).__name__}"
                )
                if attempt >= attempts:
                    break
                _sleep_backoff(attempt, cancel_event)
        assert last_exc is not None
        raise last_exc
