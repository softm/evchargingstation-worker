import {readFileSync} from 'node:fs'
import {createHandler} from './http.js'
import {createStatusService} from './status-service.js'

// Local HTTPS preview only. Keep provider credentials in the server process.
export function createPreviewHandler(serviceKey) {
  const registry=JSON.parse(readFileSync(new URL('./stations.json',import.meta.url),'utf8'))
  const entries=new Map()
  const cache={
    get(key){
      const hit=entries.get(key)
      if(hit?.until>Date.now())return hit.value
      entries.delete(key)
    },
    set(key,value,{ttl}){
      for(const [k,v] of entries)if(v.until<=Date.now())entries.delete(k)
      entries.set(key,{value,until:Date.now()+ttl*1000})
    }
  }
  const service=createStatusService({registry,cache,serviceKey,maxCalls:30})
  return createHandler(service,new Set())
}
