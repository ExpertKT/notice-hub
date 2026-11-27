# Windows 11：NapCatQQ 接入群务台

> 本文只配置“接收群消息”。项目的 OneBot v11 HTTP 接收器监听 `127.0.0.1:8765`；NapCat 应作为 **HTTP 客户端**，向该地址 POST 事件。不要把它配置成 HTTP 服务端。
>
> 关键结论均附官方来源；未能从官方资料确认的内容标为“未核实”。本文未安装软件、未启动服务、未修改项目代码。

## 1. 当前版本与下载

**上游已经停止发布。** 2026-11-12，`NapNeko/NapCatQQ` 把全部 release 与 tag 都删了，仓库只剩一个 48 字节的 README（写的是一句 "Ending"），文档站 `napneko.github.io` 也一起 404。原来钉死的 `v4.18.33` 下载地址当天变成 404，所以程序改用社区留档的同一份资产：

- 版本：`v4.18.42`
- 留档仓库：https://github.com/XingYunStar/NapCatQQ/releases/tag/v4.18.42
- Windows Shell 包：https://github.com/XingYunStar/NapCatQQ/releases/download/v4.18.42/NapCat.Shell.zip
- 这个包的 SHA-256：`02e5ff0f79916c1e04c81c1b4590056406fb4293f1f1300c955e71fd08b2829d`（35,967,555 字节）

留档仓库不归我们管，谁都能往里换文件，所以程序内置了上面那条指纹：字节对不上就直接拒绝安装，不会"下载成功就装"。手工下载时也请自己复算一遍：

```powershell
(Get-FileHash .\NapCat.Shell.zip -Algorithm SHA256).Hash
```

文档镜像站还在：https://napcat.napneko.icu/guide/install.html （`napneko.github.io` 已失效，别再引用）。

## 2. 前置条件与选择

NapCat 是基于 NTQQ 的协议端。官方安装说明的顺序是"安装对应版本 NTQQ，再下载 NapCat，再按教程启动"。因此应先安装官方 QQ NT（Windows 版），但具体兼容版本未核实：https://napcat.napneko.icu/guide/install.html

- **Shell**：无头、资源占用低，适合本项目的后台消息采集；官方文档提供 Windows 手动 Shell 和 Windows OneKey 包：https://napcat.napneko.icu/guide/boot/Shell.html
- **Framework**：有头、便于人机交互和窥屏；官方文档将其与 Shell 分开说明：https://napcat.napneko.icu/guide/boot/Framework.html
- 本项目推荐 **Shell**。QQ 安装目录、所需 NTQQ 具体版本和是否必须使用 OneKey 包，官方当前页面未给出可固定的版本矩阵，均未核实。

上游停更之后，网上出现不少改过的、重新打包的 NapCat，这些包会直接挂进 QQ 进程里执行。只认本文给出的地址与指纹；对不上就不要装。

## 3. 自动安装

> **最省事的装法：把本文链接直接丢给你的 AI Agent。**
> 把 `https://github.com/ExpertKT/notice-hub/blob/main/docs/wiki/guides/napcat-setup.md` 发给 Claude Code、DSH、Codex 之类的编码 Agent，说一句「按这篇装 NapCat」。它会优先用随程序附带的 `vendor\NapCat.Shell.zip`（不联网），随包缺失或指纹不符时才下载 `NapCat.Shell.zip`（程序钉死在 v4.18.42，不查「最新版本」，并核对内置的 SHA-256）、解压到群务台的数据目录、并把引擎路径填好。你只需要在它提示扫码那一步拿出手机。

如果页面检测不到 NapCat，点击接入区的「一键接入」（没装引擎时，引导里把它写作「下载安装并启动」）。程序先用随程序附带的 `vendor\NapCat.Shell.zip`——这一步不联网——核对内置的 SHA-256（第 1 节那条），通过后解压到项目数据目录下的 `<数据目录>\napcat`；只有这份随包文件缺失或被改动、指纹对不上时，才退回从第 1 节那个留档地址下载 `NapCat.Shell.zip`（完整 Shell 包，不是约 1 MB 的 OneKey 安装桩）。这两种走法都不修改电脑上自己的 QQ。安装完成后即可回到页面点击「启动 NapCat 并登录」。不想继续使用时删除该 `napcat` 文件夹即可卸载；也可以继续按下文手工安装，二者互为替代方案。

