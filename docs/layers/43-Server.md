# 43 · Server API 层

> Server 有 50 个鉴权端点和 1 个健康检查端点。15 个服务模块负责会话、项目任务、文件撤销、自动任务、配置与凭据管理。
> 阅读本章可以了解从 HTTP 请求到 Agent 运行、持久化和恢复的边界。

---

## 1. 分层

```mermaid
flowchart TD
    SH["Shell / 任何本地客户端"] -->|"Bearer auth_token"| MW["CORS + require_auth"]
    MW --> R1["routers/agent.py<br/>42 端点"]
    MW --> R2["routers/config.py<br/>5 端点 · 144 行"]
    MW --> R3["routers/vault.py<br/>3 端点 · 51 行"]
    HE["/api/health<br/>免鉴权"] -.-> MAIN["main.py"]

    R1 --> SVC["services/ · 15 个"]
    R2 --> SVC
    R3 --> SVC
    SVC --> REPO["infrastructure/repositories/<br/>3 个仓库"]
    SVC --> ENG["engine/"]
    REPO --> DB[("SQLite · 8 张表")]

    SCHED["scheduler.py<br/>60 秒 tick"] --> SVC

    style R1 fill:#e3f2fd
    style SVC fill:#e8f5e9
```

**路由极薄**：`agent.py`（39 端点，380 行）、`config.py`（5 端点，144 行）、`vault.py`（3 端点，51 行）平均每个端点约 10–15 行——取参、调 service、返回。所有逻辑在 service 层。

---

## 2. 端点全表（共 51 个）

### 2.1 Agent 档案（2）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/agent` | 取 Agent 档案 |
| POST | `/api/agent/ensure` | 幂等创建档案（201） |

### 2.2 会话、旁路会话、快照回滚与 Steering（14）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/agent/sessions` | 会话列表（默认不含 side） |
| POST | `/api/agent/sessions` | 建主会话（201） |
| POST | `/api/agent/sessions/side` | 建独立只读 `/side` 会话（201） |
| POST | `/api/agent/sessions/{id}/side` | 挂载到主会话的 `/side` 旁路会话（继承污点与脱敏快照） |
| POST | `/api/agent/sessions/{side_id}/promote` | 将 `/side` 会话晋升为主会话 |
| PATCH | `/api/agent/sessions/{id}/model` | 切换模型档案 |
| POST | `/api/agent/sessions/{id}/compress` | 压缩并持久化上下文 |
| DELETE | `/api/agent/sessions/{id}` | 删会话（204，可选 `?expected_kind=main\|side`，主会话级联删子 side） |
| GET | `/api/agent/sessions/{id}/messages` | 消息列表 |
| **POST** | **`/api/agent/sessions/{id}/messages/stream`** | **主入口：SSE 事件流（含 `tool_output_delta`、`subagent_progress`）** |
| POST | `/api/agent/sessions/{id}/steer` | 向活跃 Run 注入中途纠偏（拒绝时 409） |
| GET | `/api/agent/sessions/{id}/checkpoints` | 列出该会话按 Run 归档的写前文件检查点 |
| GET | `/api/agent/sessions/{id}/rewind/preview` | 可传 `run_id`，返回逐文件预览与 `preview_token` |
| POST | `/api/agent/sessions/{id}/rewind` | 复查 `run_id`、`preview_token`，旧检查点还须明确传入 `confirm_legacy` |

### 2.3 技能 / MCP / 项目指令（4）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/agent/skills` | 技能列表 |
| PUT | `/api/agent/skills/{name}` | 启停某个技能 |
| GET | `/api/agent/mcp` | MCP 服务器与工具 |
| PUT | `/api/agent/project-instructions` | 生成项目 `.smith/SMITH.md` 模板 |

### 2.4 记忆、用量与 Doctor 诊断（4）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/agent/memory/status` | 传 `working_dir` 读取该项目的维护进度。省略时返回空闲 |
| GET | `/api/agent/token-stats` | Token 用量看板 |
| GET | `/api/agent/doctor` | 静态环境与沙箱诊断（`run_probes=False`） |
| POST | `/api/agent/doctor/probe` | 含 8 项活体沙箱探测的完整诊断（45s 超时 → 504） |

### 2.5 可观测（7）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/agent/observability/runs` | 运行列表 |
| GET | `/api/agent/observability/runs/{id}` | 运行摘要 |
| GET | `/api/agent/observability/runs/{id}/trace` | 逐事件 trace |
| GET | `/api/agent/observability/incidents` | 事故列表 |
| GET | `/api/agent/observability/health` | Agent 健康度 |
| GET | `/api/agent/observability/runs/{id}/diagnosis` | 失败诊断 |
| GET | `/api/agent/observability/runs/{id}/improvement-proposal` | 改进建议 |

### 2.6 项目任务与运行控制（5）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/agent/continuity` | 按 `working_dir` 查询主会话任务，可传 `session_id` 和 `limit`（默认 10，范围 1–50） |
| GET | `/api/agent/runs/{id}/changes` | 传 `working_dir`，对比写入前与当前内容，无撤销授权 |
| GET | `/api/agent/runs/{id}` | 返回运行状态。指定 `working_dir` 时核对项目并说明 `resume_blocked` |
| POST | `/api/agent/runs/{id}/resume` | Shell 发送 `working_dir` 与 `session_id`，通过校验后续跑（SSE） |
| POST | `/api/agent/runs/{id}/approval` | **提交审批结果** |

### 2.7 自动任务（6）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/agent/auto-tasks` | 任务列表 |
| POST | `/api/agent/auto-tasks` | 建任务（201） |
| PUT | `/api/agent/auto-tasks/{id}` | 改任务 |
| POST | `/api/agent/auto-tasks/{id}/trigger` | 手工触发（**202 Accepted**） |
| DELETE | `/api/agent/auto-tasks/{id}` | 删任务（204） |
| GET | `/api/agent/auto-tasks/{id}/runs` | 运行记录 |

**`trigger` 返回 202 而不是 200**——因为它启动一个脱离的后台运行，不等结果。

### 2.8 配置（5）+ Vault（3）+ 健康（1）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/config/llm` | 读 LLM 配置（**不含 `api_key`**） |
| GET | `/api/config/llm/models` | 发现可用模型 |
| POST | `/api/config/llm` | 写 LLM 配置 |
| GET | `/api/config/sandbox` | 读用户级沙箱配置（`SandboxProfileConfig`） |
| PATCH | `/api/config/sandbox` | 增量更新沙箱配置（拒绝宽泛/凭据目录，422） |
| GET | `/api/vault` | 列出 Vault 凭据元数据（**永不回显明文**） |
| PUT | `/api/vault/{name}` | 写入/更新 Vault 凭据与工具/域名作用域 |
| DELETE | `/api/vault/{name}` | 删除 Vault 凭据 |
| GET | `/api/health` | **免鉴权**，返回 `status` / `version` / `started_at` / `stale` / `nonce` |

---

## 3. 鉴权

`server/app/infrastructure/auth.py` 只有 83 行，但每一处都有安全考量。

```mermaid
flowchart TD
    A["首次启动"] --> B{"~/.agent-smith/auth_token 存在且非空"}
    B -->|"是"| C["读它"]
    B -->|"否"| D["secrets.token_urlsafe(32)"]
    D --> E["os.open with O_NOFOLLOW"]
    E -->|"ELOOP"| F["拒绝启动：<br/>refusing to write auth token through a symlink"]
    E -->|"成功"| G["写入，权限 0600"]
    C --> H["缓存"]
    G --> H
    H --> I["每个 /api/* 请求<br/>hmac.compare_digest 比对"]
    I -->|"不匹配"| J["401"]

    style F fill:#ffcdd2
```

三个细节：

**① `O_NOFOLLOW`。**

```python
# O_NOFOLLOW: a pre-planted symlink at the token path must not be truncated
# or overwritten through, which would let a local attacker clobber an
# arbitrary file. Refuse to start instead.
```

一个预先埋好的软链会让"写 token"变成"覆盖任意文件"。捕获 `ELOOP` 后**拒绝启动**而不是绕过。

**② `hmac.compare_digest` 而不是 `==`。**

常数时间比较，防时序攻击。本地场景下威胁不高，但成本为零。

**③ `/api/health` 免鉴权。**

因为 Shell 要在拿到 token 之前先探测服务是否活着。它返回的字段（版本、启动时间、stale、nonce）都不敏感。

CORS 只允许本地：

```python
allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
```

---

## 4. 会话并发：一把带引用计数的锁

`session_service.py` 里 40 行的锁管理，注释密度极高，因为它修过一个真实的竞态。

### 4.1 问题

一个会话同时来两个请求，两边都要"读历史 → 插入用户消息"。不加锁的话两轮会交错，得到错乱的历史。

### 4.2 为什么不能用 `Lock.locked()` 做驱逐

