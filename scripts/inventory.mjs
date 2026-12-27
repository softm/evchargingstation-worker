import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { gunzipSync } from 'node:zlib';
import { validStationId } from '../lib/station-groups.js';

import { DATA_ROOT as base } from '../lib/data-root.js';
const positive = n => Number.isSafeInteger(n) && n > 0;
function check(condition, message) {
  if (!condition) throw new Error(message);
}

// Only paths from a validated manifest can reach the file reader or HTTP client.
export async function getSnapshot(directory) {
  async function read(name) {
    if (directory) return readFile(join(directory, name));
    const response = await fetch(new URL(name, base), {
      redirect:'error', signal:AbortSignal.timeout(60000)
    });
    if (!response.ok) throw new Error('Could not read ' + name + ' HTTP ' + response.status);
    return Buffer.from(await response.arrayBuffer());
  }
  const manifest = JSON.parse(await read('manifest.json'));
  return parseSnapshot(manifest, read);
}

export async function parseSnapshot(manifest, read) {
  const {schemaVersion,mode,regions,totalStations,totalChargers,inventoryUpdatedAt,generatedAt} = manifest;
  check(schemaVersion === 1 && mode === 'snapshot' && positive(totalStations) &&
    positive(totalChargers) && Array.isArray(regions) && regions.length &&
    Number.isFinite(Date.parse(inventoryUpdatedAt)) && Number.isFinite(Date.parse(generatedAt)),
    'A complete production snapshot is required');
  const codes = new Set(), inventory = new Map(), districts = new Map();
  let release, chargers = 0;
  for (const entry of regions) {
    const {path, code} = entry;
    const match = /^releases\/(\d{8}T\d{6}-[0-9a-f]{10})\/regions\/(\d{2})\.json\.gz$/.exec(path);
    check(match && match[2] === code && !codes.has(code) && positive(entry.stationCount)
      && positive(entry.chargerCount) && entry.encoding === 'gzip', 'Invalid region manifest entry');
    codes.add(code);
    release ??= match[1];
    check(release === match[1], 'Mixed inventory releases');
    const raw = await read(path);
    check(raw.length === entry.compressedBytes, 'Region compressed size mismatch ' + code);
    const bytes = gunzipSync(raw, {maxOutputLength:256*1024*1024});
    check(bytes.length === entry.originalBytes, 'Region uncompressed size mismatch ' + code);
    const region = JSON.parse(bytes);
    check(region.schemaVersion === 1 && region.mode === 'snapshot' && region.complete === true
      && region.regionCode === code && region.inventoryUpdatedAt === inventoryUpdatedAt
      && region.generatedAt === generatedAt && Array.isArray(region.stations)
      && region.stations.length === entry.stationCount, 'Incomplete or mixed region ' + code);
    let regionChargers = 0;
    for (const station of region.stations) {
      const {id, districtCode:district, lat, lng} = station;
      check(validStationId(id) && !inventory.has(id), 'Invalid or duplicate station ID ' + id);
      check(station.regionCode === code && typeof district === 'string' &&
        /^\d{5}$/.test(district) && district.startsWith(code), 'Missing or inconsistent district for ' + id);
      check(Array.isArray(station.chargers) && station.chargers.length > 0, 'No chargers for ' + id);
      const ids = new Set();
      for (const charger of station.chargers) {
        check(validStationId(charger.id) && !ids.has(charger.id), 'Missing or duplicate charger for ' + id);
        ids.add(charger.id);
      }
      inventory.set(id,{district, chargers:ids.size});
      if (!districts.has(district)) districts.set(district,{count:0,lat:[],lng:[]});
      const point = districts.get(district);
      if (Number.isFinite(lat) && Number.isFinite(lng) && lat>=32 && lat<=39 && lng>=124 && lng<=133) {
        point.lat.push(lat);
        point.lng.push(lng);
      }
      point.count += ids.size;
      regionChargers += ids.size;
    }
    check(regionChargers === entry.chargerCount, 'Region charger count mismatch ' + code);
    chargers += regionChargers;
  }
  check(inventory.size === totalStations && chargers === totalChargers, 'National counts mismatch');
  return {inventory, districts, release, totalChargers, inventoryUpdatedAt, generatedAt, regionCount:codes.size};
}
