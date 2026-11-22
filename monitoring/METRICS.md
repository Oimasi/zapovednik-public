# Контракт метрик CUshki

Prometheus собирает **фактические** данные, а не показатели из демо-каталога.
Endpoint backend: `http://127.0.0.1:18701/metrics`, заголовок
`Authorization: Bearer <server token>`. Без токена/с неверным токеном — 401/403.
Токен читает Prometheus из `/etc/cushki/backend-metrics.token`; это тот же токен,
который backend получает своим безопасным способом. Не класть его в URL или labels.
Endpoint возвращает Prometheus text exposition с корректным Content-Type.

## Runtime: обязательный контракт backend

| Имя | Тип | Labels | Смысл |
|---|---|---|---|
| `cushki_requests_total` | counter | `channel, operation, outcome` | Завершённые попытки, включая ошибки; увеличивается ровно один раз после завершения |
| `cushki_request_duration_seconds` | histogram | `channel, operation` | Время всей попытки, включая неуспешные; `_bucket`, `_sum`, `_count` |
| `cushki_requests_in_flight` | gauge | `channel` | Реально выполняющиеся запросы; decrement в finally, в том числе при отмене |
| `cushki_feedback_total` | counter | `channel, type` | Только успешно сохранённые append-only подтверждения/исправления/«неизвестно» |
| `cushki_backend_info` | gauge | `mode, revision` | Значение 1, фактический режим `demo`/`model`, одна текущая revision процесса |

Histogram buckets (секунды): `0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, +Inf`.
Согласованные ограниченные словари: `channel=web|telegram`,
`operation=identify|save`, `outcome=success|error`,
`type=confirm|correct|unknown`. Они совпадают с общим API и dashboard.
При интеграции сверить buckets с фактическим backend; не добавлять значения labels
из пользовательского ввода. Готовый пример относится к своему реальному каналу,
не дублирует тот же запрос в дополнительном канале. Demo backend честно отдаёт `mode="demo"`.

Очередь **не существует автоматически** из-за наличия active gauge. Если backend
не реализует реальную очередь — `cushki_requests_queued` не публикуется, панель
остаётся «Нет данных». Число ошибок не значит длину очереди. Счётчики обнуляются
при рестарте процесса: dashboard использует `rate`/`increase`, не ручное вычитание.
RPS: `sum(rate(cushki_requests_total[5m]))`;
p95: `histogram_quantile(0.95, sum by (le) (rate(cushki_request_duration_seconds_bucket[5m])))`.
При отсутствии наблюдений p95 не заменяется нулём.

## Качество: будущие реальные validation-результаты

| Имя | Тип | Значение |
|---|---|---|
| `cushki_validation_macro_top1_ratio` | gauge | Macro top-1 по фиксированной размеченной validation, 0..1 |
| `cushki_validation_macro_top3_ratio` | gauge | Macro top-3 по той же выборке, 0..1 |
| `cushki_validation_examples` | gauge | Фактическое число примеров, целое |
| `cushki_validation_identities` | gauge | Фактическое число особей, целое |
| `cushki_validation_timestamp_seconds` | gauge | Unix timestamp фактического завершения оценки, не время scrape |
| `cushki_train_loss` | gauge | Фактический текущий loss обучения; отдельная train-панель, не accuracy |

Для validation общие labels `run, model, split`: короткие ID неизменяемых
артефактов из контролируемого списка (не пути, prompt, checkpoint URL).
Публиковать только активный/best run, максимум 3 набора одновременно; label
`split` обозначает зафиксированную validation-выборку, а не пользовательский ввод.
Train loss публикуется только во время реального обучения, с ограниченными
`run, model`; номер шага/epoch — значение метрики при необходимости, **не label**.
Отсутствующий результат не публиковать, не кодировать нулём или sentinel.
В demo нет model accuracy и train loss. Feedback — не независимая validation.

`revision` — короткий commit/build ID, один на процесс; не более нескольких deploy
в сутки при текущем бюджете. Старые series остаются до retention, поэтому нельзя
генерировать revision на запрос или добавлять неограниченную историю run/model.

## Хост и GPU

`job="cushki-node", node="web-1"`: node-exporter читает host `/proc` (не cgroup
контейнера), экспортирует cpu/meminfo/loadavg и filesystem только корня `/`. CPU %:
`100 * (1 - avg by (node) (rate(node_cpu_seconds_total{mode="idle"}[5m])))`.
RAM %: `100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)`.
Свободное место для записи: `node_filesystem_avail_bytes{mountpoint="/"}`;
`rootfs` mount указывает именно на host `/`, не контейнерный overlay.
Это загрузка **всего сервера**, включая чужие сайты, не потребление одного backend.

GPU-сервер: `node="gpu-1"`, jobs `cushki-gpu-host`, `gpu-dcgm`,
`cushki-gpu-backend`. NVIDIA DCGM: `DCGM_FI_DEV_GPU_UTIL` (%),
`DCGM_FI_DEV_FB_USED`, `DCGM_FI_DEV_FB_FREE` (MiB); exporter запускается только после
проверки driver/DCGM/GPU compatibility. `gpu` — локальный индекс устройства,
UUID/hostname/modelName удаляются sender labelkeep. Нет GPU — «Нет данных».
Опциональные реальные поля dashboard: `DCGM_FI_DEV_GPU_TEMP` (°C),
`DCGM_FI_DEV_POWER_USAGE` (W); если exporter их не отдаёт, они также отсутствуют.

`up=1` означает успешный scrape, не свежую модель и не результат inference.
Для remote GPU проверять возраст `time() - timestamp(up{node="gpu-1"})`;
для validation — `time() - cushki_validation_timestamp_seconds`.
Receiver не делает scrape удалённого сервера: после потери связи отсутствие
samples должно стать отсутствием данных после default lookback ~5 минут,
а не «GPU 0%». При штатной остановке stale markers могут скрыть series раньше.
Старые backfill/retry samples не выдавать за свежие; sender отбрасывает старше 5m.
`or vector(0)` для GPU, validation, queue и недоступных сервисов запрещён.

## Приватность и кардинальность

По явному согласию пользователя Grafana предоставляет публичный anonymous Viewer:
host/runtime и все доступные datasource метрики читаются без логина, не только
показанные панели. Поэтому нижеследующие запреты обязательны и для новых метрик.

Никогда: chat/query/request/user/photo ID, имя человека, Telegram username,
содержимое запросов, filename, приватный путь, URL фото, токен, произвольная ошибка
или текст feedback в label. Ошибки группировать контролируемым outcome, не exception message.
Prometheus автоматически добавляет `job, instance`; локальные `instance` — только
loopback адреса. Remote sender оставляет разрешённые labels, отбрасывая instance.
Локальный scrape ограничен sample/label/body limits; превышение — **failed scrape**,
не тихое урезание и не ноль. Эти limits не применяются к remote_write receiver.

CI/CD-статусы и исторические ML результаты сейчас не генерируются: будущему
адаптеру нужны реальные источники и отдельный ограниченный контракт, не фиктивные counters.
