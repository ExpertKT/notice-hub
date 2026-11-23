# 地图与校园接口

这一页是给要接这份数据的人看的：怎么鉴权、现在有哪些接口、字段什么意思、坐标怎么换算。示例里的响应都是 2026-11-23 在本机 8901 实例上真跑出来的（只读，令牌 `demo`），为了篇幅删掉了长数组，删的地方标了 `…`。

## 鉴权

除了静态资源、`/api/health`、`/health`、配对与接入向导，其它接口都要令牌。三种带法等价（`noticehub/webapp.py:1945-1955`）：

```bash
curl -H "X-Token: demo" "http://127.0.0.1:8901/api/agent/plan"
curl "http://127.0.0.1:8901/api/agent/plan?token=demo"
curl -b "qq_digest_token=<Cookie 值>" "http://127.0.0.1:8901/api/agent/plan"
```

用 `?token=` 进来时服务会顺手回一个会话 Cookie，之后同源请求就不必再带。令牌错或不带一律 `401 {"ok": false, "error": "invalid token"}`；浏览器直接打开（`Accept` 里有 `text/html`）会拿到一页说明怎么重开，不是 JSON。

## 只读出口：`GET /api/agent/plan`

今天怎么安排、地点表、行程、排不进去的，全在这一个响应里。`plan` 下面的键：

| 键 | 含义 |
| --- | --- |
| `date` / `weekday` | 按本地日期算的哪一天、星期几 |
| `origin` | 起点，通常是最后一节课那栋楼 |
| `windows` | 今天可用的空档（`start` / `end` / `minutes`） |
| `trips[]` | 每一趟：`zone`、`start_at`、`end_at`、`from_place`、`stops[]`、`distance_m`、`walk_minutes`、`line`、`line_detail` |
| `stops[]`（在趟里） | 一站：`kind`（task / routine）、`title`、`place`、`place_id`、`zone`、`arrive`、`leave`、`minutes`、`why`、`road` |
| `road` | `path` 是折线点数组，`degraded` 为真表示这段退回直线估（`reason` 说明原因） |
| `pois[]` | 全部可见地点：`id`、`name`、`x`、`y`、`zone`、`kind`、`floors`、`src` |
| `hidden_pois[]` | 藏起来的地点，只有 `id` 与 `name` |
| `unscheduled[]` | 排不进去的待办，带 `reason` 与 `reason_code`（`future_deadline` / `no_place` / …） |
| `counts` | `trips`、`stops`、`distance_m`、`unscheduled` 的分项计数 |
| `path` | 这个实例的数据目录里那份 `campus_poi.json` 的绝对路径 |

2026-11-23 在 8901 只读实例上实跑（只摘几行）：

```bash
curl -H "X-Token: demo" "http://127.0.0.1:8901/api/agent/plan"
```

```json
{
  "ok": true,
  "plan": {
    "date": "2026-11-23",
    "weekday": 1,
    "origin": {"id": "lide", "name": "立德楼", "zone": "教学区"},
    "counts": {"trips": 2, "stops": 5, "distance_m": 1044,
               "unscheduled": {"future_deadline": 1, "no_place": 2}},
    "pois": [
      {"id": "dorm_1", "name": "1号楼", "x": 160.9, "y": 691.6,
       "zone": "生活区", "kind": "dorm", "floors": 6, "src": "estimated"},
      …
    ],
    "trips": [
      {"zone": "教学区", "start_at": "15:40", "end_at": "16:36", "from_place": "lide",
       "stops": [
         {"kind": "task", "task_id": 2, "title": "找同学拿材料 立德楼512", "room": "",
          "place_id": "lide", "place_source": "text", "place": "立德楼", "zone": "教学区",
          "arrive": "15:40", "leave": "15:50", "minutes": 10,
          "why": "就在下课的这栋楼里，顺路先办",
          "road": {"path": [[357.7, 1101.0]], "degraded": false, "reason": "routed"}}
       ],
       "distance_m": 586, "walk_minutes": 9,
       "line_detail": [{"from": [357.7, 1101.0], "to": [345.4, 1255.6],
                        "mode": "grid", "crow": 155.1, "length": 337.3, "detour": 2.18}]}
    ]
  }
}
```

几个字段的意思：

