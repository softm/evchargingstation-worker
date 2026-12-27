import {XMLParser,XMLValidator} from 'fast-xml-parser';
import {check,validStatus,seconds,columns} from './patch.js';
import {sourceTime,StatusError} from './status-service.js';
import {validStationId} from './station-groups.js';
import {claim,head,reserveCall,failure,publish} from './minute-store.js';

const endpoint='https://apis.data.go.kr/B552584/EvCharger/getChargerStatus';
const parser=new XMLParser({parseTagValue:false,ignoreAttributes:true,processEntities:false});
function count(n){
  check(/^\d+$/.test(String(n))&&Number.isSafeInteger(+n),'INVALID_RESPONSE');
  return +n;
}
export function parsePage(str,number,pageSize,previous) {
  let doc;
  try {
    if(str.trimStart().startsWith('<')){
      check(!/<!DOCTYPE|<!ENTITY/i.test(str)&&XMLValidator.validate(str)===true);
      doc=parser.parse(str);
    }else doc=JSON.parse(str);
  }catch{throw new StatusError('INVALID_RESPONSE')}
  const root=doc?.response??doc,header=root?.header??root,body=root?.body??root;
  const code=doc?.OpenAPI_ServiceResponse?.cmmMsgHeader?.returnReasonCode??header?.resultCode;
  check(/^0{1,2}$/.test(String(code)),String(code)==='22'?'DAILY_LIMIT':'PROVIDER_ERROR');
  const total=count(body.totalCount??header.totalCount);
  check(previous===undefined||previous===total,'TOTAL_CHANGED');
  check(count(body.pageNo??header.pageNo)===number,'PAGE_MISMATCH');
  const items=body.items?.item??body.items;
  const remaining=total-(number-1)*pageSize;
  const rows=Array.isArray(items)?items:remaining===1&&items&&typeof items==='object'?[items]:[];
  check(rows.length===Math.min(pageSize,total-(number-1)*pageSize),'INCOMPLETE_PAGE');
  check(total>0 || !items || (typeof items==='object'&&!Object.keys(items).length),'INVALID_EMPTY');
  return {total,rows};
}
export function changesByGroup(rows,groups,seen,m,boundary=0,keys) {
  // Many chargers report the same second. Cache only within this validated batch.
  const stamps=new Map(),latest=new Map(),result=Object.create(null);
  let index=0;
  for(const row of rows){
    const page=boundary?Math.floor(index++/boundary):0;
    const {statId:id,chgerId:cid}=row, code=String(row.stat);
    let stamp=stamps.get(row.statUpdDt);
    if(stamp===undefined){
      stamp=seconds(sourceTime(row.statUpdDt));
      stamps.set(row.statUpdDt,stamp);
    }
    check(validStationId(id)&&validStationId(cid)&&validStatus(code)&&Number.isInteger(stamp)&&stamp>0&&stamp<=seen+60,'INVALID_CHANGE');
    let key,column;
    if(groups.identity){
      key=groups.identity(id,cid,row.busiId);
      if(key>=0)column=groups.name(key);
    }else{
      key=id+'\0'+cid;
      column=groups.accepts&&!groups.accepts(id,cid,row.busiId)?null:groups.column(id);
    }
    if(!column||(!groups.identity&&!columns.includes(column))){
      m.missed++;continue;
    }
    const pending=latest.get(key);
    if(pending){
      check(!boundary||pending.page===page,'OVERLAPPING_PAGES');
      check(pending[3]!==stamp||pending[2]===code,'STATUS_CONFLICT');
      if(pending[3]<stamp){pending[2]=code;pending[3]=stamp}
      continue;
    }
    const patch=[id,cid,code,stamp,seen];
    if(boundary)patch.page=page;
    latest.set(key,patch);
    if(keys)keys.push(key);
    (result[column]??=[]).push(patch);
  }
  m.changes=latest.size;
  check(!m.missed,'MAPPING_REQUIRED');
  return result;
}
// Service credentials never enter a response body or failure log.
export async function collectMinute({db,groups,serviceKey,limit,scheduledTime,now=Date.now,fetcher=fetch,pageSize=9999,partition}){
  const started=now(), minute=Math.floor(scheduledTime/60000);
  check(serviceKey&&db&&Number.isSafeInteger(limit)&&limit>0,'UNCONFIGURED');
  check(Number.isSafeInteger(minute)&&Math.floor(started/60000)===minute,'STALE_TRIGGER');
  const last=await head(db);
  const m={minute,period:2,coverage:Math.floor(started/1000),pages:0,changes:0,missed:0};
  if(!await claim(db,minute,last))return {result:'duplicate'};
  try {
    if(groups.generation)check(groups.generation===last.generation,'GENERATION_MISMATCH');
    const gap=m.coverage-last.coverage;
    check(gap>=0&&gap<600,'FULL_REFRESH_REQUIRED');
    m.period=Math.min(10,Math.max(2,Math.ceil((gap+10)/60)));
    let decoded;
    try{decoded=decodeURIComponent(serviceKey.trim())}catch{throw new StatusError('AUTH_ERROR')}
    check(decoded,'AUTH_ERROR');
    let all,complete=false;
    let total;
    do{
      check(m.pages<16&&now()-started<40000&&Math.floor(now()/60000)===minute,'WINDOW_EXPIRED');
      const url=new URL(endpoint);
      url.search=new URLSearchParams({serviceKey:decoded,pageNo:String(m.pages+1),numOfRows:String(pageSize),dataType:'JSON',period:String(m.period)});
      await reserveCall(db,minute,limit);
      const response=await fetcher(url,{redirect:'manual',signal:AbortSignal.timeout(10000)});
      check(response.ok,'UPSTREAM_ERROR');
      if(partition){
        const page=await partition.decode(response,m.pages+1,pageSize,total,m.coverage);
        if(page.error==='MAPPING_REQUIRED')m.missed++;
        complete=partition.buffer.add(page);
        total=page.total;m.pages++;
        continue;
      }
      const text=await response.text();
      check(text.length<12500000,'PAGE_TOO_LARGE');
      const page=parsePage(text,m.pages+1,pageSize,total);
      total=page.total;m.pages++;
      if(!all)all=page.rows;else all.push(...page.rows);
    }while(partition?!complete:all.length<total);
    check(partition?complete:all.length===total,'PAGE_MISMATCH');
    // Do not extend coverage if time spent paging has opened a hole.
    check(now()/1000-last.coverage<=m.period*60&&Math.floor(now()/60000)===minute,'WINDOW_EXPIRED');
    let seq;
    if(partition){
      const {count,patches}=partition.buffer.finish();
      m.changes=count;
      m.elapsed=now()-started;
      seq=await partition.commit(last,m,patches);
    }else{
      const changes=changesByGroup(all,groups,m.coverage,m,m.pages>1?pageSize:0);
      m.elapsed=now()-started;
      seq=await publish(db,last,m,changes);
    }
    return {result:'ok',seq,...m};
  }catch(error){
    m.elapsed=now()-started;
    throw new StatusError(await failure(db,m,error),503);
  }
}
