# tests/test_demo.py — scripts/demo.py: an invented history of every source and a page, no network or keys
import importlib.util
import json
from datetime import datetime, timezone

import pytest

from conftest import FIXTURES, ROOT
from socialdash import jobs
from socialdash.blocks import SPARK_DAYS, WINDOWS

_spec = importlib.util.spec_from_file_location("demo", ROOT / "scripts" / "demo.py")
demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(demo)

NOW = datetime(2026, 10, 19, 12, 30, 7, tzinfo=timezone.utc)
# keys planted in the shared fixture as other people's data: a real collector never writes them
INJECTED = {"user_id", "email", "client_email", "admins", "session", "paging"}
# what a source never gives for a window (docs, "Window 90"): neither Meta nor we have 90-day Instagram reach
NEVER = {("instagram", "90", "reach")}


def _errors(value, path=()):
    """Paths of all {"error"} tiles in the structure (depth-first)."""
    if isinstance(value, dict):
        found = [path] if "error" in value else []
        return found + [p for k, v in value.items() for p in _errors(v, path + (k,))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _errors(v, path + (i,))]
    return []


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """The default demo (200 days) in a temporary folder; "now" is fixed."""
    folder = tmp_path_factory.mktemp("demo")
    data = demo.build(folder, now=NOW)
    return folder, data


def test_page_files_are_in_place(built):
    folder, data = built
    out = folder / "out"
    web = {p.name for p in (ROOT / "web").iterdir() if p.is_file()}
    assert {p.name for p in out.iterdir()} == web | {"data.json", "health.json"}
    assert json.loads((out / "data.json").read_text(encoding="utf-8")) == json.loads(json.dumps(data))
    health = json.loads((out / "health.json").read_text(encoding="utf-8"))
    assert health == {"generated_at": data["generated_at"], "sources": data["health"]}


def test_every_job_has_snapshots_and_status(built):
    folder, data = built
    config = demo.config_for(folder)
    keys = [job.key for job in jobs.enabled(config)]
    assert set(keys) == set(demo.SNAPSHOTS)
    status = json.loads((folder / "data" / "status.json").read_text(encoding="utf-8"))
    assert sorted(status) == sorted(keys)
    assert all(entry["last_ok"] and entry["last_error"] is None for entry in status.values())
    assert {p.name for p in (folder / "data").glob("*.jsonl")} == {f"{key}.jsonl" for key in keys}


def test_no_error_tiles_anywhere(built):
    _, data = built
    assert _errors(data) == []
    json.dumps(data, allow_nan=False)                  # strict JSON: no NaN, no Infinity


def test_all_health_rows_are_ok(built):
    _, data = built
    rows = data["health"]
    assert [r["key"] for r in rows] == list(demo.SNAPSHOTS)
    assert all(r["status"] == "ok" and r["last_error"] is None and r["partial"] is None for r in rows), rows


def test_ui_order_and_metric(built):
    _, data = built
    assert data["ui"] == {"title": "Demo", "utc_offset_hours": 3.0, "windows": list(WINDOWS),
                          "language": "en", "strings": {}, "plurals": {}}
    assert data["order"] == ["threads", "telegram", "linkedin", "instagram", "youtube", "bluesky", "habr",
                             "m_newsletter"]
    assert data["cards"]["m_newsletter"]["kind"] == "metric"
    assert isinstance(data["site"], dict) and isinstance(data["apify"], dict)


def test_every_card_has_audience_and_all_windows(built):
    """Every card has audience, growth, "for the period" and the "views" mode in every window; None only where
    the source never gives the number (NEVER)."""
    _, data = built
    for key in data["order"]:
        card = data["cards"][key]
        assert card["audience"] is not None and card["captured_at"], key
        assert all(card["delta"][w] is not None for w in WINDOWS), (key, card["delta"])
        assert sum(v is not None for _, v in card["spark"]) == SPARK_DAYS, key
        for w in WINDOWS:
            assert card["period"][w], (key, w)
            for row in card["period"][w]:
                if (key, w, row["label"]) not in NEVER:
                    assert row["value"] is not None, (key, w, row)
        views = card.get("views")
        if views:
            for w in WINDOWS:
                if (key, w, "reach") in NEVER:
                    continue
                assert views["total"][w] is not None and views["change"][w] is not None, (key, w, views)


def test_page_has_both_hourly_and_daily_cards(built):
    """The demo page shows both kinds of the "today / yesterday" line: hourly series (Telegram, Instagram) by
    local day, daily ones (the other platforms and the metric) as the last two daily steps with the end day."""
    _, data = built
    cadence = {key: data["cards"][key]["cadence"] for key in data["order"]}
    assert cadence == {"threads": "daily", "telegram": "hourly", "linkedin": "daily", "instagram": "hourly",
                       "youtube": "daily", "bluesky": "daily", "habr": "daily", "m_newsletter": "daily"}
    for key in data["order"]:
        card = data["cards"][key]
        assert card["step_end"] == (data["today"] if cadence[key] == "daily" else None), key
        assert card["today"] is not None and card["yesterday"] is not None, key


def test_overview_charts_site_and_posts_are_filled(built):
    _, data = built
    audience = data["overview"]["audience"]
    assert all(audience["delta"][w] is not None and audience["skipped"][w] == [] for w in WINDOWS)
    weeks = data["overview"]["content_weeks"]
    assert all(None not in row for row in weeks["series"].values()) and None not in weeks["ig_stories"]
    assert len(data["charts"]["telegram_joined_left"]) == SPARK_DAYS
    assert len(data["charts"]["instagram_reach"]) >= SPARK_DAYS - 1
    for w in WINDOWS:
        assert all(k["value"] is not None and k["change"] is not None for k in data["site"]["kpi"][w]), w
        assert data["site"]["sources"][w] and data["site"]["pages"][w], w
    assert data["site"]["notes"] == []
    assert all(isinstance(posts, list) and posts for posts in data["posts"].values())


