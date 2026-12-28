"""All server and Telegram user-facing copy. Named placeholders use str.format.

Edit wording here; keep placeholder names and command names intact.
"""

from contextlib import contextmanager
from contextvars import ContextVar

CONFIG_INTEGER_REQUIRED = "{name}: нужно целое число."
CONFIG_INTEGER_RANGE = "{name}: допустимый диапазон {minimum}–{maximum}."
CONFIG_BOOLEAN_REQUIRED = "{name}: укажите true или false."
CONFIG_ID_LIST_REQUIRED = "{name}: нужны числовые ID через запятую."
CONFIG_POSITIVE_SETTINGS_REQUIRED = "Настройки времени, размера и параллелизма должны быть положительными."
CONFIG_LOCAL_API_REQUIRED = "Для загрузки более 50 МБ нужен собственный BOT_API_BASE_URL."
CONFIG_VIDEO_ENCODER_REQUIRED = "FFMPEG_VIDEO_ENCODER принимает libx264 или h264_nvenc."
CHAT_MEDIA_ATTACH = "Ответьте командой на сообщение с обычным файлом или приложите его к команде."
CHAT_MEDIA_PROTECTED = "Защищённые, одноразовые и исчезающие вложения здесь не обрабатываются."
CHAT_MEDIA_FETCH = "Telegram не отдал файл. Попробуйте с доступной копией."
CHAT_MEDIA_ROUND_LIMIT = "Telegram принимает кружки до 60 секунд. Выберите фрагмент, например {prefix}round 0:05 0:55."
CHAT_MEDIA_RANGE = "Выбранное время за пределами файла."
CHAT_MEDIA_DURATION_LIMIT = "Результат превышает настроенную длительность. Выберите фрагмент."
CHAT_MEDIA_TIMEOUT = "Обработка не уложилась в отведённое время. Попробуйте с фрагментом."
CHAT_MEDIA_WORKER = "Обработка медиа сейчас недоступна на этом сервере."
CHAT_MEDIA_INPUT_LIMIT = "Исходник превышает лимит загрузки. Выберите меньший файл."
CHAT_MEDIA_BYTE_LIMIT = "Файл не помещается в доступный лимит. Попробуйте {prefix}compress или выберите фрагмент."
CHAT_MEDIA_STORAGE = "Недостаточно временного места для файла."
CHAT_MEDIA_BAD_INPUT = "Не удалось прочитать этот формат медиа."
CHAT_MEDIA_NO_AUDIO = "В файле нет аудиодорожки."
CHAT_MEDIA_NO_VIDEO = "В файле нет видеодорожки или изображения."
CHAT_MEDIA_PERMISSION = "Подключение больше не разрешает выполнить команду."
CHAT_MEDIA_ARGUMENTS = "Проверьте параметры в справке: {prefix}help."
CHAT_MEDIA_PUBLIC_LINK = "Укажите одну поддерживаемую публичную ссылку."
CHAT_MEDIA_NOT_QUEUED = "Не удалось поставить ссылку в очередь."
CHAT_MEDIA_FAILED = "Не удалось обработать файл."
CHAT_MEDIA_INFO = "Формат: {format}\nРазмер: {size} МБ · {duration} с\nИзображение: {width}×{height} · {fps} кадр/с\nБитрейт: {bitrate} кбит/с\nКодеки: {video} / {audio}"
CONFIG_TOKEN_REQUIRED = "Укажите BOT_TOKEN в .env или переменных окружения."
DOWNLOAD_VIDEO_PATH = "Видео: {value1}"
DOWNLOAD_PHOTO_SUMMARY = "Фото: {value1}; аудио: {value2}"
DOWNLOAD_DOWNLOAD_DESCRIPTION = "Проверить загрузку без Telegram"
DOWNLOAD_USE_COOKIES = "Использовать сеанс оператора из COOKIES_FILE для этой локальной загрузки"
DOWNLOAD_DOWNLOAD_STOPPED = "Загрузка остановлена."
MAIN_WEBHOOK_CONFLICT = "У бота настроен webhook. Отключите его перед запуском polling."
MAIN_CHECK_DESCRIPTION = "Проверить настройки без подключения к Telegram"
MAIN_NO_TOKEN_DESCRIPTION = "При --check не требовать токен"
SETUP_TELEGRAM_SETUP_COMPLETE = "Настройки @{username} применены. Токен не выводится."
ARCHIVE_ANALYTICS_PERIOD_DAYS_RANGE = "Период должен быть от 1 до 3660 дней."
ARCHIVE_ANALYTICS_INVALID_PERIOD = "Некорректный период статистики."
ARCHIVE_AUTH_OPEN_FROM_TELEGRAM = "Откройте архив из Telegram."
ARCHIVE_AUTH_INVALID_TELEGRAM_SESSION = "Сессия Telegram недействительна. Закройте и заново откройте приложение."
ARCHIVE_AUTH_PIN_LENGTH = "PIN должен содержать от 6 до 12 цифр."
ARCHIVE_CONFIG_HTTPS_ORIGIN_REQUIRED = "ARCHIVE_PUBLIC_URL: нужен HTTPS-адрес без пути и учётных данных."
ARCHIVE_CONFIG_NUMERIC_CONFIG_REQUIRED = "Проверьте числовые настройки ARCHIVE_* и OPERATOR_IDS."
ARCHIVE_CONFIG_INVALID_CONFIG = "Недопустимые настройки порта или объёма архива."
ARCHIVE_EXPORTS_UNKNOWN_FORMAT = "Неизвестный формат экспорта."
ARCHIVE_REPOSITORY_PRIVATE_PENDING = "Архив выключен. Для подключения откройте приложение."
ARCHIVE_REPOSITORY_PRIVATE_LEGACY_ONLY = "Это действие доступно только для старого архива. Записи не изменены."
ARCHIVE_REPOSITORY_PRIVATE_ERASURE_PENDING = (
    "Сохранение в архив остановлено. Запрет записи сохранён, но удаление ранее зашифрованных записей ещё проверяется."
)
ARCHIVE_REPOSITORY_UNKNOWN_SETTING = "Неизвестная настройка."
ARCHIVE_REPOSITORY_BOOLEAN_SETTING_REQUIRED = "Настройка должна быть переключателем."
ARCHIVE_REPOSITORY_INVALID_LIST = "Список должен содержать до 50 непустых значений длиной до 80 символов."
ARCHIVE_REPOSITORY_UNKNOWN_MEDIA_TYPE = "Неизвестный тип медиа."
ARCHIVE_REPOSITORY_INVALID_TIMEZONE = "Часовой пояс недоступен."
ARCHIVE_REPOSITORY_UNKNOWN_LANGUAGE = "Неизвестный язык."
ARCHIVE_REPOSITORY_INVALID_RETENTION = "Выберите срок хранения из списка."
ARCHIVE_REPOSITORY_UNKNOWN_READ_MODE = "Неизвестный режим прочтения."
ARCHIVE_REPOSITORY_SETTING_RANGE = "Значение настройки вне допустимого диапазона."
ARCHIVE_REPOSITORY_QUIET_HOURS_PAIR = "Укажите начало и конец тихих часов."
ARCHIVE_REPOSITORY_INVALID_CHAT_SETTINGS = "Некорректные настройки чата."
ARCHIVE_REPOSITORY_UNKNOWN_MESSAGE_FILTER = "Неизвестный фильтр."
ARCHIVE_REPOSITORY_UNKNOWN_EVENT_FILTER = "Неизвестный фильтр событий."
ARCHIVE_SERVICE_MEDIA_PREVIEW_TOO_LARGE = "Файл слишком большой для просмотра."
ARCHIVE_SERVICE_OPEN_ARCHIVE = "Открыть архив"
ARCHIVE_SERVICE_MESSAGE_EDITED = "Сообщение изменено"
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
ARCHIVE_SERVICE_REPLY_NOT_ALLOWED = "Telegram не разрешает ответ: проверьте подключение и окно 24 часа."
ARCHIVE_SERVICE_VAULT_REQUIREMENTS = "Выберите закрытую группу с темами. В ней должны быть только вы и бот, оба с правами администратора. Разрешите боту управлять темами."
ARCHIVE_SERVICE_SELECT_VAULT = "Выбрать группу-хранилище"
ARCHIVE_SERVICE_VAULT_INSTRUCTIONS = "Для копий нужна закрытая группа с темами. В группе должны быть только владелец архива и бот с правом управлять темами. Выбрать группу можно кнопкой ниже. Копии удаляются в самой группе."
ARCHIVE_WEB_INVALID_QUERY = "Некорректный параметр запроса."
ARCHIVE_WEB_JSON_OBJECT_REQUIRED = "Ожидается JSON-объект."
ARCHIVE_WEB_ARCHIVE_LOCKED = "Архив заблокирован."
ARCHIVE_WEB_OBJECT_NOT_FOUND = "Объект не найден."
ARCHIVE_WEB_REOPEN_TELEGRAM = "Откройте архив заново из Telegram."
ARCHIVE_WEB_FORBIDDEN = "Доступ запрещён."
ARCHIVE_WEB_TOO_MANY_ATTEMPTS = "Слишком много попыток. Попробуйте позже."
ARCHIVE_WEB_REQUEST_FAILED = "Запрос не выполнен."
ARCHIVE_WEB_INTERNAL_ERROR = "Внутренняя ошибка. Попробуйте позже."
ARCHIVE_WEB_INVALID_DEVICE_KEY = "Некорректный ключ устройства."
ARCHIVE_WEB_PIN_REQUIRED = "Сначала установите PIN."
ARCHIVE_WEB_INVALID_DEVICE_ID = "Некорректный идентификатор устройства."
ARCHIVE_WEB_BOOLEAN_REQUIRED = "Ожидается переключатель."
ARCHIVE_WEB_DELETE_CONFIRMATION = "УДАЛИТЬ"
ARCHIVE_WEB_DELETE_CONFIRMATION_REQUIRED = "Подтвердите это действие и попробуйте снова."
ARCHIVE_WEB_EXCLUDE_REQUIRES_CONFIRMATION = "Используйте действие «Исключить и удалить историю» с подтверждением."
ARCHIVE_WEB_REMOTE_MEDIA = "Файл можно запросить у бота, если Telegram предоставляет к нему доступ."
ARCHIVE_WEB_PROTECTED_MEDIA = "Защищённое медиа нельзя пересылать."
ARCHIVE_WEB_EPHEMERAL_COPY_MISSING = "Для отправки исчезающего вложения нужна сохранённая копия файла."
ARCHIVE_WEB_SEND_RETRY_CHECK_CHAT = "Проверьте личный чат с ботом и подтвердите повторную отправку."
ARCHIVE_WEB_SEND_RETRY_STALE = "Статус отправки изменился. Откройте вложение снова и проверьте состояние."
ARCHIVE_WEB_ARCHIVE_CONSENT_REQUIRED = "Подтвердите сохранение разрешённых переписок."
ARCHIVE_WEB_EXPORT_FORMAT_REQUIRED = "Выберите формат экспорта."
ARCHIVE_WEB_REPLY_WINDOW_CLOSED = "Нет права ответа или прошло 24 часа после входящего сообщения."
ARCHIVE_WEB_SINGLE_ATTACHMENT = "За один ответ можно приложить один файл."
ARCHIVE_WEB_FILE_TOO_LARGE = "Файл слишком большой."
ARCHIVE_WEB_REPLY_TOO_LONG = "Ответ слишком длинный."
ARCHIVE_WEB_REPLY_LENGTH_LIMIT = "Сократите текст ответа: до 4096 символов, с файлом — до 1024."
ARCHIVE_WEB_REPLY_REQUIRED = "Напишите ответ или приложите файл."
ARCHIVE_WEB_VAULT_ID_REQUIRED = "Укажите ID группы-хранилища."
CORE_ERRORS_CACHE_MISSING = "Сохранённый файл недоступен."
CORE_ERRORS_QUEUE_FULL = "Сейчас слишком много загрузок. Попробуйте позже."
HANDLERS_ARCHIVE_PIN_REQUIRED = "Сначала разблокируйте архив в приложении."
HANDLERS_ARCHIVE_ARCHIVE_ENABLED = (
    "Архив включён. Бот сохраняет только новые сообщения из разрешённых переписок Telegram Business."
)
HANDLERS_ARCHIVE_ARCHIVE_RESUMED = "Сохранение возобновлено."
HANDLERS_ARCHIVE_ARCHIVE_PAUSED = "Архив на паузе. Новые сообщения не сохраняются."
HANDLERS_ARCHIVE_NOTIFICATIONS_ENABLED = "Уведомления включены."
HANDLERS_ARCHIVE_NOTIFICATIONS_DISABLED = "Уведомления выключены. Настройки сохранения сообщений не изменились."
HANDLERS_ARCHIVE_STATS_SUMMARY = "Архив · 30 дней\n\nПереписок: {chats}\nСообщений: {messages}\nУдалено: {deleted}\nИзменено: {edited}\nИзбранное: {favorites}"
HANDLERS_ARCHIVE_STATS_BUTTON = "Статистика"
HANDLERS_ARCHIVE_EXPORT_FORMATS = "Форматы: /export json, /export csv, /export md, /export html"
HANDLERS_ARCHIVE_EXPORT_QUEUED = "Подготовка экспорта…"
HANDLERS_ARCHIVE_DELETE_INSTRUCTIONS = "В настройках приложения можно очистить историю и оставить статистику, сбросить статистику или удалить весь архив.\n\nБот попробует удалить известные ему копии в группе-хранилище. Оставшиеся копии в Telegram, выгрузки и резервные копии нужно удалить вручную."
HANDLERS_ARCHIVE_SETTINGS_BUTTON = "Настройки архива"
HANDLERS_ARCHIVE_ARCHIVE_INTRO = "Архив удалений и правок. Уведомления приходят при удалении, изменении сообщения или совпадении ключевого слова. Откройте архив, чтобы увидеть содержимое и историю версий. Сохранение включается в настройках приложения."
HANDLERS_ARCHIVE_ARCHIVE_NO_WEB = (
    "Приложение архива недоступно. В этом чате доступны /archive_on, /pause, /mute, /stats и /export."
)
HANDLERS_ARCHIVE_CONSENT_PROMPT = "ThreadDock будет сохранять новые сообщения и вложения из разрешённых личных переписок Telegram Business. История до подключения боту недоступна.\n\nЧтобы приостановить сохранение, отправьте /pause. Команда /optout запретит сохранять ваши сообщения во всех архивах."
HANDLERS_ARCHIVE_CONSENT_ENABLE = "Включить архив"
HANDLERS_ARCHIVE_CONSENT_CANCEL = "Отмена"
HANDLERS_ARCHIVE_CONSENT_CANCELLED = "Подтверждение отменено."
HANDLERS_ARCHIVE_CONSENT_EXPIRED = "Срок подтверждения истёк. Отправьте /archive_on ещё раз."

