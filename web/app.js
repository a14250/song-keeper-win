/* ============ 状态 ============ */
const state = {
  tracks: [],
  groups: [],
  stats: {},
  selected: {},        // 按筛选类别隔离的勾选集合：{ [filter]: Set(path) }
  filter: 'all',
  query: '',
  sort: 'title',
  current: null,       // 抽屉当前曲目 path
  tasks: [],           // 后台任务列表（可并发）
  collapsed: new Set(), // 已折叠的已完成任务 tid
  taskFilter: {}, // 每个任务的结果明细筛选：all / ok / fail
  pollTimer: null,
  timeline: null,      // 时间轴体检结果 {items, stats}
  timelineMap: {},     // path → 体检条目，用于列表行角标
};

// 与后端 lyric_norm.FIXABLE_ISSUES 对齐：视为「需要修复」的问题标签
const FIXABLE_ISSUES = new Set([
  'wrapped_list', 'literal_escape', 'placeholder',
  'no_lyric', 'plain_text', 'blank_heavy', 'read_error',
]);

const ISSUE_META = {
  wrapped_list:    { cls: 'warn', label: '列表包裹需拆解' },
  literal_escape:  { cls: 'warn', label: '换行写成字面 \\n' },
  placeholder:     { cls: 'bad',  label: '歌词空占位' },
  no_lyric:        { cls: 'bad',  label: '未内嵌歌词' },
  instrumental:    { cls: 'cover',label: '纯音乐' },
  plain_text:      { cls: 'neutral', label: '纯文本歌词' },
  blank_heavy:     { cls: 'warn', label: '空行重复' },
  read_error:      { cls: 'bad',  label: '读取失败' },
};

const LYRIC_FORMAT_META = {
  lrc:           { cls: 'cover',   label: 'LRC 时间轴' },
  plain:         { cls: 'neutral', label: '纯文本' },
  empty:         { cls: 'bad',     label: '无歌词' },
  instrumental:  { cls: 'cover',   label: '纯音乐' },
};

const FILTERS = [
  { key: 'all',         label: '全部' },
  { key: 'problem',     label: '问题歌曲' },
  { key: 'duplicate',   label: '重复' },
  { key: 'no_lyric',    label: '缺歌词' },
  { key: 'no_timestamp',label: '无时间轴' },
  { key: 'no_cover',    label: '缺封面' },
  { key: 'instrumental', label: '纯音乐' },
];

const $ = (id) => document.getElementById(id);

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>'\u0022]/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function toast(msg, duration = 2200) {
  const t = $('toast');
  t.textContent = msg;
  t.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add('hidden'), duration);
}

/* 弹窗打开时锁定背景滚动，关闭时恢复 */
function lockBody(lock) {
  document.body.classList.toggle('modal-open', lock);
  document.documentElement.classList.toggle('modal-open', lock);
}

/* ============ 扫描 ============ */
async function scanFolder() {
  const folder = $('folder-input').value.trim();
  if (!folder) { toast('请先选择歌曲文件夹'); return; }
  $('btn-scan').disabled = true;
  try {
    const resp = await fetch('/api/scan', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder, recursive: true }),
    });
    const data = await resp.json();
    state.tracks = data.tracks || [];
    state.groups = data.groups || [];
    state.stats = data.stats || {};
    state.selected = {};
    // 目录变了，旧的体检结果作废，避免角标张冠李戴
    state.timeline = null;
    state.timelineMap = {};
    renderTimelinePanel();
    render();
    pushHistory(folder);
    if (!state.tracks.length) toast('该文件夹内未找到可识别的音频');
  } catch (e) {
    toast('扫描失败：' + e.message);
  } finally {
    $('btn-scan').disabled = false;
  }
}

function pickFolder() {
  // 安卓端由原生 JS 桥拉起系统目录选择器，结果经 skFolderPicked 回填；
  // 桌面端无 SkBridge，回退到后端弹出系统文件夹对话框。
  if (window.SkBridge && typeof window.SkBridge.pickFolder === 'function') {
    window.SkBridge.pickFolder();
    return;
  }
  pickFolderFromServer();
}

async function pickFolderFromServer() {
  try {
    const resp = await fetch('/api/pick-folder', { method: 'POST' });
    const data = await resp.json();
    if (data.folder) { $('folder-input').value = data.folder; scanFolder(); }
    else if (data.error) toast('目录选择器不可用：' + data.error);
  } catch (e) { toast('打开目录选择失败：' + e.message); }
}

/* 安卓原生目录选择回调：回填路径、写入历史并扫描 */
window.skFolderPicked = function (path) {
  if (!path) return;
  $('folder-input').value = path;
  pushHistory(path);
  scanFolder();
};
window.skFolderPickError = function (msg) { toast(msg || '目录选择失败'); };
window.skFolderPickCancel = function () { /* 用户取消，不处理 */ };

/* 安卓「所有文件访问」授权检测：写标签 / 删除外部存储音乐需要该权限 */
function storageAccessGranted() {
  if (window.SkBridge && typeof window.SkBridge.hasAllFilesAccess === 'function') {
    try { return window.SkBridge.hasAllFilesAccess(); } catch (e) { return true; }
  }
  return true; // 桌面端无此限制
}
function warnIfNoStorage() {
  if (!storageAccessGranted()) {
    toast('未授予所有文件访问，修复/删除可能失败，请在系统设置中开启');
    return false;
  }
  return true;
}

/* ============ 目录历史（localStorage 持久化） ============ */
const HISTORY_KEY = 'sk_folder_history';
const HISTORY_MAX = 20;

function getHistory() {
  try {
    const raw = JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]');
    return Array.isArray(raw) ? raw.filter(x => typeof x === 'string' && x.trim()) : [];
  } catch { return []; }
}
function setHistory(list) {
  localStorage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, HISTORY_MAX)));
}
function pushHistory(folder) {
  const f = (folder || '').trim();
  if (!f) return;
  setHistory([f, ...getHistory().filter(x => x !== f)]);
}
function renderHistory() {
  const box = $('folder-history');
  const list = getHistory();
  const cur = $('folder-input').value.trim();
  if (!list.length) { box.classList.add('hidden'); return; }
  let html = '<div class="history-head"><span>最近目录</span>' +
    '<button id="history-clear" class="history-clear" type="button">清除历史</button></div>';
  for (const p of list) {
    const active = p === cur ? ' active' : '';
    html += `<div class="history-item${active}" data-path="${escapeHtml(p)}">
      <span class="history-path" title="${escapeHtml(p)}">${escapeHtml(p)}</span>
      <button class="history-del" data-path="${escapeHtml(p)}" title="移除该目录" type="button">×</button>
    </div>`;
  }
  box.innerHTML = html;
  box.classList.remove('hidden');
}
function hideHistory() { $('folder-history').classList.add('hidden'); }

function bindHistory() {
  const input = $('folder-input');
  const wrap = document.querySelector('.folder-wrap');
  input.addEventListener('focus', renderHistory);
  input.addEventListener('click', renderHistory);
  // 点击输入框 / 历史区域之外时收起下拉
  document.addEventListener('mousedown', (e) => {
    if (wrap && !wrap.contains(e.target)) hideHistory();
  });
  $('folder-history').addEventListener('click', (e) => {
    const clearBtn = e.target.closest('#history-clear');
    if (clearBtn) {
      setHistory([]);
      renderHistory();
      return;
    }
    const del = e.target.closest('.history-del');
    const item = e.target.closest('.history-item');
    if (del && item) {
      const p = item.dataset.path;
      setHistory(getHistory().filter(x => x !== p));
      if (input.value.trim() === p) input.value = '';
      renderHistory();
      return;
    }
    if (item) {
      input.value = item.dataset.path;
      hideHistory();
      scanFolder();
    }
  });
  // 启动时回填最近一次目录（不自动扫描）
  const h = getHistory();
  if (h.length && !input.value.trim()) input.value = h[0];
}

