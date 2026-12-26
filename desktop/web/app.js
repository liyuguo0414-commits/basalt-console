'use strict';

const $ = (id) => document.getElementById(id);
const fmt = (n, d = 0) => (n === null || n === undefined || Number.isNaN(n)) ? '—' : Number(n).toLocaleString('en-US', { maximumFractionDigits: d, minimumFractionDigits: d });
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

function fmtUptime(sec) {
  if (!sec && sec !== 0) return '—';
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return s + ' 秒';
  const m = Math.floor(s / 60);
  if (m < 60) return m + ' 分钟';
  return Math.floor(m / 60) + ' 小时 ' + (m % 60) + ' 分';
}

let STATE = null;
let BASELINE = null;      // settings as last loaded from disk
let DIRTY = false;
let PICKED_PACK = null;   // pack the user clicked in the list
let LOAD_START = 0;       // 正在加载/重启时的起始时间戳
let REFRESHING = false;   // /api/state 请求去重，避免慢响应时堆积
let PENDING_FORCE = false; // 去重期间收到的强制刷新，等本轮结束后补一次
let LOAD_BUSY = null;     // 'load' / 'unload'：手动加载或卸载进行中
let jobTimer = null;

/* ---------------------------------------------------------------- transport */
async function api(path, body) {
  const opt = body === undefined ? {} : { method: 'POST', body: JSON.stringify(body), headers: { 'content-type': 'application/json' } };
  const r = await fetch(path, opt);
  const d = await r.json().catch(() => ({}));
  if (!r.ok && d && d.error) throw new Error(d.error.split('\n')[0]);
  return d;
}

function toast(text, kind = '', sub = '') {
  const box = $('toasts');
  // 同样的提示不要叠成一摞：连点时只保留最新一条
  [...box.children].forEach(c => {
    if (c.firstChild && c.firstChild.textContent === text) c.remove();
  });
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.innerHTML = `<div>${text}</div>${sub ? `<em>${sub}</em>` : ''}`;
  box.appendChild(el);
  setTimeout(() => el.remove(), 5200);
}

/* ------------------------------------------------------------------- render */
function sizeText(kb) {
  const gb = kb / 1048576;
  return gb >= 1 ? gb.toFixed(1) + ' GB' : Math.round(kb / 1024) + ' MB';
}

function renderPills(s) {
  const srv = s.server || {};
  const pill = $('pillState');
  if (srv.online && srv.loaded) { pill.dataset.s = 'ok'; pill.lastChild.textContent = '已加载'; }
  else if (srv.online && srv.loading) { pill.dataset.s = 'load'; pill.lastChild.textContent = '加载中'; }
  else if (srv.online && !srv.loaded) { pill.dataset.s = 'load'; pill.lastChild.textContent = '未加载'; }
  else { pill.dataset.s = 'off'; pill.lastChild.textContent = '离线'; }
  $('pillModel').textContent = srv.model || s.settings.alias;
  const ctx = (srv.tokens && srv.tokens.native) || s.settings.context;
  $('pillCtx').textContent = (ctx >= 1048576 ? (ctx / 1048576).toFixed(0) + 'M' : Math.round(ctx / 1024) + 'K') + ' ctx';
  const gpu = srv.gpu;
  $('pillVram').textContent = gpu ? `${(gpu.used_mib / 1024).toFixed(1)}/${(gpu.total_mib / 1024).toFixed(0)} GB` : '显存 —';
  $('engineLine').textContent = srv.online
    ? `引擎 ${srv.model || '?'} · 端口 ${srv.port} · 已运行 ${fmtUptime(srv.uptimeS)}`
    : `引擎未运行（端口 ${s.settings.port}）`;
  $('logPath').textContent = srv.online ? 'H:\\basalt\\serve_run.log'
    : 'H:\\basalt\\serve_run.log · 引擎未运行，显示上一次的日志';
}

function renderPacks(s) {
  const box = $('packs');
  box.innerHTML = '';
  if (!s.packs.length) {
    box.innerHTML = '<div class="hint">models 目录里没有 .basalt 文件</div>';
    return;
  }
  const active = s.settings.pack;
  if (!PICKED_PACK) PICKED_PACK = active || s.packs[0].file;
  s.packs.forEach(p => {
    const el = document.createElement('div');
    el.className = 'pack';
    el.dataset.sel = p.file === PICKED_PACK ? '1' : '0';
    const liveTag = (p.file === active && s.server.loaded) ? '<span class="tag2 live">运行中</span>' : '';
    el.innerHTML = `
      <div class="packName">${p.file.replace(/\.basalt$/, '')}</div>
      <div class="packMeta">
        <span class="tag2">${p.quant}</span>
        <span class="tag2">${p.sizeGb} GB</span>
        ${liveTag}
      </div>`;
    el.onclick = () => { PICKED_PACK = p.file; renderPacks(STATE); checkDirty(); updateLoadBar(); };
    box.appendChild(el);
  });
  updateLoadBar();
}

