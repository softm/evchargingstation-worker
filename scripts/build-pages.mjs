import {registryPath} from '../lib/registry-release.js';
import {publishManifest} from './publish-manifest.mjs';
import {copyFile, mkdir, readFile, readdir, rm, writeFile} from 'node:fs/promises';
import {gunzipSync} from 'node:zlib';
import {strict as assert} from 'node:assert';
import {compressRegionFiles} from './compress-data.mjs';
import {buildSearchIndex} from './build-search-index.mjs';
import {getSnapshot} from './inventory.mjs';
import {shard} from '../lib/shards.js';
import {DATA_ROOT} from '../lib/data-root.js';

const source='public/data', output='.pages/data';
const read=async path=>JSON.parse(await readFile(path,'utf8'));
const manifest=await read(source+'/manifest.json');
assert.equal(manifest.mode,'snapshot');
assert.ok(Number.isFinite(Date.parse(manifest.statusCoverageAt)));
await rm('.pages',{recursive:true,force:true});
await mkdir(output,{recursive:true});
// Publish only the public allowlist. The ledger, raw state and Worker source stay off Pages.
for (const rel of await readdir(source+'/releases')) {
  if (!/^\d{8}T\d{6}-[a-f0-9]{10}$/.test(rel)) continue;
  const dir='/releases/'+rel+'/regions';
  await mkdir(output+dir,{recursive:true});
  for (const name of await readdir(source+dir)) {
    if (/^\d{2}\.json(\.gz)?$/.test(name)) await copyFile(source+dir+'/'+name,output+dir+'/'+name);
  }
}
const fees=await read(source+'/fees.json');
const attempt=await read(source+'/collection-attempt.json');
assert.ok(fees.schemaVersion===1 && fees.currency==='KRW' && Array.isArray(fees.operators));
assert.ok(attempt.schemaVersion===1 && ['success','error'].includes(attempt.status));
for(const name of ['fees.json','collection-attempt.json']) await copyFile(source+'/'+name,output+'/'+name);
await compressRegionFiles(output,manifest);
const previous=manifest.searchIndex?.path;
await buildSearchIndex(output,manifest);
if (previous) assert.equal(manifest.searchIndex.path,previous,'Incompatible national search index');
await publishManifest(output, manifest);
const snapshot=await getSnapshot(output);
const groups=JSON.parse(gunzipSync(await readFile('data/station-groups.json.gz')));
const districts=await read('data/district-groups.json');
let chargers=0, missing=0;
const seen=new Set();
for (let i=0;i<256;i++) {
  const key=i.toString(16).padStart(2,'0');
  const bytes=await readFile(output+'/status-v1/'+key+'.json');
  const backup=await readFile(output+'/'+registryPath(manifest,key));
  assert.ok(gunzipSync(backup,{maxOutputLength:bytes.length}).equals(bytes),'Registry copy mismatch '+key);
  const registry=JSON.parse(bytes);
  assert.equal(registry.schemaVersion,1);
  for (const [id,[region,,stamp,rows]] of Object.entries(registry.stations)) {
    const item=snapshot.inventory.get(id);
    assert.equal(shard(id),key);
    assert.ok(item && !seen.has(id) && item.district.startsWith(region));
    assert.equal(item.chargers,rows.length);
    assert.equal(stamp,manifest.statusCoverageAt);
    if (!Object.hasOwn(groups,id) || groups[id]!==districts[item.district]) missing++;
    seen.add(id);
    chargers+=rows.length;
  }
}
assert.equal(seen.size,manifest.totalStations);
assert.equal(chargers,manifest.totalChargers);
if (missing) console.warn('::warning::Station mappings need refresh for '+missing+' IDs');
await writeFile('.pages/build-info.json',JSON.stringify({
  sourceRevision:process.env.GITHUB_SHA,release:snapshot.release,generatedAt:manifest.generatedAt,
  dataBaseUrl:DATA_ROOT,stations:seen.size,chargers,missingMappings:missing,registryFiles:256
}));
const page='<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>충전한눈 공개 데이터</title><h1>충전한눈 공개 데이터</h1><p>충전소 '+seen.size+'곳 · 충전기 '+chargers+'대</p><p>상태 확인 기준 '+new Date(manifest.statusCoverageAt).toLocaleString("ko-KR",{timeZone:"Asia/Seoul"})+' KST</p><a href="./data/manifest.json">데이터 목록</a> · <a href="https://ev.softm.net/data-status.html">수집 현황</a></html>';
for (const file of ['index.html','data-status.html']) await writeFile('.pages/'+file,page);
console.log(snapshot.release,seen.size,chargers,'256 verified registries, missing mappings',missing);