```python
# Eviction is refcounted, NOT keyed on asyncio.Lock.locked(): locked() reports
# False in the window between release() and a queued waiter's wake-up, so
# evicting on it could drop a lock that a waiter is about to acquire and let two
# turns interleave the exact history-read/insert window this serializes.
```

```mermaid
sequenceDiagram
    participant A as 请求 A（持锁）
    participant L as asyncio.Lock
    participant W as 请求 B（排队中）
    participant E as 驱逐逻辑

    A->>L: release()
    Note over L: locked() 此刻返回 False<br/>但 B 还没被唤醒
    E->>L: 看到 locked()==False，驱逐这把锁
    W->>L: 醒来，拿到的是一把新锁
    Note over A,W: 两轮交错，竞态重现
```

正确做法是**引用计数**：一个调用方（持锁者或排队者）从 `acquire()` 之前就算 in-use，直到 `release()` 之后；只有零用户的条目才能驱逐。

### 4.3 锁的边界

```python
"""Held only for the history-read + user-insert window, never across the
streaming generator, so an abandoned stream cannot deadlock a session."""
```

**锁只覆盖"读历史 + 插消息"这个窗口，不覆盖整个流式生成器。** 否则一个用户关掉终端留下的僵尸流会永久锁死这个会话。

### 4.4 有界的锁表

```python
_SESSION_STREAM_LOCKS_MAX = 64
```

超过 64 个时驱逐零用户的条目。**一个被遗弃（永不删除）的会话不能永远泄漏一把锁。**

### 4.5 三个上下文预算

```python
_HISTORY_LIMIT = 40
_COMPRESS_MESSAGE_CAP = 50_000
_COMPRESS_BYTE_CAP = 20_000_000
```

`_HISTORY_LIMIT = 40` 的注释解释了为什么不是 10：

> 每轮只存**可见的回复文本**——工具调用、文件读取和命令输出永远不会进入下一轮——所以即使一轮跑了几十个工具，在这里也只花一条短消息。**取 10（5 个来回）时，一个工作中的会话在活还没干完之前就看不见自己最初的问题了。**

两个 compress 上限一个管条数一个管字节：

> 字节预算：一旦对话内容超过这个值就停止取数，这样一个巨大的会话不会被整个缓冲进内存再发给摘要器。

---

### 4.5.1 历史裁剪：两处"绝对索引 vs 相对窗口"

压缩之后，会话上下文里存了两样东西：一段 `context_summary`，和一个 `context_summary_cutoff`（表示前多少条已被总结）。之后每次组装历史都要**跳过被总结的前缀，只取最近 40 条**（`_HISTORY_LIMIT`）。

看起来简单，但两个函数在这里都踩过同一类坑，注释把踩坑过程留下了。

**坑一：cutoff 不能直接当分页 offset。**

```python
# cutoff counts from the start of the session, so it cannot be
# paged from directly: get_messages caps a page at 200, and
# taking the last rows of that page yields cutoff+190..cutoff+199
# rather than the newest messages.  Offset from the end instead,
# never reaching back into the summarized prefix.
total = await counter(session_id)
start = max(cutoff, total - _HISTORY_LIMIT)
rows = await self.session_repo.get_messages(session_id, limit=_HISTORY_LIMIT, offset=start)
```

直觉写法是 `get_messages(offset=cutoff, limit=200)` 然后取最后 40 条。问题在于**这一页最多 200 条**：假设 cutoff=100、总共 500 条消息，这样取到的是第 100–299 条，末尾 40 条是第 260–299 条——而真正的"最近 40 条"是第 460–499 条。

用户会看到 Agent 记得的是几百条之前的对话，完全跟不上当前话题。而且这个 bug **只在长会话里出现**（消息数超过 cutoff+200），短会话完全正常，很难被发现。

正确做法是**从末尾算起点**：`total - _HISTORY_LIMIT` 就是最后 40 条的起始位置，再用 `max(cutoff, ...)` 保证不会退回到已被总结的前缀里去。两个约束用一个 `max` 同时满足。

**坑二：绝对 cutoff 不能直接切相对窗口。**

```python
# cutoff is absolute; prior_rows is a window of at most
# _HISTORY_LIMIT rows ending at message_id.  Slicing by the raw
# cutoff emptied the window for any cutoff >= its length.
# Translate to a window-relative index via the window's own
# absolute start.
window_start = await counter(session_id, prior_rows[0].get("id"))
drop = max(0, cutoff - window_start)
prior_rows = prior_rows[drop:]
```

`_history_before_message`（续跑时用）先取"目标消息之前的最多 40 条"，得到一个**窗口**。此时 `prior_rows[0]` 不是会话的第一条消息，而是窗口的第一条。

直接写 `prior_rows[cutoff:]` 就错了：`cutoff` 是从会话开头算的绝对位置（可能是 100），而窗口只有 40 条——`prior_rows[100:]` 得到**空列表**，续跑时 Agent 完全没有上下文。

修法是先问出窗口的绝对起点（`count_messages(session_id, prior_rows[0].id)`），再把绝对 cutoff 转成窗口内的相对位置：`drop = max(0, cutoff - window_start)`。`max(0, ...)` 处理窗口整体在 cutoff 之后的情况（不需要丢弃任何一条）。

```mermaid
flowchart LR
    subgraph S["会话全部消息（500 条）"]
        A["0..99<br/>已被总结"] --- B["100..459"] --- C["460..499<br/>最近 40 条"]
    end
    D["cutoff = 100"] -.-> A
    E["错误：offset=cutoff 分页<br/>取到 100..299 的末尾"] -.-> B
    F["正确：max(cutoff, total-40)<br/>= 460"] -.-> C

    style C fill:#e8f5e9
    style E fill:#ffcdd2
```

两处的共同教训：**一个绝对位置和一个相对窗口混用时，必须显式转换**。这类 bug 的特征是"短数据正常、长数据出错"，而开发和测试环境的数据往往都短。对应的回归测试在 `test_session_history_cutoff.py`（6 个）。

`getattr(self.session_repo, "get_context", None)` 这种写法在两个函数里都出现——仓库方法用可选调用而非直接调用，是为了让测试可以传一个只实现部分方法的假仓库。这是可测性对实现风格的影响，代价是每次都要判空。

### 4.6 会话压缩的三个细节

`compress_session()` 把整段对话交给模型总结，换成一段 summary 存进会话上下文。三处不显眼但关键：

**① 必须显式传上限，不能用默认值。**

```python
# Compression summarizes the WHOLE conversation, so fetch it all
# explicitly (the get_messages default cap of 200 would silently drop the
# tail), bounded by both row count and content bytes so a pathological
# session cannot be buffered whole.
rows = await self.session_repo.get_messages(
    session_id,
    limit=_COMPRESS_MESSAGE_CAP,      # 50 000 条
    max_content_bytes=_COMPRESS_BYTE_CAP,  # 20 MB
)
```

`get_messages` 的默认上限是 200 条。压缩如果用默认值，一个 300 条消息的会话会**只总结前 200 条**——而且没有任何提示，用户拿到一份看起来正常但漏掉了三分之一内容的摘要。

同时又不能真的无上限：`_COMPRESS_MESSAGE_CAP = 50_000` 和 `_COMPRESS_BYTE_CAP = 20_000_000` 两个维度一起限制。只限行数不够，因为单条消息可以很大（贴了一个大文件）；只限字节也不够，因为几十万条小消息同样会撑爆内存。

**② 手动压缩要自己装 generation scope。**

```python
# Manual /compress runs outside any agent run, so nothing has
# installed a generation scope.  Without this the compaction's own
# LLM call lands in llm_generations with a NULL session_id we are
# holding right here.
with generation_context(session_id=session_id):
    summary_result = await summarize_session(...)
```

压缩本身要调一次 LLM，这次调用也要计入用量统计。正常的 agent run 会在开始时装好 generation scope，而用户手动触发的 `/compress` 走的是另一条路径——**没有任何东西装过 scope**。

不加这一行，这次 LLM 调用会以 `session_id = NULL` 落进 `llm_generations` 表。注释末尾那句 "a NULL session_id **we are holding right here**" 点出了荒谬之处：session_id 就在手里，只是没人把它传下去。这类 bug 不会报错，只会让成本统计里出现一堆无主的记录。

**③ `finally` 里兼容同步和异步的 close。**

```python
finally:
    close = getattr(services, "close", None)
    if close is not None:
        result = close()
        if inspect.isawaitable(result):
            await result
```

`services` 是临时构建的运行时，用完必须释放（里面可能有 MCP 连接、HTTP 客户端）。用 `getattr` 而非直接调用，是因为不是所有 services 实现都有 `close`；用 `inspect.isawaitable` 判断，是因为它可能是同步方法也可能是协程。

这段写法有点啰嗦，但它处在 `finally` 里——**清理路径出错的代价比多写四行大得多**。

### 4.7 查询项目任务与准备续跑

