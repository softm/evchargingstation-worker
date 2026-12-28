// Run the same bounded page validation and atomic publish in Node.
// Unlike the actual Worker, all of the CPU here belongs to one Node process.
import {decodePart,parts,pageWidth} from '../lib/status-parts.js';
import {reserveCall,publish} from '../lib/minute-store.js';
import {compact,compactSegment} from '../lib/segments.js';
export {pageWidth};
export function replayParts(db,groups,pages){
  return {buffer:parts(),
    async page(m,total,limit){
      await reserveCall(db,m.minute,limit);
      return decodePart(pages[m.pages],groups,m.pages+1,pageWidth,total,m.coverage);
    },
    async commit(last,m,patches){
      const slot=1+last.seq%32;
      const payload=await compact(db,groups,last,slot,patches[slot-1],(...args)=>compactSegment(db,...args));
      return publish(db,last,m,null,patches,payload);
    }
  };
}
