"""Why a watched person gets no traffic, from the VPN nodes themselves.

Each node runs deploy/node-agent/agent.py, installed by one command from the admin (the command carries the
bot's address and its key, made here on first use; NODE_LOGS_TOKEN in .env still works for old installs).
Once a minute the agent asks the bot whom to watch (GET /webhooks/node-logs/watch): new devices, those flagged
«подключился, но трафика нет» and those watched by hand — by xray user name, plus the IPs their owners were
seen at outside the VPN (the cabinet, the panel's subscription requests). It reads xray's logs inside the
remnanode container and sends here only the lines of those users and the error lines from those IPs, and
xray's per-user byte counters: how much the device sent and how much came back (POST /webhooks/node-logs).
The bot keeps KEEP_HOURS of it and reads it as a diagnosis: the device never reached the node, its key is
refused, the handshake fails, requests leave but answers do not come back, connections break at once,
or traffic flows. Both requests carry «Authorization: Bearer <key>».
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import db
from app.config import get_settings

logger = logging.getLogger("rm-shop.node-logs")

KEEP_HOURS = 72
WATCH_HOURS = 72          # a new device is watched this long, and a «no traffic» one since its alert
MAX_LINES = 500           # one POST
_cleaned_at: datetime | None = None
NAME_LOOKUPS = 30         # panel lookups per watch request, for devices whose xray name is not known yet

# 2026/11/22 17:30:01.123456 from 1.2.3.4:51234 accepted tcp:www.google.com:443 [IN >> DIRECT] email: tg1_iphone
_TS = r"(?P<ts>\d{4}/\d\d/\d\d \d\d:\d\d:\d\d(?:\.\d+)?)"
ACCESS = re.compile(_TS + r" from (?:tcp:|udp:)?\[?(?P<ip>[0-9a-fA-F.:]+?)\]?:\d+ (?P<verdict>accepted|rejected)\s+"
                    r"(?P<dest>\S+)?(?:.*?email: (?P<email>\S+))?")
IP_IN_TEXT = re.compile(r"(?:from |remote )(?:tcp:|udp:)?\[?(\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F:]{4,})\]?:\d+")
ERROR_KINDS = (
    ("reality", re.compile(r"REALITY: processed invalid connection|reality.*(?:invalid|failed)", re.I)),
    ("handshake", re.compile(r"handshake|tls: |first record does not look like", re.I)),
    ("refused", re.compile(r"invalid request user id|not found user|user .*expired|invalid user", re.I)),
    ("ends", re.compile(r"connection ends|connection reset|broken pipe|closed pipe|EOF|i/o timeout|context canceled", re.I)),
)
KIND_LABELS = {"accepted": "соединение принято", "rejected": "отклонено нодой", "reality": "Reality не прошёл",
               "handshake": "рукопожатие не прошло", "refused": "ключ не принят", "ends": "соединение оборвалось",
               "other": "ошибка"}


KEY_KV = "node_agent_key"
AGENT_FILE = Path(__file__).resolve().parent.parent / "deploy" / "node-agent" / "agent.py"
AGENT_SILENT_MINUTES = 10     # an agent that has not called for this long is «не на связи»
_key: str | None = None


async def agent_key() -> str:
    """The key the node agents use: made once and kept in app_flags, so nothing is set up by hand."""
    global _key
    if _key:
        return _key
    key = (await db.get_kv(KEY_KV)).strip()
    if not key:
        key = secrets.token_urlsafe(24)
        await db.set_kv(KEY_KV, key)
    _key = key
    return key


async def token_ok(header: str | None) -> bool:
    got = str(header or "").removeprefix("Bearer ").strip()
    if not got:
        return False
    wants = [str(get_settings().node_logs_token or "").strip(), await agent_key()]
    return any(w and hmac.compare_digest(w.encode(), got.encode()) for w in wants)


def bot_url() -> str:
    from urllib.parse import urlsplit
    public = urlsplit(str(get_settings().webapp_public_url or ""))
    return f"{public.scheme}://{public.netloc}" if public.netloc else ""


def agent_version() -> str:
    return hashlib.sha256(AGENT_FILE.read_bytes()).hexdigest()[:12]


def agent_source(url: str, key: str) -> str:
    """deploy/node-agent/agent.py with this bot's address, key and version written in."""
    text = AGENT_FILE.read_text(encoding="utf-8")
    for name, value in (("BOT_URL", url), ("KEY", key), ("VERSION", agent_version())):
        text = text.replace(f'{name} = "__{name}__"', f"{name} = {json.dumps(value)}", 1)
    return text