ARCHIVE_GROUP_LINKED = "Группа подключена. Бот создаст отдельную тему для каждой переписки."
ARCHIVE_GROUP_RETRY = (
    "Не удалось подключить группу. В ней должны быть только владелец архива и бот с правом управлять темами."
)
HANDLERS_ARCHIVE_VAULT_REQUEST_REQUIRED = "Выбор группы доступен в настройках архива."
HANDLERS_ARCHIVE_VAULT_BOUND = (
    "Группа-хранилище подключена. У каждой переписки своя тема. Бот перенесёт доступные вложения."
)
HANDLERS_ARCHIVE_PRIVATE_ARCHIVE_REQUIRED = "Архив доступен в личном чате с ботом."
HANDLERS_ARCHIVE_INVALID_BUTTON = "Кнопка недействительна."
HANDLERS_ARCHIVE_UNLOCK_REQUIRED = "Архив заблокирован. Разблокируйте его в приложении."
HANDLERS_ARCHIVE_FAVORITE_REMOVED = "Убрано из избранного."
HANDLERS_ARCHIVE_FAVORITE_ADDED = "Добавлено в избранное."
HANDLERS_ARCHIVE_CHAT_UNMUTED = "Уведомления этой переписки включены."
HANDLERS_ARCHIVE_CHAT_MUTED = "Уведомления этой переписки выключены."
HANDLERS_ARCHIVE_RECORD_MISSING = "Запись недоступна."
HANDLERS_CALLBACKS_INVALID_BUTTON = "Некорректная кнопка."
HANDLERS_CALLBACKS_JOB_EXPIRED = "Срок действия запроса истёк."
HANDLERS_CALLBACKS_SENDER_ONLY = "Эта кнопка доступна отправителю ссылки."
HANDLERS_CALLBACKS_DELIVERY_UNAVAILABLE = "Отправка сейчас недоступна."
HANDLERS_CALLBACKS_QUEUED = "Загрузка…"
HANDLERS_APIFY_HELP = "Apify получает ссылку и может сохранить её в истории запуска. Используйте только общедоступные материалы, которые вам разрешено сохранять: /apify public <ссылка Instagram>. Обычная ссылка идёт стандартным путём."
HANDLERS_APIFY_DISABLED = "Сравнение с Apify не включено для этого чата."
HANDLERS_APIFY_UNVERIFIED = "Не удалось подтвердить, что публикация доступна без входа. Ссылка не отправлена в Apify."
HANDLERS_APIFY_BUDGET = "Достигнут лимит пробных запусков Apify."
HANDLERS_APIFY_RATE_LIMITED = "Apify временно ограничил запросы. Автоматического повтора не будет."
HANDLERS_APIFY_LOST = "Результат Apify недоступен. Повторный платный запуск для этого задания отключён."
HANDLERS_APIFY_FAILED = "Apify не вернул подходящий файл. Автоматического повтора не будет."
HANDLERS_APIFY_QUEUED = "Проверка Apify в очереди."
HANDLERS_COMMANDS_HELP = "Отправьте ссылку в личный чат с ботом. В /settings можно выбрать формат фото, а в /status проверить загрузки.\n\nВ группе администратор включает загрузки командой /enable и отключает их командой /disable. Для фото можно выбрать альбомы (/photos) или слайдшоу с музыкой (/slideshow).\n\nЧтобы отправить публикацию через инлайн, введите в поле сообщения имя бота с @ и ссылку.\n\nВ Telegram Business бот обрабатывает ссылки, пока может отвечать в чате. Если его подключили оба собеседника, результат придёт один раз.\n\nОткройте /archive в личном чате с ботом. Сохранение переписок включается в настройках архива. Команда /optout запрещает сохранять ваши сообщения во всех архивах, /optin снова разрешает сохранять новые.\n\nПоддерживаются TikTok, Instagram, YouTube, VK, X, Reddit, Pinterest и Vimeo. Фото и аудио зависят от публикации."
HANDLERS_COMMANDS_GROUP_ONLY = "Эту команду может отправить администратор в чате группы."
HANDLERS_COMMANDS_GROUP_ADMIN_ONLY = "Изменить эту настройку может администратор группы."
HANDLERS_COMMANDS_GROUP_ENABLED = "В этой группе включена загрузка по ссылкам."
HANDLERS_COMMANDS_GROUP_DISABLED = "В этой группе отключена загрузка по ссылкам."
HANDLERS_COMMANDS_STATUS_PENDING = "Ожидание"
HANDLERS_COMMANDS_STATUS_RUNNING = "Загрузка"
HANDLERS_COMMANDS_STATUS_SENDING = "Отправка"
HANDLERS_COMMANDS_STATUS_DONE = "Доставлено"
HANDLERS_COMMANDS_STATUS_FAILED = "Не загружено"
HANDLERS_COMMANDS_STATUS_UNCERTAIN = "Отправка не подтверждена"
HANDLERS_COMMANDS_NO_JOBS = "Нет загрузок."
HANDLERS_LINKS_LINKS_ACCEPTED = "Принято ссылок: {count}. Пришлю результат сюда."
HANDLERS_START_WELCOME = "Отправьте ссылку на видео или фото. Если публикация доступна, бот пришлёт файл в этот чат.\n\n/settings — настройки загрузок\n/status — мои загрузки\n/archive — архив Telegram Business\n/help — помощь"
SERVICES_APPLICATION_RESTARTING = "Бот пока не принимает новые ссылки. Попробуйте чуть позже."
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
SERVICES_HTTP_EMPTY_FILE = "Файл недоступен."
SERVICES_HTTP_TOO_MANY_REDIRECTS = "Слишком много перенаправлений у ссылки."
SERVICES_HTTP_SOURCE_UNAVAILABLE = "Источник временно недоступен. Попробуйте позже."
SERVICES_JOBS_CHAT_DISABLED = "Обработка в этом чате отключена."
SERVICES_JOBS_SEND_UNCERTAIN = (
    "Telegram не подтвердил отправку. Файл уже может быть в чате. Проверьте чат перед повтором."
)
SERVICES_JOBS_FILE_REJECTED = "Не удалось отправить файл."
SERVICES_JOBS_INTERNAL_ERROR = "Не удалось выполнить загрузку."
SERVICES_JOBS_RETRY = "Повторить"
SERVICES_DELIVERY_ALBUM_ACTIONS = "Скачать отдельно"
SERVICES_LINKS_INVALID_CHARACTERS = "Не удалось открыть ссылку."
SERVICES_LINKS_INVALID_URL = "Не удалось открыть ссылку."
SERVICES_LINKS_INVALID_HOST = "Не удалось открыть ссылку."
SERVICES_LINKS_WEB_URL_REQUIRED = "Нужна ссылка на публикацию."
SERVICES_LINKS_CREDENTIALS_OR_PORT = "Нужна общедоступная ссылка."
SERVICES_LINKS_UNSUPPORTED_SITE = "Сайт не поддерживается."
SERVICES_LINKS_PUBLICATION_REQUIRED = "Нужна ссылка на публикацию."
SERVICES_LINKS_PLAYLIST_UNSUPPORTED = "Нужна ссылка на одну публикацию."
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
SERVICES_PROCESSES_RESOURCE_UNAVAILABLE = "Ресурсы для обработки временно недоступны."
SERVICES_RUNTIME_INVALID_TOKEN = "BOT_TOKEN имеет неверный формат. Проверьте значение в .env."
SERVICES_RUNTIME_EXECUTABLE_MISSING = "Не найден {name}. Установите его или укажите путь в .env."
SERVICES_RUNTIME_EXECUTABLE_START_FAILED = "Не удалось запустить {name}."
SERVICES_RUNTIME_EXECUTABLE_CHECK_FAILED = "Проверка {name} завершилась с ошибкой."
SERVICES_RUNTIME_COOKIE_FILE_MISSING = "COOKIES_FILE не указывает на существующий файл."
SERVICES_RUNTIME_CHECK_FAILED = "Не удалось проверить настройки запуска."
SERVICES_RUNTIME_CHECK_PASSED = "Настройки и зависимости выбранного режима проверены."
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
SERVICES_TELEGRAM_SETUP_DESCRIPTION = "Отправьте ссылку на публикацию, чтобы скачать видео или фотографии.\n\nЕсли включить архив Telegram Business, ThreadDock начнёт сохранять новые сообщения из разрешённых личных переписок. В архиве доступны поиск, история правок, удалённые сообщения и вложения."
SERVICES_TELEGRAM_SETUP_SHORT_DESCRIPTION = (
    "Видео и фото по ссылкам. Архив переписок Telegram Business включается отдельно."
)
SERVICES_TELEGRAM_SETUP_MENU_ARCHIVE = "Архив"
SERVICES_TIKTOK_INVALID_PHOTO_DATA = "Источник вернул некорректные данные фотографий."
SERVICES_TIKTOK_INCOMPLETE_PHOTO_DATA = "Источник вернул неполные данные фотопубликации."
SERVICES_TIKTOK_MEDIA_URL_MISSING = "Источник не предоставил адрес медиа."
SERVICES_TIKTOK_TOO_MANY_PHOTOS = "В публикации слишком много фотографий для одной обработки."
SERVICES_TIKTOK_INVALID_IMAGE = "Источник вернул неподдерживаемое изображение."
SERVICES_TIKTOK_PHOTO_POST_TOO_LARGE = "Фотопубликация превышает допустимый размер."
SERVICES_TIKTOK_MUSIC_UNAVAILABLE = "Не удалось получить музыку фотопубликации."
SERVICES_TIKTOK_SLIDESHOW_ORIGINALS = "Не удалось сохранить движение в слайдшоу. Отправлены доступные оригиналы."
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
HANDLERS_CALLBACKS_ACTION_UNAVAILABLE = "Загрузка продолжается."
ARCHIVE_REASON_MATCHES = "Совпало: {words}."
ARCHIVE_AUTHOR_OPTOUT = "Бот больше не сохраняет ваши сообщения ни в одном архиве. Прежние записи удалены из базы. Бот очищает локальные файлы и попробует удалить известные ему копии в группах-хранилищах.\n\nВладельцам архивов нужно вручную удалить оставшиеся копии в Telegram, выгрузки и резервные копии. Чтобы снова разрешить сохранение новых сообщений, отправьте /optin."
ARCHIVE_AUTHOR_OPTIN = "Теперь ваши новые сообщения снова можно сохранять в архиве. Удалённые записи не восстановятся."
ARCHIVE_AUTHOR_OPTOUT_COMMAND = "Запретить архивировать мои сообщения"
ARCHIVE_AUTHOR_OPTIN_COMMAND = "Разрешить архивировать мои сообщения"
ARCHIVE_CONFIG_DOMAIN_MISMATCH = "ARCHIVE_DOMAIN должен совпадать с доменом ARCHIVE_PUBLIC_URL."
ARCHIVE_CONFIG_DOMAIN_REQUIRED = "Для публикации архива укажите ARCHIVE_DOMAIN."
SERVICES_YTDLP_BLOCKED = "Пост недоступен."
SERVICES_YTDLP_FORMAT_UNAVAILABLE = "Сайт не предоставил подходящий видеоформат."
ARCHIVE_SERVICE_EPHEMERAL = "Исчезающее вложение"
ARCHIVE_SERVICE_EPHEMERAL_UNAVAILABLE = "Исчезающее вложение недоступно"
ARCHIVE_SERVICE_VIEW_ONCE = "Одноразовое сообщение"
ARCHIVE_SERVICE_VIEW_ONCE_UNAVAILABLE = "Одноразовое сообщение недоступно"
ARCHIVE_SERVICE_PROTECTED_ATTACHMENT = "Защищённое вложение"
ARCHIVE_SERVICE_PREVIOUS_MISSING = "Исходная версия недоступна"
ARCHIVE_SERVICE_EDIT_COMPARISON = (
    "\n\n<b>Было</b>\n<blockquote>{before}</blockquote>\n\n<b>Стало</b>\n<blockquote>{after}</blockquote>"
)
ARCHIVE_SERVICE_EXPORT_INVALIDATED = "Данные архива удалены во время подготовки экспорта."
ARCHIVE_SERVICE_EXPORT_INCOMPLETE = "Telegram прервал отправку архива. Доставлены только первые части."

