# Серверный CI/CD CUshki

Компактный polling deploy без GitHub webhook, Docker и дополнительных Python-зависимостей.
Это **доверенная root-инфраструктура**, устанавливаемая вручную после review; ветка `ops`
**никогда не обновляет исполняемый orchestrator автоматически**. Здесь нет apt/Node/SSL bootstrap.

## Контракт и границы

- Ubuntu 24.04, Python 3.12, systemd 255, nginx и уже выданный сертификат `cushki.example`.
- Репозиторий `/opt/cushki/repo.git` — bare, `origin` использует read-only GitHub deploy key.
  Fetch явно обновляет **`refs/remotes/origin/{backend,bot,web}`**, не устаревающие локальные `refs/heads` bare clone.
- Только эти три ветки deploy-ятся, точно по SHA. `main`, `ops`, документация — нет.
- Начальный порядок: **backend → bot → web**. Если backend ещё не deployed либо его observed SHA
  отличается от deployed, новые bot/web остаются `blocked` с сохранённым pending. Failed backend
  не повторяется сам. Уже запущенные клиенты не останавливаются. Web ждёт первый работающий bot.
- Это **не проверка совместимости будущего API**: `/v1` должен сохранять обратную совместимость.
  Breaking API/schema требует отдельно согласованной миграции, а не независимого push трёх веток.
- Приложения работают как `cushki`; CI — отдельный `cushki-build`, root только публикует файлы,
  меняет symlink и управляет service. Git branch code никогда не запускается root.
- Runtime source root-owned read-only для обоих пользователей. Builder пишет только свежий workspace,
  не current/previous, `/etc/cushki` или runtime data. `env -i`, явный Node PATH, отдельный private tmp,
  ProtectSystem/ProtectHome/ProtectProc, cgroup MemoryMax/CPUQuota/TasksMax. Это **не security sandbox
  для исполнения враждебного кода разных арендаторов**; сеть CI доступна для npm, один общий build UID.
- Python-компоненты сейчас stdlib-only: нет `pip install` из ветки и нет скачивания assets/весов.
  При добавлении зависимостей сначала согласовать отдельную воспроизводимую схему установки.

## Файлы и владельцы

| Путь | Владелец / режим / назначение |
|---|---|
| `/opt/cushki/infra` | root, каталоги 755 / файлы 644; вручную проверенный deploy.py |
| `/opt/cushki/tools/node/bin` | scoped Node 24 (глобальный Node 20 не менять) |
| `/opt/cushki/repo.git` | root, bare repository; builder не должен иметь write |
| `/opt/cushki/work/{component}/{sha}` | только этот staging chown cushki-build; после CI удаляется |
| `/opt/cushki/releases/{component}/{sha}` | root 755/644, неизменяемый активированный release |
| `/opt/cushki/current/{component}` | root atomic symlink |
| `/etc/cushki` | root **700** |
| `/etc/cushki/{deploy,backend,bot}.env` | root **600**; systemd читает до смены User |
| `/etc/cushki/github_deploy` | root **600**, read-only repository deploy key |
| `/etc/cushki/github_known_hosts` | root 600; заранее проверенные GitHub host keys |
| `/etc/cushki/nginx-api-auth.conf` | root **600**, nginx master читает при reload |
| `/var/lib/cushki/deploy` | root **755** (только безопасный public-status.json имеет 644) |
| `state.json`, `*.lock` | root 600; автоматические backup не создаются |
| `/var/lib/cushki/backend`, `/var/lib/cushki/bot` | cushki **700**, существующие данные не chown builder |
| `/var/lib/cushki/assets/demo/photos` | готовые разрешённые assets, readable cushki, не writable builder |
| `/var/log/cushki` | root **700**, redacted bounded .txt |

`.release.env` создаётся orchestrator в каждом release, содержит только `RELEASE_SHA=<40 hex>`.
Runtime unit читает общий config, затем этот файл: SHA нельзя случайно оставить от предыдущего запуска.
Не запускать deployment с произвольными параметрами путей из ветки: инфраструктурные пути фиксированы в коде.

## Обязательная конфигурация

