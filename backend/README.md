# Общий HTTP backend «Особь» (контракт v2)

Python **3.12**, только стандартная библиотека: `ThreadingHTTPServer`, SQLite. Backend сам **не содержит модели**: без `MODEL_URL` он работает в явно помеченном демо-режиме (`mode: "demo"`), с `MODEL_URL` — проксирует `detect`/`identify` во внешний сервис модели и строго проверяет его ответы (`mode: "model"`). Клиенты сайта и бота используют один каталог. Установка пакетов не нужна. Формат запросов к сервису модели — раздел «Сервис модели» в [API_CONTRACT](../docs/API_CONTRACT.md).

## Запуск

Из корня ветки `backend`:

```sh
python3 -m backend --help
python3 -m backend.download_demo --help
python3 -m backend.download_demo --assets /var/lib/cushki/assets
python3 -m backend
```

Загрузчик отдельно скачивает 22 фотографии через Commons API (превью шириной до 1600 px), проверяет байты и атомарно сохраняет в `assets/demo/photos/<id>.jpg`, не перезаписывая имеющиеся файлы. Повтор проверяет существующие файлы. Он не требует серверных секретов, не отключает TLS и не следует redirect. Ошибка любого фото даёт ненулевой exit code; частичные файлы не публикуются. Общий верхний объём загрузки — 440 МиБ, фактический обычно существенно меньше. Фото не хранятся в Git. При уже подготовленных ассетах загрузчик запускать не нужно.

Сервер читает env:

| Переменная | Значение по умолчанию / требование |
| --- | --- |
| `BACKEND_HOST` | `127.0.0.1`; другой адрес запрещён |
| `BACKEND_PORT` | `18701` |
| `BACKEND_TOKEN` | обязательно, отдельный случайный bearer для бота, от 32 ASCII-символов |
| `WEB_PROXY_TOKEN` | обязательно, **другой** случайный bearer для Nginx, от 32 символов |
| `WEB_SESSION_SECRET` | обязательно, **третий** случайный секрет от 32 символов; стабильный между релизами/перезапусками |
| `BACKEND_DB_PATH` | `/var/lib/cushki/backend/demo.sqlite` |
| `BACKEND_MAX_STORAGE_BYTES` | `1073741824` (1 ГиБ), квота собственной SQLite и sidecars с консервативным запасом на запись |
| `BACKEND_MIN_FREE_DISK_BYTES` | `536870912` (512 МиБ), свободный резерв на файловой системе после ожидаемой записи; ниже 256 МиБ запрещено |
| `BACKEND_ASSETS_PATH` | `/var/lib/cushki/assets` |
| `PUBLIC_ORIGIN` | `https://cushki.example`, HTTPS origin без завершающего `/` |
| `RELEASE_SHA` | `unknown`; в деплое задавать точный SHA |
| `MODEL_URL` | пусто = демо-режим. Origin сервиса модели без пути, например `http://127.0.0.1:18702`; `http` только для loopback, иначе `https` |
| `MODEL_TOKEN` | обязательно при `MODEL_URL`: **четвёртый** отдельный bearer от 32 символов для сервиса модели |
| `OPERATOR_CODE` | отдельный секрет сотрудника из 8–128 печатных ASCII без пробелов; пусто — операции каталога выключены |
| `MODEL_CATALOG_PATH` | только при `MODEL_URL`: JSON-каталог реальных особей (формат демо-манифеста, у эталонов обязателен `side`, `answer` не нужен; `image` — путь **относительно папки каталога**, например `refs/amaga-1.jpg`; медиа отдаются только по путям из каталога, symlink/выход за папку запрещены). В `source` поля `file`, `page`, `author`, `licenseUrl` могут быть `null`, `license` обязателен; `card` особи (объект) отдаётся как есть; `truthIdentity` и `answer` примеров клиентам не отдаются. Пусто — демо-каталог с `demo: true`, `note: "Демо-каталог"` |

Секреты создаёт оператор (`python3 -c 'import secrets; print(secrets.token_hex(32))'` — отдельно для каждого), хранит вне Git и передаёт сервису через защищённый environment file. Не вставлять секреты в браузер/Vite bundle. Процессу нужны права записи каталога БД и чтения ассетов; каталог БД не должен быть доступен через Nginx. В БД сохраняются пользовательские фото: доступ к ней и резервным копиям ограничить, загрузку закрытых фото заранее согласовать. Сервер не слушает внешний интерфейс и не имеет TLS: публикация только через HTTPS Nginx. В режиме model байты каждого снимка отправляются сервису модели: удалённый сервис подключать только по HTTPS и после согласования передачи фото.

