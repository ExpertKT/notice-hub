# 开发者核心手册

面向维护主线源码的开发者。本文记录当前代码路径与可验证边界；工作树可能包含未提交改动，引用行号以本次只读检查的工作树为准，不代表这些改动已验收或已进入 HEAD。

相关文档：[架构概览](architecture.md) · [配置参考](config.md)。本文补充代码调用链，不替代用户操作说明。

## 模块边界与责任

| 层/模块 | 责任与边界 | 入口证据 |
| --- | --- | --- |
| `noticehub/bootstrap/` | 读取设置、建目录/日志、装配服务，并实现 CLI 命令入口。 | `noticehub/bootstrap/cli.py:35-43` |
| `noticehub/domain/`、`noticehub/ports/` | 领域规则与接口边界；架构页描述它们承载不依赖 IO 的逻辑。具体能力以当前各实现为准。 | [架构概览](architecture.md)「noticehub/ 里的分层」 |
| `noticehub/receivers/`、`noticehub/adapters/qq/` | 多来源接入：OneBot HTTP 上报，以及微信、钉钉、学习通本地读取器；OneBot 协议解析由 QQ adapter 协助。 | `noticehub/delivery/service.py:27-47, 134-136` |
| `noticehub/application/ingest.py` | 消息接入用例：校验、白名单过滤、持久化，再触发规则。 | `noticehub/application/ingest.py:10-73` |
| `noticehub/application/schedule.py` | 每轮调度、批次筛选、摘要/投递决策、重试与待办同步编排。 | `noticehub/application/schedule.py:83-195, 201-297` |
| `noticehub/ingest/` | 摘要构建、内容筛选及事件要素提取。`core.py` 提供共用文本分析，`summarizer.py` 编排候选排序、条数上限与可选模型精炼。 | `noticehub/ingest/core.py`、`noticehub/ingest/summarizer.py` |
| `noticehub/infrastructure/sqlite/store.py` | SQLite 持久化、schema 初始化/迁移及审计文件路径。 | `noticehub/infrastructure/sqlite/store.py:386-424` |
| `noticehub/delivery/` | `DigestService` 汇合接入、调度、推送与 Web 生命周期；push 模块构造各推送通道。 | `noticehub/delivery/service.py:104-159`; `noticehub/delivery/push.py:338-371` |
| `noticehub/web/` | 服务内网页与 HTTP API，由 `TaskWebServer` 提供。 | `noticehub/delivery/service.py:45, 132, 429-432` |

这是事实地图，不是严格的依赖倒置证明：例如 `DigestService` 直接持有 Store、接收器、推送管理器、Web 服务及多种 reader；新增调用链时请沿实际导入和调用核实，勿仅凭目录名判断依赖方向。

## 主运行装配与生命周期

1. CLI 的 `build_service(settings)` 调用 `ensure_dirs`、设置日志并创建 `DigestService`：`noticehub/bootstrap/cli.py:35-43`。
2. 常驻命令 `command_run` 获取 `data/service.lock`；若锁被占用返回 3，否则运行 `service.run_forever`，退出时关闭锁：`noticehub/bootstrap/cli.py:46-63`。
3. `run_forever` 将轮询间隔限定为至少 5 秒，启动服务后循环等待并调用 tick；轮次异常被记录，循环继续，退出时执行 stop：`noticehub/delivery/service.py:542-560`。
4. `DigestService.start` 启动可用的消息接收、后台读取器、Web 等组件；具体组件的启动失败处理应以 `service.py:322-461` 和各 reader 实现为准。`stop` 负责停止后台线程/组件：`service.py:463` 起。
5. `tick` 委托 `application.schedule.tick`：`service.py:563-565`。CLI 的一次性 `tick` 也可选择先启动 bot、跑一轮、再停止：`bootstrap/cli.py:66-76`。

## 消息到摘要、待办与推送

```text
OneBot / 本地 reader
  → DigestService.on_message
  → application.ingest.accept_message
  → Store.insert_message + 规则处理
  → application.schedule.tick
  → summarizer.build_digest / 事件与待办同步
  → DigestService._publish
  → Store 归档、任务同步、push 通道
  → Web/API 与外部推送
```

主路径要点：

