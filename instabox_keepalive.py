#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""InstaBox 云机器保活 / InstaBox keepalive

用官方 activity lease（活动租约）让 InstaBox 机器不因空闲被自动暂停，并在单次运行
时长接近上限前主动换 run，避免撞上 max-run 冷却。

免费档关不掉空闲暂停（autoSuspendAfterSeconds 被锁在账号级，PATCH 传 0 会被静默忽略，
返回 200 但值不变），租约是官方留的唯一正规口子：租约有效期内机器不判空闲。

必须跑在机器外部 —— 机器一挂起，里面的 cron/systemd 一起冻结，自己叫不醒自己。
青龙面板、任意 VPS、NAS、树莓派、路由器上的 cron 都可以，只要常开且能出网。

青龙面板用法：
    任务命令  task instabox_keepalive.py
    环境变量  在面板「环境变量」页配置，见下表

普通 crontab 用法：
    */20 * * * * INSTABOX_API_KEY=ibk_xxx /usr/bin/python3 /path/instabox_keepalive.py

环境变量：
    INSTABOX_API_KEY       必填，ibk_ 开头；多账号用英文逗号分隔
    INSTABOX_MACHINE       可选，机器名或 id，逗号分隔；空 = 该 key 名下全部机器
    INSTABOX_LEASE_NAME    可选，租约名，默认 keepalive
    INSTABOX_LEASE_TTL     可选，租约秒数 30-3600，默认 2700
    INSTABOX_TOUCH         可选，1 = 每轮跑一条 exec 空命令，让平台把这段时间算作“使用”
                           （免费档 maxRun 才会从 120 分钟往 480 涨，轮换因此更少），默认 1
    INSTABOX_ROTATE        可选，1 = 运行时长接近上限时先 suspend 再 resume 换新 run
                           （手动 suspend 不欠冷却），默认 1
    INSTABOX_ROTATE_BEFORE 可选，距离上限多少分钟开始轮换，默认 30
    INSTABOX_EVERY_MIN     可选，本任务的执行间隔（分钟），仅用于自检告警，默认 20
    INSTABOX_API_URL       可选，默认 https://api.instabox.sh

命令行：
    --status     只读，打印状态，不续租
    --diag       打印 /v1/me 与每台机器的空闲阈值、运行上限，并做参数自检
    --rotate     本次强制轮换（忽略“机器正忙”的让行判断）
    --no-rotate  本次关闭轮换
    --touch      本次开启 exec 心跳
    --no-touch   本次关闭 exec 心跳

退出码：0 全部成功；1 有失败项；2 未配置 API key；130 被 Ctrl-C 打断。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API_URL = os.environ.get("INSTABOX_API_URL", "https://api.instabox.sh").rstrip("/")
RAW_KEYS = os.environ.get("INSTABOX_API_KEY", "").strip()
MACHINE_FILTER = os.environ.get("INSTABOX_MACHINE", "").strip()
LEASE_NAME = os.environ.get("INSTABOX_LEASE_NAME", "").strip() or "keepalive"
TTL = int(os.environ.get("INSTABOX_LEASE_TTL", "2700") or 2700)
ROTATE = os.environ.get("INSTABOX_ROTATE", "1").strip() in ("1", "true", "yes", "on")
ROTATE_BEFORE = int(os.environ.get("INSTABOX_ROTATE_BEFORE", "30") or 30)
TOUCH = os.environ.get("INSTABOX_TOUCH", "1").strip() in ("1", "true", "yes", "on")
# 本任务的实际执行间隔（分钟），仅用于自检：间隔必须明显小于平台的空闲阈值
EVERY_MIN = float(os.environ.get("INSTABOX_EVERY_MIN", "20") or 20)

STATUS_ONLY = False
DIAG = False
FORCE_ROTATE = False

if "--status" in sys.argv:
    STATUS_ONLY = True
if "--diag" in sys.argv:
    DIAG = True
    STATUS_ONLY = True
if "--rotate" in sys.argv:
    ROTATE = True
    FORCE_ROTATE = True
if "--no-rotate" in sys.argv:
    ROTATE = False
if "--touch" in sys.argv:
    TOUCH = True
if "--no-touch" in sys.argv:
    TOUCH = False

TTL = max(30, min(3600, TTL))

CURRENT_KEY = ""
WARN = []
FAIL = 0


# ---------- 基础 ----------
def mask(k):
    return (k[:6] + "…" + k[-4:]) if len(k) > 12 else "***"


def log(msg=""):
    print(msg, flush=True)


