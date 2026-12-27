import {WorkerEntrypoint} from 'cloudflare:workers';
import bytes from '../.compiled/station-groups.bin';
import {stationGroups} from './station-groups.js';
import {selectBases} from './selected-base.js';
import {check,columns} from './patch.js';
const lookup=stationGroups(bytes);
// Only return the requested records over the internal binding. The coordinator
// keeps a single snapshot and checks the sequence again when combining slices.
export class StatusRead extends WorkerEntrypoint {
  async base(column,ids,latest){
    check(columns.includes(column)&&ids.length>0&&ids.length<=32);
    check(lookup.rangeGeneration===latest.generation,'GENERATION_MISMATCH');
    const [base]=await selectBases(this.env.EV_DB,[column],latest,new Map([[column,ids]]),lookup);
    return {seq:base.seq,encoded:base.group.encode()};
  }
  async window(spec,lo,hi,generation){
    check(lo>=33&&hi<=96&&hi>=lo&&hi-lo<4&&spec.every(s=>columns.includes(s.column)));
    const fields=spec.map(s=>'CASE WHEN seq>? THEN '+s.column+' END AS '+s.column).join(',');
    const q="SELECT slot,seq,"+fields+" FROM status_patch NOT INDEXED WHERE slot BETWEEN ? AND ? AND generation=? AND kind='DELTA' ORDER BY slot";
    const {results}=await this.env.EV_DB.prepare(q).bind(...spec.map(s=>s.seq),lo,hi,generation).all();
    for(const row of results)for(const {column,ids} of spec)if(row[column]){
      const changes=JSON.parse(row[column]).filter(entry=>ids.has(entry[0]));
      row[column]=changes.length?JSON.stringify(changes):null;
    }
    return results;
  }
}