- OneBot HTTP body 上限为 4 MiB；请求体、JSON 与令牌错误分别返回错误响应。非环回监听但未配置 token 会拒绝启动；这是接入安全边界，不是普通配置建议。证据：`noticehub/receivers/receiver.py:26, 89-112, 224-258`。
- `OneBotReceiver.handle_payload` 先解析普通消息并检查群白名单，再调用正文入库入口；只有新增入库成功才派发附件，拒收、重复或入库失败均不派发。群文件上传通知（`notice`）走独立附件分支。附件解析或入队异常只记日志，不改变已完成的正文入库：`noticehub/receivers/receiver.py:184-235`。
- `accept_message` 丢弃无效消息 ID 与不允许来源；只有新消息写库成功后才执行规则。持久化失败返回 false；规则异常被记录，不向接收器传播：`noticehub/application/ingest.py:10-73, 76-132`。
- `schedule.tick` 取得待处理消息批次，生成摘要；紧急通知可先发，即时群可立即发，普通群依窗口等待；push gate 未开放时暂存/重试。空摘要静默归档并标记已处理：`noticehub/application/schedule.py:83-195`。
- `build_digest` 执行候选判断和排序，最多取 `settings.max_items`（缺省 30）条；超限会记日志说明省略数。模型精炼可用时调用，失败走本地规则回退；之后生成摘要对象：`noticehub/ingest/summarizer.py:607-670`。
- `_publish` 是内部投递入口：摘要归档并标消息已处理后同步待办，再发送推送。待办同步失败会记录异常，但摘要仍继续投递；日志提示可用 `import_existing_tasks` 补建任务。没有通道时仍归档，不代表外部已送达：`noticehub/delivery/service.py:596-699`。
- `build_pushers` 按设置创建 QQ、WxPusher、ServerChan、PushPlus、Webhook 通道；QQ 私聊需要 bot 和事件循环。非 QQ 通道在无 tier-0 主通道时承担主通道；多个通道并存时按 tier 排序：`noticehub/delivery/push.py:338-371`。

## 存储与配置边界

`Store` 初始化时创建数据库父目录，并把消息/摘要审计文件放在同目录；连接设置 SQLite `timeout=15`、WAL 与外键，事务正常退出提交，异常回滚：`noticehub/infrastructure/sqlite/store.py:386-407`。启动时先检查存储 schema 版本，再执行 schema、列迁移并写入版本：`:409-424`。不要将 WAL、迁移或审计副作用误当成只读查询。

设置的键名、默认值、旧前缀兼容与配置来源以[配置参考](config.md)为准。其章节索引：群与来源、AI 摘要、推送、调度、QQ/NapCat、数据/附件/Web、托管与开机启动、改完不生效：`config.md:7-126`。涉及配置变更时，先追到读取与实际消费者，避免只改 UI 或文档。

## 故障与预算边界

| 边界 | 当前可证实行为 | 维护提示 |
| --- | --- | --- |
| 常驻调度 | 单轮异常会记录并继续主循环；轮询间隔下限 5 秒。 | “进程还在”不等价于消息链路正常；需要查看 health、日志与数据流的实际结果。`service.py:542-560` |
| OneBot 输入 | 请求体最大 4 MiB；尺寸/JSON/鉴权失败有对应 HTTP 错误。 | 不放宽边界来掩盖上游格式或令牌错误。`receiver.py:26, 89-112` |
| OneBot 暴露面 | 非环回地址无令牌时拒绝启动；环回空令牌保留历史放行行为。 | 对外监听必须核对 token 与 listener 地址。`receiver.py:224-246` |
| 摘要规模 | `max_items` 默认 30，超过仅处理排序后前 N 项并记录省略数量。 | 单批不是无限吞吐；排查漏项时先检查上限及 backlog。`summarizer.py:636-640` |
| 模型依赖 | 摘要精炼/事件抽取存在本地规则回退；事件模型总预算常量为 20 秒。 | 回退可保障部分路径继续，但不证明模型能力结果等价。`schedule.py:198-297`; `summarizer.py:607-670` |
| 待办同步 | 同步异常可与摘要推送解耦，提供历史摘要补建入口。 | 查“摘要有了、待办没了”时检查同步错误与 `import_existing_tasks`，不要误判整批未投递。`service.py:657-663` |
| 数据库 | SQLite 单次连接 timeout 15 秒，使用 WAL 与事务回滚。 | schema 与兼容性问题须基于 Store 迁移路径判断；本文未实测并发容量或恢复时长。`store.py:396-407` |

本文不宣称有未在以上源码中验证的吞吐量、可用性 SLA、模型准确率、恢复时间或容量指标。

## Runtime View：代表运行时场景（源码核对，非本机实测）

