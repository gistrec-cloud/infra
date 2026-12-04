# Hindsight: подключение клиентов (omp, Claude Code, curl)

Сервер и ключи — [hindsight.md](hindsight.md). Перенос банка из Cloud —
[hindsight-migration.md](hindsight-migration.md).

## Что нужно знать

- API и MCP: `https://hindsight.gistrec.cloud` (MCP — `/mcp/<bank>/`, Streamable
  HTTP). A-запись прямо на germany-02, TLS и токены — edge-под там же.
- У каждого клиента **свой** токен из `vault_hindsight_client_tokens`. Edge
  узнаёт клиента и отправляет в API общий tenant-ключ, клиентам он не выдаётся.
  Права у всех одинаковые (полный доступ ко всем банкам); токен нужен для
  отзыва и для лога, где вместо него пишется имя клиента.
- Заголовок сравнивается целиком: ровно `Authorization: Bearer <токен>`.
- Без токена — 401 на всё, включая `/health` и `/version`. `/metrics`, `/docs`,
  `/redoc`, `/openapi.json` снаружи — 404.
- UI: `https://hindsight-ui.gistrec.cloud` — basic-auth, затем ключ CP.
  Клиентские токены к UI не относятся.
- Один банк на продукт (`edalle`), проект внутри банка — тег `project:<repo>`.
  Отдельный проект без общего контекста — свой банк (ниже).
