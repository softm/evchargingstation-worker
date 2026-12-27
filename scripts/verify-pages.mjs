import {strict as assert} from 'node:assert';
import {setTimeout as wait} from 'node:timers/promises';
import {readFile} from 'node:fs/promises';
import {DATA_ROOT} from '../lib/data-root.js';
const expected=JSON.parse(await readFile('.pages/data/manifest.json'));
const region=expected.regions[0].path;
const paths=['manifest.json','collection-attempt.json','fees.json',region,expected.searchIndex.path,'status-v1/00.json','status-v1/ff.json'];
for (const path of paths) {
  const bytes=await readFile('.pages/data/'+path);
  for(let n=0;;n++) {
    try {
      const res=await fetch(DATA_ROOT+path+'?verify='+Date.now(),{headers:{Origin:'https://ev.softm.net'},redirect:'error',signal:AbortSignal.timeout(30000)});
      assert.ok(res.ok && ['*','https://ev.softm.net'].includes(res.headers.get('access-control-allow-origin')),'HTTP or CORS error at '+path);
      assert.ok(bytes.equals(Buffer.from(await res.arrayBuffer())),'Different data at '+path);
      break;
    } catch(e) {
      if(n===5) throw e;
      await wait(5000);
    }
  }
}
console.log('Pages verified',DATA_ROOT,expected.generatedAt);
