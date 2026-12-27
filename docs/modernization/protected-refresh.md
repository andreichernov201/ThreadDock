# Обновление работающего защищённого Core

Этот путь обновляет **существующий том SQLCipher**, а не повторяет первичную
миграцию. Поддерживаемый проверенный предшественник для этой реализации:
`2f99f4fa79a8b1c7b449608da7549879d8faf217`. Новый выпуск должен быть его потомком.
Для других версий потребуется отдельная проверка совместимости таблиц,
квитанций и происхождения заданий. Private Vault, Chat Tools и Apify этот
путь не активирует; действующие публичные медиа и Caddy сохраняют топологию.

## До окна обслуживания

- Пройти CI, отдельный Telegram Business test bot, настоящий WebView,
  rehearsal 1 CPU / 2 ГиБ с ограничениями cgroup, no-swap, проверкой удаления
  вложений и очереди. Не использовать реальные ключи и данные в тестах.
- Опубликовать подписанные образы из одного проверенного CI по digest. В
  `Prepare isolated production release` выбрать `accepted_sha`, `release_run`,
  `stage_source=true`, `refresh_from=<полный SHA текущего защищённого Core>`,
  остальные переключатели false. `begin_maintenance`/`finish_release` — только
  первичная legacy-миграция, не этот путь. Доверенный stage проверяет ancestry
  Git, а SSH-экстрактор записывает `release-refresh-from.json` отдельно от
  входного архива. Создавать его вручную нельзя.
- Заранее загрузить на VPS проверенные локальные образа по digest, не удалять
  прежние. На Mac подготовить FileVault, тот же проверенный Linux/amd64 Backup
  image, существующий локальный age identity, независимый операторский Ed25519
  signer и зашифрованный комплект двух ключей Core установленных версий. Ключи
  не пересылаются на VPS или в чат. Проверить место для скачивания и двух
  временных копий: минимум 4×размер шифротекста + max(256 МиБ,20%).

## Контролируемое обслуживание (VPS)

Из каталога точного подготовленного нового checkout:

```bash
python3 -B -m scripts.refresh_protected_release PREVIOUS CANDIDATE MANIFEST_SHA256
```

Это read-only preflight без остановки. Полные SHA и digest манифеста берутся
из доверенного verified stage, а не случайных локальных файлов. После отдельной
приёмки и готовности Mac запустить то же с `--apply --offsite-timeout 1200`.
Время ожидания квитанции 60–1500 секунд; снимок тоже ограничен временем.
Контроллер фиксирует устойчивый маркер, останавливает прежний Core, проверяет
дополнительные настройки в изолированном кандидате (только `.env` read-only,
без сети, DB, ключей и вывода значений) и снимает свежий том в age. Печатает
имя `refresh-…tar.age`, ciphertext SHA-256, одноразовый nonce и время UTC epoch.
До независимой квитанции новый Core не пишет. Caddy и сертификаты остаются
работоспособны, каталог прежнего релиза, на который ссылается его bind mount,
нельзя удалять.

## Независимая сверка (Mac, FileVault)

Получить **только свежий** `.tar.age`, сверив независимый SHA-256; сохранить
его на Mac. Это raw формат защищённого refresh, не прежний SQLite legacy
snapshot и не подписанный канонический backup generation. Не применять
`sign_maintenance_receipt` или `scripts.restore` к нему.

Запустить в заранее проверенном signed Backup image Linux Docker offline,
`--network none`, read-only, no-new-privileges, no core dumps, no unencrypted
swap. Монтировать только предназначенные приватные каталоги (`/snapshot`,
`/identity`, `/keys`, `/recipient`) read-only, `/trial` отдельно на FileVault.
Не монтировать Docker socket, токен, весь `$HOME` или рабочий том. Передать
ровно два локальных ключа закреплённых версий. Имя пользователя контейнера
должно соответствовать правам локальных файлов 0400/0600, каталогов 0700.