function updateLoadBar() {
  if (!STATE) return;
  const s = STATE, active = s.settings.pack;
  const picked = PICKED_PACK;
  const same = picked === active;
  const btn = $('btnLoad');
  if (LOAD_BUSY) btn.textContent = LOAD_BUSY === 'unload' ? '卸载中…' : '加载中…';
  else if (!s.server.online) btn.textContent = same ? '启动引擎' : '切换并重启';
  else if (same && s.server.loaded) btn.textContent = '卸载模型';
  else if (same) btn.textContent = '加载模型';
  else btn.textContent = '切换并重启';
  const name = (picked || '').replace(/\.basalt$/, '');
  if (!s.server.online && same) {
    $('loadInfo').innerHTML = `引擎进程没在跑。<b>启动引擎</b> 会拉起 basalt.exe，按当前配置加载 <b>${name}</b>。`;
  } else if (same && s.server.loaded) {
    $('loadInfo').innerHTML = `<b>${name}</b> 正在运行${s.server.vision ? '，视觉已开' : ''}。卸载只释放显存，进程保留。`;
  } else if (same) {
    $('loadInfo').innerHTML = `<b>${name}</b> 未加载，点“加载”立即载入（约 30–60 秒）。`;
  } else {
    $('loadInfo').innerHTML = `切换到 <b>${name}</b> 需要重启引擎，约 40–90 秒，期间 Codex 会暂时连不上。`;
  }
  const op = s.lastop;
  if (op && op.text) {
    const line = document.createElement('div');
    line.className = 'lastOp ' + (op.ok ? 'ok' : 'bad');
    line.textContent = (op.ok ? '✓ ' : '✕ ') + op.text;
    $('loadInfo').appendChild(line);
  }
  const stopBtn = $('btnStop');
  if (stopBtn) stopBtn.hidden = !s.server.online;
  // 卸载成功却又变回已加载：是 Codex 的请求把它拉回来的，说清楚并给出出路
  if (s.server.online && s.server.loaded && op && op.action === 'unload' && op.ok) {
    const warn = document.createElement('div');
    warn.className = 'lastOp warn';
    warn.textContent = '↑ 卸载后被 Codex 的请求自动加载回来了；要真的空出显存，点「停止引擎」';
    $('loadInfo').appendChild(warn);
  }
}

