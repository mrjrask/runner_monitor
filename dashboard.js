'use strict';
(() => {
    // All mutating requests use the same localhost-only management session.
    // Retry ONLY an explicit session rejection: a broken connection could mean
    // the operation already ran, so never replay an ambiguous POST.
    const controlMeta = document.querySelector('meta[name=control-token]');
    let sessionRefresh = null;
    async function managementJSON(response) {
        if (!(response.headers.get('Content-Type') || '').toLowerCase().includes('application/json')) {
            if (response.status === 403) throw Error('Management access denied (HTTP 403). Reload the localhost dashboard on the Mac.');
            throw Error('Unexpected monitor response (HTTP '+response.status+'). Check runner status before retrying.');
        }
        try {
            const data=await response.json();
            if(!data||typeof data!=='object'||Array.isArray(data))throw Error('Invalid response');
            return data;
        } catch (_) {
            throw Error('Invalid monitor response (HTTP '+response.status+'). Check runner status before retrying.');
        }
    }
    async function renewSession() {
        if (!sessionRefresh) {
            sessionRefresh = (async () => {
                const response = await fetch('/api/control-session', {
                    cache:'no-store', headers:{'X-Runner-Session':'refresh'}
                });
                const data = await managementJSON(response);
                if (!response.ok || typeof data.token !== 'string' || !data.token)
                    throw Error(data.message || 'Cannot renew management session. Reload the localhost dashboard.');
                controlMeta.content = data.token;
            })().finally(()=>{sessionRefresh=null});
        }
        return sessionRefresh;
    }
    async function managementPost(path, body) {
        if (!controlMeta?.content)
            throw Error('Management is available only from the localhost dashboard on the Mac.');
        for (let attempt=0; attempt<2; attempt++) {
            const token=controlMeta.content;
            let response;
            try {
                response=await fetch(path,{method:'POST',cache:'no-store',
                    headers:{'Content-Type':'application/json','X-Runner-Control':token},
                    body:JSON.stringify(body)});
            } catch (_) {
                throw Error('Monitor connection interrupted. Check runner status before retrying; the request may have been applied.');
            }
            const data=await managementJSON(response);
            if (response.status===403 && data.code==='session_expired') {
                if (attempt) throw Error('Management session changed again. Reload the dashboard and try again.');
                // Another request may already have renewed our shared token.
                if (controlMeta.content===token) {
                    try {await renewSession()}
                    catch (_) {throw Error('Could not renew the management session. Reload the localhost dashboard and try again.')}
                }
                continue;
            }
            if (!response.ok) throw Error(data.message || 'Management request failed (HTTP '+response.status+')');
            return data;
        }
    }
    const ext = document.getElementById('extensions');
    const overview = document.getElementById('overview');
    const tabs = document.getElementById('extension-tabs');
    const style = document.createElement('style');
    style.textContent = '.extension{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:12px}.extension h2{margin-bottom:8px}.controls{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;align-items:center}.controls button:disabled{opacity:.45;cursor:not-allowed}.plot{margin-top:8px}.plot svg{width:100%;height:92px;display:block;background:var(--bg);border-radius:6px}.plot small{display:block;margin:4px 0}.range{display:flex;gap:6px;align-items:center;flex-wrap:wrap}.selected{border-color:var(--blue)}.data-table{width:100%;border-collapse:collapse;table-layout:auto}.data-table td,.data-table th{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.data-table th{font-size:11px;color:var(--muted);position:sticky;top:0;background:var(--panel)}.table-wrap{overflow:auto}.extension .table-wrap{max-height:320px}.alerts{max-height:220px;overflow:auto}.queue-list{max-height:280px;overflow:auto}.notice{margin:6px 0;color:var(--yellow)}.history-controls{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px}.extension p{margin:6px 0}.plot-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:12px}.plot-grid .plot{min-width:0}';
    style.textContent += '.guard-header{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:9px 12px;margin:0 0 10px;border:1px solid var(--line);border-radius:8px;background:var(--panel)}.guard-header[data-paused=true]{border-color:var(--yellow)}.guard-header[data-paused=true] .guard-state{color:var(--yellow)}.guard-header[data-paused=false] .guard-state{color:var(--green)}.guard-header .guard-detail{flex:1 1 200px;min-width:0;overflow-wrap:anywhere}.guard-header .guard-feedback{flex-basis:100%;margin:0}.guard-header button{white-space:nowrap}';
    style.textContent += '@media(max-width:600px){.extension{padding:10px}.controls button,.range button{min-height:44px}.extension .controls{gap:8px}.extension .queue-list,.extension .alerts{max-height:none}.data-table{min-width:480px}.extension .table-wrap{max-height:360px}.plot-grid{grid-template-columns:minmax(0,1fr)}.guard-header{padding:10px}.guard-header button{min-height:44px}.guard-header .guard-detail{flex-basis:100%}}';
    style.textContent += '.mobile-job-history{display:none}@media(max-width:600px){#view-jobs .job-history-table{display:none}#view-jobs .table-wrap{max-height:none;overflow:visible}.mobile-job-history{display:grid;gap:6px;min-width:0}.job-history-card{border:1px solid var(--line);background:var(--bg);border-radius:8px;padding:10px;min-width:0;overflow-wrap:anywhere}.job-history-heading{display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap}.job-history-heading strong{font-size:14px;min-width:0;overflow-wrap:anywhere}.job-history-heading .status{font-size:12px;white-space:normal}.job-history-name{font-size:13px;margin-top:4px;overflow-wrap:anywhere}.job-history-meta{display:flex;justify-content:space-between;gap:6px;flex-wrap:wrap;margin-top:6px;font-variant-numeric:tabular-nums}.job-history-meta small{font-size:12px}.job-history-runner{display:block;margin-top:5px;overflow-wrap:anywhere}.job-history-more{min-height:44px;width:100%}}';
    style.textContent += '.ci-config{display:grid;gap:6px}.ci-config-row{display:flex;justify-content:space-between;align-items:baseline;gap:8px;min-width:0}.ci-config-row strong{text-align:right;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}.ci-advanced{border-top:1px solid var(--line);margin-top:9px;padding-top:6px}.ci-advanced summary{cursor:pointer;color:var(--blue);padding:4px 0}.ci-advanced[hidden]{display:none}.ci-advanced .controls{margin-top:6px}@media(max-width:600px){.ci-advanced summary{min-height:44px;display:list-item;padding:13px 0}}';
    style.textContent += '.plot-canvas{position:relative;min-width:0}.plot-canvas svg[tabindex]{cursor:crosshair;touch-action:pan-y}.plot-canvas svg:focus-visible{outline:2px solid var(--blue);outline-offset:2px}.plot-readout{position:absolute;z-index:3;top:4px;max-width:100%;width:max-content;padding:8px 10px;background:var(--panel);border:1px solid var(--line);border-radius:7px;box-shadow:0 2px 8px #0008;pointer-events:none;font-size:12px;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}.plot-readout[hidden]{display:none}.plot-readout strong,.plot-readout span{display:block}.plot-readout .muted{font-size:11px}.plot-readout .plot-selected{color:var(--blue);font-weight:650}.plot-marker{pointer-events:none}';
    style.textContent += '.runner-table td{padding-top:5px;padding-bottom:5px}.runner-table .controls{flex-wrap:nowrap;gap:4px}.runner-table .controls button{padding:4px 6px;font-size:11px}.runner-table .automation-note{white-space:nowrap;max-width:245px;overflow:hidden;text-overflow:ellipsis;line-height:1.15}.runner-table .secondary{line-height:1.15}';
    document.head.append(style);
    const el = (tag, text, cls) => {
        const x = document.createElement(tag);
        if (text !== undefined) x.textContent = text;
        if (cls) x.className = cls;
        return x;
    };
    const append = (p, tag, text, cls) => {
        const x = el(tag, text, cls);
        p.append(x);
        return x;
    };
    const section = (title, parent=ext) => {
        const p = append(parent, 'section', undefined, 'extension');
        append(p, 'h2', title);
        return p;
    };
    const hardware = section('Host resources', overview);
    const hardwareList = append(hardware, 'div', undefined, 'host-metrics');
    const policy = section('CI Build Configuration', overview);
    policy.id = 'ci-build-configuration';
    const policySummary = append(policy, 'div', undefined, 'ci-config');
    const policyValues = {};
    for (const label of ['Scheduling', 'Build workers', 'Concurrent guarded builds', 'Process priority']) {
        const row = append(policySummary, 'div', undefined, 'ci-config-row');
        append(row, 'span', label, 'muted');
        policyValues[label] = append(row, 'strong', '—');
    }
    append(policy, 'p', 'Guarded builds only; not a hard CPU limit.', 'subtle');
    const advanced = append(policy, 'details', undefined, 'ci-advanced');
    advanced.hidden = true;
    append(advanced, 'summary', 'Advanced settings');
    const policyText = append(advanced, 'p', '', 'subtle');
    const policyRow = append(advanced, 'div', undefined, 'controls');
    const workerLabel = append(policyRow, 'label', 'Parallel test/build workers ');
    const workerInput = append(workerLabel, 'input');
    workerInput.type = 'number'; workerInput.min = '1'; workerInput.step = '1';
    workerInput.style.cssText = 'width:4.5em;margin:0 4px;padding:5px';
    workerInput.setAttribute('aria-label','Parallel test/build workers');
    const workerSave = append(policyRow, 'button', 'Save workers');
    const policyNotice = append(advanced, 'p', '', 'muted');
    policyNotice.setAttribute('role','status');
    let policyDirty = false, policySaving = false;
    workerInput.oninput = () => {policyDirty = true;};
    workerSave.onclick = async () => {
        if (policySaving) return;
        const workers = Number(workerInput.value);
        if (!Number.isInteger(workers) || workers < 1 || workers > Number(workerInput.max)) {
            policyNotice.textContent = 'Enter a valid worker count.';
            return;
        }
        policySaving = true;
        workerSave.disabled = true;
        workerInput.disabled = true;
        try {
            const data = await managementPost('/api/ci-policy', {workers});
            workerInput.value = data.workers;
            if(latest.ci_policy) latest.ci_policy.workers=data.workers;
            policyDirty = false;
            policyNotice.textContent = data.message;
        } catch (e) {
            policyNotice.textContent = e.message;
        } finally {
            policySaving = false;
            workerInput.disabled = !latest.ci_policy?.manageable;
            workerSave.disabled = !latest.ci_policy?.manageable;
            renderPolicy(latest);
        }
    };
    function renderPolicy(data) {
        const p = data.ci_policy;
        if (!p) return;
        const auto = p.workers === p.max_workers;
        policyValues['Scheduling'].textContent = auto ? 'Automatic N−1' : 'Manual override';
        policyValues['Build workers'].textContent = p.workers + ' of ' + (data.cores ?? p.max_workers) + (auto ? '' : ' · max ' + p.max_workers);
        policyValues['Concurrent guarded builds'].textContent = '1';
        policyValues['Process priority'].textContent = 'Reduced (+5 nice)';
        advanced.hidden = !p.manageable;
        if (!p.manageable) advanced.open = false;
        workerInput.max = p.max_workers;
        if (!policyDirty && !policySaving) workerInput.value = p.workers;
        workerInput.disabled = !p.manageable || policySaving;
        workerSave.disabled = !p.manageable || policySaving;
        policyText.textContent = 'Save ' + p.max_workers + ' to restore automatic N−1; choose fewer workers if needed. Changes apply to future guarded builds.';
    }
    function renderHardware(data) {
        const h = data.host_metrics || {};
        hardwareList.replaceChildren();
        const value = (v, units) => v == null ? 'Unavailable' : v + units;
        const items = [
            ['System CPU', value(h.cpu_percent, '%')],
            ['Memory (estimate)', h.memory_used_gib == null || h.memory_total_gib == null ? '—' : h.memory_used_gib + ' / ' + h.memory_total_gib + ' GiB'],
            ['Memory free indicator', value(h.memory_free_percent, '%')],
            ['CPU temperature', value(h.temperature_c, ' °C')],
            ['Thermal state', h.thermal_state || 'Unavailable'],
            ...(h.thermal_speed_limit_percent == null ? [] : [['Thermal speed limit', value(h.thermal_speed_limit_percent, '%')]]),
            ['Uptime', h.uptime_seconds == null ? '—' : Math.floor(h.uptime_seconds/86400) + 'd ' + Math.floor(h.uptime_seconds%86400/3600) + 'h']
        ];
        for (const [label, val] of items) {
            const metric = append(hardwareList, 'div', undefined, 'host-metric');
            append(metric, 'small', label); append(metric, 'strong', val, label === 'Thermal state' && val === 'Critical' ? 'Failed' : label === 'Thermal state' && ['Fair','Serious'].includes(val) ? 'Unknown' : '');
            if (label === 'CPU temperature') metric.title = h.temperature_source || (h.temperature_c == null ? 'Install macmon on Apple Silicon for optional CPU temperature readings.' : 'Reported CPU sensor temperature.');
            if (label === 'Thermal state') metric.title = 'macOS-reported thermal pressure, not a CPU utilization or frequency percentage.';
            if (label === 'Thermal speed limit') metric.title = 'Reported by pmset when the host exposes a CPU speed limit.';
            if (label.startsWith('Memory')) metric.title = 'Memory estimates are not macOS Activity Monitor totals.';
        }
        for (const disk of h.disks || []) {
            const metric = append(hardwareList, 'div', undefined, 'host-metric disk');
            append(metric, 'small', 'Disk free · ' + disk.path);
            append(metric, 'strong', disk.free_gib + ' / ' + disk.total_gib + ' GiB', disk.free_gib < (data.storage_policy?.min_free_gib ?? 10) ? 'Failed' : disk.free_gib < (data.storage_policy?.low_free_gib ?? 25) ? 'Unknown' : '');
        }
        if (!(h.disks || []).length) {
            const metric=append(hardwareList,'div',undefined,'host-metric disk');
            append(metric,'small','Disk free'); append(metric,'strong','Unavailable');
        }
        renderPolicy(data);
    }
    const storage = section('Runner storage management');
    const storageSummary = append(storage,'p','Collecting storage inventory…','muted');
    const storageControls = append(storage,'div',undefined,'controls');
    const cleanupButton = append(storageControls,'button','Clean all idle runner caches');
    const storageNotice = append(storage,'p','','notice');
    storageNotice.setAttribute('role','status');
    const storageForm = append(storage,'div',undefined,'controls');
    const storageInputs = {};
    for(const [key,label,min,max] of [
        ['low_free_gib','Low-space warning (GiB)',10,10000],
        ['min_free_gib','Minimum build space (GiB)',10,10000],
        ['idle_minutes','Idle before auto-clean (min)',5,1440],
        ['log_retention_days','Diagnostic retention (days)',1,365]]) {
        const group = append(storageForm,'label',label+' ');
        const input = append(group,'input');
        input.type='number';input.min=min;input.max=max;input.step=1;input.style.width='6em';
        storageInputs[key]=input;
    }
    const autoLabel=append(storageForm,'label');
    const auto=append(autoLabel,'input');auto.type='checkbox';
    append(autoLabel,'span',' Automatic idle cleanup');
    storageInputs.auto_cleanup=auto;
    const storageSave=append(storageForm,'button','Save storage settings');
    const storageTable=append(storage,'div',undefined,'table-wrap');
    const storageChart=append(storage,'div');
    const cleanupHistory=append(storage,'div',undefined,'table-wrap');
    let storageDirty=false,storageBusy=false,storageLast=0,storageFetching=false;
    for(const input of Object.values(storageInputs)) input.oninput=()=>{storageDirty=true};
    const gib=n=>n==null?'—':(n/1073741824).toFixed(2)+' GiB';
    async function storagePost(body) {
        if(storageBusy)return;
        storageBusy=true;cleanupButton.disabled=true;storageSave.disabled=true;
        try {
            const data=await managementPost('/api/storage',body);
            storageNotice.textContent=data.message;
            if(body.action==='settings')storageDirty=false;
        } catch(e){storageNotice.textContent=e.message}
        finally{storageBusy=false;storageLast=0;refreshStorage(true)}
    }
    cleanupButton.onclick=()=>{
        if(confirm('Clean verified disabled/stopped runner build caches and expired diagnostic logs? Online runners clean their caches in CI. No simulator data will be deleted.'))
            storagePost({action:'cleanup'});
    };
    storageSave.onclick=()=>{
        const settings={};
        for(const [key,input] of Object.entries(storageInputs)) {
            if(input.type==='checkbox')settings[key]=input.checked;
            else {
                const n=Number(input.value);
                if(!Number.isInteger(n)||n<Number(input.min)||n>Number(input.max)){
                    storageNotice.textContent='Enter valid storage settings.';return;
                }
                settings[key]=n;
            }
        }
        storagePost({action:'settings',settings});
    };
    async function refreshStorage(force=false) {
        if(storageFetching||(!force&&Date.now()-storageLast<15000))return;
        storageFetching=true;
        try {
            const response=await fetch('/api/storage',{cache:'no-store'});
            if(!response.ok)throw Error('Storage inventory unavailable');
            const data=await response.json();
            storageLast=Date.now();
            const p=data.policy||{};
            const manageable=!!latest.ci_policy?.manageable;
            if(!storageDirty&&!storageBusy)for(const [key,input] of Object.entries(storageInputs)){
                if(input.type==='checkbox')input.checked=!!p[key];
                else if(p[key]!=null)input.value=p[key];
            }
            for(const input of Object.values(storageInputs))input.disabled=!manageable||storageBusy;
            cleanupButton.disabled=!manageable||storageBusy;
            storageSave.disabled=!manageable||storageBusy;
            storageSummary.textContent='Internal free: '+gib(data.free_bytes)+' · Estimated recovered by CI and idle cleanup: '+gib(data.recovered_bytes)+' · Updated: '+fmtTime(data.updated)+' · '+(data.message||'');
            storageSummary.className=data.low_storage?'warning':'muted';
            storageTable.replaceChildren();
            const table=append(storageTable,'table',undefined,'data-table');
            const head=append(append(table,'thead'),'tr');
            for(const title of ['Repository','Installation total','Checkout','Candidate caches','Diagnostic logs','Cleanup eligibility'])append(head,'th',title);
            const body=append(table,'tbody');
            for(const row of data.runners||[]){
                const tr=append(body,'tr');
                for(const v of [row.project,gib(row.total_bytes),gib(row.workspace_bytes),gib(row.cache_bytes),gib(row.log_bytes),row.eligible?'Verified workspace':'Unverified / not yet built'])append(tr,'td',v);
            }
            append(storageTable,'p','Allocated size estimates; direct idle cleanup requires stopped/disabled services. Online CI cleans its own caches. Cache sizes may include protected files.','muted');
            storageChart.replaceChildren();
            const points=(data.history||[]).map(p=>({stamp:p.stamp,free:p.free_bytes/1073741824,cache:p.cache_bytes==null?null:p.cache_bytes/1073741824}));
            if(points.length){
                append(storageChart,'h3','Internal free space and candidate caches');
                const plots=append(storageChart,'div',undefined,'plot-grid');
                chart(plots,points,'free','#70aafa','Free GiB',Math.max(10,Math.ceil(Math.max(...points.map(p=>p.free))/10)*10),168);
                chart(plots,points,'cache','#49d59a','Cache GiB',Math.max(1,Math.ceil(Math.max(...points.map(p=>p.cache||0)))),168);
            }
            cleanupHistory.replaceChildren();
            append(cleanupHistory,'h3','Recent cleanup results');
            for(const event of data.events||[])append(cleanupHistory,'p',fmtTime(event.stamp)+' · '+event.project+' · '+(event.source||'Maintenance')+' · '+gib(event.recovered_bytes)+' recovered (estimate) · '+event.result);
            if(!(data.events||[]).length)append(cleanupHistory,'p','No cleanup events recorded yet.','muted');
        }catch(e){storageNotice.textContent=e.message}
        finally{storageFetching=false}
    }
    const hosts = section('Remote hosts');
    const hostList = append(hosts, 'div');
    // Always visible, independent of the selected lower dashboard tab.
    const guardHeader = el('section', undefined, 'guard-header');
    guardHeader.id = 'guard-header';
    guardHeader.setAttribute('aria-label','Guarded builds');
    document.querySelector('main > header').after(guardHeader);
    const guardState = append(guardHeader,'strong','Guarded builds: checking…','guard-state');
    guardState.setAttribute('role','status');
    const guardDetail = append(guardHeader,'span','Waiting for monitor status.','guard-detail subtle');
    const guardToggle = append(guardHeader,'button','Pause guarded builds');
    guardToggle.id = 'guard-toggle'; guardToggle.type = 'button'; guardToggle.disabled = true;
    const guardFeedback = append(guardHeader,'p','','guard-feedback notice');
    guardFeedback.setAttribute('role','status');
    const queue = section('Repository queue');
    const queueControls = append(queue,'div',undefined,'controls');
    const clearAll = append(queueControls,'button','Clear All Queues');
    const pauseQueue = append(queueControls,'button','Pause Guarded Builds');
    const queueNotice = append(queue,'p','','notice');
    queueNotice.setAttribute('role','status');
    append(queue,'p','Cancelling a workflow affects all of its jobs. Queue pause lets the current guarded build finish and holds future guarded builds; GitHub may still assign jobs.','subtle');
    const queueList = append(queue, 'div', undefined, 'queue-list');
    let queueBusy=false;
    async function queueAction(action,project,runId,label) {
        if(queueBusy||!latest.queue_policy?.manageable)return;
        const prompt=action==='clear_all'?'Cancel queued, pending and requested workflow runs in all locally registered repositories? Running workflows will be skipped when rechecked.':
            action==='clear_project'?'Clear pending workflow runs for '+project+'? Running workflows will be skipped when rechecked.':
            action==='cancel_active'?'Cancel the entire ACTIVE workflow '+label+' in '+project+'? All its jobs may stop.':
            action==='cancel_queued'?'Cancel queued workflow '+label+' in '+project+'?':
            action==='pause'?'Pause future guarded builds on this Mac? Running builds continue. GitHub job timeout clocks continue to run.':null;
        if(prompt&&!confirm(prompt))return;
        queueBusy=true;guardFeedback.textContent='';renderQueue(latest);
        try{
            const result=await managementPost('/api/queue',{action,project,run_id:runId,confirmed:true});
            queueNotice.textContent=result.message;
            if(action==='pause'||action==='resume') {
                 latest.queue_policy.paused=typeof result.paused==='boolean'?result.paused:action==='pause';
                 guardFeedback.textContent=result.message;
             }
        }catch(e){queueNotice.textContent='Queue operation failed: '+e.message;if(action==='pause'||action==='resume')guardFeedback.textContent=queueNotice.textContent}
        finally{queueBusy=false;renderQueue(latest)}
    }
    clearAll.onclick=()=>queueAction('clear_all');
    pauseQueue.onclick=()=>queueAction(latest.queue_policy?.paused?'resume':'pause');
    guardToggle.onclick=()=>queueAction(latest.queue_policy?.paused?'resume':'pause');
    const historical = section('Historical workload');
    const range = append(historical, 'div', undefined, 'range');
    const ranges = [[24,'24 hours'],[168,'7 days'],[720,'30 days'],[2160,'90 days'],[4320,'180 days'],[8760,'1 year'],[17520,'2 years']];
    const rangeButtons = new Map();
    for(const [value,label] of ranges) {
        const button=append(range,'button',label,value===24?'selected':undefined);
        button.setAttribute('aria-pressed',String(value===24));
        button.onclick=()=>setRange(value);
        rangeButtons.set(value,button);
    }
    const chartLabel = append(historical, 'label', 'Runner ');
    chartLabel.className='history-controls';
    const chartRunner = append(chartLabel, 'select');
    chartRunner.setAttribute('aria-label','Chart runner');
    const plotList = append(historical, 'div');
    chartRunner.onchange = () => {activeProbe?.hide();renderHistory()};
    const stats = section('Repository job statistics');
    const statsSummary = append(stats, 'div', undefined, 'host-metrics');
    const statsList = append(stats, 'div', undefined, 'table-wrap');
    const history = section('Completed job history');
    const historyList = append(history, 'div', undefined, 'table-wrap');
    const alerts = section('Availability alerts');
    const alertList = append(alerts, 'div', undefined, 'alerts');
    const notice = el('div', '', 'notice');
    notice.setAttribute('role','status');
    tabs.before(notice);
    let mobileJobLimit = 20;
    let hours = 24, lastHistory = 0, fetching = false, latest = {runners: []}, report = null, pending = false;
    const fmtTime = t => t ? new Date(t * 1000).toLocaleString() : '—';
    const dur = s => s == null || !Number.isFinite(s) ? '—' : Math.floor(s / 60) + 'm ' + Math.round(s % 60) + 's';
    const automation = section('Automatic runner management');
    const autoSummary = append(automation,'p','Waiting for runner policy…','muted');
    const autoForm = append(automation,'div',undefined,'controls');
    const autoInputs = {};
    for(const [key,label,kind,min,max] of [
        ['enabled','Enable automatic management','checkbox'],
        ['poll_seconds','Minimum poll interval (seconds)','number',30,300],
        ['idle_minutes','Idle cooldown (minutes)','number',1,60],
        ['max_running','Maximum running services','number',1,100],
        ['headroom_gib','Preferred memory headroom (GiB)','number',0,128],
        ['memory_pressure','Respect memory pressure','checkbox']
    ]){
        const l=append(autoForm,'label',label+' ');
        const input=append(l,'input');input.type=kind;input.setAttribute('aria-label',label);
        if(kind==='number'){input.min=min;input.max=max;input.step=1;input.style.width='5em'}
        input.oninput=()=>{autoDirty=true};autoInputs[key]=input;
    }
    const autoSave=append(autoForm,'button','Save automatic settings');
    const autoNotice=append(automation,'p','','notice');autoNotice.setAttribute('role','status');
    append(automation,'p','GitHub polling is API-rate-budgeted, so the actual interval may be longer than the minimum. Manual Start holds on-demand runners for one hour; Sleep enters On Demand and bypasses the idle cooldown when safe; Stop disables automatic wake-up. Start All bypasses the automatic cap. Existing CI build limits remain unchanged.','subtle');
    append(automation,'p','Persistent GitHub runners have a small job-assignment race during shutdown. Automatic management requires confirmed service, queue and registration state. Long-offline runners get a registration heartbeat when resources permit.','subtle');
    const modes=[['manual','Manual'],['on_demand','On Demand'],['always_on','Always On'],['disabled','Disabled']];
    const bulkLine=append(automation,'div',undefined,'controls');
    const allMode=append(bulkLine,'select');allMode.setAttribute('aria-label','All runner modes');
    for(const [value,label] of modes){const o=append(allMode,'option',label);o.value=value}
    allMode.value='on_demand';
    const allApply=append(bulkLine,'button','Apply mode to all eligible runners');
    const autoRows=append(automation,'div');
    const autoEvents=append(automation,'div');
    let autoDirty=false,autoBusy=false;
    async function saveAuto(body){
        if(autoBusy||!latest.automation?.manageable)return;
        autoBusy=true;renderAuto(latest);
        try{
            const data=await managementPost('/api/automation',body);
            autoNotice.textContent=data.message||'Saved';
            autoDirty=false;
            await window.refreshRunnerStatus?.();
        }catch(e){autoNotice.textContent=e.message}
        finally{autoBusy=false;renderAuto(latest)}
    }
    autoSave.onclick=()=>{
        const settings={};
        for(const [key,input] of Object.entries(autoInputs)){
            if(!input.checkValidity()){autoNotice.textContent='Check '+input.getAttribute('aria-label');return}
            settings[key]=input.type==='checkbox'?input.checked:Number(input.value);
        }
        if(settings.enabled&&!latest.automation?.policy?.enabled&&!confirm('Enable automatic start and stop of persistent runners? Active or unverified runners are protected, but GitHub can assign a job concurrently with shutdown.'))return;
        saveAuto({action:'settings',settings});
    };
    allApply.onclick=()=>{if(confirm('Apply '+allMode.options[allMode.selectedIndex].text+' to all eligible local runners?'))saveAuto({action:'mode',id:'all',mode:allMode.value})};
    function renderAuto(data){
        const a=data.automation||{},p=a.policy||{},rows=a.runners||{},can=!!a.manageable;
        const managed=(data.runners||[]).filter(r=>rows[r.id]);
        const sleeping=managed.filter(r=>rows[r.id].sleeping);
        const idle=managed.filter(r=>r.status==='Listening');
        const building=managed.filter(r=>r.status==='Active');
        const estimate=sleeping.reduce((sum,r)=>sum+(rows[r.id].last_idle_rss||0),0);
        const rss=(set)=>set.some(r=>r.ram==null)?'—':Math.round(set.reduce((n,r)=>n+r.ram,0))+' MiB';
        autoSummary.textContent=(p.enabled&&!a.error?'Enabled':'Paused / disabled')+' · '+sleeping.length+' sleeping · '+idle.length+' listening ('+rss(idle)+') · '+building.length+' active ('+rss(building)+') · '+Math.round(estimate)+' MiB last-observed sleeping runner RSS (shared pages may overlap)'+(a.error?' · '+a.error:'');
        for(const [key,input] of Object.entries(autoInputs)){
            input.disabled=!can||autoBusy;
            if(!autoDirty&&!autoBusy&&p[key]!==undefined){
                if(input.type==='checkbox')input.checked=p[key];else input.value=p[key];
            }
        }
        autoSave.disabled=allMode.disabled=allApply.disabled=!can||autoBusy;
        // Preserve select focus through periodic updates; no implicit saves.
        const focused=document.activeElement?.dataset?.autoId;
        autoRows.replaceChildren();
        for(const r of managed){
            const m=rows[r.id],line=append(autoRows,'div',undefined,'line');line.style.cssText='padding:8px 0;border-bottom:1px solid var(--line);flex-wrap:wrap';
            const info=append(line,'div');append(info,'strong',r.project||r.name);
            const reason=(m.sleep_requested?'Sleep requested · ':'')+(m.reason||r.status);
            append(info,'div',reason+(m.idle_since?' · idle since '+fmtTime(m.idle_since):'')+(m.hold_until>Date.now()/1000?' · manual hold until '+fmtTime(m.hold_until):''),'subtle');
            const select=append(line,'select');select.dataset.autoId=r.id;select.setAttribute('aria-label','Runner mode for '+(r.project||r.name));
            for(const [value,label] of modes){const o=append(select,'option',label);o.value=value}
            select.value=m.mode;select.disabled=!can||autoBusy;
            select.onchange=()=>saveAuto({action:'mode',id:r.id,mode:select.value});
            if(focused===r.id&&!select.disabled)select.focus({preventScroll:true});
        }
        autoEvents.replaceChildren();append(autoEvents,'h3','Automatic action history');
        for(const event of a.events||[]){
            const line=append(autoEvents,'div',undefined,'line');line.style.flexWrap='wrap';
            append(line,'span',fmtTime(event.stamp)+' · '+event.project+' · '+event.action+' · '+event.reason);
            append(line,'small',event.result);
        }
        if(!(a.events||[]).length)append(autoEvents,'p','No automatic actions recorded.','muted');
    }
    const views = [['jobs','Completed jobs',history],['stats','Statistics',stats],['charts','Workload charts',historical],['queue','Queue',queue],['alerts','Alerts',alerts],['hosts','Remote hosts',hosts],['storage','Storage',storage],['automation','Automation',automation]];
    let selectedView = 'jobs';
    const viewButtons = new Map();
    function selectView(key) {
        selectedView = key;
        for(const [id,,panel] of views) {
            panel.hidden = id !== key;
            viewButtons.get(id).setAttribute('aria-pressed',String(id===key));
        }
        if(key==='storage')refreshStorage(true);
        if(['jobs','stats','charts','alerts'].includes(key)) {
            const panel=views.find(v=>v[0]===key)[2];
            panel.insertBefore(range,panel.children[1]||null);
            renderHistory();
            refreshHistory();
        }
    }
    for(const [key,label,panel] of views) {
        const button = append(tabs,'button',label);
        panel.id = 'view-' + key;
        button.setAttribute('aria-controls',panel.id);
        button.setAttribute('aria-pressed',String(key===selectedView));
        panel.hidden = key!==selectedView;
        button.onclick = () => selectView(key);
        viewButtons.set(key,button);
    }
    history.insertBefore(range,history.children[1]||null);

    let activeProbe = null;
    document.addEventListener('pointerdown', event=>{
        if(activeProbe && !activeProbe.canvas.contains(event.target)) activeProbe.hide();
    });
    function chart(parent, points, metric, color, label, max, chartHours=hours, detail=null) {
        const wrap = append(parent, 'div', undefined, 'plot');
        append(wrap, 'small', label + ' · scale 0–' + max);
        const ns = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(ns, 'svg');
        svg.setAttribute('viewBox', '0 0 600 110');
        svg.setAttribute('preserveAspectRatio', 'none');
        svg.setAttribute('role', 'img');
        svg.setAttribute('aria-label', label + ' over ' + chartHours + ' hours');
        const canvas = append(wrap, 'div', undefined, 'plot-canvas');
        canvas.append(svg);
        const end = Date.now() / 1000;
        const start = end - chartHours * 3600;
        const gap = (chartHours === hours ? report?.step : null) || (chartHours === 24 ? 300 : 1800);
        let segment = [], last = null;
        const plotted = [];
        const xFor = stamp => Math.max(0, Math.min(600, (stamp - start) / (end - start) * 600));
        const yFor = value => 105 - Math.max(0, Math.min(100, value / max * 100));
        const flush = () => {
            if (!segment.length) return;
            const line = document.createElementNS(ns, 'polyline');
            line.setAttribute('points', segment.join(' '));
            line.setAttribute('fill', 'none');
            line.setAttribute('stroke', color);
            line.setAttribute('stroke-width', '2');
            line.setAttribute('vector-effect', 'non-scaling-stroke');
            svg.append(line);
            if (segment.length === 1) {
                const dot = document.createElementNS(ns, 'circle');
                const [x, y] = segment[0].split(',');
                dot.setAttribute('cx', x); dot.setAttribute('cy', y);
                dot.setAttribute('r', '3'); dot.setAttribute('fill', color); svg.append(dot);
            }
            segment = [];
        };
        for (const p of points) {
            if (p.stamp < start - gap || p.stamp > end || !Number.isFinite(p[metric])) continue;
            if (last !== null && p.stamp - last > gap * 1.5) flush();
            const x = xFor(p.stamp);
            const y = yFor(p[metric]);
            plotted.push(p);
            segment.push(x.toFixed(1) + ',' + y.toFixed(1));
            last = p.stamp;
        }
        flush();
        if(detail && plotted.length) {
            const tooltip = append(canvas,'div',undefined,'plot-readout');
            tooltip.hidden=true;
            tooltip.id='workload-readout-'+metric;
            tooltip.setAttribute('role','status');
            tooltip.setAttribute('aria-live','polite');
            svg.setAttribute('tabindex','0');
            svg.setAttribute('aria-describedby',tooltip.id);
            const marker = document.createElementNS(ns,'g');
            marker.setAttribute('class','plot-marker');
            marker.setAttribute('visibility','hidden');
            const crosshair=document.createElementNS(ns,'line');
            crosshair.setAttribute('y1','0');crosshair.setAttribute('y2','110');
            crosshair.setAttribute('stroke','var(--muted)');
            crosshair.setAttribute('stroke-dasharray','3 3');
            crosshair.setAttribute('vector-effect','non-scaling-stroke');
            const dot=document.createElementNS(ns,'circle');
            dot.setAttribute('r','4');dot.setAttribute('fill',color);
            dot.setAttribute('stroke','var(--bg)');dot.setAttribute('stroke-width','1');
            dot.setAttribute('vector-effect','non-scaling-stroke');
            marker.append(crosshair,dot);svg.append(marker);
            let index=-1, displayed=null;
            const number=v=>Number.isFinite(v)?v.toLocaleString(undefined,{maximumFractionDigits:1}):'Unavailable';
            const hide=()=>{
                tooltip.hidden=true;marker.setAttribute('visibility','hidden');displayed=null;
                if(activeProbe?.canvas===canvas) activeProbe=null;
            };
            const show=(p,target)=>{
                if(activeProbe?.canvas!==canvas){activeProbe?.hide();activeProbe={canvas,hide};}
                const x=xFor(p?.stamp ?? target);
                crosshair.setAttribute('x1',x);crosshair.setAttribute('x2',x);
                marker.setAttribute('visibility','visible');
                dot.setAttribute('visibility',p?'visible':'hidden');
                if(p){dot.setAttribute('cx',x);dot.setAttribute('cy',yFor(p[metric]));index=plotted.indexOf(p);}
                const key=p?p.stamp:'gap:'+Math.floor(target/gap);
                if(displayed!==key){
                    displayed=key;tooltip.replaceChildren();
                    if(p){
                        append(tooltip,'strong',fmtTime(p.stamp)+' – '+fmtTime(Math.min(end,p.stamp+gap)));
                        const values=[['cpu',detail.aggregate?'Total CPU':'CPU',number(p.cpu)+'% of one core'],
                                      ['ram',detail.aggregate?'Total memory':'Memory',number(p.ram)+' MB RSS'],
                                      ['active',detail.aggregate?'Avg. active runners':'Active samples',number(p.active)+(detail.aggregate?'':'%')]];
                        for(const [key,label,value] of values) append(tooltip,'span',label+': '+value,key===metric?'plot-selected':undefined);
                        if(Number.isFinite(p.count)) append(tooltip,'span',number(p.count)+(detail.aggregate?' observed time slots':' recorded samples'),'muted');
                    }else{
                        append(tooltip,'strong',fmtTime(target));
                        append(tooltip,'span','No recorded samples at this time','muted');
                    }
                }
                tooltip.hidden=false;
                const width=canvas.clientWidth, at=x/600*width, tw=tooltip.offsetWidth;
                const left=at+tw+10<=width?at+10:at-tw-10;
                tooltip.style.left=Math.max(0,Math.min(width-tw,left))+'px';
            };
            const inspect=event=>{
                const rect=svg.getBoundingClientRect();
                if(!rect.width)return;
                const target=start+Math.max(0,Math.min(1,(event.clientX-rect.left)/rect.width))*(end-start);
                // A bin represents its own time interval, not neighbouring gaps.
                const p=plotted.find(p=>target>=p.stamp && target<p.stamp+gap);
                show(p,target);
            };
            svg.addEventListener('pointermove',event=>{if(event.pointerType!=='touch')inspect(event)});
            svg.addEventListener('pointerdown',inspect);
            svg.addEventListener('pointerleave',event=>{if(event.pointerType!=='touch')hide()});
            svg.addEventListener('pointercancel',hide);
            svg.addEventListener('focus',()=>{if(tooltip.hidden)show(plotted.at(-1),plotted.at(-1).stamp)});
            svg.addEventListener('blur',hide);
            svg.addEventListener('keydown',event=>{
                if(event.key==='Escape'){hide();return;}
                if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
                event.preventDefault();
                if(event.key==='Home')index=0;
                else if(event.key==='End')index=plotted.length-1;
                else index=Math.max(0,Math.min(plotted.length-1,index+(event.key==='ArrowLeft'?-1:1)));
                show(plotted[index],plotted[index].stamp);
            });
        }
        const labels = append(wrap, 'div', undefined, 'line');
        append(labels, 'small', fmtTime(start));
        append(labels, 'small', 'Now');
    }

    function renderHistory() {
        if (!report) return;
        // Keep long-term data available even for disconnected/removed runners.
        const runners = latest.runners || [], previous = chartRunner.value;
        const catalog = new Map((report.runners || []).map(r=>[r.id,r]));
        for(const r of runners) catalog.set(r.id,r);
        for(const id of Object.keys(report.series || {})) if(!catalog.has(id)) catalog.set(id,{id,name:id});
        const ordered = [...catalog.values()].sort((a,b)=>(a.project||a.name||a.id).localeCompare(b.project||b.name||b.id));
        const ids = ['__all__',...ordered.map(r=>r.id)];
        if (JSON.stringify([...chartRunner.options].map(o=>o.value)) !== JSON.stringify(ids)) {
            chartRunner.replaceChildren();
            append(chartRunner,'option','All runners (aggregate)').value='__all__';
            for(const r of ordered) {
                const option = append(chartRunner,'option',(r.project||r.display_name||r.name||r.id)+(r.host?' · '+r.host:''));
                option.value = r.id;
            }
            chartRunner.value=ids.includes(previous)?previous:'__all__';
        }
        // Do not destroy a chart while a user is actively inspecting it.
        // Changing runner/range dismisses the inspection; polling refreshes it afterwards.
        if(previous!==chartRunner.value) activeProbe?.hide();
        if(!activeProbe || !plotList.contains(activeProbe.canvas)) {
        plotList.replaceChildren();
        const all = chartRunner.value==='__all__';
        const r = catalog.get(chartRunner.value);
        const points = all ? (report.aggregate || []) : (report.series[r?.id] || []);
        if(!points.length) append(plotList,'p','No observed workload samples in this time range.','muted');
        else {
            const grid = append(plotList,'div',undefined,'plot-grid');
            chart(grid, points, 'cpu', '#70aafa', all?'Total CPU (% of one core)':'CPU (% of one core)', Math.max(100, all?0:(r?.cores||1)*100, ...points.map(p => p.cpu)), hours, {aggregate:all});
            chart(grid, points, 'ram', '#49d59a', all?'Total memory (MB RSS)':'Memory (MB RSS)', Math.max(100, Math.ceil(Math.max(...points.map(p => p.ram)) / 100) * 100), hours, {aggregate:all});
            chart(grid, points, 'active', '#f2c36a', all?'Average concurrent active runners':'Active samples (%)', all?Math.max(1,Math.ceil(Math.max(...points.map(p=>p.active)))):100, hours, {aggregate:all});
        }
        if(points.length) append(plotList,'p','Hover or tap a chart for details; use arrow keys when a chart has keyboard focus.','subtle');
        append(plotList,'p',all?'Totals cover observed runners, including historical runners; missing observations are not treated as zero. RSS may count shared memory.':'Gaps indicate missing observations.','subtle');
        }
        statsSummary.replaceChildren();
        const totals=(report.stats||[]).reduce((t,row)=>({
            completed:t.completed+row.completed, success:t.success+row.success,
            timed:t.timed+row.timed_jobs, seconds:t.seconds+(row.average_seconds||0)*row.timed_jobs
        }),{completed:0,success:0,timed:0,seconds:0});
        for(const [label,value] of [['Completed jobs',totals.completed],['Succeeded',totals.success],['Success rate',totals.completed?(100*totals.success/totals.completed).toFixed(1)+'%':'—'],['Avg. duration',dur(totals.timed?totals.seconds/totals.timed:null)]]) {
            const metric=append(statsSummary,'div',undefined,'host-metric');
            append(metric,'small',label);append(metric,'strong',value);
        }
        statsList.replaceChildren();
        const table = append(statsList, 'table', undefined, 'data-table');
        const head = append(append(table, 'thead'), 'tr');
        for (const label of ['Repository / scope', 'Completed', 'Succeeded', 'Success rate', 'Avg. duration', 'Timed jobs']) append(head, 'th', label);
        const body = append(table, 'tbody');
        for (const row of report.stats) {
            const tr = append(body, 'tr');
            for (const val of [row.scope, row.completed, row.success, row.completed ? (100 * row.success / row.completed).toFixed(1) + '%' : '—', dur(row.average_seconds), row.timed_jobs]) append(tr, 'td', val);
        }
        if (!(report.stats || []).length) append(statsList, 'p', 'No completed jobs in this range.', 'muted');
        append(statsList, 'p', 'Based on locally observed completion logs, not all GitHub runs. The average includes only jobs with known durations; data predating retention may be unavailable.', 'muted');
        historyList.replaceChildren();
        const jobTable = append(historyList, 'table', undefined, 'data-table job-history-table');
        const jobHead = append(append(jobTable, 'thead'), 'tr');
        for (const label of ['Project', 'Job', 'Runner', 'Result', 'Completed', 'Duration']) append(jobHead, 'th', label);
        const jobBody = append(jobTable, 'tbody');
        for (const j of report.jobs || []) {
            const tr = append(jobBody, 'tr');
            const runner = (latest.runners || []).find(r => r.id === j.runner);
            for (const val of [j.project, j.name, runner ? (runner.display_name || runner.name) + ' · ' + runner.host : j.runner]) append(tr, 'td', val);
            append(append(tr,'td'),'span',j.result,'status '+j.result);
            append(tr,'td',fmtTime(j.finished));append(tr,'td',dur(j.duration));
        }
        const mobile = append(historyList, 'div', undefined, 'mobile-job-history');
        const jobs = report.jobs || [];
        const visibleJobs = jobs.slice(0, mobileJobLimit);
        const runnerById = new Map((latest.runners || []).map(r=>[r.id,r]));
        for(const j of visibleJobs){
            const card=append(mobile,'article',undefined,'job-history-card');
            const heading=append(card,'div',undefined,'job-history-heading');
            append(heading,'strong',j.project || 'Unknown project');
            append(heading,'span',j.result || 'Unknown','status '+(j.result || 'Unknown'));
            append(card,'div',j.name || 'Unknown job','job-history-name');
            const meta=append(card,'div',undefined,'job-history-meta');
            append(meta,'small',fmtTime(j.finished));
            append(meta,'small',dur(j.duration));
            const runner=runnerById.get(j.runner);
            append(card,'small',runner ? (runner.display_name || runner.name)+' · '+runner.host : (j.runner || 'Unknown runner'),'job-history-runner');
        }
        if(jobs.length>mobileJobLimit){
            const more=append(mobile,'button','Show more jobs ('+visibleJobs.length+' of '+jobs.length+')','job-history-more');
            more.onclick=()=>{mobileJobLimit+=20;renderHistory();historyList.querySelector('.job-history-more')?.focus({preventScroll:true})};
        }
        if (!(report.jobs || []).length) append(historyList, 'p', 'No completed jobs in this time range.', 'muted');
        append(historyList, 'p', 'Up to 200 most recent observed jobs in the selected time range. Shared runner jobs may have an unknown project.', 'muted');
        alertList.replaceChildren();
        if (!report.alerts.length) append(alertList, 'p', 'No recorded availability transitions.', 'muted');
        for (const a of report.alerts) append(alertList, 'p', fmtTime(a.stamp) + ' · ' + a.message);
    }
    async function refreshHistory(force = false) {
        if (fetching || (!force && Date.now() - lastHistory < (hours > 168 ? 120000 : 15000))) return;
        fetching = true;
        const requested = hours;
        try {
            const response = await fetch('/api/history?hours=' + requested, {cache: 'no-store'});
            if (!response.ok) throw Error('History unavailable');
            const data = await response.json();
            if (requested === hours) {
                report = data;
                lastHistory = Date.now();
                renderHistory();
            }
        } catch (e) {
            notice.textContent = e.message;
        } finally {
            fetching = false;
            if (requested !== hours) refreshHistory(true);
        }
    }
    function setRange(value) {
        activeProbe?.hide();
        hours = value; report = null; mobileJobLimit=20;
        statsSummary.replaceChildren();
        for(const panel of [plotList,statsList,historyList,alertList]) panel.replaceChildren(el('p', 'Loading history…'));
        for(const [key,button] of rangeButtons) {
            button.classList.toggle('selected',key===value);button.setAttribute('aria-pressed',String(key===value));
        }
        refreshHistory(true);
    }

    async function control(r, action) {
        const bulk=r===null, target=bulk?'all local runner services':(r.display_name||r.name);
        if (pending) return;
        if (action==='sleep' && !confirm('Sleep '+target+'? Switch eligible runners to On Demand, clear manual holds and sleep at the next safe idle check. Active and queued jobs continue; future matching jobs can wake them.')) return;
        if (!['start','sleep'].includes(action) && !confirm(action.toUpperCase()+' '+target+'? Active or unknown jobs are skipped. A job may arrive concurrently; stopped services stay disabled until started.')) return;
        if (action==='start' && bulk && !confirm('Start all manageable local runner services?')) return;
        pending=true;
        notice.textContent='Requesting '+action+' for '+target+'…';
        window.redraw?.();
        try {
            const data=await managementPost('/api/control',{id:bulk?'all':r.id,action});
            notice.textContent=data.message||'Request completed';
        }catch(e){notice.textContent='Management request failed: '+e.message}
        finally{
            // Even after a failed response, the service may have changed.
            // Force a real snapshot even when periodic refresh is paused.
            try {await window.refreshRunnerStatus?.()} finally {pending=false;window.redraw?.()}
        }
    }
    window.runnerControlPending=()=>pending;
    window.runnerBulkControl=action=>control(null,action);
    window.runnerControls=(parent,r,compact=false,automation=latest.automation)=>{
        const group=append(parent,'div',undefined,'controls');
        if(compact)group.style.cssText='margin:0';
        for(const action of (compact?['start','stop','sleep']:['start','stop','sleep','restart'])){
            const b=append(group,'button',action[0].toUpperCase()+action.slice(1));
            b.dataset.focusKey='control-'+r.id+'-'+action+(compact?'-row':'');
            if(compact)b.setAttribute('aria-label',action+' '+(r.project||r.name));
            b.disabled=pending||(action==='sleep'?
                !automation?.manageable||!automation?.policy?.enabled||!!automation?.error||!r.automation||
                !!r.automation.sleep_requested||(r.automation.sleeping&&r.automation.mode==='on_demand'):
                action==='start'?r.status!=='Stopped':r.status!=='Listening'||r.github!=='Idle');
            if(action==='sleep') b.title='Sleep when safe; automatic wake-up stays enabled';
            b.onclick=()=>control(r,action);
        }
    };

    function renderQueue(data) {
        const policy=data.queue_policy||{},operation=policy.operation||{},can=!!policy.manageable;
        const busy=queueBusy||operation.running;
        clearAll.disabled=!can||busy;
        pauseQueue.disabled=!can||queueBusy;
        pauseQueue.textContent=policy.paused?'Resume Guarded Builds':'Pause Guarded Builds';
        const known=typeof policy.paused==='boolean';
        guardHeader.dataset.paused=known?String(policy.paused):'unknown';
        guardState.textContent=known?(policy.paused?'Guarded builds paused':'Guarded builds enabled'):'Guarded builds: status unavailable';
        guardDetail.textContent=(known?(policy.paused?'Running builds continue; new guarded builds wait. GitHub timeouts continue.':'New guarded builds may start when the shared slot is free.'):'Waiting for queue status.')+(!can?' · Read only — use localhost with management and GitHub enabled.':'');
        guardToggle.textContent=policy.paused?'Resume guarded builds':'Pause guarded builds';
        guardToggle.disabled=!known||!can||queueBusy;
        if(operation.running)queueNotice.textContent=(operation.message||'Processing…')+' · '+(operation.requested||0)+' requested · '+(operation.skipped||0)+' skipped · '+(operation.failed||0)+' failed';
        else if(operation.message&&!queueBusy)queueNotice.textContent=operation.message;
        queueList.replaceChildren();
        const scopes = new Map();
        for(const r of data.runners||[]) {
            if(r.queued!==undefined&&(!scopes.has(r.scope)||(r.github_updated||0)>(scopes.get(r.scope).github_updated||0)))scopes.set(r.scope,r);
        }
        const localProjects=new Set((data.runners||[]).filter(r=>r.local&&r.repository_scoped).map(r=>r.project));
        if(!scopes.size)append(queueList,'p','Enable GitHub integration and authenticate gh to see repository queues.','muted');
        for(const [scope,r] of scopes){
            const header=append(queueList,'div',undefined,'line');
            append(header,'h3',(r.project||scope)+' · '+(r.queued==null?'Queue unavailable':r.queued+' pending'));
            const eligible=can&&localProjects.has(r.project);
            if(eligible){const button=append(header,'button','Clear Project Queue');button.disabled=busy;button.onclick=()=>queueAction('clear_project',r.project)}
            if(r.queue_error)append(queueList,'p',r.queue_error,'warning');
            for(const [runs,active] of [[r.active_runs||[],true],[r.queue_runs||[],false]]){
                for(const j of runs){
                    const row=append(queueList,'div',undefined,'line');row.style.cssText='padding:4px 0;border-bottom:1px solid var(--line)';
                    const info=append(row,'div');
                    const name=j.display_title||j.name||'Workflow';
                    const label=name+' · #'+j.id+' · '+(j.status||'unknown')+' · '+dur((Date.now()-Date.parse(j.created_at))/1000);
                    let url;try{url=new URL(j.html_url)}catch(_){url=null}
                    if(url&&url.protocol==='https:'&&url.hostname==='github.com'){const link=append(info,'a',label);link.href=url.href;link.target='_blank';link.rel='noopener noreferrer'}else append(info,'span',label);
                    if(j.head_branch)append(info,'small',' · '+j.head_branch);
                    if(eligible&&Number.isSafeInteger(j.id)){const button=append(row,'button',active?'Cancel Active Run':'Cancel Queued Run');button.disabled=busy;button.onclick=()=>queueAction(active?'cancel_active':'cancel_queued',r.project,j.id,name)}
                }
            }
        }
        append(queueList,'p','Repository-wide workflows, not runner assignments. Lists show up to 30 per status per repository. Bulk cancellation rechecks actual status before each request; a small race remains.','muted');
        viewButtons.get('queue').textContent=(policy.paused?'Queue · Paused':'Queue')+(scopes.size&&[...scopes.values()].every(r=>Number.isFinite(r.queued))?' ('+[...scopes.values()].reduce((n,r)=>n+r.queued,0)+')':'');
    }

    window.runnerExtras = data => {
        latest = data;
        renderHardware(data);
        renderAuto(data);
        if(selectedView==='storage')refreshStorage();
        hostList.replaceChildren();
        if (!(data.hosts || []).length) append(hostList, 'p', 'No remote SSH hosts configured.', 'muted');
        for (const h of data.hosts || []) {
            const line = append(hostList, 'div', undefined, 'line');
            append(line, 'strong', h.alias);
            append(line, 'span', h.status + ' · ' + fmtTime(h.updated), h.status === 'Reachable' ? 'Listening' : 'Offline');
        }
        renderQueue(data);
        viewButtons.get('hosts').textContent='Remote hosts'+((data.hosts||[]).length?' ('+data.hosts.length+')':'');
        refreshHistory();
    };
})();