/* ============ 过滤 / 排序 ============ */
function isProblem(t) {
  return (t.issues || []).some(i => FIXABLE_ISSUES.has(i));
}

function matchQuery(t) {
  const q = state.query.trim().toLowerCase();
  if (!q) return true;
  return [t.title, t.artist, t.album, t.filename].some(v =>
    String(v || '').toLowerCase().includes(q));
}

function matchFilter(t) {
  switch (state.filter) {
    case 'problem': return isProblem(t);
    case 'duplicate': return (t.group_size || 1) > 1;
    case 'no_lyric': return !t.has_lyric;
    case 'no_timestamp': return t.has_lyric && !t.has_timestamp;
    case 'no_cover': return !t.has_cover;
    case 'instrumental': return (t.issues || []).includes('instrumental');
    default: return true;
  }
}

function issueCount(t) {
  return (t.issues || []).filter(i => FIXABLE_ISSUES.has(i)).length;
}

function sorted(list) {
  const arr = [...list];
  const cmp = {
    title:    (a, b) => String(a.title || '').localeCompare(String(b.title || ''), 'zh-Hans-CN'),
    artist:   (a, b) => String(a.artist || '').localeCompare(String(b.artist || ''), 'zh-Hans-CN'),
    bitrate:  (a, b) => (b.bitrate || 0) - (a.bitrate || 0),
    duration: (a, b) => (b.duration || 0) - (a.duration || 0),
    size:     (a, b) => (b.size || 0) - (a.size || 0),
    issues:   (a, b) => issueCount(b) - issueCount(a),
  };
  arr.sort(cmp[state.sort] || cmp.title);
  return arr;
}

function getVisible() {
  return sorted(state.tracks.filter(t => matchQuery(t) && matchFilter(t)));
}

/* ============ 渲染 ============ */
function render() {
  renderStats();
  renderFilters();
  renderList();
  renderSelected();
}

function renderStats() {
  const s = state.stats;
  let needFix = s.need_fix || 0;
  const tl = state.timeline && state.timeline.items;
  if (tl && tl.length) {
    // 官方词核验才是「词对不对」的真相，优先用它算需修复
    needFix = tl.filter(i => ['drift', 'mismatch', 'conflict', 'uncertain', 'no_timestamp'].includes(i.verdict)).length;
  }
  const cards = [
    { num: s.total || 0, label: '扫描曲目', tone: '' },
    { num: s.duplicates || 0, label: '重复组', tone: 'orange' },
    { num: s.no_lyric || 0, label: '缺歌词', tone: 'red' },
    { num: s.no_timestamp || 0, label: '无时间轴', tone: 'orange' },
    { num: s.no_cover || 0, label: '缺封面', tone: 'blue' },
    { num: needFix, label: '需修复', tone: 'blue' },
  ];
  $('stats').innerHTML = cards.map(c => `
    <div class="stat-card tone-${c.tone || 'none'} ${c.num ? '' : 'zero'}">
      <div class="stat-label"><span class="stat-dot"></span>${c.label}</div>
      <div class="stat-num">${c.num}</div>
    </div>`).join('');
}

function renderFilters() {
  $('filters').innerHTML = FILTERS.map(f => `
    <button class="filter-chip ${state.filter === f.key ? 'active' : ''}" data-filter="${f.key}">${f.label}</button>
  `).join('');
}

function fmtQuality(t) {
  const parts = [];
  if (t.format) parts.push(t.format.toUpperCase());
  if (t.bitrate) parts.push(t.bitrate + ' kbps');
  if (t.sample_rate) parts.push((t.sample_rate / 1000).toFixed(1) + ' kHz');
  if (t.lossless) parts.push('无损');
  return parts.join(' · ');
}

function fmtDuration(sec) {
  if (!sec) return '--:--';
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

function fmtSize(bytes) {
  if (!bytes) return '';
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / 1024 / 1024).toFixed(1) + ' MB';
}

function issueChips(t) {
  return (t.issues || []).map(i => {
    const m = ISSUE_META[i] || { cls: 'neutral', label: i };
    return `<span class="chip ${m.cls}">${escapeHtml(m.label)}</span>`;
  }).join('');
}

function lyricFormatChip(t) {
  const m = LYRIC_FORMAT_META[t.lyric_format] || LYRIC_FORMAT_META.empty;
  let extra = '';
  if (t.lyric_format === 'lrc') extra = `<span class="chip neutral">${t.time_lines || 0} 行</span>`;
  else if (t.lyric_format === 'plain') extra = `<span class="chip neutral">${t.line_count || 0} 行</span>`;
  return `<span class="chip ${m.cls}">${escapeHtml(m.label)}</span>${extra}`;
}

function groupVisible(list) {
  // 按重复组聚合：同一首歌的多个版本归在一组，最佳版本排前
  const map = new Map();
  list.forEach(t => {
    const gid = t.group_id == null ? `u-${t.path}` : t.group_id;
    if (!map.has(gid)) map.set(gid, []);
    map.get(gid).push(t);
  });
  return [...map.values()].map(members => {
    members.sort((a, b) => Number(b.is_best) - Number(a.is_best));
    return members;
  });
}

function renderList() {
  const visible = getVisible();
  const groups = groupVisible(visible);
  $('all-count').textContent = visible.length;
  $('all-sub').textContent = state.query ? `搜索「${state.query}」的结果` : `全部曲目 · ${groups.length} 组`;
  $('track-list').innerHTML = groups.map(groupHtml).join('');
  $('empty').classList.toggle('hidden', state.tracks.length > 0);
  bindRowEvents();
}

function groupHtml(members) {
  const best = members[0];
  const dup = members.length > 1;
  if (!dup) return `<div class="dup-group">${members.map(rowHtml).join('')}</div>`;

  const rejects = members.filter(m => !m.is_best);
  const gid = best.group_id != null ? String(best.group_id) : best.path;
  const allChecked = rejects.length > 0 && rejects.every(r => isSelected(r.path));
  const head = `
    <div class="dup-group-head">
      <label class="group-check">
        <input type="checkbox" class="group-check-box" data-group="${escapeHtml(gid)}" ${allChecked ? 'checked' : ''} ${rejects.length ? '' : 'disabled'}>
        <span>全选本组次品</span>
      </label>
      <div class="dup-group-title">${escapeHtml(best.title)}</div>
      <div class="dup-group-meta">${escapeHtml(best.artist || '未知艺人')} · ${members.length} 个版本</div>
      <span class="group-badge">重复组</span>
    </div>`;
  return `<div class="dup-group" data-group="${escapeHtml(gid)}">${head}${members.map(rowHtml).join('')}</div>`;
}

/* 封面占位色相：标题+艺人稳定散列到 0–359，每行一块各自的柔和渐变 */
function hueOf(str) {
  let h = 0;
  for (const ch of String(str || '')) h = (h * 31 + ch.codePointAt(0)) % 360;
  return h;
}

