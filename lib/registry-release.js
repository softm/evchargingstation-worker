// Only the publisher's validated release and a locally computed shard can
// select a file. Never follow arbitrary URLs from a manifest.
export function registryPath(manifest, key) {
  const id=manifest?.registryRelease;
  if(manifest?.schemaVersion!==1 || manifest.mode!=='snapshot' ||
     typeof id!=='string' || !/^\d{8}T\d{6}-[0-9a-f]{10}$/.test(id) ||
     !/^[0-9a-f]{2}$/.test(key) || !Array.isArray(manifest.regions) ||
     !manifest.regions.length || !manifest.regions.every(r=>/^\d{2}$/.test(r.code) &&
       r.path==='releases/'+id+'/regions/'+r.code+'.json.gz')) return null;
  return 'releases/'+id+'/status-v1/'+key+'.json.gz';
}

export function manifestSlots(now) {
  const slot=Math.floor(now/60000)%30;
  return ['manifest-'+slot+'.json','manifest-'+((slot+15)%30)+'.json'];
}
