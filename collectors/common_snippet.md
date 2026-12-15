# Эталон для сборщиков: `scrub_error`, `emit` и `redact`

Не модуль. Сборщик — самодостаточный файл: его можно запустить отдельно от остального кода,
и соседей он не импортирует. Поэтому каждый сборщик копирует эти две функции к себе
дословно (нужны `import json` и `from datetime import datetime, timezone`).
Тест `test_collector_carries_reference_snippet_verbatim` сверяет копию.
`scrub_error` — правило безопасности, а не алгоритм на выбор: в `str(e)` у
`requests` лежит URL запроса, поэтому в текст ошибки идут только тип
исключения, HTTP-код и `error.message` из JSON-ответа.

```python
def scrub_error(e) -> str:
    """Тип + HTTP-код + error.message из JSON-ответа. Никогда str(e): там URL."""
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            msg = ((resp.json() or {}).get("error") or {}).get("message") or ""
        except Exception:
            msg = ""
        return f"{type(e).__name__} HTTP {resp.status_code}: {msg}"[:200]
    return type(e).__name__

def emit(source: str, data: dict, errors: dict) -> None:
    print(json.dumps({"v": 1, "source": source,
                      "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "data": data, "errors": errors}, ensure_ascii=False))
```

Ошибки Telethon (`RPCError`) — только `type(e).__name__` + `getattr(e, "seconds", None)`.

## `redact` — для сборщиков с токеном (Threads, Instagram, YouTube, LinkedIn, Apify)

Второй блок, вместе с его константами. Тексты ошибок после `scrub_error` ещё раз чистятся
от самого секрета: API может процитировать токен в `error.message`, а обрезка до 200
символов оставляет его начало. Поэтому секрет ищется по началу, а не целиком.
Константы стоят прямо над функцией, чтобы копия была одним куском; тот же тест сверяет
и этот блок. Telegram его не несёт: ошибки Telethon — только тип.

```python redact
SECRET_HEAD = 16                # по стольким первым символам секрета узнаётся его цитата в ошибке
SECRET_MIN = 4                  # обрывок короче не считается секретом: «EAA» в начале у всех токенов Meta


def redact(text: str, secret: str) -> str:
    """text без секрета. scrub_error обрезает строку до 200 символов, а токен бывает длиннее
    остатка строки: ищется начало секрета — первые SECRET_HEAD символов где угодно (с них до
    конца строки -> ***) или более короткое, не меньше SECRET_MIN, начало, на котором строка
    оборвана."""
    if not secret:
        return text
    head = secret[:SECRET_HEAD]
    at = text.find(head)
    if at >= 0:
        return text[:at] + "***"
    for n in range(min(len(head) - 1, len(text)), SECRET_MIN - 1, -1):
        if text.endswith(secret[:n]):
            return text[:-n] + "***"
    return text
```
