"""Check src/fetch_mimit.py with a fake HTTP session (no network).

Usage:
    python -m pytest tests/test_fetch_mimit.py -v
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import fetch_mimit  # noqa: E402
from fetch_mimit import (  # noqa: E402
    FetchError, download, fetch_all, fetch_dataset, long_date, summary, wait_for_new,
)
from ingest import ROME  # noqa: E402


def make_file(day: dt.date, rows: int = 200, price: str = "1.799") -> bytes:
    lines = [f"Estrazione del {day.isoformat()}", "idImpianto|descCarburante|prezzo|isSelf|dtComu"]
    lines += [f"{i}|Benzina|{price}|1|01/01/2026 08:00:00" for i in range(rows)]
    return ("\n".join(lines) + "\n").encode()


class FakeResponse:
    def __init__(self, status: int = 200, content: bytes = b"", headers: dict | None = None):
        self.status_code, self.content, self.headers = status, content, headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    """Answers with the given items in order (the last one repeats); an Exception is raised."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def get(self, url, **kwargs):
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        if isinstance(answer, Exception):
            raise answer
        return answer


def yesterday() -> dt.date:
    return dt.datetime.now(ROME).date() - dt.timedelta(days=1)


def no_sleep(_: float) -> None:
    pass


def test_download_retries_transient_errors() -> None:
    session = FakeSession(requests.ConnectionError("reset"), FakeResponse(503),
                          requests.Timeout("slow"), FakeResponse(200, b"ok"))
    assert download("u", session, retries=4, sleep=no_sleep) == b"ok"
    assert session.calls == 4


def test_download_gives_up_after_the_retries() -> None:
    session = FakeSession(FakeResponse(502))
    with pytest.raises(FetchError, match="after 3 attempts"):
        download("u", session, retries=2, sleep=no_sleep)
    assert session.calls == 3


def test_download_does_not_retry_not_found() -> None:
    session = FakeSession(FakeResponse(404))
    with pytest.raises(requests.HTTPError):
        download("u", session, retries=4, sleep=no_sleep)
    assert session.calls == 1


def test_download_retries_a_truncated_body() -> None:
    session = FakeSession(FakeResponse(200, b"abc", {"Content-Length": "10"}),
                          FakeResponse(200, b"0123456789", {"Content-Length": "10"}))
    assert download("u", session, retries=2, sleep=no_sleep) == b"0123456789"


def test_download_honours_retry_after() -> None:
    waits: list[float] = []
    session = FakeSession(FakeResponse(429, headers={"Retry-After": "30"}), FakeResponse(200, b"ok"))
    download("u", session, retries=2, backoff=1, sleep=waits.append)
    assert waits == [30.0]


def test_new_then_unchanged_is_idempotent(tmp_path: Path) -> None:
    data = make_file(yesterday())
    session = FakeSession(FakeResponse(200, data))
    first = fetch_dataset("prezzo_alle_8", tmp_path, session)
    second = fetch_dataset("prezzo_alle_8", tmp_path, session)
    assert (first.status, second.status) == ("new", "unchanged")
    saved = tmp_path / first.path
    assert saved.name == f"prezzo_alle_8-{yesterday():%Y%m%d}.csv"
    assert saved.read_bytes() == data  # unchanged bytes
    assert list(saved.parent.glob("*.part")) == []


def test_revised_day_keeps_the_first_copy(tmp_path: Path) -> None:
    day = yesterday()
    first = fetch_dataset("prezzo_alle_8", tmp_path, FakeSession(FakeResponse(200, make_file(day))))
    revised = fetch_dataset("prezzo_alle_8", tmp_path,
                            FakeSession(FakeResponse(200, make_file(day, price="2.001"))))
    assert revised.status == "revised"
    assert (tmp_path / first.path).read_bytes() == make_file(day)
    assert revised.path != first.path and (tmp_path / revised.path).exists()


@pytest.mark.parametrize("body", [b"", b"<html>maintenance</html>\n", make_file(yesterday(), rows=5)])
def test_invalid_file_is_not_saved(tmp_path: Path, body: bytes) -> None:
    result = fetch_dataset("prezzo_alle_8", tmp_path, FakeSession(FakeResponse(200, body)))
    assert result.status == "invalid"
    assert not list((tmp_path / "raw" / "live").glob("*.csv"))


def test_old_extraction_date_is_stale(tmp_path: Path) -> None:
    old = dt.datetime.now(ROME).date() - dt.timedelta(days=5)
    result = fetch_dataset("prezzo_alle_8", tmp_path, FakeSession(FakeResponse(200, make_file(old))),
                           max_lag_days=2)
    assert result.status == "stale" and "5 days" in result.detail


def test_unreachable_is_an_error(tmp_path: Path) -> None:
    result = fetch_dataset("prezzo_alle_8", tmp_path, FakeSession(requests.ConnectionError("down")),
                           retries=1, sleep=no_sleep)
    assert result.status == "error" and "2 attempts" in result.detail


def test_manifest_has_one_line_per_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch_mimit.requests, "Session",
                        lambda: FakeSession(FakeResponse(200, make_file(yesterday()))))
    fetch_all(["prezzo_alle_8", "anagrafica_impianti_attivi"], tmp_path)
    fetch_all(["prezzo_alle_8", "anagrafica_impianti_attivi"], tmp_path)
    lines = (tmp_path / "raw" / "live" / "manifest.jsonl").read_text().splitlines()
    rows = [json.loads(line) for line in lines]
    assert [r["status"] for r in rows] == ["new", "new", "unchanged", "unchanged"]
    assert {r["dataset"] for r in rows} == {"prezzo_alle_8", "anagrafica_impianti_attivi"}
    assert all(len(r["sha256"]) == 64 and r["rows"] == 200 for r in rows)


def test_wait_polls_until_yesterdays_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = make_file(yesterday() - dt.timedelta(days=1))
    session = FakeSession(FakeResponse(200, old), FakeResponse(200, old),
                          FakeResponse(200, make_file(yesterday())))
    monkeypatch.setattr(fetch_mimit.requests, "Session", lambda: session)
    results = wait_for_new(["prezzo_alle_8"], tmp_path, wait_minutes=60, poll_minutes=5, sleep=no_sleep)
    assert session.calls == 3
    assert results[0].extraction_date == yesterday().isoformat()


def test_wait_gives_up_at_the_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = make_file(yesterday() - dt.timedelta(days=1))
    monkeypatch.setattr(fetch_mimit.requests, "Session", lambda: FakeSession(FakeResponse(200, old)))
    results = wait_for_new(["prezzo_alle_8"], tmp_path, wait_minutes=0, poll_minutes=5, sleep=no_sleep)
    assert results[0].extraction_date != yesterday().isoformat()


def test_summary_is_plain_language(tmp_path: Path) -> None:
    day = yesterday()  # a fresh file: an older one would be reported as stale
    session = FakeSession(FakeResponse(200, make_file(day, rows=1234)))
    first = fetch_dataset("prezzo_alle_8", tmp_path, session)
    again = fetch_dataset("prezzo_alle_8", tmp_path, session)
    text = summary([first])
    assert f"Prices of {long_date(day)}: downloaded (1,234 rows)" in text and text.endswith("All good.")
    assert "already on disk" in summary([again])
    down = fetch_dataset("prezzo_alle_8", tmp_path, FakeSession(requests.ConnectionError("x")),
                         retries=0, sleep=no_sleep)
    assert "cannot be reached" in summary([down]) and "needs checking" in summary([down])


def test_long_date() -> None:
    assert long_date(dt.date(2026, 1, 1)) == "1 January 2026"
