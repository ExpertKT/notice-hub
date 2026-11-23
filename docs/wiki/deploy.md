# 部署：从局域网到公网

这一页回答三件事：跑到哪台机器上、别人怎么访问、数据放在哪。三条路共用同一套环境变量与同一个网页端口，差别只在「谁连得上」。

**Docker 那部分是在一台没装 Docker 的机器上写的，没在真实主机上构建过。** 第一次部署别跳步：按文末「首次部署检查清单」逐条对一遍，卡在哪一步都先看那一节的对应项和 `docker compose logs`，再往下走。

| 场景 | 监听地址 | 访问方式 | HTTPS |
| --- | --- | --- | --- |
| 只在自己电脑上用 | `127.0.0.1` | 本机浏览器 | 不需要 |
| 家里 / 宿舍局域网，手机连 | `0.0.0.0` 或本机网卡地址 | `http://<内网地址>:8766` | 没有，靠可信网络 |
| 公网（在外面用流量看） | `127.0.0.1` + 隧道 | 隧道给出的 https 地址 | 隧道自带 |
| 云主机 | `0.0.0.0` + 反代 | 自己的域名 | 反代或云厂商给的证书 |

## 所有路都要知道的四件事

**端口**：`NOTICEHUB_WEB_PORT`，默认 `8766`（`noticehub/bootstrap/settings.py:196`）。

**监听地址**：`NOTICEHUB_WEB_HOST`，默认值随系统走——Windows 是 `0.0.0.0`，其它系统是 `127.0.0.1`（`noticehub/config.py:32-33`）。所以 Linux 上不写这个变量时，只有本机能访问；容器里也是 Linux，要端口映射进来必须显式写 `0.0.0.0`。

**访问令牌**：`NOTICEHUB_WEB_TOKEN`。留空且监听在环回以外时，程序启动时会自己生成一个并写进数据库（`noticehub/webapp.py:5156-5163`），令牌值打在启动日志里；监听在环回上时可以不带令牌。客户端三种带法都认：会话 Cookie、`X-Token` 头、`?token=`（`noticehub/webapp.py:1945-1955`，用 `?token=` 进来会顺手换成 Cookie）。静态资源、`/api/health`、`/health`、配对与接入向导不需要令牌（`noticehub/routes.py:28`、`:70`）。

**数据在哪**：`NOTICEHUB_DATA_DIR` 默认是程序目录下的 `data/`，`NOTICEHUB_LOG_DIR` 默认是 `logs/`（`docs/wiki/config.md` 的表）。库是 `data/digest.sqlite3`，开的是 WAL（`noticehub/infrastructure/sqlite/store.py:415`）；自己加的地点、课表、常做的事在 `data/` 下的几个 json 里。备份和迁移都只认这个目录。

健康检查打 `GET /api/health`：库读得动返回 200，读不动返回 503（`noticehub/webapp.py:2735-2773`）。它免鉴权，适合给 `systemd`、Docker、云监控当探针。

## 一、只在自己电脑上用

```bash
python main.py run
```

Windows 上双击安装包里的启动项也一样。浏览器开 `http://127.0.0.1:8766/`。这条路上没有 HTTPS，也不需要：流量不出本机。

## 二、局域网：手机连同一个 Wi-Fi

1. 把监听地址放开：`.env` 里写 `NOTICEHUB_WEB_HOST=0.0.0.0`（Windows 本来就是）。
2. 设一个令牌：`NOTICEHUB_WEB_TOKEN=` 后面写一串随机字符，重启服务。
3. 查本机内网地址（Windows `ipconfig`，Linux `ip addr`），手机浏览器开 `http://<内网地址>:8766/?token=<令牌>`。
4. 想加到主屏幕：iOS 分享 →「添加到主屏幕」；安卓 Chrome 菜单 →「添加到主屏幕」。安卓在 http 下只能加快捷方式，装不成完整应用；要 PWA 安装得是 https 或 `localhost`。

这条路上没有 HTTPS，同网段的其他人能扫到这个端口。令牌是这里唯一的门锁，别设成 `123456`。

## 三、公网：不用云主机也能在外面看

公网入口由程序自己管，两套通道二选一，用 `NOTICEHUB_TUNNEL_PROVIDER` 选：

