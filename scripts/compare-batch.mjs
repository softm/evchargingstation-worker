// No network. Replay the very same rows processed by Python into the Worker
// codec. Compare every touched ID, including unchanged and late reports.
import {readFileSync,writeFileSync,existsSync,rmSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
import {changesByGroup} from '../lib/collect-minute.js';
import {pack,openGroup,seconds} from '../lib/patch.js';
import {stationGroups} from '../lib/station-groups.js';
import {chargerIndex} from '../lib/charger-index.js';

export function compare(input,groups){
  const sets=new Map(),out=new Map();
  const m={changes:0,missed:0};
  const updates=changesByGroup(input.input,groups,seconds(input.completed),m);
  for(const [id,cid,status,at,observed] of input.before){
    const key=groups.column(id);
    assert(key&&groups.accepts(id,cid));
    if(!sets.has(key))sets.set(key,[]);
    sets.get(key).push([id,cid,'00',status,at?seconds(at):0,seconds(observed)]);
  }
  for(const [key,rows] of sets){
    const current=openGroup(pack(rows));
    current.apply(updates[key]||[]);
    out.set(key,openGroup(current.encode()));
  }
  assert.equal(input.expected.length,input.before.length);
  assert.equal(input.expected.length,m.changes);
  for(const [id,cid,status,at] of input.expected){
    const projected=out.get(groups.column(id)).station(id).chargers.find(x=>x.id===cid);
    assert(projected&&projected.status===status&&seconds(projected.statusChangedAt)===seconds(at),'Status mismatch');
  }
  return {ok:true,groups:out.size,changes:m.changes,coverage:input.coverage};
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){
  const path='.cache/ev-comparison-input.json';
  const read=p=>JSON.parse(readFileSync(p,'utf8'));
  const bin=n=>Uint8Array.from(readFileSync('.compiled/'+n+'.bin')).buffer;
  const candidate=read('.cache/ev-candidate.json');
  try{
    if(!existsSync(path))candidate.comparison={ok:false,reason:'NO_DELTA'};
    else{
      const groups=chargerIndex(stationGroups(bin('station-groups')),bin('charger-ids'));
      const data=read(path);
      assert.equal(data.coverage,candidate.coverage);
      candidate.comparison=compare(data,groups);
    }
  }catch{
    candidate.comparison={ok:false,reason:'REPLAY_FAILED'};
  }finally{
    rmSync(path,{force:true});
    writeFileSync('.cache/ev-candidate.json',JSON.stringify(candidate));
  }
  console.log(JSON.stringify(candidate.comparison));
  if(!candidate.comparison.ok)console.log('::warning::Comparison window restarted. Existing feed remains authoritative.');
}
