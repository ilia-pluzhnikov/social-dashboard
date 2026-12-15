# tests/test_apify.py
import json
import re
import subprocess
import sys
import types

import pytest

import render
from conftest import COLLECTORS, NOW, append_snapshot, load_collector, make_config, make_ctx
from socialdash import jobs
from socialdash.blocks import apify as block
from socialdash.blocks import health

ap = load_collector("apify")

TOKEN = "apify_api_FAKEmain0123456789abcdef"     # короткий: не похож на шаблоны secret_scan
URL = "https://api.apify.com/v2/users/me/limits"


def _limits(used: float, limit: float = 5, start="2026-10-27T00:00:00.000Z", end="2026-11-26T23:59:59.999Z") -> dict:
    return {"data": {
        "monthlyUsageCycle": {"startAt": start, "endAt": end},
        "limits": {"maxMonthlyUsageUsd": limit, "maxMonthlyActorComputeUnits": 1000, "maxActorCount": 100},
        "current": {"monthlyUsageUsd": used, "monthlyActorComputeUnits": 12.5, "actorCount": 3},
    }}


PART = {"used_usd": 0.4449, "limit_usd": 5, "cycle_start": "2026-10-27T00:00:00.000Z",
        "cycle_end": "2026-11-26T23:59:59.999Z"}


class HTTPError(Exception):
    def __init__(self, response):
        super().__init__(f"400 for url: {URL}")
        self.response = response


class Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self)


class ReadTimeout(Exception):
    pass


def _setup(tmp_path, monkeypatch, answer=None, creds=None) -> list:
    """Файл ключей tmp_path/apify.json (creds — его содержимое) и requests без сети: answer — ответ
    (Resp, тело или исключение). Возвращает список вызовов GET."""
    (tmp_path / "apify.json").write_text(json.dumps({"api_token": TOKEN} if creds is None else creds),
                                         encoding="utf-8")
    answer = _limits(0.4449) if answer is None else answer
    calls = []

    def get(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers, "timeout": timeout, "params": params})
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, Resp) else Resp(answer)

    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=get))
    return calls


def _run(capsys, argv) -> tuple[int, str, str]:
    code = ap.main(list(argv))
    out, err = capsys.readouterr()
    assert TOKEN[:16] not in out + err
    return code, out, err


def _creds(tmp_path) -> list[str]:
    return ["--creds", str(tmp_path / "apify.json")]


# --- сборщик ---

def test_snapshot_has_one_account_and_only_four_fields(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch)
    code, out, _ = _run(capsys, _creds(tmp_path))
    snap = json.loads(out)
    assert code == 0 and out.count("\n") == 1
    assert snap["v"] == 1 and snap["source"] == "apify" and snap["errors"] == {}
    assert snap["data"] == {"main": PART}


def test_token_goes_only_in_header(tmp_path, monkeypatch, capsys):
    calls = _setup(tmp_path, monkeypatch)
    _run(capsys, _creds(tmp_path))
    assert calls == [{"url": URL, "headers": {"Authorization": f"Bearer {TOKEN}"}, "timeout": (10, 20), "params": None}]


def test_timeouts_fit_runner_limit():
    # connect + read + 20 с на старт интерпретатора — не дольше срока задания: сборщик сдаётся сам
    assert sum(ap.TIMEOUT) + 20 <= jobs.BY_KEY["apify"].timeout


def test_collector_accepts_runner_arguments(tmp_path, monkeypatch, capsys):
    # аргументы задания собирает socialdash/jobs.py из конфига: сборщик принимает ровно их
    config = make_config(tmp_path, sources={"linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/"}})
    config.secrets_dir.mkdir()
    calls = _setup(config.secrets_dir, monkeypatch)
    code, out, _ = _run(capsys, jobs.args(jobs.BY_KEY["apify"], config))
    assert code == 0 and json.loads(out)["data"] == {"main": PART} and len(calls) == 1


@pytest.mark.parametrize("answer, text", [
    (Resp({"error": {"message": f"bad token {TOKEN}"}}, status=401), "HTTPError HTTP 401: bad token ***"),
    (Resp({"error": {"message": "no"}}, status=402), "HTTPError HTTP 402: no"),
    (ReadTimeout(f"{URL}?token={TOKEN}"), "ReadTimeout"),
])
def test_request_failure_is_exit_1_scrubbed_and_redacted(tmp_path, monkeypatch, capsys, answer, text):
    _setup(tmp_path, monkeypatch, answer)
    code, out, err = _run(capsys, _creds(tmp_path))
    assert (code, out, err.strip()) == (1, "", text) and "api.apify.com" not in err


@pytest.mark.parametrize("creds, text", [({}, "apify.json: нет поля api_token"),
                                         ({"api_token": "  "}, "apify.json: нет поля api_token"),
                                         ([], "apify.json: не объект")])
