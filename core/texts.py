"""All server and Telegram user-facing copy. Named placeholders use str.format.

Edit wording here; keep placeholder names and command names intact.
"""

from contextlib import contextmanager
from contextvars import ContextVar

CONFIG_INTEGER_REQUIRED = "{name}: нужно целое число."
CONFIG_INTEGER_RANGE = "{name}: допустимый диапазон {minimum}–{maximum}."
CONFIG_BOOLEAN_REQUIRED = "{name}: укажи true или false."
CONFIG_ID_LIST_REQUIRED = "{name}: нужны числовые ID через запятую."
CONFIG_POSITIVE_SETTINGS_REQUIRED = "Настройки времени, размера и параллелизма должны быть положительными."
CONFIG_LOCAL_API_REQUIRED = "Для загрузки более 50 МБ нужен собственный BOT_API_BASE_URL."
CONFIG_TOKEN_REQUIRED = "Укажите BOT_TOKEN в .env или переменных окружения."
DOWNLOAD_VIDEO_PATH = "Видео: {value1}"
DOWNLOAD_PHOTO_SUMMARY = "Фото: {value1}; аудио: {value2}"
DOWNLOAD_DOWNLOAD_DESCRIPTION = "Проверить загрузку без Telegram"
DOWNLOAD_DOWNLOAD_STOPPED = "Загрузка остановлена."
MAIN_WEBHOOK_CONFLICT = "У бота настроен webhook. Отключи его перед запуском polling."
MAIN_CHECK_DESCRIPTION = "Проверить настройки без подключения к Telegram"
MAIN_NO_TOKEN_DESCRIPTION = "При --check не требовать токен"
SETUP_TELEGRAM_SETUP_COMPLETE = "Настройки @{username} применены. Токен не выводится."
ARCHIVE_ANALYTICS_PERIOD_DAYS_RANGE = "Период должен быть от 1 до 3660 дней."
ARCHIVE_ANALYTICS_INVALID_PERIOD = "Некорректный период статистики."
ARCHIVE_AUTH_OPEN_FROM_TELEGRAM = "Открой архив из Telegram."
ARCHIVE_AUTH_INVALID_TELEGRAM_SESSION = "Сессия Telegram недействительна. Закрой и заново открой приложение."
ARCHIVE_AUTH_PIN_LENGTH = "PIN должен содержать от 6 до 12 цифр."
ARCHIVE_CONFIG_HTTPS_ORIGIN_REQUIRED = "ARCHIVE_PUBLIC_URL: нужен HTTPS-адрес без пути и учётных данных."
ARCHIVE_CONFIG_NUMERIC_CONFIG_REQUIRED = "Проверь числовые настройки ARCHIVE_* и OPERATOR_IDS."
ARCHIVE_CONFIG_INVALID_CONFIG = "Недопустимые настройки порта или объёма архива."
ARCHIVE_EXPORTS_UNKNOWN_FORMAT = "Неизвестный формат экспорта."
ARCHIVE_REPOSITORY_UNKNOWN_SETTING = "Неизвестная настройка."
ARCHIVE_REPOSITORY_BOOLEAN_SETTING_REQUIRED = "Настройка должна быть переключателем."
ARCHIVE_REPOSITORY_INVALID_LIST = "Список должен содержать до 50 непустых значений длиной до 80 символов."
ARCHIVE_REPOSITORY_UNKNOWN_MEDIA_TYPE = "Неизвестный тип медиа."
ARCHIVE_REPOSITORY_UNKNOWN_LANGUAGE = "Неизвестный язык."
ARCHIVE_REPOSITORY_INVALID_RETENTION = "Выбери срок хранения из списка."
ARCHIVE_REPOSITORY_UNKNOWN_READ_MODE = "Неизвестный режим прочтения."
ARCHIVE_REPOSITORY_SETTING_RANGE = "Значение настройки вне допустимого диапазона."
ARCHIVE_REPOSITORY_QUIET_HOURS_PAIR = "Укажи начало и конец тихих часов."
ARCHIVE_REPOSITORY_INVALID_CHAT_SETTINGS = "Некорректные настройки чата."
ARCHIVE_REPOSITORY_UNKNOWN_MESSAGE_FILTER = "Неизвестный фильтр."
ARCHIVE_REPOSITORY_UNKNOWN_EVENT_FILTER = "Неизвестный фильтр событий."
ARCHIVE_SERVICE_MEDIA_PREVIEW_TOO_LARGE = "Файл слишком большой для просмотра."
ARCHIVE_SERVICE_OPEN_ARCHIVE = "Открыть архив"
ARCHIVE_SERVICE_MESSAGE_EDITED = "✏️ Сообщение изменено"
ARCHIVE_SERVICE_MESSAGE_DELETED = "Сообщение удалено"
ARCHIVE_SERVICE_UNKNOWN_DELETION = "Удалено несохранённое сообщение"
ARCHIVE_SERVICE_KEYWORD_MATCH = "Найдено ключевое слово"
ARCHIVE_SERVICE_DELETED_COUNT = "Удалено сообщений: {value1}"
ARCHIVE_SERVICE_OPEN_CHAT = "Открыть переписку"
ARCHIVE_SERVICE_FAVORITE = "В избранное"
ARCHIVE_SERVICE_MUTE_CHAT = "Тишина в чате"
ARCHIVE_SERVICE_VAULT_NOT_PRIVATE = "В группе-хранилище есть другие участники. Копирование остановлено."
ARCHIVE_SERVICE_COPY_DELETED = "Удалено"
ARCHIVE_SERVICE_COPY_EDITED = "Изменено"
ARCHIVE_SERVICE_COPY_SAVED = "Сохранено"
ARCHIVE_SERVICE_REPLY_NOT_ALLOWED = "Telegram не разрешает ответ: проверь подключение и окно 24 часа."
ARCHIVE_SERVICE_VAULT_REQUIREMENTS = (
    "Нужна личная закрытая группа с темами: только ты и бот, оба с правами управления темами."
)
ARCHIVE_SERVICE_SELECT_VAULT = "Выбрать группу-хранилище"
ARCHIVE_SERVICE_VAULT_INSTRUCTIONS = "Создай личную закрытую группу с темами, добавь бота администратором с управлением темами. В группе должны быть только ты и бот. Затем выбери её кнопкой ниже. Копии в Telegram хранятся отдельно от базы и удаляются через саму группу."
ARCHIVE_WEB_INVALID_QUERY = "Некорректный параметр запроса."
ARCHIVE_WEB_JSON_OBJECT_REQUIRED = "Ожидается JSON-объект."
ARCHIVE_WEB_ARCHIVE_LOCKED = "Архив заблокирован."
ARCHIVE_WEB_OBJECT_NOT_FOUND = "Объект не найден."
ARCHIVE_WEB_REOPEN_TELEGRAM = "Открой архив заново из Telegram."
ARCHIVE_WEB_FORBIDDEN = "Доступ запрещён."
ARCHIVE_WEB_TOO_MANY_ATTEMPTS = "Слишком много попыток. Попробуй позже."
ARCHIVE_WEB_REQUEST_FAILED = "Запрос не выполнен."
ARCHIVE_WEB_INTERNAL_ERROR = "Внутренняя ошибка. Попробуй позже."
ARCHIVE_WEB_INVALID_DEVICE_KEY = "Некорректный ключ устройства."
ARCHIVE_WEB_PIN_REQUIRED = "Сначала установи PIN."
ARCHIVE_WEB_INVALID_DEVICE_ID = "Некорректный идентификатор устройства."
ARCHIVE_WEB_BOOLEAN_REQUIRED = "Ожидается переключатель."
ARCHIVE_WEB_DELETE_CONFIRMATION = "УДАЛИТЬ"
ARCHIVE_WEB_DELETE_CONFIRMATION_REQUIRED = "Для удаления введи УДАЛИТЬ."
ARCHIVE_WEB_EXCLUDE_REQUIRES_CONFIRMATION = "Используй действие «Исключить и удалить историю» с подтверждением."
ARCHIVE_WEB_REMOTE_MEDIA = "Файл можно запросить у бота, если Telegram предоставляет к нему доступ."
ARCHIVE_WEB_PROTECTED_MEDIA = "Защищённое медиа нельзя пересылать."
ARCHIVE_WEB_EPHEMERAL_COPY_MISSING = "Для отправки исчезающего вложения нужна сохранённая копия файла."
ARCHIVE_WEB_SEND_RETRY_CHECK_CHAT = "Проверь личный чат с ботом и подтверди повторную отправку."
ARCHIVE_WEB_SEND_RETRY_STALE = "Статус отправки изменился. Открой вложение снова и проверь состояние."
ARCHIVE_WEB_ARCHIVE_CONSENT_REQUIRED = "Подтверди сохранение разрешённых переписок."
ARCHIVE_WEB_EXPORT_FORMAT_REQUIRED = "Выбери формат экспорта."
ARCHIVE_WEB_REPLY_WINDOW_CLOSED = "Нет права ответа или прошло 24 часа после входящего сообщения."
ARCHIVE_WEB_SINGLE_ATTACHMENT = "За один ответ можно приложить один файл."
ARCHIVE_WEB_FILE_TOO_LARGE = "Файл слишком большой."
ARCHIVE_WEB_REPLY_TOO_LONG = "Ответ слишком длинный."
ARCHIVE_WEB_REPLY_LENGTH_LIMIT = "Сократи текст ответа: до 4096 символов, с файлом — до 1024."
ARCHIVE_WEB_REPLY_REQUIRED = "Напиши ответ или приложи файл."
ARCHIVE_WEB_VAULT_ID_REQUIRED = "Укажи ID личной группы-архива."
CORE_ERRORS_CACHE_MISSING = "Сохранённый файл недоступен. Скачай его заново."
CORE_ERRORS_QUEUE_FULL = "Бот занят. Отправь ссылку чуть позже."
HANDLERS_ARCHIVE_PIN_REQUIRED = "Архив защищён PIN-кодом. Управляй им из приложения после разблокировки."
HANDLERS_ARCHIVE_ARCHIVE_ENABLED = "Архив включён для разрешённых переписок Telegram Business. Сохраняются новые сообщения, которые бот получит с этого момента."
HANDLERS_ARCHIVE_ARCHIVE_RESUMED = "Сохранение возобновлено."
HANDLERS_ARCHIVE_ARCHIVE_PAUSED = "Архив на паузе. Новые сообщения не сохраняются."
HANDLERS_ARCHIVE_NOTIFICATIONS_ENABLED = "Уведомления включены."
HANDLERS_ARCHIVE_NOTIFICATIONS_DISABLED = "Уведомления выключены. Сохранение архива продолжается."
HANDLERS_ARCHIVE_STATS_SUMMARY = "Твой архив · последние 30 дней\n\nПереписок: {chats}\nСообщений: {messages}\nУдалено: {deleted}\nИзменено: {edited}\nИзбранное: {favorites}"
HANDLERS_ARCHIVE_STATS_BUTTON = "Статистика"
HANDLERS_ARCHIVE_EXPORT_FORMATS = "Форматы: /export json, /export csv, /export md, /export html"
HANDLERS_ARCHIVE_EXPORT_QUEUED = "Готовлю экспорт. Файлы придут в этот чат."
HANDLERS_ARCHIVE_DELETE_INSTRUCTIONS = "В настройках приложения можно очистить историю с сохранением статистики, сбросить статистику или удалить все данные. Бот попробует удалить известные копии из группы-хранилища. Остатки, отправленные экспорты и резервные копии удаляются вручную."
HANDLERS_ARCHIVE_SETTINGS_BUTTON = "Настройки архива"
HANDLERS_ARCHIVE_ARCHIVE_INTRO = "Архив удалений и правок. Уведомления приходят при удалении, изменении сообщения или совпадении ключевого слова. Открой архив, чтобы увидеть содержимое и историю версий. Сохранение включается в настройках приложения."
HANDLERS_ARCHIVE_ARCHIVE_NO_WEB = (
    "Приложение архива недоступно. В этом чате доступны /archive_on, /pause, /mute, /stats и /export."
)
HANDLERS_ARCHIVE_CONSENT_PROMPT = (
    "Включить архив? ThreadDock будет хранить на сервере новые сообщения и вложения из личных переписок, "
    "которые ты разрешил боту в Telegram Business. История до подключения недоступна. "
    "Сохранение можно приостановить через /pause. Авторы могут запретить сохранение своих сообщений через /optout."
)
HANDLERS_ARCHIVE_CONSENT_ENABLE = "Включить архив"
HANDLERS_ARCHIVE_CONSENT_CANCEL = "Отмена"
HANDLERS_ARCHIVE_CONSENT_CANCELLED = "Подтверждение отменено."
HANDLERS_ARCHIVE_CONSENT_EXPIRED = "Подтверждение устарело. Отправь /archive_on ещё раз."

