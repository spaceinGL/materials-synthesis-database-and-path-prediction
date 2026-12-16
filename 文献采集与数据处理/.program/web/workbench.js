const stages = {collect: '文献采集', extract: '字段提取', clean: '数据清洗'};
const names = {
  openalex: 'OpenAlex', 'semantic-scholar': 'Semantic Scholar', crossref: 'Crossref',
  'web-of-science': 'Web of Science', scopus: 'Scopus', sciencedirect: 'ScienceDirect',
  ok: '成功', error: '失败', skipped: '已跳过', candidate: '候选', excluded: '已排除', included: '已纳入',
  done: '已完成', running: '运行中', interrupted: '已中断', processing: '处理中',
  downloaded: '已下载', existing: '已登记', search_only: '仅检索',
  limit_reached: '已达下载上限', download_failed: '下载失败', lookup_failed: '查找失败',
  no_open_pdf: '未找到开放正文', api_key_required: '需要 API 密钥',
};
const ui = {stage: 'collect', run: '', job: {}, upload: false};

let pageSession;
function openPageSession() {
  if (pageSession) return;
  pageSession = new EventSource('/api/page-session');
  pageSession.addEventListener('workspace', event => {
    if (state.session && state.session !== event.data && !ui.changing) workspaceChanged();
  });
}
openPageSession();
window.addEventListener('pageshow', openPageSession);
window.addEventListener('pagehide', () => {
  pageSession?.close();
  pageSession = null;
});

const textOf = value => value == null ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value);
const labelOf = value => names[value] || value || '';
const matches = (query, ...values) => values.map(textOf).join(' ').toLowerCase().includes(query);
const queryOf = id => $(id).value.trim().toLowerCase();
const post = (path, data) => api(path, {}, {
  method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data),
});
const stageLink = (stage, params = {}) => '#' + stage +
  (Object.keys(params).length ? '?' + new URLSearchParams(params) : '');
