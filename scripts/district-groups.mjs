import { GROUP_COUNT, validGroup } from '../lib/station-groups.js';

// Bootstrap only. Never recompute existing district assignments on a daily refresh.
// Approximate geographical neighbours by testing both axes at each
// charger-weighted midpoint. Keep districts intact and prefer compact groups.
function median(values) {
  const sorted = values.slice().sort((a,b) => a-b);
  return sorted[Math.floor(sorted.length / 2)];
}

export function initialGroups(districts) {
  const points = [...districts].map(([code, district]) => {
    if (!district.lat.length) throw new Error('No coordinates for district ' + code);
    return {code, count:district.count, x:median(district.lng) * 0.8, y:median(district.lat)};
  });
  const target = points.reduce((sum,p) => sum+p.count,0) / GROUP_COUNT;
  function split(entries, size) {
    if (entries.length < size) throw new Error('Too few districts to fill the groups');
    const total = entries.reduce((sum,d) => sum + d.count, 0);
    const range = key => Math.max(...entries.map(p=>p[key])) - Math.min(...entries.map(p=>p[key]));
    if (size === 1) {
      const imbalance = total / target - 1;
      const span = range('x')**2 + range('y')**2;
      return {score:imbalance**2 + 0.025*span, clusters:[entries]};
    }
    const half = size / 2;
    let best;
    for (const axis of ['x','y']) {
      const sorted = entries.slice().sort((a,b) => a[axis] - b[axis] || Number(a.code) - Number(b.code));
      let min = Infinity, cut = half, sum = 0;
      for (let i=1; i<=sorted.length-half; i++) {
        sum += sorted[i-1].count;
        if (i < half) continue;
        const difference = Math.abs(total - 2*sum);
        if (difference < min) { min = difference; cut = i; }
      }
      const left = split(sorted.slice(0,cut), half);
      const right = split(sorted.slice(cut), half);
      const score = left.score + right.score;
      if (!best || score < best.score) best = {score, clusters:left.clusters.concat(right.clusters)};
    }
    return best;
  }
  const {clusters} = split(points, GROUP_COUNT);
  return Object.fromEntries(clusters.flatMap((group,i) => group.map(point=>[point.code, i+1])));
}

export function validateDistricts(mapping) {
  const used = new Set();
  for (const [code, group] of Object.entries(mapping)) {
    if (!/^\d{5}$/.test(code) || !validGroup(group)) throw new Error('Invalid district assignment ' + code);
    used.add(group);
  }
  if (used.size !== GROUP_COUNT) throw new Error('Expected all 32 groups');
}

export function assign(inventory, districts) {
  validateDistricts(districts);
  const groups = Array.from({length: GROUP_COUNT}, (_,i) => ({group:i+1,stations:0,chargers:0}));
  const mapping = Object.create(null);
  for (const id of [...inventory.keys()].sort()) {
    const {district, chargers} = inventory.get(id);
    const group = districts[district];
    if (!validGroup(group)) throw new Error('Unassigned district ' + district + '. Review district-groups.json first.');
    mapping[id] = group;
    const row = groups[group-1];
    row.stations++;
    row.chargers += chargers;
  }
  if (groups.some(g=>!g.stations)) throw new Error('Snapshot would empty a group');
  return {mapping, groups};
}