`continuity_service.ProjectContinuity` 让查询、预检和续跑使用同一套判断。`GET /continuity` 只读取当前项目保留的主会话记录，按更新时间倒序返回。标题来自原始用户轮次，经过脱敏和截断。列表与文件对比都不运行工具或调用模型。已删除的会话和临时旁路对话不进入列表。

`prepare_resume_run()` 在建立 SSE 流前完成以下检查。

| 检查 | 不通过时的处理 |
|---|---|
| 存储可用，运行属于当前 Smith，原会话仍在 | 存储故障返回 503，记录未知或已过期返回 404 |
| 完整 ID 或 8–31 位小写十六进制前缀唯一 | 同一 Smith 下有多个匹配时返回 409，请选择列表项或更长 ID |
| 会话与项目一致，原工作目录仍指向同一物理目录 | 指定会话不符、目录消失或被重定向时拒绝。新运行保存原目录的解析结果和项目根。旧记录按可用路径核对 |
| 运行处于 `failed`、`cancelled` 或 `incomplete`，无活跃运行，执行身份仍可用 | 已完成的运行不会重跑。只读查询会说明阻塞原因 |
| 原用户消息存在，且其后没有新普通用户轮次 | `SessionRepo.is_current_turn` 使用 `NOT EXISTS` 查询，不限制条数。中途补充的 `steering` 消息仍属于原轮次 |

兼容旧客户端的续跑请求可以省略请求体。Shell 总是回传选中的会话和当前目录，执行仍使用原工作目录。开始读取历史和提交答复时各复查一次消息归属。工具副作用沿用原运行的执行记录，审批只在当前请求中有效。

### 4.8 恢复答复的提交顺序

`EngineRequest.commit_reply` 是可选的异步回调。Server 只为续跑绑定它，Engine 在生成完成后、写入完成状态前调用。普通新对话可在断连时保存用户已看到的片段。续跑只接受已提交且非空的正文，运行提示、原始流片段和临时草稿都不能替换旧答复。

```mermaid
graph LR
    A["已保存的部分答复"] --> B{"模型成功并有正式正文？"}
    B -->|否| C["保留旧答复"]
    B -->|是| D["独立 SQLite 连接 BEGIN IMMEDIATE"]
    D --> E{"复查轮次，删除旧答复并插入新答复"}
    E -->|失败| F["回滚，记录失败"] --> C
    E -->|成功| G["提交后发布完成状态"]
```

`session_repo.replace_interrupted_reply` 将复查、删除与插入放在同一个事务中。数据库异常使运行进入 `failed`，原因是 `reply_persistence_failed`，仍可重试。终端依据 SSE `done.reply_replaced` 决定是否保留旧答复。运行状态文件与 SQLite 分开保存，这个顺序不提供跨文件系统的原子事务。

---

## 5. 自动任务：四道并发防线

`auto_task_service.py` 协调手动触发和定时执行，两条路径共享并发名额。

```mermaid
flowchart TD
    T["触发（手工或 cron/interval 到期）"] --> S1{"① 预留槽<br/>_reserve_run_slot()"}
    S1 -->|"满"| REJ["拒绝"]
    S1 -->|"成功"| S2{"② DB 认领<br/>写 lease_until + lease_token"}
    S2 -->|"失败"| REL["释放槽"]
    S2 -->|"成功"| S3["③ 脱离运行<br/>asyncio.create_task"]
    S3 --> S4["④ 每 60 秒续租<br/>失败重试 3 次"]
    S4 --> RUN["引擎跑一轮"]
    RUN -->|"超过 1800 秒"| TO["超时终止"]
    RUN --> DONE["完成，释放槽与租约"]

    style S1 fill:#e3f2fd
    style S2 fill:#e8f5e9
```

### 5.1 为什么要"预留槽"这一步

```python
# Reserved-but-not-yet-started slots.  start_auto_task checks len(_BACKGROUND_RUNS)
# against the cap and then awaits a DB claim before adding the task, so two
# concurrent triggers could both pass the check.  Reserving the slot BEFORE the
# first await closes that TOCTOU window.
_RESERVED_SLOTS = 0
```

**TOCTOU**（检查与使用之间的时间差）：检查 `len(_BACKGROUND_RUNS) < 4` 之后要 `await` 一次数据库认领，在那个 await 期间另一个触发也通过了检查。所以要在**第一个 await 之前**就把槽占住。

### 5.2 为什么 `_BACKGROUND_RUNS` 是模块级的

```python
# Module-scoped, not an instance attribute: AutoTaskService is rebuilt per HTTP
# request and per scheduler tick, so an instance would drop its strong reference
# and let the event loop garbage-collect a run that is still going.
_BACKGROUND_RUNS: set[asyncio.Task] = set()
```

`asyncio.Task` 只被弱引用持有，**丢掉强引用等于让一个正在跑的任务被 GC 掉**。而 `AutoTaskService` 每个 HTTP 请求都重建，所以实例属性活不过请求。

这是 asyncio 最经典的坑之一，注释把它写清楚了。

### 5.3 租约续期的重试

执行者每 60 秒续租，遇到短暂的 SQLite 写入冲突会重试。重试耗尽或所有权已转移时，执行者会取消正在进行的模型调用。记录结果和释放任务时都会核对租约标识。

### 5.4 四个并发常量

| 常量 | 值 | 作用 |
|---|---|---|
| `_MAX_CONCURRENT_RUNS` | 4 | 同时脱离运行的上限 |
| `_TASK_EXECUTION_TIMEOUT_SECONDS` | 1800 | 单次运行的兜底超时 |
| `_LEASE_RENEW_INTERVAL_SECONDS` | 60 | 续租间隔 |
| `_LEASE_RENEW_RETRIES` | 3 | 续租重试 |

超时的注释说明它是**兜底**而不是主要机制：

> 单个 LLM 请求和工具调用有它们自己的超时；这个上限管住一个病态的多轮循环，让一个挂住的运行不能永远占着一个槽（和它的租约）。

### 5.5 错误文本要脱敏

```python
def _redact_error_text(exc: BaseException) -> str:
    """httpx/engine errors can echo the full request URL or provider response;
    strip the credential shapes the trace store redacts before the text is
    stored and later served to any authenticated caller."""
    return _redact_secrets_in_text(str(exc))[:500]
```

一个 httpx 异常可能把完整请求 URL（含 `?api_key=...`）回显出来，而这段文本会**落库并被后续 API 返回**。

### 5.6 主动停止与崩溃恢复

`cancel_background_runs()` 取消并等待后台任务，释放尚未开始的预留。启动和轮询会调用 `recover_expired_auto_tasks()`，回收租约缺失或已过期的任务。快速重启后仍有效的租约等待到期。`ACTIVE_TASK_IDS` 从认领开始保护本进程的活跃任务，时钟跳过 15 分钟后轮询也不会误收，手动重复触发返回 409。

| 最后一次持久化状态 | 恢复动作 |
|---|---|
| 预留成功，`entered=0` | 释放租约，保留原到期时间。仅预留不增加执行次数。 |
| 已提交会话、用户指令和 `entered=1` | 从这里开始可能产生外部效果。失去执行者后结束旧记录并跳过该时段。旧版没有进入标记的记录按已进入处理。 |
| 结果已保存，汇总未提交 | 按租约标识核对历史，修复 `run_count` 和 `last_run_at`，后续轮询不会重复计数。已修改的未来计划保留。 |
| 结果已保存，`delivery_pending=true` | 每次轮询先补写回复。`SessionRepo.deliver_reply()` 以完成时间写入助手消息，在同一事务中清除待投递目标。原会话被删除后不重建。 |

引擎成功后，`finish_run()` 先保存输出和目标会话。写会话失败不消耗执行重试次数。若连结果本身都无法落盘，保留进入执行的记录供租约恢复，无法承诺恢复未保存的文本。模型或工具执行失败仍可按计划重试，外部操作需要自行保证幂等。历史状态无法证明第三方操作是否成功。

任务写入使用 `task_transaction()` 的独立 SQLite 连接与 `BEGIN IMMEDIATE`。异常或取消会回滚。恢复还会核对租约及计划，由 `retire_interrupted_auto_task_runs` 在同一次更新中结束旧记录。删除运行中或仍有待补写结果的任务返回 409，避免级联删除丢失记录。见[第二轮审查](../analysis/2026-12-18-smith-daemon-regression.md)。

---

## 6. 调度器

`run_scheduler()` 启动时立即检查一次，此后每隔 60 秒分别检查任务轮询和记忆维护。两者在同一个 `asyncio.TaskGroup` 中独立运行，每种工作最多同时执行一轮。上一轮轮询卡住或抛错时，记忆维护仍能按时启动。维护耗时较长时，轮询也能继续。`AutoTaskService.tick()` 认领到期任务并交给后台执行，不等待模型完成。单独调用 `run_scheduler_tick()` 时，默认先轮询，再等待本轮维护完成。