HANDLERS_ARCHIVE_VAULT_REQUEST_REQUIRED = "Сначала запроси выбор группы в настройках приложения."
HANDLERS_ARCHIVE_VAULT_BOUND = (
    "Группа-хранилище подключена. У каждой переписки своя тема. Бот перенесёт доступные вложения."
)
HANDLERS_ARCHIVE_PRIVATE_ARCHIVE_REQUIRED = "Открой собственный архив в личном чате бота."
HANDLERS_ARCHIVE_INVALID_BUTTON = "Кнопка недействительна."
HANDLERS_ARCHIVE_UNLOCK_REQUIRED = "Выполни действие в приложении после разблокировки."
HANDLERS_ARCHIVE_FAVORITE_REMOVED = "Убрано из избранного."
HANDLERS_ARCHIVE_FAVORITE_ADDED = "Добавлено в избранное."
HANDLERS_ARCHIVE_CHAT_UNMUTED = "Уведомления этой переписки включены."
HANDLERS_ARCHIVE_CHAT_MUTED = "Уведомления этой переписки выключены."
HANDLERS_ARCHIVE_RECORD_MISSING = "Запись больше не доступна в твоём архиве."
HANDLERS_CALLBACKS_INVALID_BUTTON = "Некорректная кнопка."
HANDLERS_CALLBACKS_JOB_EXPIRED = "Запрос устарел. Пришли ссылку ещё раз."
HANDLERS_CALLBACKS_SENDER_ONLY = "Эта кнопка доступна отправителю ссылки."
HANDLERS_CALLBACKS_DELIVERY_UNAVAILABLE = "Отправка сейчас недоступна."
HANDLERS_CALLBACKS_QUEUED = "Загрузка запрошена."
HANDLERS_COMMANDS_HELP = "Личный чат: отправь ссылку на публикацию. /settings — формат фото и слайдшоу, /status — состояние загрузок.\n\nГруппы: администратор включает обработку через /enable и отключает через /disable. /photos и /slideshow меняют формат.\n\nTelegram Business: бот обрабатывает ссылки, пока Telegram разрешает ему отвечать. Если бот подключён у обоих участников, ответ придёт один раз.\n\nInline: введи @имя_бота и ссылку, чтобы отправить видео из другого чата.\n\nАрхив: /archive — открыть, /archive_on — включить, /pause — приостановить или возобновить, /mute — уведомления, /stats — статистика, /export — выгрузка, /delete_me — параметры удаления. /optout запрещает сохранять твои сообщения во всех архивах бота, /optin снова разрешает.\n\nИсточники: TikTok, Instagram, YouTube, VK, X, Reddit, Pinterest и Vimeo. Фото и звук зависят от публикации. Закрытые и недоступные публикации могут не загрузиться."
HANDLERS_COMMANDS_GROUP_ONLY = "Эта команда используется администратором в группе."
HANDLERS_COMMANDS_GROUP_ADMIN_ONLY = "Изменить эту настройку может администратор группы."
HANDLERS_COMMANDS_GROUP_ENABLED = "Автоматическая обработка ссылок включена."
HANDLERS_COMMANDS_GROUP_DISABLED = "Автоматическая обработка ссылок выключена."
HANDLERS_COMMANDS_STATUS_PENDING = "В очереди"
HANDLERS_COMMANDS_STATUS_RUNNING = "Обрабатываются"
HANDLERS_COMMANDS_STATUS_SENDING = "Отправляются"
HANDLERS_COMMANDS_STATUS_DONE = "Готовы"
HANDLERS_COMMANDS_STATUS_FAILED = "С ошибкой"
HANDLERS_COMMANDS_STATUS_UNCERTAIN = "Отправка не подтверждена"
HANDLERS_COMMANDS_NO_JOBS = "Загрузок нет. Пришли ссылку на публикацию."
HANDLERS_LINKS_LINKS_ACCEPTED = "Принято ссылок: {count}. Пришлю результат сюда."
HANDLERS_START_WELCOME = "ThreadDock\n\nПришли ссылку на видео или фотопубликацию — я отправлю результат сюда.\n\n/settings — настройки · /archive — архив\n/status — загрузки · /help — помощь"
SERVICES_APPLICATION_RESTARTING = "Бот перезапускается. Отправь ссылку немного позже."
SERVICES_DELIVERY_FILE_TOO_LARGE = "Файл превышает допустимый размер Telegram."
SERVICES_DELIVERY_ORIGINAL_PHOTOS = "Фото"
SERVICES_DELIVERY_AUDIO = "Аудио"
SERVICES_DELIVERY_SOURCE = "Источник"
SERVICES_DELIVERY_NO_AUDIO = "\nУ источника нет доступной аудиодорожки."
SERVICES_DELIVERY_PERMISSION_REVOKED = "Автоматическая обработка в этом чате отключена или разрешение отозвано."
SERVICES_DELIVERY_REQUESTED_MEDIA_MISSING = "В этой публикации нет запрошенных фотографий или аудио."
SERVICES_DELIVERY_SEND_PERMISSION_REVOKED = "Разрешение на отправку отозвано."
SERVICES_HTTP_UNSAFE_MEDIA_URL = "Источник вернул небезопасный адрес файла."
SERVICES_HTTP_SOURCE_DENIED = "Источник не разрешил получить публикацию."
SERVICES_HTTP_SOURCE_TOO_LARGE = "Файл источника слишком большой."
SERVICES_HTTP_EMPTY_FILE = "Источник вернул пустой файл."
SERVICES_HTTP_TOO_MANY_REDIRECTS = "Слишком много перенаправлений у ссылки."
SERVICES_HTTP_SOURCE_UNAVAILABLE = "Источник временно недоступен. Попробуй позже."
SERVICES_JOBS_CHAT_DISABLED = "Обработка в этом чате отключена."
SERVICES_JOBS_SEND_UNCERTAIN = "Отправка не подтверждена. Проверь чат, прежде чем отправить ссылку ещё раз."
SERVICES_JOBS_FILE_REJECTED = "Не удалось отправить файл."
SERVICES_JOBS_INTERNAL_ERROR = "Не удалось обработать публикацию. Попробуй позже."
SERVICES_JOBS_RETRY = "Повторить"
SERVICES_DELIVERY_ALBUM_ACTIONS = "Скачать отдельно"
SERVICES_LINKS_INVALID_CHARACTERS = "В ссылке есть недопустимые символы."
SERVICES_LINKS_INVALID_URL = "Некорректная ссылка."
SERVICES_LINKS_INVALID_HOST = "Некорректный адрес сайта."
SERVICES_LINKS_WEB_URL_REQUIRED = "Разрешены только веб-ссылки."
SERVICES_LINKS_CREDENTIALS_OR_PORT = "Ссылки с паролями или нестандартными портами запрещены."
SERVICES_LINKS_UNSUPPORTED_SITE = "Ссылки с этого сайта не поддерживаются."
SERVICES_LINKS_PUBLICATION_REQUIRED = "Пришли ссылку на публикацию, а не на главную страницу."
SERVICES_LINKS_PLAYLIST_UNSUPPORTED = "Пришли ссылку на отдельную публикацию."
SERVICES_LINKS_INVALID_YOUTUBE_SHORT_URL = "Некорректная короткая ссылка YouTube."
SERVICES_MEDIA_PROBE_FAILED = "Не удалось проверить медиафайл."
SERVICES_MEDIA_INVALID_FILE = "Источник вернул повреждённый или неподдерживаемый файл."
SERVICES_MEDIA_PREPARATION_FAILED = "Не удалось подготовить медиа для Telegram."
SERVICES_MEDIA_NO_VIDEO_OR_DURATION = "Нет видеопотока или превышена допустимая длительность."
SERVICES_MEDIA_VIDEO_TOO_LONG = "Видео слишком длинное для ограничения размера Telegram."
SERVICES_MEDIA_COMPATIBLE_VIDEO_FAILED = "Не удалось получить совместимое видео в пределах размера Telegram."
SERVICES_MEDIA_AUDIO_TOO_LARGE = "Аудиодорожка превышает размер, допустимый Telegram."
SERVICES_MEDIA_INVALID_SLIDESHOW_DURATION = "Недопустимая длительность фотопубликации."
SERVICES_NETWORK_INVALID_IP = "Некорректный IP-адрес."
SERVICES_NETWORK_PRIVATE_ADDRESS = "Доступ к внутренним адресам запрещён."
SERVICES_NETWORK_TRANSITION_IPV6 = "Переходные IPv6-адреса запрещены."
SERVICES_NETWORK_HTTPS_REQUIRED = "Разрешён только HTTPS на порту 443."
SERVICES_NETWORK_DNS_FAILED = "Не удалось определить публичный адрес сайта."
SERVICES_NETWORK_PROXY_NOT_STARTED = "Прокси ещё не запущен."
SERVICES_NETWORK_CONNECTION_FAILED = "Не удалось подключиться к сайту."
SERVICES_NETWORK_HTTPS_TUNNEL_REQUIRED = "Разрешены только HTTPS-туннели."
SERVICES_NETWORK_UNKNOWN_PROXY_CLIENT = "Неизвестный клиент прокси."
SERVICES_NETWORK_INVALID_TUNNEL = "Некорректный адрес туннеля."
SERVICES_PIPELINE_INSUFFICIENT_DISK = "На сервере временно недостаточно свободного места."
SERVICES_PIPELINE_TIMEOUT = "Истекло время обработки публикации."
SERVICES_PIPELINE_SAVE_FAILED = "Не удалось сохранить медиа на сервере."
SERVICES_PROCESSES_RESPONSE_TOO_LARGE = "Сервис вернул слишком большой ответ."
SERVICES_PROCESSES_DOWNLOAD_TOO_LARGE = "Публикация превышает допустимый размер."
SERVICES_PROCESSES_TIMEOUT = "Истекло время обработки публикации."
SERVICES_RUNTIME_INVALID_TOKEN = "BOT_TOKEN имеет неверный формат. Проверь значение в .env."
SERVICES_RUNTIME_EXECUTABLE_MISSING = "Не найден {name}. Установи его или укажи путь в .env."
SERVICES_RUNTIME_EXECUTABLE_START_FAILED = "Не удалось запустить {name}."
SERVICES_RUNTIME_EXECUTABLE_CHECK_FAILED = "Проверка {name} завершилась с ошибкой."
SERVICES_RUNTIME_COOKIE_FILE_MISSING = "COOKIES_FILE не указывает на существующий файл."
SERVICES_RUNTIME_CHECK_FAILED = "Не удалось проверить настройки запуска."
SERVICES_RUNTIME_CHECK_PASSED = "Настройки и зависимости проверены: yt-dlp, FFmpeg, ffprobe, Deno."
SERVICES_TELEGRAM_SETUP_COMMAND_START = "Начать"
SERVICES_TELEGRAM_SETUP_COMMAND_ARCHIVE = "Открыть архив"
SERVICES_TELEGRAM_SETUP_COMMAND_STATUS = "Проверить загрузки"
SERVICES_TELEGRAM_SETUP_COMMAND_STATS = "Статистика архива"
SERVICES_TELEGRAM_SETUP_COMMAND_EXPORT = "Экспорт архива"
SERVICES_TELEGRAM_SETUP_COMMAND_PAUSE = "Пауза или возобновление архива"
SERVICES_TELEGRAM_SETUP_COMMAND_MUTE = "Переключить уведомления"
SERVICES_TELEGRAM_SETUP_COMMAND_DELETE = "Управление удалением данных"
SERVICES_TELEGRAM_SETUP_COMMAND_HELP = "Помощь"
SERVICES_TELEGRAM_SETUP_COMMAND_ENABLE = "Включить обработку ссылок"
SERVICES_TELEGRAM_SETUP_COMMAND_DISABLE = "Выключить обработку ссылок"
SERVICES_TELEGRAM_SETUP_COMMAND_MY_TASKS = "Мои загрузки"
SERVICES_TELEGRAM_SETUP_DESCRIPTION = "ThreadDock загружает доступные видео и фотопубликации по ссылкам. Архив Telegram Business сохраняет новые сообщения из разрешённых личных переписок после включения. В архиве доступны правки, удаления, вложения, поиск и экспорт."
SERVICES_TELEGRAM_SETUP_SHORT_DESCRIPTION = "Видео и фото по ссылкам. Архив разрешённых переписок Telegram Business."
SERVICES_TELEGRAM_SETUP_MENU_ARCHIVE = "Архив"
SERVICES_TIKTOK_INVALID_PHOTO_DATA = "Источник вернул некорректные данные фотографий."
SERVICES_TIKTOK_INCOMPLETE_PHOTO_DATA = "Источник вернул неполные данные фотопубликации."
SERVICES_TIKTOK_MEDIA_URL_MISSING = "Источник не предоставил адрес медиа."
SERVICES_TIKTOK_TOO_MANY_PHOTOS = "В публикации слишком много фотографий для одной обработки."
SERVICES_TIKTOK_INVALID_IMAGE = "Источник вернул неподдерживаемое изображение."
SERVICES_TIKTOK_PHOTO_POST_TOO_LARGE = "Фотопубликация превышает допустимый размер."
SERVICES_TIKTOK_MUSIC_UNAVAILABLE = "Не удалось получить музыку фотопубликации."
SERVICES_TIKTOK_PHOTO_METADATA_UNAVAILABLE = (
    "Не удалось прочитать данные фотопубликации TikTok. Возможно, сайт изменил формат страницы или ограничил доступ."
)
SERVICES_YTDLP_RESTRICTED = "Публикация закрыта или имеет ограничения."
SERVICES_YTDLP_UNAVAILABLE = "Публикация удалена или недоступна."
SERVICES_YTDLP_SOURCE_UNAVAILABLE = "Источник временно недоступен."
SERVICES_YTDLP_DOWNLOAD_FAILED = "Не удалось скачать публикацию."
SERVICES_YTDLP_NO_VIDEO = "В публикации нет доступного видео. Фото поддерживаются в TikTok Photo Mode."
SERVICES_YTDLP_DOWNLOAD_TOO_LARGE = "Видео превышает допустимый размер загрузки."
STORAGE_LOCK_INSTANCE_RUNNING = "Другой экземпляр бота уже использует эту папку данных."
COMMON_PRESENT = "есть"
COMMON_ABSENT = "нет"