**已经自己装过 NapCat 的**：程序在这些位置找引擎——`%APPDATA%`、`%LOCALAPPDATA%`、`%ProgramFiles%`、`%ProgramFiles(x86)%` 这四个目录本身、以及它们下面的 `napcat` 和 `NapCat*` 包，`.env` 里的 `QQ_DIGEST_NAPCAT_DIR`，`QQ_DIGEST_DATA_DIR\napcat`，再加上注册表里记录的 QQ 安装目录及其下的 `NapCat.*` 包（`noticehub/qq/napcat_admin.py:253` 的 `find_roots()`）。**没有**硬编码 `F:\NapCat` 或 `F:\napcat-dl`；装在别处的（例如解压在桌面）不会被自动发现。两种接法任选：

- 在 `.env` 里加一行 `QQ_DIGEST_NAPCAT_DIR=<你的 NapCat 根目录>`（写解压出来的那一层；判定引擎目录靠的是 `NapCatWinBootMain.exe` + `NapCatWinBootHook.dll`，NapCat Shell 包里不含 `QQ.exe`），保存后重启群务台；
- 或者把整个 NapCat 文件夹挪到 `<数据目录>\\napcat`，不用改配置。

## 4. 启动、扫码与登录态

> **推荐路径**：你不用自己启动 NapCat。装好解压出 `NapCatWinBootMain.exe` + `NapCatWinBootHook.dll` 之后，直接在群务台页面上点「启动并登录」，程序会带独立资料目录把它拉起来。本节余下步骤是手工启动/手工进 WebUI 的备选路径。NapCat 的 HTTP 服务端与 WebUI 端口分别默认 `3001` 与 `6099`，页面上的「托管状态」会显示 NapCat 是否在跑、是否已登录。

1. 按 Shell 官方 Windows 教程启动 NapCat；首次启动后查看控制台输出的 WebUI URL。WebUI 默认端口为 `6099`，实际端口可能因占用自动递增：https://napcat.napneko.icu/config/basic.html
2. 浏览器打开控制台显示的 WebUI 地址（形如 `http://127.0.0.1:6099/webui?token=...`）。
3. 在 WebUI 进入“QQ 登录”，选择 `QRCode`，用主号 QQ 扫码确认。官方文档确认扫码入口；手机端/控制台可看到刷新后的 WebUI token，首次进入通常需要修改 WebUI 密码：https://napcat.napneko.icu/config/basic.html
4. 登录成功后进入“网络配置”，创建客户端并勾选“保存时启用”。

### 必须使用独立 QQ 资料目录

NapCat 必须使用独立的 QQ 资料目录启动，否则可能抢用你日常 QQ 的登录态。启动 NapCat 时给启动参数加上 `--user-data-dir=<一个空目录>`，例如 `--user-data-dir=F:\NapCatData\qq-notice-hub`；该目录应专门给 NapCat 使用，不要指向日常 QQ 的资料目录。

登录凭据是否以何种文件、何种有效期持久化，以及每次重启是否必然免扫码，官方当前文档未明确，标记为**未核实**。实际应以 QQ/NapCat 重启后的行为为准；不要把 QQ 登录文件复制或提交到仓库。

### 同一个 QQ 号不能在两个电脑端同时在线

这是腾讯服务端的规则，NapCat 无法绕过：NapCat 登着你的号，你自己的电脑版 QQ 就登不上（反之亦然）。

群务台的「**托管**」就是替你做这个切换：托盘图标或网页设置里的「开始托管」= 先关掉电脑版 QQ、再启动 NapCat；「结束托管」= 停掉 NapCat、把电脑版 QQ 开回来。它**只关进程、再开进程**，不修改你的 QQ 任何文件。

想两边随时都能用，最省事的办法是**申请一个 QQ 小号专门给机器人**。

## 4. 配置 HTTP 上报到本项目

### 推荐：页面上一键接入

启动项目后打开主页面，在「接入状态」里选择登录方式：

- **扫码登录（推荐）**：程序按独立资料目录启动 NapCat，页面显示二维码，用手机 QQ 扫；
- **用指定 QQ 号快速登录**：填 QQ 号免扫码——**前提是这个号已经在这个独立资料目录里成功登录过一次**（NapCat 的快速登录依赖本机已有登录态，见 `bootmain\ReadMe.txt`「需要登录过一次」）。

点「启动 NapCat 并登录」后，程序会自动探测本机 NapCat、以 `--user-data-dir=<data>\napcat-profile` 启动它，再写入上报地址、端口和 token。登录成功后勾选群并保存即可。