记忆维护按项目串行执行。编译和 Dream 分别检查重试冷却期，同一项目中一项等待重试时，另一项到期后仍可执行。目录发现或标记检查遇到单项目错误时，跳过该项目并继续处理其他项目。初检、维护或复查有错误时，即使涉及多个项目，也只累计一次批次失败。只有冷却或剩余待办时保留计数。停机时取消维护并等待正在进行的 `services.close()` 完成，然后才能关闭数据库并释放运行权。

调度器每批最多保留 32 个待处理项目的目录句柄，批次结束后继续扫描其余项目。初检和派发复查都会在读取待办前后核对目录身份。若目录已被移动或替换，旧任务不再派发；新目录等待下一轮重新发现。已完成或进入冷却的待办正常跳过。完成、取消和出错时都会释放本批句柄。

`SchedulerProgress` 只属于本次服务生命周期。健康探测读取单调时钟，不刷新进度，不返回项目名或异常原文。调度器未退出时，按下列顺序报告首个匹配的 `degraded` 原因：

| 原因 | 触发条件 | 恢复条件 |
|---|---|---|
| `dispatch_overdue` | 距上次轮询结束或服务初始化达到 180 秒 | 轮询返回或抛错后重新判断 |
| `retrying` | 连续至少 3 次轮询抛错 | 一次正常返回即可，即使没有到期任务 |
| `memory_overdue` | 活跃维护批次 35 分钟没有进入下一阶段 | 开始下一个项目、进入清理或批次结束 |
| `memory_retrying` | 自上次返回 `True` 以来至少 3 批维护失败 | 维护批次返回 `True` 清零，返回 `None` 保持计数 |

维护计时从扫描开始，在每个项目开始和进入清理时重置。调度器按 35 分钟判断进度停滞。[空闲维护钩子](../subsystems/21-记忆系统.md)每个项目也有 35 分钟的执行预算。后台任务的模型耗时不计入轮询时间。

`AutoTaskService.tick()` 遇到单项启动或补写错误时继续尝试其他任务，最后向调度器报告本轮失败。没有到期任务、并发已满或别人已认领都属于正常轮询。维护结束后重新扫描待办。仍有就绪或冷却中的项目时返回 `None`，保留失败计数。

---

### 6.1 自带的 cron 解析器

`server/app/utils/cron.py` 按 UTC 计算自动任务的下次执行时间，支持五字段表达式。

```
minute hour day_of_month month day_of_week
  0-59  0-23     1-31     1-12      0-7
```

每个字段是逗号分隔的项，每项可以是 `*`、单值或 `a-b` 范围。只有通配符和范围能带 `/step`。月份接受 `JAN`-`DEC`，星期接受 `SUN`-`SAT`。

| 表达式 | 含义 |
|---|---|
| `*/5 * * * *` | 每 5 分钟 |
| `0 9 * * MON-FRI` | 工作日上午 9 点 |
| `0 0 1 JAN,JUL *` | 1 月和 7 月的 1 号午夜 |
| `30 2 * * 0` / `30 2 * * 7` | 周日凌晨 2:30（两种写法等价） |

### 6.2 三个经典的 cron 怪癖

**① 星期的上界是 7，不是 6。**

```python
# Upper bound 7, not 6: cron accepts both 0 and 7 for Sunday, and the range
# check added below would otherwise reject a legal "* * * * 7".
weekdays = _parse_field(parts[4], 0, 7, _WEEKDAY_NAMES)
```

传统 cron 里 `0` 和 `7` **都表示周日**。一个只允许 0-6 的实现会拒绝 `* * * * 7`——而这是完全合法且常见的写法。范围放到 0-7 之后，转换时用取模统一：

```python
py_weekdays = [(d - 1) % 7 for d in weekdays] if parts[4] != "*" else None
```

cron 的 0=周日，Python 的 `weekday()` 是 0=周一。`(0-1) % 7 == 6` 正好是 Python 的周日，`(7-1) % 7 == 6` 也是——两种写法自动归一。

**② day-of-month 与 day-of-week 是 OR 不是 AND。**

```python
if day_of_month_restricted and day_of_week_restricted:
    day_matches = day_of_month_matches or day_of_week_matches      # ← OR
else:
    day_matches = day_of_month_matches and day_of_week_matches
```

这是 cron 最反直觉的规则，来自 POSIX：**两个日期字段都不是 `*` 时，任一匹配就触发**。

```
0 0 1 * MON    →  每月 1 号，*以及*每个周一
```

而不是"每月 1 号且恰好是周一"。只有其中一个被限定时才是普通的 AND（另一个是 `*`，恒真，AND 也不影响结果）。

很多手写的 cron 实现会在这里写成 AND，表现是"设了 `0 0 1 * MON` 结果几个月才跑一次"。这段代码显式区分了 `day_of_month_restricted` 和 `day_of_week_restricted` 两个布尔量，正是为了实现这条规则。

**③ 单值带步长要报错，不能静默接受。**

```python
if slash:
    # Vixie cron reads "5/15" as "5-max/15". Accepting it here without that
    # meaning would silently drop the step and schedule a single value the
    # user did not ask for, so name the problem instead.
    raise ValueError(f"cron step needs a range or '*', not the single value {base!r}")
```

`5/15` 在 Vixie cron 里等价于 `5-59/15`（从 5 开始每 15 分钟）。本实现不支持这个扩展语义——但**关键是不能装作支持**。如果解析成"就是 5 分"，用户写的 `5/15` 会变成每小时只跑一次，而他期待的是每小时四次。少跑三次且毫无提示，比直接报错糟糕得多。

同样的取向贯穿整个模块，docstring 第一句就点明了：

> **Out-of-range values are rejected rather than silently never matching.**

一个 `70 * * * *`（分钟 70）如果不校验，会永远不匹配——任务再也不执行，且没有任何错误。宁可在保存时就拒绝。

### 6.3 为什么搜索上界是八年

```python
# A 5-field expression can legitimately wait across a skipped century leap
# year (for example, 29 February from 2096 to 2104), so cover the longest
# Gregorian leap-day gap while still bounding unsatisfiable expressions.
limit = after + timedelta(days=366 * 8)
```

必须有上界，否则一个永不满足的表达式（比如 `0 0 30 2 *`——2 月 30 日）会让搜索死循环。但上界定多少？

答案由格里高利历的一个特例决定：**能被 100 整除但不能被 400 整除的年份不是闰年**。2100 就不是闰年。所以 `0 0 29 2 *`（每年 2 月 29 日）从 2096 年之后，下一次是 **2104 年**——间隔八年，是可能出现的最长闰日间隔。

上界小于八年会让这个完全合法的表达式在某些年份报"找不到下次执行时间"。这是那种平时永远不会触发、但一旦触发就极难排查的 bug——注释把推导过程留下来，是为了让将来想"优化"这个常量的人先看到理由。

### 6.4 逐级跳过的搜索

朴素实现是从下一分钟开始逐分钟试，最坏情况要试八年 × 五十多万分钟。这里按字段从粗到细跳：

```mermaid
flowchart TD
    A["candidate = 下一分钟"] --> B{"月份匹配"}
    B -->|"否"| C["跳到下个月 1 号 00:00"]
    C --> B
    B -->|"是"| D{"日期匹配<br/>（含 OR 规则）"}
    D -->|"否"| E["跳到次日 00:00"]
    E --> B
    D -->|"是"| F{"小时匹配"}
    F -->|"否"| G["跳到下一小时 :00"]
    G --> B
    F -->|"是"| H{"分钟匹配"}
    H -->|"否"| I["+1 分钟"]
    I --> B
    H -->|"是"| J["✓ 返回"]

    style J fill:#e8f5e9
```

每次不匹配都把更细的字段归零后跳到下一个粗粒度单位。跳月那两行有个小技巧：

```python
candidate = candidate.replace(day=1, hour=0, minute=0) + timedelta(days=32)
candidate = candidate.replace(day=1, hour=0, minute=0)
```

先归到本月 1 号，加 32 天（保证跨过任何长度的月份），再归到 1 号。两步是因为"加一个月"在 `timedelta` 里没有直接表示——月份长度不固定。32 天是安全余量（最长的月份 31 天）。

搜索从 `after + 1 分钟` 开始，而不是 `after`：否则一个刚好在整点触发的任务会立刻返回当前时间，导致同一分钟内被反复调度。

### 6.5 `next_interval_time`：另一种触发

```python
def next_interval_time(seconds: int, after: datetime | None = None) -> datetime:
    if seconds <= 0:
        raise ValueError("Interval must be positive")
    return after + timedelta(seconds=seconds)
```

cron 对齐 UTC 时钟，`*/5 * * * *` 的计划时刻在每小时的第 0、5、10 分钟等。普通成功路径下，固定间隔从本次完成时刻往后推，长任务会推迟下一次计划。实际启动还受轮询周期与并发槽位影响。`next_task_time()` 对自动任务统一执行至少 60 秒的间隔约束。

`seconds <= 0` 直接拒绝：0 会导致立即重复触发的忙循环，负数则会让下次执行时间落在过去，被调度器当成"已到期"无限触发。

