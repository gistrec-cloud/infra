# Hindsight: деплой, обновление, ключи, бэкапы

Память агентов (omp, Claude Code) на germany-02 в k3s; клиенты ходят прямо
туда, HTTPS — edge-под (nginx + Let's Encrypt) на нашем публичном адресе
germany-02 (`ansible_host`, он же `germany-02.vps.gistrec.cloud`).
Устройство и переменные — [README роли](../../ansible/roles/hindsight/README.md).
Клиенты — [hindsight-clients.md](hindsight-clients.md), перенос банка из
Cloud и откат — [hindsight-migration.md](hindsight-migration.md).
Перезапуски юнитов и правки vault делает пользователь; команды ниже — для него.

## Что где

| | где | имя |
|---|---|---|
| API (+ `/mcp`) | germany-02, под `hindsight-api` | `https://hindsight.gistrec.cloud`; по wg `10.10.0.2:31888` — только health и метрики |
| UI (Control Plane) | germany-02, под `hindsight-cp` | `https://hindsight-ui.gistrec.cloud` (basic-auth, затем ключ CP) |
| TLS, токены клиентов, лимиты | germany-02, под `hindsight-edge` (nginx + lego) | `ansible_host` :80/:443, сертификаты на PVC `hindsight-edge-certs` |
| Postgres 17 + pgvector 0.8.7 | germany-02, `hindsight-postgres-0`, PVC `hindsight-local-retain` | Service `hindsight-postgres` внутри кластера |
| Бэкап | germany-02, `hindsight-backup.timer` 02:40 | `/var/backups/hindsight`, Gcore `hindsight-backups` / бакет `hindsight-backup` |
| Образ API | ghcr `gistrec-cloud/hindsight-api-onnx` | `docker/hindsight-api`, workflow `hindsight-image.yml` |
| Мониторинг | парент russia-03 | `health.d/hindsight.conf`; httpcheck `hindsight_api`, `hindsight_edge`, `hindsight_ui`; x509check `hindsight_*_cert`; prometheus `hindsight`; filecheck `hindsight_backup` |

kubectl: `ssh germany-02 sudo k3s kubectl -n hindsight …` (или `ssh -L` по README роли k3s).

## Первый деплой

Порядок важен: ключи и образ раньше ansible, **DNS раньше первого выпуска
сертификата** (lego проверяет HTTP-01 по публичному имени; без записи — ошибка
и повтор через 20 минут, а LE разрешает 5 неудачных проверок в час на имя).

1. **Storage для бэкапа.** `direnv exec terraform/gcore terraform -chdir=terraform/gcore plan`
   — ждём `2 to add` (storage и бакет, ничего больше), затем apply. Ключи:
   `terraform -chdir=terraform/gcore output -raw s3_hindsight_backups_access_key` / `…_secret_key`.
   Lifecycle на бакет (90 дней), как у остальных — boto3 тем же ключом.
   После apply — `scripts/backup-repo-files.sh` (state).
2. **age.** `age-keygen -o hindsight-backup.key`: публичная часть →
   `hindsight_backup_age_recipient` (host_vars germany-02), файл целиком → 1P
   Document «hindsight-backup age identity», локальную копию удалить.
3. **Vault.** Ключи по `all.vault.yml.example` (раздел Hindsight), каждый
   `openssl rand -hex 32`, кроме LLM-, S3-ключей и htpasswd. Копии — в 1P,
   item «hindsight <имя>». `vault_hindsight_client_tokens` — по токену на
   клиента. `vault_hindsight_ui_htpasswd` — `htpasswd -nB gistrec` (пароль
   спрашивается интерактивно и в аргументы не попадает; строку
   `gistrec:$2y$…` — в vault, пароль — в 1P).
4. **Образ.** PR с `docker/hindsight-api` → CI соберёт и прогонит smoke. После
   merge workflow опубликует образ и напишет в итог строку `hindsight_api_image`
   с digest. Пакет в ghcr один раз сделать публичным (Package settings →
   Change visibility), иначе k3s нужен imagePullSecret.
5. **Gitignored-файлы**: host_vars germany-02 (Hindsight, `k3s_nodeport_addresses`,
   `hindsight_acme_staging: true`) и russia-03 (мониторинг), DNS-записи в
   `terraform/dns/terraform.tfvars`.
6. **Диск germany-02.** Свободного места должно быть заведомо больше 15% (порог
   выселения образов kubelet) плюс ~5 ГБ — до запуска почистить docker bug-hunt.
7. **DNS:** `make tf-plan` → две grey A-записи (`hindsight`, `hindsight-ui` →
   germany-02) → `make tf-apply`. Проверить через DoH: `curl -s 'https://dns.google/resolve?name=hindsight.gistrec.cloud&type=A'`.
8. **k3s:** `ansible-playbook site.yml -l germany-02 --tags k3s` — новая
   `nodeport-addresses`, k3s перезапускается (поды узла — 1–2 минуты простоя).
9. **Hindsight:** `cd ansible && ansible-playbook site.yml -l germany-02 --tags hindsight > /tmp/hs.log 2>&1; tail -50 /tmp/hs.log`.
   Роль ждёт `rollout status`; первый старт — пулл образов и все миграции, до 15 минут.
   Edge готов сразу, сертификат lego выпускает в фоне:
   `ssh germany-02 sudo k3s kubectl -n hindsight logs deploy/hindsight-edge -c lego --tail=30`.
10. **Staging → боевой.** Когда `curl -skv https://hindsight.gistrec.cloud/health 2>&1 | grep issuer`
    показывает `(STAGING)` для обоих имён — `hindsight_acme_staging: false` и
    снова `--tags hindsight`: edge пересоздаётся, lego выпускает боевые в свой
    каталог на томе.
11. **Мониторинг:** `ansible-playbook site.yml -l russia-03,germany-02 --tags netdata`.
    Сверить контексты: `curl -s localhost:19999/api/v1/charts | grep -c prometheus_hindsight` на russia-03.
12. `scripts/backup-repo-files.sh` (vault, host_vars, tfvars).

Проверка:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://hindsight.gistrec.cloud/health                                  # 401: токена нет
printf 'header = "Authorization: Bearer %s"\n' "$(security find-generic-password -a "$USER" -s hindsight-curl -w)" |
  curl -s -o /dev/null -w '%{http_code}\n' --config - https://hindsight.gistrec.cloud/health  # 200 (503 — Postgres недоступен)
curl -s -o /dev/null -w '%{http_code}\n' https://hindsight.gistrec.cloud/metrics  # 404
curl -s -o /dev/null -w '%{http_code}\n' https://hindsight-ui.gistrec.cloud/      # 401: basic-auth
curl -s -o /dev/null -w '%{http_code}\n' http://hindsight.gistrec.cloud/health    # 301 на https
ssh germany-02 sudo systemctl start hindsight-backup.service && ssh germany-02 sudo ls -l /var/backups/hindsight
```

## ТСПУ

ТСПУ режет **исходящее** от потребительского провайдера в РФ к иностранному
origin после ~14 КБ (память `tspu-shapes-outbound-rf`), а retain из omp несёт
транскрипт сессии — десятки и сотни КБ вверх. Поэтому прямой путь проверен
замером **2026-12-04** с Мака (обычная домашняя сеть, sing-box `final → direct`):
временный TLS-листенер на `ansible_host`:443, по 3 повтора — upload 8 КБ,
32 КБ, 256 КБ, 1 МБ и download 300 КБ, все 15 запросов целиком (сервер
подтвердил полученный размер), 0.5–1.4 с, по clash_api соединения ушли
`direct`. Это одна сеть в один день: другой провайдер или изменение правил
могут дать обрыв.

Признак: retain/recall из omp зависают или падают по таймауту, а
`hindsight_edge` у парента зелёный (датацентровые пути ТСПУ не трогает).
Запасной путь без правок инфраструктуры — увести имя в тоннель sing-box
(выход через finland-01, дальше до germany-02 датацентровый путь):

```bash
~/Projects/xray-vpn/add.sh hindsight.gistrec.cloud
~/Projects/xray-vpn/add.sh hindsight-ui.gistrec.cloud
```

Повторить замер: на germany-02 временный TLS-листенер только на
`ansible_host`:443 (`socat OPENSSL-LISTEN:443,bind=…`, обработчик читает
`Content-Length` и отвечает, сколько получил) — пока edge не развёрнут; после —
те же `curl --resolve … --data-binary @<N КБ>` против `/health` с токеном, и
`~/Projects/xray-vpn/conns.sh` во время запроса — ушло ли `direct`.

## Клиенты

Подключение omp, Claude Code (MCP и плагин) и curl, хранение токенов —
[hindsight-clients.md](hindsight-clients.md). Перенос банка из Hindsight Cloud
и откат — [hindsight-migration.md](hindsight-migration.md).

Токен клиента ≠ ключ Hindsight: edge узнаёт клиента по токену и подставляет
общий ключ. Права у всех клиентов одинаковые (полный доступ ко всем банкам) —
так устроен встроенный `ApiKeyTenantExtension`.

## Обновление версии

Релизы частые, отката схемы у Hindsight нет: миграции идут при старте API.

1. Читать release notes между версиями (миграции, смена переменных).
2. В `docker/hindsight-api/Dockerfile` — новый digest slim-образа
   (`ghcr.io/vectorize-io/hindsight-api:<ver>-slim`), `HINDSIGHT_VERSION` в
   workflow, `constraints.txt` — версии из `uv.lock` нового тега. PR → CI →
   merge → digest из итога.
3. Digest CP: `ghcr.io/vectorize-io/hindsight-control-plane:<ver>` → `hindsight_cp_image`.
4. **Дамп перед апгрейдом:** `ssh germany-02 sudo systemctl start hindsight-backup.service`,
   убедиться, что свежий файл есть и офсайт ушёл. Записать имя файла.
5. Новый `hindsight_api_image` в host_vars → `--tags hindsight -l germany-02`.
   Поды пересоздаются (Recreate), миграции, rollout.
6. Проверка: `/health`, UI, `recall` из omp; алерты netdata чистые.

Postgres: minor pgvector/PG — новый digest того же мажора, как выше. Мажор PG
(17 → 18) — только через dump/restore в новый том.

## Откат

Downgrade схемы не документирован, поэтому откат = старый образ + дамп до
апгрейда:

1. `k3s kubectl -n hindsight scale deploy/hindsight-api deploy/hindsight-cp --replicas=0`
   (edge остаётся: клиенты получают 502 вместо таймаутов).
2. Восстановить дамп шага 4 обновления (раздел «Восстановление»).
3. Старый `hindsight_api_image` (и `hindsight_cp_image`) в host_vars →
   `--tags hindsight -l germany-02` (вернёт и replicas: 1).

Всё, что записано между апгрейдом и откатом, теряется.

## Ротация ключей

| Что | Шаги | Перезапуск Hindsight |
|---|---|---|
| Токен клиента (или отзыв) | правка `vault_hindsight_client_tokens` → `--tags hindsight -l germany-02` → новый токен клиенту | нет, пересоздаётся только edge (секунды) |
| Общий ключ API (`tenant_api_key`) | vault → `--tags hindsight -l germany-02` | API, CP и edge — одним прогоном; клиенты не меняются |
| Ключ входа CP | vault → `--tags hindsight -l germany-02` | CP; сессии UI сбрасываются |
| Пароль basic-auth UI | `htpasswd -nB gistrec` → строка в `vault_hindsight_ui_htpasswd` → `--tags hindsight -l germany-02` | нет, только edge |
| Ключ LLM | vault → `--tags hindsight -l germany-02` | API |
| Пароль роли `hindsight` | `k3s kubectl -n hindsight exec -it hindsight-postgres-0 -- psql -U postgres -c "\password hindsight"` (ввод интерактивно, не в аргументах) → тот же пароль в vault → `--tags hindsight -l germany-02` | API |
| Пароль `postgres` | так же, `\password postgres` → vault → прогон | нет (нужен только initdb и дампу) |
| Ключ S3 бэкапа | новый ключ storage в Gcore → vault → прогон | нет |

После любой правки vault — копия в 1P и `scripts/backup-repo-files.sh`.

## Бэкап и восстановление

Каждую ночь в 02:40 (вне окна ребута 04:15): `pg_dump -Fc` в поде Postgres →
проверка `pg_restore -l` → `/var/backups/hindsight/hindsight-<ts>.dump` → age →
`hindsight-backup/germany-02/` в Gcore. Локально 7 дней, офсайт — lifecycle
бакета. Маркер `.last-success` — только при чистом прогоне; старше 30 ч → warn,
50 ч → crit (`backup_marker_stale`).

Лог: `ssh germany-02 sudo journalctl -u hindsight-backup.service -n 50`.

### Восстановление

```bash
# 1. Дамп: локальный с germany-02 или офсайт
ssh germany-02 'sudo bash -c "set -a; . /etc/hindsight-backup.env; rclone --s3-no-check-bucket lsf offsite:\$S3_BUCKET/germany-02/"'
ssh germany-02 'sudo bash -c "set -a; . /etc/hindsight-backup.env; rclone --s3-no-check-bucket copyto offsite:\$S3_BUCKET/germany-02/<файл>.age /root/restore.age"'
# 2. Расшифровать (identity — только в 1P; на чужом хосте её не держать дольше нужного)
op document get "hindsight-backup age identity" --vault "Gistrec Cloud" > /tmp/hs.key
scp germany-02:/root/restore.age . && age -d -i /tmp/hs.key -o restore.dump restore.age && rm /tmp/hs.key
scp restore.dump germany-02:/tmp/restore.dump
# 3. Остановить приложение и восстановить
ssh germany-02 sudo k3s kubectl -n hindsight scale deploy/hindsight-api deploy/hindsight-cp --replicas=0
ssh germany-02 'sudo k3s kubectl -n hindsight exec -i hindsight-postgres-0 -c postgres -- \
  sh -c "PGPASSWORD=\"\$POSTGRES_PASSWORD\" pg_restore -h 127.0.0.1 -U postgres -d hindsight --clean --if-exists" < /tmp/restore.dump'
# 4. Вернуть поды (или прогон роли: он выставит replicas: 1)
ssh germany-02 sudo k3s kubectl -n hindsight scale deploy/hindsight-api deploy/hindsight-cp --replicas=1
ssh germany-02 sudo rm -f /tmp/restore.dump /root/restore.age
```

`scale` держится до ближайшего применения манифеста: ребут в 04:15 вернёт
`replicas: 1` сам. Восстановление в это окно не начинать.

### Restore-drill (раз в квартал и после каждого апгрейда)

Цель — доказать, что офсайт расшифровывается и разворачивается, а не что файл
есть. Шаги 1–2 выше, затем в отдельную базу того же пода:

```bash
ssh germany-02 'sudo k3s kubectl -n hindsight exec -i hindsight-postgres-0 -c postgres -- sh -c \
  "PGPASSWORD=\"\$POSTGRES_PASSWORD\" createdb -h 127.0.0.1 -U postgres hindsight_drill && \
   PGPASSWORD=\"\$POSTGRES_PASSWORD\" pg_restore -h 127.0.0.1 -U postgres -d hindsight_drill --no-owner" < /tmp/restore.dump'
# сравнить с живой базой: счётчики memory_units, documents, banks
for db in hindsight hindsight_drill; do ssh germany-02 sudo k3s kubectl -n hindsight exec hindsight-postgres-0 -c postgres -- \
  psql -U postgres -d $db -Atc "select (select count(*) from memory_units),(select count(*) from documents),(select count(*) from banks)"; done
ssh germany-02 sudo k3s kubectl -n hindsight exec hindsight-postgres-0 -c postgres -- dropdb -U postgres hindsight_drill
```

Расхождение в пределах записанного после дампа — норма; пустая или
нечитаемая копия — инцидент.

## Мониторинг

| Аларм | Что значит | Куда смотреть |
|---|---|---|
| `hindsight_health_down` | не отвечают ≥ 5 мин: API по wg (`hindsight_api`, вместе с Postgres), edge снаружи (`hindsight_edge`, ждём 401) или UI (`hindsight_ui`) | `k3s kubectl -n hindsight get pods`, `describe`, `logs`; только `hindsight_api` — линк `link_germany_wg`; только edge/UI — DNS, сертификат, `logs deploy/hindsight-edge -c nginx` |
| `x509check_days_until_expiration` (`hindsight_*_cert`) | сертификат edge не продлевается | `logs deploy/hindsight-edge -c lego`; :80 снаружи, DNS |
| `hindsight_llm_errors` | вызовы LLM падают после ретраев | ключ, квота, статус провайдера |
| `hindsight_consolidation_fail_fast` | модель ломает схему consolidation | другая модель только для consolidation: `hindsight_llm_ops.consolidation.model` |
| `hindsight_worker_failures` | фоновые операции падают | UI → Operations, логи API |
| `hindsight_llm_tokens_runaway` | расход токенов в разы выше обычного | петля ретейна клиента, refresh mental models |
| `backup_marker_stale` (`hindsight_backup`) | ночной дамп не проходит | `journalctl -u hindsight-backup.service` |

Расход токенов по дням: `GET /v1/default/banks/<bank>/llm-requests/stats` (с клиентским токеном).

## Известные риски

- **Чужой root.** Владелец germany-02 читает всё: базу памяти, ключ LLM,
  общий ключ API. Шифрование на диске от этого не спасает. Класть в память
  секреты нельзя; ключ LLM — с лимитом расходов у провайдера.
- **Ежедневный ребут 04:16** (cron владельца): 1–3 минуты простоя каждые сутки.
  Retain/consolidation, попавшие в окно, перезапускаются воркером
  (стабильный `WORKER_ID`, grace 90 с), клиенты omp досылают из outbox.
- **Диск.** Docker bug-hunt растёт на десятки ГБ в сутки и не чистится. При
  свободном месте < 15% kubelet удаляет образы, < 10% — выселяет поды; Postgres
  на полном диске падает. Следить за `out_of_disk_space_time` germany-02.
- **Один ключ на всё.** Любой клиент может удалить любой банк. Отзыв — по
  токену клиента на edge, разграничения прав нет.
- **CPU.** Пики bug-hunt забирают все 8 ядер: recall (реранкер) в это время
  медленнее; лимит API — 2 CPU.
- **TLS на чужом хосте.** Ключи сертификатов `hindsight` и `hindsight-ui` лежат
  на томе germany-02 — по одному имени, не wildcard; отзыв при компрометации —
  `lego certificates revoke` из пода.
- **ТСПУ** может начать резать прямой путь из конкретной сети — раздел «ТСПУ».
