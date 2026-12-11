const $ = id => document.getElementById(id);
const player = $('video');
const categories = {
  picture:new Set(['黑帧','白帧','闪帧','剪辑残帧','停帧']),
  audio:new Set(['无音轨','音频静音','音频断档','音频削波','声道异常','响度']),
  subtitle:new Set(['字幕同步','字幕漏句','字幕疑似错字','字幕文案差异','字幕空格','字幕繁体字','字幕裁切','字幕重复','字幕可读性','对白文字待核','字幕叠花'])
};
const categoryLabels = {picture:'画面',audio:'音频',subtitle:'字幕'};
const severityByType = Object.fromEntries([
  ...['黑帧','白帧','闪帧','剪辑残帧','无音轨','音频静音','声道异常','字幕疑似错字','字幕漏句','字幕裁切'].map(type=>[type,'must']),
  ['对白文字待核','ask']
]);
const unknownTypes = new Set();
const regions = {lower:[.55,1],bottom:[.72,1],middle:[.32,.81],top:[.05,.55]};
const toleranceSlider = $('syncTolerance');
const toleranceKey = 'qc-sync-tolerance';
const scriptKey = 'qc-active-script';
const parallelScans = $('parallelScans');
const parallelKey = 'qc-parallel-scans';
const scanMode = $('scanMode');
const queue = [];
const scanSelection = new Set();
let selectionAnchor = null, activeBatch = null;
let source = null, localUrl = '', script = null, result = null, marks = {}, filter = 'all', selected = null;
let running = false, clipEnd = null, readingScript = false, scriptRevision = 0;

