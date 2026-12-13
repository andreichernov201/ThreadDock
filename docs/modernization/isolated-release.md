# Проверяемый набор изолированных образов

Обычные PR- и push-проверки не публикуют образы. Изолированный профиль —
набор для приёмки, а не новый рабочий деплой. Выбор этого профиля в штатном
workflow не запускает deployment job. Производственные правила доступа
остаются отдельными.

Набор включает Core, минимальный media-worker, egress и Backup. Offline
Preview повторно использует проверенный digest медиаворкера без сети и с
собственным IPC. Сборка и Trivy проверяют тот же набор, который передаётся
далее. Блокировки Critical и исправимых High сохраняются. Релизный workflow
подписывает каждый digest и его CycloneDX и подписывает сам манифест набора.

На подготовленном **отдельном стенде** скачай артефакт `release-images` с
манифестом и Sigstore bundle. Возьми ожидаемый SHA из проверенного выпуска,
а не из манифеста. CLI проверяет и подпись манифеста, и подпись и аттестацию
каждого закреплённого образа до вывода digest:

```bash
python scripts/release_images.py verify-isolated "$ACCEPTED_SHA" release-images.json release-images.sigstore.json > image-digests.env
```

Файл digest не содержит секретов. По комментариям в
`compose.isolated-candidate.yaml` подготовь отдельные входы стенда. Не
совмещай этот Compose с legacy-файлами. Оболочка не должна переопределять
проверенные digest. Сверь отрисованные ссылки перед стартом:

```bash
env -u CORE_SHA256 -u MEDIA_SHA256 -u EGRESS_SHA256 -u BACKUP_SHA256 \
  docker compose --env-file image-digests.env -f compose.isolated-candidate.yaml \
    --profile isolated --profile backup config --images
```

Проверка манифеста, контейнеров и синтетического бэкапа в CI не заменяет живую
приёмку, восстановление из независимой копии и испытание возврата на предыдущую версию.
