import {WorkerEntrypoint} from 'cloudflare:workers';
import bytes from '../.compiled/station-groups.bin';
import inventory from '../.compiled/charger-ids.bin';
import {stationGroups} from './station-groups.js';
import {chargerIndex} from './charger-index.js';
import {decodePart,parts,pageWidth} from './status-parts.js';
import {publish} from './minute-store.js';
import {StatusError} from './status-service.js';
export const groups=chargerIndex(stationGroups(bytes),inventory);
export class StatusPage extends WorkerEntrypoint {
  async decode(response,n,width,total,seen){
    return decodePart(await response.text(),groups,n,width,total,seen);
  }
  async merge(last,m,patches){
    try{
      const seq=await publish(this.env.EV_DB,last,m,null,patches);
      return {seq};
    }catch(e){return {error:e instanceof StatusError?e.code:'COLLECT_FAILED'}}
  }
}
export function partitioned(ctx){
  const service=ctx.exports.StatusPage;
  return {groups,pageSize:pageWidth,partition:{buffer:parts(),
    decode:(...args)=>service.decode(...args),
    async commit(...args){
      const reply=await service.merge(...args);
      if(reply.error)throw new StatusError(reply.error,503);
      return reply.seq;
    }
  }};
}