function rowHtml(t) {
  const checked = isSelected(t.path) ? 'checked' : '';
  const isDupBest = (t.group_size || 1) > 1 && t.is_best;
  const cbDisabled = isDupBest ? 'disabled' : '';
  const tags = [];
  if (t.is_best) tags.push(`<span class="tag best">最佳版本</span>`);
  if ((t.group_size || 1) > 1 && !t.is_best) tags.push(`<span class="tag duplicate">重复</span>`);
  // 时间轴体检角标：只标记需要处理的，已对齐不打扰
  const tl = state.timelineMap[t.path];
  if (tl && tl.verdict === 'drift') {
    tags.push(`<span class="tag tl-drift">时轴${escapeHtml(tlDeltaText(tl.delta))}</span>`);
  } else if (tl && tl.verdict === 'mismatch') {
    tags.push(`<span class="tag tl-mismatch">时轴未验证</span>`);
  }

  const metaBits = [escapeHtml(fmtQuality(t)), fmtDuration(t.duration)];
  if (t.size) metaBits.push(fmtSize(t.size));
  return `
  <div class="track-row ${t.is_best ? 'best' : ''} ${isSelected(t.path) ? 'selected' : ''}" data-path="${escapeHtml(t.path)}">
    <input type="checkbox" class="track-check" data-path="${escapeHtml(t.path)}" ${checked} ${cbDisabled}>
    <div class="track-cover" style="--h:${hueOf(t.title + t.artist)}" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg></div>
    <div class="track-main">
      <div class="track-title">${escapeHtml(t.title)}</div>
      <div class="track-artist">${escapeHtml(t.artist || '未知艺人')} · ${escapeHtml(t.album || '')}</div>
      <div class="track-meta-line">${metaBits.join(' · ')}</div>
    </div>
    <div class="track-side">
      <div class="track-tags">${tags.join('')}</div>
      <div class="track-status">
        <span class="status-dots">
          <span class="dot ${t.has_lyric ? 'on' : 'off'}">词</span>
          <span class="dot ${t.has_cover ? 'on' : 'off'}">封面</span>
        </span>
        <span class="chips">${lyricFormatChip(t)}${issueChips(t)}</span>
      </div>
    </div>
  </div>`;
}

function bindRowEvents() {
  document.querySelectorAll('.track-row').forEach(row => {
    row.addEventListener('click', () => openSheet(row.dataset.path));
    const cb = row.querySelector('.track-check');
    cb.addEventListener('click', e => {
      e.stopPropagation();
      toggleSelect(cb.dataset.path, cb.checked);
    });
  });

  // 组内全选：仅作用于本组次品，与其它组隔离
  document.querySelectorAll('.group-check-box').forEach(cb => {
    cb.addEventListener('change', () => {
      const gid = cb.dataset.group;
      const rejects = state.tracks.filter(t =>
        (t.group_id != null ? String(t.group_id) : t.path) === gid && !t.is_best);
      rejects.forEach(r => cb.checked ? selSet().add(r.path) : selSet().delete(r.path));
      renderList(); renderSelected();
    });
  });
}

/* ============ 选择（按筛选类别隔离） ============ */
function selSet() {
  const key = state.filter;
  if (!state.selected[key]) state.selected[key] = new Set();
  return state.selected[key];
}
function isSelected(path) { return selSet().has(path); }

function toggleSelect(path, on) {
  on ? selSet().add(path) : selSet().delete(path);
  renderList();
  renderSelected();
}

function renderSelected() {
  const vis = getVisible();
  const n = selSet().size;
  $('selected-count').textContent = n ? `已选 ${n} 首` : '未选择';
  // 全选框：仅冗余副本（次品）可被勾选，最佳版本始终保留；计数只算当前类别
  const selectable = vis.filter(t => (t.group_size || 1) > 1 ? !t.is_best : true);
  $('check-all').checked = selectable.length > 0 && selectable.every(t => isSelected(t.path));
}

function toggleAll(on) {
  // 全选仅作用于当前筛选 / 搜索后可见的列表；重复组内最佳版本不勾选，只选次品
  getVisible().forEach(t => {
    if ((t.group_size || 1) > 1 && t.is_best) { selSet().delete(t.path); return; }
    on ? selSet().add(t.path) : selSet().delete(t.path);
  });
  renderList();
  renderSelected();
}

/* ============ 批量修复 ============ */
function collectPaths() {
  return [...selSet()];
}

async function runFix(paths, options) {
  if (!paths.length) { toast('请先勾选要处理的曲目'); return false; }
  if (!warnIfNoStorage()) return false;
  try {
    const resp = await fetch('/api/fix', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paths, options }),
    });
    const data = await resp.json();
    if (!data.started) { toast(data.error || '未启动'); return false; }
    startPoll();
    return true;
  } catch (e) {
    toast('修复请求失败：' + e.message);
    return false;
  }
}

function batchFixLyric() {
  runFix(collectPaths(), {
    fix_lyric: true,
    use_lrc: $('opt-lrc').checked,
    embed_cover: false,
    backup_fill: $('opt-backup').checked,
    // 纯文本补轴 + 时轴版本不符换源，一并做掉
    timeline: true,
  });
}

function batchEmbedCover() {
  const paths = collectPaths().length ? collectPaths() : getVisible().map(t => t.path);
  runFix(paths, {
    fix_lyric: false,
    use_lrc: false,
    embed_cover: true,
    backup_fill: $('opt-backup').checked,
  });
}

function collectTimelinePaths() {
  // 优先处理勾选项；未勾选则取当前可见中“已有歌词但无时间轴”的曲目
  const base = selSet().size ? [...selSet()] : getVisible().map(t => t.path);
  const byPath = Object.fromEntries(state.tracks.map(t => [t.path, t]));
  return base.filter(p => {
    const t = byPath[p];
    return t && t.has_lyric && !t.has_timestamp;
  });
}

function batchAiAlign() {
  // 离线 AI 打轴：强制重打所选（或可见）曲目的歌词时间轴；缺词缺封面照旧在线兜底
  const paths = collectPaths().length ? collectPaths() : getVisible().map(t => t.path);
  if (!paths.length) { toast('没有可处理的曲目'); return; }
  if (!confirm(`将对 ${paths.length} 首歌曲做 AI 打轴（约 2 分钟/首），期间不要关闭程序。继续？`)) return;
  runFix(paths, {
    fix_lyric: false, retime: false, use_lrc: false, sync_lrc: true,
    embed_cover: false, backup_fill: $('opt-backup').checked,
    ai_align: true, ai_force: true,
  });
}

function batchTimeline() {
  const paths = collectTimelinePaths();
  if (!paths.length) { toast('没有需要补时间轴的曲目'); return; }
  runFix(paths, {
    fix_lyric: true,
    use_lrc: $('opt-lrc').checked,
    embed_cover: false,
    backup_fill: $('opt-backup').checked,
    timeline: true,
  });
}

/* ============ 时间轴体检：本地词 vs 在线官方带轴词 + 时间轴自洽检查 ============ */

// 有勾选就只体检勾选的，否则体检当前已扫描的全部曲目
function tlTargets() {
  const sel = selSet();
  return sel.size ? [...sel] : state.tracks.map(t => t.path);
}

function tlDeltaText(ms) {
  if (!ms) return '无偏移';
  return (ms > 0 ? '后移 ' : '前移 ') + (Math.abs(ms) / 1000).toFixed(2) + 's';
}

/* 官方词核验：分批跑，边跑边把结果刷进体检面板 */
async function tlAudioScan() {
  if (!state.tracks.length) { toast('请先扫描歌曲文件夹'); return; }
  const paths = tlTargets();
  const btn = $('tl-audio');
  if (btn) { btn.disabled = true; btn.textContent = '核验中…'; }
  let offset = 0;
  let items = [];
  try {
    while (offset !== null) {
      const resp = await fetch('/api/timeline/scan', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths, audio: true, asr: !!useAsr, offset, limit: useAsr ? 3 : 10 }),
      });
      const d = await resp.json();
      if (!d.ok) { toast(d.error || '音频检测失败'); break; }
      items = items.concat(d.items || []);
      offset = d.next_offset;
      state.timeline = {
        items, audio: true,
        progress: `与官方词比对中 ${items.length}/${paths.length}`,
      };
      state.timelineMap = Object.fromEntries(items.map(i => [i.path, i]));
      renderTimelinePanel();
      if (btn) { btn.disabled = true; btn.textContent = useAsr ? '识别中…' : '核验中…'; }
    }
    state.timeline.progress = useAsr ? `已识别 ${items.length} 首` : `已核验 ${items.length} 首`;
    renderTimelinePanel();
    renderStats();
    renderList();
    const s = tlStatsOf(items);
    const un = s.audio_na || 0;
    toast(`音频检测 ${items.length} 首：不符 ${s.audio_off} · 不确定 ${un} · 一致 ${s.audio_ok}`);
  } catch (e) {
    toast('音频检测请求失败：' + e.message);
  }
}

