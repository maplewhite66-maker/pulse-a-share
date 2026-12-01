import {useEffect, useMemo, useRef, useState} from 'react';
import {init, use, type EChartsCoreOption} from 'echarts/core';
import {BarChart, LineChart, GraphChart, TreemapChart} from 'echarts/charts';
import {GridComponent, LegendComponent, MarkPointComponent, TooltipComponent} from 'echarts/components';
import {CanvasRenderer} from 'echarts/renderers';
import {fmt, money, percent, timeText, tone, useFeed, type Mode} from '../data';

use([BarChart, LineChart, GraphChart, TreemapChart, GridComponent, LegendComponent, MarkPointComponent, TooltipComponent, CanvasRenderer]);
const red='#8e394a', green='#166d58', gray='#314656';
const ink='#cbd6e2', axis={axisLabel:{color:ink,fontSize:10}};
const palette=['#53dfbf','#9da9ff','#fbbf65','#8dc8ff','#cda1ff','#ff7e8d','#eeb6c0','#bbc4d1'];

type Board = {code:string; name:string; pct:number|null; amount:number|null; amount_share:number|null;
  main_net:number; super_net:number|null; large_net:number|null; leader:string; leader_code:string; market_time:string|null};
type Point={t:string;net:number;pct:number|null};
type Series={code:string;name:string;points:Point[];marks:(Point & {label:string})[]};
type Member={code:string;name:string;price:number|null;pct:number|null;main_net:number;market_time:string};
type Data={status:string;items:Board[];series:Series[];covered:number; total?:number; day?:string;market_time?:string|null;source?:string;
  drilldown?:{status:string;items:Member[]}};
const stateLabel:Record<string,string>={fresh:'时标已校验',unverified:'上游时标待核对',stale:'上次有效快照',
  archive:'历史快照',waiting:'等待可用数据',live_only:'真实模式可用'};
const mv=(n:number|null|undefined, sign=false)=>n==null?'未取得':money(n,sign);

function Chart({option,label,onSelect}:{option:EChartsCoreOption;label:string;onSelect?:(board:string)=>void}){
  const canvas=useRef<HTMLDivElement>(null);
  const chart=useRef<ReturnType<typeof init>|null>(null);
  const click=useRef(onSelect);
  useEffect(()=>{click.current=onSelect},[onSelect]);
  useEffect(()=>{
    if(!canvas.current)return;
    const node=canvas.current, instance=init(node);
    chart.current=instance;
    const resize=new ResizeObserver(()=>{if(node.clientWidth>0&&node.clientHeight>0)instance.resize()});
    resize.observe(node);
    instance.on('click', (event:{data?:unknown})=>{
      const data=event.data;
      if(data && typeof data==='object' && 'boardCode' in data && typeof data.boardCode==='string'){
        click.current?.(data.boardCode);
      }
    });
    return ()=>{resize.disconnect();instance.dispose();chart.current=null};
  },[]);
  useEffect(()=>{chart.current?.setOption(option,{notMerge:true})},[option]);
  return <div className="stream-chart" ref={canvas} role="img" aria-label={label}/>;
}

