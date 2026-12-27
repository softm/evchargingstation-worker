import { DATA_ROOT } from '../lib/data-root.js';
import { mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { gzipSync, gunzipSync } from 'node:zlib';
import { createHash } from 'node:crypto';
import { getSnapshot } from './inventory.mjs';
import { assign, initialGroups } from './district-groups.mjs';

const {values:{from, bootstrap, check, out}} = parseArgs({options:{
  from:{type:'string'}, out:{type:'string',default:fileURLToPath(new URL('../data/',import.meta.url))},
  bootstrap:{type:'boolean'}, check:{type:'boolean'}
}});
const pretty = data => JSON.stringify(data,null,2) + '\n';
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const districtsPath = join(out,'district-groups.json');
const mapPath = join(out,'station-groups.json.gz');
const metaPath = join(out,'station-groups.meta.json');
const previous = await readFile(districtsPath,'utf8').catch(error=>{
  if (error.code !== 'ENOENT') throw error;
});
if (bootstrap && (previous || check)) throw new Error('Bootstrap requires a new output directory');
if (!previous && !bootstrap) throw new Error('District assignments are required. Restore district-groups.json.');
const snapshot = await getSnapshot(from);
const districts = previous ? JSON.parse(previous) : initialGroups(snapshot.districts);
const {mapping,groups} = assign(snapshot.inventory,districts);
const bytes = Buffer.from(JSON.stringify(mapping));
const zip = gzipSync(bytes,{level:9});
const meta = {
  schemaVersion:1, source:DATA_ROOT+'manifest.json',
  release:snapshot.release, inventoryUpdatedAt:snapshot.inventoryUpdatedAt, generatedAt:snapshot.generatedAt,
  regions:snapshot.regionCount, districts:snapshot.districts.size,
  stations:snapshot.inventory.size, chargers:snapshot.totalChargers,
  bytes:bytes.length, compressedBytes:zip.length, sha256:digest(zip),
  districtSha256:digest(previous || pretty(districts)), groups
};
if (check) {
  const [existing, raw] = await Promise.all([readFile(mapPath), readFile(metaPath,'utf8')]);
  const saved = JSON.parse(raw);
  if (saved.sha256 !== digest(existing) || !gunzipSync(existing).equals(bytes) ||
      JSON.stringify(saved.groups) !== JSON.stringify(groups) ||
      saved.districtSha256 !== meta.districtSha256) throw new Error('Stored mapping differs from source');
} else {
  await mkdir(out,{recursive:true});
  if (!bootstrap) {
    const old = await readFile(metaPath,'utf8').catch(error => {
      if (error.code !== 'ENOENT') throw error;
    });
    if (old && Date.parse(JSON.parse(old).inventoryUpdatedAt)>Date.parse(meta.inventoryUpdatedAt)) {
      throw new Error('Refusing to replace a newer mapping with older source data');
    }
  }
  // Publish only after every region and group has passed validation.
  if (bootstrap) await writeFile(districtsPath, pretty(districts),{flag:'wx'});
  for (const [path,content] of [[mapPath,zip],[metaPath,pretty(meta)]]) {
    const tmp = path + '.' + process.pid + '.tmp';
    try {
      await writeFile(tmp,content,{flag:'wx'});
      await rename(tmp,path);
    } finally { await rm(tmp,{force:true}); }
  }
}
console.log(check ? 'Verified' : 'Generated', meta.release, meta.stations, 'stations,', meta.chargers, 'chargers,', groups.length, 'groups');
