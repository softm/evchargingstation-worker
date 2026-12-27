// One uint32 pattern reference per station. Avoid expanding a national ID map
// on each Cron invocation. Validate all changes before writing even one group.
export function chargerIndex(groups,buffer){
  const view=new DataView(buffer), count=view.getUint32(0);
  if(count!==groups.count)throw new Error('Catalog size mismatch');
  const meta=JSON.parse(new TextDecoder().decode(new Uint8Array(buffer,4+count*4)));
  function validatedColumn(id,cid,operator){
    const i=groups.position(id);
    if(i===null)return null;
    const pattern=meta.patterns[view.getUint32(4+4*i)];
    if(pattern[0]&&operator&&pattern[0]!==operator)return null;
    // Position zero is the operator, not a charger. Avoid copying this list per row.
    if(!pattern.includes(cid,1))return null;
    return groups.columnAt(i);
  }
  return {column:groups.column,generation:meta.generation,validatedColumn,
    accepts(id,cid,operator){return validatedColumn(id,cid,operator)!==null}};
}