function renderMetrics(s) {
  const srv = s.server || {}, t = srv.timings || {}, live = s.live || {};
  // 引擎只有「上一轮请求跑完」才更新 last_timings；生成中优先用 /metrics 的实时速度，
  // 否则长请求期间数字会一直冻着，看起来像坏了。
  const running = !!(live.state && live.state !== 'idle');
  const decLive = running && typeof live.tok_s === 'number' && live.tok_s > 0;
  const decVal = decLive ? live.tok_s : t.predicted_per_second;
  const preVal = (running && live.prefill_tok_s) ? live.prefill_tok_s : t.prompt_per_second;
  $('mDec').textContent = decVal ? (decLive ? Math.round(decVal) : decVal.toFixed(1)) : '—';
  $('mDec').classList.toggle('liveNum', decLive);
  $('mPre').textContent = preVal ? Math.round(preVal).toLocaleString() : '—';
  $('mPre').classList.toggle('liveNum', running && !!live.prefill_tok_s);
  const decSub = $('mDecSub'), preSub = $('mPreSub');
  if (decSub) {
    if (decLive) decSub.textContent = `实时 · 已生成 ${Math.round(live.generated || 0)} tok`;
    else if (t.at) decSub.textContent = `上轮 · ${fmtAgoShort(t.at)}`;
    else decSub.textContent = 'tok/s，上一轮请求';
  }
  if (preSub) {
    if (running && live.prefill_tok_s) preSub.textContent = '实时 · 本轮预填';
    else if (running && live.phase === 'prefill') preSub.textContent = '实时 · 正在预填充';
    else if (t.at) preSub.textContent = `上轮 · ${fmtAgoShort(t.at)}`;
    else preSub.textContent = 'tok/s，上一轮请求';
  }
  const gpu = srv.gpu;
  if (gpu && gpu.used_mib) {
    $('mVram').textContent = `${(gpu.used_mib / 1024).toFixed(1)} / ${(gpu.total_mib / 1024).toFixed(0)} GB`;
    $('mVramBar').style.width = Math.min(100, (gpu.used_mib / gpu.total_mib) * 100) + '%';
    const bits = [];
    if (gpu.temp_c !== undefined && gpu.temp_c !== null) bits.push(`${gpu.temp_c}°C`);
    if (gpu.util_pct !== undefined && gpu.util_pct !== null) bits.push(`占用 ${gpu.util_pct}%`);
    if (gpu.power_w) bits.push(`${Math.round(gpu.power_w)} W`);
    $('mVramSub').textContent = bits.length ? 'GPU ' + bits.join(' · ') : 'GPU';
  } else {
    $('mVram').textContent = '—'; $('mVramBar').style.width = '0'; $('mVramSub').textContent = 'GPU 未检测到';
  }

  const ram = srv.ram;
  if (ram) {
    const pct = Math.min(100, (ram.used_gib / ram.total_gib) * 100);
    $('mRam').textContent = `${ram.used_gib.toFixed(1)} / ${ram.total_gib.toFixed(0)} GB`;
    $('mRamBar').style.width = pct + '%';
    $('mRamSub').textContent = `已用 ${pct.toFixed(0)}% · 剩 ${(ram.total_gib - ram.used_gib).toFixed(1)} GB`;
  } else {
    $('mRam').textContent = '—'; $('mRamBar').style.width = '0'; $('mRamSub').textContent = '—';
  }

  const cpu = srv.cpu || {};
  if (cpu.pct !== undefined && cpu.pct !== null) {
    $('mCpu').textContent = `${cpu.pct}%`;
    $('mCpuBar').style.width = Math.min(100, cpu.pct) + '%';
    let temp = '温度不可读';
    if (cpu.temp_c !== undefined && cpu.temp_c !== null) {
      temp = cpu.temp_src === 'acpi' ? `主板 ${cpu.temp_c}°C` : `封装 ${cpu.temp_c}°C`;
    }
    $('mCpuSub').textContent = `${temp}${cpu.cores ? ' · ' + cpu.cores + ' 线程' : ''}`;
    $('mCpuSub').title = cpu.temp_src === 'igame'
      ? 'CPU 封装温度，取自自在星球（iGame Center）的实时传感器'
      : (cpu.temp_src === 'package'
        ? '来自 LibreHardwareMonitor 的 CPU Package 传感器'
        : 'ACPI 热区只能读到主板/环境温度，CPU 封装温度需要驱动级读取');
  } else {
    $('mCpu').textContent = '—'; $('mCpuBar').style.width = '0'; $('mCpuSub').textContent = '—';
  }
  if (LOAD_START) {
    $('mUp').textContent = '加载 ' + Math.round((Date.now() - LOAD_START) / 1000) + 's';
    $('mReq').textContent = '正在载入权重';
  } else {
    $('mUp').textContent = (srv.uptimeS === undefined || srv.uptimeS === null) ? '—' : fmtUptime(srv.uptimeS);
    $('mReq').textContent = srv.requests !== undefined ? `${srv.requests} 次请求` : '—';
  }
}

/* --------------------------------------------------------------------- form */
function formValues() {
  return {
    pack: PICKED_PACK,
    context: Number($('ctx').value),
    effort: ($('effortSeg').querySelector('[data-on="1"]') || {}).dataset?.v || 'high',
    reasoningBudget: Number($('budget').value || 0),
    maxRunning: Number($('maxRunning').value || 1),
    kv: $('kv').value,
    vision: $('vision').value,
    idleUnloadSeconds: Number($('idle').value),
    port: Number($('port').value),
    alias: $('alias').value.trim(),
    lazy: $('lazy').checked,
    temperature: $('temperature').value.trim() || null,
    topP: $('topP').value.trim() || null,
    topK: $('topK').value.trim() || null,
    answerRoom: $('answerRoom').value.trim() || null,
    minFreeVram: $('minFreeVram').value.trim() || null,
    vramReserve: $('vramReserve').value === '' ? null : Number($('vramReserve').value),
    ramReserve: $('ramReserve').value === '' ? null : Number($('ramReserve').value),
    spec: $('spec').value === '' ? null : Number($('spec').value),
    drafter: $('drafter').value || null,
    gpu: $('gpu').value.trim() || '0',
    gpuMode: $('gpuMode').value || null,
    gpuShare: $('gpuShare').value.trim() || null,
    kvPool: $('kvPool').value.trim() || null,
    promptCache: $('promptCache').value.trim() || null,
    convCache: $('convCache').value.trim() || null,
  };
}

function ctxText(v) {
  return v >= 1048576 ? (v / 1048576).toFixed(v % 1048576 ? 1 : 0) + 'M' : Math.round(v / 1024) + 'K';
}