async function tlScan(silent = false, useAsr = false) {
  if (!state.tracks.length) { if (!silent) toast('请先扫描歌曲文件夹'); return; }
  const paths = tlTargets();
  const btn = $('tl-audio');
  if (btn) { btn.disabled = true; btn.textContent = '核验中…'; }
  let offset = 0;
  let items = [];
  try {
    while (offset !== null) {
      const resp = await fetch('/api/timeline/scan', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paths, audio: true, offset, limit: 10 }),
      });
      const d = await resp.json();
      if (!d.ok) { toast(d.error || '时间轴体检失败'); break; }
      items = items.concat(d.items || []);
      offset = d.next_offset;
      state.timeline = { items, audio: true, progress: `${useAsr ? '语音识别' : '与官方词比对'}中 ${items.length}/${paths.length}` };
      state.timelineMap = Object.fromEntries(items.map(i => [i.path, i]));
      renderTimelinePanel();
      if (btn) { btn.disabled = true; btn.textContent = '核验中…'; }
    }
    state.timeline.progress = `已核验 ${items.length} 首`;
    renderTimelinePanel();
    renderStats();
    renderList();
    const s = tlStatsOf(items);
    toast(`核验 ${items.length} 首：词不符 ${s.mismatch} · 轴需重排 ${s.retime || 0} · 与官方一致 ${s.aligned} · 无法核验 ${s.uncertain}`);
  } catch (e) {
    toast('时间轴体检请求失败：' + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '重新核验'; }
  }
}

/* 检索面板按钮 id 兜底：面板未渲染时不要抛错 */
function tlAudioScan() { return tlScan(true); }

/* 语音体检：慢，但只有它能给出「第几秒唱了哪些字」的真值 */
function tlScanAsr() {
  if (!state.tracks.length) { toast('请先扫描歌曲文件夹'); return; }
  toast('语音识别较慢，先跑选中/可见曲目');
  return tlScan(true, true);
}

function tlStatsOf(items) {
  const s = { total: items.length, aligned: 0, drift: 0, mismatch: 0, retime: 0, conflict: 0,
    uncertain: 0, no_timestamp: 0, skipped: 0, audio_off: 0, audio_ok: 0, audio_na: 0 };
  items.forEach(i => {
    const v = i.verdict;
    if (['aligned', 'drift', 'mismatch', 'retime', 'conflict', 'uncertain', 'no_timestamp', 'asr_aligned'].includes(v)) s[v] += 1;
    else s.skipped += 1;
    if (['drift', 'mismatch', 'retime'].includes(v)) s.audio_off += 1;
    else if (v === 'aligned') s.audio_ok += 1;
    else if (v === 'tempo') s.audio_ok += 1;
    else if (v === 'uncertain') s.audio_na += 1;
  });
  s.needs_fix = s.drift + s.mismatch + s.retime + s.conflict + (s.asr_aligned || 0);
  return s;
}

function tlRowHtml(i) {
  const sim = Math.round((i.official_sim || 0) * 100);
  const src = i.official_source ? `${i.official_source} ` : '';
  const audioTag = i.verdict === 'drift'
      ? `<span class="tl-tag mixed">${(i.delta > 0 ? '+' : '')}${((i.delta || 0) / 1000).toFixed(2)}s</span>`
    : i.verdict === 'tempo' ? `<span class="tl-tag ok">速度差已校正</span>`
    : i.verdict === 'mismatch' ? `<span class="tl-tag mixed">${src}文本仅对 ${sim}%</span>`
    : i.verdict === 'retime' ? `<span class="tl-tag mixed">${src}文本一致 · 轴需重排</span>`
    : i.verdict === 'asr_aligned' ? `<span class="tl-tag ok">语音对上 ${Math.round((i.asr_ratio || 0) * 100)}%</span>`
    : i.verdict === 'uncertain' ? `<span class="tl-tag mixed">无官方词可比</span>`
    : i.verdict === 'aligned' ? `<span class="tl-tag ok">${src}${sim}% 一致</span>` : '';
  const note = i.verdict === 'drift' ? tlDeltaText(i.delta)
    : i.verdict === 'mismatch' ? '词与官方不符'
    : i.verdict === 'retime' ? '时间轴需重排'
    : i.verdict === 'uncertain' ? '无法核验（无官方词）'
    : i.verdict === 'conflict' ? `内外差 ${((i.conflict_ms || 0) / 1000).toFixed(1)}s`
    : (i.verdict === 'no_timestamp' ? '缺时间轴 LRC' : (i.label || ''));
  return `
    <div class="tl-item">
      <div class="tl-item-main">
        <span class="tl-name">${escapeHtml(i.title || shortName(i.path))}</span>
        <span class="tl-sub">${escapeHtml(i.artist || '未知艺人')} · ${fmtDuration(i.duration || 0)}${i.has_sylt ? ' · SYLT' : ''}${i.lrc_file ? ' · 外挂 LRC' : ''}${i.audio_dur ? ` · 解码 ${fmtDuration(i.audio_dur)}` : ''}${i.src_spec ? ` · ${i.src_spec}` : ''}${i.audio_rms ? ` · ${Math.round(i.audio_rms)}dB` : ''}</span>
      </div>
      <span class="tl-tag ${escapeHtml(i.verdict)}">${escapeHtml(note)}</span>
      ${audioTag}
    </div>`;
}

function renderTimelinePanel() {
  const panel = $('tl-panel');
  const d = state.timeline;
  if (!d) { panel.classList.add('hidden'); panel.innerHTML = ''; return; }
  const items = d.items || [];
  const s = tlStatsOf(items);
  const drift = items.filter(i => i.verdict === 'drift');
  const bad = items.filter(i => i.verdict === 'mismatch');
  const retime = items.filter(i => i.verdict === 'retime');
  const clash = items.filter(i => i.verdict === 'conflict');
  const showable = items.filter(i => i.verdict !== 'aligned');
  const detail = showable.slice(0, 10);
  const more = showable.length - detail.length;

  panel.innerHTML = `
    <div class="tl-card">
      <div class="tl-head">
        <div class="tl-title">时间轴体检</div>
        <button class="mini-btn" id="tl-close">关闭</button>
      </div>
      <div class="tl-chips">
        <span class="summary-chip ok">对齐 ${s.aligned || 0}</span>
        ${s.drift ? `<span class="summary-chip warn">偏移 ${s.drift}</span>` : ''}
        ${s.mismatch ? `<span class="summary-chip warn">未验证 ${s.mismatch}</span>` : ''}
        ${s.conflict ? `<span class="summary-chip fail">词轴冲突 ${s.conflict}</span>` : ''}
        ${s.uncertain ? `<span class="summary-chip warn">证据不足 ${s.uncertain}</span>` : ''}
        ${s.no_timestamp ? `<span class="summary-chip neutral">无时间轴 ${s.no_timestamp}</span>` : ''}
        ${s.skipped ? `<span class="summary-chip neutral">跳过 ${s.skipped}</span>` : ''}
        ${d.audio ? `<span class="summary-chip neutral">与官方一致 ${s.aligned} 首</span>` : ''}
        ${d.progress ? `<span class="summary-chip neutral">${escapeHtml(d.progress)}</span>` : ''}
      </div>
      ${detail.length ? `<div class="tl-list">${detail.map(tlRowHtml).join('')}${more > 0 ? `<div class="tl-more">…另有 ${more} 首，见列表角标</div>` : ''}</div>`
        : '<div class="tl-empty">全部歌词时间轴与音频时长一致</div>'}
      <div class="tl-actions">
        <button class="mini-btn" id="tl-align" ${(drift.length + bad.length + retime.length) ? '' : 'disabled'}>按官方词修正（${(drift.length + bad.length + retime.length)}）</button>
        <button class="mini-btn danger" id="tl-refetch" ${bad.length ? '' : 'disabled'}>换源重取（${bad.length}）</button>
        <button class="mini-btn" id="tl-rescan">重新核验</button>
      </div>
    </div>`;
  panel.classList.remove('hidden');

  $('tl-close').onclick = () => {
    state.timeline = null;
    state.timelineMap = {};
    renderTimelinePanel();
    renderList();
  };
  $('tl-rescan').onclick = () => tlScan();
  const fixable = items.filter(i => ['drift', 'mismatch'].includes(i.verdict)).map(i => i.path);
  if (fixable.length) {
    $('tl-align').onclick = () => runFix(fixable, {
      fix_lyric: true, retime: true, use_lrc: false, sync_lrc: true,
      embed_cover: false, backup_fill: false, audio_sync: true, asr_align: true,
    });
  }
  if (bad.length) {
    $('tl-refetch').onclick = () => runFix(bad.map(i => i.path), {
      fix_lyric: true, retime: true, use_lrc: false, sync_lrc: true,
      embed_cover: false, backup_fill: true, timeline: true,
      force_timeline: true, audio_sync: true, asr_align: true,
    });
  }
}