HANDLERS_CALLBACKS_ALREADY_REQUESTED = "Файл уже запрошен."
HANDLERS_CALLBACKS_ACTION_UNAVAILABLE = "Дождись завершения загрузки."
ARCHIVE_REASON_MATCHES = "Совпало: {words}."
ARCHIVE_AUTHOR_OPTOUT = "Сохранение твоих сообщений отключено для всех владельцев. Записи и локальные файлы удалены. Бот попробует удалить известные ему копии в группах-хранилищах. Остатки в Telegram, скачанные экспорты и резервные копии удаляют их владельцы. /optin — снова разрешить сохранение новых сообщений."
ARCHIVE_AUTHOR_OPTIN = "Сохранение твоих новых сообщений снова разрешено. Удалённая история не восстанавливается."
ARCHIVE_AUTHOR_OPTOUT_COMMAND = "Запретить архивировать мои сообщения"
ARCHIVE_AUTHOR_OPTIN_COMMAND = "Разрешить архивировать мои сообщения"
ARCHIVE_CONFIG_DOMAIN_MISMATCH = "ARCHIVE_DOMAIN должен совпадать с доменом ARCHIVE_PUBLIC_URL."
ARCHIVE_CONFIG_DOMAIN_REQUIRED = "Для публикации архива укажи ARCHIVE_DOMAIN."
SERVICES_YTDLP_BLOCKED = "Пост недоступен."
SERVICES_YTDLP_FORMAT_UNAVAILABLE = "Сайт не предоставил подходящий видеоформат."
ARCHIVE_SERVICE_EPHEMERAL = "Исчезающее вложение"
ARCHIVE_SERVICE_EPHEMERAL_UNAVAILABLE = "Исчезающее вложение недоступно"
ARCHIVE_SERVICE_PROTECTED_ATTACHMENT = "Защищённое вложение"
ARCHIVE_SERVICE_PREVIOUS_MISSING = "Исходная версия недоступна"
ARCHIVE_SERVICE_EDIT_COMPARISON = (
    "\n\n<b>Было</b>\n<blockquote>{before}</blockquote>\n\n<b>Стало</b>\n<blockquote>{after}</blockquote>"
)
ARCHIVE_SERVICE_EXPORT_INVALIDATED = "Данные архива удалены во время подготовки экспорта."
ARCHIVE_SERVICE_EXPORT_INCOMPLETE = "Telegram прервал отправку архива. Доставлены только первые части."

