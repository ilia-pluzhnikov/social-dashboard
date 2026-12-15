# Настройка вручную

Этот документ — для тех, кто настраивает дашборд сам, без агента. Агенту — [AGENTS.md](../AGENTS.md):
там те же шаги в виде инструкции и таблица «симптом → причина → что делать».

Всё работает на вашей машине: планировщик раз в час запускает `run.py auto`, сборщики кладут снимки в
`data/`, рендер собирает страницу в `out/`. Сервера автора нет. Запросы уходят только сюда: в API самих
площадок; в Apify, если включён LinkedIn — его скрейперы получают адрес профиля и ваш токен Apify
([linkedin.md](sources/linkedin.md)); на адреса, которые вы указали в своих метриках.

## Что понадобится

- Windows, macOS или Linux.
- Python 3.11 или новее. Проверка: `python3 --version` (macOS, Linux), `py -3 --version` или
  `python --version` (Windows).
- git — чтобы клонировать репозиторий и обновляться.
- Аккаунты площадок, которые хотите подключить, и ключи к ним — по документу каждого источника в
  [docs/sources/](sources/).

## Установка

Из папки, куда хотите положить дашборд:

**macOS, Linux:**

```bash
git clone <адрес репозитория> social-dashboard
cd social-dashboard
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

**Windows (PowerShell):**

```powershell
git clone <адрес репозитория> social-dashboard
cd social-dashboard
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Если `py` нет, используйте `python`. Если `python` открывает Microsoft Store или пишет «Python was not
found», Python не установлен — поставьте его с python.org.

На Debian и Ubuntu `python3 -m venv` может ответить «ensurepip is not available» — поставьте пакет
`python3-venv` (`sudo apt install python3-venv`) и повторите.

Дальше в командах — `.venv/bin/python` (macOS, Linux). В Windows пишите `.venv\Scripts\python.exe`;
остальная часть команды та же, пути с `/` Python в Windows понимает.

## Демо

Посмотреть страницу на выдуманных данных, без ключей и сети:

```bash
.venv/bin/python scripts/demo.py
.venv/bin/python -m http.server -d demo/out 8765 --bind 127.0.0.1
```

Откройте http://127.0.0.1:8765/; остановить сервер — Ctrl+C. Данные демо лежат в `demo/` (в `.gitignore`),
на ваш дашборд они не влияют. `scripts/demo.py --days N` — длина выдуманной истории (2–730 суток, по
умолчанию 200), `--out ПАПКА` — другая папка вместо `demo/`. Зависимости демо не нужны: хватит Python 3.11+.

## Конфиг

Скопируйте образец и откройте `config.toml` в редакторе:

```bash
cp config.example.toml config.toml            # Windows (PowerShell): Copy-Item config.example.toml config.toml
```

Файл читается в UTF-8 с BOM и без, а также в UTF-16 с BOM: подойдёт и файл из Блокнота, и записанный
`Set-Content -Encoding UTF8` или `>` в PowerShell 5.1. Файл в другой кодировке (ANSI) — ошибка
«run.py: конфиг не прочитан (…): UnicodeDecodeError — файл не в UTF-8, пересохраните его в UTF-8».

- `title` — заголовок страницы и вкладки браузера.
- `utc_offset_hours` — **свои сутки**: смещение от UTC в часах, можно дробное (`5.5`). По нему считаются
  «сегодня», дневные ряды и недели. Перехода на летнее время нет: выберите одно значение. Если подключаете
  сайт, лучше взять пояс отчётов вашего ресурса GA4.
- `order` — порядок карточек (необязательно).
- `[schedule]` — когда идут суточные планы: `daily_at` (по умолчанию `00:45`) и `site_at` (`12:45`) — по
  своим суткам.
- `[paths]` — папки данных, страницы и ключей; по умолчанию `data`, `out`, `secrets` рядом с `config.toml`.
  `.gitignore` закрывает только эти имена в корне репозитория. Папку под другим именем держите вне
  репозитория (полный путь): внутри него `git add .` добавит её в коммит — с ключами, если это папка ключей.
  `run.py check` о такой папке предупреждает строкой «внимание: paths.<key> = … — внутри репозитория, …»
  (код выхода от неё не меняется).
- `[sources.<источник>]` — источник включён, если таблица есть и в ней нет `enabled = false`. В образце
  все выключены: поставьте `enabled = true` тем, что подключаете, и заполните их настройки.
- `[[metrics]]` — свои метрики, см. [metrics.md](metrics.md).

Конфиг можно держать и в другом месте: `run.py --config ПУТЬ …`, `render.py --config ПУТЬ` или переменная
окружения `SOCIALDASH_CONFIG`.

Ключи лежат в папке `secrets/` — по файлу на источник. Создайте её (на macOS и Linux — закрытой для других
пользователей):

