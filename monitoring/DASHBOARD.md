# «Особь · команда CUshki» — экран для жюри

Файл: [`grafana/dashboards/cushki-overview.json`](grafana/dashboards/cushki-overview.json).
UID: `cushki-overview`; Prometheus datasource UID: `cushki-prometheus`.
Это classic Grafana JSON, `schemaVersion: 39`, не API-обёртка `{"dashboard": ...}`.
Его можно provision из файла либо импортировать в Grafana с уже созданным datasource.
Период по умолчанию — последние 15 минут, автообновление — 15 секунд.

## Композиция и чтение

- Верх: Markdown h3 **«Особь · команда CUshki»**, видимый и в kiosk при скрытом заголовке dashboard, короткая строка **демо без ML**, затем связь с backend, фото с ответом, сохранения и активные запросы.
- Центр: поток запросов, время ответа на фото, ошибки. Легенды — «Сайт» / «Бот».
- Низ обзора: распределение сохранённых решений и пояснение **«Решения пользователей — не accuracy»**.
- Дальше пять закрытых разделов: ресурсы хоста; GPU; validation; обучение; режим/ревизия. Раскрытие и возврат — штатные row Grafana; собственного движения и задержек ввода нет.

Сетка — 24 колонки, открытый обзор занимает 19 единиц высоты, до служебных строк.
Не фиксируем CSS-высоту экрана: число видимых панелей зависит от viewport и chrome Grafana.
Тёмная/светлая тема, шрифты, responsive-перестроение, клавиатурное управление и motion остаются нативными Grafana. HTML, CSS, внешних картинок и плагинов нет.

### Визуальные роли

Используются штатные цветовые токены Grafana, а не собственная палитра поверх темы:
`green` → доступность/успешное сохранение; `yellow` и `orange` → нагрузка/время;
`red` → ошибка; `blue` → нейтральные решения/измерения evaluator;
`text` → обычные числа; `gray` → неизвестное состояние.
У сайта линия сплошная, у бота в потоке пунктир; в задержке пунктиром отдельно выделен P95.
Цвет не заменяет подпись. Train loss и validation не получают «светофорных» порогов качества.
Нативные stat, timeseries, один горизонтальный bar gauge; нет круговых gauge и радужных категорий.