HANDLERS_CALLBACKS_ALREADY_QUEUED = "Файл уже запрошен. Он придёт один раз."

HANDLERS_CALLBACKS_ALREADY_RUNNING = "Файл уже загружается или отправляется."

HANDLERS_CALLBACKS_ALREADY_DONE = "Этот файл уже отправлен в переписку."

DOWNLOAD_TRY_LATER = "Не удалось скачать публикацию. Попробуй позже."
DOWNLOAD_TIME_LIMIT = "Не успел скачать. Попробуй ещё раз."
DOWNLOAD_LIVE_UNSUPPORTED = "Прямые эфиры скачать не получится. Пришли ссылку на обычное видео."
DOWNLOAD_COMMENT_CAPTION = "💬 {text}"
DOWNLOAD_NO_PHOTOS = "В этой публикации нет фотографий."
DOWNLOAD_NO_AUDIO = "В этом видео нет звука."
DOWNLOAD_UNAVAILABLE = "Публикация недоступна."
DOWNLOAD_FAILED = "Не получилось скачать видео."
DOWNLOAD_TOO_LARGE = "Видео слишком большое."
GROUP_MODE_PHOTOS = "Фото будут приходить альбомом."
GROUP_MODE_SLIDESHOW = "Фото с музыкой будут приходить слайдшоу."
GROUP_MODE_COMMAND_PHOTOS = "Фотоальбомы в этой группе"
GROUP_MODE_COMMAND_SLIDESHOW = "Слайдшоу с музыкой в этой группе"

