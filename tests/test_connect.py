"""What can be connected: which sources are offered, in what order and with what words."""
import json
from datetime import timedelta

import pytest

import render
from conftest import NOW, ROOT, SOURCES, append_snapshot, make_ctx
from socialdash import config, jobs
from socialdash.blocks import connect

METRIC = {"key": "stars", "title": "Stars", "url": "https://example.com/x.json", "path": "n"}


def _ctx(tmp_path, sources=None, **top):
    (tmp_path / "data").mkdir(exist_ok=True)
    return make_ctx(tmp_path / "data", sources=sources, **top)


def _keys(section) -> list[str]:
    return [i["key"] for i in section["items"]]


def test_every_source_of_the_config_is_listed_with_an_existing_guide():
    """A new source without a line in connect.SOURCES would never be offered to a new person."""
    assert sorted(s.key for s in connect.SOURCES) == sorted([*config.SOURCES, jobs.METRIC_SOURCE])
    for source in connect.SOURCES:
        assert (ROOT / source.doc).is_file() and source.level in connect.LEVELS, source.key


def test_nothing_enabled_offers_everything_easiest_first(tmp_path):
    section = connect.section(_ctx(tmp_path, sources={}))
    assert (section["connected"], section["total"]) == (0, 8) and len(section["items"]) == 8
    assert {i["state"] for i in section["items"]} == {"off"}
    free = [i["level"] for i in section["items"] if i["cost"] == "free"]
    assert free == sorted(free) and section["items"][-1]["cost"] == "about $0.72 a month"     # the paid one is last
    first = section["items"][0]
    assert first["key"] == "telegram" and first["prompt"] == (
        "Connect Telegram to my dashboard: read AGENTS.md and docs/sources/telegram.md.")
    assert first["guide"].startswith("https://") and first["guide"].endswith("/docs/sources/telegram.md")


def test_enabled_without_key_file_is_unfinished_and_comes_first(tmp_path):
    section = connect.section(_ctx(tmp_path, sources={k: SOURCES[k] for k in ("habr", "youtube")}))
    first = section["items"][0]
    assert (first["key"], first["state"]) == ("youtube", "unfinished") and "habr" not in _keys(section)
    assert first["missing"] == "missing in the secrets folder: youtube.json"
    assert first["missing"] in first["prompt"] and section["connected"] == 1


def test_source_with_a_snapshot_is_connected_even_without_its_key_file(tmp_path):
    """The key file vanished after a month of work: that is for source health, not for the first set-up."""
    ctx = _ctx(tmp_path, sources={"youtube": SOURCES["youtube"]})
    append_snapshot(ctx, "youtube", (NOW - timedelta(days=3)).isoformat(), {"subscribers": 5})
    assert "youtube" not in _keys(connect.section(ctx))


def test_custom_metric_is_offered_until_there_is_one(tmp_path):
    assert "metrics" in _keys(connect.section(_ctx(tmp_path, sources={})))
    assert "metrics" not in _keys(connect.section(_ctx(tmp_path, sources={}, metrics=[METRIC])))


def test_everything_connected_leaves_no_offers(ctx_all):
    data = render.build(make_ctx(ctx_all.data_dir, metrics=[METRIC]))
    assert data["connect"] == {"connected": 8, "total": 8, "items": []}


def test_offers_hold_no_settings_of_the_person(tmp_path):
    """The phrase is copied into a chat: it names the missing file or setting, never a value from the config."""
    sources = {"telegram": {"channel": "private_name_1"}, "linkedin": {"profile_url": "https://example.com/in/private_name_2"},
               "site": {"property": "999888777"}}
    text = json.dumps(connect.section(_ctx(tmp_path, sources=sources)))
    assert not any(v in text for v in ("private_name_1", "private_name_2", "999888777"))


@pytest.mark.parametrize("key", ["telegram", "m_stars"])
def test_card_says_what_its_source_lacks(tmp_path, key):
    data = render.build(_ctx(tmp_path, sources={"telegram": SOURCES["telegram"]}, metrics=[{**METRIC, "header": "X-Key", "secret": "k.txt"}]))
    assert data["cards"][key]["setup"].startswith("missing in the secrets folder: ")


def test_russian_offer(tmp_path, lang_ru):
    first = connect.section(_ctx(tmp_path, sources={}))["items"][0]
    assert (first["level_text"], first["cost"]) == (connect.t("easy"), connect.t("free")) and first["level_text"] != "easy"
