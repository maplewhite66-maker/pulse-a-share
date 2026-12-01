import {useState} from 'react';
import {saved} from './data';
import {tradePlanStorage,fillError,emptyPlan,type TradePlan} from './trade-ledger';
import type {Tracked,Sample} from './tracking';

type Backup={version:1;watch:string[];rules:Tracked[];plans:Record<string,TradePlan>};
const symbol=(v:unknown)=>typeof v==='string'&&/^(sh|sz|bj)\d{6}$/.test(v);
const pos=(v:unknown)=>typeof v==='number'&&Number.isFinite(v)&&v>0;
const sample=(s:Sample)=>s&&typeof s.time==='string'&&Number.isFinite(Date.parse(s.time))&&pos(s.price)&&(s.pct===null||Number.isFinite(s.pct));
function validate(value:Backup):Backup{
  const today=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',dateStyle:'short'}).format(new Date());
  if(!value||value.version!==1||!Array.isArray(value.watch)||value.watch.length>60||!value.watch.every(symbol)||
      !Array.isArray(value.rules)||value.rules.length>100||new Set(value.rules.map(r=>r.code)).size!==value.rules.length||
      !value.plans||typeof value.plans!=='object'||Array.isArray(value.plans))throw Error('备份结构或数量无效');
  for(const r of value.rules){
    if(!r||!symbol(r.code)||typeof r.name!=='string'||typeof r.note!=='string'||
       [r.upper,r.lower,r.reduce].some(v=>v!=null&&!pos(v))||(r.baseline!=null&&!sample(r.baseline))||
       !Array.isArray(r.samples)||r.samples.length>60||!r.samples.every(sample)||!Array.isArray(r.events)||r.events.length>30||
       !r.events.every(e=>e&&Number.isFinite(Date.parse(e.time))&&pos(e.price)&&pos(e.target)&&['upper','lower','reduce'].includes(e.direction)))throw Error('追踪规则或快照无效');
  }
  for(const [key,p] of Object.entries(value.plans)){
    if(!key.startsWith('live:')||!symbol(key.slice(5))||!p||!Number.isFinite(p.budget)||p.budget<0||!Array.isArray(p.fills)||!Array.isArray(p.stages))throw Error('交易计划无效');
    const history:TradePlan={...emptyPlan,fills:[]};
    for(const f of p.fills){
      if(!f||!['buy','sell'].includes(f.side)||fillError(f,history,today)||(f.reportedName!=null&&typeof f.reportedName!=='string'))throw Error('成交记录无效');
      history.fills.push(f);
    }
    if(p.stages.some(s=>!s||!['buy','sell'].includes(s.side)||!pos(s.price)||!Number.isSafeInteger(s.quantity)||s.quantity<=0||typeof s.note!=='string'))throw Error('分批计划无效');
  }
  return value;
}
export function WorkspaceBackup({watch,rules}:{watch:string[];rules:Tracked[]}){
  const [pending,setPending]=useState<Backup|null>(null),[message,setMessage]=useState(''),[token,setToken]=useState(''),[revision,setRevision]=useState<number|null>(null);
  function current():Backup{
    return validate({version:1,watch,rules,plans:Object.fromEntries(Object.entries(saved<Record<string,TradePlan>>(tradePlanStorage,{})).filter(([k])=>k.startsWith('live:')))});
  }
  function download(){
    try{const url=URL.createObjectURL(new Blob([JSON.stringify(current())],{type:'application/json'}));
      const a=document.createElement('a');a.href=url;a.download='Pulse-workspace.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(e){setMessage(String(e))}
  }
  function apply(){
    if(!pending)return;
    const writes:Record<string,unknown>={watch:pending.watch,tracked:{...saved('tracked',{demo:[],live:[]}),live:pending.rules.map(r=>{
      const prev=rules.find(x=>x.code===r.code);
      const samples=[...new Map([...(prev?.samples??[]),...r.samples].map(s=>[s.time,s])).values()].sort((a,b)=>Date.parse(a.time)-Date.parse(b.time)).slice(-60);
      return {...r,samples};
    })},[tradePlanStorage]:{...Object.fromEntries(Object.entries(saved(tradePlanStorage,{})).filter(([k])=>!k.startsWith('live:'))),...pending.plans}};
    const old=new Map<string,string|null>();
    try{for(const [key,value] of Object.entries(writes)){const k='pulse2:'+key;old.set(k,localStorage.getItem(k));localStorage.setItem(k,JSON.stringify(value))}location.reload()}
    catch(e){for(const [k,v] of old){if(v===null)localStorage.removeItem(k);else localStorage.setItem(k,v)}setMessage(String(e))}
  }
  async function cloud(write:boolean){
    try{
      const res=await fetch('/api/user/sync',{method:write?'POST':'GET',headers:{Authorization:'Bearer '+token,...(write?{'Content-Type':'application/json'}:{})},
        body:write?JSON.stringify({revision,data:current()}):undefined,cache:'no-store'});
      const obj=await res.json();if(!res.ok)throw Error(typeof obj.detail==='string'?obj.detail:'读写失败');
      setRevision(obj.revision);if(!write)setPending(obj.data?validate(obj.data):null);setMessage(write?'云端已保存版本 '+obj.revision:'云端版本 '+obj.revision);
    }catch(e){setMessage(String(e))}
  }
  return <details className="research-foot"><summary>工作台备份与恢复</summary><p>包含自选、真实模式追踪规则和交易台账。</p>
    <button className="btn" onClick={download}>导出 JSON</button> <label>读取备份文件 <input type="file" accept=".json" onChange={async e=>{
      const file=e.target.files?.[0];setPending(null);if(!file)return;try{if(file.size>524288)throw Error('文件超过 512 KB');setPending(validate(JSON.parse(await file.text())));setMessage('文件已读取')}catch(err){setMessage(String(err))}
    }}/></label>
    <p><label>私人同步密钥 <input type="password" autoComplete="off" value={token} onChange={e=>{setToken(e.target.value);setRevision(null);setPending(null)}}/></label>
      <button className="btn" disabled={!token} onClick={()=>void cloud(false)}>读取云端版本</button>
      <button className="btn" disabled={!token||revision===null} onClick={()=>void cloud(true)}>保存到云端</button></p>
    {pending&&<p>将恢复 {pending.watch.length} 只自选、{pending.rules.length} 条追踪和 {Object.keys(pending.plans).length} 份台账。
      <button className="btn" onClick={apply}>确认替换本机数据</button> <button className="btn" onClick={()=>setPending(null)}>取消</button></p>}
    <span role="status">{message}</span></details>;
}
