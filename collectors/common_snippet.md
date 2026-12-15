# Reference for collectors: `scrub_error`, `emit` and `redact`

Not a module. A collector is a self-contained file: it runs on its own, apart from the rest of the code,
and imports none of its neighbours. So every collector copies these two functions verbatim
(they need `import json` and `from datetime import datetime, timezone`).
The test `test_collector_carries_reference_snippet_verbatim` compares the copy.
`scrub_error` is a security rule, not an algorithm to choose: `str(e)` of a
`requests` error holds the request URL, so an error text gets only the exception
type, the HTTP code and `error.message` from the JSON response.

```python
def scrub_error(e) -> str:
    """Type + HTTP code + error.message from the JSON response. Never str(e): it holds the URL."""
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

Telethon errors (`RPCError`): only `type(e).__name__` + `getattr(e, "seconds", None)`.

## `redact`: for collectors with a token (Threads, Instagram, YouTube, LinkedIn, Apify)

The second block, together with its constants. Error texts are cleaned of the secret itself once more
after `scrub_error`: an API may quote the token in `error.message`, and the cut at 200 characters
keeps its start. So the secret is searched by its start, not as a whole.
The constants sit right above the function so that the copy is one piece; the same test compares
this block too. Telegram does not carry it: Telethon errors are only the type.

```python redact
SECRET_HEAD = 16                # a quote of the secret in an error is recognized by this many first characters
SECRET_MIN = 4                  # a shorter piece is not a secret: every Meta token starts with "EAA"


def redact(text: str, secret: str) -> str:
    """text without the secret. scrub_error cuts the line at 200 characters, and a token may be longer
    than the rest of the line: the start of the secret is searched, its first SECRET_HEAD characters
    anywhere (from there to the end of the line -> ***) or a shorter start, at least SECRET_MIN long,
    on which the line breaks off."""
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
