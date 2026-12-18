"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem('panel');
if (location.hash) {
  history.replaceState(null, '', '/');
  sessionStorage.setItem('panel', token);
}
let current, qrVersion, timer, serial=0, settingsKey=null;
const text = (id,v) => $(id).textContent = v;
const show = (id,yes) => $(id).hidden = !yes;
const when = t => new Date(t*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false});
const countField = value => value==='unlimited'||value==null?'':value;
const countLimit = id => $(id).value.trim()||'unlimited';
const countLabel = value => countField(value)||'不限';
function leverageText(row,source){
  const value=row.leverage!=null?row.leverage+' 倍':
    row.margin_leverage!=null?'杠杆待核实，保证金按 '+row.margin_leverage+' 倍估算':'杠杆待核实';
  const cap=row.product_max_leverage!=null?
    '合约规格上限 '+row.product_max_leverage+' 倍，估算倍数还须按持仓、委托和风险档位核定':'';
  return [value,source,cap].filter(Boolean).join(' · ');
}
const rules = () => ({anonymous_followups:$('a-anonymous').value,reuse_labels:$('a-reuse').checked,max_strategies:countLimit('a-count'),symbols:$('symbols').value,leverage:$('leverage').value,
  ...($('fixedLoss').checked?{sizing:'fixed_loss',loss_usdt:$('lossUSDT').value.trim()}:
      $('signalSize').checked?{sizing:'signal'}:{percent:$('percent').value})});
