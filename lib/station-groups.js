// No coercion: "001" and "1" refer to different stations.
export const GROUP_COUNT = 32;
export const validStationId = id => typeof id === 'string' && /^[a-zA-Z0-9_-]{1,40}$/.test(id);
export const validGroup = group => Number.isInteger(group) && group >= 1 && group <= GROUP_COUNT;

// The build compiles station-groups.json.gz to fixed-width ASCII records. The
// Worker reuses the bound ArrayBuffer and does not parse 100k properties at startup.
export function stationGroups(buffer) {
  const bytes = new Uint8Array(buffer);
  const width = bytes[0];
  const step = width + 1;
  const count = (bytes.length - 1) / step;
  if (!width || width > 40 || !Number.isInteger(count) || count < 1) throw new Error('Invalid group index');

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
    return validGroup(id) ? 'g'+String(id).padStart(2,'0') : null;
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
  return {column, columnAt, position, groupChanges, count};
}
