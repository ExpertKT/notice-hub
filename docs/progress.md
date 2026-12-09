## [2026-12-02 01:03] P0 · 统一精炼单次传输与事件绝对截止

**要求来源**：开发负责人续做裁定；仅修精炼共享单次 HTTP transport 语义与 schedule→service→event_extract 的同一绝对 deadline 透传。

### 改了什么
- `noticehub/ingest/attachments.py:829-842,884-934` 新增 `post_chat` 原始单次传输；保留 endpoint/model/key 由调用方组装，`chat_completion` 的 schema 摘字段、重试与错误映射继续在高层处理；deadline 只收紧当前 `urlopen` timeout。
- `qq_digest.py:1464-1475` 精炼 `_post_chat` 改调用共享原始传输，保留原 JSON 解析、请求次数、schema fallback、重试及 RuntimeError 映射。
- `noticehub/application/schedule.py:216-218` 将同一 `budget_until` 传入事件合并。
- `noticehub/delivery/service.py:763-802,856-880` 现有 `deadline` 中转保持并核实完整接线。
- `noticehub/ingest/event_extract.py:803-925,977-1041` 不再以 `model_budget` 覆盖传入绝对 deadline；首答、修复与降级均使用同一截止，修复调用也传入 deadline。

### 接线
- `sync_tasks` → `_merge_extracted_event` → `_events_for_text` → `extract_events_llm_status` → `chat_completion` → `post_chat`。
- `extract_events_llm_status` 首答失败仍返回规则降级与 error；修复失败仍保留首答合规事件并返回修复原因。
- `qq_digest.refine_with_*` → `_post_chat` → `post_chat`；高层精炼的 schema fallback 与 `call_with_retries` 未改。

### 验证
- `python -m py_compile noticehub/ingest/attachments.py noticehub/ingest/event_extract.py noticehub/delivery/service.py noticehub/application/schedule.py qq_digest.py` → EXIT=0。
- 按授权要求未运行 unittest、冷装、模型请求或用户实例。

### 未做 / 存疑
- 未运行专项两轮测试，待开发负责人确认验收窗口。
- `urlopen` timeout 不能硬中断已阻塞 socket；只保证下一次请求/修复调用不越过已知绝对截止。
- `docs/wiki/changelog.md` 已有共享脏改，本批未追加以避免覆盖并行写入。

## [2026-12-02 10:34] P0 · 丢弃迟到事件修复答复

**要求来源**：开发负责人 P0 派单；修复答复越过绝对 deadline 后必须整体丢弃，首答合规事件保留并记录明确过期原因。

### 改了什么
- `noticehub/ingest/event_extract.py:903-906` 已有截止后置检查：迟到修复结果清空，设置“模型抽事件预算耗尽（修复答复返回时已超时）”，只把空修复列表并入首答事件。
- `tests/test_event_extract.py:476-492` 收紧迟到修复回归断言，从宽泛“预算耗尽”改为精确检查“修复答复返回时已超时”；同时断言两次请求、首答好事件保留。
- `docs/wiki/changelog.md:8` 未改；现有未发布项已描述总预算行为，且文件有并行脏改，此单仅为补锁既有行为，不重复追加。

### 接线
- `extract_events_llm_status` → 首答条目分类 → `_repair_bad_entries` → 检查绝对 `deadline` → 丢弃迟到修复结果 → 保留首答合规事件并返回过期原因。

### 验证
- 未运行测试，按开发负责人更正指示交由统一独立验收。

### 未做 / 存疑
- 等待独立验收确认精确过期错误文本与保留事件契约。

## 2026-12-02 P1 并发预取迟到状态保护

### 来源
- 开发负责人派单：修复历史回填并发预取 worker 迟到写入共享模型错误状态的问题；仅限 delivery service、service tests 与本记录/未发布 changelog。

### 改动
- worker 仅返回事件、状态与完成时间；主线程在共享锁内校验批次代次和绝对截止时间后才采纳状态，成功结果清错，失败写错。
- 同步 `_events_for_text` 仍返回事件列表；恢复 `events.prefetch` 父 span，逐条异常仍隔离。

### 接线
- `_prefetch_events` 批次启动时登记代次；读取 future 三元组后原子核验代次/截止时间，再写状态并接入有序结果映射；迟到或被新一轮取代时走规则兜底。
- 回归测试在真实 `chat_completion` 边界用事件协调迟到调用，不使用 sleep。

