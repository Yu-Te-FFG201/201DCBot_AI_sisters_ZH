'use strict';
(() => {
    const $ = id => document.getElementById(id);
    const svgNS = 'http://www.w3.org/2000/svg';
    const guildSelect = $('mood-guild');
    const rangeSelect = $('mood-range');
    let data = null;
    let receivedAt = 0;
    let pending = null;
    let generation = 0;

    function svg(parent, tag, attrs, text) {
        const node = document.createElementNS(svgNS, tag);
        for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
        if (text !== undefined) node.textContent = text;
        parent.append(node);
        return node;
    }
    function format(value) {
        return (Math.abs(value) < .005 ? 0 : value).toFixed(2).replace(/^(?!-)/, '+');
    }
    function date(value, detailed = true) {
        return new Date(value * 1000).toLocaleString('zh-TW', detailed ?
            {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false} :
            {hour:'2-digit',minute:'2-digit',hour12:false});
    }
    function decay(value, elapsed, halfLife) {
        return value * 2 ** (-Math.max(0, elapsed) / halfLife);
    }
    function moodLabel(v, a) {
        if (Math.abs(v) < .12 && Math.abs(a) < .12) return '平常';
        if (v >= .12) return a >= .22 ? '興奮' : a <= -.22 ? '放鬆' : '心情愉快';
        if (v <= -.12) return a >= .22 ? '緊繃' : a <= -.22 ? '低落' : '有些不快';
        return a > 0 ? '活躍' : '平靜';
    }
    function current(now) {
        const saved = data.saved;
        if (!saved) return {v:0, a:0, emotion:null, intensity:0};
        const age = now - saved.updated_at;
        const intensity = decay(saved.intensity, age, data.emotion_half_life);
        return {
            v:decay(saved.valence, age, data.valence_half_life),
            a:decay(saved.arousal, age, data.arousal_half_life),
            emotion:intensity >= .1 ? saved.emotion : null, intensity
        };
    }
    function selectedChannel(event) {
        const id = event.source_channel_id;
        return data.channel_names?.[id] || id;
    }

    function drawCircumplex(v, a) {
        const chart = $('mood-circumplex');
        chart.replaceChildren();
        const cx = 180, cy = 154, r = 112;
        const point = (v, a) => [cx + r*v, cy - r*a];
        svg(chart,'rect',{x:cx-r,y:cy-r,width:r*2,height:r*2,rx:4,class:'mood-grid'});
        for (const value of [.5, 1]) svg(chart,'circle',{cx,cy,r:r*value,class:'mood-grid','stroke-dasharray':'3 5'});
        svg(chart,'line',{x1:cx-r,x2:cx+r,y1:cy,y2:cy,class:'mood-axis'});
        svg(chart,'line',{x1:cx,x2:cx,y1:cy-r,y2:cy+r,class:'mood-axis'});
        [[20,cy,'不快','start'],[340,cy,'愉快','end'],[cx,21,'高喚起','middle'],
         [cx,292,'低喚起','middle'],[77,32,'緊張','middle'],[283,32,'興奮','middle'],
         [77,279,'低落','middle'],[283,279,'放鬆','middle']].forEach(([x,y,text,anchor]) =>
            svg(chart,'text',{x,y,'text-anchor':anchor,'dominant-baseline':'middle'},text));
        svg(chart,'text',{x:cx+6,y:cy+17,class:'chart-muted'},'0');
        const recent = data.history.slice(-24);
        const trail = recent.flatMap(e => [point(e.valence_before,e.arousal_before),point(e.valence,e.arousal)]);
        if (trail.length) {
            trail.push(point(v,a));
            svg(chart,'polyline',{points:trail.map(p=>p.join(',')).join(' '),class:'mood-trace'});
        }
        const [x,y] = point(v,a);
        svg(chart,'circle',{cx:x,cy:y,r:7,class:'mood-marker'});
        chart.setAttribute('aria-label','目前愉悅度 '+format(v)+'，喚起度 '+format(a)+'。');
    }

    function drawTimeline(now, v, a) {
        const chart = $('mood-timeline');
        chart.replaceChildren();
        const width=Math.max(260,chart.clientWidth);
        const height=width<410?245:310;
        chart.setAttribute('viewBox','0 0 '+width+' '+height);
        const left=38, right=width-14, top=22, bottom=height-43;
        const events=data.history;
        const start=data.truncated && events.length ? events[0].recorded_at : data.start;
        const finish=Math.max(start+1, now);
        const x=t=>left+(right-left)*(t-start)/(finish-start);
        const y=n=>top+(bottom-top)*(1-n)/2;
        for (const value of [-1,-.5,0,.5,1]) {
            svg(chart,'line',{x1:left,x2:right,y1:y(value),y2:y(value),class:value===0?'mood-axis':'mood-grid'});
            svg(chart,'text',{x:left-8,y:y(value),'text-anchor':'end','dominant-baseline':'middle',class:'chart-muted'},value);
        }
        const ticks=width<450?2:4;
        for (let index=0; index<=ticks; index++) {
            const at=start+(finish-start)*index/ticks;
            svg(chart,'line',{x1:x(at),x2:x(at),y1:top,y2:bottom,class:'mood-grid','stroke-dasharray':'2 5'});
            svg(chart,'text',{x:x(at),y:height-20,'text-anchor':index===0?'start':index===ticks?'end':'middle',class:'chart-muted'},
                date(at,finish-start>DAY_SECONDS));
        }
        const anchor=data.anchor;
        const first=events[0];
        let t=start, previousV=0, previousA=0;
        if (anchor) {
            previousV=decay(anchor.valence,start-anchor.recorded_at,data.valence_half_life);
            previousA=decay(anchor.arousal,start-anchor.recorded_at,data.arousal_half_life);
        } else if (data.truncated && first) {
            previousV=first.valence_before;
            previousA=first.arousal_before;
        }
        const vPoints=[[x(start),y(previousV)]], aPoints=[[x(start),y(previousA)]];
        function segment(end) {
            if (end<t) return;
            const steps=Math.max(1,Math.min(30,Math.ceil((end-t)/(finish-start)*140)));
            for(let i=1;i<=steps;i++){
                const elapsed=(end-t)*i/steps;
                vPoints.push([x(t+elapsed),y(decay(previousV,elapsed,data.valence_half_life))]);
                aPoints.push([x(t+elapsed),y(decay(previousA,elapsed,data.arousal_half_life))]);
            }
        }
        for (const e of events) {
            segment(e.recorded_at);
            const at=x(e.recorded_at);
            vPoints.push([at,y(e.valence_before)],[at,y(e.valence)]);
            aPoints.push([at,y(e.arousal_before)],[at,y(e.arousal)]);
            t=e.recorded_at; previousV=e.valence; previousA=e.arousal;
        }
        segment(finish);
        vPoints.push([right,y(v)]); aPoints.push([right,y(a)]);
        svg(chart,'polyline',{points:vPoints.map(p=>p.join(',')).join(' '),class:'mood-path-v'});
        svg(chart,'polyline',{points:aPoints.map(p=>p.join(',')).join(' '),class:'mood-path-a'});
        svg(chart,'circle',{cx:right,cy:y(v),r:4,fill:'#88e0ca'});
        svg(chart,'circle',{cx:right,cy:y(a),r:4,fill:'#f4bb7b'});
        $('mood-window').textContent=data.truncated?'最新 '+events.length+' 筆事件':'';
        chart.setAttribute('aria-label','歷史區間 '+date(start)+' 至 '+date(finish)+'，共 '+events.length+' 筆心情事件。');
    }
    const DAY_SECONDS=86400;
    function renderLive() {
        if (!data || document.hidden) return;
        const now=data.now+(performance.now()-receivedAt)/1000;
        const state=current(now);
        $('mood-label').textContent=moodLabel(state.v,state.a);
        $('mood-v').textContent=format(state.v);
        $('mood-a').textContent=format(state.a);
        $('mood-emotion').textContent=state.emotion ? data.emotions[state.emotion] : '—';
        $('mood-cause').textContent=state.emotion ? data.causes[data.saved.cause]+' · '+Math.round(state.intensity*100)+'%' : '無活躍瞬間情緒';
        $('mood-last').textContent=data.saved ? '上次事件 '+date(data.saved.updated_at) : '尚無心情事件';
        drawCircumplex(state.v,state.a);
        drawTimeline(now,state.v,state.a);
    }
    function renderEvents() {
        const body=$('mood-events');
        body.replaceChildren();
        $('mood-event-count').textContent='（'+data.history.length+' 筆）';
        for (const event of data.history.slice(-12).reverse()) {
            const tr=document.createElement('tr');
            for (const [label,value] of [['時間',date(event.recorded_at)],['自身感受',event.emotion_label],
                ['事件原因',event.cause_label],['愉悅度',format(event.valence_before)+' → '+format(event.valence)],
                ['喚起度',format(event.arousal_before)+' → '+format(event.arousal)],['來源頻道',selectedChannel(event)]]) {
                const td=document.createElement('td');td.textContent=value;td.dataset.label=label;tr.append(td);
            }
            body.append(tr);
        }
        if (!data.history.length) {
            const tr=document.createElement('tr'), td=document.createElement('td');
            td.colSpan=6; td.className='muted'; td.textContent='這段時間沒有新的心情事件。';tr.append(td);body.append(tr);
        }
        $('mood-decay').textContent='瞬間情緒 '+data.emotion_half_life/60+' 分鐘、愉悅度 '+data.valence_half_life/60+
            ' 分鐘、喚起度 '+data.arousal_half_life/60+' 分鐘減半。歷史線包含事件之間計算出的自然衰減；完整紀錄可在「性格、語氣與心情」分類查看。';
    }
    function clear() {
        data=null;
        $('mood-content').hidden=true;
        $('mood-error').hidden=true;
        $('mood-live').textContent='連線中';
    }
    async function loadMood(reset=false) {
        if (pending && !reset) return;
        if (pending) pending.abort();
        const controller=new AbortController();
        pending=controller;
        const seq=++generation;
        if (reset) clear();
        const role=$('bot').value;
        const guild=guildSelect.value;
        try {
            const response=await fetch('/api/memory/mood?'+new URLSearchParams(
                {bot:role,guild,hours:rangeSelect.value}),{cache:'no-store',signal:controller.signal});
            const result=await response.json();
            if (seq!==generation) return;
            if (!response.ok) throw new Error(result.error||'讀取心情失敗');
            data=result; receivedAt=performance.now();
            guildSelect.replaceChildren();
            for (const id of data.guild_ids) {
                const option=document.createElement('option');
                option.value=id;option.textContent=data.guild_names[id]||id;guildSelect.append(option);
            }
            if (data.guild_id) guildSelect.value=data.guild_id;
            guildSelect.disabled=!data.guild_ids.length;
            $('mood-title').textContent=data.bot.name+' · 當下心情';
            $('mood-content').hidden=false;
            $('mood-error').hidden=true;
            $('mood-live').textContent='即時同步 · '+date(data.now,false);
            renderEvents();
            renderLive();
        } catch (error) {
            if (seq!==generation || error.name==='AbortError') return;
            $('mood-live').textContent='同步中斷';
            $('mood-error').textContent=error.message;
            $('mood-error').hidden=false;
        } finally {
            if (seq===generation) pending=null;
        }
    }
    $('bot').addEventListener('change',()=>{guildSelect.replaceChildren();loadMood(true);});
    $('guild').addEventListener('change',()=>{
        guildSelect.value=$('guild').value;
        loadMood(true);
    });
    guildSelect.addEventListener('change',()=>loadMood(true));
    rangeSelect.addEventListener('change',()=>loadMood(true));
    $('refresh').addEventListener('click',()=>loadMood(true));
    window.addEventListener('popstate',()=>{guildSelect.replaceChildren();loadMood(true);});
    document.addEventListener('visibilitychange',()=>{if(!document.hidden)loadMood();});
    setInterval(()=>{if(!document.hidden)loadMood();},10000);
    setInterval(renderLive,1000);
    loadMood();
})();
