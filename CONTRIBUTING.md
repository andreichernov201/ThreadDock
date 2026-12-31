# Разработка ThreadDock

[Проверка без токена](#проверка-без-токена) · [Запуск бота](#тестовый-бот) · [Отладка](#отладка) · [Медиа и Mini App](#медиа-и-mini-app) · [Карта проекта](#карта-проекта)

## Проверка без токена

Нужны Git, Python 3.12+ и [uv](https://docs.astral.sh/uv/getting-started/installation/).
Команды подходят для Linux, macOS и PowerShell в Windows. Если репозиторий
уже есть, откройте его корень и начните с `uv sync`.

На Mac с Intel для тестов Vault нужны Xcode Command Line Tools, Rust
и OpenSSL: PyCA поставляет готовый пакет для Mac только под Apple Silicon.
Установите `brew install rust openssl@3` и перед `uv sync` выполните
`export OPENSSL_DIR="$(brew --prefix openssl@3)"`.

```sh
git clone https://github.com/andreichernov201/ThreadDock.git
cd ThreadDock
uv sync --locked
uv run --locked python scripts/check.py
```

`uv` создаёт `.venv` и сам выбирает интерпретатор. Скрипт проверяет код и
форматирование через Ruff, затем запускает unittest. В Linux отдельно идут
тесты `vps_*.py` на временных данных. Доступ к серверу и `.env` не нужны.
Если каких-то внешних программ нет, часть интеграционных тестов пропускается.

## Тестовый бот

Для [запуска в Docker](README.md#запуск-в-docker) Python на машине не нужен.
Чтобы запускать код прямо из редактора или терминала, добавьте в `PATH`
`ffmpeg`, `ffprobe` и `deno` версии 2. Загрузчики установит `uv`:

```sh
uv sync --locked --extra media
uv run --locked --extra media python main.py --check --no-token
```

Ожидаемый ответ: «Настройки и зависимости выбранного режима проверены».
Теперь создайте `.env`, только если его нет:

- Linux и macOS: `cp -n .env.example .env`
- Windows PowerShell: `if (!(Test-Path .env)) { Copy-Item .env.example .env }`

Заполните `BOT_TOKEN` отдельного бота из [@BotFather](https://t.me/BotFather).
Проверьте, что терминал не унаследовал рабочий токен или путь к базе:
переменные окружения имеют приоритет над `.env`. Для новой копии оставьте
`DATA_DIR=data`. Не запускайте второй процесс с тем же токеном или каталогом данных.

```sh
uv run --locked --extra media python main.py --check
```

`--check` проверяет формат токена, но не обращается к Telegram. Для запуска с архивом используйте [Docker](README.md#запуск-в-docker). Образ собирает клиент Vault, проверяет манифест и устанавливает age. После
`ThreadDock started` отправьте боту `/start` и `/help`. Остановка: `Ctrl+C`.
В обычном запуске логи идут в терминал и `data/logs/app.log`. При ошибке
загрузки сопоставьте `job`, `attempt`, `stage` и `code`. Если результат
отправки неизвестен, сначала проверьте чат: [правила повторной доставки](docs/usage.md#очередь-и-повторная-доставка).

## Отладка

Для ошибки распознавания ссылок запустите только [тесты разбора](tests/test_links.py):

```sh
uv run --locked python -m unittest -v tests.test_links
```

Чтобы пройти один пример по шагам без токена, запустите встроенный отладчик:

```sh
uv run --locked python -m pdb -m unittest tests.test_links.ExtractUrlsTests.test_no_urls
```

В приглашении `(Pdb)` введите по одной строке:

```text
from services.links import extract_urls
b extract_urls
c
p text
```

Отладчик остановится в [`extract_urls`](services/links.py) и покажет
`'Привет!'` из теста. `n` выполняет следующую строку, `c` продолжает тест,
`q` закрывает отладчик. Проверяйте содержимое переменных только на тестовых данных.

## Медиа и Mini App

В VS Code выберите **Dev Containers: Reopen in Container** или откройте
GitHub Codespace. [Dev Container](.devcontainer/devcontainer.json) подготовит
зависимости и Chromium, но не запустит бота. Выберите проверку ниже.

На своей машине установите Node.js 24, Deno 2 и FFmpeg. Перед первым
браузерным прогоном установите зависимости и Chromium:

```sh
npm ci --ignore-scripts
npx playwright install chromium
```

Если в Linux не хватает системных библиотек Chromium, используйте Dev Container
или установите их через `npx playwright install-deps chromium`.

Для работы над Mini App запускайте:

```sh
uv run --locked python scripts/check.py --mini-app
```

Это Ruff, тесты архива, Deno и Mini App в Chromium на тестовых данных. Docker,
токен и загрузчики не нужны. Только браузер: `npm run test:ui`.

Для изменений медиа или сервера нужна полная проверка, включая Python-тесты и
загрузчики. Для тестов зашифрованных копий установите `age`:

```sh
uv run --locked --extra media python scripts/check.py --full
```

Снимки экрана: `.deploy-work/threaddock-ui/`, в CI смотрите артефакт `archive-ui`.
Отдельно проверьте [реальные источники и Telegram](docs/release-checklist.md).

## Карта проекта

| Что меняете | Где искать |
| --- | --- |
| Запуск и конфигурацию | [main.py](main.py), [config.py](config.py), [.env.example](.env.example) |
| Команды и кнопки Telegram | [handlers/](handlers/), [тексты бота](core/texts.py) |
| Загрузку, очередь и выдачу | [services/](services/), [storage/](storage/), [медиаворкер](worker/) |
| Архив и интерфейс | [archive/](archive/), [Mini App](archive/web/), [переводы](archive/web/texts.js) |
| Проверки и обслуживание | [tests/](tests/), [scripts/](scripts/), [ops/](ops/) |
| Compose-профили | [локальный вход](compose.yaml), [дополнительные профили](ops/compose/), [шаблоны защищённого релиза](ops/compose/release/) |

## Изменения

Создайте ветку от актуальной `main`. Перед PR запустите проверку без токена,
для интерфейса добавьте `--mini-app`, для медиа или сервера `--full`.
Укажите, как повторить сценарий, что проверено на тестовых данных и что
получилось в Telegram.

Python форматируется через `uv run --locked ruff format .`, JavaScript через
`deno fmt --no-config archive/web tests/web_test.js tests/archive_fixture.mjs`.
При изменении поведения обновите [контракты модулей](docs/architecture.md).

После изменения Python-зависимостей выполните `uv lock`, затем `uv sync --locked`.
Для загрузчика добавьте `--extra media`. При изменении Playwright обновите
`package.json` и `package-lock.json` через npm.

## Тексты

Пользователю нужно понять, что произошло и что делать дальше. «Файл сохранён»
подходит, только если файл уже сохранён. Если бот не знает, доставлено ли медиа,
напишите об этом и предложите проверить чат, не обещая повторную отправку.

В инструкции называйте команду, экран или условие. Если описываете проверку,
укажите, что запустили и что получили. Убирайте похвалу продукту и выводы, которые
повторяют абзац. Жирный шрифт и списки нужны там, где помогают найти нужное.

Сверяйте переводы и не меняйте идентификаторы строк, плейсхолдеры, команды,
машинные коды ошибок и HTML-разметку при редактуре текста.

Архив открывается в Mini App. Группа-хранилище находится в Telegram и хранит
копии вложений. Экспорт отправляется пользователю; резервная копия нужна
оператору для восстановления установки. Пишите «кеш» для временных файлов.
Если Telegram не ответил, используйте «отправка не подтверждена»: это ещё не отказ.

## CI и данные

CI проверяет Python 3.12–3.15 на Linux, а также Python 3.14 на Windows и macOS.
Linux отдельно проверяет браузер, медиа, Compose и production-образ.
PR не публикует образы и не получает секреты production. Push в `main` запускает
проверки. [Публикация и деплой](docs/deployment.md) требуют отдельного ручного
запуска владельцем на точном актуальном SHA; для изолированного профиля VPS
из этого workflow не обновляется.

Для ранней обратной связи без сборки образов можно вручную запустить
**Mini App quick feedback**. Из опубликованной ветки от актуальной `main`:

```sh
gh workflow run mini-app-quick.yml --ref "$(git branch --show-current)"
```

Она принимает только известные пути интерфейса, его тестов и документации.
Для смешанных или неизвестных изменений запускайте обычный CI. Быстрая проверка
не заменяет обязательные проверки PR, сканирование и подпись релиза. Push в
`main` не отменяет проверку отдельно запущенной публикации.

Не коммить `.env`, cookies, `data/`, резервные копии или содержимое переписок.
