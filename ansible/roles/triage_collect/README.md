# triage_collect

Данные с хоста для incident-triage (контейнер на finland-01): хвосты логов
pm2, журнал ядра и состояние systemd-юнитов по одному аларму netdata. Без них
модель отвечает `insufficient_data` на всё, что касается процессов и памяти.

## Как устроено

- Пользователь `triage-ro`: системный, без sudo, пароль заблокирован, из групп
  только `systemd-journal`.
- Ключ лежит в `/etc/ssh/triage_keys` (root, вне home), с опциями
  `restrict,from=…,command=/usr/local/libexec/triage-collect`. Блок `Match User`
  в конце `sshd_config` дублирует команду через `ForceCommand` и запрещает
  TTY, форварды и `~/.ssh/rc`.
- Запрос: `SSH_ORIGINAL_COMMAND` = `<аларм> <чарт>`. Он только выбирает записи
  из `/etc/triage-collect.json`. В командную строку попадают лишь имена, уже
  записанные в этом allowlist.

## Почему read-only

Ограничения ключа задают только вход. Read-only обеспечивает сам набор чтений:

| Что | Чем | Почему не меняет состояние |
|---|---|---|
| логи pm2 | чтение файлов `<app>-{out,error}[-N].log` | CLI pm2 не вызывается: `pm2 status` запустил бы демон |
| ядро (OOM) | `journalctl -k` | группа `systemd-journal`, только чтение |
| юнит (`units`) | `systemctl show`, `journalctl -u` | `show` только читает свойства |
| юнит (`units_state`) | только `systemctl show` | журнал не читается: так для приложений заказчика, у них в access-логе IP клиентов |
| pm2 из `triage_collect_pm2_logs_never` | pid-файлы pm2 и `/proc/<pid>/stat`: жив ли процесс, аптайм | содержимое логов не читается вовсе |

Логи `glucose-*` (по умолчанию в `triage_collect_pm2_logs_never`) содержат
показания глюкозы, это медицинские данные. redact их не узнаёт, поэтому с хоста
они не уходят: по таким алармам модель получает только состояние процесса и
графики netdata.

Файл открывается с `O_NOFOLLOW` и `O_NONBLOCK`, читается только обычный файл.
Каждая команда идёт с таймаутом 5 с, на источник приходится не больше 16 КБ, на
ответ не больше 48 КБ.

## Переменные

- `triage_collect_managed: true` в host_vars: включает роль на хосте.
- `triage_collect_ssh_key`: публичный ключ, хранится в инвентаре (`all: vars:`).
- `triage_collect_alarms`: алармы, по чарту которых не понять процесс:
  `{glucose_data_stale: {pm2: [glucose-libre], units: []}}`. Для чужих
  приложений вместо `units` ставь `units_state`: тогда журнал не уходит с хоста.
- `triage_collect_pm2_apps`: по умолчанию процессы реестра на хосте плюс то, за
  чем следит netdata.

## Проверка после раскатки

С finland-01 из контейнера:

```
docker exec incident-triage python -m triage hostlog russia-03 oom_kill_notify mem.oom_kill
```
