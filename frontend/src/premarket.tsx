import {useState} from 'react';
import {externalUrl,fmt,money,percent,timeText,tone,useFeed} from './data';

type WorldQuote={symbol:string;name:string;group:string;unit:string;price?:number;pct?:number;market_time?:string;
  close_date?:string;close_pct?:number;status:string;url:string;error?:string;delay_minutes?:number};
type GlobalSnapshot={rows:WorldQuote[];coverage:number;total:number;stance:string;us_close_date?:string|null;notes?:{label:string;text:string}[]};
type Candidate={code:string;name:string;sector:string;score:number;price:number;pct?:number|null;amount?:number;ma5?:number;ma20?:number;
  return5:number;as_of:string;reason:string;trigger:string;risk:string;invalid_below:number;source_url:string};
type Report={revision?:number;provenance?:string;day:string;title:string;generated_at:string;status:string;late:boolean;prior_day:string;scheduled_for:string;
  coverage:{available:number;total:number;quote_count:number;sample_size:number};
  global:GlobalSnapshot;
  news:{status:string;error?:string;source:string;data?:{items:{id:string;title:string;time:string;url:string}[];complete_window:boolean}|null};
  impacts:{theme:string;direction:string;sectors:string;evidence:string;trigger:string;source_url?:string}[];
  candidates:Candidate[];selection:string;risk:string[];method:string;markdown:string;sha256:string;
  sectors:{status:string;market_time?:string;error?:string;note?:string;items:{code:string;name:string;main_net:number;pct?:number}[]}};
type ArchiveEntry={day:string;generated_at:string;status:string;late?:boolean;coverage?:{available:number;total:number};revision?:number};
type Status={enabled:boolean;timezone:string;schedule:string;running:boolean;last_attempt?:string;last_error?:string};
const states:Record<string,string>={complete:'完整报告',partial:'部分数据可用',unavailable:'数据未就绪',available:'可用',loading:'采集中',missing:'缺失',stale:'滞后'};
const directionTone=(d:string)=>d==='正向线索'?'rise':d==='压力线索'?'fall':'';

