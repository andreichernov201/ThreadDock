# Проверки безопасности

Проверки выполняются на GitHub-hosted runners. Секреты бота и данные VPS не нужны.

- Gitleaks проверяет историю текущего HEAD, включая изменения PR. В журнал попадает
  сводка с редактированием секретов. Не публикуйте отчёт с фрагментами кода.
  При обнаружении секрета сначала отзовите его и проверьте использование.
- pip-audit проверяет зафиксированные зависимости запуска Linux с media из uv.lock
  без установки проекта. Имена публичных пакетов и версии передаются в PyPI.
  Найденная уязвимость останавливает проверку. Обновите lock и проверьте интеграцию.
- Trivy проверяет именно собранный образ перед входом в реестр. Видны HIGH и CRITICAL.
  Исправимые CRITICAL блокируют публикацию. Остальные требуют оценки достижимости
  и обновления базового образа. Ошибка получения базы также прерывает сборку.
- CodeQL анализирует Python и JavaScript. Просматривайте новые предупреждения
  в Security → Code scanning. Успех задания означает завершение анализа.
  Блокировка слияния по уровню предупреждений настраивается в правилах репозитория.

Проверки запускаются на PR и main. Этап deploy зависит от всех заданий.
Для обновления Gitleaks и Trivy сверяйте версии и SHA-256 с релизами издателей.
Эти проверки не покрывают конфигурацию реального сервера, права оператора и ключи.

## Release gates

The main ruleset is tracked in [.github/policy/main.json](../.github/policy/main.json).
All compatibility, media, development, dependency and CodeQL jobs must pass before
the image job. Coverage.py enforces 70% line coverage for the listed Python packages.
Trivy blocks fixable critical issues in PRs. Publication also blocks fixable high
issues and open high/critical code scanning alerts on main. API errors fail closed.
The CycloneDX SBOM is a CI artifact. On main the workflow signs the GHCR digest and
attests the SBOM with Cosign OIDC. Deployment receives the digest only after both
verifications. A signing failure can leave an unpublished-to-production registry tag.
Only the owner's push to current main is eligible for automatic delivery.
