// Runs in the isolated candidate container after the temporary runtime overlay is built.
import assert from 'node:assert/strict';
import { loadPdfSdk, apply, downloadPublicPdf } from '/tmp/byq-runtime/byq-pdf-read.js';
const sdk = await loadPdfSdk();
let tool;
await apply({ tools: { register(t) { tool = t; } } });
assert.equal(tool.name, 'pdf_read');
const signal = new AbortController().signal;
let closes = 0;
const policy = sdk.policy;
const fake = {
  policy, proxy: { proxyRouteFor: () => ({ proxied: false }) },
  network: {
    isNonPublicIpLiteral: sdk.network.isNonPublicIpLiteral,
    resolvePublicAddresses: async () => [{ address: '8.8.8.8', family: 4 }],
    requestPinned: async url => {
      const response = url.pathname === '/start'
        ? new Response(null, { status: 302, headers: { location: '/doc' } })
        : new Response('%PDF-fixture', { headers: { 'content-type': 'application/pdf' } });
      return { response, close: async () => { closes++; } };
    },
  },
};
const result = await downloadPublicPdf('https://example.org/start', signal, fake);
assert.equal(new TextDecoder().decode(result.bytes), '%PDF-fixture');
assert.equal(result.final_url, 'https://example.org/doc');
assert.equal(closes, 2);
fake.network.requestPinned = async () => ({
  response: new Response(null, { status: 302, headers: { location: 'http://127.0.0.1/private' } }),
  close: async () => { closes++; },
});
await assert.rejects(downloadPublicPdf('https://example.org/start', signal, fake), /PDF_REDIRECT_BLOCKED/);
assert.equal(closes, 3);
console.log('PDF plugin loaded; bounded redirect and synthetic PDF read passed');