Секреты задаются **на сервере**, не в Git и не в командной строке shell/history. Формат env —
systemd `KEY=value`, без `export`, без shell substitution; значения токенов не выводить.

`/etc/cushki/deploy.env`:

```dotenv
NOTIFY_BOT_TOKEN=<токен отдельного notification-бота>
NOTIFY_CHAT_ID=<разрешённый chat id>
WEB_HEALTH_URL=https://cushki.example/deploy-version.json
```

По явному решению пользователя **никакие SQLite backup не создаются**. Устаревшая переменная
`BACKEND_SQLITE_PATH` больше не используется. Рабочая БД, feedback, uploads и другие пользовательские
данные не удаляются и не откатываются; миграции должны сохранять совместимость и данные.

`/etc/cushki/backend.env`: переменные по **актуальному `backend/README.md`** ветки backend.
Обязательные наблюдаемые свойства: listen `127.0.0.1:18701`, общий assets path
`/var/lib/cushki/assets`, feedback DB в `/var/lib/cushki/backend`, `/health` без auth возвращает
`{"status":"ok","mode":"demo","revision":"<RELEASE_SHA>"}`, private API принимает bot и web tokens.
Названия backend env не угадываются orchestrator; согласовать с реализацией backend перед установкой.

`/etc/cushki/bot.env` (в соответствии с текущим `bot/config.py`):

```dotenv
TELEGRAM_BOT_TOKEN=<runtime bot token, НЕ notification token>
TELEGRAM_ALLOWED_USER_IDS=<разрешённые числовые user IDs через запятую>
BOT_BACKEND_MODE=http
BACKEND_URL=http://127.0.0.1:18701/v1
BACKEND_TOKEN=<backend server token>
BOT_DB_PATH=/var/lib/cushki/bot/demo.sqlite
BOT_ASSETS_PATH=/var/lib/cushki/assets
BOT_HEALTH_PATH=/var/lib/cushki/bot/health.json
```

Notification bot обязан быть **другим** ботом или только использовать sendMessage/sendDocument;
worker не вызывает getUpdates. Не запускайте второй экземпляр runtime long polling вручную.
`systemctl restart` сначала завершает старый процесс/его cgroup, потом запускает новый.

`/etc/cushki/nginx-api-auth.conf` — одна директива, значение parent устанавливает безопасно:

```nginx
proxy_set_header Authorization "Bearer <WEB_PROXY_TOKEN>";
```

Это server-side token, никогда не `VITE_*`. Runtime backend должен принимать соответствующий
WEB_PROXY_TOKEN; токен не делает сайт приватным: публичный same-origin proxy разрешает сайт посетителям.
Для закрытых фото нужна отдельная согласованная access policy. Сейчас — разрешённые demo assets.
Nginx `/demo/photos/` читает готовый shared каталог `/var/lib/cushki/assets/demo/photos/`:
он отсутствует в Git и npm build, повторно скачивать его build-пользователем не нужно. Nginx user
должен иметь только чтение/traverse этих разрешённых фото, не runtime upload/data dirs.

## Установка проверенной версии (вручную, root)

Parent уже подготовил users, bare repo, keys, scoped Node и сертификат. Не повторять bootstrap,
не менять чужие nginx sites. Следующие команды — инструкция, **не заявление о live-проверке**.

1. Остановить только существующие CUshki deploy timer/worker при обновлении инфраструктуры,
   дождаться окончания worker (не менять исполняемый файл посреди CI).
2. Скопировать проверенные `infra/deploy.py`, `infra/systemd/*`, `infra/nginx/cushki.example.conf`
   из review-нутой версии, не из произвольного checkout build-пользователя.

