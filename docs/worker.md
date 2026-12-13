# Изолированное исполнение медиа

В режиме `MEDIA_MODE=local` действует прежняя схема. В режиме
`MEDIA_MODE=isolated` Core владеет очередью SQLite, доступом, кешем, таймерами,
доставкой Telegram и архивом. Он не открывает PublicHttp, не вызывает
загрузчики, FFmpeg и ffprobe для этих операций. Короткие ссылки, комментарии,
подготовка публикации, извлечение аудио и превью архива выполняются через IPC.
Ошибка воркера никогда не разрешает запуск локального декодера.
См. [ADR-002](modernization/adr.md) и [порты](ports.md).

## Запуск и разделение прав

- В Core укажи `MEDIA_MODE=isolated` и `MEDIA_SOCKET=/run/media/public.sock`.
  Удали `COOKIES_FILE` из окружения и не монтируй cookies в Core.
- Публичный процесс запускается командой
  `python -m worker --socket /run/media/public.sock`.
  Для активной проверки добавь `--check`. Проверка выполняет обмен hello/ready
  даже при занятом слоте. Она не загружает медиа и не проверяет внешнюю сеть.
- Для запросов с cookies нужен **другой** процесс и отдельный том сокета.
  В Core укажи `MEDIA_AUTH_SOCKET=/run/media-auth/authorized.sock`,
  `COOKIES_ALLOWED_USER_IDS` и `MEDIA_AUTH_PROFILE`. Последнее значение —
  несекретный уникальный номер поколения из 1–64 букв ASCII, цифр, дефисов
  или подчёркиваний. Его же передай авторизованному процессу вместе с
  `WORKER_COOKIES_FILE`, абсолютным путём единственного доступного этому
  процессу файла cookies, смонтированного только для чтения.
  Запуск и проверка используют команду
  `python -m worker --socket /run/media-auth/authorized.sock --authorized`.
  Для проверки добавь `--check`. Публичному процессу доступ запрещён.
- При любой замене cookies **обязательно** меняй поколение в обоих процессах
  и перезапускай их согласованно. Core не видит файл и не определяет ротацию
  самостоятельно. Отзыв разрешения или смена поколения запрещает использование
  старого привилегированного задания. Новые разрешения не повышают права
  ранее принятых публичных заданий. Аудио остаётся в профиле исходника.
- Образ воркера требует `worker/`, `services/`, `core/`, `config.py` и
  зависимостей обработки медиа. Не передавай окружение Core, `.env`, токен,
  том SQLite, архив, кеш или резервные копии. Воркер не вызывает load_settings.
  До запуска проверяются утилиты. Задай отдельный UID без привилегий,
  read-only root, ограниченный tmpfs для временных файлов, лимиты памяти,
  процессов и CPU. У воркера должен быть выделенный каталог Unix-сокета,
  доступный ему на запись и видимый Core только для чтения. Сокет имеет режим
  0660. Группа Core должна иметь право подключения. Исключи остальных клиентов.
  Проверка профиля защищает от ошибки маршрутизации. Доступ к сокету сам по
  себе даёт право вызова. Не открывай воркеру прямой доступ к внутренней сети.
  Адаптеры используют PublicHttp и SafeProxy. Отдельно ограничь исходящую сеть.

## Протокол IPC v1

Одна попытка занимает одно соединение. Заголовок — длина в 4 байтах
в сетевом порядке и до 1 МиБ JSON в UTF-8. Ровно четыре поля
`version=1`, случайный `attempt_id` (UUID4, 32 hex), `type`, объект `body`.
До передачи URL или байтов стороны сверяют профиль в hello/ready.
Пустая строка означает публичный процесс, иначе это хеш поколения.
Тело запроса содержит `budget_ms`, `limits` и `params`.

| Операция | Данные | Ответ |
| --- | --- | --- |
| resolve | Нормализованная короткая ссылка | Ссылка исходной платформы, повторно проверяемая Core |
| prepare | Ссылка с выбранным комментарием, параметры слайдов и флаг TikTok | Манифест, затем файлы в порядке индексов |
| audio | Размер и один поток видео после upload | Размер, длительность и поток M4A |
| preview | Размер, MIME MP4/WebM и один разрешённый поток после upload | Размер и WebP до 64 КиБ или пустой результат |

