# tests/test_habr.py
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import types

import pytest

import render
from conftest import COLLECTORS, FIXTURES, NOW, append_snapshot, load_collector, make_config, make_ctx
from socialdash import blocks, jobs, series
from socialdash.blocks import habr
from socialdash.timeutil import parse_ts

hb = load_collector("habr")

LOGIN = "example_user"
ARGV = ["--login", LOGIN]
API = "https://habr.com/kek/v2"
CARD_URL = f"{API}/users/{LOGIN}/card"
LIST_URL = f"{API}/articles/"
NO_TIME = "нет времени (бюджет 60 с)"
TOO_MANY = "больше 500 публикаций (5 страниц) — список не собирается, поднимите PAGES_MAX в collectors/habr.py"


def _fixture(name: str) -> dict:
    """Ответ Хабра в формате живого API, данные выдуманы: card — карточка профиля (счётчики под список:
    3 статьи, постов и новостей у Хабра больше нет); publications — список автора (queryType=users),
    три публикации, новые первыми."""
    return json.loads((FIXTURES / "habr" / f"{name}.json").read_text(encoding="utf-8"))


BAD_URL = {"httpCode": 400, "message": "Bad Request Url", "data": None, "errorCode": None}   # список без queryType


# --- сборщик ---

class Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self)


class HTTPError(Exception):
    def __init__(self, resp):
        super().__init__(f"{resp.status_code} Client Error: for url: https://habr.com/kek/v2/...")
        self.response = resp


class ConnectionError(Exception):   # noqa: A001 — имя как у requests: оно и попадёт в errors
    pass


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


def _part(url: str, params: dict) -> str:
    if url == CARD_URL:
        return "profile"
    assert url == LIST_URL, url
    return "publications"


class FakeHabr:
    """requests без сети. fail: часть -> исключение; answers: часть -> payload или Resp
    (или функция page -> payload для постраничных ответов); tick — «секунды» на запрос. Список без
    queryType=users — 400, как у живого Хабра."""

    def __init__(self, fail=None, answers=None, clock=None, tick=0.0):
        self.fail, self.answers = fail or {}, answers or {}
        self.clock, self.tick, self.calls = clock, tick, []

    def get(self, url, params=None, headers=None, timeout=None):
        params = dict(params or {})
        part = _part(url, params)
        self.calls.append({"part": part, "url": url, "params": params, "headers": headers, "timeout": timeout})
        if self.clock:
            self.clock.now += self.tick
        if part in self.fail:
            raise self.fail[part]
        if part == "publications" and params.get("queryType") != "users":
            return Resp(BAD_URL, 400)
        answer = self.answers.get(part, _fixture("card" if part == "profile" else part))
        if callable(answer):
            answer = answer(params["page"])
        return answer if isinstance(answer, Resp) else Resp(answer)


def _setup(monkeypatch, habr):
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=habr.get))
    if habr.clock:
        monkeypatch.setattr(hb, "time", habr.clock)
    return habr


def _run(argv, capsys) -> tuple[int, str, str]:
    code = hb.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def _snap(capsys, argv=ARGV) -> dict:
    code, out, _ = _run(list(argv), capsys)
    assert code == 0 and out.count("\n") == 1
    return json.loads(out)


def test_snapshot(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr())
    snap = _snap(capsys)
    assert snap["v"] == 1 and snap["source"] == "habr" and snap["errors"] == {}
    data = snap["data"]
    assert list(data) == ["login", "followers", "karma", "karma_votes", "rating", "rating_pos", "counts",
                          "lists_at", "publications"]
    assert (data["login"], data["followers"], data["karma"], data["karma_votes"]) == (LOGIN, 310, 42, 71)
    assert data["rating"] == 0 and data["rating_pos"] is None
    assert data["counts"] == {"articles": 3, "posts": 0, "news": 0, "comments": 120}
    assert parse_ts(data["lists_at"]) <= parse_ts(snap["captured_at"])     # граница — до запроса списка
    assert [r["id"] for r in data["publications"]] == ["900003", "900002", "900001"]
    # длинный заголовок обрезан до 80 символов
    assert data["publications"][1] == {
        "id": "900002", "published_at": "2026-08-10T12:00:00+00:00",
        "title": "Пример поста 2: длинный заголовок статьи, который не помещается в восемьдесят си",
        "views": 1420, "comments": 8, "favorites": 12, "score": 7}
    # бывший пост: заголовок Хабр сделал из начала текста; хвостовой пробел после обрезки снят
    assert data["publications"][0]["title"] == ("Пример поста 3 — заголовок, который Хабр собрал из начала текста"
                                                " бывшего поста и")
    assert data["publications"][0]["views"] == 5210
    assert "BODY_NOT_STORED" not in json.dumps(snap, ensure_ascii=False)     # тело публикации не хранится


def test_title_falls_back_to_preview(monkeypatch, capsys):
    pubs = _fixture("publications")
    ref = pubs["publicationRefs"]["900003"]
    del ref["titleHtml"]
    ref["previewHtml"] = " Пример поста 3 — начало текста..."
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    # без заголовка — title из превью, без ведущего пробела
    assert _snap(capsys)["data"]["publications"][0]["title"] == "Пример поста 3 — начало текста..."


def test_requests_shape(monkeypatch, capsys):
    habr = _setup(monkeypatch, FakeHabr())
    _snap(capsys)
    assert [c["part"] for c in habr.calls] == ["profile", "publications"]
    assert habr.calls[0]["params"] == {"fl": "ru", "hl": "ru"}
    # queryType=users — без него Хабр отвечает 400; фильтров posts/news больше нет
    assert habr.calls[1]["params"] == {"queryType": "users", "user": LOGIN, "perPage": 100, "page": 1,
                                       "fl": "ru", "hl": "ru"}
    for call in habr.calls:
        assert call["timeout"] == 15
        assert call["headers"] == {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}


def test_login_goes_into_both_requests(monkeypatch, capsys):
    habr = FakeHabr()

    def get(url, params=None, headers=None, timeout=None):
        return habr.get(url.replace("/users/other_user/", f"/users/{LOGIN}/"), params, headers, timeout)

    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=get))
    # автор фикстур — example_user: для другого логина список честно отказывает, а профиль приходит
    snap = _snap(capsys, ["--login", "other_user"])
    assert snap["data"]["login"] == "other_user" and snap["data"]["followers"] == 310
    assert {c["params"].get("user") for c in habr.calls[1:]} == {"other_user"}
    assert snap["errors"] == {"publications": "в списке чужая публикация"}


