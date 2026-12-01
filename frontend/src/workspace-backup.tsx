import {useState} from 'react';
import {saved} from './data';
import {tradePlanStorage,validateWorkspaceBackup as validate,type TradePlan,type WorkspaceBackupData as Backup} from './trade-ledger';
import type {Tracked} from './tracking';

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
      const file=e.currentTarget.files?.[0];e.currentTarget.value='';setPending(null);if(!file)return;try{if(file.size>1_048_576)throw Error('文件超过 1 MB');setPending(validate(JSON.parse(await file.text())));setMessage('文件已读取')}catch(err){setMessage(String(err))}
    }}/></label>
    <p><label>私人同步密钥 <input type="password" autoComplete="off" value={token} onChange={e=>{setToken(e.target.value);setRevision(null);setPending(null)}}/></label>
      <button className="btn" disabled={!token} onClick={()=>void cloud(false)}>读取云端版本</button>
      <button className="btn" disabled={!token||revision===null} onClick={()=>void cloud(true)}>保存到云端</button></p>
    {pending&&<p>将恢复 {pending.watch.length} 只自选、{pending.rules.length} 条追踪和 {Object.keys(pending.plans).length} 份台账。
      <button className="btn" onClick={apply}>确认替换本机数据</button> <button className="btn" onClick={()=>setPending(null)}>取消</button></p>}
    <span role="status">{message}</span></details>;
}