Поток файла содержит ровно объявленное число байтов и 32 байта SHA-256.
Чтение и запись идут порциями до 64 КиБ с обратным давлением. Протокол не
содержит путей, идентификаторов Telegram или прав пользователя. Core
проверяет схему, типы, длительность, размеры, роли, ссылки на части Live Photo,
сигнатуры контейнеров, контрольные суммы и EOF. Он сам назначает уникальные
имена файлов для каждого поколения и открывает их с исключающим созданием.
Сохранены последовательность, заголовок, комментарий, has_audio и motion_pending.
Хеш и сигнатура проверяют транспорт и формат. Скомпрометированный воркер может
создать правдоподобный ложный результат, видеть текущую ссылку или переданное
видео. Превью передаёт только один уже разрешённый файл публичному воркеру.
Вложение и все остальные данные архива остаются под контролем Core.

Каждая сторона применяет собственные пределы. Воркер выбирает минимум
из своих и переданных Core значений MAX_DOWNLOAD_MB, MAX_UPLOAD_MB,
MAX_PHOTOS, MAX_DURATION_SECONDS. По умолчанию это 64 МиБ на скачивание
и 49 МБ на отправку у воркера. Сумма выходных файлов ограничена удвоенным
лимитом скачивания. REQUEST_TIMEOUT_SECONDS не превышает 60 секунд.
Воркер отдельно читает DOWNLOAD_TIMEOUT_SECONDS, EXTRACTOR_TIMEOUT_SECONDS,
PROCESS_TIMEOUT_SECONDS, FFMPEG_VIDEO_ENCODER и TIKTOK_LIVE_PHOTOS.

## Отказы и восстановление

Воркер выполняет одну операцию одновременно, допускает до 32 соединений.
Лизинг действует только пока открыто соединение и не истёк бюджет времени.
Ожидание слота входит в бюджет. До начала передачи результата поступает
heartbeat раз в секунду. На чтение кадра или порции даётся до 6 секунд.
Отмена закрывает соединение. Воркер прекращает операцию, останавливает
дочерние процессы и удаляет временный каталог. После принудительной остановки
контейнера его tmpfs следует пересоздать. Ошибки содержат только код из списка,
признак повторяемости и необязательную задержку.

Неверная попытка, лишние данные, повреждение и просрочка исключают публикацию.
Core атомарно переименовывает проверенное поколение и обновляет запись SQLite.
После обрыва и рестарта применяются прежние правила очереди. Неподтверждённая
подготовка может быть выполнена заново с новым attempt_id в пределах бюджета.
У воркера нет постоянной очереди и полномочий на отправку. Неопределённая
доставка Telegram автоматически не повторяется. При откате останови приём и
проверь активные задания. Переключай режим явно, восстановив локальные утилиты
и исходные настройки разрешений. Менять схему БД не требуется.

## Проверки

`uv run --locked --extra media python -m unittest tests.test_media_ipc`
проверяет синтетические запросы, повреждение данных, разделение профилей,
отмену и повтор подготовки. В Unix при наличии всех утилит тест также запускает
дочерний процесс без archive/ и storage/, проверяет --check и реальную обработку
видео в FFmpeg. Полный набор запускает
`uv run --locked --extra media python scripts/check.py --full`.
Сетевые ограничения контейнеров, пик памяти и диска под нагрузкой, доступность
источников и живую доставку Telegram следует проверять отдельно.

### Container profiles

Use the local Compose project with `-f compose.yaml -f compose.isolated.yaml`.
Remove legacy cookie configuration and user IDs from the public-only environment.
For authorized requests append `-f compose.authorized.yaml`, set an explicit
COOKIES_ALLOWED_USER_IDS list, MEDIA_AUTH_PROFILE epoch and WORKER_COOKIE_PATH
pointing to a file outside the build tree readable by UID 10002. Rotate epoch
on credential changes. Never combine with compose.cookies.yaml. The authorization
file is only mounted on the dedicated worker. Build all targets on a trusted host.
The production compose file remains on the existing route pending acceptance.

Workers have no network interfaces except loopback. SafeProxy uses a Unix relay
that accepts only numeric or DNS destinations validated as public on port 443.
No direct fallback on relay errors. This allows public HTTPS destinations and
does not prevent exfiltration by compromised code to an attacker-controlled
public host. The relay sees destination names. It has no access to media or Core.
Treat the authorized worker as trusted for its single credential. Only ephemeral
per-job data is sent to workers, including selected video bytes for preview.

Each media process has one slot, a 256 MiB tmpfs, 96 PID ceiling and a 64 MiB
input ceiling. Public-only limits total 0.95 CPU and 1216 MiB, dual profile
1 CPU and 1536 MiB including Core and relay. Memory includes tmpfs. Docker,
the OS, web proxy, page cache and persistent data require additional headroom.
Monitor OOM, storage and queue age before increasing file limits.
