/* global api, el, loadInbox, syncTasks */
(function () {
  'use strict';
  var selectionLimit = 200;
  var filters = [
    ['all', '全部'], ['ready', '可直接导入'], ['expired', '已过期'], ['review', '需核对'],
    ['duplicate', '疑似重复'], ['imported', '已有待办'], ['unavailable', '原消息已不可用']
  ];
  var preview = null;

  function makeButton(label, className, onClick) {
    var button = el('button', className, label);
    button.type = 'button';
    button.onclick = onClick;
    return button;
  }

  function itemFlags(item) {
    var flags = [];
    if (item.expired) flags.push('已过期');
    if (item.uncertain_date) flags.push('时间需核对');
    if (item.suspect) flags.push('疑似通知');
    if (item.review_required && !item.uncertain_date && !item.suspect) flags.push('需核对事项');
    if (item.duplicate && !item.already_imported) flags.push('疑似重复');
    if (item.already_imported) flags.push('已有待办');
    if (item.unavailable) flags.push('原消息已不可用');
    return flags;
  }

  function selectionLabel(item, state, refreshSelection) {
    var label = el('label', 'history-preview-choice');
    var checkbox = el('input');
    checkbox.type = 'checkbox';
    checkbox.checked = state.selected.has(item.msg_id);
    checkbox.disabled = Boolean(state.busy) || item.already_imported || item.unavailable;
    checkbox.setAttribute('aria-label', '选择 ' + item.summary);
    checkbox.onchange = function () {
      if (checkbox.checked && state.selected.size >= selectionLimit) {
        checkbox.checked = false;
        refreshSelection('每次最多导入 ' + selectionLimit + ' 条，请分批处理。');
        return;
      }
      if (checkbox.checked) state.selected.add(item.msg_id);
      else state.selected.delete(item.msg_id);
      refreshSelection();
    };
    label.append(checkbox, el('strong', 'history-preview-summary', item.summary));
    return label;
  }

  function itemRow(item, state, refreshSelection) {
    var entry = el('li', 'inbox-item history-preview-entry');
    var main = el('div', 'inbox-main');
    main.appendChild(selectionLabel(item, state, refreshSelection));
    var meta = el('p', 'inbox-meta');
    main.appendChild(meta);

    function updateMeta() {
      var change = state.edits.get(item.msg_id) || {};
      var changed = typeof change.deadline === 'string';
      var deadline = changed ? change.deadline : item.deadline;
      var when = deadline ? (changed ? '更正为 ' : '时间 ') + deadline.replace('T', ' ').slice(0, 16)
        : (changed ? '已清除截止时间' : '未提取到时间');
      var flags = itemFlags(item);
      if (changed && item.expired) flags[flags.indexOf('已过期')] = '原时间已过期';
      var badges = [item.group || '未知群', when].concat(flags);
      if (change.pending) badges.push('将导入为待确认');
      if (item.imported_status === 'candidate') badges.push('待确认');
      meta.textContent = badges.join(' · ');
    }
    updateMeta();

    if (item.source_excerpt || item.reason) {
      var details = el('details', 'inbox-content');
      details.appendChild(el('summary', '', '查看原文片段'));
      if (item.sent_at) details.appendChild(el('p', 'setting-note', '消息时间 ' + item.sent_at.replace('T', ' ')));
      if (item.source_excerpt) details.appendChild(el('p', 'history-preview-excerpt', item.source_excerpt));
      if (item.reason) details.appendChild(el('p', 'setting-note', item.reason));
      main.appendChild(details);
    }

    if (!item.already_imported && !item.unavailable) {
      var edit = state.edits.get(item.msg_id) || {};
      var editor = el('details', 'inbox-content history-preview-edit');
      editor.open = state.editing.has(item.msg_id);
      editor.ontoggle = function () {
        if (editor.open) state.editing.add(item.msg_id);
        else state.editing.delete(item.msg_id);
      };
      editor.appendChild(el('summary', '', '修改时间或导入状态'));
      var fields = el('div', 'history-actions');
      var dateLabel = el('label', 'history-preview-field', '截止时间（可留空）');
      var date = el('input', 'correct-date');
      date.type = 'datetime-local';
      date.disabled = Boolean(state.busy);
      date.value = (typeof edit.deadline === 'string' ? edit.deadline : item.deadline || '').slice(0, 16);
      date.oninput = function () {
        if (date.validity.badInput) return;
        var original = (item.deadline || '').slice(0, 16);
        if (date.value === original) delete edit.deadline;
        else edit.deadline = date.value;
        state.edits.set(item.msg_id, edit);
        updateMeta();
      };
      dateLabel.appendChild(date);
      var statusLabel = el('label', 'history-preview-field', '导入状态');
      var status = el('select', 'correct-select');
      status.disabled = Boolean(state.busy);
      [['confirmed', '确认为待办'], ['pending', '标为待确认']].forEach(function (choice) {
        var option = el('option', '', choice[1]);
        option.value = choice[0];
        status.appendChild(option);
      });
      status.value = edit.pending ? 'pending' : 'confirmed';
      status.onchange = function () {
        if (status.value === 'pending') edit.pending = true;
        else delete edit.pending;
        state.edits.set(item.msg_id, edit);
        updateMeta();
      };
      statusLabel.appendChild(status);
      fields.append(dateLabel, statusLabel);
      editor.appendChild(fields);
      main.appendChild(editor);
    }
    entry.appendChild(main);
    return entry;
  }

  function requestPage(state, filter, page, select) {
    var query = new URLSearchParams({preview_id: state.id, filter: filter, page: String(page)});
    if (select) query.set('select', '1');
    return api('/api/history/preview?' + query.toString()).then(function (result) {
      if (!result.ok) throw new Error(result.error || '历史预览读取失败');
      return result;
    });
  }

  function loadPage(state, filter, page) {
    state.busy = 'load';
    state.error = '';
    render(state);
    return requestPage(state, filter, page).then(function (result) {
      state.data = result;
      state.filter = filter;
      result.items.forEach(function (item) {
        if (item.already_imported || item.unavailable) {
          state.selected.delete(item.msg_id);
          state.edits.delete(item.msg_id);
        }
      });
    }).catch(function (error) {
      state.error = error.message;
      state.retry = {filter: filter, page: page};
    }).finally(function () {
      state.busy = '';
      render(state);
    });
  }

  function selectMatches(state) {
    state.busy = 'select';
    state.error = '';
    render(state);
    requestPage(state, state.filter, state.data.page, true).then(function (result) {
      var limitHit = result.selectable_total > result.msg_ids.length;
      result.msg_ids.forEach(function (key) {
        if (state.selected.has(key)) return;
        if (state.selected.size < selectionLimit) state.selected.add(key);
        else limitHit = true;
      });
      state.message = limitHit ? '每次最多勾选 ' + selectionLimit + ' 条，可先导入这批。' : '';
    }).catch(function (error) {
      state.message = error.message;
    }).finally(function () {
      state.busy = '';
      render(state);
    });
  }

  function render(state) {
    var root = document.getElementById('history-import-preview');
    if (!root || preview !== state) return;
    root.replaceChildren();
    root.hidden = false;
    root.appendChild(el('h3', 'section-title', '历史导入预览'));
    var note = el('p', 'setting-note history-preview-note');
    note.setAttribute('role', 'status');

    if (!state.data) {
      note.textContent = state.error || '正在读取预览…';
      root.appendChild(note);
      if (state.error) root.appendChild(makeButton('重试读取预览', 'btn', function () {
        loadPage(state, 'all', 1);
      }));
      return;
    }

    var data = state.data;
    var busy = Boolean(state.busy);
    if (!data.counts.all) {
      root.appendChild(el('p', 'setting-note', '这次回溯范围内没有可预览的通知。'));
      return;
    }
    var filterBar = el('div', 'history-actions history-preview-filters');
    filterBar.setAttribute('role', 'group');
    filterBar.setAttribute('aria-label', '筛选预览通知');
    filters.forEach(function (filter) {
      var key = filter[0];
      if (key === 'unavailable' && !data.counts[key] && state.filter !== key) return;
      var active = state.filter === key;
      var button = makeButton(filter[1] + ' ' + data.counts[key], active ? 'btn primary' : 'btn', function () {
        if (!active) loadPage(state, key, 1);
      });
      button.disabled = busy;
      button.setAttribute('aria-pressed', String(active));
      filterBar.appendChild(button);
    });

    var bar = el('div', 'history-actions');
    var submit = makeButton('导入所选', 'btn primary', function () { importSelected(state, root); });
    var bulkLabel = state.filter === 'all' ? '勾选全部可直接导入项' : '勾选筛选结果';
    var selectMatchesButton = makeButton(bulkLabel, 'btn', function () { selectMatches(state); });
    selectMatchesButton.disabled = busy || !data.selectable_total;
    var clear = makeButton('取消全部勾选', 'btn', function () {
      state.selected.clear();
      state.message = '';
      render(state);
    });
    bar.append(selectMatchesButton, clear, submit);
    root.append(filterBar, bar, note);

    function refreshSelection(warning) {
      submit.disabled = busy || !state.selected.size;
      clear.disabled = busy || !state.selected.size;
      submit.textContent = state.busy === 'import' ? '正在导入…' : '导入所选 ' + state.selected.size + ' 条';
      note.textContent = warning || state.error || state.message ||
        (state.busy === 'load' ? '正在读取预览…' : '勾选和修改会跨页保留，点击导入后才会建立待办。');
    }
    refreshSelection();
    if (state.error) root.appendChild(makeButton('重试读取预览', 'btn', function () {
      loadPage(state, state.retry.filter, state.retry.page);
    }));

    if (!data.items.length) {
      root.appendChild(el('p', 'setting-note', '当前筛选下没有通知。'));
      return;
    }
    var list = el('ul', 'inbox-list history-preview-list');
    data.items.forEach(function (item) { list.appendChild(itemRow(item, state, refreshSelection)); });
    root.appendChild(list);
    if (data.pages > 1) {
      var pager = el('div', 'history-actions history-preview-pagination');
      var previous = makeButton('上一页', 'btn', function () { loadPage(state, state.filter, data.page - 1); });
      var next = makeButton('下一页', 'btn', function () { loadPage(state, state.filter, data.page + 1); });
      previous.disabled = busy || data.page === 1;
      next.disabled = busy || data.page === data.pages;
      pager.append(previous, el('span', 'setting-note', '第 ' + data.page + ' / ' + data.pages + ' 页'), next);
      root.appendChild(pager);
    }
  }

  function importSelected(state, root) {
    if (state.busy || !state.selected.size) return;
    var invalidDate = Array.from(root.querySelectorAll('input[type="datetime-local"]:invalid')).find(function (input) {
      return input.closest('.history-preview-entry').querySelector('input[type="checkbox"]').checked;
    });
    if (invalidDate) {
      invalidDate.closest('details').open = true;
      invalidDate.reportValidity();
      return;
    }
    var edits = Object.create(null);
    state.selected.forEach(function (key) {
      var edit = state.edits.get(key);
      if (edit && Object.keys(edit).length) edits[key] = edit;
    });
    state.busy = 'import';
    state.error = '';
    state.message = '正在导入所选通知…';
    render(state);
    api('/api/history/preview/import', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({preview_id: state.id, msg_ids: Array.from(state.selected), edits: edits})
    }).then(function (result) {
      if (!result.ok) throw new Error(result.error || '导入失败');
      var added = result.imported.length;
      var existing = result.existing.length;
      var unavailable = result.unavailable.length;
      state.selected.forEach(function (key) {
        state.edits.delete(key);
        state.editing.delete(key);
      });
      state.selected.clear();
      state.message = '已导入 ' + added + ' 条'
        + (existing ? '，跳过已有待办 ' + existing + ' 条' : '')
        + (unavailable ? '，原消息已不可用 ' + unavailable + ' 条' : '') + '。';
      state.data.items.forEach(function (item) {
        if (result.imported.includes(item.msg_id) || result.existing.includes(item.msg_id)) item.already_imported = true;
        if (result.unavailable.includes(item.msg_id)) item.unavailable = true;
      });
      loadInbox(false);
      syncTasks().catch(function () {
        state.message += ' 待办页刷新失败，重新打开待办页即可查看。';
        render(state);
      });
      return loadPage(state, state.filter, state.data.page);
    }).catch(function (error) {
      state.message = error.message;
    }).finally(function () {
      state.busy = '';
      render(state);
    });
  }

  window.showHistoryImportPreview = function (result) {
    var root = document.getElementById('history-import-preview');
    if (!root) return;
    if (!result || !result.preview_id) {
      preview = null;
      root.hidden = true;
      return;
    }
    if (preview && preview.id === result.preview_id) return;
    preview = {
      id: result.preview_id, filter: 'all', data: null, selected: new Set(),
      edits: new Map(), editing: new Set(), busy: '', message: '', error: ''
    };
    loadPage(preview, 'all', 1);
  };
})();
