#!/usr/bin/env python3
"""Telegram-уведомление netdata, которое живёт одним сообщением на эпизод.

Стоковый send_telegram шлёт новое сообщение на каждый переход, и по
«🔴 ... is critical» не видно, кончилось ли: «recovered» теряется в ленте, а
алерт, родившийся в CRITICAL, его порой не получает вовсе. Здесь CRITICAL (или
WARNING для роли без |critical) открывает эпизод новым сообщением со временем
начала, а следующие переходы редактируют его: CLEAR дописывает, когда решено и
сколько длилось. Переход в CRITICAL из уже открытого не-CRITICAL эпизода — новое
сообщение ответом на старое: редактирование не звонит, а CRITICAL должен.

Вызывается из custom_sender (health_alarm_notify.conf) с переменными
alarm-notify.sh в окружении; аргументы — chat id после фильтра |critical.
Эпизод — файл в $NETDATA_CACHE_DIR/alarm-telegram на пару (chat, host, alarm_id).

Чаты проектов. Если аларм относится к проекту из файла маршрутов
(alarmroutes.ROUTES, роль выводит его из alert_chats реестра) и это аларм
простоя (alarmroutes.is_simple), то же событие уходит и в чаты проекта: только
CRITICAL и его закрытие, своим текстом — без ноды, чарта и ссылки на netdata
(она за авторизацией). Эпизод у каждого чата свой. Сбой чата проекта не влияет
на код возврата: он — про чаты владельца из argv.

Уборка (--sweep, alarm-telegram-sweep.timer). CLEAR может не прийти вовсе:
netdata 2.12 при смене метки хоста (_is_parent — отвалились или вернулись все
дети) пересоздаёт алармы, эпизод кончается переходом UNINITIALIZED → CLEAR, а
его alarm-notify.sh не шлёт (17.11.2026: «недоступен» провисело до ручной
правки). Поэтому раз в 2 минуты открытые эпизоды сверяются с API netdata:
аларм уже CLEAR — сообщение закрывается так же, как закрыл бы его CLEAR.

Заглушка (scripts/mute-alerts.sh, файл alarmroutes.MUTE). Пока срок не вышел,
health_alarm_notify.conf выключает отправку, и сюда уведомления не доходят;
netdata при этом считает их отправленными и сама не повторит. Поэтому та же
уборка после срока открывает эпизоды по всему, что горит без сообщения, и
только потом снимает файл.

Разбор (TRIAGE_HOOK_URL + TRIAGE_HOOK_TOKEN, только у парента). WARNING/CRITICAL,
который открыл бы новый эпизод владельца, сначала придерживается: ни владельцу,
ни в чаты проектов ничего не уходит, в $STATE_DIR/.held/<host>_<alarm_id>
ложится снимок окружения и чаты из argv, в incident-triage — POST /netdata/hold
со сроком: CRITICAL ждёт до 3 минут, WARNING до 15. Пока придержан, эскалация
до CRITICAL сокращает срок до now+3 мин и повторяет POST, снижение до WARNING
только обновляет снимок, CLEAR/REMOVED удаляет запись — всплеск проглочен,
в разбор уходит POST /netdata/clear с началом эпизода (для дайджеста).
События уже открытого эпизода идут обычным путём.

Отпускает --release (alarm-telegram-release.timer, раз в 30 с): аларм в API
netdata уже CLEAR — не слать (работает и без разбора); GET /netdata/decision
говорит suppress — не слать, send — отправить сразу; wait, 404 (разбор
перезапускался — POST hold повторяется) или сбой — отправить, когда срок
вышел. Отправка — ровно то, что сделал бы main() на это событие, со временем
начала из исходного when, затем обычный POST /netdata с message_id и чатом:
вердикт придёт ответом на алерт. Сбой Telegram оставляет запись до следующего
прогона. Не отправленное запись помнит («suppressed»), пока не придёт CLEAR
или аларм не будет CLEAR в API дольше SWEEP_GRACE: иначе опоздавший CLEAR
прислал бы «решено» без начала, а повтор того же статуса — алерт. CRITICAL
после подавленного WARNING разбирается заново. Пока действует заглушка,
придержанное не отправляется, а досылка после неё его пропускает.

Запросы к разбору — на 3 с без повторов; сбой — строка в журнале, Telegram и
код возврата он не трогает. Досылка после заглушки и уборка его не шлют: это не
новые события. Без хука события не придерживаются, всё как раньше."""
import fcntl
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

