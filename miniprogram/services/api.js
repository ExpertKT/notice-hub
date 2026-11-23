const CONFIG_KEY = 'noticehub.connection';

function parseConfig(baseUrl, token) {
  const address = String(baseUrl || '').trim().replace(/\/+$/, '');
  const secret = String(token || '').trim();
  if (!/^https?:\/\/(?:\[[a-f\d:]+\]|[a-z\d.-]+)(?::\d{1,5})?$/i.test(address)) {
    throw new Error('服务地址请填 http:// 或 https:// 开头的完整地址，可带端口，不要加路径、查询参数或账号密码。');
  }
  const port = address.match(/:(\d+)$/);
  if (port && (Number(port[1]) < 1 || Number(port[1]) > 65535)) throw new Error('端口请填 1 到 65535。');
  if (!secret || /\s/.test(secret)) throw new Error('请填写访问令牌，令牌中不要带空格或换行。');
  return { baseUrl: address, token: secret };
}

function loadConfig() {
  try { return wx.getStorageSync(CONFIG_KEY) || {}; }
  catch (_) { return {}; }
}

function saveConfig(baseUrl, token) {
  const config = parseConfig(baseUrl, token);
  wx.setStorageSync(CONFIG_KEY, config);
  return config;
}

function hasConfig() {
  const config = loadConfig();
  try { parseConfig(config.baseUrl, config.token); return true; }
  catch (_) { return false; }
}

// 手机模式网页的地址：令牌只能走查询参数，服务端换成 Cookie 后会把它从地址栏抹掉。
function shellUrl(config) {
  const address = String((config && config.baseUrl) || '').replace(/\/+$/, '');
  return address + '/?token=' + encodeURIComponent(config.token) + '&nowiz=1';
}

module.exports = { parseConfig, loadConfig, saveConfig, hasConfig, shellUrl };
