// User-facing Mini App copy and HTML templates.
// {{0}}, {{1}}, ... are already escaped values supplied by the rendering code.
const RU = {
  "NOTIFY_DELETIONS": "Об удалениях",
  "NOTIFY_EDITS": "О правках",
  "NOTIFY_KEYWORDS": "О ключевых словах",

  "VAULT_NOT_PRIVATE": "В группе-хранилище могут быть только ты и бот.",
  "VAULT_REQUIREMENTS": "Выбери закрытую группу с темами для себя и бота.",

  "SIGN_IN_AGAIN": "Открой архив заново из Telegram.",
  "ACCESS_DENIED": "Действие недоступно.",
  "ITEM_NOT_FOUND": "Запись или файл недоступны.",
  "TRY_LATER": "Слишком много попыток. Попробуй позже.",
  "PIN_INCORRECT": "Неверный PIN.",
  "PIN_LENGTH": "PIN должен содержать 6–12 цифр.",
  "REMOTE_MEDIA": "Этот файл можно получить в Telegram.",
  "INVALID_DETAILS": "Проверь данные и попробуй снова.",
  "CHECK_TELEGRAM_FIRST": "Сначала проверь личный чат с ботом.",
  "MESSAGE_FORMS": {
    "one": "сообщение",
    "few": "сообщения",
    "many": "сообщений",
    "other": "сообщения",
  },

  "CANCEL": "Отмена",
  "SENDING_FILE": "Отправляем файл…",
  "PREPARING_EXPORT": "Готовим экспорт…",
  "PREPARING_GROUP_PICKER": "Отправляем приглашение в Telegram…",
  "SAVING_FILE": "Сохраняем файл…",
  "EXPORT_PARTIAL":
    "Отправлена только часть экспорта. Проверь личный чат с ботом.",
  "EXPORT_FAILED":
    "Не удалось отправить экспорт целиком. Проверь личный чат с ботом.",
  "TASK_DELIVERY_UNCERTAIN":
    "Отправка не подтверждена. Проверь личный чат с ботом.",
  "TASK_SUPERSEDED": "Этот запрос заменён более новым.",
  "TASK_STATUS_UNKNOWN":
    "Не удалось проверить результат. Проверь личный чат с ботом или обнови экран.",
  "MEDIA_COPY_UNAVAILABLE": "Сохранённая копия файла недоступна.",

  "INSIGHT_WEEKDAYS": ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"],
  "INSIGHT_MEDIA_NAMES": {
    "photo": "Фото",
    "video": "Видео",
    "voice": "Голосовые",
    "audio": "Аудио",
    "document": "Документы",
    "animation": "Анимации",
    "sticker": "Стикеры",
    "video_note": "Видеосообщения",
  },
  "INSIGHT_EVENT_NAMES": {
    "edited": "Правки",
    "deleted": "Удаления",
    "unknown_deleted": "Удаления без содержимого",
    "keyword": "Ключевые слова",
    "profile": "Изменения профиля",
    "reply_media": "Исчезающие вложения",
  },
  "INSIGHT_SCOPE":
    "Только разрешённые личные чаты и сообщения, полученные после подключения бота. История до подключения и статусы онлайн недоступны. Удаление истории и исключения влияют на полноту статистики. Числа вложений учитывают ссылки Telegram, а не только скачанные файлы.",
  "INSIGHT_ACTIVE_DAYS": "Активных дней",
  "INSIGHT_STREAK": "Максимальная серия",
  "INSIGHT_CHARACTERS": "Символов",
  "INSIGHT_MEAN_LENGTH": "Средняя длина сообщения",
  "INSIGHT_LONGEST": "Максимальная длина",
  "INSIGHT_LINKS": "Сообщений с веб-ссылками",
  "INSIGHT_REPLIES": "Ответов с цитатой",
  "INSIGHT_EDIT_EVENTS": "Всего правок за период",
  "INSIGHT_HOURS": "По часам",
  "INSIGHT_DAYS": "По дням недели",
  "INSIGHT_CHATS": "Самые активные чаты",
  "INSIGHT_MEDIA": "Виды вложений",
  "INSIGHT_EVENTS": "События за период",
  "INSIGHT_RESPONSE": "Время ответа по направлениям",
  "INSIGHT_RESPONSE_METHOD":
    "Оценка по сменам направления соседних сообщений в одном чате. Паузы от 24 часов исключены; это не время прочтения. P90 — время, в которое укладываются 90% таких ответов.",
  "INSIGHT_COMPARISON": "Сообщения: прошлый равный период → выбранный",
  "INSIGHT_TEN_YEARS": "10 лет",
  "INSIGHT_DATE_PAIR": "Укажи обе границы периода.",
  "FILTERS": "Фильтры",
  "SEARCH": "Поиск",
  "DISAPPEARING": "Исчезающие",
  "TODAY": "Сегодня",
  "YESTERDAY": "Вчера",
  "RECEIVED": "Получено",
  "LAST_EDIT": "Последняя правка",
  "DELETED_AT": "Удалено",
  "EDIT_HISTORY": "История правок",
  "BEFORE": "было",
  "AFTER": "стало",
  "ARCHIVE_COPY_NOTE":
    "Удаление записи не затрагивает исходное сообщение у собеседника.",
  "PROTECTED_ATTACHMENTS": "Защищённые",
  "PROTECTED_ATTACHMENT": "Защищённое вложение",
  "PREVIOUS_UNAVAILABLE": "Исходная версия недоступна",
  "VAULT_DELETION_STATUS":
    "Копии в хранилище: в очереди — {{0}}, требуют ручного удаления — {{1}}",
  "OPERATOR_QUEUE": "Очередь",
  "OPERATOR_FILES": "Локальные вложения",
  "OPERATOR_CLEANUP": "Удаление Telegram-копий",
  "OPERATOR_TASK_HEADERS": [
    "Операция",
    "Статус",
    "Количество",
    "Попыток",
    "Возраст, с",
  ],
  "OPERATOR_MEDIA_HEADERS": ["Статус", "Количество", "Байт"],
  "OPERATOR_CLEANUP_HEADERS": ["Статус", "Количество"],
  "MEDIA_POLICY":
    "Бот сохраняет исходный текст для обнаружения правок и удалений. Обычные вложения могут храниться во временном кеше до 72 часов. В ленте, галерее и экспорте появляются архивные события и их вложения.",
  "REPLY_MEDIA": "Исчезающее вложение",
  "LOCK_APP": "Заблокировать",
  "ARCHIVE_DESCRIPTION": "Удалённые и изменённые сообщения",
  "PROTECTED_FILE": "Защищённое вложение",
  "DELETE_RECORD": "Удалить из архива",
  "TRIGGERS_HELP": "Как работает архив",
  "TRIGGERS_DESCRIPTION":
    "Бот сообщает о правках, удалениях и совпадениях ключевых слов. Слова-исключения отключают совпадения. /optout в боте запрещает сохранять твои сообщения.",
  "REPLY_MEDIA_HELP":
    "Telegram может скрыть исчезающее вложение. Если Telegram прислал файл в ответе, бот запрашивает копию сразу.",
  "OPERATION_ID": "Код операции {{0}}",

  "OPEN_THIS_APP_USING_THE_BUTTON_IN_THREADDOCK":
    "Открой приложение кнопкой в боте ThreadDock.",
  "SECURE_TELEGRAM_SIGN_IN": "Вход через Telegram",
  "YOUR_ARCHIVE_IS_LOCKED": "Архив заблокирован",
  "ENTER_YOUR_PIN_TO_CONTINUE": "Введи PIN, чтобы продолжить.",
  "UNLOCK": "Разблокировать",
  "USE_BIOMETRICS": "Войти по биометрии",
  "ACTIVITY": "Лента",
  "CHATS": "Переписки",
  "MEDIA": "Медиа",
  "STATISTICS": "Статистика",
  "SETTINGS": "Настройки",
  "ARCHIVE": "Архив",
  "YOUR_ARCHIVE": "Твой архив",
  "REFRESH": "Обновить",
  "EXPORT": "Экспорт",
  "OWNER_ACCESS": "Отдельный доступ по владельцу",
  "SAVED_SINCE_CONNECTION": "Сохранено с момента подключения",
  "ARCHIVE_PAUSED": "Архив на паузе",
  "CONNECT_YOUR_HISTORY": "Архив выключен",
  "PAUSED_DESCRIPTION":
    "Новые сообщения не сохраняются. Уже сохранённое остаётся доступно.",
  "ENABLE_DESCRIPTION":
    "Включи архив и выбери разрешённые переписки в настройках Telegram Business.",
  "SET_UP": "Настроить",
  "MESSAGES": "Всего сообщений",
  "DELETED": "Удалено",
  "EDITED": "Изменено",
  "FAVORITES": "Избранное",
  "IN_THE_LAST_30_DAYS": "за последние 30 дней",
  "NO_MESSAGES": "Нет сохранённых сообщений",
  "ALL": "Все",
  "DELETIONS": "Удалённые",
  "EDITS": "Изменённые",
  "ALL_EVENTS": "Все",
  "KEYWORDS": "Ключевые слова",
  "SEARCH_YOUR_ARCHIVE": "Поиск по архиву",
  "NOTHING_HERE_YET": "Нет событий",
  "EVENTS_APPEAR_AFTER_THE_BOT_RECEIVES_MESSAGES_FROM_CONNECTED_CHATS":
    "Здесь появятся удаления и правки сообщений, полученных после включения архива.",
  "LOAD_MORE": "Загрузить ещё",
  "MESSAGE_EDITED": "Сообщение изменено",
  "MESSAGE_DELETED": "Сообщение удалено",
  "NEW_MESSAGE": "Новое сообщение",
  "KEYWORD_MATCH": "Ключевое слово",
  "PROFILE_CHANGED": "Изменён профиль",
  "SEARCH_RESULTS": "Результаты поиска",
  "CONVERSATION": "Переписка",
  "UNKNOWN_MESSAGE": "Бот не успел получить содержимое сообщения.",
  "PROFILE_UPDATE": "Обновлены имя или username собеседника.",
  "SERVICE_MESSAGE": "Сообщение",
  "OPEN_CHAT": "Открыть переписку",
  "VERSION_HISTORY": "История версий",
  "EVENT_FEED": "Лента",
  "NO_RESULTS": "Ничего не найдено",
  "TRY_ANOTHER_WORD_OR_FILTER": "Попробуй другое слово или фильтр.",
  "MEDIA_FILE": "Вложение",
  "REPLY": "Ответить",
  "MESSAGE_UNIT": " сообщений",
  "SAVED": "Сохранено",
  "IN_TELEGRAM": "В Telegram",
  "SEND_TO_TELEGRAM": "Получить в Telegram",
  "EMPTY_MEDIA": "Здесь будут удалённые, изменённые и исчезающие вложения.",
  "RENDERGALLERY_TEMPLATE":
    '<section class="panel"><div class="panel-header"><h2>{{0}}</h2><small>Фото, видео, документы и голосовые</small></div><div class="gallery">{{1}}</div>{{2}}{{3}}</section>',
  "ACTIVITYCHART_TEMPLATE":
    '<svg viewBox="0 0 600 180" class="line-chart" role="img" aria-label="Активность сообщений"><path class="chart-grid" d="M25 20H575M25 82H575M25 145H575"/><polyline class="chart-line" points="{{0}}"/><text class="chart-label" x="25" y="173">{{1}}</text><text class="chart-label" x="490" y="173">{{2}}</text></svg>',
  "MONDAY": "Пн",
  "TUESDAY": "Вт",
  "WEDNESDAY": "Ср",
  "THURSDAY": "Чт",
  "FRIDAY": "Пт",
  "SATURDAY": "Сб",
  "SUNDAY": "Вс",
  "PERIOD": "Период",
  "DAILY_ACTIVITY": "Активность по дням",
  "TIME_BEFORE_DELETION": "Как быстро удаляют",
  "DELAY_MINUTE": "До минуты",
  "DELAY_HOUR": "От минуты до часа",
  "DELAY_DAY": "От часа до суток",
  "DELAY_WEEK": "От суток до недели",
  "DELAY_LONGER": "От недели",
  "ACTIVITY_HEATMAP": "Активность по часам",
  "MEDIAN_REPLY_TIME": "Медианное время ответа",
  "MINUTE_UNIT": " мин",
  "SAMPLE_NOTICE": " · анализ выборки ",
  "FREQUENT_WORDS_IN_DELETED_MESSAGES":
    "Частые слова в сохранившихся удалённых сообщениях",
  "INSUFFICIENT_DATA": '<p class="muted">Пока недостаточно данных.</p>',
  "INCOMING": "Входящие",
  "OUTGOING": "Исходящие",
  "RENDERSTATS_TEMPLATE":
    '{{0}}<div class="top-actions"><label class="field">{{1}}<select id="stats-days"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option><option value="365">365 дней</option></select></label><label class="field">С<input type="date" id="stats-start"></label><label class="field">По<input type="date" id="stats-end"></label><button class="button" data-action="stats-period">{{2}}</button></div><div class="analytics-grid"><section class="panel"><div class="panel-header"><h2>{{3}}</h2><span class="badge purple">{{4}}</span></div><div class="chart-wrap">{{5}}</div></section><section class="panel"><div class="panel-header"><h2>{{6}}</h2></div><div class="chart-wrap bar-list">{{7}}</div></section><section class="panel wide"><div class="panel-header"><h2>{{8}}</h2><small>По твоему часовому поясу</small></div><div class="chart-wrap"><div class="heatmap"><span></span>{{9}}{{10}}</div><p class="chart-note">{{11}}: {{12}} · {{13}} переходов между собеседниками{{14}}</p></div></section><section class="panel"><div class="panel-header"><h2>{{15}}</h2></div><div class="word-cloud">{{16}}</div></section><section class="panel"><div class="panel-header"><h2>Баланс переписки</h2></div><div class="chart-wrap bar-list">{{17}}</div></section></div>',
  "ARCHIVING": "Сохранение",
  "CONNECTION_ACTIVE": "Telegram-подключение активно",
  "CONNECTION_MISSING": "Telegram Business ещё не подключён",
  "ENABLE_ARCHIVE": "Включить архив",
  "PAUSE": "Пауза",
  "RETENTION": "Срок хранения",
  "FOREVER": "Бессрочно",
  "30_DAYS": "30 дней",
  "90_DAYS": "90 дней",
  "ONE_YEAR": "Год",
  "DELETE_AFTER_DISCONNECT": "Удалять после отключения",
  "DISCONNECT_RETENTION": "Через 7 дней после отключения Business-соединения.",
  "MARK_MESSAGES_READ": "Помечать прочитанными",
  "DO_NOT_MARK_READ": "Без прочтения",
  "ALL_CHATS": "Все чаты",
  "SELECTED_CHATS": "Выбранные чаты",
  "SAVE": "Сохранить",
  "NOTIFICATIONS": "Уведомления",
  "HIDE_MESSAGE_TEXT_IN_NOTIFICATIONS": "Скрывать текст уведомлений",
  "WHOLE_WORDS": "Только целые слова",
  "PRIVACY_AND_SECURITY": "Приватность и защита",
  "LANGUAGE": "Язык",
  "THEME": "Тема",
  "SYSTEM": "Системная",
  "LIGHT": "Светлая",
  "DARK": "Тёмная",
  "AUTO_LOCK": "Автоблокировка",
  "RENDERSETTINGS_TEMPLATE": '<option value="{{0}}" {{1}}>{{2}} мин</option>',
  "CHANGE_PIN": "Изменить PIN",
  "SET_PIN": "Установить PIN",
  "BIOMETRIC_UNLOCK": "Вход по биометрии",
  "ARCHIVE_GROUP": "Группа-хранилище",
  "VAULT_CONNECTED": "Подключена · ",
  "VAULT_MISSING": "Группа не подключена",
  "CHOOSE_A_GROUP": "Выбрать группу",
  "YOUR_DATA": "Управление данными",
  "DELETE_ALL_ARCHIVE_DATA": "Удалить архив",
  "CLEAR_ARCHIVE_HISTORY": "Очистить историю",
  "RESET_STATISTICS": "Сбросить статистику",
  "STATISTICS_RESET_DONE": "Статистика сброшена.",
  "STATISTICS_MANAGEMENT":
    '<section class="panel setting-card"><h2>{{0}}</h2><p class="description">{{1}}</p><div class="setting-footer"><button class="button danger" data-action="delete-stats">{{2}}</button></div></section>',
  "STATISTICS_MANAGEMENT_HINT":
    "Очистка истории сохраняет счётчики сообщений и вложений по типам.",
  "CLEAR_HISTORY_HINT":
    "Переписки, версии и локальные файлы будут очищены. Счётчики, настройки и подключения сохранятся.",
  "RESET_STATISTICS_HINT":
    "Счётчики начнутся заново с новых сообщений. Переписки и вложения останутся доступными.",
  "VAULT_DELETION_HINT":
    "Бот попробует удалить известные копии в группе-хранилище. Telegram может отказать, например если прошло более 48 часов. Старые копии, уведомления, экспорты и резервные копии могут потребовать ручного удаления.",
  "OPERATOR_CARD":
    '<section class="panel setting-card"><h2>Оператор</h2><p class="description">Состояние служб и коды ошибок, без чужих переписок.</p><button class="button" data-action="operator">Состояние инстанса</button></section>',
  "RENDERSETTINGS_TEMPLATE_2":
    '<div class="settings-grid"><form class="panel setting-card" id="storage-form"><h2>{{0}}</h2><p class="description">Сохраняются разрешённые переписки, которые бот получает после подключения. История до подключения недоступна.</p><div class="status-line"><span class="status-light {{1}}"></span>{{2}}</div>{{3}}{{4}}<label class="consent"><input type="checkbox" name="consent" {{5}}>Подтверждаю сохранение доступных боту переписок на сервере ThreadDock. Каждый пользователь видит только свои данные.</label><label class="setting-row"><span>{{6}}<small>Избранное не удаляется автоматически. Статистика сохраняется после очистки.</small></span><select name="retention_days">{{7}}</select></label>{{8}}<label class="setting-row"><span>{{9}}<small>Нужно отдельное право Telegram.</small></span><select name="read_mode">{{10}}</select></label><div class="setting-footer"><button class="button primary">{{11}}</button></div></form><form class="panel setting-card" id="notification-form"><h2>{{12}}</h2><p class="description">Бот сообщает о событиях в личном чате. Серии удалений объединяются, текст по умолчанию скрыт.</p>{{13}}{{14}}{{15}}{{16}}{{17}}<div class="two-fields"><label class="field">Тишина с<input type="time" name="quiet_start" value="{{18}}"></label><label class="field">До<input type="time" name="quiet_end" value="{{19}}"></label></div><label class="field">Смещение часового пояса, минут<input type="number" min="-840" max="840" name="utc_offset" value="{{20}}"></label><div class="setting-footer"><button class="button primary">{{21}}</button></div></form><form class="panel setting-card" id="keyword-form"><h2>{{22}}</h2><p class="description">Пиши слова через запятую. Исключение отменяет срабатывание для всего сообщения.</p><label class="field">Отслеживать<textarea name="keywords">{{23}}</textarea></label><label class="field">Слова-исключения<textarea name="exclusions">{{24}}</textarea></label>{{25}}<div class="setting-footer"><button class="button primary">{{26}}</button></div></form><section class="panel setting-card"><h2>{{27}}</h2><p class="description">PIN блокирует приложение и API. Биометрия хранит ключ в защищённом хранилище Telegram. Это не сквозное шифрование базы.</p><label class="setting-row"><span>{{28}}</span><select id="language"><option value="ru" {{29}}>Русский</option><option value="en" {{30}}>Английский</option></select></label><label class="setting-row"><span>{{31}}</span><select id="theme">{{32}}</select></label><label class="setting-row"><span>{{33}}</span><select id="auto-lock">{{34}}</select></label><div class="setting-footer"><button class="button" data-action="pin">{{35}}{{36}}</button><button class="button subtle" data-action="enroll-bio">{{37}}</button></div></section><section class="panel setting-card"><h2>{{38}}</h2><p class="description">Личная закрытая группа с темами: только ты и бот. Здесь сохраняются файлы, в том числе слишком большие для просмотра в приложении. У каждого собеседника своя тема.</p><div class="status-line"><span class="status-light {{39}}"></span>{{40}}</div><div class="setting-footer"><button class="button" data-action="vault-request">{{41}}</button><button class="button subtle" data-action="vault-id">По ID</button></div></section><section class="panel setting-card danger-card"><h2>{{42}}</h2><p class="description">Экспорт ZIP содержит записи, сохранённые вложения и манифест.</p><div class="setting-footer"><button class="button" data-action="export">{{43}}</button><button class="button" data-action="delete-history">{{46}}</button><button class="button danger" data-action="delete-all">{{44}}</button></div></section>{{45}}</div>',
  "CLOSE": "Закрыть",
  "ORIGINAL": "Оригинал",
  "VERSION_PREFIX": "Версия ",
  "UNKNOWN_CONTENT": "<p>Содержимое сообщения не было доступно боту.</p>",
  "THE_FILE_WILL_ARRIVE_IN_YOUR_PRIVATE_BOT_CHAT":
    "Файл придёт в личный чат с ботом.",
  "FORMAT": "Формат",
  "EXPORTMODAL_TEMPLATE":
    '<form id="export-form"><p>{{0}}</p><label class="field">{{1}}<select name="format"><option value="json">JSON · все версии</option><option value="csv">CSV · таблица</option><option value="md">Markdown</option><option value="html">HTML · для браузера</option></select></label><label class="field">{{2}}<select name="chat_id"><option value="0">Все переписки</option>{{3}}</select></label><button class="button primary" type="submit">{{4}}</button></form>',
  "CURRENT_PIN_FIELD":
    '<label class="field">Текущий PIN<input type="password" inputmode="numeric" name="current_pin" autocomplete="off" minlength="6" maxlength="12" required></label>',
  "REMOVE_PIN_HINT": "Пустой новый PIN отключает замок.",
  "PINMODAL_TEMPLATE":
    '<form id="pin-form"><p>PIN содержит 6–12 цифр. При смене PIN другие сессии и биометрические ключи будут отозваны.</p>{{0}}<label class="field">Новый PIN<input type="password" inputmode="numeric" name="new_pin" autocomplete="off" minlength="6" maxlength="12" {{1}}></label><label class="field">Повтор нового PIN<input type="password" inputmode="numeric" name="confirm_pin" autocomplete="off" minlength="6" maxlength="12"></label><p>{{2}}</p><button class="button primary">{{3}}</button></form>',
  "DELETE_ARCHIVE": "Удалить архив",
  "DELETE_CHAT_HISTORY": "Удалить историю переписки",
  "HISTORY_CLEARED": "История архива очищена.",
  "RECORD_DELETED": "Запись удалена из архива.",
  "CHAT_HISTORY_DELETED": "Выбранная история переписки удалена.",
  "DELETION_REFRESH_FAILED":
    "Удаление выполнено. Обнови экран, чтобы увидеть изменения.",
  "PERMANENT_DELETION": "Удаление без восстановления",
  "DELETE_ACCOUNT_HINT":
    "Будут удалены все твои переписки, версии, события, локальные файлы, статистика, PIN и сессии. Архив выключится.",
  "DELETE_MESSAGE_HINT":
    "Запись и её версии будут удалены из архива. Сообщение в Telegram и статистика сохранятся.",
  "DELETE_CHAT_HINT":
    "История за выбранный период будет удалена из архива. Переписка в Telegram и статистика сохранятся.",
  "DELETE_CHAT_OPTIONS":
    '<label class="field">Период<select name="days"><option value="0">Вся история</option><option value="1">Последние 24 часа</option><option value="3">Последние 3 дня</option></select></label><label class="consent"><input type="checkbox" name="exclude">Не сохранять новые сообщения этой переписки</label>',
  "CONTINUE": "Продолжить",
  "DELETEMODAL_TEMPLATE":
    '<form id="delete-form" data-kind="{{0}}" data-message="{{1}}"><p>{{2}}</p>{{5}}{{3}}<div class="setting-footer"><button class="button subtle" type="button" data-action="close-modal" autofocus>{{6}}</button><button class="button danger" type="submit">{{4}}</button></div></form>',
  "REINCLUDE_CHAT":
    '<label class="setting-row">Снова включить сохранение<input type="checkbox" name="include"></label>',
  "CHATSETTINGS_TEMPLATE":
    '<form id="chat-settings-form"><h3>{{0}}</h3><label class="setting-row">Тишина в этой переписке<input type="checkbox" name="muted" {{1}}></label><label class="setting-row">Помечать прочитанным в режиме «Выбранные»<input type="checkbox" name="mark_read" {{2}}></label>{{3}}<div class="setting-footer"><button class="button primary">{{4}}</button></div></form>',
  "CHATSETTINGS_TEMPLATE_2":
    '<button class="button danger" data-action="delete-chat">Удалить историю переписки</button>',
  "MEDIA_UNAVAILABLE": "Медиа недоступно.",
  "REMOTE_FILE": "<p>Этот файл можно получить в Telegram.</p>",
  "PREVIEWMEDIA_TEMPLATE":
    '<button class="button primary" data-action="send-media" data-id="{{0}}">{{1}}</button><button class="button" data-action="retry-media" data-id="{{2}}">Повторить сохранение</button>',
  "RETRY_MEDIA_SAVE":
    '<button class="button" data-action="retry-media" data-id="{{0}}">{{1}}</button>',
  "RETRY_SAVING": "Повторить сохранение",
  "EPHEMERAL_COPY_MISSING": "Для отправки нужна сохранённая копия.",
  "SEND_RETRY_TITLE": "Повторная отправка",
  "OPEN_BOT_CHAT": "Открыть чат с ботом",
  "SEND_RETRY_FORM":
    '<form id="send-retry-form" data-media="{{0}}" data-task="{{1}}" data-created="{{2}}"><p>Telegram не подтвердил предыдущую отправку. Проверь личный чат с ботом.</p>{{3}}<label class="consent"><input type="checkbox" name="checked_chat" required>Я проверил чат, файла там нет.</label><button class="button primary" type="submit">Отправить ещё раз</button></form>',
  "TASK_FAILED": "Не удалось выполнить запрос.",
  "ACTION_FAILED": "Не удалось выполнить действие.",
  "BIOMETRIC_CLIENT_REQUIRED":
    "Биометрия доступна внутри поддерживаемого клиента Telegram.",
  "BIOMETRIC_UNAVAILABLE": "На этом устройстве биометрия недоступна.",
  "BIOMETRIC_ENROLL_REASON": "Разблокировка твоего архива ThreadDock",
  "BIOMETRIC_PERMISSION_DENIED": "Доступ к биометрии не выдан.",
  "BIOMETRIC_ENROLLED": "Биометрия подключена.",
  "BIOMETRIC_STORE_FAILED": "Ключ не удалось сохранить.",
  "BIOMETRIC_UNLOCK_REASON": "Разблокировать архив ThreadDock",
  "BIOMETRIC_FAILED": "Биометрия не подтверждена.",
  "VAULT_FORM":
    '<form id="vault-form"><p>Укажи ID закрытой группы с темами. В ней должны быть только ты и бот с управлением темами.</p><label class="field">ID группы<input name="chat_id" placeholder="-100…" required pattern="-[0-9]+"></label><button class="button primary">Подключить</button></form>',
  "OPERATOR": "Оператор",
  "TEXT_TEMPLATE":
    '<p>Пользователей: {{0}} · Сообщений: {{1}}</p><table class="table"><tr><th>Код</th><th>Количество</th></tr>{{2}}</table>',
  "PIN_MISMATCH": "Новые PIN-коды не совпадают.",
  "SETTINGS_SAVED": "Настройки сохранены",
  "CONSENT_REQUIRED": "Подтверди сохранение разрешённых переписок.",
  "ARCHIVE_DELETED": "Архив удалён. Закрой и заново открой приложение.",
  "PAGE_TITLE": "Архив ThreadDock",
  "LOADING": "Загрузка",
  "DETAILS": "Подробности",
};

