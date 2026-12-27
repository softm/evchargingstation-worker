// Run the same bounded page validation and atomic publish in Node.
// Unlike the actual Worker, all of the CPU here belongs to one Node process.
import {decodePart,parts,pageWidth} from '../lib/status-parts.js';
import {reserveCall,publish} from '../lib/minute-store.js';
export {pageWidth};
export function replayParts(db,groups,pages){
  return {buffer:parts(),
    async page(m,total,limit){
      await reserveCall(db,m.minute,limit);
      return decodePart(pages[m.pages],groups,m.pages+1,pageWidth,total,m.coverage);
    },
    commit:(last,m,patches)=>publish(db,last,m,null,patches)
  };
}