export function Premarket({revision,watch=[],tracked=[],openChart,addWatch,addTrack,onGlobal}:{
  revision:number;watch?:string[];tracked?:{code:string}[];openChart:(code:string)=>void;
  addWatch?:(code:string)=>string|null;addTrack?:(code:string)=>string|null;onGlobal?:()=>void;
}){
  const [day,setDay]=useState('latest');
  const [rev,setRev]=useState<number|null>(null);
  const [showLiveWorld,setShowLiveWorld]=useState(false);
  const [pickNote,setPickNote]=useState('');
  const archive=useFeed<ArchiveEntry[]>('/api/reports','live',60_000,revision);
  const status=useFeed<Status>('/api/reports/status','live',30_000,revision);
  const latestDay=archive?.data?.[0]?.day;
  const targetDay=day==='latest'?latestDay:day;
  const isHistorical=day!=='latest'&&Boolean(latestDay)&&day!==latestDay;
  const pollMs=isHistorical||rev!==null?0:60_000;
  const reportPath=rev!==null&&targetDay?'/api/reports/'+encodeURIComponent(targetDay)+'?revision='+rev:'/api/reports/'+encodeURIComponent(day);
  const feed=useFeed<Report>(reportPath,'live',pollMs,revision);
  const report=feed?.data;
  const briefPath=day!=='latest'?'/api/reports/briefs?day='+encodeURIComponent(day):feed===null?null:
    '/api/reports/briefs'+(report?.day?'?day='+encodeURIComponent(report.day):'');
  const briefs=useFeed<{slot:string;title:string;record:{at:string;lines:string[];scheduled_for?:string;late?:boolean;status?:string}|null}[]>(
    briefPath,'live',isHistorical?0:60_000,revision);
  const liveWorld=useFeed<GlobalSnapshot>(showLiveWorld&&day==='latest'?'/api/market/global':null,'live',30_000,revision);
  const schedule=status?.data;
  const activeEntry=archive?.data?.find(r=>r.day===(report?.day??targetDay));
  const maxRevision=Math.max(activeEntry?.revision??1,report?.revision??1);
  const briefDone=briefs?.data?.filter(b=>b.record&&b.record.status!=='unavailable').length??0;
  const newsItems=report?.news.status==='available'?(report.news.data?.items??[]):[];
  const sectorMeta=report?[report.sectors.market_time?timeText(report.sectors.market_time):'上游未提供行情时间，日期未确认',
    report.sectors.error??report.sectors.note].filter(Boolean).join(' · '):'';
  const renderWorld=(rows:WorldQuote[])=><div className="report-world-grid">{rows.map(q=>{
    const href=externalUrl(q.url);
    return <article key={q.symbol} className="report-world">
    <div>{href?<a href={href} target="_blank" rel="noreferrer">{q.name} ↗</a>:<span>{q.name}</span>}<span className={'market-state '+q.status}>{states[q.status]??q.status}</span></div>
    <div><strong>{fmt(q.price,q.symbol==='CNH=X'?4:2)}</strong><small>{q.unit}</small><b className={tone(q.pct)}>{percent(q.pct)}</b></div>
    <small>{q.market_time?timeText(q.market_time):q.error??'等待来源返回'}</small>
    {q.close_date&&<small>已收盘 {q.close_date} · <b className={tone(q.close_pct)}>{percent(q.close_pct)}</b></small>}
    {q.delay_minutes!=null&&<small>源端标注延迟 {q.delay_minutes} 分钟</small>}
  </article>;
  })}</div>;
  return <section className="research panel premarket" id="premarket">
    <header className="research-head report-hero"><div><div className="kicker">PULSE / MORNING BRIEF</div>
      <h2>开盘之前，先看全局。</h2><p>隔夜市场 · 国际事件 · 行业线索 · A股观察池</p>
      <div className="report-schedule"><i className={schedule?.enabled?'on':''}/>{schedule?.enabled?'交易日 08:00 自动生成（未完整时 09:15 前自动补采修订）':'定时生成尚未启用'} · 北京时间</div>
    </div><div className="report-actions"><label>报告日期<select aria-label="报告日期" value={day} onChange={e=>{setDay(e.target.value);setRev(null);setShowLiveWorld(false)}}>
      <option value="latest">最新报告</option>{archive?.data?.map(r=><option value={r.day} key={r.day}>{r.day}{r.coverage?` (${r.coverage.available}/${r.coverage.total})`:''}</option>)}</select></label>
      {maxRevision>1&&<label>报告版本<select aria-label="报告版本" value={rev??''} onChange={e=>setRev(e.target.value?Number(e.target.value):null)}>
        <option value="">最新修订 (v{maxRevision})</option>
        {Array.from({length:maxRevision},(_,i)=>i+1).map(v=><option key={v} value={v}>版本 {v}</option>)}
      </select></label>}
      {report&&<a className="btn report-export" href={'/api/reports/'+encodeURIComponent(report.day)+'.md'+(rev!=null?'?revision='+rev:'')} download>导出 Markdown ↓</a>}
    </div></header>
    <details className="research-foot report-briefs"><summary>交易日四次简报 · 已就绪 {briefDone} / {briefs?.data?.length??4} 次 · 北京时间</summary>
      <p>计划时点后 5 分钟内可恢复采集；缺失行情每 30 秒重试，超时保留缺失状态，绝不事后回填篡改。</p>
      <div className="report-brief-grid">{briefs?.data?.map(b=><article key={b.slot} className="report-brief-card">
        <div><strong>{b.slot} {b.title}</strong><span className={'market-state '+(b.record?b.record.status==='unavailable'?'missing':'available':'stale')}>
          {b.record?b.record.status==='unavailable'?'未就绪':'已归档':'待采集'}</span></div>
        {b.record?<><small>实际采集 {timeText(b.record.at)}{b.record.late?' · 延迟补采':''}</small>
          {b.record.lines.map((line,i)=><p key={i}>{line}</p>)}</>:<p className="muted">该时点暂无归档</p>}
      </article>)}</div>
    </details>
    {!report?<div className="report-pending"><span className="kicker">REPORT STATUS</span><h3>{schedule?.running?'正在采集和生成盘前报告':'等待首份盘前报告'}</h3>
      <p>{schedule?.last_error??feed?.error??'每个A股交易日08:00开始采集。生成后可在这里阅读和导出。'}</p>
      <small>官方日历未确认时等待重试。08:00后恢复服务会在09:15前补生成，并显示实际时间。</small></div>:
    <div className="report-body">
      <div className="report-summary"><div><span className="kicker">{report.day} / A-SHARE</span><h3>{report.global.stance}</h3>
        <p>{states[report.status]??report.status} · 最近完成的A股交易日 {report.prior_day}{report.global.us_close_date?` · 美东收盘日 ${report.global.us_close_date}`:''}</p></div>
        <div className="report-coverage"><strong>{report.coverage.available}<small> / {report.coverage.total}</small></strong><span>可用数据项</span></div></div>
      <div className={'report-stamp '+(report.late?'report-warning':'')}>
        <span>生成 {timeText(report.generated_at)} · 北京时间</span>
        {report.late&&<b>08:05后补生成 · 数据截至实际生成时点</b>}
        <span>缺失、滞后数据不参与方向判断；报告归档后不覆盖。版本 {report.revision??1}。</span>
        {report.provenance&&<span>{report.provenance}</span>}
      </div>
      {report.global.notes&&report.global.notes.length>0&&<div className="report-context-grid">
        {report.global.notes.map(n=><div key={n.label} className="report-context-card"><strong>{n.label}</strong><p>{n.text}</p></div>)}
      </div>}
      {day==='latest'&&report.global.coverage<report.global.total&&<div className="report-live-callout">
        <div><strong>08:00 历史归档外盘有效项为 {report.global.coverage} / {report.global.total}</strong>
          <small>历史快照归档后保持只读不可篡改；可按需拉取当前实时外盘行情做对照核验。</small></div>
        <div className="button-row">
          <button className="btn" onClick={()=>setShowLiveWorld(v=>!v)}>{showLiveWorld?'收起实时外盘对照':'读取当前实时外盘对照'}</button>
          {onGlobal&&<button className="btn" onClick={onGlobal}>打开全球行情页 ↗</button>}
        </div>
        {showLiveWorld&&<div className="report-live-world">
          {liveWorld?.data?<><p className="report-note">当前实时外盘参考（不覆盖 08:00 原始归档）· 有效报价 {liveWorld.data.coverage} / {liveWorld.data.total} · 当前外盘判断：<b>{liveWorld.data.stance}</b></p>
            {renderWorld(liveWorld.data.rows)}</>:<p className="report-note">{liveWorld?.error??'正在读取当前实时外盘行情…'}</p>}
        </div>}
      </div>}
      <section><h3><em>01</em> 隔夜美股 <span>收盘日期单独核对</span></h3>{renderWorld(report.global.rows.filter(q=>q.group==='us'))}</section>
      <section><h3><em>02</em> 全球期货、CFD与宏观 <span>CFD独立标注 · 可能有延迟</span></h3>{renderWorld(report.global.rows.filter(q=>q.group!=='us'))}</section>
      <section><h3><em>03</em> 国际新闻与事件</h3><div className="report-news">
        {newsItems.map(item=>{
          const href=externalUrl(item.url);
          return <article key={item.id}><time>{timeText(item.time)}</time>{href?<a href={href} target="_blank" rel="noreferrer">{item.title} ↗</a>:<span>{item.title}</span>}</article>;
        })}
        {report.news.status!=='available'&&<p className="report-warning">新闻{states[report.news.status]??report.news.status}：{report.news.error??'请等待来源恢复'}</p>}
        {report.news.status==='available'&&!newsItems.length&&<p className="report-note">当前隔夜窗口未检索到匹配的国际宏观或重点行业快讯。</p>}
      </div><p className="report-note">来源：{report.news.source??'暂未取回'}；最近最多400条全球快讯中的国际与行业关键词匹配。{report.news.status==='available'&&report.news.data&&!report.news.data.complete_window?'未完整覆盖隔夜窗口。':''}</p></section>
      <section><h3><em>04</em> 行业影响 <span>规则推断</span></h3><div className="report-impact-grid">{report.impacts.map(item=>{
        const href=externalUrl(item.source_url);
        return <article key={item.theme}>
        <div><h4>{item.theme}</h4><span className={'badge '+directionTone(item.direction)}>{item.direction}</span></div><p>{item.sectors}</p>
        <small>{href?<a href={href} target="_blank" rel="noreferrer">{item.evidence} ↗</a>:item.evidence}</small><p className="report-condition">{item.trigger}</p>
      </article>;
      })}</div></section>
      <section><h3><em>05</em> A股机会观察池 <span>{report.candidates.length} 只通过</span></h3>
        <p className="report-note">{report.selection}{pickNote?` · ${pickNote}`:''}</p>
        <div className="report-picks">{report.candidates.map(p=>{
          const inWatch=watch.includes(p.code), inTrack=tracked.some(t=>t.code===p.code);
          return <article key={p.code}>
          <div className="report-pick-head"><div><button onClick={()=>openChart(p.code)}>{p.name} ↗</button><small>{p.code.toUpperCase()} · {p.sector}</small></div><div><strong>{fmt(p.price)}</strong><b className={tone(p.pct)}>{percent(p.pct)}</b></div></div>
          <div className="report-pick-metrics">
            <span>5日 <b className={tone(p.return5)}>{percent(p.return5)}</b></span>
            {p.amount!=null&&<span>成交额 <b>{money(p.amount)}</b></span>}
            {p.ma5!=null&&p.ma20!=null&&<span>MA5 / 20 <b>{fmt(p.ma5)} / {fmt(p.ma20)}</b></span>}
            <span>规则分 <b>{p.score}</b> / 100</span>
          </div>
          <p>{p.reason}</p><dl><div><dt>确认条件</dt><dd>{p.trigger}</dd></div><div><dt>失效参考</dt><dd>前日低点 {fmt(p.invalid_below)}。{p.risk}</dd></div></dl>
          <div className="report-pick-foot"><small>行情 {timeText(p.as_of)}</small>
            <div className="button-row">
              <button className="btn" onClick={()=>openChart(p.code)}>查看走势</button>
              {addWatch&&<button className="btn" disabled={inWatch} onClick={()=>{const err=addWatch(p.code);setPickNote(err??`已将 ${p.name} 加入自选池`)}}>{inWatch?'已在自选':'+ 自选'}</button>}
              {addTrack&&<button className="btn" disabled={inTrack} onClick={()=>{const err=addTrack(p.code);setPickNote(err??`已将 ${p.name} 加入个股追踪`)}}>{inTrack?'已在追踪':'+ 追踪'}</button>}
            </div>
          </div>
        </article>;
        })}</div>{!report.candidates.length&&<div className="empty">没有通过时间和技术条件校验的标的。保留空观察池。</div>}</section>
      <section><h3><em>06</em> 板块资金TOP20 <span>主力净额</span></h3>
        {report.sectors.status!=='available'&&<p className="report-note report-warning">{report.sectors.items.length?'上游读取失败，以下仅为此前真实缓存，不代表当日实时资金。':'当日主力净额尚未得到有效确认。'}</p>}
        <div className="report-sector-list">{report.sectors.items.map((s,i)=><div key={s.code}><small>{String(i+1).padStart(2,'0')}</small><b>{s.name}</b><span className={tone(s.main_net)}>{fmt(s.main_net/1e8)} 亿</span><span className={tone(s.pct)}>{percent(s.pct)}</span></div>)}</div>
        {!report.sectors.items.length&&<div className="empty">板块资金接口暂无可用数据</div>}
        <p className="report-note">{sectorMeta}</p>
      </section>
      <section className="report-risks"><h3><em>07</em> 风险与执行条件</h3><ul>{report.risk.map(r=><li key={r}>{r}</li>)}</ul></section>
      <footer><p>{report.method}</p><details><summary>查看 Markdown 原文与校验值</summary><small>SHA-256 {report.sha256}</small><pre>{report.markdown}</pre></details></footer>
    </div>}
  </section>;
}