const chartTip={renderMode:'richText',backgroundColor:'#162230',borderColor:'#49687c',textStyle:{color:ink},confine:true};
const unit=(value:number)=>Number((value/1e8).toFixed(4));
const fill=(pct:number|null)=>pct==null||pct===0?gray:pct>0?red:green;
function mapChart(boards:Board[], selected:string):EChartsCoreOption {
  return {animation:false, tooltip:{...chartTip,formatter:'{b}'},series:[{
    type:'treemap',roam:false,nodeClick:false,breadcrumb:{show:false},visibleMin:0,
    top:0,bottom:0,left:0,right:0,sort:'desc',upperLabel:{show:false},
    label:{show:true,color:'#fff',overflow:'truncate'},
    data:boards.filter(r=>r.amount!=null&&r.amount>0).map(r=>({
      boardCode:r.code,name:`${r.name}\n${r.main_net>0?'流入':r.main_net<0?'流出':'持平'} ${mv(r.main_net,true)}`,
      value:r.amount,itemStyle:{color:fill(r.pct),borderWidth:r.code===selected?3:2,
        borderColor:r.main_net>0?'#ff9bab':r.main_net<0?'#6affd1':'#687c91',gapWidth:0},
    })),
  }]};
}
function linesChart(series:Series[]):EChartsCoreOption{
  const stamps=[...new Set(series.flatMap(s=>s.points.map(p=>p.t)))].sort();
  return {animation:false,color:palette,tooltip:{...chartTip,trigger:'axis'},legend:{top:0,type:'scroll',textStyle:{color:ink}},
    grid:{left:10,right:24,top:50,bottom:26,containLabel:true},
    xAxis:{...axis,type:'category',data:stamps.map(t=>t.slice(11,16))},yAxis:{...axis,type:'value',name:'亿元',nameTextStyle:{color:ink}},
    series:series.map(s=>{
      const values=new Map(s.points.map(p=>[p.t,unit(p.net)]));
      return {name:s.name,type:'line',showSymbol:false,connectNulls:false,data:stamps.map(t=>values.get(t)??null),
        markPoint:{symbolSize:24,label:{show:false},data:s.marks.map(m=>({name:m.label,coord:[m.t.slice(11,16),unit(m.net)],value:m.label}))}};
    }),
  };
}
function barsChart(boards:Board[]):EChartsCoreOption{
  const rows=[...boards.filter(r=>r.main_net>0).slice(0,5),
    ...boards.filter(r=>r.main_net<0).slice(-3)].reverse();
  return {animation:false,tooltip:{...chartTip,formatter:'{b}: {c} 亿'},
    grid:{left:5,right:24,top:12,bottom:18,containLabel:true},
    xAxis:{...axis,type:'value'},yAxis:{...axis,type:'category',axisLabel:{color:ink,fontSize:10,width:90,overflow:'truncate'},data:rows.map(r=>r.name)},
    series:[{type:'bar',data:rows.map(r=>({boardCode:r.code,value:unit(r.main_net),itemStyle:{color:r.main_net>0?red:green}}))}]};
}
function spheresChart(boards:Board[]):EChartsCoreOption{
  const top=boards.slice(0,20);
  const peak=Math.max(1,...top.map(x=>Math.abs(x.main_net)));
  return {tooltip:{...chartTip,formatter:'{b}'},series:[{
    type:'graph',layout:'force',roam:true,force:{repulsion:210,gravity:.13},draggable:true,
    data:top.map(r=>({name:r.name,boardCode:r.code,value:r.main_net,
      symbolSize:18+54*Math.sqrt(Math.abs(r.main_net)/peak),
      label:{show:true,color:ink},itemStyle:{color:fill(r.pct)}}))}]};
}

type ArchiveMeta={available:boolean;from_day?:string;to_day?:string;window_days:number;sector_count:number;stock_count:number;point_count:number;source?:string};
type ArchiveRow={rank:number;id?:string;code:string;name:string;sector?:string;leader_code?:string|null;leader_name?:string|null;
  days:number;main_net:number;net_amount:number;inflow_days:number;inflow_ratio:number;resonance_days?:number;period_pct:number;streak:number;as_of:string};
type ArchivePayload={status:string;kind:string;window:number;order:string;as_of:string|null;total:number;items:ArchiveRow[];meta:ArchiveMeta};
type ArchiveTarget={status:string;kind:string;series:{t:string;main_net:number;pct?:number}[]};

