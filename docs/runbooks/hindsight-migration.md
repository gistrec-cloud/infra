# Hindsight: перенос банка из Cloud и откат

Банк `edalle` из Hindsight Cloud (`https://api.hindsight.ai`) → self-hosted
(`https://hindsight.gistrec.cloud`). Сервер — [hindsight.md](hindsight.md),
клиенты и функция `hs` — [hindsight-clients.md](hindsight-clients.md).

## Исходное состояние

- Cloud: банк `edalle`, 23 заметки, задан `retain_mission`. API Cloud `1.3.0`,
  export/import включены (`/v1/version`).
- Self-hosted `1.3.1`. Архив совместим: `manifest.json` → `schema_version` = 1
  в обеих версиях, импорт требует ровно 1.
- omp в 10 репо `~/Projects/edalle/`: `.github`, `backend`, `edalle-foodops`,
  `edalle-foodops-landing`, `edalle-landing`, `food-scraper`, `front`, `imports`,
  `recipe-bot`, `telegram` — `apiUrl: https://api.hindsight.ai`, `bankId: edalle`,
  `scoping: per-project-tagged`, `globalScope: true`.
- Токен omp — `HINDSIGHT_API_TOKEN` в `~/.omp/agent/.env`, один на все репо.

## Что переносится

| | Переносится | Не переносится |
|---|---|---|
| Данные (`include_data`) | документы, факты, наблюдения и состояние консолидации, чанки | эмбеддинги (пересчитываются нашей моделью), id в БД (новые UUID) |
| Конфиг (`include_bank_config`) | `retain_mission`, директивы, вебхуки, ментальные модели с содержимым и trigger | алиасы банка |
| История (`include_history`) | на Cloud выключена — нечего | ключи Cloud, биллинг, незавершённые операции |

Импорт LLM не вызывает (факты берутся из архива): расход LLM на перенос — 0.

## Чеклист

### 1. Подготовка (до окна)

- [ ] Self-hosted поднят по [hindsight.md](hindsight.md), токены `omp-mac` и
      `curl` выданы.
- [ ] Банк `edalle` на self-hosted **не** создан: `restore` требует, чтобы
      банка не было. Любой запуск omp с новым URL создаст пустой банк — тогда
      удалить его или импортировать `mode=merge`.
- [ ] Доступ (`HS=https://hindsight.gistrec.cloud`, `HS_TOKEN` — токен `curl`):

```bash
hs GET /v1/version          # 1.3.1, document_import_api: true
hs GET /v1/default/banks    # 200, пусто
```

### 2. Заморозка записи в Cloud

- [ ] Закрыть сессии omp в репо `edalle` (или `HINDSIGHT_AUTO_RETAIN=false`).
- [ ] В одной сессии `/memory enqueue`: outbox досылается в Cloud. После смены
      URL записи под старым ключом в self-hosted сами не уйдут.
- [ ] Очередь Cloud пуста: `operations?status=pending` и `status=processing` —
      пустые списки (иначе в экспорт попадут неконсолидированные факты).

### 3. Экспорт из Cloud

Ключ Cloud (`hsk_…`) — только в этом шелле: `HS=https://api.hindsight.ai`,
`HS_TOKEN=<ключ Cloud>`.

```bash
hs POST '/v1/default/banks/edalle/transfer/export?include_data=true&include_bank_config=true&include_history=false'
hs GET /v1/default/banks/edalle/operations/<operation_id>     # до completed
hs GET /v1/default/files/download/<key> -o edalle-cloud-$(date +%F).zip   # key из result_metadata.download_url
hs GET /v1/default/banks/edalle/stats > edalle-cloud-stats.json
hs GET '/v1/default/banks/edalle/mental-models?detail=metadata' > edalle-cloud-mm.json
```

Экспорт отдельной строкой в прайсе Cloud не значится.

### 4. Проверка архива

```bash
unzip -l edalle-cloud-*.zip
unzip -p edalle-cloud-*.zip manifest.json | jq '.schema_version'   # 1
```

### 5. Импорт (restore)

`HS` и `HS_TOKEN` снова self-hosted:

```bash
printf 'header = "Authorization: Bearer %s"\n' "$HS_TOKEN" |
  curl -sS --fail-with-body --config - -F "file=@edalle-cloud-<дата>.zip" \
    "$HS/v1/default/banks/edalle/transfer/import?mode=restore&target_bank_id=edalle"
# 202 + operation_id → опрос operations до completed
```

Архив меньше `hindsight_edge_max_body` (32m) — с запасом для 23 заметок.

Ментальные модели omp приедут с refresh после каждой consolidation — перевести
на cron:

```bash
for id in $(hs GET '/v1/default/banks/edalle/mental-models?detail=metadata' | jq -r '.items[].id'); do
  hs PATCH "/v1/default/banks/edalle/mental-models/$id" \
    --json '{"trigger": {"mode": "delta", "refresh_after_consolidation": false, "refresh_cron": "0 6 * * *"}}'
done
```