function paintCtx(v) {
  $('ctxOut').textContent = ctxText(v);
  const pct = ((v - 4096) / (1048576 - 4096)) * 100;
  $('ctx').style.setProperty('--fill', pct + '%');
  [...$('ctxChips').children].forEach(b => b.dataset.on = Number(b.dataset.v) === v ? '1' : '0');
  const kvGb = v / 1024 * 12.8 / 1024;
  const warn = kvGb > 8 ? ' · 会明显挤占专家缓存' : '';
  $('ctxNote').textContent = `KV 预算约 ${kvGb.toFixed(1)} GB（int8 实测 12.8 MiB / 1K）。总显存 16 GB，权重约 12.9 GB。${warn}`;
}

function fillForm(s) {
  const t = s.settings;
  PICKED_PACK = t.pack;
  $('ctx').value = t.context;
  paintCtx(t.context);
  [...$('effortSeg').children].forEach(b => b.dataset.on = b.dataset.v === t.effort ? '1' : '0');
  $('effortTag').textContent = t.effort;
  $('budget').value = t.reasoningBudget || 0;
  {
    const el = $('maxRunning');
    const sv = String(t.maxRunning || 1);
    if (![...el.options].some(o => o.value === sv)) {
      const o = document.createElement('option');
      o.value = sv; o.textContent = sv + '（当前配置）';
      el.appendChild(o);
    }
    el.value = sv;
  }
  $('kv').value = t.kv;
  $('vision').value = t.vision;
  for (const [id, v] of [['vramReserve', t.vramReserve], ['ramReserve', t.ramReserve]]) {
    const el = $(id);
    const sv = v === null || v === undefined || v === '' ? '' : String(v);
    if (![...el.options].some(o => o.value === sv)) {
      const o = document.createElement('option');
      o.value = sv; o.textContent = sv === '' ? '默认（不写该项）' : sv + ' MiB（当前配置）';
      el.appendChild(o);
    }
    el.value = sv;
  }
  $('idle').value = String(t.idleUnloadSeconds);
  if (!$('idle').value) {                      // arbitrary value: add an option
    const o = document.createElement('option');
    o.value = String(t.idleUnloadSeconds); o.textContent = t.idleUnloadSeconds / 60 + ' 分钟';
    $('idle').appendChild(o); $('idle').value = o.value;
  }
  $('port').value = t.port;
  $('alias').value = t.alias;
  $('lazy').checked = !!t.lazy;
  {
    const el = $('spec');
    const sv = t.spec === null || t.spec === undefined || t.spec === '' ? '' : String(t.spec);
    if (![...el.options].some(o => o.value === sv)) {
      const o = document.createElement('option');
      o.value = sv; o.textContent = sv === '' ? '默认（由包内 drafter 决定）' : sv + '（当前配置）';
      el.appendChild(o);
    }
    el.value = sv;
  }
  for (const [id, v] of [['drafter', t.drafter], ['gpuMode', t.gpuMode]]) {
    const el = $(id);
    const sv = v === null || v === undefined ? '' : String(v);
    if (![...el.options].some(o => o.value === sv)) {
      const o = document.createElement('option');
      o.value = sv; o.textContent = sv === '' ? '默认' : sv + '（当前配置）';
      el.appendChild(o);
    }
    el.value = sv;
  }
  $('gpu').value = t.gpu || '0';
  for (const [id, v] of [['gpuShare', t.gpuShare], ['kvPool', t.kvPool], ['promptCache', t.promptCache], ['convCache', t.convCache]]) {
    $(id).value = v === null || v === undefined ? '' : v;
  }
  for (const k of ['temperature', 'topP', 'topK', 'answerRoom', 'minFreeVram']) {
    $(k).value = t[k] === null || t[k] === undefined ? '' : t[k];
  }
  BASELINE = JSON.stringify(t);
  setDirty(false);
  renderPacks(s);
}

function setDirty(d) {
  DIRTY = d;
  $('dirtyNote').textContent = d ? '有未保存的修改' : '没有未保存的修改';
  $('dirtyNote').dataset.d = d ? '1' : '0';
  $('btnDiscard').disabled = !d;
  $('btnSaveOnly').disabled = !d && false;
  $('btnApply').classList.toggle('primary', true);
}

function checkDirty() {
  if (!BASELINE) return;
  setDirty(JSON.stringify(formValues()) !== BASELINE);
}

