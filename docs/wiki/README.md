# 群务台 wiki

群务台（notice-hub）盯着你订阅的几个 QQ 群，把「什么时候交、要做什么」挑出来，变成待办和日历事件。消息、待办、附件默认只存在你这台电脑上。

这一页只负责把你送到对的地方。

## 三条最常走的路

| 你想干的事 | 去哪 |
| --- | --- |
| 第一次装，从解压到扫码登录 | [安装与升级](install.md) |
| 已经装好了，想搞明白页面怎么用 | [日常使用](use.md) |
| 界面报错、日志看不懂、手机连不上 | [常见问题](faq.md) |

## 其它几页

- [配置](config.md)：`.env` 里每个 `NOTICEHUB_*` 是什么意思、默认值多少。
- [架构](architecture.md)：程序分成哪几层、数据落在哪、端口和更新是怎么走的。
- [更新日志](changelog.md)：每个版本改了什么，用户视角。

## 专题目录

### 使用指南（guides）

- [Linux 部署](guides/linux.md)
- [NapCat 安装](guides/napcat-setup.md)
- [安卓 App](guides/android-app.md)
- [接入大模型 API](guides/api-integration.md)
- [WorkBuddy 登录](guides/workbuddy-llm.md)

### 接口参考（reference）

- [HTTP 接口与命令行](reference/api.md)
- [NapCat 状态契约](reference/api-napcat-status.md)

### 开发维护（development）

- [发公告](development/announcements.md)
- [界面规范](development/ui-taste.md)
- [开发与验收](architecture.md#九开发与验收)

## 一分钟了解它的边界

- 只读群消息。不会替你发消息，不会改你的 QQ 设置。
- QQ 接入靠 NapCat，NapCat 是第三方协议客户端。登录主号有风控风险，用小号更稳。
- NapCat 上游已停更：2026 年 11 月 12 日仓库被清空，程序现在锁社区留档的 4.18.42 并校验 sha256。这台电脑上装好的照常跑，新装只剩这一个版本，为什么以及能撑多久见 [常见问题](faq.md)。
- 电脑关机或休眠时收不到消息，开机后只补最近 24 小时。
- Linux 能跑服务，但没有托盘，自动更新也不完整。差异见 [安装与升级](install.md)。macOS 暂未适配（安装脚本 `packaging/macos/` 保留但未验证）。

## 功能与数据

## 二、能做的和不能做的

能做的：

- **读多个来源**：QQ 群（经 NapCat）、微信群（读本机微信数据库）、钉钉群、学习通课程通知、群文件与图片里的文字。
- **过滤闲聊**：规则 + 可选的大模型判断，只把通知、任务、截止时间留下。
- **待办台**：网页上看今天、本周、已过期；改状态、稍后提醒、转成日程、删除。
- **通知收件箱**：原文、附件原图都在，能一键转成待办。
- **手机日历订阅**：`/calendar.ics` 给一个地址，手机日历自己拉取；局域网或公网都行，公网默认走 Cloudflare（不用注册、不用域名），要固定地址可切 Tailscale。
- **推送**：Webhook、Server 酱、PushPlus、WxPusher、钉钉机器人、企业微信。
- **手机 App**：扫码连上这台电脑，看概览与待办；离线时显示上次同步时间。
- **自动更新**：稳定/测试两条通道，更新包校验 SHA-256，清单签名校验。

不做的：

- 不发言、不主动加好友、不改群设置——只读。
- 不上传你的数据到任何服务器。只有你自己配了模型或推送通道时，那部分内容才会发给你选的那家服务商。


## 五、你的数据在哪

| 东西 | 位置 |
|---|---|
| 消息、待办、附件记录 | `data/digest.sqlite3` |
| 附件原图与文件 | `data/attachments/` |
| 数据库每日快照（留 7 份） | `data/snapshots/` |
| 配置 | 安装目录下 `.env` |
| 日志 | `logs/` |

备份就备份 `data/` 和 `.env`。数据库坏了会自动隔离成 `.corrupt-<时间戳>` 再重建，不会一崩到底。

## 六、配置项

全部走环境变量或 `.env`，前缀 `NOTICEHUB_`。旧的 `QQ_DIGEST_*` 仍然会被读取（启动时提示一次），所以老安装升级后不会起不来。

两类配置：

- **常用项**在网页设置页里改，改完直接写回 `.env` 并生效，不用重启。
- **冷门项**（并发、超时、实验功能开关）直接编辑 `.env`，重启生效。

设置页的「配置体检」会列出每个关键项的当前值、来源（环境变量 / `.env` / 默认值 / 自动探测）以及有没有被别的来源顶掉——端口冲突这类问题一眼能看出来。

完整清单见 `docs/wiki/reference/api.md` 的「配置项」一节和 `.env.example`。


## 三、怎么跑起来

三种方式，按省事程度排：

1. **Windows 安装包（推荐）**：下载 `QQ-Notice-Hub.zip`，解压到任意目录（例如 `F:\notice-hub`），双击 `QQ-Notice-Hub.exe`。第一次会引导你装 NapCat、扫码登录、选群。
2. **源码运行**：装 Python 3.12+，`pip install -r requirements.txt`，然后 `python main.py run`。Windows 上还可以用 `windows/install-task.ps1` 注册开机自启。
3. **手机 App**：装 `noticehub-app.apk`，扫电脑网页上「设置 → 手机」里的二维码。

装完第一次要做的四步：选要订阅的群 → （可选）配模型 → 配推送通道 → 把日历订阅地址加进手机日历。缺哪一步，网页顶部横幅会告诉你还差什么。

## 四、升级

- 网页「设置 → 版本更新」点检查更新，更新包默认在后台下载，也可手动点「下载更新包」；下载和校验完成后，点托盘 →「重启并更新」安装。
- 或者直接下新版压缩包，覆盖解压到原目录——`data/`、`.env`、`logs/` 都在里面，不会被覆盖掉。
- 两条通道：`NOTICEHUB_UPDATE_CHANNEL=stable`（只升正式版）或 `beta`（跟测试版）。稳定通道按 tag 过滤，正式版用户不会被推进测试版。

安装步骤见 [安装与升级](install.md#windows解压包)，源码运行见 [从源码跑](install.md#从源码跑)，升级步骤见 [升级](install.md#升级)。

## 十、许可

PolyForm Noncommercial 1.0.0：个人与非商业使用免费，按「原样」提供、不附带担保；商业使用需另行授权，请联系 jkl2755908073@qq.com（见根目录 [LICENSE](../../LICENSE)）。

1.1.0-beta.16 之前，这个项目是从 wc985732-lang/qq-live-digest 发展出来的，两边有共同的 Git 历史。那部分上游代码与由它衍生的代码仍按上游的 MIT 许可处理，版权与许可原文保存在根目录 [LICENSE-UPSTREAM](../../LICENSE-UPSTREAM)；本项目自己新写的部分按 PolyForm Noncommercial 1.0.0，两份许可各管哪一部分写在 [NOTICE](../../NOTICE) 里。自 1.1.0-beta.16 起不再同步上游实现。

安装包会把 `LICENSE`、`NOTICE`、`LICENSE-UPSTREAM` 三份一起放进 zip；打包脚本发现少任何一份就直接构建失败，不会打出一个没有许可的包。

详见根目录 [LICENSE](../../LICENSE)、[NOTICE](../../NOTICE) 与 [LICENSE-UPSTREAM](../../LICENSE-UPSTREAM)。
