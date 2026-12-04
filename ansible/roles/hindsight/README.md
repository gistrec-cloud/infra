# hindsight

Самостоятельно развёрнутый [Hindsight](https://github.com/hindsightai/hindsight)
(память агентов: omp, Claude Code) в одноузловом k3s на хосте с
`hindsight_managed` (сегодня germany-02): Postgres с pgvector, API, Control
Plane, edge (nginx + Let's Encrypt) и ночной бэкап. Клиенты ходят прямо на
публичный адрес этого хоста, web-хост в пути не нужен.

Процедуры (первый деплой, обновление, откат, ротация ключей, восстановление,
ТСПУ) — в [`docs/runbooks/hindsight.md`](../../../docs/runbooks/hindsight.md).

## Как это устроено

```
клиент ──HTTPS──► <edge-адрес>:443 (hostPort) ──► под hindsight-edge ──► hindsight-api ──► hindsight-postgres
 Bearer <клиентский>   nginx: map → имя клиента,                       │ embed/rerank ONNX в процессе
                       Authorization := общий ключ                     └──► LLM API
браузер ──HTTPS──► <edge-адрес>:443 ──► edge (basic-auth) ──► hindsight-cp ──► hindsight-api
парент netdata ──wg──► 10.10.0.2:31888 (hostPort API: /health/ready, /metrics)
```

### Манифесты: каталог auto-deploy k3s

Роль кладёт три файла в `/var/lib/rancher/k3s/server/manifests/`, k3s применяет
их сам (AddOn в `kube-system`):

| Файл | Что внутри |
|---|---|
| `hindsight-base.yaml` | Namespace, PriorityClass `hindsight`, StorageClass `hindsight-local-retain` |
| `hindsight-secrets.yaml` | четыре Secret из vault (0600 root) |
| `hindsight.yaml` | Postgres (StatefulSet + PVC), API, CP, edge (Deployment, ConfigMap, PVC сертификатов), Service, NetworkPolicy |

Шаблоны: `hindsight.yaml.j2` включает `hindsight-edge.yaml.j2`, общие макросы —
`hindsight-macros.j2`.

Почему так, а не `kubectl apply` из ansible: kubeconfig и kubectl в роли не
нужны, повторный прогон с тем же содержимым ничего не меняет, а k3s заново
применяет файлы на каждом старте, то есть и после ежедневной перезагрузки
germany-02. Цена — ошибки применения не возвращаются в ansible: роль ждёт
`rollout status`, а причину смотреть так:
`k3s kubectl -n kube-system describe addon hindsight`.

Порядок внутри прогона: base → ждём неймспейс → секреты → ждём, пока у каждого
Secret появится новая контрольная сумма → поды. Сумма набора стоит аннотацией
в шаблоне тех подов, что его читают: смена ключа LLM перезапускает только API,
смена клиентского токена — только edge. Postgres при смене ключей не
перезапускается (его пароли нужны только initdb, смена — вручную, runbook).

**Удаление файла ресурсы не удаляет** (документация k3s), удаление объекта из
файла — удаляет. Полный снос: `k3s kubectl delete ns hindsight`, затем
`k3s kubectl delete priorityclass hindsight storageclass hindsight-local-retain`,
файлы из каталога и каталоги томов `/var/lib/rancher/k3s/storage/pvc-*` (класс
Retain — PV остаются вместе с данными, пока их не удалить руками).

### Экспозиция: hostPort с hostIP, без NodePort

На germany-02 NodePort смотрит во все адреса узла: kube-proxy делает DNAT для
любого локального адреса, пакет уходит в FORWARD мимо ufw INPUT (README роли
k3s; лечится `k3s_nodeport_addresses`). Поэтому всё публикуется `hostPort` с
`hostIP`. Плагин CNI portmap (он в цепочке flannel у k3s) при заданном hostIP
добавляет в DNAT-правило `-d <hostIP>` (containernetworking/plugins,
`portmap_iptables.go`, `fillDnatRules`): на других адресах узла правило не
срабатывает. После DNAT трафик проходит FORWARD по уже существующему
`route allow` для 10.42.0.0/16 — ufw не трогаем.

- **Edge** — `hindsight_edge_ip` (по умолчанию `ansible_host` — на germany-02
  это наш адрес из трёх) :80 и :443. Два других адреса хоста заняты соседским
  xray (:443) и nginx (:80) — их DNAT не касается.
- **API** — `hindsight_host_ip` (адрес в меше) :31888, только для парента
  netdata: `/health/ready` и `/metrics`. Порт из диапазона, который ufw и так
  пускает на `wg-fleet`.
- **CP** наружу не публикуется: только через edge.

Из-за hostPort два пода одной Deployment не уживутся — стратегия `Recreate`.
Она же нужна воркеру: `HINDSIGHT_API_WORKER_ID` стабильный, экземпляр один.

NetworkPolicy (встроенный в k3s kube-router): к Postgres — только от API; к
API — от edge, CP и из `hindsight_api_allow_from` (меш); к CP — только от
edge; к edge — отовсюду на 8080/8443. Источник после DNAT не меняется. Пробы
kubelet проходят по правилу kube-router «from local node».

### Edge: nginx + lego

Один под, два контейнера, оба без root и без capabilities, под одним UID 101
(пользователь nginx в `nginx-unprivileged`): ключ сертификата, который пишет
lego (0600), nginx читает без общих групп.

- **nginx** слушает 8080/8443, hostPort 80/443. :80 — только
  `/.well-known/acme-challenge/` и 301 на https для своих имён, остальное —
  обрыв. :443 — два `server` по точному `server_name`; чужой SNI —
  `ssl_reject_handshake`.
- **API-имя**: клиентский `Authorization: Bearer <токен>` → `map` → имя
  клиента; пустое имя — 401 без похода в API. В API уходит общий tenant-ключ
  (`upstream-auth.conf` из Secret), клиентам он не выдаётся. В лог пишется
  имя клиента, не токен. `/metrics`, `/docs`, `/redoc`, `/openapi.json` — 404.
  Лимиты на IP: `limit_req` (`hindsight_edge_rate`, burst), `limit_conn`,
  тело до `hindsight_edge_max_body`. `/mcp/` — без буферизации, таймаут 1 ч.
- **UI-имя**: `auth_basic` (bcrypt-строка из vault), затем вход по ключу CP на
  странице UI; `/api/auth/login` — 5 попыток в минуту с адреса. Пароль
  basic-auth в CP не передаётся. `/api/health` открыт без пароля — для пробы
  netdata, отдаёт только статус.
- **Сертификаты.** Путь к файлу в `ssl_certificate` содержит `$ssl_server_name`,
  поэтому nginx читает сертификат на каждом рукопожатии: стартует без него
  (рукопожатие просто не проходит, пока lego не выпустил) и подхватывает
  продление без reload, сигналов и общего process namespace. Подставить в путь
  произвольное имя нельзя: сервер выбран точным `server_name`.
- **lego** (`lego run` в цикле, раз в 12 ч; при ошибке — через 20 мин)
  выпускает и продлевает по сертификату на имя через HTTP-01 webroot: пишет
  токен в общий emptyDir, nginx его отдаёт. DNS-токен и wildcard-ключ на хосте
  не нужны. Аккаунт и сертификаты — на PVC (Retain), переживают ребут и
  пересоздание пода. `hindsight_acme_staging` — сервер LE staging и свой
  каталог на томе: переключение staging → боевой выпускает новый сертификат
  само. Email ACME — `tls_acme_email` из inventory.

### Ресурсы и соседство

Все поды Burstable (requests < limits): у них положительный `oom_score_adj`, и
при нехватке памяти на хосте ядро убьёт наш под раньше соседского xray. У
Guaranteed было бы −997 — наоборот. PriorityClass ниже системных и без
вытеснения.

| Под | requests | limits | ephemeral (req/lim) |
|---|---|---|---|
| hindsight-api | 250m / 1Gi | 2 / 2560Mi | 256Mi / 1Gi |
| hindsight-cp | 50m / 128Mi | 500m / 384Mi | 64Mi / 512Mi |
| hindsight-postgres | 100m / 384Mi | 1 / 1Gi (+ /dev/shm 128Mi) | 128Mi / 1Gi |
| hindsight-edge (nginx + lego) | 25m / 64Mi | 0.7 / 256Mi | 32Mi / 256Mi |
| **итого** | **~0.43 / ~1.6Gi** | **~4.2 / ~4.1Gi** | |

Диск: образы ≈ 0.55 (pgvector) + ≈ 0.8 (API, сжатый) + 0.09 (CP) + ≈ 0.05
(nginx и lego) GiB к загрузке; база — единицы ГБ в первый год; локальные
дампы за 7 дней.

### Образ API

Официальные образы ONNX Runtime не ставят намеренно (Dockerfile Hindsight).
В full-образе `onnxruntime 1.31.0` всё же есть — транзитивно через `flashrank`
(проверено по слою образа в ghcr), но он тянет torch и три модели: 1.83 GiB
сжатым, ~4.5 GB на диске. Поэтому свой образ `docker/hindsight-api`: slim 1.3.1
+ зависимости extra `local-onnx` версиями из `uv.lock` тега + модели,
закреплённые коммитом HF и sha256. Сборка — `.github/workflows/hindsight-image.yml`,
в ghcr `gistrec-cloud/hindsight-api-onnx`. Пакет надо один раз сделать
публичным (в нём только открытый код и модели под MIT и Apache-2.0).

Модели (выбраны RU/EN-эвалом): эмбеддинг `hindsight-ai/hs-embed-1`
(`onnx/model.onnx`, 384 dim, mean pooling, **без префиксов** — роль передаёт
пустые `QUERY_/PASSAGE_PREFIX`, иначе Hindsight подставил бы свои `query: `/
`passage: `), реранкер `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`
(`onnx/model_quint8_avx2.onnx`, до 50 кандидатов). Список с ревизиями и sha256 —
`docker/hindsight-api/models.txt`, пути — `hindsight_embeddings_onnx` /
`hindsight_reranker_onnx`. Эмбеддинг менять только до первой записи: потом
нужен `hindsight-admin reembed`.

### Почему эти модели

Выбор — по мини-эвалу на CPU: 146 абзацев заметок edalle (RU/EN), 31 запрос
(21 RU, 10 EN, из них 10 межъязыковых), реранк top-30. hs-embed-1 русский не
заявляет, но здесь обошёл multilingual-e5-small, а hs-rerank-1 на русском
снижал recall@5. Выборка маленькая: один запрос ≈ 0.03, разницы меньше 0.05 —
шум; устойчивы только строки ниже.

| recall@5 / MRR@10 | все | RU | межъязыковые |
|---|---|---|---|
| e5-small int8 + hs-rerank-1 | 0.749 / 0.925 | 0.686 / 0.913 | 0.725 / 0.883 |
| hs-embed-1 + mmarco quint8_avx2 | 0.842 / 0.958 | 0.839 / 0.938 | 0.917 / 0.950 |

`hindsight_mm_min_refresh_interval` (21600 с) ограничивает частоту
пересборки mental model: защита от runaway refresh (Hindsight issue #6471).

## Переменные

Главные; полный список с комментариями — `defaults/main.yml`.

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `hindsight_managed` | `false` | вся роль на этом хосте |
| `hindsight_api_image` | `""` | свой образ, **только по digest** (роль проверяет) |
| `hindsight_cp_image`, `hindsight_postgres_image`, `hindsight_edge_image`, `hindsight_lego_image` | digest'ы 1.3.1, pgvector 0.8.7-pg17, nginx-unprivileged 1.31.7, lego v5.8.2 | |
| `hindsight_host_ip` / `hindsight_api_host_port` | `wireguard_ip` / `31888` | API для парента netdata по wg |
| `hindsight_edge_ip` | `ansible_host` | публичный адрес edge (:80/:443) |
| `hindsight_api_hostname` / `hindsight_ui_hostname` | `hindsight.gistrec.cloud` / `hindsight-ui.gistrec.cloud` | имена в сертификатах и `server_name` |
| `hindsight_acme_email` / `hindsight_acme_staging` | `tls_acme_email` / `false` | аккаунт LE, staging для первого прогона |
| `hindsight_edge_rate`, `_burst`, `_conn_limit`, `_max_body` | `20r/s`, `100`, `32`, `32m` | лимиты edge на IP |
| `hindsight_llm_provider` / `hindsight_llm_model` | `anthropic` / `claude-haiku-5-5` | общая модель всех операций |
| `hindsight_llm_base_url`, `hindsight_llm_reasoning_effort`, `hindsight_llm_max_concurrent` | `""`, `""`, `4` | пустое не выставляется |
| `hindsight_llm_ops` | retain 2, consolidation 1 параллельных | per-op `provider/model/base_url/reasoning_effort/max_concurrent/max_retries/timeout` → `HINDSIGHT_API_<OP>_LLM_*` |
| `hindsight_llm_secret_env` | `{}` | секретное окружение API → Secret: per-op ключи, `CLAUDE_CODE_OAUTH_TOKEN` и т.п. |
| `hindsight_api_extra_env` | `{}` | прочее несекретное окружение API |
| `hindsight_backup_*` | 02:40, 7 дней, бакет `hindsight-backup` | ночной дамп |
| `hindsight_backup_age_recipient` | — | свой получатель age |

Секреты — `vault_hindsight_*` (`group_vars/all.vault.yml.example`).

## Мониторинг

У парента (russia-03, `host_vars`):

- httpcheck `hindsight_api` — по wg на hostPort API (`/health/ready`,
  проверяет и Postgres);
- httpcheck `hindsight_edge` — `https://hindsight.gistrec.cloud/health` без
  токена, ждём 401 (живы edge и TLS, путь как у клиентов);
- httpcheck `hindsight_ui` — `https://hindsight-ui.gistrec.cloud/api/health`
  (edge + CP);
- x509check обоих имён (`netdata_x509check_remote`) — продление lego;
- prometheus-джоба `hindsight` на `/metrics` API по wg.

Правила — `files/netdata/health.d/hindsight.conf`. На k3s-хосте — filecheck
`hindsight_backup`, его ловит `backup-staleness.conf`. Пока сертификат
staging, публичные пробы красные: go.d проверяет цепочку.
