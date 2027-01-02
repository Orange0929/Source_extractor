(() => {
  const el = id => document.getElementById(id);
  const active = () => !el('breathPanel').hidden;
  const list = el('breathList'), auto = el('breathAuto');
  let pid = '', revision = 0, records = [], shown = 0, snapshot = '', busy = false;
  const duration = c => c.end_s - c.start_s;

  function detach() {
    ++editorLoadToken;
    analysisController?.abort();
    editorTransport.stop();
    resetPlayer();
    expandEditor(false);
    clipEditor.remove();
    clipEditor.style.display = 'none';
    activeEditorRow = activeClipBounds = null;
    editorAudioId = '';
    editorDuration = 0;
  }
  function render(append = false) {
    if (!append) {
      detach();
      list.replaceChildren();
      shown = 0;
    }
    const key = el('breathOrder').value;
    const items = records.filter(c => !el('breathStars').checked || c.favorite);
    items.sort((a,b) => key === 'score' ? b.score-a.score :
      (duration(a)-duration(b)) * (key === 'short' ? 1 : -1));
    el('breathCount').textContent = items.length + '개 · 점수는 숨소리 추정치입니다. 클릭해서 듣고 구간을 조절하세요.';
    for (const c of items.slice(shown, shown+80)) {
      const row = document.createElement('div');
      row.className = 'result notranslate';
      const star = document.createElement('button');
      star.className = 'ghost';
      const label = () => {
        star.textContent = c.favorite ? '★' : '☆';
        star.setAttribute('aria-label', c.favorite ? '즐겨찾기 해제' : '즐겨찾기 추가');
      };
      label();
      star.onclick = async e => {
        e.stopPropagation();
        star.disabled = true;
        try {
          const params = new URLSearchParams({audio_id:c.audio_id,start:Math.round(c.start_s*100),
            end:Math.round(c.end_s*100),favorite:!c.favorite});
          await apiPostJson('/api/breaths/star?' + params, {});
          c.favorite = !c.favorite;
          label();
          if (el('breathStars').checked && !c.favorite && row.isConnected) render();
        } catch(err) { alert(err.message); }
        finally { star.disabled = false; }
      };
      const title = document.createElement('div');
      title.className = 't';
      title.textContent = '숨소리 · ' + duration(c).toFixed(2) + '초 · 감지 점수 ' + c.score;
      const meta = document.createElement('div');
      meta.className = 'm';
      meta.style.overflowWrap = 'anywhere';
      meta.append(document.createTextNode(c.name + ' · ' + c.start_s.toFixed(2) + '초'), star);
      row.append(title, meta);
      row.onclick = async () => {
        try {
          const name = 'Breath_' + c.name.replace(/\.[^.]+$/, '') + '_' + c.peak;
          const opening = openClipInEditor({...c, display_name:name}, row);
          const token = editorLoadToken;
          await opening;
          if (token === editorLoadToken && activeEditorRow === row) editorTransport.play();
        } catch(err) { if (err.message !== 'cancelled') alert(err.message); }
      };
      list.append(row);
      shown++;
    }
    el('breathMore').hidden = shown >= items.length;
  }

  async function refresh(force = false) {
    const profile = currentProfileId();
    const seq = ++revision;
    if (profile !== pid) {
      pid = profile;
      snapshot = '';
      records = [];
      list.replaceChildren();
      el('breathBadge').textContent = el('breathError').textContent = '';
      if (active()) render();
    }
    if (!profile) {
      el('breathStatus').textContent = '프로필을 먼저 선택하세요.';
      el('breathProgress').value = 0;
      el('breathRedo').disabled = el('breathStart').disabled = el('breathStop').disabled = true;
      return;
    }
    const url = '/api/breaths?' + new URLSearchParams({profile_id:profile, sensitivity:el('breathLevel').value});
    const status = await apiGet(url + '&include=false');
    if (seq !== revision || profile !== currentProfileId()) return;
    const {total,done,pending,failed,phase,error,blocked} = status;
    el('breathBadge').textContent = pending || failed ? '숨소리 ' + done + '/' + total + (blocked?' · 중단됨':failed?' · 실패 '+failed:'') : '';
    if (!active()) return;
    el('breathStatus').textContent = '원본 ' + total + '개 · 완료 ' + done + ' · 대기/진행 ' + pending +
      ' · 미분석 ' + (total-done-pending-failed) + ' · 실패 ' + failed + (phase?' · '+phase:'');
    el('breathProgress').max = total || 1;
    el('breathProgress').value = done;
    el('breathError').textContent = error;
    el('breathStart').disabled = !blocked && total === done + pending;
    el('breathStart').textContent = blocked || failed ? '미분석·실패 다시 시도' : '미분석 숨소리 분석';
    el('breathStop').disabled = !pending;
    el('breathRedo').disabled = !!pending || !done;
    const state = [profile,done,total,el('breathLevel').value].join(':');
    if (!force && (snapshot === state || activeEditorRow)) {
      el('breathRefresh').textContent = snapshot === state ? '결과 새로고침' : '새 결과 보기';
      return;
    }
    const data = await apiGet(url);
    if (seq !== revision || profile !== currentProfileId() || !active() || (!force && activeEditorRow)) return;
    records = data.results;
    snapshot = state;
    el('breathRefresh').textContent = '결과 새로고침';
    render();
  }
  function report(err) { el('breathError').textContent = err.message; }
  async function switchTab(breath) {
    if (active() === breath) return;
    ++searchRequest;
    ++revision;
    detach();
    el('dialoguePanel').hidden = breath;
    el('breathPanel').hidden = !breath;
    btnSaveManualClip.hidden = breath;
    for (const id of ['dialogueTab','breathTab']) {
      const selected = (id === 'breathTab') === breath;
      el(id).classList.toggle('ghost', !selected);
      el(id).setAttribute('aria-pressed', String(selected));
    }
    if (breath) await refresh(true);
    else await doSearch(false);
  }
  el('breathTab').onclick = () => switchTab(true).catch(report);
  el('dialogueTab').onclick = () => switchTab(false).catch(e=>alert(e.message));
  el('breathOrder').onchange = el('breathStars').onchange = () => render();
  el('breathMore').onclick = () => render(true);
  el('breathRefresh').onclick = el('breathLevel').onchange = () => refresh(true).catch(report);
  el('breathBoost').onchange = () => {
    if (!activeEditorRow || !editorDuration) return;
    editorTransport.stop();
    loadSelectionPreview();
    editorTransport.play();
  };
  for (const action of ['start','stop','redo']) {
    el({start:'breathStart',stop:'breathStop',redo:'breathRedo'}[action]).onclick = async () => {
      if (action === 'redo' && !confirm('현재 프로필의 숨소리만 다시 분석합니다. 대사와 원본은 유지됩니다. 계속할까요?')) return;
      snapshot = '';
      try {
        await apiPostJson('/api/breaths/control?' + new URLSearchParams({profile_id:currentProfileId(),action}), {});
        await refresh();
      } catch(e) { report(e); }
    };
  }
  apiGet('/api/breaths/settings').then(value => {
    auto.checked = value;
    auto.disabled = false;
  }).catch(report);
  window.breathView = {active, refresh, boost:()=>active() && el('breathBoost').checked, save:async()=>{
    if (!auto.disabled) await apiPostJson('/api/breaths/settings?auto='+auto.checked,{});
  }};
  async function poll() {
    if (!busy && !document.hidden) {
      busy = true;
      try { await refresh(); } catch(e) { report(e); } finally { busy = false; }
    }
    setTimeout(poll,active()?2200:6000);
  }
  poll();
})();