- Крупные retain из РФ могут резать ТСПУ: признаки и обход — раздел «ТСПУ» в
  [hindsight.md](hindsight.md#тспу).

## Токены

Токен не попадает в аргументы команд (`ps`, история шелла, `claude mcp list`),
в репозитории и в общее окружение шелла: omp читает `HINDSIGHT_API_TOKEN` из
окружения, и чужое значение там подменит его токен. Источник — Keychain,
копия — vault и 1P.

| Клиент (ключ в `vault_hindsight_client_tokens`) | Keychain service | Как клиент получает токен |
|---|---|---|
| `omp-mac` | `hindsight-omp-mac` | `HINDSIGHT_API_TOKEN` в `~/.omp/agent/.env` (chmod 600) |
| `claude-code` | `hindsight-claude-code` | MCP — `headersHelper`; плагин — `apiToken` в `~/.hindsight/coding-agent.json` (chmod 600) |
| `curl` | `hindsight-curl` | `HS_TOKEN` только в текущем шелле, функция `hs` |

```bash
# по разу на токен; -w последним без значения — ввод интерактивно
security add-generic-password -a "$USER" -s hindsight-omp-mac -w
security add-generic-password -a "$USER" -s hindsight-claude-code -w
security add-generic-password -a "$USER" -s hindsight-curl -w
```

Новый клиент или отзыв — правка vault и `--tags hindsight -l germany-02`
(пересоздаётся только edge), см. «Ротация ключей» в [hindsight.md](hindsight.md#ротация-ключей).

## omp

### Что omp делает сам

- URL без суффикса: `https://hindsight.gistrec.cloud` (хвостовой `/` omp срезает).
- На старте процесса — `PUT /v1/default/banks/<bank>` (создать или обновить).
  Если в omp задан `hindsight.retainMission`/`bankMission`, он перезапишет
  миссию банка при каждом запуске — поэтому их не задаём, миссия живёт на
  сервере.
- С `mentalModelAutoSeed: true` (по умолчанию) создаёт недостающие модели:
  `user-preferences` на банк и пару `project-conventions-<repo>`,
  `project-decisions-<repo>` на каждый репо, все с refresh после каждой
  consolidation. На 10 репо — 21 модель; это главный источник расходов.
- Первый ход — recall (`budget: mid`, 1024 токена, теги проекта). Каждые 3 хода и
  на границах сессии — retain (`async`). Сервер недоступен — запись в outbox
  `~/.omp/agent/hindsight-outbox/` (ключ — URL + банк), `/memory enqueue` досылает.
- В транскрипт попадает только текст сообщений user и assistant: вызовы
  инструментов, их результаты и thinking отбрасываются.

### Токен: `~/.omp/agent/.env`

```dotenv
# chmod 600
HINDSIGHT_API_TOKEN=<токен omp-mac>
```

`HINDSIGHT_API_URL`, `HINDSIGHT_BANK_ID`, `HINDSIGHT_SCOPING` сюда не класть:
переменные окружения omp перекрывают `config.yml`, и все репо уедут на один
банк. Переменная токена одна на все репо: при переезде все репо переключаются
одним заходом.

### Глобальный `~/.omp/agent/config.yml`

Память здесь не включаем — иначе она включится во всех репо.

```yaml
hindsight:
  retainMode: full-session    # один документ на сессию; сервер переизвлекает только изменённые чанки
  retainEveryNTurns: 3
  recallBudget: mid
  recallMaxTokens: 1024
  mentalModelsEnabled: true   # читать модели в контекст
  mentalModelAutoSeed: false  # модели создаём сами, с cron (ниже)
```

`last-turn` дороже: окно 3 хода + 2 хода перекрытия извлекается заново (~1.7×).
Главный рычаг расходов — `autoRetain`: для «лёгкого» режима `autoRetain: false`
и сохранение вручную (`/memory`, инструмент retain).

### Репо продукта: `<repo>/.omp/config.yml`

```yaml
memory:
  backend: hindsight
hindsight:
  apiUrl: https://hindsight.gistrec.cloud
  bankId: edalle
  scoping: per-project-tagged   # retain с тегом project:<repo>; recall: свой проект + нетегированное
  globalScope: true             # агент может сохранить факт для всего продукта (без тега)
```

Тег — `project:` + имя каталога основного checkout в нижнем регистре; linked
worktree получает имя основного. Факты других репо банка в recall не
попадают, но участвуют в консолидации банка.

Другой продукт — тот же шаблон со своим `bankId`. Отдельный проект без общего
контекста — свой банк без тегов:

```yaml
hindsight:
  apiUrl: https://hindsight.gistrec.cloud
  bankId: vision-bench
  scoping: global
```

`scoping: per-project` с `bankId: edalle` даёт банк `edalle-<repo>` на каждый
репо — для продукта из нескольких репо хуже: общие факты дублируются.

### Ментальные модели с расписанием

Сервер уже ограничивает пересборку одной модели раз в 6 часов
(`hindsight_mm_min_refresh_interval`). Чтобы модели обновлялись раз в сутки,
их создают заранее с cron — omp находит модель по `id` и не пересоздаёт:

```bash
r=edalle-foodops
for kind in conventions decisions; do
  hs POST /v1/default/banks/edalle/mental-models --json "$(jq -n --arg k "$kind" --arg r "$r" '{
    id: ("project-" + $k + "-" + $r),
    name: (if $k == "conventions" then "Project conventions" else "Project decisions" end),
    source_query: (if $k == "conventions"
      then "What coding conventions, tooling and workflow rules does this project follow?"
      else "What significant technical decisions were made in this project and why?" end),
    tags: ["project:" + $r],
    max_tokens: 4096,
    trigger: {mode: "delta", refresh_after_consolidation: false, refresh_cron: "0 6 * * *"}
  }')"
done
```

Уже созданные — `PATCH /v1/default/banks/edalle/mental-models/<id>` с тем же
`trigger`. Тик без новых фактов сервер пропускает. Ещё дешевле — модели только
для 2–3 основных репо или `mentalModelsEnabled: false` (recall работает и так).

## Claude Code

Оба способа пишут в тот же банк, что omp.

### MCP напрямую (без хуков и авто-retain)

**headersHelper** — токен не лежит ни в одном файле. Скрипты, которые достают
секреты для агентов, живут в `~/Projects/agent-guard/agent-access/` (не в
`~/.claude`, `~/.omp`, `~/.local/bin`):

```sh
#!/bin/sh
# ~/Projects/agent-guard/agent-access/hindsight-mcp-headers  (chmod 700)
set -eu
token=$(security find-generic-password -a "$USER" -s hindsight-claude-code -w)
printf '{"Authorization":"Bearer %s"}\n' "$token"
```

```bash
claude mcp add-json --scope user hindsight-edalle \
  '{"type":"http","url":"https://hindsight.gistrec.cloud/mcp/edalle/","headersHelper":"/Users/gistrec/Projects/agent-guard/agent-access/hindsight-mcp-headers"}'
```

Путь абсолютный.

**Подстановка переменной** — запасной вариант. Одинарные кавычки обязательны,
иначе шелл раскроет токен в команду и в `~/.claude.json`; имя переменной своё,
не `HINDSIGHT_API_TOKEN`:

```bash
claude mcp add-json --scope user hindsight-edalle \
  '{"type":"http","url":"https://hindsight.gistrec.cloud/mcp/edalle/","headers":{"Authorization":"Bearer ${HINDSIGHT_CLAUDE_TOKEN}"}}'
```

Минус: переменная должна быть в окружении процесса `claude`.

Не делать: `claude mcp add … --header "Authorization: Bearer $TOKEN"` — токен в
`ps`, истории и открытым текстом в `~/.claude.json`.

MCP-инструменты теги сами не ставят. Чтобы записи совпадали с omp — правило в
`CLAUDE.md` репо:

```markdown
## Память (Hindsight, MCP hindsight-edalle)
- retain: tags: ["project:edalle-foodops"]; без тега — только факты для всего продукта.
- recall/reflect: tags: ["project:edalle-foodops"], tags_match: "any".
```

### Плагин `@vectorize-io/hindsight-coding-agents` (хуки, авто-retain)

```bash
npx @vectorize-io/hindsight-coding-agents install claude-code \
  --server self-hosted --api-url https://hindsight.gistrec.cloud
```

`~/.hindsight/coding-agent.json` (chmod 600; токен вписать редактором из
Keychain, не командой):

```jsonc
{
  "serverMode": "self-hosted",
  "apiUrl": "https://hindsight.gistrec.cloud",
  "apiToken": "<токен claude-code>",

  // память только в репо продукта, банк и теги — как у omp
  "optInOnly": true,
  "optInPaths": ["~/Projects/edalle"],
  "mapPathToBank": { "/Users/gistrec/Projects/edalle": "edalle" },
  "retainTags": ["project:{gitProject}"],
  "recallTags": ["project:{gitProject}"],
  "recallTagsMatch": "any",

  // расходы
  "autoInject": "recall",     // без LLM на первом промпте (по умолчанию reflect)
  "autoSeed": false,          // не заливать git-историю
  "gitIngest": "none",
  "codebaseSurvey": false,    // иначе на холодном репо запускается claude -p до $2
  "pages": {
    "Component map": false,
    "Core concepts": false,
    "Conventions and patterns": false,
    "Key decisions and rationale": false,
    "Initiatives and enhancements": false
  },
  "manageBankConfig": false
}
```

- `HINDSIGHT_API_TOKEN` для плагина не использовать — это имя читает omp.
- `{gitProject}` регистр не меняет, omp приводит к нижнему: у репо в
  `~/Projects/edalle` имена в нижнем регистре, теги совпадают.
- Плагин добавляет свои теги `source:*`, `harness:claude-code` — recall omp с
  `tags_match: any` их документы видит.
- `manageBankConfig: false` обязателен на общем банке: иначе плагин добавит в
  банк свои retain-стратегии и метки, и извлечение фактов из сессий omp
  тоже изменится (Hindsight issue #7020). Если retain плагина начнёт падать —
  `~/.hindsight/coding-agents/plugin.log`; тогда отдельный банк для Claude Code.
- Каждый Stop пишет сессию в банк — тот же класс расходов, что `autoRetain`.

Эпизодически — хватит MCP; плагин добавляет ещё один источник LLM-трат.

## curl

```bash
export HS=https://hindsight.gistrec.cloud
HS_TOKEN="$(security find-generic-password -a "$USER" -s hindsight-curl -w)"

# hs METHOD PATH [аргументы curl]; токен уходит через --config из stdin, не в argv
hs() {
  local m=$1 p=$2; shift 2
  printf 'header = "Authorization: Bearer %s"\n' "$HS_TOKEN" |
    curl -sS --fail-with-body -X "$m" --config - "$HS$p" "$@"
}
```

```bash
hs GET /health; hs GET /v1/version

# банк продукта (PUT = создать или обновить переданные поля)
hs PUT /v1/default/banks/edalle --json '{"retain_mission": "Факты о продукте Edalle: архитектура, решения, договорённости, грабли."}'
# отдельный банк проекта
hs PUT /v1/default/banks/vision-bench --json '{}'

# retain с тегом проекта; без tags — общий факт продукта
hs POST /v1/default/banks/edalle/memories --json '{
  "items": [{"content": "…", "document_id": "note-…", "tags": ["project:food-scraper"]}]
}'
hs POST /v1/default/banks/edalle/memories --json '{"async": true, "items": [{"content": "…"}]}'

# recall: свой проект + общие факты (строго свой — "any_strict")
hs POST /v1/default/banks/edalle/memories/recall --json '{
  "query": "как устроен деплой foodops", "budget": "mid", "max_tokens": 1024,
  "tags": ["project:edalle-foodops"], "tags_match": "any"
}'

# reflect — самый дорогой вызов (LLM)
hs POST /v1/default/banks/edalle/reflect --json '{"query": "…", "budget": "low", "tags": ["project:edalle-foodops"]}'

# операции, расход LLM, состояние
hs GET '/v1/default/banks/edalle/operations?limit=20'
hs GET '/v1/default/banks/edalle/llm-requests/stats?period=30d&split_by=operation'
hs GET /v1/default/banks/edalle/stats
hs GET '/v1/default/banks/edalle/mental-models?detail=metadata'
```