```bash
mkdir -p secrets && chmod 700 secrets       # Windows (PowerShell): New-Item -ItemType Directory secrets
```

`secrets/`, `config.toml`, `data/`, `out/` и `demo/` в корне репозитория закрыты `.gitignore` — не добавляйте
их в git принудительно и не пересылайте файлы ключей через почту и чаты. Кроме них `.gitignore` закрывает
только файлы-ключи по маске где угодно (`*.session`, `*.session-journal`, `*.login.json`,
`client_secret*.json`): свои файлы (скрипты и данные своих метрик, папки из `[paths]` под другим именем)
держите вне репозитория.

Проверка конфига и ключей (сами файлы ключей не читаются, только их наличие):

```bash
.venv/bin/python run.py check
```

Код 0 — у включённых источников всё на месте. Иначе в строке задания — «не хватает: …».

## Источники

Подключайте по одному и проверяйте каждый. Начните с Хабра — он без ключей и проверит весь путь от
сборщика до страницы.

| Источник | Документ | Файл в `secrets/` |
|---|---|---|
| Хабр | [habr.md](sources/habr.md) | — |
| Сайт (Google Analytics 4) | [site.md](sources/site.md) | `ga4.json` |
| YouTube | [youtube.md](sources/youtube.md) | `youtube.json` (создаёт `scripts/youtube_login.py`) |
| Telegram | [telegram.md](sources/telegram.md) | `telegram.json`, `telegram.session` (создаёт `collectors/tg_login.py`) |
| Threads | [threads.md](sources/threads.md) | `threads.json` |
| Instagram | [instagram.md](sources/instagram.md) | `instagram.json` |
| LinkedIn (платно) | [linkedin.md](sources/linkedin.md) | `apify.json` |
| Своя метрика | [metrics.md](metrics.md) | файл из `secret`, если нужен |

Один источник — одна-две команды `run.py one <ключ>`; в ответ — строка `<время> <ключ>: ok` или текст
ошибки.

## Первый прогон

```bash
.venv/bin/python run.py hourly     # всё почасовое, затем страница
.venv/bin/python run.py daily      # всё суточное, затем страница
.venv/bin/python run.py site       # сайт, если подключён
```

После этого страница в `out/`. `run.py auto` сам решает, чему пора: почасовой план — каждый раз, суточные —
раз в свои сутки после `daily_at` и `site_at`. Ручной `run.py daily` или `site` отмечает план выполненным
за сутки, в которые запущен, и `auto` в эти сутки план не повторит; упавшие задания плана `auto` повторит в
следующих ходах тех же суток, всего до 3 запусков.

## Расписание

Нужна одна задача: раз в час `<Python из .venv> <папка>/run.py auto`. Пути — абсолютные: узнайте папку
командой `pwd` (macOS, Linux) или `(Get-Location).Path` (PowerShell) в папке дашборда и подставьте вместо
`/home/you/social-dashboard`, `/Users/you/social-dashboard` или `C:\Users\you\social-dashboard`.

Если машина была выключена или спала в назначенный час, суточный план уйдёт первым же запуском после
пробуждения — и сегодняшний после своего часа, и вчерашний: ноутбук, который вчера после `site_at` не
работал, утром соберёт сайт за вчерашний срок, а после сегодняшнего `site_at` — ещё раз. Дни, когда машина
была выключена, у источников без истории в API (подписчики, Хабр, своя метрика) останутся пропуском. Задания
суточного плана, которые упали (например, сеть ещё не поднялась после пробуждения), `auto` повторяет в
следующих ходах тех же суток, всего до 3 запусков. Два прогона одновременно не идут: второй увидит замок
`data/.run.lock` и пропустит ход.
Задачу ставьте после первого прогона: папка `data/` к тому времени уже есть, туда пишется журнал.

### Linux: cron

```bash
(crontab -l 2>/dev/null; echo '50 * * * * /home/you/social-dashboard/.venv/bin/python /home/you/social-dashboard/run.py auto >> /home/you/social-dashboard/data/cron.log 2>&1') | crontab -
crontab -l
```

Запуск в :50 каждого часа; журнал — `data/cron.log` (строка на каждое задание прогона, 1–2 МБ в год). Убрать —
`crontab -e` и удалить строку.

### Linux: systemd-таймер

`~/.config/systemd/user/social-dashboard.service`:

```ini
[Unit]
Description=social-dashboard hourly run

[Service]
Type=oneshot
ExecStart=/home/you/social-dashboard/.venv/bin/python /home/you/social-dashboard/run.py auto
```

`~/.config/systemd/user/social-dashboard.timer`:

```ini
[Unit]
Description=social-dashboard hourly timer

[Timer]
OnCalendar=*-*-* *:50:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now social-dashboard.timer
systemctl --user list-timers social-dashboard.timer
journalctl --user -u social-dashboard.service -n 50      # журнал прогонов
loginctl enable-linger "$USER"                            # на сервере: таймер идёт и без входа в систему
```

Убрать — `systemctl --user disable --now social-dashboard.timer`.

### macOS: launchd

Не кладите папку дашборда в «Документы», «Рабочий стол» или «Загрузки»: macOS может не пустить фоновую
задачу в эти папки. Подойдёт, например, `~/social-dashboard`.

`~/Library/LaunchAgents/local.social-dashboard.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.social-dashboard</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/social-dashboard/.venv/bin/python</string>
    <string>/Users/you/social-dashboard/run.py</string>
    <string>auto</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Minute</key>
    <integer>50</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>/Users/you/social-dashboard/data/launchd.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/you/social-dashboard/data/launchd.log</string>
</dict>
</plist>
```

```bash
plutil -lint ~/Library/LaunchAgents/local.social-dashboard.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.social-dashboard.plist
launchctl kickstart gui/$(id -u)/local.social-dashboard     # запустить сейчас
launchctl print gui/$(id -u)/local.social-dashboard         # состояние и код последнего выхода
```

Убрать — `launchctl bootout gui/$(id -u)/local.social-dashboard` и удалить файл.

### Windows: Планировщик заданий

В PowerShell (обычном, не от администратора), подставив свою папку в первую строку:

