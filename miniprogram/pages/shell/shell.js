const api = require('../../services/api');

Page({
  data: { src: '' },

  onLoad() {
    const config = api.loadConfig();
    try {
      const checked = api.parseConfig(config.baseUrl, config.token);
      this.setData({ src: api.shellUrl(checked) });
    } catch (_) {
      // 没配好就别把空白 web-view 摆给用户看，退回连接页。
      wx.redirectTo({ url: '/pages/connect/connect' });
    }
  },
});