def test_bad_creds_are_exit_1_before_any_request(tmp_path, monkeypatch, capsys, creds, text):
    calls = _setup(tmp_path, monkeypatch, creds=creds)
    code, out, err = _run(capsys, _creds(tmp_path))
    assert (code, out, err.strip(), calls) == (1, "", text, [])


@pytest.mark.parametrize("content, text", [
    (None, "apify.json: FileNotFoundError"),
    ('{"api_token": "' + TOKEN + '", ', "apify.json: JSONDecodeError"),   # текст исключения цитировал бы кред
])
def test_missing_or_broken_creds_file_is_exit_1(tmp_path, monkeypatch, capsys, content, text):
    calls = _setup(tmp_path, monkeypatch)
    if content is None:
        (tmp_path / "apify.json").unlink()
    else:
        (tmp_path / "apify.json").write_text(content, encoding="utf-8")
    code, out, err = _run(capsys, _creds(tmp_path))
    assert (code, out, err.strip(), calls) == (1, "", text, [])


@pytest.mark.parametrize("body, text", [
    ({"data": {**_limits(1)["data"], "current": {}}}, "нет поля monthlyUsageUsd"),
    ({"data": {**_limits(1)["data"], "current": {"monthlyUsageUsd": True}}}, "нет поля monthlyUsageUsd"),
    ({"data": {**_limits(1)["data"], "limits": {"maxMonthlyUsageUsd": "5"}}}, "нет поля maxMonthlyUsageUsd"),
    ({"data": None}, "нет полей: monthlyUsageUsd, maxMonthlyUsageUsd"),
    ([], "нет полей: monthlyUsageUsd, maxMonthlyUsageUsd"),
])
def test_answer_without_numbers_is_exit_1(tmp_path, monkeypatch, capsys, body, text):
    _setup(tmp_path, monkeypatch, body)
    code, out, err = _run(capsys, _creds(tmp_path))
    assert (code, out, err.strip()) == (1, "", text)


def test_no_cycle_is_partial_error_and_part_stays(tmp_path, monkeypatch, capsys):
    body = {"data": {**_limits(0.4449)["data"], "monthlyUsageCycle": {"startAt": "2026-10-27T00:00:00.000Z"}}}
    _setup(tmp_path, monkeypatch, body)
    code, out, _ = _run(capsys, _creds(tmp_path))
    snap = json.loads(out)
    assert code == 0 and snap["errors"] == {"cycle": "нет поля endAt"}
    assert snap["data"]["main"]["cycle_end"] is None and snap["data"]["main"]["used_usd"] == 0.4449


def test_without_requests_library_says_how_to_install(tmp_path, monkeypatch, capsys):
    (tmp_path / "apify.json").write_text(json.dumps({"api_token": TOKEN}), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "requests", None)          # import requests -> ImportError
    code, out, err = _run(capsys, _creds(tmp_path))
    assert (code, out, err.strip()) == (1, "", ap.NO_REQUESTS)
    # голого python в macOS и Linux часто нет, а в Windows это глобальный Python без requests
    venv = ".venv\\Scripts\\python.exe" if sys.platform == "win32" else ".venv/bin/python"
    assert f"{venv} -m pip install -r requirements.txt" in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Блокнот «UTF-8 с BOM», PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(tmp_path, encoding):
    (tmp_path / "apify.json").write_text(json.dumps({"api_token": f" {TOKEN} "}), encoding=encoding)
    assert ap.load_field(str(tmp_path / "apify.json"), "api_token") == TOKEN


@pytest.mark.parametrize("argv", [[], ["--creds"], ["--days", "3"], ["--creds", "apify.json", "лишний"]])
def test_bad_arguments_are_usage_exit_2(tmp_path, monkeypatch, capsys, argv):
    calls = _setup(tmp_path, monkeypatch)
    code, out, err = _run(capsys, argv)
    assert (code, out, calls) == (2, "", []) and err.startswith("usage: apify.py")


def test_runs_as_a_script_on_its_own(tmp_path):
    # человек запускает сборщик напрямую, без раннера: нет файла ключей — понятная причина, exit 1
    proc = subprocess.run([sys.executable, str(COLLECTORS / "apify.py"), "--creds", str(tmp_path / "нет.json")],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert (proc.returncode, proc.stdout, proc.stderr.strip()) == (1, "", "нет.json: FileNotFoundError")


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "apify.py").read_text(encoding="utf-8")
    assert code in source and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1
    assert "skills" not in source


def test_collector_never_writes_creds():
    src = (COLLECTORS / "apify.py").read_text(encoding="utf-8")
    for w in ("write_text", ".write(", "json.dump(", '"w"', "'w'"):
        assert w not in src, w


# --- блок ---

def _ctx(tmp_path):
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data")


def _part(used=1.0, limit=5, start="2026-09-27T00:00:00.000Z", end="2026-10-26T23:59:59.999Z") -> dict:
    return {"used_usd": used, "limit_usd": limit, "cycle_start": start, "cycle_end": end}