---

## 7. Service 层的 15 个模块

| Service | 行数 | 职责 |
|---|---|---|
| `continuity_service` | 260 | 按项目列出任务、对比文件、校验恢复范围 |
| `session_service` | 1306 | 主会话与 `/side` 旁路会话、`/steer` 中途纠偏、SSE 流翻译、并发锁、上下文压缩 |
| `token_stats_service` | 910 | Token 统计、trace 增量导入、generation 落库与成本估算 |
| `auto_task_service` | 525 | 自动任务生命周期、槽位预留与租约并发 |
| `config_service` | 629 | LLM 配置读写校验、中转模型发现与 `sandbox:` 沙箱配置校验 |
| `agent_service` | 387 | 单 Smith 档案聚合门面与 Doctor 诊断封装 |
| `engine_runtime` | 227 | 引擎装配、LLM 客户端缓存、MCP 会话池 |
| `mcp_service` | 149 | MCP 服务器与工具发现（含 Vault 占位符解析与错误脱敏） |
| `skill_service` | 114 | 技能列表与启停 |
| `project_instruction_service` | 107 | 项目 `.smith/SMITH.md` 模板初始化（`O_CREAT\|O_EXCL\|O_NOFOLLOW`） |
| `run_state_service` | 114 | 运行状态查询与审批决议 |
| `observability_service` | 85 | 可观测数据查询 |
| `vault_service` | 62 | 本地凭据库 `VaultStore` 写接口与元数据列表（不返回明文） |
| `agent_profile_service` | 59 | 档案文件初始化 |
| `scheduler` | 151 | 后台 60 秒调度循环（自动任务 + 记忆空闲维护） |

### 7.1 `agent_service` 是门面

`routers/agent.py` 把会话、任务、诊断等操作交给 `AgentService`，再由专门的服务执行。

### 7.2 `config_service` 的职责

因为配置写入要做的事很多：

- 校验字段名（用 `config_fields.py` 派生的集合）
- 校验类型（string / bool / positive_int / usage_name）
- 处理 `secret` 字段（写入但不回读）
- 处理 legacy 路由清理（`normalize_legacy_llm_config`）
- 原子写 YAML

**一个"改配置"的端点，一半代码在拒绝非法输入。**

### 7.3 `token_stats_service` 的两个数据源

```mermaid
flowchart LR
    A["llm_generations 表<br/>每次模型调用"] --> S["TokenStatsService"]
    B["trace 文件<br/>sync_from_traces()"] --> S
    S --> C["/api/agent/token-stats"]
    B -.->|"observability_trace_cursors<br/>记 byte_offset"| B
```

启动时 `sync_from_traces()` 把 trace 里的用量导进 `token_usage_events` 表，用 `observability_trace_cursors.byte_offset` 做增量。`source_key` 唯一索引保证幂等——同一条记录导两次不会翻倍。

---

### 7.4 `config_service`：一半代码在拒绝非法输入

保存之前，`_validate_*` 和 `_apply_*` 分别校验并应用改动。

```mermaid
flowchart TD
    P["POST /api/config/llm 的 patch"] --> V1["_validate_string_fields<br/>字段名必须在派生集合里"]
    V1 --> V2["_validate_provider<br/>必须能被 normalize"]
    V2 --> V3["_validate_base_url"]
    V3 --> V4["_validate_bool_fields<br/>stream / thinking"]
    V4 --> V5["_validate_max_output_tokens<br/>_validate_context_window<br/>正整数"]
    V5 --> V6["_validate_route<br/>每条路由的字段"]
    V6 --> V7["_validate_timeout_profile<br/>五个字段"]
    V7 --> V8["_validate_usage<br/>必须是 interactive/gate/background"]
    V8 --> A["_apply_*_patch 系列<br/>逐段合并"]
    A --> AL["_align_interactive_model"]
    AL --> W["_validate_stored_llm<br/>写盘前再全量校验一次"]
    W --> S["save_yaml 原子写"]

    style W fill:#e8f5e9
```

### 7.4.1 字段集合全部派生

```python
_USAGES = frozenset(usage.value for usage in LLMUsage)
_BASE_STRING_FIELDS = ROUTE_STRING_FIELDS
_ROUTE_STRING_FIELDS = ROUTE_STRING_FIELDS
_ROUTE_FIELDS = frozenset(ROUTE_FIELDS)
_PUBLIC_ROUTE_FIELDS = PUBLIC_ROUTE_FIELDS
_TIMEOUT_FIELDS = frozenset(("connect", "read", "stream_read", "write", "pool"))
```

**五个集合里有四个直接来自 `engine/llm/config_fields.py`**，只有超时字段是本地的。这就是那份"声明一次、四处派生"的设计在服务端的落点（见 [07 · LLM 集成](../subsystems/25-LLM集成.md) §2.2）。

`_PUBLIC_ROUTE_FIELDS` 用在读路径上——`_public_routes()` / `_public_models()` 按它投影，**`api_key` 自动被排除**，不需要调用方记得过滤。

### 7.4.2 写盘前再校验一次

`_validate_stored_llm()` 在 patch 应用完之后、写盘之前跑一遍**全量**校验。

为什么要两遍：patch 校验只看**这次改了什么**，但一次合法的 patch 可能和既有配置组合出一个非法状态（比如 patch 给某条路由设了一个 `timeout_profile`，而那个 profile 已经被删了）。

**"每个改动都合法"不等于"结果合法"。**

### 7.4.3 `list_relay_models` 的响应体上限

```python
_MAX_RELAY_BODY_BYTES = 5 * 1024 * 1024
```

`/api/config/llm/models` 会去打中转站的 `/v1/models`。**5 MB 上限**防的是一个返回巨大响应的中转站把服务端内存吃光。

实测提醒：**中转站列出的模型不等于能用**（见 [07 · LLM 集成](../subsystems/25-LLM集成.md) §12）。这个端点只做发现，不做可用性验证。

### 7.4.4 `_align_interactive_model`

改基线 `model` 时，`interactive` 路由如果显式写了一个旧值就会覆盖掉新基线——用户会觉得"我改了模型但没生效"。这个方法处理这类对齐。

---

### 7.5 `token_stats_service` 的入库路径

启动回填使用独立连接。`_estimate_token_counts` 在线程中预先分词，持有写锁期间只执行每批最多 128 条的 `executemany` 和提交。`infrastructure/database.py` 的 `message_write_slot()` 让同一事件循环内的前台消息写入、续跑替换和后台批次按排队顺序获得写入机会。每批提交后释放，其他进程仍由 SQLite 协调。按消息 ID 去重，重启时可继续补缺。

```mermaid
flowchart TD
    subgraph 入库["三条入库路径"]
        A["record_usage()<br/>执行事件里的 TOKEN_USAGE"] --> T1[("token_usage_events")]
        B["record_generation()<br/>每次模型调用"] --> T2[("llm_generations")]
        C["sync_from_traces()<br/>启动时从 trace 增量导入"] --> T1
        C -.->|"byte_offset"| T3[("observability_trace_cursors")]
        D["_sync_message_estimates()<br/>没有用量数据时按消息估算"] --> T1
    end
    subgraph 出库["两个查询"]
        T1 --> E["get_stats(agent_id, year)"]
        T2 --> F["get_generation_stats(year)"]
    end
    E --> API["/api/agent/token-stats"]
    F --> API
```

### 7.5.1 `local-estimate`：没有用量数据时的兜底

```python
_NON_MODEL_STAT_KEYS = frozenset({"unknown", "local-estimate"})
```

不是所有 provider 都返回用量。`_sync_message_estimates()` 用 `tiktoken` 对消息内容做本地估算，记在 `model="local-estimate"` 下。

**这两个键在按模型分组统计时被排除**——否则"local-estimate"会作为一个虚构的模型出现在成本报表里。

这又是"区分数据来源"的一个实例：估算值有用（总量还能看），但不能和真实计量混在一起。

### 7.5.2 成本计算

```python
@staticmethod
def _load_price_table() -> dict[str, dict[str, float]]: ...
def _generation_cost(...) -> ...
```

按模型的价格表算成本。价格表是本地的——**没有联网查价格**，因为价格表联网就意味着终端要在启动时打外网。

### 7.5.3 连续活跃天数

```python
@staticmethod
def _streaks(active_dates: list[date]) -> tuple[int, int]:
```

返回（当前连续天数，历史最长连续天数）。这是 `/token` 面板的一个展示项——它不是成本指标，是**使用习惯指标**。

### 7.5.4 幂等导入

`sync_from_traces()` 用两个机制保证重复运行不翻倍：

| 机制 | 作用 |
|---|---|
| `observability_trace_cursors.byte_offset` | 只读新增的字节 |
| `token_usage_events.source_key` 唯一索引 | 同一条记录插两次会被拒 |

**游标是性能优化，唯一索引是正确性保证。** 只有游标的话，一次游标写失败就会导致重复计数。

---

## 8. 仓库层

