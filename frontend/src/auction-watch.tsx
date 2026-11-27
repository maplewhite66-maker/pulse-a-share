import {fmt,timeText,useFeed,type Alert,type Quote} from './data';

export type AuctionFeed={source:string;status:string;provider_response_at?:string;items?:{
  code:string;market_time:string;indicative_price:number;matched_volume:number;unmatched_volume:number}[]};

export type MonitorState={day:string;phase:string;stage:string;active:boolean;heartbeat:string;started_at?:string;last_scan_at?:string;
  last_success_at?:string;scans?:number;watched?:number;valid_quotes?:number;last_error?:string;calendar_error?:string;
  strategy:{label:string;action:string;coverage:number;index_mean_pct?:number};quotes?:Quote[];alerts?:Alert[];
  auction?:{at:string;status:string;verified_quotes:number;tradable_signals:unknown[];feed?:AuctionFeed};
  sectors?:{items:{code:string;name:string;main_net:number;pct:number}[];is_stale:boolean;error?:string;note?:string}};

export type Monitor={enabled:boolean;running:boolean;planned_start:string;timezone:string;quote_interval_s:number;sector_interval_s:number;
  scope:string;state:MonitorState|null;auction_note:string;auction_permission?:string;execution:string;schedule:{time:string;stage:string;action:string}[]};

const auctionStatus:Record<string,string>={unconfigured:'等待授权凭证',restricted:'未授权在公网展示',
  ready:'等待开盘竞价核验',outside_window:'虚拟撮合时段已结束',not_ready:'源端尚未提供有效快照',
  unavailable:'供应商暂不可用',stale:'供应商响应时间滞后',source_time_unverified:'缺少可核验的源端时标',
  verified_snapshot:'源端时间已核验',historical_snapshot:'本交易日竞价留档'};

export function AuctionData({monitor}:{monitor:Monitor|null|undefined}){
  const auction=monitor?.state?.auction?.feed;
  const status=auction?.status??monitor?.auction_permission;
  return <div className="ideas-rule">
    <b>开盘集合竞价 · 虚拟撮合</b>
    <p>{status?auctionStatus[status]??status:'等待服务状态'}。{monitor?.auction_note}</p>
    {!!auction?.items?.length&&<div className="table-wrap research-table"><table>
      <thead><tr><th>股票</th><th>虚拟匹配价</th><th>匹配量</th><th>未匹配量</th><th>行情时间</th></tr></thead>
      <tbody>{auction.items.map(row=><tr key={row.code}><td>{row.code}</td>
        <td>{fmt(row.indicative_price)}</td><td>{fmt(row.matched_volume,0)}</td>
        <td>{fmt(row.unmatched_volume,0)}</td><td>{timeText(row.market_time)}</td></tr>)}</tbody>
    </table></div>}
    {!!auction?.items?.length&&<small>来源 {auction.source} · 数量采用供应商原值</small>}
  </div>;
}

export function AuctionWatch({visible,revision}:{visible:boolean;revision:number}){
  const feed=useFeed<Monitor>(visible?'/api/monitor/status':null,'live',8000,revision);
  if(!visible)return null;
  const m=feed?.data,s=m?.state;
  return <div className="ideas-rule cloud-monitor-summary"><div><b>{m?.enabled?'云端自动盯盘已启用':'云端盯盘未启用'}</b>
    <span> · {s?.stage??'等待服务状态'} · {m?.planned_start??'交易日09:15'}</span></div>
    <p>{s?.strategy?.action??'09:15开始竞价观察，09:30开始开盘量价确认。'}</p>
    {s?.started_at&&<small>实际开始 {timeText(s.started_at)} · 有效报价 {s.valid_quotes??0}/{s.watched??0} · 最近扫描 {timeText(s.last_scan_at)}</small>}
    {(s?.last_error||s?.calendar_error||feed?.error)&&<p className="report-warning">{s?.last_error??s?.calendar_error??feed?.error}</p>}
    {(s?.phase==='open_auction'||s?.phase==='pause')&&<AuctionData monitor={m}/>}
  </div>;
}
