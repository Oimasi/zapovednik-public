# Наблюдаемость CUshki

Отдельный лёгкий Docker Compose для существующего Ubuntu 24.04 хоста:
Grafana OSS + Prometheus + host node-exporter. Не создаёт GPU, backend, модель
или validation-результаты; dashboard без соответствующего источника показывает
«Нет данных». Telegram и web используют один backend и один контракт
[METRICS.md](METRICS.md). JSON dashboard и [DASHBOARD.md](DASHBOARD.md) поставляет дизайнер отдельно.

## Зафиксированные версии и стоимость

Проверено по официальным GitHub Releases 16.11.2026 (не `latest` tags):

| Компонент / образ | Версия | CPU ceiling | RAM/swap ceiling |
|---|---|---|---|
| `grafana/grafana` (OSS, AGPL-3.0) | [13.3.1](https://github.com/grafana/grafana/releases/tag/v13.3.1) | 0.50 | 384 MiB / без дополнительного swap |
| `prom/prometheus` (Apache-2.0) | [v3.16.0](https://github.com/prometheus/prometheus/releases/tag/v3.16.0) | 0.40 | 256 MiB / без дополнительного swap |
| `prom/node-exporter` (Apache-2.0) | [v1.12.1](https://github.com/prometheus/node_exporter/releases/tag/v1.12.1) | 0.10 | 64 MiB / без дополнительного swap |

Суммарно до 1 CPU и 704 MiB RAM контейнеров плюс небольшой Docker/kernel overhead.
Лимиты `cpus`, `mem_limit`, `memswap_limit` работают в обычном Compose, Swarm не нужен.
Подтверждённый на целевом сервере Compose v5.1.3 поддерживает этот файл.
При свободных ~1.6 GiB это оставляет резерв соседним сервисам. 256 MiB Prometheus —
осознанный малый бюджет: контролировать OOM/restarts и cardinality, а не поднимать
лимит на занятом сервере без согласования. PIDs и Docker logs также ограничены.

Retention — 7 дней **или** 2 GB блоков TSDB (что наступит раньше), WAL compression.
Это **не hard disk quota**: WAL/head/compaction требуют дополнительное место,
Grafana SQLite и образы тоже. Оставлять минимум 3 GB свободного диска, наблюдать
`df -h /var/lib/cushki/monitoring` и `du -sh` вручную/оператором; не удалять чужие
образы и volumes. Обновления образов только осознанной заменой pinned version.

## Сеть и пути

Linux `network_mode: host`, без Docker published ports. Каждый процесс **сам**
слушает только `127.0.0.1`; host mode не означает public bind:

| Порт | Назначение |
|---|---|
| `127.0.0.1:18701` | backend `/metrics`, Bearer auth, backend создаётся отдельно |
| `127.0.0.1:18703` | Grafana, `/grafana/`, публичный anonymous Viewer; admin только после login |
| `127.0.0.1:18704` | Prometheus UI/query/receiver, только локально |
| `127.0.0.1:18705` | node-exporter, только локально |

Публично только HTTPS nginx `/grafana/` и exact `/monitoring/api/v1/write`
с отдельной BasicAuth (будущий GPU). Prometheus query/admin/metrics наружу не проксируются.
Loopback — граница от внешней сети, **не** изоляция от других локальных процессов:
root/Docker administrators доверены. При недоверенных co-tenants нужен отдельный
хост/network boundary; сейчас их сервисы не меняются и не останавливаются.

| Host path | Назначение |
|---|---|
| `/opt/cushki/monitoring` | Этот каталог, стабильный путь configs/provisioning |
| `/etc/cushki/monitoring.env` | Только `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD`; root:root 0600 |
| `/etc/cushki/backend-metrics.token` | Только текст токена, root:65534 0640; container UID/GID 65534 |
| `/etc/nginx/cushki-metrics.htpasswd` | Хеш отдельного GPU-пароля, root:www-data 0640; не Grafana password |
| `/var/lib/cushki/monitoring/grafana` | UID 472, GID 0, 0750, SQLite/session/settings |
| `/var/lib/cushki/monitoring/prometheus` | UID/GID 65534, 0750, TSDB/WAL |

Секретные файлы создаёт оператор/главный агент **вне Git**. Env файл не shell script;
`/etc/cushki` остаётся root-only 0700; htpasswd вынесен в `/etc/nginx`, чтобы
worker www-data мог прочитать его без доступа к остальным секретам.
значения безопасно записываются без вывода в лог, например случайные hex/base64url.
Не запускать `docker compose config` без `--quiet` на реальных credentials:
interpolation выводит password. Пароль внутри container env доступен Docker root
через inspect — это принимаемая граница. `__FILE` не требуется.
Ротация admin env **не меняет пароль уже существующей Grafana DB**: использовать
Grafana API/CLI reset отдельно, не удалять БД ради смены пароля.

## Подготовка и запуск — только согласованный оператором

Ниже инструкции, не свидетельство проведённого deployment. Не включать их в общий
скрипт, который автоматически трогает чужой Docker/nginx. Нужен рабочий TLS для
`cushki.example`; HTTP endpoint не использовать для паролей.

1. Проверить существующие listeners через `ss -ltn`, RAM `free -m`, диск `df -h`,
   `docker ps`, `docker compose version`; 18703/18704/18705 должны быть свободны.
   Установленный Docker не переустанавливать. Не выполнять `docker system prune`,
   `down` чужих проектов или перезапуск Docker daemon.
2. Скопировать monitoring в `/opt/cushki/monitoring` со стабильными относительными
   путями, включая `grafana/dashboards/cushki-overview.json` с UID
   `cushki-overview` и `editable: false`. Этот dashboard — обязательный deployment
   артефакт дизайнера, не пустой заменитель. Не копировать локальные секреты.
3. Создать **только новые** каталоги хранения (не recursive chown чужих данных):

   ```sh
   sudo install -d -o root -g root -m 0755 /var/lib/cushki/monitoring
   sudo install -d -o 472 -g 0 -m 0750 /var/lib/cushki/monitoring/grafana
   sudo install -d -o 65534 -g 65534 -m 0750 /var/lib/cushki/monitoring/prometheus
   ```

   Проверить, что эти пути ещё не содержат чужие данные; install -d не применять
   к существующему чужому каталогу. Все bind mounts имеют `create_host_path:false`:
   пропущенный token/config вызывает ошибку, а не создаёт каталог вместо файла.
4. Оператор создаёт перечисленные секретные файлы и проверяет их **права, не
   содержимое**. Backend должен использовать тот же metrics token. Bind mount
   даёт Prometheus доступ только к одному token file, не ко всему `/etc/cushki`.
   Для ещё не подключённого GPU можно создать **новый пустой** htpasswd файл с
   правами root:www-data 0640: ни один remote login тогда не проходит.
   Не перезаписывать существующий htpasswd. Позже `htpasswd -B <file> gpu`
   интерактивно добавляет пользователя без пароля в аргументах/логах.
5. Проверить локальные конфиги перед запуском:

   ```sh
   cd /opt/cushki
   python3 -m unittest discover -s monitoring/tests -v
   sudo docker compose --env-file /etc/cushki/monitoring.env \
     -f /opt/cushki/monitoring/compose.yaml config --quiet
   sudo docker compose --env-file /etc/cushki/monitoring.env \
     -f /opt/cushki/monitoring/compose.yaml run --rm --no-deps \
     --entrypoint /bin/promtool prometheus check config /etc/prometheus/prometheus.yml
   ```

6. Включить `nginx/monitoring.http.conf` **один раз в `http {}`**, а
   `nginx/monitoring.routes.conf` — только внутри **существующего TLS server
   cushki.example** (ops/infra владеет базовым vhost). Не класть routes.conf в
   `conf.d` как самостоятельный http include. Пример include с неизменным путём:

   ```nginx
   # В http {}, не внутри server:
   include /opt/cushki/monitoring/nginx/monitoring.http.conf;
   # В TLS server {} cushki.example:
   include /opt/cushki/monitoring/nginx/monitoring.routes.conf;
   ```

   Сначала `sudo nginx -t`, затем только graceful `sudo systemctl reload nginx`.
   Сохранить исходный vhost для отката; не заменять весь domain config шаблоном.
7. Запустить только собственный compose:

   ```sh
   sudo docker compose --env-file /etc/cushki/monitoring.env \
     -f /opt/cushki/monitoring/compose.yaml up -d --wait --wait-timeout 120
   ```

   Проект называется `cushki-monitoring`, `container_name` не захватывает чужие
   имена. Node-exporter работает непривилегированно, с `pid: host` и read-only
   host mounts, без Docker socket, textfile/process collectors и чтения секретов.
   Включены только CPU/RAM/loadavg и filesystem корня `/`; чужие mounts и диски
   не обходятся. Root mount не превращает его в container metrics.

## Публичный просмотр для жюри

Datasource provisioned с UID `cushki-prometheus`, proxy access, local Prometheus.
Folder — `CUshki` (UID `cushki`), dashboards — read-only file provisioning;
главная страница — файл overview (UID `cushki-overview`).
По **явному согласию пользователя** Grafana доступна всем, включая жюри, без
логина: anonymous включён только с ролью **Viewer**, организация `Main Org.`
(default name в Grafana 13). Если оператор переименует организацию, нужно
согласованно обновить `GF_AUTH_ANONYMOUS_ORG_NAME`.
Публичны host CPU/RAM/диск, агрегаты runtime и остальные доступные datasource
метрики, не только видимые панели: Viewer может выполнять read-запросы к datasource.
Секреты, фото, PII и приватные labels **не публиковать** — [METRICS.md](METRICS.md).
Anonymous Editor/Admin не включать; dashboard остаётся read-only.

Proxy auth и sign-up выключены; nginx не подставляет пользователя из заголовков.
Admin API и изменения доступны только после входа с учётной записью оператора;
admin password по-прежнему задаётся root-only env, session cookie secure.
Жюри не нужны credentials, существующую Viewer-учётку можно оставить без изменений.

## Smoke-check после запуска

```sh
curl --fail --silent http://127.0.0.1:18704/-/ready
curl --fail --silent http://127.0.0.1:18703/grafana/api/health
curl --fail --silent http://127.0.0.1:18705/metrics | grep '^node_memory_MemTotal_bytes '
curl --fail --silent 'http://127.0.0.1:18704/api/v1/query?query=up'
sudo docker compose --env-file /etc/cushki/monitoring.env \
  -f /opt/cushki/monitoring/compose.yaml ps
ss -ltn | grep -E ':1870[345]\b'
```

Должны быть только loopback listeners, все контейнеры running, Grafana и
Prometheus healthy. Backend target `up=0` до его установки — честная ошибка
источника, не повод рисовать runtime 0. `/grafana/api/health` проверяет DB/service,
а не наличие всех dashboard panels или правильную datasource.

Снаружи без cookies/логина: `/grafana/` → overview, host CPU/RAM и
реальные изменения runtime после запроса в обоих каналах. Сверить host RAM с
`free`, убедиться в отсутствии GPU/validation данных. Browser flow проверяет
оператор, не подменять его одним curl. `/monitoring/api/v1/query` и
`/monitoring/metrics` → 404; POST `/monitoring/api/v1/write` без credentials → 401;
методы кроме POST могут получить 403. Безопасно проверять именно POST без body,
не отправлять приватные фото/метки. С authenticated invalid payload ожидается 400,
не 200 — endpoint не принимает произвольный JSON. Не сообщать о работающем GPU
до реального remote sample и freshness-check.

Проверить `docker stats --no-stream` для **этих** контейнеров и restart count:
memory limits 384/256/64 MiB, CPU caps 0.5/0.4/0.1. Проверить браузером logout,
anonymous Viewer permission и default home page; без входа нельзя менять dashboard
или обращаться к admin API. Проверить отдельный admin login/logout.
Перезапуск только собственного compose
должен сохранить пользователя/dashboards/TSDB. Не перезапускать соседа ради теста.

## Remote GPU, изменения и откат

Будущий исходящий remote_write — [remote-gpu/README.md](remote-gpu/README.md).
На сервере без GPU ничего GPU-тяжёлого не запускается; Pushgateway не нужен.
Receiver включён локально, но при пустом htpasswd снаружи никто не авторизуется.

Для конфигурации Prometheus после promtool — `compose restart prometheus`:
HTTP reload/admin отключены. File provisioning Grafana перечитывает dashboards,
datasource/environment меняются через пересоздание своего сервиса. Заменять
bind-mounted отдельные файлы на хосте через atomic rename можно только с
пересозданием контейнера (старый mount может держать старый inode), включая token.
При сбое вернуть предыдущие config/image pins и `compose up -d` только этого
проекта; persistent данные не удалять. Downgrade Grafana/Prometheus storage может
быть несовместим: перед upgrade сохранить собственные данные с остановленным
собственным стеком, по согласованному запасу диска, без `down -v`.

## Проверки репозитория

```sh
python -m unittest discover -s monitoring/tests -v
```

Compose/Prometheus/provisioning сохранены в JSON-синтаксисе YAML (официальные
парсеры его поддерживают); stdlib tests проверяют структуру без PyYAML.
файл проверки компонента в `.github/workflows/` запускает эти тесты, `docker compose config --quiet`
с фиктивными CI-only credentials и `promtool check config` для обоих конфигов
в pinned image. CI не деплоит, не знает production secrets, не требует GPU.
Hosted job выполняется **только** при repository variable `ENABLE_HOSTED_CI=true`:
из-за недоступного billing по умолчанию выключен, включая workflow_dispatch.
Это skip, **не успешная проверка**; self-hosted runner не устанавливается.
До включения hosted CI обязательные проверки выполняет оператор на сервере
командами выше; итог и реальный вывод сохраняются в deployment-отчёте.
Nginx проверяется `nginx -t` в реальном vhost на сервере: изолированный fake server
не доказывает отсутствие конфликтов с уже существующими routes.

Документация: [Grafana config](https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/),
[provisioning](https://grafana.com/docs/grafana/latest/administration/provisioning/),
[Prometheus configuration](https://prometheus.io/docs/prometheus/latest/configuration/configuration/),
[storage](https://prometheus.io/docs/prometheus/latest/storage/),
[receiver API](https://prometheus.io/docs/prometheus/latest/querying/api/#remote-write-receiver),
[node-exporter container](https://github.com/prometheus/node_exporter/tree/v1.12.1#docker).
