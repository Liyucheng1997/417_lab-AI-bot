/* Bot 面板前端：接收 Python 推来的事件并渲染，调用 window.pywebview.api 发指令 */
(() => {
  const $ = (s) => document.querySelector(s);
  const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const msgs = $('#messages'), scroller = $('#scroll'), input = $('#input'), app = $('#app');
  let api = null, state = {}, busy = false;
  let curBot = null, curRaw = '', curSteps = null;
  const steps = {}, perms = {};
  let voiceOn = false, voiceCard = null;

  // ---------------- 小工具 ----------------
  function md(src) {
    const blocks = [];
    let s = src.replace(/```(\w*)\n?([\s\S]*?)(```|$)/g, (_, lang, code) => { blocks.push(`<pre><code>${esc(code.replace(/\n$/, ''))}</code></pre>`); return `\u0000${blocks.length - 1}\u0000`; });
    s = esc(s);
    const inline = (t) => t
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
      .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank">$1</a>');
    const lines = s.split('\n'), out = [];
    let list = null, para = [];
    const flushPara = () => { if (para.length) { out.push(`<p>${inline(para.join('<br>'))}</p>`); para = []; } };
    const flushList = () => { if (list) { out.push(`<${list.tag}>${list.items.map((i) => `<li>${inline(i)}</li>`).join('')}</${list.tag}>`); list = null; } };
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      let m;
      if (/^\u0000\d+\u0000$/.test(line.trim())) { flushPara(); flushList(); out.push(line.trim()); continue; }
      if ((m = line.match(/^(#{1,4})\s+(.*)/))) { flushPara(); flushList(); out.push(`<h3>${inline(m[2])}</h3>`); continue; }
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
        flushPara(); flushList();
        const cells = (r) => r.trim().replace(/^\||\|$/g, '').split('|').map((c) => inline(c.trim()));
        let html = `<table><tr>${cells(line).map((c) => `<th>${c}</th>`).join('')}</tr>`;
        i += 2;
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { html += `<tr>${cells(lines[i]).map((c) => `<td>${c}</td>`).join('')}</tr>`; i++; }
        i--; out.push(html + '</table>'); continue;
      }
      if ((m = line.match(/^\s*([-*•]|\d+\.)\s+(.*)/))) {
        flushPara();
        const tag = /\d/.test(m[1]) ? 'ol' : 'ul';
        if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
        list.items.push(m[2]); continue;
      }
      if (!line.trim()) { flushPara(); flushList(); continue; }
      flushList(); para.push(line);
    }
    flushPara(); flushList();
    return out.join('').replace(/\u0000(\d+)\u0000/g, (_, n) => blocks[n]);
  }

  // ---------------- 先别收起：菜单开着、输入框里有字时告诉 Python ----------------
  let held = false;
  function syncHold() {
    const typing = (el) => document.activeElement === el && !!el.value.trim();
    const typingIn = (box) => { const a = document.activeElement; return !!a && box.contains(a) && 'value' in a && a.tagName !== 'SELECT' && !!a.value.trim(); };
    const h = !!pop || !!document.querySelector('.viewer') || typing(input) || typing(sInput) || typing($('#ph-text')) || typing($('#nt-text')) || typing($('#nt-title'))
      || (typeof P !== 'undefined' && P.open && (!!P.qr || typingIn($('#sv-main'))))
      || (typeof K !== 'undefined' && K.open && (K.dialog || K.drag || K.naming !== null || !!$('#kv-form').innerHTML || typingIn($('#kv-gate'))));  // 扫码配对、服务器页正在填东西时别收起
    if (h !== held && api) { held = h; api.set_hold(h); }
  }

  function nearBottom() { return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120; }
  function toBottom(force) { if (force || nearBottom()) requestAnimationFrame(() => { scroller.scrollTop = scroller.scrollHeight; }); }
  function add(node) { const stick = nearBottom(); $('#welcome').style.display = 'none'; if (avatar) avatar.pause(); msgs.appendChild(node); toBottom(stick); return node; }
  function toast(text, kind = '') {
    const t = el('div', `toast ${kind ? 'toast-' + kind : ''}`, esc(text));
    $('#toast-host').appendChild(t);
    requestAnimationFrame(() => t.classList.add('show'));
    setTimeout(() => { t.classList.remove('show'); setTimeout(() => t.remove(), 300); }, 2600);
  }
  function viewImage(src) {
    const v = el('div', 'viewer'); const img = el('img'); img.src = src; v.appendChild(img);
    v.onclick = () => { v.remove(); syncHold(); }; document.body.appendChild(v); syncHold();
  }

  function setBusy(b) { busy = b; app.classList.toggle('busy', b); if (avatar) avatar.setBusy(b); $('#btn-send').title = b ? '停止' : '发送'; }
  function setStatus(s) {
    const map = { idle: '空闲', thinking: '工作中', connecting: '连接中', error: '出错' };
    const st = $('#status'); st.className = `status ${s}`; st.querySelector('span').textContent = map[s] || s;
  }
  let typing = null;
  function showTyping() { if (!typing) typing = add(el('div', 'msg bot typing', '<i></i><i></i><i></i>')); }
  function hideTyping() { if (typing) { typing.remove(); typing = null; } }
  function endBot() {
    if (curBot) { curBot.classList.remove('streaming'); if (!curRaw.trim()) curBot.remove(); }
    curBot = null; curRaw = '';
  }

  // ---------------- 事件处理 ----------------
  const handlers = {
    status(ev) {
      setStatus(ev.state);
      setBusy(ev.state === 'thinking');
      if (ev.state === 'idle') { hideTyping(); endBot(); curSteps = null; }
    },
    text_delta(ev) {
      hideTyping(); curSteps = null;
      if (!curBot) { curBot = add(el('div', 'msg bot streaming')); curRaw = ''; }
      curRaw += ev.text;
      const stick = nearBottom();
      curBot.innerHTML = md(curRaw);
      toBottom(stick);
    },
    text(ev) { handlers.text_delta({ text: ev.text }); },
    thinking(ev) {
      hideTyping(); endBot();
      const d = el('details', 'thinking');
      d.innerHTML = `<summary>${esc(ev.text.split('\n')[0].slice(0, 60))}…</summary><div>${esc(ev.text)}</div>`;
      add(d);
    },
    tool_use(ev) {
      hideTyping(); endBot();
      if (!curSteps) curSteps = add(el('div', 'steps'));
      const [name, ...rest] = ev.summary.split('  ');
      const s = el('div', 'step running');
      s.innerHTML = `<div class="step-head"><i class="step-dot"></i><span class="step-name">${esc(label(name))}</span><span class="step-sum">${esc(rest.join(' '))}</span></div><div class="step-body"></div>`;
      s.querySelector('.step-head').onclick = () => s.classList.toggle('open');
      curSteps.appendChild(s); steps[ev.id] = s; toBottom();
    },
    tool_result(ev) {
      const s = steps[ev.id]; if (!s) return;
      s.classList.remove('running'); s.classList.add(ev.is_error ? 'err' : 'ok');
      const body = s.querySelector('.step-body');
      if (ev.text && ev.text.trim()) body.appendChild(el('pre', null, esc(ev.text)));
      for (const src of ev.images || []) {
        const img = el('img', 'shot'); img.src = src; img.onclick = (e) => { e.stopPropagation(); viewImage(src); };
        s.appendChild(img);
      }
      toBottom();
    },
    permission(ev) {
      hideTyping(); endBot(); curSteps = null;
      const c = el('div', 'perm');
      c.innerHTML = `<div class="perm-title">需要你确认：${esc(label(ev.short))}</div>
        <div class="perm-reason">${esc(ev.reason || '')}</div><pre>${esc(ev.detail)}</pre>
        <div class="perm-actions"><button class="btn btn-primary btn-sm" data-d="allow">允许</button>
        <button class="btn btn-sm" data-d="always">本次对话都允许</button>
        <button class="btn btn-sm" data-d="deny">拒绝</button></div>`;
      c.querySelectorAll('button').forEach((b) => b.onclick = () => {
        api.permission(ev.id, b.dataset.d);
        c.classList.add('done');
        c.appendChild(el('div', 'perm-verdict', { allow: '已允许', always: '已允许（本次对话不再询问同类操作）', deny: '已拒绝' }[b.dataset.d]));
      });
      perms[ev.id] = c;
      add(c);
      toBottom(true);
    },
    // 语音操控时用嘴回答了「可以 / 不行」：卡片跟着变成已处理
    permission_done(ev) {
      const c = perms[ev.id];
      if (c && !c.classList.contains('done')) { c.classList.add('done'); c.appendChild(el('div', 'perm-verdict', '已用语音回答')); }
    },
    // ---------------- 语音操控 ----------------
    voice(ev) {
      voiceOn = !!ev.active;
      $('#btn-voice-menu').classList.toggle('live', voiceOn);
      $('#btn-voice-menu').classList.toggle('hearing', voiceOn && !!ev.hearing);   // 你在说话时，麦克风里的「音量」跳得更高更快
      const bar = $('#voice-bar');
      bar.hidden = !voiceOn;
      if (!voiceOn) return;
      const tail = (t) => (t.length > 30 ? '…' + t.slice(-29) : t);
      let text = '在听，直接说', strong = false, live = false;
      if (ev.confirm) { text = `${ev.confirm}：说「可以」或「不行」`; strong = true; }
      else if (ev.hearing) { text = tail(ev.text || '…'); strong = true; live = true; }
      else if (ev.state === 'loading') text = '正在准备…';
      else if (ev.state === 'thinking') { text = tail(ev.text || '…'); live = true; }
      else if (ev.state === 'acting') { text = ev.label || '正在操作'; strong = true; live = true; }
      else if (ev.speaking && ev.reply) { text = ev.reply; strong = true; live = true; }
      $('#vb-text').textContent = text;
      bar.classList.toggle('strong', strong);
      bar.classList.toggle('live', live);
    },
    voice_log(ev) {
      if (ev.role === 'user') { const m = el('div', 'msg user', esc(ev.text)); m.dataset.said = ev.id; add(m); }
      else if (ev.role === 'bot') add(el('div', 'msg bot', md(ev.text)));
      else if (ev.role === 'local') add(el('div', 'voice-chip', `已直接执行 · ${esc(ev.text)}`));
      else if (ev.role === 'note') add(el('div', 'voice-chip hint', esc(ev.text)));
      else add(el('div', 'notice err', esc(ev.text)));
      toBottom();
    },
    voice_unsure(ev) {   // 声纹：这句话听着不像主人，没理会。拦错了点「是我说的」就照做，并学进声纹
      let c = msgs.querySelector(`.voice-chip.unsure[data-unsure="${ev.id}"]`);
      if (ev.done) {
        if (c) { c.classList.add('done'); c.textContent = ev.learned ? '记住了，以后这样的声音也认' : '好，这句照做（声音太短，没法学进声纹）'; }
        return;
      }
      if (!c) { c = el('div', 'voice-chip hint unsure'); c.dataset.unsure = ev.id; }
      c.innerHTML = `<span>${ev.n > 1 ? `有 ${ev.n} 句话听着不像你的声音，没理会。最近一句` : '这句听着不像你的声音，没理会'}：「${esc(ev.text)}」</span>
        <button title="相似度 ${ev.score}。点了就照这句话做，并把这句的声音学进声纹，以后不再拦">是我说的</button>`;
      c.querySelector('button').onclick = (e) => { e.currentTarget.disabled = true; api.voice_mine(); };
      add(c);   // 已经在上面的话挪到最下面：按钮对应的始终是最新那句
      toBottom();
    },
    voice_fix(ev) {    // 小模型把刚才那句整理通顺了：换掉显示的字，鼠标停上去能看到原话
      const m = document.querySelector(`.msg.user[data-said="${ev.id}"]`);
      if (!m) return;
      m.textContent = ev.text;
      m.title = `听到的原话：${ev.raw}`;
      m.classList.add('tidied');
    },
    voice_print(ev) {   // 录声纹的进度
      const c = printCard;
      if (!c || !c.isConnected) return;
      const go = c.querySelector('[data-d="go"]'), bar = c.querySelector('.vs-progress'), heard = c.querySelector('.vp-heard');
      if (ev.state === 'downloading') {
        bar.hidden = false; bar.firstElementChild.style.width = `${ev.pct}%`;
        go.disabled = true; go.textContent = `正在下载声纹模型 ${ev.pct}%`;
      } else if (ev.state === 'recording') {
        bar.hidden = false; bar.firstElementChild.style.width = `${ev.pct}%`;
        go.disabled = true; go.textContent = ev.pct ? `正在听 ${ev.pct}%` : '正在听，请开始念';
        if (ev.text) { heard.hidden = false; heard.textContent = `听到：${ev.text}`; }
      } else if (ev.state === 'done') {
        bar.hidden = true; c.classList.add('done');
        if (state.voice) { state.voice.enrolled = true; state.voice.print = true; }
        c.appendChild(el('div', 'perm-verdict', `录好了，「只听我的声音」已打开。录的时候你自己的相似度是 ${ev.self}；平时 2 秒以上的话低于 ${ev.threshold} 才不理会，短句不判断。拦错了在那句话旁边点「是我说的」`));
      } else if (ev.state === 'cancelled') {
        bar.hidden = true; c.classList.add('done'); c.appendChild(el('div', 'perm-verdict', '已取消'));
      } else if (ev.state === 'error') {
        toast(ev.message, 'error'); bar.hidden = true; heard.hidden = true;
        go.disabled = false; go.textContent = '重新录';
      }
      toBottom(true);
    },
    voice_task(ev) {   // 语音助手把任务转交给主 Bot
      add(el('div', 'msg user', esc(ev.text)));
      showTyping(); toBottom(true); setBusy(true); setStatus('thinking');
    },
    voice_setup(ev) {
      if (ev.state === 'need') {
        if (voiceCard && voiceCard.isConnected && !voiceCard.classList.contains('done')) { toBottom(true); return; }
        const c = voiceCard = el('div', 'perm');
        c.innerHTML = `<div class="perm-title">语音操控：先下载语音识别模型</div>
          <div class="perm-reason">约 ${ev.mb} MB，只需下载一次。识别全程在这台电脑上进行，录音不会上传。</div>
          <div class="vs-progress" hidden><i></i></div>
          <div class="perm-actions"><button class="btn btn-primary btn-sm" data-d="go">下载并开始</button>
          <button class="btn btn-sm" data-d="no">以后再说</button></div>`;
        c.querySelector('[data-d="go"]').onclick = (e) => {
          api.voice_download(); e.currentTarget.disabled = true; e.currentTarget.textContent = '正在下载…';
          c.querySelector('.vs-progress').hidden = false;
        };
        c.querySelector('[data-d="no"]').onclick = () => { c.classList.add('done'); };
        add(c); toBottom(true);
      } else if (ev.state === 'downloading' && voiceCard) {
        voiceCard.querySelector('.vs-progress').hidden = false;
        voiceCard.querySelector('.vs-progress i').style.width = `${ev.pct}%`;
        const b = voiceCard.querySelector('[data-d="go"]'); b.disabled = true; b.textContent = `正在下载 ${ev.pct}%`;
      } else if (ev.state === 'ready') {
        if (voiceCard) { voiceCard.querySelector('.vs-progress').hidden = true; voiceCard.classList.add('done'); voiceCard.appendChild(el('div', 'perm-verdict', '下载好了，语音操控已经开始，直接说话就行')); }
        if (state.voice) state.voice.model = true;
      } else if (ev.state === 'error') {
        toast(ev.message, 'error');
        if (voiceCard) { const b = voiceCard.querySelector('[data-d="go"]'); b.disabled = false; b.textContent = '重试'; }
      }
    },
    result(ev) {
      hideTyping(); endBot(); curSteps = null;
      if (!ev.ok && ev.error && !/interrupt/i.test(ev.error)) add(el('div', 'notice err', esc(ev.error)));
    },
    rate_limit(ev) {
      if (ev.status === 'allowed') return;
      const pct = ev.utilization != null ? `，已用 ${Math.round(ev.utilization * 100)}%` : '';
      const when = ev.resets_at ? `，${new Date(ev.resets_at * 1000).toLocaleString()} 重置` : '';
      add(el('div', 'notice', esc(`订阅额度${ev.status === 'rejected' ? '已用完' : '接近上限'}${pct}${when}`)));
    },
    error(ev) { hideTyping(); endBot(); add(el('div', 'notice err', esc(ev.message))); },
    session() {},
    shown() { app.classList.remove('enter'); void app.offsetWidth; app.classList.add('enter'); if (window.fluid) fluid.resume(); if (avatar && $('#welcome').style.display !== 'none') avatar.resume(); },
    hidden() { if (K.open && K.sel) { K.full = null; K.show = {}; kvList(); } if (window.fluid) fluid.pause(); if (avatar) avatar.pause(); },
    focus() { if (K.open) { const f = $('#kv-pw') || $('#kv-q'); if (!$('#vault').contains(document.activeElement)) f.focus(); } else if (N.open) { if (N.ready) $('#nt-text').focus(); else $('#nt-pin').focus(); } else if (S.open) sInput.focus(); else if (P.open) { const a = document.activeElement; if (!(a && $('#phone').contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName))) $('#ph-scroll').focus(); } else input.focus(); },
    search_open() { if (P.open) closePhone(); openSearch(); },
    note_open() { openNote(); },
    vault(ev) { if (ev.state === 'locked') kvLocked(); else if (ev.state === 'sync' && K.st) { K.st.sync = ev.sync; kvSync(); } },
    phone(ev) {
      if (ev.event === 'error') toast(ev.message, 'error');
      else if (ev.event === 'started') toast(`${ev.name} 已投屏到电脑`, 'success');
      phoneRefresh();
    },
    phone_open(ev) { if (ev.serial) P.target = ev.serial; openPhone(ev.focus, ev.view || 'phone'); },
    server() { if (P.open && P.view === 'server') serverRefresh(false); },
    index(ev) { S.index = ev; renderStatus(); if (S.open && ev.state === 'ready' && S.q) runSearch(true); },
    suggestions(ev) { renderSuggestions(ev, true); },
    suggestions_failed() { $('#btn-reshuffle').classList.remove('spinning'); if (!$('#suggest').children.length || $('#suggest .skeleton')) renderSuggestions(null, true); },
    update(ev) {
      const bar = $('#update-bar'), title = bar.querySelector('b'), sub = bar.querySelector('small');
      bar.hidden = false;
      bar.classList.toggle('working', ev.state === 'downloading' || ev.state === 'installing');
      bar.querySelector('.update-progress i').style.width = ev.state === 'downloading' ? `${ev.pct}%` : '0';
      if (ev.state === 'available') {
        title.textContent = `发现新版本 v${ev.version}`;
        const notes = (ev.notes || '').replace(/[#*`>-]/g, ' ').replace(/\s+/g, ' ').trim();
        sub.textContent = notes || `${ev.size ? Math.round(ev.size / 1048576) + ' MB · ' : ''}更新后自动重启，对话和设置都会保留`;
        bar.title = ev.notes || '';
        $('#btn-update').textContent = '立即更新';
      } else if (ev.state === 'downloading') {
        title.textContent = `正在下载更新 ${ev.pct}%`;
        sub.textContent = '下载完会自动安装并重启';
      } else if (ev.state === 'installing') {
        title.textContent = '正在安装更新…';
        sub.textContent = 'Bot 会暂时关闭，几秒后自动重新打开';
      } else if (ev.state === 'error') {
        title.textContent = '更新没有完成';
        sub.textContent = ev.message;
        bar.title = ev.message;
        $('#btn-update').textContent = '重试';
      }
    },
  };

  const LABELS = {
    screenshot: '截图', click: '点击', type_text: '输入文字', press_keys: '按键', scroll: '滚动', drag: '拖动',
    move_mouse: '移动鼠标', open: '打开', list_windows: '查看窗口', focus_window: '切换窗口', inspect_window: '读取界面',
    click_element: '点击控件', get_clipboard: '读剪贴板', set_clipboard: '写剪贴板', wait: '等待', list_apps: '查找软件',
    list_processes: '查看进程', screen_info: '屏幕信息', PowerShell: 'PowerShell', Bash: '命令行', Read: '读文件',
    Write: '写文件', Edit: '改文件', Glob: '找文件', Grep: '搜索内容', WebSearch: '网页搜索', WebFetch: '读网页',
    phone_status: '手机状态', phone_screenshot: '手机截图', phone_inspect: '读取手机界面', phone_tap: '点手机',
    phone_tap_element: '点手机控件', phone_swipe: '手机滑动', phone_type_text: '手机打字', phone_press_key: '手机按键',
    phone_open_app: '打开手机 App', phone_list_apps: '查手机 App', phone_mirror: '手机投屏', phone_shell: '手机命令',
    server_status: '服务器状态', server_run: '服务器命令', server_terminal: '打开服务器终端',
    TodoWrite: '计划', Agent: '子任务', Task: '子任务', ToolSearch: '加载工具', Skill: '技能',
  };
  const label = (n) => LABELS[n] || n;

  window.bot = {
    onEvents(list) { for (const ev of list) { try { (handlers[ev.type] || (() => {}))(ev); } catch (e) { console.error(e); } } },
    focusInput() { input.focus(); },
    // 截图工具的「AI」按钮 / OCR「发给 AI」：把内容放进输入框，光标停在末尾等主人补问题
    prefill(text, quiet) {
      if (P.open) closePhone();
      if (K.open) closeVault(false);
      input.value = input.value.trim() ? `${input.value.trimEnd()}\n${text}` : text;
      autosize(); input.focus(); input.setSelectionRange(input.value.length, input.value.length);
      if (!quiet) toast('已附上，补一句你的问题后按 Enter');
    },
    clear() {
      msgs.innerHTML = ''; hideTyping(); endBot(); curSteps = null;
      $('#welcome').style.display = ''; welcomeIn(); loadSuggestions(false);
      if (avatar) avatar.resume();
    },
  };

  // ---------------- 发送 ----------------
  function autosize() { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 180) + 'px'; }
  function send(text) {
    text = (text ?? input.value).trim();
    if (!text || !api) return;
    if (busy) { toast('还在处理上一个任务，可以先点停止'); return; }
    add(el('div', 'msg user', esc(text)));
    showTyping();
    toBottom(true);
    input.value = ''; autosize(); syncHold();
    setBusy(true); setStatus('thinking');
    api.send(text);
  }
  input.addEventListener('input', () => { autosize(); syncHold(); });
  input.addEventListener('focus', syncHold);
  input.addEventListener('blur', syncHold);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
    if (e.key === 'Escape') { if (busy) api.stop(); else api.hide(); }
  });
  $('#btn-send').onclick = () => (busy ? api.stop() : send());
  // 录声纹的卡片：念十几秒话，Bot 就认得你的声音了
  let printCard = null;
  function enrollCard() {
    if (!api) return;
    if (printCard && printCard.isConnected && !printCard.classList.contains('done')) { toBottom(true); return; }
    const c = printCard = el('div', 'perm');
    const mb = (state.voice && state.voice.spk_mb) || 27;
    c.innerHTML = `<div class="perm-title">录声纹：让 Bot 认得你的声音</div>
      <div class="perm-reason">点「开始录」，用平时说话的音量念下面这段话（说点别的也行），大约 15 秒。先把音乐、视频关掉，旁边别有人说话。第一次要下载声纹模型（约 ${mb} MB）。声纹只存在这台电脑上。</div>
      <div class="vp-passage">今天天气不错，我想出去走一走，顺便买点水果回来。帮我看一下明天上午有没有会议，有的话提前十分钟提醒我。这个文件先保存到桌面上，等我改完了再发给他们。把刚才那个网页往下滚一点，我想看看后面的评论。</div>
      <div class="vp-heard" hidden></div>
      <div class="vs-progress" hidden><i></i></div>
      <div class="perm-actions"><button class="btn btn-primary btn-sm" data-d="go">开始录</button>
      <button class="btn btn-sm" data-d="no">取消</button></div>`;
    c.querySelector('[data-d="go"]').onclick = (e) => { e.currentTarget.disabled = true; e.currentTarget.textContent = '正在准备…'; api.voice_enroll(); };
    c.querySelector('[data-d="no"]').onclick = () => { api.voice_enroll_cancel(); if (!c.classList.contains('done')) { c.classList.add('done'); } };
    add(c); toBottom(true);
  }
  // 标题栏的语音助手按钮：开始 / 结束，加上语音相关的开关和回复用的声音（以前散在设置菜单里）
  $('#btn-voice-menu').onclick = (e) => {
    if (!api) return;
    const v = state.voice || (state.voice = {});
    const key = state.voice_hotkey ? state.voice_hotkey.toUpperCase() : '';
    popup(e.currentTarget, [
      { html: `<span class="menu-label menu-strong">${voiceOn ? '结束语音' : '开始语音'}</span>${key ? `<small>${esc(key)}</small>` : ''}`, run: () => api.voice_toggle() },
      '-',
      { label: '语音回复', hint: '做完念一句', toggle: () => !!v.reply, run: async (on) => (v.reply = await api.set_voice_reply(on)) },
      { label: '回复的声音', hint: ((v.sounds || []).find(([id]) => id === v.sound) || [])[1] || '', sub: (v.sounds || []).map(([id, name, hint]) => ({
        label: name, hint: hint || '', checked: id === v.sound,
        run: async () => { v.sound = await api.set_voice_sound(id); },   // 换完会念一句试听
      })) },
      { label: '不听电脑的声音', hint: '放歌、放视频时', toggle: () => !!v.ignore_pc, run: async (on) => (v.ignore_pc = await api.set_voice_ignore_pc(on)) },
      { label: '只听我的声音', hint: v.enrolled ? '声纹' : '要先录声纹', toggle: () => !!v.print, run: async (on) => {
        if (on && !v.enrolled) { closePop(); enrollCard(); return false; }   // 还没录过：先录
        return (v.print = await api.set_voice_print(on));
      } },
      { label: v.enrolled ? '重录声纹…' : '录声纹…', run: enrollCard },
    ], 'settings');   // 和设置菜单一样贴着右边
  };
  $('#vb-end').onclick = () => api && voiceOn && api.voice_toggle();

  // ---------------- 欢迎页：问候 + AI 猜你想做 ----------------
  const FALLBACK = [
    { icon: '👀', text: '看看我屏幕上现在有什么' },
    { icon: '🗂️', text: '整理一下我的「下载」文件夹，按类型分好' },
    { icon: '💻', text: '查一下这台电脑的配置和磁盘空间' },
    { icon: '📝', text: '打开记事本，写一首关于秋天的小诗' },
  ];
  function greeting() {
    const h = new Date().getHours();
    const w = h < 5 ? '夜深了' : h < 11 ? '早上好' : h < 13 ? '中午好' : h < 18 ? '下午好' : '晚上好';
    return state.nickname ? `${w}，${state.nickname}` : w;
  }
  function welcomeIn() {
    $('#greet').textContent = greeting();
    const w = $('#welcome'); w.classList.remove('in'); void w.offsetWidth; w.classList.add('in');
  }
  function renderSuggestions(data, animate) {
    const box = $('#suggest');
    const items = data && data.items && data.items.length ? data.items : FALLBACK;
    $('#hint').textContent = data && data.hint ? data.hint : '我可以操作这台电脑：运行命令、读写文件、打开软件、点击和输入';
    $('#hint').classList.toggle('ai', !!(data && data.hint));
    $('#btn-reshuffle').classList.remove('spinning');
    box.innerHTML = '';
    items.forEach((it, i) => {
      const c = el('button', `chip ${animate ? 'pop' : ''}`, `<span class="chip-ico">${esc(it.icon || '✨')}</span><span class="chip-text">${esc(it.text)}</span><span class="chip-go">→</span>`);
      c.style.setProperty('--i', i);
      c.onclick = () => send(it.text);
      box.appendChild(c);
    });
  }
  function skeleton() {
    $('#suggest').innerHTML = [0, 1, 2, 3].map((i) => `<div class="chip skeleton" style="--i:${i}"></div>`).join('');
  }
  async function loadSuggestions(refresh) {
    if (!api) return;
    if (refresh) $('#btn-reshuffle').classList.add('spinning');
    const cached = await api.suggestions(!!refresh);
    if (cached) { if (!refresh) renderSuggestions(cached, true); } else if (!refresh) skeleton();
  }
  $('#btn-reshuffle').onclick = () => loadSuggestions(true);

  // ---------------- 弹出菜单 ----------------
  let pop = null;
  function closePop() { if (pop) { const p = pop; pop = null; p.classList.add('out'); setTimeout(() => p.remove(), 120); syncHold(); } }
  document.addEventListener('mousedown', (e) => { if (pop && !pop.contains(e.target)) closePop(); });
  function popup(anchor, items, cls = '') {
    closePop();
    pop = el('div', `popover menu ${cls}`);
    for (const it of items) {
      if (it === '-') { pop.appendChild(el('div', 'menu-sep')); continue; }
      if (it.header) { pop.appendChild(el('div', 'menu-header', esc(it.header))); continue; }
      const text = it.html || `<span class="menu-label">${esc(it.label)}</span>${it.hint ? `<small>${esc(it.hint)}</small>` : ''}`;
      let m;
      // toggle / value 写成函数：从子菜单返回、重画菜单时拿到的是当前值，不是打开菜单那一刻的值
      if ('toggle' in it) {          // 开关：点了就切换，菜单不关
        m = el('div', `menu-item row-ctl ${it.toggle() ? 'on' : ''}`, `${text}<i class="switch"></i>`);
        m.onclick = async () => { m.classList.toggle('on'); m.classList.toggle('on', !!(await it.run(m.classList.contains('on')))); };
      } else if (it.seg) {           // 分段选择：几个选项排成一行
        const cur = it.value();
        m = el('div', 'menu-item row-ctl', `${text}<div class="seg">${it.seg.map(([k, v]) => `<button data-k="${esc(k)}" class="${k === cur ? 'on' : ''}">${esc(v)}</button>`).join('')}</div>`);
        m.querySelectorAll('.seg button').forEach((b) => b.onclick = () => {
          m.querySelectorAll('.seg button').forEach((x) => x.classList.toggle('on', x === b));
          it.run(b.dataset.k);
        });
      } else if (it.sub) {           // 子菜单：点进去，最上面一行返回
        m = el('div', 'menu-item sub', text);
        m.onclick = () => popup(anchor, [{ label: it.label, back: true, run: () => popup(anchor, items, cls) }, '-', ...it.sub], cls);
      } else {
        m = el('div', `menu-item ${it.checked ? 'checked' : ''} ${it.back ? 'back' : ''}`, text);
        m.onclick = () => { if (!it.back) closePop(); it.run(); };
      }
      pop.appendChild(m);
    }
    document.body.appendChild(pop); syncHold();
    const r = anchor.getBoundingClientRect(), pr = pop.getBoundingClientRect();
    const up = r.top > window.innerHeight / 2;
    pop.style.top = (up ? Math.max(4, r.top - pr.height - 6) : r.bottom + 6) + 'px';
    if (cls.includes('settings')) { pop.style.right = '8px'; pop.style.transformOrigin = 'top right'; return; }   // 设置菜单贴右边
    pop.style.left = Math.max(4, Math.min(r.left, window.innerWidth - pr.width - 8)) + 'px';
    pop.style.transformOrigin = up ? 'bottom left' : 'top left';
  }

  // ---------------- 思考深度滑块（输入框下面） ----------------
  const EFFORT_NAMES = { low: '快速', medium: '适中', high: '深入', xhigh: '更深', max: '极致' };
  const effortRange = $('#effort-range');
  function paintEffort(i) {
    const list = state.efforts || [];
    effortRange.style.setProperty('--f', list.length > 1 ? i / (list.length - 1) : 0);
    $('#effort-label').textContent = EFFORT_NAMES[list[i]] || list[i] || '';
    // 每一档一个小点：填了色的那一段上是白点，滑块压着的那个不画
    [...$('#effort-dots').children].forEach((d, k) => { d.classList.toggle('in', k < i); d.classList.toggle('at', k === i); });
  }
  function refreshEffort() {
    const list = state.efforts || [];
    effortRange.max = Math.max(1, list.length - 1);
    $('#effort-dots').innerHTML = list.map((_, k) => `<i style="left:${list.length > 1 ? (k / (list.length - 1)) * 100 : 0}%"></i>`).join('');
    effortRange.value = Math.max(0, list.indexOf(state.effort));
    paintEffort(+effortRange.value);
  }
  effortRange.addEventListener('input', () => paintEffort(+effortRange.value));
  effortRange.addEventListener('change', () => {
    const x = state.efforts[+effortRange.value];
    if (x && x !== state.effort) { state.effort = x; api.set_effort(x); }
    input.focus();
  });

  function refreshPills() {
    $('#pill-model').textContent = state.models[state.model] || state.model;
    $('#pill-policy').textContent = state.policies[state.policy];
  }
  $('#pill-model').onclick = (e) => popup(e.currentTarget, Object.entries(state.models).map(([id, name]) => ({
    label: name, checked: id === state.model, run: () => { state.model = id; api.set_model(id); refreshPills(); toast(`已切换到 ${name}`); },
  })));
  $('#pill-policy').onclick = (e) => popup(e.currentTarget, [
    ['smart', '读取和日常操作直接做，删除/安装/改系统等先问你'], ['full', '所有操作都自动执行'], ['strict', '除了查看，每一步都问你'],
  ].map(([id, hint]) => ({
    html: `<span class="menu-label">${esc(state.policies[id])}<small>${esc(hint)}</small></span>`, checked: id === state.policy,
    run: () => { state.policy = id; api.set_policy(id); refreshPills(); },
  })));

  function applyTheme() {
    let t = 'auto'; try { t = localStorage.getItem('theme') || 'auto'; } catch (e) {}
    const dark = t === 'dark' || (t === 'auto' && matchMedia('(prefers-color-scheme: dark)').matches);
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    return t;
  }
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', applyTheme);

  $('#btn-settings').onclick = (e) => {
    // 常用的开关直接摆出来，点了就生效；不常用的收进两个子菜单。
    // 思考深度在输入框下面的滑块上，语音的开关都在标题栏的麦克风按钮里，这里不再重复。
    popup(e.currentTarget, [
      { label: '外观', seg: [['auto', '自动'], ['light', '浅色'], ['dark', '深色']], value: applyTheme, run: (k) => { try { localStorage.setItem('theme', k); } catch (e) {} applyTheme(); } },
      { label: '墨迹颜色与形象大小…', run: openLook },
      '-',
      { label: '顶部灵动岛', toggle: () => !!state.island, run: async (on) => (state.island = await api.set_island(on)) },
      { label: '开机自动启动', toggle: () => !!state.autostart, run: async (on) => (state.autostart = await api.set_autostart(on)) },
      '-',
      { label: '清理 AI 缓存…', run: openCleaner },
      { label: '分享当前 WiFi…', run: openWifi },
      { label: '截图与识字', sub: [
        { label: '打开录屏文件夹', hint: 'Ctrl+F1 录屏', run: () => api.sop_cmd('record-folder') },
        { label: '编辑快捷短语', hint: 'r1 → [1]', run: () => api.sop_cmd('hotstrings-edit') },
        { label: '热键与工作流设置', run: () => api.sop_cmd('edit-config') },
        { label: '热键一览', run: () => api.sop_cmd('hotkeys') },
      ] },
      { label: '记忆与配置文件', sub: [
        { label: '编辑长期记忆', hint: 'Bot 记住的偏好', run: () => api.open_path('memory') },
        { label: '打开配置文件', hint: '快捷键、语音等', run: () => api.open_path('config') },
        { label: '打开程序文件夹', run: () => api.open_path('folder') },
      ] },
      '-',
      { label: '检查更新', hint: `v${state.version}`, run: checkUpdate },
    ], 'settings');
  };

  // ---------------- 用量：订阅额度 + API + GitHub ----------------
  const trim = (x) => String(+x.toFixed(x >= 100 ? 0 : 1));
  const fmtTokens = (n) => (n >= 1e8 ? `${trim(n / 1e8)} 亿` : n >= 1e4 ? `${trim(n / 1e4)} 万` : String(n));
  const fmtUsd = (x) => `$${x.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

  function usageSub(sub) {
    if (sub.error) return `<p class="usage-note">${esc(sub.error)}</p>`;
    return sub.windows.map((w) => {
      const level = w.pct >= 95 ? 'danger' : w.pct >= 80 ? 'warn' : '';
      return `<div class="meter ${level}"><div class="meter-top"><span>${esc(w.label)}</span><b>${Math.round(w.pct)}%</b></div>
        <div class="meter-bar"><i style="width:${Math.min(100, w.pct)}%"></i></div>
        ${w.resets ? `<small>重置于 ${esc(w.resets)}</small>` : ''}</div>`;
    }).join('');
  }

  function usageCredit(c) {
    const pct = c.amount ? (c.used / c.amount) * 100 : 0;
    const level = c.expired ? 'danger' : pct >= 90 || c.days_left <= 3 ? 'warn' : '';
    const when = c.expired ? `已于 ${c.end}到期`
      : c.monthly ? `${c.start} – ${c.end} · ${c.days_left > 0 ? `${c.days_left} 天后` : '今天'}换新额度`
      : `${c.start} – ${c.end} · 还剩 ${c.days_left} 天到期`;
    return `<div class="meter credit ${level}"><div class="meter-top"><span>赠送额度 剩余</span><b>${fmtUsd(c.remaining)}<small> / ${fmtUsd(c.amount)}</small></b></div>
      <div class="meter-bar"><i style="width:${Math.min(100, pct)}%"></i></div>
      <small>已用 ${fmtUsd(c.used)} · ${esc(when)}</small></div>`;
  }

  function usageApi(a) {
    const keyForm = `<div class="key-row"><input type="password" id="admin-key" placeholder="sk-ant-admin01-…" autocomplete="off" spellcheck="false">
      <button class="btn btn-primary btn-sm" id="admin-key-save">保存</button></div>
      <p class="usage-note">用 Console 里创建的 Admin API key（需要组织账号），只保存在本机的 Windows 凭据管理器里。<a data-url="admin_keys">怎么创建？</a></p>`;
    if (a.need_key) return `<p class="usage-note">填入 Admin API key 后显示最近 7 天花了多少钱、用了多少。</p>${keyForm}`;
    if (a.error) return `<p class="usage-note err">${esc(a.error)}</p>${a.auth ? keyForm : ''}`;
    const max = Math.max(...a.daily.map((d) => d.cost), 0.01);
    const bars = a.daily.map((d) => `<div title="${esc(d.label)}：花了 ${fmtUsd(d.cost)}，用了 ${fmtTokens(d.tokens)} token">
        <i style="height:${Math.max(d.cost ? 8 : 2, Math.round((d.cost / max) * 100))}%"></i><small>${esc(d.label)}</small></div>`).join('');
    return `${a.credit ? usageCredit(a.credit) : ''}<div class="usage-sub">最近 7 天</div><div class="stats">
        <div><small>花了</small><b>${fmtUsd(a.spend_7d)}</b><small>平均每天 ${fmtUsd(a.spend_7d / 7)}</small></div>
        <div title="token 是 AI 计算字数的单位，1 个汉字大约算 1～2 个 token"><small>用了</small><b>${fmtTokens(a.tokens_7d)}</b><small>个 token</small></div>
        <div title="重复发给 AI 的内容（比如同一段对话历史）会被缓存，再次读取只按约 1 折收费"><small>缓存复用</small><b>${a.cache_hit == null ? '—' : a.cache_hit + '%'}</b><small>这部分只收约 1 折</small></div>
      </div>
      <div class="spark-h">每天花费<small>鼠标移到柱子上看详情</small></div>
      <div class="spark">${bars}</div>
      <div class="usage-links"><a data-url="billing">去官网充值 ↗</a><a data-url="usage">看详细账单 ↗</a><a id="admin-key-clear" title="删除保存在本机的 Admin API key，之后不再显示 API 用量">删除密钥</a></div>`;
  }

  // Google AI Studio（Gemini API）：Cloud Monitoring 的 token 用量 × 官方价格，赠金 = Console 快照 − 之后的花费
  const CUR = { EUR: '€', USD: '$', GBP: '£', JPY: '¥', CNY: '¥' };
  const fmtMoney = (x, cur, digits = 2) => `${x < 0 ? '−' : ''}${CUR[cur] || (cur ? cur + ' ' : '$')}${Math.abs(x).toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
  const fmtSmall = (x, cur) => (x > 0 && x < 0.01 ? `<${fmtMoney(0.01, cur)}` : fmtMoney(x, cur));

  function gemCredit(g) {
    const c = g.credit, cur = g.currency;
    const pct = c.amount ? (c.used / c.amount) * 100 : 0;
    const level = c.over > 0 || c.remaining <= 0 ? 'danger' : c.remaining / (c.amount || 1) <= 0.2 ? 'warn' : '';
    const est = g.used_billed ? `（账单 ${fmtMoney(g.used_billed, cur)} + 估算 ${fmtMoney(g.used_est, cur)}）` : g.used_est ? ` · 其中 ${fmtMoney(g.used_est, cur)} 是 ${esc(g.as_of)} 之后按用量估算` : '';
    const when = c.over > 0 ? `赠金已用完，另外花了 ${fmtMoney(c.over, cur)}（从余额 / 账单扣）`
      : c.next_end ? `最早到期的一笔还剩 ${fmtMoney(c.next_left, cur)}，${c.next_end}到期（${c.next_days} 天后）` : '赠金都已用完或过期';
    const tip = c.items.map((x) => `${x.end} 到期：剩 ${fmtMoney(x.remaining, cur)} / ${fmtMoney(x.amount, cur)}${x.expired ? '（已过期）' : ''}`).join('\n');
    return `<div class="meter credit ${level}" title="${esc(tip)}"><div class="meter-top"><span>赠金 剩余</span><b>${fmtMoney(c.remaining, cur)}<small> / ${fmtMoney(c.amount, cur)}</small></b></div>
      <div class="meter-bar"><i style="width:${Math.min(100, pct)}%"></i></div>
      <small>已用 ${fmtMoney(c.used, cur)}${est}</small><small>${esc(when)}</small></div>`;
  }

  function usageGemini(g) {
    if (!g) return '';
    if (g.need_config) return `<p class="usage-note">在配置文件里填好 <code>gemini</code> 一节（结算账号、赠金）后显示 Google AI Studio 的用量和赠金。</p>`;
    const cur = g.currency || 'EUR';
    const credit = g.credit && !g.error && !g.need_login ? gemCredit(g) : '';
    if (g.need_login) {
      const act = g.has_gcloud
        ? `<div class="key-row"><button class="btn btn-primary btn-sm" id="gem-login">登录 Google 账号</button></div>`
        : `<div class="usage-links"><a data-url="g_sdk">先安装 Google Cloud CLI ↗</a></div>`;
      return `<p class="usage-note">${g.expired ? 'Google 登录已过期，' : ''}登录一次 Google（用开 AI Studio 的那个账号）后显示每天用了多少 token、花了多少、赠金还剩多少。授权只保存在本机。</p>${act}`;
    }
    if (g.error) return `<p class="usage-note err">${esc(g.error)}</p><div class="usage-links"><a id="gem-login">重新登录 Google</a></div>`;
    const imgs = (n) => (n ? ` · ${n} 张图` : '');
    const max = Math.max(...g.daily.map((d) => d.cost), 0.0001);
    const bars = g.daily.map((d) => {
      const tip = `${d.label}：约 ${fmtMoney(d.cost, cur)}，${fmtTokens(d.tokens)} token${imgs(d.images)}` +
        d.models.map(([n, c, k, im]) => `\n${n}：约 ${fmtMoney(c, cur, 3)}（${fmtTokens(k)} token${imgs(im)}）`).join('');
      return `<div title="${esc(tip)}"><i style="height:${Math.max(d.cost ? 8 : 2, Math.round((d.cost / max) * 100))}%"></i><small>${esc(d.label)}</small></div>`;
    }).join('');
    const top = Math.max(...g.models.map((m) => m.cost), 0.0001);
    const rows = g.models.map((m) => {
      const parts = [`输入 ${fmtTokens(m.in)}`, m.text ? `文字输出 ${fmtTokens(m.text)}` : '', m.image ? `图片输出 ${fmtTokens(m.image)}` : ''].filter(Boolean).join(' · ');
      return `<div class="meter model" title="${esc(parts + ' token' + (m.images ? `\n约 ${m.images} 张图（按 1K 分辨率算）` : ''))}"><div class="meter-top"><span>${esc(m.name)}</span><b>${m.priced ? '' : '估价 '}${fmtSmall(m.cost, cur)}</b></div>
        <div class="meter-bar"><i style="width:${Math.max(1.5, (m.cost / top) * 100)}%"></i></div>
        <small>${fmtTokens(m.in + m.text + m.image)} token${imgs(m.images)} · ${parts}</small></div>`;
    }).join('');
    const notes = [
      g.warn ? `<p class="usage-note">${esc(g.warn)}</p>` : '',
      g.stale ? `<p class="usage-note err">赠金快照超过 6 周了，估算可能不全：去 Console 看一眼赠金剩余，更新到配置文件里。</p>` : '',
    ].join('');
    return `${notes}${credit}<div class="stats">
        <div><small>今天</small><b>${fmtSmall(g.today.cost, cur)}</b><small>${fmtTokens(g.today.tokens)} token${imgs(g.today.images)}</small></div>
        <div><small>最近 7 天</small><b>${fmtSmall(g.week.cost, cur)}</b><small>${fmtTokens(g.week.tokens)} token${imgs(g.week.images)}</small></div>
        <div><small>本月</small><b>${fmtSmall(g.month.cost, cur)}</b><small>${fmtTokens(g.month.tokens)} token</small></div>
      </div>
      <div class="spark-h">每天花费<small>鼠标移到柱子上看各模型</small></div>
      <div class="spark">${bars}</div>
      ${rows ? `<div class="usage-sub">最近 7 天 · 按模型</div>${rows}` : ''}
      <p class="usage-note value-note">金额 = token × 官方单价（1 美元 = ${fmtMoney(g.rate, cur, 3)}），几分钟延迟；${g.has_export ? `赠金每天按真实账单核对一次，已核对到 ${esc(g.billed_until)}，之后的按估算` : '赠金在账单导出有数据后每天按真实账单核对一次'}。</p>
      <div class="usage-links"><a data-url="g_spend">AI Studio 花费 ↗</a><a data-url="g_credits">Console 赠金 ↗</a>${g.has_export ? '' : '<a data-url="g_export" title="可选：打开后用真实账单核对赠金，误差更小">账单导出 ↗</a>'}</div>`;
  }

  // GitHub：Actions 每月免费额度（按美元算，只有私有仓库占额度）+ Pages 部署次数
  const fmtGb = (x) => (x > 0 && x < 0.01 ? '<0.01' : String(+x.toFixed(2)));

  function ghActions(b) {
    if (b.need_scope) return `<p class="usage-note">读账单需要给本机的 GitHub CLI 多开一个 <code>user</code> 权限。点下面的按钮会弹出命令行窗口：按回车打开浏览器，粘贴验证码（已自动复制），确认授权，再回来点「刷新」。</p>
      <div class="key-row"><button class="btn btn-primary btn-sm" id="gh-login">授权读取账单</button></div>`;
    if (b.error) return `<p class="usage-note err">${esc(b.error)}</p><div class="usage-links"><a id="gh-login">重新授权</a><a data-url="gh_billing">去网页看 ↗</a></div>`;
    const pct = b.quota ? (b.used / b.quota) * 100 : 0;
    const level = pct >= 95 ? 'danger' : pct >= 80 ? 'warn' : '';
    const meter = b.quota
      ? `<div class="meter credit ${level}"><div class="meter-top"><span>本月免费额度 剩余</span><b>${fmtUsd(b.remaining)}<small> / ${fmtUsd(b.quota)}</small></b></div>
        <div class="meter-bar"><i style="width:${Math.min(100, pct)}%"></i></div>
        <small>已用 ${fmtSmall(b.used, 'USD')}（${pct > 0 && pct < 1 ? '<1' : Math.round(pct)}%） · ${b.days_left} 天后重置</small></div>`
      : `<p class="usage-note">不认识的套餐「${esc(b.plan)}」，不知道免费额度是多少。本月占额度的消耗：${fmtSmall(b.used, 'USD')}</p>`;
    const min = (n) => `${n.toLocaleString('en-US')} 分钟`;
    const machines = b.machines.map((m) => `<div class="gh-row" title="占额度 ${fmtSmall(m.used, 'USD')}，免费 ${fmtSmall(m.free, 'USD')}"><span>${esc(m.name)}</span><small>${min(m.minutes)}</small><b>${fmtSmall(m.used + m.free, 'USD')}</b></div>`).join('');
    const repos = b.repos.map((r) => `<div class="gh-row" title="${esc(r.name)}"><span>${esc(r.name)}</span><small>${min(r.minutes)}</small><b>${fmtSmall(r.cost, 'USD')}</b></div>`).join('');
    const space = [['Actions 存储', b.storage], ['Git LFS 存储', b.lfs]].filter(([, s]) => s.quota)
      .map(([n, s]) => `<div class="gh-row"><span>${n}</span><small>免费 ${s.quota} GB</small><b>${fmtGb(s.used)} GB</b></div>`).join('');
    return `${meter}<div class="stats">
        <div title="私有仓库跑 Actions，从免费额度里扣。这个月从私有改成公开的仓库会漏算，可能比 GitHub 网页少几分钱"><small>占额度</small><b>${fmtSmall(b.used, 'USD')}</b><small>${min(b.minutes.quota)}</small></div>
        <div title="公开仓库跑 Actions、GitHub 自带的 Pages 部署都免费，不扣额度"><small>不占额度</small><b>${fmtSmall(b.free, 'USD')}</b><small>${min(b.minutes.free)}</small></div>
        <div title="超出免费额度后真正要付的钱"><small>实际扣费</small><b>${fmtUsd(b.billed)}</b><small>${b.month} 月至今</small></div>
      </div>
      ${repos ? `<div class="usage-sub">最占额度的仓库</div><div class="gh-list">${repos}</div>` : ''}
      ${machines ? `<div class="usage-sub">按机器（含不占额度的）</div><div class="gh-list">${machines}</div>` : ''}
      ${space ? `<div class="usage-sub">存储</div><div class="gh-list">${space}</div>` : ''}
      <div class="usage-links"><a data-url="gh_billing">GitHub 账单 ↗</a><a data-url="gh_usage">每天明细 ↗</a></div>`;
  }

  function ghPages(p) {
    if (p.error) return `<p class="usage-note err">${esc(p.error)}</p>`;
    const max = Math.max(...p.daily.map((d) => d.count), 1);
    const bars = p.daily.map((d) => `<div title="${esc(d.label)}：部署 ${d.count} 次">
        <i style="height:${Math.max(d.count ? 8 : 2, Math.round((d.count / max) * 100))}%"></i><small>${esc(d.label)}</small></div>`).join('');
    const top = p.top.map((r) => `<div class="gh-row" title="${esc(r.name)}"><span>${esc(r.name)}</span><b>${r.count} 次</b></div>`).join('');
    const h = p.hour;
    const hot = h.count >= h.limit * 0.8 ? `<p class="usage-note err">${esc(h.repo)} 一小时内部署了 ${h.count} 次，接近每小时 ${h.limit} 次的限制。</p>` : '';
    return `${hot}<div class="stats">
        <div><small>今天</small><b>${p.today}</b><small>次部署</small></div>
        <div><small>最近 7 天</small><b>${p.week}</b><small>次部署</small></div>
        <div><small>本月</small><b>${p.month}</b><small>${p.sites} 个网站</small></div>
      </div>
      <div class="spark-h">每天部署次数</div><div class="spark">${bars}</div>
      ${top ? `<div class="usage-sub">本月部署最多</div><div class="gh-list">${top}</div>` : ''}
      <p class="usage-note value-note">Pages 部署免费，不占 Actions 额度，也没有总次数上限。限制是每个网站每小时 ${h.limit} 次、最大 1 GB、每月流量约 100 GB（GitHub 不提供流量数据）。</p>`;
  }

  function usageGithub(g) {
    const sec = (title, sub, html) => `<div class="usage-sec"><div class="usage-h">${title}<small>${esc(sub)}</small></div>${html}</div>`;
    if (!g) return '';
    if (g.need_cli) return sec('GitHub', '', `<p class="usage-note">用本机的 GitHub CLI 读取，先装上再登录。</p><div class="usage-links"><a data-url="gh_cli">安装 GitHub CLI ↗</a></div>`);
    if (g.need_login) return sec('GitHub', '', `<p class="usage-note">登录一次 GitHub 后显示 Actions 免费额度和 Pages 部署次数。</p><div class="key-row"><button class="btn btn-primary btn-sm" id="gh-login">登录 GitHub</button></div>`);
    if (g.error) return sec('GitHub', '', `<p class="usage-note err">${esc(g.error)}</p>`);
    return sec('GitHub Actions', g.billing.plan ? `${g.login} · ${g.billing.plan}` : g.login, ghActions(g.billing)) + sec('GitHub Pages', '网站部署', ghPages(g.pages));
  }

  // 订阅里用掉的 token 按 API 官方价格折算（今天 / 7 天 / 30 天，按模型分开）
  const RANGES = { today: '今天', '7d': '7 天', '30d': '30 天' };
  const prefGet = (k, d) => { try { return localStorage.getItem(k) || d; } catch (e) { return d; } };
  const prefSet = (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} };
  let usageTab = prefGet('usageTab', 'sub');
  let usageRange = prefGet('usageRange', 'today');
  if (!RANGES[usageRange]) usageRange = 'today';
  let lastUsage = null;

  function usageValue(t) {
    if (!t) return '';
    if (t.error) return `<p class="usage-note err">${esc(t.error)}</p>`;
    const v = t[usageRange];
    const seg = `<div class="seg seg-sm" id="usage-range">${Object.entries(RANGES).map(([k, label]) =>
      `<button data-range="${k}" class="${k === usageRange ? 'on' : ''}">${label}</button>`).join('')}</div>`;
    if (!v.total.msgs) return `${seg}<p class="usage-note">${RANGES[usageRange] === '今天' ? '今天' : '这段时间'}还没有用过 Claude Code。</p>`;
    const top = Math.max(...v.models.map((m) => m.cost), 0.01);
    const rows = v.models.map((m) => {
      const detail = `输入 ${fmtTokens(m.input)} · 输出 ${fmtTokens(m.output)} · 缓存写入 ${fmtTokens(m.cache_write)} · 缓存读取 ${fmtTokens(m.cache_read)} · ${m.msgs} 次调用`;
      return `<div class="meter model" title="${esc(detail)}"><div class="meter-top"><span>${esc(m.name)}</span><b>${m.priced ? (m.estimated ? '估价 ' : '') + fmtUsd(m.cost) : '价格未知'}</b></div>
        <div class="meter-bar"><i style="width:${Math.max(1.5, (m.cost / top) * 100)}%"></i></div>
        <small>${fmtTokens(m.tokens)} token · 输出 ${fmtTokens(m.output)} · 缓存读取 ${fmtTokens(m.cache_read)}</small></div>`;
    }).join('');
    let chart = '';
    if (v.daily) {
      const max = Math.max(...v.daily.map((d) => d.cost), 0.01);
      const dense = v.daily.length > 10;
      const bars = v.daily.map((d, i) => {
        const tip = `${d.label}：折合 ${fmtUsd(d.cost)}，${fmtTokens(d.tokens)} token` +
          d.models.map(([n, c, k]) => `\n${n}：${fmtUsd(c)}（${fmtTokens(k)} token）`).join('');
        const label = !dense || (v.daily.length - 1 - i) % 7 === 0 ? d.label : '';  // 30 天：每周标一个日期
        return `<div title="${esc(tip)}"><i style="height:${Math.max(d.cost ? 8 : 2, Math.round((d.cost / max) * 100))}%"></i><small>${esc(label)}</small></div>`;
      }).join('');
      chart = `<div class="spark-h">每天折合<small>鼠标移到柱子上看各模型</small></div><div class="spark${dense ? ' dense' : ''}">${bars}</div>`;
    }
    return `${seg}<div class="value-total"><b>${fmtUsd(v.total.cost)}</b><small>${fmtTokens(v.total.tokens)} token · ${v.total.msgs} 次调用</small></div>
      ${rows}${chart}
      <p class="usage-note value-note">按 Anthropic API 官方价格估算（含缓存读写），只是参考：订阅额度内不会另外收费。</p>`;
  }

  function renderUsage(u) {
    lastUsage = u;
    const TABS = { sub: '订阅额度', api: 'Claude API', gemini: 'Gemini API', github: 'GitHub' };
    if (!TABS[usageTab]) usageTab = 'sub';
    const tabs = `<div class="seg usage-tabs" id="usage-tabs">${Object.entries(TABS).map(([k, label]) =>
      `<button data-tab="${k}" class="${usageTab === k ? 'on' : ''}">${label}</button>`).join('')}</div>`;
    const body = usageTab === 'api'
      ? `<div class="usage-sec"><div class="usage-h">Claude API<small>Claude Console</small></div>${usageApi(u.api)}</div>`
      : usageTab === 'gemini'
      ? `<div class="usage-sec"><div class="usage-h">Gemini API<small>Google AI Studio</small></div>${usageGemini(u.gemini)}</div>`
      : usageTab === 'github' ? usageGithub(u.github)
      : `<div class="usage-sec"><div class="usage-h">Claude 订阅<small>本机 Claude Code</small></div>${usageSub(u.sub)}</div>
         <div class="usage-sec"><div class="usage-h">折合 API 价格<small>本机所有 Claude Code 会话</small></div>${usageValue(u.tokens)}</div>`;
    pop.innerHTML = `${tabs}${body}<div class="usage-foot"><span>更新于 ${esc(u.time)}</span><a id="usage-refresh">刷新</a></div>`;
    pop.querySelectorAll('#usage-tabs button').forEach((b) => b.onclick = () => {
      usageTab = b.dataset.tab; prefSet('usageTab', usageTab); renderUsage(lastUsage); pop.scrollTop = 0;
    });
    pop.querySelectorAll('#gem-login').forEach((b) => b.onclick = async () => {
      const r = await api.gemini_login();
      if (r.ok) toast('在弹出的浏览器里授权，完成后点「刷新」', 'success'); else toast(r.error, 'error');
    });
    pop.querySelectorAll('#gh-login').forEach((b) => b.onclick = async () => {
      const r = await api.github_login();
      if (r.ok) toast('在弹出的窗口里按回车，浏览器授权后回来点「刷新」', 'success'); else toast(r.error, 'error');
    });
    pop.querySelectorAll('#usage-range button').forEach((b) => b.onclick = () => {
      usageRange = b.dataset.range; prefSet('usageRange', usageRange); renderUsage(lastUsage);
    });
    pop.querySelectorAll('[data-url]').forEach((a) => a.onclick = () => api.open_url(a.dataset.url));
    const refresh = pop.querySelector('#usage-refresh');
    refresh.onclick = () => openUsage(true);
    const save = pop.querySelector('#admin-key-save');
    if (save) {
      const inp = pop.querySelector('#admin-key');
      const submit = async () => {
        if (!inp.value.trim()) return;
        save.disabled = true; save.textContent = '验证中…';
        const r = await api.set_admin_key(inp.value);
        inp.value = '';
        if (r.ok) { toast('已保存，正在读取 API 用量', 'success'); openUsage(true); }
        else { toast(r.error, 'error'); save.disabled = false; save.textContent = '保存'; }
      };
      save.onclick = submit;
      inp.onkeydown = (e) => { if (e.key === 'Enter') submit(); };
    }
    const clear = pop.querySelector('#admin-key-clear');
    if (clear) clear.onclick = async () => { await api.clear_admin_key(); toast('已移除 Admin API key'); openUsage(true); };
  }

  async function openUsage(force) {
    if (!pop || !pop.classList.contains('usage-pop')) {
      closePop();
      pop = el('div', 'popover usage-pop');
      document.body.appendChild(pop); syncHold();
      const r = $('#btn-usage').getBoundingClientRect();
      pop.style.top = `${r.bottom + 6}px`; pop.style.right = '8px'; pop.style.transformOrigin = 'top right';
    }
    const mine = pop;
    mine.innerHTML = '<div class="usage-loading">正在读取用量…</div>';
    const u = await api.usage(!!force);
    if (pop === mine) renderUsage(u);
  }
  $('#btn-usage').onclick = () => openUsage(false);

  async function checkUpdate() {
    toast('正在检查更新…');
    const r = await api.check_update();
    if (r.error) toast(r.error, 'error');
    else if (!r.available) toast(`已是最新版本 v${r.current}`, 'success');
    else {
      // Python 会推 update 事件显示提示条；提示条在随手记 / 搜索 / 手机界面下是藏起来的，先回到主界面
      if (N.open) closeNote(false);
      if (S.open) closeSearch();
      if (P.open) closePhone();
      toast(`发现新版本 v${r.version}，点上方「立即更新」`, 'success');
    }
  }
  $('#btn-update').onclick = () => {
    if (busy) { toast('等当前任务做完再更新，或先点停止'); return; }
    handlers.update({ state: 'downloading', pct: 0 });
    api.do_update();
  };
  $('#btn-update-close').onclick = () => { $('#update-bar').hidden = true; };

  $('#btn-history').onclick = async (e) => {
    const anchor = e.currentTarget;
    const rows = await api.history();
    if (!rows.length) { toast('还没有历史对话'); return; }
    popup(anchor, rows.map((r) => ({
      html: `<span>${esc(r.title)}</span><time>${esc(r.time)}</time>`,
      run: async () => {
        window.bot.clear();
        const list = await api.resume(r.id);
        for (const m of list) {
          if (m.role === 'user') add(el('div', 'msg user', esc(m.text)));
          else add(el('div', 'msg bot', md(m.text)));
        }
        add(el('div', 'notice', '已恢复这段对话，可以继续聊'));
        toBottom(true);
      },
    })), 'history-list');
  };
  $('#btn-new').onclick = () => { if (busy) api.stop(); api.new_chat(); window.bot.clear(); input.focus(); };
  $('#btn-hide').onclick = () => api.hide();
  function setPin(on) {
    $('#btn-pin').classList.toggle('active', on);
    $('#btn-pin').title = on ? '已固定（点一下改为自动收起）' : '自动收起：鼠标离开就滑到屏幕右边缘，碰一下边缘再出来（点一下固定）';
  }
  $('#btn-pin').onclick = async () => { const on = await api.toggle_pin(); setPin(on); toast(on ? '已固定，不会自动收起' : '自动收起：鼠标碰屏幕右边缘就出来'); };

  // ---------------- 3D 数字分身（同 liyucheng.me；加载失败就留着小时钟 Logo） ----------------
  let avatar = null;
  function applyLook(l) {
    if (window.fluid) fluid.set({ color: l.fluid_color, opacity: l.fluid_opacity });
    $('#avatar').style.setProperty('--avatar-size', `${l.avatar_size}px`);
  }
  async function loadAvatar() {
    try {
      const { initAvatar3D } = await import('./avatar.js');
      avatar = await initAvatar3D($('#avatar'), {
        modelUrl: 'avatar/avatar-kid.glb',
        badge: { url: 'avatar/badge-unimore.png', size: 0.017, offset: [0.055, 0.085, 0.108] },
      });
      $('#avatar').classList.add('on');
      avatar.setBusy(busy);
      if ($('#welcome').style.display === 'none') avatar.pause();
    } catch (e) { console.warn('3D 形象加载失败，用 Logo 代替', e); }
  }

  const SWATCHES = [['#af52de', '紫'], ['#007aff', '蓝'], ['#5ac8fa', '青'], ['#34c759', '绿'], ['#ff9500', '橙'], ['#ff2d55', '粉'], ['#1d1d1f', '墨']];
  function openLook() {
    closePop();
    const l = state.look;
    pop = el('div', 'popover look-pop');
    pop.innerHTML = `<div class="look-h">墨迹颜色</div>
      <div class="swatches">${SWATCHES.map(([c, n]) => `<button class="sw${c === l.fluid_color ? ' on' : ''}" data-c="${c}" title="${n}" style="--c:${c}"></button>`).join('')}
        <label class="sw custom" title="自定义颜色"><input type="color" value="${l.fluid_color}"></label></div>
      <div class="look-h">墨迹浓淡 <span id="op-v">${Math.round(l.fluid_opacity * 100)}%</span></div>
      <input type="range" id="op" min="0" max="100" value="${Math.round(l.fluid_opacity * 100)}">
      <div class="look-h">形象大小 <span id="sz-v">${l.avatar_size}px</span></div>
      <input type="range" id="sz" min="80" max="360" step="10" value="${l.avatar_size}">
      <p class="look-note">在面板空白处移动鼠标就能看到墨迹。透明度拉到 0 就关掉。</p>`;
    document.body.appendChild(pop); syncHold();
    const r = $('#btn-settings').getBoundingClientRect();
    pop.style.top = `${r.bottom + 6}px`; pop.style.right = '8px'; pop.style.transformOrigin = 'top right';
    let timer = 0;
    const save = () => { applyLook(l); clearTimeout(timer); timer = setTimeout(() => api.set_look(l), 300); };
    const pick = (c) => { l.fluid_color = c; pop.querySelectorAll('.sw').forEach((b) => b.classList.toggle('on', b.dataset.c === c)); save(); };
    pop.querySelectorAll('.sw[data-c]').forEach((b) => b.onclick = () => pick(b.dataset.c));
    pop.querySelector('input[type=color]').oninput = (e) => pick(e.target.value);
    pop.querySelector('#op').oninput = (e) => { l.fluid_opacity = e.target.value / 100; pop.querySelector('#op-v').textContent = `${e.target.value}%`; save(); };
    pop.querySelector('#sz').oninput = (e) => {
      l.avatar_size = +e.target.value; pop.querySelector('#sz-v').textContent = `${e.target.value}px`;
      if ($('#welcome').style.display === 'none') window.bot.clear();  // 在对话里调大小时回到欢迎页看效果
      save();
    };
  }

  // ---------------- 清理 AI 缓存：单独的窗口（bot/cleaner/），窗口出来后面板自动收起 ----------------
  async function openCleaner() {
    toast('正在打开缓存清理…');
    const r = await api.open_cleaner(document.documentElement.dataset.theme);
    if (!r.ok) toast(r.error, 'error');
  }

  // ---------------- 分享当前 WiFi：手机相机扫码直接连，名称和密码可以复制了发给别人 ----------------
  async function openWifi() {
    closePop();
    const box = pop = el('div', 'popover wifi-pop', '<div class="wifi-wait"><div class="spinner"></div>正在读取当前 WiFi…</div>');
    document.body.appendChild(box); syncHold();
    const r = $('#btn-settings').getBoundingClientRect();
    box.style.top = `${r.bottom + 6}px`; box.style.right = '8px'; box.style.transformOrigin = 'top right';
    let w;
    try { w = await api.wifi_share(); } catch (e) { w = { ok: false, error: '读取 WiFi 失败' }; }
    if (pop !== box) return;  // 读取期间已经被关掉
    if (!w.ok) { box.innerHTML = `<div class="wifi-wait err">${esc(w.error)}</div>`; return; }
    const open = w.type === 'nopass';
    box.innerHTML = `<img class="wifi-qr" src="${w.qr}" alt="WiFi 二维码">
      <div class="wifi-name">${esc(w.ssid)}</div>
      ${open ? '<div class="wifi-pwd">无密码</div>' : '<div class="wifi-pwd"><span id="wf-pwd">••••••••</span><button class="wifi-link" id="wf-show">显示</button></div>'}
      <p class="look-note">手机用系统相机扫这个码就能连上，不用装软件（微信扫不行）。</p>
      <div class="wifi-actions">
        <button class="btn btn-primary btn-sm" data-k="code">复制名称和密码</button>
        ${open ? '' : '<button class="btn btn-sm" data-k="pwd">只复制密码</button>'}
      </div>`;
    const copy = (text, msg) => navigator.clipboard.writeText(text).then(() => toast(msg, 'success'), () => toast('复制失败', 'error'));
    box.querySelector('[data-k="code"]').onclick = () => copy(w.message, '已复制，发给对方即可');
    if (open) return;
    box.querySelector('[data-k="pwd"]').onclick = () => copy(w.password, '密码已复制');
    let shown = false;
    box.querySelector('#wf-show').onclick = (e) => {
      shown = !shown;
      box.querySelector('#wf-pwd').textContent = shown ? w.password : '••••••••';
      e.target.textContent = shown ? '隐藏' : '显示';
    };
  }

  // ---------------- 文件搜索（替代 Everything：只搜文档、图片、视频、音乐、压缩包、软件） ----------------
  const S = { open: false, q: '', cat: 'all', sort: 'smart', items: [], total: 0, more: false, sel: -1, gen: 0, loading: false, index: null };
  const CATS = [['all', '全部'], ['doc', '文档'], ['image', '图片'], ['video', '视频'], ['audio', '音乐'], ['archive', '压缩包'], ['app', '应用'], ['folder', '文件夹']];
  const SORTS = { smart: ['智能排序', '常用的、刚改过的、名字最像的排前面'], recent: ['最近修改', ''], name: ['名称', ''], size: ['大小', '大文件在前'] };
  const sInput = $('#s-input'), sList = $('#s-list');
  const iconCache = new Map();
  let iconQueue = [], iconBusy = false, sTimer = 0;

  function terms(q) {
    return (q.match(/"[^"]+"|\S+/g) || []).map((t) => t.replace(/"/g, '').toLowerCase())
      .filter((t) => t && !/^(ext:|!)/.test(t) && !/[*?\\/]/.test(t));
  }
  function highlight(name, ts) {
    const low = name.toLowerCase(), marks = new Array(name.length).fill(false);
    for (const t of ts) { let i = low.indexOf(t); while (i >= 0) { for (let k = i; k < i + t.length; k++) marks[k] = true; i = low.indexOf(t, i + t.length); } }
    let out = '', on = false;
    for (let i = 0; i < name.length; i++) {
      if (marks[i] !== on) { out += marks[i] ? '<mark>' : '</mark>'; on = marks[i]; }
      out += esc(name[i]);
    }
    return out + (on ? '</mark>' : '');
  }
  const fmtCount = (n) => (n >= 1e4 ? `${trim(n / 1e4)} 万` : n.toLocaleString());

  function renderCats() {
    $('#s-cats').innerHTML = CATS.map(([k, v]) => `<button class="s-cat${k === S.cat ? ' on' : ''}" data-k="${k}">${v}</button>`).join('');
    $('#s-cats').querySelectorAll('.s-cat').forEach((b) => b.onclick = () => { S.cat = b.dataset.k; renderCats(); runSearch(true); sInput.focus(); });
    $('#s-sort').textContent = SORTS[S.sort][0];
  }

  function renderStatus() {
    const st = S.index; const box = $('#s-status');
    if (!st) { box.textContent = ''; return; }
    if (st.state === 'ready') box.textContent = `已索引 ${fmtCount(st.files)} 个文件 · 实时更新${st.built ? ` · ${st.built} 全盘核对` : ''}`;
    else box.innerHTML = `<i class="spin"></i>${st.state === 'loading' ? '正在载入索引…' : `正在建立索引… 已找到 ${fmtCount(st.scanned || 0)} 个${st.files ? '（先搜旧的）' : ''}`}`;
  }

  function rowHtml(it, i) {
    const ts = terms(S.q);
    const cached = iconCache.get(it.path);
    const thumb = it.cat === 'image' || it.cat === 'video';
    const ico = cached ? `<img src="${cached}" alt="">` : `<span class="s-ext">${esc((it.ext || (it.cat === 'folder' ? '' : '?')).slice(0, 4))}</span>`;
    const side = [it.time, it.size].filter(Boolean).map((x) => `<span>${esc(x)}</span>`).join('');
    return `<div class="s-row${i === S.sel ? ' sel' : ''}" data-i="${i}">
      <div class="s-ico${thumb ? ' thumb' : ''}">${it.cat === 'folder' && !cached ? '<span class="s-ext">📁</span>' : ico}</div>
      <div class="s-main"><div class="s-name" title="${esc(it.path)}">${highlight(it.name, ts)}</div><div class="s-dir" title="${esc(it.dir_path)}">${esc(it.dir)}</div></div>
      <div class="s-side">${side}</div>
      <button class="s-act" title="打开所在文件夹（Ctrl+Enter）"><svg class="ico" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg></button>
    </div>`;
  }

  function renderList(r, append) {
    if (!append) sList.scrollTop = 0;
    if (!S.items.length) {
      if (S.q) sList.innerHTML = `<div class="s-empty"><b>没有找到「${esc(S.q)}」</b>换个关键词，或者少打几个字试试。<br>只搜文档、图片、视频、音乐、压缩包和软件，<br>系统文件、程序文件和代码不在范围内。</div>`;
      else sList.innerHTML = `<div class="s-empty"><b>输入文件名就能找</b>按你打开的习惯排序：常用的、刚改过的在前面。
        <ul class="s-tips"><li><code>合同 2024</code> 多个词空格分开</li><li><code>*.pdf</code> <code>ext:docx;xlsx</code> 按类型</li>
        <li><code>下载\\ 发票</code> 限定在某个文件夹里</li><li><code>!备份</code> 排除</li>
        <li><code>↑↓</code> 选择 · <code>Enter</code> 打开 · <code>Ctrl+Enter</code> 打开位置 · <code>Tab</code> 切换类型</li></ul></div>`;
      return;
    }
    const head = !S.q ? '<div class="s-head">最近打开</div>' : '';
    const html = S.items.map(rowHtml).join('');
    sList.innerHTML = head + html + (S.more ? '<div class="s-more">往下滚动加载更多</div>' : '');
    queueIcons(S.items);
  }

  function setCount(r) {
    const c = $('#s-count');
    if (!S.q) c.textContent = r && r.items.length ? `最近打开的 ${r.items.length} 个` : '';
    else c.textContent = `${S.total.toLocaleString()} 个结果${r && r.ms != null ? ` · ${r.ms} ms` : ''}`;
  }

  async function runSearch(reset) {
    if (!api) return;
    const gen = ++S.gen;
    const offset = reset ? 0 : S.items.length;
    S.loading = true;
    const r = await api.search(S.q, S.cat, S.sort, offset);
    S.loading = false;
    if (gen !== S.gen) return;  // 已经又打了字
    S.index = { state: r.state, files: r.files, scanned: r.scanned, built: r.built }; renderStatus();
    if (reset) { S.items = r.items; S.sel = r.items.length ? 0 : -1; } else S.items = S.items.concat(r.items);
    S.total = r.total; S.more = !!r.more;
    renderList(r, !reset); setCount(r);
  }

  function queueIcons(items) {
    for (const it of items) if (!iconCache.has(it.path) && !iconQueue.some((x) => x.path === it.path)) iconQueue.push({ path: it.path, cat: it.cat, ext: it.ext });
    pumpIcons();
  }
  async function pumpIcons() {
    if (iconBusy || !iconQueue.length || !api) return;
    iconBusy = true;
    const batch = iconQueue.splice(0, 24);
    try {
      const got = await api.search_icons(batch);
      for (const it of batch) {
        if (!(it.path in got)) { iconQueue.push(it); continue; }  // 这次没来得及，下次再要
        iconCache.set(it.path, got[it.path] || '');
        if (!got[it.path]) continue;
        S.items.forEach((x, i) => {
          if (x.path !== it.path) return;
          const box = sList.querySelector(`.s-row[data-i="${i}"] .s-ico`);
          if (box) box.innerHTML = `<img src="${got[it.path]}" alt="">`;
        });
      }
      if (iconCache.size > 3000) iconCache.clear();
    } catch (e) { console.warn(e); }
    iconBusy = false;
    if (iconQueue.length && S.open) setTimeout(pumpIcons, 0);
  }

  function select(i, scroll = true) {
    if (!S.items.length) return;
    S.sel = Math.max(0, Math.min(S.items.length - 1, i));
    sList.querySelectorAll('.s-row.sel').forEach((r) => r.classList.remove('sel'));
    const row = sList.querySelector(`.s-row[data-i="${S.sel}"]`);
    if (row) { row.classList.add('sel'); if (scroll) row.scrollIntoView({ block: 'nearest' }); }
    if (S.sel >= S.items.length - 5 && S.more && !S.loading) runSearch(false);
  }

  async function openItem(it, how = 'open') {
    if (!it) return;
    const r = how === 'reveal' ? await api.search_reveal(it.path, S.q) : await api.search_open(it.path, S.q);
    if (r && !r.ok) toast(r.error, 'error');
  }

  function itemMenu(it, x, y) {
    const anchor = { getBoundingClientRect: () => ({ left: x, right: x, top: y, bottom: y }) };
    const isDir = it.cat === 'folder';
    popup(anchor, [
      { label: isDir ? '打开文件夹' : '打开', hint: 'Enter', run: () => openItem(it) },
      { label: '打开所在位置', hint: 'Ctrl+Enter', run: () => openItem(it, 'reveal') },
      '-',
      ...(isDir ? [] : [{ label: '复制文件', hint: '可直接粘贴到微信、文件夹', run: async () => { await api.search_copy(it.path, 'file'); toast('已复制文件，可以粘贴了', 'success'); } }]),
      { label: '复制路径', run: async () => { await api.search_copy(it.path, 'path'); toast('已复制路径', 'success'); } },
      { label: '让 Bot 处理这个文件…', run: () => { closeSearch(); window.bot.prefill(`${isDir ? '文件夹' : '文件'}：${it.path}\n`); } },
      '-',
      { label: '属性', run: () => api.search_props(it.path) },
    ]);
  }

  function openSearch() {
    if (P.open) closePhone();
    if (N.open) closeNote(false);
    if (K.open) closeVault(false);
    if (!S.open) {
      S.open = true; app.classList.add('searching'); renderCats();
      if (api) api.set_searching(true);
      runSearch(true);
    }
    sInput.focus(); sInput.select(); syncHold();
  }
  function closeSearch() {
    S.open = false; app.classList.remove('searching');
    if (api) api.set_searching(false);
    syncHold(); input.focus();
  }

  $('#btn-search').onclick = () => (S.open ? closeSearch() : openSearch());
  sInput.addEventListener('input', () => {
    S.q = sInput.value.trim(); $('#s-clear').hidden = !sInput.value;
    clearTimeout(sTimer); sTimer = setTimeout(() => runSearch(true), S.q.length === 1 ? 220 : 90);
    syncHold();
  });
  sInput.addEventListener('focus', syncHold);
  sInput.addEventListener('blur', syncHold);
  $('#s-clear').onclick = () => { sInput.value = ''; S.q = ''; $('#s-clear').hidden = true; runSearch(true); sInput.focus(); };
  sInput.addEventListener('keydown', (e) => {
    if (e.isComposing) return;
    if (e.key === 'ArrowDown') { e.preventDefault(); select(S.sel + 1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); select(S.sel - 1); }
    else if (e.key === 'PageDown') { e.preventDefault(); select(S.sel + 8); }
    else if (e.key === 'PageUp') { e.preventDefault(); select(S.sel - 8); }
    else if (e.key === 'Enter') { e.preventDefault(); openItem(S.items[Math.max(0, S.sel)], e.ctrlKey ? 'reveal' : 'open'); }
    else if (e.key === 'Tab') {
      e.preventDefault();
      const i = CATS.findIndex(([k]) => k === S.cat);
      S.cat = CATS[(i + (e.shiftKey ? CATS.length - 1 : 1)) % CATS.length][0]; renderCats(); runSearch(true);
    } else if (e.key === 'Escape') {
      e.preventDefault(); e.stopPropagation();
      if (sInput.value) $('#s-clear').onclick(); else closeSearch();
    }
  });
  sList.addEventListener('click', (e) => {
    const row = e.target.closest('.s-row'); if (!row) return;
    const i = +row.dataset.i;
    if (e.target.closest('.s-act')) { openItem(S.items[i], 'reveal'); return; }
    select(i, false);
  });
  sList.addEventListener('dblclick', (e) => { const row = e.target.closest('.s-row'); if (row && !e.target.closest('.s-act')) openItem(S.items[+row.dataset.i]); });
  sList.addEventListener('contextmenu', (e) => {
    const row = e.target.closest('.s-row'); if (!row) return;
    e.preventDefault(); select(+row.dataset.i, false); itemMenu(S.items[+row.dataset.i], e.clientX, e.clientY);
  });
  sList.addEventListener('scroll', () => { if (S.more && !S.loading && sList.scrollTop + sList.clientHeight > sList.scrollHeight - 200) runSearch(false); });
  $('#search').addEventListener('keydown', (e) => { if (e.key === 'Escape' && e.target !== sInput) { e.preventDefault(); closeSearch(); } });
  $('#s-sort').onclick = (e) => popup(e.currentTarget, Object.entries(SORTS).map(([k, [name, hint]]) => ({
    html: `<span class="menu-label">${esc(name)}${hint ? `<small>${esc(hint)}</small>` : ''}</span>`, checked: k === S.sort,
    run: () => { S.sort = k; renderCats(); runSearch(true); sInput.focus(); },
  })));
  $('#s-rebuild').onclick = async () => { await api.search_rebuild(); toast('开始重新扫描，大约半分钟，期间照常可以搜'); S.index = { ...(S.index || {}), state: 'scanning', scanned: 0 }; renderStatus(); };


  // ---------------- 手机投屏（Android：scrcpy；iPhone：AirPlay 只能看） ----------------
  var P = { open: false, st: null, timer: 0, tab: 'qr', qr: null, target: null, busy: {} };
  const phoneIcon = (cls = '') => `<i class="dev-ico ${cls}"></i>`;

  function phoneDevices() { return (P.st && P.st.devices || []).filter((d) => d.state === 'device'); }
  function phoneTarget() {
    const ready = phoneDevices();
    if (P.target && ready.some((d) => d.serial === P.target)) return P.target;
    const live = ready.find((d) => P.st.mirrors.includes(d.serial));
    return (live || ready[0] || {}).serial || null;
  }

  async function phoneRefresh() {
    if (!api) return;
    try { P.st = await api.phone_state(); } catch (e) { console.warn(e); return; }
    $('#btn-phone').classList.toggle('live', P.st.mirrors.length > 0);
    if (P.open) renderPhone();
  }
  function phonePoll() {
    clearTimeout(P.timer);
    if (!P.open || P.view === 'server') return;
    const fast = (P.st && P.st.download && 'pct' in P.st.download) || (P.st && P.st.pairing && ['waiting', 'pairing', 'connecting'].includes(P.st.pairing.state));
    P.timer = setTimeout(async () => { await phoneRefresh(); phonePoll(); }, fast ? 700 : 1600);
  }

  function renderPhone() {
    const st = P.st; if (!st || P.view === 'server') return;
    // 首次使用：下载投屏组件
    const setup = $('#ph-setup'), main = $('#ph-main');
    if (!st.tools) {
      main.hidden = true; setup.hidden = false;
      const dl = st.download;
      let body;
      if (dl && 'pct' in dl) body = `<div class="ph-bar"><i style="width:${dl.pct}%"></i></div><p>正在下载… ${dl.mb || 0} MB（${dl.pct}%）</p>`;
      else body = `${dl && dl.error ? `<p style="color:var(--danger)">${esc(dl.error)}</p>` : ''}<button class="btn btn-primary" id="ph-dl">${dl && dl.error ? '重试' : '下载投屏组件（约 11 MB）'}</button>`;
      setup.innerHTML = `<div class="ph-card ph-hero">${phoneIcon()}<b>把手机搬到电脑上</b>
        <p>手机画面实时显示在电脑上，用鼠标点、用键盘打字，声音也从电脑出来。文件拖进去就传到手机，两边剪贴板自动同步。</p><p>第一次用要下载开源投屏组件 scrcpy（含 adb）。</p>${body}</div>`;
      const b = $('#ph-dl'); if (b) b.onclick = async () => { await api.phone_setup(); await phoneRefresh(); phonePoll(); };
      return;
    }
    setup.hidden = true; main.hidden = false;
    renderDevices(); renderPairing(); renderIos(); renderPhoneSettings();
    $('#ph-foot').innerHTML = `投屏组件：scrcpy ${esc(st.version || '')}（开源，Genymobile） · <a id="ph-shots">打开手机截图文件夹</a>`;
    $('#ph-shots').onclick = () => api.phone_open_shots();
  }

  function deviceCard(d) {
    const live = P.st.mirrors.includes(d.serial);
    const sub = [];
    if (d.state === 'device') {
      if (d.os) sub.push(esc(d.os));
      sub.push(`<span class="tag">${d.wireless ? '无线' : 'USB'}</span>`);
      if (d.battery != null) sub.push(`电量 ${d.battery}%`);
      if (live) sub.push('<span class="tag live">投屏中</span>');
    } else if (d.state === 'unauthorized') sub.push('<span class="tag warn">等待手机授权</span>');
    else sub.push(`<span class="tag warn">${d.state === 'offline' ? '连接断开' : esc(d.state)}</span>`);
    const busy = P.busy[d.serial];
    let actions = '', hint = '';
    if (d.state === 'device') {
      actions = live
        ? `<button class="btn btn-sm btn-primary" data-a="focus">回到投屏窗口</button><button class="btn btn-sm" data-a="stop">结束投屏</button>`
        : `<button class="btn btn-sm btn-primary" data-a="mirror">${busy === 'mirror' ? '<i class="ph-busy"></i>正在打开' : '投屏'}</button>`;
      actions += `<button class="btn btn-sm" data-a="shot">截图</button>`;
      if (!d.wireless) actions += `<button class="btn btn-sm" data-a="wireless" title="打开手机的无线调试端口，之后可以拔掉数据线">${busy === 'wireless' ? '<i class="ph-busy"></i>切换中' : '切换到无线'}</button>`;
      else actions += `<button class="btn btn-sm" data-a="disconnect">断开</button>`;
    } else if (d.state === 'unauthorized') {
      hint = '解锁手机，在弹出的「允许 USB 调试吗？」里点<b>允许</b>（建议勾上「一律允许使用这台计算机进行调试」）。没弹出的话拔插一下数据线。';
    } else {
      hint = d.wireless ? '无线连接断开了。确认手机和电脑在同一个 Wi-Fi，再在下面重新连接。' : '拔插一下数据线；还不行就在开发者选项里关掉再打开 USB 调试。';
      actions = d.wireless ? `<button class="btn btn-sm" data-a="disconnect">移除</button>` : '';
    }
    return `<div class="ph-card" data-serial="${esc(d.serial)}"><div class="dev">${phoneIcon(live ? 'on' : d.state === 'device' ? '' : 'wait')}
      <div class="dev-main"><div class="dev-name" title="${esc(d.serial)}">${esc(d.name)}</div><div class="dev-sub">${sub.join('')}</div></div></div>
      ${actions ? `<div class="dev-actions">${actions}</div>` : ''}${hint ? `<div class="dev-hint">${hint}</div>` : ''}</div>`;
  }

  // 连过、现在没连上的手机：一直留在「我的手机」里，说清楚为什么没连上、要做什么
  const KNOWN_STATE = {
    refused: (usb) => usb
      ? ['无线端口关着', '手机重启后会这样。<b>用数据线插一下电脑</b>，Bot 会自动重新打开无线，连上后就能拔线。手机上弹出「允许 USB 调试吗？」时点允许。']
      : ['无线调试没开', '在手机的开发者选项里打开<b>无线调试</b>，Bot 会自动连上，不用再扫码。'],
    away: () => ['没找到手机', '手机连上和电脑同一个 Wi-Fi 后会自动连上。'],
    unauthorized: () => ['等待手机授权', '解锁手机，在弹出的「允许调试」里勾上「始终允许」，再点<b>允许</b>。'],
    restoring: () => ['正在恢复无线', '先别拔线。手机上弹出「允许 USB 调试吗？」时点<b>允许</b>。'],
  };
  function knownCard(k) {
    const [tag, hint] = (KNOWN_STATE[k.status] || (() => ['正在找手机', '']))(k.addr.endsWith(':5555'));
    const last = new Date(k.ts * 1000);
    const busy = P.busy[k.addr];
    return `<div class="ph-card" data-serial="${esc(k.addr)}"><div class="dev">${phoneIcon('wait')}
      <div class="dev-main"><div class="dev-name" title="${esc(k.addr)}">${esc(k.name)}</div>
      <div class="dev-sub"><span class="tag warn">${tag}</span>上次连接 ${last.getMonth() + 1} 月 ${last.getDate()} 日</div></div></div>
      <div class="dev-actions"><button class="btn btn-sm btn-primary" data-a="reconnect"${busy ? ' disabled' : ''}>${busy ? '<i class="ph-busy"></i>连接中' : '连接'}</button>
      <button class="btn btn-sm" data-a="forget">忘记</button></div>${hint ? `<div class="dev-hint">${hint}</div>` : ''}</div>`;
  }

  function renderDevices() {
    const box = $('#ph-devices'), list = P.st.devices || [], offline = (P.st.known || []).filter((k) => !k.online);
    const sig = JSON.stringify([list, offline, P.st.mirrors, P.busy, P.st.nearby]);
    if (box.dataset.sig === sig) return;  // 没变就不重画（免得按钮闪）
    box.dataset.sig = sig;
    box.innerHTML = list.length || offline.length ? list.map(deviceCard).join('') + offline.map(knownCard).join('')
      : `<div class="ph-card ph-empty"><b>还没有连上手机</b>${(P.st.nearby || []).length ? `同一个 Wi-Fi 里发现 ${P.st.nearby.length} 台开着无线调试的手机（${P.st.nearby.map((n) => esc(n.host)).join('、')}），用下面的二维码配对一次就能用`
        : '手机打开「无线调试」，用下面的二维码配对一次，以后自动连上'}${P.st.error ? `<br><span style="color:var(--danger)">${esc(P.st.error)}</span>` : ''}</div>`;
    box.querySelectorAll('[data-a]').forEach((b) => b.onclick = () => phoneAction(b.closest('[data-serial]').dataset.serial, b.dataset.a, b));
    const ready = phoneDevices();
    $('#ph-send').hidden = !ready.length;
    const t = phoneTarget();
    const name = (ready.find((d) => d.serial === t) || {}).name;
    $('#ph-text').placeholder = ready.length > 1 ? `打字发到「${name}」当前的输入框（中文也行），Enter 发送` : '在这里打字（中文也行），按 Enter 发到手机当前的输入框';
  }

  async function phoneAction(serial, a, btn) {
    if (a === 'reconnect') {
      P.busy[serial] = a; renderDevices();
      const r = await api.phone_reconnect(serial);
      delete P.busy[serial];
      toast(r.ok ? '已连接' : r.error, r.ok ? 'success' : 'error');
      phoneRefresh();
      return;
    }
    if (a === 'forget') {  // 点两下才删，免得误点
      if (!btn.dataset.sure) { btn.dataset.sure = 1; btn.textContent = '确定忘记？'; return; }
      await api.phone_forget(serial); phoneRefresh();
      return;
    }
    P.target = serial;
    if (a === 'mirror') {
      P.busy[serial] = 'mirror'; renderDevices();
      const r = await api.phone_mirror(serial);
      if (r && !r.ok) toast(r.error, 'error');
      setTimeout(() => { delete P.busy[serial]; phoneRefresh(); }, 2500);
    } else if (a === 'focus') await api.phone_mirror(serial);
    else if (a === 'stop') { await api.phone_stop(serial); phoneRefresh(); }
    else if (a === 'shot') {
      const r = await api.phone_shot(serial);
      toast(r.ok ? '截图已保存并复制，可以直接粘贴' : r.error, r.ok ? 'success' : 'error');
    } else if (a === 'wireless') {
      P.busy[serial] = 'wireless'; renderDevices();
      const r = await api.phone_wireless(serial);
      delete P.busy[serial];
      toast(r.ok ? '已切换到无线，现在可以拔掉数据线了' : r.error, r.ok ? 'success' : 'error');
      phoneRefresh();
    } else if (a === 'disconnect') { await api.phone_disconnect(serial); phoneRefresh(); }
  }

  async function phoneSendText() {
    const box = $('#ph-text'), text = box.value;
    const serial = phoneTarget();
    if (!text.trim() || !serial) return;
    const r = await api.phone_text(serial, text);
    if (r.ok) { box.value = ''; toast('已发到手机', 'success'); } else {
      if (r.need_mirror) { toast('中文要通过投屏窗口粘贴，正在打开投屏…'); await api.phone_mirror(serial); setTimeout(() => phoneSendText(), 3500); } else toast(r.error, 'error');
    }
    syncHold();
  }
  $('#ph-text').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); phoneSendText(); }
  });
  $('#ph-text').addEventListener('input', syncHold);
  $('#ph-text-go').onclick = phoneSendText;

  // 连接方式
  function phoneTab(t) {
    P.tab = t;
    $('#ph-tabs').querySelectorAll('button').forEach((b) => b.classList.toggle('on', b.dataset.t === t));
    document.querySelectorAll('.ph-tab').forEach((x) => { x.hidden = x.dataset.t !== t; });
    if (t === 'qr' && !P.qr) startQr();
    if (t !== 'qr' && P.qr) { api.phone_pair_cancel(); P.qr = null; $('#ph-qr').innerHTML = ''; }
    syncHold();
  }
  $('#ph-tabs').querySelectorAll('button').forEach((b) => b.onclick = () => phoneTab(b.dataset.t));
  async function startQr() {
    $('#ph-qr').innerHTML = '<div class="qr-msg"><i class="ph-busy"></i>正在生成二维码…</div>';
    P.qr = await api.phone_pair_qr();
    $('#ph-qr').innerHTML = `<img src="${P.qr.qr}" alt="配对二维码"><div class="qr-msg" id="qr-msg">用手机的「使用二维码配对设备」扫这个码</div>`;
    phoneRefresh(); phonePoll();
  }
  function renderPairing() {
    if (!P.qr && P.tab === 'qr' && !$('#ph-qr').children.length) {
      $('#ph-qr').innerHTML = '<button class="btn btn-sm" id="qr-show">显示配对二维码</button>';
      $('#qr-show').onclick = startQr;
    }
    const p = P.st.pairing, msg = $('#qr-msg');
    if (!p || !msg || !P.qr) return;
    msg.className = `qr-msg ${p.state === 'error' ? 'err' : p.state === 'done' ? 'ok' : ''}`;
    const spin = ['pairing', 'connecting'].includes(p.state) ? '<i class="ph-busy"></i>' : '';
    msg.innerHTML = spin + esc(p.message) + (p.state === 'error' ? ' <a id="qr-retry" style="cursor:pointer;color:var(--accent-text)">刷新</a>' : '');
    const retry = $('#qr-retry'); if (retry) retry.onclick = startQr;
    if (p.state === 'done' && !P.qrDone) {
      P.qrDone = true; toast('手机已无线连接', 'success');
      setTimeout(() => { P.qrDone = false; if (P.qr) { P.qr = null; api.phone_pair_cancel(); $('#ph-qr').innerHTML = ''; } }, 1500);
    }
  }
  $('#ph-pair-go').onclick = async () => {
    const b = $('#ph-pair-go'); b.innerHTML = '<i class="ph-busy"></i>正在配对'; b.disabled = true;
    const r = await api.phone_pair_code($('#ph-pair-addr').value, $('#ph-pair-code').value);
    b.textContent = '配对并连接'; b.disabled = false;
    if (r.ok) { toast(r.serial ? '配对成功，已连接' : '配对成功。再在「直接连接」里填无线调试页面上的 IP 地址和端口', 'success'); $('#ph-pair-code').value = ''; }
    else toast(r.error, 'error');
    phoneRefresh();
  };
  async function phoneConnect(addr) {
    if (!addr.trim()) return;
    const b = $('#ph-connect'); b.innerHTML = '<i class="ph-busy"></i>连接中'; b.disabled = true;
    const r = await api.phone_connect(addr);
    b.textContent = '连接'; b.disabled = false;
    toast(r.ok ? '已连接' : r.error, r.ok ? 'success' : 'error');
    phoneRefresh();
  }
  $('#ph-connect').onclick = () => phoneConnect($('#ph-addr').value);
  $('#ph-addr').addEventListener('keydown', (e) => { if (e.key === 'Enter') phoneConnect($('#ph-addr').value); });
  function renderIos() {
    const box = $('#ph-ios'), sig = String(P.st.iphone);
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    box.innerHTML = `<p>苹果不允许电脑控制 iPhone（这个功能只在 Mac 上有），在 Windows 上只能用 <b>AirPlay 屏幕镜像</b>把画面投过来看，不能用鼠标点。</p>
      <ol class="ph-steps"><li>iPhone 和电脑连同一个 Wi-Fi</li><li>电脑上打开 AirPlay 接收端${P.st.iphone ? '' : '（第一次要先安装开源的 uxplay-windows）'}</li>
      <li>iPhone 从右上角下拉控制中心 → <b>屏幕镜像</b> → 选这台电脑</li></ol>
      <button class="btn btn-sm" id="ph-ios-go">${P.st.iphone ? '打开 AirPlay 接收端' : '下载 uxplay-windows（GitHub）↗'}</button>`;
    $('#ph-ios-go').onclick = async () => {
      const r = await api.phone_iphone();
      toast(r.started ? '已打开接收端，在 iPhone 控制中心点「屏幕镜像」' : '已在浏览器打开下载页，装好后回来点这里', 'success');
    };
  }

  const MAX_SIZES = [[0, '原画（最清楚）'], [1920, '1920'], [1280, '1280（省流量）'], [1024, '1024（最流畅）']];
  function renderPhoneSettings() {
    const box = $('#ph-settings'), s = P.st.settings, sig = JSON.stringify(s);
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    const sw = (k, label, sub) => `<div class="set-row"><label>${label}<small>${sub}</small></label><button class="switch${s[k] ? ' on' : ''}" data-k="${k}" role="switch" aria-checked="${!!s[k]}"></button></div>`;
    box.innerHTML = sw('audio', '声音从电脑播放', '需要 Android 11 及以上；关掉则声音留在手机上')
      + sw('screen_off', '投屏时手机熄屏', '省电、防偷看，电脑上照常操作')
      + sw('on_top', '投屏窗口置顶', '一直浮在其他窗口上面')
      + `<div class="set-row"><label>画质<small>卡顿的话调低一点</small></label><select data-k="max_size">${MAX_SIZES.map(([v, n]) => `<option value="${v}"${+s.max_size === v ? ' selected' : ''}>${n}</option>`).join('')}</select></div>`
      + `<div class="set-row"><label>键盘打字<small>${s.keyboard === 'uhid' ? '电脑键盘当成手机的实体键盘，用手机输入法打中文' : '用电脑的输入法直接打字，中文也行'}</small></label>
        <select data-k="keyboard"><option value="sdk"${s.keyboard !== 'uhid' ? ' selected' : ''}>电脑输入</option><option value="uhid"${s.keyboard === 'uhid' ? ' selected' : ''}>手机输入法</option></select></div>`;
    box.querySelectorAll('.switch').forEach((b) => b.onclick = async () => { P.st.settings = await api.phone_set(b.dataset.k, !s[b.dataset.k]); renderPhoneSettings(); });
    box.querySelectorAll('select').forEach((x) => x.onchange = async () => { P.st.settings = await api.phone_set(x.dataset.k, x.value); renderPhoneSettings(); });
  }

  function openPhone(focus, view) {
    if (S.open) closeSearch();
    if (N.open) closeNote(false);
    if (K.open) closeVault(false);
    if (!P.open) { P.open = true; app.classList.add('phoning'); }
    setView(view || P.view);
    phoneRefresh().then(() => {
      if (P.view !== 'phone') return;
      phonePoll();
      if (P.tab === 'qr' && !P.qr && P.st && P.st.tools && !(P.st.devices || []).length && !(P.st.known || []).length) startQr();
      if (focus === 'text') { const t = $('#ph-text'); if (!$('#ph-send').hidden) { t.focus(); } } });
    syncHold();
  }
  function closePhone() {
    P.open = false; app.classList.remove('phoning'); clearTimeout(P.timer); clearTimeout(V.timer);
    if (P.qr) { api.phone_pair_cancel(); P.qr = null; $('#ph-qr').innerHTML = ''; }
    syncHold(); input.focus();
  }
  $('#btn-phone').onclick = () => (P.open ? closePhone() : openPhone());
  $('#ph-close').onclick = closePhone;
  $('#phone').addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closePhone(); } });
  $('#phone').addEventListener('input', syncHold);
  $('#phone').addEventListener('focusout', () => setTimeout(syncHold, 0));

  // ---------------- 我的服务器（SSH：随时看状态、跑几条命令、打开终端） ----------------
  const V = { st: null, timer: 0, detail: {}, cons: {}, hist: {}, hpos: {}, running: {}, form: null, adding: false, importing: {}, editCmds: {}, armed: null };
  const fmtB = (b) => {
    if (b == null) return '–';
    const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0;
    while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
    return `${b >= 100 || i === 0 ? Math.round(b) : b.toFixed(1)} ${u[i]}`;
  };
  const fmtUp = (s) => (s == null ? '' : s >= 86400 ? `${Math.floor(s / 86400)} 天` : s >= 3600 ? `${Math.floor(s / 3600)} 小时` : `${Math.max(1, Math.floor(s / 60))} 分钟`);
  const pct = (u) => (u && u.total ? Math.round((u.used / u.total) * 100) : null);
  const lvl = (p) => (p >= 90 ? 'danger' : p >= 75 ? 'warn' : '');
  // 面板里直接敲的命令：这些会删数据 / 停服务 / 重启，要按两次 Enter
  const SV_DANGER = /\brm\s|\b(reboot|shutdown|poweroff|halt|mkfs\S*|dd|kill|pkill|killall|userdel)\b|\bsystemctl\s+(stop|restart|disable|kill)\b|\bdocker(\s+compose|-compose)?\s+(rm|rmi|stop|kill|down|prune|system\s+prune)\b|\b(DROP|TRUNCATE)\b/i;

  const VIEWS = { phone: ['手机投屏', '在电脑上直接用鼠标键盘操作手机'], server: ['我的服务器', '随时看状态，跑几条命令，或者打开 SSH 终端'] };
  try { P.view = localStorage.getItem('dv-view') === 'server' ? 'server' : 'phone'; } catch (e) { P.view = 'phone'; }
  function setView(v) {
    P.view = v;
    try { localStorage.setItem('dv-view', v); } catch (e) { /* 无痕模式 */ }
    $('#dv-tabs').querySelectorAll('button').forEach((b) => b.classList.toggle('on', b.dataset.v === v));
    $('#ph-title-b').textContent = VIEWS[v][0]; $('#ph-title-s').textContent = VIEWS[v][1];
    $('#sv-main').hidden = v !== 'server';
    if (v === 'server') {
      $('#ph-setup').hidden = true; $('#ph-main').hidden = true;
      clearTimeout(P.timer);
      if (P.qr) { api.phone_pair_cancel(); P.qr = null; $('#ph-qr').innerHTML = ''; }
      if (P.open) serverRefresh(true).then(serverPoll);
    } else {
      clearTimeout(V.timer);
      if (P.open) {
        renderPhone(); phonePoll();
        if (P.tab === 'qr' && !P.qr && P.st && P.st.tools && !(P.st.devices || []).length && !(P.st.known || []).length) startQr();
      }
    }
    $('#ph-scroll').scrollTop = 0;
    syncHold();
  }
  $('#dv-tabs').querySelectorAll('button').forEach((b) => b.onclick = () => { if (P.view !== b.dataset.v) setView(b.dataset.v); });

  async function serverRefresh(refresh) {
    if (!api) return;
    try { V.st = await api.server_state(!!refresh); } catch (e) { console.warn(e); return; }
    if (P.open && P.view === 'server') renderServers();
  }
  function serverPoll() {
    clearTimeout(V.timer);
    if (!P.open || P.view !== 'server') return;
    V.timer = setTimeout(async () => { await serverRefresh(true); serverPoll(); }, 3000);
  }

  function renderServers() {
    const st = V.st; if (!st) return;
    const list = $('#sv-list'), servers = st.servers || [];
    $('#sv-live').textContent = servers.length ? '每 3 秒刷新' : '';
    // 卡片只建一次，之后只更新状态区，命令框里正在打的字不会丢
    const keep = new Set(servers.map((s) => s.id));
    list.querySelectorAll('.sv-card').forEach((c) => { if (!keep.has(c.dataset.id)) c.remove(); });
    const empty = list.querySelector('.ph-empty');
    if (servers.length && empty) empty.remove();
    servers.forEach((s, i) => {
      let card = list.querySelector(`.sv-card[data-id="${CSS.escape(s.id)}"]`);
      if (!card) card = makeCard(s);
      if (list.children[i] !== card) list.insertBefore(card, list.children[i] || null);
      updateCard(card, s);
    });
    if (!servers.length && !list.querySelector('.ph-empty')) list.innerHTML = '<div class="ph-card ph-empty"><b>还没有添加服务器</b>填上 SSH 地址和登录方式，就能在这里随时看 CPU、内存、磁盘，跑几条命令</div>';
    renderImport(); renderForm();
  }

  function makeCard(s) {
    const card = el('div', 'ph-card sv-card');
    card.dataset.id = s.id;
    card.innerHTML = `<div class="sv-body"></div>
      <div class="dev-actions">
        <button class="btn btn-sm btn-primary" data-a="term" title="在 Windows Terminal 里打开一个真正的 SSH 会话">终端</button>
        <button class="btn btn-sm" data-a="cons">命令</button>
        <button class="btn btn-sm sv-more" data-a="more" title="修改、排序、删除">
          <svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg></button>
      </div>
      <div class="sv-cons" hidden>
        <div class="sv-chips"></div>
        <div class="sv-cmdrow"><span class="sv-prompt">$</span><input class="sv-cmd" spellcheck="false" autocomplete="off" placeholder="输入命令，Enter 执行（↑ 翻历史）"><button class="btn btn-sm" data-a="run">执行</button></div>
        <div class="sv-out" hidden></div>
      </div>`;
    const id = s.id;
    card.querySelector('[data-a="term"]').onclick = async () => {
      const r = await api.server_terminal(id);
      toast(r.ok ? (r.password ? '已打开终端，在里面输一次密码' : '已打开 SSH 终端') : r.error, r.ok ? 'success' : 'error');
    };
    card.querySelector('[data-a="cons"]').onclick = () => toggleCons(card, id);
    card.querySelector('[data-a="more"]').onclick = (e) => serverMenu(e.currentTarget, id);
    card.querySelector('[data-a="run"]').onclick = () => runCmd(card, id);
    const inp = card.querySelector('.sv-cmd');
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); runCmd(card, id); return; }
      const h = V.hist[id] || [];
      if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && h.length) {
        e.preventDefault();
        let p = V.hpos[id] ?? h.length;
        p = Math.max(0, Math.min(h.length, p + (e.key === 'ArrowUp' ? -1 : 1)));
        V.hpos[id] = p; inp.value = h[p] || '';
      }
    });
    inp.addEventListener('input', () => { V.armed = null; });
    card.querySelector('.sv-body').addEventListener('click', (e) => {
      const a = e.target.closest('[data-a]'); if (!a) return;
      if (a.dataset.a === 'detail') { V.detail[id] = !V.detail[id]; renderServers(); }
      else if (a.dataset.a === 'retry') serverRefresh(true);
    });
    if (V.cons[id]) toggleCons(card, id, true);
    return card;
  }

  function meter(label, p, sub) {
    return `<div class="sv-m ${p == null ? '' : lvl(p)}"><small>${label}</small><b>${p == null ? '–' : p + '<i>%</i>'}</b>
      <div class="meter-bar"><i style="width:${p == null ? 0 : Math.min(100, p)}%"></i></div><em>${sub}</em></div>`;
  }

  function updateCard(card, s) {
    const stt = s.status || {}, x = stt.stats;
    renderChips(card, s);
    const sig = JSON.stringify([s, V.detail[s.id]]);
    if (card.dataset.sig === sig) return;
    card.dataset.sig = sig;
    const state = stt.state === 'ok' ? 'ok' : stt.state === 'error' ? 'err' : 'wait';
    const tag = { ok: '<span class="tag ok">在线</span>', err: '<span class="tag warn">连不上</span>', wait: '<span class="tag">连接中</span>' }[state];
    const sub = [];
    if (x && x.os) sub.push(esc(x.os));
    if (x && x.uptime != null) sub.push(`已运行 ${fmtUp(x.uptime)}`);
    sub.push(`<span title="${s.auth === 'password' ? '密码登录' : '密钥登录'}">${esc(s.user)}@${esc(s.host)}${+s.port !== 22 ? ':' + s.port : ''}</span>`);
    let html = `<div class="dev"><i class="sv-ico ${state}"></i>
      <div class="dev-main"><div class="dev-name"><span>${esc(s.name)}</span>${tag}</div><div class="dev-sub">${sub.join('<i class="sv-sep"></i>')}</div></div></div>`;
    if (x) {
      const root = (x.disks || [])[0];
      html += `<div class="sv-meters${stt.stale ? ' stale' : ''}">
        ${meter('CPU', x.cpu == null ? null : Math.round(x.cpu), `${x.ncpu || '?'} 核 · 负载 ${x.load ? x.load[0].toFixed(2) : '–'}`)}
        ${meter('内存', pct(x.mem), x.mem ? `${fmtB(x.mem.used)} / ${fmtB(x.mem.total)}` : '')}
        ${meter(root && root.mount !== '/' ? `磁盘 ${esc(root.mount)}` : '磁盘', pct(root), root ? `${fmtB(root.used)} / ${fmtB(root.total)}` : '')}</div>`;
      const line = [];
      if (x.net) line.push(`<span title="下载 / 上传">↓ ${fmtB(x.net.rx)}/s　↑ ${fmtB(x.net.tx)}/s</span>`);
      if ((x.docker || []).length) line.push(`<span>Docker ${x.docker.filter((d) => d.state === 'running').length}/${x.docker.length} 在跑</span>`);
      if ((x.failed || []).length) line.push(`<span class="bad">${x.failed.length} 个服务挂了</span>`);
      line.push(`<a data-a="detail">${V.detail[s.id] ? '收起' : '详情'}</a>`);
      html += `<div class="sv-line">${line.join('')}</div>`;
      if (V.detail[s.id]) html += detailHtml(x);
    } else if (state === 'wait') {
      html += '<div class="sv-wait"><i class="ph-busy"></i>正在连接…</div>';
    }
    if (state === 'err') html += `<div class="dev-hint">${esc(stt.error || '连接出错')}${x ? '（上面是之前的数据）' : ''} <a data-a="retry">重试</a></div>`;
    card.querySelector('.sv-body').innerHTML = html;
  }

  function detailHtml(x) {
    const rows = [];
    rows.push('<div class="sv-dh">最忙的进程<small>最近 0.5 秒</small></div>');
    rows.push((x.top || []).length ? x.top.map((t) => `<div class="sv-row"><span>${esc(t.name)}</span><small>PID ${esc(t.pid)}</small><b>${t.cpu.toFixed(1)}%</b></div>`).join('')
      : '<div class="sv-row"><span class="mute">都很闲</span></div>');
    rows.push('<div class="sv-dh">磁盘和内存</div>');
    for (const d of x.disks || []) {
      const p = pct(d);
      rows.push(`<div class="sv-row"><span>${esc(d.mount)}</span><i class="sv-mini ${lvl(p)}"><i style="width:${p}%"></i></i><small>${fmtB(d.used)} / ${fmtB(d.total)}</small></div>`);
    }
    if (x.swap) { const p = pct(x.swap); rows.push(`<div class="sv-row"><span>交换分区</span><i class="sv-mini ${lvl(p)}"><i style="width:${p}%"></i></i><small>${fmtB(x.swap.used)} / ${fmtB(x.swap.total)}</small></div>`); }
    if ((x.docker || []).length) {
      rows.push('<div class="sv-dh">Docker 容器</div>');
      rows.push(x.docker.map((d) => `<div class="sv-row"><i class="sv-dot ${d.state === 'running' ? 'on' : d.state === 'restarting' ? 'warn' : ''}"></i><span>${esc(d.name)}</span><small>${esc(d.status)}</small></div>`).join(''));
    }
    if ((x.failed || []).length) {
      rows.push('<div class="sv-dh">失败的服务</div>');
      rows.push(x.failed.map((f) => `<div class="sv-row"><i class="sv-dot bad"></i><span>${esc(f)}</span></div>`).join(''));
    }
    const meta = [x.host && `主机名 ${esc(x.host)}`, x.arch && esc(x.arch), x.load && `负载 ${x.load.map((l) => l.toFixed(2)).join(' / ')}`, x.users != null && `${x.users} 个登录会话`].filter(Boolean);
    rows.push(`<div class="sv-meta">${meta.join(' · ')}</div>`);
    return `<div class="sv-detail">${rows.join('')}</div>`;
  }

  function renderChips(card, s) {
    const box = card.querySelector('.sv-chips');
    if (V.editCmds[s.id]) return;  // 正在编辑常用命令
    const sig = JSON.stringify(s.commands);
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    box.innerHTML = (s.commands || []).map((c, i) => `<button class="sv-chip" data-i="${i}" title="${esc(c.cmd)}">${esc(c.name)}</button>`).join('')
      + '<button class="sv-chip sv-chip-edit" data-i="edit" title="增删改常用命令">编辑</button>';
    box.querySelectorAll('.sv-chip').forEach((b) => b.onclick = () => {
      if (b.dataset.i === 'edit') { editCmds(card, s); return; }
      const c = s.commands[+b.dataset.i];
      card.querySelector('.sv-cmd').value = c.cmd; runCmd(card, s.id);
    });
  }

  function editCmds(card, s) {
    V.editCmds[s.id] = true;
    const box = card.querySelector('.sv-chips');
    box.dataset.sig = '';
    box.innerHTML = `<div class="sv-cmd-edit"><small>一行一条：<code>名字 | 命令</code>，顺序就是按钮的顺序</small>
      <textarea class="input" rows="7" spellcheck="false">${esc((s.commands || []).map((c) => `${c.name} | ${c.cmd}`).join('\n'))}</textarea>
      <div class="sv-form-actions"><button class="btn btn-sm btn-primary" data-k="save">保存</button><button class="btn btn-sm" data-k="cancel">取消</button></div></div>`;
    const ta = box.querySelector('textarea'); ta.focus();
    box.querySelector('[data-k="cancel"]').onclick = () => { delete V.editCmds[s.id]; renderChips(card, s); syncHold(); };
    box.querySelector('[data-k="save"]').onclick = async () => {
      const cmds = ta.value.split('\n').map((l) => l.trim()).filter(Boolean).map((l) => {
        const i = l.indexOf('|');
        return i > 0 ? { name: l.slice(0, i).trim(), cmd: l.slice(i + 1).trim() } : { name: l.slice(0, 12), cmd: l };
      });
      s.commands = await api.server_commands(s.id, cmds);
      delete V.editCmds[s.id]; renderChips(card, s); toast('常用命令已保存', 'success'); syncHold();
      serverRefresh(false);
    };
  }

  function toggleCons(card, id, show) {
    const c = card.querySelector('.sv-cons');
    V.cons[id] = show ?? c.hidden;
    c.hidden = !V.cons[id];
    card.querySelector('[data-a="cons"]').classList.toggle('on', V.cons[id]);
    if (V.cons[id] && show == null) card.querySelector('.sv-cmd').focus();
    syncHold();
  }

  async function runCmd(card, id) {
    const inp = card.querySelector('.sv-cmd'), cmd = inp.value.trim();
    if (!cmd || V.running[id]) return;
    if (SV_DANGER.test(cmd) && V.armed !== id + cmd) {
      V.armed = id + cmd;
      toast('这条命令会删数据 / 停服务 / 重启，确定的话再按一次 Enter');
      return;
    }
    V.armed = null;
    const h = (V.hist[id] = (V.hist[id] || []).filter((x) => x !== cmd)); h.push(cmd); if (h.length > 50) h.shift();
    V.hpos[id] = h.length;
    V.running[id] = true;
    const run = card.querySelector('[data-a="run"]'); run.innerHTML = '<i class="ph-busy"></i>运行中'; run.disabled = true;
    const out = card.querySelector('.sv-out');
    out.hidden = false;
    out.innerHTML = `<div class="sv-out-h"><code>${esc(cmd)}</code><span><i class="ph-busy"></i>运行中…</span></div>`;
    let r;
    try { r = await api.server_run(id, cmd); } catch (e) { r = { ok: false, error: String(e) }; }
    V.running[id] = false; run.textContent = '执行'; run.disabled = false;
    inp.value = ''; syncHold();
    if (!r.ok) {
      out.innerHTML = `<div class="sv-out-h"><code>${esc(cmd)}</code><span class="bad">没执行成功</span></div><pre>${esc(r.error)}</pre>`;
      return;
    }
    const s = ((V.st && V.st.servers) || []).find((x) => x.id === id) || {};
    const saved = (s.commands || []).some((c) => c.cmd === cmd);
    out.innerHTML = `<div class="sv-out-h"><code title="${esc(cmd)}">${esc(cmd)}</code>
      <span class="${r.code === 0 ? '' : 'bad'}">${r.code === 0 ? '完成' : r.code === -1 ? '超时' : '退出码 ' + r.code} · ${(r.ms / 1000).toFixed(1)} 秒</span>
      ${saved ? '' : '<a data-k="save" title="加到上面的常用命令按钮里">存为常用</a>'}<a data-k="copy">复制</a><a data-k="clear">清空</a></div>
      <pre>${esc(r.output.replace(/\s+$/, '')) || '<span class="mute">（没有输出）</span>'}</pre>`;
    const pre = out.querySelector('pre'); pre.scrollTop = pre.scrollHeight;
    out.querySelector('[data-k="copy"]').onclick = () => { navigator.clipboard.writeText(r.output).then(() => toast('已复制', 'success')); };
    out.querySelector('[data-k="clear"]').onclick = () => { out.hidden = true; out.innerHTML = ''; };
    const sv = out.querySelector('[data-k="save"]');
    if (sv) sv.onclick = async () => {
      const name = cmd.replace(/^sudo\s+/, '').split(/\s+/).slice(0, 2).join(' ').slice(0, 14);
      s.commands = await api.server_commands(id, [...(s.commands || []), { name, cmd }]);
      sv.remove(); toast(`已存为「${name}」，可以在「编辑」里改名`, 'success');
      renderChips(card, s);
    };
    inp.focus();
  }

  function serverMenu(anchor, id) {
    const servers = V.st.servers || [], i = servers.findIndex((s) => s.id === id), s = servers[i];
    if (!s) return;
    const items = [
      { label: '修改连接信息', run: () => { V.form = { ...s }; V.adding = true; renderForm(true); } },
      { label: '刷新状态', run: () => serverRefresh(true) },
    ];
    if (i > 0) items.push({ label: '往上移', run: async () => { await api.server_move(id, -1); serverRefresh(false); } });
    if (i < servers.length - 1) items.push({ label: '往下移', run: async () => { await api.server_move(id, 1); serverRefresh(false); } });
    items.push('-', { label: '删除这台服务器', run: () => setTimeout(() => popup(anchor, [
      { header: `删除「${s.name}」？只是从 Bot 里移除，服务器本身不受影响` },
      { label: '删除', run: async () => { await api.server_remove(id); toast('已删除'); serverRefresh(false); } },
      { label: '取消', run: () => {} },
    ]), 150) });
    popup(anchor, items);
  }

  function renderImport() {
    const box = $('#sv-import'), hosts = V.st.ssh_hosts || [];
    const sig = JSON.stringify([hosts, V.importing]);
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    box.innerHTML = hosts.length ? `<div class="ph-card"><div class="ph-form-h">在 ~/.ssh/config 里找到 ${hosts.length} 台<small>你已经用 ssh 连过的服务器，点一下直接加进来</small></div>
      ${hosts.map((h) => `<div class="known" data-alias="${esc(h.alias)}"><span>${esc(h.alias)}</span><small>${esc(h.user ? h.user + '@' : '')}${esc(h.host)}</small>
        ${V.importing[h.alias] ? '<a><i class="ph-busy"></i>连接中</a>' : '<a data-k="add">添加</a>'}</div>`).join('')}</div>` : '';
    box.querySelectorAll('[data-k="add"]').forEach((a) => a.onclick = async () => {
      const h = hosts.find((x) => x.alias === a.closest('[data-alias]').dataset.alias);
      const form = { name: h.alias, host: h.host, port: h.port, user: h.user, auth: 'key', key: h.key, alias: h.alias };
      if (!h.user) { V.form = form; V.adding = true; renderForm(true); toast('~/.ssh/config 里没写用户名，补上再添加'); return; }
      V.importing[h.alias] = true; renderImport();
      const r = await api.server_save(form);
      delete V.importing[h.alias];
      if (r.ok) toast(`已添加 ${h.alias}`, 'success');
      else { toast(r.error, 'error'); V.form = { ...form, error: r.error }; V.adding = true; renderForm(true); }
      serverRefresh(true);
    });
  }

  function renderForm(scroll) {
    const box = $('#sv-add'), servers = V.st.servers || [];
    const open = V.adding || !servers.length;
    const f = V.form || { auth: 'key', port: 22 };
    const sig = JSON.stringify([open, V.form, V.st.keys]);
    if (box.dataset.sig === sig) { if (scroll) box.scrollIntoView({ behavior: 'smooth', block: 'center' }); return; }
    box.dataset.sig = sig;
    $('#sv-add-h').firstChild.textContent = f.id ? `修改「${f.name}」` : '添加服务器';
    if (!open) {
      box.className = 'ph-card sv-add-btn';
      box.innerHTML = '<button class="btn btn-sm" id="sv-add-open">＋ 添加服务器</button>';
      $('#sv-add-open').onclick = () => { V.adding = true; renderForm(true); $('#sv-f-host').focus(); };
      return;
    }
    box.className = 'ph-card sv-form';
    const keys = V.st.keys || [];
    const keyOpts = [['', '自动（默认密钥 / ssh-agent）'], ...keys.map((k) => [k, k.replace('~/.ssh/', '')])];
    if (f.key && !keys.includes(f.key)) keyOpts.push([f.key, f.key]);
    box.innerHTML = `
      <input class="input" id="sv-f-name" placeholder="名字（可以不填，比如「博客服务器」）" value="${esc(f.name || '')}">
      <div class="ph-row"><input class="input" id="sv-f-host" placeholder="地址：IP 或域名" spellcheck="false" value="${esc(f.host || '')}"><input class="input ph-code" id="sv-f-port" placeholder="端口" inputmode="numeric" value="${esc(f.port || 22)}"></div>
      <input class="input" id="sv-f-user" placeholder="用户名（如 root、ubuntu）" spellcheck="false" value="${esc(f.user || '')}">
      <div class="seg seg-sm" id="sv-f-auth"><button data-v="key" class="${f.auth !== 'password' ? 'on' : ''}">密钥登录</button><button data-v="password" class="${f.auth === 'password' ? 'on' : ''}">密码登录</button></div>
      <div data-auth="key"${f.auth === 'password' ? ' hidden' : ''}><select class="input" id="sv-f-key">${keyOpts.map(([v, n]) => `<option value="${esc(v)}"${v === (f.key || '') ? ' selected' : ''}>${esc(n)}</option>`).join('')}</select>
        <small class="sv-f-tip">公钥要先放进服务器的 ~/.ssh/authorized_keys</small></div>
      <div data-auth="password"${f.auth === 'password' ? '' : ' hidden'}><input class="input" id="sv-f-pw" type="password" autocomplete="new-password" placeholder="${f.has_password ? '密码（不改就留空）' : '密码'}">
        <small class="sv-f-tip">存在 Windows 凭据管理器里；在「命令」里跑 sudo 会自动填</small></div>
      <div class="sv-f-err" id="sv-f-err">${esc(f.error || '')}</div>
      <div class="sv-form-actions"><button class="btn btn-sm btn-primary" id="sv-f-go">${f.id ? '保存' : '连接并添加'}</button>${servers.length ? '<button class="btn btn-sm" id="sv-f-cancel">取消</button>' : ''}</div>`;
    let auth = f.auth === 'password' ? 'password' : 'key';
    box.querySelectorAll('#sv-f-auth button').forEach((b) => b.onclick = () => {
      auth = b.dataset.v;
      box.querySelectorAll('#sv-f-auth button').forEach((x) => x.classList.toggle('on', x === b));
      box.querySelectorAll('[data-auth]').forEach((x) => { x.hidden = x.dataset.auth !== auth; });
      if (auth === 'password') $('#sv-f-pw').focus();
    });
    const cancel = $('#sv-f-cancel');
    if (cancel) cancel.onclick = () => { V.form = null; V.adding = false; renderForm(); syncHold(); };
    const go = async () => {
      const b = $('#sv-f-go'), err = $('#sv-f-err');
      const form = { id: f.id || '', alias: f.alias || '', name: $('#sv-f-name').value, host: $('#sv-f-host').value, port: $('#sv-f-port').value,
        user: $('#sv-f-user').value, auth, key: $('#sv-f-key').value, password: $('#sv-f-pw').value };
      if (!form.host.trim()) { err.textContent = '请填服务器地址'; $('#sv-f-host').focus(); return; }
      b.innerHTML = '<i class="ph-busy"></i>正在连接'; b.disabled = true; err.textContent = '';
      const r = await api.server_save(form);
      b.textContent = f.id ? '保存' : '连接并添加'; b.disabled = false;
      if (!r.ok) { err.textContent = r.error; return; }
      toast(f.id ? '已保存' : '连上了，已添加', 'success');
      V.form = null; V.adding = false; syncHold();
      await serverRefresh(true);
    };
    $('#sv-f-go').onclick = go;
    box.querySelectorAll('input').forEach((x) => x.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) go(); }));
    if (scroll) box.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  // ---------------- 随手记（发到 liyucheng.me 博客，和网站 write.html 同一份数据） ----------------
  const N = { open: false, inited: false, cats: {}, cat: 'think', edit: null, when: null, shown: [], total: 0, more: false, loading: false, busy: false, fresh: null, ready: false };
  const PAGE = 5;
  const ntText = $('#nt-text'), ntTitle = $('#nt-title');
  const pad2 = (n) => String(n).padStart(2, '0');
  const WEEK = '日一二三四五六';
  function ntNow() { const d = new Date(); return { date: `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`, time: `${pad2(d.getHours())}:${pad2(d.getMinutes())}` }; }
  function ntDay(date) {
    const [y, m, d] = String(date).split('-').map(Number);
    if (!y) return String(date || '');
    const t = new Date(y, m - 1, d), today = new Date(); today.setHours(0, 0, 0, 0);
    const diff = Math.round((today - t) / 86400000);
    if (diff === 0) return '今天';
    if (diff === 1) return '昨天';
    return `${y !== today.getFullYear() ? y + '年' : ''}${m}月${d}日`;
  }
  function ntRenderWhen() {
    const w = N.when || ntNow(), [y, m, d] = w.date.split('-').map(Number);
    const wk = WEEK[new Date(y, m - 1, d).getDay()];
    $('#nt-when').textContent = `${N.when ? '' : '现在 · '}${m}月${d}日 周${wk}${w.time ? ' · ' + w.time : ''}`;
  }
  function ntAutosize() {
    ntText.style.height = 'auto';
    ntText.style.height = Math.max(168, ntText.scrollHeight) + 'px';
  }
  function ntCount() {
    const n = ntText.value.trim().length;
    $('#nt-count').textContent = n ? `${n} 字` : '';
    $('#nt-pub').disabled = !n || N.busy || !N.ready;
  }
  function ntRenderCats() {
    $('#nt-cats').innerHTML = Object.entries(N.cats).map(([k, v]) => `<button class="nt-cat${k === N.cat ? ' on' : ''}" data-k="${k}">${esc(v)}</button>`).join('');
  }
  function ntShowTitle(on, focus) {
    ntTitle.hidden = !on; $('#nt-add-title').classList.toggle('on', on);
    if (on && focus) ntTitle.focus();
  }

  // 草稿：停笔半秒就存到 data/note_draft.json，收起面板、退出 Bot 都不会丢
  let ntDraftTimer = null;
  const ntSaved = (t) => { $('#nt-saved').textContent = t; };
  function ntDraftNow() {
    clearTimeout(ntDraftTimer); ntDraftTimer = null;
    if (!api) return;
    const d = { text: ntText.value, title: ntTitle.value, cat: N.cat, when: N.when, edit: N.edit };
    api.note_draft(d.text.trim() || d.title.trim() ? d : null);
    ntSaved(d.text.trim() ? '草稿已保存' : '');
  }
  function ntDraftSoon() { ntSaved(''); clearTimeout(ntDraftTimer); ntDraftTimer = setTimeout(ntDraftNow, 500); }

  function ntFill(p) {
    N.edit = p ? p.id : null;
    N.cat = p ? (p.cat in N.cats ? p.cat : 'think') : N.cat;
    N.when = p ? { date: p.date, time: p.time || '' } : null;
    ntTitle.value = p ? p.title || '' : '';
    ntText.value = p ? p.text : '';
    ntShowTitle(!!(p && p.title));
    $('#nt-dt').hidden = true;
    const ed = $('#nt-editing');
    ed.hidden = !p;
    if (p) ed.querySelector('span').textContent = `正在修改 ${ntDay(p.date)}${p.time ? ' ' + p.time : ''} 的那条`;
    $('#nt-pub').textContent = p ? '保存修改' : '发布';
    ntRenderCats(); ntRenderWhen(); ntAutosize(); ntCount();
    document.querySelectorAll('.nt-item.editing').forEach((x) => x.classList.remove('editing'));
    if (p) { const it = document.querySelector(`.nt-item[data-id="${CSS.escape(p.id)}"]`); if (it) it.classList.add('editing'); }
  }

  function ntItem(p, i) {
    const cat = N.cats[p.cat] || '';
    return `<div class="nt-item${p.id === N.fresh ? ' fresh' : ''}${p.id === N.edit ? ' editing' : ''}" data-id="${esc(p.id)}" style="animation-delay:${Math.min(i, 6) * 30}ms">
      <div class="nt-meta"><b>${esc(ntDay(p.date))}</b>${p.time ? `<span>${esc(p.time)}</span>` : ''}${cat ? `<span>· ${esc(cat)}</span>` : ''}
        <span class="nt-ops"><button data-a="edit">修改</button><button class="del" data-a="del">删除</button></span></div>
      ${p.title ? `<h4>${esc(p.title)}</h4>` : ''}
      <p>${esc(p.text)}</p><span class="nt-fold">展开全文</span></div>`;
  }
  function ntRenderList() {
    const box = $('#nt-list');
    if (!N.shown.length) {
      box.innerHTML = N.loading ? '<div class="nt-skel"></div><div class="nt-skel"></div><div class="nt-skel"></div>' : '<div class="nt-empty">还没写过东西，第一条就从现在开始吧。</div>';
    } else {
      box.innerHTML = N.shown.map(ntItem).join('');
      ntMarkLong();
    }
    $('#nt-total').textContent = N.total ? `共 ${N.total} 条` : '';
    $('#nt-more').hidden = !N.more;
  }
  function ntMarkLong() {
    $('#nt-list').querySelectorAll('.nt-item:not(.open)').forEach((it) => { const p = it.querySelector('p'); it.classList.toggle('long', p.scrollHeight > p.clientHeight + 2); });
  }
  async function ntLoad(reset, refresh) {
    if (N.loading || !api) return;
    N.loading = true;
    if (reset && !N.shown.length) ntRenderList();  // 第一次显示骨架，之后刷新时旧列表先留着
    const btn = $('#nt-more'); btn.disabled = true;
    const r = await api.note_recent(reset ? 0 : N.shown.length, PAGE, !!refresh);
    N.loading = false; btn.disabled = false;
    if (!r.ok) {
      if (reset) $('#nt-list').innerHTML = `<div class="nt-empty err">${esc(r.error)}<br><a id="nt-retry" style="cursor:pointer">再试一次</a></div>`;
      else toast(r.error, 'error');
      const a = $('#nt-retry'); if (a) a.onclick = () => ntLoad(true, true);
      return;
    }
    const seen = new Set(N.shown.map((p) => p.id));
    N.shown = reset ? r.posts : N.shown.concat(r.posts.filter((p) => !seen.has(p.id)));
    N.total = r.total; N.more = r.more;
    ntRenderList();
  }

  function ntSetLogin(on) {
    N.ready = on;
    $('#nt-login').hidden = on;
    $('#nt-paper').classList.toggle('locked', !on);
    ntCount();
    if (!on) setTimeout(() => $('#nt-pin').focus(), 50);
  }
  async function ntLogin() {
    const pin = $('#nt-pin').value.trim(), b = $('#nt-pin-go');
    if (!pin) return;
    b.disabled = true; b.textContent = '验证中…';
    const r = await api.note_login(pin);
    b.disabled = false; b.textContent = '连接';
    if (!r.ok) { toast(r.error, 'error'); $('#nt-pin').select(); return; }
    $('#nt-pin').value = '';
    toast('已连上 liyucheng.me', 'success');
    ntSetLogin(true); ntText.focus();
  }
  $('#nt-pin-go').onclick = ntLogin;
  $('#nt-pin').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); ntLogin(); } });

  async function ntPublish() {
    const text = ntText.value.trim();
    if (!text || N.busy) return;
    if (!N.ready) { ntSetLogin(false); return; }
    N.busy = true; const b = $('#nt-pub'); b.classList.add('busy'); ntCount();
    const w = N.when || {};
    const r = await api.note_save({ id: N.edit, text, title: ntTitle.value.trim(), cat: N.cat, date: w.date || '', time: N.when ? w.time : null });
    N.busy = false; b.classList.remove('busy');
    if (!r.ok) {
      toast(r.error, 'error'); ntCount();
      if (r.auth) { await api.note_logout(); ntSetLogin(false); }
      return;
    }
    toast(r.updated ? '已保存修改' : '已发布到 liyucheng.me', 'success');
    N.fresh = r.post.id;
    api.note_draft(null); ntSaved('');
    ntFill(null);
    await ntLoad(true);
    ntText.focus();
  }
  $('#nt-pub').onclick = ntPublish;

  ntText.addEventListener('input', () => { ntAutosize(); ntCount(); ntDraftSoon(); syncHold(); });
  ntTitle.addEventListener('input', () => { ntDraftSoon(); syncHold(); });
  [ntText, ntTitle].forEach((x) => { x.addEventListener('focus', syncHold); x.addEventListener('blur', () => { if (ntDraftTimer) ntDraftNow(); syncHold(); }); });
  $('#note').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) { e.preventDefault(); ntPublish(); return; }
    if (e.key === 'Enter' && e.target === ntTitle && !e.isComposing) { e.preventDefault(); ntText.focus(); return; }
    if (e.key === 'Escape' && !pop) { e.preventDefault(); e.stopPropagation(); closeNote(); }
  });
  $('#nt-cats').onclick = (e) => { const c = e.target.closest('.nt-cat'); if (!c) return; N.cat = c.dataset.k; ntRenderCats(); ntDraftSoon(); };
  $('#nt-add-title').onclick = () => ntShowTitle(ntTitle.hidden, true);
  $('#nt-when').onclick = () => {
    const dt = $('#nt-dt'); dt.hidden = !dt.hidden;
    if (!dt.hidden) { const w = N.when || ntNow(); $('#nt-date').value = w.date; $('#nt-time').value = w.time; $('#nt-date').focus(); }
  };
  const ntWhenInput = () => { N.when = { date: $('#nt-date').value || ntNow().date, time: $('#nt-time').value }; ntRenderWhen(); ntDraftSoon(); };
  $('#nt-date').onchange = ntWhenInput; $('#nt-time').onchange = ntWhenInput;
  $('#nt-dt-now').onclick = () => { N.when = null; $('#nt-dt').hidden = true; ntRenderWhen(); ntDraftSoon(); ntText.focus(); };
  $('#nt-cancel').onclick = () => { ntFill(null); api.note_draft(null); ntSaved(''); ntText.focus(); };
  $('#nt-refresh').onclick = () => ntLoad(true, true);
  $('#nt-more').onclick = () => ntLoad(false);
  $('#nt-site').onclick = () => api.note_open_site();
  $('#nt-list').addEventListener('click', (e) => {
    const it = e.target.closest('.nt-item'); if (!it) return;
    const p = N.shown.find((x) => x.id === it.dataset.id); if (!p) return;
    const a = e.target.closest('[data-a]');
    if (!a) { if (it.classList.contains('long') || it.classList.contains('open')) { it.classList.toggle('open'); it.querySelector('.nt-fold').textContent = it.classList.contains('open') ? '收起' : '展开全文'; } return; }
    if (a.dataset.a === 'edit') {
      const go = () => { ntFill(p); ntDraftNow(); $('#nt-scroll').scrollTop = 0; ntText.focus(); ntText.setSelectionRange(ntText.value.length, ntText.value.length); };
      if (ntText.value.trim() && N.edit !== p.id) popup(a, [{ header: '输入框里还有没发的内容' }, { label: '替换掉，改这一条', run: go }]);
      else go();
    } else if (a.dataset.a === 'del') {
      popup(a, [{ header: '删除后网站上也会消失' }, { html: '<span class="menu-label" style="color:var(--danger)">删除这一条</span>', run: async () => {
        const r = await api.note_delete(p.id);
        if (!r.ok) { toast(r.error, 'error'); if (r.auth) { await api.note_logout(); ntSetLogin(false); } return; }
        if (N.edit === p.id) ntFill(null);
        N.shown = N.shown.filter((x) => x.id !== p.id); N.total = Math.max(0, N.total - 1);
        ntRenderList(); toast('已删除');
        if (N.shown.length < PAGE && N.more) ntLoad(false);
      } }]);
    }
  });

  async function openNote() {
    if (S.open) closeSearch();
    if (P.open) closePhone();
    if (K.open) closeVault(false);
    N.open = true; app.classList.add('noting');
    if (api) api.set_noting(true);
    if (!N.inited) {
      N.inited = true;
      const st = await api.note_status();
      N.cats = st.cats || {};
      const d = st.draft || {};
      if (!ntText.value && (d.text || d.title)) {   // 接着上次没写完的
        N.cat = d.cat in N.cats ? d.cat : N.cat; N.when = d.when || null; N.edit = d.edit || null;
        ntTitle.value = d.title || ''; ntText.value = d.text || '';
        ntShowTitle(!!d.title);
        $('#nt-editing').hidden = !N.edit;
        if (N.edit) { $('#nt-editing').querySelector('span').textContent = '接着修改上次那条'; $('#nt-pub').textContent = '保存修改'; }
        ntSaved('草稿已恢复');
      }
      ntRenderCats(); ntRenderWhen(); ntAutosize();
      ntSetLogin(!!st.logged_in);
    }
    ntLoad(true);  // 后台缓存两分钟，重复打开很快
    requestAnimationFrame(ntMarkLong);
    if (N.ready) { ntText.focus(); const n = ntText.value.length; ntText.setSelectionRange(n, n); }
    syncHold();
  }
  function closeNote(focusInput = true) {
    if (ntDraftTimer) ntDraftNow();
    N.open = false; app.classList.remove('noting');
    if (api) api.set_noting(false);
    closePop(); syncHold();
    if (focusInput) input.focus();
  }
  $('#btn-note').onclick = () => (N.open ? closeNote() : openNote());
  $('#nt-close').onclick = () => closeNote();
  setInterval(() => { if (N.open && !N.when) ntRenderWhen(); }, 30000);

  // ---------------- 密码库（密码、两步验证码、API 密钥）：加密和剪贴板都在 bot/vault.py ----------------
  // 列表里没有密码本身；点「显示 / 编辑」才向 Python 要那一条，复制由 Python 直接写剪贴板
  var K = { open: false, st: null, tab: 'login', items: [], cats: [], shut: {}, naming: null, drag: null, codes: {}, sel: null, full: null, show: {}, form: null, q: '', timer: 0, dialog: false, touched: 0, fetching: false };
  const KV = {
    login: { name: '密码', empty: '还没有密码', tip: '点「添加」存一个，或者从右上角「⋯」导入浏览器、1Password 导出的 CSV。' },
    totp: { name: '验证码', empty: '还没有两步验证码', tip: '网站开启两步验证时会显示一个二维码：点「添加」→「扫屏幕上的二维码」就能收进来。' },
    api: { name: 'API 密钥', empty: '还没有 API 密钥', tip: '点「添加」存一个，或者从右上角「⋯」导入 .env 文件。' },
  };
  const KV_COLORS = ['#ff9500', '#ff3b30', '#af52de', '#5856d6', '#007aff', '#30b0c7', '#34c759', '#a2845e'];
  const KV_LABEL = { username: '用户名', password: '密码', url: '网址', note: '备注', account: '账号', secret: '原始密钥', key: '密钥', env: '变量名' };
  const EYE = '<svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="2.8"/></svg>';
  const COPY = '<svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="8.5" y="8.5" width="12" height="12" rx="3"/><path d="M15.5 8.5V6.5a3 3 0 0 0-3-3h-6a3 3 0 0 0-3 3v6a3 3 0 0 0 3 3h2"/></svg>';
  const kvName = (k) => (k === 'api' ? ' ' : '') + KV[k].name;   // 汉字和英文之间空一格
  const kvColor = (s) => KV_COLORS[[...s].reduce((n, c) => (n * 31 + c.codePointAt(0)) >>> 0, 7) % KV_COLORS.length];
  const kvFmt = (c) => (!c ? '––– –––' : c.length === 6 ? `${c.slice(0, 3)} ${c.slice(3)}` : c.length === 8 ? `${c.slice(0, 4)} ${c.slice(4)}` : c);

  // 结果统一处理：锁上了就回到输主密码，出错就提示；成功返回数据，失败返回 undefined
  function kvOk(r) {
    if (r && r.ok) return r.data;
    if (r && r.locked) kvLocked(); else toast((r && r.error) || '出错了', 'error');
    return undefined;
  }
  function kvTouch() { if (K.open && K.st && K.st.unlocked && Date.now() - K.touched > 15000) { K.touched = Date.now(); api.vault_touch(); } }
  function kvForget() { kvDrop(false); K.items = []; K.cats = []; K.naming = null; K.codes = {}; K.sel = null; K.full = null; K.show = {}; K.form = null; }
  function kvLocked() {
    kvForget(); clearTimeout(K.timer);
    $('#kv-form').innerHTML = ''; $('#kv-list').innerHTML = '';
    if (K.st) K.st.unlocked = false;
    if (K.open) { closePop(); kvRender(); }
    syncHold();
  }

  async function kvLoad() {
    const got = kvOk(await api.vault_items());
    if (!got || !K.open) return;
    const items = K.items = got.items; K.cats = got.cats;
    if (K.sel && !items.some((i) => i.id === K.sel)) { K.sel = null; K.full = null; }
    await kvCodes();
    kvList();
  }
  async function kvCodes() {
    if (!K.items.some((i) => i.kind === 'totp')) { K.codes = {}; return; }
    const r = await api.vault_codes();
    if (r.ok) K.codes = Object.fromEntries(r.data.map((c) => [c.id, c.code])); else if (r.locked) kvLocked();
  }
  // 每秒画一次倒计时；到点了重新取验证码
  function kvTick() {
    clearTimeout(K.timer);
    if (!K.open || !K.st || !K.st.unlocked) return;
    const now = Date.now() / 1000;
    let roll = false;
    $('#kv-list').querySelectorAll('.kv-ring').forEach((x) => {
      const p = +x.dataset.p, left = p - (now % p), slot = String(Math.floor(now / p));
      x.style.setProperty('--p', left / p); x.querySelector('b').textContent = Math.ceil(left);
      x.closest('.kv-row').classList.toggle('soon', left <= 5);
      if (x.dataset.slot !== slot) { x.dataset.slot = slot; roll = true; }
    });
    if (roll && !K.fetching) {
      K.fetching = true;
      kvCodes().then(() => $('#kv-list').querySelectorAll('.kv-code').forEach((c) => { c.textContent = kvFmt(K.codes[c.dataset.id]); })).finally(() => { K.fetching = false; });
    }
    K.timer = setTimeout(kvTick, 1000 - (Date.now() % 1000) + 15);
  }

  // 标题下面那行：同步到服务器了没有
  function kvSync() {
    const y = K.st && K.st.sync, box = $('#kv-sub');
    const ago = (t) => { const m = Math.floor((Date.now() / 1000 - t) / 60); return m < 1 ? '刚刚' : m < 60 ? `${m} 分钟前` : m < 1440 ? `${Math.floor(m / 60)} 小时前` : `${Math.floor(m / 1440)} 天前`; };
    let text = '加密存放，只有你的主密码能打开', cls = '';
    if (y && K.st.exists) {
      if (y.state === 'ok') text = `已同步到 ${y.name}${y.at ? ` · ${ago(y.at)}` : ''}`;
      else if (y.state === 'syncing') text = `正在同步到 ${y.name}…`;
      else if (y.state === 'error') { text = `没同步上${y.name ? '，会自动重试' : ''}：${y.error}`; cls = 'err'; }
      else if (y.servers.length) { text = '只存在这台电脑上，点「⋯」可以同步到服务器'; cls = 'warn'; }
    }
    box.textContent = text; box.title = text; box.className = cls;
  }
  setInterval(() => { if (K.open) kvSync(); }, 30000);

  function kvRender() {
    const un = !!(K.st && K.st.unlocked);
    kvSync();
    $('#kv-gate').hidden = un; $('#kv-main').hidden = !un; $('#kv-lock').hidden = !un; $('#kv-menu').hidden = !un;
    if (!un) { kvGate(); return; }
    $('#kv-gate').innerHTML = '';
    $('#kv-tabs').querySelectorAll('button').forEach((b) => b.classList.toggle('on', b.dataset.k === K.tab));
    $('#kv-q').placeholder = `搜索${kvName(K.tab)}`;
    kvForm(); kvList();
  }

  // ---- 建库 / 解锁
  function kvGate() {
    const box = $('#kv-gate'), fresh = !K.st.exists, idle = fresh ? '创建密码库' : '解锁';
    box.innerHTML = `<form class="ph-card kv-lockcard" autocomplete="off">
      <div class="kv-lockico"><svg class="ico" width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="9.5" rx="2.5"/><path d="M8 11V7.5a4 4 0 0 1 8 0V11"/></svg></div>
      <b>${fresh ? '设一个主密码' : '密码库已锁定'}</b>
      <p>${fresh ? '以后只要记住这一个密码。密码、验证码、API 密钥都用它加密。' : '输入主密码打开'}</p>
      <input class="input" id="kv-pw" type="password" autocomplete="new-password" placeholder="主密码${fresh ? `（至少 ${K.st.min_password} 个字符，越长越好）` : ''}">
      ${fresh ? '<input class="input" id="kv-pw2" type="password" autocomplete="new-password" placeholder="再输一次">' : ''}
      <div class="sv-f-err" id="kv-err"></div>
      <button class="btn btn-primary" id="kv-go">${idle}</button>
      ${fresh ? '<p class="kv-warn">主密码忘了谁也找不回来，里面的东西就打不开了。请把它抄在纸上收好。</p>' : ''}
      <a class="kv-link" id="kv-alt">${fresh ? '我有备份文件，从备份恢复' : '忘了主密码？'}</a>
      ${fresh && K.st.sync.servers.length ? '<a class="kv-link" id="kv-remote">从服务器恢复</a>' : ''}</form>`;
    const err = (t) => { $('#kv-err').textContent = t; }, go = $('#kv-go');
    box.querySelector('form').onsubmit = async (e) => {
      e.preventDefault();
      const pw = $('#kv-pw').value;
      if (go.disabled) return;
      if (!pw) { err('先输入主密码'); return; }
      if (fresh && pw.length < K.st.min_password) { err(`主密码至少 ${K.st.min_password} 个字符`); return; }
      if (fresh && pw !== $('#kv-pw2').value) { err('两次输入的不一样'); return; }
      err(''); go.disabled = true; go.textContent = fresh ? '正在创建…' : '正在解锁…';
      const r = fresh ? await api.vault_create(pw) : await api.vault_unlock(pw);
      if (!go.isConnected) return;
      if (!r.ok) { go.disabled = false; go.textContent = idle; err(r.error); $('#kv-pw').select(); return; }
      await kvEnter();
    };
    if ($('#kv-remote')) $('#kv-remote').onclick = (e) => kvRemote(e.currentTarget);
    $('#kv-alt').onclick = async (e) => {
      if (fresh) {
        if (await kvDialog(() => api.vault_restore())) { K.st = await api.vault_status(); kvRender(); $('#kv-pw').focus(); toast('已恢复，用备份时的主密码打开', 'success'); }
        return;
      }
      popup(e.currentTarget, [{ header: '忘了就打不开了，只能重新建一个空的库' },
        { html: '<span class="menu-label" style="color:var(--danger)">收起旧库，重新开始</span><small>旧文件会留着</small>', run: async () => {
          const name = kvOk(await api.vault_set_aside());
          if (name) { K.st = await api.vault_status(); kvRender(); toast(`旧库改名为 ${name}，在 data 文件夹里`); }
        } }]);
    };
  }
  // 从服务器恢复：先选服务器（只有一台就跳过），再选哪一天的
  async function kvRemote(link) {
    const list = K.st.sync.servers;
    const pick = async (s) => {
      if (link.dataset.busy) return;
      link.dataset.busy = 1; link.textContent = `正在连接 ${s.name}…`;
      const vs = kvOk(await api.vault_remote_versions(s.id));
      delete link.dataset.busy; link.textContent = '从服务器恢复';
      if (!vs || !link.isConnected) return;
      if (!vs.length) { toast(`${s.name} 上还没有密码库备份`, 'error'); return; }
      const when = (t) => new Date(t * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
      popup(link, [{ header: '恢复哪一份？' }, ...vs.map((v) => ({ label: v.name === 'vault.json' ? '最新的' : v.name.includes('other-') ? '被别的电脑换下来的' : '当天最后的样子', hint: when(v.at), run: async () => {
        const r = await api.vault_remote_restore(s.id, v.name);
        if (!r.ok) { kvOk(r); return; }
        K.st = await api.vault_status(); if (!K.open) return;
        kvRender(); $('#kv-pw').focus(); toast('已恢复，用当时的主密码打开', 'success');
      } }))]);
    };
    if (list.length === 1) pick(list[0]);
    else popup(link, [{ header: '从哪台服务器？' }, ...list.map((s) => ({ label: s.name, run: () => pick(s) }))]);
  }
  async function kvEnter() {
    K.st = await api.vault_status(); K.touched = Date.now();
    if (!K.open) return;
    kvRender(); await kvLoad(); kvTick();
    if (K.open && K.st.unlocked) $('#kv-q').focus();
    syncHold();
  }
  // 打开系统的选文件窗口时别把面板收起来
  async function kvDialog(fn) {
    K.dialog = true; syncHold();
    try { return kvOk(await fn()); } finally { K.dialog = false; syncHold(); }
  }

  // ---- 列表
  function kvMatch(i) {
    return i.kind === K.tab && K.q.toLowerCase().split(/\s+/).every((w) => [i.title, i.username, i.account, i.url, i.env].some((v) => (v || '').toLowerCase().includes(w)));
  }
  function kvSub(i) {
    if (i.kind === 'login') return i.username || i.url;
    if (i.kind === 'totp') return i.account !== i.title ? i.account : '';
    return [i.env !== i.title ? i.env : '', i.tail ? `••••${i.tail}` : ''].filter(Boolean).join(' · ');
  }
  function kvList() {
    kvDrop(false);
    const box = $('#kv-list'), all = K.items.filter((i) => i.kind === K.tab), rows = all.filter(kvMatch), t = KV[K.tab];
    const fresh = K.naming === '' ? `<div class="kv-group"><div class="kv-gh">${kvNameInput('')}</div></div>` : '';   // 正在新建的分类
    if (!rows.length) {
      box.innerHTML = fresh + (K.form ? '' : `<div class="kv-empty"><b>${all.length ? '没找到' : t.empty}</b>${all.length ? '' : `<p>${t.tip}</p>`}</div>`);
      kvNaming(); return;
    }
    // 按分类分组，没分类的排在最后；一个分类都没建时就是一个不带标题的列表。搜索时只列出有结果的分类
    const known = new Set(K.cats.map((c) => c.id)), group = (c) => {
      const mine = rows.filter((i) => (known.has(i.cat) ? i.cat : '') === c.id), shut = K.shut[c.id] && !K.q;
      if (K.q && !mine.length) return '';
      const head = K.naming && K.naming === c.id ? kvNameInput(c.name) : `${CHEV}<b>${esc(c.name)}</b><small>${mine.length || ''}</small>${c.id ? '<button class="icon-btn" data-gmenu title="改名、删除">⋯</button>' : ''}`;
      return `<div class="kv-group${shut ? ' shut' : ''}" data-cat="${c.id}">${known.size ? `<div class="kv-gh"${c.id ? ' title="点一下收起或展开，按住可以拖动"' : ''}>${head}</div>` : ''}${mine.map(kvRow).join('')}</div>`;
    };
    box.innerHTML = K.cats.map(group).join('') + fresh + group({ id: '', name: '未分类' })
      + (K.q || fresh ? '' : '<button class="kv-newcat" data-newcat>＋ 新建分类</button>');
    kvNaming(); kvTick();
  }
  function kvRow(i) {
      const sub = kvSub(i), otp = i.kind === 'totp';
      const act = otp
        ? `<span class="kv-code" data-id="${i.id}">${kvFmt(K.codes[i.id])}</span><span class="kv-ring" data-p="${i.period}" data-slot="${Math.floor(Date.now() / 1000 / i.period)}"><b></b></span><button class="icon-btn kv-more" data-more title="详情">⋯</button>`
        : i.has_secret ? `<button class="btn btn-sm kv-quick" data-copy="${i.kind === 'login' ? 'password' : 'key'}">复制${i.kind === 'login' ? '密码' : '密钥'}</button>` : '';
      return `<div class="ph-card kv-row${K.sel === i.id ? ' open' : ''}" data-id="${i.id}">
        <div class="kv-head" title="${otp ? '点一下复制验证码' : '点一下看详情'}，按住可以拖动"><i class="kv-ava" style="--c:${kvColor(i.title)}">${esc([...i.title][0].toUpperCase())}</i>
          <div class="kv-name"><b>${esc(i.title)}</b>${sub ? `<small>${esc(sub)}</small>` : ''}</div>${act}</div>
        ${K.sel === i.id ? kvDetail(i) : ''}</div>`;
  }

  // ---- 分类：新建、改名、删除（K.naming：null = 没在起名字，'' = 新建，其余 = 正在改名的分类编号）
  const CHEV = '<svg class="ico kv-chev" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';
  const kvNameInput = (name) => `<input class="input" id="kv-cat" value="${esc(name)}" placeholder="分类名，如 工作" maxlength="20" spellcheck="false" autocomplete="off">`;
  function kvNameCat(id) { K.naming = id; if (K.q) { K.q = ''; $('#kv-q').value = ''; } kvList(); }
  function kvNaming() {
    const box = $('#kv-cat'); syncHold();
    if (!box) return;
    const id = K.naming, was = box.value;
    let done = false;
    const end = async (save) => {
      if (done) return;
      const name = box.value.trim();
      if (!save || !name || name === was) { done = true; K.naming = null; kvList(); return; }
      done = true;
      const r = await api.vault_cat_save(name, id);
      if (!r.ok && !r.locked) { toast(r.error, 'error'); done = false; if (box.isConnected) { box.focus(); box.select(); } return; }
      if (kvOk(r) === undefined) return;
      K.naming = null; await kvLoad();
    };
    box.onkeydown = (e) => {
      if (e.isComposing || (e.key !== 'Enter' && e.key !== 'Escape')) return;
      e.preventDefault(); e.stopPropagation(); end(e.key === 'Enter');
    };
    box.onblur = () => { if (box.isConnected && document.hasFocus()) end(true); };   // 点了别处也算写好了；切到别的窗口不算
    box.scrollIntoView({ block: 'nearest' }); box.focus(); box.select();
  }
  function kvCatMenu(btn, c) {
    const n = K.items.filter((i) => i.cat === c.id).length;
    popup(btn, [{ label: '改名', run: () => kvNameCat(c.id) },
      { html: `<span class="menu-label" style="color:var(--danger)">删除分类</span>${n ? `<small>${n} 条会变成未分类</small>` : ''}`, run: async () => {
        if (kvOk(await api.vault_cat_delete(c.id)) !== undefined) { toast('分类已删除'); kvLoad(); }
      } }]);
  }

  // ---- 拖动：条目可以换位置、换分类，分类标题也能拖。真的那一行跟着换位置（变淡），手上拿着的是它的影子
  function kvGrab(e) {
    if (e.button || e.pointerType === 'touch' || K.q || K.naming !== null || e.target.closest('button, a, input')) return;   // 触屏上滑动是滚动；搜索时看不到全部，没法排
    const head = e.target.closest('.kv-head'), gh = e.target.closest('.kv-gh'), el = head ? head.parentElement : gh && gh.parentElement;
    if (!el || (gh && !el.dataset.cat)) return;    // 「未分类」永远在最后
    K.drag = { el, head: head || gh, row: !!head, id: e.pointerId, x: e.clientX, y: e.clientY, x0: e.clientX, y0: e.clientY, ghost: null };
  }
  function kvDragMove(e) {
    const d = K.drag; if (!d || e.pointerId !== d.id) return;
    d.x = e.clientX; d.y = e.clientY;
    if (!d.ghost) {
      if (Math.hypot(d.x - d.x0, d.y - d.y0) < 5) return;    // 手抖一下还算点击
      const box = $('#kv-list');
      if (K.sel) {      // 展开着的先收起，不然拖着一大块
        K.sel = null; K.full = null; K.show = {};
        box.querySelectorAll('.kv-detail').forEach((x) => x.remove()); box.querySelectorAll('.kv-row.open').forEach((x) => x.classList.remove('open'));
      }
      const src = d.row ? d.el : d.head, r = src.getBoundingClientRect();
      d.ghost = src.cloneNode(true); d.ghost.classList.add('kv-ghost');
      Object.assign(d.ghost.style, { width: `${r.width}px`, left: `${r.left}px`, top: `${r.top}px` });
      document.body.appendChild(d.ghost);
      d.el.classList.add('kv-hole'); box.classList.add(d.row ? 'moving' : 'sorting');
      try { box.setPointerCapture(d.id); } catch (err) { /* 指针已经松开 */ }
      closePop(); syncHold();
      const roll = () => {      // 拖到上下边缘时列表自己滚
        if (K.drag !== d) return;
        const s = $('#kv-scroll'), b = s.getBoundingClientRect(), up = b.top + 40 - d.y, down = d.y - b.bottom + 40, by = up > 0 ? -Math.min(14, up / 3) : down > 0 ? Math.min(14, down / 3) : 0;
        if (by) { const was = s.scrollTop; s.scrollTop += by; if (s.scrollTop !== was) kvPlace(d); }
        requestAnimationFrame(roll);
      };
      requestAnimationFrame(roll);
    }
    e.preventDefault();
    d.ghost.style.transform = `translate(${d.x - d.x0}px, ${d.y - d.y0}px) scale(1.02)`;
    kvPlace(d);
  }
  // 指针在哪，就把那一行挪到哪。用 offsetTop（不受让位动画影响），不然会来回跳
  function kvPlace(d) {
    const box = $('#kv-list'), y = d.y - box.getBoundingClientRect().top, mid = (x) => x.offsetTop + x.offsetHeight / 2;
    const groups = [...box.querySelectorAll('.kv-group')];
    let into = box, next;
    if (d.row) {
      into = groups.filter((g) => g.offsetTop <= y).pop() || groups[0];
      next = into.classList.contains('shut') ? null : [...into.querySelectorAll('.kv-row')].find((x) => x !== d.el && mid(x) > y) || null;
    } else next = groups.find((g) => g !== d.el && (!g.dataset.cat || mid(g) > y));
    if (d.el.parentElement === into && d.el.nextElementSibling === next) return;
    const all = [...box.querySelectorAll('.kv-row, .kv-gh, .kv-newcat')].filter((x) => x.offsetHeight), was = all.map((x) => x.offsetTop);
    into.insertBefore(d.el, next);
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    all.forEach((x, n) => { const by = was[n] - x.offsetTop; if (by && x.offsetHeight) x.animate([{ transform: `translateY(${by}px)` }, { transform: 'none' }], { duration: 180, easing: 'cubic-bezier(0.16, 1, 0.3, 1)' }); });
  }
  // 松手：keep = 就放这里；否则（Esc、锁上了）放回原处
  function kvDrop(keep) {
    const d = K.drag; if (!d) return;
    K.drag = null;
    if (!d.ghost) return;
    d.ghost.remove(); syncHold();
    const box = $('#kv-list'); box.classList.remove('moving', 'sorting');
    box.dataset.dragged = 1; setTimeout(() => { delete box.dataset.dragged; }, 0);     // 松手时浏览器还会补一个点击，不算
    if (!keep) return;
    const next = d.el.nextElementSibling, put = (list, x, before) => { const rest = list.filter((y) => y !== x), at = rest.findIndex((y) => y.id === before); rest.splice(at < 0 ? rest.length : at, 0, x); return rest; };
    let job;
    if (d.row) {
      const i = K.items.find((x) => x.id === d.el.dataset.id), cat = d.el.parentElement.dataset.cat, before = next && next.dataset.id || '';
      const order = () => K.items.filter((x) => x.kind === K.tab && (x.cat || '') === cat).map((x) => x.id).join(), was = order(), from = i.cat || '';
      i.cat = cat; K.items = put(K.items, i, before);
      if (from !== cat || was !== order()) job = api.vault_move(i.id, cat, before);
      const sel = $('#kv-form [name=cat]'); if (sel && K.form && K.form.id === i.id) sel.value = cat;     // 正开着编辑框的话，别让它存回旧分类
    } else {
      const c = K.cats.find((x) => x.id === d.el.dataset.cat), before = next && next.dataset.cat || '', was = K.cats.map((x) => x.id).join();
      K.cats = put(K.cats, c, before);
      if (was !== K.cats.map((x) => x.id).join()) job = api.vault_cat_move(c.id, before);
    }
    kvList();
    if (job) job.then((r) => { if (!r.ok) { kvOk(r); if (!r.locked) kvLoad(); } });
  }
  $('#kv-list').addEventListener('pointerdown', kvGrab);
  document.addEventListener('pointermove', kvDragMove);
  document.addEventListener('pointerup', (e) => { if (K.drag && e.pointerId === K.drag.id) kvDrop(true); });
  document.addEventListener('pointercancel', () => { if (K.drag) { const on = K.drag.ghost; kvDrop(false); if (on) kvList(); } });
  function kvDetail(i) {
    const keys = { login: ['username', 'password', 'url', 'note'], totp: ['account', 'secret'], api: ['key', 'env', 'url', 'note'] }[i.kind];
    const line = (k) => {
      const sec = ['password', 'secret', 'key', 'note'].includes(k);
      if (sec ? !(k === 'note' ? i.has_note : i.has_secret) : !i[k]) return '';
      const val = sec ? (K.show[k] && K.full ? esc(K.full[k]) : '••••••••••') : k === 'url' ? `<a data-url>${esc(i.url)}</a>` : esc(i[k]);
      return `<div class="kv-f"><label>${k === 'url' && i.kind === 'api' ? '接口地址' : KV_LABEL[k]}</label><span class="${sec && k !== 'note' ? 'mono' : ''}">${val}</span>
        ${sec ? `<button class="icon-btn" data-show="${k}" title="${K.show[k] ? '隐藏' : '显示'}">${EYE}</button>` : ''}<button class="icon-btn" data-copy="${k}" title="复制">${COPY}</button></div>`;
    };
    return `<div class="kv-detail">${keys.map(line).join('')}<div class="kv-ops"><a data-edit>编辑</a><a data-del class="del">删除</a></div></div>`;
  }
  async function kvCopy(id, field) {
    const sec = kvOk(await api.vault_copy(id, field));
    if (sec === undefined) return;
    toast(`已复制${field === 'code' ? '验证码' : KV_LABEL[field]}${sec ? `，${sec} 秒后自动清掉` : ''}`, 'success');
  }
  function kvAskDelete(anchor, i) {
    popup(anchor, [{ header: i.kind === 'totp' ? '先确认网站已关掉两步验证，不然会登录不上' : '删除后不能撤销' },
      { html: `<span class="menu-label" style="color:var(--danger)">删除「${esc(i.title)}」</span>`, run: async () => {
        const r = await api.vault_delete(i.id);
        if (!r.ok) { kvOk(r); return; }
        toast('已删除');
        if (K.form && K.form.id === i.id) kvEdit(null);
        kvLoad();
      } }]);
  }
  $('#kv-list').addEventListener('click', async (e) => {
    if ($('#kv-list').dataset.dragged) return;
    if (e.target.closest('[data-newcat]')) { kvNameCat(''); return; }
    const gh = e.target.closest('.kv-gh');
    if (gh) {
      const cat = gh.parentElement.dataset.cat, c = K.cats.find((x) => x.id === cat), btn = e.target.closest('[data-gmenu]');
      if (btn) kvCatMenu(btn, c);
      else if (cat !== undefined && !e.target.closest('input') && !K.q) { K.shut[cat] = !K.shut[cat]; kvTouch(); kvList(); }
      return;
    }
    const row = e.target.closest('.kv-row'); if (!row) return;
    const id = row.dataset.id, i = K.items.find((x) => x.id === id), hit = (s) => e.target.closest(s);
    if (!i) return;
    if (hit('[data-copy]')) { kvCopy(id, hit('[data-copy]').dataset.copy); return; }
    if (hit('[data-url]')) { kvOk(await api.vault_open_url(id)); return; }
    if (hit('[data-show]')) {
      const k = hit('[data-show]').dataset.show;
      if (K.show[k]) K.show[k] = false;
      else { const full = kvOk(await api.vault_get(id)); if (!full || K.sel !== id) return; K.full = full; K.show[k] = true; }
      kvList(); return;
    }
    if (hit('[data-edit]')) { const full = kvOk(await api.vault_get(id)); if (full) kvEdit(full); return; }
    if (hit('[data-del]')) { kvAskDelete(hit('[data-del]'), i); return; }
    if (!hit('.kv-head')) return;
    if (i.kind === 'totp' && !hit('[data-more]')) { kvCopy(id, 'code'); return; }
    K.sel = K.sel === id ? null : id; K.full = null; K.show = {}; kvTouch(); kvList();
  });

  // ---- 添加 / 编辑
  function kvEdit(item) {
    K.form = item; K.sel = null; K.full = null; K.show = {};
    kvForm(); kvList(); $('#kv-scroll').scrollTop = 0;
    const f = $('#kv-form input'); if (item && f) f.focus();
    syncHold();
  }
  function kvForm() {
    const box = $('#kv-form'), f = K.form;
    if (!f) { box.innerHTML = ''; return; }
    const v = (k) => esc(f[k] == null ? '' : f[k]);
    const inp = (k, ph, extra = '') => `<input class="input" name="${k}" value="${v(k)}" placeholder="${ph}" spellcheck="false" autocomplete="off" ${extra}>`;
    const opts = (list, cur) => list.map((n) => `<option${n === cur ? ' selected' : ''}>${n}</option>`).join('');
    const note = `<textarea class="input" name="note" rows="2" placeholder="备注（也会加密），比如恢复码">\n${v('note')}</textarea>`;
    const cats = K.cats.length ? `<label class="kv-incat">分类<select class="input" name="cat"><option value="">未分类</option>${K.cats.map((c) => `<option value="${c.id}"${c.id === f.cat ? ' selected' : ''}>${esc(c.name)}</option>`).join('')}</select></label>` : '';
    const odd = f.id && (f.digits !== 6 || f.period !== 30 || f.algo !== 'SHA1');
    const body = {
      login: () => `${inp('title', '名字，如 GitHub')}${inp('url', '网址，如 github.com')}${inp('username', '用户名 / 邮箱')}
        <div class="kv-pwrow">${inp('password', '密码', 'data-mono')}<button type="button" class="btn btn-sm" id="kv-gen">生成</button></div>${note}`,
      totp: () => `${f.id ? '' : '<div class="kv-scan"><button type="button" class="btn btn-sm" data-imp="screen">扫屏幕上的二维码</button><button type="button" class="btn btn-sm" data-imp="clipboard">用剪贴板里的截图</button></div><div class="kv-or">或者手动填</div>'}
        ${inp('title', '名字，如 GitHub')}${inp('account', '账号（可不填）')}${inp('secret', '密钥，或 otpauth:// 链接', 'data-mono')}
        <details${odd ? ' open' : ''}><summary>高级（一般不用改）</summary><div class="kv-adv">
          <label>位数<select class="input" name="digits">${opts([6, 7, 8], f.digits || 6)}</select></label>
          <label>周期（秒）<input class="input" name="period" value="${esc(f.period || 30)}" inputmode="numeric"></label>
          <label>算法<select class="input" name="algo">${opts(['SHA1', 'SHA256', 'SHA512'], f.algo || 'SHA1')}</select></label></div></details>`,
      api: () => `${inp('title', '名字，如 OpenAI 个人号')}${inp('key', 'API 密钥', 'data-mono')}${inp('env', '环境变量名（可不填），如 OPENAI_API_KEY')}${inp('url', '接口地址（可不填）')}${note}`,
    }[f.kind]();
    box.innerHTML = `<form class="ph-card sv-form kv-form" autocomplete="off"><b>${f.id ? '编辑' : '添加'}${kvName(f.kind)}</b>${body}${cats}<div class="sv-f-err"></div>
      <div class="sv-form-actions"><button class="btn btn-primary btn-sm">保存</button><button type="button" class="btn btn-sm" data-cancel>取消</button></div></form>`;
    const form = box.querySelector('form'), field = (n) => form.elements.namedItem(n);
    form.onsubmit = async (e) => {
      e.preventDefault();
      const r = await api.vault_save({ id: f.id, kind: f.kind, ...Object.fromEntries(new FormData(form)) });
      if (!r.ok && !r.locked) { form.querySelector('.sv-f-err').textContent = r.error; return; }
      if (kvOk(r)) { toast('已保存', 'success'); kvEdit(null); kvLoad(); }
    };
    form.querySelector('[data-cancel]').onclick = () => kvEdit(null);
    form.querySelectorAll('[data-imp]').forEach((b) => b.onclick = () => kvImport(b.dataset.imp));
    if ($('#kv-gen')) $('#kv-gen').onclick = async (e) => {
      const make = async (n, s) => { const pw = await api.vault_generate(n, s); if (form.isConnected) field('password').value = pw; };
      if (!field('password').value) { make(20, true); return; }
      popup(e.currentTarget, [{ header: '换成新的随机密码' }, { label: '20 位，带符号', run: () => make(20, true) }, { label: '20 位，只有字母数字', run: () => make(20, false) }, { label: '12 位，只有字母数字', run: () => make(12, false) }, { label: '32 位，带符号', run: () => make(32, true) }]);
    };
  }

  // ---- 导入、备份、改主密码
  async function kvImport(how) {
    const r = await kvDialog(() => api.vault_import(how));
    if (!r) return;
    const got = Object.entries(r.kinds).filter(([, n]) => n).sort((a, b) => b[1] - a[1]);
    const names = got.map(([k, n]) => `${n} 个${kvName(k)}`).join('、');
    const rest = [r.dup ? `${r.dup} 个已经有了` : '', r.bad ? `${r.bad} 个认不出或不支持` : ''].filter(Boolean).join('，');
    toast(names ? `导入了 ${names}${rest ? `；${rest}` : ''}` : rest || '里面没有账号', names ? 'success' : 'error');
    if (!names) return;
    K.tab = got[0][0]; K.form = null; K.q = ''; $('#kv-q').value = '';
    kvRender(); await kvLoad();
    if (how === 'file') toast('原来的导出文件没有加密，记得删掉');
  }
  function kvChangePw() {
    kvEdit(null);
    const box = $('#kv-form');
    box.innerHTML = `<form class="ph-card sv-form kv-form" autocomplete="off"><b>改主密码</b>
      <input class="input" type="password" name="old" placeholder="现在的主密码" autocomplete="new-password">
      <input class="input" type="password" name="pw" placeholder="新主密码（至少 ${K.st.min_password} 个字符）" autocomplete="new-password">
      <input class="input" type="password" name="pw2" placeholder="再输一次新主密码" autocomplete="new-password">
      <small class="sv-f-tip">本机的自动备份会一起清掉。你自己另存过的备份文件还是用旧主密码打开，改完最好重新备份一次。</small><div class="sv-f-err"></div>
      <div class="sv-form-actions"><button class="btn btn-primary btn-sm">改好</button><button type="button" class="btn btn-sm" data-cancel>取消</button></div></form>`;
    const form = box.querySelector('form'), err = form.querySelector('.sv-f-err'), val = (n) => form.elements.namedItem(n).value;
    form.elements.namedItem('old').focus(); syncHold();
    form.querySelector('[data-cancel]').onclick = () => kvEdit(null);
    form.onsubmit = async (e) => {
      e.preventDefault();
      if (val('pw') !== val('pw2')) { err.textContent = '两次输入的新主密码不一样'; return; }
      const r = await api.vault_change_password(val('old'), val('pw'));
      if (!r.ok && !r.locked) { err.textContent = r.error; return; }
      if (r.ok) { toast('主密码已更换', 'success'); kvEdit(null); } else kvOk(r);
    };
  }
  function kvSyncMenu() {
    const y = K.st.sync, set = async (id) => { K.st.sync = await api.vault_set_server(id); kvSync(); };
    if (!y.servers.length) return { label: '同步到服务器', hint: '先添加服务器', run: () => openPhone(null, 'server') };
    const sub = [...y.servers.map((s) => ({ label: s.name, checked: s.id === y.server, run: () => set(s.id) })), { label: '不同步', checked: !y.server, run: () => set('') }];
    if (y.server) sub.push('-', { label: '马上同步一次', run: async () => { K.st.sync = await api.vault_sync_now(); kvSync(); const s = K.st.sync; toast(s.state === 'ok' ? '服务器上已经是最新的' : s.error || '还没传完', s.state === 'ok' ? 'success' : 'error'); } });
    return { label: '同步到服务器', hint: y.name || '没开', sub };
  }
  $('#kv-menu').onclick = (e) => popup(e.currentTarget, [
    { label: '新建分类…', hint: '三个标签页共用', run: () => kvNameCat('') },
    kvSyncMenu(),
    { label: '从文件导入…', hint: '密码 CSV、验证器、.env', run: () => kvImport('file') },
    { label: '扫屏幕上的二维码', run: () => kvImport('screen') },
    { label: '从剪贴板导入', hint: '截图或链接', run: () => kvImport('clipboard') },
    '-',
    { label: '备份到文件…', hint: '加密的', run: async () => { if (await kvDialog(() => api.vault_export())) toast('已备份，恢复时要用现在的主密码', 'success'); } },
    { label: '改主密码…', run: kvChangePw },
    { label: '自动锁定', hint: K.st.minutes ? `${K.st.minutes} 分钟没用` : '只在锁屏时', sub: [[1, '1 分钟'], [5, '5 分钟'], [10, '10 分钟'], [30, '30 分钟'], [60, '1 小时'], [0, '只在 Windows 锁屏和退出时']].map(([n, name]) => (
      { label: name, checked: K.st.minutes === n, run: async () => { K.st.minutes = await api.vault_set_minutes(n); } })) },
  ], 'settings');
  $('#kv-lock').onclick = () => api.vault_lock();
  $('#kv-add').onclick = () => (K.form && !K.form.id ? kvEdit(null) : kvEdit({ kind: K.tab }));
  $('#kv-tabs').onclick = (e) => {
    const b = e.target.closest('button'); if (!b || b.dataset.k === K.tab) return;
    K.tab = b.dataset.k; K.naming = null; K.q = ''; $('#kv-q').value = ''; K.form = null; K.sel = null; K.full = null; K.show = {};
    kvTouch(); kvRender(); syncHold();
  };
  $('#kv-q').addEventListener('input', () => { K.q = $('#kv-q').value.trim(); kvList(); });

  async function openVault() {
    if (S.open) closeSearch();
    if (P.open) closePhone();
    if (N.open) closeNote(false);
    K.open = true; app.classList.add('vaulting');
    K.st = await api.vault_status();
    if (!K.open) return;
    if (K.st.unlocked) { api.vault_touch(); await kvEnter(); } else { kvForget(); kvRender(); $('#kv-pw').focus(); }
    syncHold();
  }
  function closeVault(focusInput = true) {
    K.open = false; app.classList.remove('vaulting'); clearTimeout(K.timer);
    kvForget(); $('#kv-form').innerHTML = ''; $('#kv-list').innerHTML = ''; $('#kv-gate').innerHTML = '';   // 页面里不留内容，下次打开重新取
    closePop(); syncHold();
    if (focusInput) input.focus();
  }
  $('#btn-vault').onclick = () => (K.open ? closeVault() : openVault());
  $('#kv-close').onclick = () => closeVault();
  $('#vault').addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || e.isComposing) return;
    e.preventDefault(); e.stopPropagation();
    if (K.drag) { kvDrop(false); kvList(); } else if (pop) closePop(); else if ($('#kv-form').innerHTML) kvEdit(null); else closeVault();
  });
  $('#vault').addEventListener('input', () => { kvTouch(); syncHold(); });
  $('#vault').addEventListener('focusin', syncHold);
  $('#vault').addEventListener('focusout', () => setTimeout(syncHold, 0));

  // ---------------- 启动 ----------------
  applyTheme();
  window.addEventListener('pywebviewready', async () => {
    api = window.pywebview.api;
    state = await api.state();
    refreshPills();
    refreshEffort();
    $('#hotkey-hint').textContent = `${state.hotkey.toUpperCase()} 或鼠标碰屏幕右边缘呼出我${state.voice_hotkey ? ` · ${state.voice_hotkey.toUpperCase()} 开口指挥我` : ''}`;
    $('#btn-voice-menu').title = `语音助手：开口说话，实时指挥 Bot 操作电脑${state.voice_hotkey ? `（${state.voice_hotkey.toUpperCase()}）` : ''}`;
    setPin(state.pinned);
    applyLook(state.look);
    loadAvatar();
    welcomeIn();
    loadSuggestions(false);
    handlers.shown();
    if (state.update) handlers.update({ state: 'available', ...state.update });
    $('#btn-note').title = `随手记：写点笔记和感想，发到 liyucheng.me${state.note_hotkey ? `（${state.note_hotkey.toUpperCase()}）` : ''}`;
    $('#btn-search').title = `搜索文件${state.search_hotkey ? `（${state.search_hotkey.toUpperCase()}）` : ''}`;
    S.index = await api.search_status();
    phoneRefresh();
    input.focus();
  });
})();