/* ============ 一键修复：计划预览 → 二次确认 → 流水线 ============ */
let pendingAutofixPaths = [];

function planGroup(title, items) {
  if (!items || !items.length) return '';
  const rows = items.map(x => {
    const head = escapeHtml(x.title || shortName(x.path));
    const sub = x.artist ? ` · ${escapeHtml(x.artist)}` : '';
    return `<li class="confirm-item">${head}${sub}</li>`;
  }).join('');
  return `<div class="plan-group"><div class="plan-group-title">${title} · ${items.length}</div><ul class="confirm-list plan-list">${rows}</ul></div>`;
}

async function openAutofix() {
  const folder = $('folder-input').value.trim();
  if (!folder) { toast('请先选择歌曲文件夹'); return; }
  // 没勾选就按当前可见列表修，别让人先学会「勾选」才能用
  const picked = collectPaths();
  const paths = picked.length ? picked : getVisible().map(t => t.path);
  if (!paths.length) { toast('没有可修复的曲目，请先扫描文件夹'); return; }
  if (!picked.length) toast(`未勾选，将对当前列表 ${paths.length} 首全部执行`);
  pendingAutofixPaths = paths;
  try {
    const resp = await fetch('/api/autofix/plan', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder, paths }),
    });
    const plan = await resp.json();
    if (plan.error) { toast(plan.error); return; }
    const c = plan.counts || {};
    const total = (c.cover || 0) + (c.lyric || 0) + (c.dup || 0);
    $('autofix-plan').innerHTML = total
      ? planGroup('内嵌封面', plan.cover) + planGroup('修复歌词', plan.lyric) + planGroup('去重清理', plan.dup)
      : '<p class="confirm-desc">所选曲目没有需要修复或去重的问题。</p>';
    $('autofix-mask').classList.remove('hidden');
    $('autofix-dialog').classList.remove('hidden');
    lockBody(true);
  } catch (e) { toast('获取修复计划失败：' + e.message); }
}

function closeAutofix() {
  $('autofix-mask').classList.add('hidden');
  $('autofix-dialog').classList.add('hidden');
  lockBody(false);
}

async function confirmAutofix() {
  const folder = $('folder-input').value.trim();
  const paths = pendingAutofixPaths;
  const options = {
    fix_lyric: true, embed_cover: true, retime: true, sync_lrc: true,
    // 一键修复默认走采样对齐：只按时长修，唱起来还是错位的
    audio_sync: true, asr_align: true, timeline: true,
    use_lrc: $('opt-lrc').checked, backup_fill: $('opt-backup').checked,
    ai_align: !!($('opt-ai') && $('opt-ai').checked),
  };
  closeAutofix();
  if (!folder || !paths.length) { toast('请先勾选要一键修复的曲目'); return; }
  if (!warnIfNoStorage()) return;
  try {
    const resp = await fetch('/api/autofix', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder, paths, options }),
    });
    const data = await resp.json();
    if (!data.started) { toast(data.error || '未启动'); return; }
    startPoll();
  } catch (e) { toast('一键修复启动失败：' + e.message); }
}

/* ============ 批量删除 / 去重清理（二次确认） ============ */
let pendingDelete = { paths: [], mode: 'delete' };

function openDeleteConfirm(paths, mode = 'delete') {
  pendingDelete = { paths: [...paths], mode };
  if (!pendingDelete.paths.length) {
    toast(mode === 'dedup' ? '没有可清理的重复冗余副本' : '请先勾选要删除的曲目');
    return;
  }
  const n = pendingDelete.paths.length;
  if (mode === 'dedup') {
    $('confirm-title').textContent = `确认去重清理 ${n} 个冗余副本？`;
    $('confirm-desc').textContent = '每组将保留最佳版本，其余冗余副本将被直接删除。';
  } else {
    $('confirm-title').textContent = n > 1 ? `确认删除 ${n} 首歌曲？` : '确认删除这首歌曲？';
    $('confirm-desc').textContent = '删除后将从列表移除，且无法恢复。';
  }
  $('confirm-list').innerHTML = pendingDelete.paths.map(p => {
    const t = state.tracks.find(x => x.path === p);
    const name = t ? `${t.title} · ${t.artist || '未知艺人'}` : p;
    return `<li class="confirm-item">${escapeHtml(name)}</li>`;
  }).join('');
  $('confirm-mask').classList.remove('hidden');
  $('confirm-dialog').classList.remove('hidden');
  lockBody(true);
}

function closeDeleteConfirm() {
  pendingDelete = { paths: [], mode: 'delete' };
  $('confirm-mask').classList.add('hidden');
  $('confirm-dialog').classList.add('hidden');
  lockBody(false);
}

async function confirmDelete() {
  const { paths, mode } = pendingDelete;
  closeDeleteConfirm();
  if (!paths.length) return;
  if (!warnIfNoStorage()) return;
  try {
    const url = mode === 'dedup' ? '/api/dedup' : '/api/delete';
    const resp = await fetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder: $('folder-input').value.trim(), paths }),
    });
    const data = await resp.json();
    if (!data.started) { toast(data.error || '未启动'); return; }
    startPoll();
  } catch (e) {
    toast('请求失败：' + e.message);
  }
}

function batchDelete() { openDeleteConfirm(collectPaths(), 'delete'); }

function batchDedup() {
  const dup = getVisible().filter(t => (t.group_size || 1) > 1 && !t.is_best);
  openDeleteConfirm(dup.map(t => t.path), 'dedup');
}

function sheetDelete() { if (state.current) openDeleteConfirm([state.current], 'delete'); }

/* 在线链路自检：拉取后端诊断结果，多行展示证书 / 域名连通 / 实测抓取 */
async function diagOnline() {
  try {
    const resp = await fetch('/api/diag/online', { method: 'POST' });
    const data = await resp.json();
    const info = data.info || {};
    const lines = [`网络自检（Python ${info.python || '?'}）`];
    lines.push(`证书：${info.ca_exists ? '已就绪' : '缺失/不可读'}`);
    (info.probes || []).forEach(p => {
      lines.push(`${p.source}：${p.ok ? p.detail : '✕ ' + p.detail}`);
    });
    const f = info.fetch || {};
    if (f.error) {
      lines.push(`实测抓取：✕ ${f.error}`);
    } else {
      lines.push(`实测抓取：歌词 ${f.lyric_len || 0} 字 · 封面 ${f.cover_bytes || 0}B（${f.source || '—'}${f.cover_mime ? ' · ' + f.cover_mime : ''}）`);
      if (f.search_fail) lines.push(`检索异常：${f.search_fail}`);
      if (f.cover_fail) lines.push(`封面异常：${f.cover_fail}`);
      if (f.cover_url) lines.push(`封面地址：${f.cover_url}`);
    }
    toast(lines.join('\n'), 6000);
  } catch (e) {
    toast('自检请求失败：' + e.message);
  }
}