程序不替你安装 QQ（这点仍然成立）；检测不到 QQ 时，页面会给出「下载官方 QQ」按钮和三步引导：下载 → 装完不用打开 QQ → 点「重新检测」。已经装了还是检测不到，可以在 `.env` 里加一行 `QQ_DIGEST_QQ_EXE=<QQ.exe 的完整路径>`，重启后再点「重新检测」。QQ 装在 `C:\Program Files` 下时，程序要往 QQ 目录写加载器，失败会提示「请退出后用管理员身份运行一次，或手动把这个文件复制过去」。引擎目录的判定是「有 `NapCatWinBootMain.exe`、同级有 `NapCatWinBootHook.dll`、且不是纯壳（`qqnt.json` 的 `isPureShell` 为 `false` 时跳过）」，`QQ.exe` 不在引擎目录里也不用有，程序会另外去找你装的官方 QQ，绝不返回你日常 QQ 的 `QQ.exe`（`detect_boot()`，`noticehub/qq/napcat_admin.py:1073`）。下面的手工 WebUI 配置是备选方案。

### 备选：WebUI 手工配置

在 NapCat WebUI：**网络配置 → 新建 → HTTP 客户端**，填写：

- 名称：`qq-notice-hub`（名称需唯一）
- 启用：开启；保存时启用
- 上报地址：`http://127.0.0.1:8765`
- 消息上报格式：`array`
- 上报自身消息：关闭（`reportSelfMessage=false`）
- token：填写与项目 `.env` 中 `QQ_DIGEST_ONEBOT_TOKEN` 完全相同的值
- debug/raw：关闭

NapCat 官方定义：HTTP 客户端是“NapCat 作为 HTTP 请求发起方，将事件推送至插件/应用框架”；官方字段包括 `url`、`messagePostFormat`、`reportSelfMessage`、`token`、`debug`：https://napcat.napneko.icu/config/basic.html

项目端确认的接收地址和环境变量：

- 地址：`127.0.0.1:8765`
- 配置名：`QQ_DIGEST_ONEBOT_HOST`、`QQ_DIGEST_ONEBOT_PORT`、`QQ_DIGEST_ONEBOT_TOKEN`
- 示例位置：`项目目录\.env.example` 第 92–106 行
- 事件应由 NapCat POST 到 `http://127.0.0.1:8765`；路径是否由项目接收器追加、不能凭 NapCat 文档确定，若 WebUI 要求路径请以项目实际路由/启动日志为准（未核实）。

### 还需要：HTTP 服务端（端口 3001）

只配 HTTP 客户端还不够。本项目还会**主动调用 NapCat 的 OneBot API**（启动/每 30 分钟做历史补采 `get_group_msg_history`，以及取群列表 `get_group_list`），所以 NapCat 里要再建一个 **HTTP 服务端**：

- 名称：`api`（名称唯一）
- 启用：开启
- 监听：`127.0.0.1`，端口 `3001`
- token：与 `QQ_DIGEST_NAPCAT_API_TOKEN` 一致（本项目里该值留空时会复用 OneBot token，`.env` 中两者已设为同一个）
- 消息格式：`array`

代码依据（已核实，非猜测）：`noticehub/platform/config.py:362` 默认 `napcat_api_url = "http://127.0.0.1:3001"`（`.env` 覆盖逻辑在 `config.py 的 .env 覆盖逻辑`）；`noticehub/ingest/catchup.py:89` 用 `NapCatClient` 调用 `get_group_msg_history`；接口地址由 `.env` 的 `QQ_DIGEST_NAPCAT_API_URL` 覆盖。字段名（host/port/token 等）以 WebUI 实际表单为准。

### 配置文件方式（不推荐）

官方说明：v4.5.3 后支持 `./config/onebot11.json` 作为默认配置，账号配置名为 `./config/onebot11_xxxx.json`；相对路径基准和 Windows 实际绝对目录未在页面确认，标为**未核实**。官方明确建议除非熟悉否则不要手改：https://napcat.napneko.icu/config/basic.html

HTTP 客户端最小结构（JSON5，按官方字段）：

```json5
{
  "network": {
    "httpServers": [],
    "httpClients": [
      {
        "name": "qq-notice-hub",
        "enable": true,
        "url": "http://127.0.0.1:8765",
        "messagePostFormat": "array",
        "reportSelfMessage": false,
        "token": "替换为QQ_DIGEST_ONEBOT_TOKEN",
        "debug": false
      }
    ],
    "websocketServers": [],
    "websocketClients": []
  }
}
```