### 验证
- 未运行 Python 或测试；按派单留给独立验工双跑。
- 待独立验工回填原样命令、真实退出码与耗时。

### 未做 / 存疑
- 独立验收尚未执行，语法与运行时结果待验工确认。

## 2026-12-02 — 3P 后端收口

- P0 不改；P1 只改 `tests/test_service.py`，用真实线程池和替换后的模型边界验证 worker 与调用线程不同、子 span 指向批次 span。
- P2 的 `noticehub/platform/tracing.py` 只补离线汇总中的 `degraded` 计数；业务降级与 `failed`、`failure_rate` 分开。`tests/test_tracing.py` 覆盖业务降级、无降级标记和独立异常；未发布日志同步更新。
- 改前定点用例：P1 通过，P2 因缺少 `degraded` 报 `KeyError`（`nh-tmp/3p-backend-20261202-red.log`，退出 1）。
- 作者自检：` .\.venv\Scripts\python.exe -X utf8 -m unittest tests.test_service tests.test_tracing -v` 两轮各 102 项通过，退出 0，用时 10.459 秒、10.362 秒。完整输出：`nh-tmp/3p-backend-20261202-r1.log`、`nh-tmp/3p-backend-20261202-r2.log`。本次只跑指定模块，未跑全量或触碰运行实例；独立验收另计。

## [2026-12-04 20:19] 文档冻结 · FW-02 调用链与验收边界

**要求来源**：开发负责人 4/4 文档收口授权；只处理文档，保留已有文档脏改，补核心手册与最终技术报告，检查链接、格式和逻辑图；交接编码问题只记录，不修改原件。

### 改了什么
- `docs/wiki/developer-core-manual.md` 的「FW-02 待办裁决收口」记录调用链、模型重试与 deadline 语义、专项测试证据及未验证项。
- `最终技术报告.md` 从空白补为技术收口记录，区分源码事实、推断、专项证据和未知项，并记录架构图及重试流程。
- `docs/wiki/changelog.md` 未改：文件已有共享脏改，本次为调用链与验收文档收口，不新增产品功能。
- `.reports/dsbot-handoff.md` 未改：UTF-8 读取返回 `invalid UTF-8 text`；按负责人指示记录编码问题，不触碰原件。

### 接线
- `DigestService._sync_tasks` → `schedule.sync_tasks` → 事件合并/资格判断 → `task_verdict.decide_verdict` → `task_verdict.apply_verdict` → Store 动作或 upsert → 条目链接更新/清理。证据：`noticehub/delivery/service.py:751-754`、`noticehub/application/schedule.py:201-298`、`noticehub/application/task_verdict.py:450-546`。

### 验证
- 文本读取工具以 UTF-8 读取 `.reports/dsbot-handoff.md` 返回 `invalid UTF-8 text`；未修改交接原件。
- `Select-String -Path 最终技术报告.md,docs/wiki/developer-core-manual.md,docs/progress.md -Pattern '^```mermaid$|^## |^### |\]\([^)]*\)'` → 仅检查标题、图块起始与 Markdown 相对链接文本；需另做最终链接/图围栏一致性检查。
- 本批未运行 unittest；文档收口不改变代码。此前 `tests.test_service.ServiceTest.test_sync_tasks_dismiss_clears_stale_links_without_creating_task` 两轮均 `Ran 1 test in 0.044s`、`OK`、退出码 0（既有记录，不是本批新跑或全量门禁）。

### 未做 / 存疑
- 交接文件乱码区的原始编码与语义未恢复，未据此补写推断内容。
- 本批未运行全量测试、冷装、外部模型请求或用户实例；不能据此宣称完整回归通过。

## 2026-12-05 — 第三阶段文档核对

