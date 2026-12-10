import test from 'node:test';
import assert from 'node:assert/strict';
import {sortGroundVolume,selectGroundVolumeBacktestTop5} from '../src/ground-volume-sort.ts';

test('ground-volume sorting preserves official ranks, breaks ties by rank, and leaves the input intact', () => {
  const rows = [
    {rank:2, score:70, win_rate:80, mean_return:2, max_drawdown:6},
    {rank:1, score:80, win_rate:70, mean_return:0, max_drawdown:6},
    {rank:3, score:60, win_rate:80, mean_return:-1, max_drawdown:3},
    {rank:4, score:null, win_rate:null, mean_return:null, max_drawdown:null},
  ];
  const ranks = (key) => sortGroundVolume(rows,key).map(r=>r.rank);
  assert.deepEqual(ranks('score'),[1,2,3,4]);
  assert.deepEqual(ranks('win_rate'),[2,3,1,4]);
  assert.deepEqual(ranks('mean_return'),[2,1,3,4]);
  assert.deepEqual(ranks('max_drawdown'),[3,1,2,4]);
  assert.deepEqual(rows.map(row=>row.rank),[2,1,3,4]);
  assert.deepEqual(sortGroundVolume([],'score'),[]);
});

const asOf='2026-12-10T15:15:30+08:00';
const now=Date.parse('2026-12-10T16:00:00+08:00');
const sample=(rank,mean=2)=>({rank,code:`sh60${String(rank).padStart(4,'0')}`,score:100-rank,
  max_drawdown:5,history:{covered_days:400,window_days:485,horizons:{'5':{
    samples:8,win_rate:62.5,mean_return:mean,payoff_ratio:1.5,
  }}}});

test('backtest top five uses mature covered history and historical return, without changing official rows',()=>{
  const rows=Array.from({length:8},(_,i)=>sample(i+1,i+1));
  const original=structuredClone(rows);
  assert.deepEqual(selectGroundVolumeBacktestTop5(rows,asOf,now).map(r=>r.rank),[8,7,6,5,4]);
  assert.deepEqual(rows,original);
  assert.deepEqual(selectGroundVolumeBacktestTop5([sample(1)],asOf,now).map(r=>r.rank),[1]);
  assert.deepEqual(selectGroundVolumeBacktestTop5([],asOf,now),[]);
});

test('backtest top five excludes incomplete, one-sided, unprofitable and invalid samples',()=>{
  const mutations=[r=>r.history.horizons['5'].samples=7,r=>r.history.horizons['5'].payoff_ratio=null,
    r=>r.history.horizons['5'].payoff_ratio=1,r=>r.history.horizons['5'].mean_return=0,
    r=>r.history.horizons['5'].mean_return=NaN,r=>r.history.covered_days=387,
    r=>r.history.window_days=0,r=>r.history.covered_days=500,r=>r.rank=21,
    r=>r.max_drawdown=null,r=>r.history.horizons['5'].win_rate=101];
  for(const mutate of mutations){const row=sample(1);mutate(row);
    assert.deepEqual(selectGroundVolumeBacktestTop5([row],asOf,now),[]);
  }
  const boundary=sample(1);boundary.history.covered_days=388;
  assert.equal(selectGroundVolumeBacktestTop5([boundary],asOf,now).length,1);
});

test('backtest top five rejects future or missing snapshot times and resolves ties reproducibly',()=>{
  const rows=[sample(3),sample(1),sample(2)];
  assert.deepEqual(selectGroundVolumeBacktestTop5(rows,asOf,now).map(r=>r.rank),[1,2,3]);
  for(const invalid of [null,'invalid','2026-12-11T15:15:30+08:00']){
    assert.deepEqual(selectGroundVolumeBacktestTop5(rows,invalid,now),[]);
  }
  assert.deepEqual(selectGroundVolumeBacktestTop5(rows,asOf,NaN),[]);
});
