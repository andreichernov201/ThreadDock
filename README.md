# ThreadDock

[![CI](https://github.com/andreichernov201/ThreadDock/actions/workflows/pipeline.yml/badge.svg?branch=main)](https://github.com/andreichernov201/ThreadDock/actions/workflows/pipeline.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Отправь боту в Telegram одну или несколько ссылок. ThreadDock подготовит видео, фото, альбомы или аудио параллельно и вернёт их в порядке ссылок. Доступность медиа зависит от сайта, публикации и региона сервера.

[Команды и источники](docs/usage.md) · [Запуск в Docker](#запуск-в-docker) · [Разработка](CONTRIBUTING.md) · [Обновление на VPS](docs/deployment.md) · [Все документы](docs/README.md)

[Архив Telegram Business](docs/archive.md) по умолчанию выключен. Если включить архив, в Mini App можно искать сохранённые события, смотреть правки и удаления. Старую переписку бот не загружает. PIN закрывает интерфейс, но не шифрует базу. [Что хранится и как удалить данные](docs/privacy.md).

<details>
<summary>Лента архива и история правок на тестовых данных</summary>

<p>
  <img src="docs/images/archive-feed.png" width="270" alt="Лента событий архива">
  <img src="docs/images/archive-event.png" width="270" alt="История правок сообщения">
</p>
</details>

## Запуск в Docker

Для нового локального бота нужны Docker с Compose и отдельный токен от [@BotFather](https://t.me/BotFather). В корне проекта создай `.env` из [.env.example](.env.example) и заполни `BOT_TOKEN`. Существующий `.env` не перезаписывай. Один токен используй только в одном запущенном экземпляре.

```sh
docker compose -p threaddock-dev config --quiet
docker compose -p threaddock-dev up -d --build
docker compose -p threaddock-dev logs -f bot
```

Дождись `ThreadDock started` и отправь боту `/start` и `/help`. `Ctrl+C` закроет просмотр логов. Чтобы остановить бота и сохранить данные, выполни `docker compose -p threaddock-dev down`. **Не добавляй `-v`: этот флаг удалит том с базой и файлами.**

## Локальный запуск без Docker

Нужны [uv](https://docs.astral.sh/uv/getting-started/installation/), Python 3.12+, FFmpeg с ffprobe и Deno 2. Проверь окружение без токена и без подключения к Telegram:

```sh
uv sync --locked --extra media
uv run --locked --extra media python main.py --check --no-token
```

Для запуска заполни `.env`, как выше, и выполни `uv run --locked --extra media python main.py`. Данные остаются в `data/`, отдельно от тома Docker.

[Тесты без токена](CONTRIBUTING.md#проверка-без-токена) · [Пошаговая отладка](CONTRIBUTING.md#отладка) · [Карта кода](CONTRIBUTING.md#карта-проекта) · [Настройки](docs/usage.md#конфигурация)

## Рабочий сервер

Оба примера запускают локальный режим с обычной SQLite. Для публичной Mini App нужен [HTTPS](docs/vps.md). Перед [обновлением](docs/deployment.md) проверь восстановление копии: [обычная SQLite](docs/backups.md) или [защищённое хранилище](docs/modernization/protected-backup.md). [Изолированная версия 4.5](docs/phase45-acceptance.md) ещё проходит приёмку.

[Изменения](CHANGELOG.md) · [Архитектура](docs/architecture.md) · [Проверка в Telegram](docs/release-checklist.md) · [Сообщить об уязвимости](SECURITY.md)
