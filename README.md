# ThreadDock

[![CI](https://github.com/andreichernov201/ThreadDock/actions/workflows/pipeline.yml/badge.svg?branch=main)](https://github.com/andreichernov201/ThreadDock/actions/workflows/pipeline.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

ThreadDock скачивает видео, фотографии и аудио по ссылкам из Telegram. Если в сообщении несколько ссылок, бот обрабатывает их параллельно и отправляет файлы в исходном порядке. Доступность публикации зависит от сайта и региона сервера.

[Команды и источники](docs/usage.md) · [Запуск в Docker](#запуск-в-docker) · [Разработка](CONTRIBUTING.md) · [Обновление на VPS](docs/deployment.md) · [Все документы](docs/README.md)

Для архива Telegram Business отправьте `/archive on` в чат с ботом. В Mini App выберите срок хранения и нажмите «Включить архив». Бот шифрует сообщения перед записью. По умолчанию выбран обычный режим. Сервер может хранить текст и сведения о сообщении в памяти до 15 минут. В защищённом режиме история расшифровывается на устройстве. При следующем входе с того же аккаунта архив открывается автоматически, если не установлен PIN. [Как перенести старую историю](docs/vault-account.md#обновление-и-перенос).

## Запуск в Docker

Для нового локального бота нужны Docker с Compose и отдельный токен от [@BotFather](https://t.me/BotFather). В корне проекта создайте `.env` из [.env.example](.env.example) и заполните `BOT_TOKEN`. Существующий `.env` не перезаписывайте. Один токен используйте только в одном запущенном экземпляре.

```sh
docker compose -p threaddock-dev config --quiet
docker compose -p threaddock-dev up -d --build
docker compose -p threaddock-dev logs -f bot
```

Дождитесь `ThreadDock started` и отправьте боту `/start` и `/help`. `Ctrl+C` закроет просмотр логов. Чтобы остановить бота и сохранить данные, выполните `docker compose -p threaddock-dev down`. **Не добавляйте `-v`: этот флаг удалит том с базой и файлами.**

## Локальный запуск без Docker

Нужны [uv](https://docs.astral.sh/uv/getting-started/installation/), Python 3.12+, FFmpeg с ffprobe и Deno 2. Проверьте окружение без токена и без подключения к Telegram:

```sh
uv sync --locked --extra media
uv run --locked --extra media python main.py --check --no-token
```

Эта проверка не собирает Mini App. Для запуска с архивом используйте Docker. Образ включает age, клиент Vault и проверенный манифест.

[Тесты без токена](CONTRIBUTING.md#проверка-без-токена) · [Пошаговая отладка](CONTRIBUTING.md#отладка) · [Карта кода](CONTRIBUTING.md#карта-проекта) · [Настройки](docs/usage.md#конфигурация)

## Рабочий сервер

Локальный профиль Docker использует SQLite. Для публичной Mini App нужен [HTTPS](docs/vps.md). Перед [обновлением](docs/deployment.md) проверьте восстановление копии: [обычная SQLite](docs/backups.md) или [защищённое хранилище](docs/modernization/protected-backup.md). Для обновления защищённого тома с Private Vault действует [отдельный порядок](docs/modernization/protected-refresh.md).

[Стенд для больших файлов](docs/large-files.md) · [Мониторинг](docs/monitoring.md)

[Изменения](CHANGELOG.md) · [Архитектура](docs/architecture.md) · [Проверка в Telegram](docs/release-checklist.md) · [Сообщить об уязвимости](SECURITY.md)