官方配置页原文同时给出 HTTP 服务端的 `host`/`port` 和 HTTP 客户端的 `url`；本项目场景只使用后者。不要把 `127.0.0.1:8765` 填到 `httpServers.port`，否则 NapCat 会监听端口而不是向项目上报。

## 5. 验证链路与群列表

先启动项目，再启动 NapCat 并让一个测试群发送普通消息。项目日志应显示收到 OneBot v11 事件；HTTP token 不匹配时应检查两端 token 是否完全一致。不要用真实敏感内容做首测。

获取机器人可见群列表（打到上一步建的 **3001** 端口 HTTP 服务端，不是 8765）：

```powershell
$token = '替换为QQ_DIGEST_NAPCAT_API_TOKEN'
Invoke-RestMethod -Method Post `
  -Uri 'http://127.0.0.1:3001/get_group_list' `
  -Headers @{ 'Authorization' = "Bearer $token"; 'Content-Type' = 'application/json' } `
  -Body '{}' | ConvertTo-Json -Depth 5
```

已核实：本项目的接收器 `noticehub/receivers/receiver.py:136` 的 `do_POST` **不校验路径**，任何 path 都会被当作事件处理——所以 8765 端只用于接收上报，取群列表必须走 3001 的 HTTP 服务端。OneBot API 的通用接口定义：https://napcat.napneko.icu/onebot/api.html

返回中的每项通常包含 `group_id` 和 `group_name`；具体返回字段以实际响应为准，字段兼容性未在本次调研中实测。把需要的群号加入项目白名单配置，勿把 token 写入命令历史或仓库。

**另一种拿群号的办法（不需要 3001 也能用）**：`.env` 里 `QQ_DIGEST_GROUPS` 留空时项目是 fail-closed 的，任何群消息都会被忽略，但**日志会打印群号**——`noticehub/receivers/receiver.py:188` 的 `logger.info("忽略白名单外的群：%s", record["group_id"])`。让目标群随便发一条消息，然后看 `项目目录\logs\` 就能拿到群号。

## 6. 隐藏启动 / 开机自启

项目已有 `项目目录\windows\install-task.ps1`，应沿用其 Windows 计划任务风格：创建“登录时”或“开机时”任务，动作指向 NapCat Shell 的启动脚本/可执行文件，设置“隐藏窗口”，工作目录指向 NapCat 安装目录，并配置失败重启。

NapCat 官方页面未提供 Windows 计划任务字段或推荐的静默启动命令，因此具体 exe/参数、任务 XML 和是否需要先启动 QQ 均为**未核实**。首次应先手动启动并确认 WebUI、登录态、HTTP 上报均正常，再按现有项目脚本创建任务。任务账户必须是保存 QQ 登录态的同一 Windows 用户，避免权限/配置目录不一致。

## 7. 风险、只读边界与断线

- 主号登录机器人存在账号风控、冻结或限制风险；NapCat 官方安全页面明确提示使用风险由使用者承担：https://napcat.napneko.icu/other/security.html
- 本项目目标是只读接收群消息。不要给 NapCat 配置发送消息的 API 调用，不要运行 `/send_msg` 等动作；NapCat 本身具备 OneBot API 能力，权限边界靠使用方式保证。
- HTTP 客户端是单向事件推送；NapCat 官方将其与双工 WebSocket 区分：https://napcat.napneko.icu/config/basic.html
- 断线自动重连间隔、登录掉线后的重新扫码规则、事件重试/丢失语义，本次官方页面未明确，均为**未核实**。应把项目日志和 NapCat 控制台纳入监控，并在断线后用测试群消息验证恢复。

## 下一步清单

1. 在 Windows 11 安装对应 NTQQ，并从官方 Release 下载 Shell 包。
2. 手动启动 NapCat，扫码登录主号，修改 WebUI 密码。
3. 启动 `qq-notice-hub`，确认 `.env` 中 host/port/token。
4. WebUI 创建并启用 HTTP 客户端：URL `http://127.0.0.1:8765`，token 与项目一致，`reportSelfMessage=false`。
5. 用测试群消息验证事件，再获取群列表并配置白名单。
6. 确认重启后的登录态和断线恢复后，再参考 `windows/install-task.ps1` 配置隐藏计划任务。
7. 记录 NapCat 与项目日志中的失败请求、token 错误和重连信息；不要提交登录态、token 或群成员隐私数据。