def api(method, path, body=None, timeout=30, key=None):
    """返回 (status, payload)。网络异常返回 (0, {...})。"""
    url = API_URL + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-API-Key", key or CURRENT_KEY)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw[:300]}
        return e.code, payload
    except Exception as e:  # 网络/超时
        return 0, {"error": {"code": "network_error", "message": "%s: %s" % (type(e).__name__, e)}}


KEY_ERRORS = {
    "malformed_key": "key 格式不对（要 ibk_ 开头、长度完整，别带引号或空格）",
    "invalid_key": "key 不存在（可能建错账号或复制缺字符）",
    "expired_key": "key 已过期，去控制台 Profile → API keys 重建",
    "revoked_key": "key 已被撤销，去控制台重建",
    "missing_key": "没读到 key（环境变量名要正好是 INSTABOX_API_KEY）",
    "missing_scope": "key 权限不够，需要 machines:write（read 不够续租）",
    "session_expired": "用的是网页登录态而不是 API key",
}


def err_of(payload):
    e = (payload or {}).get("error") or {}
    if isinstance(e, dict):
        code = str(e.get("code") or e.get("message") or "")
        reason = str(e.get("reason") or "")
        if code in KEY_ERRORS:
            return "%s（%s）" % (KEY_ERRORS[code], code)
        return (code + ("/" + reason if reason else "")).strip("/")
    return str(e)


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def mins_until(ts):
    dt = parse_ts(ts)
    if not dt:
        return None
    return (dt - datetime.now(timezone.utc)).total_seconds() / 60.0


def fmt_ts(s):
    dt = parse_ts(s)
    if not dt:
        return "-"
    return dt.astimezone().strftime("%m-%d %H:%M")


# ---------- API 动作 ----------
def list_machines(key):
    out, cursor, pages = [], None, 0
    while pages < 10:
        pages += 1
        q = "/v1/machines?limit=100" + (("&cursor=" + cursor) if cursor else "")
        st, payload = api("GET", q, key=key)
        if st != 200:
            return None, (st, payload)
        out.extend(payload.get("machines") or [])
        cursor = payload.get("nextCursor")
        if not cursor:
            break
    return out, None


def put_lease(mid, ttl=TTL, key=None):
    return api("PUT", "/v1/machines/%s/activity-leases/%s" % (mid, LEASE_NAME),
               {"ttlSeconds": ttl}, key=key)


def touch(mid, key=None):
    """跑一条空命令：平台把它算作“使用”，免费档的 maxRun 才会往上长。
    noHistory 让这条心跳不出现在机器的 exec 历史里。"""
    return api("POST", "/v1/machines/%s/exec" % mid,
               {"cmd": "true", "noHistory": True, "timeoutSeconds": 30}, key=key, timeout=45)


def wake(mid, key=None):
    return api("POST", "/v1/machines/%s/wake" % mid, {}, key=key)


def resume(mid, key=None):
    return api("POST", "/v1/machines/%s/resume" % mid, {}, key=key)


def suspend(mid, key=None):
    return api("POST", "/v1/machines/%s/suspend" % mid, {}, key=key)


def get_machine(mid, key=None):
    st, p = api("GET", "/v1/machines/%s" % mid, key=key)
    return (p if st == 200 else None), st


def wait_state(mid, wanted, tries=20, gap=3, key=None):
    for _ in range(tries):
        m, _ = get_machine(mid, key=key)
        if m and m.get("state") in wanted:
            return m
        time.sleep(gap)
    return None


def busy_recently(mid, key=None, window_min=2, cpu_threshold=20.0):
    """最近 window_min 分钟内 CPU 峰值超过阈值 → 判定机器正忙，轮换往后让。
    拿不到指标时返回 None（当作不忙，避免因为读不到指标而永远不轮换）。"""
    since = (datetime.now(timezone.utc) - timedelta(minutes=window_min))
    q = "/v1/machines/%s/metrics?since=%s" % (mid, since.strftime("%Y-%m-%dT%H:%M:%SZ"))
    st, p = api("GET", q, key=key, timeout=20)
    if st != 200:
        return None
    samples = (p or {}).get("metrics") or []
    if not samples:
        return None
    peak = max((s.get("cpuUsedPct") or 0) for s in samples)
    return peak > cpu_threshold


