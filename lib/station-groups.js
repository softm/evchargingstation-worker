// No coercion: "001" and "1" refer to different stations.
export const GROUP_COUNT = 32;
export const validStationId = id => typeof id === 'string' && /^[a-zA-Z0-9_-]{1,40}$/.test(id);
export const validGroup = group => Number.isInteger(group) && group >= 1 && group <= GROUP_COUNT;

// The build compiles station-groups.json.gz to fixed-width ASCII records. The
// Worker reuses the bound ArrayBuffer and does not parse 100k properties at startup.
export function stationGroups(buffer) {
  const source = new Uint8Array(buffer);
  let bytes=source,ranges,generation;
  if(source[0]===0){
    const split=source.indexOf(10);
    generation=new TextDecoder().decode(source.subarray(1,split));
    if(!/^\d{8}T\d{6}-[a-f0-9]{10}$/.test(generation))throw Error('Invalid generation');
    const width=source[split+1],records=(source.length-split-2)/(width+7);
    if(!Number.isInteger(records)||records<1)throw Error('Invalid range index');
    bytes=source.subarray(split+1,source.length-records*6);
    ranges=new DataView(source.buffer,source.byteOffset+source.length-records*6,records*6);
  }
  const width = bytes[0];
  const step = width + 1;
  const labels = Array.from({length:32},(_,i)=>'g'+String(i+1).padStart(2,'0'));
  const count = (bytes.length - 1) / step;
  if (!width || width > 40 || !Number.isInteger(count) || count < 1) throw new Error('Invalid group index');

  function matches(i,id) {
    if(i<0||i>=count||id.length>width)return false;
    const start=1+step*i;
    for(let j=0;j<id.length;j++)if(bytes[start+j]!==id.charCodeAt(j))return false;
    return id.length===width||bytes[start+id.length]===0;
  }

  function position(statId) {
    if (!validStationId(statId) || statId.length > width) return null;
    let lo = 0, hi = count - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >>> 1;
      const offset = 1 + mid * step;
      let diff = 0;
      for (let i = 0; i < width && !diff; i++) {
        diff = (i < statId.length ? statId.charCodeAt(i) : 0) - bytes[offset+i];
      }
      if (diff < 0) hi = mid - 1;
      else if (diff > 0) lo = mid + 1;
      else {
        return mid;
      }
    }
    return null;
  }

  function column(statId) { return columnAt(position(statId)); }

  function columnAt(p) {
    if(!Number.isInteger(p)||p<0||p>=count)return null;
    const id=bytes[1+p*step+width];
    return labels[id-1]??null;
  }

  // Missing stations must be reconciled after refresh. Never default to g01.
  function groupChanges(changes) {
    const byGroup = Object.create(null);
    const unmatched = [];
    for (const row of changes) {
      const key = column(row?.statId);
      if (key) (byGroup[key] ??= []).push(row);
      else unmatched.push(row);
    }
    return {byGroup, unmatched};
  }
  function rangeAt(i){
    if(i===null||!ranges)throw Error('Unknown slice');
    const off=i*6,width=ranges.getUint8(off);
    return {width,start:ranges.getUint32(off)&0xffffff,size:(width+11)*ranges.getUint16(off+4)};
  }
  function range(id){return rangeAt(position(id))}
  return {column,columnAt,position,matches,groupChanges,count,range:ranges?range:null,rangeAt:ranges?rangeAt:null,rangeGeneration:generation};
}
