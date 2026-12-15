from pathlib import Path

import pytest

from conftest import make_config
from socialdash import config, jobs
from socialdash.config import ConfigError


def test_defaults_without_sources(tmp_path):
    cfg = config.from_dict({}, base=tmp_path)
    assert cfg.title == config.DEFAULT_TITLE and cfg.utc_offset_hours == 0 and cfg.language == "en"
    assert (cfg.data_dir, cfg.out_dir, cfg.secrets_dir) == (tmp_path / "data", tmp_path / "out", tmp_path / "secrets")
    assert (cfg.daily_at, cfg.site_at) == ("00:45", "12:45")
    assert cfg.platforms() == [] and not cfg.enabled("telegram") and cfg.source("telegram") == {}


def test_source_is_on_when_its_table_exists():
    cfg = config.from_dict({"sources": {"telegram": {"channel": "x"}, "habr": {"enabled": False, "login": "y"},
                                        "youtube": {"enabled": True}, "site": {"property": "1"}}})
    assert cfg.enabled("telegram") and cfg.enabled("youtube") and cfg.enabled("site")
    assert not cfg.enabled("habr") and cfg.source("habr") == {}          # a disabled source gives no settings
    assert cfg.platforms() == ["telegram", "youtube"]                   # site is not a platform


def test_platform_order_defaults_and_override():
    sources = {name: {} for name in ("habr", "threads", "telegram", "youtube")}
    assert config.from_dict({"sources": sources}).platforms() == ["threads", "telegram", "youtube", "habr"]
    ordered = config.from_dict({"sources": sources, "order": ["youtube", "instagram", "threads"]})
    assert ordered.platforms() == ["youtube", "threads", "telegram", "habr"]   # disabled instagram is skipped