**Cloudflare 快速通道（默认，`cloudflare`）**：在页面里点一次开通，程序会把 `cloudflared` 下到 `data/bin/`，拿到一个 `https://随机名.trycloudflare.com` 的临时地址。不用注册、不用域名、手机不用装东西。代价是**服务一重启地址就变**，手机上存的旧地址会失效（`docs/wiki/config.md:120`）。

**Tailscale Funnel（`tailscale`）**：地址固定，形如 `https://机器名.xxx.ts.net`，适合长期加进主屏幕或喂给日历订阅。要先在自己的 Tailscale 账号里登录并开通 Funnel，这一步程序替不了。想手动在服务器上开（tailscale 1.102.4 核对过，`noticehub/tunnel.py` 头注释）：

```bash
tailscale up                                     # 触发登录，没有 --funnel 参数
tailscale funnel --bg --yes --https=8443 http://127.0.0.1:8766
tailscale funnel status                          # 看规则生效没
```

公开端口固定 8443（`noticehub/tunnel.py` 的 `PUBLIC_PORT`），可选 443 / 8443 / 10000。

两条通道都由隧道那头提供 HTTPS，本机这一段仍然是 http，所以**监听地址写 `127.0.0.1` 就够**，不用把 8766 放到公网上。

**对外地址**：给了域名或固定通道地址，就写 `NOTICEHUB_WEB_BASE_URL=https://你的地址`；留空则用通道当场给出的地址。这个地址决定日历订阅链接——`<对外地址>/calendar.ics`（`noticehub/webapp.py:624-637`）。

## 四、云主机

### Docker（推荐，一台干净机器五分钟）

仓库根目录有 `Dockerfile` 与 `docker-compose.yml`。镜像只装 `requirements.txt` 里的六件事，跑 `python main.py run`，数据在 `/app/data`、日志在 `/app/logs` 两个卷上。

```bash
git clone https://github.com/ExpertKT/notice-hub.git
cd notice-hub
echo "NOTICEHUB_WEB_TOKEN=$(openssl rand -hex 16)" >> .env   # 令牌是必填项
docker compose up -d --build
docker compose logs -f                                       # 启动日志里有访问地址
```

开 `http://<服务器地址>:8766/?token=<上面那串>`。

- 镜像里没有任何 key。要真对话就再往 `.env` 里加 `NOTICEHUB_LLM_API_KEY`、`NOTICEHUB_LLM_ENDPOINT`、`NOTICEHUB_LLM_MODEL` 三项，重启容器生效；不给也能用，对话退成本地规则。
- `docker-compose.yml` 里的令牌写成必填（`${NOTICEHUB_WEB_TOKEN:?…}`），没给会拒绝启动，这是故意的。
- 健康状态：`docker inspect --format '{{.State.Health.Status}}' noticehub`，或直接 `curl -s http://127.0.0.1:8766/api/health`。
- 容器里是 Linux，默认只听 `127.0.0.1`，所以 compose 显式设了 `NOTICEHUB_WEB_HOST=0.0.0.0`。自己改 compose 时别把这行删了。
- 库里的时间按容器时区算（compose 设了 `TZ=Asia/Shanghai`）。时区错了，「今天」的行程会错一天。

### systemd（已经装好 Python 的机器）

```bash
git clone https://github.com/ExpertKT/notice-hub.git ~/notice-hub
cd ~/notice-hub
bash packaging/linux/install.sh
systemctl --user daemon-reload && systemctl --user enable --now notice-hub.service
journalctl --user -u notice-hub.service -f
```

装的是用户级 systemd 服务，装完默认只听 `127.0.0.1:8766`（脚本会往 `.env` 里写 `QQ_DIGEST_WEB_HOST=127.0.0.1`）。要对外就改 `NOTICEHUB_WEB_HOST` 与 `NOTICEHUB_WEB_TOKEN`，前面套 Nginx / Caddy 做 TLS。Linux 版没有托盘，NapCat 得自己在 Docker 或另一台机器上跑（`docs/wiki/install.md:31-39`）。

### 前面挂反向代理时

- 反代只需要转一个上游：`http://127.0.0.1:8766`，全部路径都走它（`/api/`、`/js/`、`/calendar.ics` 都在同一个端口上）。
- 本程序不认 `X-Forwarded-*`，所以对外地址请用 `NOTICEHUB_WEB_BASE_URL` 明确告诉它，别指望它从请求头里猜。
- 反代自己要不要再做一层鉴权随你，但**不要**把 `?token=` 的地址贴进公开页面或群聊：URL 会进浏览器历史、进截图、进聊天记录，令牌就跟着扩散了。

