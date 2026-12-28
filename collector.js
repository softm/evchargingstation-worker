import {partitioned} from './lib/partition.js';
export {StatusPage} from './lib/partition.js';
import {collectMinute} from './lib/collect-minute.js';

export default {
  async scheduled(event,env,ctx){
    if(env.EV_MINUTE_ENABLED!=='true')return;
    event.noRetry?.();
    const {result,seq,pages,changes}=await collectMinute({
      db:env.EV_DB,...partitioned(ctx),serviceKey:env.DATA_GO_KR_SERVICE_KEY,
      limit:Number(env.EV_STATUS_DAY_BUDGET),scheduledTime:event.scheduledTime
    });
    console.log(JSON.stringify({result,seq,pages,changes}));
  }
};