### 场景 A：常驻进程启动与单轮调度（源码核对）

`noticehub/bootstrap/cli.py:35-63` 负责从设置装配 `DigestService`、取得 `data/service.lock` 并进入常驻循环；锁被占用时返回 3。`DigestService.run_forever` 在 `noticehub/delivery/service.py:543-560` 将轮询间隔限制为至少 5 秒，启动后反复调用 `tick`，单轮异常只记录日志并继续，退出路径执行 `stop`。每轮进入 `noticehub/delivery/service.py:559-561`，再转到 `noticehub/application/schedule.py:83-195`。

一次 `tick` 的主要顺序是：更新 `last_tick_at`，处理补采状态，读取待处理消息，必要时等待窗口或直接构建摘要；摘要产生后调用 `_publish`。调度代码在 `noticehub/application/schedule.py:83-179`，不是所有批次都会立即推送：窗口、即时群、紧急级别和 push gate 会改变分支。空摘要会被标记处理而不发送，不能把“本轮无推送”解释为服务故障。

### 场景 B：消息进入、持久化、规则与附件（源码核对）

OneBot 接收器先在 `noticehub/receivers/receiver.py:140-156` 检查请求体、JSON 与令牌，再在 `noticehub/receivers/receiver.py:184-235` 依次解析普通消息、检查群白名单并调用 `on_message` 入库；只有 `inserted=True` 才派附件。入库失败返回 500，附件数为 0；其它拒收或重复也不派附件。群文件上传通知（`notice`）走独立附件分支，附件入队失败只记录日志。`DigestService.on_message` 位于 `noticehub/delivery/service.py:229-245`，调用 `noticehub/application/ingest.py:10-73,76-132` 的 `accept_message`；无效消息 ID、来源过滤和重复消息在写库前后分别处理，规则异常不向接收器传播。消息成功入库后由后续 `schedule.tick` 消费，而非在接收 HTTP 请求中同步生成摘要。

附件图片不外发：`image_text` 在本地读取字节后调用 `image_bytes_text`，空、非空图片都返回空串；非空图片的隐私提示只写日志，不调用模型或 HTTP，也不生成识别文字消息。原图是否留存由附件下载与留存流程另行决定。源码见 `noticehub/ingest/attachments.py:1066-1075`；`tests/test_attachments.py:976-994` 断言返回空串与 `urlopen` 零调用，非空图片还断言日志提示；本轮未执行这两条用例。

### 场景 C：摘要、事件抽取与模型降级（源码核对）

摘要候选和排序在 `noticehub/ingest/summarizer.py:607-670`；默认最多使用 `max_items`（当前默认 30），模型精炼失败走本地规则结果。事件抽取的纯规则入口为 `noticehub/ingest/event_extract.py:446-616`；模型补位入口为 `:803-918`，首答异常只影响当前条目的事件字段。坏条目修复在 `:980-1067`，修复失败不连累首答结果；`merge_model_events` 在 `:1084-1159` 负责合并与去重。事件模型预算与错误账本由 `noticehub/delivery/service.py:752-805,1427-1448` 暴露给状态页。

### 场景 D：任务裁决与确定性护栏（源码核对）

任务裁决是可选的 StateGraph：`noticehub/application/task_verdict.py:276-287` 定义状态，`:287-339` 检索与模型调用，`:341-406` 完成 decide 及异常降级，`:408-433` 组装 `retrieve → decide → guard → END` 图，`:435-490` 检查模型门、预算和 LangGraph 缺失场景。模型不可用、预算耗尽、网络/坏 JSON 或图执行异常统一回落到 `arm_a`，并把 `reason/error` 留在 verdict 中；`guard`（`:110-142`）只收紧已有任务的动作，不把 `new` 擅自改成其它动作。调度侧在 `noticehub/application/schedule.py:201-297` 调用 `decide_verdict` 再 `apply_verdict`，单条判定失败不应中断整批推送。

### 场景 E：归档、待办同步、投递与重试（源码核对）

`DigestService._publish` 位于 `noticehub/delivery/service.py:597-699`：先归档摘要并标记消息，再同步任务，最后交给推送通道；任务同步失败只记录异常，摘要仍可继续投递。挂起投递由 `:_retry`（`:702-724`）处理。通道由 `noticehub/delivery/push.py:338-371` 按设置构造并按 tier 排序；没有通道时仍会归档，不能把归档成功当作外部送达成功。