ARCHIVE_SERVICE_NOTIFICATION_HEADER = "<b>{title}</b>\n{chat}"

ARCHIVE_SERVICE_EMPTY_PREVIEW = "Без текста или подписи"

HANDLERS_ARCHIVE_OVERVIEW = "Архив\n\nСохранение: {state}\nTelegram Business: {connection}\n\nВыбери переписки в настройках Telegram Business → Чат-боты. Затем включи архив в приложении или через /archive_on. Сообщения до подключения недоступны.\n\n/pause — пауза · /mute — уведомления · /export — выгрузка"

HANDLERS_ARCHIVE_STATE_ENABLED = "включено"

HANDLERS_ARCHIVE_STATE_DISABLED = "выключено — отправь /archive_on"

HANDLERS_ARCHIVE_STATE_PAUSED = "на паузе — отправь /pause"

HANDLERS_ARCHIVE_CONNECTED = "подключён"

HANDLERS_ARCHIVE_NOT_CONNECTED = "подключение пока не найдено"

SERVICES_TELEGRAM_SETUP_COMMAND_ARCHIVE_ON = "Включить сохранение переписок"

PREF_COMMAND = "Настройки загрузчика"
PREF_ALLOW_COMMAND = "Разрешить ссылки участника (ответом)"
PREF_DENY_COMMAND = "Убрать участника из списка (ответом)"
PREF_PERSONAL = "Настройки загрузчика\n\nДействуют в чате с ботом и твоих Business-переписках.\n1. Фото: слайдшоу или альбом.\n2. Сколько показывать обычное фото.\n3. Сколько показывать живое фото. Если есть живое фото, остальные фото показываются столько же, но не меньше 2 секунд.\n\nСсылки с обеих сторон принимаются автоматически. Если ThreadDock подключён у вас обоих, ответ придёт один раз."
PREF_GROUP = "Настройки загрузчика этой группы\n\n1. Фото: слайдшоу или альбом.\n2. Сколько показывать обычное фото.\n3. Сколько показывать живое фото. Если есть живое фото, остальные фото показываются столько же, но не меньше 2 секунд.\n4. Чьи ссылки принимать. Для списка участников используй /allow или /deny ответом на сообщение человека. Настройки меняют администраторы."
PREF_SLIDESHOW = "Слайдшоу"
PREF_PHOTOS = "Фото"
PREF_SECONDS = "{n} с / фото"
PREF_FULL = "Live целиком"
PREF_LIMIT = "Live до {n} с"
PREF_SELF = "Только мои"
PREF_AUTOMATIC = "Ссылки с обеих сторон принимаются автоматически."
PREF_ALL = "Все участники"
PREF_ADMINS = "Администраторы"
PREF_SELECTED = "Из списка"
PREF_FORBIDDEN = "Личные настройки доступны в чате с ботом, настройки группы — её администраторам."
PREF_REPLY_REQUIRED = "Отправь эту команду ответом на сообщение участника. Затем выбери «Из списка» в /settings."
PREF_ALLOWED = "Участник добавлен в список. Фильтр «Из списка» включается в /settings."
PREF_DENIED = "Участник убран из списка."
PREF_SAVED = "Сохранено. Новые ссылки будут обработаны с этими настройками."

INLINE_SEND_VIDEO = "Отправить видео"
INLINE_HELP_BUTTON = "Как отправить видео"
INLINE_HELP = (
    "Выбери чат, добавь одну ссылку на видео после имени бота и выбери результат. "
    "Если появится кнопка «{open_bot}», нажми её и дождись видео в личном чате с ботом. "
    "Затем нажми «{return_to_chat}»."
)
INLINE_HELP_TRY = "Выбрать чат"
INLINE_OPEN_BOT = "Загрузить видео в боте"
INLINE_LOADING = "Готовлю видео…"
INLINE_STATUS = "Статус загрузки"
INLINE_VIDEO_UNAVAILABLE = "Не удалось подготовить видео. Попробуй отправить ссылку ещё раз."
INLINE_EXPIRED = "Запрос устарел. Вызови бота через @ ещё раз."
INLINE_QUEUED = "Готовлю видео. После отправки вернись к inline-запросу."
INLINE_RETURN = "Отправить в другой чат"
GUEST_VIDEO_LINK_REQUIRED = "Пришли одну ссылку на видео с поддерживаемого сайта."
GUEST_VIDEO_UNAVAILABLE = "Не удалось подготовить видео. Попробуй другую ссылку на видео."