```powershell
$repo = "C:\Users\you\social-dashboard"
$action = New-ScheduledTaskAction -Execute "$repo\.venv\Scripts\pythonw.exe" -Argument "`"$repo\run.py`" auto" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(50) -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "social-dashboard" -Action $action -Trigger $trigger -Settings $settings
```

- `pythonw.exe` — тот же Python из `.venv`, но без окна консоли, которое иначе мелькало бы каждый час.
- Без `-AllowStartIfOnBatteries` и `-DontStopIfGoingOnBatteries` задача не запускается на ноутбуке от
  батареи; `-StartWhenAvailable` запускает пропущенный ход после пробуждения.
- Задача идёт, пока вы вошли в Windows.

```powershell
Start-ScheduledTask -TaskName "social-dashboard"            # запустить сейчас
Get-ScheduledTaskInfo -TaskName "social-dashboard"          # LastRunTime, LastTaskResult
Unregister-ScheduledTask -TaskName "social-dashboard" -Confirm:$false   # убрать
```

Прогон идёт от десятков секунд до нескольких минут, поэтому сразу после `Start-ScheduledTask` итога ещё
нет. Дождаться его:

```powershell
Start-Sleep -Seconds 5
while ((Get-ScheduledTask -TaskName "social-dashboard").State -in "Queued", "Running") { Start-Sleep -Seconds 10 }
(Get-ScheduledTaskInfo -TaskName "social-dashboard").LastTaskResult
```

`LastTaskResult` — код выхода `run.py auto`:

- `0` — прогон успешен (или пропущен: шёл другой прогон);
- `1` — какое-то задание упало или страница не собралась: причина — «последняя ошибка» в
  `.venv\Scripts\python.exe run.py check` и в `data/status.json`; так же выходит прогон, у которого замок
  перехватил другой (например, компьютер уснул посреди прогона больше чем на 2 ч);
- `2` — ошибка конфига: `pythonw.exe` её текст не показывает, его напечатает `.venv\Scripts\python.exe run.py check`;
- `267009` (0x41301) — задача ещё идёт: подождите и спросите снова;
- `267011` (0x41303) — задача ещё ни разу не запускалась.

Журнала у задачи нет: итог каждого прогона — в `data/status.json` и в здоровье на странице.

## Где смотреть страницу

Страница открывается **только по HTTP**: двойной щелчок по `out/index.html` не сработает — браузер не даст
странице прочитать `data.json` с диска, и она напишет «Не удалось загрузить data.json».

**На своём компьютере:**

```bash
.venv/bin/python -m http.server -d out 8765 --bind 127.0.0.1
```

Откройте http://127.0.0.1:8765/. Сервер работает, пока открыта команда. `--bind 127.0.0.1` обязателен: без
него `http.server` слушает все сетевые интерфейсы, и страницу увидят в вашей сети. Страница сама не
обновляется — после очередного прогона перезагрузите её.

**Дашборд на сервере, смотреть с ноутбука — без открытых портов:** SSH-туннель.

```bash
ssh -L 8765:127.0.0.1:8765 you@server "cd ~/social-dashboard && .venv/bin/python -m http.server -d out 8765 --bind 127.0.0.1"
```

Пока команда открыта, страница — на http://127.0.0.1:8765/ ноутбука.

**В интернете — только с паролем.** На странице ваша личная статистика: подписчики, просмотры, посты,
посещаемость сайта, расход Apify. Открытый адрес увидит кто угодно — не выкладывайте страницу без пароля
(у неё есть `noindex`, но это не защита). Пароль по basic auth — только поверх HTTPS.

Веб-сервер должен отдавать **только папку страницы**, никогда не папку репозитория: иначе наружу уйдут
`config.toml`, `secrets/` и `data/`. Удобно вынести страницу в отдельную папку, которую веб-сервер может
читать:

```toml
[paths]
out = "/var/www/social-dashboard"
```

```bash
sudo mkdir -p /var/www/social-dashboard && sudo chown "$USER" /var/www/social-dashboard
.venv/bin/python render.py
```

Caddy (сам получает сертификат HTTPS; в версиях до 2.8 директива называется `basicauth`):

```
dashboard.example.com {
	root * /var/www/social-dashboard
	basic_auth {
		reader <хеш из caddy hash-password>
	}
	header Cache-Control "no-store"
	file_server
}
```

Хеш пароля — `caddy hash-password` (спросит пароль). Проверка и перезагрузка:
`caddy validate --config /etc/caddy/Caddyfile`, затем `sudo systemctl reload caddy`.

nginx (сертификат — например, через certbot):

```nginx
server {
    listen 443 ssl;
    server_name dashboard.example.com;
    ssl_certificate     /etc/letsencrypt/live/dashboard.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/dashboard.example.com/privkey.pem;

    root /var/www/social-dashboard;
    index index.html;
    auth_basic "dashboard";
    auth_basic_user_file /etc/nginx/social-dashboard.htpasswd;
    add_header Cache-Control "no-store";

    location / {
        try_files $uri =404;
    }
}
```

Файл паролей — `sudo htpasswd -c /etc/nginx/social-dashboard.htpasswd reader` (пакет `apache2-utils` в
Debian и Ubuntu). Проверка и перезагрузка: `sudo nginx -t`, затем `sudo systemctl reload nginx`.

Обе конфигурации — примеры: в этом репозитории они не запускались, сверьте их с документацией своей
версии Caddy или nginx.

## Как понять, что всё работает

- `.venv/bin/python run.py check` — код 0, у каждого задания свежий «последний снимок» и нет «последняя
  ошибка».
- `out/health.json` — строка на каждое задание: `status` (`ok` — снимок свежий, `stale` — старше порога,
  обычно 26 ч, `missing` — снимков нет), `last_error`, `partial` (часть не пришла, снимок годен),
  `token_days_left` (Threads, Instagram).
- На странице — раздел «Здоровье источников» («в норме», «устарело», «нет снимка») и «Обновлено N назад» в
  шапке: оно становится оранжевым, если страница не обновлялась больше 2 ч — значит, планировщик не
  работает.
- `data/status.json` — итог последнего прогона каждого задания: `last_ok`, `last_error`, `last_error_at`.

Если что-то не так — таблица «симптом → причина → что делать» в [AGENTS.md](../AGENTS.md#если-что-то-не-так).

## Обновление

```bash
git pull
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python run.py check
.venv/bin/python render.py
```

Посмотрите, что изменилось в `config.example.toml`: новые настройки в ваш `config.toml` сами не попадут.
Снимки в `data/` остаются — их формат общий для всех версий.

## Перенос на другую машину

1. Остановите расписание на старой машине. Две машины одновременно — это одна сессия Telegram в двух
   местах, токен Threads, который продлевает то одна, то другая, и две расходящиеся истории.
2. На новой — установка (выше).
3. Перенесите `config.toml`, папку `secrets/` и папку `data/` (если в `[paths]` другие папки — их).
   `out/` переносить не нужно: рендер соберёт её заново. Переносите `secrets/` так же осторожно, как
   пароли: не через почту и чаты.
4. Поправьте абсолютные пути в `[paths]` и в `command` своих метрик, если они есть.
5. `.venv/bin/python run.py check`, `.venv/bin/python render.py`, затем расписание.

## Размер данных

Снимки только дописываются, ничего не удаляется. Оценка по размеру снимков демо (`scripts/demo.py`), а не
по годовым замерам: около 40 МБ в год на все источники вместе, у активных аккаунтов больше.

- Почасовые снимки (Telegram, Instagram, расход Apify, почасовые метрики) — 1–2 МБ в год каждый.
- Суточные снимки, которые каждый раз несут историю целиком (сайт, YouTube, суточный Instagram,
  статистика Telegram, посты Threads), — 5–8 МБ в год каждый. У Telegram и Threads размер растёт с числом
  постов: при нескольких постах в день — до 40 МБ в год. Хабр — по числу публикаций: около 13 МБ в год при
  170 публикациях.

Рендер каждый час читает все снимки; на таких объёмах это секунды.
