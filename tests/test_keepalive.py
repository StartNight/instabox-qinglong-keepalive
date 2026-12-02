#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""针对 instabox_keepalive.py 的分支回归测试，不需要真实 InstaBox 账号。

    python3 tests/test_keepalive.py

用一个本地假 API（tests/mock_instabox.py）覆盖 7 种机器状态，断言脚本对每种状态
做出的动作序列完全符合预期。全部通过退出码 0，任何一条不符退出码 1。
"""

import importlib.util
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "instabox_keepalive.py")

FAILS = []


def load_mock():
    spec = importlib.util.spec_from_file_location("mock_instabox", os.path.join(HERE, "mock_instabox.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(mock, url, args=None, extra_env=None):
    env = dict(os.environ)
    env.update({
        "INSTABOX_API_KEY": "ibk_local_test_key_0000000000",
        "INSTABOX_API_URL": url,
        "INSTABOX_EVERY_MIN": "20",
    })
    env.pop("INSTABOX_TOUCH", None)
    env.pop("INSTABOX_ROTATE", None)
    if extra_env:
        env.update(extra_env)
    p = subprocess.run([sys.executable, SCRIPT] + (args or []),
                       capture_output=True, text=True, env=env, timeout=180)
    return p.returncode, p.stdout + p.stderr


def check(name, cond, detail=""):
    if cond:
        print("  ✓ %s" % name)
    else:
        print("  ✗ %s %s" % (name, detail))
        FAILS.append(name)


def case_main_flow(mock):
    """默认配置跑一轮：续租 + 心跳 + 轮换 + 让行 + 唤醒 + 各种跳过。"""
    print("\n[1] 默认配置（租约 + 心跳 + 轮换 + 忙时让行）")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url)
        log = mock.STATE["log"]
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("ok-box 续租", "lease:ok-box:2700" in log, log)
        check("ok-box 心跳 exec", "exec:ok-box" in log, log)
        check("rot-box 轮换：suspend → resume → 续租",
              log.count("suspend:rot-box") == 1 and log.count("resume:rot-box") == 1
              and "lease:rot-box:2700" in log, log)
        check("busy-box 正忙不打断", "suspend:busy-box" not in log, log)
        check("susp-box 唤醒后续租", "resume:susp-box" in log and "lease:susp-box:2700" in log, log)
        check("manual-box 手动暂停不碰", "resume:manual-box" not in log, log)
        check("cool-box 冷却中不碰", "resume:cool-box" not in log, log)
        check("stop-box 已停止不碰", "resume:stop-box" not in log, log)
        check("输出含轮换提示", "已轮换换新 run" in out)
        check("输出含让行提示", "机器正在干活" in out)
        check("输出含冷却提示", "冷却中" in out)
    finally:
        srv.shutdown()


def case_status_only(mock):
    """--status 只读：不应发出任何写请求。"""
    print("\n[2] --status 只读模式")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url, ["--status"])
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("没有发出任何写操作", mock.STATE["log"] == [], mock.STATE["log"])
        check("打印了机器列表", "ok-box" in out and "maxRun" in out)
    finally:
        srv.shutdown()


def case_diag(mock):
    """--diag 打印阈值并做参数自检；阈值 30 秒时必须告警。"""
    print("\n[3] --diag 自检（把阈值改成 30 秒模拟异常账号）")
    srv, url = mock.start()
    try:
        for m in mock.STATE["machines"]:
            m["autoSuspendAfterSeconds"] = 30
        rc, out = run(mock, url, ["--diag"])
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("打印账号信息", "fixedAutoSuspendSeconds" in out)
        check("打印空闲阈值", "空闲阈值=30秒" in out)
        check("告警：间隔大于阈值必然漏保", "必然漏保" in out)
        check("自检不写操作", mock.STATE["log"] == [], mock.STATE["log"])
    finally:
        srv.shutdown()


def case_no_touch(mock):
    """--no-touch：只续租，不发 exec。"""
    print("\n[4] --no-touch 纯租约模式")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url, ["--no-touch"])
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("有续租", "lease:ok-box:2700" in mock.STATE["log"], mock.STATE["log"])
        check("没有任何 exec", not any(x.startswith("exec:") for x in mock.STATE["log"]),
              mock.STATE["log"])
    finally:
        srv.shutdown()


def case_no_rotate(mock):
    """--no-rotate：接近上限也不换 run。"""
    print("\n[5] --no-rotate 关闭轮换")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url, ["--no-rotate"])
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("rot-box 没被 suspend", "suspend:rot-box" not in mock.STATE["log"], mock.STATE["log"])
        check("rot-box 仍然续租", "lease:rot-box:2700" in mock.STATE["log"], mock.STATE["log"])
    finally:
        srv.shutdown()


def case_force_rotate(mock):
    """--rotate：忽略“正忙”，强制轮换。"""
    print("\n[6] --rotate 强制轮换（忽略忙时让行）")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url, ["--rotate"])
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("busy-box 被强制轮换", "suspend:busy-box" in mock.STATE["log"], mock.STATE["log"])
    finally:
        srv.shutdown()


def case_bad_key(mock):
    """错误 key：给出人话提示，退出码 1。"""
    print("\n[7] 错误 key 的报错")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url, extra_env={"INSTABOX_API_KEY": "ibk_short"})
        check("退出码 1", rc == 1, "rc=%s" % rc)
        check("提示 key 格式不对", "key 格式不对" in out, out[-200:])
    finally:
        srv.shutdown()


def case_missing_key(mock):
    """没配 key：退出码 2。"""
    print("\n[8] 未配置 key")
    srv, url = mock.start()
    try:
        env = dict(os.environ)
        env["INSTABOX_API_URL"] = url
        env.pop("INSTABOX_API_KEY", None)
        p = subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True, env=env, timeout=60)
        check("退出码 2", p.returncode == 2, "rc=%s" % p.returncode)
        check("提示配置 key", "INSTABOX_API_KEY" in p.stdout)
    finally:
        srv.shutdown()


def case_multi_key(mock):
    """多账号：逗号分隔的 key 每个都跑一遍。"""
    print("\n[9] 多账号")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url, ["--status"],
                      extra_env={"INSTABOX_API_KEY": "ibk_aaaaaaaaaaaaaaaaaaaa, ibk_bbbbbbbbbbbbbbbbbbbb"})
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("两个 key 都处理了", out.count("—— key") == 2, out[:300])
    finally:
        srv.shutdown()


def case_machine_filter(mock):
    """INSTABOX_MACHINE 只保指定机器。"""
    print("\n[10] 指定机器")
    srv, url = mock.start()
    try:
        rc, out = run(mock, url, extra_env={"INSTABOX_MACHINE": "ok-box"})
        log = mock.STATE["log"]
        check("退出码 0", rc == 0, "rc=%s" % rc)
        check("只处理 ok-box", all("ok-box" in x for x in log) and log, log)
        check("没有碰 rot-box", "suspend:rot-box" not in log, log)
    finally:
        srv.shutdown()


def main():
    mock = load_mock()
    print("InstaBox 保活脚本回归测试")
    for fn in (case_main_flow, case_status_only, case_diag, case_no_touch,
               case_no_rotate, case_force_rotate, case_bad_key, case_missing_key,
               case_multi_key, case_machine_filter):
        fn(mock)

    print()
    if FAILS:
        print("✗ %d 条断言失败：%s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