def test_paths_are_relative_to_config_file(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    path.parent.mkdir()
    path.write_text('title = "Panel"\nutc_offset_hours = 5.5\n[paths]\ndata = "../d"\nsecrets = "keys"\n'
                    '[schedule]\ndaily_at = "03:10"\n[sources.habr]\nlogin = "example_user"\n', encoding="utf-8")
    cfg = config.load(path)
    assert cfg.title == "Panel" and cfg.utc_offset_hours == 5.5 and cfg.daily_at == "03:10"
    assert cfg.data_dir == (tmp_path / "d").resolve() and cfg.secrets_dir == (tmp_path / "cfg" / "keys").resolve()
    assert cfg.out_dir == (tmp_path / "cfg" / "out").resolve() and cfg.path == path.resolve()
    assert cfg.secret("habr.json") == cfg.secrets_dir / "habr.json"


@pytest.mark.parametrize("raw, text", [
    ({"utc_offset_hours": "3"}, "utc_offset_hours"),
    ({"utc_offset_hours": True}, "utc_offset_hours"),
    ({"utc_offset_hours": 15}, "out of range"),
    ({"title": ""}, "title"),
    ({"sources": {"twitter": {}}}, "unknown sources: twitter"),
    ({"sources": {"habr": "user"}}, "sources.habr"),
    ({"sources": []}, "must be tables"),
    ({"order": ["site"]}, "order"),
    ({"schedule": {"daily_at": "25:00"}}, "schedule.daily_at"),
    ({"schedule": {"site_at": 1245}}, "schedule.site_at"),
    ({"paths": {"data": ""}}, "paths.data"),
    ({"language": "xx"}, "language: unknown language 'xx'; available: en, "),
])
def test_bad_config_is_explained(raw, text):
    with pytest.raises(ConfigError, match=text):
        config.from_dict(raw)


def test_load_explains_missing_and_broken_file(tmp_path):
    with pytest.raises(ConfigError, match="config.example.toml"):
        config.load(tmp_path / "config.toml")
    broken = tmp_path / "broken.toml"
    broken.write_text("title = \n", encoding="utf-8")
    with pytest.raises(ConfigError, match="TOML error"):
        config.load(broken)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_load_reads_config_saved_by_notepad_or_powershell(tmp_path, encoding):
    """Notepad and `Set-Content -Encoding UTF8` in PowerShell 5.1 write a BOM, and `>` there writes UTF-16:
    tomllib cannot read such a file by itself (a TOML error in the first line)."""
    path = tmp_path / "config.toml"
    path.write_text('title = "Café — Zürich"\n[sources.habr]\nlogin = "example_user"\n', encoding=encoding)
    cfg = config.load(path)
    assert cfg.title == "Café — Zürich" and cfg.source("habr") == {"login": "example_user"}


def test_load_explains_config_not_in_utf8(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes('title = "Café"\n'.encode("cp1252"))      # a legacy Windows code page, not UTF-8
    with pytest.raises(ConfigError, match="UnicodeDecodeError — the file is not UTF-8, save it as UTF-8"):
        config.load(path)


def test_example_config_is_valid_and_covers_every_source():
    """config.example.toml is what a new person copies: it must parse, and every job of every
    source must get all its required settings from it."""
    cfg = config.load(Path(config.ROOT) / "config.example.toml")
    assert sorted(cfg.sources) == sorted(config.SOURCES)
    for job in jobs.JOBS:
        table = cfg.sources[job.source]
        assert all(name in table for name, _ in job.settings), job.key


# --- jobs ---

def test_every_job_has_a_collector_and_a_known_source():
    keys = [job.key for job in jobs.JOBS]
    assert len(keys) == len(set(keys))
    for job in jobs.JOBS:
        assert job.source in config.SOURCES and job.plan in jobs.PLANS and job.timeout > 0
        assert (Path(config.ROOT) / "collectors" / job.script).is_file(), job.script
        # every needed file is a path the job passes in a flag (Telethon appends .session to the session)
        assert set(job.needs) <= {name for _, name in job.files} | {f"{name}.session" for _, name in job.files}


def test_enabled_jobs_follow_config():
    cfg = make_config(sources={"telegram": {"channel": "x"}, "site": {"property": "1"}})
    assert [job.key for job in jobs.enabled(cfg)] == ["telegram", "telegram-stats", "ga4"]
    assert [job.key for job in jobs.enabled(cfg, "hourly")] == ["telegram"]
    assert jobs.enabled(make_config(sources={})) == []


def test_job_args_carry_mode_secret_paths_settings_and_offset(tmp_path):
    cfg = make_config(tmp_path, {"telegram": {"channel": "example_channel"},
                                 "site": {"property": 123456789, "events": ["sign_up", " lead "]},
                                 "instagram": {}, "linkedin": {"profile_url": "https://www.linkedin.com/in/x/"}})
    secrets = cfg.secrets_dir
    assert jobs.args(jobs.BY_KEY["telegram-stats"], cfg) == [
        "stats", "--creds", str(secrets / "telegram.json"), "--session", str(secrets / "telegram"),
        "--channel", "example_channel"]
    assert jobs.args(jobs.BY_KEY["ga4"], cfg) == [
        "--creds", str(secrets / "ga4.json"), "--property", "123456789", "--events", "sign_up,lead",
        "--utc-offset", "7"]
    assert jobs.args(jobs.BY_KEY["instagram"], cfg) == ["profile", "--creds", str(secrets / "instagram.json"),
                                                         "--utc-offset", "7"]
    assert jobs.args(jobs.BY_KEY["linkedin-posts"], cfg) == [
        "posts", "--creds", str(secrets / "apify.json"), "--profile-url", "https://www.linkedin.com/in/x/"]
    assert jobs.args(jobs.BY_KEY["apify"], cfg) == ["--creds", str(secrets / "apify.json")]


def test_missing_settings_and_files(tmp_path):
    cfg = make_config(tmp_path, {"telegram": {"channel": " "}, "habr": {"login": "u"}})
    assert jobs.missing_settings(jobs.BY_KEY["telegram"], cfg) == ["sources.telegram.channel"]
    assert jobs.missing_settings(jobs.BY_KEY["habr"], cfg) == []
    assert jobs.missing_files(jobs.BY_KEY["telegram"], cfg) == ["telegram.json", "telegram.session"]
    cfg.secrets_dir.mkdir(parents=True)
    (cfg.secrets_dir / "telegram.json").write_text("{}", encoding="utf-8")
    assert jobs.missing_files(jobs.BY_KEY["telegram"], cfg) == ["telegram.session"]
    assert jobs.missing_files(jobs.BY_KEY["habr"], cfg) == []


def test_every_collector_accepts_its_job_args(tmp_path):
    """The runner and a collector agree only through the command line: the collector's parse_args
    must accept the arguments jobs.args builds from the config. If they drift apart, the job fails
    with code 2 on the person's machine instead of in the tests."""
    from conftest import load_collector
    cfg = make_config(tmp_path, {
        "threads": {}, "telegram": {"channel": "example_channel"}, "instagram": {}, "youtube": {},
        "linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/", "max_usd": 0.25},
        "bluesky": {"handle": "you.example.org"}, "habr": {"login": "example_user"},
        "site": {"property": "123456789", "events": ["sign_up", "lead"]}})
    for job in jobs.JOBS:
        module = load_collector(job.script.removesuffix(".py"))
        parsed = module.parse_args(jobs.args(job, cfg))      # an extra or unknown flag -> SystemExit
        assert parsed is not None, job.key


def test_all_code_parses_as_python_311():
    """The minimum version is 3.11 (tomllib). The local python is newer: syntax that 3.11 lacks
    would pass here and fail on the person's machine."""
    import ast
    root = Path(config.ROOT)
    files = [root / "run.py", root / "render.py", *sorted((root / "socialdash").rglob("*.py")),
             *sorted((root / "collectors").glob("*.py")), *sorted((root / "scripts").glob("*.py"))]
    assert len(files) > 20
    for path in files:
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 11))
