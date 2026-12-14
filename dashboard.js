'use strict';
(() => {
    const ext = document.getElementById('extensions');
    const style = document.createElement('style');
    style.textContent = '.extension{margin-top:20px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px}.extension h2{margin-bottom:12px}.controls{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.controls button:disabled{opacity:.45;cursor:not-allowed}.plot{margin-top:14px}.plot svg{width:100%;height:110px;display:block;background:#111922;border-radius:6px}.plot small{display:block;margin:5px 0}.range{display:flex;gap:8px}.selected{border-color:var(--blue)}.data-table{width:100%;border-collapse:collapse;table-layout:auto}.data-table td,.data-table th{text-align:left;padding:8px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.table-wrap{overflow:auto}.alerts{max-height:220px;overflow:auto}.queue-list{max-height:280px;overflow:auto}.notice{margin:10px 0;color:var(--yellow)}';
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
    const section = title => {
        const p = append(ext, 'section', undefined, 'extension');
        append(p, 'h2', title);
        return p;
    };
    const hardware = section('Host resources');
    const hardwareList = append(hardware, 'div');
    const policy = section('CI workload settings');
    const policyText = append(policy, 'p', 'Participating builds use one shared build slot. CPU workers apply to the next build, not currently running jobs.');
    const policyRow = append(policy, 'div', undefined, 'controls');
    const workerLabel = append(policyRow, 'label', 'Parallel test/build workers ');
    const workerInput = append(workerLabel, 'input');
    workerInput.type = 'number'; workerInput.min = '1'; workerInput.step = '1';
    workerInput.style.cssText = 'width:6em;margin:0 8px;padding:6px';
    const workerSave = append(policyRow, 'button', 'Save workers');
    const policyNotice = append(policy, 'p', '', 'muted');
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
        try {
            const response = await fetch('/api/ci-policy', {
                method: 'POST', headers: {'Content-Type': 'application/json',
                    'X-Runner-Control': document.querySelector('meta[name=control-token]').content},
                body: JSON.stringify({workers})
            });
            const data = await response.json();
            if (!response.ok) throw Error(data.message || 'Save failed');
            workerInput.value = data.workers;
            policyDirty = false;
            policyNotice.textContent = data.message;
        } catch (e) {
            policyNotice.textContent = e.message;
        } finally {
            policySaving = false;
            workerSave.disabled = !latest.ci_policy?.manageable;
        }
    };
    function renderHardware(data) {
        const h = data.host_metrics || {};
        hardwareList.replaceChildren();
        const value = (v, units) => v == null ? 'Unavailable' : v + units;
        const items = [
            ['System CPU', value(h.cpu_percent, '%')],
            ['Memory total', value(h.memory_total_gib, ' GiB')],
            ['Memory used (estimate)', value(h.memory_used_gib, ' GiB')],
            ['Memory free / pressure indicator', value(h.memory_free_percent, '%')],
            ['CPU temperature', value(h.temperature_c, ' °C')],
            ['Thermal CPU speed limit', value(h.thermal_speed_limit_percent, '%')],
            ['Uptime', h.uptime_seconds == null ? 'Unavailable' : Math.floor(h.uptime_seconds/86400) + 'd ' + Math.floor(h.uptime_seconds%86400/3600) + 'h']
        ];
        for (const [label, val] of items) {
            const row = append(hardwareList, 'div', undefined, 'line');
            append(row, 'span', label); append(row, 'strong', val);
        }
        for (const disk of h.disks || []) {
            const row = append(hardwareList, 'div', undefined, 'line');
            append(row, 'span', disk.path);
            const text = disk.free_gib + ' / ' + disk.total_gib + ' GiB free';
            append(row, 'strong', text, disk.free_gib < 10 ? 'Failed' : disk.free_gib < 25 ? 'Unknown' : '');
        }
        append(hardwareList, 'small', 'Temperature requires a supported read-only sensor utility. Memory estimates are not macOS Activity Monitor totals.');
        const p = data.ci_policy;
        if (p) {
            workerInput.max = p.max_workers;
            if (!policyDirty && !policySaving) workerInput.value = p.workers;
            workerInput.disabled = !p.manageable || policySaving;
            workerSave.disabled = !p.manageable || policySaving;
            policyText.textContent = 'One shared CI build slot. Set 1–' + p.max_workers + ' workers for future guarded builds (not a hard CPU limit).';
        }
    }
    const hosts = section('Remote hosts');
    const hostList = append(hosts, 'div');
    const queue = section('Repository queue');
    const queueList = append(queue, 'div', undefined, 'queue-list');
    const historical = section('Historical workload');
    const range = append(historical, 'div', undefined, 'range');
    const day = append(range, 'button', '24 hours', 'selected');
    const week = append(range, 'button', '7 days');
    const plotList = append(historical, 'div');
    const stats = section('Repository job statistics');
    const statsList = append(stats, 'div', undefined, 'table-wrap');
    const history = section('Completed job history');
    const historyList = append(history, 'div', undefined, 'table-wrap');
    const alerts = section('Availability alerts');
    const alertList = append(alerts, 'div', undefined, 'alerts');
    const notice = el('div', '', 'notice');
    ext.before(notice);
    let hours = 24, lastHistory = 0, fetching = false, latest = {runners: []}, report = null, pending = false;
    const fmtTime = t => t ? new Date(t * 1000).toLocaleString() : '—';
    const dur = s => s == null ? '—' : Math.floor(s / 60) + 'm ' + Math.round(s % 60) + 's';

    function chart(parent, points, metric, color, label, max) {
        const wrap = append(parent, 'div', undefined, 'plot');
        append(wrap, 'small', label + ' · scale 0–' + max);
        const ns = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(ns, 'svg');
        svg.setAttribute('viewBox', '0 0 600 110');
        svg.setAttribute('preserveAspectRatio', 'none');
        svg.setAttribute('role', 'img');
        svg.setAttribute('aria-label', label + ' over ' + hours + ' hours');
        wrap.append(svg);
        const end = Date.now() / 1000;
        const start = end - hours * 3600;
        const gap = hours === 24 ? 300 : 1800;
        let segment = [], last = null;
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
            const x = Math.max(0, Math.min(600, (p.stamp - start) / (end - start) * 600));
            const y = 105 - Math.max(0, Math.min(100, p[metric] / max * 100));
            segment.push(x.toFixed(1) + ',' + y.toFixed(1));
            last = p.stamp;
        }
        flush();
        const labels = append(wrap, 'div', undefined, 'line');
        append(labels, 'small', fmtTime(start));
        append(labels, 'small', 'Now');
    }

    function renderHistory() {
        if (!report) return;
        plotList.replaceChildren();
        const seen = new Set();
        for (const r of latest.runners || []) {
            const points = report.series[r.id] || [];
            seen.add(r.id);
            const panel = append(plotList, 'div', undefined, 'extension');
            append(panel, 'h3', (r.display_name || r.name) + ' · ' + r.host);
            if (!points.length) {
                append(panel, 'p', 'History appears as samples accumulate.', 'muted');
                continue;
            }
            chart(panel, points, 'cpu', '#70aafa', 'CPU (% of one core)', Math.max(100, r.cores * 100 || 100, ...points.map(p => p.cpu)));
            chart(panel, points, 'ram', '#49d59a', 'Memory (MB RSS)', Math.max(100, Math.ceil(Math.max(...points.map(p => p.ram)) / 100) * 100));
            chart(panel, points, 'active', '#f2c36a', 'Active samples (%)', 100);
        }
        if (!seen.size) append(plotList, 'p', 'No discovered runners yet.', 'muted');
        statsList.replaceChildren();
        const table = append(statsList, 'table', undefined, 'data-table');
        const head = append(append(table, 'thead'), 'tr');
        for (const label of ['Repository / scope', 'Completed', 'Succeeded', 'Success rate', 'Avg. duration', 'Timed jobs']) append(head, 'th', label);
        const body = append(table, 'tbody');
        for (const row of report.stats) {
            const tr = append(body, 'tr');
            for (const val of [row.scope, row.completed, row.success, row.completed ? (100 * row.success / row.completed).toFixed(1) + '%' : '—', dur(row.average_seconds), row.timed_jobs]) append(tr, 'td', val);
        }
        append(statsList, 'p', 'Based on locally observed completion logs, not all GitHub runs. The average includes only jobs with known durations.', 'muted');
        historyList.replaceChildren();
        const jobTable = append(historyList, 'table', undefined, 'data-table');
        const jobHead = append(append(jobTable, 'thead'), 'tr');
        for (const label of ['Project', 'Job', 'Runner', 'Result', 'Completed', 'Duration']) append(jobHead, 'th', label);
        const jobBody = append(jobTable, 'tbody');
        for (const j of report.jobs || []) {
            const tr = append(jobBody, 'tr');
            const runner = (latest.runners || []).find(r => r.id === j.runner);
            for (const val of [j.project, j.name, runner ? (runner.display_name || runner.name) + ' · ' + runner.host : j.runner,
                               j.result, fmtTime(j.finished), dur(j.duration)]) append(tr, 'td', val);
        }
        if (!(report.jobs || []).length) append(historyList, 'p', 'No completed jobs in this time range.', 'muted');
        append(historyList, 'p', 'Up to 200 most recent observed jobs in the selected time range. Shared runner jobs may have an unknown project.', 'muted');
        alertList.replaceChildren();
        if (!report.alerts.length) append(alertList, 'p', 'No recorded availability transitions.', 'muted');
        for (const a of report.alerts) append(alertList, 'p', fmtTime(a.stamp) + ' · ' + a.message);
    }
    async function refreshHistory(force = false) {
        if (fetching || (!force && Date.now() - lastHistory < 15000)) return;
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
        hours = value; report = null; plotList.replaceChildren(el('p', 'Loading history…'));
        day.classList.toggle('selected', value === 24);
        week.classList.toggle('selected', value === 168);
        refreshHistory(true);
    }
    day.onclick = () => setRange(24);
    week.onclick = () => setRange(168);

    async function control(r, action) {
        if (pending || !confirm(action + ' ' + (r.display_name || r.name) + '? Active jobs will be refused when detected. A job may arrive concurrently.')) return;
        pending = true;
        notice.textContent = 'Requesting ' + action + '…';
        try {
            const response = await fetch('/api/control', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-Runner-Control': document.querySelector('meta[name=control-token]').content},
                body: JSON.stringify({id: r.id, action})
            });
            const data = await response.json();
            notice.textContent = data.message;
        } catch (e) {
            notice.textContent = 'Management request failed: ' + e.message;
        } finally {
            pending = false;
        }
    }

    window.runnerExtras = data => {
        latest = data;
        renderHardware(data);
        hostList.replaceChildren();
        if (!(data.hosts || []).length) append(hostList, 'p', 'No remote SSH hosts configured.', 'muted');
        for (const h of data.hosts || []) {
            const line = append(hostList, 'div', undefined, 'line');
            append(line, 'strong', h.alias);
            append(line, 'span', h.status + ' · ' + fmtTime(h.updated), h.status === 'Reachable' ? 'Listening' : 'Offline');
        }
        queueList.replaceChildren();
        const scopes = new Map();
        for (const r of data.runners || []) {
            if (r.queued !== undefined && (!scopes.has(r.scope) || (r.github_updated || 0) > (scopes.get(r.scope).github_updated || 0))) scopes.set(r.scope, r);
        }
        if (!scopes.size) append(queueList, 'p', 'Enable GitHub integration and authenticate gh to see repository queue information.', 'muted');
        for (const [scope, r] of scopes) {
            append(queueList, 'h3', scope + ' · ' + (r.queued == null ? 'Unavailable' : r.queued + ' queued workflow runs'));
            for (const j of r.queue_runs || []) {
                const p = append(queueList, 'p');
                let label = (j.name || j.display_title || 'Workflow') + ' · queued for ' + dur((Date.now() - Date.parse(j.created_at)) / 1000);
                let url;
                try { url = new URL(j.html_url); } catch (_) { url = null; }
                if (url && url.protocol === 'https:' && url.hostname === 'github.com') {
                    const a = append(p, 'a', label); a.href = url.href; a.target = '_blank'; a.rel = 'noopener noreferrer';
                } else append(p, 'span', label);
            }
        }
        append(queueList, 'p', 'Repository-wide workflow queues (up to 30 listed per repository), not job assignments to a specific runner. Wait age uses run creation time.', 'muted');
        for (const card of document.querySelectorAll('[data-runner-id]')) {
            const r = (data.runners || []).find(x => x.id === card.dataset.runnerId);
            if (!r || !r.manageable) continue;
            const group = append(card, 'div', undefined, 'controls');
            for (const action of ['start', 'stop', 'restart']) {
                const b = append(group, 'button', action[0].toUpperCase() + action.slice(1));
                b.disabled = pending || (action === 'start' ? r.status !== 'Stopped' : r.status !== 'Listening' || r.github === 'Active');
                b.onclick = () => control(r, action);
            }
        }
        refreshHistory();
    };
})();