只有 3 个：

| 仓库 | 表 |
|---|---|
| `session_repo` | `sessions`、`messages`，补写自动任务回复时还访问 `auto_task_runs` |
| `agent_profile_repo` | `agent_profiles` |
| `auto_task_repo` | `auto_tasks`、`auto_task_runs` |

其余三张表（`token_usage_events`、`observability_trace_cursors`、`llm_generations`）由 `token_stats_service` 直接操作——因为它们只有一个消费方，加一层仓库是纯开销。

**不为只有一个消费方的表建仓库**，这是一个务实的取舍。

### 8.1 `session_repo` 的会话所有权与消息操作

下列两组方法处理会话归属和消息顺序。

**① 所有权在方法名里。**

```python
async def exists(self, session_id: str, agent_id: str) -> bool
async def get_owned(self, session_id: str, agent_id: str) -> dict | None
async def delete_owned(self, session_id: str, agent_id: str) -> bool
async def exists_by_id(self, session_id: str) -> bool          # ← 不带 agent_id
```

**`_owned` 后缀表示"这个查询带 `agent_id` 条件"**。这不是命名洁癖——把所有权检查编码进方法名，让"忘了校验归属"变成一个能在 review 里被看见的错误（调用了不带 `_owned` 的版本）。

`exists_by_id` 是唯一不带所有权的，用在确实不需要归属的场景。

**② 六个消息查询方法。**

```python
async def get_recent_messages(session_id, limit)      # 给引擎的短期上下文
async def get_messages(session_id, ...)               # 分页列表
async def count_messages(session_id, ...)
async def get_message(session_id, message_id)
async def get_messages_since(session_id, ...)
async def get_messages_before(session_id, ...)
```

`since` / `before` 两个方向都有，因为**压缩要向前取**（`_COMPRESS_BYTE_CAP` 边取边算字节），**恢复要向后取**。

**③ `is_current_turn` 和 `replace_interrupted_reply`** 负责校验与事务替换。续跑期间旧答复仍可读，详见 §4.7–4.8。

### 8.2 `auto_task_repo` 的租约检查

`list_due_tasks()` 在恢复过期租约后按 `next_run_at, created_at, id` 升序返回到期任务。并发名额有 4 个，未认领的任务保留到期时间。`claim_for_run()` 在同一事务中核对到期时间、认领租约、读取最新配置并预留一条运行记录。手动触发同样先核对旧租约。

`enter_run()` 在调用引擎前再次比对指令、目录、启用状态、计划和租约。若不一致，释放尚未执行的预留。`renew_lease()` 和 `finish_task()` 都要求匹配租约标识。收尾时按最新计划与重试上限计算下一次时间，写回时核对读取快照，冲突后最多尝试三次。连续冲突保留当前计划，等租约恢复。修改计划或指令会取消过时的重试，冲突的并发更新返回 409。恢复策略见 §5.6。

---

## 9. 启动与关闭

`lifespan` 先独占数据目录。常驻模式等实例身份与接口通过校验后，再调用 `_prepare_runtime()` 初始化令牌和数据库，处理失效的临时会话，加载身份配置并恢复中断记录。确认完成后，调度器和使用独立连接的用量统计回填并行运行。普通临时服务直接初始化。

### 9.1 关闭顺序

`_activate_runtime()` 按依赖顺序向 `AsyncExitStack` 登记清理操作。`_shutdown_runtime()` 先等待可能仍在初始化的协程结束，再逆序清理。

1. 取消并等待调度器和统计回填。调度器也会等待轮询、记忆维护与维护服务的清理。
2. 移除默认用量记录回调，取消并等待后台自动任务。
3. 调用 `MemoryMaintenanceService.cancel_background_tasks()`，仅清理当前 profile 下的会话记忆编译和 Dream。已开始的文件写入会在释放锁之前完成。未完成标记留给下次轮询。
4. 关闭共享模型客户端，封存审计链头，关闭数据库。最后释放数据目录，允许新实例接管。依赖关系见[系统架构](../architecture/10-系统架构.md) §8.1，审计链头的作用见 [Common 基础设施](40-Common.md) §6.10。

`finish_cleanup()` 在重复取消时也会等待同一项清理操作完成。调度器异常退出不会跳过其他清理步骤。

### 9.2 启动的两处 best-effort

启动段有两步失败了也继续：

```python
try:
    state_store = RunStateStore(...)
    recovered = state_store.recover_interrupted()
    _reconcile_startup_observability(state_store, recovered_run_ids=recovered)
except (RunStateError, OSError):
    logger.warning("failed to recover interrupted runs during startup", exc_info=True)

try:
    await TokenStatsService().sync_from_traces()
except Exception:
    logger.warning("failed to sync token statistics during startup", exc_info=True)
```

| 步骤 | 失败了会怎样 | 为什么不阻断启动 |
|---|---|---|
| 恢复中断的 run | 那些 run 保持"运行中"状态，不可续跑 | 是**历史数据**的问题，不该让新会话也用不了 |
| 同步 token 统计 | 统计数字暂时不准 | 纯观测数据，不影响任何功能 |

而前面三步（本地令牌、数据库、身份目录）**没有** try——它们失败了服务就该起不来。这条分界很清楚：**功能依赖必须成功，历史数据修复和观测可以失败**。

注意两个 `except` 的宽度不同：恢复用 `(RunStateError, OSError)`（预期内的失败），统计用 `Exception`（更宽）。这和 [10 · 可观测性与诊断](../subsystems/27-可观测性.md) §2.2 的纪律一致——越是"纯观测"的东西，捕获得越宽，因为它绝不该影响主流程。

### 9.3 CORS 只放行本地

```python
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)
```

用 `allow_origin_regex` 而不是 `allow_origins=["*"]`，正则把来源限定为 `localhost` 或 `127.0.0.1`，端口任意。这是 local-first 定位的直接体现：服务只服务本机，一个网页（哪怕用户被诱导打开）无法从别的域发起跨源请求。

正则里三个细节：`^` 和 `$` 锚定两端（不加的话 `evil-localhost.com` 会匹配）、`127\.0\.0\.1` 的点做了转义（不转义时 `.` 匹配任意字符，`127x0x0x1` 也能过）、端口部分 `(:\d+)?` 可选。

`allow_headers` 只列了三个必需的——`Authorization` 用于本地令牌鉴权（见 §3），另两个是常规内容协商。不用 `["*"]` 是同样的收紧思路。

---

## 10. `/api/health` 与启动确认

**可选登录服务。** `infrastructure/login_service.py` 只处理当前用户的注册。macOS 的 `~/Library/LaunchAgents/io.opensmith.daemon.plist` 设置 `RunAtLoad` 和 `KeepAlive.SuccessfulExit=false`。Linux 的 `$XDG_CONFIG_HOME/systemd/user/io.opensmith.daemon.service` 使用 `Restart=on-failure`，配置根目录默认为 `~/.config`。两端均由系统直接监管前台工作进程，进程异常退出后的重启间隔设为 15 秒。Linux 额外限制 120 秒内最多 5 次启动。

首次 `enable` 检查端口和已有服务，登记绝对路径，用 `daemon/login.sha256` 保存注册文件路径及内容的摘要。管理器或就绪检查失败时尝试回滚新注册。校验不匹配时不改动注册文件。`stop` 正常关闭后撤下本次会话中的服务，保留下次登录的注册。`disable` 同时删除已核实归属的注册。日常管理见[快速上手](../guide/02-快速上手.md)。

`installed()` 验证文件与回执。`status` 分别报告进程、注册、系统登录策略和管理器的加载或激活状态。macOS 查询 `launchctl print-disabled` 和 `print`，Linux 查询 `systemctl --user is-enabled` 和 `show`。无法确认时提示 `unknown`。手动 `start` 或 `restart` 保留登录策略，只有 `enable` 尝试修复已被关闭的自启。

已暂停的服务重新启动前会预检端口。若就绪失败，控制器尝试撤销本次发起的激活。已有服务正在重试时只观察，不主动中断，并提示可用 `stop` 取消重试。停用超时或回执不匹配时保留注册并提示核实原路径、状态和重试方式。

**运行权与端口分离。** 普通启动和常驻启动都通过 `main.py::lifespan` 在数据根目录上申请非阻塞独占锁（`infrastructure/runtime_ownership.py`）。只有持有者可以初始化认证、打开数据库、恢复中断任务和启动调度器。退出时，即使调度器报错也要等统计回填清理完毕，再关闭客户端、审计链和数据库，最后释放目录锁。生命周期协程收到重复取消时，仍然等待同一项清理任务完成，再向调用方传递取消或清理错误。主连接与回填连接的目录初始化在工作线程中执行，取消等待不会停止已经开始的文件写入；退出路径会等该线程完成。竞争失败者不能执行持有者的清理代码。旧版本没有此保护，升级时应先退出旧后端。

