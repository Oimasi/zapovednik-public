# Будущий GPU → cushki.example

**Пример, сейчас не запускается.** На текущем web-хосте GPU не заявлен.
Предпочтительный вариант при наличии private network — pull через VPN/SSH tunnel:
меньше exposed ingress и естественный `up`. Но для требуемого исходящего канала
GPU → web предусмотрен маленький Prometheus remote_write, не Pushgateway.

## Доверенная граница

Receiver принимает только POST `https://cushki.example/monitoring/api/v1/write`,
nginx TLS + отдельный BasicAuth `/etc/nginx/cushki-metrics.htpasswd` (bcrypt, user `gpu`).
Генерировать отдельный длинный случайный пароль; хранить на GPU в
`/etc/cushki-gpu/remote_write_password` root:65534 0640, не в аргументах или Git.
Пароль Grafana не использовать. На web — root:www-data 0640 хеш вне root-only
каталога `/etc/cushki` (0700), без ослабления прав этого каталога.
Без разрешения отправку закрытых фото/данных не выполнять; здесь отправляются
только согласованные агрегаты. TLS verification включена по умолчанию, не выключать.

Nginx ограничивает request body 1 MiB (compressed remote_write payload),
2 requests/sec + burst 4 **суммарно на server**, 2 concurrent requests, короткие
timeouts; принимает только exact route, не query/read/admin API.
429 sender повторяет с backoff. При стабильном внешнем GPU IP оператору стоит
добавить `allow <GPU IP>; deny all;` в этот exact location вместе с BasicAuth;
при нескольких/неизвестных адресах лучше VPN или mTLS, не публичный Prometheus UI.

**Ограничение Prometheus OSS receiver:** scrape `sample_limit`, `label_limit`,
`body_size_limit` и `query.max-samples` НЕ ограничивают remote ingestion.
У версии 3.16.0 нет receiver per-tenant active-series/sample hard cap. Nginx
body limit относится к сжатому payload и не исключает decompression/series abuse
от владельца credentials. Cgroup RAM/CPU ограничивает ущерб соседям, но receiver
может получить OOM и потерять доступность. Поэтому credentials — только одному
доверенному sender с ограниченными scrape/series, не произвольным клиентам.
При недоверенных sender нужен private pull или специализированный ingestion
gateway/хранилище с quotas (не входит в этот маленький deployment).
Размер retention не hard disk quota: отслеживать диск и head-series.

## Подготовка GPU-сервера (отдельное согласование)

1. Проверить реальное GPU, драйвер, NVIDIA runtime и memory budget.
2. Использовать Prometheus **v3.16.0** (agent mode `--agent` допустим), config
   `prometheus.yml`, host loopback listen, например
   `--web.listen-address=127.0.0.1:18704`. Пример — не compose и не unit,
   запуск выбирается после проверки GPU хоста. В agent mode задать отдельный
   writable `--storage.agent.path` и ограничить WAL retention
   `--storage.agent.retention.max-time=1h`; sender тоже требует CPU/RAM/disk limit.
   При обычном режиме задать retention size/time, не копировать web TSDB.
3. Установить node-exporter **v1.12.1** на `127.0.0.1:18705`, только host
   cpu/meminfo/loadavg, как в основном compose. Не открывать exporter наружу.
4. DCGM exporter — **не устанавливается этим проектом автоматически**. Выбрать
   и зафиксировать точный NVIDIA image tag/digest после проверки GPU/driver/DCGM
   compatibility по [официальному руководству](https://docs.nvidia.com/datacenter/dcgm/latest/gpu-telemetry/dcgm-exporter.html),
   привязать только `127.0.0.1:19400`, экспортировать только нужные fields.
   Без этого target `gpu-dcgm` будет `up=0`, это не 0% GPU.
   Универсального корректного NVIDIA pin без сведений о GPU/driver нет.
5. Backend `/metrics` — `127.0.0.1:18701`, отдельный локальный token в
   `/etc/cushki-gpu/backend-metrics.token`, root:65534 0640. Не копировать сюда
   Grafana admin env. Если GPU backend/exporter ещё нет — убрать соответствующий
   job до запуска либо оставить честный up=0, не подставлять fake source.
6. Оператор запускает `promtool check config prometheus.yml` с реальными путями
   секретов и проверяет firewall. Только затем включает sender и BasicAuth.

## Что ограничено в примере

`external_labels.node=gpu-1`; job names не конфликтуют с локальными.
Scrape каждые 15s, 2000 samples/job, label/body limits. Remote write v1 protobuf
совместим с явным accepted message type receiver. Один shard, batch максимум
500 samples, queue capacity 2000, sample age limit 5m. Это ограничение in-memory
queue, **не** полный размер WAL и не hard per-series quota. До запуска проверить
число series/частоту, держать общий поток небольшим (порядка <1000 samples/sec).

Metric allowlist пропускает только host CPU/RAM/load, GPU util/VRAM, `up` и
согласованные backend/train/validation метрики. Label allowlist удаляет UUID,
hostname, instance и случайные private labels; не добавлять произвольные labels.
`node`, `job`, индекс `gpu` обеспечивают различение series. Если удаление labels
склеивает две разные series (например MIG), сначала спроектировать ограниченный
идентификатор устройства и проверить уникальность, а не отправлять дубликаты.

Проверить authenticated delivery на GPU по собственным
`prometheus_remote_storage_*` и scrape `up`, а на web — фактические
`up{node="gpu-1"}`/GPU series и их timestamps. После отключения sender проверить
freshness и исчезновение instant series примерно через default lookback 5m;
history остаётся, stale data не превращается в 0. Dashboard не выдаёт старое
последнее число за текущий GPU. Validation использует собственный timestamp.
Сейчас эта интеграция **не проверена живым GPU**.
