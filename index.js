export {StatusRead} from './lib/status-read.js';
import bytes from './.compiled/station-groups.bin';
import { stationGroups } from './lib/station-groups.js';
import { workerHandler } from './worker.js';

const groups = stationGroups(bytes);
let handle;
export default {
  fetch(request, env, ctx) {
    if (request.method !== 'GET') return new Response(null,{status:405,headers:{Allow:'GET'}});
    handle ??= workerHandler(env, undefined, fetch, groups);
    return handle(request,ctx?.exports?.StatusRead);
  }
};