function showSizing(e,ai){
  const fixed=$('fixedLoss').checked, saved=e.signal_rules;
  show('lossOption',!!e.fixed_loss_supported);
  show('lossSettings',fixed);
  show('percentHint',!fixed);
  show('signalSizeOption',!fixed&&ai.enabled&&saved?.percent===null);
  $('fixedLoss').disabled=e.armed||!!saved?.loss_usdt;
  $('lossUSDT').disabled=e.armed||!fixed;
  $('percent').disabled=e.armed||fixed||$('signalSize').checked;
}
function showRules(e,ai){
  const saved=e.signal_rules, active=e.armed?e.rules:saved;
  const allowSignal=!!(ai.enabled&&saved&&saved.percent===null&&!saved.loss_usdt);
  show('savedRules',!!saved);
  if(saved){
    const sizing=saved.loss_usdt?'单笔止损预算上限 '+saved.loss_usdt+' USDT':
      saved.percent===null?'仓位按信号原文':'每笔最多 '+saved.percent+'%';
    text('savedRules','服务器规则 · '+saved.symbols.join(', ')+' · 最高 '+saved.leverage+' 倍 · '+sizing);
  }
  const key=JSON.stringify([e.armed,active,allowSignal]);
  if(settingsKey!==key){
    settingsKey=key;
    $('a-count').value=countField(active?.max_strategies);
    $('a-anonymous').value=active?.anonymous_followups||'deny';
    $('a-reuse').checked=!!active?.reuse_labels;
    $('fixedLoss').checked=!!active?.loss_usdt;
    $('lossUSDT').value=active?.loss_usdt??'';
    if(active){
      $('symbols').value=active.symbols.join(',');
      $('leverage').value=active.leverage;
      $('percent').value=active.percent??'';
    }
    $('signalSize').checked=allowSignal&&active.percent===null&&!active.loss_usdt;
  }
  for(const id of ['a-count','a-anonymous','a-reuse','symbols','signalSize','leverage','trust','confirm'])$(id).disabled=e.armed;
  const lev=e.entry_defaults?.leverage;
  text('leverageLabel',lev?'本地默认杠杆 ×':'杠杆上限 ×');
  if(lev){
    $('leverage').value=lev;
    $('leverage').disabled=true;
  }
  text('entryDefaults',lev?
    `A 群单策略模式且账户无其他策略时首仓前不查询持仓，多策略模式按实时仓单核对合约敞口，按分仓＋全仓 ${lev} 倍估算，不修改交易所设置。未写杠杆按默认值，明确写了其他倍数则跳过。已有仓位可能叠加。成交后核实设置，发现不符只暂停该笔策略，不会自动平仓。`:
    '当前服务仍按原有规则检查持仓设置。');
  showSizing(e,ai);
}
function notify(msg,error=false){
  clearTimeout(timer);
  text('result',msg);
  $('result').classList.toggle('bad',error);
  show('result',true);
  timer=setTimeout(()=>show('result',false),error ? 12000 : 5000);
}
async function request(path,body){
  const options={headers:{Authorization:'Bearer '+token},cache:'no-store'};
  if (body) {
    options.method='POST';
    options.body=JSON.stringify(body);
    options.headers['Content-Type']='application/json';
  }
  const r=await fetch(path,options);
  if(r.status===401 || r.status===403){
    show('auth',true);show('dashboard',false);
    throw new Error('需要终端私密链接');
  }
  const data=await r.json();
  if(!r.ok)throw new Error(data.error || '连接异常，请重试');
  return data;
}
function items(id,rows,empty,render){
  const key=JSON.stringify(rows);
  if($(id)._data===key)return;
  $(id)._data=key;
  $(id).replaceChildren();
  if(!rows.length)text(id,empty);
  for(const row of rows){
    const node=document.createElement('div');
    node.className='item';
    render(row,(tag,value)=>{
      const el=document.createElement(tag);
      el.textContent=value;node.append(el);return el;
    });
    $(id).append(node);
  }
}
const aiReady = (a,peer) => a.enabled && a.configured && (a.groups?.[peer]?.running ?? a.running);
function showAI(d){
  const a=d.ai, e=d.engine;
  text('model',a.model);
  text('endpoint',a.base_url+' · CloudUV');
  const anyReady=d.source.groups.some(g=>aiReady(a,g.peer));
  text('aiState',anyReady&&!a.running?'部分群未就绪':aiReady(a)?(e.any_live?'自动实盘':e.signal_rules&&!e.current&&!e.problem?'A 群自动试算':'仅分析'):'未就绪');
  text('aiHint',e.resume_pending?'正在核对上次实盘授权，恢复前的消息不会下单。':
    !anyReady?'请验证 AI 配置。AI 未就绪时无法开启跟单。':
    !a.running?'部分群的解析线程已停止，请查看下方分群状态。':
    !e.any_live?'A 群根据授权分析，空闲时可试算。B 群实盘关闭时不发送消息。':
    '实盘开启后，校验通过的新信号会自动执行。模型出错或消息存在歧义时跳过。');
  $('ai-config').disabled=!!(e.armed||e.resume_pending||e.current);
  $('ai-preview').disabled=!anyReady;
  const backlog=Object.entries(a.groups||{}).map(([peer,g])=>groupName(peer)+(g.running?' 等待 '+g.queued+' 条':' 解析线程已停'));
  if(a.ready_results)backlog.push('已解析待处理 '+a.ready_results+' 条');
  if(e.heartbeat_age!=null)backlog.push('执行线程心跳 '+e.heartbeat_age+' 秒前');
  text('queue-stats',backlog.join(' · '));
  const lines=[];
  for(const g of d.source.groups){
    const rows=a.logs.filter(r=>r.peer===g.peer);
    const opens=rows.filter(r=>['波段开仓','市价开仓','限价开仓'].includes(r.tool));
    const count=decision=>rows.filter(r=>r.decision===decision).length;
    lines.push(groupName(g.peer)+' '+rows.length+' 条 · 识别开仓 '+opens.length+
      ' · 模型服务失败 '+rows.filter(r=>r.tool==='模型服务').length+
      ' · 跳过 '+count('跳过')+' · 拦截 '+count('拦截')+' · 待核对 '+count('待核对'));
  }
  text('quality','最近 '+a.logs.length+' 条处理记录（分类可重叠）\n'+lines.join('\n'));
  items('aiHistory',a.logs,'暂无 AI 分析记录',(row,add)=>{
    add('small',groupName(row.peer)+' · '+when(row.ts)+' · #'+row.mid);
    add('strong',row.tool+' · '+row.decision);
    add('p',row.detail);
    const times=[['接收',row.receive_ms],['排队',row.queue_ms],['模型',row.model_ms],['处理',row.execute_ms],['总计',row.total_ms]];
    const timing=times.filter(([,ms])=>Number.isFinite(ms)).map(([name,ms])=>name+' '+(ms/1000).toFixed(2)+' 秒');
    if(timing.length)add('small',timing.join(' · '));
    if(row.model_trace)add('small','任务 '+(row.task_id||'–')+' · '+row.model_trace);
  });
}
async function refresh(){
  const seq=++serial;
  if(!token){show('auth',true);text('connect','需要授权');return;}
  try{
    const d=await request('/status');
    if(seq!==serial)return;
    current=d;
    const s=d.source,e=d.engine,r=e.current;
    show('dashboard',true);show('auth',false);showAI(d);
    text('connect','服务器在线 · '+when(d.ts).split(' ').pop());
    document.body.classList.toggle('active',e.any_live||e.runs.some(r=>r.manual&&!r.review));
    const modes=[];
    if(e.armed)modes.push('A 群实盘');
    if(d.swing.armed)modes.push('B 群实盘');
    if(e.runs.some(r=>r.manual&&!r.review))modes.push('测试仓监管中');
    if(e.resume_pending||d.swing.pending)modes.push('等待恢复');
    text('mode',modes.join(' · ')||'实盘已关闭');
    text('stop',e.runs.some(r=>r.manual&&!r.review)?'停止含单笔保护在内的全部管理':e.resume_pending||d.swing.pending?'取消自动恢复':'停止实盘跟单');
    text('group',s.group);text('peer',s.peer+(s.account?' · 账号 '+s.account:''));
    text('sourceStatus',s.connected?'采集中':s.session?'已授权':'未连接');
    text('message',s.message);
    const warnings=[e.problem?'账户告警 · '+e.problem:'',e.resume_note];
    for(const g of s.groups){
      if(e.group_problems?.[g.peer])warnings.push(groupName(g.peer)+' 授权异常，暂停该群新增风险。');
    }
    if(e.armed&&e.add_mode===null&&!e.rules?.loss_usdt)warnings.push('A 群沿用旧授权，只开首仓。重新开启本群后，新信号可提前挂补仓计划。');
    if(d.swing.armed&&d.swing.add_mode===null&&d.swing.config?.manual_add)warnings.push('B 群沿用旧授权，只开首仓。重新开启本群后，新信号可提前挂补仓计划。');
    if(e.recovery_count)warnings.push(e.recovery_count+' 条原策略等待逐仓核验。');
    if(e.heartbeat_age>=90)warnings.push('执行线程心跳超时，请检查服务和交易所仓单。');
    for(const r of e.runs.filter(r=>r.review&&!r.recovery_pending)){
      warnings.push(groupName(r.peer)+' '+r.body.symbol+' #'+r.event.message_id+' 待核对，已停管并停止轮询。请在交易所确认余仓和保护。');
    }
    if((e.armed&&!s.groups[0].connected)||(d.swing.armed&&!s.groups[1].connected)) warnings.push('已授权的群连接中断，请核对未完成策略。');
    for(const r of e.runs.filter(r=>!r.review)){
      const o=r.observation;
      const id=groupName(r.peer)+' '+r.body.symbol+' #'+r.event.message_id;
      if(o?.shortfall)warnings.push(id+' 保护量与仓位不一致，最近回读持仓 '+o.size+'、止盈 '+o.tp+'、止损 '+o.sl+'。');
      else if(o&&!o.valid)warnings.push(id+' 暂无法核实保护量。');
      if(r.unresolved_child)warnings.push(id+' 有同向保护单归属待核。');
    }
    localAlert(warnings.filter(Boolean));
    const stream=e.stream;
    text('stream-status','交易所推送 · '+(stream?.detail||'使用 REST 轮询')+
      (stream?.enabled?' · 重连 '+stream.reconnects+' 次':'')+
      (stream?.connected&&stream.last_pong_age!=null?' · 心跳 '+stream.last_pong_age+' 秒前':''));
    text('alert',warnings.filter(Boolean).join(' '));
    show('alert',!!$('alert').textContent);
    show('resolve',!!e.problem&&!e.runs?.length);
    show('filebox',!s.session && !s.qr);
    show('login',['idle','paused','error'].includes(s.phase));
    text('login',s.session?'恢复采集':s.configured?'重新获取二维码':'导入并获取二维码');
    show('pause',!['idle','paused','error'].includes(s.phase));
    if(!s.qr){show('qr',false);$('qr').removeAttribute('src');qrVersion=0;}
    if (s.qr && qrVersion!==s.qr){
      const q=await request('/qr');
      if(seq!==serial)return;
      $('qr').src='data:image/svg+xml;base64,'+q.svg;
      show('qr',true);qrVersion=s.qr;
    }
    text('keyStatus',e.balance?'已验证读取':e.configured?'待重新验证':'未配置');
    text('total',e.balance?.total??'—');text('available',e.balance?.available??'—');
    text('stamp',e.balance?'USDT · '+when(e.balance.ts)+' 快照':'USDT');
    text('account',e.configured?'核对余额 / 更新密钥':'保存并读取余额');
    $('account').disabled=false;
    show('inspect',e.configured&&!e.any_live&&!e.resume_pending&&!d.swing.pending&&!r);
    showRules(e,d.ai);
    $('arm').disabled=!!(!aiReady(d.ai,s.peer) || !s.groups[0].connected || !e.balance || e.group_problems?.[s.peer] || e.runs.some(r=>r.peer===s.peer&&!r.review&&r.state!=='持仓中') || e.armed || e.resume_pending || e.problem);
    const resume=e.restored_at?'已于北京时间 '+when(e.restored_at)+' 自动恢复。':'已开启重启自动恢复。';
    text('hint',e.resume_pending?'可点击「取消自动恢复」撤销上次授权。':
      e.armed?(e.auto_resume?resume+'停止跟单或暂停采集将撤销授权。':'实盘已开启。'):
      !aiReady(d.ai,s.peer)?'请先验证 AI 配置。':!s.connected?'请先完成群聊连接。':!e.balance?'请先核对账户余额。':
      'auto_resume' in e?'本次授权会在服务重启后自动恢复。账户或授权异常会暂停恢复。旧仓逐笔核实，未决委托不会重发。':'每次开启都需要重新确认。');
    text('stage',r?.state || '暂无运行策略');
    text('detail',r?.detail || '当前没有程序跟踪的订单。实际持仓请以交易所为准。');
    show('run',!!r);
    text('run',r?JSON.stringify({消息:r.event.message_id,分仓编号:r.pz_link_id,当前第几笔:r.leg,累计成交币数:r.filled,杠杆:leverageText(r,r.leverage_source),订单号:r.order_id,委托:r.body},null,2):'');
    showGroups(d);
    items('order-steps',e.steps||[],'暂无新版本的委托状态变化',(row,add)=>{
      add('small',groupName(row.peer)+' · '+when(row.ts_ms/1000)+' · #'+row.mid+' · '+(row.symbol||''));
      add('strong',row.state+' · '+row.detail);
      const details=[];
      if(row.filled!=null)details.push('累计成交 '+row.filled+' 币');
      if(row.pz_link_id)details.push('分仓 '+row.pz_link_id);
      if(row.order_id)details.push('委托 '+row.order_id);
      if(row.trade_fees!=null)details.push('开平仓成交费 '+row.trade_fees+' USDT（不含资金费）'+(row.budget?' · 原风险预算 '+row.budget+' USDT':''));
      if(row.error_code!=null)details.push('错误码 '+row.error_code);
      if(details.length)add('small',details.join(' · '));
    });
    items('logs',e.logs,'暂无新信号处理记录',(a,add)=>{
      add('small',groupName(a.peer)+' · '+when(a.ts)+' · #'+a.mid+' · '+a.symbol);
      add('strong',a.status);add('p',a.detail);
    });
    items('messages',d.messages.filter(m=>m.peer===s.groups[Number($('group-view').value)].peer),'连接成功后，此处显示最近 30 条消息。',(m,add)=>{
      const label=m.intent?' · 意图为'+m.intent:(m.valid?' · 开仓字段完整':'');
      add('small',when(m.ts)+' · #'+m.mid+' · '+(m.origin==='live'?'实时':'历史')+(m.edited?' · 已编辑':'')+(m.identity?' · '+m.identity:'')+label);
      add('button',m.text||'（无文字）').onclick=()=>{
        $('preview-group').value=$('group-view').value;$('text').value=m.text;show('output',false);$('text').focus();
      };
    });
  }catch(err){
    text('connect','连接失败');
    $('arm').disabled=$('swing-arm').disabled=true;
    text('alert','无法确认运行状态，请检查 SSH 隧道。断开网页不会停止服务。');show('alert',true);
  }
}
async function act(id,body={},path=null){
  const button=$(id);
  if(button.dataset.busy)return;
  button.dataset.busy='1';
  try{
    const d=await request(path||'/'+id,body);
    if(id.includes('preview')){text('output',d.result);show('output',true);}
    else if(id==='check'){text('diagnosis',d.result);show('diagnosis',true);}
    else notify(d.result);
    if(id==='arm'){$('trust').checked=false;$('confirm').value='';}
  }catch(err){notify(err.message,true);}
  finally{delete button.dataset.busy;await refresh();}
}
$('login').onclick=async()=>{
  const f=$('file').files[0];
  try{
    if(f&&f.size>16384)throw Error();
    const config=f?JSON.parse(await f.text()):null;
    $('file').value='';
    await act('login',config?{config:{api_id:config.api_id,api_hash:config.api_hash}}:{});
  }catch{notify('无法读取文件，请选择 client-config.json',true);}
};
$('check').onclick=()=>{show('diagnosis',false);act('check',{symbol:$('symbol').value});};
$('account').onclick=()=>{
  show('diagnosis',false);
  const data=$('key').disabled?{}:{key:$('key').value.trim(),secret:$('secret').value.trim()};
  $('key').value='';$('secret').value='';
  act('account',data);
};
$('preview').onclick=()=>{show('output',false);preview(false);};
$('fixedLoss').onchange=$('signalSize').onchange=()=>showSizing(current.engine,current.ai);
$('stop').onclick=()=>act('stop');
$('pause').onclick=()=>act('pause');
$('arm').onclick=()=>act('arm',{...rules(),mode:'ai_auto',peer:current.source.peer,account:current.source.account,
  confirm:$('confirm').value,trust_group:$('trust').checked});
