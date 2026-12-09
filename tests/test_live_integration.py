"""The daily build gets its live files through src/fetch_mimit.py (offline).

build_fuel_day.fetch_live and latest_day must use the same download as the cron
fetch: retries, validation, the file saved in data/raw/live/ and a line in
manifest.jsonl. Nothing here touches the network.

Usage:
    python -m pytest tests/test_live_integration.py -v
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import build_fuel_day  # noqa: E402
import fetch_mimit  # noqa: E402
from build_fuel_db import PRICES, Config  # noqa: E402
from ingest import FVG_PROVINCES, ROME  # noqa: E402


def make_file(day: dt.date, rows: int = 200) -> bytes:
    lines = [f"Estrazione del {day.isoformat()}", "idImpianto|descCarburante|prezzo|isSelf|dtComu"]
    lines += [f"{i}|Benzina|1.799|1|01/01/2026 08:00:00" for i in range(rows)]
    return ("\n".join(lines) + "\n").encode()


def yesterday() -> dt.date:
    return dt.datetime.now(ROME).date() - dt.timedelta(days=1)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make fetch_mimit.download answer with yesterday's file; return the URLs asked."""
    asked: list[str] = []

    def fake_download(url: str, *args, **kwargs) -> bytes:
        asked.append(url)
        return make_file(yesterday())

    monkeypatch.setattr(fetch_mimit, "download", fake_download)
    return asked


def manifest(data_dir: Path) -> list[dict]:
    path = fetch_mimit.live_dir(data_dir) / "manifest.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_fetch_live_uses_fetch_mimit(tmp_path: Path, served: list[str]) -> None:
    cfg = Config(frozenset(FVG_PROVINCES), tmp_path)
    source, data = build_fuel_day.fetch_live(cfg, PRICES, yesterday())
    saved = fetch_mimit.live_dir(tmp_path) / f"{PRICES}-{yesterday():%Y%m%d}.csv"
    assert source == f"live:raw/live/{saved.name}"
    assert saved.read_bytes() == data == make_file(yesterday())
    assert [m["status"] for m in manifest(tmp_path)] == ["new"]


def test_fetch_live_prefers_the_saved_file(tmp_path: Path, served: list[str]) -> None:
    cfg = Config(frozenset(FVG_PROVINCES), tmp_path)
    build_fuel_day.fetch_live(cfg, PRICES, yesterday())
    build_fuel_day.fetch_live(cfg, PRICES, yesterday())
    assert len(served) == 1, "the second call must read the saved file, not download again"


def test_fetch_live_other_day_is_none(tmp_path: Path, served: list[str]) -> None:
    cfg = Config(frozenset(FVG_PROVINCES), tmp_path)
    assert build_fuel_day.fetch_live(cfg, PRICES, yesterday() - dt.timedelta(days=30)) is None
    assert manifest(tmp_path)[0]["extraction_date"] == yesterday().isoformat()


def test_latest_day_saves_the_file_for_the_build(tmp_path: Path, served: list[str]) -> None:
    day = build_fuel_day.latest_day(tmp_path)
    assert day == yesterday()
    cfg = Config(frozenset(FVG_PROVINCES), tmp_path)
    build_fuel_day.fetch_live(cfg, PRICES, day)
    assert len(served) == 1, "latest_day already saved the file"


def test_latest_day_fails_clearly_when_unreachable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(url: str, *args, **kwargs) -> bytes:
        raise fetch_mimit.FetchError("HTTP 503")

    monkeypatch.setattr(fetch_mimit, "download", down)
    with pytest.raises(RuntimeError, match="cannot be used"):
        build_fuel_day.latest_day(tmp_path)
