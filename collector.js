import bytes from './.compiled/station-groups.bin';
import inventory from './.compiled/charger-ids.bin';
import {stationGroups} from './lib/station-groups.js';
import {chargerIndex} from './lib/charger-index.js';
import {collectMinute} from './lib/collect-minute.js';

const groups=chargerIndex(stationGroups(bytes),inventory);
export default {
  async scheduled(event,env){
    if(env.EV_MINUTE_ENABLED!=='true')return;
    event.noRetry?.();
    const {result,seq,pages,changes}=await collectMinute({
      db:env.EV_DB,groups,serviceKey:env.DATA_GO_KR_SERVICE_KEY,
      limit:Number(env.EV_STATUS_DAY_BUDGET),scheduledTime:event.scheduledTime
    });
    console.log(JSON.stringify({result,seq,pages,changes}));
  }
};
