(function () {
  'use strict';

  var endpoint = '/api/tasks/changes';
  var previousItems = '';
  var requestSequence = 0;

  function snapshot(label, value) {
    var section = el('div', 'task-change-version');
    section.appendChild(el('strong', '', label));
    section.appendChild(el('div', '', value.summary));
    var timing = value.deadline ? value.deadline.replace('T', ' ') : '未填写截止时间';
    section.appendChild(el('p', 'setting-note', value.status === 'dismissed' ? '取消这条待办' : timing));
    if (value.status !== 'dismissed' && value.details.length) {
      var list = el('ul');
      value.details.forEach(function (detail) { list.appendChild(el('li', '', detail)); });
      section.appendChild(list);
    }
    return section;
  }

  function resolve(item, decision, actions) {
    var buttons = Array.from(actions.querySelectorAll('button'));
    buttons.forEach(function (button) { button.disabled = true; });
    api(endpoint, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id: item.id, decision: decision})
    }).then(function (result) {
      if (!result || !result.ok) throw new Error((result && result.error) || '请重试。');
      if (decision === 'reject') {
        renderActionFeedback('已保留原待办。', 'success');
        return loadTaskChanges();
      }
      renderActionFeedback(item.action === 'dismiss' ? '已取消待办，日历将在下次同步时更新。'
        : '已更新原待办，日历将在下次同步时更新。', 'success');
      return syncTasks().catch(function () {
        renderActionFeedback('变更已保存，请刷新待办。', 'warning', syncTasks);
        return loadTaskChanges();
      });
    }).catch(function (error) {
      renderActionFeedback('未能处理通知变更。' + error.message, 'error');
      return loadTaskChanges();
    }).finally(function () {
      buttons.forEach(function (button) { button.disabled = false; });
    });
  }

  function changeCard(item) {
    var card = el('article', 'task-change-card');
    var title = item.action === 'dismiss' ? '取消待办' : '更新待办';
    var state = {approved: '已确认', rejected: '已保留原待办', stale: '已失效'}[item.status] || '';
    card.appendChild(el('h3', '', title + (state ? ' · ' + state : '')));
    var comparison = el('div', 'task-change-compare');
    comparison.appendChild(snapshot('原待办', item.before));
    comparison.appendChild(snapshot('建议变更', item.after));
    card.appendChild(comparison);

    var source = el('details', 'task-change-source');
    source.appendChild(el('summary', '', '查看通知原文'));
    if (item.old_source_text) {
      source.appendChild(el('strong', '', '原通知'));
      source.appendChild(el('p', '', item.old_source_text));
    }
    source.appendChild(el('strong', '', item.source_group ? '新通知 · ' + item.source_group : '新通知'));
    source.appendChild(el('p', '', item.source_text || '没有保存通知原文。'));
    card.appendChild(source);

    if (item.status === 'pending') {
      var actions = el('div', 'task-change-actions');
      var approve = el('button', 'btn primary', item.action === 'dismiss' ? '确认取消' : '确认变更');
      var reject = el('button', 'btn', '保留原待办');
      approve.type = reject.type = 'button';
      approve.onclick = function () { resolve(item, 'approve', actions); };
      reject.onclick = function () { resolve(item, 'reject', actions); };
      actions.appendChild(approve);
      actions.appendChild(reject);
      card.appendChild(actions);
    }
    return card;
  }

  function render(root, items) {
    var fingerprint = JSON.stringify(items);
    if (fingerprint === previousItems) return;
    previousItems = fingerprint;
    var keepHistoryOpen = Boolean(root.querySelector('.task-change-history[open]'));
    root.hidden = items.length === 0;
    if (root.hidden) {
      root.replaceChildren();
      return;
    }
    var pending = items.filter(function (item) { return item.status === 'pending'; });
    var history = items.filter(function (item) { return item.status !== 'pending'; });
    var title = el('h2', 'section-title', '通知变更' + (pending.length ? ' · ' + pending.length + ' 项待确认' : ''));
    root.replaceChildren(title);
    pending.forEach(function (item) { root.appendChild(changeCard(item)); });
    if (history.length) {
      var archive = el('details', 'task-change-history');
      archive.open = keepHistoryOpen;
      archive.appendChild(el('summary', '', '处理记录 · ' + history.length + ' 项'));
      history.forEach(function (item) { archive.appendChild(changeCard(item)); });
      root.appendChild(archive);
    }
  }

  function loadTaskChanges() {
    var root = document.getElementById('task-changes');
    if (!root) return Promise.resolve();
    var sequence = ++requestSequence;
    return api(endpoint).then(function (result) {
      if (sequence === requestSequence) render(root, Array.isArray(result.items) ? result.items : []);
    }).catch(function (error) {
      if (sequence === requestSequence && !root.hidden) {
        renderActionFeedback('通知变更暂时加载失败。' + error.message, 'error', loadTaskChanges);
      }
    });
  }

  window.loadTaskChanges = loadTaskChanges;
})();