def install_script(url: str, key: str) -> str:
    """What `curl … | sudo bash` runs on a node: python3 if missing, the agent, a systemd service."""
    src = f"{url}/node-agent/agent.py?key={key}"
    return f"""#!/usr/bin/env bash
# rm-shop node agent: why a person gets no traffic. Reinstalling is safe.
set -euo pipefail
[ "$(id -u)" = 0 ] || {{ echo "Запустите от root: ... | sudo bash"; exit 1; }}
command -v docker >/dev/null || {{ echo "На этом сервере нет docker — это точно нода Remnawave?"; exit 1; }}
if ! command -v python3 >/dev/null; then
  if command -v apt-get >/dev/null; then apt-get update -qq && apt-get install -y -qq python3
  elif command -v dnf >/dev/null; then dnf install -y -q python3
  elif command -v yum >/dev/null; then yum install -y -q python3
  elif command -v apk >/dev/null; then apk add -q python3
  else echo "Поставьте python3 и запустите команду ещё раз"; exit 1; fi
fi
mkdir -p /opt/rm-node-agent
curl -fsSL '{src}' -o /opt/rm-node-agent/agent.py.new
mv /opt/rm-node-agent/agent.py.new /opt/rm-node-agent/agent.py
chmod 700 /opt/rm-node-agent /opt/rm-node-agent/agent.py
NAME="${{NODE_NAME:-$(hostname)}}"
cat > /etc/systemd/system/rm-node-agent.service <<UNIT
[Unit]
Description=rm-shop node agent
After=docker.service network-online.target
Wants=network-online.target

[Service]
Environment=NODE_NAME=$NAME
ExecStart=$(command -v python3) -u /opt/rm-node-agent/agent.py
Restart=always
RestartSec=10
Nice=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable rm-node-agent >/dev/null 2>&1
systemctl restart rm-node-agent
echo "Агент запущен на ноде «$NAME». Через минуту он появится в админке. Логи: journalctl -u rm-node-agent -f"
"""


async def install_command() -> str:
    url = bot_url()
    if not url:
        return ""
    return f"curl -fsSL '{url}/node-agent/install.sh?key={await agent_key()}' | sudo bash"


async def note_agent(node: str, query) -> None:
    """The agent's minute call: who it is and what it can read."""
    node = str(node or "").strip()[:60]
    if not node:
        return
    info = {"container": str(query.get("container") or "")[:60]}
    for name in ("lines", "stats"):
        raw = str(query.get(name) or "").strip()
        if raw.lstrip("-").isdigit():
            info[name] = int(raw)
    await db._pool_req().execute(
        """INSERT INTO node_agents (node, seen_at, version, info) VALUES ($1, NOW(), $2, $3::jsonb)
           ON CONFLICT (node) DO UPDATE SET seen_at = NOW(), version = EXCLUDED.version, info = EXCLUDED.info""",
        node, str(query.get("version") or "")[:40], json.dumps(info))


async def agents() -> list[dict]:
    rows = await db._pool_req().fetch(
        f"""SELECT node, seen_at, version, info,
                   seen_at > NOW() - INTERVAL '{AGENT_SILENT_MINUTES} minutes' AS alive
            FROM node_agents ORDER BY node""")
    current = agent_version()
    out = []
    for r in rows:
        info = r["info"] if isinstance(r["info"], dict) else json.loads(r["info"] or "{}")
        alive = bool(r["alive"])
        problems = []
        if not alive:
            problems.append("не выходит на связь")
        elif not info.get("container"):
            problems.append("не нашёл контейнер remnanode")
        else:
            if info.get("lines") == 0:
                problems.append("Xray не пишет логи — в профиле ноды log выключен (loglevel или access = none)")
            if info.get("stats") == 0:
                problems.append("счётчики трафика Xray недоступны — направление трафика не видно")
        seen = r["seen_at"]
        out.append({"node": r["node"], "seen_at": seen.isoformat() if hasattr(seen, "isoformat") else str(seen),
                    "version": r["version"],
                    "outdated": bool(r["version"]) and r["version"] != current, "alive": alive,
                    "problems": problems})
    return out