ARCHIVE_EXPORTS_TITLE = "Архив ThreadDock"
ARCHIVE_EXPORTS_DELETED = "Удалено"
HANDLERS_ARCHIVE_DELETE_NO_WEB = "Для удаления архива нужно приложение ThreadDock. Сейчас оно недоступно."

ARCHIVE_API_ERRORS_EN = {
    "401": "Reopen the archive from Telegram.",
    "403": "This action is unavailable.",
    "404": "The record or attachment is unavailable.",
    "429": "Too many attempts. Try again later.",
    "authentication": "Reopen the archive from Telegram.",
    "locked": "The archive is locked.",
    "not_found": "The record or attachment is unavailable.",
    "internal": "Could not complete the request.",
    "invalid_request": "Check the details and try again.",
    "invalid_details": "Check the details and try again.",
    "invalid_query": "Check the filters and try again.",
    "invalid_body": "Check the details and try again.",
    "pin_incorrect": "Incorrect PIN.",
    "pin_length": "Use a PIN with 6–12 digits.",
    "biometric_invalid": "Biometric verification failed.",
    "confirmation_required": "Confirm the action and try again.",
    "consent_required": "Confirm that ThreadDock can archive permitted conversations.",
    "export_format": "Choose a supported export format.",
    "retry_confirmation": "Check your private chat with the bot first.",
    "retry_stale": "The delivery status changed. Refresh and check your private chat.",
    "protected_media": "Telegram does not allow access to this attachment.",
    "remote_media": "This attachment can be sent to Telegram.",
    "ephemeral_copy_missing": "A saved copy is required to send this attachment.",
    "vault_not_private": "The storage group must contain only you and the bot.",
    "vault_requirements": "Use a private group with topics for you and the bot.",
}


