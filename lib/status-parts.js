import {check,columns} from './patch.js';
import {parsePage,changesByGroup} from './collect-minute.js';
import {StatusError} from './status-service.js';

// Keep the expensive validation and JSON work local to a single provider page.
// Only the coordinator may hold the API key, spend a call or commit coverage.
export const pageWidth=1024;
export function decodePart(text,groups,n,width,expected,seen){
  try{
    check(text.length<=12500000,'PAGE_TOO_LARGE');
    const {total,rows}=parsePage(text,n,width,expected);
    check(total<=16*width,'WINDOW_EXPIRED');
    const keys=[],stats={missed:0};
    const groupsForPage=changesByGroup(rows,groups,seen,stats,0,keys);
    const fragments=columns.map(k=>groupsForPage[k]?JSON.stringify(groupsForPage[k]).slice(1,-1):'');
    return {total,length:rows.length,keys:groups.dense?Uint32Array.from(keys,groups.dense):Float64Array.from(keys),fragments};
  }catch(e){
    return {error:e instanceof StatusError?e.code:'INVALID_RESPONSE'};
  }
}
export function parts(){
  const seen=new Set(),lists=columns.map(()=>[]);
  let dense,totalKeys=0;
  let received=0,expected=undefined;
  return {
    get total(){return expected},
    add(page){
      if(page.error)throw new StatusError(page.error);
      check(expected===undefined||expected===page.total,'TOTAL_CHANGED');
      expected=page.total;
      received+=page.length;
      check(received<=expected,'PAGE_MISMATCH');
      totalKeys+=page.keys.length;
      if(page.keys instanceof Uint32Array){
        dense??=new Uint8Array(262144);
        for(let p=0;p<page.keys.length;p++){
          const id=page.keys[p],offset=id>>>3,bit=1<<(id&7);
          check(id>0&&offset<dense.length,'MAPPING_REQUIRED');
          check(!(dense[offset]&bit),'OVERLAPPING_PAGES');
          dense[offset]|=bit;
        }
      }else for(const id of page.keys){
        check(Number.isSafeInteger(id)&&id>0,'MAPPING_REQUIRED');
        check(!seen.has(id),'OVERLAPPING_PAGES');
        seen.add(id);
      }
      for(let i=0;i<columns.length;i++)if(page.fragments[i])lists[i].push(page.fragments[i]);
      return received===expected;
    },
    finish(){
      check(received===expected,'INCOMPLETE_PAGE');
      return {count:totalKeys,patches:lists.map(v=>v.length?'['+v.join(',')+']':null)};
    }
  };
}