```sh
install -d -o root -g root -m 755 /opt/cushki/infra /opt/cushki/work /opt/cushki/releases /opt/cushki/current /var/lib/cushki/deploy
install -d -o root -g root -m 700 /var/log/cushki
# reviewed/ ниже — каталог доставленных и проверенных файлов; заменить фактическим путём
install -o root -g root -m 644 reviewed/infra/deploy.py /opt/cushki/infra/deploy.py
install -o root -g root -m 644 reviewed/infra/systemd/* /etc/systemd/system/
chmod 600 /etc/cushki/deploy.env /etc/cushki/backend.env /etc/cushki/bot.env /etc/cushki/nginx-api-auth.conf
python3 -m py_compile /opt/cushki/infra/deploy.py
systemd-analyze verify /etc/systemd/system/cushki-*.service /etc/systemd/system/cushki-deploy.timer
systemctl daemon-reload
```

3. Убедиться, что `/var/lib/cushki/assets` и parents доступны cushki, runtime data dirs принадлежат
   cushki и mode700; никаких рекурсивных chown assets/data в пользу builder.
4. `infra/nginx/cushki.example.conf` — reference, **не файл для слепой замены установленного vhost**.
   Parent уже установил TLS vhost с ACME root `/var/www/cushki-acme`, API rate limit3r/s и upload1r/s,
   burst3; сохранить эти настройки и дополнения мониторинга. Шаблон использует `/var/www/letsencrypt`:
   фактический webroot из renewal-конфигурации важнее reference. Сертификат не перевыпускать.
   Monitoring include здесь не добавляется: parent подключает его позже, только после подготовки файла.
5. Только при первоначальной установке без готового защищённого vhost адаптировать reference
   и заменить временный site cushki.example; не создавать второй server_name-конфликт:

```sh
install -o root -g root -m 644 reviewed/infra/nginx/cushki.example.conf /etc/nginx/sites-available/cushki.example
ln -sfn /etc/nginx/sites-available/cushki.example /etc/nginx/sites-enabled/cushki.example
nginx -t && systemctl reload nginx
systemctl enable cushki-backend.service cushki-bot.service
systemctl enable --now cushki-deploy.timer
systemctl start cushki-deploy.service
```

Не `enable --now` runtime services до публикации: их первый старт делает orchestrator в правильном порядке.
Nginx сначала может отдавать 503 по version endpoint, пока ещё нет web release — это не deployment failure.

## Проверка/управление

```sh
python3 /opt/cushki/infra/deploy.py status
curl --fail https://cushki.example/deploy-status.json
systemctl list-timers cushki-deploy.timer
systemctl status cushki-deploy.service cushki-deploy-worker.service cushki-backend.service cushki-bot.service
curl --fail http://127.0.0.1:18701/health
curl --fail https://cushki.example/deploy-version.json
# Явно повторить только failed SHA, без пустого коммита:
python3 /opt/cushki/infra/deploy.py retry backend
systemctl start cushki-deploy.service
```

Для `notify-test` нужны env из config: не использовать `source` с токенами в интерактивной истории.
Безопасный запуск средствами systemd (те же возможности ручного runtime окружения, без печати config):

```sh
systemd-run --quiet --wait --pipe --collect --property=EnvironmentFile=/etc/cushki/deploy.env \
  /usr/bin/python3 /opt/cushki/infra/deploy.py notify-test
```

Обычный `scan`/`work` вручную не загружает deploy.env сам — запускайте соответствующий service.
`status`/`retry` секреты не требуют. Отдельный notify service не блокирует build, activation или rollback.
Нельзя публиковать `journalctl` целиком или читать env-файлы в чат.

### Как понимать состояние

JSON атомарно записывается с fsync+rename; краткий safe public summary отдельно, без путей логов,
токенов, chat IDs и notification payload. Внутренний state читать root.
Если обновление public projection не удалось после успешной записи state, rollout не откатывается;
в journald безопасное предупреждение, следующий state write повторит projection. При сомнениях root CLI status
читает authoritative state, не потенциально отставший nginx JSON.
`scan.ok/at/error` отдельно показывает свежесть fetch; при недоступном Git нельзя считать старый SHA свежим.
`housekeeping=needs_attention` — cleanup не завершился, это не отменяет уже здоровый deployment.

- `observed`/`fetched=true` — SHA увиден после успешного fetch: GitHub уже содержит этот commit.
  Это **не** заявление, что worker выполнял/подтвердил ваш локальный `git push`.