HANDLERS_CALLBACKS_ALREADY_QUEUED = "Файл уже запрошен."

HANDLERS_CALLBACKS_ALREADY_RUNNING = "Файл уже загружается или отправляется."

HANDLERS_CALLBACKS_ALREADY_DONE = "Этот файл уже отправлен в переписку."

DOWNLOAD_TRY_LATER = "Не удалось скачать публикацию. Попробуйте позже."
DOWNLOAD_SOURCE_RATE_LIMITED = "Платформа временно ограничила скачивание. Попробуйте позже."
DOWNLOAD_INSTAGRAM_DIRECT_LINK = "Не удалось открыть короткую ссылку. Пришлите прямую ссылку на ролик или публикацию."
DOWNLOAD_TIME_LIMIT = "Время загрузки истекло."
DOWNLOAD_LIVE_UNSUPPORTED = "Бот не скачивает прямые эфиры."
DOWNLOAD_COMMENT_CAPTION = "💬 {text}"
DOWNLOAD_NO_PHOTOS = "В этой публикации нет фотографий."
DOWNLOAD_NO_AUDIO = "В этом видео нет звука."
DOWNLOAD_UNAVAILABLE = "Публикация недоступна."
DOWNLOAD_FAILED = "Не удалось скачать видео."
DOWNLOAD_TOO_LARGE = "Видео слишком большое."
GROUP_MODE_PHOTOS = "Фото будут приходить альбомом."
GROUP_MODE_SLIDESHOW = "Фото с музыкой будут приходить слайдшоу."
GROUP_MODE_COMMAND_PHOTOS = "Фотоальбомы в этой группе"
GROUP_MODE_COMMAND_SLIDESHOW = "Слайдшоу с музыкой в этой группе"

