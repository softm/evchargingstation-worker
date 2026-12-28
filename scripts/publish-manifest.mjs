import {writeFile} from 'node:fs/promises';
import {join} from 'node:path';

// Pages can serve a cached path for 600s even when query strings differ.
// Clients use one path per UTC minute, rotating well beyond that lifetime.
// All paths are copies of the SAME public snapshot, never future observations.
export async function publishManifest(output, manifest) {
  const body = JSON.stringify(manifest) + '\n';
  await writeFile(join(output, 'manifest.json'), body);
  await Promise.all(Array.from({length: 30}, (_, slot) =>
    writeFile(join(output, 'manifest-' + slot + '.json'), body)));
}