$('resolve').onclick=()=>{
  if(confirm('已在 EasiCoin 确认没有未决订单、持仓或保护单，并了解迟到订单的风险？'))act('resolve',{confirm:'已核对交易所'});
};
$('ai-config').onclick=()=>{
  const key=$('aiKey').value.trim();$('aiKey').value='';
  act('ai-config',{key,consent:$('aiConsent').checked});
};
$('ai-preview').onclick=()=>{show('output',false);preview(true);};
let localNotifications=false, activeWarnings=new Set();
function localAlert(rows){
  if(!localNotifications)return;
  if(rows.some(row=>!activeWarnings.has(row))){
    try{
      new Notification('SafeW 跟单需要核对',{body:'请打开本机管理面板查看最新状态。',tag:'safew-warning'});
    }catch{
      localNotifications=false;
      text('notify-local','浏览器不支持通知');
    }
  }
  activeWarnings=new Set(rows);
}
$('notify-local').onclick=async()=>{
  try{
    localNotifications=!localNotifications&&'Notification' in window&&await Notification.requestPermission()==='granted';
    activeWarnings.clear();
    text('notify-local',localNotifications?'关闭本页告警通知':'启用本页告警通知');
    if(!localNotifications&&window.Notification?.permission!=='granted')notify('请检查浏览器通知权限',true);
  }catch{notify('当前浏览器不支持通知',true);}
};
$('probe-symbol').oninput=()=>show('probe-result',false);
$('probe').onclick=async()=>{
  const symbol=$('probe-symbol').value.trim().toUpperCase();
  $('probe').disabled=true;
  $('probe-symbol').disabled=true;
  show('probe-result',true);
  text('probe-result','正在读取交易所设置…');
  try{
    const {result:r}=await request('/readiness',{symbol});
    const lines=[r.symbol+' · '+when(r.ts),'可用 '+r.available+' USDT · '+r.margin];
    for(const g of r.groups){
      lines.push('',g.group+' 群 · '+(g.issues.join(' · ')||'已授权'));
      for(const side of g.sides){
        const rule=side.blocked||leverageText(side,side.source);
        lines.push(side.side+'单 · '+rule+(side.other?' · 同向已有 '+side.other+' 仓':''));
      }
    }
    text('probe-result',lines.join('\n'));
  }catch(err){text('probe-result',err.message);}
  finally{$('probe').disabled=false;$('probe-symbol').disabled=false;}
};
async function poll(){await refresh();setTimeout(poll,2500);}
function groupName(peer){return peer===current.source.peer?'A 群':'B 群';}
let savedB=null;
function clearSwingConsent(){
  $('b-confirm').value='';
  $('b-trust').checked=false;
}
function showGroups(d){
  const {source:s,swing:b,engine:e}=d;
  const g=s.groups[1];
  const busy=e.any_live||b.pending||e.resume_pending||!!e.current;
  $('key').disabled=$('secret').disabled=!!busy;
  if(busy){$('key').value=$('secret').value='';text('account','只读核对余额');}
  $('ai-config').disabled=!!busy;
  const bruns=e.runs.filter(r=>r.peer===g.peer);
  const configuredBusy=b.armed||b.pending||bruns.some(r=>!r.manual&&!r.review);
  $('swing-config').disabled=!!configuredBusy;
  const ai=aiReady(d.ai,g.peer);
  const aIssue=e.group_problems?.[s.peer], bIssue=e.group_problems?.[g.peer];
  text('a-scope',aIssue?'A 群待核对 · '+aIssue:'A 群跟踪 '+e.runs.filter(r=>r.peer===s.peer&&!r.review).length+' 条');
  text('swing-status',bIssue?'待核对':b.armed?'实盘':b.pending?'等待恢复':g.connected?'仅采集':'未连接');
  text('swing-summary',g.title+' · '+g.peer+' · 跟踪 '+bruns.filter(r=>!r.review).length+' 条');
  const reason=e.problem?'账户存在告警':bIssue?'B 群待核对 · '+bIssue:!b.config?b.problem||'请先选择发布者并保存 B 群规则。':
    !g.connected?'等待该群连接':!ai?'等待 AI 就绪':!e.configured?'请先连接合约账户':
    !b.armed&&bruns.some(r=>!r.review&&r.state!=='持仓中')?'本群有待确认的仓单':'';
  text('b-scope',b.resume_note||reason||b.problem||(b.armed?'仅处理授权后收到的新信号。':'规则已保存，可单独授权。'));
  $('swing-arm').disabled=!!(b.armed||b.pending||reason);
  for(const [id,peer] of [['resolve-a',s.peer],['resolve-b',g.peer]]){
    show(id,!!e.group_faults?.[peer]&&!e.runs.some(r=>r.peer===peer&&!r.review));
    $(id).onclick=()=>{if(confirm('已核对本群授权及账户信息？'))act(id,{confirm:'已核对交易所',peer},'/resolve');};
  }
  items('subscriptions',s.groups.map(g=>({...g,paused:s.phase==='paused'||s.phase==='idle'})),'',(row,add)=>{
    add('strong',groupName(row.peer)+' · '+row.title);
    add('small',row.peer+' · '+(row.connected?'采集中':row.enabled?'等待连接':'未订阅'));
    if(row.paused) add('button',row.enabled?'取消订阅':'恢复订阅').onclick=()=>request('/listen',{peer:row.peer,enabled:!row.enabled}).then(refresh).catch(err=>notify(err.message,true));
  });
  const senders=Array.from(new Set([b.config?.sender,...b.plans.map(p=>p.author),...d.messages.filter(m=>m.peer===g.peer).map(m=>m.author)].filter(Boolean)));
  if(JSON.stringify(senders)!==$('sender').dataset.list){
    const last=$('sender').value;
    $('sender').dataset.list=JSON.stringify(senders);
    $('sender').replaceChildren(new Option('请选择核实过的发布者',''),...senders.map(v=>new Option(v,v)));
    $('sender').value=last||b.config?.sender||'';
  }
  const supportsMax=typeof b.estimate_at_max==='boolean';
  const canChoose=supportsMax&&!b.armed&&!b.pending;
  show('b-margin-choice',canChoose);
  $('b-estimate-at-max').disabled=!canChoose;
  show('b-margin-state',b.armed||(!supportsMax&&!b.pending));
  text('b-margin-state',!b.armed?'当前服务未提供最高倍数估算选项。':
    b.estimate_at_max===true?'当前授权按合约和风险档位允许的最高杠杆估算首仓保证金。实际占用可能更高，成交后核实本仓杠杆。':
    b.conservative_margin===true?'当前沿用旧授权，杠杆未知时按合约最低倍数估算保证金。':
    '当前为严格模式，杠杆未知时跳过新仓。');
  const r=b.config,key=JSON.stringify([s.account,g.peer,r,canChoose]);
  if(savedB!==key){
    savedB=key;
    clearSwingConsent();
    if(r){
      $('b-lev').value=Object.entries(r.leverage).map(p=>p.join('=')).join(',');
      for(const [k,n] of [['b-loss','loss_cap'],['b-total','total_loss'],['b-buffer','reserve_pct']])$(k).value=r[n]??'';
      for(const [k,n] of [['b-count','max_group'],['b-all','max_total'],['b-symbol','max_symbol']])$(k).value=countField(r[n]);
      $('b-near').checked=r.near_limit;$('b-near-market').checked=!!r.near_market;$('b-add').checked=r.manual_add;$('b-by-coin').checked=r.symbol_actions;
    }
    show('b-configured',!!r);
    if(r)text('b-configured',JSON.stringify({发布者:r.sender,本金:r.capital||'钱包余额',杠杆:r.leverage,单笔风险上限:r.loss_cap||'按原文',账户总风险上限:r.total_loss||'可用余额',预留百分比:r.reserve_pct,账户并发:countLabel(r.max_total),群并发:countLabel(r.max_group),合约并发:countLabel(r.max_symbol),附近挂单:r.near_limit,附近多空按市价:!!r.near_market,提前挂计划限价补仓:r.manual_add,按币种跟进:r.symbol_actions},null,2));
  }
  text('draft-count','预告 '+b.drafts);
  items('swing-plans',b.plans,'尚无参数单',(p,add)=>{
    add('strong',p.symbol+' · '+(p.direction==='LONG'?'多':'空')+' '+p.entry+' · #'+p.mid);
    add('small',when(p.ts)+' · '+p.author+(p.drafts.length?' · 预告 #'+p.drafts.join(','):''));
    add('p','群内 '+p.status+(p.reported_protection?' · 已带保护':'')+' / 本地 '+p.linked);
    add('p',(p.method==='MARKET'?'市价':p.method==='LIMIT'?'限价':p.entry_type==='MARKET'?'附近价按规则走市价':'未明确入场方式')+' · 止损 '+p.stop+' · 风险 '+p.risk+'% · 目标 '+p.targets.join(' / ')+(p.add?' · 补仓参考 '+p.add:''));
    if(p.issue)add('small',p.issue);
  });
  items('snapshots',b.summaries,'暂无汇总',(s,add)=>{
    add('strong',when(s.ts)+' · #'+s.mid+(s.complete?'':' · 信息不完整'));
    for(const r of s.rows)add('p',r.status+' · '+r.symbol+' '+r.entry+(r.protected?' · 已保护':'')+' · '+(r.plans.length===1?'#'+r.plans[0]:'无法唯一关联'));
  });
  items('active-runs',e.runs,'',(r,add)=>{
    add('strong',groupName(r.peer)+' · '+r.body.symbol+' · #'+r.event.message_id+' · '+(r.recovery_pending?'等待重启核验':r.state));
    add('small',(r.fields?.strategy_label?'策略 '+r.fields.strategy_label+' · ':'')+(r.detail||'').replace(/^自动交易已暂停，请立即核对交易所仓位、挂单和保护 · /,'原告警 · '));
    add('p','记录数量 '+r.filled+' · 分仓 '+(r.pz_link_id||'待回读'));
    const plan=r.add_plan||r.last_add;
    if(plan){
      const states={Submitting:'待回执',Submitted:'待核实',Unknown:'回执未知',Untriggered:'等待触发',
        Active:'等待匹配执行单',Triggered:'触发中',Created:'创建中',New:'已触发，限价待成交',
        PartiallyFilled:'部分成交',PendingCancel:'撤单待确认',Deactivated:'触发前已撤销',
        Filled:'已成交',Cancelled:'已撤销',Rejected:'已拒绝'};
      const state=r.add_plan&&plan.cancel_at?'撤单待确认':states[plan.status]||plan.status;
      add('p','计划补仓 · '+state+' · 最新价触发 '+plan.body.trigger_price+' · 限价 '+plan.body.price+
        ' · 成交 '+plan.max_exec_qty+' / '+plan.body.qty+' 币');
      add('small','补仓委托 '+(plan.order_id||plan.body.order_link_id)+(plan.parent_id?' · 原计划 '+plan.parent_id:''));
      if(r.add_plan&&(r.review||!r.can_add||plan.status==='Unknown'))add('strong','交易所补仓单可能仍有效，请核对原分仓及未成交余量。');
    }
    if(r.followup)add('small',r.followup);
    if(r.intent&&!r.review)add('strong','保护调整待确认，以下回读可能早于本次调整');
    if(r.review&&r.intent)add('strong','保护调整结果未知，请在交易所核对');
    const o=r.observation;
    if(o){
      add('small','最近回读 '+when(o.ts)+(r.review?' · 已停管，数据不再刷新':''));
      if(o.valid){
        add('p','持仓 '+o.size+' · 止盈覆盖 '+o.tp+' · 止损覆盖 '+o.sl+' 币'+(o.shortfall?' · 数量不符':''));
        add('small',(o.leverage==null?'本仓杠杆待核实':'本仓杠杆 '+o.leverage+' 倍')+(o.entry?' · 均价 '+o.entry:'')+
          (o.stop_loss_estimate!=null?' · 到止损估算 '+o.stop_loss_estimate+' USDT，未计费用和滑点':''));
      }else add('strong','无法确认有效保护数量');
      if(o.gap_since)add('small','首次发现数量不符 '+when(o.gap_since));
      if(o.last_gap_s!=null)add('small','上次发现缺口到数量恢复 '+o.last_gap_s+' 秒');
    }
    const t=r.timing;
    if(t){
      const stages=[['提交至首次成交回读',t.submitted,t.fill],['成交至保护核实',t.fill,t.protected],['减半至保本核实',t.half,t.breakeven]];
      const elapsed=stages.filter(([,a,b])=>a&&b&&b>=a).map(([name,a,b])=>name+' '+(b-a).toFixed(2)+' 秒');
      if(elapsed.length)add('small','本次委托 · '+elapsed.join(' · '));
    }
    if(r.manual)add('strong',r.review?'单笔测试已停止自动管理，请核实交易所保护':'独立测试仓只按原授权管理。停止 B 群、总停或重启会中断自动移保本。');
    if(r.order_id)add('small','委托 '+r.order_id+' · '+leverageText(r,r.leverage_source));
    else if(r.body.order_link_id)add('small','客户委托号 '+r.body.order_link_id+' · 等待核实'+
      (r.margin_leverage!=null?' · '+leverageText(r,r.leverage_source):''));
    if(r.estimate_at_max===true&&r.leg===1&&r.margin!=null&&r.margin_leverage!=null){
      add('small','按 '+r.margin_leverage+' 倍估算首仓保证金 '+r.margin+' USDT'+
        (r.add_qty&&r.margin_required!=null?' · 含计划补仓共 '+r.margin_required+' USDT':'')+
        ' · 实际占用以交易所为准');
    }
    if(r.first_tp||r.fields?.targets?.length===1){
      const half=r.half_done?'已减半，余仓已带保护':'减半 '+r.first_tp;
      add('p',(r.first_tp?half+' · 最终 ':'单档全平 ')+r.body.take_profit+' · 止损 '+r.body.stop_loss);
      if(r.first_loss&&r.leg===1&&!r.half_done)add('small','首仓成交时估算止损价差损失 '+r.first_loss+' USDT，不含费用和滑点');
    }
    if(r.review&&!r.recovery_pending)add('button','复查该分仓并解除告警').onclick=()=>{
      if(confirm('已人工核对该分仓无持仓、挂单或未决操作？'))act('resolve',{confirm:'已核对交易所',run_id:r.id});
    };
  });
  if(e.runs.length){show('run',false);text('detail','');text('stage',e.runs.filter(r=>!r.review).length+' 条管理中，'+e.runs.filter(r=>r.review&&!r.recovery_pending).length+' 条已停管，'+(e.recovery_count||0)+' 条待恢复');}
}
function preview(ai){
  const swing=$('preview-group').value==='1';
  if(swing&&ai&&!confirm('仅本次向 CloudUV 发送输入文字进行 B 群 AI 解析演练？'))return;
  act(ai?'ai-preview':'preview',{text:$('text').value,...rules(),consent:ai&&swing},swing?'/swing-'+(ai?'ai-preview':'preview'):null);
}
$('group-view').onchange=refresh;
$('stop-a').onclick=()=>act('stop-a',{peer:current.source.peer},'/stop');
$('stop-b').onclick=()=>act('stop-b',{peer:current.source.groups[1].peer},'/stop');
$('swing-config').onclick=()=>act('swing-config',{
  sender:$('sender').value,leverage:$('b-lev').value.trim(),max_total:countLimit('b-all'),max_group:countLimit('b-count'),
  max_symbol:countLimit('b-symbol'),loss_cap:$('b-loss').value.trim(),total_loss:$('b-total').value.trim(),
  reserve_pct:$('b-buffer').value,manual_add:$('b-add').checked,near_limit:$('b-near').checked,near_market:$('b-near-market').checked,symbol_actions:$('b-by-coin').checked
});
$('swing-arm').onclick=()=>{
  act('swing-arm',{peer:current.source.groups[1].peer,account:current.source.account,trust_group:$('b-trust').checked,
    ...(typeof current.swing.estimate_at_max==='boolean'?{estimate_at_max:$('b-estimate-at-max').checked}:{}),
    consent:$('b-trust').checked,add_mode:'Limit',message_scope:'publisher_text_v3',confirm:$('b-confirm').value,rules:current.swing.config});
  clearSwingConsent();
};
poll();