ARCHIVE_SERVICE_NOTIFICATION_HEADER = "<b>{title}</b>\n{chat}"

ARCHIVE_SERVICE_EMPTY_PREVIEW = "Без текста или подписи"

ARCHIVE_VAULT_ERASE = "Откройте архив и выберите «Удалить мои данные». Подтвердите удаление в приложении."
ARCHIVE_VAULT_LOCAL = "Статистика и настройки уведомлений доступны в архиве. Экспорт с сервера отключён."
ARCHIVE_VAULT_SETUP = "Откройте архив и нажмите «Включить архив». Бот шифрует сообщения перед записью. Доступ привязан к вашему аккаунту Telegram."
ARCHIVE_VAULT_PAUSED = "Сохранение приостановлено. Откройте архив, чтобы продолжить."
ARCHIVE_VAULT_ON = "Архив включён. Для поиска и управления откройте архив."
HANDLERS_ARCHIVE_OVERVIEW = "Сохранение: {state}\nTelegram Business: {connection}\n\nВ архив попадают только новые сообщения из разрешённых переписок, пока сохранение включено."

HANDLERS_ARCHIVE_STATE_ENABLED = "включено"

HANDLERS_ARCHIVE_STATE_DISABLED = "выключено"

HANDLERS_ARCHIVE_STATE_PAUSED = "на паузе"

HANDLERS_ARCHIVE_CONNECTED = "подключён"

HANDLERS_ARCHIVE_NOT_CONNECTED = "отключён"

SERVICES_TELEGRAM_SETUP_COMMAND_ARCHIVE_ON = "Включить сохранение переписок"

PREF_COMMAND = "Настройки загрузчика"
PREF_ALLOW_COMMAND = "Разрешить ссылки участника (ответом)"
PREF_DENY_COMMAND = "Убрать участника из списка (ответом)"
PREF_PERSONAL = "Выберите формат фото и длительность показа кадров для личного чата с ботом и Telegram Business.\n\nЕсли в слайдшоу есть Live Photo, обычные фото показываются столько же, сколько самая длинная Live Photo, но не меньше 2 секунд."
PREF_GROUP = "Выберите формат фото и длительность показа обычных кадров и Live Photo в группе.\n\nЧтобы добавить участника в список, ответьте на его сообщение командой /allow. Чтобы убрать его, ответьте командой /deny."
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
PREF_REPLY_REQUIRED = "Отправьте команду в ответ на сообщение участника."
PREF_ALLOWED = "Участник добавлен. Чтобы использовать список, выберите «Из списка» в /settings."
PREF_DENIED = "Участник убран из списка."
PREF_SAVED = "Настройки сохранены для новых загрузок."

INLINE_HELP_BUTTON = "Справка"
INLINE_HELP = "Вставьте ссылку после имени бота и нажмите «Отправить». Бот сам выберет формат."
INLINE_SEND_VIDEO = "Отправить видео"
INLINE_SEND_MEDIA = "Отправить"
INLINE_SEND_PHOTO = "Отправить фото"
INLINE_SEND_ALBUM = "Отправить альбом"
INLINE_SEND_PHOTOS = "Отправить оригинальные фото"
INLINE_SEND_AUDIO = "Отправить аудио"
INLINE_SEND_DOCUMENT = "Отправить файл"
INLINE_OPEN_BOT = "Загрузить в боте"
INLINE_LOADING = "Готовлю медиа…"
INLINE_STATUS = "Статус загрузки"
INLINE_REGULAR_REQUIRED = (
    "Не удалось отправить этот формат через инлайн. Откройте бота или пришлите ссылку в чат обычным сообщением."
)
INLINE_EXPIRED = "Срок действия запроса истёк."
INLINE_QUEUED = "Готовлю медиа…"
INLINE_RETURN = "Отправить в другой чат"
GUEST_VIDEO_LINK_REQUIRED = "Нужна одна ссылка на видео с поддерживаемого сайта."
GUEST_VIDEO_UNAVAILABLE = "Видео недоступно."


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
    "timezone_invalid": "Time zone unavailable.",
    "biometric_invalid": "Biometric verification failed.",
    "confirmation_required": "Confirm the action and try again.",
    "consent_required": "Confirm that ThreadDock can archive permitted conversations.",
    "private_archive_legacy_only": "Only the legacy archive supports this action. No entries were changed.",
    "export_format": "Choose a supported export format.",
    "retry_confirmation": "Check your private chat with the bot first.",
    "retry_stale": "The delivery status changed. Refresh and check your private chat.",
    "protected_media": "Telegram does not allow access to this attachment.",
    "remote_media": "This attachment can be sent to Telegram.",
    "ephemeral_copy_missing": "A saved copy is required to send this attachment.",
    "vault_not_private": "The storage group must contain only you and the bot.",
    "vault_requirements": "Use a private group with topics for you and the bot.",
}