```python
return {
    "status": status,
    "scheduler": scheduler,
    "version": "0.2.0",
    "started_at": _STARTED_AT,
    "stale": _running_stale_code(),
    "nonce": os.environ.get("SMITH_SERVER_NONCE") or None,
}
```

新守护进程在 `starting` 时已占有数据目录，但仅支持健康探测和 OpenAPI 等启动检查。业务请求在认证前返回 503，避免创建令牌。只有终端或系统服务的校验进程确认后才初始化认证和数据库、恢复中断任务。初始化成功并回执后才切换到 `ok`、启动调度与统计回填。初始化失败会向控制器报错并释放运行权。普通临时后端仍在启动时直接初始化。

`/api/health` 区分 HTTP 可达和调度器存活。正常运行时为 `ok` / `running`；调度器意外抛错、返回、取消时为 `degraded` / `failed`、`exited`、`cancelled`。接口不返回异常原文。启动交接与按计划停机分别报告 `starting` 和 `stopping`。单次轮询异常不等同于调度器退出。协程还在运行时也会检查轮询与维护进度（见 §6）；`running` 不保证每项任务都成功。

另两个字段用于判断代码版本和进程身份：

> 两个独立的启动器关注点，都是必需的：`stale` 告诉一个 shell 它的 server 正在跑比工作树更旧的代码，`nonce` 回显启动器提供的值，这样一个 shell 能把自己的进程和一个赢得同一个端口的外来进程区分开。缺失（手工启动的 server）→ null，启动器视为"不是我的"。

### 10.1 `stale` 解决的是什么问题

docstring 描述了一个很具体的开发体验问题：

> uvicorn imports each module once; editing the file afterwards changes nothing until a restart. A shell that only probes the API shape **cannot see that** — every route still exists — so **a fix could sit on disk for hours while the running server kept serving the code it started with**.

改了代码但没重启，服务器还在跑旧版本。这件事**从外部完全看不出来**：

- 所有路由都在
- 版本号没变（它是硬编码的）
- 请求都正常返回

于是你改了一行代码，反复测试，反复看到旧行为，怀疑自己的修改没生效、怀疑逻辑写错了——真正的原因只是进程没重启。`stale` 字段把这个不可见的状态变成一个布尔值。

实现是比对**已加载模块**的文件 mtime 与进程启动时间：

```python
for module in list(sys.modules.values()):
    path = getattr(module, "__file__", None)
    if not path or not path.startswith(_REPO_ROOT):
        continue
    if _VENDORED.search(path):
        continue
    if os.path.getmtime(path) > _STARTED_AT:
        return True
```

只看 `sys.modules` 里已导入的——docstring 说 "which is exactly the code in memory"。没被导入的文件改了也不影响当前进程行为，不该报 stale。

### 10.2 为什么要排除 vendored 路径

```python
_VENDORED = re.compile(r"[/\\](?:\.venv|site-packages|node_modules)[/\\]")
```

```python
# The virtualenv lives inside the repo, so a prefix match alone counts
# every third-party package as our own source: `uv sync` touching a
# dependency would then read as "the working tree moved on", and the
# shell would abandon a perfectly current server.
```

这是个真实踩过的坑。虚拟环境 `.venv/` 就在仓库目录**里面**，所以 `path.startswith(_REPO_ROOT)` 会把每一个第三方包都算成"我们自己的源码"。

后果：跑一次 `uv sync`（哪怕只是重新安装了一个依赖），几百个 site-packages 文件的 mtime 被更新 → `stale` 变成 `true` → shell 判定"服务器在跑旧代码"→ **杀掉一个完全正确的服务器并重启**。用户看到的是"每次 uv sync 之后 shell 都要重启一遍后端"，而完全不知道为什么。

正则同时匹配 `/` 和 `\`（`[/\\]`）以兼容 Windows 路径，且两端都要有分隔符——避免一个叫 `my-node_modules-helper.py` 的文件被误伤。

`OSError` 被静默跳过：

```python
except OSError:
    # A deleted or unreadable module file says nothing about staleness.
    continue
```

文件被删或读不了，说明不了任何关于"代码是否陈旧"的事情。当成"不陈旧"处理是保守的选择——误报 stale 会导致不必要的重启，比漏报代价更大。

### 10.3 `nonce` 解决的是端口竞争

`stale` 和 `nonce` 是**两个独立的问题**，注释强调 "both required"。

nonce 处理的是启动竞争：shell 启动后端时会设一个环境变量 `SMITH_SERVER_NONCE`，服务器把它回显在 health 响应里。

```mermaid
flowchart TD
    A["shell 启动后端<br/>SMITH_SERVER_NONCE=abc123"] --> B["探测 :8140/api/health"]
    B --> C{"nonce 是什么"}
    C -->|"abc123"| D["✓ 是我启动的那个"]
    C -->|"其他值"| E["✗ 别人的 server<br/>赢得了这个端口"]
    C -->|"null"| F["✗ 手工启动的<br/>视为「不是我的」"]

    style D fill:#e8f5e9
    style E fill:#ffcdd2
    style F fill:#fff3cd