function history180Chart(title:string, rows:{t:string;main_net:number}[]):EChartsCoreOption{
  let acc=0;
  const cumulative=rows.map(r=>{acc+=r.main_net;return unit(acc)});
  return {
    animation:false,
    tooltip:{...chartTip,trigger:'axis'},
    legend:{top:0,textStyle:{color:ink},data:['单日主力净额(亿)','区间累计净额(亿)']},
    grid:{left:12,right:24,top:42,bottom:24,containLabel:true},
    xAxis:{...axis,type:'category',data:rows.map(r=>r.t.slice(5))},
    yAxis:[{...axis,type:'value',name:'单日(亿)',nameTextStyle:{color:ink}},{...axis,type:'value',name:'累计(亿)',nameTextStyle:{color:ink}}],
    series:[
      {name:'单日主力净额(亿)',type:'bar',data:rows.map(r=>({value:unit(r.main_net),itemStyle:{color:r.main_net>=0?red:green}}))},
      {name:'区间累计净额(亿)',type:'line',yAxisIndex:1,showSymbol:false,lineStyle:{width:2,color:'#53dfbf'},itemStyle:{color:'#53dfbf'},data:cumulative},
    ],
    title:{text:title,left:12,top:2,textStyle:{color:ink,fontSize:12,fontWeight:'normal'}},
  };
}

