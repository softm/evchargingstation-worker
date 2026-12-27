// Only for a temporary test Worker with its own short-lived D1. No provider access.
import bytes from '../.compiled/station-groups.bin';
import inventory from '../.compiled/charger-ids.bin';
import {stationGroups} from '../lib/station-groups.js';
import {chargerIndex} from '../lib/charger-index.js';
import {collectMinute} from '../lib/collect-minute.js';
import {batchReader} from '../lib/minute-store.js';
import {digest,expires} from '../.compiled/test-guard.js';
const groups=chargerIndex(stationGroups(bytes),inventory);
export default {
  async fetch(req,env){
    if(req.method!=='POST'||Date.now()>expires)
      return new Response('',{status:404});
    const key=new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(req.headers.get('Authorization')||'')));
    if(btoa(String.fromCharCode(...key))!==digest)return new Response('',{status:404});
    const url=new URL(req.url),db=env.SANDBOX;
    const time=Number(url.searchParams.get('time'));
    try{
      if(url.pathname.startsWith('/read-')){
        const ids=await req.json();
        const data=await batchReader(db,groups,()=>time,groups.generation)(ids);
        return Response.json(data);
      }
      if(url.pathname==='/ready')return Response.json({ok:true});
      if(!url.pathname.startsWith('/feed'))return new Response('',{status:400});
      const pages=(await req.text()).split('\n');
      const result=await collectMinute({db,groups,serviceKey:'test-only',limit:500,scheduledTime:time,
        now:()=>time,fetcher:async url=>new Response(pages[Number(url.searchParams.get('pageNo'))-1])});
      return Response.json(result);
    }catch(e){return Response.json({code:e.code||'TEST_FAILED'},{status:503})}
  }
};