- `pending.sha/since` — стабильный кандидат, debounce 20 сек; новый SHA заменяет только свой компонент.
- `deps → tests → build → activating → deployed`; stage timestamps — Unix seconds.
  `attempted` отдельно от `deployed`; queued/blocked/superseded **не равно failed**.
- `failed_stage`, короткий безопасный `error`, `rollback`, `health` показывают итог ошибки.
- Failed тот же SHA не повторяется на каждом poll; новый SHA автоматически обрабатывается.
  Для того же SHA только `retry component`. `retry` разрешён только для `failed`, не busy.
- `superseded` считает пропущенные версии; нет отдельного failure-спама на каждую отмену.
- До deps stage отдельный scan каждые ~20 сек читает **все три ветки**, даже пока worker строит.
  Worker берёт не более одного компонента за запуск, fair round-robin, один глобальный flock.
  Вторая копия worker ничего не запускает. Порядок зависимостей сильнее fairness.
- В конце CI повторный fetch: если обновилась **эта** ветка, не активировать старую, сохранить pending.
  Коммит другой ветки не отменяет текущую activation. Git и filesystem не имеют общей транзакции:
  коммит **после** последней проверки может кратко уступить место старому, но следующий poll поставит новый pending.
- При прерывании CI persisted ci_unit останавливается перед recovery; старый current health проверяется,
  interrupted SHA помечается failed без retry-loop. При прерывании activation проверяется current SHA+health:
  здоровый новый release фиксируется deployed, иначе rollback прежнего symlink и restart+health.
- Во время неудачного health activation прежний deployed SHA не перезаписывается: старый release
  временно сохраняется до проверки нового health и нужен только для rollback этой activation. После
  успешного health `previous=null`, старые release сразу удаляются; отката на предыдущую версию после
  успешного deployment больше нет. Первый неудачный
  deployment без прежней версии отключает новый runtime; rollback status `stopped_no_previous`.
- Health: backend до45 сек, active service + точные status/mode/revision; bot до75 сек,
  active service + свежий heartbeat после activation с правильной revision, status `ok`/`ready`.
  Bot heartbeat обновляется после successful getUpdates (не после старта процесса), допускается возраст40 сек.
  Web проверяет локальный deploy-version и **реальный HTTPS URL** с тем же SHA; TLS не отключается.
- Root-only журналы до64KiB каждый, редактируются **до записи**: значения secret env/config,
  Telegram token patterns, credential URL; multipart failure document повторно redacted и ограничен.
  Не печатаются urllib исключения с token-bearing URL. CI получает env без токенов.
- Telegram: одно coalesced сообщение «GitHub принял / скачан / CI запущен», если успеет отправиться;
  финальный success — только короткое `ok — обновлён … по коммиту: <полный SHA>`.
  Быстрый success заменяет ещё не доставленное progress, stage timestamps остаются в status.
  Failure — этап+SHA и безопасный .txt. Queue durable, одна отправка/30сек,
  delivery at-least-once (при crash между HTTP и ack возможно одно повторное сообщение).
  Terminal outbox metadata сохраняются до ack, без отбрасывания по размеру очереди; при длительной
  недоступности Telegram очередь metadata может расти. Progress coalesced, superseded не создаёт failures.

Обычно дождаться **2–5 минут**, проверить SHA/stage/timestamps/health, не делать пустые repush-коммиты.
Очередь/ожидание debounce/CI — не ошибка. npm deps может идти дольше. Каждый CI stage ограничен cgroup
580 сек + stop10сек (менее10мин), 1 CPU / **768MiB RAM / без swap**; тяжёлые компоненты не параллелятся.
Shared host имеет4GB RAM, исходно занято около2.3GB; для Grafana+Prometheus предусмотрен общий
ceiling примерно700MiB. Runtime потолки backend640M и bot384M сохранены; это пределы, не резервации,
их сумма не гарантирует наличие свободной памяти. При memory-limit failure CI не активирует release;
перед повышением лимитов нужен повторный расчёт общего бюджета хоста.
Набор `npm ci`, `npm test` (проверяется tests>0), `npm run build` с `VITE_API_BASE=/api/v1`;
Python `python3 -m unittest discover -s {component}/tests -v` (также tests>0), compileall.
Итоговая тестовая сводка проверяется в последних8KiB вывода в памяти, независимо от redaction и
обрезки журнала; отсутствие сводки fail-closed, не «успешно ноль тестов».