# Общий модуль маршрутов роль ставит в /usr/local/lib/netdata-alarms; без него
# (ребёнок, старый деплой) скрипт работает как раньше, только для чатов владельца.
sys.path[:0] = [os.environ.get("ALARM_LIB_DIR", "/usr/local/lib/netdata-alarms"),
                os.path.dirname(os.path.abspath(__file__))]
try:
    import alarmroutes
except ImportError:  # pragma: no cover — нет модуля, нет и маршрутов
    alarmroutes = None

STATE_DIR = os.path.join(os.environ.get("NETDATA_CACHE_DIR", "/var/cache/netdata"), "alarm-telegram")
TZ = ZoneInfo("Europe/Moscow")
HEAD = {"CRITICAL": "🔴 Критично", "WARNING": "⚠️ Внимание", "CLEAR": "✅ Решено", "REMOVED": "⚪️ Алерт удалён"}
# 0/1-флаги: «было 1 status» ничего не говорит.
QUIET_UNITS = {"status", "boolean"}
NETDATA_API = os.environ.get("NETDATA_API", "http://127.0.0.1:19999")
NOTIFY_CONF = "/etc/netdata/health_alarm_notify.conf"
TRIAGE_FIELDS = ("host", "alarm_id", "name", "chart", "status", "summary", "info", "value_string", "when")
# Уборка ждёт дольше штатного пути (delay down + очередь alarm-notify + наши
# повторы), иначе опоздавший CLEAR не найдёт эпизода и пришлёт второе «решено».
SWEEP_GRACE = 180
# Сколько разбор может держать новый алерт (с), по статусу.
HOLD = {"CRITICAL": 180, "WARNING": 900}
# Окружение alarm-notify.sh, которым пользуются notify(), тексты и маршруты, — снимок придержанного.
ALARM_VARS = ("host", "status", "alarm_id", "when", "name", "chart", "summary", "info", "src", "units",
              "value_string", "old_value_string", "non_clear_duration", "goto_url")

env = os.environ.get
_lock_depth = 0