/* ============ 多任务面板 ============ */
function startPoll() {
  if (state.pollTimer) clearTimeout(state.pollTimer);
  const tick = async () => {
    const resp = await fetch('/api/progress');
    const data = await resp.json();
    state.tasks = data.tasks || [];
    renderTasks();
    const active = state.tasks.some(t => t.status === 'running' || t.status === 'paused');
    if (active) {
      state.pollTimer = setTimeout(tick, 600);
    } else {
      state.pollTimer = null;
      rescanSilently();
    }
  };
  tick();
}

async function rescanSilently() {
  const folder = $('folder-input').value.trim();
  if (!folder) return;
  try {
    const resp = await fetch('/api/scan', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ folder, recursive: true }),
    });
    const d = await resp.json();
    state.tracks = d.tracks || [];
    state.groups = d.groups || [];
    state.stats = d.stats || {};
    render();
    // 体检面板开着就顺手复检一次，避免校准后还显示旧的偏移数
    if (state.timeline) tlScan(true);
  } catch (e) { /* 静默：列表保留旧状态 */ }
}

const ACTION_TEXT = {
  lyric_fixed: '歌词清洗', lyric_retimed: '词轴校准', timeline_trimmed: '裁越界行',
  timeline_refetched: '换源重取词轴', lrc_synced: '同步外挂 lrc', audio_synced: '官方词重排',
  audio_tempo: '按速度差校正', asr_aligned: '按语音重排', asr_low: '语音未对上',
  audio_uncertain: '无法核验', audio_mismatch: '词与官方不符', audio_no_audio: '无法解码音频',
  lyric_sourced: '换官方词源', official_uncertain: '无法核验',
  lrc: '优先本地 lrc', lyric_backup: '在线补词', cover_backup: '在线补封面',
  cover_from_file: '本地封面', lyric_missing: '缺歌词', backup_failed: '在线未取到',
  cover_failed: '封面失败', cover_unsupported: '封面格式不支持', deleted: '已删除',
  failed: '失败', ai_aligned: 'AI 打轴', ai_failed: 'AI 打轴失败',
  ai_unavailable: 'AI 模型未就绪',
};

function actionText(a) { return ACTION_TEXT[a] || a; }

function taskSummary(results) {
  const ACTIONS_OK = new Set(['lyric_fixed', 'lyric_retimed', 'timeline_trimmed', 'timeline_refetched', 'lrc_synced', 'audio_synced', 'audio_tempo', 'asr_aligned', 'lyric_sourced', 'lrc', 'cover_from_file', 'lyric_backup', 'cover_backup', 'deleted', 'ai_aligned']);
  const FAIL_ACTS = ['failed', 'backup_failed', 'missing', 'cover_failed',
    'cover_unsupported', 'lyric_missing', 'ai_failed', 'ai_unavailable'];
  // 存疑＝采样给不出结论或歌词版本对不上：没改文件，也不算失败
  const SUSPECT_ACTS = ['audio_mismatch', 'audio_uncertain', 'audio_no_audio', 'asr_low', 'timeline_kept', 'official_uncertain'];
  let ok = 0, backup = 0, fail = 0, suspect = 0, skip = 0;
  (results || []).forEach(r => {
    const acts = r.actions || [];
    if (acts.some(a => FAIL_ACTS.includes(a))) { fail++; return; }
    if (acts.some(a => SUSPECT_ACTS.includes(a))) { suspect++; return; }
    if (acts.includes('lyric_backup') || acts.includes('cover_backup')) backup++;
    if (acts.some(a => ACTIONS_OK.has(a))) ok++;
    else skip++;
  });
  return { ok, backup, fail, suspect, skip };
}

function statusLabel(t) {
  switch (t.status) {
    case 'running': return '进行中';
    case 'paused': return '已暂停';
    case 'interrupted': return '已中断 · 可继续';
    case 'stopped': return '已终止';
    default: return '已完成';
  }
}

function renderTasks() {
  const panel = $('task-panel');
  if (!state.tasks.length) { panel.classList.add('hidden'); panel.innerHTML = ''; return; }
  panel.classList.remove('hidden');

  const finished = state.tasks.filter(t => t.status === 'done' || t.status === 'stopped');
  const bar = finished.length
    ? `<div class="task-panel-bar">
         <span class="task-panel-title">任务记录</span>
         <button id="btn-clear-done" class="mini-btn">清空已完成 (${finished.length})</button>
       </div>`
    : '';
  panel.innerHTML = bar + state.tasks.map(taskCardHtml).join('');

  // 进行中任务：暂停 / 继续 / 终止
  panel.querySelectorAll('.task-actions button').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      const tid = btn.dataset.tid;
      if (!tid) { toast('任务标识缺失，请刷新后重试'); return; }
      controlTask(tid, btn.dataset.act);
    });
  });
  // 完成任务：展开 / 折叠
  panel.querySelectorAll('.task-head[data-toggle]').forEach(head => {
    head.addEventListener('click', () => {
      const tid = head.dataset.toggle;
      state.collapsed.has(tid) ? state.collapsed.delete(tid) : state.collapsed.add(tid);
      renderTasks();
    });
  });
  // 单个删除（仅已完成 / 已终止）
  panel.querySelectorAll('[data-del]').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      deleteTask(btn.dataset.del);
    });
  });
  // 结果明细：全部 / 成功 / 失败 切换
  panel.querySelectorAll('.tr-tab').forEach(tab => {
    tab.addEventListener('click', e => {
      e.stopPropagation();
      state.taskFilter[tab.dataset.tid] = tab.dataset.mode;
      renderTasks();
    });
  });
  // 批量清空已完成
  const clearBtn = $('btn-clear-done');
  if (clearBtn) clearBtn.addEventListener('click', clearDoneTasks);
}

