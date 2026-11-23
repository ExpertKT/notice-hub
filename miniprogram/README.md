# 群务台微信小程序（web-view 壳）

小程序不另做一套界面：第 1 页只填「服务地址 + 访问令牌」，连上以后整页 `<web-view>` 打开群务台现有的手机版网页，界面一像素都不重写。原生页面（待办 / 对话 / 地图 / 设置）已作废删除。

## 导入

1. 微信开发者工具 →「导入项目」，目录选本 README 所在的 `miniprogram` 文件夹，不选仓库根目录。
2. `project.config.json` 里的 AppID 是 `wx073438c137527cdf`。这是本项目的正式 AppID，**不是密钥，可以公开**，换机器不用改；只有在你要用自己的小程序主体发布时才替换它。
3. 「详情 → 本地设置」勾上**「不校验合法域名、web-view（业务域名）、TLS 版本以及 HTTPS 证书」**。不勾的话 http 直连和 web-view 都会被拦。`project.config.json` 里 `setting.urlCheck: false` 是同一件事的工程级写法。
4. 这个勾选只是开发期开关。真机与线上必须满足微信的域名规则（见下面三条路）。

## 连接

- 服务地址只填协议 + 主机 + 可选端口，例如 `http://192.168.1.20:8902`。不要加 `/api`、路径、查询参数或账号密码，代码会拒绝。
- 访问令牌填实例的访问令牌，存在本机 storage（键 `noticehub.connection`），不加密、不上传、不写日志。
- 点「连接并打开」后拼出的地址是 `http://<地址>/?token=<令牌>&nowiz=1`。服务端把令牌换成 30 天的 Cookie 并从地址栏抹掉，之后刷新不用再带令牌。
- 令牌没通过时网页给的是手机版提示页（不是电脑版「双击 exe」那段），照它说的从电脑复制带 `?token=` 的完整地址打开一次即可。

## 三条路，按可行性排

| 路 | 能到哪一步 | 卡在哪 |
| --- | --- | --- |
| ① 开发者工具模拟器 | **已跑通**：连接页正常，web-view 里是真的手机版网页，真实接口数据 | 只是模拟器，不代表手机 |
| ② 真机预览（扫码） | 预览码能生成，代码能下发到手机 | web-view 的 `src` 必须是**业务域名白名单里的 HTTPS 域名**。局域网 `http://192.168.x.x` 在真机上大概率被拦（微信硬规则，`urlCheck:false` 管不到真机）。要这条路就得有公网 HTTPS 域名 + 备案 + 在小程序后台把域名加进「业务域名」 |
| ③ H5 加到主屏 | 不受微信限制，但**只有 HTTPS 地址装得了**（局域网 http 装不了，见下一节实测） | 有 https 地址时：手机浏览器打开 `https://<域名>/?token=<令牌>`，iOS「共享 → 添加到主屏幕」/ Android Chrome「安装应用」。`/manifest.webmanifest`（name/short_name 群务台、standalone、4 个图标含 maskable）与 `/js/sw.js`（`Service-Worker-Allowed: /`，19 个外壳文件）都在 |

真机预览这一步要验证到手机上，需要有人拿手机扫 `--qr-output` 出来的码，本机没法代扫。

## 装到主屏要有 HTTPS（2026-11-23 实测）

浏览器只在「安全来源」（https，或 localhost）上给 Service Worker 和安装入口。手机用局域网 `http://` 打开时 `navigator.serviceWorker` 直接是 `undefined`：没有注册、没有安装横幅、也没有离线外壳。

| 打开方式（390×844，headless Edge 移动模拟） | `isSecureContext` | `navigator.serviceWorker` | 注册数 | 断网后重新打开 |
| --- | --- | --- | --- | --- |
| `http://127.0.0.1:53977/`（localhost，只有本机） | true | object | 1（activated） | 正常：完整外壳 + 顶部「没网了…当前只读」 |
| `http://100.127.49.100:53977/`（局域网 http，手机上就是这种） | **false** | **undefined** | 0 | 装不了，也没有离线外壳 |
| `https://exper7.tail532fcb.ts.net:8444/`（Tailscale HTTPS） | true | object | 1（activated） | 正常：同上 |