- `x` / `y` 是校园米制平面坐标，`x` 向东、`y` 向南，单位米（见下面「坐标系」）。
- `src` 是坐标来源：`osm` / `osm-footprint`（OpenStreetMap 换算）、`estimated`（拟合或估算，界面上画虚线）、`custom`（自己在地图上加的）。
- `line_detail[].mode` 为 `grid` 或 `graph`：前者是快照格子上的折线，后者走了 `campus-osm.js` 里的路网；`detour` 是绕行倍数，超过 2.2 倍会退回直线并把 `degraded` 标真。
- `walk_minutes` 按 70 米/分钟折算（`noticehub/application/trips.py` 的 `WALK_M_PER_MIN`），每趟各自取整后相加。`line_detail` 里的 `crow` 是直线距离，`length` 是画出来的折线长度，两者不等是正常的。

## 改地图上的地点：`POST /api/agent/campus/poi`

只接受 POST。请求体是 JSON，`action` 六种：`add` / `edit` / `move` / `hide` / `unhide` / `remove`（`noticehub/application/agent_plan.py:990` 的 `_poi_actions()`，校验在 `:1126-1127`）。成功返回 `200`，并且顺手带上重算过的 `plan`；参数不对返回 `400` 和一句中文原因。

自己加的点写进 `<data_dir>/campus_poi.json`，编号 `custom_1`、`custom_2`……；内置 27 条的改动写进 `campus_poi_override.json`，只存被改过的字段，删掉那个文件就回到出厂。

**加一处**（名字必填，坐标必填）：

```bash
curl -X POST -H "X-Token: demo" -H "Content-Type: application/json" \
  -d '{"action":"add","name":"接口文档示例点","x":100,"y":200}' \
  http://127.0.0.1:8901/api/agent/campus/poi
```

同一条请求体发到同一实例即可（把 `8901` 换你那份的端口）：示例里的写操作会真的写进那份 `data` 目录，别对着别人的实例试。

```json
{"ok": true, "poi": {"id": "custom_1", "name": "接口文档示例点", "aliases": [], "zone": "自定义",
 "x": 100.0, "y": 200.0, "kind": "other", "open": "", "floors": 0}, "count": 28, "plan": {…}}
```

`count` 是地点总数（27 条内置 + 自己加的）。

**改名**：

```json
// 请求 {"action":"edit","id":"custom_1","name":"接口文档示例点改名"}
{"ok": true, "poi": {"id": "custom_1", "name": "接口文档示例点改名"}}
```

**挪位置**：

```json
// 请求 {"action":"move","id":"custom_1","x":120.5,"y":210.5}
{"ok": true, "poi": {"id": "custom_1", "x": 120.5, "y": 210.5}}
```

**藏起来 / 恢复**（内置点只能藏，不能删）：

```json
// 请求 {"action":"hide","id":"custom_1"}
{"ok": true, "poi": {"id": "custom_1", "hidden": true}}
// 请求 {"action":"unhide","id":"custom_1"}
{"ok": true, "poi": {"id": "custom_1", "hidden": false}}
```

藏起来的点不出现在地图和行程里，但出现在 `plan.hidden_pois`。

**删掉自己加的点**：

```json
// 请求 {"action":"remove","id":"custom_1"}
{"ok": true, "poi": {"id": "custom_1", "removed": true}, "count": 0, "removed": "custom_1"}
```

这里的 `count` 是剩下的**自定义**点条数，和 `add` 的 `count` 不是一个口径。

**两个会遇到的 400**：

```json
// 请求 {"action":"delete","id":"custom_1"}
{"ok": false, "error": "action 只能是 add、edit、move、hide、unhide、remove"}
// 请求 {"action":"remove","id":"dorm_1"}
{"ok": false, "error": "「1号楼」是内置地点，不能删，改成隐藏就不在地图和行程里出现了"}
```

内置点不给删是因为它的坐标来自 OpenStreetMap 那份表，删掉就把来源一起丢了。

## 只读的地点列表：`GET /api/agent/campus/poi`

和上面那个改地点的接口是同一个地址，只是方法不同：`POST` 改，`GET` 读。认证一样（`X-Token` / Cookie / `?token=`）。返回 `{ok, count, pois: […], projection: {…}}`：

| 键 | 含义 |
| --- | --- |
| `ok` | 成功为 `true` |
| `count` | 地点条数（含藏起来的，和 `plan.pois` 的数组长度不是一回事） |
| `pois[]` | 每条和 `plan.pois` 里的形状一致：`id`、`name`、`aliases`、`zone`、`x`、`y`、`kind`、`floors`、`src`，藏起来的还带 `hidden` |
| `projection` | 平面坐标的投影参数，和 `campus-geo.json` 里那份同源 |

