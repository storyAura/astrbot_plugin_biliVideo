"""Regression: BCut chunk PUT / poll GET retry on transient network errors (#29)."""

from __future__ import annotations

import json
from typing import Any

import pytest
import requests

from bilivideo.transcription import bcut_provider as bp


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload
        self._text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"status={self.status_code}", response=self)

    def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise json.JSONDecodeError("no json", self._text, 0)
        return self._payload


class _FakeSession:
    def __init__(self, put_side_effects: list[Any], get_side_effects: list[Any] | None = None) -> None:
        self.put_side_effects = list(put_side_effects)
        self.get_side_effects = list(get_side_effects or [])
        self.put_calls = 0
        self.get_calls = 0
        self.post_calls = 0

    def put(self, url, data=None, headers=None, timeout=None):
        self.put_calls += 1
        effect = self.put_side_effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect

    def get(self, url, params=None, headers=None, timeout=None):
        self.get_calls += 1
        effect = self.get_side_effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect

    def post(self, url, data=None, headers=None, timeout=None):
        self.post_calls += 1
        return _FakeResponse(payload={"code": 0, "data": {"task_id": "t1", "download_url": "http://x"}})


def test_put_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bp, "BCUT_BACKOFF_BASE", 0.0)
    monkeypatch.setattr(bp.time, "sleep", lambda _s: None)
    session = _FakeSession(
        [
            requests.Timeout("boom"),
            _FakeResponse(headers={"Etag": '"abc"'}),
        ]
    )
    etag = bp.BCutTranscriber()._put_with_retry(
        session, "https://cdn.example/chunk", b"data", stage="chunk_put[0]", cancel_event=None
    )
    assert etag == "abc"
    assert session.put_calls == 2


def test_put_gives_up_after_max_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bp, "BCUT_BACKOFF_BASE", 0.0)
    monkeypatch.setattr(bp.time, "sleep", lambda _s: None)
    monkeypatch.setattr(bp, "BCUT_MAX_RETRIES", 3)
    session = _FakeSession([requests.Timeout("boom")] * 3)
    with pytest.raises(requests.Timeout):
        bp.BCutTranscriber()._put_with_retry(
            session, "https://cdn.example/chunk", b"data", stage="chunk_put[0]", cancel_event=None
        )
    assert session.put_calls == 3


def test_poll_get_retries_transient_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bp, "BCUT_BACKOFF_BASE", 0.0)
    monkeypatch.setattr(bp.time, "sleep", lambda _s: None)
    session = _FakeSession(
        [],
        [
            requests.ConnectionError("reset"),
            _FakeResponse(payload={"code": 0, "data": {"state": 4, "result": "{}"}}),
        ],
    )
    # drive _await_result which uses _get_json
    data = bp.BCutTranscriber()._await_result(session, "task-1", cancel_event=None)
    assert data["state"] == 4
    assert session.get_calls == 2


def test_ytdlp_opts_include_explicit_retries() -> None:
    import inspect

    from bilivideo.downloader.ytdlp_downloader import YtDlpDownloader

    src = inspect.getsource(YtDlpDownloader.download_audio)
    assert '"retries": YTDLP_RETRIES' in src
    assert '"fragment_retries": YTDLP_FRAGMENT_RETRIES' in src
    assert '"extractor_retries": YTDLP_EXTRACTOR_RETRIES' in src
