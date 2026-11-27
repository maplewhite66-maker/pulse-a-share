import {fmt,percent,timeText,tone,useFeed,type Alert} from './data';
import {AuctionData,type Monitor} from './auction-watch';

export function LiveStrategy({revision,openChart,openFlow,onIdeas}:{revision:number;openChart:(c:string)=>void;openFlow:(c:string)=>void;onIdeas:()=>void}){
  const feed=useFeed<Monitor>('/api/monitor/status','live',8000,revision);
  const events=useFeed<Alert[]>('/api/monitor/events','live',15000,revision);
  const m=feed?.data,s=m?.state;
  return <section id="monitor" className="research panel">
    <header className="research-head global-head"><div><div className="kicker">PULSE / LIVE STRATEGY</div>
      <h2>从集合竞价，到收盘复核。</h2><p>云端常驻观察 · 09:15启动 · 网页关闭后继续扫描</p></div><button className="btn" onClick={onIdeas}>查看开收盘候选 ↗</button></header>
    <div className="paper-metrics">
      <article><span>服务状态</span><strong>{m?.enabled&&m?.running?'正在运行':m?.enabled?'启动中':'未启用'}</strong><small>{m?.planned_start??'正在连接服务'}</small></article>
      <article><span>交易阶段</span><strong>{s?.stage??'等待状态'}</strong><small>{s?.heartbeat?timeText(s.heartbeat):'—'}</small></article>
      <article><span>有效报价</span><strong>{s?.valid_quotes??0} / {s?.watched??0}</strong><small>常规周期 {m?.quote_interval_s??8} 秒</small></article>
      <article><span>本交易日扫描</span><strong>{s?.scans??0} 次</strong><small>实际启动 {s?.started_at?timeText(s.started_at):'尚未开始'}</small></article>
    </div>
    <div className="ideas-rule"><b>{s?.strategy?.label??'等待交易时段'}</b><p>{s?.strategy?.action??feed?.error??'核对官方交易日历后开始扫描。'}</p>
      <small>最近扫描 {s?.last_scan_at?timeText(s.last_scan_at):'—'} · 最近有效采集 {s?.last_success_at?timeText(s.last_success_at):'—'}</small>
      {(s?.last_error||s?.calendar_error)&&<p className="report-warning">{s.last_error??s.calendar_error}</p>}
    </div>
    <AuctionData monitor={m}/>
    <div className="research-bar"><strong>全天执行节奏</strong><span className="muted">时间均为北京时间；休市暂停报价扫描</span></div>
    <div className="table-wrap research-table"><table><thead><tr><th>时段</th><th>阶段</th><th>运行内容</th></tr></thead><tbody>
      {m?.schedule.map(row=><tr key={row.time}><td>{row.time}</td><td>{row.stage}</td><td>{row.action}</td></tr>)}
    </tbody></table></div>
    <div className="research-bar"><strong>云端观察池</strong><span className="muted">{m?.scope}</span></div>
    <div className="table-wrap research-table"><table><thead><tr><th>股票</th><th>主力资金</th><th>最新报价</th><th>涨跌幅</th><th>源端时间</th><th>状态</th></tr></thead><tbody>
      {(s?.quotes??[]).map(q=><tr key={q.code}><td><button className="plain row-link" onClick={()=>openChart(q.code)}>{q.name}<small>{q.code}</small></button></td>
        <td><button className="plain row-link" onClick={()=>openFlow(q.code)}>查看资金</button></td>
        <td>{fmt(q.price)}</td><td className={tone(q.pct)}>{percent(q.pct)}</td><td>{timeText(q.market_time)}</td><td>{q.is_stale?'失效/滞后，不用于信号':'报价有效'}</td></tr>)}
    </tbody></table></div>
    {!s?.quotes?.length&&<div className="empty">尚无有效扫描记录，数据源失败时不会补造行情。</div>}
    <div className="research-bar"><strong>云端异动记录</strong><span className="muted">独立于手机页面的扫描记录</span></div>
    <div className="paper-records">{events?.data?.slice(0,15).map(a=><article className="paper-record" key={a.id}><b>{a.name} · {a.event}</b><p>{fmt(a.value)} {a.unit} · {timeText(a.market_time)}</p></article>)}</div>
    {!events?.data?.length&&<div className="empty">暂无通过规则校验的云端异动。</div>}
    <div className="research-foot">{m?.auction_note}。{m?.execution}。策略标签是指数与量价规则推断，不是胜率预测。手机本地自选需另行同步才会进入云端池。</div>
  </section>;
}