```

两个 Shell 同时尝试绑定默认端口 8140 时，只有一个能成功。启动器核对 nonce，避免将另一个进程的响应误认作自己的子进程就绪。

`or None` 那一段让手工启动的服务器（没设环境变量）返回 `null` 而不是空字符串——启动器把 `null` 当成"不是我的"，于是不会去管理一个用户自己起的服务器。这个默认方向是对的：**宁可不管，也不要误杀用户手动启动的进程**。

---

### 10.4 端点计数的口径

§2 的全表列了 34 个路由端点，加 `/api/health` 共 35 个。这个数字值得说明口径，因为旧文档里写的是 52。

计数标准是 `server/app/routers/` 下的 `@router.<method>` 装饰器数量：

```bash
grep -rhoE '@router\.(get|post|put|patch|delete)' server/app/routers/*.py | wc -l
# → 34
```

`/api/health` 定义在 `main.py` 上（`@app.get`）而不是 router 里，所以单独算。旧文档的 52 大概率是把 schema 里的模型数、或者路由与其 HTTP 方法变体重复计入了——这正是 `CLAUDE.md` 那条"按消费方的判据计数，不要按目录列表计数"的由来。同一条纪律在技能计数（按 `SKILL.md` 而非目录数）和工具计数（按 `TOOL_META` + `execute` 而非 `.py` 文件数）上同样适用。

---

## 11. 参数速查

| 参数 | 值 | 位置 |
|---|---|---|
| 路由端点 | 34（agent 31 + config 3） | `routers/` |
| 免鉴权端点 | 1（`/api/health`） | `main.py` |
| Token 长度 | `token_urlsafe(32)` | `auth.py` |
| Token 文件权限 | `0o600` | `auth.py` |
| CORS 允许来源 | localhost / 127.0.0.1 | `main.py` |
| 会话锁表上限 | 64 | `session_service.py` |
| 历史消息上限 | 40 | `session_service.py` |
| 压缩条数上限 | 50 000 | `session_service.py` |
| 压缩字节上限 | 20 MB | `session_service.py` |
| 并发自动任务 | 4 | `auto_task_service.py` |
| 自动任务超时 | 1800 秒 | `auto_task_service.py` |
| 租约续期间隔 | 60 秒 | `auto_task_service.py` |
| 租约续期重试 | 3 | `auto_task_service.py` |
| 错误文本上限 | 500 字符 | `auto_task_service.py` |
| 调度器 tick | 60 秒 | `scheduler.py` |
| interval 最小值 | 60 秒 | `schemas/auto_task.py` |
| `max_retries` 上限 | 10 | `schemas/auto_task.py` |
| SQLite 表 | 8 | `infrastructure/schema.py` |
| 仓库 | 3 | `infrastructure/repositories/` |
| Service | 13 | `services/` |

---

## 12. 设计取舍

**① 路由极薄。** `agent.py` 的 42 个端点委托服务执行业务逻辑，复用服务时不依赖 HTTP 请求。

**② 不为单消费方的表建仓库。** 三张表直接在 service 里操作。少一层间接，代价是这三张表的 SQL 散在 service 里。

**③ 并发控制全部用 asyncio 原语 + SQLite 列。** 没有 Redis、没有 Celery。四个并发常量（4/1800/60/3）就是全部的并发模型。

**④ 每一处并发都有注释解释竞态。** 会话锁的引用计数、自动任务的槽预留、`_BACKGROUND_RUNS` 的模块级作用域——三处都写清了"不这么做会发生什么"。

**⑤ 崩溃恢复要覆盖快速重启。** 启动时尚未到期的租约会在之后的轮询中再次检查，避免中断的任务一直显示运行中。

**⑥ 错误文本落库前脱敏。** 因为它会被 API 返回给任何已鉴权的调用方。

---

## 12.1 这一层反复出现的五条手法

`server/` 6 100 行里，同样的处理方式在不同 service 之间重复出现。它们构成了这一层的"默认写法"：

**① 开始执行前先校验。** `prepare_resume_run` 与 `prepare_stream_message` 在返回生成器前检查请求，确保在启动 SSE 之前能返回准确的 HTTP 错误码。配置写盘前也会校验更新。

**② 失败时保留已有成果。** 续跑失败保留旧回复（§4.8），拒绝旧运行时保留后续对话。文件撤销可能部分成功，每个文件都有独立结果。

**③ 归属校验放在仓库层而非路由层。** `get_owned` / `_owned` 后缀的方法（§8.1）让每一条数据访问路径都必须带上 `agent_id`。路由层的检查会被新增端点绕过，仓库层的则是必经之地。这是把安全约束放在**收敛点**而不是**入口点**。

**④ 非法输入在最早的边界拒绝。** cron 表达式在保存时校验（§6.2），而不是等调度器发现它永不触发；配置字段在写盘前校验（§7.4），而不是等加载时报错。**越晚发现，症状离原因越远**——一个永不执行的定时任务，用户会以为是调度器坏了。

**⑤ 后台任务要有超时、租约和归还。** 自动任务的四道防线（§5）——并发上限、槽位预留、租约续期、超时释放——针对的是同一件事：**没有请求生命周期兜底的代码**。一个卡住的 HTTP 请求最终会被客户端断开，而一个脱离的后台 run 不会，必须自己管理自己的边界。

第⑤条也解释了 §9.1 那个关闭顺序：脱离的 run 比启动它的一切都活得久，所以关闭时要专门排空它们。

这五条里，①②在 [12 · MCP 集成](../subsystems/26-MCP集成.md) 的连接池同样成立（先建后拆、失败不缓存），④⑤是这一层特有的——因为只有它同时面对外部请求和长时后台任务。

### 12.2 改这一层之前先问三个问题

**① 这个改动会不会在 SSE 流打开之后才发现错误？** 流一旦开始，客户端已经在读，返回不了 HTTP 错误码了。任何新增的校验都要放进 `prepare_*` 系列函数里，而不是流的生成器内部。`prepare_stream_message_validates_before_returning_a_generator` 这个测试就是为此存在的。

**② 这个改动会不会让失败路径留下半成品？** 尤其注意提前删除、提前写库、提前占用资源。判断标准很简单：**如果这一步之后的任何一步失败，用户的状态会不会比操作前更糟？** 会的话就要推迟这一步，或者补上回滚。

**③ 这个改动涉及后台任务吗？** 是的话，四件事一个都不能少：并发上限、超时、失败记账、关闭时排空。少任何一个，症状都是"偶尔有任务卡住/丢失/重复"——最难复现也最难排查的一类问题。

三个问题分别对应 §4.7、§4.8、§5 三节，也对应 `test_session_service.py`（31 个）和 `test_auto_task_service.py`（19 个）这两个最大的测试文件。改动落地前把这两个文件跑绿是最低要求。

还有一条不在问题清单里但同样要守：**路由层不要长胖**。`server/app/routers/` 的职责只有三件——取参数、调 service、返回结果。一旦开始出现条件分支、数据组装或跨 service 的编排，那段逻辑就该下沉到 service 层。理由不是洁癖：路由函数是唯一无法被复用的一层（它绑定在 HTTP 方法和路径上），逻辑留在那里意味着自动任务、续跑、CLI 这些非 HTTP 入口都用不到它，只能各自复制一份。§13.2 里那些自动任务测试之所以能直接调 service，正是因为逻辑没有卡在路由里。反过来说，一个只能通过 HTTP 客户端测试的功能，往往说明它的逻辑放错了层——测试写起来别扭通常是分层出了问题的第一个信号，而不是测试工具不好用。

---

## 13. 测试锁住了什么

`server/tests/` 收集 39 个测试文件、517 项用例，其中 5 项真实模型冒烟测试需要主动启用。

### 13.1 续跑、撤销与项目边界

| 文件 | 验证内容 |
|---|---|
| `test_continuity.py` | 两个项目、短 ID 冲突、目录变化、旧记录、限流、断连、数据库回滚与成功重试、文件变化后验证结果失效 |
| `test_session_service.py` | 续跑身份、可见文本和草稿、取消时保存、流开始前的校验 |
| `test_steering_api.py` | 中途补充不会被当成新用户轮次 |
| `test_token_stats_service.py` | 估算去重、中断后重试和回填期间的前台写入 |

测试通过临时目录和数据库验证文件内容、运行状态与实际对话行。

### 13.2 自动任务：并发防线的逐条验证

| 测试 | 对应 §5 的哪一道 |
|---|---|
| **`concurrent_starts_respect_the_cap_without_a_toctou_window`** | 预留槽（§5.1）——名字直接点出防的是 TOCTOU |
| `reserved_slots_drain_when_starts_are_cancelled` | 预留的槽在启动被取消时要归还 |
| `manual_trigger_respects_the_concurrency_cap` | 手动触发也受并发上限约束 |
| `auto_task_renews_its_lease_while_the_engine_is_running` | 租约续期（§5.3） |
| **`completed_run_is_recorded_completed_when_the_lease_is_lost`** | **租约丢了也要正确记账** |
| `failed_run_is_recorded_before_the_lease_is_released` | 记账在释放租约**之前** |
| `completed_run_survives_a_finish_task_exception` | 收尾抛异常不能让结果丢失 |
| `hung_engine_run_times_out_and_releases_the_slot` | 卡死的 run 要超时并归还槽位 |
| `trigger_returns_while_the_engine_turn_is_still_running` | 触发立即返回，不等 run 结束 |
| `scheduler_tick_starts_due_tasks_without_waiting_for_them` | 调度 tick 不阻塞在任务上 |

`test_auto_task_recovery.py` 的 23 项用例使用真实 SQLite，覆盖时钟跳跃、写入中断、回复补写、事务回滚、配置竞态、旧库迁移和高频调度，见 §5.6。

调度相关的两条：

| 测试 | 行为 |
|---|---|
| **`success_schedules_next_run_from_completion_not_start`** | 下次执行从**完成时刻**算，不是开始时刻 |
| `schedule_edited_mid_run_takes_effect_on_completion` | 完成时按最新配置排期，读取后再编辑由条件写入和重读保护 |

第一条避免了一个漂移问题：如果从开始时刻算，一个执行时间超过间隔的任务会立刻触发下一次，最终排队堆积。从完成时刻算保证两次执行之间至少间隔一个周期。

`auto_task_writes_reject_a_trigger_the_scheduler_can_never_fire` 则把 §6.2 的 cron 校验和写入路径连了起来——一个永远不会触发的表达式在**保存时**就被拒绝，而不是保存成功后任务再也不执行。

### 13.3 鉴权与所有权

`test_auth.py` 的 9 项用例覆盖本地令牌、统计回填和启动时的任务恢复。下面两项服务测试分别检查会话和自动任务的归属。

- `list_messages_rejects_a_session_not_owned_by_the_agent`
- `auto_task_mutations_reject_a_task_owned_by_another_agent`

对应 §8.1 那组 `_owned` 后缀的仓库方法——**每一个跨 agent 的读写都要过一次归属校验**，而不是只在路由层查一次。这是纵深防御：路由层的检查可能被新加的端点绕过，仓库层的 `get_owned` 则是所有路径的必经之地。

### 13.4 冒烟与回归

`test_e2e_smoke.py` 用真实模型运行写入、编辑、无需工具的问答、读取和追加 5 个场景。测试检查工作目录中的文件变化和工具调用记录，并限制每个场景的调用次数。设置 `AGENT_SMITH_E2E=1` 才会执行，可能产生费用。

`test_daemon.py` 的 32 项用例检查常驻服务的启动、复用、停止、日志和故障处理。`test_runtime_ownership.py` 的 16 项用例检查数据目录独占、启动确认与退出清理。`test_scheduler.py` 的 43 项用例覆盖独立调度、维护冷却、时钟回拨、项目隔离、目录替换、取消清理、告警和恢复。

`test_login_service.py` 的 61 项用例使用隔离目录和模拟的用户服务管理器检查注册、回滚、授权回执和正常停机。`test_daemon_scheduling.py` 用真实后端、SQLite 和离线模型验证控制器退出后的调度与重启。

`test_health_nonce.py` 的 3 项用例检查 §10.3 的启动标识。`test_session_schema.py` 和 `test_schema_identity.py` 分别检查工作目录校验和已有会话的身份绑定迁移。

---

## 14. 接下来

| 想深入 | 读 |
|---|---|
| 可观测的 7 个端点返回什么 | [10 · 可观测性与诊断](../subsystems/27-可观测性.md) |
| 引擎怎么被装配 | [03 · 架构总览](../architecture/10-系统架构.md) §2 |
| Shell 怎么消费这些端点 | [11 · Shell 终端 UI](44-Shell.md) |
| 配置校验的字段派生 | [07 · LLM 集成](../subsystems/25-LLM集成.md) §2.2 |
| cron 语法与租约 | [02 · 快速上手](../guide/02-快速上手.md) §13 |