CHAT_TOOLS_EXTRA_REPLY = "Ответьте на обычное сообщение с текстом или нужным вложением."
CHAT_TOOLS_EXTRA_QUOTE_LENGTH = "В стикер помещается до {maximum} символов. Выберите цитату покороче."
CHAT_TOOLS_EXTRA_SPEECH_LENGTH = "Для одного голосового нужно не больше {maximum} символов."
CHAT_TOOLS_EXTRA_PHOTO = "Пришлите JPG, PNG или WebP либо ответьте на изображение."
CHAT_TOOLS_EXTRA_OCR_USAGE = "Для OCR укажите en, ru или en+ru."
CHAT_TOOLS_EXTRA_OCR_RESULT = "Распознанный текст:\n{text}"
CHAT_TOOLS_EXTRA_QUOTE_LAYOUT = "Цитата не помещается в стикер. Попробуйте более короткое сообщение."
CHAT_TOOLS_EXTRA_OCR_EMPTY = "На изображении не удалось распознать текст."
CHAT_TOOLS_EXTRA_ENGINE = "Этот инструмент сейчас недоступен. Попробуйте позже."
CHAT_TOOLS_EXTRA_SIZE = "Файл не помещается в доступный размер. Попробуйте файл поменьше."
CHAT_TOOLS_EXTRA_BAD_IMAGE = "Не получилось обработать изображение. Попробуйте JPG, PNG или WebP."
CHAT_TOOLS_EXTRA_BAD_MEDIA = "Не получилось обработать этот файл."
CHAT_TOOLS_EXTRA_NO_AUDIO = "Не удалось извлечь звук из файла."
CHAT_TOOLS_EXTRA_STICKER_SOURCE = "Приложите фото или видео либо ответьте на него командой."
CHAT_TOOLS_EXTRA_SOUND_STORAGE = "Личная коллекция доступна только в режиме защищённого хранения."
CHAT_TOOLS_EXTRA_SOUND_USAGE = "Ответьте командой на свой аудио- или видеофайл. Добавьте название до 64 символов."
CHAT_TOOLS_EXTRA_SOUND_OWNER = (
    "Для личной коллекции используйте свой файл, отправленный напрямую, не пересланное сообщение."
)
CHAT_TOOLS_EXTRA_SOUND_FULL = "В коллекции нет места. Удалите ненужный звук и повторите."
CHAT_TOOLS_EXTRA_SOUND_DM = (
    "{title} · до 15 секунд\nКод звука: {clip}\nЧтобы найти звук в инлайне, наберите sounds и его название."
)
CHAT_TOOLS_EXTRA_SOUND_BOT_CHAT = "Сначала нажмите «Старт» в личном чате с ботом. Клипы приходят только туда."
CHAT_TOOLS_EXTRA_SOUND_SAVED = "Звук сохранён. Клип и его код отправлены в личный чат с ботом."
CHAT_TOOLS_EXTRA_SOUND_SAVE_FAILED = "Клип отправлен, но не попал в коллекцию."
CHAT_TOOLS_EXTRA_SOUND_DELETE_USAGE = "Добавьте после delete код из личного сообщения с клипом."
CHAT_TOOLS_EXTRA_SOUND_DELETED = "Звук удалён из коллекции. Ранее отправленные копии остаются в Telegram."
CHAT_TOOLS_EXTRA_SOUND_MISSING = "В коллекции нет такого звука."