def test_login_with_at_sign_is_accepted(monkeypatch, capsys):
    habr = _setup(monkeypatch, FakeHabr())
    snap = _snap(capsys, ["--login", f" @{LOGIN} "])
    assert snap["data"]["login"] == LOGIN and snap["errors"] == {}
    assert habr.calls[0]["url"] == CARD_URL


@pytest.mark.parametrize("argv", [[], ["--login"], [LOGIN], ["--login", "bad login"], ["--login", "../x"],
                                  ["--login", ""], ["--login", "@"], ["--login", LOGIN, "extra"]])
def test_bad_arguments_exit_2_with_usage_without_requests(monkeypatch, capsys, argv):
    habr = _setup(monkeypatch, FakeHabr())
    code, out, err = _run(argv, capsys)
    assert (code, out) == (2, "") and habr.calls == [] and err.startswith("usage")


def test_unknown_login_exits_1_naming_it(monkeypatch, capsys):
    # как живой Хабр: на неизвестный логин 404 отдают и карточка, и список
    gone = Resp({"httpCode": 404, "message": f"Account with login `{LOGIN}` not found", "errorCode": "NOT_FOUND"},
                404)
    _setup(monkeypatch, FakeHabr(answers={p: gone for p in ("profile", "publications")}))
    code, out, err = _run(ARGV, capsys)
    assert (code, out) == (1, "")
    # strip съел хвостовой пробел
    assert err.strip() == f"profile: HTTP 404: нет пользователя {LOGIN}; publications: HTTPError HTTP 404:"


def test_other_404_of_profile_is_not_called_unknown_user(monkeypatch, capsys):
    moved = Resp({"httpCode": 404, "message": "Not Found"}, 404)       # переехал /kek/v2, а не ник
    _setup(monkeypatch, FakeHabr(answers={"profile": moved}))
    snap = _snap(capsys)
    assert snap["errors"] == {"profile": "HTTPError HTTP 404: "} and snap["data"]["counts"] == {}
    assert len(snap["data"]["publications"]) == 3                       # без счётчиков сверять не с чем


def test_profile_without_required_fields_goes_to_errors(monkeypatch, capsys):
    card = _fixture("card")
    del card["followStats"], card["scoreStats"]["score"]
    _setup(monkeypatch, FakeHabr(answers={"profile": card}))
    snap = _snap(capsys)
    assert snap["errors"] == {"profile": "нет полей: followStats.followersCount, scoreStats.score"}
    assert snap["data"]["followers"] is None and snap["data"]["karma_votes"] == 71