# ---------- 单台处理 ----------
def handle(m, key, report):
    name = m.get("name") or m.get("id")
    mid = m["id"]
    state = m.get("state")
    cool = mins_until(m.get("cooldownUntil"))
    auto_paused = bool(m.get("autoSuspendedAt"))
    max_run = m.get("maxRunMinutes")
    started = parse_ts(m.get("runStartedAt"))
    remaining = None
    if max_run and max_run > 0 and started:
        remaining = max_run - (datetime.now(timezone.utc) - started).total_seconds() / 60.0

    def row(tag, detail):
        report.append((tag, name, state, detail))

    # 冷却中：任何唤醒都会被 409 拒，直接等
    if cool is not None and cool > 0:
        row("·", "冷却中，还剩 %.0f 分钟，跳过" % cool)
        WARN.append("%s 处于 max-run 冷却（%.0f 分钟）" % (name, cool))
        return

    if state == "running":
        if ROTATE and remaining is not None and remaining <= ROTATE_BEFORE:
            busy = busy_recently(mid, key=key) if not FORCE_ROTATE else False
            if busy:
                row("·", "距上限 %.0f 分钟，但机器正在干活，本轮不打断（下轮再换）" % remaining)
                WARN.append("%s 该轮换了（余 %.0f 分钟）但正忙，若持续忙会到上限进冷却" % (name, remaining))
                return
            st, p = suspend(mid, key=key)
            if st in (200, 202):
                if wait_state(mid, ("suspended", "stopped"), key=key):
                    st2, p2 = resume(mid, key=key)
                    if st2 in (200, 202):
                        wait_state(mid, ("running",), key=key)
                        st3, p3 = put_lease(mid, key=key)
                        row("↻", "运行 %d 分钟将到上限，已轮换换新 run（余 %.0f 分钟），续租 %s"
                            % (max_run or 0, remaining, "成功" if st3 == 200 else "失败 " + err_of(p3)))
                        return
                    row("✗", "轮换失败：resume %s %s" % (st2, err_of(p2)))
                else:
                    row("✗", "轮换失败：suspend 后未进入 suspended")
            else:
                row("✗", "轮换失败：suspend %s %s" % (st, err_of(p)))
            WARN.append("%s 轮换失败" % name)
            return

        st, p = put_lease(mid, key=key)
        if st == 200:
            exp = (p or {}).get("expiresAt")
            detail = "续租成功，租约至 %s" % fmt_ts(exp)
        else:
            detail = "续租失败 %s %s" % (st, err_of(p))
            WARN.append("%s 续租失败：%s" % (name, err_of(p)))

        # 心跳 exec：让平台把这段时间算作“使用”，免费档的 maxRun 才会从 120 往 480 长
        if TOUCH:
            tst, tp = touch(mid, key=key)
            if tst == 200:
                rc = (tp or {}).get("exitCode")
                detail += " · 心跳 exec ok(exit %s)" % rc
                if remaining is not None:
                    detail += "，本 run 余 %.0f 分钟" % remaining
            else:
                detail += " · 心跳 exec 失败 %s %s" % (tst, err_of(tp))
                WARN.append("%s 心跳 exec 失败：%s（不影响租约）" % (name, err_of(tp)))

        row("✓" if st == 200 else "✗", detail)
        return

    if state == "suspended":
        if not auto_paused:
            row("·", "已暂停（非空闲自动暂停），不主动唤醒")
            return
        st, p = resume(mid, key=key)
        if st in (200, 202):
            m2 = wait_state(mid, ("running",), key=key)
            if m2:
                st2, p2 = put_lease(mid, key=key)
                detail = "自动暂停后已唤醒，续租 %s" % ("成功" if st2 == 200 else "失败 " + err_of(p2))
                if TOUCH and st2 == 200:
                    tst, tp = touch(mid, key=key)
                    detail += " · 心跳 exec %s" % ("ok" if tst == 200 else "失败 " + err_of(tp))
                row("⤴", detail)
            else:
                row("⤴", "已发唤醒，等待 running 超时")
        else:
            row("✗", "唤醒失败 %s %s" % (st, err_of(p)))
            WARN.append("%s 唤醒失败：%s" % (name, err_of(p)))
        return

    if state == "stopped":
        row("·", "已停止（手动停止），跳过")
        return

    row("·", "状态 %s，跳过" % state)