const actionButton = (label, action) => {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = label;
  button.dataset.write = '';
  button.onclick = () => act(action);
  return button;
};
function append(parent, tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  parent.append(node);
  return node;
}
function inlineLink(parent, label, href) {
  const link = append(parent, 'a', label);
  link.href = href;
  return link;
}
function tableRows(body, rows, render) {
  const content = document.createDocumentFragment();
  for (const entry of rows) render(append(content, 'tr'), entry);
  body.replaceChildren(content);
}
function emptyTable(table, output, count, message) {
  $(table).hidden = count === 0;
  $(output).hidden = count > 0;
  $(output).textContent = message;
}
function writeAvailability() {
  const busy = !state.session || ui.stale || ui.changing || ui.upload || ui.job.status === 'running';
  for (const control of document.querySelectorAll('[data-write]')) control.disabled = busy;
  const usable = state.files.filter(file => file.status !== 'excluded');
  $('extract-all').disabled = busy || !usable.length;
  $('extract-selected').disabled = busy || !usable.some(file => file.id === $('files').value);
}
function reloadWorkspace() {
  // 不把旧工作区的文献标识、页码或筛选条件带入新工作区。
  const reset = ui.changing && ui.workspaceAction === 'reset';
  history.replaceState(reset ? {reset: state.workspace} : null, '', stageLink(reset ? 'collect' : ui.stage));
  location.reload();
}
function workspaceChanged() {
  ui.stale = true;
  clearTimeout(ui.timer);
  $('workspace-dialog').close();
  $('workspace-stale').hidden = false;
  writeAvailability();
}
function showWorkspaceDialog(action, destination, preview) {
  const reset = action === 'reset';
  const titles = {new: '新建工作区', use: '切换工作区', rename: '重命名工作区', reset: '还原当前工作区'};
  const labels = {new: '新建并切换', use: '切换', rename: '确认重命名', reset: '确认清空并还原'};
  const notes = {
    new: '新工作区将从空文献库开始。随时可以切回「' + state.workspace + '」。',
    use: '从「' + state.workspace + '」切换到「' + destination + '」？各工作区的数据独立保存。',
    rename: '为「' + state.workspace + '」设置新名称。文献、复核记录和清洗结果将全部保留。',
    reset: '将永久清空「' + state.workspace + '」的全部处理数据和采集历史。此操作无法撤销，请先备份。',
  };
  ui.workspaceAction = action;
  ui.destination = destination;
  ui.revision = preview?.revision;
  $('workspace-dialog').classList.toggle('reset', reset);
  $('reset-details').hidden = !reset;
  $('workspace-hint').hidden = reset;
  $('workspace-label').textContent = reset ? '请输入工作区名称「' + state.workspace + '」以确认' : '工作区名称';
  $('workspace-submit').disabled = reset;
  if (reset) {
    const labels = {documents: '文献题录', pdfs: 'PDF 文件', runs: '采集轮次',
                    extracted: '已提取文件', annotations: '人工复核记录', cleaned: '清洗结果'};
    $('reset-counts').replaceChildren();
    for (const [key, label] of Object.entries(labels)) {
      const cell = append($('reset-counts'), 'div');
      append(cell, 'strong', preview.counts[key].toLocaleString('zh-CN'));
      append(cell, 'span', label);
    }
  }
  $('workspace-title').textContent = titles[action];
  $('workspace-submit').textContent = labels[action];
  $('workspace-note').textContent = notes[action];
  $('workspace-error').textContent = '';
  const input = $('workspace-name');
  $('workspace-input').hidden = input.disabled = action === 'use';
  input.placeholder = reset ? '完整输入名称，区分大小写' : '例如 镍基超导';
  input.value = action === 'rename' ? state.workspace : '';
  $('workspace-dialog').showModal();
  if (input.disabled) $('workspace-submit').focus();
  else { input.focus(); input.select(); }
}
$('workspace').onchange = event => {
  const destination = event.target.value;
  event.target.value = state.workspace;
  if (destination !== state.workspace) showWorkspaceDialog('use', destination);
};
$('workspace-new').onclick = () => showWorkspaceDialog('new');
$('workspace-rename').onclick = () => showWorkspaceDialog('rename');
$('workspace-reset').onclick = () => act(async () => {
  const preview = await api('/api/workspace/reset-preview');
  if (!$('workspace-dialog').open && !$('workspace-reset').disabled) showWorkspaceDialog('reset', null, preview);
});
$('workspace-name').oninput = event => {
  if (ui.workspaceAction === 'reset') {
    $('workspace-submit').disabled = ui.changing || event.target.value.normalize('NFC') !== state.workspace;
  }
};
$('workspace-reload').onclick = reloadWorkspace;
$('workspace-cancel').onclick = () => $('workspace-dialog').close();
$('workspace-dialog').oncancel = event => { if (ui.changing) event.preventDefault(); };
$('workspace-form').onsubmit = async event => {
  event.preventDefault();
  if (ui.changing || ui.stale) return;
  const action = ui.workspaceAction;
  const input = $('workspace-name');
  const value = input.value.normalize('NFC');
  if (action === 'reset' && value !== state.workspace) return;
  const name = action === 'use' ? ui.destination : action === 'reset' ? value : value.trim();
  ui.changing = true;
  input.readOnly = true;
  $('workspace-submit').disabled = $('workspace-cancel').disabled = true;
  writeAvailability();
  try {
    await post('/api/workspace', {action, name, revision: ui.revision});
    reloadWorkspace();
  } catch (error) {
    ui.changing = false;
    input.readOnly = false;
    $('workspace-submit').disabled = $('workspace-cancel').disabled = false;
    $('workspace-error').textContent = error.message;
    writeAvailability();
  }
};
async function refreshOverview() {
  const {workspace, workspaces, session, counts, collection} = await api('/api/overview');
  state.workspace = workspace;
  state.session = session;
  options($('workspace'), workspaces.map(name => [name, name]), workspace);
  $('workspace').title = '切换工作区 · ' + workspace;
  document.title = workspace + ' · 文献采集与数据处理';
  for (const table of ['results', 'issues']) $('export-' + table).href = url('/api/export', {table});
  $('overview').textContent = `${counts.documents} 篇文献 · ${counts.files} 份 PDF · ${counts.extracted} 份已提取 · ${counts.cleaned} 项清洗结果`;
  if (!ui.defaults) setupCollection(collection);
}
function setupCollection(defaults) {
  ui.defaults = defaults;
  const search = $('collect-form').elements;
  for (const key of ['since', 'until', 'max_candidates', 'max_pdfs']) search[key].value = defaults[key];
  checkboxes($('sources'), 'source', defaults.sources.map(provider => [provider, labelOf(provider)]), true);
  checkboxes($('publication-types'), 'publication_type', defaults.types);
  ui.typeLabels = Object.fromEntries(defaults.types);
  for (const {label, variable} of Object.values(defaults.api_keys)) {
    const control = append(append($('api-keys'), 'label', label), 'input');
    control.type = 'password';
    control.name = variable;
    control.autocomplete = 'off';
  }
  search.max_candidates.oninput = () => {
    search.max_pdfs.max = search.max_candidates.value;
    if (search.max_candidates.validity.valid && Number(search.max_pdfs.value) > Number(search.max_candidates.value)) {
      search.max_pdfs.value = search.max_candidates.value;
    }
  };
  search.max_candidates.oninput();
}
function checkboxes(container, name, choices, checked = false) {
  for (const [value, title] of choices) {
    const label = append(container, 'label');
    const checkbox = append(label, 'input');
    checkbox.type = 'checkbox';
    checkbox.name = name;
    checkbox.value = value;
    checkbox.checked = checked;
    label.append(' ' + title);
  }
}
function takeKeys() {
  const keys = {};
  for (const control of $('api-keys').querySelectorAll('input')) {
    if (control.value.trim()) keys[control.name] = control.value.trim();
    control.value = '';
  }
  return keys;
}
function attachDocument(doc) {
  $('upload-doc').value = doc.doi || doc.id;
  $('upload-doc').closest('details').open = true;
  $('upload').focus();
}
function renderDocuments() {
  const library = ui.library;
  if (!library) return;
  const query = queryOf('collection-filter');
  const rows = library.documents.filter(doc => matches(query, doc.title, doc.doi, doc.id));
  emptyTable('collection-table', 'collection-empty', rows.length, library.documents.length
    ? '当前筛选条件下没有文献。' : '本列表暂无文献。可先检索或导入。');
  tableRows($('documents'), rows, (row, doc) => {
    const title = append(row, 'td');
    append(title, 'div', doc.title || doc.doi || doc.id, 'cell-title');
    append(title, 'small', [doc.doi, doc.year, doc.sources].filter(Boolean).join(' · '), 'quiet');
    if (doc.publication_types) {
      append(title, 'small', doc.publication_types.split(',').map(key => ui.typeLabels[key]).join(' / '), 'quiet');
    }
    const fulltext = append(row, 'td');
    const missing = ['downloaded', 'existing'].includes(doc.fulltext_status);
    const text = doc.pdfs.main ? `${doc.pdfs.main} 份正文` : missing ? '本地正文缺失' : labelOf(doc.fulltext_status) || '暂无正文';
    append(fulltext, 'div', text);
    if (doc.pdfs.supplement) append(fulltext, 'small', `${doc.pdfs.supplement} 份补充材料`, 'quiet');
    const attempts = doc.fulltext_detail.attempts || [];
    if (attempts.length) {
      const details = append(fulltext, 'details');
      append(details, 'summary', `${attempts.length} 次尝试`, 'quiet');
      for (const attempt of attempts) append(details, 'p',
        [attempt.provider, attempt.reason, attempt.error].filter(Boolean).join(' · '), 'quiet');
    }
    const actions = append(append(row, 'td'), 'div', null, 'table-actions');
    if (!doc.pdfs.main && doc.status !== 'excluded') {
      actions.append(actionButton('获取正文', () => runJob('fetch', {doc: doc.id, run: library.run, api_keys: takeKeys()})));
    }
    if (doc.pdfs.main || doc.pdfs.supplement) inlineLink(actions, '去提取', stageLink('extract', {doc: doc.id}));
    const add = append(actions, 'button', '关联 PDF');
    add.type = 'button';
    add.onclick = () => attachDocument(doc);
    const decision = append(actions, 'select');
    decision.setAttribute('aria-label', `${doc.title || doc.id}的纳入状态`);
    decision.dataset.write = '';
    options(decision, ['candidate', 'included', 'excluded'].map(key => [key, names[key]]), doc.status);
    decision.onchange = () => {
      const status = decision.value;
      decision.value = doc.status;
      act(() => runJob('select', {doc: doc.id, status}));
    };
  });
  writeAvailability();
}
async function refreshCollection() {
  const library = await api('/api/collection', {run: ui.run});
  ui.library = library;
  ui.run = library.run ? String(library.run) : '';
  options($('run-select'), [['', '全部已登记文献'], ...library.runs.map(run =>
    [String(run.id), `第 ${run.id} 轮 · ${labelOf(run.status)} · ${run.candidates} 条`])], ui.run);
  const run = library.runs.find(row => row.id === library.run);
  $('resume-run').hidden = !run || run.status === 'done' || run.command !== 'collect';
  $('run-details').hidden = !run;
  $('replay-form').hidden = !run?.candidates;
  $('replay-form').elements.limit.max = run?.candidates || 0;
  const results = $('search-results');
  results.replaceChildren();
  for (const search of library.searches) {
    const detail = search.detail;
    const text = detail.message || detail.error || (detail.returned != null ? `返回 ${detail.returned} 条` : '');
    const matched = detail.matched == null ? '' : `类型匹配 ${detail.matched} 条`;
    const unsupported = detail.unsupported_types?.map(key => ui.typeLabels[key]).join('、');
    append(results, 'p', [labelOf(search.provider), labelOf(search.status), text, matched,
      unsupported ? `未检索 ${unsupported}` : ''].filter(Boolean).join(' · '));
  }
  if (library.searches.some(search => search.status !== 'ok' || search.detail.unsupported_types?.length)) {
    $('run-details').open = true;
  }
  const counts = library.summary ? Object.entries(library.summary.fulltext_status).map(([key, n]) => `${labelOf(key)} ${n}`) : [];
  const local = library.documents.filter(doc => doc.pdfs.main > 0).length;
  $('collection-summary').textContent = [`${library.documents.length} 篇文献，${local} 篇已有正文`, ...counts].join(' · ');
  renderDocuments();
}
function renderCleaning() {
  if (!ui.cleaning) return;
  const {results, issues, field_labels, files, exports} = ui.cleaning;
  for (const key in exports) $('export-' + key).hidden = !exports[key];

  const query = queryOf('result-filter'), review = $('result-status').value;
  const observations = results.filter(row =>
    (!review || (review === 'issue' ? row.issues.length : row.review_status === review)) &&
    matches(query, row.doi, row.doc_id, row.sample_id, row.operation, row.field, field_labels[row.field], row.issues));
  emptyTable('results-table', 'results-empty', observations.length, results.length
    ? '当前筛选条件下没有观测。' : '暂无清洗观测。导入并提取 PDF 后，可在这里运行清洗。');
  tableRows($('clean-results'), observations, (tr, row) => {
    const ref = append(tr, 'td');
    if (files.includes(row.file_id)) inlineLink(ref, `PDF 第 ${row.page} 页`, stageLink('extract', {file: row.file_id, page: row.page}));
    append(ref, 'small', row.doi || row.doc_id, 'quiet');
    const sample = append(tr, 'td', row.sample_id);
    append(sample, 'small', [row.operation, row.experiment_id].filter(Boolean).join(' · '), 'quiet');
    append(tr, 'td', field_labels[row.field] || row.field);
    append(tr, 'td', [textOf(row.raw_value), row.unit_raw].filter(Boolean).join(' '));
    append(tr, 'td', row.value_standard == null ? '待复核' : [textOf(row.value_standard), row.unit_standard].filter(Boolean).join(' '));
    const status = append(tr, 'td', row.review_status === 'confirmed' ? '人工确认' : '待确认');
    if (row.issues.length) append(status, 'small', row.issues.join(' · '), 'error');
  });

  const issueQuery = queryOf('issue-filter'), stage = $('issue-stage').value;
  const problems = issues.filter(row => (!stage || row.stage === stage) &&
    matches(issueQuery, row.code, row.subject, row.quote, row.detail));
  emptyTable('issues-table', 'clean-issues-empty', problems.length, issues.length
    ? '当前筛选条件下没有问题。' : '当前没有待复核问题。');
  tableRows($('clean-issues'), problems, (tr, problem) => {
    append(tr, 'td', stages[problem.stage] || problem.stage);
    append(tr, 'td', problem.code);
    const evidence = append(tr, 'td', problem.quote || problem.detail.error || labelOf(problem.detail.status) || '');
    if (problem.subject) append(evidence, 'small', problem.subject, 'quiet');
    const action = append(tr, 'td');
    if (files.includes(problem.file_id)) {
      const params = {file: problem.file_id};
      if (problem.page) params.page = problem.page;
      inlineLink(action, problem.page ? `PDF 第 ${problem.page} 页` : '查看 PDF', stageLink('extract', params));
    } else if (problem.stage === 'collect') inlineLink(action, '回到文献库', stageLink('collect', {doc: problem.subject}));
  });
}
async function refreshActive(parameters = new URLSearchParams()) {
  if (ui.stage === 'collect') {
    if (parameters.has('doc')) {
      ui.run = '';
      $('collection-filter').value = parameters.get('doc');
    }
    await refreshCollection();
    if (parameters.has('import')) $('upload').focus();
  } else if (ui.stage === 'extract') {
    const library = await api('/api/library');
    const file = parameters.get('file') || library.files.find(row => row.doc_id === parameters.get('doc'))?.id || state.file;
    if (parameters.has('file') || parameters.has('doc')) $('filter').value = '';
    await loadLibrary(file, library);
    const page = Number(parameters.get('page'));
    if (page > 0 && state.file && $('page').querySelector(`option[value="${page}"]`)) await showPage(page);
  } else {
    ui.cleaning = await api('/api/cleaning');
    renderCleaning();
  }
  writeAvailability();
}
async function route() {
  const [stage, query] = (location.hash.slice(1) || 'collect').split('?');
  ui.stage = Object.hasOwn(stages, stage) ? stage : 'collect';
  status('');
  for (const link of document.querySelectorAll('[data-stage]')) {
    const active = link.dataset.stage === ui.stage;
    $('pane-' + link.dataset.stage).hidden = !active;
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  await refreshActive(new URLSearchParams(query));
}
function setJob(job) {
  clearTimeout(ui.timer);
  ui.job = job;
  $('job-status').textContent = job.message || '';
  $('job-status').classList.toggle('error', job.status === 'error');
  $('job-status').dataset.running = job.status === 'running';
  $('job-status').hidden = Boolean($('status').textContent) && job.status !== 'running';
  writeAvailability();
  if (job.status === 'running') ui.timer = setTimeout(() => act(pollJob), 900);
}
async function pollJob() {
  const previous = ui.job;
  let job;
  try {
    job = await api('/api/job');
  } catch (error) {
    if (!ui.stale && previous.status === 'running') ui.timer = setTimeout(() => act(pollJob), 1800);
    throw error;
  }
  setJob(job);
  if (previous.status !== 'running' || job.status === 'running') return;
  if (['search', 'replay'].includes(previous.kind)) {
    ui.run = job.result?.run || 'latest';
    $('collection-filter').value = '';
  } else if (['doi', 'link'].includes(previous.kind)) {
    ui.run = '';
    $('collection-filter').value = job.result?.doc || '';
  }
  await refreshOverview();
  if (ui.stage === 'extract' && previous.kind !== 'extract') return;
  await refreshActive();
}
async function runJob(kind, data = {}) {
  setJob(await post('/api/job', {kind, ...data}));
  status('');
}
$('collect-form').onsubmit = event => {
  event.preventDefault();
  const formData = new FormData(event.currentTarget);
  act(() => runJob('search', {
    queries: formData.get('queries').split('\n').map(value => value.trim()).filter(Boolean),
    sources: formData.getAll('source'), since: formData.get('since'), until: formData.get('until'),
    max_candidates: Number(formData.get('max_candidates')),
    max_pdfs: event.submitter?.value === 'preview' ? 0 : Number(formData.get('max_pdfs')),
    publication_types: formData.getAll('publication_type'), api_keys: takeKeys(),
  }));
};
$('collection-filter').oninput = renderDocuments;
$('run-select').onchange = () => act(async () => {
  ui.run = $('run-select').value;
  $('collection-filter').value = '';
  $('run-details').open = false;
  await refreshCollection();
});
$('resume-run').onclick = () => act(() => runJob('resume', {run: ui.library.run, api_keys: takeKeys()}));
$('replay-form').onsubmit = event => {
  event.preventDefault();
  const limit = event.currentTarget.elements.limit.value;
  act(() => runJob('replay', {run: ui.library.run, max_pdfs: limit === '' ? null : Number(limit), api_keys: takeKeys()}));
};
$('doi-form').onsubmit = event => {
  event.preventDefault();
  const doi = event.currentTarget.elements.doi.value.trim();
  act(() => runJob('doi', {doi}));
};
$('link-form').onsubmit = event => {
  event.preventDefault();
  const {url, doc, role} = Object.fromEntries(new FormData(event.currentTarget));
  act(() => runJob('link', {url: url.trim(), doc: doc.trim(), role, api_keys: takeKeys()}));
};
$('import-form').onsubmit = event => {
  event.preventDefault();
  act(async () => {
    const input = $('upload');
    const uploads = Array.from(input.files);
    const doc = $('upload-doc').value.trim(), role = $('upload-role').value, source = $('upload-source').value;
    const failed = [];
    let pdfs = 0, records = 0;
    ui.upload = true;
    writeAvailability();
    try {
      for (const [index, file] of uploads.entries()) {
        status(`正在导入 ${index + 1}/${uploads.length} · ${file.name}`);
        try {
          const result = await api('/api/import', {name: file.name, doc, role, source, process: 0}, {method: 'POST', body: file});
          if (result.file_id) pdfs += 1;
          records += result.documents || 0;
        } catch (error) {
          failed.push(file.name + '：' + error.message);
        }
      }
      input.value = '';
      ui.run = '';
      $('collection-filter').value = '';
      await refreshOverview();
      await refreshActive();
      status([`已导入 ${pdfs} 份 PDF，登记 ${records} 条题录`, ...failed].join('；'), Boolean(failed.length));
    } finally {
      ui.upload = false;
      writeAvailability();
    }
  });
};
function extract(file) {
  return runJob('extract', {file, force: $('extract-force').checked, ocr: $('extract-ocr').checked});
}
$('extract-selected').onclick = () => act(() => extract($('files').value));
$('extract-all').onclick = () => act(() => extract(null));
$('filter').addEventListener('input', writeAvailability);
$('files').addEventListener('change', writeAvailability);
$('clean-submit').onclick = () => act(() => runJob('clean'));
for (const id of ['result-filter', 'issue-filter']) $(id).oninput = renderCleaning;
for (const id of ['result-status', 'issue-stage']) $(id).onchange = renderCleaning;
window.addEventListener('hashchange', () => act(route));
act(async () => {
  await refreshOverview();
  await route();
  await pollJob();
  if (history.state?.reset === state.workspace) {
    history.replaceState(null, '');
    if (!ui.job.status) status('工作区「' + state.workspace + '」已还原，可以重新采集文献。');
  }
});
