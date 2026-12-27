import {batchReader,diagnostics} from './lib/minute-store.js';
import { DATA_ROOT as root } from './lib/data-root.js';
import {createStatusService,StatusError} from './lib/status-service.js';
import {createHandler} from './lib/http.js';
import {shard} from './lib/shards.js';

const origins=new Set(['https://ev.softm.net','https://softm.github.io']);
const cacheKey=key=>'https://evchargingstation-status.softm.workers.dev/internal/'+encodeURIComponent(key);
const edge={
  async get(key){return (await caches.default.match(cacheKey(key)))?.json();},
  async set(key,value,{ttl}){await caches.default.put(cacheKey(key),Response.json(value,{headers:{'Cache-Control':'public, max-age='+ttl}}));}
};

export function scheduled(stationId,[regionCode,,observedAt,rows]){
  if(!Number.isFinite(Date.parse(observedAt))||!rows?.length)throw new StatusError('UNCONFIGURED',503);
  return {schemaVersion:1,kind:'station-status',stationId,regionCode,observedAt,complete:true,
    scheduled:true,source:'한국환경공단 정기 수집',chargers:rows.map(([id,status,at])=>({id,status,observedAt:Date.parse(at)>Date.parse(observedAt)?at:observedAt}))};
}
export function workerHandler(env,cache=edge,fetcher=fetch,groups){
  async function read(path){
    try{
      const res=await fetcher(root+path,{redirect:'manual',signal:AbortSignal.timeout(3500),cf:{cacheTtl:60,cacheEverything:true}});
      if(res.ok){
        const data=await res.json();
        if(data.schemaVersion===1)return data;
      }
    }catch{}
    throw new StatusError('INVENTORY_UNAVAILABLE',503);
  }
  const registry={total:0,snapshot:scheduled,async lookup(id){
    const {stations}=await read('status-v1/'+shard(id)+'.json');
    return stations && Object.hasOwn(stations,id) ? stations[id] : null;
  }};
  const service=createStatusService({registry,cache,fetcher,serviceKey:env.DATA_GO_KR_SERVICE_KEY||''});
  const health=async()=>{
    const meta=await read('manifest.json');
    if(meta.mode!=='snapshot'||!meta.totalStations)throw new StatusError('INVENTORY_UNAVAILABLE',503);
    registry.total=meta.totalStations;registry.collectedAt=meta.inventoryUpdatedAt;
    const status=await service.health();
    const minute=env.EV_DB?await diagnostics(env.EV_DB).catch(()=>({fresh:false,error:'DB_UNAVAILABLE'})):null;
    return {...status,minute,groupEnabled:!!batch,platform:'cloudflare',statusCoverageAt:meta.statusCoverageAt};
  };
  const station = async (id, region) => {
    // Keep the inventory and region check ahead of any mapping lookup.
    const result = await service.station(id, region);
    const stationGroup = groups?.column(id);
    return stationGroup ? {...result, stationGroup} : result;
  };
  const batch=env.EV_DB && groups && env.EV_GROUP_READS==='true' ? batchReader(env.EV_DB,groups,Date.now,env.EV_GENERATION) : null;
  return createHandler({station,health,batch},origins);
}