def test_snapshots_have_the_collectors_formats(built):
    """The last snapshot of every job has the same data fields as the shared fixture's snapshots (they follow
    the collector formats), without the other people's fields planted there."""
    folder, _ = built
    for path in sorted((folder / "data").glob("*.jsonl")):
        last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
        assert set(last) == {"v", "source", "captured_at", "data", "errors"} and last["source"] == path.stem
        fixture = FIXTURES / "all" / "data" / path.name
        if not fixture.exists():
            assert path.stem == "metric-newsletter" and set(last["data"]) == {"value"}
            continue
        expected = json.loads(fixture.read_text(encoding="utf-8").splitlines()[-1])["data"]
        assert set(last["data"]) == set(expected) - INJECTED, path.name


def test_same_now_same_history(tmp_path):
    a = demo.build(tmp_path / "a", days=30, now=NOW)
    b = demo.build(tmp_path / "b", days=30, now=NOW)
    assert a == b
    for path in (tmp_path / "a" / "data").iterdir():
        assert path.read_bytes() == (tmp_path / "b" / "data" / path.name).read_bytes(), path.name


def test_short_history_still_renders_without_errors(tmp_path):
    """Just "connected": windows longer than the history are None with hints, but no error tiles and no missing."""
    data = demo.build(tmp_path, days=3, now=NOW)
    assert _errors(data) == [] and all(r["status"] == "ok" for r in data["health"])
    assert data["cards"]["threads"]["delta"]["90"] is None


def test_rerun_into_own_folder_and_refuse_foreign_one(tmp_path, capsys):
    folder = tmp_path / "demo"
    demo.build(folder, days=3, now=NOW)
    demo.build(folder, days=3, now=NOW)                   # its own earlier folder is overwritten
    foreign = tmp_path / "mine"
    (foreign / "data").mkdir(parents=True)
    (foreign / "data" / "telegram.jsonl").write_text("real snapshots\n", encoding="utf-8")
    assert demo.main(["--days", "3", "--out", str(foreign)]) == 2
    assert "does not look like a demo folder" in capsys.readouterr().err
    assert (foreign / "data" / "telegram.jsonl").read_text(encoding="utf-8") == "real snapshots\n"
    assert not (foreign / "out").exists()


def test_main_prints_how_to_open_the_page(tmp_path, capsys, monkeypatch):
    """The hint calls Python from .venv, like the project's other hints; no .venv yet (the README quick start):
    the system python3 or py -3, not a bare python (on Windows it opens the Microsoft Store)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(demo, "VENV_EXE", tmp_path / demo.VENV_PYTHON)
    assert demo.main(["--days", "3", "--out", "demo"]) == 0
    out = capsys.readouterr().out
    assert f"  {demo.SYSTEM_PYTHON} -m http.server -d demo/out 8765 --bind 127.0.0.1\n" in out
    assert "http://127.0.0.1:8765/" in out
    assert (tmp_path / "demo" / "out" / "index.html").is_file()
    venv_exe = tmp_path / demo.VENV_PYTHON
    venv_exe.parent.mkdir(parents=True)
    venv_exe.write_bytes(b"")
    assert demo.main(["--days", "3", "--out", "demo"]) == 0
    assert f"  {demo.VENV_PYTHON} -m http.server -d demo/out 8765 --bind 127.0.0.1\n" in capsys.readouterr().out
    monkeypatch.chdir(tmp_path / "demo")                    # .venv is not in the current folder: the full path
    assert demo.main(["--days", "3", "--out", "."]) == 0
    assert f"  {venv_exe} -m http.server -d out 8765" in capsys.readouterr().out


@pytest.mark.parametrize("days", ["1", "0", "x", "731"])
def test_bad_days_is_usage_error(days, capsys):
    with pytest.raises(SystemExit) as e:
        demo.main(["--days", days])
    assert e.value.code == 2 and "--days" in capsys.readouterr().err


def test_language_ru_gives_the_russian_page(tmp_path, capsys):
    """--language ru: the same demo, the page in Russian. The ui carries the Russian catalog, static health
    labels are translated, and the invented content (the title, the metric) stays as it is. What the script
    prints is a diagnostic and stays English."""
    assert demo.main(["--days", "3", "--out", str(tmp_path), "--language", "ru"]) == 0
    assert "Demo ready:" in capsys.readouterr().out
    data = json.loads((tmp_path / "out" / "data.json").read_text(encoding="utf-8"))
    catalog = json.loads((ROOT / "locales" / "ru.json").read_text(encoding="utf-8"))
    assert data["ui"]["language"] == "ru" and data["ui"]["title"] == "Demo"
    assert data["ui"]["strings"] == catalog["strings"] and data["ui"]["plurals"] == catalog["plurals"]
    titles = {row["key"]: row["title"] for row in data["health"]}
    assert titles["telegram"] == catalog["strings"]["Telegram — subscribers"] != "Telegram — subscribers"
    assert titles["metric-newsletter"] == "Newsletter"
    assert _errors(data) == [] and all(row["status"] == "ok" for row in data["health"])


def test_unknown_language_is_usage_error(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        demo.main(["--days", "3", "--out", str(tmp_path), "--language", "xx"])
    assert e.value.code == 2 and "--language" in capsys.readouterr().err
    assert not tmp_path.joinpath("out").exists()