## Маршруты и proxy

Все `/v1/*` требуют один из двух bearer. `/health` без авторизации:

| Метод и путь backend | Поведение |
| --- | --- |
| `GET /health` | лёгкий `SELECT` из БД, `{"status":"ok","mode":"demo","revision":"<RELEASE_SHA>"}`; в режиме model ещё `model: ok|unavailable` (GET `{MODEL_URL}/health`, кэш 10 с) и `catalog: demo|model`; при сбое БД 503, недоступность модели health не роняет |
| `GET /metrics` | Prometheus text 0.0.4, **только BACKEND_TOKEN**; без web cookie, не публиковать через web proxy |
| `GET /v1/catalog` | демо: 6 вымышленных ID, 18 эталонов с `side` + 4 примера, `mode: "demo"`, `demo: true`, `note: "Демо"`; model: `mode: "model"`, `demo` по источнику каталога; без `answer` |
| `GET /v1/media/{id}.jpg` | только allowlist фото текущего каталога; Content-Type определяется байтами, не суффиксом URL |
| `POST /v1/detect` | multipart: одно `file` / `exampleId` и необязательный `channel`; Detection v2, результат сохраняется в `detections` |
| `POST /v1/identify` | multipart: ровно три поля — `channel`, одно `file` / `exampleId`, одно `instanceId` / `box`; сохранённый Recognition v2 |
| `GET /v1/requests/{uuid}` | исходный Recognition и решения по порядку; Decision без `persistent`. Записи v1 (до 22.11) возвращаются как сохранены, кандидатами-строками |
| `POST /v1/requests/{uuid}/decisions` | JSON `type`, `individualId`, `channel` + UUID `Idempotency-Key`; SavedDecision с `persistent: true` только после commit |

Бот обращается напрямую к `http://127.0.0.1:18701/v1` с `BACKEND_TOKEN`, `channel=telegram`; этот actor общий, изоляция Telegram-пользователей остаётся в клиенте бота. Web actor использует только `WEB_PROXY_TOKEN`, `channel=web`. Канал **не** даёт прав: несовпадение с токеном — 403. Ошибки имеют формат `{"error":{"code":"...","message":"..."}}`, без traceback/секретов/путей.

Nginx публикует `/api/v1/*` → loopback `/v1/*`, **перезаписывает**, а не дополняет Authorization значением `WEB_PROXY_TOKEN`; cookie и Origin передаются backend. Прямые публичные `/v1/*`, включая media, открывать не требуется. Значения `image`/`thumb` в каталоге — `/v1/media/{id}.jpg`; web-адаптер преобразует их в `/api/v1/media/{id}.jpg`, бот использует исходные пути. Отдельных thumbnails нет: `thumb=image`.

Web получает/продлевает signed cookie `cushki_session` (`HttpOnly; Secure; SameSite=Lax; Path=/api`, 30 дней); подпись HMAC-SHA256 с постоянным `WEB_SESSION_SECRET`. Владение запросом сохраняется в БД как хеш случайного session nonce, не bearer и не channel. Отсутствующая, поддельная или истёкшая cookie создаёт новую сессию без доступа к старым запросам. GET каталога удобно вызвать первым. Для browser fetch нужны `credentials: 'same-origin'`. При наличии Origin в POST он должен точно совпадать с `PUBLIC_ORIGIN`; CORS заголовков нет. Потеря cookie или смена session secret лишает браузер доступа к прежним запросам.

## Операции каталога и фоновое обновление

| Метод и путь | JSON кроме `channel` | Результат |
| --- | --- | --- |
| `POST /v1/individuals` | `name`, `requestIds` (3–10), `publishPhotos` (boolean) | 202, постоянный `jobId`; новый ID публикуется только после активации |
| `POST /v1/individuals/{id}/photos` | `requestIds` (1–10), `publishPhotos` (boolean) | 202, тот же ID особи |
| `POST /v1/individuals/{id}/exclude` или `/restore` | `name` (точная кличка) | 202; исключение действует сразу, восстановление — после активации |
| `POST /v1/catalog/jobs/retrain` или `/retry` | — | 202; повтор последней ошибки возможен только из сессии автора операции |
| `GET /v1/catalog/archived` | — | архив `individuals: [{id,name}]`, только с кодом сотрудника |
| `GET /v1/catalog/jobs` | — | `state`, `phase`, `completed`, `total`, `percent`, `error`, `revision`; без кода, прежний bearer/proxy auth |