这条接口在 2026-11-23 18:19 于 8901 上实测通了（那天早上它还返回 `404 {"ok": false, "error": "not found"}`，所以旧版这一节写的是「还没落地」）。同一句请求在第 1 节的三种鉴权带法下都成立，未认证仍是 401。

```bash
curl -s "http://127.0.0.1:8901/api/agent/campus/poi?token=demo"
```

```json
{
  "ok": true,
  "count": 27,
  "pois": [
    {"id": "dorm_1", "name": "1号楼", "x": 160.9, "y": 691.6, "zone": "生活区",
     "kind": "dorm", "floors": 6, "src": "estimated", "aliases": []},
    {"id": "canteen1", "name": "第一餐厅", "x": 262.8, "y": 823.1, "zone": "生活区",
     "kind": "food", "floors": 2, "src": "osm", "aliases": ["一食堂", "第一食堂"]},
    …
  ],
  "projection": {"origin": {"lat": 31.716299, "lon": 119.815803},
                 "metersPerPixel": 0.9, "x": "east", "y": "south"}
}
```

2026-11-23 在 8901 上实测：`count` 27、`pois` 27 条，和同一时刻 `GET /api/agent/plan` 的 `plan.pois` 逐条一致（那份实例没有藏起来的点；有的话 `count` 会把它们算进来，`plan.pois` 不会）。每条带的 `aliases` 是这份接口独有的，`plan.pois` 里没有。

**改地点的写接口还是上面那个 `POST`**（`add` / `edit` / `move` / `hide` / `unhide` / `remove`），落盘在 `<data_dir>/campus_poi.json`，同 id 覆盖内置那条；这个文件写坏了不影响启动，按没写处理。


## 坐标系

三套坐标，别混：

1. **校园米制平面**：`x` 向东、`y` 向南，单位米，原点在校区西北角。`/api/agent/plan` 里的 `x` / `y`、路网的折线点、`line` 都是这一套。
2. **经纬度**：每个地点另带 `lng` / `lat`，是从 OSM 换算出来的真坐标。
3. **快照像素**：早期平面图的坐标，用来往设计稿上对齐，新代码不用它。

投影参数在 `noticehub/web_static/js/campus-geo.json` 的 `projection` 字段里，2026-11-23 从 8901 取到的实测值：

```bash
curl -s "http://127.0.0.1:8901/js/campus-geo.json"
```

```json
{"origin": {"lat": 31.716299, "lon": 119.815803}, "metersPerPixel": 0.9, "x": "east", "y": "south"}
```

换算：`经度 = lon + x / (111320 × cos(lat))`，`纬度 = lat - y / 110540`。`metersPerPixel` 是旧快照的比例尺，新代码用不到，留着是为了让老坐标还能对回原图。

同一份文件里还有 `planToSnapshot`（平面坐标 → 快照像素，含 8.9° 旋转与 1.019 缩放，注释写了六栋同名楼拟合的中位残差 11.5 px）与 `pois` 表，一个地点长这样：

```json
{"name": "立德楼", "px": [357.7, 1101.0], "src": "estimated",
 "from_plan": [430.2, 850.5], "lng": 119.819203, "lat": 31.707398}
```

## 照着写一张新校园地图

想把这份东西搬到别的校区，按顺序做四件事。细节契约见 [地图 Provider 接入](map-providers.md)，这里只给顺序。

**一、地点表**。内置 27 条在 `noticehub/application/campus.py` 的 `DEFAULT_POIS`（`:46-76`），每条有 `id`、`name`、`aliases`、`zone`、`kind`、`floors`。换校时不用改代码：把地点写进数据目录的 `campus_poi.json`，它盖在出厂表上。`zone` 决定它分到哪一趟，内置那批取值是 `教学区` / `生活区` / `文体区`；自己在设置页加的（`POST /api/agent/campus/poi` 带 `zone`）只能选这三个之一，不填则落在 `自定义`，所以它自己单开一趟。行程里没有片区的地点一律按 `未分区` 分组。

**二、坐标表**。`noticehub/web_static/js/campus-geo.json` 的 `pois` 是按 `id` 索引的坐标，`px` 是米制平面坐标 `[x, y]`，`src` 标来源，有 OSM 的就顺手写 `lng` / `lat`。`projection.origin` 填你校区的西北角经纬度。楼画不出来时界面上就没有这栋楼——**没有坐标的地点不会被编一个位置出来**，这是故意的（`noticehub/application/campus.py:105-111`）。