Для **каждого Stat**, включая закрытые GPU/validation/контекст, и bar gauge заданы отдельные
Special mappings `null` и `nan`: текст совпадает с `noValue`, цвет — `gray`.
Сам `noValue` меняет только надпись и не отменяет зелёный/жёлтый цвет поля — это подтверждено
первым скриншотом Grafana 13.3.1. `colorMode: value` позволяет применить серый mapping;
числовые нули продолжают использовать реальные семантические цвета, а не mapping отсутствия.
Поддержка текста и цвета Special mappings сверена с официальной документацией Grafana 13.3:
[value mappings](https://grafana.com/docs/grafana/latest/panels-visualizations/configure-value-mappings/).

Калибровка: поиск UI UX Pro Max `monitoring dashboard status error` / `dashboard no data monitoring`
поддержал семантические статусы и объяснимую пустоту. Рекомендованную отдельную тёмную IoT/finance-палитру отвергли: здесь нужна штатная обеим темам Grafana система, а не банковский UI.

## Реальные runtime-источники

Backend: job `cushki-backend`, endpoint `127.0.0.1:18701/metrics`.

| Метрика | Что показывает / допущение |
| --- | --- |
| `up{job="cushki-backend"}` | Успех последнего scrape `/metrics`, **не** проверка API целиком. `min` предполагает один target; при расширении все targets должны быть доступны. |
| `cushki_backend_info{mode,revision}` | Реальный опубликованный режим и ревизия в закрытом служебном разделе. Значение 1 — не health. |
| `cushki_requests_total{channel,operation,outcome}` | Завершённые операции; `channel=web/telegram`, `operation=identify/save`, `outcome=success/error`. Фото — успешные identify; сохранения — успешные save; поток — все исходы и обе операции. |
| `cushki_request_duration_seconds_bucket/_sum/_count{channel,operation}` | Классическая histogram в секундах; показана длительность identify в backend, включая ошибочные завершения, не GPU inference и не полное время загрузки клиента. |
| `cushki_requests_in_flight{channel}` | Реальное число активных запросов; **не очередь**. Очередь не показывается, пока не измеряется. |
| `cushki_feedback_total{type,channel}` | Только подтверждённые долговременные записи confirm/correct/unknown. Не клики, не accuracy, не уникальные люди. |

Все backend-запросы ограничены job, чтобы случайно не сложить одноимённые метрики иных сервисов.
Счётчики в карточках — `increase(...[$__range])`, **оценка**, а не точный журнал БД;
символ ≈ остаётся в заголовках. Дробные приросты округлены для чтения.
Сбросы при рестарте учитываются, если Prometheus их наблюдал; события до первого scrape,
во время остановки/между невидимыми рестартами не восстанавливаются. Нужны минимум две пробы.
Прирост не следует принимать за накопительный итог за всё время существования проекта.
Поток — `rate(...[5m])`, запросов/с. Среднее — sum(rate(sum)) / sum(rate(count)), только при приросте count > 0.
P95 — histogram_quantile(0.95, sum by(le)(rate(bucket[5m]))) **отдельно для каждого канала**;
`and on() (sum(increase(count[5m])) >= 20)` убирает малую выборку. Число 20 — порог на оценку прироста,
не точное восстановление событий; histogram buckets должны соответствовать масштабу задержек.

Пустые серии не заменяются `or vector(0)`; datasource errors остаются ошибками Grafana.
Backend должен инициализировать ограниченные комбинации counter labels, если нужно видеть настоящие нули
до первых ошибок/решений. Dashboard сам отсутствующие серии не сочиняет.
Частичная потеря одного канала не обнаруживается суммой автоматически: смотрите легенды и ошибки scrape.

## Хост — отдельно от контейнера и GPU

Node exporter: job `cushki-node`, instance `127.0.0.1:18705`.
На scrape требуется реальная static label `node="web-1"`.
`external_labels` Prometheus сами по себе не добавляют `node` к локальным series.
Переменная `node` получает значения из `label_values(up{job="cushki-node"}, node)`;
по умолчанию все (`.*`), фильтр необязателен и влияет **только** на ресурсы хоста.

- CPU: `100 * (1 - avg by(node)(rate(node_cpu_seconds_total{mode="idle"}[5m])))`.
- RAM: `100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)`.
- Диск: `node_filesystem_avail_bytes{mountpoint="/"}`; исключены tmpfs/devtmpfs/overlay/squashfs.

Это метрики настоящего хоста при корректном rootfs/proc/sys mount exporter.
Без root filesystem series диск остаётся пустым, а не переключается молча на контейнер.

## Будущий GPU — не подключён в демо

Источник через remote_write: `job="gpu-dcgm",node="gpu-1"`.
Запросы не зависят от фильтра web-хоста; без emission показывают штатное No data/«Нет данных GPU» с контекстом.

| Метрика | Единица |
| --- | --- |
| `DCGM_FI_DEV_GPU_UTIL` | % |
| `DCGM_FI_DEV_FB_USED`, `DCGM_FI_DEV_FB_FREE` | MiB от exporter → `* 1024 * 1024` → Grafana bytes |
| `DCGM_FI_DEV_GPU_TEMP` | °C |
| `DCGM_FI_DEV_POWER_USAGE` | W |

Возраст: `time() - max(timestamp(DCGM_FI_DEV_GPU_UTIL{...}))`, секунды.
Пороги 30/120 с — визуальные ориентиры; если интервал отправки иной, их нужно согласовать заново.
Без серии — серое неизвестное состояние, не зелёный 0. После Prometheus lookback/staleness возраст тоже исчезнет.
При нескольких GPU `max(timestamp)` — самая свежая проба, не гарантия свежести всех карт.
Для нескольких GPU легенды предполагают bounded DCGM label `gpu`; при другом exporter mapping нужно обновить её.

## Будущие validation и train — разные разделы

Пустые карточки ожидаемы: **«Оценка пока не опубликована. Демо не является моделью.»**
Только реальные метрики evaluator:
`cushki_validation_macro_top1_ratio`, `cushki_validation_macro_top3_ratio` (0…1),
`cushki_validation_examples`, `cushki_validation_identities`, `cushki_validation_timestamp_seconds` (Unix seconds).
Одинаковый bounded набор labels `model`, `run`, `split` на всех пяти метриках.
Никаких user/chat/request ID, фото, путей, эпох и шагов в labels.
Evaluator обязан сверить диапазоны, состав фиксированной validation и полноту результата до emission.
Разные run/model/split **не суммируются и не усредняются**; каждая серия подписана явно.
Публиковать только ограниченное число актуальных результатов; карточки не рассчитаны на сотни запусков.
Timestamp умножается на 1000 для нативного `dateTimeAsIso`.

Будущий `cushki_train_loss{model,run}` — отдельный timeseries по времени Prometheus,
не график accuracy, не подмена validation, не автоматическое обучение по feedback.
Никаких фиктивных значений dashboard не публикует.

## Проверки и передача на визуальную приёмку

Без установки зависимостей, из корня worktree:

```powershell
python -m json.tool monitoring/grafana/dashboards/cushki-overview.json > $null
python -m unittest discover -s monitoring/tests -p test_dashboard.py -v
```

Тесты проверяют JSON-контракт, уникальные IDs, нативные панели, UID источника, ограничения сетки,
реальные запросы без констант-заглушек/PII labels, guards latency, контекст демо и преобразование VRAM.
Регрессия: во всех Stat и bar gauge обязательны серые null/NaN mappings; брендовый h3 должен быть в содержимом первого text panel, а не только в chrome Grafana.
Это **не** PromQL parser, интеграция с datasource и не проверка schema migrations реальной Grafana.

Родителю для фактической приёмки после запуска существующего monitoring:
desktop 1440×900 и 1280×800, узкий 390×844; обе темы;
верх обзора, раскрытие/сворачивание каждого row, node All/web-1, смена диапазона и refresh;
два канала identify/save, confirm/correct/unknown, неверный ввод → ошибки;
недостаточно/достаточно данных P95; отсутствующие GPU/validation/train; недоступный backend/datasource.
Не объявлять эти состояния проверенными до просмотра реального rendered dashboard.

Официальные ориентиры (Context7 `/grafana/grafana`):
[classic JSON model](https://grafana.com/docs/grafana/latest/dashboards/build-dashboards/view-dashboard-json-model/),
[stat](https://grafana.com/docs/grafana/latest/panels-visualizations/visualizations/stat/),
[classic schema source](https://github.com/grafana/grafana/blob/main/packages/grafana-schema/src/raw/dashboard/x/types.gen.ts).
