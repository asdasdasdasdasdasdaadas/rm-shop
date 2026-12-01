#!/usr/bin/env python3
"""The node agent: tells the bot why a watched person gets no traffic (app/node_logs.py).

Installed by one command from the admin (client card → «Почему нет трафика»), which downloads this file
from the bot with BOT_URL, KEY and VERSION already filled in. Nothing to configure on the node:
  * xray's lines are read from the remnanode container (docker exec … tail), wherever xray writes them;
  * only the lines of the people the bot watches go out: by xray user name, and error lines from the IPs
    those people were seen at (a handshake that fails before any accepted line has no user name in it);
  * every few seconds xray's own counters give the bytes each watched user sent and got back;
  * once a minute it asks the bot whom to watch, says what it can read, and updates itself when the bot
    has a newer version.
Standard library only, Python 3.6+.
"""
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

BOT_URL = "__BOT_URL__"
KEY = "__KEY__"
VERSION = "__VERSION__"
NODE = os.environ.get("NODE_NAME") or socket.gethostname()

WATCH_EVERY, FLUSH_EVERY, STATS_EVERY = 60, 5, 5
BATCH, BACKLOG = 400, 5000
IP_TTL = 600          # an address belongs to a user this long after its last accepted line
REPEAT = 30           # the same user and destination is sent at most once per this many seconds
LOG_PATHS = (         # inside the container: supervisord's capture of xray stdout/stderr, and the usual files
    "/var/log/supervisor/xray.out.log", "/var/log/supervisor/xray.err.log",
    "/var/log/remnanode/access.log", "/var/log/remnanode/error.log",
    "/var/log/xray/access.log", "/var/log/xray/error.log",
)
XRAY_BINS = ("rw-core", "xray")
API_PORTS = ("61000", "10085")

ACCESS = re.compile(r" from (?:tcp:|udp:)?\[?([0-9a-fA-F.:]+?)\]?:\d+ (?:accepted|rejected)\s+(\S+)?.*?(?:email: (\S+))?$")
ANY_IP = re.compile(r"(?:from |remote )(?:tcp:|udp:)?\[?(\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F:]{4,})\]?:\d+")
STAT = re.compile(r"^user>>>(.+)>>>traffic>>>(uplink|downlink)$")


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def call(method, path, body=None, params=None):
    url = BOT_URL + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json",
                                          "User-Agent": "rm-node-agent/" + VERSION})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read() or b"{}")


def sh(args, timeout=15):
    try:
        out = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return out.returncode, out.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


def find_container():
    """The remnanode container: by its usual name, else by the image."""
    want = os.environ.get("NODE_CONTAINER")
    if want:
        return want
    code, out = sh(["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"])
    if code != 0:
        return ""
    rows = [line.split("\t", 1) for line in out.splitlines() if "\t" in line]
    for name, image in rows:
        if name == "remnanode":
            return name
    for name, image in rows:
        if "remnawave/node" in image or "remnanode" in image:
            return name
    return ""