TELEGRAM_EN = {
    "CHAT_TOOLS_EXTRA_REPLY": "Reply to an ordinary message with text or the right attachment.",
    "CHAT_TOOLS_EXTRA_QUOTE_LENGTH": "A quote sticker fits up to {maximum} characters. Pick a shorter message.",
    "CHAT_TOOLS_EXTRA_SPEECH_LENGTH": "Use at most {maximum} characters for one voice message.",
    "CHAT_TOOLS_EXTRA_PHOTO": "Send a JPG, PNG or WebP, or reply to an image.",
    "CHAT_TOOLS_EXTRA_OCR_USAGE": "For OCR, choose en, ru or en+ru.",
    "CHAT_TOOLS_EXTRA_OCR_RESULT": "Recognized text:\n{text}",
    "CHAT_TOOLS_EXTRA_QUOTE_LAYOUT": "This quote does not fit on a sticker. Try a shorter message.",
    "CHAT_TOOLS_EXTRA_OCR_EMPTY": "No text could be read from this image.",
    "CHAT_TOOLS_EXTRA_ENGINE": "This tool is currently unavailable. Try again later.",
    "CHAT_TOOLS_EXTRA_SIZE": "This file is larger than the available size limit. Try a smaller one.",
    "CHAT_TOOLS_EXTRA_BAD_IMAGE": "Could not process this image. Try a JPG, PNG or WebP.",
    "CHAT_TOOLS_EXTRA_BAD_MEDIA": "Could not process this file.",
    "CHAT_TOOLS_EXTRA_NO_AUDIO": "Could not extract audio from this file.",
    "CHAT_TOOLS_EXTRA_STICKER_SOURCE": "Attach a photo or video, or reply to it with the command.",
    "CHAT_TOOLS_EXTRA_SOUND_STORAGE": "The personal collection is available only in protected storage mode.",
    "CHAT_TOOLS_EXTRA_SOUND_USAGE": "Reply to your own audio or video with the command and a title up to 64 characters.",
    "CHAT_TOOLS_EXTRA_SOUND_OWNER": "Use a file you sent directly, not a forwarded message, for your personal collection.",
    "CHAT_TOOLS_EXTRA_SOUND_FULL": "There is no room in the collection. Remove a clip and try again.",
    "CHAT_TOOLS_EXTRA_SOUND_DM": "{title} · up to 15 seconds\nSound ID: {clip}\nType sounds and its title in inline search to find the clip.",
    "CHAT_TOOLS_EXTRA_SOUND_BOT_CHAT": "Start the bot in its private chat first. Clips arrive only there.",
    "CHAT_TOOLS_EXTRA_SOUND_SAVED": "Sound saved. The clip and its ID are in your private chat with the bot.",
    "CHAT_TOOLS_EXTRA_SOUND_SAVE_FAILED": "The clip was sent, but it was not added to the collection.",
    "CHAT_TOOLS_EXTRA_SOUND_DELETE_USAGE": "Add the clip ID from your private bot chat after delete.",
    "CHAT_TOOLS_EXTRA_SOUND_DELETED": "Sound removed from the collection. Previously sent copies remain in Telegram.",
    "CHAT_TOOLS_EXTRA_SOUND_MISSING": "That sound is not in your collection.",
    "CHAT_MEDIA_ATTACH": "Reply to a regular attachment or attach a file to the command.",
    "CHAT_MEDIA_PROTECTED": "Protected, view-once and disappearing attachments are not processed here.",
    "CHAT_MEDIA_FETCH": "Telegram did not provide the file. Try an available copy.",
    "CHAT_MEDIA_ROUND_LIMIT": "Telegram video notes are limited to 60 seconds. Choose a clip, e.g. {prefix}round 0:05 0:55.",
    "CHAT_MEDIA_RANGE": "The selected time is outside the file.",
    "CHAT_MEDIA_DURATION_LIMIT": "The result exceeds the configured duration. Choose a clip.",
    "CHAT_MEDIA_TIMEOUT": "Processing exceeded its time budget. Try a clip.",
    "CHAT_MEDIA_WORKER": "Media processing is currently unavailable on this server.",
    "CHAT_MEDIA_INPUT_LIMIT": "The original exceeds the download size limit. Choose a smaller file.",
    "CHAT_MEDIA_BYTE_LIMIT": "The file exceeds the available size limit. Try {prefix}compress or choose a clip.",
    "CHAT_MEDIA_STORAGE": "Not enough temporary space for the file.",
    "CHAT_MEDIA_BAD_INPUT": "This media format could not be read.",
    "CHAT_MEDIA_NO_AUDIO": "The file has no audio track.",
    "CHAT_MEDIA_NO_VIDEO": "The file has no video track or image.",
    "CHAT_MEDIA_PERMISSION": "This connection no longer permits the command.",
    "CHAT_MEDIA_ARGUMENTS": "Check the arguments in {prefix}help.",
    "CHAT_MEDIA_PUBLIC_LINK": "Provide one supported public link.",
    "CHAT_MEDIA_NOT_QUEUED": "The link could not be queued.",
    "CHAT_MEDIA_FAILED": "The file could not be processed.",
    "CHAT_MEDIA_INFO": "Format: {format}\nSize: {size} MB · {duration} s\nImage: {width}×{height} · {fps} FPS\nBitrate: {bitrate} kb/s\nCodecs: {video} / {audio}",
    "ARCHIVE_EXPORTS_TITLE": "ThreadDock archive",
    "ARCHIVE_EXPORTS_DELETED": "Deleted",
    "HANDLERS_ARCHIVE_DELETE_NO_WEB": "Open the ThreadDock app to delete your archive. The app is currently unavailable.",
    "ARCHIVE_REPOSITORY_PRIVATE_PENDING": "Archiving is off. Open the app to enable it.",
    "ARCHIVE_REPOSITORY_PRIVATE_LEGACY_ONLY": "Only the legacy archive supports this action. No entries were changed.",
    "ARCHIVE_REPOSITORY_PRIVATE_ERASURE_PENDING": "Archiving is paused. Your exclusion is registered, but erasure of previously encrypted records is still being verified.",
    "ARCHIVE_AUTHOR_OPTIN": "Your new messages can be archived again. Deleted records won’t be restored.",
    "ARCHIVE_AUTHOR_OPTOUT": "The bot won’t save your messages in any archive. Previous records were removed from the database. The bot cleans up local files and will try to remove known copies from storage groups.\n\nArchive owners need to delete any remaining Telegram copies, exports and backups manually. Send /optin to allow new messages to be archived again.",
    "ARCHIVE_REASON_MATCHES": "Matched: {words}.",
    "ARCHIVE_SERVICE_COPY_DELETED": "Deleted",
    "ARCHIVE_SERVICE_COPY_EDITED": "Edited",
    "ARCHIVE_SERVICE_COPY_SAVED": "Saved",
    "ARCHIVE_SERVICE_DELETED_COUNT": "Messages deleted: {value1}",
    "ARCHIVE_SERVICE_EDIT_COMPARISON": "\n\n<b>Before</b>\n<blockquote>{before}</blockquote>\n\n<b>After</b>\n<blockquote>{after}</blockquote>",
    "ARCHIVE_SERVICE_EMPTY_PREVIEW": "No text or caption",
    "ARCHIVE_SERVICE_EPHEMERAL": "Disappearing attachment",
    "ARCHIVE_SERVICE_EPHEMERAL_UNAVAILABLE": "Disappearing attachment unavailable",
    "ARCHIVE_SERVICE_VIEW_ONCE": "View-once message",
    "ARCHIVE_SERVICE_VIEW_ONCE_UNAVAILABLE": "View-once message unavailable",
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
    "ARCHIVE_SERVICE_VAULT_INSTRUCTIONS": "Create a private group with topics for just you and the bot. Give the bot permission to manage topics, then choose the group below. You can delete attachment copies in the group itself.",
    "ARCHIVE_SERVICE_VAULT_NOT_PRIVATE": "Other people are in the storage group. Copying has stopped.",
    "ARCHIVE_SERVICE_VAULT_REQUIREMENTS": "Choose a private group with topics. You and the bot must be the only members and both be admins. Give the bot permission to manage topics.",
    "ARCHIVE_WEB_EPHEMERAL_COPY_MISSING": "A saved copy is required to send this attachment.",
    "ARCHIVE_WEB_PROTECTED_MEDIA": "Telegram does not allow access to this attachment.",
    "ARCHIVE_WEB_REMOTE_MEDIA": "This attachment is available through Telegram.",
    "CORE_ERRORS_CACHE_MISSING": "The saved file is unavailable.",
    "CORE_ERRORS_QUEUE_FULL": "Too many downloads right now. Try again later.",
    "DOWNLOAD_FAILED": "Could not download the video.",
    "DOWNLOAD_LIVE_UNSUPPORTED": "The bot can’t download live streams.",
    "DOWNLOAD_NO_AUDIO": "No audio is available for this video.",
    "DOWNLOAD_NO_PHOTOS": "There are no photos in this post.",
    "DOWNLOAD_TIME_LIMIT": "The download timed out.",
    "DOWNLOAD_TOO_LARGE": "The video is too large.",
    "DOWNLOAD_TRY_LATER": "Could not download the post. Try again later.",
    "DOWNLOAD_SOURCE_RATE_LIMITED": "The platform temporarily limited downloads. Try again later.",
    "DOWNLOAD_INSTAGRAM_DIRECT_LINK": "Couldn’t open the short link. Send a direct link to the reel or post.",
    "DOWNLOAD_UNAVAILABLE": "This post is unavailable.",
    "GROUP_MODE_COMMAND_PHOTOS": "Use photo albums in this group",
    "GROUP_MODE_COMMAND_SLIDESHOW": "Use slideshows with music in this group",
    "GROUP_MODE_PHOTOS": "Photos will arrive as albums.",
    "GROUP_MODE_SLIDESHOW": "Photos with music will arrive as slideshows.",
    "GUEST_VIDEO_LINK_REQUIRED": "Send one video link from a supported site.",
    "GUEST_VIDEO_UNAVAILABLE": "Video unavailable.",
    "HANDLERS_ARCHIVE_ARCHIVE_ENABLED": "Archive enabled. The bot saves only new messages from permitted Telegram Business chats.",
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
    "HANDLERS_ARCHIVE_CONSENT_PROMPT": "ThreadDock will save new messages and attachments from permitted private Telegram Business chats. The bot can’t access earlier messages.\n\nSend /pause to pause archiving. Use /optout to exclude your messages from all archives.",
    "HANDLERS_ARCHIVE_DELETE_INSTRUCTIONS": "In the app settings, you can clear history and keep statistics, reset statistics, or delete the entire archive.\n\nThe bot will try to delete known copies in the storage group. Remove any remaining Telegram copies, exports and backups manually.",
    "HANDLERS_ARCHIVE_EXPORT_FORMATS": "Formats: /export json, /export csv, /export md, /export html",
    "HANDLERS_ARCHIVE_EXPORT_QUEUED": "Preparing export…",
    "HANDLERS_ARCHIVE_FAVORITE_ADDED": "Added to favorites.",
    "HANDLERS_ARCHIVE_FAVORITE_REMOVED": "Removed from favorites.",
    "HANDLERS_ARCHIVE_INVALID_BUTTON": "This button is no longer available.",
    "HANDLERS_ARCHIVE_NOTIFICATIONS_DISABLED": "Notifications are off. Your archiving settings haven’t changed.",
    "HANDLERS_ARCHIVE_NOTIFICATIONS_ENABLED": "Notifications enabled.",
    "HANDLERS_ARCHIVE_NOT_CONNECTED": "disconnected",
    "ARCHIVE_VAULT_ERASE": "Open the archive and confirm “Delete my data”.",
    "ARCHIVE_VAULT_LOCAL": "Open the archive to view statistics or change notification settings. Server export is disabled.",
    "ARCHIVE_VAULT_SETUP": "Open the archive and tap “Enable archive”. The bot encrypts messages before storage. Access is linked to your Telegram account.",
    "ARCHIVE_VAULT_PAUSED": "Capture is paused. Open the archive to resume.",
    "ARCHIVE_VAULT_ON": "Archive is on. Open the archive to search or manage it.",
    "HANDLERS_ARCHIVE_OVERVIEW": "Archiving: {state}\nTelegram Business: {connection}\n\nOnly new messages from permitted chats are saved while archiving is on.",
    "HANDLERS_ARCHIVE_PIN_REQUIRED": "Unlock the archive in the app first.",
    "HANDLERS_ARCHIVE_PRIVATE_ARCHIVE_REQUIRED": "Open your archive in your private chat with the bot.",
    "HANDLERS_ARCHIVE_RECORD_MISSING": "This record is no longer available in your archive.",
    "HANDLERS_ARCHIVE_SETTINGS_BUTTON": "Archive settings",
    "HANDLERS_ARCHIVE_STATE_DISABLED": "off",
    "HANDLERS_ARCHIVE_STATE_ENABLED": "on",
    "HANDLERS_ARCHIVE_STATE_PAUSED": "paused",
    "HANDLERS_ARCHIVE_STATS_BUTTON": "Statistics",
    "HANDLERS_ARCHIVE_STATS_SUMMARY": "Archive · 30 days\n\nConversations: {chats}\nMessages: {messages}\nDeleted: {deleted}\nEdited: {edited}\nFavorites: {favorites}",
    "HANDLERS_ARCHIVE_UNLOCK_REQUIRED": "The archive is locked. Unlock it in the app.",
    "ARCHIVE_GROUP_LINKED": "Storage group connected. New attachments will appear in topics.",
    "ARCHIVE_GROUP_RETRY": "Check the bot permissions and private group membership, then try again in archive settings.",
    "HANDLERS_ARCHIVE_VAULT_BOUND": "Storage group connected. Each conversation has its own topic. The bot will copy existing attachments as they are available.",
    "HANDLERS_ARCHIVE_VAULT_REQUEST_REQUIRED": "Request a group picker in the archive settings first.",
    "HANDLERS_CALLBACKS_ALREADY_DONE": "This file was already sent to the conversation.",
    "HANDLERS_CALLBACKS_ALREADY_QUEUED": "This file was already requested.",
    "HANDLERS_CALLBACKS_ALREADY_REQUESTED": "This file was already requested.",
    "HANDLERS_CALLBACKS_ALREADY_RUNNING": "Already downloading or sending.",
    "HANDLERS_CALLBACKS_DELIVERY_UNAVAILABLE": "The file cannot be sent right now.",
    "HANDLERS_CALLBACKS_INVALID_BUTTON": "This button is no longer available.",
    "HANDLERS_CALLBACKS_JOB_EXPIRED": "The request expired.",
    "HANDLERS_CALLBACKS_QUEUED": "Downloading…",
    "HANDLERS_CALLBACKS_SENDER_ONLY": "Only the person who sent the link can use this button.",
    "HANDLERS_COMMANDS_GROUP_ADMIN_ONLY": "Only group admins can change this setting.",
    "HANDLERS_COMMANDS_GROUP_DISABLED": "Automatic downloads are off in this group.",
    "HANDLERS_COMMANDS_GROUP_ENABLED": "Automatic downloads are on in this group.",
    "HANDLERS_COMMANDS_GROUP_ONLY": "Only group admins can use this command in a group.",
    "HANDLERS_APIFY_HELP": "Apify receives the link and may keep it in its run history. Use only public media you have permission to save: /apify public <Instagram link>. A plain link uses the normal route.",
    "HANDLERS_APIFY_DISABLED": "The Apify comparison is not enabled for this chat.",
    "HANDLERS_APIFY_UNVERIFIED": "Could not verify access without signing in. The link was not sent to Apify.",
    "HANDLERS_APIFY_BUDGET": "The Apify trial run limit has been reached.",
    "HANDLERS_APIFY_RATE_LIMITED": "Apify is temporarily limiting requests. This run will not be retried automatically.",
    "HANDLERS_APIFY_LOST": "The Apify result is unavailable. A second paid run is disabled for this job.",
    "HANDLERS_APIFY_FAILED": "Apify did not return a usable file. This run will not be retried automatically.",
    "HANDLERS_APIFY_QUEUED": "Apify comparison queued.",
    "HANDLERS_COMMANDS_HELP": "Send a link in a private chat with the bot. Choose a photo format in /settings and check your downloads with /status.\n\nGroup admins can turn downloads on with /enable or off with /disable. Use /photos for albums or /slideshow for slideshows with music.\n\nTo send a post inline, type the bot’s @username followed by the link in the message field.\n\nIn Telegram Business chats, the bot handles links while it can reply. If both people connect the bot, the result is sent only once.\n\nOpen /archive in your private chat with the bot and turn on archiving in the app settings. Use /optout to exclude your messages from all archives. Use /optin to allow new messages again.\n\nSupported sites: TikTok, Instagram, YouTube, VK, X, Reddit, Pinterest and Vimeo. Photos and audio depend on the post.",
    "HANDLERS_COMMANDS_NO_JOBS": "No downloads.",
    "HANDLERS_COMMANDS_STATUS_DONE": "Complete",
    "HANDLERS_COMMANDS_STATUS_FAILED": "Failed",
    "HANDLERS_COMMANDS_STATUS_PENDING": "Waiting",
    "HANDLERS_COMMANDS_STATUS_RUNNING": "Downloading",
    "HANDLERS_COMMANDS_STATUS_SENDING": "Sending",
    "HANDLERS_COMMANDS_STATUS_UNCERTAIN": "Delivery unconfirmed",
    "HANDLERS_START_WELCOME": "Send a link to a video or photo post. If it’s available, I’ll send it here.\n\n/settings — download settings\n/status — my downloads\n/archive — Telegram Business archive\n/help — help",
    "INLINE_EXPIRED": "The request expired.",
    "INLINE_HELP_BUTTON": "Help",
    "INLINE_HELP": "Paste a link after the bot’s username and tap Send. The bot picks the format.",
    "INLINE_LOADING": "Preparing media…",
    "INLINE_OPEN_BOT": "Download in the bot",
    "INLINE_QUEUED": "Preparing media…",
    "INLINE_REGULAR_REQUIRED": "Couldn’t send this format inline. Open the bot or send the link as a regular chat message.",
    "INLINE_RETURN": "Send to another chat",
    "INLINE_SEND_VIDEO": "Send video",
    "INLINE_SEND_MEDIA": "Send",
    "INLINE_SEND_PHOTO": "Send photo",
    "INLINE_SEND_ALBUM": "Send album",
    "INLINE_SEND_PHOTOS": "Send original photos",
    "INLINE_SEND_AUDIO": "Send audio",
    "INLINE_SEND_DOCUMENT": "Send file",
    "INLINE_STATUS": "Download status",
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
    "PREF_GROUP": "Choose the photo format and how long stills and Live Photos play in this group.\n\nReply to a member’s message with /allow to add them to the list or /deny to remove them.",
    "PREF_LIMIT": "Live Photo up to {n} s",
    "PREF_PERSONAL": "Choose the photo format and timing for your private chat with the bot and Telegram Business.\n\nIf the slideshow includes Live Photos, stills match the longest Live Photo and stay on screen for at least 2 seconds.",
    "PREF_PHOTOS": "Photos",
    "PREF_SLIDESHOW": "Slideshow",
    "PREF_REPLY_REQUIRED": "Send the command as a reply to a member’s message.",
    "PREF_SAVED": "Saved. These settings apply to new links.",
    "PREF_SECONDS": "{n} s per photo",
    "PREF_SELECTED": "Allowlist",
    "PREF_SELF": "Mine only",
    "SERVICES_APPLICATION_RESTARTING": "The bot isn’t accepting new links right now. Try again shortly.",
    "SERVICES_DELIVERY_ALBUM_ACTIONS": "Download separately",
    "SERVICES_DELIVERY_AUDIO": "Audio",
    "SERVICES_TIKTOK_SLIDESHOW_ORIGINALS": "The slideshow could not preserve motion. Sending the available originals.",
    "SERVICES_DELIVERY_FILE_TOO_LARGE": "The file exceeds Telegram’s size limit.",
    "SERVICES_DELIVERY_ORIGINAL_PHOTOS": "Photos",
    "SERVICES_DELIVERY_PERMISSION_REVOKED": "Automatic downloads are disabled or access was removed.",
    "SERVICES_DELIVERY_REQUESTED_MEDIA_MISSING": "The requested photos or audio are unavailable.",
    "SERVICES_DELIVERY_SEND_PERMISSION_REVOKED": "The bot no longer has permission to send.",
    "SERVICES_JOBS_CHAT_DISABLED": "Automatic downloads are disabled in this chat.",
    "SERVICES_JOBS_FILE_REJECTED": "Could not send this file.",
    "SERVICES_JOBS_INTERNAL_ERROR": "Could not complete the download.",
    "SERVICES_JOBS_RETRY": "Retry",
    "SERVICES_JOBS_SEND_UNCERTAIN": "Telegram didn’t confirm delivery. The file may already be in the chat. Check before retrying.",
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
    "SERVICES_TELEGRAM_SETUP_DESCRIPTION": "Send a link to download a video or photos.\n\nIf you turn on the Telegram Business archive, ThreadDock saves new messages from permitted private chats. The archive supports search and shows edits, deleted messages and attachments.",
    "SERVICES_TELEGRAM_SETUP_MENU_ARCHIVE": "Archive",
    "SERVICES_TELEGRAM_SETUP_SHORT_DESCRIPTION": "Download videos and photos from links. The Telegram Business archive is optional.",
}