`beforeinstallprompt` 在 headless 浏览器里本来就不触发，所以上面量的是它前面的门槛（安全来源 + SW 真的注册成功）。安装横幅要人在手机上点，本机没法代点。

要装到主屏，先给自己一个 HTTPS 地址。仓库自带的入口在「设置 → iPhone 日历订阅」卡里（默认 Cloudflare 快速通道，需要下载 cloudflared，本机 `/api/tunnel/status` 现在报 `installed:false`；Tailscale 那侧 `installed:true`）。手工也可以：

```powershell
# 只给同一个 tailnet 里的设备，不暴露到公网：本机 53977 → https://<机器>.<tailnet>.ts.net:8444
tailscale serve --bg --https=8444 53977
# 手机不在 tailnet 里、要走公网时才加（等于把服务放上公网，想清楚再做）
tailscale funnel --bg --https=8444 on
# 撤掉
tailscale serve --https=8444 off
```

预期：`tailscale serve status` 出现 `https://…:8444 (tailnet only) |-- / proxy http://127.0.0.1:<端口>`；用这个地址打开群务台，`navigator.serviceWorker.getRegistrations()` 至少 1 条，断网重开看到「没网了…当前只读」而不是白屏，浏览器菜单里出现安装项。**已实测通的是第一条（tailnet）**；`funnel` 和设置卡里的 Cloudflare 通道本机都没跑，算未验证。

两个坑：①第一次用带 `?token=` 的地址打开时，`pwa.js` 会把 manifest 换成 `blob:`，Chrome 对 blob manifest 的安装判定更严——等令牌换完 Cookie、地址栏变干净之后再装更稳；②主屏图标打开的是 `start_url: "/"`，靠的是那次换来的 30 天 Cookie，过期后打开是 401 并给出「关掉标签页、从电脑复制带令牌的地址重开一次」的说明页（不是白屏）。

## 实测记录（2026-11-23）

- `F:\wxdevtools\cli.bat auto --project <本目录> --auto-port 9421` 起自动化端口，连 `ws://127.0.0.1:9421` 驱动。
- 工具 2.02.2609250 / 基础库 3.17.6；AppID `wx073438c137527cdf`。
- 截图（192×413，模拟器缩放）：连接页 `connect.png`、web-view 里打开手机版网页 `shell-late.png`。web-view 里的 `src` 读出来是 `http://127.0.0.1:53977/?token=mptoken&nowiz=1`，页面是真的（不是假数据）。
- web-view 里网页底部导航条完整可见，没被 `100dvh` 吃掉；页面按 390 宽的手机布局渲染。
- **没验到的**：模拟器里点不动 web-view（自动化端口不转发手势），所以「滚动」「键盘弹出会不会顶飞输入框」这两条只有真机能验；本条别当结论。

## 检查

从仓库根目录运行：

```powershell
Get-ChildItem miniprogram -Recurse -File | Where-Object { $_.Extension -in '.js', '.cjs' } | ForEach-Object { node --check $_.FullName; if ($LASTEXITCODE -ne 0) { throw "语法检查失败：$($_.FullName)" } }
node miniprogram/checks/check.cjs
```

`check.cjs` 用内存里的 `wx` 替身，不访问群务台：锁地址校验（路径/查询参数/账号密码/端口越界/空令牌都拒）、配置存取往返、壳地址拼装与令牌 URL 编码、`app.json` 页面文件齐全、壳页只有绑定的 `{{src}}` 而没有写死地址、原生四页确实删干净。

## 已知限制

- 网页本身的能力边界就是群务台网页的边界：没有原生推送、没有定位，地图仍是自绘示意平面图（「校园示意，非精确比例」）。
- 小程序只能整页 web-view，返回上一页用右上角胶囊，页内没有额外返回按钮。
- 令牌在 storage 里未加密；能读到这台设备 storage 的人可以取到它。