POST требует `X-Operator-Code`, `Idempotency-Key` (UUID v4) и обычную авторизацию/проверку Origin. Снимки — только свои распознанные загрузки с сохранённой рамкой, не проверочные примеры; до 20 МиБ каждый и 100 МиБ суммарно, одинаковые байты в новых подтверждённых операциях отклоняются. Для `publishPhotos=false` оригиналы недоступны через `/media`. Операции с источниками хранятся отдельно от исходных `requests`, неизменяемого feedback и любых test-артефактов. Архив не уничтожает фото, распознавания или feedback; `/requests/{uuid}` при необходимости возвращает `historicalIndividuals` только для ID из собственного результата/решений. Обычное сохранение feedback не меняет активную модель.

Backend сохраняет задание до 202, ведёт не более одного незавершённого задания и восстанавливает доставку после рестарта. Внутренний `MODEL_URL`: `PUT /catalog-jobs/{jobId}` (idempotent, multipart `operation`, `individualId`, `name`, `boxes`, `image_0..9`), `GET` по тому же URL, `POST .../activate` с `MODEL_TOKEN` после `validating/ready`. Состояния worker: `queued`, `running`, `validating`, `completed`, `failed`; фазы: `queued`, `waiting_device`, `embedding`, `training`, `validation`, `ready`, `completed`, `failed`. Прогресс относится к реально выполненным единицам работы (при неизвестном знаменателе — `null`), 100 только после активации; `modelVersion` из завершённого задания остаётся только в БД. Потеря ответа/связи даёт фазу `unreachable`: backend проверяет тот же jobId, не запускает новый fit. Ошибка проверки оставляет прежний inference и доступные ID; скрытие явно исключённой особи действует в backend даже при недоступном worker. Нужна совместимая версия worker: старый `/register` не заменяет этот контракт.

Перед выпуском — один общий non-production стенд: отдельные БД/хранилище worker и согласованная версия модели, разрешённые настоящие фото вне final test, HTTPS same-origin proxy `/api/v1` с собственными секретами. Запуск backend в его worktree: `python3 -m backend`; сборка сайта в его worktree: `VITE_API_BASE=/api/v1 npm run build`. Два независимых браузерных контекста проверяют дозагрузку в существующий ID, новую особь, неверный код/чужой запрос, реальный прогресс и параллельное распознавание, обновление страницы, исключение/перезапуск/восстановление, ошибку и повтор. Версии, обезличенные коды/фазы и тайминги хранить в закрытом отчёте, не сохранять фото, коды и заголовки. Тестовый HTTP worker в unittest проверяет контракт, но не заменяет этот прогон.

## Данные и гарантии demo

`backend/demo/manifest.json` — побайтная копия исходного `web/public/demo/manifest.json`; `source.file/page/author/license/licenseUrl` сохранены без выдуманных полей. Авторы и лицензии Commons (CC BY / CC BY-SA разных версий) доступны через каталог и исходный манифест; картинки не становятся фотографиями реальных вымышленных особей. Клиент обязан показывать атрибуцию/ссылку на лицензию.

Осознанные отличия от [общего целевого контракта](../docs/API_CONTRACT.md), требующие учёта при подключении будущей модели:

- Готовый пример разрешён только с его `detections[target]` (рамкой или соответствующим `instanceId`), ответ v2 (`side`, `candidates` с `confidence`, `isNewSuspected`) берётся **серверно из demo-answer**, не из inference. Иная цель даёт 400. Каталог сохраняет demo flags и короткий `note: "Демо"`; подробности ограничений описаны здесь, а исходный note и source-метаданные сохранены в манифесте.
- Демо-detect: у примера — рамки из каталога (`polygon: null`, `score: 1`), у своего фото — пустой список (детектора нет, клиент рисует рамку).
- Пользовательский файл ранжируется детерминированно через SHA256 байтов и нормализованного box с фиксированными демо-процентами 0.6/0.25/0.1 и `side: "unknown"`; не оценивается сходство животных. Один файл/box даёт одинаковые кандидаты у бота и сайта, но новые request IDs. Целочисленные и вещественные записи одинаковых координат нормализуются. Рамка вручную — площадь не меньше 0.004 кадра.
- Проверка JPEG/WebP скопирована из `bot/images.py`: сигнатура, структура контейнера/сегментов, завершённость, размеры, без анимации. Это **не полное декодирование пикселей**. PNG проверяет CRC и ограниченный распакованный поток, но тоже не заменяет полноценный image decoder. Полная pixel validation и preprocessing обязательны перед будущей моделью.
- Максимум файла 20 МиБ, 40 MP, короткая сторона от 200 px, длинная до 20000 px. MIME должен совпадать с байтами или быть `application/octet-stream`. Имя не используется как путь, разделители и управляющие символы запрещены.
- Неизменяемый request сохраняет исходные байты в BLOB, нормализованный box цели, SHA256, MIME, method (`demo-answer`/`sha256`/`model`), channel, instanceId и release revision отдельно от публичного Recognition; в режиме model — ещё `model.version`, `model.latencyMs` и исходный текст ответа сервиса. Таблица `detections` (append-only) хранит результат detect: ID, владелец, SHA256 снимка, публичный ответ и метаданные (без байтов). `identify` по `instanceId` ищет запись detect того же владельца и того же SHA256, иначе 400. Для готового примера также сохраняется snapshot байтов из assets. Append-only триггеры защищают requests/decisions/detections от UPDATE/DELETE. Изменения ассетов позже не меняют сохранённый request.
- Решения проверяются: confirm только первого кандидата; correct — другой существующий ID (включая полный каталог); unknown — null. `BEGIN IMMEDIATE` + UNIQUE key атомарно возвращают прежнюю запись при одинаковом payload, 409 при другом. SQLite WAL, synchronous FULL, busy timeout 5 секунд; отдельное соединение на запрос, результат отправляется после commit. Ошибка записи — 503, не ложное «Сохранено».
- До 8 одновременных обработчиков, backlog 16, при переполнении 503 без нового потока. Тело ограничивается **до буферизации**: 20 МиБ + 16 КиБ для multipart, 4 КиБ для decision JSON; ровно три multipart-поля у identify и одно-два у detect, MIME-заголовки до 4 КиБ, поля до 2 КиБ. Общий timeout чтения тела 15 секунд; дубли/invalid JSON/NaN/невалидные рамки отклоняются. Примените согласованные proxy body/time/rate limits; общий поток трафика и рост диска требуют мониторинга/квоты на уровне деплоя.
- Ни фото, ни Authorization, ни сессии, ни приватные пути не пишутся в access log backend. Сам Grafana dashboard, ML, автообучение, TLS, deployment timer, резервное копирование и политика удаления здесь не реализованы. SQLite durable commit не заменяет backup диска.

### Квота и резерв диска

Перед **каждой новой** записью original/feedback сервер получает SQLite write lock через `BEGIN IMMEDIATE`, затем проверяет сумму размеров собственного файла БД и `-wal`, `-shm`, `-journal`. К этой сумме прибавляется консервативный бюджет роста: **4 × размер нового payload + 512 КиБ + текущий размер WAL**. Он учитывает копии данных в DB/WAL, страницы/индексы и временный рост main DB при checkpoint существующего WAL, не создавая этих копий в Python для проверки. Свободное место измеряется на файловой системе каталога БД: после такого бюджета должны остаться минимум `BACKEND_MIN_FREE_DISK_BYTES`. Проверка и INSERT находятся в одной транзакции: восемь параллельных обработчиков не могут одновременно пройти проверку по одному старому размеру. Ограничение консервативное: отказ возможен раньше физического достижения 1 ГиБ, особенно для больших BLOB/WAL.

При превышении квоты или нехватке резерва — **HTTP 507 `storage_full`**, без вставки и без ложного `persistent: true`. Если место проверить нельзя — 503. Новое feedback тоже проверяет квоту/резерв; retry уже сохранённого решения возвращает прежнюю durable запись, не требуя новой записи. Ранее созданные запросы, решения и фото остаются неизменными и читаемыми; `/health` продолжает проверять чтение БД. Никаких автоподчисток, удалений и перезаписи нет; существующая БД выше нового лимита не модифицируется ради приведения к квоте.