function taskCardHtml(t) {
  const pct = t.total ? Math.round((t.done / t.total) * 100) : 0;
  const sum = taskSummary(t.results);
  const running = t.status === 'running';
  const paused = t.status === 'paused';
  const interrupted = t.status === 'interrupted';
  const finished = t.status === 'done' || t.status === 'stopped';
  const collapsed = finished && state.collapsed.has(t.id);
  const stage = t.stage ? `<span class="task-stage">${escapeHtml(t.stage)}</span>` : '';

  const chips = `
    <div class="task-summary">
      ${sum.ok ? `<span class="summary-chip ok">成功 ${sum.ok}</span>` : ''}
      ${sum.backup ? `<span class="summary-chip backup">在线补全 ${sum.backup}</span>` : ''}
      ${sum.suspect ? `<span class="summary-chip warn">存疑 ${sum.suspect}</span>` : ''}
      ${sum.fail ? `<span class="summary-chip fail">失败 ${sum.fail}</span>` : ''}
    </div>`;

  // 逐首结果：成功 / 失败 都能点开看，不再只报一个总数
  const FAIL_ACTS = ['failed', 'backup_failed', 'missing', 'cover_failed',
    'cover_unsupported', 'lyric_missing', 'ai_failed', 'ai_unavailable'];
  const SUSPECT_ACTS = ['audio_mismatch', 'audio_uncertain', 'audio_no_audio', 'timeline_kept'];
  const results = t.results || [];
  const fails = results.filter(r => (r.actions || []).some(a => FAIL_ACTS.includes(a)));
  const suspects = results.filter(r => !(r.actions || []).some(a => FAIL_ACTS.includes(a))
    && (r.actions || []).some(a => SUSPECT_ACTS.includes(a)));
  const oks = results.filter(r => !(r.actions || []).some(a => FAIL_ACTS.includes(a) || SUSPECT_ACTS.includes(a)));
  const mode = state.taskFilter[t.id] || (fails.length ? 'fail' : (suspects.length ? 'suspect' : 'all'));
  const shown = mode === 'fail' ? fails : mode === 'ok' ? oks : mode === 'suspect' ? suspects : results;
  const resultHtml = results.length ? `
    <div class="task-results">
      <div class="tr-tabs">
        <button class="tr-tab ${mode === 'all' ? 'on' : ''}" data-tid="${escapeHtml(t.id)}" data-mode="all">全部 ${results.length}</button>
        <button class="tr-tab ${mode === 'ok' ? 'on' : ''}" data-tid="${escapeHtml(t.id)}" data-mode="ok">成功 ${oks.length}</button>
        <button class="tr-tab ${mode === 'suspect' ? 'on' : ''}" data-tid="${escapeHtml(t.id)}" data-mode="suspect">存疑 ${suspects.length}</button>
        <button class="tr-tab ${mode === 'fail' ? 'on' : ''}" data-tid="${escapeHtml(t.id)}" data-mode="fail">失败 ${fails.length}</button>
      </div>
      <div class="tr-list">
        ${shown.slice(-60).reverse().map(r => {
          const bad = (r.actions || []).some(a => FAIL_ACTS.includes(a));
          const warn = !bad && (r.actions || []).some(a => SUSPECT_ACTS.includes(a));
          const msg = (r.error || r.cover_fail || '').split('\n')[0]
            || (r.actions || []).map(actionText).join(' · ') || (bad ? '失败' : '完成');
          return `<div class="tr-item ${bad ? 'bad' : warn ? 'warn' : 'good'}">
            <span class="tr-dot"></span>
            <span class="tr-name">${escapeHtml(shortName(r.path))}</span>
            <span class="tr-msg">${escapeHtml(msg)}</span>
          </div>`;
        }).join('')}
      </div>
    </div>` : '';

  let actions = '';
  if (running) actions = `<button class="mini-btn" data-tid="${escapeHtml(t.id)}" data-act="pause">暂停</button><button class="mini-btn danger" data-tid="${escapeHtml(t.id)}" data-act="stop">终止</button>`;
  else if (paused) actions = `<button class="mini-btn" data-tid="${escapeHtml(t.id)}" data-act="resume">继续</button><button class="mini-btn danger" data-tid="${escapeHtml(t.id)}" data-act="stop">终止</button>`;
  else if (interrupted) actions = `<button class="mini-btn" data-tid="${escapeHtml(t.id)}" data-act="resume">继续</button><button class="mini-btn danger" data-tid="${escapeHtml(t.id)}" data-act="stop">终止</button>`;

  const delBtn = (finished || interrupted)
    ? `<button class="mini-btn danger" data-del="${escapeHtml(t.id)}" aria-label="删除记录">删除</button>` : '';
  const arrow = finished ? `<span class="collapse-arrow ${collapsed ? 'closed' : ''}">▾</span>` : '';

  return `
  <div class="task-card ${t.status} ${collapsed ? 'collapsed' : ''}">
    <div class="task-head" ${finished ? `data-toggle="${escapeHtml(t.id)}"` : ''}>
      <div class="task-title">
        <span class="spinner ${running ? '' : 'hidden'}"></span>
        <span>${escapeHtml(t.name)}</span>${stage}
        <span class="task-status">${statusLabel(t)}</span>
      </div>
      <div class="task-side">
        <div class="task-count">${t.done} / ${t.total}</div>
        ${delBtn}
        ${arrow}
      </div>
    </div>
    <div class="task-body">
      ${running || paused || interrupted ? `<div class="task-current">${escapeHtml(shortName(t.current))}</div>` : ''}
      <div class="task-track"><div class="task-bar" style="width:${pct}%"></div></div>
      ${chips}
      ${resultHtml}
    </div>
    <div class="task-actions">${actions}</div>
  </div>`;
}

async function controlTask(tid, act) {
  try {
    const resp = await fetch(`/api/task/${tid}/${act}`, { method: 'POST' });
    const data = await resp.json();
    if (!data.ok) { toast(data.error || '操作失败'); return; }
    const t = state.tasks.find(x => x.id === tid);
    if (act === 'pause') {
      if (t) { t.paused = true; t.status = 'paused'; }
      toast('已暂停，当前曲目处理完成后挂起');
    } else if (act === 'resume') {
      if (t) { t.paused = false; t.status = 'running'; }
      toast('已继续');
    } else if (act === 'stop') {
      toast('正在终止，当前曲目处理完成后停止');
    }
    renderTasks();
    startPoll();
  } catch (e) { toast('任务控制失败：' + e.message); }
}

async function deleteTask(tid) {
  try {
    const resp = await fetch(`/api/task/${tid}/delete`, { method: 'POST' });
    const data = await resp.json();
    if (!data.ok) { toast(data.error || '删除失败'); return; }
    state.collapsed.delete(tid);
    startPoll();
  } catch (e) { toast('删除记录失败：' + e.message); }
}

async function clearDoneTasks() {
  try {
    const resp = await fetch('/api/tasks/clear', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ all: false }),
    });
    const data = await resp.json();
    if (!data.ok) { toast('清空失败'); return; }
    state.collapsed.clear();
    startPoll();
  } catch (e) { toast('清空记录失败：' + e.message); }
}

function shortName(p) {
  return p ? p.split('/').pop().split('\\').pop() : '';
}

/* ============ 详情抽屉 ============ */
async function openSheet(path) {
  state.current = path;
  try {
    const resp = await fetch('/api/inspect', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    });
    const t = await resp.json();
    $('sheet-title').textContent = t.title || '未命名';
    $('sheet-artist').textContent = t.artist || '未知艺人';
    $('sheet-lyric').textContent = t.lyric || '暂无歌词';
    const cover = $('sheet-cover');
    cover.innerHTML = t.cover_base64 ? `<img src="${t.cover_base64}" alt="封面">` : '♪';
    $('sheet-chips').innerHTML = issueChips(t) + lyricFormatChip(t);
    renderSheetMeta(t);
    $('sheet-mask').classList.remove('hidden');
    $('sheet').classList.remove('hidden');
    lockBody(true);
  } catch (e) { toast('读取详情失败：' + e.message); }
}

function renderSheetMeta(t) {
  const fmtMeta = LYRIC_FORMAT_META[t.lyric_format] || LYRIC_FORMAT_META.empty;
  const items = [
    { label: '格式', value: (t.format || '未知').toUpperCase() },
    { label: '音质', value: fmtQuality(t) },
    { label: '时长', value: fmtDuration(t.duration) },
    { label: '大小', value: fmtSize(t.size) || '—' },
    { label: '歌词', value: fmtMeta.label + (t.time_lines ? `（${t.time_lines} 时间轴行）` : '') },
    { label: '歌词字数', value: t.line_count ? `${t.line_count} 行` : '—' },
    { label: '封面', value: t.has_cover ? (t.cover_size ? fmtSize(t.cover_size) : '已内嵌') : '无' },
  ];
  $('sheet-meta-grid').innerHTML = items.map(it => `
    <div class="meta-item">
      <div class="meta-item-label">${it.label}</div>
      <div class="meta-item-value">${escapeHtml(it.value)}</div>
    </div>`).join('');
}

function closeSheet() {
  $('sheet-mask').classList.add('hidden');
  $('sheet').classList.add('hidden');
  state.current = null;
  lockBody(false);
}

function sheetFixLyric() {
  if (!state.current) return;
  runFix([state.current], {
    fix_lyric: true, use_lrc: $('opt-lrc').checked,
    embed_cover: false, backup_fill: $('opt-backup').checked,
  }).then(ok => { if (ok) openSheet(state.current); });
}