/* ------------------------------------------------------------------ refresh */
async function refresh(force = false) {
  // 上一轮还没回来就跳过：接口偶发变慢时不会越堆越多，反而更卡
  if (REFRESHING) { if (force) PENDING_FORCE = true; return; }
  REFRESHING = true;
  try {
    let s;
    try { s = await api('/api/state'); }
    catch (e) { $('engineLine').textContent = '控制台后端未响应：' + e.message; return; }
    STATE = s;
    renderPills(s);
    renderMetrics(s);
    if (force || !DIRTY) fillForm(s);
    else { renderPacks(s); }
    renderBanner(s);
  } finally {
    REFRESHING = false;
    if (PENDING_FORCE) { PENDING_FORCE = false; refresh(true); }
  }
}

function renderBanner(s) {
  const b = $('banner');
  const crit = (s.warnings || []).filter(w => /404|不一致|不一致|只保留/.test(w));
  if (!crit.length) { b.hidden = true; return; }
  b.hidden = false;
  b.innerHTML = `<span>⚠ ${crit[0]}</span><button class="btn tiny">一键修复</button>`;
  b.querySelector('button').onclick = () => runRepair();
}

/* --------------------------------------------------------------------- jobs */
function openConsole(title, sub) {
  $('consoleTitle').textContent = title;
  $('consoleSub').textContent = sub || '';
  $('consoleOut').textContent = '';
  $('consoleState').textContent = '运行中…';
  $('consoleModal').hidden = false;
  return {
    push(line) {
      const pre = $('consoleOut');
      pre.textContent += (pre.textContent ? '\n' : '') + line;
      pre.scrollTop = pre.scrollHeight;
    },
    set(lines) {
      const pre = $('consoleOut');
      pre.textContent = lines.join('\n');
      pre.scrollTop = pre.scrollHeight;
    },
    state(t) { $('consoleState').textContent = t; }
  };
}

// 后台任务用的空控制台：不弹日志窗口，进度只显示在顶部指标条 / toast 里。
function quietConsole() {
  return { push() {}, set() {}, state() {} };
}

function jobTail(j) {
  const lines = (j && j.lines) || [];
  return lines.slice(-2).join(' ').slice(-180);
}

async function watchJob(id, cons, onDone) {
  if (jobTimer) clearInterval(jobTimer);
  LOAD_START = Date.now();
  let seen = 0, running = true;
  const tick = async () => {
    try {
      const j = await api('/api/job?id=' + encodeURIComponent(id));
      if (!j || j.error) return;
      const lines = j.lines || [];
      if (lines.length !== seen) { cons.set(lines); seen = lines.length; }
      if (!j.running) {
        running = false;
        clearInterval(jobTimer); jobTimer = null;
        LOAD_START = 0;
        cons.state('结束，退出码 ' + j.code);
        if (onDone) onDone(j);
        refresh(true);
      }
    } catch (e) { /* keep polling */ }
  };
  jobTimer = setInterval(tick, 700);
  tick();
}

/* ------------------------------------------------------------------- actions */
async function saveOnly() {
  try {
    const d = await api('/api/save', formValues());
    toast('配置已保存', 'ok', (d.notes || []).join('；'));
    await refresh(true);
  } catch (e) { toast('保存失败', 'bad', e.message); }
}

async function applyAll() {
  try {
    const d = await api('/api/apply', formValues());
    toast('配置已写入，正在加载模型', '', '约 40–90 秒，完成后 Codex 才可用');
    watchJob(d.job, quietConsole(), (j) => {
      if (j.code === 0) {
        const sec = j.result && j.result.seconds;
        toast('引擎就绪', 'ok', sec ? `加载耗时 ${sec} 秒` : '');
      } else {
        toast('重启失败', 'bad', jobTail(j) || '看引擎日志末尾的错误行');
      }
    });
  } catch (e) { toast('应用失败', 'bad', e.message); }
}

async function restartEngine() {
  try {
    const d = await api('/api/restart', {});
    toast('正在重启引擎', '', '保持现有配置，只重新加载权重');
    watchJob(d.job, quietConsole(), (j) => {
      if (j.code === 0) toast('引擎已重启', 'ok');
      else toast('重启失败', 'bad', jobTail(j) || '看引擎日志末尾的错误行');
    });
  } catch (e) { toast('重启失败', 'bad', e.message); }
}

