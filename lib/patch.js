// Sorted fixed-width records keep IDs lossless, including leading zeros.
// Key, two region bytes, one status byte and two uint32 timestamps (seconds).
import {validStationId} from './station-groups.js';
import {StatusError} from './status-service.js';

export const columns=Array.from({length:32},(_,i)=>'g'+String(i+1).padStart(2,'0'));
export const validStatus=s=>typeof s==='string' && /^[0-69]$/.test(s);
export function check(value,code='INVALID_PATCH',http=503){
  if(!value)throw new StatusError(code,http);
}
export const seconds=iso=>Math.floor(Date.parse(iso)/1000);
const uint=n=>String.fromCharCode(n>>>24,n>>>16&255,n>>>8&255,n&255);
const integer=(s,i)=>s.charCodeAt(i)*16777216+s.charCodeAt(i+1)*65536+s.charCodeAt(i+2)*256+s.charCodeAt(i+3);
const keyOf=(id,charger)=>id+'\0'+charger;
export function pack(rows) {
  const sorted=rows.map(([id,cid,region,code,at,seen])=>{
    check(validStationId(id)&&validStationId(cid)&&/^\d\d$/.test(region)&&validStatus(code));
    check([at,seen].every(n=>Number.isSafeInteger(n)&&n>=0&&n<=4294967295)&&seen>0);
    return [keyOf(id,cid),region+code+uint(at)+uint(seen)];
  }).sort(([a],[b])=>a<b?-1:a>b?1:0);
  const width=sorted.reduce((n,[k])=>Math.max(n,k.length),0);
  check(width>0&&width<=81);
  let last='';
  const raw=String.fromCharCode(width)+sorted.map(([key,suffix])=>{
    check(key!==last,'DUPLICATE_CHARGER');last=key;
    return key.padEnd(width,'\0')+suffix;
  }).join('');
  check(raw.length*4/3<1950000,'BASE_TOO_LARGE');
  return btoa(raw);
}

export function openGroup(encoded) {
  const raw=atob(encoded),width=raw.charCodeAt(0),stride=width+11;
  check(width>=3&&width<=81&&(raw.length-1)%stride===0,'INVALID_BASE');
  const edits=new Map();
  const size=(raw.length-1)/stride;
  function find(key) {
    let lo=0,hi=size;
    while(lo<hi){
      const mid=(lo+hi)>>>1,start=1+mid*stride;
      if(raw.slice(start,start+width)<key)lo=mid+1;
      else hi=mid;
    }
    return 1+lo*stride;
  }
  function get(i) {
    const start=i+width+2;
    return edits.get(i)??[raw[start],integer(raw,start+1),integer(raw,start+5)];
  }
  return {
    size,
    apply(rows) {
      for(const [id,cid,code,at,seen] of rows) {
        check(validStationId(id)&&validStationId(cid)&&validStatus(code)&&Number.isInteger(at)&&at>0&&Number.isInteger(seen)&&seen>0);
        const key=keyOf(id,cid).padEnd(width,'\0'),i=find(key);
        check(raw.slice(i,i+width)===key,'NEW_CHARGER');
        const [old,stamp,observed]=get(i);
        if(at<stamp)continue;
        if(!stamp && at<observed){
          // Fill only the missing source time on a later, matching report.
          // Historical data must not replace the code or renew freshness.
          if(code===old && seen>observed)edits.set(i,[old,at,observed]);
          continue;
        }
        check(at!==stamp || code===old,'STATUS_CONFLICT');
        if(at>stamp||seen>observed)edits.set(i,[code,at,Math.max(seen,observed)]);
      }
    },
    station(id) {
      const prefix=id+'\0', chargers=[];
      let regionCode;
      for(let i=find(prefix);i<raw.length&&raw.startsWith(prefix,i);i+=stride) {
        const [status,at,seen]=get(i);
        regionCode=raw.slice(i+width,i+width+2);
        chargers.push({id:raw.slice(i+prefix.length,i+width).replace(/\0+$/,''),status,
          statusChangedAt:at?new Date(at*1000).toISOString():null,observedAt:new Date(seen*1000).toISOString()});
      }
      check(chargers.length,'NOT_FOUND',404);
      return {stationId:id,regionCode,chargers};
    },
    encode(){
      if(!edits.size)return encoded;
      const pieces=[];let from=0;
      for(const [i,[code,at,seen]] of [...edits].sort(([a],[b])=>a-b)){
        const start=i+width+2;
        pieces.push(raw.slice(from,start),code,uint(at),uint(seen));from=start+9;
      }
      pieces.push(raw.slice(from));
      return btoa(pieces.join(''));
    }
  };
}