function node(tag, className, value) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value !== undefined) element.textContent = value;
  return element;
}
function time(value) {
  const ms = Math.max(0, Math.round(value * 1000));
  return [Math.floor(ms / 3600000),Math.floor(ms / 60000) % 60,Math.floor(ms / 1000) % 60]
    .map(n => String(n).padStart(2,'0')).join(':') + '.' + String(ms%1000).padStart(3,'0');
}
function issueCategory(issue) {
  for (const [category,types] of Object.entries(categories)) {
    if (types.has(issue.type)) return category;
  }
  if (!unknownTypes.has(issue.type)) {
    unknownTypes.add(issue.type);
    console.warn('未归类的质检类型，已列入字幕',issue.type);
  }
  return 'subtitle';
}
function issueTime(issue) {
  return issue.time===0 && issue.end===null ? '全片' : time(issue.time);
}
function reviewKey(item) {
  const identity = item.file
    ? ['file',item.file.name,item.file.size,item.file.lastModified]
    : ['sample',item.id,item.name];
  return 'qc-review-v2:'+JSON.stringify(identity);
}
function issueKey(item) {
  return JSON.stringify([item.type,Math.round(item.time*1000),item.title]);
}
function readReviews(item) {
  try { return JSON.parse(localStorage.getItem(reviewKey(item))) || {}; } catch { return {}; }
}
function recoverPreviousReviews(item, jobId) {
  try {
    const key=reviewKey(item);
    if (localStorage.getItem(key)!==null) return;
    const previous=JSON.parse(localStorage.getItem('qc-review-'+jobId));
    if (!previous) return;
    const updated=Object.fromEntries(item.result.issues.filter(issue=>previous[issue.id])
      .map(issue=>[issueKey(issue),previous[issue.id]]));
    localStorage.setItem(key,JSON.stringify(updated));
  } catch {}
}
function syncOffset(value) {
  if (value===null || value===undefined) return '';
  if (Math.abs(value)<.005) return '基本同步';
  return (value<0 ? '早 ' : '晚 ')+Math.abs(value).toFixed(2)+' 秒';
}
function reportIssues(report = result) {
  const tolerance=Number(toleranceSlider.value);
  return (report?.issues || []).filter(item=>item.type!=='字幕可读性' && (!item.sync || item.sync.error>tolerance));
}
function updateTolerance() {
  const label = Number(toleranceSlider.value).toFixed(2)+' 秒';
  $('syncToleranceValue').textContent = label;
  toleranceSlider.setAttribute('aria-valuetext',label);
}
try {
  const savedTolerance = localStorage.getItem(toleranceKey);
  if (savedTolerance !== null && Number.isFinite(Number(savedTolerance))) toleranceSlider.value=savedTolerance;
  const savedParallelScans = localStorage.getItem(parallelKey);
  if (Array.from(parallelScans.options).some(option=>option.value===savedParallelScans)) parallelScans.value=savedParallelScans;
} catch {}
parallelScans.onchange = () => {
  try { localStorage.setItem(parallelKey,parallelScans.value); } catch {}
};
updateTolerance();
toleranceSlider.oninput = () => {
  updateTolerance();
  try { localStorage.setItem(toleranceKey,toleranceSlider.value); } catch {}
  if (selected?.sync && selected.sync.error<=Number(toleranceSlider.value)) {
    selected=null;
    renderStills();
  }
  if (result) render();
  renderQueue();
};
async function json(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '本机服务请求失败');
  return data;
}
function status(message, percent) {
  $('progress').hidden = percent===undefined || percent>=100;
  $('progressText').textContent = message;
  $('bar').value = percent || 0;
  $('visibleStatus').textContent=message;
  $('visibleStatus').hidden=!message;
  if (percent>=100) {
    document.body.dataset.phase='done';
    $('localState').textContent='检测完成';
  }
}
function scanTargets() {
  if (scanMode.value==='single') return source ? [source] : [];
  if (scanSelection.size) return queue.filter(item=>scanSelection.has(item));
  const remaining=queue.filter(item=>item.state!=='done');
  return remaining.length ? remaining : [...queue];
}
function lock(value) {
  running = value;
  for (const id of ['videoFile','scriptFile','quickScriptDrop','removeScript','subtitles','region','scanMode']) $(id).disabled = value;
  parallelScans.disabled=value || scanMode.value==='single';
  $('speechReview').disabled = value || !$('subtitles').checked;
  const count=scanTargets().length;
  $('scan').disabled = value ? !activeBatch || activeBatch.changing : readingScript || !count;
  $('scan').textContent = value ? (activeBatch?.paused ? '继续检测' : '暂停检测') :
    count>1 ? '审核 '+count+' 条' : '开始检测';
}
scanMode.onchange=()=>{
  scanSelection.clear();
  selectionAnchor=source;
  lock(running);
  renderQueue();
};
function clearScript() {
  scriptRevision++;
  readingScript = false;
  script = null;
  try { localStorage.removeItem(scriptKey); } catch {}
  $('scriptFile').value = '';
  showScriptImport(null);
  $('removeScript').hidden = true;
}
function showReport(item) {
  result=item?.result || null;
  if (!running) {
    document.body.dataset.phase=result?'done':'idle';
    $('localState').textContent=result?'检测完成':'本机运行';
  }
  selected=null;
  clipEnd=null;
  filter='all';
  $('stills').hidden=true;
  $('frameTools').hidden=!result;
  $('playerControls').hidden=!result && !Number.isFinite(player.duration);
  $('videoSeek').max=result?.duration || player.duration || 0;
  marks=item ? readReviews(item) : {};
  $('videoMeta').textContent=result ? [result.size,result.fps+' fps',time(result.duration)].filter(Boolean).join(' · ') : '';
  showTime();
  renderEpisode();
  render();
}
function selectVideo(item) {
  if (source===item) return;
  if (localUrl) URL.revokeObjectURL(localUrl);
  localUrl='';
  source=item;
  $('currentClip').hidden=!item;
  $('currentName').textContent=item?.name || '';
  $('currentName').title=item?.name || '';
  $('videoError').hidden=true;
  $('orbitDock').hidden=!item;
  $(item?'orbitDock':'orbitHome').append($('spaceScene'));
  $('emptyVideo').hidden=!!item;
  player.hidden=!item;
  $('playerControls').hidden=true;
  $('expandPreview').disabled=!item;
  if (item) {
    if (item.id) player.src='/api/media/'+item.id;
    else {
      localUrl=URL.createObjectURL(item.file);
      player.src=localUrl;
    }
  } else {
    player.pause();
    player.removeAttribute('src');
    player.load();
  }
  showReport(item);
  renderQueue();
}
$('chooseClip').onclick=()=>$('videoFile').click();
function addFiles(files) {
  if (running) return;
  const added=[];
  let skipped=0;
  for (const file of files) {
    if (!/\.(mp4|mov|m4v|webm|mkv)$/i.test(file.name) || !file.size || file.size>4*1024**3) {
      skipped++;
      continue;
    }
    const item={file,name:file.name,state:'pending'};
    queue.push(item);
    added.push(item);
  }
  if (!source || queue.length===1) selectVideo(added[0] || queue[0] || null);
  lock(false);
  renderQueue();
  if (added.length && $('queuePanel').classList.contains('drawer-open')) toggleQueue(false);
  status(skipped ? '已跳过 '+skipped+' 个格式不支持、空文件或超过 4 GB 的文件' : '');
}
$('videoFile').addEventListener('change',event=>{
  addFiles([...event.target.files]);
  event.target.value='';
});
$('quickScriptDrop').onclick=()=>$('scriptFile').click();
const isScriptFile=file=>/\.(docx|txt|md)$/i.test(file.name);
function clearDropHighlight() {
  for (const id of ['drop','scriptDrop','quickScriptDrop']) $(id).classList.remove('drag');
}
window.addEventListener('dragover',event=>{
  if (!Array.from(event.dataTransfer?.types || []).includes('Files')) return;
  event.preventDefault();
  event.dataTransfer.dropEffect=running?'none':'copy';
  clearDropHighlight();
  if (running) return;
  const target=event.target.closest?.('#drop, #scriptDrop, #quickScriptDrop');
  if (target) target.classList.add('drag');
});
window.addEventListener('dragleave',event=>{
  if (!event.relatedTarget || !event.target.closest?.('.file')?.contains(event.relatedTarget)) clearDropHighlight();
});
window.addEventListener('drop',event=>{
  const files=Array.from(event.dataTransfer?.files || []);
  if (!files.length) return;
  event.preventDefault();
  clearDropHighlight();
  if (running) return;
  const scriptZone=event.target.closest?.('.script-drop');
  const references=files.filter(isScriptFile);
  const videos=files.filter(file=>!isScriptFile(file));
  if (scriptZone && !references.length) {
    status('请选择 DOCX、TXT 或 MD 剧本');
    return;
  }
  if (videos.length && !scriptZone) addFiles(videos);
  if (references.length===1) importScript(references[0]);
  else if (references.length>1) status('一次可导入一份剧本，请只拖入一个剧本文件');
});
function showScriptImport(item,loading='') {
  const name=loading || item?.name;
  const description=loading?'正在读取剧本':item ? (item.numbered ? '已读取 '+item.numbered+' 集 · '+item.lines+' 条对白' : '未找到集数标题 · '+item.lines+' 条对白') : '';
  $('scriptName').textContent=name || '导入剧本';
  $('scriptMeta').textContent=description || '拖入或点选 DOCX、TXT、MD';
  $('quickScriptName').textContent=name || '拖入剧本';
  $('quickScriptName').title=name || '';
  $('quickScriptMeta').textContent=description || 'DOCX、TXT、MD';
}
function setScript(item) {
  script=item;
  showScriptImport(item);
  $('removeScript').hidden=false;
  try { localStorage.setItem(scriptKey,item.id); } catch {}
}
async function restoreScript() {
  let id;
  try { id=localStorage.getItem(scriptKey); } catch { return; }
  if (!id) return;
  const ticket=++scriptRevision;
  readingScript=true;
  lock(running);
  try {
    const item=await json('/api/scripts/'+id);
    if (ticket===scriptRevision) setScript(item);
  } catch {
    if (ticket===scriptRevision) clearScript();
  } finally {
    if (ticket===scriptRevision || !readingScript) {
      readingScript=false;
      lock(running);
    }
  }
}
function resetQueueReports(items=queue) {
  for (const item of items) {
    item.state='pending';
    delete item.result;
    delete item.error;
    delete item.progress;
  }
  if (items.includes(source)) showReport(source);
  renderQueue();
}
async function importScript(file) {
  if (!file || running) return;
  if (!isScriptFile(file) || !file.size || file.size>5_000_000) {
    status('请选择 5 MB 以内的 DOCX、TXT 或 MD 剧本');
    return;
  }
  const ticket=++scriptRevision;
  readingScript = true;
  showScriptImport(script,file.name);
  $('removeScript').hidden = false;
  lock(running);
  status('正在读取剧本');
  try {
    const item = await json('/api/scripts',{method:'POST',headers:{'X-Filename':encodeURIComponent(file.name)},body:file});
    if (ticket !== scriptRevision) return;
    const changed=item.id!==script?.id;
    setScript(item);
    if (changed) resetQueueReports();
    status('已导入剧本');
  } catch (error) {
    if (ticket !== scriptRevision) return;
    showScriptImport(script);
    $('removeScript').hidden=!script;
    status(error.message || '无法读取剧本，请重新导入');
  } finally {
    if (ticket === scriptRevision) {
      readingScript = false;
      lock(running);
    }
  }
}
$('scriptFile').onchange=event=>{
  importScript(event.target.files[0]);
  event.target.value='';
};
$('removeScript').onclick = () => {
  clearScript();
  resetQueueReports();
  lock(running);
  status('已移除剧本');
  $('scriptFile').focus();
};
for (const id of ['subtitles','speechReview','region']) {
  $(id).onchange=()=>{
    if (!running) resetQueueReports();
    lock(running);
  };
}
async function scanVideo(item, config, notify) {
  if (!item.id) {
    notify('正在读取成片',1);
    const uploaded=await json('/api/videos',{method:'POST',headers:{'X-Filename':encodeURIComponent(item.name)},body:item.file});
    item.id=uploaded.id;
  }
  const job=await json('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({id:item.id,...config})});
  for (;;) {
    const data=await json('/api/jobs/'+job.id);
    if (data.state==='error') throw new Error(data.message);
    if (data.state==='done') {
      item.result=data.result;
      recoverPreviousReviews(item,job.id);
      return;
    }
    notify(data.message,data.progress,Boolean(data.paused));
    await new Promise(resolve=>setTimeout(resolve,650));
  }
}
function batchControl(batch, action) {
  return '/api/batches/'+batch.id+'/'+action;
}
window.addEventListener('pagehide',event=>{
  if (!event.persisted && activeBatch) navigator.sendBeacon(batchControl(activeBatch,'resume'));
});
async function toggleBatchPause(batch) {
  if (!batch || batch.changing) return;
  const pausing=!batch.paused;
  if (pausing) {
    batch.paused=true;
    batch.gate=new Promise(resolve=>{ batch.release=resolve; });
  }
  batch.changing=true;
  lock(true);
  batch.refresh();
  try {
    await json(batchControl(batch,pausing?'pause':'resume'),{method:'POST'});
    if (!pausing) {
      batch.paused=false;
      batch.release();
    }
  } catch (error) {
    if (pausing) {
      batch.paused=false;
      batch.release();
    }
    if (activeBatch===batch) status(error.message);
    return;
  } finally {
    batch.changing=false;
    if (activeBatch===batch) lock(true);
    else if (pausing && batch.paused) await json(batchControl(batch,'resume'),{method:'POST'}).catch(()=>{});
  }
  if (activeBatch===batch) batch.refresh();
}
$('scan').onclick = async () => {
  if (running) return toggleBatchPause(activeBatch);
  if (readingScript) return;
  const jobs=scanTargets();
  if (!jobs.length) return;
  const batch={id:crypto.randomUUID().replaceAll('-',''),paused:false,changing:false,refresh:updateProgress};
  activeBatch=batch;
  const config={batch:batch.id,scriptId:script?.id,band:regions[$('region').value],subtitles:$('subtitles').checked,
                speechReview:$('subtitles').checked && $('speechReview').checked};
  const workers=Math.min(Number(parallelScans.value),jobs.length);
  const active=new Set();
  const pending=new Set(jobs);
  let next=0, finished=0, failures=0;
  function updateProgress() {
    const settled=finished+failures;
    const total=settled+active.size+queue.filter(item=>pending.has(item)).length;
    const work=[...active].reduce((sum,item)=>sum+item.progress,settled*100);
    const first=active.values().next().value;
    const waiting=batch.paused && [...active].some(item=>!item.paused);
    const message=batch.paused ? (waiting ? '正在暂停 · 等待当前检测步骤结束' : '已暂停 · 可继续检测') :
      jobs.length===1 && first ? first.name+' · '+first.message :
      '批量审核 · '+active.size+' 条处理中 · '+settled+'/'+total+' 条已处理';
    document.body.dataset.phase=batch.paused?'paused':'scanning';
    $('localState').textContent=batch.paused?(waiting?'正在暂停':'检测已暂停'):'正在检测';
    status(message,Math.min(99,Math.round(work/(total || 1))));
    renderQueue();
  }
  document.body.dataset.phase='scanning';
  $('localState').textContent='正在检测';
  $('settings').open=false;
  lock(true);
  async function worker() {
    while (next<jobs.length) {
      while (batch.paused) await batch.gate;
      if (next>=jobs.length) return;
      const item=jobs[next++];
      pending.delete(item);
      if (!queue.includes(item)) continue;
      active.add(item);
      item.state='running';
      item.progress=0;
      item.message='等待检测';
      item.paused=false;
      item.result=null;
      if (source===item) showReport(item);
      updateProgress();
      try {
        await scanVideo(item,config,(message,percent,paused)=>{
          item.progress=Math.max(item.progress,percent);
          item.message=message;
          item.paused=paused;
          updateProgress();
        });
        item.state='done';
        finished++;
      } catch (error) {
        item.state='error';
        item.error=error.message;
        failures++;
      }
      active.delete(item);
      if (source===item) showReport(item);
      updateProgress();
    }
  }
  try {
    await Promise.all(Array.from({length:workers},worker));
    status(jobs.length===1 && failures ? '检测失败 · '+jobs[0].error :
      jobs.length===1 ? '检查完成' : '批量审核完成 · 成功 '+finished+' 条'+(failures?' · 失败 '+failures+' 条':''),
      finished ? 100 : undefined);
  } finally {
    activeBatch=null;
    if (batch.paused && !batch.changing) void json(batchControl(batch,'resume'),{method:'POST'}).catch(()=>{});
    if (['scanning','paused'].includes(document.body.dataset.phase)) {
      document.body.dataset.phase='idle';
      $('localState').textContent='本机运行';
    }
    lock(false);
    renderQueue();
  }
};
function chooseQueueItem(item, event) {
  const multiple=scanMode.value==='batch' && !running;
  if (multiple && event.shiftKey) {
    const first=queue.indexOf(selectionAnchor || source || item);
    const last=queue.indexOf(item);
    if (!event.ctrlKey && !event.metaKey) scanSelection.clear();
    for (const clip of queue.slice(Math.min(first,last),Math.max(first,last)+1)) scanSelection.add(clip);
  } else if (multiple && (event.ctrlKey || event.metaKey)) {
    if (!scanSelection.delete(item)) scanSelection.add(item);
    selectionAnchor=item;
  } else if (!running) {
    scanSelection.clear();
    selectionAnchor=item;
  }
  selectVideo(item);
  lock(running);
  renderQueue();
  if (!(multiple && (event.shiftKey || event.ctrlKey || event.metaKey)) && $('queuePanel').classList.contains('drawer-open')) toggleQueue(false);
}
function renderQueue() {
  const list=$('queueItems');
  $('exportBatch').disabled=!queue.some(item=>item.state==='done');
  const active=queue.filter(item=>item.state==='running').length;
  const picked=scanSelection.size;
  $('queueSelectionHelp').hidden=scanMode.value==='single';
  $('queueStatus').textContent=queue.length ? queue.length+' 条成片 · '+queue.filter(item=>item.state==='done').length+' 条已完成'+(active?' · '+active+' 条处理中':picked?' · 已选 '+picked+' 条':'') : '暂无成片';
  list.replaceChildren();
  if (!queue.length) list.append(node('p','queue-empty','将一条或多条成片拖到上方。'));
  for (const item of queue) {
    const picked=scanSelection.has(item);
    const paused=item.state==='running' && item.paused;
    const row=node('div','queue-item'+(source===item?' active':'')+(picked?' queued-for-scan':''));
    row.dataset.state=paused?'paused':item.state;
    const choose=node('button','queue-open');
    choose.type='button';
    choose.setAttribute('aria-pressed',String(scanMode.value==='single'?source===item:picked));
    if (source===item) choose.setAttribute('aria-current','true');
    const stateLabels={pending:'待检测',running:(paused?'已暂停':item.message || '检测中')+' '+item.progress+'%',done:'检测完成',error:item.error || '检测失败'};
    const episode=item.result?.episode;
    const summary=item.result ? (episode?.state==='identified' ? episodeLabel(episode.number)+' · ' : episode ? '集数待确认 · ' : '')+reportIssues(item.result).length+' 个提示' : stateLabels[item.state];
    const file=node('div','queue-file');
    const name=node('strong','',item.name);
    name.title=item.name;
    const dot=node('i','queue-dot');
    dot.setAttribute('aria-hidden','true');
    file.append(dot,name);
    choose.append(file,node('span','',summary));
    choose.onclick=event=>chooseQueueItem(item,event);
    const remove=node('button','button small queue-remove','×');
    remove.type='button';
    remove.setAttribute('aria-label','移除 '+item.name);
    remove.disabled=item.state==='running';
    remove.onclick=()=>{
      const index=queue.indexOf(item);
      queue.splice(index,1);
      scanSelection.delete(item);
      if (selectionAnchor===item) selectionAnchor=null;
      if (item===source) selectVideo(queue[Math.min(index,queue.length-1)] || null);
      lock(running);
      renderQueue();
      if (!running) status('');
    };
    row.append(choose,remove);
    if (item.result) {
      const issues=reportIssues(item.result);
      const itemReviews=item===source?marks:readReviews(item);
      const progress=node('progress','queue-review');
      progress.max=issues.length || 1;
      progress.value=issues.length ? issues.filter(issue=>itemReviews[issueKey(issue)]).length : 1;
      progress.setAttribute('aria-label',item.name+'的复核进度');
      row.append(progress);
    }
    list.append(row);
  }
}
function setTime(value) {
  if (!Number.isFinite(player.duration)) return;
  player.currentTime=Math.max(0,Math.min(value,player.duration-.001));
  showTime();
}
function showTime() {
  $('frameTime').textContent=time(player.currentTime || 0);
  $('frameNumber').textContent=result?.fps ? '#'+(Math.floor((player.currentTime || 0)*result.fps+.001)+1) : '';
  const timelineDuration=result?.duration || player.duration;
  const position=Number.isFinite(timelineDuration) && timelineDuration>0 ? player.currentTime/timelineDuration*100 : 0;
  $('playhead').parentElement.style.setProperty('--cursor',Math.min(100,Math.max(0,position))+'%');
  if (Number.isFinite(player.duration)) {
    $('videoSeek').value = player.currentTime;
    $('videoSeek').setAttribute('aria-valuetext',time(player.currentTime));
    $('playerTime').textContent = time(player.currentTime).slice(3,8)+' / '+time(player.duration).slice(3,8);
  }
}
function go(item, focus=false) {
  selected=item;
  clipEnd=null;
  if (issueTime(item)!=='全片') {
    player.pause();
    setTime(item.time+.003);
  }
  render();
  renderStills();
  const current=$('findings').querySelector('.finding.active');
  if (focus) current?.querySelector('.jump')?.focus({preventScroll:true});
  current?.scrollIntoView({block:'nearest'});
}
function renderStills() {
  const box=$('stills');
  box.replaceChildren();
  box.hidden=!selected?.frames?.length || issueTime(selected)==='全片';
  if (box.hidden) return;
  selected.frames.forEach((value,index) => {
    const number=index+Math.max(0,selected.frame-1);
    const button=node('button','still'+(number===selected.frame?' active':''));
    button.type='button';
    const image=node('img');
    image.alt='第 '+(number+1)+' 帧';
    image.src='/api/frame/'+source.id+'/'+number;
    button.append(image,node('span','',time(value)));
    button.onclick=()=>{ player.pause(); setTime(value+.003); };
    box.append(button);
  });
}
function renderTimeline(issues) {
  const lanes=$('timelineTracks');
  lanes.replaceChildren();
  const duration=result?.duration || player.duration;
  for (const category of Object.keys(categories)) {
    const lane=node('div','timeline-track');
    lane.setAttribute('role','group');
    lane.setAttribute('aria-label',categoryLabels[category]+'问题');
    lane.addEventListener('click',event=>{
      if (event.target!==lane || !Number.isFinite(duration) || duration<=0) return;
      const box=lane.getBoundingClientRect();
      if (box.width>0) setTime((event.clientX-box.left)/box.width*duration);
    });
    lanes.append(lane);
    if (!Number.isFinite(duration) || duration<=0) continue;
    for (const item of issues) {
      if (issueCategory(item)!==category || issueTime(item)==='全片') continue;
      const marker=node('button','timeline-point '+category+
        (selected?.id===item.id?' active':'')+(marks[issueKey(item)]==='排除'?' excluded':''));
      marker.type='button';
      marker.style.setProperty('--at',Math.max(0,Math.min(99.8,item.time/duration*100))+'%');
      const length=item.end!==null && item.end-item.time>=.2 ? (Math.min(duration,item.end)-item.time)/duration*100 : 0;
      marker.style.setProperty('--length',Math.max(0,length)+'%');
      marker.title=categoryLabels[category]+' · '+item.title+' · '+issueTime(item);
      marker.setAttribute('aria-label',marker.title);
      marker.onclick=()=>{
        if (!filteredIssues(issues).includes(item)) filter='all';
        go(item,true);
      };
      lane.append(marker);
    }
  }
}
$('before').onclick=()=>{ player.pause(); clipEnd=null; setTime(player.currentTime-1/(result?.fps || 30)); };
$('after').onclick=()=>{ player.pause(); clipEnd=null; setTime(player.currentTime+1/(result?.fps || 30)); };
$('replay').onclick=()=> {
  const playable=selected && issueTime(selected)!=='全片';
  const at=playable ? selected.time : player.currentTime;
  clipEnd=(playable ? selected.end ?? at : at)+1.5;
  setTime(at-1.5);
  player.play().catch(()=>{});
};
$('expandPreview').onclick = () => {
  if (!source || $('previewDialog').open) return;
  $('expandedDock').append($('playback'));
  $('previewDialog').showModal();
  $('closePreview').focus();
};
$('closePreview').onclick = () => $('previewDialog').close();
$('previewDialog').addEventListener('close', () => {
  $('previewDock').append($('playback'));
  $('expandPreview').focus();
});
player.addEventListener('loadedmetadata', () => {
  if (!Number.isFinite(player.duration)) return;
  $('playerControls').hidden = false;
  $('videoSeek').max = player.duration;
  $('videoError').hidden=true;
  showTime();
});
$('playPause').onclick = () => {
  if (player.paused) player.play().catch(() => status('当前视频无法播放'));
  else player.pause();
};
for (const event of ['play','pause','ended']) {
  player.addEventListener(event, () => { $('playPause').textContent = player.paused ? '播放' : '暂停'; });
}
$('videoSeek').oninput = event => {
  clipEnd = null;
  setTime(Number(event.target.value));
};
$('muteVideo').onclick = () => { player.muted = !player.muted; };
$('videoVolume').oninput = event => {
  player.volume = Number(event.target.value);
  player.muted = false;
};
player.addEventListener('volumechange', () => {
  $('muteVideo').setAttribute('aria-pressed',String(player.muted));
  $('muteVideo').textContent = player.muted ? '取消静音' : '静音';
  $('videoVolume').value = player.volume;
});
player.addEventListener('timeupdate',()=> {
  showTime();
  if (clipEnd!==null && player.currentTime>=clipEnd) {player.pause();clipEnd=null;}
});
player.addEventListener('seeked',showTime);
player.addEventListener('error',()=> {
  if (player.getAttribute('src')) {
    $('videoError').hidden=false;
    if (result) $('playerControls').hidden=false;
  }
});
document.querySelector('.filters').addEventListener('click',event=>{
  const choice=event.target.closest('[data-filter]')?.dataset.filter;
  if (choice) {filter=choice;render();}
});
$('issueSort').onchange=()=>render();
function episodeLabel(number) {
  return number === null ? '未标集数' : '第 '+number+' 集';
}
function renderEpisode() {
  const match = result?.episode;
  $('episodePanel').hidden = !match;
  if (!match) return;
  const candidates = $('episodeCandidates');
  const anchors = $('episodeAnchors');
  candidates.replaceChildren();
  anchors.replaceChildren();
  const titles = {identified:'匹配到 '+episodeLabel(match.number),ambiguous:'有多集对白相近',
    insufficient:'对白证据不足，暂未定位集数',unnumbered:'对白已匹配，剧本未标集数'};
  $('episodeTitle').textContent = titles[match.state];
  $('episodeTrigger').textContent=match.state==='identified' ? episodeLabel(match.number)+' · '+match.score+'%' : '集数待确认';
  $('episodeSummary').textContent = [
    '已对照 '+match.episodes+' 个剧本段落',
    match.count ? match.count+' 处台词锚点' : '暂无可用台词锚点',
    match.state==='identified' ? '匹配度 '+match.score+'%' : ''
  ].filter(Boolean).join(' · ');
  for (const candidate of match.candidates) {
    candidates.append(node('span','episode-candidate',episodeLabel(candidate.number)+' · '+candidate.score+'%'));
  }
  $('episodeEvidence').hidden = !match.anchors.length;
  $('episodeEvidenceTitle').textContent = match.state==='identified' || !match.candidates.length
    ? '台词锚点' : episodeLabel(match.candidates[0].number)+'的候选台词锚点';
  $('episodeEvidence').open = true;
  for (const anchor of match.anchors) {
    const button = node('button','episode-anchor');
    button.type='button';
    const heading = node('span','anchor-header');
    heading.append(node('strong','',anchor.role),node('span','time',time(anchor.time)));
    button.append(heading,node('span','anchor-script',anchor.reference),
      node('span','anchor-observed',anchor.source+' · '+anchor.observed));
    button.onclick=()=>go(anchor);
    anchors.append(button);
  }
}
function audioMeasurements(audio) {
  if (audio?.present!==true) return [];
  const layouts={mono:'单声道',stereo:'立体声'};
  const pairs=[];
  if (audio.layout) pairs.push(['声道',layouts[audio.layout] || audio.layout]);
  if (Number.isFinite(audio.sampleRate)) pairs.push(['采样率',Number(audio.sampleRate/1000)+' kHz']);
  for (const [field,label,unit,digits] of [
    ['loudness','综合响度',' LUFS',1],['range','响度范围',' LU',1],['truePeak','真峰值',' dBTP',1],
    ['correlation','声道相关性','',3]
  ]) {
    if (Number.isFinite(audio[field])) pairs.push([label,audio[field].toFixed(digits)+unit]);
  }
  return pairs;
}
function renderAudioSummary() {
  const audio=result?.audio;
  const panel=$('audioSummary');
  panel.hidden=!audio;
  if (!audio) return;
  const pairs=audioMeasurements(audio);
  const message=audio.present===false ? '成片没有音轨' : pairs.length ? '' : '本次未获得音频测量数据';
  $('audioSummaryMessage').textContent=message;
  $('audioSummaryMessage').hidden=!message;
  $('audioMetrics').replaceChildren(...pairs.map(([name,value])=>{
    const entry=node('div','audio-metric');
    entry.append(node('dt','',name),node('dd','',value));
    return entry;
  }));
}
function filteredIssues(issues=reportIssues()) {
  const severityOrder={must:0,suggest:1,ask:2};
  const priority=item=>severityOrder[severityByType[item.type] || 'suggest'];
  return issues.filter(item=>filter==='all' || filter===issueCategory(item) ||
    (filter==='unreviewed' && !marks[issueKey(item)])).sort((a,b)=>{
      if (filter==='all') {
        const group=Number(issueTime(b)==='全片')-Number(issueTime(a)==='全片');
        if (group) return group;
      }
      if ($('issueSort').value==='severity' && priority(a)!==priority(b)) return priority(a)-priority(b);
      return a.time-b.time;
    });
}
function applyReview(item,label,advance) {
  const visible=filteredIssues();
  const current=visible.findIndex(issue=>issue.id===item.id);
  const key=issueKey(item);
  if (!label || marks[key]===label) delete marks[key];
  else marks[key]=label;
  try {localStorage.setItem(reviewKey(source),JSON.stringify(marks));} catch {}
  renderQueue();
  if (advance && marks[key] && $('autoNext').checked) {
    const ordered=[...visible.slice(current+1),...visible.slice(0,Math.max(0,current))];
    const next=ordered.find(issue=>!marks[issueKey(issue)]);
    if (next) {
      go(next,true);
      return;
    }
  }
  render();
  const active=$('findings').querySelector('.finding.active');
  active?.querySelector('.jump')?.focus({preventScroll:true});
}
function nextQueueItem() {
  const next=queue[queue.indexOf(source)+1];
  if (next) selectVideo(next);
}
function findingCard(item) {
  const mark=marks[issueKey(item)];
  const active=selected?.id===item.id;
  const entry=node('article','finding'+(active?' active':'')+(mark==='排除'?' excluded':''));
  const jump=node('button','jump');
  jump.type='button';
  jump.setAttribute('aria-pressed',String(active));
  jump.onclick=()=>go(item,true);
  const line=node('div','line');
  line.append(node('span','tag '+issueCategory(item),item.type));
  const severity=severityByType[item.type];
  if (severity) line.append(node('span','severity '+severity,severity==='must'?'● 必改':'○ 待核'));
  if (mark==='确认有问题') {
    const dot=node('span','confirmed-dot');
    dot.title='已确认';
    dot.setAttribute('aria-label','已确认');
    line.append(dot);
  }
  line.append(node('span','time',issueTime(item)));
  jump.append(line,node('h3','',item.title),node('p','',item.detail));
  if (item.sync && active) {
    const offset=['起点'+syncOffset(item.sync.start),item.sync.end===null?'':'终点'+syncOffset(item.sync.end)];
    jump.append(node('p','sync-offset',offset.filter(Boolean).join(' · ')));
  }
  const choices=node('div','decision');
  for (const [label,key] of [['确认有问题','1'],['排除','2']]) {
    const option=node('button','',label);
    option.type='button';
    option.setAttribute('aria-pressed',mark===label);
    const hint=node('kbd','',key);
    hint.setAttribute('aria-hidden','true');
    option.append(hint);
    option.onclick=()=>applyReview(item,label,false);
    choices.append(option);
  }
  entry.append(jump,choices);
  return entry;
}
function render() {
  const list=$('findings');
  const keepScroll=list.scrollTop;
  list.replaceChildren();
  $('notes').replaceChildren(...(result?.notes || []).map(note=>node('p','note',note)));
  document.querySelectorAll('[data-filter]').forEach(button=>button.setAttribute('aria-pressed',button.dataset.filter===filter));
  const issues=reportIssues();
  const counts={picture:0,audio:0,subtitle:0};
  for (const item of issues) counts[issueCategory(item)]++;
  const reviewed=issues.filter(item=>marks[issueKey(item)]).length;
  const values={totalCount:issues.length,imageCount:counts.picture,audioCount:counts.audio,
    captionCount:counts.subtitle,openCount:issues.length-reviewed,reviewCount:reviewed};
  for (const [id,value] of Object.entries(values)) $(id).textContent=result?value:'—';
  $('reviewTotal').textContent=result?' / '+issues.length:'';
  $('reviewBar').max=issues.length || 1;
  $('reviewBar').value=reviewed;
  $('download').disabled=!result;
  renderAudioSummary();
  renderTimeline(issues);
  const visible=filteredIssues(issues);
  const position=visible.findIndex(item=>item.id===selected?.id);
  $('reviewPosition').textContent=(position>=0?String(position+1):'—')+' / '+(result?visible.length:'—');
  $('reviewDone').hidden=!result || !issues.length || reviewed!==issues.length;
  $('nextClip').hidden=queue.indexOf(source)+1>=queue.length;
  if (!visible.length) {
    const empty=node('div','empty');
    empty.append(node('strong','',result?'当前筛选没有问题':source?'成片已就绪':'等待检测'),
      node('p','',result?'切换筛选可查看其他结果。':source?'开始检测后，问题会显示在这里。':'选择或拖入成片。'));
    list.append(empty);
  }
  if (filter==='all' && visible.some(item=>issueTime(item)==='全片')) {
    list.append(node('h3','group-title','全片问题'));
    let timeHeading=false;
    for (const item of visible) {
      if (!timeHeading && issueTime(item)!=='全片') {
        list.append(node('h3','group-title','时间线问题'));
        timeHeading=true;
      }
      list.append(findingCard(item));
    }
  } else {
    list.append(...visible.map(findingCard));
  }
  list.scrollTop=keepScroll;
}

function toggleQueue(open) {
  $('queuePanel').classList.toggle('drawer-open',open);
  $('queueToggle').setAttribute('aria-expanded',String(open));
  $('queueShade').hidden=!open;
  if (open) $('queueClose').focus();
  else if (document.activeElement?.closest('#queuePanel')) $('queueToggle').focus();
}
$('queueToggle').onclick=()=>toggleQueue(!$('queuePanel').classList.contains('drawer-open'));
$('queueClose').onclick=$('queueShade').onclick=()=>toggleQueue(false);
matchMedia('(min-width: 1280px)').addEventListener('change',event=>{if (event.matches) toggleQueue(false);});
$('nextClip').onclick=nextQueueItem;
$('keyboardHelp').onclick=()=>{if (!$('shortcuts').open) $('shortcuts').showModal();};
for (const menu of document.querySelectorAll('.popover')) {
  menu.addEventListener('toggle',()=>{
    if (menu.open) for (const other of document.querySelectorAll('.popover')) if (menu!==other) other.open=false;
  });
}
document.addEventListener('click',event=>{
  for (const menu of document.querySelectorAll('.popover[open]')) if (!menu.contains(event.target)) menu.open=false;
});
document.addEventListener('keydown',event=>{
  if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing || event.defaultPrevented) return;
  const key=event.key;
  if (key==='Escape') {
    if ($('queuePanel').classList.contains('drawer-open')) toggleQueue(false);
    for (const menu of document.querySelectorAll('.popover[open]')) menu.open=false;
    return;
  }
  if (event.target.closest('input,select,textarea,[contenteditable]') || $('shortcuts').open) return;
  if (key==='?') { event.preventDefault(); $('keyboardHelp').click(); return; }
  if (!source) return;
  const lower=key.toLowerCase();
  if (lower==='f') {
    event.preventDefault();
    if ($('previewDialog').open) $('previewDialog').close();
    else $('expandPreview').click();
  } else if (key===' ' && !event.target.closest('button,summary,a')) {
    event.preventDefault();
    $('playPause').click();
  } else if (key==='ArrowLeft' || key==='ArrowRight') {
    event.preventDefault();
    player.pause();
    clipEnd=null;
    const step=event.shiftKey?1:1/(result?.fps || 30);
    setTime(player.currentTime+(key==='ArrowRight'?1:-1)*step);
  } else if (lower==='r') {
    event.preventDefault();
    $('replay').click();
  } else if (key==='ArrowDown' || key==='ArrowUp') {
    const visible=filteredIssues();
    if (!visible.length) return;
    event.preventDefault();
    const current=visible.findIndex(item=>item.id===selected?.id);
    const target=current===-1?(key==='ArrowDown'?0:visible.length-1):
      Math.max(0,Math.min(visible.length-1,current+(key==='ArrowDown'?1:-1)));
    go(visible[target],true);
  } else if (['0','1','2'].includes(key) && selected?.id && !event.repeat) {
    event.preventDefault();
    applyReview(selected,{'0':'','1':'确认有问题','2':'排除'}[key],key!=='0');
  } else if (key==='Enter' && !event.target.closest('button,summary,a') && !$('reviewDone').hidden && !$('nextClip').hidden) {
    event.preventDefault();
    nextQueueItem();
  }
});
const reportHeader=['成片','时间码','结束时间','类别','提示','说明','复核状态','匹配集数','同步偏差秒'];
function reportRows(item) {
  const report=item.result;
  if (!report) return [];
  const match=report.episode;
  const episode=match?.state==='identified' ? episodeLabel(match.number) : '';
  const decisions=readReviews(item);
  const rows=reportIssues(report).map(issue=>[
    item.name,issueTime(issue),issue.end===null?'':time(issue.end),issue.type,issue.title,issue.detail,
    decisions[issueKey(issue)] || '待复核',episode,issue.sync?.error ?? ''
  ]);
  if (report.audio?.present===true) {
    const measurements=audioMeasurements(report.audio);
    if (measurements.length) rows.unshift([item.name,'全片','','音频测量','音频摘要',
      measurements.map(([name,value])=>name+' '+value).join(' · '),'',episode,'']);
  }
  for (const anchor of match?.anchors || []) rows.push([item.name,time(anchor.time),time(anchor.end),'剧本台词锚点',
    anchor.role,anchor.reference+' · '+anchor.source+'「'+anchor.observed+'」','',episode,'']);
  return rows;
}
function exportCsv(csv, filename) {
  const quoted=csv.map(row=>row.map(cell=>{
    const str=String(cell);
    return '"'+(/^[=+\-@\t\r]/.test(str)?"'":"")+str.replaceAll('"','""')+'"';
  }).join(',')).join('\r\n');
  const url=URL.createObjectURL(new Blob(['\uFEFF',quoted],{type:'text/csv;charset=utf-8'}));
  const link=node('a');
  link.href=url;
  link.download=filename;
  link.click();
  setTimeout(()=>URL.revokeObjectURL(url),2000);
}
$('download').onclick=()=> {
  if (!result || !source) return;
  exportCsv([reportHeader,...reportRows(source)],source.name.replace(/\.[^.]+$/,'')+'-质检报告.csv');
};
$('exportBatch').onclick=()=> {
  const csv=[reportHeader];
  for (const item of queue) {
    if (item.state!=='done' && item.state!=='error') continue;
    const match=item.result?.episode;
    const episode=match?.state==='identified' ? episodeLabel(match.number) : '';
    csv.push([item.name,'','','审核综述',item.state==='done'?'检测完成':'检测失败',
      item.result ? reportIssues(item.result).length+' 个提示'+(match && !episode?' · 集数待确认':'') : item.error || '', '',episode,'']);
    csv.push(...reportRows(item));
  }
  exportCsv(csv,'批量成片质检报告.csv');
};
render();
renderQueue();
restoreScript();
function initializeSpace() {
  const canvas=$('orbitCanvas');
  const context=canvas.getContext('2d');
  if (!context) return;
  const scene=$('spaceScene');
  const pointer=$('gravityPointer');
  const reducedMotion=matchMedia('(prefers-reduced-motion: reduce)');
  const finePointer=matchMedia('(hover: hover) and (pointer: fine)');
  const stateKey='qc-ambient';
  let preferenceMode='system', frame=0, last=0, elapsed=0, lit=0;
  let width=0, height=0, scale=1, centerX=0, centerY=0, ringRadius=0;
  let target=null, cursor=null;
  let seed=8615;
  const random=()=>{
    seed=(Math.imul(1664525,seed)+1013904223)>>>0;
    return seed/4294967296;
  };
  const angle=2*Math.PI;
  const particles=Array.from({length:220},()=>({
    phase:random()*angle,radius:1.03+Math.pow(random(),1.7)*4.8,depth:random(),
    red:random()>.62,brightness:random(),height:(random()-.5),lens:random()>.40
  }));
  const hotStreams=[
    {radius:1.18,tilt:.91,phase:.40,speed:1.09,length:.69,width:.017},
    {radius:1.37,tilt:.92,phase:2.48,speed:.89,length:.91,width:.020},
    {radius:1.42,tilt:.93,phase:4.62,speed:.82,length:.73,width:.013},
    {radius:2.05,tilt:.075,phase:.85,speed:.98,length:.74,width:.011},
    {radius:2.85,tilt:.060,phase:1.85,speed:.76,length:.86,width:.009}
  ];
  try {
    const saved=localStorage.getItem(stateKey);
    if (saved==='on' || saved==='off') preferenceMode=saved;
  } catch {}
  $('ambientToggle').value=preferenceMode;

  function motionAllowed() {
    return preferenceMode==='on' || (preferenceMode==='system' && !reducedMotion.matches);
  }
  function queueFrame() {
    if (!frame && !document.hidden) frame=requestAnimationFrame(paint);
  }
  function refreshMotion() {
    document.body.dataset.ambient=motionAllowed()?(preferenceMode==='on'?'forced':'on'):'off';
    if (!motionAllowed()) {
      pointer.hidden=true;
      target=null;
      cursor=null;
    }
    queueFrame();
  }
  function resize() {
    const box=canvas.getBoundingClientRect();
    width=box.width;
    height=box.height;
    scale=Math.min(1.6,devicePixelRatio || 1);
    if (width>0 && height>0) {
      canvas.width=Math.round(width*scale);
      canvas.height=Math.round(height*scale);
      const css=getComputedStyle(scene);
      const read=(name,fallback)=>Number.parseFloat(css.getPropertyValue(name)) || fallback;
      const ratio=read('--plate-ratio',1.5);
      const plateWidth=Math.max(width,height*ratio);
      const plateHeight=plateWidth/ratio;
      centerX=plateWidth*read('--horizon-x',.66)-(plateWidth-width)*read('--plate-offset-x',.64);
      centerY=plateHeight*read('--horizon-y',.49)-(plateHeight-height)*.5;
      ringRadius=plateHeight*read('--horizon-radius',.18);
    }
    queueFrame();
  }
  function paint(time) {
    frame=0;
    if (document.hidden) return;
    const motion=motionAllowed();
    if (target && motion && finePointer.matches) {
      if (!cursor) cursor={...target};
      cursor.x+=(target.x-cursor.x)*.23;
      cursor.y+=(target.y-cursor.y)*.23;
      pointer.style.transform='translate3d('+cursor.x+'px,'+cursor.y+'px,0)';
    }
    if (!last || time-last>=32 || !motion) {
      const interval=last?Math.min(70,time-last):32;
      last=time;
      if (motion) elapsed+=interval;
      const phase=document.body.dataset.phase;
      const treatment=phase==='scanning'?1:phase==='done'?.27:0;
      lit+=motion?(treatment-lit)*.09:treatment-lit;
      if (width>0 && height>0) draw(motion,lit);
    }
    if (motion) queueFrame();
  }
  function draw(motion,tone) {
    context.setTransform(scale,0,0,scale,0,0);
    context.clearRect(0,0,width,height);
    if (!motion) return;
    const miniature=height<200;
    const n=miniature?85:particles.length;
    const clock=elapsed/1000;
    const radius=ringRadius;
    context.lineCap='round';
    for (let i=0;i<n;i++) {
      const p=particles[i];
      const orbit=p.lens?1.10+p.depth*.55:p.radius;
      const speed=(p.lens?.46:.63)/Math.sqrt(orbit)*(1+.32*tone);
      const head=p.phase+clock*speed + Math.sin(clock*.42+p.depth*12)*.07;
      const arc=p.lens?.15+p.brightness*.18:.08+p.brightness*.15;
      const lensY=p.lens?.91:.13+p.depth*.13;
      const drift=p.lens?.04:.12+p.depth*.16;
      const px=a=>centerX+Math.cos(a)*radius*orbit;
      const py=a=>centerY+(Math.sin(a)*lensY+p.height*drift)*radius*orbit;
      const x=px(head),y=py(head);
      if (x<0 || x>width || y<0 || y>height || x<width*.31 && !miniature) continue;
      if (!p.lens && Math.cos(head)**2*orbit*orbit<.95 && (Math.sin(head)<.14 || Math.abs(y-centerY)>radius*.18)) continue;
      const warmth=p.red?[255,124,77]:[255,229,208];
      const visibility=(p.lens?.27:.33)*(miniature?.68:1)*(.46+.54*p.brightness);
      const bright=visibility*(.67+.33*Math.sin(p.phase+clock*.9)**2);
      const glow='rgba('+Math.round(warmth[0]-82*tone)+','+Math.round(warmth[1]+23*tone)+','+Math.round(warmth[2]+30*tone)+',';
      const tail=head-arc;
      const x2=px(tail), y2=py(tail);
      if (Math.hypot(x-x2,y-y2)<.5) continue;
      const gradient=context.createLinearGradient(x2,y2,x,y);
      gradient.addColorStop(0,glow+'0)');
      gradient.addColorStop(.78,glow+bright*.65+')');
      gradient.addColorStop(1,glow+bright+')');
      context.strokeStyle=gradient;
      context.lineWidth=(miniature?.40:.72)*(1+p.brightness*.8);
      context.beginPath();
      context.moveTo(x2,y2);
      context.quadraticCurveTo(px(head-arc*.46),py(head-arc*.52),x,y);
      context.stroke();
    }
    drawHotStreams(clock,tone,miniature);
  }
  function drawHotStreams(clock,tone,miniature) {
    context.save();
    context.globalCompositeOperation='screen';
    const warm=Math.round(255-113*tone);
    const green=Math.round(181+50*tone);
    const blue=Math.round(115+126*tone);
    for (const stream of hotStreams) {
      const head=stream.phase+clock*stream.speed;
      const radius=stream.radius*ringRadius;
      let previous=null;
      for (let part=0;part<=28;part++) {
        const fraction=part/28;
        const arc=head-stream.length*(1-fraction);
        const depth=Math.sin(arc);
        const ripple=1+Math.sin(arc*5+clock*2.4)*.012;
        const x=centerX+Math.cos(arc)*radius*ripple;
        const y=centerY+depth*radius*stream.tilt*ripple;
        const insideHorizon=stream.tilt<.1 && depth<0 && Math.abs(x-centerX)<ringRadius*.90;
        if (insideHorizon || (!miniature && x<width*.37)) {
          previous=null;
          continue;
        }
        if (previous) {
          const envelope=Math.pow(fraction,1.7)*Math.pow(1-fraction,.26);
          const brightness=envelope*(.78+.22*Math.sin(arc*17+clock*4)**2);
          context.lineWidth=Math.max(.85,ringRadius*stream.width*(.62+.48*fraction));
          context.strokeStyle='rgba('+warm+','+green+','+blue+','+(.90*brightness)+')';
          context.shadowColor='rgba('+warm+','+green+','+blue+',.78)';
          context.shadowBlur=Math.min(11,ringRadius*.059);
          context.beginPath();
          context.moveTo(previous.x,previous.y);
          context.lineTo(x,y);
          context.stroke();
        }
        previous={x,y};
      }
    }
    context.restore();
  }
  $('ambientToggle').onchange=()=>{
    preferenceMode=$('ambientToggle').value;
    try {localStorage.setItem(stateKey,preferenceMode);} catch {}
    refreshMotion();
  };
  reducedMotion.addEventListener('change',refreshMotion);
  document.addEventListener('visibilitychange',queueFrame);
  window.addEventListener('pointermove',event=>{
    if (!motionAllowed() || !finePointer.matches || event.pointerType!=='mouse' ||
        event.target.closest('.monitor:has(video:not([hidden])),#previewDialog,.timeline,.tools,[role=slider]')) {
      pointer.hidden=true;
      target=null;
      cursor=null;
      return;
    }
    target={x:event.clientX+22,y:event.clientY+17};
    pointer.hidden=false;
    queueFrame();
  },{passive:true});
  document.documentElement.addEventListener('pointerleave',()=>{
    pointer.hidden=true;
    target=null;
    cursor=null;
  });
  const resizeObserver=new ResizeObserver(resize);
  resizeObserver.observe(canvas);
  const phaseObserver=new MutationObserver(queueFrame);
  phaseObserver.observe(document.body,{attributes:true,attributeFilter:['data-phase']});
  refreshMotion();
  resize();
}
initializeSpace();