async function loadOrUnload() {
  if (!STATE) return;
  const same = PICKED_PACK === STATE.settings.pack;
  if (!same) { applyAll(); return; }
  if (!STATE.server.online) { restartEngine(); return; }
  const wantUnload = STATE.server.loaded;
  const btn = $('btnLoad');
  btn.disabled = true;
  LOAD_BUSY = wantUnload ? 'unload' : 'load';
  updateLoadBar();
  try {
    const d = await api(wantUnload ? '/api/unload' : '/api/load', {});
    const vram = (d.vram_before !== null && d.vram_before !== undefined && d.vram_after !== null && d.vram_after !== undefined)
      ? `显存 ${(d.vram_before / 1024).toFixed(1)} → ${(d.vram_after / 1024).toFixed(1)} GB` : '';
    if (d.ok) {
      toast(wantUnload ? '模型已卸载，显存已释放' : '模型已加载', 'ok', vram);
    } else if (/正在生成|busy|409/.test(d.error || '')) {
      toast('卸载没生效', 'bad', 'Codex 正在生成，等这一轮结束再试；或直接点「停止引擎」');
    } else {
      toast(wantUnload ? '卸载没生效' : '加载失败', 'bad', d.error || '引擎状态没有变化');
    }
    await refresh(true);
    // 卸载后复查一次：Codex 若正好有请求，引擎会立刻 auto-load 回来，别让面板骗人
    if (d.ok && wantUnload) {
      setTimeout(async () => {
        try {
          const st = await api('/api/state');
          if (st.server && st.server.loaded) {
            toast('刚卸载又被自动加载了', 'bad', 'Codex 有请求在排队，关掉对话再卸载，或点「停止引擎」');
          }
          STATE = st; renderPills(st); renderMetrics(st); updateLoadBar();
        } catch (e) { /* ignore */ }
      }, 3000);
    }
  } catch (e) { toast('操作失败', 'bad', e.message); }
  finally { btn.disabled = false; LOAD_BUSY = null; updateLoadBar(); }
}

async function stopEngine() {
  const btn = $('btnStop');
  btn.disabled = true;
  btn.textContent = '停止中…';
  try {
    const d = await api('/api/stop', {});
    const vram = (d.vram_before !== null && d.vram_before !== undefined && d.vram_after !== null && d.vram_after !== undefined)
      ? `显存 ${(d.vram_before / 1024).toFixed(1)} → ${(d.vram_after / 1024).toFixed(1)} GB` : '';
    if (d.ok) toast('引擎已停止，显存已空出', 'ok', vram);
    else toast('停止失败', 'bad', d.error || '');
    await refresh(true);
  } catch (e) { toast('停止失败', 'bad', e.message); }
  finally { btn.disabled = false; btn.textContent = '停止引擎'; }
}

async function runTest() {
  try {
    const d = await api('/api/test', {});
    const cons = openConsole('链路测试', '直接向引擎发一条 /v1/responses 请求');
    watchJob(d.job, cons, (j) => toast(j.code === 0 ? '链路正常' : '链路异常', j.code === 0 ? 'ok' : 'bad', ''));
  } catch (e) { toast('测试失败', 'bad', e.message); }
}

async function runRepair() {
  try {
    const d = await api('/api/repair', {});
    const cons = openConsole('一键修复', '重写配置 → 必要时启动引擎 → 一致性核对');
    watchJob(d.job, cons, (j) => {
      if (j.code === 0) toast('修复完成，一致性通过', 'ok', '重启 Codex 桌面端后生效');
      else if (j.code === 2) toast('已修复，但仍有差异', '', '看控制台里的条目');
      else toast('修复失败', 'bad', '见控制台输出');
    });
  } catch (e) { toast('修复失败', 'bad', e.message); }
}

/* ----------------------------------------------------------------- benchmark */
function benchModal() {
  $('benchModal').hidden = false;
  const modes = document.querySelectorAll('input[name=bmode]');
  modes.forEach(m => m.onchange = () => {
    const on = document.querySelector('input[name=bmode]:checked').value;
    $('benchDepths').disabled = on !== 'custom';
    $('benchDepths').value = on === 'quick' ? '16384' : on === 'full' ? '16384,32768,65536,131072' : on === 'custom' ? ($('benchDepths').value || '8192,32768') : '';
  });
  $('benchDepths').disabled = true;
}

async function startBench() {
  const mode = document.querySelector('input[name=bmode]:checked').value;
  const depths = mode === 'quick' ? '16384' : mode === 'full' ? '16384,32768,65536,131072' : $('benchDepths').value.trim();
  const body = { mode, depths, extra: $('benchExtra').value.trim(), reload: $('benchReload').checked };
  $('benchModal').hidden = true;
  try {
    const d = await api('/api/bench', body);
    const cons = openConsole('Benchmark', '卸载服务模型 → basalt-bench → 恢复');
    watchJob(d.job, cons, (j) => {
      if (j.code === 0) toast('Benchmark 完成', 'ok', j.result && j.result.file ? '结果已存盘' : '');
      else toast('Benchmark 退出码 ' + j.code, 'bad', '看控制台输出');
    });
  } catch (e) { toast('启动失败', 'bad', e.message); }
}