TELEGRAM_EN = {
    "ARCHIVE_EXPORTS_TITLE": "ThreadDock archive",
    "ARCHIVE_EXPORTS_DELETED": "Deleted",
    "HANDLERS_ARCHIVE_DELETE_NO_WEB": "Open the ThreadDock app to delete your archive. The app is currently unavailable.",
    "ARCHIVE_AUTHOR_OPTIN": "You’ve allowed new messages to be archived again. Earlier deletions stay in effect.",
    "ARCHIVE_AUTHOR_OPTOUT": "Your messages are excluded from all archives. Saved records and local files were removed. The bot will try to remove known copies from storage groups. Their owners must remove remaining Telegram copies, downloaded exports and backups. Use /optin to allow archiving new messages again.",
    "ARCHIVE_REASON_MATCHES": "Matched: {words}.",
    "ARCHIVE_SERVICE_COPY_DELETED": "Deleted",
    "ARCHIVE_SERVICE_COPY_EDITED": "Edited",
    "ARCHIVE_SERVICE_COPY_SAVED": "Saved",
    "ARCHIVE_SERVICE_DELETED_COUNT": "Messages deleted: {value1}",
    "ARCHIVE_SERVICE_EDIT_COMPARISON": "\n\n<b>Before</b>\n<blockquote>{before}</blockquote>\n\n<b>After</b>\n<blockquote>{after}</blockquote>",
    "ARCHIVE_SERVICE_EMPTY_PREVIEW": "No text or caption",
    "ARCHIVE_SERVICE_EPHEMERAL": "Disappearing attachment",
    "ARCHIVE_SERVICE_EPHEMERAL_UNAVAILABLE": "Disappearing attachment unavailable",
    "ARCHIVE_SERVICE_EXPORT_INCOMPLETE": "Telegram stopped the delivery after sending some of the archive.",
    "ARCHIVE_SERVICE_EXPORT_INVALIDATED": "Archive contents were removed during export.",
    "ARCHIVE_SERVICE_KEYWORD_MATCH": "Keyword match",
    "ARCHIVE_SERVICE_MEDIA_PREVIEW_TOO_LARGE": "This attachment is too large to preview.",
    "ARCHIVE_SERVICE_MESSAGE_DELETED": "Message deleted",
    "ARCHIVE_SERVICE_MESSAGE_EDITED": "Message edited",
    "ARCHIVE_SERVICE_NOTIFICATION_HEADER": "<b>{title}</b>\n{chat}",
    "ARCHIVE_SERVICE_OPEN_ARCHIVE": "Open archive",
    "ARCHIVE_SERVICE_PREVIOUS_MISSING": "Original version unavailable",
    "ARCHIVE_SERVICE_PROTECTED_ATTACHMENT": "Protected attachment",
    "ARCHIVE_SERVICE_SELECT_VAULT": "Choose a storage group",
    "ARCHIVE_SERVICE_UNKNOWN_DELETION": "Unsaved message deleted",
    "ARCHIVE_SERVICE_VAULT_INSTRUCTIONS": "Create a private group with topics for you and the bot. Give the bot permission to manage topics, then choose the group below. Remove Telegram copies from the group itself.",
    "ARCHIVE_SERVICE_VAULT_NOT_PRIVATE": "Other people are in the storage group. Copying has stopped.",
    "ARCHIVE_SERVICE_VAULT_REQUIREMENTS": "Use a private group with topics. Only you and the bot can be members, and both need permission to manage topics.",
    "ARCHIVE_WEB_EPHEMERAL_COPY_MISSING": "A saved copy is required to send this attachment.",
    "ARCHIVE_WEB_PROTECTED_MEDIA": "Telegram does not allow access to this attachment.",
    "ARCHIVE_WEB_REMOTE_MEDIA": "This attachment is available through Telegram.",
    "CORE_ERRORS_CACHE_MISSING": "The saved file has expired. Download it again.",
    "CORE_ERRORS_QUEUE_FULL": "The bot is busy. Try again shortly.",
    "DOWNLOAD_FAILED": "Could not download the video.",
    "DOWNLOAD_LIVE_UNSUPPORTED": "Send a link to a recorded video. Live streams are unsupported.",
    "DOWNLOAD_NO_AUDIO": "No audio is available for this video.",
    "DOWNLOAD_NO_PHOTOS": "There are no photos in this post.",
    "DOWNLOAD_TIME_LIMIT": "The download timed out. Try again.",
    "DOWNLOAD_TOO_LARGE": "The video is too large.",
    "DOWNLOAD_TRY_LATER": "Could not download the post. Try again later.",
    "DOWNLOAD_UNAVAILABLE": "This post is unavailable.",
    "GROUP_MODE_COMMAND_PHOTOS": "Use photo albums in this group",
    "GROUP_MODE_COMMAND_SLIDESHOW": "Use slideshows with music in this group",
    "GROUP_MODE_PHOTOS": "Photos will arrive as albums.",
    "GROUP_MODE_SLIDESHOW": "Photos with music will arrive as slideshows.",
    "GUEST_VIDEO_LINK_REQUIRED": "Send one video link from a supported site.",
    "GUEST_VIDEO_UNAVAILABLE": "Could not prepare the video. Send a link to another video.",
    "HANDLERS_ARCHIVE_ARCHIVE_ENABLED": "Archive enabled for the conversations allowed in Telegram Business. Only new messages the bot receives can be archived.",
    "HANDLERS_ARCHIVE_ARCHIVE_NO_WEB": "The archive app is unavailable. Use /archive_on, /pause, /mute, /stats or /export in this chat.",
    "HANDLERS_ARCHIVE_ARCHIVE_PAUSED": "Archive paused. New messages will not be saved.",
    "HANDLERS_ARCHIVE_ARCHIVE_RESUMED": "Archiving resumed.",
    "HANDLERS_ARCHIVE_CHAT_MUTED": "Conversation notifications muted.",
    "HANDLERS_ARCHIVE_CHAT_UNMUTED": "Conversation notifications enabled.",
    "HANDLERS_ARCHIVE_CONNECTED": "connected",
    "HANDLERS_ARCHIVE_CONSENT_CANCEL": "Cancel",
    "HANDLERS_ARCHIVE_CONSENT_CANCELLED": "Confirmation cancelled.",
    "HANDLERS_ARCHIVE_CONSENT_ENABLE": "Enable archive",
    "HANDLERS_ARCHIVE_CONSENT_EXPIRED": "Confirmation expired. Send /archive_on again.",
    "HANDLERS_ARCHIVE_CONSENT_PROMPT": "Enable the archive? ThreadDock will store new messages and attachments from the private conversations you allow in Telegram Business. Earlier history is unavailable. Use /pause to pause archiving. Authors can use /optout to exclude their messages.",
    "HANDLERS_ARCHIVE_DELETE_INSTRUCTIONS": "In the app settings you can clear history, reset statistics or delete the archive. The bot will try to remove known storage group copies. Remove any remaining copies, exports and backups yourself.",
    "HANDLERS_ARCHIVE_EXPORT_FORMATS": "Formats: /export json, /export csv, /export md, /export html",
    "HANDLERS_ARCHIVE_EXPORT_QUEUED": "Preparing the export. Check this chat for the files.",
    "HANDLERS_ARCHIVE_FAVORITE_ADDED": "Added to favorites.",
    "HANDLERS_ARCHIVE_FAVORITE_REMOVED": "Removed from favorites.",
    "HANDLERS_ARCHIVE_INVALID_BUTTON": "This button is no longer available.",
    "HANDLERS_ARCHIVE_NOTIFICATIONS_DISABLED": "Notifications disabled. Archiving continues.",
    "HANDLERS_ARCHIVE_NOTIFICATIONS_ENABLED": "Notifications enabled.",
    "HANDLERS_ARCHIVE_NOT_CONNECTED": "disconnected",
    "HANDLERS_ARCHIVE_OVERVIEW": "Archive\n\nArchiving: {state}\nTelegram Business: {connection}\n\nChoose conversations in Telegram Business → Chatbots. Enable the archive in the app or with /archive_on. Earlier messages are unavailable.\n\n/pause — pause · /mute — notifications · /export — export",
    "HANDLERS_ARCHIVE_PIN_REQUIRED": "This archive uses a PIN. Open the app and unlock it to continue.",
    "HANDLERS_ARCHIVE_PRIVATE_ARCHIVE_REQUIRED": "Open your archive in your private chat with the bot.",
    "HANDLERS_ARCHIVE_RECORD_MISSING": "This record is no longer available in your archive.",
    "HANDLERS_ARCHIVE_SETTINGS_BUTTON": "Archive settings",
    "HANDLERS_ARCHIVE_STATE_DISABLED": "off — use /archive_on",
    "HANDLERS_ARCHIVE_STATE_ENABLED": "on",
    "HANDLERS_ARCHIVE_STATE_PAUSED": "paused — use /pause",
    "HANDLERS_ARCHIVE_STATS_BUTTON": "Statistics",
    "HANDLERS_ARCHIVE_STATS_SUMMARY": "Archive · last 30 days\n\nConversations: {chats}\nMessages: {messages}\nDeleted: {deleted}\nEdited: {edited}\nFavorites: {favorites}",
    "HANDLERS_ARCHIVE_UNLOCK_REQUIRED": "Unlock the archive in the app first.",
    "HANDLERS_ARCHIVE_VAULT_BOUND": "Storage group connected. Each conversation has its own topic. The bot will copy existing attachments as they are available.",
    "HANDLERS_ARCHIVE_VAULT_REQUEST_REQUIRED": "Request a group picker in the archive settings first.",
    "HANDLERS_CALLBACKS_ALREADY_DONE": "This file was already sent to the conversation.",
    "HANDLERS_CALLBACKS_ALREADY_QUEUED": "Already requested. The file will arrive once.",
    "HANDLERS_CALLBACKS_ALREADY_REQUESTED": "This file was already requested.",
    "HANDLERS_CALLBACKS_ALREADY_RUNNING": "Already downloading or sending.",
    "HANDLERS_CALLBACKS_DELIVERY_UNAVAILABLE": "The file cannot be sent right now.",
    "HANDLERS_CALLBACKS_INVALID_BUTTON": "This button is no longer available.",
    "HANDLERS_CALLBACKS_JOB_EXPIRED": "This request expired. Send the link again.",
    "HANDLERS_CALLBACKS_QUEUED": "Download requested.",
    "HANDLERS_CALLBACKS_SENDER_ONLY": "Only the person who sent the link can use this button.",
    "HANDLERS_COMMANDS_GROUP_ADMIN_ONLY": "Only group admins can change this setting.",
    "HANDLERS_COMMANDS_GROUP_DISABLED": "Automatic downloads disabled.",
    "HANDLERS_COMMANDS_GROUP_ENABLED": "Automatic downloads enabled.",
    "HANDLERS_COMMANDS_GROUP_ONLY": "This command is for group admins.",
    "HANDLERS_COMMANDS_HELP": "Private chat: send a link to a post. Use /settings for photo and slideshow formats and /status to check downloads.\n\nGroups: admins use /enable and /disable for automatic downloads. /photos and /slideshow change the format.\n\nTelegram Business: the bot handles links while Telegram allows it to reply. If both people connected it, only one reply is sent.\n\nInline: type @botname and a video link to share from another conversation.\n\nArchive: /archive opens the archive, /archive_on enables it, /pause pauses or resumes it, /mute toggles notices, /stats shows statistics, /export sends an export, and /delete_me opens deletion settings. /optout excludes your messages from all archives and /optin allows new messages again.\n\nSources: TikTok, Instagram, YouTube, VK, X, Reddit, Pinterest and Vimeo. Photos and audio depend on the post. Restricted or unavailable posts may fail.",
    "HANDLERS_COMMANDS_NO_JOBS": "No downloads. Send a link to a post.",
    "HANDLERS_COMMANDS_STATUS_DONE": "Complete",
    "HANDLERS_COMMANDS_STATUS_FAILED": "Failed",
    "HANDLERS_COMMANDS_STATUS_PENDING": "Waiting",
    "HANDLERS_COMMANDS_STATUS_RUNNING": "Downloading",
    "HANDLERS_COMMANDS_STATUS_SENDING": "Sending",
    "HANDLERS_COMMANDS_STATUS_UNCERTAIN": "Delivery unconfirmed",
    "HANDLERS_START_WELCOME": "ThreadDock\n\nSend a link to a video or photo post and I’ll send the result here.\n\n/settings — settings · /archive — archive\n/status — downloads · /help — help",
    "INLINE_EXPIRED": "The request expired. Mention the bot again with @.",
    "INLINE_HELP_BUTTON": "How to send a video",
    "INLINE_HELP": (
        "Choose a chat, add one video link after the bot’s username, and select the result. "
        "If you see “{open_bot}”, tap it and wait for the video in your private chat with the bot. "
        "Then tap “{return_to_chat}”."
    ),
    "INLINE_HELP_TRY": "Choose a chat",
    "INLINE_LOADING": "Preparing video…",
    "INLINE_OPEN_BOT": "Download video in the bot",
    "INLINE_QUEUED": "Preparing the video. When it arrives, return to the inline search.",
    "INLINE_RETURN": "Send to another chat",
    "INLINE_SEND_VIDEO": "Send video",
    "INLINE_STATUS": "Download status",
    "INLINE_VIDEO_UNAVAILABLE": "Could not prepare the video. Try sending the link again.",
    "PREF_ADMINS": "Admins",
    "PREF_ALL": "Everyone",
    "PREF_ALLOWED": "Member added. Choose Allowlist in /settings to use the list.",
    "PREF_ALLOW_COMMAND": "Allow this member’s links (reply)",
    "PREF_AUTOMATIC": "The bot accepts links from both sides of Business conversations.",
    "PREF_COMMAND": "Download settings",
    "PREF_DENIED": "Member removed from the list.",
    "PREF_DENY_COMMAND": "Remove a member from the allowlist (reply)",
    "PREF_FORBIDDEN": "Open your settings in a private bot chat. Group settings require an admin.",
    "PREF_FULL": "Full Live Photo",
    "PREF_GROUP": "Group download settings\n\n1. Choose slideshows or albums.\n2. Set the duration for still photos.\n3. Set the duration for Live Photos. When present, still photos follow that duration with a minimum of 2 seconds.\n4. Choose whose links to accept. Admins can reply to a member with /allow or /deny.",
    "PREF_LIMIT": "Live Photo up to {n} s",
    "PREF_PERSONAL": "Download settings\n\nApplies to your private bot chat and Business conversations. Choose slideshows or albums and set the duration for still and Live Photos. When a Live Photo is present, stills follow its duration with a minimum of 2 seconds.\n\nThe bot accepts links from both sides of a Business conversation. If both people connected it, only one reply is sent.",
    "PREF_PHOTOS": "Photos",
    "PREF_REPLY_REQUIRED": "Reply to a member’s message with the command. Then choose Allowlist in /settings.",
    "PREF_SAVED": "Saved. These settings apply to new links.",
    "PREF_SECONDS": "{n} s per photo",
    "PREF_SELECTED": "Allowlist",
    "PREF_SELF": "Mine only",
    "SERVICES_APPLICATION_RESTARTING": "The bot is restarting. Send the link again shortly.",
    "SERVICES_DELIVERY_ALBUM_ACTIONS": "Download separately",
    "SERVICES_DELIVERY_AUDIO": "Audio",
    "SERVICES_DELIVERY_FILE_TOO_LARGE": "The file exceeds Telegram’s size limit.",
    "SERVICES_DELIVERY_ORIGINAL_PHOTOS": "Photos",
    "SERVICES_DELIVERY_PERMISSION_REVOKED": "Automatic downloads are disabled or access was removed.",
    "SERVICES_DELIVERY_REQUESTED_MEDIA_MISSING": "The requested photos or audio are unavailable.",
    "SERVICES_DELIVERY_SEND_PERMISSION_REVOKED": "The bot no longer has permission to send.",
    "SERVICES_JOBS_CHAT_DISABLED": "Automatic downloads are disabled in this chat.",
    "SERVICES_JOBS_FILE_REJECTED": "Could not send this file.",
    "SERVICES_JOBS_INTERNAL_ERROR": "Could not process the post. Try again later.",
    "SERVICES_JOBS_RETRY": "Retry",
    "SERVICES_JOBS_SEND_UNCERTAIN": "Delivery is unconfirmed. Check the chat before sending the link again.",
    "SERVICES_LINKS_CREDENTIALS_OR_PORT": "Send a public link to the post.",
    "SERVICES_LINKS_INVALID_CHARACTERS": "Could not open the link.",
    "SERVICES_LINKS_INVALID_HOST": "Could not open the link.",
    "SERVICES_LINKS_INVALID_URL": "Could not open the link.",
    "SERVICES_LINKS_INVALID_YOUTUBE_SHORT_URL": "Could not open this YouTube link.",
    "SERVICES_LINKS_PLAYLIST_UNSUPPORTED": "Send a link to one post.",
    "SERVICES_LINKS_PUBLICATION_REQUIRED": "Send a link directly to the post.",
    "SERVICES_LINKS_UNSUPPORTED_SITE": "Links from this site are unsupported.",
    "SERVICES_LINKS_WEB_URL_REQUIRED": "Send a web link to the post.",
    "SERVICES_TELEGRAM_SETUP_COMMAND_ARCHIVE": "Open archive",
    "SERVICES_TELEGRAM_SETUP_COMMAND_DISABLE": "Disable automatic downloads",
    "SERVICES_TELEGRAM_SETUP_COMMAND_ENABLE": "Enable automatic downloads",
    "SERVICES_TELEGRAM_SETUP_COMMAND_HELP": "Help",
    "SERVICES_TELEGRAM_SETUP_COMMAND_MY_TASKS": "My downloads",
    "SERVICES_TELEGRAM_SETUP_COMMAND_START": "Start",
    "SERVICES_TELEGRAM_SETUP_COMMAND_STATUS": "Check downloads",
    "SERVICES_TELEGRAM_SETUP_DESCRIPTION": "ThreadDock downloads available videos and photo posts. The Telegram Business archive stores new messages from permitted private conversations after you enable it. Browse edits, deletions and attachments, search your archive or export it.",
    "SERVICES_TELEGRAM_SETUP_MENU_ARCHIVE": "Archive",
    "SERVICES_TELEGRAM_SETUP_SHORT_DESCRIPTION": "Video and photo downloads. Archive permitted Telegram Business conversations.",
}

_telegram_language = ContextVar("telegram_language", default="ru")


def normalize_language(language: str | None) -> str:
    base = language.lower().replace("_", "-").split("-", 1)[0] if isinstance(language, str) else ""
    return "en" if base == "en" else "ru"


@contextmanager
def use_language(language: str | None):
    token = _telegram_language.set(normalize_language(language))
    try:
        yield
    finally:
        _telegram_language.reset(token)


def text(key: str, language: str | None = None) -> str:
    locale = normalize_language(language) if language is not None else _telegram_language.get()
    return TELEGRAM_EN[key] if locale == "en" else globals()[key]
