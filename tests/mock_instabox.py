#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地假 InstaBox API，用来在没有真 key 的情况下验证 instabox_keepalive.py 的分支逻辑。

    python3 tests/mock_instabox.py            # 起在 127.0.0.1:8765
    INSTABOX_API_URL=http://127.0.0.1:8765 \
    INSTABOX_API_KEY=ibk_local_test_key_0000000000 \
    python3 instabox_keepalive.py

它按官方 OpenAPI 的字段形状返回数据，覆盖：正常运行的机器、接近 max-run 的机器、
正忙的机器、空闲自动暂停的机器、手动暂停的机器、冷却中的机器、已停止的机器。
"""

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"machines": [], "log": []}


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def seed():
    """重置成 7 台典型状态的机器。"""
    STATE["log"].clear()
    STATE["machines"] = [
        {  # 正常跑着、运行时长充裕 → 只续租 + 心跳
            "id": "m_ok", "name": "ok-box", "state": "running",
            "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 480,
            "runStartedAt": iso(now() - timedelta(minutes=60)), "free": True,
            "_samples": [{"cpuUsedPct": 0.8}],
        },
        {  # 接近 max-run 且空闲 → 应轮换
            "id": "m_rot", "name": "rot-box", "state": "running",
            "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 120,
            "runStartedAt": iso(now() - timedelta(minutes=112)), "free": True,
            "_samples": [{"cpuUsedPct": 0.4}, {"cpuUsedPct": 0.1}],
        },
        {  # 接近 max-run 但正忙 → 应让行不打断
            "id": "m_busy", "name": "busy-box", "state": "running",
            "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 120,
            "runStartedAt": iso(now() - timedelta(minutes=95)), "free": True,
            "_samples": [{"cpuUsedPct": 62.5}, {"cpuUsedPct": 41.0}],
        },
        {  # 空闲自动暂停 → 应唤醒并续租
            "id": "m_susp", "name": "susp-box", "state": "suspended",
            "autoSuspendedAt": iso(now() - timedelta(minutes=2)),
            "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 480, "free": True,
            "_samples": [],
        },
        {  # 手动暂停 → 不动
            "id": "m_manual", "name": "manual-box", "state": "suspended",
            "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 480, "free": True,
            "_samples": [],
        },
        {  # 冷却中 → 跳过
            "id": "m_cool", "name": "cool-box", "state": "suspended",
            "autoSuspendedAt": iso(now() - timedelta(minutes=1)),
            "cooldownUntil": iso(now() + timedelta(minutes=7)),
            "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 120, "free": True,
            "_samples": [],
        },
        {  # 已停止 → 跳过
            "id": "m_stop", "name": "stop-box", "state": "stopped",
            "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 480, "free": True,
            "_samples": [],
        },
    ]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _find(self, mid):
        for m in STATE["machines"]:
            if m["id"] == mid:
                return m
        return None

    def _auth(self):
        k = self.headers.get("X-API-Key", "")
        if not k.startswith("ibk_") or len(k) < 20:
            self._send(401, {"error": {"code": "malformed_key"}})
            return False
        return True

    def do_GET(self):
        if not self._auth():
            return
        p = self.path.split("?")[0]
        if p == "/v1/me":
            return self._send(200, {"plan": "free", "fixedAutoSuspendSeconds": 1800,
                                    "manualLifecycle": False})
        if p == "/v1/machines":
            pub = [{k: v for k, v in m.items() if not k.startswith("_")} for m in STATE["machines"]]
            return self._send(200, {"machines": pub, "nextCursor": None})
        if p.startswith("/v1/machines/"):
            parts = p.strip("/").split("/")
            m = self._find(parts[2])
            if not m:
                return self._send(404, {"error": {"code": "not_found"}})
            if len(parts) > 3 and parts[3] == "metrics":
                return self._send(200, {"metrics": m.get("_samples", [])})
            return self._send(200, {k: v for k, v in m.items() if not k.startswith("_")})
        return self._send(404, {"error": {"code": "not_found"}})

    def do_PUT(self):
        if not self._auth():
            return
        p = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        parts = p.strip("/").split("/")
        if len(parts) >= 5 and parts[3] == "activity-leases":
            m = self._find(parts[2])
            if not m:
                return self._send(404, {"error": {"code": "not_found"}})
            if m["state"] != "running":
                return self._send(409, {"error": {"code": "machine_not_running"}})
            ttl = body.get("ttlSeconds") or 300
            STATE["log"].append("lease:%s:%d" % (m["name"], ttl))
            return self._send(200, {"id": parts[4], "machineId": m["id"],
                                    "expiresAt": iso(now() + timedelta(seconds=ttl))})
        return self._send(404, {"error": {"code": "not_found"}})

    def do_POST(self):
        if not self._auth():
            return
        p = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        parts = p.strip("/").split("/")
        if len(parts) < 4:
            return self._send(404, {"error": {"code": "not_found"}})
        m = self._find(parts[2])
        if not m:
            return self._send(404, {"error": {"code": "not_found"}})
        action = parts[3]
        if action == "suspend":
            m["state"] = "suspended"
            m["autoSuspendedAt"] = iso(now())
            STATE["log"].append("suspend:%s" % m["name"])
            return self._send(202, {"operationId": "op-suspend"})
        if action == "resume":
            m["state"] = "running"
            m.pop("autoSuspendedAt", None)
            m["runStartedAt"] = iso(now())
            STATE["log"].append("resume:%s" % m["name"])
            return self._send(202, {"operationId": "op-resume"})
        if action == "exec":
            STATE["log"].append("exec:%s" % m["name"])
            return self._send(200, {"stdout": "", "stderr": "", "exitCode": 0,
                                    "timedOut": False, "truncated": False})
        if action == "wake":
            STATE["log"].append("wake:%s" % m["name"])
            return self._send(200, {"ok": True})
        return self._send(404, {"error": {"code": "not_found"}})


def start(port=None):
    """起服务，返回 (server, base_url)。port=None 时用随机空闲端口。"""
    seed()
    srv = ThreadingHTTPServer(("127.0.0.1", port or 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    s, url = start(port)
    print("mock InstaBox API on %s（Ctrl-C 退出）" % url)
    try:
        while True:
            threading.Event().wait(3600)
    except KeyboardInterrupt:
        pass