function sheetEmbedCover() {
  if (!state.current) return;
  runFix([state.current], {
    fix_lyric: false, use_lrc: false,
    embed_cover: true, backup_fill: $('opt-backup').checked,
  }).then(ok => { if (ok) openSheet(state.current); });
}

function sheetBackup() {
  if (!state.current) return;
  runFix([state.current], {
    fix_lyric: true, use_lrc: false,
    embed_cover: true, backup_fill: true,
  }).then(ok => { if (ok) openSheet(state.current); });
}

function sheetPickCover() {
  if (!state.current) return;
  $('cover-file').click();
}

async function onCoverFileChange(e) {
  const file = e.target.files && e.target.files[0];
  e.target.value = '';
  if (!file || !state.current) return;
  const folder = $('folder-input').value.trim();
  const fd = new FormData();
  fd.append('path', state.current);
  fd.append('folder', folder);
  fd.append('file', file);
  try {
    const resp = await fetch('/api/cover/upload', { method: 'POST', body: fd });
    const data = await resp.json();
    if (data.ok) { toast('封面已嵌入'); openSheet(state.current); }
    else toast('封面写入失败：' + (data.error || '未知错误'));
  } catch (err) { toast('上传失败：' + err.message); }
}

/* ============ 单项修复下拉菜单 ============ */
function closeSingleMenu() {
  const menu = $('single-menu');
  if (!menu) return;
  menu.classList.add('hidden');
  $('btn-single').setAttribute('aria-expanded', 'false');
}

function bindSingleMenu() {
  const btn = $('btn-single');
  const menu = $('single-menu');
  if (!btn || !menu) return;
  btn.addEventListener('click', e => {
    e.stopPropagation();
    const open = menu.classList.toggle('hidden') === false;
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  menu.addEventListener('click', e => {
    const item = e.target.closest('button[data-act]');
    if (!item) return;
    closeSingleMenu();
    const act = item.dataset.act;
    if (act === 'scan-timeline') tlScan();
    else if (act === 'scan-asr') tlScanAsr();
    else if (act === 'lyric') batchFixLyric();
    else if (act === 'cover') batchEmbedCover();
    else if (act === 'dedup') batchDedup();
    else if (act === 'delete') batchDelete();
    else if (act === 'diag') diagOnline();
  });
  document.addEventListener('click', closeSingleMenu);
  document.addEventListener('scroll', closeSingleMenu, true);
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeSingleMenu(); });
}

/* 歌词修正：本地词与官方不符 → 换官方词；文本一致但轴乱 → 用官方时间轴重排 */
function batchAlign() {
  const paths = collectPaths().length ? collectPaths() : getVisible().map(t => t.path);
  if (!paths.length) { toast('请先勾选要处理的歌曲，或扫描文件夹后全选'); return; }
  return runFix(paths, {
    fix_lyric: true, retime: true, use_lrc: $('opt-lrc').checked,
    sync_lrc: true, embed_cover: false, backup_fill: false, audio_sync: true,
    asr_align: true, ai_align: true,
  });
}

/* ============ 事件绑定 ============ */
function bind() {
  // 历史任务记录（含成功/失败逐首明细）在进入页面时就要可见
  if (!state.tasks.length) startPoll();
  $('btn-scan').addEventListener('click', scanFolder);
  $('folder-input').addEventListener('keydown', e => { if (e.key === 'Enter') scanFolder(); });
  $('btn-browse').addEventListener('click', pickFolder);
  bindHistory();

  $('check-all').addEventListener('change', e => toggleAll(e.target.checked));
  $('filters').addEventListener('click', e => {
    const chip = e.target.closest('.filter-chip');
    if (!chip) return;
    state.filter = chip.dataset.filter;
    renderFilters(); renderList(); renderSelected();
  });

  $('search-input').addEventListener('input', e => {
    state.query = e.target.value;
    renderList(); renderSelected();
  });
  $('sort-select').addEventListener('change', e => {
    state.sort = e.target.value;
    renderList(); renderSelected();
  });

  // 三个动作：一键修复 / 单项修复（下拉）/ 歌词对齐
  $('btn-autofix').addEventListener('click', openAutofix);
  $('btn-align').addEventListener('click', batchAlign);
  $('btn-aialign').addEventListener('click', batchAiAlign);
  bindSingleMenu();

  $('sheet-close').addEventListener('click', closeSheet);
  $('sheet-mask').addEventListener('click', closeSheet);
  $('sheet-fix-lyric').addEventListener('click', sheetFixLyric);
  $('sheet-embed-cover').addEventListener('click', sheetEmbedCover);
  $('sheet-backup').addEventListener('click', sheetBackup);
  $('sheet-pick-cover').addEventListener('click', sheetPickCover);
  $('cover-file').addEventListener('change', onCoverFileChange);
  $('sheet-delete').addEventListener('click', sheetDelete);

  $('confirm-cancel').addEventListener('click', closeDeleteConfirm);
  $('confirm-mask').addEventListener('click', closeDeleteConfirm);
  $('confirm-ok').addEventListener('click', confirmDelete);

  $('autofix-cancel').addEventListener('click', closeAutofix);
  $('autofix-mask').addEventListener('click', closeAutofix);
  $('autofix-ok').addEventListener('click', confirmAutofix);

  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if (!$('autofix-dialog').classList.contains('hidden')) closeAutofix();
    else if (!$('confirm-dialog').classList.contains('hidden')) closeDeleteConfirm();
    else closeSheet();
  });
}

/* 暴露给原生返回键（安卓物理返回）关闭弹窗 */
window.closeAutofix = closeAutofix;
window.closeDeleteConfirm = closeDeleteConfirm;
window.closeSheet = closeSheet;

/* 顶部玻璃：记录实际高度供渐隐层定位，并按滚动位置淡入 */
function initScrollVeil() {
  const bar = document.querySelector('.topbar');
  const veil = $('scroll-veil');
  if (!bar || !veil) return;
  const sync = () => {
    document.documentElement.style.setProperty('--topbar-h', bar.offsetHeight + 'px');
    veil.classList.toggle('on', window.scrollY > 6);
  };
  sync();
  window.addEventListener('scroll', sync, { passive: true });
  window.addEventListener('resize', sync);
  if (window.ResizeObserver) new ResizeObserver(sync).observe(bar);
}

bind();
initScrollVeil();
render();

/* ============ 液态玻璃按压反馈（事件委托：动态渲染出来的按钮同样生效） ============
   规范：pointerdown 立刻进入按压缩放（.is-pressed），抬起后播放弹性回落（.is-releasing）。
   只用 transform / opacity 做动效；reduced-motion 下直接跳过回落动画。 */
(function initGlassPress() {
  const SEL = '.btn, .mini-btn, .icon-btn, .filter-chip, .tr-tab, .menu button, .history-item, .history-clear';
  const reduced = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : { matches: false };
  let pressed = null;
  const release = (el) => {
    if (!el) return;
    el.classList.remove('is-pressed');
    if (reduced.matches) return;
    el.classList.remove('is-releasing');
    void el.offsetWidth;           // 强制回流，连点也能重放弹簧动画
    el.classList.add('is-releasing');
    setTimeout(() => el.classList.remove('is-releasing'), 420);
  };
  document.addEventListener('pointerdown', (e) => {
    if (e.button !== undefined && e.button !== 0) return;
    const el = e.target && e.target.closest ? e.target.closest(SEL) : null;
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return;
    pressed = el;
    el.classList.remove('is-releasing');
    el.classList.add('is-pressed');
  }, { passive: true });
  const up = () => { if (!pressed) return; const el = pressed; pressed = null; release(el); };
  document.addEventListener('pointerup', up, { passive: true });
  document.addEventListener('pointercancel', up, { passive: true });
})();