const EN = {
  "NOTIFY_DELETIONS": "Deletion notices",
  "NOTIFY_EDITS": "Edit notices",
  "NOTIFY_KEYWORDS": "Keyword notices",

  "VAULT_NOT_PRIVATE": "The storage group must contain only you and the bot.",
  "VAULT_REQUIREMENTS":
    "Choose a private group with topics for you and the bot.",

  "SIGN_IN_AGAIN": "Reopen the archive from Telegram.",
  "ACCESS_DENIED": "You don’t have access to this action.",
  "ITEM_NOT_FOUND": "The record or attachment is unavailable.",
  "TRY_LATER": "Too many attempts. Try again later.",
  "PIN_INCORRECT": "Incorrect PIN.",
  "PIN_LENGTH": "Use a PIN with 6–12 digits.",
  "REMOTE_MEDIA": "This attachment can be sent to Telegram.",
  "INVALID_DETAILS": "Check the details and try again.",
  "CHECK_TELEGRAM_FIRST": "Check your private chat with the bot first.",
  "MESSAGE_FORMS": { "one": "message", "other": "messages" },

  "CANCEL": "Cancel",
  "SENDING_FILE": "Sending file…",
  "PREPARING_EXPORT": "Preparing export…",
  "PREPARING_GROUP_PICKER": "Sending the group picker to Telegram…",
  "SAVING_FILE": "Saving file…",
  "EXPORT_PARTIAL":
    "Only part of the export was sent. Check your private chat with the bot.",
  "EXPORT_FAILED":
    "The full export could not be sent. Check your private chat with the bot.",
  "TASK_DELIVERY_UNCERTAIN":
    "Delivery is unconfirmed. Check your private chat with the bot.",
  "TASK_SUPERSEDED": "A newer request replaced this one.",
  "TASK_STATUS_UNKNOWN":
    "Could not check the result. Check your private chat with the bot or refresh the screen.",
  "MEDIA_COPY_UNAVAILABLE": "The saved copy is unavailable.",
  "INSIGHT_WEEKDAYS": [
    "Mon",
    "Tue",
    "Wed",
    "Thu",
    "Fri",
    "Sat",
    "Sun",
  ],
  "INSIGHT_MEDIA_NAMES": {
    "photo": "Photos",
    "video": "Videos",
    "voice": "Voice messages",
    "audio": "Audio",
    "document": "Documents",
    "animation": "Animations",
    "sticker": "Stickers",
    "video_note": "Video messages",
  },
  "INSIGHT_EVENT_NAMES": {
    "edited": "Edits",
    "deleted": "Deletions",
    "unknown_deleted": "Deletions without content",
    "keyword": "Keyword matches",
    "profile": "Profile changes",
    "reply_media": "Disappearing attachments",
  },
  "INSIGHT_SCOPE":
    "Statistics cover permitted private conversations after connection. Earlier history and online status are unavailable. Deletion and exclusions can affect results. Attachment counts include Telegram file references.",
  "INSIGHT_ACTIVE_DAYS": "Active days",
  "INSIGHT_STREAK": "Longest streak",
  "INSIGHT_CHARACTERS": "Characters",
  "INSIGHT_MEAN_LENGTH": "Average message length",
  "INSIGHT_LONGEST": "Longest message",
  "INSIGHT_LINKS": "Messages with links",
  "INSIGHT_REPLIES": "Quoted replies",
  "INSIGHT_EDIT_EVENTS": "Edits in this period",
  "INSIGHT_HOURS": "By hour",
  "INSIGHT_DAYS": "By day of week",
  "INSIGHT_CHATS": "Most active conversations",
  "INSIGHT_MEDIA": "Attachment types",
  "INSIGHT_EVENTS": "Events in this period",
  "INSIGHT_RESPONSE": "Reply times by direction",
  "INSIGHT_RESPONSE_METHOD":
    "Estimated when the speaker changes between consecutive messages in a conversation. Gaps of 24 hours or more are excluded. P90 is the time within which 90% of these replies arrived.",
  "INSIGHT_COMPARISON": "Messages: previous period → selected period",
  "INSIGHT_TEN_YEARS": "10 years",
  "INSIGHT_DATE_PAIR": "Choose both dates.",
  "FILTERS": "Filters",
  "SEARCH": "Search",
  "DISAPPEARING": "Disappearing",
  "TODAY": "Today",
  "YESTERDAY": "Yesterday",
  "RECEIVED": "Received",
  "LAST_EDIT": "Last edit",
  "DELETED_AT": "Deleted",
  "EDIT_HISTORY": "Edit history",
  "BEFORE": "Before",
  "AFTER": "After",
  "ARCHIVE_COPY_NOTE":
    "Deleting the archive record leaves the original Telegram message in place.",
  "PROTECTED_ATTACHMENTS": "Protected",
  "PROTECTED_ATTACHMENT": "Protected attachment",
  "PREVIOUS_UNAVAILABLE": "Previous version unavailable",
  "VAULT_DELETION_STATUS":
    "Telegram copies awaiting deletion: {{0}}. Copies to remove manually: {{1}}.",
  "OPERATOR_QUEUE": "Queue",
  "OPERATOR_FILES": "Local attachments",
  "OPERATOR_CLEANUP": "Telegram copy removal",
  "OPERATOR_TASK_HEADERS": [
    "Operation",
    "Status",
    "Count",
    "Attempts",
    "Age, s",
  ],
  "OPERATOR_MEDIA_HEADERS": [
    "Status",
    "Count",
    "Bytes",
  ],
  "OPERATOR_CLEANUP_HEADERS": [
    "Status",
    "Count",
  ],
  "MEDIA_POLICY":
    "The bot stores original text to identify edits and deletions. The temporary cache can hold regular attachments for up to 72 hours. The feed, gallery and export include archived events and their attachments.",
  "REPLY_MEDIA": "Disappearing attachment",
  "LOCK_APP": "Lock",
  "ARCHIVE_DESCRIPTION": "Deleted and edited messages",
  "PROTECTED_FILE": "Protected attachment",
  "DELETE_RECORD": "Delete from archive",
  "TRIGGERS_HELP": "How the archive works",
  "TRIGGERS_DESCRIPTION":
    "The bot sends notices for edits, deletions and keyword matches. Excluded words suppress keyword notices. Use /optout in the bot to prevent archiving your messages.",
  "REPLY_MEDIA_HELP":
    "Telegram may withhold view-once attachments. The bot requests an attachment when Telegram includes it in a reply. Copies are unavailable if Telegram withholds the file.",
  "OPERATION_ID": "Support code {{0}}",
  "OPEN_THIS_APP_USING_THE_BUTTON_IN_THREADDOCK":
    "Open this app using the button in ThreadDock.",
  "SECURE_TELEGRAM_SIGN_IN": "Sign in with Telegram",
  "YOUR_ARCHIVE_IS_LOCKED": "Archive locked",
  "ENTER_YOUR_PIN_TO_CONTINUE": "Enter your PIN to continue.",
  "UNLOCK": "Unlock",
  "USE_BIOMETRICS": "Use biometrics",
  "ACTIVITY": "Activity",
  "CHATS": "Chats",
  "MEDIA": "Media",
  "STATISTICS": "Statistics",
  "SETTINGS": "Settings",
  "ARCHIVE": "Archive",
  "YOUR_ARCHIVE": "Your archive",
  "REFRESH": "Refresh",
  "EXPORT": "Export",
  "OWNER_ACCESS": "Private to the owner",
  "SAVED_SINCE_CONNECTION": "Saved since connection",
  "ARCHIVE_PAUSED": "Archive paused",
  "CONNECT_YOUR_HISTORY": "Archive disabled",
  "PAUSED_DESCRIPTION":
    "Archiving is paused. Your existing archive is still available.",
  "ENABLE_DESCRIPTION":
    "Enable the archive and choose permitted conversations in Telegram Business settings.",
  "SET_UP": "Set up",
  "MESSAGES": "Messages",
  "DELETED": "Deleted",
  "EDITED": "Edited",
  "FAVORITES": "Favorites",
  "IN_THE_LAST_30_DAYS": "in the last 30 days",
  "NO_MESSAGES": "No saved messages",
  "ALL": "All",
  "DELETIONS": "Deleted",
  "EDITS": "Edited",
  "ALL_EVENTS": "All",
  "KEYWORDS": "Keywords",
  "SEARCH_YOUR_ARCHIVE": "Search your archive",
  "NOTHING_HERE_YET": "Nothing here yet",
  "EVENTS_APPEAR_AFTER_THE_BOT_RECEIVES_MESSAGES_FROM_CONNECTED_CHATS":
    "Events appear after the bot receives messages from connected chats.",
  "LOAD_MORE": "Load more",
  "MESSAGE_EDITED": "Message edited",
  "MESSAGE_DELETED": "Message deleted",
  "NEW_MESSAGE": "New message",
  "KEYWORD_MATCH": "Keyword match",
  "PROFILE_CHANGED": "Profile changed",
  "SEARCH_RESULTS": "Search results",
  "CONVERSATION": "Conversation",
  "UNKNOWN_MESSAGE": "Telegram did not provide the message content.",
  "PROFILE_UPDATE": "The contact changed their name or username.",
  "SERVICE_MESSAGE": "Message",
  "OPEN_CHAT": "Open conversation",
  "VERSION_HISTORY": "Version history",
  "EVENT_FEED": "Activity",
  "NO_RESULTS": "No results",
  "TRY_ANOTHER_WORD_OR_FILTER": "Try another word or filter.",
  "MEDIA_FILE": "Attachment",
  "REPLY": "Reply",
  "MESSAGE_UNIT": " messages",
  "SAVED": "Saved",
  "IN_TELEGRAM": "In Telegram",
  "SEND_TO_TELEGRAM": "Send to Telegram",
  "EMPTY_MEDIA":
    "Attachments from deleted, edited and disappearing messages appear here.",
  "RENDERGALLERY_TEMPLATE":
    '<section class="panel"><div class="panel-header"><h2>{{0}}</h2><small>Photos, videos, documents and voice messages</small></div><div class="gallery">{{1}}</div>{{2}}{{3}}</section>',
  "ACTIVITYCHART_TEMPLATE":
    '<svg viewBox="0 0 600 180" class="line-chart" role="img" aria-label="Message activity"><path class="chart-grid" d="M25 20H575M25 82H575M25 145H575"/><polyline class="chart-line" points="{{0}}"/><text class="chart-label" x="25" y="173">{{1}}</text><text class="chart-label" x="490" y="173">{{2}}</text></svg>',
  "MONDAY": "Mon",
  "TUESDAY": "Tue",
  "WEDNESDAY": "Wed",
  "THURSDAY": "Thu",
  "FRIDAY": "Fri",
  "SATURDAY": "Sat",
  "SUNDAY": "Sun",
  "PERIOD": "Period",
  "DAILY_ACTIVITY": "Daily activity",
  "TIME_BEFORE_DELETION": "Time before deletion",
  "DELAY_MINUTE": "Under a minute",
  "DELAY_HOUR": "1 minute to 1 hour",
  "DELAY_DAY": "1 hour to 1 day",
  "DELAY_WEEK": "1 day to 1 week",
  "DELAY_LONGER": "1 week or more",
  "ACTIVITY_HEATMAP": "Hourly activity",
  "MEDIAN_REPLY_TIME": "Median reply time",
  "MINUTE_UNIT": " min",
  "SAMPLE_NOTICE": " · sample of ",
  "FREQUENT_WORDS_IN_DELETED_MESSAGES":
    "Frequent words in retained deleted messages",
  "INSUFFICIENT_DATA":
    '<p class="muted">There is too little data to show this.</p>',
  "INCOMING": "Incoming",
  "OUTGOING": "Outgoing",
  "RENDERSTATS_TEMPLATE":
    '{{0}}<div class="top-actions"><label class="field">{{1}}<select id="stats-days"><option value="7">7 days</option><option value="30" selected>30 days</option><option value="90">90 days</option><option value="365">365 days</option></select></label><label class="field">From<input type="date" id="stats-start"></label><label class="field">To<input type="date" id="stats-end"></label><button class="button" data-action="stats-period">{{2}}</button></div><div class="analytics-grid"><section class="panel"><div class="panel-header"><h2>{{3}}</h2><span class="badge purple">{{4}}</span></div><div class="chart-wrap">{{5}}</div></section><section class="panel"><div class="panel-header"><h2>{{6}}</h2></div><div class="chart-wrap bar-list">{{7}}</div></section><section class="panel wide"><div class="panel-header"><h2>{{8}}</h2><small>In your time zone</small></div><div class="chart-wrap"><div class="heatmap"><span></span>{{9}}{{10}}</div><p class="chart-note">{{11}}: {{12}} · {{13}} speaker changes{{14}}</p></div></section><section class="panel"><div class="panel-header"><h2>{{15}}</h2></div><div class="word-cloud">{{16}}</div></section><section class="panel"><div class="panel-header"><h2>Message direction</h2></div><div class="chart-wrap bar-list">{{17}}</div></section></div>',
  "ARCHIVING": "Archiving",
  "CONNECTION_ACTIVE": "Telegram Business connected",
  "CONNECTION_MISSING": "Telegram Business disconnected",
  "ENABLE_ARCHIVE": "Enable archive",
  "PAUSE": "Pause",
  "RETENTION": "Retention",
  "FOREVER": "Forever",
  "30_DAYS": "30 days",
  "90_DAYS": "90 days",
  "ONE_YEAR": "One year",
  "DELETE_AFTER_DISCONNECT": "Delete after disconnecting",
  "DISCONNECT_RETENTION":
    "Seven days after the Telegram Business connection ends.",
  "MARK_MESSAGES_READ": "Mark messages read",
  "DO_NOT_MARK_READ": "Do not mark read",
  "ALL_CHATS": "All chats",
  "SELECTED_CHATS": "Selected chats",
  "SAVE": "Save",
  "NOTIFICATIONS": "Notifications",
  "HIDE_MESSAGE_TEXT_IN_NOTIFICATIONS": "Hide message text in notifications",
  "WHOLE_WORDS": "Whole words only",
  "PRIVACY_AND_SECURITY": "Privacy and security",
  "LANGUAGE": "Language",
  "THEME": "Theme",
  "SYSTEM": "System",
  "LIGHT": "Light",
  "DARK": "Dark",
  "AUTO_LOCK": "Auto-lock",
  "RENDERSETTINGS_TEMPLATE": '<option value="{{0}}" {{1}}>{{2}} min</option>',
  "CHANGE_PIN": "Change PIN",
  "SET_PIN": "Set PIN",
  "BIOMETRIC_UNLOCK": "Biometric unlock",
  "ARCHIVE_GROUP": "Storage group",
  "VAULT_CONNECTED": "Connected · ",
  "VAULT_MISSING": "Storage group disconnected",
  "CHOOSE_A_GROUP": "Choose a group",
  "YOUR_DATA": "Your data",
  "DELETE_ALL_ARCHIVE_DATA": "Delete archive",
  "CLEAR_ARCHIVE_HISTORY": "Clear archive history",
  "RESET_STATISTICS": "Reset statistics",
  "STATISTICS_RESET_DONE": "Statistics reset.",
  "STATISTICS_MANAGEMENT":
    '<section class="panel setting-card"><h2>{{0}}</h2><p class="description">{{1}}</p><div class="setting-footer"><button class="button danger" data-action="delete-stats">{{2}}</button></div></section>',
  "STATISTICS_MANAGEMENT_HINT":
    "Clearing history keeps message and attachment counts.",
  "CLEAR_HISTORY_HINT":
    "All archived history and attachments will be deleted. Telegram conversations and statistics will stay.",
  "RESET_STATISTICS_HINT":
    "Statistics will be reset. Your archived history will stay.",
  "VAULT_DELETION_HINT":
    "Known copies in the storage group are scheduled for deletion. Remove remaining Telegram copies, downloaded exports and backups yourself.",
  "OPERATOR_CARD":
    '<section class="panel setting-card"><h2>Operator</h2><p class="description">Service status and error codes.</p><button class="button" data-action="operator">Service status</button></section>',
  "RENDERSETTINGS_TEMPLATE_2":
    '<div class="settings-grid"><form class="panel setting-card" id="storage-form"><h2>{{0}}</h2><p class="description">The archive stores permitted messages received after connection. Earlier history is unavailable.</p><div class="status-line"><span class="status-light {{1}}"></span>{{2}}</div>{{3}}{{4}}<label class="consent"><input type="checkbox" name="consent" {{5}}>I agree to store permitted chats on ThreadDock’s server. Each user can access their own archive.</label><label class="setting-row"><span>{{6}}<small>Automatic expiration skips favorites. Clearing history keeps statistics.</small></span><select name="retention_days">{{7}}</select></label>{{8}}<label class="setting-row"><span>{{9}}<small>Requires a separate Telegram permission.</small></span><select name="read_mode">{{10}}</select></label><div class="setting-footer"><button class="button primary">{{11}}</button></div></form><form class="panel setting-card" id="notification-form"><h2>{{12}}</h2><p class="description">Notices arrive in your private chat with the bot. Deletions can be grouped, and message text is hidden by default.</p>{{13}}{{14}}{{15}}{{16}}{{17}}<div class="two-fields"><label class="field">Mute from<input type="time" name="quiet_start" value="{{18}}"></label><label class="field">Until<input type="time" name="quiet_end" value="{{19}}"></label></div><label class="field">Time zone offset (minutes)<input type="number" min="-840" max="840" name="utc_offset" value="{{20}}"></label><div class="setting-footer"><button class="button primary">{{21}}</button></div></form><form class="panel setting-card" id="keyword-form"><h2>{{22}}</h2><p class="description">Separate words with commas. Excluded words suppress the match for the entire message.</p><label class="field">Watch for<textarea name="keywords">{{23}}</textarea></label><label class="field">Excluded words<textarea name="exclusions">{{24}}</textarea></label>{{25}}<div class="setting-footer"><button class="button primary">{{26}}</button></div></form><section class="panel setting-card"><h2>{{27}}</h2><p class="description">The PIN locks the app and API. Biometrics use a key stored by Telegram. The archive database does not use end-to-end encryption.</p><label class="setting-row"><span>{{28}}</span><select id="language"><option value="ru" {{29}}>Russian</option><option value="en" {{30}}>English</option></select></label><label class="setting-row"><span>{{31}}</span><select id="theme">{{32}}</select></label><label class="setting-row"><span>{{33}}</span><select id="auto-lock">{{34}}</select></label><div class="setting-footer"><button class="button" data-action="pin">{{35}}{{36}}</button><button class="button subtle" data-action="enroll-bio">{{37}}</button></div></section><section class="panel setting-card"><h2>{{38}}</h2><p class="description">Use a private group with topics for you and the bot. It can hold attachments too large to preview here. Each conversation has its own topic.</p><div class="status-line"><span class="status-light {{39}}"></span>{{40}}</div><div class="setting-footer"><button class="button" data-action="vault-request">{{41}}</button><button class="button subtle" data-action="vault-id">Use group ID</button></div></section><section class="panel setting-card danger-card"><h2>{{42}}</h2><p class="description">ZIP exports contain records, saved attachments and a manifest.</p><div class="setting-footer"><button class="button" data-action="export">{{43}}</button><button class="button" data-action="delete-history">{{46}}</button><button class="button danger" data-action="delete-all">{{44}}</button></div></section>{{45}}</div>',
  "CLOSE": "Close",
  "ORIGINAL": "Original",
  "VERSION_PREFIX": "Version ",
  "UNKNOWN_CONTENT": "<p>Telegram did not provide the message content.</p>",
  "THE_FILE_WILL_ARRIVE_IN_YOUR_PRIVATE_BOT_CHAT":
    "The file will arrive in your private bot chat.",
  "FORMAT": "Format",
  "EXPORTMODAL_TEMPLATE":
    '<form id="export-form"><p>{{0}}</p><label class="field">{{1}}<select name="format"><option value="json">JSON · all versions</option><option value="csv">CSV · table</option><option value="md">Markdown</option><option value="html">HTML · for browsers</option></select></label><label class="field">{{2}}<select name="chat_id"><option value="0">All conversations</option>{{3}}</select></label><button class="button primary" type="submit">{{4}}</button></form>',
  "CURRENT_PIN_FIELD":
    '<label class="field">Current PIN<input type="password" inputmode="numeric" name="current_pin" autocomplete="off" minlength="6" maxlength="12" required></label>',
  "REMOVE_PIN_HINT": "Leave the new PIN blank to remove the lock.",
  "PINMODAL_TEMPLATE":
    '<form id="pin-form"><p>Use 6–12 digits. Changing the PIN signs out other sessions and revokes biometric keys.</p>{{0}}<label class="field">New PIN<input type="password" inputmode="numeric" name="new_pin" autocomplete="off" minlength="6" maxlength="12" {{1}}></label><label class="field">Repeat new PIN<input type="password" inputmode="numeric" name="confirm_pin" autocomplete="off" minlength="6" maxlength="12"></label><p>{{2}}</p><button class="button primary">{{3}}</button></form>',
  "DELETE_ARCHIVE": "Delete archive",
  "DELETE_CHAT_HISTORY": "Delete conversation history",
  "HISTORY_CLEARED": "Archive history cleared.",
  "RECORD_DELETED": "Record deleted from the archive.",
  "CHAT_HISTORY_DELETED": "Selected conversation history deleted.",
  "DELETION_REFRESH_FAILED":
    "Deletion completed. Refresh the screen to see the changes.",
  "PERMANENT_DELETION": "Permanent deletion",
  "DELETE_ACCOUNT_HINT":
    "Your archived conversations, versions, events, local files, statistics, PIN and sessions will be deleted. Archiving will turn off.",
  "DELETE_MESSAGE_HINT":
    "The archive record and its versions will be deleted. Your Telegram message and statistics will stay.",
  "DELETE_CHAT_HINT":
    "The selected period will be deleted from the archive. Your Telegram conversation and statistics will stay.",
  "DELETE_CHAT_OPTIONS":
    '<label class="field">Period<select name="days"><option value="0">All history</option><option value="1">Last 24 hours</option><option value="3">Last 3 days</option></select></label><label class="consent"><input type="checkbox" name="exclude">Stop archiving new messages in this conversation</label>',
  "CONTINUE": "Continue",
  "DELETEMODAL_TEMPLATE":
    '<form id="delete-form" data-kind="{{0}}" data-message="{{1}}"><p>{{2}}</p>{{5}}{{3}}<div class="setting-footer"><button class="button subtle" type="button" data-action="close-modal" autofocus>{{6}}</button><button class="button danger" type="submit">{{4}}</button></div></form>',
  "REINCLUDE_CHAT":
    '<label class="setting-row">Resume archiving<input type="checkbox" name="include"></label>',
  "CHATSETTINGS_TEMPLATE":
    '<form id="chat-settings-form"><h3>{{0}}</h3><label class="setting-row">Mute this conversation<input type="checkbox" name="muted" {{1}}></label><label class="setting-row">Mark as read in Selected conversations mode<input type="checkbox" name="mark_read" {{2}}></label>{{3}}<div class="setting-footer"><button class="button primary">{{4}}</button></div></form>',
  "CHATSETTINGS_TEMPLATE_2":
    '<button class="button danger" data-action="delete-chat">Delete conversation history</button>',
  "MEDIA_UNAVAILABLE": "Attachment unavailable.",
  "REMOTE_FILE": "<p>This attachment can be sent to Telegram.</p>",
  "PREVIEWMEDIA_TEMPLATE":
    '<button class="button primary" data-action="send-media" data-id="{{0}}">{{1}}</button><button class="button" data-action="retry-media" data-id="{{2}}">Try saving again</button>',
  "RETRY_MEDIA_SAVE":
    '<button class="button" data-action="retry-media" data-id="{{0}}">{{1}}</button>',
  "RETRY_SAVING": "Try saving again",
  "EPHEMERAL_COPY_MISSING": "A saved copy is required to send this attachment.",
  "SEND_RETRY_TITLE": "Send again",
  "OPEN_BOT_CHAT": "Open bot chat",
  "SEND_RETRY_FORM":
    '<form id="send-retry-form" data-media="{{0}}" data-task="{{1}}" data-created="{{2}}"><p>Telegram did not confirm delivery. Check your private chat with the bot.</p>{{3}}<label class="consent"><input type="checkbox" name="checked_chat" required>I checked the chat and the file is missing.</label><button class="button primary" type="submit">Send again</button></form>',
  "TASK_FAILED": "Could not complete the request.",
  "ACTION_FAILED": "Could not complete the request.",
  "BIOMETRIC_CLIENT_REQUIRED": "Biometrics require a compatible Telegram app.",
  "BIOMETRIC_UNAVAILABLE": "Biometrics are unavailable on this device.",
  "BIOMETRIC_ENROLL_REASON": "Unlock your ThreadDock archive",
  "BIOMETRIC_PERMISSION_DENIED": "Biometric access was denied.",
  "BIOMETRIC_ENROLLED": "Biometric unlock enabled.",
  "BIOMETRIC_STORE_FAILED": "Could not save your unlock key.",
  "BIOMETRIC_UNLOCK_REASON": "Unlock your ThreadDock archive",
  "BIOMETRIC_FAILED": "Biometric verification failed.",
  "VAULT_FORM":
    '<form id="vault-form"><p>Enter the ID of a private group with topics. It must contain only you and the bot, which needs permission to manage topics.</p><label class="field">Group ID<input name="chat_id" placeholder="-100…" required pattern="-[0-9]+"></label><button class="button primary">Connect</button></form>',
  "OPERATOR": "Operator",
  "TEXT_TEMPLATE":
    '<p>Users: {{0}} · Messages: {{1}}</p><table class="table"><tr><th>Code</th><th>Count</th></tr>{{2}}</table>',
  "PIN_MISMATCH": "The new PINs do not match.",
  "SETTINGS_SAVED": "Settings saved",
  "CONSENT_REQUIRED":
    "Confirm that ThreadDock can archive permitted conversations.",
  "ARCHIVE_DELETED": "Archive deleted. Close and reopen the app.",
  "PAGE_TITLE": "ThreadDock Archive",
  "LOADING": "Loading",
  "DETAILS": "Details",
};

export const catalogs = { ru: RU, en: EN };

export function fill(template, ...values) {
  const slots = [...template.matchAll(/\{\{(\d+)\}\}/g)].map((match) =>
    Number(match[1])
  );
  if (
    new Set(slots).size !== values.length ||
    slots.some((index) => index >= values.length)
  ) {
    throw new TypeError("Template arguments do not match its placeholders");
  }
  return template.replace(
    /\{\{(\d+)\}\}/g,
    (_, i) => String(values[Number(i)] ?? ""),
  );
}

export function normalizeLanguage(code) {
  return String(code).toLowerCase().split(/[-_]/)[0] === "en" ? "en" : "ru";
}

export function messageCount(language, count) {
  const forms = catalogs[language].MESSAGE_FORMS;
  const form = new Intl.PluralRules(language).select(count);
  return `${new Intl.NumberFormat(language).format(count)} ${
    forms[form] ?? forms.other
  }`;
}
