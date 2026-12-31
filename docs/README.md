# Документация ThreadDock

[На главную](../README.md)

| Задача | Откуда начать |
| --- | --- |
| Пользоваться ботом | [Команды, режимы, источники и параметры](usage.md), [Chat Tools в переписке](chat-tools.md) |
| Подключить архив | [Telegram Business и Mini App](archive.md), [данные и удаление](privacy.md) |
| Развернуть стандартную установку | [VPS и HTTPS](vps.md), [обновление и откат](deployment.md), [лимиты HTTP](http-limits.md) |
| Проверить кандидат 0.6 | [Замеры и условия выпуска](modernization/0.6.md) |
| Следить за работой бота | [Локальные метрики и оповещения](monitoring.md) |
| Сделать и проверить копию | [Хранение файлов](file-storage.md), [бэкап и восстановление](backups.md), [отдельное хранение копий](offsite-backups.md) |
| Понять код или начать разработку | [Архитектура](architecture.md), [контракты загрузчика](ports.md), [вклад и тесты](../CONTRIBUTING.md), [политика CI](security-ci.md) |
| Проверить установку вживую | [Список приёмки](release-checklist.md), [Mini App](mini-app-verification.md) |
| Сообщить о риске | [Закрытая форма безопасности](../SECURITY.md), [политика приватности](../PRIVACY.md) |

## Private Vault

- [Вход через Telegram и перенос истории](vault-account.md)
- [Условия переноса и восстановление после сбоя](modernization/archive-transfer-live.md)
- [Обновление защищённого тома](modernization/protected-refresh.md)
- [Проверка резервной копии](modernization/protected-backup.md)
- [Откат](modernization/rollback-rehearsal.md)

## Изолированная установка

[Модель угроз](modernization/threat-model.md) и [границы архива](modernization/archive-boundary.md) описывают доступ сервисов к данным.
Для настройки нужны [профили ресурсов](modernization/deployment-profiles.md) и [изоляция медиапроцессов](worker.md).
Порядок выпуска описан в документах о [сборке образов](modernization/isolated-release.md) и [проверке подписанного комплекта](modernization/isolated-handoff.md).

- [Стенд для больших файлов и Local Bot API](large-files.md)