CONFIG_CHAT_TOOLS = "Проверьте CHAT_TOOLS_OWNER_IDS, тестовый список и префикс (., !, ~, ;)."
CHAT_TOOLS_HELP = "Команды ThreadDock\n\n{prefix}status: режимы и задачи этого чата.\n{prefix}mute 30m / {prefix}unmute: пауза автоответов.\n{prefix}stop: отменить текущие команды.\n{prefix}undo: отменить последнее обратимое действие.\n{prefix}random 1 100: случайное число.\n{prefix}ascii Привет: надпись из символов.\n{prefix}echo on / {prefix}spam 3 Тест: только в разрешённом личном чате с ботом.\n\nМедиа: напишите команду в подписи или ответом на сообщение.\n{commands}"
CHAT_TOOLS_SOURCE_RESTRICTED = "Эту команду нельзя применить к защищённому, исчезающему или внешнему вложению."
CHAT_TOOLS_HELP_UNKNOWN = "Команда не найдена. Напишите {prefix}help."
CHAT_TOOLS_HELP_EXAMPLE = "Пример: {example}"
CHAT_TOOLS_NO_ARGUMENTS = "Напишите {prefix}{command} без аргументов."
CHAT_TOOLS_TEST_CHAT = "Этот тест доступен только в разрешённом личном чате с ботом."
CHAT_TOOLS_TEST_SOURCE = "Для серии используйте своё обычное сообщение из этого чата."
CHAT_TOOLS_TEST_MUTED = "Тестовые ответы на паузе. Напишите {prefix}unmute."
CHAT_TOOLS_ECHO_ON = "Эхо включено. Бот повторит обычные сообщения в этом личном чате."
CHAT_TOOLS_ECHO_OFF = "Эхо выключено."
CHAT_TOOLS_ECHO_USAGE = "Напишите {prefix}echo on или {prefix}echo off."
CHAT_TOOLS_MUTE_USAGE = "Укажите время до 24 часов, например {prefix}mute 30m."
CHAT_TOOLS_MUTED = "Автоответы в этом чате на паузе: {seconds} с. Ручные команды работают."
CHAT_TOOLS_UNMUTED = "Автоответы в этом чате снова разрешены."
CHAT_TOOLS_STATUS = "Эхо: {echo}. Пауза: {muted} с. В очереди: {waiting}. Выполняется: {active}."
CHAT_TOOLS_ON = "включено"
CHAT_TOOLS_OFF = "выключено"
CHAT_TOOLS_STOPPED = "Эхо выключено. Отменено задач в этом чате: {count}. Уже начатая отправка может завершиться."
CHAT_TOOLS_UNDO_EMPTY = "Нет недавнего действия, которое можно отменить."
CHAT_TOOLS_UNDO_RIGHT = "Telegram не разрешает боту удалять свои сообщения в этой переписке."
CHAT_TOOLS_UNDONE = "Последнее действие отменено."
CHAT_TOOLS_SPAM_USAGE = (
    "Для теста напишите {prefix}spam 3 Тест или ответьте на своё вложение командой {prefix}spam 3. От 2 до 5 повторов."
)
CHAT_TOOLS_SPAM_WAIT = "Следующий тест можно запустить через {seconds} с."
CHAT_TOOLS_RANDOM_USAGE = "Укажите два целых числа от меньшего к большему: {prefix}random 1 100."
CHAT_TOOLS_ASCII_USAGE = "Введите короткий текст: {prefix}ascii Привет или {prefix}ascii --style dots Привет."
CHAT_TOOLS_BUSY = "Слишком много активных команд. Подождите или напишите {prefix}stop."
CHAT_TOOLS_TIMEOUT = "Команда не успела начаться. Попробуйте ещё раз."
CHAT_TOOLS_UNCONFIRMED = "Нет подтверждения результата. Проверьте чат перед повтором."
CHAT_TOOLS_TELEGRAM_REJECTED = "Telegram не принял это действие."
CHAT_TOOLS_FAILED = "Не удалось выполнить команду."

