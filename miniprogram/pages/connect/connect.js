const api = require('../../services/api');

Page({
  data: { baseUrl: '', token: '', error: '', busy: false },

  onLoad() {
    const saved = api.loadConfig();
    this.setData({ baseUrl: saved.baseUrl || '', token: saved.token || '' });
  },

  onAddress(e) { this.setData({ baseUrl: e.detail.value }); },
  onToken(e) { this.setData({ token: e.detail.value }); },

  connect() {
    if (this.data.busy) return;
    let config;
    try {
      config = api.saveConfig(this.data.baseUrl, this.data.token);
    } catch (error) {
      this.setData({ error: error.message });
      return;
    }
    this.setData({ error: '', busy: true });
    wx.navigateTo({
      url: '/pages/shell/shell',
      complete: () => { this.setData({ busy: false }); },
    });
    this.setData({ baseUrl: config.baseUrl });
  },

  // 已经连过的话，下次打开可以直接进网页，不用再填一遍。
  reenter() {
    if (!api.hasConfig()) { this.setData({ error: '还没有保存过连接，先填地址和令牌。' }); return; }
    wx.navigateTo({ url: '/pages/shell/shell' });
  },
});
