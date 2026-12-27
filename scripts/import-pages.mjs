// One-time, keyless transfer. Never change collection times or fetch an arbitrary URL.
import {mkdir, writeFile} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import {parseSnapshot} from './inventory.mjs';
import {setTimeout as wait} from 'node:timers/promises';

import {DATA_ROOT} from '../lib/data-root.js';
const base = process.argv.includes('--current') ? DATA_ROOT : 'https://ev.softm.net/data/';
const output = 'public/data';
async function download(path) {
  for (let n = 0; ; n++) {
    try {
      const res = await fetch(base + path, {redirect:'error',signal:AbortSignal.timeout(60000),cache:'no-store'});
      if (!res.ok) throw Error(path + ' returned HTTP ' + res.status);
      const bytes = Buffer.from(await res.arrayBuffer());
      if (bytes.length > 32*1024*1024) throw Error('Oversized resource');
      return bytes;
    } catch (err) {
      if (n >= 2) throw err;
      await wait(1500*(n+1));
    }
  }
}
async function save(path, bytes) {
  const dest = join(output,path);
  await mkdir(dirname(dest),{recursive:true});
  await writeFile(dest, bytes);
}
const manifest = JSON.parse(await download('manifest.json'));
const result = await parseSnapshot(manifest, async path => {
  const bytes = await download(path);
  await save(path,bytes);
  return bytes;
});
for (const path of ['fees.json','collection-attempt.json']) {
  const data = JSON.parse(await download(path));
  if (data.schemaVersion !== 1) throw Error('Invalid '+path);
  await save(path,JSON.stringify(data));
}
await save('manifest.json', JSON.stringify(manifest));
console.log('Imported verified public release',result.release,result.inventory.size,result.totalChargers);
