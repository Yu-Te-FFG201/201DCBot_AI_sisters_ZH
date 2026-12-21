'use strict';
const $=id=>document.getElementById(id);
let table='',category='',page=1,state=null,serial=0;
// Remove the obsolete login value left by earlier versions of this page.
try{sessionStorage.removeItem('i401-memory-token');}catch{}
const labels={guild_id:'伺服器',user_id:'使用者',channel_id:'頻道',source_channel_id:'來源頻道',fact:'記憶內容',saved_at:'儲存時間',expires_at:'到期時間',history:'對話內容',priority:'優先級',reason:'原因',pinned:'固定保留',reviewed_at:'評估時間',title:'事件標題',event_date:'場次日期',event_time:'安排時間',place:'地點',status:'狀態',notes:'備註',score:'好感度',credit:'升分累積',proposed_delta:'模型建議訊號',outcome:'處理結果',score_before:'原分數',score_after:'新分數',credit_after:'累積進度',delta:'變動',updated_at:'更新時間',changed_at:'變動時間',recorded_at:'接觸時間',observed_at:'觀察時間',traits:'長期性格',offsets:'當時寫入的偏移',revision:'版本',evidence:'依據',episode_outcome:'接話結果',episode_reply_id:'接話訊息 ID',source_message_id:'來源訊息 ID',is_current:'目前對話',consumed:'已採用',input_tokens:'輸入 token',total_tokens:'總 token',started_at:'請求時間',proactive:'主動接話類型',changes:'更新內容'};
const times=new Set(['saved_at','expires_at','reviewed_at','updated_at','changed_at','recorded_at','observed_at','started_at']);
Object.assign(labels,{topic:'經歷主題',summary:'經歷摘要',participants:'參與者 ID',experience_id:'共同經歷 ID',
 notice:'錯誤通知（非正常回答）',question_id:'原始問題 ID',display_message_id:'實際來源訊息 ID',kind:'來源類型',
 is_bot:'是否為 Bot 原話',author_id:'來源發話者',created_at:'建立時間'});
Object.assign(labels,{target:'情緒對象（暫定）',intent:'互動意圖（暫定）',response_hint:'後續回應參考',steps:'有來源的互動片段'});
Object.assign(labels,{starter:'上次實際起頭人',opened_at:'實際起頭時間'});
times.add('opened_at');
times.add('created_at');
Object.assign(labels,{quote:'真人原話',eligibility:'整理依據',candidate_id:'候選代號',
 round_key:'不同對話輪',source_channels:'來源權限依賴',fact_hash:'忘記內容的雜湊',
 term_hashes:'相似內容的雜湊標記',blocked_at:'忘記界線時間'});
times.add('blocked_at');
Object.assign(labels,{valence:'愉悅度 V',arousal:'喚起度 A',valence_before:'事件前愉悅度',
 arousal_before:'事件前喚起度',emotion:'瞬間情緒',cause:'情緒原因',intensity:'情緒強度',
 reply_id:'實際回覆 ID'});
