# ThreadDock

[![CI](https://github.com/andreichernov201/ThreadDock/actions/workflows/pipeline.yml/badge.svg?branch=main)](https://github.com/andreichernov201/ThreadDock/actions/workflows/pipeline.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Отправь ThreadDock ссылку в Telegram, и бот пришлёт видео, фото или альбом. Если подключить архив Telegram Business, новые сообщения и правки можно искать в Mini App. Архив по умолчанию выключен. Старую историю бот не загружает.

[Запустить](#запуск-в-docker) · [Команды и поддержка сайтов](docs/usage.md) · [Документация](docs/README.md) · [Приватность и удаление](docs/privacy.md)

## Возможности

- Видео, фото, альбомы и доступные аудиодорожки из TikTok, YouTube, Instagram и [других источников](docs/usage.md#поддержка-медиа). Доступность зависит от публикации, региона сервера и ограничений сайта.
- Личные чаты, разрешённые группы, Business Connection и inline-режим. Ссылки обрабатываются параллельно, результаты в переписке приходят по порядку. Отправка с неизвестным результатом не повторяется автоматически.
- Поиск, вложения, избранное, уведомления, статистика, экспорт и PIN для архива. PIN блокирует интерфейс, но не шифрует данные на сервере.

<p>
  <img src="docs/images/archive-feed.png" width="270" alt="Лента событий архива на демонстрационных данных">
  <img src="docs/images/archive-event.png" width="270" alt="История правок на демонстрационных данных">
</p>

## Запуск в Docker

Скопируй `.env.example` в `.env` и укажи `BOT_TOKEN` от [@BotFather](https://t.me/BotFather). Если `.env` уже есть, сохрани его. Для тестов нужен отдельный бот: с одним токеном не запускай два процесса, которые читают обновления Telegram.

```sh
docker compose up -d --build
docker compose logs -f bot
```

База, кеш и архив хранятся в постоянном томе `threaddock-data`. `docker compose down` останавливает сервис и сохраняет том; **`docker compose down -v` удаляет том с данными**. Для публичной Mini App нужен HTTPS: [настройка VPS](docs/vps.md). Для обновления уже действующей установки см. [руководство по развёртыванию](docs/deployment.md).

## Локальный запуск

Нужны [uv](https://docs.astral.sh/uv/getting-started/installation/), Python 3.12+, FFmpeg/ffprobe и Deno 2. Сначала подготовь `.env` для отдельного тестового экземпляра.

```sh
uv sync --locked --extra media
uv run --locked --extra media python main.py --check
uv run --locked --extra media python main.py
```

`--check` не обращается к Telegram; `--check --no-token` работает без токена. Одну папку данных может использовать только один процесс.

## Данные и восстановление

Сохраняй [базу и файлы](docs/backups.md). Перед обновлением проверь восстановление копии. [Phase 4.5](docs/phase45-acceptance.md) пока проходит приёмку и не выпущена.

## Разработка и проверки

Python-тесты и линтер не требуют токена или сервера. Для полной проверки, включая браузерные и медиатесты, есть Dev Container.

```sh
uv sync --locked
uv run --locked python scripts/check.py
```

[Как сделать вклад](CONTRIBUTING.md) · [Архитектура](docs/architecture.md) · [Живая приёмка](docs/release-checklist.md) · [Изменения](CHANGELOG.md) · [Закрытый отчёт об уязвимости](SECURITY.md)
