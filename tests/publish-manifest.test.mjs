import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,readFile,readdir,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {publishManifest} from '../scripts/publish-manifest.mjs';

test('all minute paths and the legacy URL publish identical release paths and actual coverage', async t => {
  const dir = await mkdtemp(join(tmpdir(),'ev-manifest-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  for (const release of ['one','two']) {
    const manifest = {statusCoverageAt:'2026-12-28T05:27:00Z', regions:[{path:'releases/'+release+'/regions/11.json.gz'}]};
    await publishManifest(dir, manifest);
    const body = await readFile(join(dir,'manifest.json'),'utf8');
    assert.deepEqual(JSON.parse(body),manifest);
    assert.equal((await readdir(dir)).length,31);
    for (let i=0;i<30;i++) assert.equal(await readFile(join(dir,'manifest-'+i+'.json'),'utf8'),body);
  }
});
