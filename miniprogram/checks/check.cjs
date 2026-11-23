// 行为探针：内存里的 wx 替身，不访问群务台、不发请求。
// 只覆盖 web-view 壳真正会走的那条路：配置校验、存取、壳地址拼装、页面文件齐不齐。
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const root = path.join(__dirname, '..');
const store = new Map();
global.wx = {
  getStorageSync: (key) => (store.has(key) ? store.get(key) : ''),
  setStorageSync: (key, value) => { store.set(key, value); },
};

const api = require(path.join(root, 'services', 'api.js'));
const cases = [];
function test(name, fn) {
  try { fn(); cases.push(['ok', name]); }
  catch (error) { cases.push(['FAIL', name + ' → ' + error.message]); }
}

test('地址与令牌合法时返回规整后的配置', () => {
  const config = api.parseConfig('  http://192.168.1.20:8902/ ', ' demo ');
  assert.deepStrictEqual(config, { baseUrl: 'http://192.168.1.20:8902', token: 'demo' });
});

test('地址带路径、查询参数、账号密码都拒绝', () => {
  for (const bad of ['http://127.0.0.1:8902/?token=demo', '127.0.0.1:8902', 'http://a/b', 'http://u:p@a:1']) {
    assert.throws(() => api.parseConfig(bad, 'demo'), /服务地址/, '应拒绝：' + bad);
  }
});

test('端口越界拒绝', () => {
  assert.throws(() => api.parseConfig('http://127.0.0.1:70000', 'demo'), /端口/);
});

test('令牌为空或带空格拒绝', () => {
  assert.throws(() => api.parseConfig('http://127.0.0.1:8902', ''), /令牌/);
  assert.throws(() => api.parseConfig('http://127.0.0.1:8902', 'a b'), /令牌/);
});

test('保存后能读回来，键是 noticehub.connection', () => {
  api.saveConfig('http://192.168.1.20:8902', 'demo');
  assert.ok(store.has('noticehub.connection'));
  assert.deepStrictEqual(api.loadConfig(), { baseUrl: 'http://192.168.1.20:8902', token: 'demo' });
  assert.strictEqual(api.hasConfig(), true);
});

test('没有配置时 hasConfig 为假', () => {
  store.clear();
  assert.strictEqual(api.hasConfig(), false);
});

test('壳地址带上令牌和 nowiz，且令牌做 URL 编码', () => {
  assert.strictEqual(
    api.shellUrl({ baseUrl: 'http://192.168.1.20:8902', token: 'demo' }),
    'http://192.168.1.20:8902/?token=demo&nowiz=1',
  );
  assert.strictEqual(
    api.shellUrl({ baseUrl: 'http://192.168.1.20:8902/', token: 'a&b=c' }),
    'http://192.168.1.20:8902/?token=a%26b%3Dc&nowiz=1',
  );
});

test('app.json 里每页的四件套都在，且不引用已删除的页面', () => {
  const app = JSON.parse(fs.readFileSync(path.join(root, 'app.json'), 'utf8'));
  assert.ok(!app.tabBar, 'web-view 壳不应该还有底部 tab');
  for (const page of app.pages) {
    for (const ext of ['.js', '.json', '.wxml']) {
      const file = path.join(root, page + ext);
      assert.ok(fs.existsSync(file), '缺文件：' + page + ext);
    }
  }
  assert.deepStrictEqual(app.pages, ['pages/connect/connect', 'pages/shell/shell']);
});

test('壳页只有一个 web-view，没有写死的地址', () => {
  const wxml = fs.readFileSync(path.join(root, 'pages', 'shell', 'shell.wxml'), 'utf8');
  assert.ok(/<web-view src="\{\{src\}\}">/.test(wxml), 'web-view 的 src 必须绑定 {{src}}');
  assert.ok(!/https?:\/\//.test(wxml), '壳页里不许出现写死的地址');
});

test('原生四页确实删掉了', () => {
  for (const gone of ['tasks', 'chat', 'map', 'settings']) {
    assert.ok(!fs.existsSync(path.join(root, 'pages', gone)), '还留着旧页：' + gone);
  }
});

let failed = 0;
for (const [status, name] of cases) {
  if (status !== 'ok') failed += 1;
  console.log((status === 'ok' ? '  ok  ' : '  FAIL') + '  ' + name);
}
console.log('\n' + (cases.length - failed) + ' 通过，' + failed + ' 失败，共 ' + cases.length + ' 条');
process.exit(failed ? 1 : 0);
