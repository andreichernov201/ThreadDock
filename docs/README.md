# Документация ThreadDock

[На главную](../README.md)

| Задача | Откуда начать |
| --- | --- |
| Пользоваться ботом | [Команды, режимы, источники и параметры](usage.md), [Chat Tools в переписке](chat-tools.md) |
| Подключить архив | [Telegram Business и Mini App](archive.md), [данные и удаление](privacy.md) |
| Развернуть стандартную установку | [VPS и HTTPS](vps.md), [обновление и откат](deployment.md), [лимиты HTTP](http-limits.md) |
| Следить за работой бота | [Локальные метрики и оповещения](monitoring.md) |
| Сделать и проверить копию | [Хранение файлов](file-storage.md), [бэкап и восстановление](backups.md), [отдельное хранение копий](offsite-backups.md) |
| Понять код или начать разработку | [Архитектура](architecture.md), [контракты загрузчика](ports.md), [вклад и тесты](../CONTRIBUTING.md), [политика CI](security-ci.md) |
| Проверить установку вживую | [Список приёмки](release-checklist.md), [Mini App](mini-app-verification.md) |
| Сообщить о риске | [Закрытая форма безопасности](../SECURITY.md), [политика приватности](../PRIVACY.md) |

## Изолированный кандидат Phase 4.5

В [журнале приёмки](phase45-acceptance.md) указано, что уже проверили и что мешает выпуску. Инструкция для legacy к этому профилю не подходит.

- [Архитектурные решения (ADR)](modernization/adr.md), [модель угроз](modernization/threat-model.md) и [границы архива](modernization/archive-boundary.md).
- [Изоляция медиапроцессов](worker.md), [ресурсные профили](modernization/deployment-profiles.md), [общая cgroup на стенде](modernization/shared-media-observation.md), [общий пул в GitHub CI](modernization/hosted-shared-pool.md) и [тест отдельно запущенного Core](modernization/split-pressure.md).
- [Шифрование активного хранилища](modernization/encrypted-adapters.md), [офлайн-миграция](modernization/protected-migrate.md), [проверка Backup Image](modernization/protected-backup.md) и [репетиция отката](modernization/rollback-rehearsal.md).
- [Изолированные образы](modernization/isolated-release.md) и [подписанный handoff и проверка конфигурации](modernization/isolated-handoff.md).
- [Локальная репетиция](modernization/local-staging.md), [минимальный FFmpeg](modernization/phase45-media-candidate.md), [качество медиа](modernization/quality.md) и [узкие бенчмарки](modernization/worker-archive-benchmark.md).

## История, не эксплуатационные инструкции

[Исходные замеры](modernization/baseline.md), [криптографические эксперименты](modernization/crypto-lab.md), [ранний отчёт по образам](modernization/phase5-core-image.md), [план модернизации](modernization/roadmap.md) и [замеры загрузчика за ноябрь 2026](downloader-validation.md) относятся к указанным стендам и коммитам. Для текущего состояния см. [журнал приёмки](phase45-acceptance.md).