def _row(ctx, captured, part, errors=None) -> dict:
    """Единственная строка раздела по одному снимку."""
    append_snapshot(ctx, "apify", captured, {"main": part}, errors=errors)
    out = block.section(ctx)
    assert out["captured_at"] == captured
    [row] = out["accounts"]
    return row


def test_row_numbers_and_reset_date_in_own_day(tmp_path):
    row = _row(_ctx(tmp_path), "2026-10-12T00:00:00+00:00", _part(used=1.5))
    assert row == {"key": "main", "title": "Apify", "used_usd": 1.5, "limit_usd": 5, "share": 0.3,
                   "resets_on": "2026-10-27",           # 26.10 23:59 UTC = 27.10 06:59 своих суток (UTC+7)
                   "warn": None}


@pytest.mark.parametrize("used, warn", [(3.99, None), (4.0, "потрачено больше 80 % лимита"),
                                        (7.0, "потрачено больше 80 % лимита")])
def test_warns_from_80_percent_of_limit(tmp_path, used, warn):
    row = _row(_ctx(tmp_path), NOW.isoformat(timespec="seconds"), _part(used=used))
    assert row["warn"] == warn


def test_no_pace_forecast_in_first_version(tmp_path):
    # прогноз к концу цикла и предупреждение по темпу — вне первой версии: только факт и доля лимита
    row = _row(_ctx(tmp_path), "2026-10-07T00:00:00+00:00", _part(used=2.0))     # темп дал бы 6 $ из 5
    assert "forecast_usd" not in row and row["warn"] is None and row["share"] == 0.4


def test_without_cycle_keeps_the_numbers(tmp_path):
    row = _row(_ctx(tmp_path), NOW.isoformat(timespec="seconds"), _part(start=None, end="мусор"))
    assert row["used_usd"] == 1.0 and row["resets_on"] is None and row["share"] == 0.2


def test_zero_limit_has_no_share_and_no_crash(tmp_path):
    row = _row(_ctx(tmp_path), NOW.isoformat(timespec="seconds"), _part(used=0, limit=0))
    assert row["share"] is None and row["limit_usd"] == 0 and row["warn"] is None


@pytest.mark.parametrize("part", [{}, {"used_usd": "1", "limit_usd": 5}, {"used_usd": 1, "limit_usd": True}])
def test_garbage_part_is_error_row(tmp_path, part):
    row = _row(_ctx(tmp_path), NOW.isoformat(timespec="seconds"), part)
    assert row == {"key": "main", "title": "Apify", "error": block.NO_NUMBERS}


@pytest.mark.parametrize("data", [{"main": None}, {}, {"main": "1.0"}])
def test_snapshot_without_part_is_error_row(tmp_path, data):
    ctx = _ctx(tmp_path)
    append_snapshot(ctx, "apify", NOW.isoformat(timespec="seconds"), data)
    assert block.section(ctx)["accounts"] == [{"key": "main", "title": "Apify", "error": block.NOT_READ}]


def test_without_snapshot_is_error_tile(tmp_path):
    assert block.section(_ctx(tmp_path)) == {"error": "нет снимка apify"}


def test_extra_snapshot_fields_do_not_reach_data_json(tmp_path):
    ctx = _ctx(tmp_path)
    append_snapshot(ctx, "apify", NOW.isoformat(), {"main": {**_part(), "email": "x@y.z", "api_token": TOKEN},
                                                    "second": _part(used=3), "api_token": TOKEN})
    out = block.section(ctx)
    blob = json.dumps(out)
    assert "x@y.z" not in blob and TOKEN not in blob and [row["key"] for row in out["accounts"]] == ["main"]


def test_build_and_health_on_all_fixture(ctx_all):
    data = render.build(ctx_all)
    [main] = data["apify"]["accounts"]
    assert (main["used_usd"], main["limit_usd"], main["share"], main["resets_on"], main["warn"]) == (
        1.2345, 5, 0.2469, "2026-10-27", None)
    rows = {r["key"]: r for r in data["health"]}
    assert (rows["apify"]["title"], rows["apify"]["threshold_h"], rows["apify"]["status"]) == ("Apify — расход", 26, "ok")
    keys = [r["key"] for r in data["health"]]
    assert keys.index("apify") == keys.index("linkedin-posts") + 1      # расход — рядом с LinkedIn, которому он нужен


def test_no_section_without_linkedin(ctx_all):
    # Apify нужен только скрейпу LinkedIn: выключили LinkedIn — раздела нет
    ctx = make_ctx(ctx_all.data_dir, sources={"telegram": {"channel": "example_channel"}})
    assert render.build(ctx)["apify"] is None


def test_partial_cycle_failure_is_visible_in_health(tmp_path):
    ctx = _ctx(tmp_path)
    append_snapshot(ctx, "apify", NOW.isoformat(), {"main": _part(end=None)}, errors={"cycle": "нет поля endAt"})
    row = {r["key"]: r for r in health.rows(ctx)}["apify"]
    assert row["status"] == "ok" and row["partial"] == {"cycle": "нет поля endAt"}