/* ------------------------------------------------------------------- backups */
async function showBackups() {
  $('backupModal').hidden = false;
  const box = $('backups');
  box.textContent = '加载中…';
  try {
    const d = await api('/api/backups');
    box.innerHTML = '';
    if (!d.backups.length) { box.innerHTML = '<div class="hint">还没有备份</div>'; return; }
    d.backups.forEach(b => {
      const row = document.createElement('div');
      row.className = 'backupRow';
      row.innerHTML = `<span>${b}</span><span class="grow"></span><button class="btn ghost">还原</button>`;
      row.querySelector('button').onclick = async () => {
        if (!confirm('用这份备份覆盖当前配置？')) return;
        const r = await api('/api/restore', { name: b });
        toast(r.ok ? '已还原 ' + (r.restored || []).length + ' 个文件' : '还原失败', r.ok ? 'ok' : 'bad',
          r.ok ? '需要重启引擎才生效' : r.error);
        refresh(true);
      };
      box.appendChild(row);
    });
  } catch (e) { box.textContent = '读取失败：' + e.message; }
}

/* ---------------------------------------------------------------------- logs */
let logTimer = null;
async function pollLog() {
  if (!$('logFollow').checked) return;
  try {
    const d = await api('/api/log?n=160');
    const pre = $('log');
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24;
    const skip = /^\[server\] (legend|engine log:|auto |warning: \/v1\/responses ignores)/;
    const lines = d.lines.filter(l => !skip.test(l));
    pre.innerHTML = lines.map(l => {
      const esc = l.replace(/&/g, '&amp;').replace(/</g, '&lt;');
      const cls = /\b(error|failed|refus|traceback|exception)\b/i.test(l) ? 'er'
        : /\bwarn/i.test(l) ? 'wr'
          : /loaded|ready/i.test(l) ? 'ok' : '';
      return cls ? `<span class="${cls}">${esc}</span>` : esc;
    }).join('\n');
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  } catch (e) { /* ignore */ }
}

/* ---------------------------------------------------------------------- wire */
function wire() {
  $('ctx').oninput = (e) => { paintCtx(Number(e.target.value)); checkDirty(); };
  [...$('ctxChips').children].forEach(b => b.onclick = () => {
    $('ctx').value = b.dataset.v; paintCtx(Number(b.dataset.v)); checkDirty();
  });
  [...$('effortSeg').children].forEach(b => b.onclick = () => {
    [...$('effortSeg').children].forEach(x => x.dataset.on = '0');
    b.dataset.on = '1'; $('effortTag').textContent = b.dataset.v; checkDirty();
  });
  ['budget', 'maxRunning', 'kv', 'vision', 'idle', 'port', 'alias', 'lazy', 'temperature', 'topP', 'topK', 'answerRoom', 'minFreeVram', 'vramReserve', 'ramReserve', 'spec', 'drafter', 'gpu', 'gpuMode', 'gpuShare', 'kvPool', 'promptCache', 'convCache']
    .forEach(id => { const el = $(id); el.oninput = checkDirty; el.onchange = checkDirty; });

  $('btnSaveOnly').onclick = saveOnly;
  $('btnApply').onclick = applyAll;
  $('btnDiscard').onclick = () => refresh(true);
  $('btnLoad').onclick = loadOrUnload;
  $('btnStop').onclick = stopEngine;
  $('btnTest').onclick = runTest;
  $('btnRepair').onclick = runRepair;
  $('btnBench').onclick = benchModal;
  $('benchStart').onclick = startBench;
  $('btnDashboard').onclick = async () => {
    try {
      const d = await api('/api/open', { what: 'dashboard' });
      if (!d.ok) toast('仪表盘打不开', 'bad', d.error || '');
    } catch (e) { toast('仪表盘打不开', 'bad', e.message); }
  };
  $('btnFolder').onclick = () => api('/api/open', { what: 'models' });
  const openDsh = async () => {
    toast('正在打开 DSH…', '', '没在运行会自动启动，约 5 秒');
    try {
      const d = await api('/api/open', { what: 'dsh' });
      if (d.ok) toast('已打开 DSH 对话', 'ok', '默认模型：Basalt 上的 gpt-6.2-sol');
      else toast('DSH 打开失败', 'bad', d.error || '');
    } catch (e) { toast('DSH 打开失败', 'bad', e.message); }
  };
  $('btnDsh').onclick = openDsh;
  if ($('btnDshQuick')) $('btnDshQuick').onclick = openDsh;
  $('btnCodex').onclick = () => api('/api/open', { what: 'codex' });
  $('btnMonitor').onclick = async () => {
    try {
      const d = await api('/api/open', { what: 'monitor' });
      if (!d.ok) toast('监控页打不开', 'bad', d.error || '');
    } catch (e) { toast('监控页打不开', 'bad', e.message); }
  };
  $('btnBenchResults').onclick = () => api('/api/open', { what: 'bench' });
  $('btnCfg').onclick = () => api('/api/open', { what: 'config' });
  $('btnBackups').onclick = showBackups;
  $('btnRefresh').onclick = () => refresh(true);
  $('btnLogRefresh').onclick = pollLog;
  $('btnConsoleCopy').onclick = async () => {
    try { await navigator.clipboard.writeText($('consoleOut').textContent); toast('已复制'); }
    catch { toast('复制失败'); }
  };

  document.querySelectorAll('[data-close]').forEach(b => b.onclick = (e) => e.target.closest('.modal').hidden = true);
  document.querySelectorAll('.modal').forEach(m => m.onclick = (e) => { if (e.target === m) m.hidden = true; });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') document.querySelectorAll('.modal').forEach(m => m.hidden = true);
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); DIRTY ? applyAll() : saveOnly(); }
  });

  $('btnRestart') && ($('btnRestart').onclick = restartEngine);
  $('btnSessRefresh') && ($('btnSessRefresh').onclick = () => loadSessions(true));
}