def _when(ts: str | None, fallback: datetime) -> datetime:
    """xray writes the node's local time without a zone; nodes run in UTC (the docker default)."""
    if not ts:
        return fallback
    try:
        return datetime.strptime(ts[:19], "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return fallback


def parse(line: str, source: str, now: datetime) -> dict | None:
    """One xray line → {at, ip, email, kind, dest}; None for lines that say nothing about a client."""
    line = str(line or "").strip()
    if not line:
        return None
    m = ACCESS.search(line) if source == "a" else None
    if m:
        kind = "accepted" if m["verdict"] == "accepted" else "rejected"
        if kind == "rejected":
            for key, rx in ERROR_KINDS:
                if key == "refused" and rx.search(line):
                    kind = "refused"
        return {"at": _when(m["ts"], now), "ip": m["ip"], "email": m["email"] or "", "kind": kind,
                "dest": (m["dest"] or "")[:200], "raw": line[:600]}
    ts = re.match(_TS, line)
    ip = IP_IN_TEXT.search(line)
    kind = next((key for key, rx in ERROR_KINDS if rx.search(line)), "other")
    if not ip and kind == "other":
        return None
    return {"at": _when(ts["ts"] if ts else None, now), "ip": ip.group(1) if ip else "", "email": "",
            "kind": kind, "dest": "", "raw": line[:600]}


async def watch_list(rw=None) -> list[str]:
    """The xray user names the nodes should send: numeric panel ids and, once known, panel usernames."""
    pool = db._pool_req()
    rows = await pool.fetch(
        f"""SELECT d.remnawave_id, n.username FROM devices d
            LEFT JOIN node_log_names n ON n.remnawave_id = d.remnawave_id
            WHERE d.remnawave_id IS NOT NULL AND COALESCE(d.kind, '') <> 'router'
              AND (d.created_at > NOW() - INTERVAL '{WATCH_HOURS} hours'
                   OR d.no_traffic_alert_at > NOW() - INTERVAL '{WATCH_HOURS} hours'
                   OR d.id IN (SELECT device_id FROM node_log_watch WHERE until_at > NOW()))""")
    names: list[str] = []
    missing = []
    for r in rows:
        names.append(str(r["remnawave_id"]))
        if r["username"]:
            names.append(str(r["username"]))
        else:
            missing.append(int(r["remnawave_id"]))
    if rw is not None:
        for panel_id in missing[:NAME_LOOKUPS]:
            try:
                panel = await rw.get_user_by_id(panel_id)
            except Exception:
                logger.debug("Имя в панели не получено для %s", panel_id, exc_info=True)
                continue
            uname = str((panel or {}).get("username") or "").strip()
            if uname:
                await pool.execute("""INSERT INTO node_log_names (remnawave_id, username) VALUES ($1, $2)
                                      ON CONFLICT (remnawave_id) DO UPDATE SET username = EXCLUDED.username""",
                                   panel_id, uname)
                names.append(uname)
    return sorted(set(names))


WATCHED_SQL = f"""
SELECT d.id, d.telegram_id, d.remnawave_uuid FROM devices d
WHERE d.remnawave_id IS NOT NULL AND COALESCE(d.kind, '') <> 'router'
  AND (d.created_at > NOW() - INTERVAL '{WATCH_HOURS} hours'
       OR d.no_traffic_alert_at > NOW() - INTERVAL '{WATCH_HOURS} hours'
       OR d.id IN (SELECT device_id FROM node_log_watch WHERE until_at > NOW()))
"""
SUB_LOOKUPS = 20          # panel subscription-history lookups per watch request
SUB_EVERY_MINUTES = 15    # a watched device's subscription requests are asked again after this
_sub_asked: dict[int, datetime] = {}
_sub_history_off = False
_web_noted: dict[tuple[int, str], datetime] = {}


def usable_ip(ip: str) -> bool:
    """A public address of a person, not ours, not a private one."""
    try:
        addr = ipaddress.ip_address(str(ip or "").strip())
    except ValueError:
        return False
    return addr.is_global


async def note_ip(telegram_id: int, ip: str, source: str = "web", device_id: int | None = None,
                  at: datetime | None = None) -> None:
    ip = str(ip or "").strip()
    if not usable_ip(ip):
        return
    await db._pool_req().execute(
        """INSERT INTO node_watch_ips (telegram_id, ip, device_id, source, seen_at) VALUES ($1, $2, $3, $4, $5)
           ON CONFLICT (telegram_id, ip) DO UPDATE SET seen_at = GREATEST(node_watch_ips.seen_at, EXCLUDED.seen_at),
             device_id = COALESCE(EXCLUDED.device_id, node_watch_ips.device_id), source = EXCLUDED.source""",
        int(telegram_id), ip, device_id, source, at or datetime.now(timezone.utc))


async def note_web_ip(telegram_id: int, ip: str) -> None:
    """The cabinet was opened from this address: the person's network when the VPN is off.
    Our own nodes' addresses (VPN on) never match a watched error line, so they do no harm."""
    now = datetime.now(timezone.utc)
    key = (int(telegram_id), str(ip))
    if key in _web_noted and now - _web_noted[key] < timedelta(minutes=10):
        return
    _web_noted[key] = now
    if len(_web_noted) > 5000:
        _web_noted.clear()
    try:
        await note_ip(telegram_id, ip, "web")
    except Exception:
        logger.debug("IP кабинета не записан для %s", telegram_id, exc_info=True)


def parse_sub_history(payload) -> list[tuple[str, datetime | None]]:
    """The panel's subscription requests → [(ip, when)]; the VPN app makes them, so it is the device's network."""
    from app.remnawave import _unwrap, parse_dt
    data = _unwrap(payload)
    if isinstance(data, dict):
        data = data.get("records") or data.get("items") or data.get("history") or []
    out = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        ip = str(item.get("requestIp") or item.get("ip") or "").strip()
        if ip:
            out.append((ip, parse_dt(item.get("requestAt") or item.get("createdAt"))))
    return out


async def _learn_sub_ips(rw, devices: list) -> None:
    global _sub_history_off
    if rw is None or _sub_history_off:
        return
    now = datetime.now(timezone.utc)
    due = [d for d in devices if d["remnawave_uuid"]
           and now - _sub_asked.get(int(d["id"]), datetime.min.replace(tzinfo=timezone.utc))
           > timedelta(minutes=SUB_EVERY_MINUTES)]
    for d in due[:SUB_LOOKUPS]:
        _sub_asked[int(d["id"])] = now
        got = await rw.safe_get(f"/users/{d['remnawave_uuid']}/subscription-request-history")
        if isinstance(got, dict) and got.get("_error"):
            if "404" in str(got["_error"]):
                _sub_history_off = True    # this panel has no such history: ask no more
                logger.info("Панель не отдаёт историю запросов подписки — IP берём только из кабинета")
                return
            continue
        for ip, at in parse_sub_history(got)[:20]:
            if at is None or now - at < timedelta(hours=WATCH_HOURS):
                await note_ip(int(d["telegram_id"]), ip, "sub", int(d["id"]), at)


async def watch_ips(rw=None) -> list[str]:
    """Where the owners of watched devices were seen outside the VPN lately."""
    pool = db._pool_req()
    devices = await pool.fetch(WATCHED_SQL)
    try:
        await _learn_sub_ips(rw, devices)
    except Exception:
        logger.debug("История подписки не прочитана", exc_info=True)
    owners = sorted({int(d["telegram_id"]) for d in devices})
    if not owners:
        return []
    rows = await pool.fetch(
        f"""SELECT DISTINCT ip FROM node_watch_ips WHERE telegram_id = ANY($1::bigint[])
            AND seen_at > NOW() - INTERVAL '{WATCH_HOURS} hours'""", owners)
    return sorted(r["ip"] for r in rows)


async def _devices_by_email(emails: set[str]) -> dict[str, tuple[int, int]]:
    """xray user name → (device id, telegram id)."""
    if not emails:
        return {}
    ids = [int(e) for e in emails if e.isdigit()]
    rows = await db._pool_req().fetch(
        """SELECT d.id, d.telegram_id, d.remnawave_id::text AS pid, n.username FROM devices d
           LEFT JOIN node_log_names n ON n.remnawave_id = d.remnawave_id
           WHERE d.remnawave_id = ANY($1::bigint[]) OR n.username = ANY($2::text[])""",
        ids, sorted(emails))
    out: dict[str, tuple[int, int]] = {}
    for r in rows:
        for key in (r["pid"], r["username"]):
            if key:
                out[str(key)] = (int(r["id"]), int(r["telegram_id"]))
    return out


async def _ip_owners(ips: list[str]) -> dict[str, tuple[int, int]]:
    """IP → (device, person) from where the owners of watched devices were seen: that device, or their newest one."""
    if not ips:
        return {}
    rows = await db._pool_req().fetch(
        f"""SELECT DISTINCT ON (w.ip) w.ip, w.telegram_id,
                   COALESCE(w.device_id, (SELECT d.id FROM devices d WHERE d.telegram_id = w.telegram_id
                                          AND COALESCE(d.kind, '') <> 'router'
                                          ORDER BY d.created_at DESC LIMIT 1)) AS device_id
            FROM node_watch_ips w WHERE w.ip = ANY($1::text[]) AND w.seen_at > NOW() - INTERVAL '{WATCH_HOURS} hours'
            ORDER BY w.ip, w.seen_at DESC""", ips)
    return {r["ip"]: (int(r["device_id"]), int(r["telegram_id"])) for r in rows if r["device_id"]}


async def ingest_traffic(node: str, traffic: dict, now: datetime | None = None) -> int:
    """{xray user: [up, down]} bytes since the agent's last send → this minute's row of each device."""
    now = now or datetime.now(timezone.utc)
    clean = {}
    for email, pair in (traffic or {}).items() if isinstance(traffic, dict) else []:
        try:
            up, down = (max(0, int(x)) for x in list(pair)[:2])
        except (TypeError, ValueError):
            continue
        if up or down:
            clean[str(email)] = (up, down)
    by_email = await _devices_by_email(set(clean))
    minute = now.replace(second=0, microsecond=0)
    n = 0
    for email, (up, down) in clean.items():
        dev = by_email.get(email)
        if not dev:
            continue
        n += 1
        await db._pool_req().execute(
            """INSERT INTO node_traffic (device_id, telegram_id, node, minute, up, down) VALUES ($1, $2, $3, $4, $5, $6)
               ON CONFLICT (device_id, node, minute) DO UPDATE
               SET up = node_traffic.up + EXCLUDED.up, down = node_traffic.down + EXCLUDED.down""",
            dev[0], dev[1], node, minute, up, down)
    return n


async def ingest(node: str, lines: list, now: datetime | None = None, traffic: dict | None = None) -> int:
    """Store the lines a node sent. Error lines without a user get one by IP: from that node's recent lines,
    else from where the owners of watched devices were seen (node_watch_ips)."""
    now = now or datetime.now(timezone.utc)
    node = str(node or "").strip()[:60] or "node"
    if traffic:
        await ingest_traffic(node, traffic, now)
    parsed = []
    for item in list(lines or [])[:MAX_LINES]:
        if isinstance(item, dict):
            got = parse(str(item.get("line") or ""), str(item.get("f") or "a"), now)
        else:
            got = parse(str(item), "a", now)
        if got:
            parsed.append(got)
    if not parsed:
        return 0
    by_email = await _devices_by_email({p["email"] for p in parsed if p["email"]})
    pool = db._pool_req()
    ips = sorted({p["ip"] for p in parsed if p["ip"] and not p["email"]})
    by_ip: dict[str, tuple[int, int]] = {}
    for p in parsed:   # this batch first, then what the node sent before
        if p["email"] in by_email and p["ip"]:
            by_ip[p["ip"]] = by_email[p["email"]]
    if ips:
        for r in await pool.fetch(
                """SELECT DISTINCT ON (ip) ip, device_id, telegram_id FROM node_log_lines
                   WHERE node = $1 AND ip = ANY($2::text[]) AND device_id IS NOT NULL
                     AND at > NOW() - INTERVAL '6 hours' ORDER BY ip, at DESC""", node, ips):
            by_ip.setdefault(r["ip"], (int(r["device_id"]), int(r["telegram_id"])))
        for ip, dev in (await _ip_owners([ip for ip in ips if ip not in by_ip])).items():
            by_ip.setdefault(ip, dev)
    rows = []
    for p in parsed:
        dev = by_email.get(p["email"]) if p["email"] else by_ip.get(p["ip"])
        rows.append((node, p["at"], p["ip"], p["email"], dev[0] if dev else None, dev[1] if dev else None,
                     p["kind"], p["dest"], p["raw"]))
    cols = list(zip(*rows))
    await pool.execute(
        """INSERT INTO node_log_lines (node, at, ip, email, device_id, telegram_id, kind, dest, raw)
           SELECT $1, * FROM unnest($2::timestamptz[], $3::text[], $4::text[], $5::bigint[], $6::bigint[],
                                    $7::text[], $8::text[], $9::text[])""",
        node, *[list(c) for c in cols[1:]])
    global _cleaned_at
    if _cleaned_at is None or now - _cleaned_at > timedelta(minutes=10):
        _cleaned_at = now
        await cleanup()
    return len(rows)


async def cleanup() -> None:
    pool = db._pool_req()
    await pool.execute(f"DELETE FROM node_log_lines WHERE at < NOW() - INTERVAL '{KEEP_HOURS} hours'")
    await pool.execute(f"DELETE FROM node_traffic WHERE minute < NOW() - INTERVAL '{KEEP_HOURS} hours'")
    await pool.execute(f"DELETE FROM node_watch_ips WHERE seen_at < NOW() - INTERVAL '{WATCH_HOURS} hours'")


async def watch_device(device_id: int, hours: int = 24) -> None:
    await db._pool_req().execute(
        """INSERT INTO node_log_watch (device_id, until_at) VALUES ($1, NOW() + make_interval(hours => $2))
           ON CONFLICT (device_id) DO UPDATE SET until_at = EXCLUDED.until_at""", int(device_id), int(hours))


SUMMARY_SQL = """
SELECT node, kind, COUNT(*)::int AS n, COUNT(DISTINCT NULLIF(dest, ''))::int AS dests,
       COUNT(DISTINCT NULLIF(ip, ''))::int AS ips, MIN(at) AS first_at, MAX(at) AS last_at
FROM node_log_lines WHERE device_id = $1 AND at > $2::timestamptz GROUP BY node, kind
"""


ONE_WAY_MIN_UP = 20 * 1024     # the device sent at least this much…
ONE_WAY_MAX_DOWN = 64 * 1024   # …and got back less than this and less than a fifth of it
WORKS_DOWN = 2 * 1024 * 1024   # this much came back through the node: VPN works


def diagnose(rows: list[dict], *, enabled: bool = True, traffic: dict | None = None) -> dict:
    """Counts per kind and the bytes through the node ({up, down}) → {verdict, details}.
    The verdict is the likely reason in one line."""
    if not enabled:
        return {"verdict": "", "details": [], "seen": False}
    from app.remnawave import format_bytes
    total: dict[str, int] = {}
    nodes, dests = set(), 0
    for r in rows:
        total[r["kind"]] = total.get(r["kind"], 0) + int(r["n"])
        nodes.add(r["node"])
        if r["kind"] == "accepted":
            dests += int(r["dests"])
    up, down = int((traffic or {}).get("up") or 0), int((traffic or {}).get("down") or 0)
    ok, ends = total.get("accepted", 0), total.get("ends", 0)
    tls = total.get("reality", 0) + total.get("handshake", 0)
    refused = total.get("refused", 0) + total.get("rejected", 0)
    one_way = up >= ONE_WAY_MIN_UP and down < ONE_WAY_MAX_DOWN and down * 5 < up
    if not total and not (up or down):
        verdict = ("До ноды не дошло ни одного соединения: провайдер не пускает к серверу (IP или порт) "
                   "или приложение так и не подключилось")
    elif down >= WORKS_DOWN:
        verdict = f"VPN работает: через ноду пришло {format_bytes(down)} — трафик ещё не дошёл до статистики панели"
    elif refused and not ok:
        verdict = "Нода не принимает ключ: устройство выключено, ключ устарел или приложение взяло старую подписку"
    elif tls and not ok:
        verdict = "Соединение доходит, но рукопожатие не проходит — похоже, провайдер режет протокол (DPI)"
    elif one_way:
        verdict = ("Запросы от устройства доходят до ноды, а ответы почти не возвращаются — нода не достаёт до "
                   "сайтов (проверьте её выход в интернет и DNS) или провайдер режет обратный трафик")
    elif ok and ends >= max(3, ok // 2) and dests <= 5:
        verdict = "Соединения открываются и сразу рвутся — похоже на блокировку после рукопожатия"
    elif ok and dests > 5:
        verdict = "Через ноду идут запросы к сайтам — VPN работает, трафик ещё не дошёл до статистики"
    elif ok or up or down:
        verdict = "Соединения есть, но сайтов почти не открывали — возможно, VPN включили и не пользовались"
    else:
        verdict = "В логах только ошибки — смотрите строки ниже"
    details = [f"{KIND_LABELS.get(k, k)}: {v}" for k, v in sorted(total.items(), key=lambda kv: -kv[1])]
    if up or down:
        details.append(f"через ноду: от устройства {format_bytes(up)}, к устройству {format_bytes(down)}")
    if dests:
        details.append(f"разных адресов: {dests}")
    if nodes:
        details.append("ноды: " + ", ".join(sorted(nodes)))
    return {"verdict": verdict, "details": details, "seen": bool(total) or bool(up or down)}


async def shipping() -> bool:
    """Node data is expected: an agent has called within a day, or the old NODE_LOGS_TOKEN is set."""
    if str(get_settings().node_logs_token or "").strip():
        return True
    return bool(await db._pool_req().fetchval(
        "SELECT EXISTS (SELECT 1 FROM node_agents WHERE seen_at > NOW() - INTERVAL '1 day')"))


TRAFFIC_SQL = """
SELECT COALESCE(SUM(up), 0)::bigint AS up, COALESCE(SUM(down), 0)::bigint AS down
FROM node_traffic WHERE device_id = $1 AND minute > $2::timestamptz
"""


async def device_summary(device_id: int, hours: int = 6, *, enabled: bool | None = None) -> dict:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    pool = db._pool_req()
    rows = [dict(r) for r in await pool.fetch(SUMMARY_SQL, int(device_id), since)]
    t = await pool.fetchrow(TRAFFIC_SQL, int(device_id), since)
    traffic = {"up": int(t["up"]), "down": int(t["down"])} if t else None
    out = diagnose(rows, enabled=await shipping() if enabled is None else enabled, traffic=traffic)
    if out["verdict"] and not out["seen"]:
        silent = not await pool.fetchval(
            f"""SELECT EXISTS (SELECT 1 FROM node_agents WHERE seen_at > NOW() - INTERVAL '{AGENT_SILENT_MINUTES} minutes')
                OR EXISTS (SELECT 1 FROM node_log_lines WHERE at > NOW() - INTERVAL '1 hour')""")
        if silent:
            out = {"verdict": "Агенты на нодах не выходят на связь — проверьте их (journalctl -u rm-node-agent)",
                   "details": [], "seen": False}
        elif await pool.fetchval(
                f"""SELECT EXISTS (SELECT 1 FROM node_watch_ips w JOIN devices d ON d.telegram_id = w.telegram_id
                    WHERE d.id = $1 AND w.seen_at > NOW() - INTERVAL '{WATCH_HOURS} hours')""", int(device_id)):
            out["details"] = [*out["details"], "с известных IP человека до нод тоже ничего не дошло"]
    return out


async def user_view(telegram_id: int) -> dict:
    """The admin's «Логи ноды»: a verdict per device and the latest lines."""
    enabled = await shipping()
    devices = await db._pool_req().fetch(
        """SELECT d.id, d.title, d.platform, d.client, (w.until_at > NOW()) AS watched FROM devices d
           LEFT JOIN node_log_watch w ON w.device_id = d.id
           WHERE d.telegram_id = $1 AND COALESCE(d.kind, '') <> 'router' ORDER BY d.id""", int(telegram_id))
    items = []
    for d in devices:
        items.append({"id": int(d["id"]), "title": d["title"] or "без названия",
                      "app": " · ".join(x for x in (d["platform"], d["client"]) if x), "watched": bool(d["watched"]),
                      **await device_summary(int(d["id"]), hours=24, enabled=enabled)})
    return {"enabled": enabled, "devices": items, "lines": await user_lines(telegram_id)}


async def user_lines(telegram_id: int, limit: int = 200) -> list[dict]:
    from app import ip_isp
    rows = await db._pool_req().fetch(
        """SELECT l.at, l.node, l.ip, l.kind, l.dest, l.raw, l.device_id, d.title FROM node_log_lines l
           LEFT JOIN devices d ON d.id = l.device_id
           WHERE l.telegram_id = $1 ORDER BY l.at DESC, l.id DESC LIMIT $2""", int(telegram_id), int(limit))
    out = []
    for r in rows:
        at = r["at"]
        out.append({"at": at.isoformat() if hasattr(at, "isoformat") else str(at), "node": r["node"], "ip": r["ip"],
                    "isp": ip_isp.text(ip_isp.lookup(r["ip"] or "")),
                    "kind": r["kind"], "label": KIND_LABELS.get(r["kind"], r["kind"]), "dest": r["dest"],
                    "raw": r["raw"], "device": r["title"] or ""})
    return out
