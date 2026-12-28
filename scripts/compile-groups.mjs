import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { gunzipSync } from 'node:zlib';
import { GROUP_COUNT, stationGroups, validGroup, validStationId } from '../lib/station-groups.js';
import { validateDistricts } from './district-groups.mjs';

const digest = data => createHash('sha256').update(data).digest('hex');
const source = name => readFile(new URL('../data/' + name, import.meta.url));
const [zip, districts, manifest] = await Promise.all([
  source('station-groups.json.gz'), source('district-groups.json'), source('station-groups.meta.json')
]);
const meta = JSON.parse(manifest);
if (meta.schemaVersion !== 1 || meta.compressedBytes !== zip.length ||
    meta.sha256 !== digest(zip) || meta.districtSha256 !== digest(districts)) {
  throw new Error('Map checksum mismatch. Regenerate the mapping before building.');
}
validateDistricts(JSON.parse(districts));
const json = gunzipSync(zip, {maxOutputLength:32*1024*1024});
const mapping = JSON.parse(json);
const keys = Object.keys(mapping).sort();
if (!keys.length || keys.length !== meta.stations || json.length !== meta.bytes ||
    Array.isArray(mapping) || meta.groups.length !== GROUP_COUNT) throw new Error('Unexpected mapping size');

const width = keys.reduce((n,key) => Math.max(n,key.length),0);
if (width > 40) throw new Error('Invalid station ID length');
const data = Buffer.alloc(1 + keys.length * (width+1));
data[0] = width;
const counts = Array(GROUP_COUNT).fill(0);
for (const [i,id] of keys.entries()) {
  const n = mapping[id];
  if (!validStationId(id) || !validGroup(n)) throw new Error('Invalid group or station ID');
  counts[n-1]++;
  const offset = 1 + i*(width+1);
  data.write(id,offset,'ascii');
  data[offset+width] = n;
}
if (counts.some((n,i)=>!n || meta.groups[i].group !== i+1 || n !== meta.groups[i].stations) ||
    meta.groups.reduce((sum,item)=>sum+item.chargers,0) !== meta.chargers) {
  throw new Error('Incomplete group coverage');
}
const index = stationGroups(data);
for (const id of keys) {
  if (index.column(id) !== 'g'+String(mapping[id]).padStart(2,'0')) throw new Error('Lookup mismatch ' + id);
}
const folder = new URL('../.compiled/',import.meta.url);
await mkdir(folder,{recursive:true});
let combined=data;
const header=Buffer.from(meta.release+'\n');
const ranges=await readFile(new URL('ranges.bin',folder)).catch(e=>{if(e.code!=='ENOENT')throw e});
if(ranges&&ranges.subarray(0,header.length).equals(header)){
  assertLength(ranges.length===header.length+6*keys.length);
  combined=Buffer.concat([Buffer.from([0]),header,data,ranges.subarray(header.length)]);
}
function assertLength(ok){if(!ok)throw Error('Invalid range size')}
await writeFile(new URL('station-groups.bin',folder),combined);
console.log('Verified',keys.length,'station IDs in',GROUP_COUNT,'groups. Bundled index:',combined.length,'bytes');
