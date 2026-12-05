(function () {
  'use strict';

  var panel = null;
  var MAX_FILE_BYTES = 128 * 1024;

  function callApi(csv, preview) {
    return api('/api/timetable', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({csv: csv, preview: preview})
    });
  }

  function formatSlot(slot) {
    return slot.date + ' ' + slot.start + (slot.end ? '–' + slot.end : '');
  }

  function taskReference(conflict) {
    var text = conflict.summary || '待办';
    var element = el('button', 'link-btn', text);
    element.type = 'button';
    element.addEventListener('click', function () {
      if (typeof openTaskReference === 'function') openTaskReference(conflict.task_id);
    });
    return element;
  }

  function downloadTemplate() {
    var csv = '\ufeff日期,开始,结束,课程\r\n2026-12-07,08:00,09:35,线性代数\r\n';
    var link = el('a');
    var url = URL.createObjectURL(new Blob([csv], {type: 'text/csv;charset=utf-8'}));
    link.href = url;
    link.download = '群务台课表模板.csv';
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  async function readCsv(file) {
    if (file.size > MAX_FILE_BYTES) throw new Error('CSV 超过 128 KB，请只保留需要检查的课程。');
    var bytes = await file.arrayBuffer();
    try {
      return new TextDecoder('utf-8', {fatal: true}).decode(bytes);
    } catch (error) {
      try {
        return new TextDecoder('gb18030', {fatal: true}).decode(bytes);
      } catch (encodingError) {
        throw new Error('无法读取文件编码，请另存为 UTF-8 CSV 后重试。');
      }
    }
  }

  function showOverview(state, data) {
    var lessons = data.lessons || [];
    var conflicts = data.conflicts || [];
    state.lessonCount = lessons.length;
    var text = lessons.length
      ? '已保存 ' + lessons.length + ' 节课。' + (conflicts.length ? '发现 ' + conflicts.length + ' 项可能的冲突。' : '当前没有发现冲突。')
      : '导入课表后，可检查考试、补课和活动是否占用上课时段。';
    if (state.summary.textContent !== text) state.summary.textContent = text;
    var signature = JSON.stringify(conflicts);
    if (state.conflictSignature === signature) return;
    state.conflictSignature = signature;
    state.conflictList.replaceChildren();
    state.conflictList.hidden = !conflicts.length;
    conflicts.forEach(function (conflict) {
      var item = el('li');
      var details = el('div', 'setting-note', formatSlot(conflict) + '，与以下课程重叠：');
      var lessonsAtTime = el('ul');
      conflict.lessons.forEach(function (lesson) {
        lessonsAtTime.appendChild(el('li', '', lesson.start + '–' + lesson.end + ' ' + lesson.name));
      });
      item.append(taskReference(conflict), details, lessonsAtTime);
      state.conflictList.appendChild(item);
    });
  }

  function refreshIfQueued(state) {
    if (!state.refreshQueued || state.writing || state.reading) return;
    state.refreshQueued = false;
    return window.refreshTimetable();
  }

  window.refreshTimetable = function (afterWrite) {
    var state = panel;
    if (!state || document.hidden || state.root.closest('[hidden]') ||
        (document.body.dataset.tab && document.body.dataset.tab !== 'tasks')) return;
    if (state.reading || state.writing) {
      if (afterWrite) state.refreshQueued = true;
      return state.reading;
    }
    var request = ++state.request;
    state.reading = api('/api/timetable', {cache: 'no-store'}).then(function (data) {
      if (request === state.request && !state.refreshQueued) showOverview(state, data);
    }, function (error) {
      if (request === state.request && !state.refreshQueued) state.summary.textContent = '读取课表失败。' + error.message;
    }).finally(function () {
      state.reading = null;
      return refreshIfQueued(state);
    });
    return state.reading;
  };

  window.initTimetable = function (root) {
    if (!root || root.dataset.timetableReady) return;
    root.dataset.timetableReady = '1';
    var heading = el('h3', '', '课表冲突');
    var summary = el('p', 'setting-note', '正在读取课表…');
    summary.setAttribute('role', 'status');
    var actions = el('div', 'history-actions');
    var template = el('button', 'btn', '下载 CSV 模板');
    template.type = 'button';
    template.addEventListener('click', downloadTemplate);
    var input = el('input');
    input.type = 'file';
    input.accept = '.csv,text/csv';
    input.setAttribute('aria-label', '选择课表 CSV 文件');
    actions.append(template, input);

    var preview = el('div');
    preview.hidden = true;
    var previewLabel = el('p', 'setting-note');
    var previewRows = el('ul');
    var previewActions = el('div', 'history-actions');
    var save = el('button', 'btn primary');
    save.type = 'button';
    var cancel = el('button', 'btn', '取消');
    cancel.type = 'button';
    previewActions.append(save, cancel);
    preview.append(previewLabel, previewRows, previewActions);

    var feedback = el('p', 'setting-note');
    feedback.setAttribute('role', 'status');
    var conflictList = el('ul');
    conflictList.hidden = true;
    root.append(heading, summary, actions, feedback, preview, conflictList);

    var state = {root: root, summary: summary, conflictList: conflictList, lessonCount: 0, request: 0, writing: false};
    panel = state;
    var selectedCsv = null;

    function clearPreview() {
      selectedCsv = null;
      preview.hidden = true;
      previewRows.replaceChildren();
    }

    input.addEventListener('change', async function () {
      clearPreview();
      var file = input.files[0];
      if (!file) return;
      input.disabled = true;
      feedback.textContent = '正在读取 CSV…';
      try {
        var csv = await readCsv(file);
        var data = await callApi(csv, true);
        var lessons = data.lessons || [];
        selectedCsv = csv;
        previewLabel.textContent = '将导入 ' + lessons.length + ' 节课。' + (state.lessonCount ? '保存后将替换当前课表。' : '');
        lessons.slice(0, 10).forEach(function (lesson) {
          previewRows.appendChild(el('li', '', formatSlot(lesson) + ' ' + lesson.name));
        });
        if (lessons.length > 10) previewRows.appendChild(el('li', '', '另有 ' + (lessons.length - 10) + ' 节课'));
        save.textContent = state.lessonCount ? '确认替换课表' : '保存课表';
        feedback.textContent = '';
        preview.hidden = false;
      } catch (error) {
        feedback.textContent = '无法预览课表。' + error.message;
      } finally {
        input.value = '';
        input.disabled = false;
      }
    });

    cancel.addEventListener('click', function () {
      clearPreview();
      feedback.textContent = '已取消导入。';
      input.focus();
    });

    save.addEventListener('click', async function () {
      if (selectedCsv === null || state.writing) return;
      state.writing = true;
      state.request += 1;
      save.disabled = true;
      cancel.disabled = true;
      input.disabled = true;
      feedback.textContent = '正在保存课表…';
      try {
        var data = await callApi(selectedCsv, false);
        showOverview(state, data);
        clearPreview();
        feedback.textContent = '课表已保存。';
        input.disabled = false;
        input.focus();
      } catch (error) {
        feedback.textContent = '保存失败。' + error.message;
      } finally {
        state.writing = false;
        save.disabled = false;
        cancel.disabled = false;
        input.disabled = false;
        refreshIfQueued(state);
      }
    });

    document.addEventListener('visibilitychange', function () { window.refreshTimetable(); });
    window.refreshTimetable();
  };
})();
