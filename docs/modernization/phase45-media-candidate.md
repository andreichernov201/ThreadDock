# Phase 4.5: локальный FFmpeg для двух образов (кандидат, NO-GO)

На [проверке 00842bf](https://github.com/andreichernov201/ThreadDock/actions/runs/49152810043/job/151205280108)
в разделе Debian у `core-isolated` и `egress` по 47 HIGH и 0 CRITICAL, у `bot` и
`media-worker` по 71 HIGH и 3 CRITICAL. Это результат **до** изменения, не скан кандидата.
Обычная сборка и выпуск по-прежнему используют FFmpeg из Debian. Уменьшенный вариант
включается явно только для проверки. Изменять правила Trivy или игнорировать находки не нужно.

## Что меняется

* Основа: [исходный пакет Debian trixie-security](https://packages.debian.org/source/trixie/ffmpeg)
  7:7.1.6-0+deb13u1. APT проверяет подпись индекса, затем сверяются закреплённые SHA-256
  всех четырёх файлов. Компиляция без сети, только amd64. При изменении версии в индексе
  обновить контрольные суммы из подписанного Sources, версию и тесты; для проверки
  свежести собирать без кэша. Это собственный бинарный пакет, не официальный бинарник Debian.
* Убраны сетевые протоколы FFmpeg, librist и libxml2, включая DASH/IMF в **FFmpeg**.
  Сетевой клиент по-прежнему yt-dlp с native downloader и защищённым proxy, не FFmpeg.
  Протоколы FFmpeg: `file,pipe,crypto`. Изменение не заменяет проверки пути и сетевую изоляцию.
  Сохранены H.264, HEVC и AV1 (декодирование), x264, NVENC, VP9, AAC, Opus,
  WebP, фильтры HDR и lavfi. Наличие NVENC в списке не доказывает работу на GPU.
* Из образа не вырезаются записи dpkg. У пакета `threaddock-ffmpeg` есть поле
  `Source: ffmpeg (7:7.1.6-0+deb13u1)`; исходники, рецепт, лицензии и контрольные суммы
  поставляются с ним. У FFmpeg с x264 лицензия GPL-2.0-or-later, а не лицензия приложения.
  Перед распространением проверить также обязательства по сторонним библиотекам.
* Цель: не включать исходные пакеты [mbedtls](https://security-tracker.debian.org/tracker/CVE-2026-115490)
  ([вторая находка](https://security-tracker.debian.org/tracker/CVE-2026-116375)) и
  [libxml2](https://security-tracker.debian.org/tracker/CVE-2026-6653).
  Это устранение зависимостей, не исправление CVE в Debian. Для итогового образа нужны
  проверка dpkg, динамических **и встроенных** компонентов и скан всего образа.
  Отсутствие собственной сборки в SBOM или отсутствие покрытия версий FFmpeg сканером
  блокирует выпуск. Сверять также [трекер FFmpeg](https://security-tracker.debian.org/tracker/source-package/ffmpeg).

## Проверка с Docker BuildKit и проверенным Trivy, без публикации

Из корня репозитория в Bash на amd64. В тестовый контейнер монтируется только каталог тестов.
Оба образа должны проходить штатные блокировки. Ниже нет команд отправки в реестр или развёртывания.

```bash
set -euo pipefail
out=$(mktemp -d)
run=(docker run --rm --network none --read-only --tmpfs /tmp:size=512m,mode=1777
     --cap-drop ALL --security-opt no-new-privileges:true --entrypoint python)
for target in bot media-worker; do
  image="threaddock:check-minimal-$target"
  docker build --no-cache --platform linux/amd64 --build-arg MEDIA_VARIANT=minimal \
    --target "$target" -t "$image" .
  "${run[@]}" "$image" -B /usr/share/doc/threaddock-ffmpeg/source/check.py
  trivy image --image-src docker --format cyclonedx --output "$out/$target.cdx.json" "$image"
  trivy image --image-src docker --scanners vuln --severity HIGH,CRITICAL "$image"
  trivy image --image-src docker --scanners vuln --severity CRITICAL --exit-code 1 "$image"
  trivy image --image-src docker --scanners vuln --severity HIGH --ignore-unfixed --exit-code 1 "$image"
done
"${run[@]}" -v "$PWD/tests:/app/tests:ro" threaddock:check-minimal-bot -B -m unittest -v \
  tests.test_media_integration.FFmpegIntegrationTests tests.test_archive_previews
```

Затем подтвердить реальные разделённые IPC-роли и резервирование на стенде.
Для выпуска нужны повторная проверка штатной цепочкой всех целей на актуальной базе CVE,
SBOM, подпись, аттестация, проверенный откат и подтверждённая привязка всех доказательств
к одному digest для каждой цели. Настоящая проверка не заменяется этим рецептом.
