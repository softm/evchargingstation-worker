// Open addressing only accelerates lookup. Always compare the whole station ID.
export function home(id,mask){
  let value=0;
  for(let i=0;i<id.length;i++)value=Math.imul(value,31)+id.charCodeAt(i)|0;
  return (value^(value>>>16))&mask;
}
export function compileSlots(ids){
  const table=new Uint32Array(2**Math.ceil(Math.log2(2*ids.length+1)));
  const mask=table.length-1;
  for(let i=0;i<ids.length;i++){
    let slot=home(ids[i],mask);
    while(table[slot])slot=(slot+1)&mask;
    table[slot]=i+1;
  }
  return table;
}
