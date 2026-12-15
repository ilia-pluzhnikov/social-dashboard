# social-dashboard

Одна страница о том, как растут ваши соцсети и сайт за 7, 30 и 90 дней: подписчики, просмотры, посты и
посещаемость. Источники: Threads, Telegram, Instagram, YouTube, LinkedIn, Bluesky, Хабр, сайт (Google
Analytics 4) и своя метрика — одно число из любого своего сервиса. Сбор идёт на вашей машине раз в час,
данные лежат у вас в папке, сервера у проекта нет.

## Демо

Нужен Python 3.11 или новее. Демо работает без сети и без ключей, на выдуманных данных:

```bash
git clone https://github.com/ilia-pluzhnikov/social-dashboard.git
cd social-dashboard
python3 scripts/demo.py --language ru                          # Windows: py -3 scripts/demo.py --language ru
python3 -m http.server -d demo/out 8765 --bind 127.0.0.1       # Windows: py -3 -m http.server …
```

Откройте http://127.0.0.1:8765/. Страница открывается только через HTTP-сервер, двойной щелчок по файлу не
сработает.

## Страница на русском

В начале `config.toml`:

```toml
language = "ru"
```

На русском — тексты страницы, числа и даты. Сообщения об ошибках, журналы, вывод `run.py` и документация —
на английском при любом языке страницы: такие тексты удобнее искать и пересылать.

## Документация

Вся документация на английском: [README.md](README.md) — что это и как подключить источники,
[AGENTS.md](AGENTS.md) — пошаговая настройка через ИИ-агента («прочитай AGENTS.md и настрой дашборд»),
[docs/setup.md](docs/setup.md) — настройка вручную, [docs/sources/](docs/sources/) — ключи каждого
источника.

## Вопросы и ошибки

Пишите в [issues](https://github.com/ilia-pluzhnikov/social-dashboard/issues), можно по-русски: что подключали, какая система
и текст ошибки из `run.py check` или «Здоровья источников». Файлы из `secrets/`, токены и файлы сессий не
прикладывайте.

Лицензия MIT — [LICENSE](LICENSE).
