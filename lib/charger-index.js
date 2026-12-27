import {home} from './station-slots.js';
export function chargerIndex(groups,buffer){
  const view=new DataView(buffer), count=view.getUint32(0);
  if(count!==groups.count)throw new Error('Catalog size mismatch');
  const start=4+4*count;
  // Legacy format has a JSON object immediately after the pattern offsets.
  const size=view.getUint8(start)===123?0:view.getUint32(start);
  if(size&&(size<=count||(size&(size-1))!==0||start+4+size*4>=view.byteLength))throw Error('Invalid slot table');
  const offset=size?start+4+size*4:start;
  const meta=JSON.parse(new TextDecoder().decode(new Uint8Array(buffer,offset)));
  const mask=size-1;
  function position(id){
    if(typeof id!=='string'||id.length>40||!id.length)return null;
    if(!size)return groups.position(id);
    let slot=home(id,mask);
    for(let probe=0;probe<size;probe++){
      const i=view.getUint32(start+4+slot*4)-1;
      if(i<0)return null;
      if(groups.matches(i,id))return i;
      slot=(slot+1)&mask;
    }
    return null;
  }
  function identity(id,cid,operator){
    const i=position(id);
    if(i===null)return -1;
    const pattern=meta.patterns[view.getUint32(4+4*i)];
    if(pattern[0]&&operator&&pattern[0]!==operator)return -1;
    const index=pattern.indexOf(cid,1);
    if(index<1||index>=65536)return -1;
    return i*65536+index;
  }
  function validatedColumn(id,cid,operator){
    const key=identity(id,cid,operator);
    return key<0?null:groups.columnAt(Math.floor(key/65536));
  }
  return {column:groups.column,range:groups.range,rangeGeneration:groups.rangeGeneration,generation:meta.generation,validatedColumn,identity,
    name:key=>groups.columnAt(Math.floor(key/65536)),
    accepts(id,cid,operator){return identity(id,cid,operator)>=0}};
}
