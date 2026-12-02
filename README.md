# instabox-qinglong-keepalive

给 [InstaBox](https://instabox.sh) 免费云机器做**保活**的青龙面板（Qinglong / 青龙）脚本。单文件、纯标准库、零依赖，用官方 **activity lease（活动租约）** 让机器不因空闲被自动暂停，并在单次运行时长接近上限前主动换 run，绕开平台的 max-run 冷却。

> 适用场景：InstaBox 免费档机器默认空闲 30 分钟自动暂停，且免费档**关不掉**这个行为。本脚本让你把暂停间隔拉到最长、并主动规避冷却，做到接近 24/7 在线。

---

## 功能描述

| 功能 | 说明 |
|---|---|
| **活动租约续租** | 每轮 `PUT /v1/machines/{id}/activity-leases/{name}` 续期，租约有效期内平台不判空闲 |
| **exec 心跳** | 每轮跑一条 `exec {cmd:"true", noHistory:true}`，让平台把这段时间算作「使用」，免费档 `maxRunMinutes` 才会从 120 分钟往 480 涨 |
| **上限前轮换** | 距 `maxRunMinutes` 到点前 N 分钟，先 `suspend` 再 `resume` 换一个全新 run —— 手动 suspend **不欠冷却**，进程和内存都保留 |
| **忙时让行** | 轮换前查 `/metrics` 最近 2 分钟 CPU 峰值，超过 20% 就跳过本轮，不在你干活时打断 |
| **冷却自动识别** | 读 `cooldownUntil`，冷却期内直接跳过（此期间任何唤醒都会被 409 拒），并报剩余时间 |
| **自动唤醒** | 机器若已被空闲自动暂停（`autoSuspendedAt` 有值），先 `resume` 再续租 |
| **只动该动的** | 手动暂停（`suspended` 但非自动暂停）、手动停止（`stopped`）的机器一律不碰 |
| **多账号 / 多机器** | `INSTABOX_API_KEY` 逗号分隔多把 key；`INSTABOX_MACHINE` 按机器名或 id 过滤 |
| **中文报错** | 401 会直接说清是 `malformed_key` / `revoked_key` / `missing_scope` 哪一种，以及怎么修 |
| **参数自检** | `--diag` 打印账号阈值与每台机器余量，并在「任务间隔 ≥ 空闲阈值」时主动告警 |

---

## 为什么必须从机器外部保活（技术要点 1）

机器一挂起，里面的 cron / systemd 定时器**跟着一起冻结**，自己叫不醒自己。所以保活进程必须跑在另一台常开、能出网的机器上 —— 青龙面板、VPS、NAS、树莓派、路由器都行。

在机器内部制造 CPU 负载、定时 curl 自己的端口，全部无效：暂停判定发生在宿主机层，不看你机器内部在干什么。

## 为什么不能直接关掉空闲暂停（技术要点 2）

官方文档说付费档可以把空闲时间设成 `0`（永不因空闲暂停），免费档固定 30 分钟。实际用免费档的 key 调 `PATCH /v1/machines/{id}` 传 `autoSuspendAfterSeconds: 0`，**返回 200 但值不变** —— 阈值被锁在账号级，静默忽略。

因此免费档只有一条正规路径：**activity lease**。它是官方 API 里明确保留的「我正在用这台机器，别暂停它」的口子。

## 为什么要「轮换」而不是一直续租（技术要点 3）

免费档的 `maxRunMinutes` 是**单次连续运行上限**：每轮从 120 分钟起，随着机器被使用逐步涨到 480 分钟。而平台的「使用」定义里明确**不包含 activity lease**：

> commands, file access, port requests, terminal or SSH traffic and CPU load count as use; **activity leases and wake calls do not**

所以光续租，run 会卡在 120 分钟被暂停，然后进入 **5–20 分钟冷却**（`5 分钟 + 随机 0~15 分钟`），冷却期内 exec / SSH / 公开端口 / wake / resume / start **全部**被 `409 machine_cooldown` 拒绝。

两个对策一起用：

1. **exec 心跳**：让这段时间真的算「使用」，run 才有机会涨到 480。
2. **上限前轮换**：`suspend` → `resume` 会开一个**新的 run**（上限重新从 120 起算，进程与内存保留），而手动 suspend 不欠冷却。所以在上限前主动换 run，比被平台暂停进冷却划算得多。

## 时间参数怎么定（技术要点 4）

三个约束必须同时满足，`--diag` 会逐条检查：

```
租约 TTL        >  任务间隔        （否则两次任务之间租约过期，出现空档）
任务间隔        <  空闲阈值        （否则两次检查之间机器已经睡着）
轮换余量        >  任务间隔        （否则两次检查之间可能已越过上限）
```

默认值：租约 2700 秒（45 分钟）、任务间隔 20 分钟、轮换余量 30 分钟、空闲阈值 30 分钟 —— 全部满足。

> 青龙的 cron 最小粒度是 1 分钟。如果你的账号空闲阈值短到分钟级，把任务改成 `*/1 * * * *`，租约 TTL 设 120、`INSTABOX_ROTATE_BEFORE` 设 3。

---

## 部署步骤

### 一、拿 API key

1. 打开 <https://instabox.sh> 登录控制台
2. 右上角账号菜单 → **Profile → API keys → Create Key**
3. 权限选 **Restricted**，勾 `machines:write`（write 含 read；`machines:delete`、`images:*` 都不需要）
4. **立刻复制**：key 只在创建时显示一次，关掉弹窗就再也看不到，丢了只能删掉重建

key 形如 `ibk_xxxxxxxx...`。GitHub / Google 登录态**不能**当 key 用。

### 二、装到青龙面板

1. 青龙面板 → **脚本管理** → 新建文件 `instabox_keepalive.py`，把本仓库的 `instabox_keepalive.py` 全文粘进去保存
   （或者放到宿主机 `/ql/data/scripts/instabox_keepalive.py`）
2. **环境变量** 页新增：

   | 名称 | 值 | 备注 |
   |---|---|---|
   | `INSTABOX_API_KEY` | `ibk_你的key` | 必填；多账号用英文逗号分隔 |

3. **定时任务** 页新增任务：

   - 名称：`InstaBox 保活`
   - 命令：`task instabox_keepalive.py`
   - 定时规则：`*/20 * * * *`

4. 先手动跑一次自检（见下），确认无异常再依赖它。

> 青龙的任务命令**不能**写成 `INSTABOX_API_KEY=xxx task xxx.py`，`otask.sh` 会把整串当命令名，报 `command not found`（退出码 127）。变量一律走「环境变量」页。

### 三、装到普通 Linux（crontab）

```bash
mkdir -p ~/instabox && cd ~/instabox
curl -fsSLO https://raw.githubusercontent.com/StartNight/instabox-qinglong-keepalive/main/instabox_keepalive.py

# 手动跑一次
INSTABOX_API_KEY=ibk_xxx python3 instabox_keepalive.py --diag

# 加进 crontab
( crontab -l 2>/dev/null; echo '*/20 * * * * INSTABOX_API_KEY=ibk_xxx /usr/bin/python3 '"$HOME"'/instabox/instabox_keepalive.py >> '"$HOME"'/instabox/keepalive.log 2>&1' ) | crontab -
```

---

## 先跑自检，再信任它

```bash
# 青龙：任务命令临时改成这个跑一次，看完再改回来
task instabox_keepalive.py --diag
```

输出示例：

```
InstaBox 保活 · 2026-12-02 15:56:17 · 租约 keepalive / 2700 秒 · 轮换 开（上限前 30 分钟） · 心跳 开
（只读模式，不续租）
—— key ibk_ez…i42q ——
  账号：plan=None fixedAutoSuspendSeconds=None manualLifecycle=False
  [wild-wolf-9151] state=running 空闲阈值=1800秒 maxRun=120 runStartedAt=12-02 15:29 cooldownUntil=None free=True
  自检：空闲阈值 1800 秒 = 30.0 分钟；任务间隔 20 分钟；租约 2700 秒
```

**重点看 `空闲阈值`**：这是你这台机器真实的暂停阈值（秒）。确认它明显大于你的 cron 间隔，否则按上面「时间参数怎么定」调整。

正常跑一轮的样子：

```
InstaBox 保活 · 2026-12-02 16:07:24 · 租约 keepalive / 2700 秒 · 轮换 开（上限前 30 分钟） · 心跳 开
—— key ibk_ez…i42q ——
  ✓ wild-wolf-9151   running    续租成功，租约至 12-02 16:52 · 心跳 exec ok(exit 0)，本 run 余 82 分钟
  合计 1 台：成功 1，其他 0
```

---

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `INSTABOX_API_KEY` | 无（必填） | `ibk_...`；多账号用英文逗号分隔 |
| `INSTABOX_MACHINE` | 空 = 全部 | 机器名或 id，逗号分隔；`all` 等同留空 |
| `INSTABOX_LEASE_NAME` | `keepalive` | 租约名，同一台机器可起多条租约 |
| `INSTABOX_LEASE_TTL` | `2700` | 租约秒数，30–3600；必须大于任务间隔 |
| `INSTABOX_TOUCH` | `1` | exec 心跳开关（让免费档 maxRun 增长） |
| `INSTABOX_ROTATE` | `1` | 上限前轮换开关 |
| `INSTABOX_ROTATE_BEFORE` | `30` | 距上限多少分钟开始轮换；必须大于任务间隔 |
| `INSTABOX_EVERY_MIN` | `20` | 本任务实际间隔（分钟），只用于 `--diag` 自检告警 |
| `INSTABOX_API_URL` | `https://api.instabox.sh` | 换私有网关时才用 |

## 命令行

```bash
python3 instabox_keepalive.py             # 正常保活一轮
python3 instabox_keepalive.py --status    # 只读，打印状态，不发任何写请求
python3 instabox_keepalive.py --diag      # 只读 + 打印阈值 + 参数自检
python3 instabox_keepalive.py --no-touch  # 本轮不发 exec 心跳（纯租约）
python3 instabox_keepalive.py --no-rotate # 本轮不轮换
python3 instabox_keepalive.py --rotate    # 强制轮换（忽略「机器正忙」让行）
```

退出码：`0` 全部成功 / `1` 有失败项 / `2` 未配置 key / `130` 被中断。

## 输出里的符号

| 符号 | 含义 |
|---|---|
| `✓` | 续租成功（可能附带心跳结果） |
| `⤴` | 机器曾被空闲自动暂停，本轮已唤醒并续租 |
| `↻` | 距上限不足余量，已轮换换新 run |
| `·` | 跳过（手动暂停 / 已停止 / 冷却中 / 忙时让行） |
| `✗` | 失败，具体原因跟在后面 |

---

## 排障

| 现象 | 原因与处理 |
|---|---|
| `401 malformed_key` | key 格式不对：要 `ibk_` 开头、长度完整、别带引号空格换行 |
| `401 revoked_key` / `expired_key` | key 被撤销或过期，控制台重建一把 |
| `403 missing_scope` | key 只有 `machines:read`，续租要 `machines:write` |
| `command not found`（退出码 127） | 任务命令里写了 `VAR=xxx task a.py`，青龙不支持；改用环境变量页 |
| 日志里 `冷却中，还剩 N 分钟` | 机器已经撞过 max-run 上限。检查 `INSTABOX_ROTATE_BEFORE` 是否大于任务间隔 |
| 机器老是「刚醒又睡」 | cron 间隔大于空闲阈值，`--diag` 会直接告警 |
| 心跳 exec 失败但不影响续租 | exec 失败不会让租约失效；看错误码，`429 quota_exceeded` 是 exec 并发到 32 了 |

---

## 测试

不需要真实账号，内置假 API：

```bash
python3 tests/test_keepalive.py
```

覆盖 10 组场景、37 条断言：默认流程（续租 / 心跳 / 轮换 / 忙时让行 / 唤醒 / 各类跳过）、`--status` 零写入、`--diag` 告警、`--no-touch`、`--no-rotate`、`--rotate` 强制、错误 key、未配 key、多账号、指定机器。

只想手动看看某个状态的机器怎么处理：

```bash
python3 tests/mock_instabox.py    # 起在 127.0.0.1:8765
INSTABOX_API_URL=http://127.0.0.1:8765 \
INSTABOX_API_KEY=ibk_local_test_key_0000000000 \
python3 instabox_keepalive.py
```

---

## 已知限制

- **免费档不存在「永不暂停」。** 本脚本把暂停间隔拉到最长、主动规避冷却，但不能让平台永不暂停。要彻底关掉空闲暂停，只有升级 Pro 后在付费档设 `autoSuspendAfterSeconds=0`。
- **轮换会打断正在跑的进程。** 内存和文件保留，进程是 resume 回来的，但正在执行的命令会中断。`busy_recently()` 的 CPU 判断只能降低概率，不能保证。做长任务时把 `INSTABOX_ROTATE=0`，接受被平台暂停进冷却。
- **心跳算「使用」是平台行为，可能变。** 若发现 `maxRunMinutes` 长期不涨，说明 `exec true` 没被算作使用，需要换成更实质的探测（读文件 / 请求端口）。
- **依赖平台 API 形状。** 字段名来自官方 OpenAPI（`/v1/openapi.json`）。平台改字段时脚本需要跟着改。

## 免责

仅供**自己拥有或经授权管理**的实例使用，目的是避免正在运行的任务因平台策略中断。请遵守 InstaBox 的服务条款，不要用秒级频率刷接口。

## License

[MIT](LICENSE)
