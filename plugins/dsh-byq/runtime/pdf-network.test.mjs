import test from 'node:test';
import assert from 'node:assert/strict';
import { isPublicAddress, isNonPublicIpLiteral, resolvePublicAddresses, requestPinned, requestVia } from './pdf-network.mjs';

const signal = new AbortController().signal;
test('reject special and mapped addresses, accept public unicast', () => {
  for (const ip of ['127.0.0.1','10.1.2.3','100.64.1.1','169.254.169.254','192.0.2.1','198.18.0.1',
    '224.0.0.1','::1','::ffff:127.0.0.1','fc00::1','fe80::1','2001:db8::1','2002::1','3fff::1']) {
    assert.equal(isPublicAddress(ip), false, ip);
  }
  for (const ip of ['8.8.8.8','1.1.1.1','2606:4700:4700::1111']) assert.equal(isPublicAddress(ip), true, ip);
  assert.equal(isNonPublicIpLiteral('[::1]'), true);
});
test('DNS answers must all be public, including mixed and empty results', async () => {
  const publicAnswer = { address: '8.8.8.8', family: 4 };
  assert.deepEqual(await resolvePublicAddresses('example.org', signal, async () => [publicAnswer]), [publicAnswer]);
  for (const answers of [[], [publicAnswer, { address: '127.0.0.1', family: 4 }], [{ address: '8.8.8.8', family: 6 }]]) {
    await assert.rejects(resolvePublicAddresses('example.org', signal, async () => answers), /PDF_ADDRESS_BLOCKED/);
  }
  await assert.rejects(resolvePublicAddresses('127.0.0.1', signal), /PDF_ADDRESS_BLOCKED/);
});
test('abort, invalid pins and unverifiable proxy fail closed', async () => {
  const controller = new AbortController(); controller.abort();
  await assert.rejects(resolvePublicAddresses('example.org', controller.signal));
  await assert.rejects(requestPinned(new URL('http://127.0.0.1'), [{ address: '127.0.0.1', family: 4 }], {}, signal));
  await assert.rejects(requestPinned(new URL('http://127.0.0.1'), [{ address: '8.8.8.8', family: 4 }], {}, signal));
  await assert.rejects(requestVia(), /PDF_PROXY_UNVERIFIABLE/);
});
test('DNS wait stops immediately when cancelled', async () => {
  const controller = new AbortController();
  const pending = resolvePublicAddresses('example.org', controller.signal, () => new Promise(() => {}));
  controller.abort(new Error('cancelled'));
  await assert.rejects(pending, /cancelled/);
});
test('request uses the validated address for lookup and preserves hostname', async () => {
  const { createPinnedRequester } = await import('./pdf-network.mjs');
  const { EventEmitter } = await import('node:events');
  const { Readable } = await import('node:stream');
  let destroyed = false;
  const fakeRequest = (url, options, callback) => {
    assert.equal(url.hostname, 'example.org');
    assert.equal(options.agent, false);
    options.lookup('example.org', {}, (error, address, family) => {
      assert.ifError(error);
      assert.equal(address, '8.8.8.8');
      assert.equal(family, 4);
    });
    const request = new EventEmitter();
    request.destroy = () => { destroyed = true; };
    request.end = () => {
      const response = Readable.from([Buffer.from('%PDF-test')]);
      response.statusCode = 200;
      response.headers = { 'content-type': 'application/pdf' };
      callback(response);
    };
    return request;
  };
  const request = createPinnedRequester({ httpsRequest: fakeRequest });
  const result = await request(new URL('https://example.org/doc'), [{ address: '8.8.8.8', family: 4 }], {}, signal);
  assert.equal(await result.response.text(), '%PDF-test');
  await result.close();
  assert.ok(destroyed);
});
test('invalid response headers close the transport and reject', async () => {
  const { createPinnedRequester } = await import('./pdf-network.mjs');
  const { EventEmitter } = await import('node:events');
  const { Readable } = await import('node:stream');
  let destroyed = false;
  const request = createPinnedRequester({ httpsRequest: (_url, _options, callback) => {
    const req = new EventEmitter();
    req.destroy = () => { destroyed = true; };
    req.end = () => {
      const res = Readable.from([]);
      res.statusCode = 200;
      res.headers = { 'invalid header': 'x' };
      callback(res);
    };
    return req;
  }});
  await assert.rejects(request(new URL('https://example.org'), [{ address: '8.8.8.8', family: 4 }], {}, signal));
  assert.ok(destroyed);
});
