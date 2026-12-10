export type GroundSort = 'score' | 'win_rate' | 'mean_return' | 'max_drawdown';
type Ranked = {rank: number} & Record<GroundSort, number | null>;

export function sortGroundVolume<T extends Ranked>(rows: readonly T[], key: GroundSort): T[] {
  return [...rows].sort((a, b) => {
    const av = a[key], bv = b[key];
    if (av == null || bv == null) {
      return av == null && bv == null ? a.rank - b.rank : av == null ? 1 : -1;
    }
    return (key === 'max_drawdown' ? av - bv : bv - av) || a.rank - b.rank;
  });
}

type Backtested = {
  rank:number;code:string;max_drawdown:number|null;
  history:{covered_days:number;window_days:number;horizons:{'5':{
    samples:number;win_rate:number|null;mean_return:number|null;payoff_ratio:number|null;
  }}};
};

/** Rank only observed historical results; cash-flow/chip scores never enter this list. */
export function selectGroundVolumeBacktestTop5<T extends Backtested>(
  rows:readonly T[], asOf:string|null|undefined, current=Date.now(),
):T[] {
  const stamp=Date.parse(asOf??'');
  if(!Number.isFinite(stamp)||!Number.isFinite(current)||stamp>current)return [];
  const finite=(value:unknown):value is number=>typeof value==='number'&&Number.isFinite(value);
  return rows.filter(row=>{
    const h=row.history,m=h?.horizons?.['5'];
    return Number.isInteger(row.rank)&&row.rank>=1&&row.rank<=20&&m!=null&&
      Number.isInteger(m.samples)&&m.samples>=8&&
      finite(m.mean_return)&&m.mean_return>0&&finite(m.payoff_ratio)&&m.payoff_ratio>1&&
      finite(m.win_rate)&&m.win_rate>=0&&m.win_rate<=100&&
      finite(row.max_drawdown)&&row.max_drawdown>=0&&row.max_drawdown<=100&&
      Number.isInteger(h.covered_days)&&Number.isInteger(h.window_days)&&h.window_days>0&&
      h.covered_days<=h.window_days&&h.covered_days/h.window_days>=.8;
  }).sort((a,b)=>{
    const am=a.history.horizons['5'],bm=b.history.horizons['5'];
    return bm.mean_return!-am.mean_return!||bm.payoff_ratio!-am.payoff_ratio!||
      a.max_drawdown!-b.max_drawdown!||bm.samples-am.samples||a.code.localeCompare(b.code)||a.rank-b.rank;
  }).slice(0,5);
}