TELEGRAM_EN.update(
    {
        "CONFIG_CHAT_TOOLS": "Check CHAT_TOOLS_OWNER_IDS, the test allowlist and the prefix (., !, ~, ;).",
        "CHAT_TOOLS_HELP": "ThreadDock Chat Tools\n\n{prefix}status: modes and jobs in this chat.\n{prefix}mute 30m / {prefix}unmute: pause or resume automatic replies.\n{prefix}stop: cancel current tools.\n{prefix}undo: undo the last reversible action.\n{prefix}random 1 100: pick a number.\n{prefix}ascii Hello: build text art.\n{prefix}echo on / {prefix}spam 3 Test: only in the enabled private bot chat.\n\nMedia: put the command in a caption or reply to a message.\n{commands}",
        "CHAT_TOOLS_SOURCE_RESTRICTED": "This tool cannot use protected, disappearing, or external attachments.",
        "CHAT_TOOLS_HELP_UNKNOWN": "Unknown command. Use {prefix}help.",
        "CHAT_TOOLS_HELP_EXAMPLE": "Example: {example}",
        "CHAT_TOOLS_NO_ARGUMENTS": "Use {prefix}{command} without arguments.",
        "CHAT_TOOLS_TEST_CHAT": "This test is only available in the enabled private bot chat.",
        "CHAT_TOOLS_TEST_SOURCE": "Use your own ordinary message from this chat for the test.",
        "CHAT_TOOLS_TEST_MUTED": "Test replies are paused. Use {prefix}unmute.",
        "CHAT_TOOLS_ECHO_ON": "Echo is on. The bot will repeat ordinary messages in this private chat.",
        "CHAT_TOOLS_ECHO_OFF": "Echo is off.",
        "CHAT_TOOLS_ECHO_USAGE": "Use {prefix}echo on or {prefix}echo off.",
        "CHAT_TOOLS_MUTE_USAGE": "Specify up to 24 hours, for example {prefix}mute 30m.",
        "CHAT_TOOLS_MUTED": "Automatic replies in this chat are paused for {seconds}s. Manual commands still work.",
        "CHAT_TOOLS_UNMUTED": "Automatic replies can resume in this chat.",
        "CHAT_TOOLS_STATUS": "Echo: {echo}. Pause: {muted}s. Waiting: {waiting}. Running: {active}.",
        "CHAT_TOOLS_ON": "on",
        "CHAT_TOOLS_OFF": "off",
        "CHAT_TOOLS_STOPPED": "Echo is off. Tasks cancelled in this chat: {count}. A send already in progress may still finish.",
        "CHAT_TOOLS_UNDO_EMPTY": "There is no recent action to undo.",
        "CHAT_TOOLS_UNDO_RIGHT": "Telegram does not let the bot delete its own messages in this chat.",
        "CHAT_TOOLS_UNDONE": "The last action was undone.",
        "CHAT_TOOLS_SPAM_USAGE": "Run {prefix}spam 3 Test or reply to your own attachment with {prefix}spam 3. Choose 2 to 5 repeats.",
        "CHAT_TOOLS_SPAM_WAIT": "You can start another test in {seconds}s.",
        "CHAT_TOOLS_RANDOM_USAGE": "Give two integers, from low to high: {prefix}random 1 100.",
        "CHAT_TOOLS_ASCII_USAGE": "Give a short text: {prefix}ascii Hello or {prefix}ascii --style dots Hello.",
        "CHAT_TOOLS_BUSY": "Too many active tools. Wait or use {prefix}stop.",
        "CHAT_TOOLS_TIMEOUT": "The tool did not start in time. Try again.",
        "CHAT_TOOLS_UNCONFIRMED": "The result was not confirmed. Check this chat before retrying.",
        "CHAT_TOOLS_TELEGRAM_REJECTED": "Telegram rejected this action.",
        "CHAT_TOOLS_FAILED": "Couldn’t complete the command.",
    }
)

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