def read_lines(container, out_q, state):
    """Follows xray's logs inside the container; restarts tail when the container restarts."""
    script = "tail -n0 -q -F " + " ".join(LOG_PATHS) + " 2>/dev/null"
    while True:
        proc = None
        try:
            proc = subprocess.Popen(["docker", "exec", container, "sh", "-c", script],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            for raw in proc.stdout:
                state["lines"] += 1
                out_q.put(raw.decode("utf-8", "replace").rstrip("\n"))
        except Exception as exc:
            log("logs:", exc)
        finally:
            if proc:
                proc.kill()
        state["tail_restarts"] += 1
        time.sleep(5)


class Stats:
    """Bytes per xray user from the core's stats API, as differences between reads. The panel resets the
    counters when it collects them, so a smaller value than last time means a reset: it all counts as new."""
    def __init__(self, container):
        self.container, self.cmd, self.last = container, None, {}

    def _query(self, cmd):
        code, out = sh(["docker", "exec", self.container] + cmd, timeout=10)
        if code != 0:
            return None
        try:
            return json.loads(out or "{}")
        except ValueError:
            return None

    def find(self):
        for binary in XRAY_BINS:
            for port in API_PORTS:
                cmd = [binary, "api", "statsquery", "--server=127.0.0.1:" + port, "-pattern", "user>>>"]
                if self._query(cmd) is not None:
                    self.cmd = cmd
                    return True
        return False

    def read(self, watched):
        """{user: [up, down]} added since the last read, only for watched users."""
        if not self.cmd and not self.find():
            return None
        data = self._query(self.cmd)
        if data is None:
            self.cmd = None
            return None
        out = {}
        for item in data.get("stat") or []:
            m = STAT.match(str(item.get("name") or ""))
            if not m:
                continue
            user, way = m.group(1), m.group(2)
            value = int(item.get("value") or 0)
            key = (user, way)
            prev = self.last.get(key)
            self.last[key] = value
            delta = value - prev if prev is not None and value >= prev else (value if prev is not None else 0)
            if delta > 0 and user in watched:
                pair = out.setdefault(user, [0, 0])
                pair[0 if way == "uplink" else 1] += delta
        return out


def update_self():
    """Downloads the bot's current version over this file and starts it."""
    path = os.path.abspath(__file__)
    req = urllib.request.Request(BOT_URL + "/node-agent/agent.py?" + urllib.parse.urlencode({"key": KEY}),
                                 headers={"User-Agent": "rm-node-agent/" + VERSION})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
    if not body.startswith(b"#!") or b'\nBOT_URL = "http' not in body:
        raise ValueError("unexpected agent body")
    tmp = path + ".new"
    with open(tmp, "wb") as fh:
        fh.write(body)
    os.replace(tmp, path)
    log("updated, restarting")
    os.execv(sys.executable, [sys.executable, "-u", path])


def main():
    if not BOT_URL.startswith("http"):
        raise SystemExit("Download the agent from the bot: admin → client card → «Почему нет трафика»")
    container = ""
    while not container:
        container = find_container()
        if not container:
            log("no remnanode container yet")
            try:
                call("GET", "/webhooks/node-logs/watch", params={"node": NODE, "version": VERSION, "container": ""})
            except Exception as exc:
                log("bot:", exc)
            time.sleep(60)
    log("container", container)
    lines_q = queue.Queue(maxsize=50000)
    state = {"lines": 0, "tail_restarts": 0}
    threading.Thread(target=read_lines, args=(container, lines_q, state), daemon=True).start()
    stats = Stats(container)

    watched, watched_ips, owner, sent_at, buf, traffic = set(), set(), {}, {}, [], {}
    stats_ok = None
    next_watch = next_flush = next_stats = 0.0
    lines_minute = 0
    while True:
        now = time.time()
        if now >= next_watch:
            try:
                got = call("GET", "/webhooks/node-logs/watch", params={
                    "node": NODE, "version": VERSION, "container": container,
                    "lines": lines_minute, "stats": "" if stats_ok is None else int(stats_ok)})
                watched = set(got.get("emails") or [])
                watched_ips = set(got.get("ips") or [])
                if got.get("version") and got["version"] != VERSION:
                    try:
                        update_self()
                    except Exception as exc:
                        log("update:", exc)
            except Exception as exc:
                log("watch list:", exc)
            lines_minute = 0
            next_watch = now + WATCH_EVERY
            owner = {ip: v for ip, v in owner.items() if now - v[1] < IP_TTL}
            sent_at = {k: t for k, t in sent_at.items() if now - t < REPEAT}
        if now >= next_stats:
            got = stats.read(watched)
            stats_ok = got is not None
            for user, (up, down) in (got or {}).items():
                pair = traffic.setdefault(user, [0, 0])
                pair[0] += up
                pair[1] += down
            next_stats = now + STATS_EVERY
        deadline = time.time() + 0.5
        while time.time() < deadline:
            try:
                line = lines_q.get(timeout=0.1)
            except queue.Empty:
                continue
            lines_minute += 1
            if " accepted " in line or " rejected " in line:
                m = ACCESS.search(line)
                if m:
                    ip, dest, email = m.group(1), m.group(2) or "", m.group(3) or ""
                    if email not in watched and ip not in watched_ips:
                        continue
                    if email:
                        owner[ip] = (email, now)
                    key = (email or ip, dest)
                    if "accepted" in line and now - sent_at.get(key, 0) < REPEAT:
                        continue
                    sent_at[key] = now
                    buf.append({"f": "a", "line": line})
                    continue
            m = ANY_IP.search(line)
            if m and (m.group(1) in owner or m.group(1) in watched_ips):
                key = (m.group(1), line[20:120])
                if now - sent_at.get(key, 0) < REPEAT:
                    continue
                sent_at[key] = now
                buf.append({"f": "e", "line": line})
        if (buf or traffic) and (now >= next_flush or len(buf) >= BATCH):
            chunk = buf[:BATCH]
            try:
                call("POST", "/webhooks/node-logs", {"node": NODE, "lines": chunk, "traffic": traffic})
                del buf[:len(chunk)]
                traffic = {}
            except Exception as exc:
                log("send:", exc)
                del buf[:max(0, len(buf) - BACKLOG)]   # the bot is away: keep the newest lines only
            next_flush = now + FLUSH_EVERY


if __name__ == "__main__":
    main()