function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=String(text);if(cls)e.className=cls;return e;}
function date(v){return v==null?'無期限／無紀錄':new Date(Number(v)*1000).toLocaleString('zh-TW',{hour12:false});}
function name(id){return state?.entities?.[id]||state?.names?.[id]||id;}
function message(error){$('error').textContent=error||'';}
function options(id,items){const select=$(id),old=select.value;while(select.options.length>1)select.remove(1);for(const [value,label] of items){const o=el('option',label);o.value=value;select.append(o);}select.value=old;}
function filters(){return {guild:$('guild').value,user:$('user').value};}
function syncURL(push=false){
 const url=new URL(location.href);
 url.searchParams.set('bot',$('bot').value);
 for(const [key,value] of [['category',category],['table',table]]){
  if(value)url.searchParams.set(key,value);else url.searchParams.delete(key);
 }
 if(url.href!==location.href)history[push?'pushState':'replaceState'](null,'',url);
}
function navigate(nextCategory='',nextTable=''){
 category=nextCategory;table=nextTable;page=1;$('search').value='';syncURL(true);load();
}
function navButton(label,action,active=false){
 const b=el('button',label,active?'active':'');b.type='button';b.onclick=action;
 if(active)b.setAttribute('aria-current','page');return b;
}
function renderNavigation(data){
 const group=data.categories.find(x=>x.key===category);
 const item=data.catalog.find(x=>x.table===table);
 const nav=$('catalog');nav.replaceChildren(navButton('所有分類',()=>navigate(),!category));
 for(const c of data.categories){
  const b=navButton(c.label,()=>navigate(c.key),c.key===category&&!table);
  b.append(el('span',c.tables.length+' 項'));nav.append(b);
  if(c.key===category){
   const children=el('div',undefined,'catalog-children');
   for(const key of c.tables){const row=data.catalog.find(x=>x.table===key);if(!row)continue;
    const child=navButton(row.label,()=>navigate(c.key,key),key===table);
    child.append(el('span',row.count));children.append(child);
   }nav.append(children);
  }
 }
 const crumbs=$('breadcrumbs');crumbs.replaceChildren(navButton('所有分類',()=>navigate(),!category));
 if(group){crumbs.append(el('span','›'));crumbs.append(navButton(group.label,()=>navigate(group.key),!table));}
 if(item){crumbs.append(el('span','›'));const current=el('span',item.label);current.setAttribute('aria-current','page');crumbs.append(current);}
 $('browse-panel').hidden=Boolean(table);$('record-panel').hidden=!table;
 if(table)return;
 $('browse-title').textContent=group?.label||'所有分類';
 $('browse-description').textContent=group?.description||'先選大分類，再點進資料項目查看紀錄。';
 $('browse-count').textContent=group?group.tables.length+' 個資料項目':data.categories.length+' 個大分類';
 const cards=$('browse-cards');cards.replaceChildren();
 const entries=group?group.tables.map(key=>data.catalog.find(x=>x.table===key)).filter(Boolean):data.categories;
 for(const entry of entries){
  const card=el('button',undefined,'category-card');card.type='button';
  card.append(el('strong',entry.label));
  if(!group)card.append(el('span',entry.description,'card-description'));
  card.append(el('span',group?entry.count+' 筆紀錄 · 查看 →':entry.tables.length+' 個資料項目 · 進入 →','card-meta'));
  card.onclick=()=>group?navigate(group.key,entry.table):navigate(entry.key);cards.append(card);
 }
}
async function load(){
 const seq=++serial;message('');$('workspace').setAttribute('aria-busy','true');
 try{
  const response=await fetch('/api/memory?'+new URLSearchParams({bot:$('bot').value,table,page,q:$('search').value,...filters()}),{cache:'no-store'});
  const data=await response.json();if(seq!==serial)return;
  if(data.bot&&data.bots){
   const selector=$('bot');
   selector.replaceChildren(...data.bots.map(bot=>{
    const option=el('option',bot.name+'（'+bot.role+'）');option.value=bot.key;return option;
   }));
   selector.value=data.bot.key;
   $('role-heading').textContent=data.bot.name+' / MEMORY INSPECTOR';
   document.title=data.bot.name+' · 記憶檢查室';
  }
  if(!response.ok)throw Error(data.error||'讀取失敗');
  state=data;page=data.page||1;
  if(table)category=data.catalog.find(x=>x.table===table)?.category||'';
  else if(!data.categories.some(x=>x.key===category))category='';
  syncURL();
  const guilds=new Set(data.members.map(m=>m.guild_id));for(const r of data.rows||[])if(r.guild_id)guilds.add(r.guild_id);
  options('guild',[...guilds].map(id=>[id,name(id)]));
  options('user',data.members.filter(m=>!$('guild').value||m.guild_id===$('guild').value).map(m=>[m.user_id,name(m.user_id)]).filter((v,i,a)=>a.findIndex(x=>x[0]===v[0])===i));
  $('updated').textContent='記憶資料讀取時間：'+new Date().toLocaleString('zh-TW')+' · 心情圖獨立即時更新';
  renderNavigation(data);
  $('relationships').replaceChildren();for(const m of data.members.filter(m=>(!$('guild').value||m.guild_id===$('guild').value)&&(!$('user').value||m.user_id===$('user').value))){const tr=el('tr'),td=el('td'),b=el('button',name(m.user_id));b.onclick=()=>{$('user').value=m.user_id;page=1;load();};td.append(b,el('small',m.user_id));tr.append(td,el('td',m.score+' / 100'),el('td',m.exchanges),el('td',date(m.last_contact)));$('relationships').append(tr);}
  if(!table)return;
  const shared=(data.shared_catalog&&['chat_assets','chat_asset_meanings'].includes(table))||(data.shared_people&&table==='chat_person_identities');
  $('title').textContent=(data.catalog.find(x=>x.table===table)?.label||table)+(shared?'（'+data.bots.map(bot=>bot.name).join('／')+' 共用）':'');$('count').textContent=data.count+' 筆';
  $('filter-note').textContent=data.unsupported_filters.length?'此分類沒有 '+data.unsupported_filters.join('、')+' 欄位，該條件不適用。':'';
  $('records').replaceChildren();if(!data.rows.length)$('records').append(el('p','此條件下沒有紀錄。','muted'));
  for(const [i,row] of data.rows.entries()){const article=el('article');article.append(el('h3','紀錄 '+((page-1)*25+i+1)));const dl=el('dl');for(const key of data.columns){dl.append(el('dt',labels[key]||key));const dd=el('dd');renderValue(dd,key,row[key]);dl.append(dd);}article.append(dl);if(table==='chat_memories')renderReview(article,row,data);$('records').append(article);}
  const pages=Math.max(1,Math.ceil(data.count/25));$('page').textContent=page+' / '+pages+' 頁';$('prev').disabled=page<=1;$('next').disabled=page>=pages;
 }catch(e){if(seq===serial){
  state=null;
  for(const id of ['relationships','records','catalog','browse-cards','breadcrumbs','browse-count','count','page','updated'])$(id).replaceChildren();
  $('record-panel').hidden=true;$('browse-panel').hidden=true;
  message(e.message);
 }}
 finally{if(seq===serial)$('workspace').setAttribute('aria-busy','false');}
}
function renderReview(article,row,data){
 const review=row.review;if(!review)return;
 const statuses={pending:'待審核',doubtful:'存疑',trusted:'可信',rejected:'不可信'};
 const block=el('div',undefined,'review');
 block.append(el('strong',`${statuses[review.status]} · 證據分數 ${review.score} / 100`),el('p',review.basis));
 if(review.note)block.append(el('p','管理者註解：'+review.note));
 if(data.review_enabled){
  const select=el('select');select.setAttribute('aria-label','人工裁決');
  for(const [value,label] of Object.entries({...statuses,automatic:'恢復 AI 自動判斷'})){
   const option=el('option',label);option.value=value;select.append(option);
  }
  select.value=review.status;
  const note=el('input');note.placeholder='管理者註解';note.maxLength=500;note.value=review.note;
  const password=el('input');password.type='password';password.placeholder='管理者金鑰';password.autocomplete='off';
  const button=el('button','儲存裁決');button.onclick=async()=>{
   const token=password.value;if(!token){message('請輸入管理者金鑰');return;}
   password.value='';
   button.disabled=true;
   try{
    const response=await fetch('/api/memory/review',{method:'POST',headers:{'Content-Type':'application/json','X-Memory-Admin':token},body:JSON.stringify({bot:data.bot.key,guild_id:row.guild_id,user_id:row.user_id,fact:row.fact,status:select.value,note:note.value})});
    const result=await response.json();if(!response.ok)throw Error(result.error||'裁決失敗');load();
   }catch(e){message(e.message);}finally{button.disabled=false;}
  };block.append(select,note,password,button);
 } else block.append(el('small','管理裁決功能需設定 MEMORY_ADMIN_TOKEN。'));
 article.append(block);
}
function renderValue(dd,key,value){
 if(value==null){dd.textContent='—';return;}
 if(times.has(key)){dd.textContent=date(value);if(key==='expires_at'&&Number(value)*1000<Date.now())dd.append(el('small','（已到期，等待清理）'));return;}
 if(key==='offsets'){dd.append(el('small','這是寫入時的原始值；實際偏移會按經過時間每 10 分鐘衰減一半。'));}
 if(key==='history'){
  try{const turns=JSON.parse(value);const details=el('details'),summary=el('summary','展開完整對話（'+turns.length+' 段）');details.append(summary);for(const turn of turns){const block=el('div',undefined,'turn');block.append(el('b',turn.role==='model'?(state?.bot?.name||'機器人'):turn.role==='user'?'使用者':turn.role));for(const ref of turn.asset_refs||[]){block.append(el('small','貼圖來源：'+ref.kind+' #'+ref.id));}for(const part of turn.parts||[]){if(typeof part.text==='string')block.append(el('p',part.text));else block.append(el('p','[非文字資料]'));}if(turn.source_channel_id)block.append(el('small','來源：'+name(turn.source_channel_id)+' · '+turn.source_channel_id));details.append(block);}dd.append(details);return;}catch{}
 }
 if(typeof value==='string'&&['traits','offsets','changes'].includes(key)){try{dd.append(el('pre',JSON.stringify(JSON.parse(value),null,2)));return;}catch{}}
 dd.append(document.createTextNode(String(value)));if(['user_id','guild_id','channel_id','source_channel_id'].includes(key)&&name(value)!==value)dd.append(el('small',' · '+name(value)));
}
$('search-form').onsubmit=e=>{e.preventDefault();page=1;load();};
$('guild').onchange=()=>{$('user').value='';page=1;load();};$('user').onchange=()=>{page=1;load();};
$('refresh').onclick=()=>load();$('prev').onclick=()=>{page--;load();};$('next').onclick=()=>{page++;load();};
function readLocation(){
 const params=new URLSearchParams(location.search),bot=params.get('bot');
 $('bot').value=['i401','u2501'].includes(bot)?bot:'i401';
 category=params.get('category')||'';table=params.get('table')||'';
}
readLocation();
window.addEventListener('popstate',()=>{readLocation();page=1;$('search').value='';load();});
$('bot').onchange=()=>{
 serial++;state=null;page=1;
 $('guild').value='';$('user').value='';$('search').value='';
 $('relationships').replaceChildren();$('records').replaceChildren();
 syncURL(true);load();
};
load();