**三、路网**。`noticehub/web_static/js/campus-osm.js` 是折线路网，行程里那些绕着楼走的线从这儿来。没有路网也跑得动：`line_detail[].mode` 会全是 `grid`，`detour` 超过 2.2 倍就退回直线并标 `degraded: true`，界面上写「按直线估」。

有一点必须先说清，免得照着以为能贴路：**本校区 OSM 里没有步行道图层**。拿 Overpass 按校园包围盒重抓一遍，91 条 way 是 service 61 / tertiary 15 / primary 6 / secondary 4 / residential 4 / pedestrian 1，`footway`、`path`、`steps` 一条都没有——取数脚本 `nh-tmp/osm_fetch_campus.py` 对 `highway` 没有白名单（`:112-114` 只要带 `highway` 就原样落 `kind`），所以这是我们抓不到，不是我们筛掉了。因此图书馆、宿舍这些楼最近的登记道路在 60–100 米外，`campus_roads` 的 `_graph_leg` 因为超过 `GRAPH_MAX_DETOUR` 直接弃用路网方案。**距离按可通行区域估算**，别写成「沿路网」——路网只用来判断哪边过不去（楼、水面），不是用来量里程的。

同理，图上看着「明明有两条路隔十几米」的地方，往往是真不连：例如 OSM `way/1029961440` 与 `way/1029961441` 两个端点相距 17.7 米，中间横着一条 `waterway=stream`，图上本来就有阻断。所以 351 对地点里 73 对仍标「按直线估」，是数据没有路，不是算法绕不出来。

两句话把这套东西的定位钉住，被人问起时照这个答：

- **这是示意校园图，不是导航地图。** 底图是我们自己画的（楼块、水面、绿地、运动场），不接高德 / 百度这类地图厂商。模式条上高德与百度两档默认是灰的（缺 key，`title` 里写了为什么灰），点一下只会弹出填 key 的面板，填了才有机会去加载厂商 SDK；OSM 档不需要密钥、直接可用。这几档都不影响自绘那张图。比例、楼形都是示意，图上标的「校园示意，非精确比例」就是这个意思。
- **路线是楼间道路图算出来的，不是厂商给的导航线路。** 起点终点是地点表里的两个坐标，中间走 `campus-osm.js` 那张楼间路网；路网里没有可走通路时（隔水、绕太远），就退回两点直线并标「按直线估」。所以地图上会同时出现两种线：一种绕楼绕水、贴着路走，一种直接两点连一条——后者不是画错了，是那一段确实无路可走，`line_detail[].degraded` 为真。

**四、底图（可选，默认没接）**。自绘那张图不依赖任何厂商；底图外挂三档，两档要密钥、一档不要：高德与百度要 key，OSM 不需要密钥、恒可用。key 走 `NOTICEHUB_AMAP_JS_KEY`（另外 `NOTICEHUB_AMAP_JS_SECURITY_CODE` 是它的安全码）、`NOTICEHUB_BAIDU_JS_AK`，也能在地图模式条里现填，落 `<data_dir>/map_keys.json`（明文存在本机，不上传），环境变量优先于文件。后端 `GET /api/agent/map/config` 里 `amap` / `baidu` 的 `enabled` 由有没有 key 决定（没 key 就是 `false`，前端只给灰态），`osm.enabled` 是恒 `true`。写 key 的接口 provider 只认 `amap` / `baidu` / `osm` 三个白名单值，改 OSM 的瓦片不会顺手把高德的 key 抹掉（没传的字段保持原值）。OSM 只要一个瓦片源地址：`NOTICEHUB_OSM_TILE`（也能写进 `map_keys.json` 的 `osm.tile`），不配就用默认 `https://tile.openstreetmap.de/{z}/{x}/{y}.png`（官方 `tile.openstreetmap.org` 在这台机器上 20 秒不通，所以默认走 FOSSGIS 镜像，同一份 OSM 数据、同一份 ODbL 署名）。要注意两点：一是瓦片被墙、或域名没进厂商白名单时会静默留一块灰（`noticehub/web_static/js/trip.js:1744` 的注释写的就是这件事），二是高德 / 百度这两档只在本机用自填 key 走过脚本加载，**没在正式实例上验证过能真出图**，别把它当现成功能承诺给用户。用 OSM 数据要按 ODbL 1.0 署名，界面上那行 `© OpenStreetMap contributors` 就在地图右下角。

改完重启服务再看：`campus-geo.json` 是静态文件，浏览器可能还拿着旧的，强制刷新一次。
