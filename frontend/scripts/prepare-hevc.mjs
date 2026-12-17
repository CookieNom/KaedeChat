// Keep classic worker scripts out of Vite's module transforms and serve them
// from our own origin under the same CSP as the application.
import { copyFileSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import ts from 'typescript';
import { fileURLToPath } from 'node:url';

const target = new URL('../static/hevc/', import.meta.url);
mkdirSync(target, { recursive: true });
// heic-to/csp embeds its classic worker as a string literal. Extract the
// pinned package's worker without evaluating the module or creating blob URLs.
const heic = ts.createSourceFile(
  'heic-to.js',
  readFileSync(fileURLToPath(import.meta.resolve('heic-to/csp')), 'utf8'),
  ts.ScriptTarget.Latest
);
const workers = [];
function visit(node) {
  if (
    ts.isStringLiteral(node) &&
    node.text.includes('heif_context_free') &&
    node.text.includes('onmessage=') &&
    node.text.includes('imageData:')
  )
    workers.push(node.text);
  ts.forEachChild(node, visit);
}
visit(heic);
if (workers.length !== 1) throw new Error('Check the heic-to worker protocol before upgrading.');
writeFileSync(new URL('heic-worker.js', target), workers[0]);

const plugin = import.meta.resolve('@hevcjs/mediabunny-plugin');
const decoder = import.meta.resolve('@hevcjs/core/decoder');
copyFileSync(new URL('./decode-worker.js', plugin), new URL('decode-worker.js', target));
for (const name of ['hevc-decode.js', 'hevc-decode.wasm']) {
  copyFileSync(new URL('./wasm/' + name, decoder), new URL(name, target));
}

for (const name of [
  '@hevcjs/core',
  '@hevcjs/mediabunny-plugin',
  'heic-to',
  '@jsquash/jxl',
  'mediabunny'
]) {
  const license = new URL('../node_modules/' + name + '/LICENSE', import.meta.url);
  copyFileSync(license, new URL(name.split('/').pop() + '-LICENSE.txt', target));
}