## 备份

**停服务拷目录（最稳）**：停掉进程，整个 `data/` 打成一个包带走。WAL 模式下 `digest.sqlite3` 旁边有 `-wal` / `-shm` 两个文件，**必须一起拷**，只拷主文件会拿到不完整的数据。

**跑着的时候拷**：`GET /api/backup` 用 sqlite 的在线备份生成一个 zip（`noticehub/webapp.py:2918-2943`，里面是 `data/digest.sqlite3`）：

```bash
curl -H "X-Token: <令牌>" -o notice-hub-backup.zip http://127.0.0.1:8766/api/backup
```

这条路有前提：服务进程的临时目录得可写（它先备份到 `%TEMP%` / `/tmp` 下的临时目录再打包）。临时目录不可写时它返回 `{"ok": false, "code": "backup_failed"}`，不报假成功，也不会生成半截文件——这时候用上面停服务那个办法。

恢复就是把 `data/` 换回去，再启动。

## 升级

- **Docker**：`git pull && docker compose up -d --build`。卷里的数据不动。
- **systemd**：`cd ~/notice-hub && git pull && bash packaging/linux/install.sh`，然后 `systemctl --user restart notice-hub.service`。
- **安装包（Windows）**：覆盖安装，`data/` 与 `logs/` 原地保留。

升级前先备份。库结构升级是自动的，降级不保证。

## 首次部署检查清单

Docker 这条路没人替你验过，五条对完再交给别人用。命令都在仓库根目录跑。

**一、镜像起得来**。`docker compose up -d --build` 之后：

```bash
docker compose ps          # State 要是 Up，不是 Restarting 或 Exit
docker compose logs --tail 40
```

日志里不该有 `Traceback`、`ModuleNotFoundError`、`PermissionError`。构建阶段就失败的话，多半是 `requirements.txt` 里某个包在 slim 镜像上要编译——把报错的包名发出来，别硬试。

**二、端口通**。容器内是 8766，宿主要看 `${NOTICEHUB_WEB_PORT}`：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8766/api/health   # 期望 200
```

连不上先看 `docker compose ps` 里端口那列有没有 `0.0.0.0:8766->8766/tcp`；再看容器内 `docker compose exec noticehub curl -s http://127.0.0.1:8766/api/health`，容器内通、宿主不通就是端口映射或云主机安全组的问题。

**三、卷的权限**。容器里的进程是 root，宿主的 `./data`、`./logs` 第一次由 docker 建出来也是 root。换台机器搬过来、或者用非 root 用户跑 compose 时，会写不进去：

```bash
docker compose exec noticehub ls -l /app/data      # 要能看到 digest.sqlite3
sudo chown -R 1000:1000 data logs                  # 写不进去时这么改，把 1000 换成你的 uid
```

**四、健康检查真在跑**：

```bash
docker inspect --format '{{.State.Health.Status}}' noticehub   # 期望 healthy，最多等 30 秒再看
```

`unhealthy` 说明容器里的 `python -c urlopen(...)` 打不通 `/api/health`，先看日志里数据库那几行；`starting` 挂很久就是启动就失败了，翻 `docker compose logs`。

**五、令牌真的生效**：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://<你的地址>:8766/api/tasks              # 期望 401
curl -s -o /dev/null -w '%{http_code}\n' -H "X-Token: <令牌>" http://<你的地址>:8766/api/tasks   # 期望 200
```

两条都对才算门锁上了。第一条回 200 就别把它挂到公网上去。

## 令牌与暴露面

令牌就是这把服务的钥匙，当密码对待。这几件是真正会把服务裸出去的事：

- 把带 `?token=` 的地址发到群里、贴进文档、拍进截图。URL 会被别人存下来，等于把钥匙复印了。
- 反代放开了 `0.0.0.0` 却没设 `NOTICEHUB_WEB_TOKEN`——虽然程序在你监听非环回时会自动生成一个，但你把令牌留在日志里、又把日志挂到公网可读的地方，等于没设。
- 把整个 `data/` 目录打包交给别人。库里有令牌、有群号、有待办原文。

另外两件容易被忽略的：`/api/health` 对外开放，能看到服务活着、库好不好、上次推送时间（不含路径、令牌、群 ID）；`docs/wiki/map-api.md` 里那些接口都要令牌，例外只有健康检查和静态资源。
