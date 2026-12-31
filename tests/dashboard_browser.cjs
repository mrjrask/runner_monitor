'use strict';
// Browser regression check. All monitoring/control responses are mocked;
// the real HTML and JavaScript are served by the monitor's localhost server.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

(async () => {
    const browser = await chromium.launch({headless:true});
    try {
        const page = await browser.newPage({viewport:{width:1440,height:900}});
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        const now = Date.now()/1000;
        const names = ['desk_display','color','apex','hockey','ironline','riptide','ski'];
        const runners = names.map((name,i)=>({
            id:'r'+i, name:'emm5pro-'+name, display_name:'emm5pro-'+name,
            host:'emm5pro.local', project:'mrjrask/'+name, scope:'https://github.com/mrjrask/'+name,
            local:true, cores:15, repository_scoped:true, runner_id:i+1,
            path:'/Users/test/github-runners/'+name,service:'actions.runner.'+name,
            status:name==='ski'?'Active':'Listening',github:name==='ski'?'Active':'Idle',
            cpu:name==='ski'?72.4:0,ram:name==='ski'?531:42,processes:3,
            manageable:true,queued:0,github_updated:now,
            progress:name==='ski'?{phase:'pytest tests',percent:42,kind:'tests'}:null,
            job:name==='ski'?{name:'ios',project:'mrjrask/ski',started:now-40}:null,
            history:[{name:'quality',result:name==='apex'?'Failed':'Succeeded',finished:now-(name==='riptide'?866610:60),duration:name==='color'?null:name==='riptide'?7:42,project:'mrjrask/'+name}]
        }));
        const snapshot={host:'emm5pro.local',cores:15,runners,hosts:[],updated:now,github_enabled:true,
            host_metrics:{cpu_percent:30.4,memory_used_gib:17.7,memory_total_gib:24,
                memory_free_percent:48,temperature_c:48.8,temperature_source:'macmon (CPU sensor average)',thermal_state:'Nominal',thermal_speed_limit_percent:null,
                uptime_seconds:263381,disks:[{path:'/Users/test',free_gib:30,total_gib:460.4}]},
            ci_policy:{workers:14,max_workers:14,manageable:true},queue_policy:{paused:false,manageable:true}};
        const report={series:Object.fromEntries(runners.map(r=>[r.id,[{stamp:now-90,cpu:r.cpu,ram:r.ram,active:0,count:5}]])),
            aggregate:[{stamp:now-3600,cpu:36.2,ram:400,active:0.5,count:8},{stamp:now-90,cpu:72.4,ram:810,active:1,count:3}],stats:[{scope:'owner/test',completed:10,success:8,average_seconds:60,timed_jobs:10}],jobs:runners.map(r=>({runner:r.id,...r.history[0]})),alerts:[]};
        let saved=null,historyHours=null,controlRequest=null,queueRequests=[];
        await page.route('**/api/queue',route=>{
            assert.equal(route.request().method(),'POST');
            assert.ok(route.request().headers()['x-runner-control']);
            const action=route.request().postDataJSON().action;
            queueRequests.push(action);
            snapshot.queue_policy.paused=action==='pause';
            return route.fulfill({json:{paused:snapshot.queue_policy.paused,message:action==='pause'?'Guarded builds paused; running builds continue':'Guarded builds resumed'}});
        });
        let serverToken=null, renewals=0, controlAttempts=0, appliedControls=0, statusReads=0, controlFailure=null;
        await page.route('**/api/control-session',route=>{
            assert.equal(route.request().headers()['x-runner-session'],'refresh');
            renewals++;
            return route.fulfill({json:{token:serverToken}});
        });
        await page.route('**/api/control',route=>{
            controlAttempts++;
            if(controlFailure==='html')return route.fulfill({status:403,contentType:'text/html',body:'<h1>Forbidden</h1>'});
            if(controlFailure==='network')return route.abort('failed');
            if(serverToken && route.request().headers()['x-runner-control']!==serverToken)
                return route.fulfill({status:403,json:{code:'session_expired',message:'Management session expired'}});
            controlRequest=route.request().postDataJSON();
            appliedControls++;
            if(controlRequest.action==='sleep'){
                for(const runner of snapshot.runners){
                    if(controlRequest.id==='all'||runner.id===controlRequest.id){
                        runner.automation.mode='on_demand';
                        runner.automation.sleep_requested=true;
                        if(runner.status!=='Active'&&runner.id==='r2'){
                            runner.status='Stopped';runner.github='Idle';
                            runner.automation.sleeping=true;
                        }
                    }
                }
                return route.fulfill({json:{message:'Sleep requested; active jobs continue'}});
            }
            if(serverToken){
                for(const runner of snapshot.runners){
                    if((controlRequest.id==='all'||runner.id===controlRequest.id)&&runner.status!=='Active'){
                        runner.status=controlRequest.action==='start'?'Listening':'Stopped';
                        runner.github=controlRequest.action==='start'?'Idle':'Offline';
                        runner.automation.sleep_requested=false;
                        runner.automation.sleeping=false;
                    }
                }
            }
            return route.fulfill({json:{message:'Request completed'}});
        });
        await page.route('**/api/storage',route=>route.fulfill({json:{runners:[],history:[],events:[],recovered_bytes:0,free_bytes:30*1073741824,policy:{auto_cleanup:true,idle_minutes:10,low_free_gib:25,min_free_gib:10,log_retention_days:14}}}));
        await page.route('**/api/status',route=>{statusReads++;return route.fulfill({json:snapshot})});
        await page.route('**/api/history?*',route=>{
            historyHours=new URL(route.request().url()).searchParams.get('hours');
            return route.fulfill({json:{...report,hours:Number(historyHours),step:historyHours==='17520'?86400:historyHours==='168'?1800:300}});
        });
        await page.route('**/api/ci-policy',route=>{
            assert.equal(route.request().method(),'POST');
            assert.ok(route.request().headers()['x-runner-control']);
            saved=route.request().postDataJSON().workers;
            snapshot.ci_policy.workers=saved;
            return route.fulfill({json:{workers:saved,message:'Applies to the next guarded build'}});
        });
        snapshot.automation={policy:{enabled:false,poll_seconds:60,idle_minutes:5,max_running:2,headroom_gib:8,memory_pressure:true},
            runners:Object.fromEntries(runners.map(r=>[r.id,{mode:'manual',reason:'',sleeping:false}])),manageable:true,events:[]};
        for(const r of runners)r.automation=snapshot.automation.runners[r.id];
        let autoRequest;
        await page.route('**/api/automation',route=>{
            assert.ok(route.request().headers()['x-runner-control']);
            autoRequest=route.request().postDataJSON();
            if(autoRequest.action==='settings')snapshot.automation.policy=autoRequest.settings;
            if(autoRequest.action==='mode')snapshot.automation.runners[autoRequest.id].mode=autoRequest.mode;
            return route.fulfill({json:{message:'Automatic runner settings saved'}});
        });
        await page.goto('http://127.0.0.1:18768/');
        await page.locator('#runners tr').filter({hasText:'mrjrask/ski'}).waitFor();
        assert.equal(await page.locator('#runners tr').count(),7);
        // A failed shared process check must be identified as missing telemetry
        // on desktop and mobile, while independently polled GitHub state stays visible.
        await page.evaluate(()=>{
            window.healthyFixture=lastData;
            const failed=structuredClone(lastData);
            failed.message='Monitoring unavailable: process check failed. Retrying automatically; see service-error.log.';
            for(const r of failed.runners){
                r.status='Unknown';r.process_error=true;r.cpu=null;r.ram=null;r.processes=null;r.job=null;
                r.github='Offline';r.automation.sleeping=false;
            }
            render(failed);
        });
        assert.match(await page.locator('#message').innerText(),/Monitoring unavailable/);
        const failedRow=page.locator('#runners tr').filter({hasText:'mrjrask/apex'});
        assert.equal(await failedRow.locator('td').nth(1).innerText(),'Monitoring unavailable');
        assert.equal(await failedRow.locator('td').nth(2).innerText(),'Offline');
        assert.equal(await page.getByRole('button',{name:'Start all',exact:true}).isDisabled(),true);
        assert.equal(await page.getByRole('button',{name:'Stop all',exact:true}).isDisabled(),true);
        await failedRow.getByRole('button',{name:'View details for mrjrask/apex',exact:true}).click();
        assert.match(await page.locator('#runner-detail').innerText(),/current job cannot be checked/);
        await page.setViewportSize({width:390,height:844});
        const failedCard=page.locator('.mobile-card').filter({hasText:'mrjrask/apex'});
        assert.match(await failedCard.innerText(),/Local: Monitoring unavailable/);
        await page.setViewportSize({width:1440,height:900});
        await page.evaluate(()=>{selectedRunner=null;render(window.healthyFixture);delete window.healthyFixture});
        assert.equal(await page.locator('#message').innerText(),'');
        assert.equal(await page.locator('#runners tr').filter({hasText:'mrjrask/apex'}).locator('td').nth(1).innerText(),'Listening');
        const resultCell=page.locator('#runners tr').filter({hasText:'mrjrask/desk_display'}).locator('.last-result .secondary');
        assert.match(await resultCell.innerText(),/^in 0m 42s, (?:\d+h )?\d+m \d+s ago$/);
        assert.equal(await page.evaluate(()=>lastResultTiming({finished:940,duration:42},1000)),'in 0m 42s, 1m 42s ago');
        assert.equal(await page.evaluate(()=>lastResultTiming({finished:940,duration:0},1000)),'in 0m 0s, 1m 0s ago');
        assert.equal(await page.evaluate(()=>lastResultTiming({finished:940,duration:0},939)),'in 0m 0s, 0m 0s ago');
        // All age thresholds, including the user's ten-day example.
        const elapsedCases=[
            [3599,'59m 59s'],[3600,'1h 0m'],[7199,'1h 59m'],[7200,'2h'],
            [172799,'47h'],[172800,'2d 0h'],[604799,'6d 23h'],[604800,'1w 0d'],
            [2419199,'3w 6d'],[2419200,'1mo 0w'],[866617,'1w 3d']
        ];
        for(const [seconds,expected] of elapsedCases){
            assert.equal(await page.evaluate(s=>lastResultTiming({finished:1000,duration:7},993+s),seconds),'in 0m 7s, '+expected+' ago');
        }
        const calendarCases=[
            ['2024-01-31','2024-02-28','1mo 0w'],
            ['2024-01-31','2024-02-29','1mo 0w'],
            ['2025-01-31','2025-03-07','1mo 1w'],
            ['2025-01-31','2026-02-27','12mo 3w'],
            ['2025-01-31','2026-02-28','more than 1 year'],
            ['2025-01-31','2026-02-27T23:59:59Z','12mo 3w']
        ];
        for(const [began,ended,expected] of calendarCases){
            assert.equal(await page.evaluate(([s,e])=>lastResultTiming({finished:Date.parse(s)/1000+7,duration:7},Date.parse(e)/1000),[began,ended]),'in 0m 7s, '+expected+' ago');
        }
        assert.equal(await page.locator('#runners tr').filter({hasText:'mrjrask/riptide'}).locator('.last-result .secondary').innerText(),'in 0m 7s, 1w 3d ago');
        assert.equal(await page.locator('#runners tr').filter({hasText:'mrjrask/color'}).locator('.last-result .secondary').innerText(),'Duration and start time unavailable');
        assert.equal(await page.getByRole('button',{name:'Sleep all',exact:true}).isDisabled(),true);
        await page.getByRole('button',{name:'Automation',exact:true}).click();
        await page.getByRole('checkbox',{name:'Enable automatic management'}).check();
        page.once('dialog',dialog=>dialog.accept());
        await page.getByRole('button',{name:'Save automatic settings'}).click();
        await page.getByText('Automatic runner settings saved',{exact:true}).waitFor();
        assert.equal(autoRequest.settings.enabled,true);
        await Promise.all([page.waitForResponse(response=>response.url().endsWith('/api/automation')),
            page.getByLabel('Runner mode for mrjrask/apex',{exact:true}).selectOption('on_demand')]);
        assert.deepEqual(autoRequest,{action:'mode',id:'r2',mode:'on_demand'});
        await page.getByRole('button',{name:'Completed jobs',exact:true}).click();
        await page.getByRole('button',{name:'sleep mrjrask/apex',exact:true}).waitFor();
        page.once('dialog',dialog=>dialog.accept());
        await page.getByRole('button',{name:'sleep mrjrask/apex',exact:true}).click();
        await page.waitForFunction(()=>!window.runnerControlPending());
        assert.deepEqual(controlRequest,{id:'r2',action:'sleep'});
        assert.match(await page.locator('#runners tr').filter({hasText:'mrjrask/apex'}).innerText(),/Sleeping/);
        assert.equal(await page.locator('#runners tr').filter({hasText:'mrjrask/apex'}).locator('td').nth(1).innerText(),'Sleeping');
        // Restore the fixture to Listening before legacy Start/Stop regressions.
        snapshot.runners[2].status='Listening';snapshot.runners[2].github='Idle';snapshot.runners[2].automation.sleeping=false;
        assert.equal(await page.getByRole('button',{name:'sleep mrjrask/apex',exact:true}).isDisabled(),true);
        page.once('dialog',dialog=>dialog.accept());
        await page.getByRole('button',{name:'Sleep all',exact:true}).click();
        await page.waitForFunction(()=>!window.runnerControlPending());
        assert.deepEqual(controlRequest,{id:'all',action:'sleep'});
        assert.equal(snapshot.runners.find(r=>r.id==='r6').status,'Active');
        assert.equal(await page.getByRole('button',{name:'Sleep all',exact:true}).isDisabled(),true);
        for(const runner of snapshot.runners){runner.automation.sleep_requested=false;runner.automation.sleeping=false;if(runner.status==='Stopped'){runner.status='Listening';runner.github='Idle'}}
        const temperature=page.locator('.host-metric').filter({hasText:'CPU temperature'});
        assert.match(await temperature.innerText(),/48.8 °C/);
        assert.equal(await temperature.getAttribute('title'),'macmon (CPU sensor average)');
        const state=page.locator('.host-metric').filter({hasText:'Thermal state'});
        assert.match(await state.innerText(),/Nominal/);
        assert.equal(await page.getByText('Thermal speed limit',{exact:true}).count(),0);
        snapshot.host_metrics.thermal_speed_limit_percent=85;
        snapshot.host_metrics.thermal_state='Serious';
        await page.getByText('85%',{exact:true}).waitFor();
        assert.match(await state.innerText(),/Serious/);
        assert.equal(await page.locator('#runners progress').count(),1);
        assert.match(await page.locator('#runners').innerText(),/42% tests/);
        assert.equal(await page.getByRole('button',{name:'Stop all',exact:true}).isEnabled(),true);
        assert.equal(await page.getByRole('button',{name:'stop mrjrask/ski',exact:true}).isDisabled(),true);
        page.once('dialog',dialog=>dialog.accept());
        await page.getByRole('button',{name:'Stop all',exact:true}).click();
        await page.getByText('Request completed',{exact:true}).waitFor();
        assert.deepEqual(controlRequest,{id:'all',action:'stop'});
        // Simulate monitor restarts while the same browser tab stays open.
        // Disabling periodic polling proves the control itself causes a refresh.
        await page.getByRole('button',{name:'Pause refresh'}).click();
        await page.waitForFunction(()=>!window.runnerControlPending());
        const apexRow=page.locator('#runners tr').filter({hasText:'mrjrask/apex'});
        async function afterRestart(button,request,expected,confirmOperation=false){
            serverToken='restarted-token-'+(renewals+1);
            const before={renewals,controlAttempts,appliedControls,statusReads};
            if(confirmOperation)page.once('dialog',dialog=>dialog.accept());
            await button.click();
            await page.waitForFunction(()=>!window.runnerControlPending());
            assert.deepEqual(controlRequest,request);
            assert.equal(renewals,before.renewals+1);
            assert.equal(controlAttempts,before.controlAttempts+2);
            assert.equal(appliedControls,before.appliedControls+1);
            assert.ok(statusReads>before.statusReads,'management must refresh even while paused');
            assert.match(await apexRow.innerText(),expected);
        }
        await afterRestart(page.getByRole('button',{name:'stop mrjrask/apex',exact:true}),{id:'r2',action:'stop'},/Stopped/,true);
        await afterRestart(page.getByRole('button',{name:'start mrjrask/apex',exact:true}),{id:'r2',action:'start'},/Listening/);
        await afterRestart(page.getByRole('button',{name:'Stop all',exact:true}),{id:'all',action:'stop'},/Stopped/,true);
        await afterRestart(page.getByRole('button',{name:'Start all',exact:true}),{id:'all',action:'start'},/Listening/,true);
        assert.match(await page.locator('#runners tr').filter({hasText:'mrjrask/ski'}).innerText(),/Active/);
        for(const failure of ['html','network']){
            controlFailure=failure;
            const before={controlAttempts,renewals,appliedControls};
            page.once('dialog',dialog=>dialog.accept());
            await page.getByRole('button',{name:'stop mrjrask/apex',exact:true}).click();
            await page.waitForFunction(()=>!window.runnerControlPending());
            assert.equal(controlAttempts,before.controlAttempts+1,'ambiguous failures must not retry');
            assert.equal(renewals,before.renewals);
            assert.equal(appliedControls,before.appliedControls);
            await page.getByText(failure==='html'?/Management access denied \(HTTP 403\)/:/Monitor connection interrupted/).waitFor();
        }
        controlFailure=null;
        await page.getByRole('button',{name:'Resume refresh'}).click();

        await page.getByRole('button',{name:'Storage',exact:true}).click();
        await page.getByText('Runner storage management',{exact:true}).waitFor();
        await page.getByRole('button',{name:'Completed jobs'}).click();
        assert.match(await page.locator('#runners tr').first().innerText(),/mrjrask\/ski/);
        const bounds=await page.locator('.runner-table').boundingBox();
        assert.ok(bounds.height<440,'seven runner rows must stay compact');
        await page.getByRole('searchbox',{name:'Find a runner'}).fill('apex');
        assert.equal(await page.locator('#runners tr').count(),1);
        await page.getByRole('button',{name:'View details for mrjrask/apex'}).click();
        await page.getByText('emm5pro-apex · Details').waitFor();
        await page.getByRole('button',{name:'Restart',exact:true}).waitFor();
        assert.match(await page.locator('#runner-detail').innerText(),/Failed/);
        // A live refresh must not collapse a detail panel or lose filters.
        await page.waitForTimeout(2300);
        assert.equal(await page.locator('#runners tr').count(),1);
        assert.ok(await page.locator('#runner-detail').isVisible());
        await page.getByRole('button',{name:'Close',exact:true}).click();
        assert.equal(await page.locator('#runner-detail').isVisible(),false);
        await page.getByRole('searchbox',{name:'Find a runner'}).fill('');
        await page.getByLabel('Filter runners').selectOption('active');
        assert.equal(await page.locator('#runners tr').count(),1);
        await page.getByLabel('Filter runners').selectOption('attention');
        assert.match(await page.locator('#runners').innerText(),/mrjrask\/apex/);
        await page.getByLabel('Filter runners').selectOption('all');
        await page.getByRole('button',{name:'Workload charts'}).click();
        await page.locator('#view-charts svg').first().waitFor();
        assert.equal(await page.getByLabel('Chart runner').inputValue(),'__all__');
        assert.match(await page.locator('#view-charts').innerText(),/Average concurrent active runners/);
        const aggregateChart=page.locator('#view-charts svg').first();
        const readout=page.locator('#workload-readout-cpu');
        await aggregateChart.scrollIntoViewIfNeeded();
        const point=await aggregateChart.evaluate(svg=>{
            const x=parseFloat(svg.querySelector('polyline').getAttribute('points'));
            const rect=svg.getBoundingClientRect();
            return {x:rect.width*(x+1)/600,y:rect.height/2};
        });
        await aggregateChart.hover({position:point});
        await readout.waitFor({state:'visible'});
        assert.match(await readout.innerText(),/Total CPU: 36.2%/);
        assert.match(await readout.innerText(),/Total memory: 400 MB RSS/);
        assert.match(await readout.innerText(),/8 observed time slots/);
        const box=await aggregateChart.boundingBox();
        await aggregateChart.hover({position:{x:box.width/2,y:box.height/2}});
        assert.match(await readout.innerText(),/No recorded samples/);
        await aggregateChart.focus();
        await aggregateChart.press('End');
        assert.match(await readout.innerText(),/72.4%/);
        await aggregateChart.press('ArrowLeft');
        assert.match(await readout.innerText(),/36.2%/);
        await aggregateChart.press('Escape');
        assert.equal(await readout.isVisible(),false);
        await page.getByRole('button',{name:'2 years',exact:true}).click();
        await page.waitForFunction(()=>document.querySelector('#view-charts svg')?.getAttribute('aria-label')?.includes('17520 hours'));
        assert.equal(historyHours,'17520');
        await page.getByRole('button',{name:'Statistics',exact:true}).click();
        assert.match(await page.locator('#view-stats').innerText(),/80.0%/);
        await page.getByRole('button',{name:'Workload charts'}).click();
        assert.equal(await page.getByLabel('Chart runner').inputValue(),'__all__');
        await page.getByLabel('Chart runner').selectOption('r6');
        await page.locator('#view-charts svg').first().waitFor();
        assert.equal(await page.locator('#view-charts svg').count(),3);
        const individual=page.locator('#view-charts svg').first();
        await individual.focus();
        await individual.press('End');
        assert.match(await readout.innerText(),/5 recorded samples/);
        assert.match(await readout.innerText(),/Active samples: 0%/);
        await individual.press('Escape');
        await page.setViewportSize({width:390,height:844});
        const touch=await individual.evaluate(svg=>{const r=svg.getBoundingClientRect();return {clientX:r.right,clientY:r.top+r.height/2,pointerType:'touch'};});
        await individual.dispatchEvent('pointerdown',touch);
        await readout.waitFor({state:'visible'});
        assert.match(await readout.innerText(),/5 recorded samples/);
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+2));
        await page.setViewportSize({width:1440,height:900});
        await page.getByRole('button',{name:'7 days',exact:true}).click();
        await page.waitForFunction(()=>document.querySelector('#view-charts svg'));
        assert.equal(historyHours,'168');
        await page.getByRole('button',{name:'Completed jobs'}).click();
        await page.locator('#view-jobs tbody tr').first().waitFor();
        assert.equal(await page.locator('#view-jobs tbody tr').count(),7);
        const config=page.locator('#ci-build-configuration');
        assert.match(await config.innerText(),/Automatic N−1/);
        assert.match(await config.innerText(),/14 of 15/);
        assert.match(await config.innerText(),/Reduced \(\+5 nice\)/);
        const advanced=config.locator('details');
        assert.equal(await advanced.getAttribute('open'),null);
        const workers=page.getByRole('spinbutton',{name:'Parallel test/build workers'});
        assert.equal(await workers.isVisible(),false);
        await config.getByText('Advanced settings',{exact:true}).click();
        assert.equal(await workers.inputValue(),'14');
        assert.equal(await workers.getAttribute('max'),'14');
        await workers.fill('6');
        await page.getByRole('button',{name:'Save workers'}).click();
        await page.getByText('Applies to the next guarded build').waitFor();
        assert.equal(saved,6);
        assert.equal(await workers.inputValue(),'6');
        assert.match(await config.innerText(),/Manual override/);
        await workers.fill('14');
        await page.getByRole('button',{name:'Save workers'}).click();
        await page.waitForFunction(()=>document.querySelector('#ci-build-configuration').innerText.includes('Automatic N−1'));
        assert.equal(saved,14);
        await config.getByText('Advanced settings',{exact:true}).click();
        assert.equal(await workers.isVisible(),false);
        const guard=page.locator('#guard-header');
        const toggle=page.locator('#guard-toggle');
        assert.equal(await guard.getAttribute('data-paused'),'false');
        page.once('dialog',dialog=>dialog.dismiss());
        await toggle.click();
        assert.deepEqual(queueRequests,[]);
        page.once('dialog',dialog=>dialog.accept());
        await toggle.click();
        await page.waitForFunction(()=>document.querySelector('#guard-header').dataset.paused==='true');
        assert.match(await guard.innerText(),/Running builds continue/);
        assert.equal(await toggle.innerText(),'Resume guarded builds');
        await page.getByRole('button',{name:/^Queue/}).click();
        await page.getByRole('button',{name:'Resume Guarded Builds',exact:true}).click();
        await page.waitForFunction(()=>document.querySelector('#guard-header').dataset.paused==='false');
        assert.deepEqual(queueRequests,['pause','resume']);
        // External marker change and read-only mode are reflected by polling.
        snapshot.queue_policy={paused:true,manageable:false};
        await page.waitForFunction(()=>document.querySelector('#guard-header').dataset.paused==='true' && document.querySelector('#guard-toggle').disabled);
        assert.match(await guard.innerText(),/Read only/);
        assert.equal(await page.getByRole('button',{name:'Resume Guarded Builds',exact:true}).isDisabled(),true);
        await page.setViewportSize({width:390,height:844});
        const cards=page.locator('#mobile-runners .mobile-card');
        assert.equal(await cards.count(),7);
        assert.ok(await cards.first().isVisible());
        assert.equal(await page.locator('.runner-table').isVisible(),false);
        assert.match(await cards.first().innerText(),/mrjrask\/ski/);
        assert.match(await cards.first().innerText(),/42% tests/);
        assert.match(await cards.filter({hasText:'mrjrask/desk_display'}).innerText(),/in 0m 42s, (?:\d+h )?\d+m \d+s ago/);
        assert.match(await cards.filter({hasText:'mrjrask/color'}).innerText(),/Duration and start time unavailable/);
        assert.match(await cards.filter({hasText:'mrjrask/riptide'}).innerText(),/in 0m 7s, 1w 3d ago/);
        await page.getByRole('searchbox',{name:'Find a runner'}).fill('apex');
        assert.equal(await cards.count(),1);
        await cards.first().getByRole('button',{name:'View details for mrjrask/apex'}).click();
        assert.ok(await page.locator('#runner-detail').isVisible());
        await page.getByRole('button',{name:'Close',exact:true}).click();
        await page.getByRole('searchbox',{name:'Find a runner'}).fill('');
        // A LAN snapshot must not expose controls in the mobile card.
        snapshot.runners=snapshot.runners.map(r=>({...r,manageable:false}));
        snapshot.ci_policy.manageable=false;
        // Start All is already disabled when no runners are stopped. Wait
        // for the changed permission snapshot to reach the actual mobile cards.
        await page.waitForFunction(()=>{
            const rows=[...document.querySelectorAll('#mobile-runners .mobile-card')];
            return rows.length===7 && rows.every(row=>row.querySelectorAll('button').length===1 &&
                row.querySelector('button.detail-toggle')) &&
                document.querySelector('#stop-all').disabled;
        });
        assert.equal(await cards.count(),7);
        assert.equal(await advanced.isVisible(),false);
        assert.match(await config.innerText(),/Automatic N−1/);
        for(const card of await cards.all()){
            assert.equal(await card.getByRole('button').count(),1);
            assert.ok(await card.getByRole('button',{name:/View details for/}).isEnabled());
        }
        for(const width of [320,390,430]){
            await page.setViewportSize({width,height:844});
            assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+2),'mobile page must fit '+width+'px');
        }
        await page.getByRole('button',{name:'Completed jobs',exact:true}).click();
        const jobCards=page.locator('#view-jobs .job-history-card');
        await jobCards.first().waitFor();
        assert.equal(await jobCards.count(),7);
        assert.equal(await page.locator('#view-jobs .job-history-table').isVisible(),false);
        assert.match(await jobCards.filter({hasText:'mrjrask/apex'}).innerText(),/Failed/);
        assert.match(await jobCards.first().innerText(),/0m 42s/);
        for(const width of [320,390,430]){
            await page.setViewportSize({width,height:844});
            assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+2),'job history fits '+width+'px');
            assert.ok(await jobCards.first().isVisible());
        }
        await page.setViewportSize({width:1440,height:900});
        assert.ok(await page.locator('#view-jobs .job-history-table').isVisible());
        assert.equal(await jobCards.first().isVisible(),false);
        assert.ok(await page.locator('.runner-table').isVisible());
        assert.equal(await page.locator('#mobile-runners').isVisible(),false);
        assert.deepEqual(errors,[]);
        console.log('Compact dashboard browser regression passed');
    } finally {
        await browser.close();
    }
})().catch(error=>{console.error(error);process.exitCode=1});
