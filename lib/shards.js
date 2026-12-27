// Stable partition of the published inventory. No user input becomes a path.
export function shard(id) {
  let hash=0;
  for (const ch of id) hash=(Math.imul(hash,31)+ch.charCodeAt(0)) & 255;
  return hash.toString(16).padStart(2,'0');
}