## Retention и откат

После успешного exact health сохраняется **только current release** этого компонента. Все прежние
release удаляются из собственного hardcoded component root; `previous=null`. До завершения activation
старый current временно остаётся для rollback при failure. При неудаче rollback фактический current
и последний подтверждённый deployed не удаляются. Ошибка cleanup не превращает здоровый deployment
в failed: `housekeeping=needs_attention`, следующий scan повторяет безопасный cleanup под worker lock.

Существующий release того же SHA (например, после частичного cleanup или owner rollback A→B→A)
можно повторно активировать без перезаписи только после проверки: exact SHA в `.release.env`,
component/entrypoint, web deploy-version, root owner и отсутствие group/other write, symlinks,
hardlinks и специальных файлов. CI всё равно проходит заново; затем refetch/switch/restart/health.
Повреждённый existing release отвергается, а не ремонтируется или перезаписывается молча.

Журналы — последние2/компонент, максимум64KiB каждый; отдельно защищён журнал текущего failed SHA,
пока его sendDocument ожидает ack, затем prune. Для старого события, чей журнал уже вытеснен retention,
sendDocument честно сообщает, что журнал отсутствует; SHA/этап остаются в outbox до ack.
Npm cache находится в `.npm-cache` своего workspace (не глобальный HOME); staging/node_modules/cache
удаляются после успешного CI/publish до activation либо после failed CI. PrivateTmp стадии уничтожается systemd.
Рабочие БД/feedback, runtime state, assets, secrets, certs и monitoring TSDB — **не старые release**,
cleanup их не касается. Автоматических database backup нет. Чужие приложения и backup не трогаются.
На диске11GB свободно следить за runtime SQLite/WAL/TSDB: приложение не получает бесконечную квоту.
Нет автоматической destructive schema rollback; после успешного deployment прежняя версия не хранится.

## Локальные проверки / CI

**Обязательный CI — серверный worker**: deps/tests/build каждого SHA до activation. Он независим
от GitHub Actions conclusions, billing, очереди runner и `ENABLE_HOSTED_CI`; hosted status не является
разрешением на deploy и не заменяет серверные тесты.

Hosted ops workflow — опциональный: job выполняется только при repository variable
`ENABLE_HOSTED_CI=true` (по умолчанию переменная отсутствует/false). Есть `workflow_dispatch`.
По умолчанию **hosted skipped — не test pass**. Обнаруженный parent blocker Actions: billing/spending
limit, job не стартовал (runner_id0, steps[]); оплата и self-hosted GitHub runner не требуются для этого deploy.
Не подключать self-hosted runner к root deployment workspace ради обхода этого ограничения.

```sh
python -m unittest discover -s infra/tests -v
python -m py_compile infra/deploy.py
```

Tests исполняют реальную state-machine с fake git/CI/health/clock/network transport; временные файлы настоящие.
Проверяются debounce/burst/fairness, global lock, same-SHA failure/retry, новые коммиты, superseded,
чужая ветка, initial dependency block, health rollback/crash recovery, notifier independence,
redaction/chunk boundaries, archive/link rejection, test count, current-only retention,
отсутствие backup-кода, проверяемый reuse immutable release и safe public state.
На Windows Linux-only flock/permissions проверки пропускаются; включённый и доступный hosted ops CI
на Ubuntu/Python3.12 запускает их. Пока hosted skipped, Linux-интеграцию проверяет parent на сервере отдельно.
CI validate units синтаксически без серверных env/paths; это не live deployment/systemd sandbox verification.

**Не проверено этой поставкой:** SSH/live server activation, реальный systemd-run cgroup,
public HTTPS/Telegram и полномасштабный end-to-end обоих клиентов. Parent выполняет и фиксирует эти проверки
после установки; успех unit tests не является доказательством live deployment.