# ---------- 主流程 ----------
def run_key(key):
    global CURRENT_KEY, FAIL
    CURRENT_KEY = key
    log("—— key %s ——" % mask(key))

    if DIAG:
        st, me = api("GET", "/v1/me", key=key)
        if st == 200:
            log("  账号：plan=%s fixedAutoSuspendSeconds=%s manualLifecycle=%s"
                % (me.get("plan"), me.get("fixedAutoSuspendSeconds"), me.get("manualLifecycle")))
        else:
            log("  账号信息读取失败 %s %s" % (st, err_of(me)))

    machines, err = list_machines(key)
    if err:
        st, p = err
        log("  ✗ 拉取机器列表失败 %s %s" % (st, err_of(p)))
        WARN.append("拉取机器列表失败 %s %s" % (st, err_of(p)))
        FAIL += 1
        return

    if MACHINE_FILTER and MACHINE_FILTER != "all":
        want = [x.strip() for x in MACHINE_FILTER.split(",") if x.strip()]
        machines = [m for m in machines if m.get("name") in want or m.get("id") in want]
        if not machines:
            log("  · 没有匹配 machine=%s 的机器" % MACHINE_FILTER)
            return

    if not machines:
        log("  · 该 key 名下没有机器")
        return

    if DIAG:
        for m in machines:
            log("  [%s] state=%s 空闲阈值=%s秒 maxRun=%s runStartedAt=%s cooldownUntil=%s free=%s"
                % (m.get("name") or m.get("id"), m.get("state"),
                   m.get("autoSuspendAfterSeconds"), m.get("maxRunMinutes"),
                   fmt_ts(m.get("runStartedAt")), m.get("cooldownUntil"), m.get("free")))
        thr = [m.get("autoSuspendAfterSeconds") for m in machines if m.get("autoSuspendAfterSeconds")]
        if thr:
            lowest = min(thr)
            log("  自检：空闲阈值 %s 秒 = %.1f 分钟；任务间隔 %.0f 分钟；租约 %d 秒"
                % (lowest, lowest / 60.0, EVERY_MIN, TTL))
            if lowest / 60.0 <= EVERY_MIN:
                WARN.append("任务间隔 %.0f 分钟 ≥ 空闲阈值 %.1f 分钟，必然漏保：把 cron 改成每 %d 分钟"
                            % (EVERY_MIN, lowest / 60.0, max(1, int(lowest / 60.0 / 3))))
            if ROTATE and ROTATE_BEFORE <= EVERY_MIN:
                WARN.append("轮换余量 %d 分钟 ≤ 任务间隔 %.0f 分钟，两次检查之间可能已到上限并进冷却；"
                            "把 INSTABOX_ROTATE_BEFORE 调到 %d 以上"
                            % (ROTATE_BEFORE, EVERY_MIN, int(EVERY_MIN) + 5))
            if TTL < EVERY_MIN * 60:
                WARN.append("租约 %d 秒短于任务间隔 %.0f 分钟，两次任务之间会出现租约空档；"
                            "建议 INSTABOX_LEASE_TTL=%d" % (TTL, EVERY_MIN, int(EVERY_MIN * 60) + 60))

    if STATUS_ONLY:
        for m in machines:
            log("  · %-16s %-10s 空闲阈值 %s 秒 · maxRun %s"
                % (m.get("name") or m.get("id"), m.get("state"),
                   m.get("autoSuspendAfterSeconds"), m.get("maxRunMinutes")))
        return

    report = []
    for m in machines:
        try:
            handle(m, key, report)
        except Exception as e:
            report.append(("✗", m.get("name") or m.get("id"), m.get("state"), "处理异常 %s" % e))
            WARN.append("%s 处理异常：%s" % (m.get("name"), e))

    ok = sum(1 for r in report if r[0] in ("✓", "⤴", "↻"))
    for tag, name, state, detail in report:
        log("  %s %-18s %-10s %s" % (tag, name, state, detail))
    log("  合计 %d 台：成功 %d，其他 %d" % (len(report), ok, len(report) - ok))
    if ok == 0 and report:
        FAIL += 1


def main():
    if not RAW_KEYS:
        log("✗ 未配置 INSTABOX_API_KEY（环境变量里加一把 ibk_ 开头的 key）")
        return 2
    keys = [k.strip() for k in RAW_KEYS.replace("\n", ",").split(",") if k.strip()]
    log("InstaBox 保活 · %s · 租约 %s / %d 秒 · 轮换 %s · 心跳 %s"
        % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), LEASE_NAME, TTL,
           ("开（上限前 %d 分钟）" % ROTATE_BEFORE) if ROTATE else "关",
           "开" if TOUCH else "关"))
    if STATUS_ONLY:
        log("（只读模式，不续租）")

    for k in keys:
        run_key(k)

    if WARN:
        log("")
        log("⚠ 注意：")
        for w in WARN:
            log("  - " + w)
    if FAIL:
        log("")
        log("✗ 有 %d 项失败" % FAIL)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
