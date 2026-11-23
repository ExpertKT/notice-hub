(async function () {
  function check(value, message) { if (!value) throw new Error(message); }
  async function wait(test) { var end = Date.now() + 10000; while (!test()) { if (Date.now() > end) throw new Error('等待待办对话超时'); await new Promise(function (r) { setTimeout(r, 30); }); } }
  function frames(count) { return new Promise(function (resolve) { var left = count; (function step() { if (left <= 0) { resolve(); return; } left -= 1; requestAnimationFrame(step); })(); }); }
  // 等两个坐标连续两帧都不动再读：详情撑开、输入栏贴底重排都有过渡帧，
  // 读到半途的坐标就会把位置断言随机打红（gate-17ab4a3 轮 1 就是这么红的）。
  async function stable(read, tries) {
    var previous = null;
    for (var i = 0; i < (tries || 30); i += 1) {
      await frames(2);
      var now = read();
      if (previous && Math.abs(now.detail.bottom - previous.detail.bottom) <= 0.5 && Math.abs(now.detail.top - previous.detail.top) <= 0.5 && Math.abs(now.form.top - previous.form.top) <= 0.5) return now;
      previous = now;
    }
    return previous;
  }
  // 收起之后也还有一两帧重排（概览上的数字是异步刷回来的），读到半途就会把「跳位」断言随机打红：
  // 先等动画全停（页面上还有 running 的 animation 就继续等），再要求坐标连续三次读数不动，才用同一套 1 像素容差比。
  // 三次而不是两次：机器忙的时候两帧之间可能夹着一帧没跑动的过渡（gate-73b67f2 轮 2 的横 0/-1 就是这么来的）。
  async function quiet() {
    var end = Date.now() + 3000;
    while (Date.now() < end) {
      var running = document.getAnimations ? document.getAnimations().filter(function (item) { return item.playState === 'running'; }) : [];
      if (!running.length) return;
      await frames(2);
    }
  }
  async function settled(read, tries) {
    var previous = read(), same = 0;
    for (var i = 0; i < (tries || 30); i += 1) {
      await frames(2);
      var now = read();
      if (Math.abs(now.top - previous.top) <= 0.5 && Math.abs(now.left - previous.left) <= 0.5) {
        same += 1;
        if (same >= 2) return now;
      } else { same = 0; }
      previous = now;
    }
    return previous;
  }
  // 坐标不在这里编：/api/agent/plan 给的 pois 就是产品自己那份地点表。
  var answer = await (await fetch('/api/agent/plan')).json();
  var pois = (answer && answer.plan && answer.plan.pois) || [];
  check(pois.length > 0, '/api/agent/plan 没给地点');
  var spot = pois.find(function (p) { return p.id === 'tuwen'; }) || pois[0];
  var raw = '明天下午到' + spot.name + '交班会材料，带上学生证和打印好的申请表。';
  var task = {id: 991, summary: '交班会材料 ' + spot.name, source_text: raw, details: ['带上学生证', '申请表需要打印两份'], category: 'action', source: 'manual', urgent_override: true};
  if (!document.body.classList.contains('has-trip')) window.nhTrip.render({pois: pois, trips: [{stops: [{place_id: spot.id, place: spot.name, title: task.summary}], walk_minutes: 0}], counts: {stops: 1}});
  renderTimeline({today: [task], later: [Object.assign({}, task, {id: 992, summary: '另一件待办'})]});
  await new Promise(function (r) { setTimeout(r, 350); });
  var board = document.getElementById('timeline-board');
  var card = board.querySelector('#task-991');
  check(card && card.getBoundingClientRect().height > 0, '有行程时待办列表被隐藏');
  var fold = card.querySelector('.task-detail');
  var toggle = card.querySelector('.detail-toggle');
  var pin = card.querySelector('.pin-toggle');
  check(toggle && toggle.textContent === '详情', '没有详情按钮');
  check(pin && pin.nextElementSibling === toggle, '详情没有排在置顶后面');
  check(toggle.classList.contains('btn') && toggle.classList.contains('plain') && toggle.classList.contains('sm'), '详情按钮样式不统一');
  // 基线要落在动画之后：看板换列表是 FLIP 过渡（名义 360ms），忙的机器上更长，
  // 上面那个固定 350ms 只能保证「开始画了」，不能保证画完。
  // 量到中间帧就会把「收起后跳位」随机打红（gate-298e175-r2 的横 -4/-15 就是这么来的）。
  async function pinned(read, tries) {
    var previous = null, same = 0;
    for (var i = 0; i < (tries || 60); i += 1) {
      await frames(2);
      var now = read();
      if (previous && Math.abs(now.top - previous.top) <= 0.5 && Math.abs(now.left - previous.left) <= 0.5 && Math.abs(now.width - previous.width) <= 0.5 && now.scroll === previous.scroll) {
        same += 1;
        if (same >= 2) return now;
      } else { same = 0; }
      previous = now;
    }
    throw new Error('待办列表一直没停稳，量不到基线');
  }
  // 卡片在列表里的相对位置：概览上的数字是异步刷新的，页面整体会挪几像素，
  // 那不属于「收起后跳位」，所以基线取相对看板，不取相对整页。
  // 卡片与看板同一帧取，别隔一帧取（隔一帧又是一次中间态）。
  var startRel = await (async function () { await quiet(); return pinned(function () {
    var cardBox = card.getBoundingClientRect(), boardBox = board.getBoundingClientRect();
    return {top: cardBox.top - boardBox.top, left: cardBox.left - boardBox.left, width: cardBox.width, scroll: board.scrollLeft, absTop: cardBox.top + window.scrollY};
  }); })();
  var scroll = startRel.scroll, startAbsTop = startRel.absTop;
  toggle.click();
  await frames(2);
  check(fold.open, '详情没有展开');
  var body = fold.querySelector('.task-detail-body');
  Array.from(card.querySelectorAll('details.raw')).forEach(function (item) { item.open = true; });
  body.scrollIntoView({block: 'nearest'});
  var sitting = await stable(function () {
    return {detail: body.getBoundingClientRect(), form: document.getElementById('agent-form').getBoundingClientRect()};
  });
  var bounds = sitting.detail;
  check(bounds.height <= 181 && body.scrollHeight > body.clientHeight, '长详情没有独立滚动');
  var form = sitting.form;
  check(bounds.bottom <= form.top + 1, '详情遮住输入栏');
  // 滚进视口会挪页面：收起后的比对用滚动无关的绝对纵坐标（startAbsTop），
  // 别拿展开后的卡片位置当基线——那是两个不同的布局状态。
  var summary = document.querySelector('section.summary'), summaryStyle = getComputedStyle(summary), summaryBox = summary.getBoundingClientRect();
  var summaryInfo = {display: summaryStyle.display, maxHeight: summaryStyle.maxHeight, height: summaryBox.height, clientHeight: summary.clientHeight, scrollHeight: summary.scrollHeight, overflowY: summaryStyle.overflowY};
  if (innerWidth <= 720) {
    // 手机概览现在是一个内联小卡（#overview → #ov-detail → eyebrow + h1#headline），
    // 「三格数字 + 明细抽屉」那套（.ov-strip / #ov-more / #ov-close / body[data-ov-open]）已经删掉，
    // 40vh 限高那条契约一并作废。新契约就一条：概览只占一小条、地图照样看得见，且不再有抽屉。
    check(summaryStyle.display !== 'none' && summaryBox.height > 0, '手机待办概览被隐藏');
    // 阈值 135 不是随手收的：实测这条内联概览是 99px，卡在 160 就只防「整块没被收回」
    // （哪怕它涨回 155px、吃掉一半屏也照样绿）。135 留 36px 余量，40% 级的回退会红。
    check(summaryBox.height <= 135, '手机概览没收回一小条，还占着 ' + Math.round(summaryBox.height) + 'px');
    var ovDetail = document.getElementById('ov-detail');
    check(ovDetail && ovDetail.getClientRects().length > 0, '手机概览的正文没有直接摊开');
    var ovHead = document.getElementById('headline'), ovEyes = document.getElementById('overview-title');
    check(ovHead && ovHead.getBoundingClientRect().height > 0, '概览标题没显示出来');
    check(ovEyes && ovEyes.getBoundingClientRect().height > 0, '概览的那行小标没显示出来');
    check(!document.getElementById('ov-more') && !document.getElementById('ov-close')
      && !document.querySelector('.ov-strip') && !document.body.hasAttribute('data-ov-open'),
      '明细抽屉已经删掉，不该再出现入口/面板');
    // 没有路线的那天整块不占位（page.html 的 body:not(.has-route) .trip-stage:has(#trip-list .trip-empty)），
    // 这时地图本来就不该在——这条要的正是「别留一块空」，量的是它真收成 0。有路线才锁「地图还能看」。
    if (document.body.classList.contains('has-route')) {
      var mapBox = document.getElementById('trip-map').getBoundingClientRect();
      // 实测 386px。200 只防「地图没了」，被压到 250 也算过；300 才是「地图还能看」。
      check(mapBox.height >= 300, '手机概览把地图压成一条缝：' + Math.round(mapBox.height) + 'px');
    } else {
      var stageBox = document.querySelector('.trip-stage').getBoundingClientRect();
      check(stageBox.height === 0, '没排路线时那块空地图还占着 ' + Math.round(stageBox.height) + 'px');
    }
    check(card.getBoundingClientRect().height > 0, '手机概览把待办列表顶没了');
    var askButton = card.querySelector('.task-ask'), askBox = askButton.getBoundingClientRect(), askHit = document.elementFromPoint(askBox.left + askBox.width / 2, askBox.top + askBox.height / 2);
    check(askBox.top >= 0 && askBox.bottom <= innerHeight && (askHit === askButton || askButton.contains(askHit)), '问智能体入口被遮住');
    var formHit = document.elementFromPoint(form.left + form.width / 2, form.top + form.height / 2);
    check(document.getElementById('agent-form').contains(formHit), '展开待办区遮住输入栏');
  }
  // 触控目标：按钮/输入这类控件任何宽度都要够大；role=button 与 a[href] 只在手机宽度查——
  // 卡片上那行原文摘录是 span[role=button]，桌面上它本来就只有一行高（15px，鼠标点得准），
  // 手机宽度下页面已经把它抬到 44（page.html 手机段 .task .quote{min-height:44px}）。
  var touch = matchMedia('(max-width:760px)').matches;
  var controls = Array.from(card.querySelectorAll('button,summary,input,select' + (touch ? ',a[href],[role=button]' : ''))).filter(function (item) { return item.getBoundingClientRect().height > 0; });
  var small = controls.filter(function (item) { var b = item.getBoundingClientRect(); return b.width < 39.9 || b.height < 39.9; }).map(function (item) { var b = item.getBoundingClientRect(); return item.className + ':' + b.width + 'x' + b.height; });
  check(!small.length, '触控目标不足40px：' + small.join(','));
  toggle.click();
  await frames(2);
  check(!fold.open, '待办详情没有收起');
  await quiet();
  var afterRel = await settled(function () {
    var cardBox = card.getBoundingClientRect(), boardBox = board.getBoundingClientRect();
    return {top: cardBox.top - boardBox.top, left: cardBox.left - boardBox.left};
  });
  var after = card.getBoundingClientRect();
  check(Math.abs(afterRel.top - startRel.top) <= 1 && Math.abs(afterRel.left - startRel.left) <= 1 && board.scrollLeft === scroll, '收起后列表位置跳动：看板内纵 ' + Math.round(afterRel.top) + '/' + Math.round(startRel.top) + '，横 ' + Math.round(afterRel.left) + '/' + Math.round(startRel.left) + '，横向滚动 ' + board.scrollLeft + '/' + scroll + '，整页纵 ' + Math.round(after.top + window.scrollY) + '/' + Math.round(startAbsTop));
  if (window.TASK_SHOT === 'detail') { fold.open = true; return {pass: true, scene: 'detail', hasTrip: document.body.classList.contains('has-trip'), summary: summaryInfo, controls: controls.length, stable: true, width: innerWidth}; }
  fold.open = true;
  card.querySelector('.task-ask').click();
  await wait(function () { return document.querySelector('.agent-line-bot:not(.agent-wait)') && document.getElementById('agent-form').style.position !== 'absolute'; });
  check(document.body.dataset.tab === 'tasks', '没有进入对话页');
  check(Array.from(document.querySelectorAll('.agent-line-user')).some(function (item) { return item.textContent.includes(raw); }), '对话没有待办原话');
  check(document.querySelector('.agent-subject').textContent.includes(task.summary), '回复没有引用待办');
  check(document.documentElement.scrollWidth <= innerWidth + 1, '页面横向溢出');
  return {pass: true, scene: 'chat', original: raw, subject: task.summary, controls: controls.length, stable: true, width: innerWidth};
})()