外部调用重试集中在 `noticehub/platform/retry.py:48-128`。仅 408、409、425、429、500、502、503、504 及网络/超时类错误默认值得重试；指数退避带加性随机抖动，最后一次异常原样抛出。维护时不要在各调用点另写一套重试判断，否则会产生不同的重试语义。

## Runtime View：Web/API 与配置写入

设置域的边界在 `noticehub/web/settings_api.py:1-5`：它只负责 payload 校验、写入 `.env` 和热更新当前 `Settings`，HTTP 路由与响应仍由 `webapp` Handler 负责。请求体上限为 `64 * 1024`（`:39,298-311`）；推送设置在 `:94-127` 做类型、数量、URL 校验并构造待写映射；LLM 设置在 `:162-216` 校验并构造更新。HTTP Handler 在 `:298-379` 负责 JSON 对象与长度检查、拒绝混合设置域、按域调用保存方法并转译异常；响应中的模型密钥状态脱敏（`:143-159`）。更新缓存失效必须走 `server.state_lock`（`:51-59`），不要重新引入另一把锁读改写同一状态文件。

## Runtime View：存储、并发与可观测性

`Store` 的公开方法遵循“一方法一连接一事务”，证据在 `noticehub/infrastructure/sqlite/store.py:386-410`；连接初始化和 WAL/外键/15 秒 timeout 在 `:397-410`，schema 检查、列迁移与版本写入在 `:412-429`。表结构及索引集中在 `:46-167`。损坏库会先隔离，且隔离不完整时拒绝新建覆盖（`:465-505`），避免把原数据再覆盖掉。并发问题优先查 SQLite busy/事务边界，不要引入共享连接池改变既有契约。

Tracing 为可选的 stdlib JSONL：`noticehub/platform/tracing.py:40-45` 配置，`:90-132` 记录 span 与父子关系；线程池 worker 需在 `:61-67` 用 `bind_parent` 显式接父 run_id。落盘失败只 warning 且不改变业务控制流（`:70-88`）；离线聚合在 `:165-202`，会丢弃坏行、非数字和非法时间区间，并输出 count/mean/p50/p95/max/failed/failure_rate。故障定位顺序应是 health/status → 日志 → tracing → Store 数据，而不是只看进程是否存在。

## 版本差异与未验证边界

本节行号以两个提交的 Git 对象为准；前文 Runtime View 的行号按核对时的工作树定位，工作树未提交改动不计入版本差异。

- `main` 与 `HEAD` 均为 `764223b3ccbaee8f91c1fbdfba89c11e34651c4b`。
- `refs/tags/v1.1.0` 是附注标签对象 `cb7a94b5a2fb791f02fcf92f4ada9139ae40f978`；`git rev-parse 'v1.1.0^{commit}'` 解引用得到 `51a033ba5ba82f998ad394f08bf6fa0611583b2e`，与派单所给提交一致。
- `git diff --shortstat 'v1.1.0^{commit}' main`：319 个文件变化，新增 8786 行、删除 9098 行。这是两个快照的总差异，不是核心链路的改动量。

| 链路 | v1.1.0 → main 的实际变化（静态核对） |
| --- | --- |
| CLI → service | 两版都由 `noticehub/bootstrap/cli.py:40-60` 装配服务并进入 `run_forever`。服务由 `noticehub/service.py:92,530` 移到 `noticehub/delivery/service.py:104,542`；不是新建一条启动链。 |
| receiver → ingest → Store | `OneBotReceiver` 由 `noticehub/receiver.py:159` 移到 `noticehub/receivers/receiver.py:159`。两版都已有 `noticehub/application/ingest.py:10` 接收用例、`noticehub/infrastructure/sqlite/store.py:386` 的 `Store`；这两个模块不是 main 新增。 |
| schedule → summarizer | 调度入口已在旧版 `noticehub/application/schedule.py:37`，main 为同文件 `:83`；摘要导入由 `noticehub/summarizer.py` 改为 `noticehub/ingest/summarizer.py`，见两版 `noticehub/application/schedule.py:11` 与 `:13`。main 调度还调用新增裁决路径，见 `noticehub/application/schedule.py:39,128` 与 `noticehub/application/task_verdict.py:404`。 |
| 事件抽取与观测 | 旧版已有 `noticehub/event_extract.py`；main 在 `noticehub/ingest/event_extract.py:802` 提供带状态的模型抽取入口，由 `noticehub/delivery/service.py:763,833,866` 接入服务。main 新增 `noticehub/platform/tracing.py:87` 的 span 入口。 |
| 归档／推送 | 两版都已有发布入口和 `PushManager`：旧版 `noticehub/service.py:584,844`，main `noticehub/delivery/service.py:596,965`；两版管理器都在 `noticehub/infrastructure/notify.py:13`。不是 main 才加入推送。 |