- 核对四份文档：核心手册与最终技术报告按 `schedule.sync_tasks` 的分支修正调用链，区分 dismiss 成功清链接、动作失败回退 upsert、检索后预算耗尽与模型重试；最终技术报告修正 Mermaid 图及工作树基线。
- 更新日志「未发布」补记待办同步变化；LangGraph / LangChain OpenAI 当时以 `requirements.txt` 的依赖声明为准，未验证安装包。保留现有共享记录，地图、打包和对话计时不计入本轮已核实交付。
- 2026-12-08 补记：安装包一项已实测。用未改动的 `packaging/noticehub.spec` 打包（work/dist 落在 `nh-tmp/real-spec-probe`），`build/noticehub/Analysis-00.toc` 命中 langgraph 256 条、langchain_openai 48 条、openai 4172 条、pydantic 238 条，`noticehub.exe` 21,289,151 字节、dist 树 937 文件 / 80 MB；再以冻结产物跑真模块 `noticehub.application.task_verdict`，能建出 `CompiledStateGraph`（`frozen True`），模型端不可达时按降级链返回规则结果。另用函数内懒加载 import 的最小样例验证 PyInstaller 6.22.3 会追到函数内导入，故 `task_verdict.py` 的懒加载不会漏包，spec 无需改动。既有 `v1.1.0-beta.15` 包（sha256 90D6B2B1…703A）里没有 langgraph，原因是该依赖 2026-11-26 才加入工作区，早于它的包本就不含。
- 验收口径：本轮只核对文档、源码和用例断言，不启动 Python。`tests.test_wiki` 两轮留待独立串行验收；既有专项成绩不代表当前工作树全量通过。交接原件未改，乱码区及 LC-05 状态不作推断。

### 补记：附件图片隐私与阶段 3 快照

- 15:19（UTC+8）记录为阶段 3 改前基线。补记开工时仍为 `main @ 764223b`，19 个已修改文件、3 个未跟踪文件；已跟踪 diff 已变为新增 1074 行、删除 196 行，含并行改动，不全归属文档批次。
- `noticehub/application/attachments.py:171` 调用 `noticehub/ingest/attachments.py:1019-1028`：删除旧图片外发代码；图像字节非空返回隐私提示，空字节返回空串，两条分支均不触发模型或 HTTP 调用。`tests/test_attachments.py:855-869` 两条断言锁住返回值和 `urlopen` 零调用。本轮只核对源码及测试内容，没有运行 Python、图片专项或 wiki 专项。
## 2026-12-05 — 阶段 3 更新日志修复

- `docs/wiki/changelog.md:13-15` 删除当前树无法核对的地图、打包与文档声明，移除不存在的 `tests/test_trip_provider_ctx.py`、`tests/test_docs_product_claims.py`、`noticehub/web/web_static/js/trip.js` 等跨分支引用；保留当前树可由源码或既有证据核对的未发布条目。
- 改前副本：`nh-tmp/changelog-stage3-before.md`。未改源码、测试和其他禁区文件。
- 验证：未运行 Python；UTF-8/围栏/链接检查 `STATIC_EXIT=0`，残留引用检查 `STALE_REFERENCE_CHECK=0`，`git diff --check` 退出码 0；改前副本为 `nh-tmp/changelog-stage3-before.md`。
- 未做/存疑：未验证被删除条目的跨分支实现状态；wiki 专项留待独立串行验收。

## 2026-12-06 — H02 历史摘要去重脱钩

### 来源
- 依据派单中的历史去重行为契约、当前 `filter_recent_duplicates` 调用接口和 `CrossGroupDedupeTest` 现有约束独立实现；未读取或复制 `qq_digest` 对应函数正文。

### 改动
- `noticehub/ingest/summarizer.py`：历史匹配改为模块内文本键清理和 `SequenceMatcher`，保留跨群首条历史命中及 `suppressed_duplicate` 的 `group`、`summary`、`ts`；移除该接缝对 `qq_digest.normalize_for_match`、`qq_digest.similar_text` 的调用。
- `tests/test_attachments.py`：补空归一化、首命中元数据、短文本近似不误杀、非法 `dedupe_hours` 禁用历史的行为断言。
- `docs/wiki/changelog.md`：更新未发布条目。

### 接线
- `build_digest` 仍从 `summarizer.py:632` 调用历史过滤；`qq_digest.dedupe_items` 的同批去重和其余 `build_digest` 调用未改。

### 验证
- 作者只做静态检查：`git diff --check`；Python 测试交独立验工按 `tests.test_attachments tests.test_summarizer tests.test_store` 双轮串行执行。

### 存疑
- 本批未裁剪历史时间窗或 200 条上限；调用方继续提供已裁剪历史。`dedupe_hours` 缺失或非法按 6 小时默认，非正值禁用。