Действие администратора при 507: остановить новые uploads/при необходимости приостановить публичный приём, проверить использование диска и WAL, сохранить согласованный backup. Увеличивать квоту/reserve или переносить БД следует только после проверки доступного места и влияния на чужие проекты; не удалять живой `-wal`/`-shm`. Квота относится к данной SQLite, а не к assets/логам/другим сервисам; чужой процесс может занять место после проверки, поэтому это не замена filesystem quota/мониторинга. Ошибка последующей записи по-прежнему возвращает 503 без подтверждения успеха. Лимиты тела/8 обработчиков остаются прежними: квота защищает диск, но не устраняет уже существующие ограниченные буферы загрузки в RAM.

## Runtime-метрики для monitoring

Scrape target `127.0.0.1:18701/metrics`, bearer `BACKEND_TOKEN` только на сервере Prometheus. Web token и отсутствие токена получают 401. `/health`, `/metrics`, catalog/media/getRequest и ошибки авторизации не увеличивают operation counters.

- `cushki_backend_info{mode="demo|model",revision="<RELEASE_SHA>"} 1`.
- `cushki_requests_total{channel="web|telegram",operation="detect|identify|save",outcome="success|error"}` — реальные попытки после auth, включая ошибки Origin, входной валидации и БД. Канал берётся из actor, не payload.
- `cushki_request_duration_seconds_bucket`, `_sum`, `_count` с channel/operation; cumulative `le` = `0.01,0.05,0.1,0.25,0.5,1,2.5,5,10,30,60,+Inf`. Продолжительность измеряется monotonic clock.
- `cushki_requests_in_flight{channel}` — реально исполняемые detect/identify/save, не выдуманная очередь.
- Только в режиме model: `cushki_model_requests_total{operation="detect|identify",outcome="success|timeout|unavailable|invalid"}` и гистограмма `cushki_model_duration_seconds{operation}` (те же `le`) — полное время обращения к сервису модели, включая сеть. `invalid` — ответ вне контракта.
- `cushki_feedback_total{type="confirm|correct|unknown",channel}` — количество durable decisions, читаемое из SQLite при scrape потоковым проходом. Retry с тем же ключом не увеличивает feedback; после restart feedback сохраняется. Для большого объёма решений потребуется индексированный агрегат вместо полного прохода.

Runtime totals, histogram и in-flight живут **в рамках процесса** и сбрасываются при restart; registry ограничен фиксированными наборами labels и защищён lock. Feedback живёт в БД. Нет labels с пользователями, сессиями, фото, request IDs или путями; значения revision экранируются. Accuracy/train/validation/GPU/queue здесь отсутствуют, а не подменены нулями. При недоступной БД scrape возвращает 503 вместо фиктивного нулевого feedback.

## Проверки и CI

```sh
python3 -m unittest discover -s backend/tests -v
python3 -m backend --help
python3 -m backend.download_demo --help
```

Тесты не скачивают данные: используют временную SQLite, синтетический PNG и настоящий loopback HTTP; `test_model.py` поднимает фейковый сервис модели на loopback (detect→identify по instanceId, по box, невалидный ответ/таймаут/недоступность → 503, чужой instanceId → 400, каталог `MODEL_CATALOG_PATH`, демо-формат v2). Фейк не является настоящей моделью. Проверяются auth/сессии/ownership/CSRF, каталог/media/traversal, parser/MIME/лимиты/timeout, target/enum, атомарная идемпотентность при конкуренции, read после reopen, неизменяемость оригинала/append-only, безопасная ошибка БД, загрузчик с подменой только внешней сети. Это не проверка живого Telegram, браузерной интеграции, Commons или публичного HTTPS.

На данной Windows машине доступен `python` 3.15.1, а `python3` отсутствует: локальные проверки выполняются через `python`. GitHub Actions проверяет Python 3.12; запуск Actions подтверждается отдельно, после отправки ветки. Workflow — только CI ветки backend/PR в backend, без SSH, secrets и деплоя.

Hosted job опционален и запускается только при repository variable `ENABLE_HOSTED_CI=true`; skipped не означает passed. Из-за ограничения billing/runner GitHub обязательные тесты выполняет серверный deploy worker на Python 3.12 и не зависит от GitHub statuses.