/* ------------------------------------------------------------ codex sessions */
const esc0 = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

function fmtAgoShort(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return Math.round(s) + ' 秒前';
  if (s < 3600) return Math.round(s / 60) + ' 分钟前';
  if (s < 86400) return Math.round(s / 3600) + ' 小时前';
  return Math.round(s / 86400) + ' 天前';
}

function fmtAgo(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return '刚刚';
  if (s < 3600) return Math.round(s / 60) + ' 分钟前';
  if (s < 86400) return Math.round(s / 3600) + ' 小时前';
  return Math.round(s / 86400) + ' 天前';
}

function fmtTok(n) {
  if (!n) return '0';
  if (n >= 1000000) return (n / 1000000).toFixed(2) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(n >= 100000 ? 0 : 1) + 'k';
  return String(n);
}

async function loadSessions(force) {
  const box = $('sessList');
  if (!box) return;
  try {
    const d = await api('/api/codex' + (force ? '?t=' + Date.now() : ''));
    const rows = d.sessions || [];
    if (!rows.length) { box.innerHTML = '<div class="sessEmpty">当前没有未归档的 Codex 会话</div>'; return; }
    const eng = d.engine || {};
    const engWin = eng.effective || 0;
    const stale = [];                 // 窗口被创建时定格、与引擎当前不一致的会话
    box.innerHTML = rows.map(s => {
      const win = s.window || 0;
      const pct = win ? Math.min(100, s.used / win * 100) : 0;
      const cls = (s.live ? 'live ' : '') + (pct >= 85 ? 'hot' : (pct >= 65 ? 'warn' : ''));
      const dir = (s.cwd || '').split(/[\\/]/).filter(Boolean).pop() || '';
      const tag = s.live ? '<span class="sessTag on">正在跑</span>' : '';
      const meta = [dir, s.model || '', fmtAgo(s.updated)].filter(Boolean).join(' · ');
      const tip = `${esc0(s.cwd)}${s.model ? '｜模型 ' + s.model : ''}${s.total ? '｜累计 ' + fmtTok(s.total) + ' tokens' : ''}`;
      if (win && engWin && Math.abs(win - engWin) > engWin * 0.02) stale.push(win);
      return `<div class="sessRow ${cls}" title="${tip}">
        <div class="t">${tag}${esc0(s.title)}<small>${esc0(meta)}</small></div>
        <div class="bar2"><i style="width:${pct.toFixed(1)}%"></i></div>
        <div class="n"><b>${win ? pct.toFixed(0) + '%' : '—'}</b> ${fmtTok(s.used)}/${win ? fmtTok(win) : '—'}</div>
      </div>`;
    }).join('') + (stale.length
      ? `<div class="sessNote">窗口在会话创建时定格：${fmtTok(stale[0])}；引擎现在是 ${fmtTok(engWin)}，新建会话才用新值</div>`
      : '');
  } catch (e) {
    box.innerHTML = '<div class="sessEmpty">读取失败</div>';
  }
}

/* ---------------------------------------------------------------------- boot */
wire();
refresh(true).then(() => {
  pollLog();
  loadSessions();
  logTimer = setInterval(pollLog, 4000);
  setInterval(() => refresh(false), 2000);
  setInterval(() => loadSessions(), 8000);
  const m = new URLSearchParams(location.search).get('modal');
  if (m === 'bench') benchModal();
  if (m === 'backups') showBackups();
});
