import {WorkerEntrypoint} from 'cloudflare:workers';
import bytes from '../.compiled/station-groups.bin';
import inventory from '../.compiled/charger-ids.bin';
import {stationGroups} from './station-groups.js';
import {chargerIndex} from './charger-index.js';
import {decodePart,parts,pageWidth} from './status-parts.js';
import {publish,reserveCall} from './minute-store.js';
import {StatusError} from './status-service.js';
import {compact,compactSegment} from './segments.js';
export const groups=chargerIndex(stationGroups(bytes),inventory);
export class StatusPage extends WorkerEntrypoint {
  async page(m,total,limit,fixture){
    try{
      const n=m.pages+1;
      const db=this.env.EV_DB;
      await reserveCall(db,m.minute,limit);
      let text=fixture;
      if(fixture===undefined){
        const url=new URL('https://apis.data.go.kr/B552584/EvCharger/getChargerStatus');
        url.search=new URLSearchParams({serviceKey:decodeURIComponent(this.env.DATA_GO_KR_SERVICE_KEY.trim()),
          pageNo:String(n),numOfRows:String(pageWidth),dataType:'JSON',period:String(m.period)});
        const r=await fetch(url,{redirect:'manual',signal:AbortSignal.timeout(10000)});
        if(!r.ok)return {error:'UPSTREAM_ERROR'};
        text=await r.text();
      }
      return decodePart(text,groups,n,pageWidth,total,m.coverage);
    }catch(e){return {error:e instanceof StatusError?e.code:'COLLECT_FAILED'}}
  }
  segment(...args){return compactSegment(this.env.EV_DB,...args)}
  fold(last,slot,extra){
    return compact(this.env.EV_DB,groups,last,slot,extra,(...args)=>this.ctx.exports.StatusPage.segment(...args));
  }
  async merge(last,m,patches){
    try{
      const slot=1+last.seq%32;
      const encoded=await this.ctx.exports.StatusPage.fold(last,slot,patches[slot-1]);
      const seq=await publish(this.env.EV_DB,last,m,null,patches,encoded);
      return {seq};
    }catch(e){return {error:e instanceof StatusError?e.code:'COLLECT_FAILED'}}
  }
}
export function partitioned(ctx,fixtures){
  const service=ctx.exports.StatusPage;
  return {groups,pageSize:pageWidth,partition:{buffer:parts(),
    page:(m,total,limit)=>service.page(m,total,limit,fixtures?fixtures[m.pages]??'':undefined),
    async commit(...args){
      const reply=await service.merge(...args);
      if(reply.error)throw new StatusError(reply.error,503);
      return reply.seq;
    }
  }};
}