export function SectorLiveFlow({mode,revision,openStock,embedded=false}:{mode:Mode;revision:number;
  openStock:(code:string)=>void;embedded?:boolean}){
  const [kind,setKind]=useState<'industry'|'concept'>('industry');
  const [selected,setSelected]=useState('');
  const [view,setView]=useState<'map'|'lines'|'bars'|'spheres'|'archive'>('map');
  const [archKind,setArchKind]=useState<'industry'|'concept'|'stock'>('industry');
  const [archWin,setArchWin]=useState<5|20|60|180>(20);
  const [archOrder,setArchOrder]=useState<'inflow'|'outflow'>('inflow');
  const [archTarget,setArchTarget]=useState<{key:string;name:string}|null>(null);
  const path='/api/sectors/live-flow?kind='+kind;
  const feed=useFeed<Data>(path,mode,15_000,revision);
  const memberFeed=useFeed<Data>(selected?path+'&board='+encodeURIComponent(selected):null,mode,25_000,revision);
  const archFeed=useFeed<ArchivePayload>(
    !embedded&&(view==='archive'||!(feed?.data?.items?.length))&&mode==='live'
      ?`/api/fund-flow/archive?kind=${archKind}&window=${archWin}&order=${archOrder}&limit=30`:null,
    mode,120_000,revision
  );
  const targetKey=archTarget?.key??archFeed?.data?.items?.[0]?.id??archFeed?.data?.items?.[0]?.code??'';
  const targetName=archTarget?.name??archFeed?.data?.items?.[0]?.name??'';
  const targetFeed=useFeed<ArchiveTarget>(
    !embedded&&(view==='archive'||!(feed?.data?.items?.length))&&mode==='live'&&targetKey
      ?`/api/fund-flow/archive?target=${encodeURIComponent(targetKey)}`:null,
    mode,0,revision
  );
  const result=feed?.data, boards=result?.items??[], series=result?.series??[];
  const board=boards.find(r=>r.code===selected);
  const members=memberFeed?.data?.drilldown?.items??[];
  const archData=archFeed?.data;
  const showArchive=!embedded&&(view==='archive'||(!boards.length&&Boolean(archData?.items?.length)));
  const marks=useMemo(()=>view==='lines'?series.flatMap(s=>s.marks.map(m=>({board:s.name,...m}))).sort((a,b)=>b.t.localeCompare(a.t)).slice(0,8):[],[view,series]);
  const mapOption=useMemo(()=>view==='map'?mapChart(boards,selected):null,[view,boards,selected]);
  const linesOption=useMemo(()=>view==='lines'?linesChart(series):null,[view,series]);
  const spheresOption=useMemo(()=>view==='spheres'?spheresChart(boards):null,[view,boards]);
  const barsOption=useMemo(()=>view==='bars'?barsChart(boards):null,[view,boards]);
  const archChartOption=useMemo(()=>{
    const pts=targetFeed?.data?.series??[];
    return showArchive&&pts.length>1?history180Chart(`${targetName} · 近 ${pts.length} 个交易日真实主力资金轨迹`,pts):null;
  },[showArchive,targetFeed,targetName]);
  return <section id={embedded?undefined:'sector-live'} className={embedded?'sector-stream-inline':'panel research'}>
    {!embedded&&<header className="research-head"><div><h2>板块与个股资金动态</h2>
      <p>盘中分时轮动与近 180 个交易日真实个股/板块资金沉淀档案。</p></div></header>}
    <div className="research-bar">
      {view!=='archive'&&<label>板块分类<select value={kind} onChange={e=>{setKind(e.target.value as typeof kind);setSelected('')}}>
        <option value="industry">行业</option><option value="concept">概念</option></select></label>}
      <div className="tabs" role="group" aria-label="资金视图">
        {([['map','成交额热力图'],['lines','分时轮动'],['bars','净额对比'],['spheres','资金气泡'],...(!embedded?[['archive','180日资金档案']] as const:[])] as const).map(([key,label])=><button key={key}
          className={(showArchive&&key==='archive')||(!showArchive&&view===key)?'active':''}
          aria-pressed={(showArchive&&key==='archive')||(!showArchive&&view===key)}
          onClick={()=>setView(key)}>{label}</button>)}
      </div>
      <span className="badge" role="status">{showArchive?`180日真实档案 · ${archData?.meta.window_days??180}日`:feed?.error?'接口暂不可用':stateLabel[result?.status??'waiting']??'等待可用数据'}</span>
    </div>
    {showArchive&&archData?<>
      <div className="research-foot">
        {archData.meta.source??'真实历史资金档案'} · 覆盖交易日 {archData.meta.from_day} 至 {archData.meta.to_day}（共 {archData.meta.window_days} 个交易日 · {archData.meta.sector_count} 个板块 · {archData.meta.stock_count} 只核心个股 · {fmt(archData.meta.point_count,0)} 条日度观测）
      </div>
      <div className="research-bar">
        <label>档案维度<select value={archKind} onChange={e=>{setArchKind(e.target.value as typeof archKind);setArchTarget(null)}}>
          <option value="industry">行业板块 ({archData.meta.sector_count?48:''})</option>
          <option value="concept">概念板块</option>
          <option value="stock">核心个股 ({archData.meta.stock_count})</option>
        </select></label>
        <label>统计周期<select value={archWin} onChange={e=>setArchWin(Number(e.target.value) as typeof archWin)}>
          <option value={5}>近 5 个交易日</option>
          <option value={20}>近 20 个交易日</option>
          <option value={60}>近 60 个交易日</option>
          <option value={180}>近 180 个交易日</option>
        </select></label>
        <label>方向<select value={archOrder} onChange={e=>{setArchOrder(e.target.value as typeof archOrder);setArchTarget(null)}}>
          <option value="inflow">累计主力净流入</option>
          <option value="outflow">累计主力净流出</option>
        </select></label>
      </div>
      {archChartOption&&<Chart option={archChartOption} label="180日真实主力资金曲线"/>}
      <div className="table-wrap"><table className="research-table">
        <thead><tr><th>排名</th><th>{archKind==='stock'?'标的 / 所属板块':'板块名称'}</th><th>近{archWin}日主力净额</th><th>全单净额</th><th>净流入天数 / 胜率</th><th>{archKind==='stock'?'个股板块共振':'领涨龙头'}</th><th>区间涨跌</th><th>连红/连绿</th></tr></thead>
        <tbody>{archData.items.map(r=>{
          const rowKey=r.id??r.code;
          return <tr key={rowKey} className={targetKey===rowKey?'picked':''}>
            <td>{String(r.rank).padStart(2,'0')}</td>
            <td>
              <button className="plain" onClick={()=>setArchTarget({key:rowKey,name:r.name})}>{r.name}</button>
              {archKind==='stock'?<small className="micro"> {r.code.toUpperCase()}{r.sector?' · '+r.sector:''} · <button className="plain" onClick={()=>openStock(r.code)}>走势 ↗</button></small>:null}
            </td>
            <td className={tone(r.main_net)}>{mv(r.main_net,true)}</td>
            <td className={tone(r.net_amount)}>{mv(r.net_amount,true)}</td>
            <td>{r.inflow_days}/{r.days} 日（{fmt(r.inflow_ratio,1)}%）</td>
            <td>{archKind==='stock'?`${r.resonance_days??0}/${r.days} 日同向`:(r.leader_code&&r.leader_name?<button className="plain" onClick={()=>openStock(r.leader_code!)}>{r.leader_name} ↗</button>:r.leader_name??'—')}</td>
            <td className={tone(r.period_pct)}>{percent(r.period_pct)}</td>
            <td className={tone(r.streak)}>{r.streak>0?`连入 ${r.streak} 日`:r.streak<0?`连出 ${Math.abs(r.streak)} 日`:'持平'}</td>
          </tr>;
        })}</tbody>
      </table></div>
    </>:boards.length?<><div className="research-foot">{result?.source??feed?.source??'来源待核对'} · {result?.day??'日期待核对'} · {result?.market_time?timeText(result.market_time):'上游未给出可核对时标'} · 覆盖 {result?.covered} / {result?.total||'未公布'} 个板块</div>
      {view==='map'&&mapOption&&<><p className="research-foot">面积按榜内成交额计算。红涨绿跌，边框区分资金方向。</p>
        {boards.some(r=>r.amount!=null&&r.amount>0)?<Chart option={mapOption} label="成交额加权板块热力图" onSelect={setSelected}/>:<p className="empty">成交额缺失，可通过板块列表下钻。</p>}</>}
      {view==='lines'&&linesOption&&<>{series.some(s=>s.points.length>1)?<Chart option={linesOption} label="板块分时资金曲线"/>:
        <p className="empty">等待至少两次已校验的分时资金记录。</p>}
        {!!marks.length&&<div className="research-foot">{marks.map((m,i)=><div key={i}>{timeText(m.t)} · {m.board} · {m.label}</div>)}</div>}</>}
      {view==='spheres'&&spheresOption&&<><p className="research-foot">气泡面积随主力净额绝对值变化，颜色表示涨跌。可拖动气泡，点击查看成分股。</p>
        <Chart label="板块资金气泡" onSelect={setSelected} option={spheresOption}/></>}
      {view==='bars'&&barsOption&&<><Chart option={barsOption} label="板块资金净额对比" onSelect={setSelected}/>
        <p className="research-foot">按板块分别比较净流入与净流出。公开净额无法追踪同一笔资金从哪个板块转入。</p></>}
      <div className="research-bar"><label>查看板块成分<select value={board?selected:''} onChange={e=>setSelected(e.target.value)}>
        <option value="">选择板块</option>{boards.map(r=><option key={r.code} value={r.code}>{r.name}</option>)}</select></label>
        {board&&<><span>主力 {mv(board.main_net,true)} · 超大单 {mv(board.super_net,true)} · 大单 {mv(board.large_net,true)}</span>
          <span>当日涨跌 {board.pct==null?'未取得':percent(board.pct)} · 成交额占榜 {board.amount_share==null?'未取得':fmt(board.amount_share,1)+'%'}</span>
          {board.leader_code&&/^(sh|sz|bj)?\d{6}$/.test(board.leader_code)&&board.leader
            ?<button className="btn" onClick={()=>openStock(board.leader_code)}>领涨 · {board.leader}</button>:<span>领涨 · {board.leader||'待确认'}</span>}</>}
      </div>
      {board&&(members.length?<div className="table-wrap"><table className="research-table"><thead><tr><th>净流入前 10 成分</th><th>价格</th><th>涨跌</th><th>主力净额</th><th>行情时点</th></tr></thead>
        <tbody>{members.map(r=><tr key={r.code}><td><button className="plain" onClick={()=>openStock(r.code)}>{r.name||r.code}</button></td>
          <td>{r.price==null?'未取得':fmt(r.price)}</td><td className={tone(r.pct)}>{r.pct==null?'未取得':percent(r.pct)}</td>
          <td>{mv(r.main_net,true)}</td><td>{timeText(r.market_time)}</td></tr>)}</tbody></table></div>:
        <p className="empty">暂未取得可核对的成分股资金数据。</p>)}
    </>:<p className="empty">{feed?.error??'等待盘中资金快照，可切换到「180日资金档案」查阅近180个交易日真实个股与板块资金记录。'}</p>}
  </section>;
}