def test_list_failure_keeps_profile(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr(fail={"publications": ConnectionError("https://habr.com/secret-url")}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "ConnectionError"}     # str(e) с URL не печатается
    assert "publications" not in snap["data"] and snap["data"]["followers"] == 310


def test_http_error_text_is_type_and_code_only(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr(answers={"publications": Resp({"message": "x"}, 503)}))
    assert _snap(capsys)["errors"] == {"publications": "HTTPError HTTP 503: "}


BLOCKED = "HTTP 403: Хабр временно ограничил запросы с этого адреса (защита от ботов) — повторите через несколько часов"


def test_http_403_says_why_instead_of_an_empty_message(monkeypatch, capsys):
    """Защита Хабра от ботов отвечает 403 с пустым телом: вместо голого «HTTPError HTTP 403: » — что
    случилось и что делать. Адреса запроса в тексте нет."""
    blocked = Resp(None, 403)
    _setup(monkeypatch, FakeHabr(answers={"publications": blocked}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": BLOCKED} and snap["data"]["followers"] == 310
    _setup(monkeypatch, FakeHabr(answers={"profile": blocked, "publications": blocked}))
    code, out, err = _run(ARGV, capsys)
    assert (code, out) == (1, "")
    assert err.strip() == f"profile: {BLOCKED}; publications: {BLOCKED}"
    assert "habr.com" not in err


def test_list_without_expected_fields_goes_to_errors(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr(answers={"publications": {"publicationIds": []}}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "нет полей publicationIds/publicationRefs/pagesCount"}
    assert "publications" not in snap["data"]


def test_foreign_author_fails_whole_list(monkeypatch, capsys):
    pubs = _fixture("publications")
    pubs["publicationRefs"]["900002"]["author"]["alias"] = "someone_else"
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "в списке чужая публикация"} and "publications" not in snap["data"]


def test_empty_list_is_data_not_a_gap(monkeypatch, capsys):
    card = _fixture("card")
    card["counterStats"]["publicationStats"]["articleCount"] = 0
    _setup(monkeypatch, FakeHabr(answers={"profile": card,
                                          "publications": {"pagesCount": 0, "publicationIds": [], "publicationRefs": {}}}))
    snap = _snap(capsys)
    assert snap["data"]["publications"] == [] and snap["errors"] == {}


def test_list_is_checked_against_sum_of_profile_counters(monkeypatch, capsys):
    card = _fixture("card")
    card["counterStats"]["publicationStats"]["postCount"] = 46        # Хабр вернул посты, а список их не дал
    _setup(monkeypatch, FakeHabr(answers={"profile": card}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "в списке 3 из 49 по профилю"}
    assert len(snap["data"]["publications"]) == 3                       # список всё равно отдаётся


@pytest.mark.parametrize("breakage, problem", [
    (lambda p: p["publicationIds"].append(5), "публикация без цифрового id или без publicationRefs"),
    (lambda p: p["publicationIds"].append("999"), "публикация без цифрового id или без publicationRefs"),
    (lambda p: (p["publicationIds"].append("abc"),
                p["publicationRefs"].__setitem__("abc", copy.deepcopy(p["publicationRefs"]["900003"]))),
     "публикация без цифрового id или без publicationRefs"),
    (lambda p: p["publicationRefs"]["900003"]["statistics"].pop("readingCount"), "нет поля statistics.readingCount"),
    (lambda p: p["publicationRefs"]["900003"]["statistics"].__setitem__("readingCount", "5210"),
     "нет поля statistics.readingCount"),
])
def test_format_change_fails_list_instead_of_silent_zero(monkeypatch, capsys, breakage, problem):
    """Смена формата (id числом, нет ref, просмотры строкой или пропали) — отказ списка: в просмотрах за
    сутки иначе стоял бы 0, а строка здоровья была бы зелёной."""
    pubs = _fixture("publications")
    breakage(pubs)
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": problem} and "publications" not in snap["data"]


def test_bad_publication_date_or_secondary_stats_become_none(monkeypatch, capsys):
    pubs = _fixture("publications")
    first = pubs["publicationRefs"]["900003"]
    first["timePublished"] = 1700000000
    del first["statistics"]["commentsCount"]
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    rows = _snap(capsys)["data"]["publications"]
    assert rows[0]["published_at"] is None and rows[0]["comments"] is None and rows[0]["views"] == 5210


def _paged(pages: dict[int, list[str]]):
    """page -> страница фикстуры с данными id и pagesCount = числу страниц."""
    refs = _fixture("publications")["publicationRefs"]
    return lambda n: {"pagesCount": len(pages), "publicationIds": pages[n], "publicationRefs": refs}


def test_pages_are_merged_without_duplicates(monkeypatch, capsys):
    one, two, three = _fixture("publications")["publicationIds"]
    # лента сдвинулась: two пришёл и на второй странице
    habr = _setup(monkeypatch, FakeHabr(answers={"publications": _paged({1: [one, two], 2: [two, three]})}))
    snap = _snap(capsys)
    assert [r["id"] for r in snap["data"]["publications"]] == [one, two, three] and snap["errors"] == {}
    assert [c["params"]["page"] for c in habr.calls if c["part"] == "publications"] == [1, 2]


def test_too_many_pages_fails_list_instead_of_cutting_it(monkeypatch, capsys):
    pubs = _fixture("publications")
    pubs["pagesCount"] = 6
    habr = _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": TOO_MANY}
    assert "publications" not in snap["data"]
    assert [c["params"]["page"] for c in habr.calls if c["part"] == "publications"] == [1]


def test_exit_1_when_every_part_fails(monkeypatch, capsys):
    fail = {p: ConnectionError("https://habr.com/x") for p in ("profile", "publications")}
    _setup(monkeypatch, FakeHabr(fail=fail))
    code, out, err = _run(ARGV, capsys)
    assert (code, out) == (1, "")
    assert err.strip() == "profile: ConnectionError; publications: ConnectionError"


def test_budget_cuts_the_tail_and_still_ships_snapshot(monkeypatch, capsys):
    # каждый запрос «идёт» 25 с: третий стартует на 50-й секунде с остатком 10, четвёртому бюджета 60 с нет
    one, two, three = _fixture("publications")["publicationIds"]
    habr = _setup(monkeypatch, FakeHabr(clock=Clock(), tick=25,
                                        answers={"publications": _paged({1: [one], 2: [two], 3: [three]})}))
    snap = _snap(capsys)
    assert [c["part"] for c in habr.calls] == ["profile", "publications", "publications"]
    assert [c["timeout"] for c in habr.calls] == [15, 15, 10]
    # обрезанную ленту не отдаём — список целиком в отказе, а профиль уезжает
    assert snap["errors"] == {"publications": NO_TIME} and "publications" not in snap["data"]
    assert snap["data"]["followers"] == 310


def test_job_passes_exactly_the_flags_the_collector_takes(monkeypatch, capsys):
    """Раннер собирает аргументы из [sources.habr] — сборщик принимает ровно их, и его худший прогон
    укладывается в срок задания (раннер сверху даёт ещё GRACE на старт интерпретатора)."""
    job = jobs.BY_KEY["habr"]
    assert (job.script, job.plan, job.needs) == ("habr.py", "daily", ())
    assert hb.BUDGET + 2 * hb.TIMEOUT <= job.timeout and hb.NO_TIME == NO_TIME
    argv = jobs.args(job, make_config(sources={"habr": {"login": LOGIN}}))
    assert argv == ARGV
    _setup(monkeypatch, FakeHabr())
    assert _snap(capsys, argv)["errors"] == {}


def _fake_requests(folder) -> None:
    """requests.py без сети в folder: отдаёт фикстуры card и publications."""
    (folder / "requests.py").write_text(
        "import json, pathlib\n"
        f"FIX = pathlib.Path({str(FIXTURES / 'habr')!r})\n"
        "class _Resp:\n"
        "    status_code = 200\n"
        "    def __init__(self, payload): self.payload = payload\n"
        "    def json(self): return self.payload\n"
        "    def raise_for_status(self): pass\n"
        "def get(url, params=None, headers=None, timeout=None):\n"
        "    name = 'card' if url.endswith('/card') else 'publications'\n"
        "    return _Resp(json.loads((FIX / (name + '.json')).read_text(encoding='utf-8')))\n",
        encoding="utf-8")


def _direct(args, tmp_path, **env) -> subprocess.CompletedProcess:
    """Сборщик, запущенный человеком из чужой папки, без раннера: python collectors/habr.py …"""
    return subprocess.run([sys.executable, str(COLLECTORS / "habr.py"), *args], cwd=tmp_path, capture_output=True,
                          timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **env})


def test_direct_run_prints_one_utf8_line_even_on_a_legacy_console(tmp_path):
    """Без раннера (он ставит PYTHONIOENCODING=utf-8) вывод Windows в файл или трубу — в кодовой странице
    системы: кириллица заголовков роняла бы print. Сборщик сам переключает вывод на UTF-8."""
    _fake_requests(tmp_path)
    proc = _direct(ARGV, tmp_path, PYTHONPATH=str(tmp_path), PYTHONUTF8="0", PYTHONIOENCODING="cp1252")
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    lines = proc.stdout.decode("utf-8").splitlines()
    assert len(lines) == 1
    snap = json.loads(lines[0])
    assert snap["errors"] == {} and snap["data"]["publications"][2]["title"] == "Пример поста 1"


def test_direct_run_without_login_shows_usage(tmp_path):
    proc = _direct([], tmp_path)
    assert proc.returncode == 2 and proc.stdout == b""
    assert b"usage: habr.py" in proc.stderr and b"--login" in proc.stderr


def test_text_strips_tags_entities_and_trims():
    assert hb._text("<b>Код &amp; «ИИ»</b>&nbsp;—  ок ") == "Код & «ИИ» — ок"
    assert hb._text(None) == "" and hb._text("x" * 90) == "x" * 80


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "habr.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    assert "def redact" not in source            # секрета нет — второй блок не нужен
    for w in ("write_text", ".write(", "json.dump(", "open("):  # сборщик только печатает снимок
        assert w not in source, w


# --- блок ---

B_TS = "2026-10-18T17:45:50+00:00"   # второй снимок фикстуры — 00:45 своих суток 19.10
# первый снимок фикстуры — 00:45 своих суток 18.10: окно 90 дней целиком в истории с 16.01.2027
HISTORY_NOTE = "Хабр не отдаёт прошлые дни — история копится с 18.10, окно 90 дней заполнится к 16.01"
# подсказка «за период» у окон фикстуры: история с 18.10, окно 7 / 30 / 90 дней полно с 25.10 / 17.11 / 16.01
SHORT = {"7": "история копится с 18.10 — окно заполнится к 25.10",
         "30": "история копится с 18.10 — окно заполнится к 17.11",
         "90": "история копится с 18.10 — окно заполнится к 16.01"}


def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


@pytest.fixture
def ctx_hb(tmp_path):
    """Снимки Хабра — копия fixtures/habr/habr.jsonl: два суточных снимка (00:45 своих суток 18.10 и 19.10),
    подписчики 300 -> 310; публикация 1001 +100 просмотров, 1002 +40, 1003 вышла 18.10 (60 целиком),
    1004 пересчитана вниз (0)."""
    (tmp_path / "data").mkdir()
    shutil.copyfile(FIXTURES / "habr" / "habr.jsonl", tmp_path / "data" / "habr.jsonl")
    return make_ctx(tmp_path / "data")


def _empty_ctx(tmp_path, sources=None):
    (tmp_path / "data").mkdir(parents=True)
    return make_ctx(tmp_path / "data", sources=sources)


def _lines() -> list[dict]:
    return [json.loads(ln) for ln in (FIXTURES / "habr" / "habr.jsonl").read_text(encoding="utf-8").splitlines()]


def _pub(pid, published, views, comments=0):
    return {"id": pid, "published_at": published, "title": f"т{pid}", "views": views, "comments": comments,
            "favorites": 0, "score": 0}


def _new(pubs=(), **profile) -> dict:
    """Снимок в формате сборщика: один список publications."""
    return {"followers": 1, "karma": 1, **profile, "publications": list(pubs)}


def test_card_values(ctx_hb):
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert (c["title"], c["handle"], c["audience"]) == ("Хабр", "@example_user", 310)
    assert c["today"] == 10 and c["delta"] == {"7": None, "30": None, "90": None}   # истории неделю ещё нет
    # известны одни сутки (18.10): просмотров, комментариев и прироста кармы ни за одно окно ещё нет — «—»
    # с подсказкой; она одна на три метрики, поэтому стоит у первой
    assert c["period"]["7"] == [_m("просмотры", None, SHORT["7"]), _m("публикаций", 2), _m("комментарии", None),
                                _m("прирост кармы", None)]
    assert c["period"]["30"] == [_m("просмотры", None, SHORT["30"]), _m("публикаций", 3), _m("комментарии", None),
                                 _m("прирост кармы", None)]
    # статья 20.08 — в окне 90, но не 30: список публикаций полный с первого снимка
    assert c["period"]["90"] == [_m("просмотры", None, SHORT["90"]), _m("публикаций", 4), _m("комментарии", None),
                                 _m("прирост кармы", None)]
    assert c["pulse"] == _m("карма", 42, "71 голос · рейтинг 0")
    assert c["notes"] == ["4 статьи · 120 комментариев", HISTORY_NOTE]
    assert c["days_since_post"] == 1 and c["streak"] == 1                    # пост 18.10, сегодня 19.10 — ещё нет
    assert c["captured_at"] == B_TS


def test_card_windows_are_the_page_windows(ctx_hb):
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert list(c["period"]) == list(blocks.WINDOWS)
    assert list(c["views"]["total"]) == list(c["views"]["change"]) == list(blocks.WINDOWS)


@pytest.mark.parametrize("login, expected", [("example_user", "@example_user"), ("@other-user", "@other-user"),
                                             ("  spaced  ", "@spaced"), ("bad login", None), ("", None),
                                             (42, None), (None, None)])
def test_handle_comes_from_login_setting(tmp_path, login, expected):
    ctx = _empty_ctx(tmp_path, sources={"habr": {} if login is None else {"login": login}})
    assert habr.handle(ctx) == expected
    assert habr.card(ctx, {})["handle"] == expected                         # без логина карточка всё равно строится


def test_views_day_is_increment_between_first_snapshots_of_two_dates(ctx_hb):
    assert habr.views_daily(ctx_hb) == {"2026-10-18": 200}                   # 100 + 40 + 60 целиком + 0 (вниз)
    assert habr.increments(ctx_hb, "comments") == {"2026-10-18": 3}
    v = habr.card(ctx_hb, {})["views"]
    assert v["label"] == "просмотры" and v["end"] == "2026-10-18"            # день полный — по нему и окна
    # одни сутки — не неделя: сумма за меньший срок под подписью окна была бы подменой
    assert v["total"] == {"7": None, "30": None, "90": None}
    assert v["change"] == {"7": None, "30": None, "90": None}
    assert v["days"] == [["2026-10-17", None], ["2026-10-18", 200]]


def test_manual_rerun_later_in_the_day_does_not_move_the_boundary(ctx_hb):
    late = _lines()[1]["data"]
    next(p for p in late["publications"] if p["id"] == "1001")["views"] = 5000   # днём набежало — 18.10 не трогает
    append_snapshot(ctx_hb, "habr", "2026-10-19T05:00:00+00:00", late)
    assert habr.views_daily(ctx_hb) == {"2026-10-18": 200}


def test_pair_further_than_28h_or_closer_than_20h_is_not_a_day(tmp_path):
    ctx = _empty_ctx(tmp_path / "a")
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-17T23:00:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {}                                        # 29 ч 15 мин — не сутки
    ctx = _empty_ctx(tmp_path / "b")
    append_snapshot(ctx, "habr", "2026-10-17T16:30:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {}                                        # 23:30 -> 00:45 своих суток: установка, не сутки


def test_gap_day_stays_unknown_instead_of_doubling(tmp_path):
    ctx = _empty_ctx(tmp_path)
    for ts, v in (("2026-10-15T17:45:00+00:00", 10), ("2026-10-17T17:45:00+00:00", 50)):   # прогон 17.10 упал
        append_snapshot(ctx, "habr", ts, _new([_pub("1", "2026-10-01T00:00:00Z", v)]))
    assert habr.views_daily(ctx) == {}
    assert habr.gaps(ctx, "views") == [("2026-10-16", "2026-10-17", 40)]     # сумма за двое суток — точная


def _opens_every(ctx, views: dict[str, int], comments: dict[str, int] | None = None) -> None:
    """Суточные снимки 00:45 своих суток дат views (дата -> накопленные просмотры одной статьи)."""
    for day, v in views.items():
        utc = series.date_add(day, -1)
        append_snapshot(ctx, "habr", f"{utc}T17:45:00+00:00",
                        _new([_pub("1", "2026-09-01T00:00:00Z", v, (comments or {}).get(day, 0))]))


def test_gap_counts_in_window_only_when_whole(tmp_path):
    """Снимки 10.09–18.10, сбор падал 07–13.10: снимки 06.10 и 14.10 дают точную сумму разрыва 06–13.10
    (200 просмотров, 8 комментариев), но не дни. В «за 30 дней» по 17.10 (18.09–17.10) разрыв целиком — входит,
    окно полное; в «за 7 дней» (11–17.10) — лишь хвостом: дни 11–13.10 неизвестны, делить сумму нечестно,
    и окна нет — «—» с подсказкой, какие дни выпали и когда окно заполнится."""
    ctx = _empty_ctx(tmp_path)
    days = [series.date_add("2026-09-10", i) for i in range(39)]                 # 10.09..18.10
    lost = set(series.date_range("2026-10-13", 7))                               # 07..13.10 — снимков нет
    # +10 просмотров и +1 комментарий в сутки, за разрыв — +200 и +8
    views = {day: 10 * i + (120 if i > 26 else 0) for i, day in enumerate(days) if day not in lost}
    comments = {day: i for i, day in enumerate(days) if day not in lost}
    _opens_every(ctx, views, comments)
    assert habr.views_daily(ctx) == {day: 10 for day in days[:26] + days[34:38]}   # 10.09–05.10, 14–17.10
    assert habr.gaps(ctx, "views") == [("2026-10-06", "2026-10-13", 200)]
    assert habr.gaps(ctx, "comments") == [("2026-10-06", "2026-10-13", 8)]
    c = habr.card(ctx, {})
    v = c["views"]
    assert v["end"] == "2026-10-17" and v["total"] == {"7": None, "30": 420, "90": None}   # 18 × 10 + 200 + 4 × 10
    assert v["change"] == {"7": None, "30": None, "90": None}                  # прошлые окна неполные
    assert v["days"] == [["2026-10-16", 10], ["2026-10-17", 10]]
    # дни разрыва на линии — пропуск, не 200/8: сумму разрыва по дням не делим и не достраиваем
    assert all(dict(v["spark"])[series.date_add("2026-10-06", i)] is None for i in range(8))
    assert "estimate" not in v
    # окна 7 и 90 неполные — у просмотров подсказка, у комментариев та же, она не повторяется; у прироста кармы
    # своя причина: снимков 11.10 нет (сегодняшнего тоже, окно кончается вчера, 18.10)
    assert c["period"]["7"] == [_m("просмотры", None, "нет данных за 11.10 и ещё 2 дн. — окно заполнится к 21.10"),
                                _m("публикаций", 0), _m("комментарии", None),
                                _m("прирост кармы", None, "нет снимка за 11.10")]
    assert c["period"]["30"] == [_m("просмотры", 420), _m("публикаций", 0), _m("комментарии", 30),
                                 _m("прирост кармы", 0)]
    assert c["period"]["90"] == [_m("просмотры", None, "история копится с 10.09 — окно заполнится к 09.12"),
                                 _m("публикаций", 1), _m("комментарии", None), _m("прирост кармы", None)]


def test_window_hint_names_the_last_unknown_day():
    """Окно станет полным, когда его начало уйдёт за последний неизвестный день: разрыв 06–12.10 задевает
    окно 12–18.10 одним днём — подсказка без «и ещё», полно окно будет 20.10 (13–19.10)."""
    daily = {series.date_add("2026-10-13", i): 10 for i in range(6)}             # 13..18.10
    daily.update({series.date_add("2026-09-01", i): 10 for i in range(35)})     # 01.09..05.10
    spans = [("2026-10-06", "2026-10-12", 70)]
    assert habr._window(daily, spans, "2026-10-18", 7) == (None, ["2026-10-12"])
    assert habr._window_hint(daily, spans, 7) == "нет данных за 12.10 — окно заполнится к 20.10"
    assert habr._window(daily, spans, "2026-10-18", 30) == (300, [])            # 19.09–05.10, разрыв, 13–18.10
    assert habr._window_hint(daily, spans, 30) is None
    assert habr._window_hint({}, [], 7) is None                                  # ничего не известно — без подсказки


def test_whole_gap_inside_both_windows_keeps_change(tmp_path):
    """Разрыв 07–08.10 целиком в прошлой неделе: она полна, и «к прошлым» считается."""
    ctx = _empty_ctx(tmp_path)
    # 04..18.10 без 08.10, +10 в каждые календарные сутки
    _opens_every(ctx, {series.date_add("2026-10-04", i): 10 * i for i in range(15) if i != 4})
    assert habr.gaps(ctx, "views") == [("2026-10-07", "2026-10-08", 20)]
    v = habr.card(ctx, {})["views"]
    assert v["total"] == {"7": 70, "30": None, "90": None} and v["change"]["7"] == 0.0   # 04–10.10: 30 + 20 + 20
    assert v["change"]["30"] is None and v["change"]["90"] is None             # 30 и 90 суток в истории ещё нет


def test_gap_with_new_post_is_one_exact_sum_not_split_by_days(tmp_path):
    """Разрыв, в котором вышел новый пост: прирост за разрыв — одна точная сумма (старая статья +80, новый пост
    целиком), по дням она не делится — модели набора просмотров в блоке нет."""
    ctx = _empty_ctx(tmp_path)
    old = lambda v: _pub("1", "2026-09-01T00:00:00Z", v)                       # noqa: E731
    append_snapshot(ctx, "habr", "2026-10-05T17:45:00+00:00", _new([old(100)]))              # 00:45 своих суток 06.10
    append_snapshot(ctx, "habr", "2026-10-13T17:45:00+00:00",                                  # 00:45 своих суток 14.10
                    _new([old(180), _pub("2", "2026-10-08T05:00:00Z", 1000)]))              # пост 08.10, 12:00 своих суток
    assert habr.gaps(ctx, "views") == [("2026-10-06", "2026-10-13", 1080)]
    assert habr.views_daily(ctx) == {}
    assert not hasattr(habr, "gap_estimate")


def test_gap_with_odd_time_is_not_a_gap(tmp_path):
    """Ночные прогоны 07 и 08.10 упали, ручной — 08.10 днём (12:00 своих суток): 2 суток 11 ч — ни сутки,
    ни разрыв."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", "2026-10-05T17:45:00+00:00", _new([_pub("1", "2026-09-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-08T05:00:00+00:00", _new([_pub("1", "2026-09-01T00:00:00Z", 50)]))
    assert habr.gaps(ctx, "views") == [] and habr.views_daily(ctx) == {} and habr.card(ctx, {})["views"] is None


def test_snapshot_without_list_is_not_used_for_days(tmp_path):
    """Список у сборщика упал — ключа publications нет: снимок не полный, сутки по нему не считаются,
    а публикации берутся из прошлого полного снимка (не старше 48 ч)."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    broken = _new()
    del broken["publications"]
    append_snapshot(ctx, "habr", "2026-10-18T17:45:00+00:00", broken, errors={"publications": "ConnectionError"})
    assert habr.views_daily(ctx) == {}
    assert habr.recent_posts(ctx)[0]["metrics"][0] == _m("просмотры", 10)


def test_snapshot_of_other_format_is_survived(tmp_path):
    """Снимок без списка publications (здесь — три списка articles / posts / news вместо одного) не полный:
    ни публикаций, ни суток из него, но и исключения нет — профиль читается, окна пустые (None)."""
    other = {"followers": 5, "karma": 2, "articles": [_pub("1", "2026-10-01T00:00:00Z", 10)], "posts": [], "news": []}
    ctx = _empty_ctx(tmp_path / "a")
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", other)
    c = habr.card(ctx, habr.followers_daily(ctx))
    assert "error" not in c and c["audience"] == 5 and c["pulse"] == _m("карма", 2) and c["views"] is None
    for w in blocks.WINDOWS:
        assert c["period"][w] == [_m("просмотры", None), _m("публикаций", None), _m("комментарии", None),
                                  _m("прирост кармы", None, SHORT[w])], w   # карма — с 18.10
    assert habr.recent_posts(ctx) == blocks.no_posts() and habr.post_times(ctx) is None
    # назавтра — полный снимок: пары с неполным нет, публикации — из полного
    ctx = _empty_ctx(tmp_path / "b")
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", other)
    append_snapshot(ctx, "habr", "2026-10-18T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {} and habr.card(ctx, {})["views"] is None
    assert [p["url"] for p in habr.recent_posts(ctx)] == ["https://habr.com/ru/articles/1/"]


def test_publication_back_dated_before_first_snapshot_is_skipped(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new())
    # прошла модерацию задним числом: опубликована раньше первого снимка, но в нём её не было
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00",
                    _new([_pub("7", "2026-10-16T10:00:00Z", 900), _pub("8", "2026-10-17T09:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {"2026-10-17": 30}


def test_karma_period_is_delta_of_daily_series(tmp_path):
    ctx = _empty_ctx(tmp_path)
    for day, karma in (("2026-10-11", 20), ("2026-10-18", 23)):
        append_snapshot(ctx, "habr", f"{day}T17:45:00+00:00", _new(karma=karma, karma_votes=5, rating=12.5,
                                                                    rating_pos=40))
    c = habr.card(ctx, habr.followers_daily(ctx))
    # в «за период» — изменение кармы, подписанное как прирост; сама карма — в пульсе
    assert c["period"]["7"][3] == _m("прирост кармы", 3)
    assert c["pulse"] == _m("карма", 23, "5 голосов · рейтинг 12,5, место 40")
    big = _empty_ctx(tmp_path / "big")                     # тысячи — с неразрывным пробелом, как счётчики профиля
    append_snapshot(big, "habr", "2026-10-18T17:45:00+00:00", _new(karma=1444, karma_votes=1898, rating=0.1,
                                                                    rating_pos=3532))
    assert habr.card(big, {})["pulse"]["hint"] == "1\xa0898 голосов · рейтинг 0,1, место 3\xa0532"


@pytest.mark.parametrize("karma, expected", [
    ({"2026-10-12": 1, "2026-10-19": 4}, _m("прирост кармы", 3)),
    # сегодняшнего снимка нет: окно кончается вчера (18.10) и начинается 11.10 — раньше истории
    ({"2026-10-12": 1, "2026-10-18": 4},
     _m("прирост кармы", None, "история копится с 12.10 — окно заполнится к 19.10")),
    ({"2026-10-09": 1, "2026-10-13": 2, "2026-10-19": 4}, _m("прирост кармы", None, "нет снимка за 12.10")),
    ({"2026-10-01": 1, "2026-10-08": 2}, _m("прирост кармы", None, "последний снимок — 08.10")),
    ({}, _m("прирост кармы", None)),                                          # ряда нет — объяснять нечем
])
def test_karma_growth_names_why_it_is_missing(karma, expected):
    """Прирост кармы — ровно за окно (series.delta); нет его — подсказка с причиной: история короче окна
    (сравнение с концом окон series.delta_end, а не с сегодня), пропуск на границе окна, устаревший ряд."""
    assert habr._karma_growth(karma, "2026-10-19", 7) == expected


def test_recent_posts_newest_first_with_article_links(ctx_hb):
    # бывшие посты и новости живут под /ru/articles/ (/ru/posts/<id>/ отдаёт 301 туда же)
    posts = habr.recent_posts(ctx_hb)
    assert [p["url"] for p in posts] == ["https://habr.com/ru/articles/1003/", "https://habr.com/ru/articles/1002/",
                                         "https://habr.com/ru/articles/1001/"]
    assert posts[0] == {"date": "2026-10-18T03:00:00+00:00", "text": "Пример поста 3",
                        "url": "https://habr.com/ru/articles/1003/",
                        "metrics": [_m("просмотры", 60), _m("комментарии", 1)]}
    assert habr.recent_posts(ctx_hb, n=4)[3]["url"] == "https://habr.com/ru/articles/1004/"


def test_odd_ids_get_no_link_and_bad_dates_are_skipped(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", B_TS, _new([_pub("12a", "2026-10-18T00:00:00Z", 1),
                                             _pub("5", "не дата", 1), _pub("6", "2026-10-10T00:00:00Z", 1)]))
    posts = habr.recent_posts(ctx)
    assert [(p["url"], p["text"]) for p in posts] == [(None, "т12a"), ("https://habr.com/ru/articles/6/", "т6")]


def test_note_skips_zero_counters(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", B_TS, _new(counts={"articles": 71, "posts": 0, "news": 0, "comments": 195}))
    assert habr.card(ctx, {})["notes"][0] == "71 статья · 195 комментариев"


def test_no_snapshots_means_unknown_not_zero(tmp_path):
    ctx = _empty_ctx(tmp_path)
    c = habr.card(ctx, habr.followers_daily(ctx))
    assert c["audience"] is None and c["views"] is None and c["pulse"] == _m("карма", None)
    assert c["delta"] == {w: None for w in blocks.WINDOWS}
    for w in blocks.WINDOWS:
        assert c["period"][w] == [_m("просмотры", None), _m("публикаций", None), _m("комментарии", None),
                                  _m("прирост кармы", None)], w                # объяснять нечем — без подсказок
    assert c["notes"] == [] and c["days_since_post"] is None and c["streak"] is None and c["captured_at"] is None
    assert habr.recent_posts(ctx) == blocks.no_posts() and habr.post_times(ctx) is None


def test_window_90_right_after_connection(ctx_hb):
    """Два суточных снимка — сразу после подключения. Публикаций за 90 суток — настоящее число: список
    полный с первого снимка. Прироста подписчиков и кармы, просмотров и комментариев за 90 суток и «к прошлым
    90» в истории ещё нет — None (страница покажет «—»), а не число за одни сутки; подсказка «за период» и
    заметка говорят, с какого дня копится история и когда окно заполнится."""
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert c["delta"]["90"] is None and c["period"]["90"][3] == _m("прирост кармы", None)
    assert c["views"]["change"]["90"] is None and c["views"]["total"]["90"] is None
    assert c["period"]["90"][0] == _m("просмотры", None, SHORT["90"])
    assert c["period"]["90"][2] == _m("комментарии", None)                       # та же подсказка — у первой
    assert c["period"]["90"][1] == _m("публикаций", 4) and c["period"]["30"][1] == _m("публикаций", 3)
    assert HISTORY_NOTE in c["notes"]


def test_views_and_comments_need_the_whole_window(tmp_path):
    """10 суток истории (снимки 09–19.10, +100 просмотров и +1 комментарий в сутки): «за 7 дней» — настоящая
    сумма, за 30 и 90 — None с подсказкой, с какого дня копится история и когда окно заполнится: сумма
    10 суток под подписью «за 30 дней» была бы подменой. Подсказка одна на просмотры, комментарии и прирост
    кармы — стоит у первой метрики."""
    ctx = _empty_ctx(tmp_path)
    days = series.date_range(ctx.today, 11)
    _opens_every(ctx, {day: 100 * i for i, day in enumerate(days)}, {day: i for i, day in enumerate(days)})
    c = habr.card(ctx, habr.followers_daily(ctx))
    v = c["views"]
    assert v["end"] == "2026-10-18" and v["total"] == {"7": 700, "30": None, "90": None}
    assert v["change"] == {"7": None, "30": None, "90": None}                    # прошлой недели в истории нет
    assert c["period"]["7"] == [_m("просмотры", 700), _m("публикаций", 0), _m("комментарии", 7),
                                _m("прирост кармы", 0)]
    assert c["period"]["30"] == [_m("просмотры", None, "история копится с 09.10 — окно заполнится к 08.11"),
                                 _m("публикаций", 0), _m("комментарии", None), _m("прирост кармы", None)]
    assert c["period"]["90"] == [_m("просмотры", None, "история копится с 09.10 — окно заполнится к 07.01"),
                                 _m("публикаций", 1), _m("комментарии", None), _m("прирост кармы", None)]


def test_window_90_after_half_a_year_of_history(tmp_path):
    """182 суточных снимка (полгода, без lists_at и counts — как у ранних версий сборщика): окно 90 настоящее
    везде — прирост подписчиков и кармы, просмотры и комментарии за 90 суток, «к прошлым 90» (нужно 180 суток
    истории), публикации; заметки об истории больше нет."""
    ctx = _empty_ctx(tmp_path)
    days = series.date_range(ctx.today, 182)
    views = 1000
    for i, day in enumerate(days):
        pubs = [_pub("1", "2026-01-15T00:00:00Z", views, i)]                      # +1 комментарий в сутки
        if i > 121:
            pubs.append(_pub("2", f"{days[121]}T05:00:00Z", 0))                   # вышла 60 суток назад
        append_snapshot(ctx, "habr", f"{series.date_add(day, -1)}T17:45:00+00:00",   # 00:45 своих суток day
                        _new(pubs, followers=500 + i, karma=10 + i // 3))
        views += 20 if i >= 91 else 10        # просмотры дня days[i]: последние 90 суток — вдвое больше прошлых
    c = habr.card(ctx, habr.followers_daily(ctx))
    v = c["views"]
    assert v["end"] == days[-2]                                                   # вчера — последний полный день
    assert v["total"] == {"7": 140, "30": 600, "90": 1800}
    assert v["change"] == {"7": 0.0, "30": 0.0, "90": 1.0}
    assert len(v["spark"]) == blocks.SPARK_DAYS and {val for _, val in v["spark"]} == {20}
    assert c["delta"] == {"7": 7, "30": 30, "90": 90}
    assert c["period"]["90"] == [_m("просмотры", 1800), _m("публикаций", 1), _m("комментарии", 90),
                                 _m("прирост кармы", (10 + 181 // 3) - (10 + 91 // 3))]
    assert c["period"]["30"][1] == _m("публикаций", 0) and c["days_since_post"] == 60
    assert c["notes"] == []


def test_history_note_until_longest_window_fills(tmp_path):
    """Заметка держится, пока окно в SPARK_DAYS суток не легло в историю целиком; в названный ею день прирост
    за 90 суток уже настоящий, а накануне — None. Окно кончается там же, где у прироста (series.delta_end):
    пока сегодняшнего снимка нет — вчера, и заметка остаётся, иначе «—» у 90 дней было бы без объяснения."""
    def card_since(age: int, last: int = 0) -> dict:
        """Карточка по двум снимкам: первый — age суток назад (подписчиков 100), второй — last суток назад (130)."""
        ctx = _empty_ctx(tmp_path / f"{age}-{last}")
        for day, followers in ((series.date_add(ctx.today, -age), 100), (series.date_add(ctx.today, -last), 130)):
            append_snapshot(ctx, "habr", f"{series.date_add(day, -1)}T17:45:00+00:00", _new(followers=followers))
        return habr.card(ctx, habr.followers_daily(ctx))

    c = card_since(89)                                                            # с 22.07: окно полно завтра
    assert c["notes"] == ["Хабр не отдаёт прошлые дни — история копится с 22.07, окно 90 дней заполнится к 20.10"]
    # снимки в 89 сутках друг от друга — не прирост за 30 дней: на 19.09 снимка нет
    assert c["delta"]["90"] is None and c["delta"]["30"] is None
    assert c["period"]["30"][3] == _m("прирост кармы", None, "нет снимка за 19.09")
    c = card_since(90)                                                            # с 21.07: окно полно сегодня
    assert c["notes"] == [] and c["delta"]["90"] == 30
    c = card_since(90, last=1)                         # сегодняшнего снимка ещё нет: окно кончается вчера, 18.10
    assert c["notes"] == ["Хабр не отдаёт прошлые дни — история копится с 21.07, окно 90 дней заполнится к 19.10"]
    assert c["delta"]["90"] is None and c["period"]["90"][3]["value"] is None
    assert c["period"]["90"][0]["hint"] == "история копится с 21.07 — окно заполнится к 19.10"


def test_card_survives_failing_secondary_parts(ctx_hb, monkeypatch, capsys):
    monkeypatch.setattr(habr, "increments", lambda *a: 1 / 0)
    monkeypatch.setattr(habr, "_profile", lambda *a: 1 / 0)
    monkeypatch.setattr(habr, "_history_note", lambda *a: 1 / 0)
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert "error" not in c and c["audience"] == 310 and c["views"] is None
    assert c["period"]["7"][0] == _m("просмотры", None) and c["pulse"] == _m("карма", None) and c["notes"] == []
    assert c["streak"] == 1 and "ZeroDivisionError" in capsys.readouterr().err


def test_build_wires_habr_card_posts_health_and_content(ctx_all):
    # снимки Хабра — свои (fixtures/habr): проводка через render.build не зависит от формата общей фикстуры
    shutil.copyfile(FIXTURES / "habr" / "habr.jsonl", ctx_all.data_dir / "habr.jsonl")
    data = render.build(ctx_all)
    assert data["order"][-1] == "habr" and data["colors"]["habr"] == "#e3e35a"
    card = data["cards"]["habr"]
    assert card["audience"] == 310 and card["handle"] == "@example_user"
    assert list(card["period"]) == list(card["delta"]) == list(card["views"]["total"]) == list(blocks.WINDOWS)
    assert data["posts"]["habr"][0]["url"].endswith("/articles/1003/")
    row = next(r for r in data["health"] if r["key"] == "habr")
    assert (row["title"], row["status"], row["threshold_h"]) == ("Хабр", "ok", 26)
    assert data["overview"]["content_weeks"]["series"]["habr"][-2] == 2          # 15.10 и 18.10
    assert data["charts"]["followers_daily"]["habr"][-1] == ["2026-10-19", 310]


def test_plural_matches_frontend_rules():
    words = ("голос", "голоса", "голосов")
    assert [blocks.plural(n, *words) for n in (0, 1, 2, 4, 5, 11, 12, 14, 21, 22, 61, 111, 1001)] == [
        "голосов", "голос", "голоса", "голоса", "голосов", "голосов", "голосов", "голосов", "голос", "голоса",
        "голос", "голосов", "голос"]


def test_post_published_during_the_run_counts_whole_from_lists_at(tmp_path):
    """captured_at ставится после всех запросов. Пост, вышедший между запросом списка и emit, в раннем
    снимке отсутствует, хотя вышел «до» его captured_at, — граница lists_at его засчитывает."""
    ctx = _empty_ctx(tmp_path)
    early = _new([_pub("1", "2026-10-01T00:00:00Z", 10)])
    early["lists_at"] = "2026-10-16T17:45:00+00:00"
    append_snapshot(ctx, "habr", "2026-10-16T17:46:10+00:00", early)          # emit через 70 с после списков
    append_snapshot(ctx, "habr", "2026-10-17T17:46:10+00:00",
                    _new([_pub("1", "2026-10-01T00:00:00Z", 15), _pub("2", "2026-10-16T17:45:30Z", 80)]))
    assert habr.views_daily(ctx) == {"2026-10-17": 85}                         # 5 + 80 целиком


def test_day_without_a_single_number_is_unknown_not_zero(tmp_path):
    """Поле пропало у всех публикаций (формат сменился) — суток нет; публикаций нет вовсе — честный 0."""
    ctx = _empty_ctx(tmp_path / "a")
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", None)]))
    assert habr.views_daily(ctx) == {} and habr.card(ctx, {})["views"] is None
    ctx = _empty_ctx(tmp_path / "b")
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new())
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new())
    assert habr.views_daily(ctx) == {"2026-10-17": 0}
