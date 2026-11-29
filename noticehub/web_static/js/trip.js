/* 今天几趟：左边校园地图，右边一趟一趟的行程。
   数字全来自 /api/agent/plan（服务端用同一套排程算出来的），页面不自己编。
   接口没开时如实说一句，不要留一块转圈的空面板。 */
(function () {
  'use strict';

  var PLAN = '/api/agent/plan';
  var ROUTINES = '/api/agent/routines';
  var SCHEDULE = '/api/agent/schedule';
  var state = { plan: null, route: null, busy: false };
  // 输入框原来的提示语：标了位置就还原它，别把例句永久换掉。
  var chatHint = null;

  function $(id) { return document.getElementById(id); }
  function esc(text) {
    return String(text == null ? '' : text).replace(/[&<>"]/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch];
    });
  }
  function token(name) {
    return window.getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  // 路线走向两档：绕楼 = 用后端算好的折线（trip.line，绕开楼体），直线 = 楼与楼直连。
  // 键跟 js/map3d.js 共用，切一次两边都跟着变；存在本地，刷新还在。
  function lineMode() {
    try {
      return localStorage.getItem('nh_map_line') === 'straight' ? 'straight' : 'road';
    } catch (e) {
      return 'road';
    }
  }

  // 一趟要画的点（平面图坐标）。沿路档直接用后端那条线（它含起点），
  // 老数据没有 line 就退回「起点 + 各站」直连，图不能因此空着。
  function tripPoints(trip, origin, byId) {
    if (lineMode() === 'road' && trip.line && trip.line.length >= 2) return trip.line;
    var path = [];
    var firstPlace = trip.stops && trip.stops.length ? byId[trip.stops[0].place_id] : null;
    if (origin && firstPlace && origin.id !== firstPlace.id) path.push([origin.x, origin.y]);
    (trip.stops || []).forEach(function (stop) {
      var poi = byId[stop.place_id];
      if (poi) path.push([poi.x, poi.y]);
    });
    return path;
  }
  // 把每条腿的 stop.road.path 缝成整趟的 trip.line（米制坐标，贴路网绕楼走）。
  // 某条腿 degraded 或没有 path（没接上路网）就退回两端直连——红字那行会标「按直线示意」。
  // 后端只给每站的 stop.road，从不拼 trip.line，所以这两处画线一直退化成站站直连。
  // ponytail: 若后端某天自己给 trip.line，删掉这段客户端缝合
  function buildTripLines(plan) {
    var byId = {};
    (plan.pois || []).forEach(function (p) { byId[p.id] = p; });
    (plan.trips || []).forEach(function (trip) {
      if (trip.line && trip.line.length > 1) return; // 后端已给整趟折线就不动
      var line = [];
      (trip.stops || []).forEach(function (stop) {
        var poi = byId[stop.place_id];
        if (!poi) return;
        var road = stop.road;
        var path = road && road.degraded !== true && road.path && road.path.length > 1 ? road.path : null;
        if (path) {
          path.forEach(function (pt) {
            var last = line[line.length - 1];
            if (!last || last[0] !== pt[0] || last[1] !== pt[1]) line.push([pt[0], pt[1]]);
          });
        } else {
          var last = line[line.length - 1];
          if (!last || last[0] !== poi.x || last[1] !== poi.y) line.push([poi.x, poi.y]);
        }
      });
      if (line.length > 1) trip.line = line;
    });
  }
  // 拖动转的是这个角（弧度），0 就是默认这张 45° 的等距图。转完存本地，刷新还在。
  var view = { angle: 0 };
  try {
    var savedAngle = parseFloat(localStorage.getItem('nh_map_angle'));
    if (isFinite(savedAngle)) view.angle = savedAngle;
  } catch (e) { view.angle = 0; }

  // 每种楼的footprint和层高（米）。只让图看起来是立起来的，不是施工图。
  // 尺寸比早先那版收了一圈：坐标换成 OSM 真值以后，图文信息中心楼、图书馆、武进楼
  // 这几栋本来就挨着三四十米，76×44 的方块会互相压住、把隔壁的楼名盖掉。
  var BOX = {
    teach: [58, 34, 18], library: [56, 38, 20], office: [52, 30, 22],
    food: [54, 40, 10], shop: [36, 26, 8], parcel: [30, 24, 6],
    dorm: [50, 26, 12], health: [40, 28, 12], sport: [86, 56, 16],
    hall: [48, 34, 12], gate: [44, 10, 5]
  };
  // 窄屏上优先写名字的楼。id 必须是 campus-geo.json 里真实存在的键，
  // 以前这里写着 ligonglou（不存在的 id），立功楼于是永远进不了这张「必写」名单。
  var NAMED = ['ligong', 'lide', 'lixing', 'tuwen', 'library', 'boyaju',
    'canteen1', 'gym'];
  // 3D 那边（js/map3d.js）也用这张表：尺寸和「哪几栋要写名字」只留一份。
  window.nhMapModel = { size: BOX, named: NAMED };

  function drawStrip(plan, host, byId) {
    var trips = plan.trips || [];
    if (!trips.length) { host.innerHTML = '<p class="trip-strip-empty">今天还没有要出门的事</p>'; return; }
    var html = trips.map(function (trip, ti) {
      // 同一趟里相邻两站是同一个地方时合成一条「×2」，别画成「第一餐厅 → 第一餐厅」；
      // 只合相邻且地名原文相同的，中间隔了别的站的不合，地名不模糊匹配。只动显示层，趟本身不变。
      var stops = [];
      (trip.stops || []).forEach(function (stop) {
        var last = stops[stops.length - 1];
        if (last && last.place === stop.place) { last.count += 1; return; }
        stops.push({ place: stop.place, arrive: stop.arrive, count: 1 });
      });
      stops = stops.map(function (stop) {
        return '<span class="trip-strip-stop"><b>' + esc(stop.arrive || '') + '</b>' + esc(stop.place || '') +
          (stop.count > 1 ? ' ×' + stop.count : '') + '</span>';
      }).join('<span class="trip-strip-arrow">→</span>');
      return '<div class="trip-strip-row"><span class="trip-strip-tag" data-trip="' + (ti + 1) + '">第' + (ti + 1) + '趟</span>' +
        strips(stops) + '</div>';
    }).join('');
    host.innerHTML = '<div class="trip-strip">' + html + '</div>';
  }

  function strips(inner) { return '<div class="trip-strip-line">' + inner + '</div>'; }
  // 主图和拖动放大镜共用同一份俯视图，不截取 3D 画布冒充平面图。
  function planeMap(plan, width, height, center, scale) {
    var data = window.NH_CAMPUS_OSM || {};
    var pois = plan.pois || [];
    var points = [].concat.apply([], data.campus || []);
    if (!points.length) points = pois.map(function (p) { return [p.x, p.y]; });
    if (!points.length) return null;
    var xs = points.map(function (p) { return p[0]; });
    var ys = points.map(function (p) { return p[1]; });
    var x0 = Math.min.apply(null, xs), x1 = Math.max.apply(null, xs);
    var y0 = Math.min.apply(null, ys), y1 = Math.max.apply(null, ys);
    scale = scale || Math.min((width - 100) / Math.max(1, x1 - x0), (height - 48) / Math.max(1, y1 - y0)) * planeZoom;
    center = center || { x: (x0 + x1) / 2, y: (y0 + y1) / 2 };
    var vw = width / scale, vh = height / scale;
    var frame = { x: center.x - vw / 2, y: center.y - vh / 2, scale: scale };
    var out = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="' + frame.x + ' ' + frame.y + ' ' + vw + ' ' + vh + '" aria-hidden="true">'];
    out.push('<rect x="' + frame.x + '" y="' + frame.y + '" width="' + vw + '" height="' + vh + '" fill="' + token('--map-ground') + '"/>');
    function polygon(pts, color) {
      out.push('<polygon points="' + pts.map(function (p) { return p.join(','); }).join(' ') + '" fill="' + token(color) + '"/>');
    }
    function waterArea(shape) {
      return Math.abs(shape.pts.reduce(function (sum, p, i, pts) {
        var next = pts[(i + 1) % pts.length];
        return sum + p[0] * next[1] - next[0] * p[1];
      }, 0) / 2);
    }
    // 大湖在校园底色下，小塘在上，与 3D 底图层级一致。
    (data.water || []).filter(function (shape) { return waterArea(shape) >= 20000; }).forEach(function (shape) { polygon(shape.pts, '--map-water'); });
    (data.campus || []).forEach(function (ring) { polygon(ring, '--map-campus'); });
    (data.water || []).filter(function (shape) { return waterArea(shape) < 20000; }).forEach(function (shape) { polygon(shape.pts, '--map-water'); });
    [['green', '--map-green'], ['sport', '--map-green']].forEach(function (item) {
      (data[item[0]] || []).forEach(function (shape) { polygon(shape.pts, item[1]); });
    });
    (data.roads || []).forEach(function (road) {
      out.push('<polyline points="' + road.pts.map(function (p) { return p.join(','); }).join(' ') + '" fill="none" stroke="' + token('--map-road-line') + '" stroke-width="6" stroke-linecap="round"/>');
    });
    var byId = {}, live = {};
    pois.forEach(function (p) { byId[p.id] = p; });
    (plan.trips || []).forEach(function (trip, ti) {
      (trip.stops || []).forEach(function (stop) { live[stop.place_id] = true; });
      var line = tripPoints(trip, plan.origin && byId[plan.origin.id], byId);
      if (line.length > 1) out.push('<polyline points="' + line.map(function (p) { return p.join(','); }).join(' ') + '" fill="none" stroke="' + token(ti ? '--map-road2' : '--map-road1') + '" stroke-width="' + (2 / scale) + '"/>');
    });
    var taken = [];
    // 手机上的地图框不到 420px：十几个「N号楼」编号挤在一条视线上，读不出是哪栋，还糊住湖和路。
    // 窄屏只留真正会去的地方（餐厅、图书馆、教学楼、体育馆、运动场），编号放进楼块的
    // <title>（悬停或长按能看），行程里的站点无论如何都照写。桌面宽度一个字不减。
    var narrowPlane = width < 420;
    pois.slice().sort(function (a, b) { return Number(!!live[b.id]) - Number(!!live[a.id]); }).forEach(function (p) {
      var size = BOX[p.kind] || [52, 34, 12];
      out.push('<rect x="' + (p.x - size[0] / 2) + '" y="' + (p.y - size[1] / 2) + '" width="' + size[0] + '" height="' + size[1] + '" rx="4" fill="' + token(live[p.id] ? '--map-top-live' : '--map-top') + '" stroke="' + token('--map-stroke') + '"><title>' + esc(p.name) + '</title></rect>');
      if (narrowPlane && !live[p.id] && /^\d+号楼$/.test(p.name)) return;
      var box = { x: (p.x - frame.x) * scale, y: (p.y - frame.y) * scale + 16, w: p.name.length * 11 + 4 };
      if (box.x < box.w / 2 || box.x + box.w / 2 > width || box.y < 12 || box.y > height - 4) return;
      if (taken.some(function (q) { return Math.abs(q.x - box.x) < (q.w + box.w) / 2 + 4 && Math.abs(q.y - box.y) < 16; })) return;
      taken.push(box);
      out.push('<text x="' + p.x + '" y="' + (p.y + 16 / scale) + '" text-anchor="middle" font-size="' + (11 / scale) + '" fill="' + token('--map-label') + '">' + esc(p.name) + '</text>');
    });
    out.push('</svg>');
    frame.html = out.join('');
    return frame;
  }

  function drawPlane(plan, host) {
    if (window.nhMap3d) window.nhMap3d.dispose(host);
    var box = host.getBoundingClientRect();
    planeFrame = planeMap(plan, box.width, box.height, planeCenter);
    if (!planeFrame) return;
    host.innerHTML = planeFrame.html;
    host.dataset.mapPlane = '2d';
    drawMeta(plan);
    fillHere();
    positionHere(plan);
    var zoom = mapWrap().querySelector('.map3d-zoom');
    if (zoom) zoom.hidden = true;
  }

  // 别的板块要一张只读的 2D 校园图（设置页「校园地图」卡）：画的是 planeMap 出的同一张
  // SVG，取点用的是主页 2D 的同一条算术（pickAt 的 2D 分支）。不读主页的 planeFrame /
  // planeCenter，也不碰主页那枚针，所以两边永远是同一张底图、同一套坐标。
  function mountPlane(host, plan, opts) {
    opts = opts || {};
    if (!host || !plan) return null;
    var frame = null;
    var marker = null;
    var last = null;
    var themeWatch = null;
    function paint() {
      var box = host.getBoundingClientRect();
      if (!box.width || !box.height) return false;
      var next = planeMap(plan, box.width, box.height, opts.center || null);
      if (!next) return false;
      frame = next;
      host.innerHTML = next.html;
      host.dataset.mapPlane = '2d';
      if (!marker) {
        // 与主页那枚针同一套 class：针的形状、配色都从页面样式来，这里不另画圆点。
        marker = document.createElement('span');
        marker.className = 'map-here-marker is-active';
        var dot = document.createElement('span');
        dot.className = 'map-here-dot';
        marker.appendChild(dot);
      }
      marker.hidden = true;
      host.appendChild(marker);
      return true;
    }
    if (!paint()) return null;
    var api = {
      // 屏幕点 → 校区坐标：与主页 2D 的 pickAt 同一行算术。
      pick: function (clientX, clientY) {
        var rect = host.getBoundingClientRect();
        return {
          x: frame.x + (clientX - rect.left) / frame.scale,
          y: frame.y + (clientY - rect.top) / frame.scale
        };
      },
      mark: function (x, y) {
        if (!marker || !isFinite(x) || !isFinite(y)) return;
        last = { x: Number(x), y: Number(y) };
        marker.hidden = false;
        // 针是 44px 的盒子、锚点在中心，和主页 placeHereMarker 一样往左上各推 22。
        placeHereMarker(marker, (last.x - frame.x) * frame.scale, (last.y - frame.y) * frame.scale);
      },
      // 换数据、换主题之后重画；定下来的点跟着回来。
      redraw: function (nextPlan) {
        if (nextPlan) plan = nextPlan;
        if (!paint()) return;
        if (last) api.mark(last.x, last.y);
      },
      destroy: function () {
        if (themeWatch) { themeWatch.disconnect(); themeWatch = null; }
      }
    };
    // 点一下取一个点：拖动（>8px）不算点，控件上的点击不算点——与 bindPicking 同一条判据。
    var downAt = null;
    host.addEventListener('pointerdown', function (event) {
      downAt = { x: event.clientX, y: event.clientY };
    });
    host.addEventListener('pointermove', function (event) {
      if (typeof opts.onMove !== 'function') return;
      var at = api.pick(event.clientX, event.clientY);
      if (isFinite(at.x) && isFinite(at.y)) opts.onMove(at);
    });
    host.addEventListener('pointerup', function (event) {
      if (!downAt) return;
      var moved = Math.abs(event.clientX - downAt.x) + Math.abs(event.clientY - downAt.y);
      downAt = null;
      // 拖动地图不算点位置，不然每拖一下都落一个点。
      if (moved > 8) return;
      if (event.target.closest && event.target.closest('.map-modes, .map-keys, .map3d-zoom, .map-add, .map-place-tool')) return;
      var at = api.pick(event.clientX, event.clientY);
      if (!isFinite(at.x) || !isFinite(at.y)) return;
      if (typeof opts.onPick === 'function') opts.onPick(at);
    });
    // 主题是 data-theme 切换、颜色在 SVG 里是烤进去的：跟主页一样盯一眼属性，换了就重画。
    if (window.MutationObserver) {
      themeWatch = new MutationObserver(function () { api.redraw(); });
      themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    }
    return api;
  }

  // 「绕楼」这一档到底是真沿路网走，还是只是在楼块之间绕了个弯：后端算完每段走法，
  // 这里如实说出来（tooltip + 切换时的一句提示），不自己猜——绕楼体硬画出来的弯
  // 不能冒充路网，那是用户最能一眼看穿的地方。
  function lineSummary(plan) {
    var counts = { graph: 0, grid: 0, straight: 0 };
    var total = 0;
    (plan && plan.trips ? plan.trips : []).forEach(function (trip) {
      (trip.line_detail || []).forEach(function (leg) {
        if (counts[leg.mode] === undefined) return;
        counts[leg.mode] += 1;
        total += 1;
      });
    });
    return { counts: counts, total: total };
  }

  function lineNoteText(plan) {
    var sum = lineSummary(plan);
    if (!sum.total) return '绕开楼体走：这一段还没有路网数据，先按楼块绕';
    var parts = [];
    if (sum.counts.graph) parts.push(sum.counts.graph + ' 段沿校园路网');
    if (sum.counts.grid) parts.push(sum.counts.grid + ' 段楼间没路、只能绕楼体');
    if (sum.counts.straight) parts.push(sum.counts.straight + ' 段直连');
    return '绕开楼体走：' + parts.join('，');
  }

  function applyLineNote(plan) {
    var wrap = mapWrap();
    var button = wrap && wrap.querySelector('[data-map-line="road"]');
    if (!button) return;
    var text = lineNoteText(plan);
    button.title = text;
    button.setAttribute('data-line-note', text);
  }

  function drawMap(plan) {
    if (state.route) plan = { pois: plan.pois, origin: null, trips: [{ stops: state.route.poi_ids.map(function (id, index) {
      return { place_id: id, place: state.route.order[index] };
    }) }] };
    applyLineNote(plan);
    var host = $('trip-map');
    if (!host) return;
    // 在线底图档自己画（js/map3d.js 这时候不该再往隐藏的画布里画），只重画我们这层。
    if (mode.id !== 'sketch') { drawOverlay(); return; }
    var pois = plan.pois || [];
    if (!pois.length) { host.innerHTML = ''; return; }
    var byId = {};
    pois.forEach(function (p) { byId[p.id] = p; });

    var origin = plan.origin ? byId[plan.origin.id] : null;
    var stops = [];
    (plan.trips || []).forEach(function (trip, ti) {
      (trip.stops || []).forEach(function (stop, si) {
        var poi = byId[stop.place_id];
        if (poi) stops.push({ poi: poi, trip: ti, n: stops.length + 1 });
      });
    });
    var liveTrip = {};
    stops.forEach(function (item) { liveTrip[item.poi.id] = item.trip; });

    var box = host.getBoundingClientRect();
    // 面板藏着（切到别的页签）或正在收合时宽度量到的是 0：拿这个尺寸画出来就是一坨糊的取景，
    // 而且画完再没人叫它（用户报的「3D 地图有时候不显示」）。等 ResizeObserver 叫醒，见 boot。
    // 高度不参与这个判断：对话态把画布压扁之后只剩三十几像素，那正是要换行程条的时候，
    // 按 40 卡住它会让扁带上什么都不画（实测 35 高、空白）。
    if (box.width < 40) return;
    var W = Math.max(220, box.width);
    var Hh = Math.max(120, box.height);
    // 对话态把地图压成一条扁带，等距图塞不进去（横向 7:1 怎么缩都是小方块），
    // 换成横向的行程条：还是这一趟的时间顺序，但按一条线读。
    // 判据取外面那只面板的高度，不是画布自己的：画布是 flex:1，行程条一进来自家的工具栏
    // 就被 :has(.trip-strip) 收掉，画布反而从 185 涨到 255——拿它当判据等于自己喂自己，
    // 3D（185<200）↔ 行程条（255≥200）无限来回，1280 桌面上真的在抖。
    if ((host.parentNode ? host.parentNode.getBoundingClientRect().height : box.height) < 200) {
      // 扁带上不画 3D：先把上一块的画布和 GL 资源收掉，别留着一个不显示的渲染器占显存。
      if (window.nhMap3d) window.nhMap3d.dispose(host);
      drawStrip(plan, host, byId);
      positionHere(plan);
      return;
    }
    // 有 WebGL 就把这张图交给 3D（js/map3d.js），楼是真体块、带光和影子。
    // 没有就往下走这套 SVG：同一份数据，只是画法不同，不能因为显卡不行就没有地图。
    if (mapView === '2d') { drawPlane(plan, host); return; }
    host.dataset.mapPlane = '3d';
    if (window.nhMap3d && window.nhMap3d.draw(host, plan)) {
      drawMeta(plan);
      // 「我在…」的选项以前只由 2D/等距那两条路填（drawPlane / SVG 分支末尾），走 WebGL 这条
      // 直接 return，下拉就永远是空的——手机默认 3D，等于标不了起点。填在这里，三条路都覆盖。
      fillHere();
      // map3d 的画是丢进 rAF 的，camera 这一刻还没就位：等一帧再钉针，
      // 之后的转角/缩放由 boot 里挂的 onPaint 跟着挪。
      window.requestAnimationFrame(function () { positionHere(plan); });
      return;
    }
    // 又窄又高（手机竖屏）或又宽又扁（对话态顶部那条）都按高度铺满，横向裁两头。
    var ratio = W / Hh;
    var narrow = ratio < 2.0 || ratio > 4.0;

    // 视角：楼的四角、路线、编号都跟着这个角转，取景也照转过的位置重算，
    // 不然转完楼会转出画框。
    var cosA = Math.cos(view.angle);
    var sinA = Math.sin(view.angle);
    function flat(x, y) {
      var rx = x * cosA - y * sinA;
      var ry = x * sinA + y * cosA;
      return [(rx - ry) * 0.866, (rx + ry) * 0.5];
    }
    function cornersOf(p) {
      var size = BOX[p.kind] || [52, 34, 12];
      var hw = size[0] / 2; var hd = size[1] / 2;
      return [[p.x - hw, p.y - hd], [p.x + hw, p.y - hd], [p.x + hw, p.y + hd], [p.x - hw, p.y + hd]];
    }

    // 取景：有行程就贴着这一趟画（否则整片校园缩成一堆小方块），没有就画全校。
    var minU = Infinity; var maxU = -Infinity; var minV = Infinity; var maxV = -Infinity;
    var framed = [];
    if (stops.length) {
      stops.forEach(function (item) { framed.push(item.poi); });
      if (origin) framed.push(origin);
    } else {
      framed = pois;
    }
    framed.forEach(function (p) {
      cornersOf(p).forEach(function (corner) {
        var f = flat(corner[0], corner[1]);
        if (f[0] < minU) minU = f[0]; if (f[0] > maxU) maxU = f[0];
        if (f[1] < minV) minV = f[1]; if (f[1] > maxV) maxV = f[1];
      });
    });
    // 边距按像素留：楼名在楼底下一行、编号在楼顶上，各留 40/34 就够；按米留会把图缩得太小。
    var spanU = maxU - minU; var spanV = maxV - minV;
    var roomX = 80; var roomY = 68;
    // 竖屏按高度铺满；对话态那条扁带按宽度铺满（看的是横向有哪几站，纵向裁掉没关系）。
    // 再留 8%：这一趟之外的楼也会画出来，贴到画框边上就被切一半，看着像张破图。
    var S;
    if (ratio < 2.0) S = ((Hh - roomY) / spanV);
    else if (ratio > 4.0) S = ((W - roomX) / spanU);
    else S = Math.min((W - roomX) / spanU, (Hh - roomY) / spanV);
    S *= 0.92;
    var ox = (W - spanU * S) / 2 - minU * S;
    var oy = (Hh - spanV * S) / 2 - minV * S;
    function SX(x, y) { return ox + flat(x, y)[0] * S; }
    function SY(x, y) { return oy + flat(x, y)[1] * S; }
    sketchFrame = {
      at: function (x, y) { return { x: SX(x, y), y: SY(x, y) }; },
      pick: function (px, py) {
        var u = (px - ox) / S / .866, v = (py - oy) / S * 2;
        var rx = (u + v) / 2, ry = (v - u) / 2;
        return { x: rx * cosA + ry * sinA, y: -rx * sinA + ry * cosA };
      },
      scale: S
    };

    var out = [];
    out.push('<svg viewBox="0 0 ' + W.toFixed(0) + ' ' + Hh.toFixed(0) + '" preserveAspectRatio="xMidYMid meet" aria-hidden="true">');
    out.push('<rect x="0" y="0" width="' + W.toFixed(0) + '" height="' + Hh.toFixed(0) + '" fill="' + token('--map-ground') + '"/>');

    // 楼的顶面和两个侧面；按 x+y 从小到大画，前面的自然盖住后面的。
    pois.slice().sort(function (p, q) { return flat(p.x, p.y)[1] - flat(q.x, q.y)[1]; }).forEach(function (p) {
      var size = BOX[p.kind] || [52, 34, 12];
      var hw = size[0] / 2; var hd = size[1] / 2; var hh = size[2] * 1.6;
      var live = liveTrip[p.id] !== undefined;
      var fillTop = token(live ? '--map-top-live' : '--map-top');
      var fillA = token(live ? '--map-a-live' : '--map-a');
      var fillB = token(live ? '--map-b-live' : '--map-b');
      var stroke = token('--map-stroke');
      function T(x, y) { return SX(x, y).toFixed(1) + ',' + (SY(x, y) - hh * S).toFixed(1); }
      function G(x, y) { return SX(x, y).toFixed(1) + ',' + SY(x, y).toFixed(1); }
      out.push('<g stroke="' + stroke + '" stroke-width="1">');
      out.push('<polygon points="' + [T(p.x - hw, p.y - hd), T(p.x + hw, p.y - hd), T(p.x + hw, p.y + hd), T(p.x - hw, p.y + hd)].join(' ') + '" fill="' + fillTop + '"/>');
      out.push('<polygon points="' + [T(p.x - hw, p.y + hd), T(p.x + hw, p.y + hd), G(p.x + hw, p.y + hd), G(p.x - hw, p.y + hd)].join(' ') + '" fill="' + fillB + '"/>');
      out.push('<polygon points="' + [T(p.x + hw, p.y - hd), T(p.x + hw, p.y + hd), G(p.x + hw, p.y + hd), G(p.x + hw, p.y - hd)].join(' ') + '" fill="' + fillA + '"/>');
      out.push('</g>');
    });

    // 路线画在楼之上：这是示意图，被楼挡住就看不出「顺路」这件事。
    (plan.trips || []).forEach(function (trip, ti) {
      var route = tripPoints(trip, origin, byId);
      if (route.length < 2) return;
      var colour = token(ti === 0 ? '--map-road1' : '--map-road2');
      var d = route.map(function (p, i) {
        return (i ? 'L' : 'M') + SX(p[0], p[1]).toFixed(1) + ' ' + SY(p[0], p[1]).toFixed(1);
      }).join(' ');
      out.push('<path d="' + d + '" fill="none" stroke="' + colour + '" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" opacity=".9"/>');
    });

    // 楼名：在行程里的必画，其余只画主要几栋；后画的避开先画的，
    // 免得食堂、超市、驿站挤在一起糊成一团（画在最上面的那栋优先）。
    var taken = [];
    function overlaps(box) {
      for (var i = 0; i < taken.length; i += 1) {
        var other = taken[i];
        if (box.x0 < other.x1 && other.x0 < box.x1 && box.y0 < other.y1 && other.y0 < box.y1) return true;
      }
      return false;
    }
    // 编号比楼名重：第几站是读顺序的唯一线索，先把位置占住，楼名绕开。
    stops.forEach(function (item) {
      var p = item.poi;
      var size = BOX[p.kind] || [52, 34, 12];
      var cy = SY(p.x, p.y) - size[2] * 1.6 * S - 11;
      taken.push({ x0: SX(p.x, p.y) - 11, x1: SX(p.x, p.y) + 11, y0: cy - 11, y1: cy + 11 });
    });
    // 楼名挪回画框里再判重叠：窄屏上最靠边的楼名会被裁成半个字，读不出是哪栋。
    function labelFits(x, y, name) {
      var half = (name.length * 11) / 2 + 2;
      if (W < 2 * half + 4) return null;
      x = Math.min(Math.max(x, half + 2), W - half - 2);
      var box = { x0: x - half, x1: x + half, y0: y - 12, y1: y + 2 };
      if (overlaps(box)) return null;
      taken.push(box);
      return x;
    }
    var ordered = pois.slice().sort(function (a, b) {
      var la = liveTrip[a.id] !== undefined ? 0 : 1;
      var lb = liveTrip[b.id] !== undefined ? 0 : 1;
      return la - lb || (a.x + a.y) - (b.x + b.y);
    });
    var labeled = {};
    ordered.forEach(function (p) {
      var live = liveTrip[p.id] !== undefined;
      // 窄屏上只留行程里那几栋：楼名一多就压在楼体和编号上，不如把位置留给路线。
      if (!live && (narrow || NAMED.indexOf(p.id) < 0)) return;
      var size = BOX[p.kind] || [52, 34, 12];
      var x0 = SX(p.x, p.y + size[1] / 2);
      var y0 = SY(p.x, p.y + size[1] / 2) + 13;
      // 这一趟里的楼名不能因为挤就让掉：楼下再错开一行，最多两行。
      var shifts = live ? [0, 13, -13, 26] : [0];
      var placedX = null; var placedY = 0;
      for (var si = 0; si < shifts.length && placedX === null; si += 1) {
        var tryX = labelFits(x0, y0 + shifts[si], p.name);
        if (tryX !== null) { placedX = tryX; placedY = y0 + shifts[si]; }
      }
      if (placedX === null) return;
      labeled[p.id] = true;
      var x = placedX; var y = placedY;
      // 路线从楼名底下穿过去时字被划了一道：单给行程里的楼名垫一块底色，路线让到字后面。
      if (live) {
        var tw = p.name.length * 11;
        out.push('<rect x="' + (x - tw / 2 - 2).toFixed(1) + '" y="' + (y - 10.5).toFixed(1) + '" width="' + (tw + 4).toFixed(1) + '" height="14" rx="3" fill="' + token('--map-ground') + '" opacity=".82"/>');
      }
      // 楼名垫一圈底图色描边（paint-order:stroke）：非行程楼名用的是 dim 色，
      // 单靠 fill 压在浅色楼顶（暗色主题的 --map-top）上对比不足 2:1，等于看不清。
      out.push('<text x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" text-anchor="middle" font-size="11" fill="' + token(live ? '--map-label' : '--map-label-dim') + '" stroke="' + token('--map-ground') + '" stroke-width="2.6" stroke-linejoin="round" paint-order="stroke">' + esc(p.name) + '</text>');
    });

    // 楼名放不下时站号一起省掉，不留下没有地点名的数字。
    stops.forEach(function (item) {
      var p = item.poi;
      if (!labeled[p.id]) return;
      var size = BOX[p.kind] || [52, 34, 12];
      var cy = SY(p.x, p.y) - size[2] * 1.6 * S - 11;
      var colour = token(item.trip === 0 ? '--map-road1' : '--map-road2');
      out.push('<circle cx="' + SX(p.x, p.y).toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="9" fill="' + colour + '"/>');
      out.push('<text x="' + SX(p.x, p.y).toFixed(1) + '" y="' + (cy + 3.5).toFixed(1) + '" text-anchor="middle" font-size="11" fill="' + token('--paper-raise') + '">' + esc(item.n) + '</text>');
    });

    // 起点得看得见：只画一条线从楼里出来，分不出人是从哪儿出发的。
    if (origin) {
      var ox = SX(origin.x, origin.y);
      var oy = SY(origin.x, origin.y) - 26;
      out.push('<circle cx="' + ox.toFixed(1) + '" cy="' + oy.toFixed(1) + '" r="4.5" fill="none" stroke="' +
        token('--map-road1') + '" stroke-width="2"/>');
      var startX = labelFits(ox, oy + 21, '起点');
      if (startX !== null) {
        out.push('<text x="' + startX.toFixed(1) + '" y="' + (oy + 21).toFixed(1) +
          '" text-anchor="middle" font-size="11" fill="' + token('--map-label') + '">起点</text>');
      }
    }

    out.push('</svg>');
    host.innerHTML = out.join('');
    drawMeta(plan);
    fillHere();
    positionHere(plan);
  }

  function drawMeta(plan) {
    var meta = $('trip-map-meta');
    if (meta) {
      var lead = '';
      if (plan.origin) {
        lead = '起点 ' + plan.origin.name + (plan.here ? '（你标的）' : '') + ' · ';
      }
      meta.textContent = lead ? lead.replace(/ · $/, '') : '';
      meta.hidden = !lead;
    }
    // 对话框里也要提一句：起点默认按课表最后一节课算，人未必还在那儿。
    var chat = $('agent-input');
    if (chat) {
      if (chatHint === null) chatHint = chat.placeholder;
      chat.placeholder = plan.here ? chatHint : '先说你在哪栋楼';
    }
    var legend = $('trip-legend');
    if (legend) {
      if ((plan.trips || []).length > 1) {
        legend.hidden = false;
        legend.innerHTML = plan.trips.map(function (trip, ti) {
          return '<span class="trip-legend-item"><i style="background:' + token(ti === 0 ? '--map-road1' : '--map-road2') + '"></i>第' + (ti + 1) + '趟 · ' + esc(trip.zone || '') + '</span>';
        }).join('');
      } else {
        legend.hidden = true;
        legend.innerHTML = '';
      }
    }
  }

  // 右侧这一栏一行一站：先时间，再地点，第二行压一行事的标题。
  // 以前只有地点，同楼三件事就排成三个一模一样的「立功楼」，站在那儿看不出要去干嘛；
  // 时间、件数、停留多久、为什么排这一站仍收进 title（栏窄，小字成列看不清）。
  // 这段路画不准才标：degraded=true 表示路网走不通、只能连直线穿楼（reason='straight'）。
  // no_leg（起点没有来处）/ missing_data（缺坐标）是「没有这一段」，不是「画不准」，一律不标——标了等于诬告。
  // 标本身在 renderTrips 里拼，挂在当趟卡片的下沿：它说的是整趟怎么算的距离，不是某一站的事。
  function isDegraded(stop) {
    return !!(stop && stop.road && stop.road.degraded === true);
  }

  // 整趟只有一句提示，就得点名是哪一段：以前只说「这一段」，人不知道该信哪一个时间。
  // 每站 road 记的是「从上一站走过来这一段」，所以按到站时间 + 地点点名——
  // 只报地点不够用：同一趟里连着两站都是图书馆，说「到图书馆那段」等于没说。
  function degradedNote(stops) {
    var bad = [];
    (stops || []).forEach(function (stop) {
      if (!isDegraded(stop)) return;
      var to = stop.place || stop.title || '这一站';
      bad.push((stop.arrive ? stop.arrive + ' ' : '') + '到「' + esc(to) + '」');
    });
    if (!bad.length) return '';
    var tail = bad.length === 1 ? '这一段' : (bad.length === 2 ? '这两段' : '这几段');
    return '<p class="trip-degraded trip-route-degraded">' + bad.join('、') + tail +
      '没接上路网，按直线估的距离</p>';
  }

  // 一排三块、左右交替：单数排从左往右（1-2-3），双数排从右往左（6-5-4），再下一排又是 7-8-9。
  // 位置写成 --r / --c 两个自定义属性交给 page.html 的 .trip-row{grid-row:var(--r,auto)}；
  // 窄屏那条媒体查询把它们盖回 auto，所以别在 style 里直接写 grid-row（内联会盖过媒体查询）。
  // 连线分两种：同一排里往下一块是横线（反向排里下一块在左边，所以线挂在左边那一侧），
  // 一排的最后一格（第 3、6、9 块）往下接一条竖线——除非它已经是最后一站。
  // 四站以内另走一条：上面 1-2、下面 4-3（3 在 2 底下），2 和 3 之间那条竖线正好是折返点
  // （用户 11-24 指定的形状；五站以上三列蛇形更好认，保持原样）。
  function gridCell(index, total) {
    if (total <= 4) {
      var spot = [[1, 1, ' is-hlink'], [1, 2, ' is-link'], [2, 2, ' is-hlink-rev'], [2, 1, '']][index] ||
        [1, 1, ''];
      var last = index === total - 1;
      return {
        style: ' style="--r:' + spot[0] + ';--c:' + spot[1] + '"',
        cls: last ? '' : spot[2]
      };
    }
    var row = Math.floor(index / 3) + 1;
    var slot = index % 3;
    var reversed = row % 2 === 0;
    var col = reversed ? 3 - slot : slot + 1;
    var cls = '';
    if (index < total - 1) {
      if (slot === 2) cls = ' is-link';
      else cls = reversed ? ' is-hlink-rev' : ' is-hlink';
    }
    return {
      style: ' style="--r:' + row + ';--c:' + col + '"',
      cls: cls
    };
  }

  // 单站 → 一块 .trip-row 卡片。index/total 只用来算它在蛇形里的格子；
  // 不给（rowsOf 那种整趟拼接的老用法）就退化成自动排布。
  function stopRow(stop, index, total) {
    var cell = typeof index === 'number' ? gridCell(index, total) : { style: '', cls: '' };
    var where = [stop.place, stop.room].filter(Boolean).join(' · ') || stop.title;
    // 小文案只讲这件事本身：地点和房间号上面那行已经念过，标题里再抄一遍（「第一餐厅 吃饭」
    // 「找同学拿材料 立德楼512」）就会把后半句真正的事务挤到看不见。
    var sub = '';
    if (stop.place) {
      sub = String(stop.title || '');
      [stop.place, stop.room].forEach(function (part) {
        if (part) sub = sub.split(part).join(' ');
      });
      sub = sub.replace(/\s+/g, ' ').trim();
    }
    var detail = [stop.arrive, stop.title, stop.room, stop.minutes ? '留 ' + stop.minutes + ' 分钟' : '', stop.why]
      .filter(Boolean).join(' · ');
    // data-stop 只给 routineSlotAt 用：拖某一站的时候要先把它自己从候选里摘掉再算位次，
    // 靠 title 里那段拼出来的说明认不出是哪一站。
    return '<li class="trip-row' + cell.cls + '"' + cell.style + ' data-stop="' +
      esc(stop.title) + '" title="' + esc(detail) + '">' +
      '<span class="trip-what"><span class="trip-line">' +
      (stop.arrive ? '<span class="trip-when">' + esc(stop.arrive) + '</span>' : '') +
      '<b>' + esc(where) + '</b></span>' +
      (sub ? '<span class="trip-sub">' + esc(sub) + '</span>' : '') +
      '</span>' +
      // 今天这一站不去了：行程要能随时增删（用户 11-24）。只改今天，待办本身不动。
      '<button type="button" class="trip-row-x" data-stop-skip="' + esc(stop.title) +
      '" aria-label="今天不去这一站" title="今天不去这一站">×</button>' +
      '</li>';
  }

  // 每一档给一句「下一步能怎么办」。以前抬头后面直接贴后端那句机器原因（还带 ISO 日期
  // 「安排在 2026-11-23，不排入今天的行程」），十几条重复十几遍，读起来像日志。
  var REST_NOTES = {
    future_deadline: '到那天再排进路线'
  };

  // 「没说地点」那一段以前把四十多条全铺开，一条一行还带一句原因，手机上是一大坨
  // 滚不到头的字。现在：原因归到卡片抬头，前五条先露出来，其余折在「展开全部」后面。
  function restBlock(label, items, code, todayIso) {
    var reasons = items.map(function (item) { return String(item.reason || ''); });
    var uniform = reasons.every(function (reason) { return reason === reasons[0]; }) ? reasons[0] : '';
    // 「地点未知」这一档抬头自己就把话说完了（用户 11-22：一句「地点未知」解决问题），
    // 再补一句下一步怎么办就是同一件事说两遍，还把排序原因重复成备注。
    var note = code === 'no_place' ? '' : (REST_NOTES[code] || uniform);
    var head = '<p class="trip-rest-head">' + esc(label) + '（' + items.length + ' 件）</p>' +
      (note ? '<p class="trip-rest-note">' + esc(note) + '</p>' : '');
    var rows = items.map(function (item) {
      // 条目右侧报它自己的日子（明天 18:00），不再把机器日期塞进原因那句话里。
      var when = humanDay(item.deadline, todayIso);
      // 原因一致的已经归到抬头去了；不一致时才各自说明。
      var why = uniform ? '' : String(item.reason || '');
      return '<li><span class="trip-rest-what">' + esc(item.title) + '</span>' +
        (when ? '<span class="trip-rest-when">' + esc(when) + '</span>' : '') +
        (why ? '<em>' + esc(why) + '</em>' : '') + '</li>';
    });
    var body = rows.length <= 5 ? '<ul class="trip-rest-list">' + rows.join('') + '</ul>' :
      '<ul class="trip-rest-list" data-more="1">' + rows.join('') + '</ul>' +
      '<button class="trip-rest-more" type="button" aria-expanded="false" ' +
      'data-label="展开全部 ' + rows.length + ' 条">展开全部 ' + rows.length + ' 条</button>';
    return '<section class="trip-rest-block" data-reason="' + esc(code || '') + '">' + head + body + '</section>';
  }

  // 没排进今天的每一件，后端都给了 reason_code（trips.py:30-35 明说界面按它分组）。
  // 「日子还没到」和「没认出地点」是两回事，不能共用一个抬头。
  // 抬头标签集合 = 后端真能产出的 code 集合（trips.py 只 _record future_deadline / no_place 两种）。
  // 「塞不下/没时间窗」走 plan.overflow 单独一档「今天塞不下」，从不进这里，别为标签齐全补假 code。
  var REST_LABELS = [
    ['no_place', '地点未知'],
    ['future_deadline', '日子还没到，不排今天']
  ];
  // 后端给的 reason 是「安排在 2026-11-23，不排入今天的行程」这种机器句子：日期是给人看的，
  // 不该长成 ISO。这里把它换成「明天 18:00」这类人话；一周内报星期几，再远才报月日。
  var DAY_NAMES = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  function humanDay(iso, todayIso) {
    var parts = /^(\d{4})-(\d{1,2})-(\d{1,2})/.exec(String(iso || ''));
    if (!parts) return '';
    var day = new Date(+parts[1], +parts[2] - 1, +parts[3]);
    var base = /^(\d{4})-(\d{1,2})-(\d{1,2})/.exec(String(todayIso || ''));
    var today = base ? new Date(+base[1], +base[2] - 1, +base[3]) : new Date();
    today = new Date(today.getFullYear(), today.getMonth(), today.getDate());
    var diff = Math.round((day - today) / 86400000);
    var head;
    if (diff === 0) head = '今天';
    else if (diff === 1) head = '明天';
    else if (diff === 2) head = '后天';
    else if (diff > 2 && diff < 7) head = DAY_NAMES[day.getDay()];
    else head = (day.getMonth() + 1) + ' 月 ' + day.getDate() + ' 日';
    var hm = /[T ](\d{2}):(\d{2})/.exec(String(iso || ''));
    return head + (hm ? ' ' + hm[1] + ':' + hm[2] : '');
  }

  function restBlocks(items, todayIso) {
    var byCode = {};
    var others = [];
    items.forEach(function (item) {
      var code = String(item.reason_code || '');
      var known = REST_LABELS.some(function (pair) { return pair[0] === code; });
      if (known) (byCode[code] = byCode[code] || []).push(item);
      else others.push(item);
    });
    var blocks = REST_LABELS.map(function (pair) {
      var rows = byCode[pair[0]];
      return rows && rows.length ? restBlock(pair[1], rows, pair[0], todayIso) : '';
    });
    if (others.length) blocks.push(restBlock('另有原因', others, '', todayIso));
    return blocks.join('');
  }

  // 平铺趟次：抬头一行「第 N 趟」药丸 + 同行的「教学区 · 3 件 · 走 14 分钟」；
  // 各站横着一排（时间在上、地点在下），站与站之间用连接线续上，超过一屏自动换行继续连。
  // 每趟仍是 .trip-card、每站仍是 .trip-row：拖站换位、落点判定（routineSlotAt）靠这两个类找元素。
  // 各站是一排三块的卡片、第二排从右往左接过来（蛇形），折返处那条竖线是 .trip-row.is-link 的
  // ::after（画在自己下沿正中），不是 DOM 里的 flex 子元素——所以它永远不会被拉长、也不会单独占一行。
  // 窄屏收成一列，线在 page.html 的媒体查询里关掉。
  function renderTrips(plan) {
    var list = $('trip-list');
    if (!list) return;
    var trips = plan.trips || [];
    list.innerHTML = trips.map(function (trip, ti) {
      var stops = trip.stops || [];
      // 抬头副文案一行：几点出发 · 哪个区 · 几件 · 走路几分钟。
      // 出发时间必须写在这儿：以前它只在 title 里，手机上根本没有 hover，等于看不见。
      var metaLine = [trip.start_at ? trip.start_at + ' 出发' : '',
        (trip.zone || '').trim(), stops.length + ' 件',
        trip.walk_minutes ? '走 ' + trip.walk_minutes + ' 分钟' : ''].filter(Boolean).join(' · ');
      var headTip = [trip.start_at, trip.end_at].filter(Boolean).join('–');
      var rows = stops.map(function (stop, si) { return stopRow(stop, si, stops.length); }).join('');
      // 「按直线估的距离」说的是这一趟怎么算的，不是某一站的事，所以落在卡片下沿、整趟一句；
      // 但一句里要点名是哪一段（degradedNote）。
      var note = degradedNote(stops);
      return '<article class="trip-card"><div class="trip-card-head">' +
        '<span class="trip-leg" title="' + esc(headTip) + '">第 ' + (ti + 1) + ' 趟</span>' +
        '<span class="trip-leg-meta">' + esc(metaLine) + '</span></div>' +
        '<ul class="trip-rows' + (stops.length <= 4 ? ' is-duo' : '') + '">' + rows + '</ul>' + note + '</article>';
    }).join('') || '<p class="trip-empty">今天没有要出门的事。新的事进来会说一声要不要重排。</p>';

    if ($('trip-title')) $('trip-title').textContent = state.route ? '这次路线' : '今天几趟';
    var meta = $('trip-meta');
    var counts = plan.counts || {};
    if (meta) {
      var walk = trips.reduce(function (sum, trip) { return sum + (trip.walk_minutes || 0); }, 0);
      meta.textContent = state.route ? state.route.poi_ids.length + ' 站 · ' + state.route.distance_m + ' 米 · 步行 ' + state.route.walk_minutes + ' 分钟' :
        counts.stops ? counts.stops + ' 件 · ' + trips.length + ' 趟 · 走路 ' + walk + ' 分钟' : '空闲';
    }

    var rest = $('trip-rest');
    if (rest) {
      var blocks = [];
      if ((plan.warnings || []).length) {
        blocks.push('<div class="trip-warn">' + plan.warnings.map(function (line) { return '<p>' + esc(line) + '</p>'; }).join('') + '</div>');
      }
      if ((plan.unscheduled || []).length) blocks.push(restBlocks(plan.unscheduled, plan.date));
      if ((plan.overflow || []).length) blocks.push(restBlock('今天塞不下', plan.overflow, '', plan.date));
      if ((plan.checks || []).length) {
        // 行程理由：一句一行，不加圆点也不加边框标题。
        // 以前这里是四条列表，其中「这一趟几件、走路几分钟、几点出发」跟每趟抬头说的是同一件事，
        // 抬头里已经有了，再列一遍只是把屏幕填满。留下的只有抬头放不下的因果（课表、起点）。
        blocks.push('<p class="trip-brief">' + plan.checks.map(esc).join('<br>') + '</p>');
      }
      rest.innerHTML = blocks.join('');
      rest.hidden = !blocks.length;
    }
  }

  var SNAPSHOT = 'nh_trip_snapshot';
  function savedPlan() {
    try {
      var saved = JSON.parse(localStorage.getItem(SNAPSHOT));
      if (!saved || !saved.plan || !Array.isArray(saved.plan.trips) || !Array.isArray(saved.plan.pois) || !Number.isFinite(saved.at)) return null;
      return saved;
    } catch (error) { return null; }
  }
  function snapshotNote(text) {
    var note = $('trip-snapshot');
    if (!note) {
      note = document.createElement('p');
      note.id = 'trip-snapshot';
      note.setAttribute('role', 'status');
      $('trip-list').before(note);
    }
    note.textContent = text;
    note.hidden = !text;
  }
  function showSaved() {
    var saved = savedPlan();
    if (!saved) { fail('还没有保存过排法。连上服务打开一次，之后断网也能看。'); return; }
    try {
      render(saved.plan, true);
      snapshotNote('上次的排法 · ' + new Date(saved.at).toLocaleString('zh-CN') + ' 保存。当前只读，连上后点「重试」更新。');
    } catch (error) {
      fail('保存的排法读不出来。连上服务后点「重试」。');
    }
  }
  window.addEventListener('nh:offline', showSaved);

  function renderRoute(route) {
    if (!route || !Array.isArray(route.order) || !Array.isArray(route.poi_ids) ||
        !route.poi_ids.length || route.order.length !== route.poi_ids.length ||
        !Array.isArray(route.legs) || route.legs.length !== route.poi_ids.length - 1 ||
        !route.order.every(function (name) { return typeof name === 'string' && name.length; }) ||
        !route.poi_ids.every(function (id) { return typeof id === 'string' && id.length; }) ||
        !route.legs.every(function (leg) { return leg && typeof leg.start === 'string' && typeof leg.end === 'string' && Number.isFinite(leg.distance_m) && leg.distance_m >= 0 && Number.isFinite(leg.walk_minutes) && leg.walk_minutes >= 0; }) ||
        !Number.isFinite(route.distance_m) || route.distance_m < 0 || !Number.isFinite(route.walk_minutes) || route.walk_minutes < 0) {
      return Promise.reject(new Error('路线结果不完整，请重试这句话。'));
    }
    return (state.plan ? Promise.resolve() : load()).then(function () {
      var pois = state.plan && state.plan.pois || [];
      if (route.poi_ids.some(function (id) {
        return !pois.some(function (poi) { return poi.id === id && Number.isFinite(poi.x) && Number.isFinite(poi.y); });
      })) throw new Error('路线地点不在这张地图中，请重新读取今天排法后再试。');
      state.route = route;
      document.body.classList.add('has-route');
      drawMap(state.plan);
      renderTrips(state.plan);
      var panel = $('trip-route');
      if (!panel) {
        panel = document.createElement('div');
        panel.id = 'trip-route';
        panel.className = 'trip-route';
        panel.setAttribute('role', 'status');
        $('trip-stage').appendChild(panel);
      }
      panel.innerHTML = '<b>' + route.order.map(esc).join(' → ') + '</b><span>' +
        esc(route.distance_m) + ' 米 · 步行 ' + esc(route.walk_minutes) + ' 分钟</span><small>' +
        route.legs.map(function (leg) { return esc(leg.start) + ' → ' + esc(leg.end) + '：' + esc(leg.distance_m) + ' 米 / ' + esc(leg.walk_minutes) + ' 分钟'; }).join('；') +
        '</small><small>' + esc(route.basis || '') + '</small>';
      var back = document.createElement('button');
      back.type = 'button';
      back.className = 'btn sm';
      back.textContent = '返回今天排法';
      back.addEventListener('click', function () {
        state.route = null;
        document.body.classList.remove('has-route');
        // 先收起再重画：surfaceHide 的回调在进度条真正消失后才跑，
        // 这时重画地图才量得到腾出来的高度，不会按旧尺寸留一道空档。
        surfaceHide(panel, function () {
          drawMap(state.plan);
          renderTrips(state.plan);
        });
      });
      panel.appendChild(back);
      // 内容先填好再进场：surfaceShow 只管淡入上浮，不改高度（高度随内容长）。
      surfaceShow(panel);
    });
  }

  function render(plan, fromSnapshot) {
    if (fromSnapshot) {
      state.route = null;
      document.body.classList.remove('has-route');
      surfaceHide($('trip-route'));
    }
    state.plan = plan;
    buildTripLines(plan);
    // 手机保留待办概览并限高，地图与行程接在下方。
    document.body.classList.add('has-trip');
    drawMap(plan);
    renderTrips(plan);
    if (!fromSnapshot) {
      snapshotNote('');
      try { localStorage.setItem(SNAPSHOT, JSON.stringify({ at: Date.now(), plan: plan })); }
      catch (error) { snapshotNote('浏览器没能保存这次排法；断网后可能看不到。请检查浏览器存储空间或隐私设置。'); }
    }
  }

  function fail(message) {
    state.plan = null;
    state.route = null;
    document.body.classList.remove('has-route');
    surfaceHide($('trip-route'));
    snapshotNote('');
    if ($('trip-rest')) { $('trip-rest').innerHTML = ''; $('trip-rest').hidden = true; }
    if ($('trip-meta')) $('trip-meta').textContent = '';
    document.body.classList.remove('has-trip');
    var list = $('trip-list');
    if (list) list.innerHTML = '<p class="trip-empty">' + esc(message) + '</p>';
    var host = $('trip-map');
    if (host) host.innerHTML = '';
    if ($('trip-map-meta')) $('trip-map-meta').textContent = '';
    if ($('trip-legend')) $('trip-legend').hidden = true;
    if (list) {
      var retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'btn';
      retry.textContent = '重试读取行程';
      retry.addEventListener('click', function () { retry.disabled = true; load(); });
      list.appendChild(retry);
    }
  }

  function load() {
    if (!document.getElementById('trip-stage')) return Promise.resolve();
    if (navigator.onLine === false) { showSaved(); return Promise.resolve(); }
    return api(PLAN, { timeoutMs: 20000 }).then(function (body) {
      if (body && body.ok && body.plan) render(body.plan);
      else fail('行程接口没返回数据，' + (body && body.error ? body.error : '稍后再试'));
    }, function (error) {
      if (error && error.networkUnavailable || navigator.onLine === false) { showSaved(); return; }
      // Auth/HTTP errors must not reveal a previous session's plan.
      try { localStorage.removeItem(SNAPSHOT); } catch (storageError) {}
      snapshotNote('');
      var message = error && error.message ? error.message : '连不上本机服务';
      // 后端 404 的 body 是英文 'not found'，光靠文案判断会把这句英文直接甩到界面上（实测见过）。
      // api() 现在把状态码挂在 error.status 上，按状态判最稳；老调用方仍给了能匹配的文字就走文字。
      if ((error && error.status === 404) || /404/.test(message)) {
        message = '这台机器没开行程接口（演示版启动时会打开）';
      }
      fail('读行程失败：' + message);
    });
  }

  function renderRoutineChips(items) {
    // 拖进来加站要先知道这一站在哪栋楼、待多久：chip 上只有标题，数据留一份。
    state.routines = items;
    var box = $('trip-routine-chips');
    if (!box) return;
    box.innerHTML = items.length
      ? items.map(function (item) {
        // data-routine-title 是拖动时要挪的那一站：服务端排出来的 stop 里没有 id，只有标题。
        return '<span class="trip-chip" data-routine-id="' + esc(item.id) + '" data-routine-title="' + esc(item.title) + '">' +
          '<button type="button" data-routine-select="' + esc(item.id) + '">' + esc(item.title) + '</button><button type="button" data-routine-remove="' + esc(item.id) + '" aria-label="删掉 ' + esc(item.title) + '">×</button></span>';
      }).join('')
      : '<span class="trip-chip-empty">还没有常做的事。加一条，以后排行程时它按普通一站算。</span>';
  }

  // ---- 常做的事拖进行程 ----
  // 手指短按要还是「插一下」，只有真移动超过 CHIP_DRAG_SLOP 才算拖。
  // 手机上 HTML5 的 dragstart 根本不触发，所以鼠标 / 触屏 / 笔统一走 pointer 事件。
  var CHIP_DRAG_SLOP = 6;

  function chipPressKind(dx, dy) {
    return Math.abs(dx) + Math.abs(dy) < CHIP_DRAG_SLOP ? 'tap' : 'drag';
  }

  // 一趟的站是横着一排、放不下就换行的（page.html:732 .trip-rows 是 flex-wrap），
  // 所以「插到哪一站前面」要看 x，不是看 y；换行处那条缝才又变成横的。
  function sameTripLine(a, b) {
    return Math.abs(a.top - b.top) < Math.min(a.height, b.height) / 2;
  }

  // 这一趟是横着排还是竖着排。第二站不在第一排时不能就此判成竖排：is-duo 是两列，
  // 三、四站就会折到第二排，第一排仍然是横着的（判成竖排会让拖拽按 y 比分，落点和画线全错）。
  // 只要有两站同在一排就是横排；只有一站时按长宽比猜。
  function tripIsHorizontal(rows) {
    if (!rows.length) return false;
    var first = rows[0].getBoundingClientRect();
    for (var i = 1; i < rows.length; i += 1) {
      if (sameTripLine(first, rows[i].getBoundingClientRect())) return true;
    }
    return rows.length === 1 && first.width >= first.height * 2;
  }

  // 第 index 条缝画在哪儿：横排时是两站之间的一条竖线（或行首/行尾），换行处是横线。
  // 线就是「这一站插进来以后会落在的位置」，落点判定与画线共用这一个函数，不会两处各算一遍。
  // 第 index 条缝画在哪儿：横排时是两站之间的一条竖线（或行首/行尾），换行处是横线。
  // 线就是「这一站插进来以后会落在的位置」，落点判定与画线共用这一个函数，不会两处各算一遍。
  // horizontal 由调用方按整趟给（含被拖着的那一站）：摘掉自己之后剩两站分在两排，
  // 不代表这一趟是竖排，自己再判一次就会和落点判定算出两个方向。
  function rowGapSegment(rows, index, horizontal) {
    var count = rows.length;
    var k = Math.max(0, Math.min(index, count));
    var first = rows[0].getBoundingClientRect();
    var last = rows[count - 1].getBoundingClientRect();
    if (horizontal == null) horizontal = tripIsHorizontal(rows);
    if (k <= 0) {
      if (!horizontal) return { x1: first.left, y1: first.top, x2: first.right, y2: first.top };
      // 行首那条线放在远离同排邻居的一侧：第二排的第一块在第 3 列，它的邻居在左边，
      // 「插在最前面」那条线就得落在它的右边，不然会画到两块中间去。
      var nextBox = count > 1 && sameTripLine(first, rows[1].getBoundingClientRect())
        ? rows[1].getBoundingClientRect() : null;
      var x0 = nextBox && nextBox.left < first.left ? first.right : first.left;
      return { x1: x0, y1: first.top, x2: x0, y2: first.bottom };
    }
    if (k >= count) {
      var tailHorizontal = count > 1
        ? sameTripLine(rows[count - 2].getBoundingClientRect(), last)
        : horizontal;
      if (!tailHorizontal) return { x1: last.left, y1: last.bottom, x2: last.right, y2: last.bottom };
      var prevBox = count > 1 ? rows[count - 2].getBoundingClientRect() : null;
      var xEnd = prevBox && prevBox.left < last.left ? last.right : last.left;
      return { x1: xEnd, y1: last.top, x2: xEnd, y2: last.bottom };
    }
    var a = rows[k - 1].getBoundingClientRect();
    var b = rows[k].getBoundingClientRect();
    if (sameTripLine(a, b)) {
      // 两块之间的缝：取两对内沿的中点。蛇形里第二排是从右往左数的，
      // 这一格的下一块在它左边，(a.right + b.left) / 2 会算到两块自己身上去。
      var x = (Math.max(a.left, b.left) + Math.min(a.right, b.right)) / 2;
      return { x1: x, y1: Math.min(a.top, b.top), x2: x, y2: Math.max(a.bottom, b.bottom) };
    }
    // 折返点：两块同一列、上下相邻，缝是它们之间那条竖线。
    var cx = b.left + b.width / 2;
    return { x1: cx, y1: Math.min(a.bottom, b.top), x2: cx, y2: Math.max(a.bottom, b.top) };
  }

  // 指针落点是行程里的哪一格：在横排里比每行的横向中线，左半插它前面、右半插它后面；
  // 只有整趟是竖排时才按纵向比。朝向按整趟定一次——逐行定会把「折行后的第一站」判成竖排，
  // 于是同一趟里两种尺度一起比分，最近的缝挑错（插不进、落点线偏位都是这么来的）。
  // 指针还要贴着这一行（另一个方向留 24 的余量），免得拖到地图上也凭空插一条；
  // 但落在卡片里（含「第 N 趟」抬头那一条）一律算有效——第一趟最上面那个位置以前
  // 因为离第一行超过 24 而被跳过，用户点了名。
  //
  // 位次是「把它自己摘掉以后」的位次：松手时 moveRoutineStop 先 splice 走它再插，
  // 这里若把拖着的那一行留着数，算出来的 index 会比真正落下的位置大一位，
  // 落点线就画在下一格上。落点线和落点判定共用这一个函数，两处不会各算一遍。
  function routineSlotAt(doc, x, y, title) {
    var list = doc.getElementById('trip-list');
    if (!list) return null;
    var moving = String(title == null ? '' : title).trim();
    var cards = list.querySelectorAll('.trip-card');
    var best = null;
    // 兜底用的宽松范围：卡片四边各放 40px。指针落在趟标题、行间余白、两趟之间那条缝里，
    // 也算「想放进这一趟」，否则 routineSlotAt 返回 null、松手没反应。
    function nearCard(box) {
      return x >= box.left - 40 && x <= box.right + 40 &&
        y >= box.top - 40 && y <= box.bottom + 40;
    }
    function nearestGap(rows, horizontal) {
      var coord = horizontal ? x : y;
      var index = 0;
      for (var qi = 0; qi < rows.length; qi += 1) {
        var qb = rows[qi].getBoundingClientRect();
        var qmid = horizontal ? qb.left + qb.width / 2 : qb.top + qb.height / 2;
        if (coord >= qmid) index = qi + 1;
      }
      return index;
    }
    for (var ci = 0; ci < cards.length; ci += 1) {
      var all = cards[ci].querySelectorAll('.trip-row');
      var rows = [];
      var anyBox = null;
      for (var ai = 0; ai < all.length; ai += 1) {
        var stopName = String(all[ai].getAttribute('data-stop') || '').trim();
        if (moving && stopName === moving) { anyBox = all[ai].getBoundingClientRect(); continue; }
        rows.push(all[ai]);
      }
      var count = rows.length;
      var cardBox = cards[ci].getBoundingClientRect();
      if (!count) {
        // 这一趟只剩被拖走的那一站：整趟空着，落点是这一趟的第一格。
        if (!moving || !anyBox || !nearCard(cardBox)) continue;
        var emptyRect = anyBox;
        var foundEmpty = {
          trip: ci, index: 0, distance: Number.MAX_VALUE, row: null,
          seg: { x1: emptyRect.left, y1: emptyRect.top, x2: emptyRect.right, y2: emptyRect.top }
        };
        if (!best || foundEmpty.distance < best.distance) best = foundEmpty;
        continue;
      }
      var first = rows[0].getBoundingClientRect();
      // 朝向按整趟定（连被拖着的那一站一起看）：摘掉自己以后剩下两站分在两排，
      // 不代表这一趟是竖排——is-duo 两列时三站本来就折行，判成竖排会让落点按 y 比、线也画横。
      var horizontal = tripIsHorizontal(all);
      // 蛇形排布里第二排是从右往左数的：这一格的同一排邻居要是在它左边，
      // 那「指针过了中线」就意味着插在它前面，不是后面。方向按同一排的邻居判，
      // 找不到同排邻居（这一排只有它一格）就按从左往右。
      function forward(ri) {
        var box = rows[ri].getBoundingClientRect();
        for (var qi = ri + 1; qi < count; qi += 1) {
          var nb = rows[qi].getBoundingClientRect();
          if (!sameTripLine(box, nb)) continue;
          return nb.left > box.left;
        }
        for (var pj = ri - 1; pj >= 0; pj -= 1) {
          var pb = rows[pj].getBoundingClientRect();
          if (!sameTripLine(box, pb)) continue;
          return box.left > pb.left;
        }
        return true;
      }
      var found = null;
      for (var ri = 0; ri < count; ri += 1) {
        var box = rows[ri].getBoundingClientRect();
        var slip = horizontal
          ? (y < box.top ? box.top - y : y > box.bottom ? y - box.bottom : 0)
          : (x < box.left ? box.left - x : x > box.right ? x - box.right : 0);
        if (slip > 24) continue;
        var mid = horizontal ? box.left + box.width / 2 : box.top + box.height / 2;
        var coord = horizontal ? x : y;
        // 同一尺度（横向距离）加上跑出这一行的惩罚，跨行的两个候选才能比。
        var distance = Math.abs(coord - mid) + slip * 4;
        if (found && distance >= found.distance) continue;
        var before = horizontal && !forward(ri) ? coord > mid : coord < mid;
        var index = before ? ri : ri + 1;
        found = { trip: ci, index: index, distance: distance, row: rows[ri], seg: rowGapSegment(rows, index, horizontal) };
      }
      // 一行都没贴到，但指针在这张卡附近（抬头、行间余白、左右留白、两趟之间那条缝）：
      // 按最近的缝算。以前这里是 ±24 硬拒绝，拖到趟标题或两趟中间就返回 null，
      // 松手落空——用户看到的就是「拖进去没反应」。
      if (!found && nearCard(cardBox)) {
        var gapIndex = nearestGap(rows, horizontal);
        // 多张卡都进兜底时，离得近的那一趟赢；仍排在「真贴到某一行」的候选之后。
        found = {
          trip: ci, index: gapIndex,
          distance: Number.MAX_VALUE / 2 +
            Math.abs(y - (cardBox.top + cardBox.height / 2)) +
            Math.abs(x - (cardBox.left + cardBox.width / 2)),
          row: rows[Math.min(gapIndex, count - 1)],
          seg: rowGapSegment(rows, gapIndex, horizontal)
        };
      }
      if (found && (!best || found.distance < best.distance)) best = found;
    }
    return best;
  }

  // 把某一站挪到指定位置。常做的事本来就已经被排成普通一站（顺序是服务端最近邻算的），
  // 所以这里是「挪」不是「再加一条」，否则行程里会出现两条一模一样的。
  // stopIndex 是「摘掉自己以后」的位次（routineSlotAt 就是这么给的），所以不用再补偿一位；
  // 以前在这里减一，等于把落点线画的位置又挪回去一格。
  // create 只在「刚加进来」那一段传真：那时后端已经认这个标题了，按落点补一条站再发 groups
  // 才落得住（塞不下被放进「今天没排进」的站，在 trips 里根本找不到）。
  // 还没加进计划的站不能靠这里凭空造一条站——只发 order 后端收不到（见 dropRoutine）。
  function moveRoutineStop(plan, title, tripIndex, stopIndex, create) {
    if (!plan || !Array.isArray(plan.trips) || !plan.trips.length) return false;
    var name = String(title == null ? '' : title).trim();
    if (!name) return false;
    // 落点那一趟的序号算出来越界（服务端刚少了一趟）就按最后一趟落地，不要静默松手：
    // 拖进第 1 趟、页面上什么都不动，用户没法知道这一下算不算数。
    var target = plan.trips[tripIndex] || plan.trips[plan.trips.length - 1];
    var stop = null;
    for (var ti = 0; ti < plan.trips.length && !stop; ti += 1) {
      var stops = plan.trips[ti].stops || [];
      for (var si = 0; si < stops.length; si += 1) {
        if (String(stops[si].title == null ? '' : stops[si].title).trim() !== name) continue;
        stop = stops.splice(si, 1)[0];
        break;
      }
    }
    var list = target.stops || (target.stops = []);
    if (!stop && !create) return false;
    // 刚加进来、却被后端放进「今天没排进」的：按落点新建一条站。
    // 紧接着 pushPlanOrder 把站序交给服务端重算，回来的是带地点和时间的那一站。
    list.splice(Math.max(0, Math.min(stopIndex, list.length)), 0, stop || { title: name });
    return true;
  }

  function appendRoutineStop(plan, title, create) {
    if (!plan || !Array.isArray(plan.trips) || !plan.trips.length) return false;
    var last = plan.trips.length - 1;
    return moveRoutineStop(plan, title, last, (plan.trips[last].stops || []).length, create);
  }

  function orderNote(text) {
    var note = $('trip-order-note');
    if (!note) {
      var list = $('trip-list');
      if (!list || !list.parentNode) return;
      note = document.createElement('p');
      note.id = 'trip-order-note';
      note.className = 'trip-order-note';
      note.setAttribute('role', 'status');
      list.parentNode.insertBefore(note, list);
    }
    note.textContent = text;
    note.hidden = !text;
  }

  // 松手后把这一天的站序写进服务端，刷新后还在。失败了不回滚页面上的顺序——
  // 用户刚摆好，回滚等于「什么都没发生」；改成明说这次没存上。
  function pushPlanOrder(title) {
    if (!state.plan || !Array.isArray(state.plan.trips)) return Promise.resolve(false);
    var order = [];
    var groups = [];
    state.plan.trips.forEach(function (trip) {
      var names = [];
      (trip.stops || []).forEach(function (stop) {
        var name = String((stop && stop.title) == null ? '' : stop.title).trim();
        if (!name) return;
        names.push(name);
        if (order.indexOf(name) < 0) order.push(name);
      });
      if (names.length) groups.push(names);
    });
    return api(PLAN, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // groups 是趟边界：只发扁平站序的话，拖到别的趟里的站会被区域重新拆回去。
      body: JSON.stringify({
        action: 'order',
        date: String(state.plan.date || ''),
        order: order,
        groups: groups
      }),
      timeoutMs: 15000
    }).then(function (body) {
      // 服务端重算过的 plan 才算数：拿它重画，别让页面自己猜存成什么样。
      // 存上了不吭声（用户 11-22：这条「已经挪好」是废话，顺序变了页面上看得见）；
      // 松手时那句「正在把顺序存下来…」得跟着收掉，不然它永远停在「正在」。
      orderNote('');
      if (body && body.plan) render(body.plan);
      return true;
    }, function (error) {
      orderNote('「' + title + '」已经挪到这儿了，但顺序没存上（' +
        (error && error.message ? error.message : '连不上服务') + '）：刷新会回到按远近排的走法。');
      return false;
    });
  }

  // 摆完之后站序没变（轻点的常做事项本来就在最后一趟的末尾），就别出声：
  // 用户点了没看见任何变化，提示却说「挪好了」，等于骗人。
  function planTitles(plan) {
    var trips = plan && Array.isArray(plan.trips) ? plan.trips : [];
    return trips.map(function (trip) {
      return (trip.stops || []).map(function (stop) {
        return String((stop && stop.title) == null ? '' : stop.title).trim();
      }).join('|');
    }).join('/');
  }

  // 松手后落在别的趟里也算数：groups 带着趟边界一起提交，服务端就按这个分组存，
  // 不再按 place.zone 把人拆回原来那区（agent_plan.save_plan_order 的 docstring 原话）。
  function routineByTitle(title) {
    var name = String(title == null ? '' : title).trim();
    var list = state.routines || [];
    for (var i = 0; i < list.length; i += 1) {
      var item = list[i] || {};
      if (String(item.title == null ? '' : item.title).trim() === name) return item;
    }
    return null;
  }

  // 松手落在行程里、可这一站今天本来没排进来：那就把它加进来，别把「拖了没反应」当回答
  // （用户 11-24：「我想把吃饭直接拖进行程，结果告诉我今天没排进行程」）。
  // 加完再按松手的位置摆一次，位置照样算数。
  function addRoutineStop(title, slot) {
    var item = routineByTitle(title) || {};
    return api(PLAN, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        action: 'add',
        date: String(state.plan && state.plan.date || ''),
        title: title,
        place: String(item.place || ''),
        minutes: item.minutes
      }),
      timeoutMs: 15000
    }).then(function (body) {
      if (body && body.plan) render(body.plan);
      if (!slot) return true;
      return dropRoutine(title, slot, true);
    }, function (error) {
      orderNote('「' + title + '」没加进行程（' +
        (error && error.message ? error.message : '连不上服务') + '），再拖一次试试。');
      return false;
    });
  }

  // 从今天的行程里去掉一站：记在「这一天不用去」上，刷新也不会自己冒回来。
  function skipStop(title) {
    return api(PLAN, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        action: 'skip',
        date: String(state.plan && state.plan.date || ''),
        title: title
      }),
      timeoutMs: 15000
    }).then(function (body) {
      orderNote('');
      if (body && body.plan) render(body.plan);
      return true;
    }, function (error) {
      orderNote('「' + title + '」没去掉（' +
        (error && error.message ? error.message : '连不上服务') + '），再点一次试试。');
      return false;
    });
  }

  function dropRoutine(title, slot, justAdded) {
    if (!state.plan) return Promise.resolve(false);
    var before = planTitles(state.plan);
    var moved = slot
      ? moveRoutineStop(state.plan, title, slot.trip, slot.index, justAdded)
      : appendRoutineStop(state.plan, title, justAdded);
    if (!moved) {
      // 刚加进来的还落不下去（今天一趟都没有）：说一句就收，别再发一轮 add 打转。
      if (justAdded) {
        orderNote('「' + title + '」加进行程了，今天没排出趟来，明天再摆。');
        return Promise.resolve(false);
      }
      // 今天没排进行程的那一站：先让后端加进来（add 带着标题/地点/时长），加完再落位。
      // 已经在行程里的（只是松手等于没挪）就别白跑一趟请求。
      if (planTitles(state.plan).indexOf(title) >= 0) return Promise.resolve(false);
      return addRoutineStop(title, slot);
    }
    if (planTitles(state.plan) === before) {
      // 松手等于没挪：不吭声（用户 11-22 定，11-23 又点了一次「蚊子提示」）。
      // 页面上的顺序一个字节都没变，再挂一行 9px 小字是噪音。
      return Promise.resolve(false);
    }
    renderTrips(state.plan);
    drawMap(state.plan);
    return pushPlanOrder(title);
  }

  function loadRoutines() {
    return api(ROUTINES, { timeoutMs: 15000 }).then(function (body) {
      renderRoutineChips((body && body.routines) || []);
    }, function (error) {
      var box = $('trip-routine-chips');
      if (!box) return;
      box.innerHTML = '<span class="trip-chip-empty">读取常做的事失败：' + esc(error && error.message ? error.message : '连不上服务') + '</span>';
      var retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'btn';
      retry.textContent = '重试读取';
      retry.addEventListener('click', function () { retry.disabled = true; loadRoutines(); });
      box.appendChild(retry);
    });
  }

  function postRoutine(payload) {
    return api(ROUTINES, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      timeoutMs: 20000
    }).then(function (body) {
      if (body && body.plan) render(body.plan);
      renderRoutineChips((body && body.routines) || []);
      return body;
    });
  }

  function openSchedule() {
    var dialog = $('trip-schedule-dialog');
    if (!dialog) return;
    var msg = $('trip-schedule-msg');
    if (msg) msg.textContent = '';
    api(SCHEDULE, { timeoutMs: 15000 }).then(function (body) {
      var text = $('trip-schedule-text');
      var lessons = (body && body.lessons) || [];
      if (text && !text.value) {
        text.value = lessons.map(function (item) {
          var days = ['', '一', '二', '三', '四', '五', '六', '日'];
          return '周' + (days[item.weekday] || '一') + ' ' + item.start + '-' + item.end + ' ' +
            (item.name || item.title || '') + ' ' + (item.place || '');
        }).join('\n');
      }
    }, function () {});
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else dialog.setAttribute('open', 'open');
  }

  function saveSchedule() {
    var text = $('trip-schedule-text');
    var msg = $('trip-schedule-msg');
    if (!text) return;
    api(SCHEDULE, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: text.value }),
      timeoutMs: 20000
    }).then(function (body) {
      if (body && body.plan) render(body.plan);
      var rejected = (body && body.rejected) || [];
      if (msg) {
        msg.textContent = rejected.length
          ? '存了 ' + body.lessons + ' 节课；这几行没认出来：' + rejected.join(' / ')
          : '存了 ' + body.lessons + ' 节课。';
      }
    }, function (error) {
      if (msg) msg.textContent = error && error.message ? error.message : '没存上';
    });
  }

  // 手机截图动辄三四 MB，弱网上传要半分钟，模型也读得更慢：先缩到宽 1400 再传。
  // 缩不动（老浏览器 / 图坏了）就返回空串，调用方退回原图。
  function shrinkImage(file) {
    return new Promise(function (resolve) {
      var url = URL.createObjectURL(file);
      var img = new Image();
      img.onload = function () {
        var data = '';
        try {
          var width = img.naturalWidth || 1400;
          var height = img.naturalHeight || 1000;
          var scale = Math.min(1, 1400 / width);
          var canvas = document.createElement('canvas');
          canvas.width = Math.round(width * scale);
          canvas.height = Math.round(height * scale);
          canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
          data = canvas.toDataURL('image/png');
        } catch (error) {
          data = '';
        }
        URL.revokeObjectURL(url);
        resolve(data);
      };
      img.onerror = function () {
        URL.revokeObjectURL(url);
        resolve('');
      };
      img.src = url;
    });
  }

  function readAsDataUrl(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () { resolve(reader.result); };
      reader.onerror = function () { reject(new Error('这张图读不出来，换一张试试')); };
      reader.readAsDataURL(file);
    });
  }

  // 课表截图：只读成草稿填进上面的框，存不存由人点保存决定。
  // 本地 35B 读一张课表实测 94.8 秒，所以这条请求单独给 200 秒，别按 30 秒的默认值掐。
  function readScheduleShot() {
    var input = $('trip-schedule-file');
    var msg = $('trip-schedule-msg');
    var shot = $('trip-schedule-shot');
    if (!input) return;
    var file = input.files && input.files[0];
    if (!file) return;
    if (msg) msg.textContent = '正在读图，这一张要几十秒，这个窗先别关。';
    if (shot) shot.disabled = true;
    shrinkImage(file).then(function (shrunk) {
      return shrunk || readAsDataUrl(file);
    }).then(function (dataUrl) {
      return api(SCHEDULE, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ image: dataUrl }),
        timeoutMs: 200000
      });
    }).then(function (body) {
      var text = $('trip-schedule-text');
      if (text && body && body.text) text.value = body.text;
      if (msg) {
        var rejected = (body && body.rejected) || [];
        msg.textContent = '认出 ' + ((body && body.count) || 0) + ' 节课，核对一下再点保存。' +
          (rejected.length ? '这几行没认出来：' + rejected.join(' / ') : '');
      }
    }, function (error) {
      if (msg) msg.textContent = (error && error.message)
        ? error.message
        : '读图失败，换张清楚点的截图，或者直接贴文字。';
    }).then(function () {
      if (shot) shot.disabled = false;
      input.value = '';
    });
  }

  // ── 底图模式：自绘 / OSM / 高德 / 百度 ───────────────────────────────
  // 自绘是默认：离线可用、不依赖 key。OSM 用 Leaflet 拉官方瓦片。
  // 高德、百度要 key，配置从后端读（值只从环境变量来，页面里没有字面量）；
  // 没有 key 时按钮可见但禁用，点了给一句话，不是没反应。
  var MAP_CONF = '/api/agent/map/config';
  var MAP_KEYS = '/api/agent/map/keys';
  // 配置里没给瓦片源时的兜底，跟后端 OSM_TILE_DEFAULT 保持一致（真正的值以 conf.osm.tile 为准）。
  // 指向 FOSSGIS 的 OSM 镜像而不是官方源：官方源在本机 20 秒都不通，镜像是同一份 OSM 数据。
  var OSM_TILE_DEFAULT = 'https://tile.openstreetmap.de/{z}/{x}/{y}.png';
  var POI_SAVE = '/api/agent/campus/poi';
  // （校区路网快照见 js/campus-osm.js：window.NH_CAMPUS_OSM）
  var MODES = [
    // 自绘也画 OSM 的路网和楼位，署名跑不掉（ODbL）；虚线是估算位置，写在署名后面当图例。
    { id: 'sketch', label: '自绘',
      credit: '© OpenStreetMap contributors, ODbL 1.0 · 虚线=位置估算' },
    { id: 'osm', label: 'OSM', credit: '© OpenStreetMap contributors' },
    { id: 'amap', label: '高德', credit: '© 高德地图' },
    { id: 'baidu', label: '百度', credit: '© 百度地图' }
  ];
  var mode = { id: 'sketch', conf: null, geo: null, adapter: null, busy: false };
  var mapView = '3d';
  var planeFrame = null;
  var sketchFrame = null;
  var planeZoom = 1;
  var planeCenter = null;
  try {
    var savedMode = localStorage.getItem('nh_map_mode');
    if (savedMode) mode.id = savedMode;
    if (mode.id !== 'sketch') mapView = '2d';
  } catch (e) {}

  function mapWrap() {
    var host = $('trip-map');
    return host && host.parentNode;
  }

  // 取一档的名字/署名：先看注册表（第三方 register 进来的），没有才回落内置 MODES，
  // 都没有就返回空对象。refreshModes 的 title 和 credit 都靠它取名——否则第三方注册了
  // 也只在注册表里躺着，界面上点不到、也取不到署名。
  function modeSpec(id) {
    return getProvider(id) || MODES.filter(function (m) { return m.id === id; })[0] || {};
  }

  function modeBar() {
    var box = mapWrap();
    if (!box) return null;
    var bar = box.querySelector('.map-modes');
    if (bar) return bar;
    bar = document.createElement('div');
    bar.className = 'map-modes';
    bar.setAttribute('role', 'group');
    bar.setAttribute('aria-label', '地图视图');
    var views = document.createElement('div');
    views.className = 'map-views';
    views.innerHTML = '<button type="button" data-map-view="3d" aria-label="3D 视图">3D</button>' +
      '<button type="button" data-map-view="2d" aria-expanded="false" aria-controls="map-channels" aria-label="2D 视图与底图">2D</button>';
    bar.appendChild(views);
    var channels = document.createElement('div');
    channels.id = 'map-channels';
    channels.className = 'map-channels';
    channels.hidden = true;
    bar.appendChild(channels);
    views.addEventListener('click', function (event) {
      var button = event.target.closest('[data-map-view]');
      if (!button) return;
      var next = button.getAttribute('data-map-view');
      channels.hidden = next === '3d' || !channels.hidden;
      mapView = next;
      if (next === '3d') {
        closeKeyPanel();
        teardownOnline();
        mode.id = 'sketch';
        saveMode();
        if (state.plan) drawMap(state.plan);
      } else if (mode.id === 'sketch' && state.plan) drawMap(state.plan);
      refreshModes();
    });
    bar.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape') return;
      channels.hidden = true;
      views.querySelector('[data-map-view="2d"]').focus();
      refreshModes();
    });
    MODES.forEach(function (m) {
      var button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('data-map-mode', m.id);
      button.textContent = m.label;
      channels.appendChild(button);
    });
    // 第三方 register 进来的底图也排进这排按钮，否则注册了界面上点不到。
    // 只补不在内置 MODES 里的 id，内置那四个不重复画。名字缺了就用 id 兜底。
    listProviders().forEach(function (spec) {
      if (!spec || !spec.id) return;
      var known = MODES.filter(function (m) { return m.id === spec.id; })[0];
      if (known) return;
      var button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('data-map-mode', spec.id);
      button.textContent = spec.label || spec.id;
      bar.querySelector('.map-channels').appendChild(button);
    });
    // 路线怎么走，跟底图是两件事，分成单独一组并加一道竖线：
    // 沿路 = 绕楼、贴路的折线，直线 = 楼与楼直连（拿不准的时候能一键切回来看清楚）。
    var tools = document.createElement('div');
    tools.className = 'map-tools';
    tools.setAttribute('role', 'group');
    tools.setAttribute('aria-label', '路线与位置');
    box.appendChild(tools);
    var lines = document.createElement('div');
    lines.className = 'map-line-tools';
    bar.appendChild(lines);
    [['road', '绕楼'], ['straight', '直线']].forEach(function (item) {
      var button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('data-map-line', item[0]);
      button.setAttribute('aria-label', item[1]);
      button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="19" r="2"/><path d="' +
        (item[0] === 'road' ? 'M5 17V8a4 4 0 0 1 8 0v7a3 3 0 0 0 6 0V4m-4 4 4-4 3 4' : 'M7 17 19 5m-6 0h6v6') +
        '"/></svg><span class="map-line-label">' + item[1] + '</span>';
      // 别写「沿路」：校园快照里只有外圈和几条干道，楼与楼之间一条人行道都没有，
      // 后端能做的只是绕开楼体（实测绕行 1.2–2.1 倍），写成沿路等于骗人。
      button.title = item[0] === 'road' ? '绕开楼体走（校园路网只有主干道，楼间没有人行道）' : '楼与楼直接连一条线';
      lines.appendChild(button);
    });
    box.addEventListener('click', function (event) {
      var lineButton = event.target.closest('[data-map-line]');
      if (lineButton) {
        var want = lineButton.getAttribute('data-map-line');
        try { localStorage.setItem('nh_map_line', want); } catch (e) {}
        refreshModes();
        if (state.plan) drawMap(state.plan);
        return;
      }
      var button = event.target.closest('[data-map-mode]');
      if (!button) return;
      if (button.disabled) {
        // 这里只是兜底：四档按钮永远是 enabled（见 refreshModes），点了就有反应。
        return;
      }
      mapView = '2d';
      choose(button.getAttribute('data-map-mode'));
    });
    // 「我在哪」：选一处地点就按它算起点，路线、时刻、米数一起重排。
    // 用原生 select 而不是自绘下拉——手机上系统选择器触控面积够，也不用另写键盘操作。
    // 原先这条旁边还有一颗准星按钮（叫出游标、拖针改起点），两条路都在定起点，用户 11-24
    // 直接说「功能重叠了」。改为一条：选楼定起点，针按起点常亮，拖针仍是微调。
    var pick = document.createElement('select');
    pick.id = 'map-here-select';
    pick.className = 'map-here-select';
    pick.title = '你现在在哪栋楼：选了就按这儿算路线';
    pick.setAttribute('aria-label', '我现在在哪');
    pick.addEventListener('change', function () {
      var value = pick.value;
      if (!value) return;
      setHere(value);
    });
    var placeTool = document.createElement('label');
    placeTool.className = 'map-place-tool';
    placeTool.title = pick.title;
    placeTool.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 10c0 5-7 11-7 11S5 15 5 10a7 7 0 1 1 14 0Z"/><circle cx="12" cy="10" r="2.5"/></svg>';
    placeTool.appendChild(pick);
    tools.appendChild(placeTool);
    var zoom = document.createElement('div');
    zoom.className = 'map-plane-zoom';
    zoom.hidden = true;
    zoom.innerHTML = '<button type="button" data-plane-zoom="in" aria-label="放大平面图">+</button>' +
      '<button type="button" data-plane-zoom="out" aria-label="缩小平面图">−</button>' +
      '<button type="button" data-plane-zoom="reset" aria-label="复位平面图">⟲</button>';
    zoom.addEventListener('click', function (event) {
      var button = event.target.closest('[data-plane-zoom]');
      if (!button) return;
      var what = button.getAttribute('data-plane-zoom');
      planeZoom = what === 'reset' ? 1 : Math.max(.55, Math.min(5, planeZoom * (what === 'in' ? 1.35 : 1 / 1.35)));
      if (what === 'reset') planeCenter = null;
      if (state.plan) drawMap(state.plan);
    });
    tools.appendChild(zoom);
    fillHere();
    box.appendChild(bar);
    // 早先建好的缩放键和「＋地点」也收进来：它们原来浮在画布右上角，挡住半张图。
    ['.map3d-zoom'].forEach(function (sel) {
      var node = box.querySelector(sel);
      if (node) tools.appendChild(node);
    });
    return bar;
  }

  // 地点是后加载的（plan 拿到才有），所以选项每次重画地图时补一遍。
  function fillHere() {
    var pick = $('map-here-select');
    if (!pick) return;
    var plan = state.plan || {};
    var pois = Array.isArray(plan.pois) ? plan.pois : [];
    if (!pois.length) return;
    var here = plan.here || null;
    var current = here ? 'place:' + here.name : '';
    // 选项没变就别重建：重建会把正在展开的手机选择器关掉。
    var signature = current + '|' + pois.map(function (p) { return p.name; }).join(',');
    if (pick.getAttribute('data-signature') === signature) return;
    pick.setAttribute('data-signature', signature);
    var options = ['<option value="">我在…</option>'];
    pois.forEach(function (p) {
      options.push('<option value="place:' + esc(p.name) + '">' + esc(p.name) + '</option>');
    });
    pick.innerHTML = options.join('');
    pick.value = current;
  }

  // 标「我在哪」走的是同一份计划接口：服务端重算完再拿它重画，页面自己不猜。
  function setHere(value) {
    var place = value.replace(/^place:/, '');
    if (!place) return Promise.resolve(false);
    return api(PLAN, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'here', place: place }),
      timeoutMs: 15000
    }).then(function (body) {
      if (body && body.plan) render(body.plan);
      var here = body && body.plan && body.plan.here;
      orderNote(here ? '起点换成「' + here.name + '」，路线按这儿重排了。' : '起点标上了。');
      return true;
    }, function (error) {
      orderNote('位置没标上（' + (error && error.message ? error.message : '连不上服务') + '）：起点还是原来的。');
      return false;
    });
  }

  function refreshModes() {
    var bar = modeBar();
    var box = mapWrap();
    if (!bar || !box) return;
    var conf = mode.conf || {};
    var planeControls = box.querySelector('.map-plane-zoom');
    if (planeControls) planeControls.hidden = mapView !== '2d' || mode.id !== 'sketch';
    // 晚于建栏才 register 进来的第三方：modeBar 只在建栏时遍历一次注册表，这里补一次，
    // 把注册表里还没有按钮的档追加进去（内置四档 + 已画过的跳过）。否则注册了界面上点不到。
    listProviders().forEach(function (spec) {
      if (!spec || !spec.id) return;
      if (bar.querySelector('[data-map-mode="' + spec.id + '"]')) return;
      if (MODES.some(function (m) { return m.id === spec.id; })) return;
      var button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('data-map-mode', spec.id);
      button.textContent = spec.label || spec.id;
      bar.querySelector('.map-channels').appendChild(button);
    });
    bar.querySelectorAll('[data-map-mode]').forEach(function (button) {
      var id = button.getAttribute('data-map-mode');
      var ready = id === 'sketch' || id === 'osm' ||
        !!(conf[id] && conf[id].enabled === true && conf[id].key);
      button.disabled = false;
      // 不写 aria-disabled：这颗按钮点得动（点了弹面板填 Key），标成「已禁用」是对读屏
      // 说谎，自动化工具也会照着这条真点不中。灰不灰用 .is-off 表达，为什么灰写在 title 里。
      button.setAttribute('data-map-ready', ready ? '1' : '0');
      button.classList.toggle('is-off', !ready);
      button.setAttribute('aria-pressed', id === mode.id ? 'true' : 'false');
      button.title = ready ? modeSpec(id).credit || ''
        : '还没配 key，点一下填 Key（也可先用自绘或 OSM）';
    });
    var currentLine = lineMode();
    bar.querySelectorAll('[data-map-view]').forEach(function (button) {
      var viewId = button.getAttribute('data-map-view');
      button.setAttribute('aria-pressed', viewId === mapView ? 'true' : 'false');
      if (viewId === '2d') button.setAttribute('aria-expanded', bar.querySelector('.map-channels').hidden ? 'false' : 'true');
    });
    box.querySelectorAll('[data-map-line]').forEach(function (button) {
      button.setAttribute('aria-pressed', button.getAttribute('data-map-line') === currentLine ? 'true' : 'false');
    });
    var credit = box.querySelector('.map-credit');
    var current = modeSpec(mode.id);
    if (current && current.credit) {
      if (!credit) {
        credit = document.createElement('span');
        credit.className = 'map-credit';
        // 署名塞进「校园示意…」那一段里，不自己占一条绝对定位的底边：
        // 挂在 wrap 上要跟图例、说明条抢同一块地方（1280、1100、390 三个宽度都和右侧图例叠成一团），
        // 挂在画布上又会被 map3d 每帧重建子节点时抹掉。
        (box.querySelector('.trip-map-note') || box).appendChild(credit);
      }
      // 前面那个分隔点由 CSS 的 ::before 画，别写进文字里：文本会被拼进段落的可读文字。
      credit.textContent = current.credit;
    } else if (credit) {
      credit.remove();
    }
  }

  function note(text) {
    var box = mapWrap();
    if (!box) return;
    var el = box.querySelector('.map-note');
    if (!text) { if (el) el.remove(); return; }
    if (!el) {
      el = document.createElement('p');
      el.className = 'map-note';
      el.setAttribute('role', 'status');
      box.appendChild(el);
    }
    el.textContent = text;
  }

  function loadModeConf() {
    if (mode.conf) return Promise.resolve(mode.conf);
    return api(MAP_CONF, { timeoutMs: 8000 }).then(function (body) {
      mode.conf = body || {};
      return mode.conf;
    }, function () {
      mode.conf = {};
      return mode.conf;
    });
  }

  // 校区经纬度基准：取自 OSM 快照的西北角，跟 campus-geo.json 是同一套投影
  // （0.9 米/像素、x 向东、y 向南）。快照是静态脚本（js/campus-osm.js），没到就等于
  // 没有基准，在线档如实说不出来。
  // 这里不再走 calibration.osmToPoi：那个换算只有各轴缩放没有旋转，套上去整片北移约 290 米。
  function geo() {
    if (mode.geo) return Promise.resolve(mode.geo);
    var data = window.NH_CAMPUS_OSM;
    if (!data || !data.origin || !Number.isFinite(data.origin.lat)) {
      return Promise.reject(new Error('还缺校区经纬度基准，先看自绘或 OSM'));
    }
    mode.geo = {
      lat: data.origin.lat, lon: data.origin.lon,
      mpp: Number(data.metersPerPixel) || 0.9
    };
    return Promise.resolve(mode.geo);
  }

  var M_PER_DEG = 111320;
  // 快照像素 → 经纬度（campus-geo.json 的 projection 就是这一条式子）。
  function pxToWgs(x, y) {
    var g = mode.geo;
    return {
      lat: g.lat - (y * g.mpp) / M_PER_DEG,
      lon: g.lon + (x * g.mpp) / (M_PER_DEG * Math.cos(g.lat * Math.PI / 180))
    };
  }
  function wgsToPx(lat, lon) {
    var g = mode.geo;
    return {
      x: ((lon - g.lon) * M_PER_DEG * Math.cos(g.lat * Math.PI / 180)) / g.mpp,
      y: ((g.lat - lat) * M_PER_DEG) / g.mpp
    };
  }

  // ── 平面坐标 ⇄ 快照像素 ───────────────────────────────────────────────
  // POI 里存的 x/y 是「平面图坐标」（画示意地图那套），而经纬度基准是挂在
  // 快照像素平面上的。两者差一个带旋转的仿射变换，系数只活在 campus-geo.json
  // 里（planToSnapshot.a/b/tx/ty），这里不复制数值，缺了就按恒等回退。
  var planTf = null;
  var planTfReady = null;

  function loadPlanTf() {
    if (planTfReady) return planTfReady;
    planTfReady = new Promise(function (resolve) {
      var data = window.NH_CAMPUS_GEO;
      if (!data || !data.planToSnapshot) {
        return fetch('js/campus-geo.json')
          .then(function (res) { if (!res.ok) throw new Error('HTTP ' + res.status); return res.json(); })
          .then(function (json) { resolve(json && json.planToSnapshot ? json : null); })
          .catch(function () { resolve(null); });
      }
      resolve(data);
    }).then(function (data) {
      var t = data && data.planToSnapshot;
      if (t && Number.isFinite(t.a) && Number.isFinite(t.b) && Number.isFinite(t.tx) && Number.isFinite(t.ty)) {
        planTf = t;
      }
      if (!planTf) console.warn('[nhTrip] campus-geo.json 缺 planToSnapshot，平面坐标按快照像素用');
      return planTf;
    });
    return planTfReady;
  }

  function planToSnapshot(x, y) {
    var t = planTf;
    if (!t) return { x: x, y: y };
    return { x: t.a * x - t.b * y + t.tx, y: t.b * x + t.a * y + t.ty };
  }

  function snapshotToPlan(sx, sy) {
    var t = planTf;
    if (!t) return { x: sx, y: sy };
    // [[a,-b],[b,a]] 的逆：det = a²+b²，旋转+缩放永远可逆。
    var det = t.a * t.a + t.b * t.b;
    var dx = sx - t.tx, dy = sy - t.ty;
    return { x: (t.a * dx + t.b * dy) / det, y: (t.a * dy - t.b * dx) / det };
  }

  // 国内三家的坐标：高德是 GCJ-02，百度是 BD-09，OSM 是 WGS-84。
  // 换算是公开的偏移算法，不算测绘数据；不换算会整体偏几百米。
  var GCJ_A = 6378245.0;
  var GCJ_EE = 0.00669342162296594323;
  function outOfChina(lat, lon) {
    return !(lon > 73.66 && lon < 135.05 && lat > 3.86 && lat < 53.55);
  }
  function tLat(x, y) {
    var r = -100 + 2 * x + 3 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
    r += (20 * Math.sin(6 * x * Math.PI) + 20 * Math.sin(2 * x * Math.PI)) * 2 / 3;
    r += (20 * Math.sin(y * Math.PI) + 40 * Math.sin(y / 3 * Math.PI)) * 2 / 3;
    r += (160 * Math.sin(y / 12 * Math.PI) + 320 * Math.sin(y * Math.PI / 30)) * 2 / 3;
    return r;
  }
  function tLon(x, y) {
    var r = 300 + x + 2 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
    r += (20 * Math.sin(6 * x * Math.PI) + 20 * Math.sin(2 * x * Math.PI)) * 2 / 3;
    r += (20 * Math.sin(x * Math.PI) + 40 * Math.sin(x / 3 * Math.PI)) * 2 / 3;
    r += (150 * Math.sin(x / 12 * Math.PI) + 300 * Math.sin(x / 30 * Math.PI)) * 2 / 3;
    return r;
  }
  function wgsToGcj(lat, lon) {
    if (outOfChina(lat, lon)) return { lat: lat, lon: lon };
    var dLat = tLat(lon - 105, lat - 35);
    var dLon = tLon(lon - 105, lat - 35);
    var rad = lat / 180 * Math.PI;
    var magic = Math.sin(rad);
    magic = 1 - GCJ_EE * magic * magic;
    var sqrtMagic = Math.sqrt(magic);
    dLat = (dLat * 180) / ((GCJ_A * (1 - GCJ_EE)) / (magic * sqrtMagic) * Math.PI);
    dLon = (dLon * 180) / (GCJ_A / sqrtMagic * Math.cos(rad) * Math.PI);
    return { lat: lat + dLat, lon: lon + dLon };
  }
  function gcjToBd(lat, lon) {
    var z = Math.sqrt(lon * lon + lat * lat) + 0.00002 * Math.sin(lat * Math.PI * 3000 / 180);
    var theta = Math.atan2(lat, lon) + 0.000003 * Math.cos(lon * Math.PI * 3000 / 180);
    return { lat: z * Math.sin(theta) + 0.006, lon: z * Math.cos(theta) + 0.0065 };
  }
  function bdToGcj(lat, lon) {
    var x = lon - 0.0065;
    var y = lat - 0.006;
    var z = Math.sqrt(x * x + y * y) - 0.00002 * Math.sin(y * Math.PI * 3000 / 180);
    var theta = Math.atan2(y, x) - 0.000003 * Math.cos(x * Math.PI * 3000 / 180);
    return { lat: z * Math.sin(theta), lon: z * Math.cos(theta) };
  }
  function gcjToWgs(lat, lon) {
    var now = wgsToGcj(lat, lon);
    return { lat: lat - (now.lat - lat), lon: lon - (now.lon - lon) };
  }

  function loadScript(src, ready) {
    return new Promise(function (resolve, reject) {
      if (ready()) { resolve(); return; }
      var script = document.createElement('script');
      var settled = false;
      var timer = window.setTimeout(function () {
        if (settled) return;
        settled = true;
        reject(new Error('在线底图没连上，先用示意地图'));
      }, 15000);
      script.src = src;
      script.async = true;
      script.onload = function () {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        resolve();
      };
      script.onerror = function () {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        reject(new Error('在线底图没连上，先用示意地图'));
      };
      document.head.appendChild(script);
    });
  }

  function loadLeaflet() {
    var link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css';
    document.head.appendChild(link);
    return loadScript('https://unpkg.com/leaflet@1.9.4/dist/leaflet.js',
      function () { return !!window.L; });
  }

  // 脚本进来了不代表图画出来了：瓦片被墙、域名没进白名单，都会静默留一块灰。
  // 所以等第一笔真的画出来；等不到就当这一档连不上，拆掉让 choose 退回示意地图。
  function waitFirst(map, events, message, cleanup) {
    return new Promise(function (resolve, reject) {
      var done = false;
      function hit() { if (!done) { done = true; resolve(); } }
      events.forEach(function (name) { map.on(name, hit); });
      // 4 秒：验收口径是「6 秒内回退并提示」，这里给脚本加载和重绘留出余量。
      // 本机连不上 tile.openstreetmap.org 时，用户不该盯着一块空白的「正在连…」等下去。
      window.setTimeout(function () {
        if (done) return;
        done = true;
        try { cleanup(); } catch (e) {}
        reject(new Error(message));
      }, 4000);
    });
  }

  // ── 底图供应商接口（window.nhMapProviders）────────────────────────────
  // 别人接自己的地图（例如一张 plain-image 校区图、天地图、自建瓦片）：引一段 JS 调
  // nhMapProviders.register({...}) 即可，这里所有换档只认注册表，不写死任何一家。
  // spec = { id, label, credit, needsKey, init(el, ctx) -> Promise<adapter> }
  //   ctx = { tile, key, secret, pois, geo, proj:{ wgsToGcj, gcjToBd } }
  // adapter = { kind,                          // 该档的坐标系名：'osm'|'amap'|'baidu'|…
  //             toPlan(clientX, clientY) -> {x,y},   // 容器像素 → 平面坐标
  //             fromPlan(x, y) -> {lat,lon},         // 平面坐标 → 该档经纬度
  //             toScreen(x, y) -> {x,y},             // 平面坐标 → 容器像素（画路线/楼点用）
  //             frame(latlngs), onMove(cb), destroy() }
  // 注：不列 setMarkers —— 三内置适配器都实现成空函数、shell 也从不调它，
  // POI/「我在哪」由 shell 用 toScreen 自己画在覆盖层上，接入方不必实现。
  // 坐标口径：adapter.fromPlan 返回该档自家的经纬度（OSM=WGS-84，高德=GCJ-02，百度=BD-09），
  // 平面 ⇄ 各家坐标系的换算由宿主 toMode/fromMode 统一做，第三方不用自己管 GCJ/BD 偏移。
  var providers = {};
  var providerOrder = [];

  function registerProvider(spec) {
    if (!spec || !spec.id || typeof spec.init !== 'function') return false;
    if (!providers[spec.id]) providerOrder.push(spec.id);
    providers[spec.id] = spec;
    return true;
  }

  function getProvider(id) {
    return providers[id] || null;
  }

  function listProviders() {
    return providerOrder.map(function (id) { return providers[id]; });
  }

  window.nhMapProviders = {
    register: registerProvider,
    get: getProvider,
    list: listProviders
  };

  // 每档取自己的那份配置：高德/百度认 key/secret，OSM 认 tile。
  // 之前写死 key:''，导致「配了 key 也判得出 ready、真去连却拿不到 key」——
  // 永远弹「还没配 key」。这里按 id 从 mode.conf 里翻自己那档。
  function providerCtx(id) {
    var conf = mode.conf || {};
    var mine = conf[id] || {};
    return {
      tile: mine.tile || (conf.osm && conf.osm.tile) || OSM_TILE_DEFAULT,
      key: mine.key || '',
      secret: mine.secret || '',
      pois: (state.plan && state.plan.pois) || [],
      geo: mode.geo, proj: { wgsToGcj: wgsToGcj, gcjToBd: gcjToBd }
    };
  }

  function makeMap(id, el) {
    var spec = getProvider(id);
    if (!spec) return Promise.reject(new Error('没有这一档'));
    return spec.init(el, providerCtx(id));
  }

  // 各档的 frame 都要先过一次「平面 → 自家经纬度」，收在这里别写三遍。
  function framePlan(adapter, points) {
    var pts = [];
    (points || []).forEach(function (p) {
      var at = adapter.fromPlan(p.x, p.y);
      if (at && Number.isFinite(at.lat) && Number.isFinite(at.lon)) pts.push(at);
    });
    if (pts.length) adapter.frame(pts);
  }

  registerProvider({
    id: 'osm', label: 'OSM', credit: '© OpenStreetMap contributors', needsKey: false,
    init: function (el, ctx) {
      return loadLeaflet().then(function () {
        var map = window.L.map(el, {
          // 缩放用页面自己那套 +/−/⟲（js/map3d.js 的 zoomBox），Leaflet 的关掉，
          // 不然在线档会冒出两套缩放控件。署名控件留着 —— OSM 条款要求显示 attribution。
          zoomControl: false, attributionControl: true, scrollWheelZoom: true, minZoom: 3, maxZoom: 19
        });
        var layer = window.L.tileLayer(ctx.tile, {
          maxZoom: 19, attribution: '© OpenStreetMap contributors'
        }).addTo(map);
        // 先把视口定到校区：Leaflet 有了视口才会去取瓦片，不定视口就等 tileload
        // 等于自己等自己（这里曾经必超时，哪一档都进不去）。framePlan 之后还会再框一次。
        var seed = [];
        (ctx.pois || []).forEach(function (p) {
          var at = toMode({ x: p.x, y: p.y }, 'osm');
          if (Number.isFinite(at.lat) && Number.isFinite(at.lon)) seed.push(window.L.latLng(at.lat, at.lon));
        });
        if (seed.length) map.fitBounds(window.L.latLngBounds(seed), { padding: [18, 18], animate: false });
        else map.setView([ctx.geo.lat, ctx.geo.lon], 17);
        // tileload 是瓦片图层自己的事件，不冒泡到 map；挂在 map 上永远等不到。
        return waitFirst(layer, ['tileload'], 'OSM 瓦片没连上，先用示意地图', function () {
          map.remove();
        }).then(function () { return {
          kind: 'osm',
          toPlan: function (cx, cy) {
            var ll = map.containerPointToLatLng([cx, cy]);
            return fromMode({ lat: ll.lat, lon: ll.lng }, 'osm');
          },
          fromPlan: function (x, y) { return toMode({ x: x, y: y }, 'osm'); },
          toScreen: function (x, y) {
            var p = toMode({ x: x, y: y }, 'osm');
            var q = map.latLngToContainerPoint(window.L.latLng(p.lat, p.lon));
            return { x: q.x, y: q.y };
          },
          frame: function (pts) {
            var bounds = window.L.latLngBounds(pts.map(function (p) {
              return window.L.latLng(p.lat, p.lon);
            }));
            map.fitBounds(bounds, { padding: [18, 18], animate: false });
          },
          setMarkers: function () {},
          onMove: function (cb) { map.on('move zoom resize', cb); },
          destroy: function () { map.remove(); }
        }; });
      });
    }
  });

  registerProvider({
    id: 'amap', label: '高德', credit: '© 高德地图', needsKey: true,
    init: function (el, ctx) {
      if (!ctx.key) throw new Error('还没配 key，先看自绘或 OSM');
      window._AMapSecurityConfig = { securityJsCode: ctx.secret || '' };
      return loadScript('https://webapi.amap.com/maps?v=2.0&key=' + encodeURIComponent(ctx.key),
        function () { return !!window.AMap; }).then(function () {
        var map = new window.AMap.Map(el, {
          viewMode: '2D', zoom: 16, zooms: [3, 19], showLabel: true, rotateEnable: false, pitchEnable: false
        });
        // 高德 2.0 没有 tilesloaded，'complete' 就是「首屏建完了」。
        // ponytail: key 被域名白名单拒掉时它照样 complete、画面空白，前端分辨不出来；
        // 这种情况看控制台原文（INVALID_USER_DOMAIN 一类），有需求再加像素校验。
        return waitFirst(map, ['complete'], '高德地图没出图，先用示意地图', function () {
          try { map.destroy(); } catch (e) {}
        }).then(function () { return {
          kind: 'amap',
          toPlan: function (cx, cy) {
            var p = map.containerToLngLat(new window.AMap.Pixel(cx, cy));
            return fromMode({ lat: p.getLat(), lon: p.getLng() }, 'amap');
          },
          fromPlan: function (x, y) { return toMode({ x: x, y: y }, 'amap'); },
          toScreen: function (x, y) {
            var p = toMode({ x: x, y: y }, 'amap');
            var q = map.lngLatToContainer(new window.AMap.LngLat(p.lon, p.lat));
            return { x: q.getX(), y: q.getY() };
          },
          frame: function (pts) {
            var lons = pts.map(function (p) { return p.lon; });
            var lats = pts.map(function (p) { return p.lat; });
            map.setBounds(new window.AMap.Bounds(
              [Math.min.apply(null, lons), Math.min.apply(null, lats)],
              [Math.max.apply(null, lons), Math.max.apply(null, lats)]));
          },
          setMarkers: function () {},
          onMove: function (cb) { map.on('mapmove', cb); map.on('zoomend', cb); map.on('moveend', cb); },
          destroy: function () { map.destroy(); }
        }; });
      });
    }
  });

  registerProvider({
    id: 'baidu', label: '百度', credit: '© 百度地图', needsKey: true,
    init: function (el, ctx) {
      if (!ctx.key) throw new Error('还没配 key，先看自绘或 OSM');
      // 走 getscript 而不是 api?type=webgl：后者只是一层 document.write 包装，
      // 异步插进去的脚本里 document.write 是空操作，BMapGL 永远不出现。
      return loadScript('https://api.map.baidu.com/getscript?type=webgl&v=1.0&ak=' +
        encodeURIComponent(ctx.key), function () { return !!window.BMapGL; }).then(function () {
        var map = new window.BMapGL.Map(el, { enableMapClick: false });
        map.centerAndZoom(new window.BMapGL.Point(mode.geo.lon, mode.geo.lat), 16);
        map.enableScrollWheelZoom(true);
        return waitFirst(map, ['tilesloaded'], '百度地图没出图，先用示意地图', function () {
          el.innerHTML = '';
        }).then(function () { return {
          kind: 'baidu',
          toPlan: function (cx, cy) {
            var p = map.pixelToPoint(new window.BMapGL.Pixel(cx, cy));
            return fromMode({ lat: p.lat, lon: p.lng }, 'baidu');
          },
          fromPlan: function (x, y) { return toMode({ x: x, y: y }, 'baidu'); },
          toScreen: function (x, y) {
            var p = toMode({ x: x, y: y }, 'baidu');
            var q = map.pointToOverlayPixel(new window.BMapGL.Point(p.lon, p.lat));
            return { x: q.x, y: q.y };
          },
          frame: function (pts) {
            map.setViewport(pts.map(function (p) { return new window.BMapGL.Point(p.lon, p.lat); }));
          },
          setMarkers: function () {},
          onMove: function (cb) {
            map.addEventListener('moveend', cb);
            map.addEventListener('zoomend', cb);
            map.addEventListener('moving', cb);
            map.addEventListener('zooming', cb);
          },
          destroy: function () { el.innerHTML = ''; }
        }; });
      });
    }
  });

  // 同一把校区坐标，按各档的坐标系换过去再交给 SDK。
  // 入参是平面坐标（POI x/y），先过 planToSnapshot 变成快照像素，才进经纬度基准。
  function toMode(px, kind) {
    var snap = planToSnapshot(px.x, px.y);
    var wgs = pxToWgs(snap.x, snap.y);
    var gcj = wgsToGcj(wgs.lat, wgs.lon);
    if (kind === 'amap') return gcj;
    if (kind === 'baidu') return gcjToBd(gcj.lat, gcj.lon);
    return wgs;
  }
  // fromMode 是 toMode 的严格逆：GCJ/BD → WGS-84 → 快照像素 → 平面坐标。
  // 加点/取点把点击落回平面，顺序反了地点就会错位到别的楼。
  function fromMode(point, kind) {
    var wgs;
    if (kind === 'amap') {
      wgs = gcjToWgs(point.lat, point.lon);
    } else if (kind === 'baidu') {
      var gcj = bdToGcj(point.lat, point.lon);
      wgs = gcjToWgs(gcj.lat, gcj.lon);
    } else {
      wgs = point;
    }
    var snap = wgsToPx(wgs.lat, wgs.lon);
    return snapshotToPlan(snap.x, snap.y);
  }

  var overlay = { canvas: null, ctx: null };

  function layoutOverlay() {
    var box = mapWrap();
    if (!box) return;
    if (!overlay.canvas) {
      overlay.canvas = document.createElement('canvas');
      overlay.canvas.className = 'map-overlay';
      box.appendChild(overlay.canvas);
      overlay.ctx = overlay.canvas.getContext('2d');
    }
    var rect = box.getBoundingClientRect();
    var dpr = Math.min(2, window.devicePixelRatio || 1);
    overlay.canvas.width = Math.max(1, Math.round(rect.width * dpr));
    overlay.canvas.height = Math.max(1, Math.round(rect.height * dpr));
    overlay.canvas.style.width = rect.width + 'px';
    overlay.canvas.style.height = rect.height + 'px';
    overlay.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  // 在线底图上只画我们自己的东西：这一趟的路线、经过的楼、站号。
  // 底图本身（路、水、绿地、楼块）交给各档自己画，我们不去复刻。
  function drawOverlay() {
    if (!overlay.ctx || !mode.adapter || !state.plan) return;
    var adapter = mode.adapter;
    var ctx = overlay.ctx;
    var w = overlay.canvas.width / (Math.min(2, window.devicePixelRatio || 1));
    var h = overlay.canvas.height / (Math.min(2, window.devicePixelRatio || 1));
    ctx.clearRect(0, 0, w, h);
    var pois = state.plan.pois || [];
    if (!pois.length) return;
    var byId = {};
    pois.forEach(function (p) { byId[p.id] = p; });
    // 路线走后端给的绕楼折线（trip.line，平面坐标）：只有它贴着路网走。
    // 某趟没有 line（老数据）才退化成站与站直连。
    var segs = [];
    var dots = [];
    (state.plan.trips || []).forEach(function (trip) {
      var order = (trip.stops || []).map(function (s) { return byId[s.place_id]; })
        .filter(function (p) { return p; });
      order.forEach(function (poi) { dots.push(poi); });
      if (trip.line && trip.line.length > 1) segs.push(trip.line);
      else if (order.length > 1) segs.push(order.map(function (p) { return [p.x, p.y]; }));
    });
    ctx.strokeStyle = token('--map-road2') || '#9A7B2E';
    ctx.lineWidth = 3;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    segs.forEach(function (seg) {
      seg.forEach(function (xy, i) {
        var at = adapter.toScreen(xy[0], xy[1]);
        if (i) ctx.lineTo(at.x, at.y); else ctx.moveTo(at.x, at.y);
      });
    });
    ctx.stroke();
    var pts = dots.map(function (poi) {
      var at = adapter.toScreen(poi.x, poi.y);
      return { poi: poi, x: at.x, y: at.y };
    });
    pts.forEach(function (p, i) {
      ctx.beginPath();
      ctx.arc(p.x, p.y, 9, 0, Math.PI * 2);
      ctx.fillStyle = token('--map-road1') || '#5C6B44';
      ctx.fill();
      ctx.fillStyle = '#fff';
      ctx.font = '600 11px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(String(i + 1), p.x, p.y);
    });
    // 站号永远画，楼名让位：楼挨得近时名字会叠成一坨（两栋楼只差几十米），
    // 往上一层层挪，挪不开就不画这栋的名字——站号还在，位置不会丢。
    var taken = [];
    ctx.font = '12px system-ui, sans-serif';
    ctx.fillStyle = token('--map-label') || '#333';
    // 在线底图自带地名，我们的楼名压在别人家底图上没有描边就会糊在一起。
    ctx.strokeStyle = token('--paper') || '#fff';
    ctx.lineWidth = 3;
    ctx.lineJoin = 'round';
    pts.forEach(function (p) {
      var w = ctx.measureText(p.poi.name).width;
      for (var lift = 17; lift <= 17 + 14 * 2; lift += 14) {
        var box = { l: p.x - w / 2 - 2, r: p.x + w / 2 + 2, t: p.y - lift - 8, b: p.y - lift + 8 };
        var clash = taken.some(function (q) {
          return box.l < q.r && q.l < box.r && box.t < q.b && q.t < box.b;
        });
        if (!clash) {
          taken.push(box);
          ctx.strokeText(p.poi.name, p.x, p.y - lift);
          ctx.fillText(p.poi.name, p.x, p.y - lift);
          break;
        }
      }
    });
    positionHere(state.plan);
  }

  function teardownOnline() {
    if (mode.adapter) {
      try { mode.adapter.destroy(); } catch (e) {}
      mode.adapter = null;
    }
    var box = mapWrap();
    if (box) {
      var old = box.querySelector('.map-online');
      if (old) old.remove();
    }
    if (overlay.canvas) { overlay.canvas.remove(); overlay.canvas = null; overlay.ctx = null; }
    var host = $('trip-map');
    if (host) host.style.visibility = '';
  }

  function openOnline(id) {
    var box = mapWrap();
    if (!box) return Promise.reject(new Error('地图面板不在'));
    return geo().then(function () {
      // 平面→快照的变换系数在 campus-geo.json 里，跟经纬度基准一起先备好，
      // 不然第一笔画下去还没拿到系数，路线会先错一次再被 onMove 纠正。
      return loadPlanTf();
    }).then(function () {
      return loadModeConf();
    }).then(function () {
      teardownOnline();
      var el = document.createElement('div');
      el.className = 'map-online';
      box.appendChild(el);
      // 在线档的底图缩放归 SDK 自己（Leaflet/高德/百度各有控件），面板上这套 +/− 只认
      // 自绘的 state（js/map3d.js 的 zoomBox），在这儿点了没反应 —— 收起来，别留死按钮。
      // 回自绘时 render() 会把 zoomBox 重新显示出来。
      var dead = box.querySelector('.map3d-zoom');
      if (dead) dead.hidden = true;
      return makeMap(id, el).then(function (adapter) {
        mode.adapter = adapter;
        var framed = (state.plan && state.plan.pois || []).slice();
        if (state.plan && state.plan.trips && state.plan.trips.length && box.clientHeight < 200) {
          var first = state.plan.trips[0];
          var byId = {};
          (state.plan.pois || []).forEach(function (p) { byId[p.id] = p; });
          var only = (first.stops || []).map(function (s) { return byId[s.place_id]; })
            .filter(function (p) { return p; });
          if (only.length) framed = only;
        }
        if (framed.length) {
          framePlan(adapter, framed);
        }
        layoutOverlay();
        adapter.onMove(function () { drawOverlay(); });
        var host = $('trip-map');
        if (host) host.style.visibility = 'hidden';
        drawOverlay();
        return adapter;
      });
    });
  }

  function saveMode() {
    try { localStorage.setItem('nh_map_mode', mode.id); } catch (e) {}
  }

  // ── 配 key 的小面板 ────────────────────────────────────────────────────
  // 点了高德/百度没 key、或 OSM 瓦片连不上时弹出来，填完直接存进数据目录再自动重连，
  // 不再把人晾在「还没配 key」一句提示上（那是原来的死路）。
  var keyPanel = null;
  var keyPanelStyle = false;

  // 面板样式由 trip.js 自己注入：page.html 的界面样式不归地图管，这里只管自己这一小块，
  // 输入框 16px 起（手机上再小会触发整页缩放）、整行铺满、44px 高（指尖点得准）。
  function ensureKeyPanelStyle() {
    if (keyPanelStyle) return;
    keyPanelStyle = true;
    var css = [
      // 面板是盖在地图上的浮层，不是地图下面的又一行：.trip-map-wrap 是定高（340px）
      // 的 flex 列且 overflow:hidden，#trip-map 吃 flex:1。面板一旦按普通子元素参与排版，
      // 就会把画布从 243px 挤到 13px，drawMap 于是按「扁带」画、:has(.trip-strip) 又把
      // 整条底图栏藏起来 —— 点了高德/百度就再也切不回来（用户报的「四档不能用」）。
      // 所以定成 absolute 浮层，只盖住画布下半，画布高度一个像素都不动。
      // inset 上边留 44px：工具栏高 39，面板不许压住那排按钮，否则同样切不回来。
      '.map-keys{display:flex;position:absolute;inset:44px 8px 8px;z-index:6;flex-direction:column;gap:10px;',
      '  margin:0;padding:12px;border:1px solid var(--line,#ddd);border-radius:var(--r-3,16px);overflow:auto;',
      '  background:var(--paper,#fff);box-shadow:0 10px 28px rgba(0,0,0,.28);font-size:16px;line-height:1.4;}',
      '.map-keys-sub{margin:0;color:var(--ink-2,#555);}',
      '.map-keys-field{display:flex;flex-direction:column;gap:4px;}',
      '.map-keys-field span{font-size:14px;color:var(--ink-2,#555);}',
      '.map-keys-field input{width:100%;min-height:44px;padding:8px 10px;font-size:16px;',
      '  border:1px solid var(--line,#ccc);border-radius:var(--r-2,10px);background:var(--paper,#fff);color:inherit;}',
      '.map-keys-error{margin:0;color:var(--danger,#c0392b);font-size:14px;}',
      '.map-keys-row{display:flex;gap:8px;flex-wrap:wrap;}',
      '.map-keys-row button{min-height:44px;padding:8px 16px;font-size:16px;border-radius:var(--r-2,10px);',
      '  border:1px solid var(--line,#ccc);background:var(--paper,#fff);color:inherit;cursor:pointer;}',
      '.map-keys-save{background:var(--accent,#2f6f4f);border-color:var(--accent,#2f6f4f);color:#fff;}',
      '.map-keys-save:disabled{opacity:.6;cursor:default;}',
      '.map-keys-hint{margin:0;font-size:13px;color:var(--ink-3,#888);}'
    ].join('');
    var style = document.createElement('style');
    style.setAttribute('data-nh-trip-keys', '');
    style.textContent = css;
    document.head.appendChild(style);
  }

  function closeKeyPanel() {
    if (keyPanel) { keyPanel.remove(); keyPanel = null; }
  }

  function openKeyPanel(id, subtitle) {
    var box = mapWrap();
    var bar = box && box.querySelector('.map-modes');
    if (!bar) return;
    closeKeyPanel();
    ensureKeyPanelStyle();
    var conf = mode.conf || {};
    var spec = getProvider(id) || {};
    var isOsm = id === 'osm';
    var providerConf = conf[id] || {};
    var panel = document.createElement('form');
    panel.className = 'map-keys';
    panel.setAttribute('aria-label', '配置' + (spec.label || id) + '底图');
    var text = '<p class="map-keys-sub"></p>';
    if (isOsm) {
      text += '<label class="map-keys-field"><span>瓦片地址</span>' +
        '<input name="tile" type="url" inputmode="url" autocomplete="off" spellcheck="false"' +
        ' placeholder="https://…/{z}/{x}/{y}.png"></label>';
    } else {
      text += '<label class="map-keys-field"><span>Key</span>' +
        '<input name="key" type="text" inputmode="text" autocomplete="off" spellcheck="false"' +
        ' placeholder="在' + (spec.label || id) + '开放平台申请的浏览器端 Key"></label>';
      if (id === 'amap') {
        text += '<label class="map-keys-field"><span>安全密钥（安全码）</span>' +
          '<input name="secret" type="text" inputmode="text" autocomplete="off" spellcheck="false"' +
          ' placeholder="控制台里的 jscode，没有可留空"></label>';
      }
    }
    text += '<p class="map-keys-error" role="alert" hidden></p>' +
      '<div class="map-keys-row">' +
      '<button type="submit" class="map-keys-save">保存并连接</button>' +
      '<button type="button" class="map-keys-cancel">取消</button></div>' +
      '<p class="map-keys-hint">Key 只存在这台服务器的数据目录里，不上传、不进日志。</p>';
    panel.innerHTML = text;
    panel.querySelector('.map-keys-sub').textContent = subtitle ||
      ('填上' + (spec.label || id) + '的 Key 就能切到这档底图，也可以先用自绘或 OSM。');
    var tileInput = panel.querySelector('[name=tile]');
    if (tileInput) tileInput.value = providerConf.tile || (conf.osm && conf.osm.tile) || '';
    var keyInput = panel.querySelector('[name=key]');
    if (keyInput) keyInput.value = providerConf.key || '';
    var secretInput = panel.querySelector('[name=secret]');
    if (secretInput) secretInput.value = providerConf.secret || '';
    function fail(message) {
      var el = panel.querySelector('.map-keys-error');
      el.textContent = message;
      el.hidden = false;
    }
    panel.querySelector('.map-keys-cancel').addEventListener('click', function () {
      closeKeyPanel();
      note('');
    });
    panel.addEventListener('submit', function (event) {
      event.preventDefault();
      var payload = { action: 'keys', provider: id };
      if (isOsm) payload.tile = (tileInput.value || '').trim();
      else payload.key = (keyInput.value || '').trim();
      if (secretInput) payload.secret = (secretInput.value || '').trim();
      if (!isOsm && !payload.key) { fail('Key 不能为空'); return; }
      var save = panel.querySelector('.map-keys-save');
      save.disabled = true;
      api(MAP_KEYS, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        timeoutMs: 10000
      }).then(function () {
        mode.conf = null;            // 强制下一次 loadModeConf 重读，别拿旧配置判断
        closeKeyPanel();
        return loadModeConf();
      }).then(function () {
        note('已保存，正在连接' + (spec.label || id) + '…');
        return choose(id);
      }, function (error) {
        save.disabled = false;
        fail((error && error.message) || '没存上，检查网络后再试');
      });
    });
    // 挂到画布外层容器，绝对定位浮在画布下半，不进 .map-modes：表单塞进工具栏会把
    // 390 的工具栏从单行撑成两行（53→314）。
    box.appendChild(panel);
    // 顶边跟着工具栏的实际高度走：398 宽的图上四档一共排成两排（71px），写死 44px
    // 会让面板压住第二排，高德/百度就点不到了 —— 面板再高一点也得能切档。
    panel.style.top = Math.round(bar.getBoundingClientRect().height + 4) + 'px';
    keyPanel = panel;
    var focusInput = isOsm ? tileInput : keyInput;
    if (focusInput) {
      focusInput.focus();
      // 长瓦片地址在窄框里 focus 会把光标落到末尾、把开头的 http 滚出视野，
      // 看着像个坏 URL。复位选区到开头，让它左对齐显示全值。
      try { focusInput.setSelectionRange(0, 0); } catch (_) {}
      // 光标复位只在 layout 后才稳：浏览器 focus 完成后还会在布局/绘制阶段
      // 把字段滚到光标处，覆盖同步那次 setSelectionRange。再在下一帧复位一次。
      requestAnimationFrame(function () {
        try { focusInput.setSelectionRange(0, 0); } catch (_) {}
        focusInput.scrollLeft = 0;
      });
    }
  }

  function choose(id) {
    if (mode.busy) return;
    loadModeConf().then(function () {
      var conf = mode.conf || {};
      var spec = getProvider(id);
      var ready = !spec || !spec.needsKey || !!(conf[id] && conf[id].enabled && conf[id].key);
      if (!ready) {
        // 没配 key 不再是一句死提示：弹面板填，存完自动回来重连这一档。
        note('');
        openKeyPanel(id);
        return null;
      }
      if (id === 'sketch') {
        closeKeyPanel();
        teardownOnline();
        mode.id = 'sketch';
        saveMode();
        refreshModes();
        note('');
        if (state.plan) drawMap(state.plan);
        return null;
      }
      mode.busy = true;
      // 换档的这几秒旧瓦片已经拆掉、新瓦片还没到，署名不能再挂着上一家。
      var staleWrap = mapWrap();
      var staleCredit = staleWrap && staleWrap.querySelector('.map-credit');
      if (staleCredit) staleCredit.remove();
      note('正在连' + (modeSpec(id).label || id) + '…');
      return openOnline(id).then(function () {
        if (mapView === '3d') {
          teardownOnline();
          mode.id = 'sketch';
          saveMode();
          refreshModes();
          if (state.plan) drawMap(state.plan);
          note('');
          return;
        }
        mode.id = id;
        saveMode();
        refreshModes();
        closeKeyPanel();
        note('');
      }).catch(function (error) {
        teardownOnline();
        mode.id = 'sketch';
        saveMode();
        refreshModes();
        if (state.plan) drawMap(state.plan);
        var message = (error && error.message) || '在线底图没连上，先用示意地图';
        note(message);
        // OSM 瓦片连不上时给出路：换个瓦片源就能用，直接把面板递到手上。
        if (id === 'osm' && message.indexOf('瓦片') >= 0) openKeyPanel(id, message + '：填一个能连上的瓦片地址，或先用自绘。');
      });
    }).then(function () {
      mode.busy = false;
    }, function () {
      mode.busy = false;
    });
  }

  // ── 可拖动的「我」标记 ─────────────────────────────────────────────────
  // 起点不再只能靠下拉框选：地图上这枚大头针按住就能拖，松手落到哪儿起点就到哪儿
  // （服务端重算、吸附到最近楼，页面自己不猜坐标）。针是一枚真按钮，键盘方向键也能挪，
  // 拖动时读出最近的楼和距离，落点仍然走同一份计划接口（save_here）。
  // 针挂在地图外层容器上，不进 #trip-map：自绘档每次 drawMap 都会把画布里清空重画，
  // 放进去会被抹掉；挂在容器上也吃不到 map3d 绑在画布上的旋转手势。
  var hereMarker = null;
  var hereDraft = null;     // 拖动/键盘挪动中、还没存回服务端的平面坐标
  var hereSaveTimer = 0;

  function markerHost() { return mapWrap(); }

  // 面板被压成扁带（对话态）时 drawMap 走的是行程条，画布上没有平面可指，
  // 这时候把针收起来，别留一个量不到位置的空壳。
  function boxTallEnough() {
    var host = mapWrap();
    if (!host) return false;
    return host.getBoundingClientRect().height >= 200;
  }

  function markerVisible(plan) {
    // 针就是「我现在在哪」：选过起点就常亮，选了「图书馆」地图上就得看见那颗点。
    // 以前要先点准星把游标「叫出来」才亮；那颗按钮跟「我在…」重叠，用户 11-24 报
    // 「功能重叠了」后删掉，只剩这一条路。没选过起点（plan.here 为空）就不画，
    // 免得针停在图正中冒充「我在这儿」。
    return !!(plan && (hereDraft || plan.here) && !state.route && boxTallEnough());
  }

  // 平面坐标 → 外层容器里的像素位置（针的锚点是底尖，所以上移 44、左移 22 居中）。
  function hereScreen(plan) {
    var here = hereDraft || plan.here || centerHere();
    if (!here) return null;
    if (mode.id === 'sketch' && mapView === '2d' && planeFrame) {
      var hostBox = $('trip-map').getBoundingClientRect();
      var wrap = mapWrap();
      var wrapBox = wrap.getBoundingClientRect();
      // 针的包含块是外框的 padding 盒：外框有 1px 边框时，left 差要扣掉边框宽度，
      // 否则 2D 下整根针稳定偏右下 1px（1280 与 390 都量到了）。
      return { x: hostBox.left - wrapBox.left - wrap.clientLeft + (here.x - planeFrame.x) * planeFrame.scale,
        y: hostBox.top - wrapBox.top - wrap.clientTop + (here.y - planeFrame.y) * planeFrame.scale };
    }
    if (mode.id !== 'sketch') {
      if (!mode.adapter) return null;
      return mode.adapter.toScreen(here.x, here.y);
    }
    var host = $('trip-map');
    if (!host) return null;
    var projected = window.nhMap3d && window.nhMap3d.at && window.nhMap3d.at(host, here.x, here.y);
    return projected || (sketchFrame && sketchFrame.at(here.x, here.y));
  }

  function centerHere() {
    var host = $('trip-map');
    if (!host) return null;
    var box = host.getBoundingClientRect();
    return pickAt({ clientX: box.left + box.width / 2, clientY: box.top + box.height / 2 });
  }

  function showHereLens(at) {
    var box = markerHost();
    var lens = box.querySelector('.map-cursor-lens');
    if (!lens) {
      lens = document.createElement('div');
      lens.className = 'map-cursor-lens';
      lens.setAttribute('aria-hidden', 'true');
      box.appendChild(lens);
    }
    var frame = planeMap(state.plan, 144, 144, at, pixelsPerPlanUnit() * 2);
    if (!frame) return;
    lens.innerHTML = frame.html + '<span class="map-lens-cross"></span><span class="map-lens-scale">2D · 2×</span>';
    lens.classList.add('is-visible');
  }

  function hideHereLens() {
    var lens = markerHost().querySelector('.map-cursor-lens');
    if (lens) lens.classList.remove('is-visible');
  }

  // 针的样子：高德那种小圆点——一点点大、带一个朝上的小楔形，不描大圈、不常亮、不常动。
  // 以前是 44px 纸底 + 2px 黑边 + 双层阴影 + 24px 棋盘格，压在图上就是一块补丁。
  // 样式写在这里而不是 page.html：那边现在归力工在改，先注一份等腾出来再挪进样式表。
  // ponytail: 样式暂住 JS，page.html 一空就搬过去（selector+declarations 已报给赛事）。
  var markerStyled = false;
  function markerStyles() {
    if (markerStyled || document.getElementById('map-here-shape')) return;
    markerStyled = true;
    var style = document.createElement('style');
    style.id = 'map-here-shape';
    style.textContent = [
      // 44 的盒子留着：触屏上手指要抓得住。看得见的只是中间那颗 14px 的点——
      // 盒子本身透明、无边框、无底色，所以不挡图。
      '.trip-map-wrap .map-here-marker{width:44px;height:44px;padding:0;border:0;border-radius:var(--r-circle,50%);',
      'background:none;box-shadow:none;z-index:8;opacity:.78;',
      'transition:opacity .12s ease}',
      '.trip-map-wrap .map-here-marker:focus-visible{outline:2px solid var(--accent);outline-offset:4px;opacity:1}',
      '.trip-map-wrap .map-here-marker.is-active{opacity:1}',
      // 白圈靠 SVG 圆的 stroke，投影靠 filter：box-shadow 的 spread 在这颗点上会被画成
      // 圆角方框（page.html 里那条 0 0 0 1px 就是它），所以这里显式清掉。
      '.trip-map-wrap .map-here-dot{position:absolute;left:50%;top:50%;width:18px;height:18px;',
      'margin:-9px 0 0 -9px;display:block;border:0;background:none;box-shadow:none;overflow:visible;',
      'filter:drop-shadow(0 1px 2px rgba(0,0,0,.3))}',
      '.trip-map-wrap .map-here-dot circle{fill:var(--accent);stroke:rgba(255,255,255,.95);stroke-width:1.8}',
      '.trip-map-wrap .map-here-dot::after{display:none}',
      '.trip-map-wrap .map-here-tip{position:absolute;left:50%;top:8px;width:0;height:0;',
      'margin-left:-4px;border:4px solid transparent;border-top:0;border-bottom:6px solid var(--accent)}',
      // 提示文字给读屏留着，视觉上不再压在地图上。
      '.trip-map-wrap .map-here-hint{display:block;position:absolute;width:1px;height:1px;',
      'overflow:hidden;clip-path:inset(50%);white-space:nowrap}',
      // 路线档按钮的按下态原来只有 16% 的淡底，扫一眼分不出现在走的是哪一档。
      '.map-line-tools button[aria-pressed=true]{background:var(--accent);color:var(--on-accent)}',
      '.map-line-tools button[aria-pressed=true]:hover{background:var(--accent);color:var(--on-accent)}'
    ].join('');
    document.head.appendChild(style);
  }

  function ensureHereMarker() {
    if (hereMarker) return hereMarker;
    var box = markerHost();
    if (!box) return null;
    markerStyles();
    var marker = document.createElement('button');
    marker.type = 'button';
    marker.className = 'map-here-marker';
    marker.title = '按住拖动改起点；方向键微调（Shift 大步）';
    marker.setAttribute('aria-label', '我的位置，拖动可改起点');
    // 点用 SVG 圆画：span 上的 border-radius / clip-path 在这颗小点上被打成了方圆角的小块
    // （DSF 1/2/4/8 都量过），SVG 圆在任何缩放上都是正圆。
    var ns = 'http://www.w3.org/2000/svg';
    var dot = document.createElementNS(ns, 'svg');
    dot.setAttribute('class', 'map-here-dot');
    dot.setAttribute('viewBox', '0 0 18 18');
    dot.setAttribute('aria-hidden', 'true');
    dot.setAttribute('focusable', 'false');
    var ring = document.createElementNS(ns, 'circle');
    ring.setAttribute('cx', '9');
    ring.setAttribute('cy', '9');
    ring.setAttribute('r', '7.2');
    var tip = document.createElement('span');
    tip.className = 'map-here-tip';
    var hint = document.createElement('span');
    hint.className = 'map-here-hint';
    hint.setAttribute('role', 'status');
    hint.setAttribute('aria-live', 'polite');
    dot.appendChild(ring);
    marker.appendChild(dot);
    marker.appendChild(tip);
    marker.appendChild(hint);
    marker.hidden = true;
    bindHereDrag(marker, hint);
    box.appendChild(marker);
    hereMarker = marker;
    return marker;
  }

  function positionHere(plan) {
    var marker = ensureHereMarker();
    if (!marker) return;
    if (!markerVisible(plan)) { marker.hidden = true; return; }
    var at = hereScreen(plan);
    if (!at || !Number.isFinite(at.x) || !Number.isFinite(at.y)) { marker.hidden = true; return; }
    marker.hidden = false;
    placeHereMarker(marker, at.x, at.y);
    var hint = marker.querySelector('.map-here-hint');
    var here = hereDraft || plan.here || centerHere();
    if (hint && here) hint.textContent = hereHintText(here.x, here.y);
  }

  function placeHereMarker(marker, px, py) {
    // 44px 的盒子、锚点是中心：往左上各推 22 才是视觉上的那个点。
    marker.style.transform = 'translate(' + (px - 22).toFixed(1) + 'px,' + (py - 22).toFixed(1) + 'px)';
  }

  // 当前档位下「一平面单位 = 多少屏幕像素」：拿两个挨着的点投影到屏幕量一下。
  // 键盘挪动要靠它把屏幕位移换回平面坐标。
  function pixelsPerPlanUnit() {
    if (mode.id === 'sketch' && mapView === '2d' && planeFrame) return planeFrame.scale;
    if (mode.id !== 'sketch') {
      var origin = hereDraft || (state.plan && state.plan.here) || centerHere();
      if (!mode.adapter || !origin) return 1;
      var left = mode.adapter.toScreen(origin.x, origin.y);
      var right = mode.adapter.toScreen(origin.x + 10, origin.y);
      return left && right ? Math.max(.01, Math.hypot(right.x - left.x, right.y - left.y) / 10) : 1;
    }
    var host = $('trip-map');
    if (!host) return 1;
    if (!host.dataset.map3d && sketchFrame) return sketchFrame.scale;
    if (!window.nhMap3d || !window.nhMap3d.at) return 1;
    var plan = state.plan;
    var base = hereDraft || (plan && plan.here) || centerHere() || (plan && plan.pois && plan.pois[0]);
    if (!base) return 1;
    var a = window.nhMap3d.at(host, base.x, base.y);
    var b = window.nhMap3d.at(host, base.x + 10, base.y + 10);
    if (!a || !b) return 1;
    var span = Math.hypot(b.x - a.x, b.y - a.y);
    return span > 0.01 ? span / Math.hypot(10, 10) : 1;
  }

  function hereHintText(x, y) {
    var pois = (state.plan && state.plan.pois) || [];
    var best = null;
    var bestDist = Infinity;
    pois.forEach(function (p) {
      if (!Number.isFinite(p.x) || !Number.isFinite(p.y)) return;
      var dist = Math.hypot(p.x - x, p.y - y) * ((mode.geo && mode.geo.mpp) || (window.NH_CAMPUS_OSM && window.NH_CAMPUS_OSM.metersPerPixel) || 0.9);
      if (dist < bestDist) { bestDist = dist; best = p; }
    });
    if (!best) return '我的位置';
    return '最近：' + best.name + ' · ' + Math.round(bestDist) + ' 米';
  }

  function bindHereDrag(marker, hint) {
    var dragging = false;
    var pointer = null;
    var draft = null;
    var before = null;
    marker.addEventListener('pointerdown', function (event) {
      if (dragging || (event.button !== undefined && event.button !== 0)) return;
      window.clearTimeout(hereSaveTimer);
      dragging = true;
      pointer = event.pointerId;
      before = hereDraft;
      draft = null;
      var start = hereDraft || (state.plan && state.plan.here) || centerHere();
      if (start) showHereLens(start);
      try { marker.setPointerCapture(event.pointerId); } catch (e) {}
      marker.classList.add('is-active');
      marker.focus();
      event.preventDefault();
      event.stopPropagation();
    });
    marker.addEventListener('pointermove', function (event) {
      if (!dragging || event.pointerId !== pointer) return;
      var rect = $('trip-map').getBoundingClientRect();
      var at = pickAt({ clientX: Math.max(rect.left, Math.min(rect.right, event.clientX)),
        clientY: Math.max(rect.top, Math.min(rect.bottom, event.clientY)) });
      if (!at || !Number.isFinite(at.x) || !Number.isFinite(at.y)) return;
      draft = { x: at.x, y: at.y };
      hereDraft = draft;
      var box = markerHost().getBoundingClientRect();
      var projected = hereScreen({ here: at });
      if (projected) placeHereMarker(marker, projected.x, projected.y);
      showHereLens(at);
      hint.textContent = hereHintText(at.x, at.y);
      event.stopPropagation();
    });
    function finish(event) {
      if (!dragging || (event && event.pointerId !== pointer)) return;
      dragging = false;
      pointer = null;
      marker.classList.remove('is-active');
      hideHereLens();
      var at = draft;
      draft = null;
      var cancelled = event && (event.type === 'pointercancel' || event.type === 'lostpointercapture');
      hereDraft = cancelled ? before : (at || before);
      if (at && !cancelled) dropHere(at.x, at.y);
      else if (state.plan) positionHere(state.plan);
      if (event && event.pointerId !== undefined) {
        try { marker.releasePointerCapture(event.pointerId); } catch (e) {}
      }
    }
    marker.addEventListener('pointerup', finish);
    marker.addEventListener('pointercancel', finish);
    marker.addEventListener('lostpointercapture', finish);
    // 键盘也能挪：方向键 5px、Shift 25px，停 400ms 再存，连按不会一顿一顿打接口。
    marker.addEventListener('keydown', function (event) {
      var step = event.shiftKey ? 25 : 5;
      var dx = 0;
      var dy = 0;
      if (event.key === 'ArrowLeft') dx = -step;
      else if (event.key === 'ArrowRight') dx = step;
      else if (event.key === 'ArrowUp') dy = -step;
      else if (event.key === 'ArrowDown') dy = step;
      else return;
      event.preventDefault();
      nudgeHere(dx, dy, hint);
    });
  }

  function nudgeHere(dx, dy, hint) {
    var base = hereDraft || (state.plan && state.plan.here) || centerHere();
    if (!base || !hereMarker) return;
    var box = markerHost().getBoundingClientRect();
    var from = hereScreen({ here: base });
    var fromX = from ? from.x : base.__px || 0;
    var fromY = from ? from.y : base.__py || 0;
    var next = { x: base.x + dx / pixelsPerPlanUnit(), y: base.y + dy / pixelsPerPlanUnit() };
    hereDraft = next;
    placeHereMarker(hereMarker, fromX + dx, fromY + dy);
    hint.textContent = hereHintText(next.x, next.y);
    window.clearTimeout(hereSaveTimer);
    hereSaveTimer = window.setTimeout(function () {
      var at = hereDraft;
      hereDraft = null;
      if (at) dropHere(at.x, at.y);
    }, 400);
  }

  function dropHere(x, y) {
    return api(PLAN, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'here', x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10 }),
      timeoutMs: 15000
    }).then(function (body) {
      hereDraft = null;
      if (body && body.plan) render(body.plan);
      else if (state.plan) positionHere(state.plan);
    }, function (error) {
      hereDraft = null;
      orderNote('起点没挪过去（' + (error && error.message ? error.message : '连不上服务') + '）：先留在原地。');
      if (state.plan) positionHere(state.plan);
    });
  }

  // 点图取点：自绘档问 3D 要平面坐标，在线档用各家的经纬度再换回来。
  function pickAt(event) {
    if (mode.id === 'sketch') {
      var host = $('trip-map');
      if (mapView === '2d' && planeFrame && host) {
        var rect = host.getBoundingClientRect();
        return { x: planeFrame.x + (event.clientX - rect.left) / planeFrame.scale,
          y: planeFrame.y + (event.clientY - rect.top) / planeFrame.scale };
      }
      if (!host) return null;
      var point = window.nhMap3d && window.nhMap3d.pick && window.nhMap3d.pick(host, event.clientX, event.clientY);
      if (point) return point;
      var box = host.getBoundingClientRect();
      return sketchFrame ? sketchFrame.pick(event.clientX - box.left, event.clientY - box.top) : null;
    }
    if (!mode.adapter) return null;
    var box = mapWrap().getBoundingClientRect();
    var adapter = mode.adapter;
    var at = adapter.toPlan(event.clientX - box.left, event.clientY - box.top);
    if (!at || !Number.isFinite(at.x) || !Number.isFinite(at.y)) return null;
    var point = adapter.fromPlan(at.x, at.y);
    at.crs = adapter.kind === 'osm' ? 'wgs84' : adapter.kind;
    at.lat = point.lat;
    at.lon = point.lon;
    return at;
  }

  function addPlace(at) {
    var name = window.prompt('这处地点叫什么？', '');
    if (name === null) return;
    name = String(name).trim();
    if (!name) { note('没写名字，没加'); return; }
    api(POI_SAVE, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'add', name: name, x: at.x, y: at.y, kind: 'other',
        lat: at.lat, lon: at.lon, crs: at.crs || 'campus' })
    }).then(function (body) {
      if (body && body.plan) render(body.plan);
      stopPicking();
      note('已加「' + name + '」，能当行程目的地了');
      window.setTimeout(function () { note(''); }, 4000);
    }, function (error) {
      note((error && error.message) || '没加上，再试一次');
    });
  }

  // 「＋ 地点」：点了进取点态，在地图上点一下就要名字，存进 campus_poi.json，
  // 下一次排程它就是个能当地的去处（服务端 match_place 一起认）。
  var picking = false;
  var downAt = null;
  var pickCallback = null;   // 这次进取点态、点下去要交给谁（「＋地点」要名字，外部调用方走自己的回调）

  function stopPicking() {
    picking = false;
    downAt = null;
    pickCallback = null;
    var box = mapWrap();
    if (!box) return;
    box.classList.remove('is-picking');
    var button = box.querySelector('.map-add');
    if (button) {
      button.classList.remove('is-on');
      button.setAttribute('aria-pressed', 'false');
    }
  }

  // 进取点态：点一下地图，把落点交给 callback（「＋地点」要名字，行程区直接拿坐标）。
  // 「＋地点」和 window.nhMap.beginPick 走这一条路，别再各写一套取点。
  function beginPick(callback) {
    var box = mapWrap();
    if (!box) return;
    pickCallback = typeof callback === 'function' ? callback : null;
    picking = true;
    var button = box.querySelector('.map-add');
    if (button) {
      button.classList.add('is-on');
      button.setAttribute('aria-pressed', 'true');
    }
    box.classList.add('is-picking');
    note('在地图上点一下要加的位置');
  }

  function bindPicking() {
    var box = mapWrap();
    if (!box || box.dataset.pickBound === '1') return;
    box.dataset.pickBound = '1';
    box.addEventListener('pointerdown', function (event) {
      if (picking) downAt = { x: event.clientX, y: event.clientY };
    }, true);
    box.addEventListener('pointerup', function (event) {
      if (!picking || !downAt) { downAt = null; return; }
      var moved = Math.abs(event.clientX - downAt.x) + Math.abs(event.clientY - downAt.y);
      downAt = null;
      // 拖动地图不算点位置，不然每拖一下都弹一次取名。
      if (moved > 8) return;
      if (event.target.closest && event.target.closest('.map-modes, .map-keys, .map3d-zoom, .map-add, .leaflet-control, .amap-controls')) return;
      var at = pickAt(event);
      if (!at || !Number.isFinite(at.x) || !Number.isFinite(at.y)) {
        note('这个位置取不到坐标，换一处点点');
        return;
      }
      if (pickCallback) pickCallback(at);
      else addPlace(at);
    }, true);
  }

  // 3D 档转视角/缩放时 map3d 每次重画完会叫一声 onPaint：跟着把针挪回去，
  // 不然相机一动针就和地面脱开了（针的位置是按当时相机投出来的）。
  // trip.js 是普通脚本、map3d.js 是 load 之后才 import 的 module：boot 跑的时候
  // window.nhMap3d 还不存在，所以这里返回 false，等 nh-map3d-ready 再挂一次。
  // 以前只在 boot 里挂一次，等于永远没挂上——点一次放大，针就留在原地不动。
  function bindPaint() {
    if (!window.nhMap3d) return false;
    window.nhMap3d.onPaint = function () {
      if (state.plan && mode.id === 'sketch') positionHere(state.plan);
    };
    return true;
  }

  function boot() {
    if (!document.getElementById('trip-stage')) return;
    modeBar();
    refreshModes();
    bindPicking();
    bindPaint();
    loadModeConf().then(function () {
      refreshModes();
      if (mode.id !== 'sketch') choose(mode.id);
    });
    // 首屏布局没定下来时量到的地图高度是假的，排完再画一次。
    load().then(function () {
      window.requestAnimationFrame(function () { if (state.plan) drawMap(state.plan); });
      window.setTimeout(function () { if (state.plan) drawMap(state.plan); }, 260);
    });

    var open = $('trip-routine-open');
    if (open) {
      open.addEventListener('click', function () {
        var box = $('trip-routine-box');
        var next = open.getAttribute('aria-expanded') !== 'true';
        open.setAttribute('aria-expanded', next ? 'true' : 'false');
        if (box) box.hidden = !next;
        if (next) loadRoutines();
      });
    }
    var form = $('trip-routine-form');
    if (form) {
      form.addEventListener('submit', function (event) {
        event.preventDefault();
        var input = $('trip-routine-input');
        var value = input ? input.value.trim() : '';
        if (!value) return;
        postRoutine({ action: 'add', title: value }).then(function () {
          if (input) input.value = '';
        }, function (error) {
          var box = $('trip-routine-chips');
          if (box) box.innerHTML = '<span class="trip-chip-empty">' + esc(error && error.message ? error.message : '没加上') + '</span>';
        });
      });
    }
    var chips = $('trip-routine-chips');
    // 站上的 ×：今天这一站不去了，交服务端记下来再重画。
    var stopList = $('trip-list');
    if (stopList) {
      stopList.addEventListener('click', function (event) {
        var button = event.target.closest ? event.target.closest('[data-stop-skip]') : null;
        if (!button) return;
        event.preventDefault();
        event.stopPropagation();
        button.disabled = true;
        var title = button.getAttribute('data-stop-skip') || '';
        if (title) skipStop(title);
      });
    }
    if (chips) {
      loadRoutines();
      chips.addEventListener('click', function (event) {
        var select = event.target.closest('[data-routine-select]');
        if (select && event.detail === 0) {
          var chip = select.closest('[data-routine-id]');
          sendRoutine(chip.getAttribute('data-routine-title') || chip.textContent);
          return;
        }
        var button = event.target.closest('[data-routine-remove]');
        if (!button) return;
        postRoutine({ action: 'remove', id: button.getAttribute('data-routine-remove') });
      });

      // 按住 chip 拖到行程里松手 = 插到那个位置；轻点一下 = 插到最后一趟末尾。
      var press = null;
      var ghost = null;
      var line = null;
      function moveGhost(x, y, text) {
        if (!ghost) {
          ghost = document.createElement('span');
          ghost.className = 'trip-chip is-drag-ghost';
          ghost.textContent = text;
          document.body.appendChild(ghost);
        }
        ghost.style.left = x + 'px';
        ghost.style.top = y + 'px';
      }
      // 虚线引导：按住胶囊时全场除了它自己和行程以外都淡下去（CSS 在 page.html，
      // 这里只负责 body 上的 class 和那一层纱）。纱只建一次，之后靠 class 显隐——
      // 每次重建 DOM 就没有进出过渡，松手还会闪一下。
      function ensureVeil() {
        var veil = document.querySelector('.trip-drag-veil');
        if (veil) return veil;
        veil = document.createElement('div');
        veil.className = 'trip-drag-veil';
        veil.setAttribute('aria-hidden', 'true');
        document.body.appendChild(veil);
        return veil;
      }
      function showLine(slot) {
        if (!line) {
          line = document.createElement('div');
          line.className = 'trip-drop-line';
          line.hidden = true;
          document.body.appendChild(line);
        }
        if (!slot || !slot.seg) { line.hidden = true; return; }
        var seg = slot.seg;
        line.hidden = false;
        // 横排的缝是竖线段（x1 === x2），换行处与竖排的缝是横线段。3px 粗，压在缝正中。
        if (seg.x1 === seg.x2) {
          line.style.left = (seg.x1 - 1.5) + 'px';
          line.style.top = seg.y1 + 'px';
          line.style.width = '3px';
          line.style.height = Math.max(4, seg.y2 - seg.y1) + 'px';
        } else {
          line.style.left = Math.min(seg.x1, seg.x2) + 'px';
          line.style.top = (seg.y1 - 1.5) + 'px';
          line.style.width = Math.max(4, Math.abs(seg.x2 - seg.x1)) + 'px';
          line.style.height = '3px';
        }
      }
      // 拖到一半按 Esc = 放弃：位置不动、不发顺序，纱和落点线都收回去。
      function onChipKey(event) {
        if (!press || event.key !== 'Escape') return;
        press = null;
        chips.classList.remove('is-dragging');
        if ($('trip-stage')) $('trip-stage').classList.remove('is-routine-drag');
        clearChipDrag();
      }
      function clearChipDrag() {
        if (ghost && ghost.parentNode) ghost.parentNode.removeChild(ghost);
        ghost = null;
        if (line) line.hidden = true;
        document.body.classList.remove('is-chip-drag');
        document.removeEventListener('pointermove', onChipMove, true);
        document.removeEventListener('pointerup', onChipUp, true);
        document.removeEventListener('pointercancel', onChipUp, true);
        document.removeEventListener('keydown', onChipKey, true);
      }
      function onChipMove(event) {
        if (!press || event.pointerId !== press.id) return;
        if (!press.dragging) {
          if (chipPressKind(event.clientX - press.x, event.clientY - press.y) !== 'drag') return;
          press.dragging = true;
          chips.classList.add('is-dragging');
          ensureVeil();
          document.body.classList.add('is-chip-drag');
          document.addEventListener('keydown', onChipKey, true);
          if ($('trip-stage')) $('trip-stage').classList.add('is-routine-drag');
        }
        event.preventDefault();
        moveGhost(event.clientX, event.clientY, press.title);
        press.slot = routineSlotAt(document, event.clientX, event.clientY, press.title);
        showLine(press.slot);
      }
      // 点一下常做事项 = 直接把这句话发给智能体：快捷按钮的意义就是「说一句」，
      // 不是先摊开输入框再让用户按发送（用户 11-22 定的，跟他原来那张聊天记录里的设计一致）。
      // 按住拖到行程里松手才改站序，两条路互不干扰。
      function sendRoutine(title) {
        var text = String(title || '').trim();
        if (!text || typeof window.submitAgent !== 'function') return false;
        window.submitAgent(text, '');
        return true;
      }
      function onChipUp(event) {
        if (!press || (event.pointerId !== undefined && event.pointerId !== press.id)) return;
        var done = press;
        press = null;
        chips.classList.remove('is-dragging');
        if ($('trip-stage')) $('trip-stage').classList.remove('is-routine-drag');
        clearChipDrag();
        if (event.type === 'pointercancel') return;
        if (!done.dragging && sendRoutine(done.title)) return;
        if (done.dragging && !done.slot) return;
        dropRoutine(done.title, done.dragging ? done.slot : null);
      }
      chips.addEventListener('pointerdown', function (event) {
        if (event.button) return;
        if (event.target.closest && event.target.closest('[data-routine-remove]')) return;
        var chip = event.target.closest ? event.target.closest('[data-routine-id]') : null;
        if (!chip) return;
        press = {
          id: event.pointerId,
          routineId: chip.getAttribute('data-routine-id'),
          x: event.clientX,
          y: event.clientY,
          title: chip.getAttribute('data-routine-title') || chip.textContent,
          dragging: false,
          slot: null
        };
        document.addEventListener('pointermove', onChipMove, true);
        document.addEventListener('pointerup', onChipUp, true);
        document.addEventListener('pointercancel', onChipUp, true);
      });
    }
    var scheduleOpen = $('trip-schedule-open');
    if (scheduleOpen) scheduleOpen.addEventListener('click', openSchedule);
    var scheduleSave = $('trip-schedule-save');
    if (scheduleSave) scheduleSave.addEventListener('click', saveSchedule);
    var scheduleShot = $('trip-schedule-shot');
    var scheduleFile = $('trip-schedule-file');
    if (scheduleShot && scheduleFile) {
      scheduleShot.addEventListener('click', function () { scheduleFile.click(); });
      scheduleFile.addEventListener('change', readScheduleShot);
    }

    // 尺寸一变就重画：切页签、收起对话、转屏、拉窗口都算。取景和颜色都是算出来的，不是 CSS 撑的，
    // 尺寸不对时画出来的东西也不会自己变对（以前只盯 resize + dock，中间那一刻量到 0 就废了）。
    var sizeHost = $('trip-map');
    var pending = 0;
    function redrawSoon() {
      if (pending) return;
      pending = window.requestAnimationFrame(function () {
        pending = 0;
        if (state.plan) drawMap(state.plan);
      });
    }
    if (sizeHost && window.ResizeObserver) new window.ResizeObserver(redrawSoon).observe(sizeHost);
    else window.addEventListener('resize', redrawSoon);

    // 拖动转视角，双击回正。转完存本地，下次进来还是这个角。
    // 3D 接管时（host.dataset.map3d）它自己管拖动，这里让开，别一边转一边整张重画。
    if (sizeHost) {
      var drag = null;
      sizeHost.addEventListener('pointerdown', function (event) {
        if (sizeHost.dataset.map3d === '1') return;
        if (event.button !== 0 || !state.plan) return;
        drag = { x: event.clientX, angle: view.angle };
        sizeHost.classList.add('is-dragging');
        if (sizeHost.setPointerCapture) sizeHost.setPointerCapture(event.pointerId);
      });
      sizeHost.addEventListener('pointermove', function (event) {
        if (!drag) return;
        view.angle = drag.angle + (event.clientX - drag.x) * 0.012;
        if (state.plan) drawMap(state.plan);
      });
      function endDrag() {
        if (!drag) return;
        drag = null;
        sizeHost.classList.remove('is-dragging');
        try { localStorage.setItem('nh_map_angle', String(view.angle)); } catch (e) {}
      }
      sizeHost.addEventListener('pointerup', endDrag);
      sizeHost.addEventListener('pointercancel', endDrag);
      sizeHost.addEventListener('dblclick', function () {
        if (sizeHost.dataset.map3d === '1') return;
        view.angle = 0;
        try { localStorage.setItem('nh_map_angle', '0'); } catch (e) {}
        if (state.plan) drawMap(state.plan);
      });
    }
    if (window.matchMedia) {
      var query = window.matchMedia('(prefers-color-scheme: dark)');
      if (query.addEventListener) {
        query.addEventListener('change', function () { if (state.plan) drawMap(state.plan); });
      }
    }
    var root = document.documentElement;
    if (window.MutationObserver) {
      new MutationObserver(function () { if (state.plan) drawMap(state.plan); })
        .observe(root, { attributes: true, attributeFilter: ['data-theme'] });
    }
    // 唤醒对话 / 收起对话时地图会跟着变高变矮，上面那个 ResizeObserver 已经管了，这里不再猜 60ms。
    // 待办改了行程就得重排：loadTasks 之后会派发这个事件（见 page.html）。
    document.addEventListener('nh:tasks-changed', function () { load(); });
    // 「展开全部」按钮是每次重画时生成的新节点，事件只能挂在不会换掉的容器上。
    var restEl = $('trip-rest');
    if (restEl) {
      restEl.addEventListener('click', function (event) {
        var button = event.target.closest && event.target.closest('.trip-rest-more');
        if (!button) return;
        var listEl = button.previousElementSibling;
        if (!listEl) return;
        var open = listEl.classList.toggle('is-open');
        button.textContent = open ? '收起' : button.dataset.label;
        button.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    }
    // type=module 是等解析完才执行的，可能比这页的普通脚本晚一步：3D 一到就补挂
    // onPaint（针跟着相机走）并补画一次。
    window.addEventListener('nh-map3d-ready', function () {
      bindPaint();
      if (state.plan) drawMap(state.plan);
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();

  window.nhTrip = { reload: load, render: render, renderRoute: renderRoute, loadRoutines: loadRoutines };

  // 给行程区（和别的板块）复用的地图入口：取点、重画、把某处地点摆到画面中间。
  // 「＋地点」和外部调用方走同一条 beginPick 路径，不再各写一套取点。
  window.nhMap = {
    // 进取点态，点一下地图把落点交给 callback({x,y,lat,lon,crs})。opts 预留。
    beginPick: function (callback) { beginPick(callback); },
    // 在任意 host 里挂一张只读的 2D 校园图（设置页那张卡用），点一下把 {x,y} 交给 onPick。
    mount: function (host, plan, opts) { return mountPlane(host, plan, opts); },
    endPick: function () { stopPicking(); },
    redraw: function () { if (state.plan) drawMap(state.plan); },
    // 第三方 register 之后重画底图那排按钮：modeBar 只在建栏时遍历一次注册表，
    // 晚于 boot 注册的档要显式刷一次才出现在界面上。
    refreshModes: function () { refreshModes(); },
    // 把某处地点挪到画面中心：在线档重设取景框，自绘档只平移取景中心（视角不动）。
    focus: function (placeId) {
      var plan = state.plan;
      if (!plan) return;
      var poi = null;
      (plan.pois || []).forEach(function (p) { if (p.id === placeId) poi = p; });
      if (!poi) return;
      if (mode.id !== 'sketch') {
        if (mode.adapter) framePlan(mode.adapter, [poi]);
        return;
      }
      var host = $('trip-map');
      if (mapView === '2d') {
        planeCenter = { x: poi.x, y: poi.y };
        drawMap(plan);
      } else if (window.nhMap3d && window.nhMap3d.focusAt && host) window.nhMap3d.focusAt(host, poi.x, poi.y);
    }
  };
})();





