// One uint32 pattern reference per station. Avoid expanding a national ID map
// on each Cron invocation. Validate all changes before writing even one group.
export function chargerIndex(groups,buffer){
  const view=new DataView(buffer), count=view.getUint32(0);
  if(count!==groups.count)throw new Error('Catalog size mismatch');
  const meta=JSON.parse(new TextDecoder().decode(new Uint8Array(buffer,4+count*4)));
  return {column:groups.column,generation:meta.generation,
    accepts(id,cid,operator){
      const i=groups.position(id);
      if(i===null)return false;
      const [op,...chargers]=meta.patterns[view.getUint32(4+4*i)];
      return (!op||!operator||op===operator)&&chargers.includes(cid);
    }};
}