未实测：并发吞吐、长期运行稳定性、数据库损坏恢复时长、第三方推送服务可用性、模型输出准确率、Web 页面在不同浏览器的视觉表现。上述边界不能从静态源码推导为 SLA。

## 维护与验证入口

- 先确认改动文件与调用者，沿 CLI/接收器 → 用例 → Store/模型 → 投递/API 的实际调用链追根因；不以目录职责表代替调用证据。
- 代码改动按项目 `AGENTS.md` 运行指定的窄范围验证；手册这次任务没有运行测试，因此本文不是测试验收报告。
- 有关测试纪律、运行环境与 wiki 约束见仓库根 `AGENTS.md`；关于用户可见行为从 README 链接的使用/配置文档进入。
- 当前架构概览与配置参考分别见[架构概览](architecture.md)、[配置参考](config.md)。

## FW-02 待办裁决收口（当前工作树核对）

本文本节只记录本次静态核对，不能替代全量验收。当前真实调用链如下：

```text
DigestService._sync_tasks
  -> schedule.sync_tasks
     -> _merge_extracted_event：优先用预取结果，否则现场抽取
     -> 资格判断：不合格的条目不走裁决
     -> task_verdict.decide_verdict：检索开放待办，再按预算决定是否调用模型
     -> task_verdict.apply_verdict：按裁决动作写入 Store
     -> dismiss 成功：清除旧链接，不计入 changed
     -> 其他结果：无任务 ID 时普通 upsert，有任务 ID 时回填链接并计入 changed
```

- 入口与中转：`noticehub/delivery/service.py:751-754` 调用 `noticehub/application/schedule.py:201-220`。
- 裁决：`noticehub/application/schedule.py:271-292` 组装裁决输入、调用 `decide_verdict`/`apply_verdict`；dismiss 成功才清除 `task_id/task_url`，返回空值时走普通 `upsert_task` 回退。
- 动作实现：`noticehub/application/task_verdict.py:492-546`。`merge` 先写入并标记重复项，返回原任务 ID；`update` 改目标摘要，只有裁决带截止时间才覆盖原值；`dismiss` 依赖 `Store.apply_task_action` 的布尔结果。动作返回 `None` 时调度层可用普通 upsert 重写链接，并不保证旧链接保留。
- 截止与重试：`noticehub/application/task_verdict.py:226-265` 中 `_attempt` 用 `nonlocal attempt_no` 记录实际模型请求轮次；schema fallback 是同一轮的额外请求。deadline 模式用 `retry_no` 控制重试上限和退避，退避不足不 sleep、不再请求。
- 检索后预算：`noticehub/application/task_verdict.py:450-489` 在开放待办检索返回后再次检查 deadline，耗尽时使用精确错误 `budget exhausted after retrieve` 并保留已有目标信息。

专项测试证据：`tests/test_task_verdict.py:152-170` 锁定检索返回后耗尽预算（retrieve=1、图/模型不调用、精确错误和目标保留）；`tests/test_task_verdict.py:347-353` 锁定 dismiss 动作失败降级；`tests/test_service.py:938-950` 锁定同步入口 dismiss 清理旧链接且不新增任务。此前独立双跑的 dismiss 用例每轮均为 `Ran 1 test in 0.044s`、`OK`、退出码 0；这不是全量门禁结果。

历史回填：`noticehub/delivery/service.py:838-917` 由 worker 返回结果、错误和完成时刻；主线程核对批次代次，且完成时刻必须早于 deadline，过期或缺失时单条回退规则。规则自身报错只把该条结果置空，不中断其余条目；取消待处理任务不等于中止已经运行的模型请求。迟到、代次和失败隔离用例见 `tests/test_service.py:1206-1499`。

本轮只核对源码与文档；`tests.test_wiki` 两轮留待独立串行验收。未知项：未实测长期运行、并发吞吐、外部推送可用性、模型准确率和不同浏览器视觉表现；交接文件 `F:\qq-notice-hub\.reports\dsbot-handoff.md` UTF-8 读取报 `invalid UTF-8 text`，乱码区原始编码与语义未恢复。