@contextmanager
def locked():
    """flock на STATE_DIR/.lock; вложенный вызов того же процесса его не берёт заново."""
    global _lock_depth
    if _lock_depth:
        _lock_depth += 1
        try:
            yield
        finally:
            _lock_depth -= 1
        return
    with open(os.path.join(STATE_DIR, ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _lock_depth = 1
        try:
            yield
        finally:
            _lock_depth = 0


def episode_path(chat, host, alarm_id):
    return os.path.join(STATE_DIR, f"{chat}_{host}_{alarm_id}".replace("/", "_"))


def api(method, **params):
    url = f"{env('TELEGRAM_API_URL') or 'https://api.telegram.org'}/bot{env('TELEGRAM_BOT_TOKEN')}/{method}"
    data = urllib.parse.urlencode(params).encode()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, data, timeout=20) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            # Тот же текст повторно (алерт перевзвёлся рестартом) — уже показан.
            if e.code == 400 and b"message is not modified" in e.read():
                return None
            # Прочие 4xx (сообщение удалено) повтором не лечатся.
            if e.code != 429 and e.code < 500:
                raise
        except OSError:
            pass
        time.sleep(5 * (attempt + 1))
    raise OSError(f"telegram {method}: no response")


def stamp(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def human(seconds):
    m = max(1, round(seconds / 60))
    if m < 60:
        return f"{m} мин"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h} ч {m} мин" if m else f"{h} ч"
    d, h = divmod(h, 24)
    return f"{d} д {h} ч" if h else f"{d} д"


def hhmm(ts, ref):
    """Время, с датой — только если день не тот, что у ref."""
    d, r = datetime.fromtimestamp(ts, TZ), datetime.fromtimestamp(ref, TZ)
    return d.strftime("%H:%M" if d.date() == r.date() else "%d.%m %H:%M")


def shown_value(v):
    if not v or env("units", "") in QUIET_UNITS or v.rsplit(" ", 1)[-1] in QUIET_UNITS:
        return ""
    return v


def render_owner(ep, status, now):
    """Сверху что случилось (summary + info), снизу строка «нода, время» и
    ссылка, технические имена — в свёрнутой цитате."""
    e = html.escape
    closed = status in ("CLEAR", "REMOVED")
    summary = (env("summary") or env("name", "")).replace("_", " ")
    value = shown_value(ep["value"] if closed else env("value_string", ""))
    if value:
        summary += f" (было {value})" if closed else f" = {value}"
    lines = [f"{HEAD.get(status, '⚪️ ' + status)}: <b>{e(summary)}</b>"]
    if env("info"):
        lines.append(e(env("info")))

    start = ep["start"]
    if closed:
        span = f"{hhmm(start, now)} → {hhmm(now, start)} МСК ({human(now - start)})"
    else:
        span = f"с {hhmm(start, now)} МСК"
        if status == "WARNING" and ep["peak"] == "CRITICAL":
            span += f", снизилось до warning в {hhmm(now, start)}"
        span += ", ⏳ не решено"
    lines += ["", ", ".join(p for p in (e(env("host", "")), span) if p)]
    if env("goto_url"):
        lines.append(f'<a href="{e(env("goto_url"), quote=True)}">netdata ↗</a>')

    details = [e(x) for x in (env("name", ""), env("chart", "")) if x]
    if details:
        lines.append(f"<blockquote expandable>{chr(10).join(details)}</blockquote>")
    return "\n".join(lines)


def project_view(route):
    """Текст для чата проекта: что лежит и почему, без ноды, чарта и ссылки."""
    def view(ep, status, now):
        e = html.escape
        why = alarmroutes.cause(route, env("name", ""), env("chart", ""), env("summary", ""), env("info", ""))
        name = e(route["name"])
        if status == "CRITICAL":
            return "\n".join([f"🔴 <b>{name}</b> недоступен — {e(why)}", "",
                              f"🕒 Началось: {stamp(ep['start'])} МСК"])
        head = f"✅ <b>{name}</b> снова работает" if status == "CLEAR" else f"⚪️ <b>{name}</b>: проверка снята"
        end = "✅ Восстановлено" if status == "CLEAR" else "⚪️ Проверка снята"
        return "\n".join([head, f"Было: {e(why)}", "",
                          f"🕒 Началось: {stamp(ep['start'])} МСК",
                          f"{end}: {stamp(now)} МСК",
                          f"⏱ Длилось: {human(now - ep['start'])}"])
    return view


def notify(chat, status, now, view=render_owner, quiet_clear=True):
    """quiet_clear: CLEAR без открытого эпизода всё равно сообщить (тихо).
    Чату проекта такое не шлём — «восстановлено» без начала его только путает.
    Возвращает message_id, если ушло новое сообщение о WARNING/CRITICAL, иначе None."""
    path = episode_path(chat, env("host", ""), env("alarm_id", ""))
    # Переходы одного алерта могут прийти почти разом — по одному.
    with locked():
        try:
            with open(path) as f:
                ep = json.load(f)
        except (OSError, ValueError):
            ep = None

        chat_id, _, thread = chat.partition(":")
        base = {"chat_id": chat_id, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if thread:
            base["message_thread_id"] = thread

        if status in ("CRITICAL", "WARNING"):
            raise_new = ep is None or (status == "CRITICAL" and ep["peak"] != "CRITICAL")
            if raise_new:
                reply_to = ep and ep["message_id"]
                ep = {"start": ep["start"] if ep else int(env("when") or now), "peak": status}
            ep["value"] = env("value_string", "")
            ep["goto_url"] = env("goto_url", "")  # уборке ссылку взять больше неоткуда
            if status == "CRITICAL":
                ep["peak"] = "CRITICAL"
            text = view(ep, status, now)
            if not raise_new:
                try:
                    api("editMessageText", message_id=ep["message_id"], text=text, **base)
                except urllib.error.HTTPError:
                    raise_new, reply_to = True, None  # сообщение удалили — шлём заново
            if raise_new:
                extra = {}
                if reply_to:
                    extra["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
                ep["message_id"] = api("sendMessage", text=text, **base, **extra)["message_id"]
            with open(path + ".tmp", "w") as f:
                json.dump(ep, f)
            os.replace(path + ".tmp", path)
            return ep["message_id"] if raise_new else None

        # CLEAR / REMOVED закрывают эпизод. Без записи (уведомление о начале
        # не ушло или state потерян) — отдельное тихое сообщение, как раньше.
        if ep is None:
            if not quiet_clear:
                return
            ep = {"start": now - int(env("non_clear_duration") or 0), "value": env("old_value_string", "")}
        text = view(ep, status, now)
        try:
            if "message_id" not in ep:
                raise LookupError
            api("editMessageText", message_id=ep["message_id"], text=text, **base)
        except (LookupError, urllib.error.HTTPError):
            api("sendMessage", text=text, disable_notification="true", **base)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def hooked():
    """Разбор включён: URL и токен (только парент)."""
    return bool(env("TRIAGE_HOOK_URL") and env("TRIAGE_HOOK_TOKEN"))


def triage_call(suffix="", body=None, query=None):
    """Запрос к incident-triage: POST с JSON-телом или GET. 3 с, без повторов; тело ответа."""
    url = env("TRIAGE_HOOK_URL", "").rstrip("/") + suffix
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = {"Authorization": f"Bearer {env('TRIAGE_HOOK_TOKEN')}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data, method="GET" if data is None else "POST", headers=headers)
    with urllib.request.urlopen(req, timeout=3) as r:
        return r.read()


def triage(chat, message_id):
    """POST аларма в incident-triage. Без URL или токена выключено (дети, старый деплой)."""
    if not hooked():
        return
    body = {k: env(k, "") for k in TRIAGE_FIELDS}
    body.update(message_id=message_id, chat=chat)
    try:
        triage_call(body=body)
    except Exception as e:  # noqa: BLE001 — разбор необязателен, алерт уже ушёл
        print(f"alarm-telegram: triage: {e}", file=sys.stderr)


def held_path(host, alarm_id):
    # В .held: уборка пропускает всё с точкой, её разбор ключей запись не видит.
    return os.path.join(STATE_DIR, ".held", f"{host}_{alarm_id}".replace("/", "_"))


def read_held(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_held(path, rec):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(rec, f)
    os.replace(path + ".tmp", path)


def post_hold(rec):
    """POST /netdata/hold: разбор узнаёт об алерте и сроке. Сбой — срок отпустит и без него."""
    body = {k: rec["env"].get(k, "") for k in TRIAGE_FIELDS}
    body.update(when=str(rec["start"]), deadline=rec["deadline"])
    try:
        triage_call("/hold", body)
    except Exception as e:  # noqa: BLE001
        print(f"alarm-telegram: hold: {e}", file=sys.stderr)


def post_clear(rec):
    """POST /netdata/clear: придержанный эпизод погас и не отправлен. Разбор
    пишет его в дайджест, даже если сам CLEAR не застал (спайк короче его опроса,
    API netdata недоступен). when — начало эпизода, как в POST hold."""
    body = {k: rec["env"].get(k, "") for k in TRIAGE_FIELDS}
    body.update(when=str(rec["start"]), status="CLEAR")
    try:
        triage_call("/clear", body)
    except Exception as e:  # noqa: BLE001 — дайджест best effort, Telegram он не трогает
        print(f"alarm-telegram: clear: {e}", file=sys.stderr)


def hold(owner, status, wall):
    """Придержать событие до решения разбора. True — Telegram сейчас не трогать."""
    host, alarm_id = env("host", ""), env("alarm_id", "")
    path, name = held_path(host, alarm_id), f"{env('name', '')} on {host}"
    post = False
    with locked():
        rec = read_held(path)
        closed = status not in HOLD
        if rec and rec.get("cleared") and not closed:
            os.remove(path)  # подавлен, потому что погас; снова горит — это новый эпизод
            rec = None
        if rec and rec.get("suppressed"):
            if closed:
                os.remove(path)
                print(f"alarm-telegram: hold: {name}: {status} after suppressed, not sent", file=sys.stderr)
                return True
            if status != "CRITICAL" or rec["suppressed"] == "CRITICAL":
                print(f"alarm-telegram: hold: {name}: {status} suppressed by triage", file=sys.stderr)
                return True
            os.remove(path)  # эскалация после подавленного WARNING — разбор заново
            rec = None
        if rec is None:
            if closed or not hooked() or any(os.path.exists(episode_path(c, host, alarm_id)) for c in owner):
                return False
            rec = {"start": int(env("when") or wall), "held_since": wall, "deadline": wall + HOLD[status]}
            post = True
        elif closed:
            os.remove(path)
            print(f"alarm-telegram: hold: {name}: {status} during hold, not sent", file=sys.stderr)
            post_clear(rec)
            return True
        elif status == "CRITICAL" and rec["env"]["status"] != "CRITICAL":
            rec["deadline"] = min(rec["deadline"], wall + HOLD["CRITICAL"])
            post = True
        rec.update(env={k: env(k, "") for k in ALARM_VARS}, owner=owner)
        write_held(path, rec)
    if post:
        post_hold(rec)
    return True


def verdict(rec):
    """Решение разбора: wait/send/suppress, "unknown" — разбор не знает этого
    эпизода в этом статусе (не дошёл POST hold, разбор перезапускался), None — сбой.
    when и status в запросе: решение по прошлому эпизоду или по WARNING до
    эскалации к придержанному CRITICAL не относится."""
    ev = rec["env"]
    host, alarm_id = ev["host"], ev["alarm_id"]
    query = {"host": host, "alarm_id": alarm_id, "when": str(rec["start"]), "status": ev["status"]}
    try:
        return json.loads(triage_call("/decision", query=query))["decision"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "unknown"
        err = e
    except Exception as e:  # noqa: BLE001 — разбор недоступен: отпустит срок
        err = e
    print(f"alarm-telegram: release: decision {host} {alarm_id}: {err}", file=sys.stderr)
    return None


def suppress(path, rec, why, now, cleared=False):
    """Не слать придержанное, но помнить: его CLEAR и повторы тоже молчат.
    cleared — подавлен, потому что аларм погас: новый подъём уже не повтор, а новый эпизод."""
    with locked():
        if read_held(path) != rec:  # пришло новое событие — решит следующий прогон
            return
        write_held(path, {"suppressed": rec["env"]["status"], "cleared": cleared, "since": now, "env": rec["env"]})
    print(f"alarm-telegram: release: {rec['env']['name']} on {rec['env']['host']}: {why}, not sent", file=sys.stderr)


def release_one(path, rec, now):
    """Отправить придержанное как main(). False — Telegram недоступен, запись остаётся."""
    with locked():
        if read_held(path) != rec:
            return True
        os.environ.update(rec["env"], when=str(rec["start"]))
        failed, raised_in = deliver(rec["owner"], rec["env"]["status"], now)
        if rec["owner"] and failed == len(rec["owner"]):
            return False
        os.remove(path)
    print(f"alarm-telegram: release: sent {rec['env']['name']} on {rec['env']['host']}", file=sys.stderr)
    if raised_in:
        triage(*raised_in)
    return True


def release(now=None):
    """Отпустить или снять придержанные события. Возвращает число неотправленных из-за сбоя."""
    now = now or int(time.time())
    held_dir = os.path.join(STATE_DIR, ".held")
    try:
        keys = sorted(k for k in os.listdir(held_dir) if not k.endswith(".tmp"))
    except FileNotFoundError:
        return 0
    m = alarmroutes.mute() if alarmroutes else None
    muted = bool(m) and now < m[0]
    by_host = {}
    for key in keys:
        path = os.path.join(held_dir, key)
        rec = read_held(path)
        if not rec:
            continue
        host, alarm_id = rec["env"]["host"], rec["env"]["alarm_id"]
        if host not in by_host:
            try:
                by_host[host] = host_alarms(host)
            except (OSError, ValueError, KeyError) as e:
                print(f"alarm-telegram: release: {host}: {e}", file=sys.stderr)
                by_host[host] = None
        alarms = by_host[host]
        a = alarms.get(alarm_id) if alarms is not None else None
        clear = bool(a) and a.get("status") == "CLEAR"
        if rec.get("suppressed"):
            # CLEAR от alarm-notify не пришёл (как у уборки) — забыть, когда опоздать ему уже некуда.
            late = clear and now - max(int(a.get("last_status_change") or 0),
                                       int(a.get("delay_up_to_timestamp") or 0)) >= SWEEP_GRACE
            # Погасший и снова горящий — новый эпизод: запись не должна его глушить
            # (во время заглушки его подъём hold() не увидит, досылка — увидит).
            again = bool(rec.get("cleared")) and bool(a) and a.get("status") in HOLD
            if alarms is not None and (a is None or late or again):
                with locked():
                    if read_held(path) == rec:
                        os.remove(path)
            continue
        if clear:
            suppress(path, rec, "CLEAR in netdata", now, cleared=True)
            post_clear(rec)
            continue
        decision = verdict(rec) if hooked() else None
        if decision == "suppress":
            suppress(path, rec, "suppressed by triage", now)
            continue
        if decision == "unknown":
            post_hold(rec)
        if muted or (decision != "send" and now < rec["deadline"]):
            continue
        if not release_one(path, rec, now):
            print(f"alarm-telegram: release: {key}: telegram down", file=sys.stderr)
            return 1
    return 0


def project_chats(owner):
    """(маршрут, чаты) проекта, если аларм — простой этого проекта, иначе (None, [])."""
    if alarmroutes is None:
        return None, []
    route = alarmroutes.route_for(alarmroutes.load(os.environ.get("ALARM_ROUTES", alarmroutes.ROUTES))["routes"],
                                  env("name", ""), env("chart", ""), env("src", ""))
    if not route or not alarmroutes.is_simple(route, env("name", "")):
        return None, []
    # Чат и так в argv (владелец вписал свой чат проекту) — второй раз не шлём.
    return route, [c for c in route.get("chats", []) if c not in owner]


def host_alarms(host):
    """{alarm_id: аларм} хоста, включая CLEAR. У парента — и по хостам детей."""
    url = f"{NETDATA_API}/host/{urllib.parse.quote(host)}/api/v1/alarms?all"
    with urllib.request.urlopen(url, timeout=15) as r:
        return {str(a["id"]): a for a in json.load(r)["alarms"].values()}


def conf_env():
    """Токен из конфига уведомлений: у таймера, в отличие от alarm-notify, окружения нет."""
    if env("TELEGRAM_BOT_TOKEN"):
        return
    with open(env("NOTIFY_CONF", NOTIFY_CONF)) as f:
        conf = f.read()
    for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_API_URL", "TRIAGE_HOOK_URL", "TRIAGE_HOOK_TOKEN"):
        m = re.search(rf'^{var}="([^"]+)"', conf, re.M)
        if m:
            os.environ[var] = m.group(1)


def alarm_env(host, a, status, alarm_id, when, goto_url=None):
    """Окружение alarm-notify.sh по аларму из API: им пользуются notify() и тексты."""
    os.environ.update(host=host, status=status, alarm_id=alarm_id, when=str(when), name=a.get("name") or "",
                      chart=a.get("chart") or "", summary=a.get("summary") or "", info=a.get("info") or "",
                      src=a.get("source") or "", units=a.get("units") or "",
                      value_string=a.get("value_string") or "", goto_url=goto_url or "")


def recipients(conf, roles):
    """{чат: только_critical} для ролей аларма — как их разобрал бы alarm-notify.sh."""
    out = {}
    for role in roles.split() or [""]:
        m = re.search(rf'^role_recipients_custom\[{re.escape(role)}\]="([^"]*)"', conf, re.M) \
            or re.search(r'^DEFAULT_RECIPIENT_CUSTOM="([^"]*)"', conf, re.M)
        for item in m.group(1).split() if m else []:
            chat, _, mod = item.partition("|")
            if chat not in ("disabled", "silent"):
                out[chat] = out.get(chat, True) and mod == "critical"
    return out


def raised(chat, host, alarm_id, status):
    """Эпизод уже открыт и не ниже status — досылать нечего."""
    try:
        with open(episode_path(chat, host, alarm_id)) as f:
            ep = json.load(f)
    except (OSError, ValueError):
        return False
    return status != "CRITICAL" or ep.get("peak") == "CRITICAL"


def catch_up(now):
    """Открыть эпизоды по алармам, горящим без сообщения. Возвращает (дослано, все_хосты_ответили):
    первое False — Telegram недоступен, второе — чьи-то алармы прочитать не удалось."""
    with open(env("NOTIFY_CONF", NOTIFY_CONF)) as f:
        conf = f.read()
    routes = alarmroutes.load(os.environ.get("ALARM_ROUTES", alarmroutes.ROUTES))["routes"]
    with urllib.request.urlopen(f"{NETDATA_API}/api/v1/info", timeout=15) as r:
        hosts = json.load(r)["mirrored_hosts"]
    os.makedirs(STATE_DIR, exist_ok=True)
    all_hosts = True
    for host in hosts:
        try:
            alarms = host_alarms(host)
        except (OSError, ValueError, KeyError) as e:
            print(f"alarm-telegram: mute: {host}: {e}", file=sys.stderr)
            all_hosts = False
            continue
        for alarm_id, a in sorted(alarms.items()):
            status = a.get("status")
            if status not in ("CRITICAL", "WARNING") or a.get("silenced") or a.get("recipient") == "silent":
                continue
            # Придержанное отпустит (или подавит) --release, решение за разбором.
            # Кроме того, чего hold() не видел, потому что во время заглушки
            # alarm-notify молчал: CRITICAL поверх придержанного или подавленного
            # WARNING и новый подъём после подавленного «погас». Без досылки они
            # молчали бы до CLEAR или ушли бы устаревшим WARNING.
            hpath = held_path(host, alarm_id)
            rec = read_held(hpath)
            if rec is not None:
                snap = rec.get("suppressed") or rec["env"]["status"]
                if not (rec.get("cleared") or (status == "CRITICAL" and snap != "CRITICAL")):
                    continue
                with locked():
                    if read_held(hpath) == rec:
                        os.remove(hpath)
            owner = [c for c, crit in recipients(conf, a.get("recipient") or "").items() if status == "CRITICAL" or not crit]
            targets = [(c, render_owner) for c in owner]
            route = route_of(routes, a) if status == "CRITICAL" else None
            if route:
                targets += [(c, project_view(route)) for c in route.get("chats", []) if c not in owner]
            when = int(a.get("last_status_change") or now)
            for chat, view in targets:
                if raised(chat, host, alarm_id, status):
                    continue
                alarm_env(host, a, status, alarm_id, when)
                try:
                    notify(chat, status, now, view=view)
                    print(f"alarm-telegram: mute: raised {a.get('name')} on {host} for {chat}", file=sys.stderr)
                except urllib.error.HTTPError as e:  # чат удалён — остальным это не мешает
                    print(f"alarm-telegram: mute: {chat}: {e}", file=sys.stderr)
                except OSError as e:
                    print(f"alarm-telegram: mute: {chat}: {e}", file=sys.stderr)
                    return False, all_hosts
    return True, all_hosts


def unmute(now=None):
    """Срок заглушки вышел — дослать и снять файл. Возвращает 1, если досылка не удалась."""
    now = now or int(time.time())
    m = alarmroutes.mute() if alarmroutes else None
    if not m or m[0] > now:
        return 0
    try:
        sent, all_hosts = catch_up(now)
    except (OSError, ValueError, KeyError) as e:  # netdata ещё не поднялась
        print(f"alarm-telegram: mute: {e}", file=sys.stderr)
        sent, all_hosts = True, False
    # Недосланное из-за Telegram ждёт сколько угодно: больше его никто не пришлёт.
    # Молчащий хост — только MUTE_TAIL: снятая с парка нода держала бы файл вечно.
    done = sent and (all_hosts or now - m[0] > alarmroutes.MUTE_TAIL)
    # Не снимать заглушку, которую успели поставить заново.
    if done and alarmroutes.mute() == m:
        os.remove(alarmroutes.mute_path())
    return 0 if sent and all_hosts else 1


def sweep(now=None):
    """Закрыть эпизоды, чей аларм уже CLEAR. Только CLEAR: нет аларма или он не
    вычислен — «нет данных», а не «починилось». Возвращает число незакрытых из-за сбоя."""
    now = now or int(time.time())
    try:
        keys = sorted(k for k in os.listdir(STATE_DIR) if not k.startswith(".") and not k.endswith(".tmp"))
    except FileNotFoundError:
        return 0
    routes = alarmroutes.load(os.environ.get("ALARM_ROUTES", alarmroutes.ROUTES))["routes"] if alarmroutes else []
    by_host, failed = {}, 0
    for key in keys:
        try:
            rest, alarm_id = key.rsplit("_", 1)
            chat, host = rest.split("_", 1)
            with open(os.path.join(STATE_DIR, key)) as f:
                ep = json.load(f)
        except (OSError, ValueError):
            continue
        if host not in by_host:
            try:
                by_host[host] = host_alarms(host)
            except (OSError, ValueError, KeyError) as e:
                print(f"alarm-telegram: sweep: {host}: {e}", file=sys.stderr)
                by_host[host] = {}
        a = by_host[host].get(alarm_id)
        if not a or a.get("status") != "CLEAR":
            continue
        when = int(a.get("last_status_change") or 0)
        if now - max(when, int(a.get("delay_up_to_timestamp") or 0)) < SWEEP_GRACE:
            continue
        route = route_of(routes, a)
        view = project_view(route) if route and chat in route.get("chats", []) else render_owner
        alarm_env(host, a, "CLEAR", alarm_id, when, ep.get("goto_url"))
        try:
            notify(chat, "CLEAR", when, view=view, quiet_clear=False)
            print(f"alarm-telegram: sweep: closed {key} ({a.get('name')})", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 — Telegram недоступен: остальное в следующий прогон
            print(f"alarm-telegram: sweep: {key}: {e}", file=sys.stderr)
            failed += 1
            if isinstance(e, OSError) and not isinstance(e, urllib.error.HTTPError):
                break
    return failed


def route_of(routes, a):
    """Маршрут проекта для аларма простоя из API netdata, иначе None."""
    if alarmroutes is None:
        return None
    route = alarmroutes.route_for(routes, a.get("name") or "", a.get("chart") or "", a.get("source") or "")
    return route if route and alarmroutes.is_simple(route, a.get("name") or "") else None


def deliver(owner, status, now):
    """Событие в чаты владельца и проекта. Возвращает (сбоев у владельца, (чат, message_id) | None)."""
    failed = 0
    raised_in = None  # (чат, message_id) первого нового сообщения владельцу — ему ответит разбор
    for chat in owner:
        try:
            message_id = notify(chat, status, now)
            if message_id and not raised_in:
                raised_in = (chat, message_id)
        except Exception as e:  # noqa: BLE001 — один чат не должен ронять остальные
            print(f"alarm-telegram: {chat}: {e}", file=sys.stderr)
            failed += 1
    # Чаты проекта: только CRITICAL и его закрытие. WARNING после CRITICAL
    # эпизод не трогает — сообщение ждёт CLEAR.
    if status in ("CRITICAL", "CLEAR", "REMOVED"):
        try:
            route, chats = project_chats(owner)
        except Exception as e:  # noqa: BLE001 — битые маршруты не мешают владельцу
            print(f"alarm-telegram: routes: {e}", file=sys.stderr)
            route, chats = None, []
        for chat in chats:
            try:
                notify(chat, status, now, view=project_view(route), quiet_clear=False)
            except Exception as e:  # noqa: BLE001
                print(f"alarm-telegram: {route['name']} {chat}: {e}", file=sys.stderr)
    return failed, raised_in


def main():
    if sys.argv[1:] == ["--sweep"]:
        conf_env()
        late = unmute()
        sys.exit(1 if sweep() or late else 0)
    if sys.argv[1:] == ["--release"]:
        conf_env()
        sys.exit(release())
    status = env("status", "")
    now = int(env("when") or time.time())
    os.makedirs(STATE_DIR, exist_ok=True)
    owner = sys.argv[1:]
    if hold(owner, status, int(time.time())):
        sys.exit(0)
    failed, raised_in = deliver(owner, status, now)
    # Последним: недоступный разбор не задерживает чаты проектов. Только новое
    # сообщение — правка того же эпизода (снижение до WARNING) разбора не просит.
    if raised_in:
        triage(*raised_in)
    # Код возврата — про чаты владельца: их провал должен быть виден.
    sys.exit(1 if failed == len(owner) else 0)


if __name__ == "__main__":
    main()
