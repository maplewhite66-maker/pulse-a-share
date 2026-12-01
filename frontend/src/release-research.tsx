import {useState} from 'react';
import {fmt,timeText,useFeed,type Mode} from './data';

type Rank={code:string;name:string;score:number;market_time:string;win_rate:number|null;mean_return:number|null};
type Ranks={day?:string;status:string;coverage?:number;pool_size?:number;source?:string;items:Rank[]};
type Metric={name:string;value:number|null;unit:string;bullish:boolean|null};

export function AuctionRanks({slot,mode,revision,openChart}:{slot:'09:25'|'14:57';mode:Mode;revision:number;openChart:(code:string)=>void}){
  const [sort,setSort]=useState('score');
  const feed=useFeed<Ranks>('/api/strategy/top10?slot='+slot+'&sort='+sort,mode,30000,revision);
  const result=feed?.data;
  return <section className="ideas-rule"><h3>{slot} 竞价候选 Top 10</h3>
    <label>排序 <select value={sort} onChange={e=>setSort(e.target.value)}><option value="score">时点评分</option>
      <option value="win_rate">历史净胜率</option><option value="mean_return">历史平均净收益</option></select></label>
    {result?.day&&<p>{result.day} · 有效时标 {result.coverage} / 候选池 {result.pool_size} · {result.source}</p>}
    {result?.items.length?<div className="table-wrap"><table><thead><tr><th>标的</th><th>评分</th><th>历史胜率</th><th>平均净收益</th><th>源端时间</th></tr></thead><tbody>
    {result.items.map(r=><tr key={r.code}><td><button className="plain" onClick={()=>openChart(r.code)}>{r.name} {r.code.toUpperCase()}</button></td>
      <td>{fmt(r.score)}</td><td>{r.win_rate==null?'—':fmt(r.win_rate)+'%'}</td><td>{r.mean_return==null?'—':fmt(r.mean_return)+'%'}</td><td>{timeText(r.market_time)}</td></tr>)}</tbody></table></div>:
      <p>{feed?.error??(mode==='demo'?'切换至真实模式查看留档':result?.status==='ready'?'当前排序条件下没有合格样本':'等待该时点的有效行情留档')}</p>}
  </section>;
}

export function MicroIndicators({mode,revision,code}:{mode:Mode;revision:number;code:string}){
  const feed=useFeed<{items:Metric[];bullish:number;coverage:number}>('/api/stocks/'+code+'/indicators',mode,15000,revision);
  const result=feed?.data;
  return <section className="panel-pad"><h3>个股十维指标</h3>{result?<><p>满足条件 {result.bullish} 项 · 有数据 {result.coverage} / 10 · {timeText(feed?.market_time)} {feed?.is_stale?'· 快照滞后':''}</p>
    <div className="metric-grid">{result.items.map(r=><div key={r.name}><small>{r.name}</small><div className={r.bullish?'rise':''}>{r.value==null?'未取得':fmt(r.value)+r.unit}</div></div>)}</div></>:<p>{feed?.error??'正在读取指标'}</p>}</section>;
}
