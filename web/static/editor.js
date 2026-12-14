/* 编辑器：输入 → 防抖预览 + 自检。渲染完全交给服务端（scripts/report_html.py）。 */
(function () {
  var form = document.getElementById('report-form');
  var ta = document.getElementById('markdown');
  var frame = document.getElementById('preview');
  var metaList = document.getElementById('meta-list');
  var metaEmpty = document.getElementById('meta-empty');
  var lintPanel = document.getElementById('lint-panel');
  var timer = null;
  var seq = 0;
  var lastHtml = '';

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(preview, 650);
  }

  function preview() {
    var token = ++seq;
    var payload = {
      markdown: ta.value,
      verdict_override: (form.querySelector('[name=verdict_override]') || {}).value || ''
    };
    fetch(window.PREVIEW_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(function (res) { return res.json(); }).then(function (data) {
      if (token !== seq) return;
      if (data.html && data.html !== lastHtml) {
        lastHtml = data.html;
        frame.srcdoc = data.html;
      }
      renderMeta(data.info || {});
      renderLint(data.lint || {});
    }).catch(function (err) {
      if (token !== seq) return;
      lintPanel.innerHTML = '<p class="pane-hint">预览失败：' + esc(err.message) + '</p>';
    });
  }

  function renderMeta(info) {
    var rows = [
      ['公司', info.name || '—'],
      ['代码', info.code || '—'],
      ['结论档位', info.verdict || '未识别'],
      ['章节 / 表格', (info.sections || 0) + ' 节 / ' + (info.tables || 0) + ' 表']
    ];
    if (!info.name) {
      metaEmpty.hidden = false;
      metaList.hidden = true;
      return;
    }
    metaEmpty.hidden = true;
    metaList.hidden = false;
    metaList.innerHTML = rows.map(function (r) {
      return '<dt>' + esc(r[0]) + '</dt><dd>' + esc(r[1]) + '</dd>';
    }).join('');
  }

  function renderLint(lint) {
    var errors = lint.errors || 0;
    var warnings = lint.warnings || 0;
    var problems = lint.problems || [];
    var cls = errors ? 'err' : (warnings ? 'warn' : 'ok');
    var text = errors ? (errors + ' error / ' + warnings + ' warn')
      : (warnings ? ('无 error · ' + warnings + ' warn') : '无 error · 无 warn');
    var html = '<span class="lint-count ' + cls + '">' + esc(text) + '</span>';
    if (lint.db === false) {
      html += '<p class="pane-hint">资料库未连接：只跑了文本规则，引用可追溯/条件一致性未查。'
        + (lint.db_error ? '（' + esc(lint.db_error) + '）' : '') + '</p>';
    }
    if (problems.length) {
      html += '<ul>' + problems.map(function (p) {
        return '<li class="' + esc(p.level || 'warn') + '"><b>' + esc(p.code)
          + '</b>' + esc(p.msg) + '</li>';
      }).join('') + '</ul>';
    } else {
      html += '<p class="pane-hint">没有发现规则问题。规则只查「偷懒」，不替你判断。</p>';
    }
    lintPanel.innerHTML = html;
  }

  ta.addEventListener('input', schedule);
  var sel = form.querySelector('[name=verdict_override]');
  if (sel) sel.addEventListener('change', schedule);

  document.addEventListener('keydown', function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
      e.preventDefault();
      form.submit();
    }
  });

  if (ta.value.trim()) {
    preview();
  } else {
    metaEmpty.hidden = false;
    metaList.hidden = true;
    lintPanel.innerHTML = '<p class="pane-hint">输入正文后自动自检。</p>';
  }
})();