```bash
python -B -m scripts.protected_backup verify-refresh /snapshot/refresh.tar.age \
  --sha256 SNAPSHOT_SHA256 --recipient-sha256 RECIPIENT_SHA256 \
  --recipients /recipient/recipients.txt --identity /identity/backup.agekey \
  --key-directory /keys --scratch /trial \
  --storage-generation STORAGE_GENERATION --database-version DATABASE_VERSION \
  --attachment-version ATTACHMENT_VERSION
```

Версии и digest получателя закреплены независимо от снимка. Команда проверяет
полный age AEAD до EOF, запрещает лишние пути, ссылки, WAL-sidecar и осиротевшие
вложения, проверяет на отдельной копии SQLCipher, integrity/FK/FTS, очередь и
квитанции, AEAD каждого объекта и закреплённого cache. Диагностика и одноразовый
кеш не извлекаются; оригинальный архив и VPS не изменяются. Успешный JSON
сохранить в приватном `report.json`. Подписывать только фактический успешный
вывод проверенного образа и свежего снимка, после личной сверки:

```bash
python3 -B -m scripts.sign_refresh_receipt \
  --report "$HOME/ThreadDock-Backup/private/report.json" \
  --signer "$HOME/ThreadDock-Backup/private/operator.pem" \
  --destination "$HOME/ThreadDock-Backup/private/receipt" \
  --previous PREVIOUS --candidate CANDIDATE --manifest-sha256 MANIFEST_SHA256 \
  --nonce MAINTENANCE_NONCE --snapshot-sha256 SNAPSHOT_SHA256 \
  --snapshot-created-at SNAPSHOT_EPOCH --operator-key-sha256 TRUSTED_OPERATOR_KEY_SHA256 \
  --storage-generation STORAGE_GENERATION --database-version DATABASE_VERSION \
  --attachment-version ATTACHMENT_VERSION --verified-offline
```

Использовать существующий ключ оператора и OpenSSL 3 (`--openssl` с его
реальным путём при необходимости). Передать только три файла `receipt.json`,
`receipt.sig`, `operator.der` (0600) в новый закрытый каталог deploy
`/opt/threaddock/shared/protected/refresh-receipt-NONCE` (0700), комплект
опубликовать атомарно. Ключи и распакованные файлы не передавать. Подпись —
утверждение независимого оператора о проверенных байтах, а не автоматическое
разрешение на запись. Если квитанция не прошла или не поступила к сроку,
контроллер возобновляет оригинальный Core на том же SQLCipher-томе по тому
же container ID, без создания нового контейнера и без восстановления поверх базы.

## После записи: только восстановление вперёд

Перед стартом нового Core контроллер проверяет свежую подпись, вновь проверяет
mounted `.env` offline и fsync-ит маркер `candidate-writes-possible`. Даже
ошибка Compose запуска не доказывает отсутствия записи или Telegram send.
После проверки сервисов и публичного HTTPS новый `current` публикуется и
синхронизируется, только затем разрешается его автоматический restart.

При прерывании использовать те же SHA с `--status`. `--abort-before-write`
разрешён только если маркер `prewrite`/`awaiting-offsite`, исходный контейнер,
его образ, модель, том и указатель сохранились; повторный безопасный abort
возобновляет именно прежний ID. Если `forward-only`, `writer_fenced_at_last_attempt`
не true или состояние непонятно, не запускать старые образы, не удалять
том, не менять указатель вручную и не восстанавливать снимок поверх данных.
Подтвердить остановку текущего writer и отключённый restart по актуальному
Docker состоянию, не только по прошлому наблюдению в маркере.

Сохранить том, старый и новый подписанные образы, маркер и оба снимка.
Зафиксировать свежую зашифрованную post-failure копию, сверить очередь,
квитанции, удаление отдельных медиа и неизвестные результаты Telegram
(`uncertain`), не повторяя отправки вслепую. Дальше только проверенный forward
hotfix того же формата или отдельно проверенный совместимый bridge, который
сохраняет новые erasure receipts и проверки происхождения задач. Старый Core
их не знает; прежний снимок не является допустимым источником пуска после
новых записей. Оператор подтверждает восстановление отдельно.

Это допуск к CI и отдельной репетиции. Он не подтверждает активацию Vault,
Chat Tools или Apify, реальный Docker/VPS или пригодность старого бэкапа.