### 6. Проверка

- [ ] Операция импорта `completed`, ошибок нет.
- [ ] `stats`: документы, факты, наблюдения как в `edalle-cloud-stats.json`
      (связи и сущности могут отличаться — пересчитаны).
- [ ] `hs GET '/v1/default/banks/edalle/documents?limit=100' | jq '.items | length'` — 23.
- [ ] Ментальные модели: те же id, непустой `content`.
- [ ] `hs GET /v1/default/banks/edalle/config | jq .retain_mission` — как в Cloud.
- [ ] 5–10 recall на обоих серверах с одинаковыми `tags`: ожидаемые заметки в
      топе (порядок другой — другие эмбеддинг и реранкер).
- [ ] `llm-requests/stats?period=1d&split_by=operation` — LLM-вызовов от импорта нет.

### 7. Переключение omp

- [ ] `~/.omp/agent/.env`: `HINDSIGHT_API_TOKEN` = токен `omp-mac`. Переменная
      одна на все репо — переключаем все 10 сразу.
- [ ] `apiUrl` в 10 файлах:

```bash
cd ~/Projects/edalle
for r in .github backend edalle-foodops edalle-foodops-landing edalle-landing food-scraper front imports recipe-bot telegram; do
  sed -i '' 's#apiUrl: https://api.hindsight.ai#apiUrl: https://hindsight.gistrec.cloud#' "$r/.omp/config.yml"
done
grep -h apiUrl */.omp/config.yml .github/.omp/config.yml | sort | uniq -c
```

- [ ] Глобальный `config.yml` omp — по [hindsight-clients.md](hindsight-clients.md) (раздел omp).
- [ ] Первая сессия: recall на первом ходе возвращает факты; `/memory enqueue` —
      outbox пуст. В логе edge клиент `omp-mac`, ответы 200.

Окно без памяти — от п. 2 до п. 7, минуты; omp копит записи в outbox.

## Откат на Cloud

Банк в Cloud не удалять минимум месяц (хранение ~20k токенов — доли цента).

1. Обратная замена `apiUrl` тем же циклом и Cloud-ключ в `~/.omp/agent/.env`.
2. Если на self-hosted появились новые факты — экспорт без конфига и `merge` в Cloud:

```bash
hs POST '/v1/default/banks/edalle/transfer/export?include_data=true&include_bank_config=false'   # self-hosted
# затем в Cloud: …/v1/default/banks/edalle/transfer/import?mode=merge&document_conflict=skip
```

Импорт в Cloud платный: $5 за 1M токенов content+context (месяц среднего
профиля ≈ 0.5M → ~$2.7).

## Запасной путь: перезалить заметки

Если импорт не проходит — создать банк заново и отправить исходные `.md`
через retain. На Haiku 5.5 это ~$0.11–0.13 (≈20k токенов, с тремя refresh
моделей), но наблюдения и история моделей из Cloud теряются.

## Стоимость в месяц

Профили (22 рабочих дня; в транскрипт omp идёт только текст user/assistant):

| Профиль | Что пишется | retain | reflect | refresh моделей (как у omp / cron) |
|---|---|---|---|---|
| Лёгкий | только ручной retain | 25k токенов | 30 | 60 / 40 |
| Средний | `autoRetain`, ~3 сессии в день | 0.53M | 60 | 400 / 130 |
| Тяжёлый | `autoRetain`, ~8 сессий в день + Claude Code | 3.5M | 200 | 1400 / 200 |

$/мес, LLM без учёта кэша промптов (верхняя граница); сервер уже оплачен:

| Профиль | Haiku 5.5, модели как у omp | Haiku 5.5, модели по cron | Cloud, как у omp | Cloud, cron |
|---|---|---|---|---|
| Лёгкий | 0.69 | 0.57 | 4.92 | 3.92 |
| Средний | 5.77 | 4.13 | 28.48 | 14.98 |
| Тяжёлый | 29.36 | 22.04 | 115.41 | 55.41 |

- Cloud: retain $10/1M (consolidation включена), reflect и refresh модели —
  $0.05 за вызов, recall $0.75/1M выхода. До 80% счёта Cloud — refresh и
  reflect, а не объём текста.
- Self-hosted: основная статья — retain и consolidation; рычаги — `autoRetain`,
  число сессий, cron у моделей. Пол refresh на сервере
  (`hindsight_mm_min_refresh_interval`, 6 ч) уже срезает колонку «как у omp».
- Альтернатива: `openai` + `gpt-6-luna` — то же качество по бенчмарку
  Hindsight, на $1–2/мес дешевле на среднем профиле.
- Подписку Claude через провайдер `claude-code` не используем: условия
  Anthropic запрещают автоматический доступ без API-ключа, лимиты общие с
  интерактивной работой, токен подписки на чужом хосте.
