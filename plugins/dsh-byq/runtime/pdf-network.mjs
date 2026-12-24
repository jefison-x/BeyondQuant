// BYQ PDF transport for public, DNS-pinned requests. No DSH implementation is copied.
import { BlockList, isIP } from 'node:net';
import { lookup } from 'node:dns/promises';
import { request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';
import { Readable } from 'node:stream';

const blocked4 = new BlockList();
for (const [address, bits] of [
  ['0.0.0.0',8], ['10.0.0.0',8], ['100.64.0.0',10], ['127.0.0.0',8],
  ['169.254.0.0',16], ['172.16.0.0',12], ['192.0.0.0',24], ['192.0.2.0',24],
  ['192.88.99.0',24], ['192.168.0.0',16], ['198.18.0.0',15], ['198.51.100.0',24],
  ['203.0.113.0',24], ['224.0.0.0',4], ['240.0.0.0',4],
]) blocked4.addSubnet(address, bits, 'ipv4');
const global6 = new BlockList();
global6.addSubnet('2000::', 3, 'ipv6');
const blocked6 = new BlockList();
for (const [address, bits] of [
  ['2001::',23], ['2001:db8::',32], ['2002::',16], ['3fff::',20],
]) blocked6.addSubnet(address, bits, 'ipv6');

export function isPublicAddress(raw) {
  const address = raw.replace(/^\[|\]$/g, '');
  const family = isIP(address);
  if (family === 4) return !blocked4.check(address, 'ipv4');
  if (family === 6) return global6.check(address, 'ipv6') && !blocked6.check(address, 'ipv6');
  return false;
}

export function isNonPublicIpLiteral(hostname) {
  const address = hostname.replace(/^\[|\]$/g, '');
  return !!isIP(address) && !isPublicAddress(address);
}

export async function resolvePublicAddresses(hostname, signal, resolve = lookup) {
  signal.throwIfAborted();
  const host = hostname.replace(/^\[|\]$/g, '');
  const family = isIP(host);
  let addresses;
  if (family) addresses = [{ address: host, family }];
  else {
    // lookup cannot cancel its OS work. Stop waiting immediately on cancellation.
    let abort;
    try {
      addresses = await Promise.race([
        resolve(host, { all: true, verbatim: true }),
        new Promise((_, reject) => {
          abort = () => reject(signal.reason ?? new Error('PDF_ABORTED'));
          signal.addEventListener('abort', abort, { once: true });
          if (signal.aborted) abort();
        }),
      ]);
    } finally {
      if (abort) signal.removeEventListener('abort', abort);
    }
  }
  signal.throwIfAborted();
  if (!addresses.length || addresses.some(item => !isPublicAddress(item.address) || isIP(item.address) !== item.family)) {
    throw new Error('PDF_ADDRESS_BLOCKED');
  }
  return addresses;
}

export function createPinnedRequester(transport = { httpRequest, httpsRequest }) {
  return async function requestPinned(url, addresses, headers, signal) {
    signal.throwIfAborted();
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password ||
        !addresses.length || addresses.some(item => !isPublicAddress(item.address) || isIP(item.address) !== item.family) ||
        (isIP(url.hostname.replace(/^\[|\]$/g, '')) && !addresses.some(item => item.address === url.hostname.replace(/^\[|\]$/g, '')))) {
      throw new Error('PDF_ADDRESS_BLOCKED');
    }
    // A new connection uses only the already validated DNS answer. No ambient proxy or pool.
    const selected = addresses[0];
    return await new Promise((resolve, reject) => {
      const req = (url.protocol === 'https:' ? transport.httpsRequest : transport.httpRequest)(url, {
        method: 'GET', headers, signal, agent: false,
        lookup: (_host, options, callback) => options?.all
          ? callback(null, [selected]) : callback(null, selected.address, selected.family),
      }, res => {
        try {
          const responseHeaders = new Headers();
          for (const [key, value] of Object.entries(res.headers)) {
            if (Array.isArray(value)) for (const v of value) responseHeaders.append(key, v);
            else if (value !== undefined) responseHeaders.set(key, value);
          }
          const response = new Response([204, 205, 304].includes(res.statusCode) ? null : Readable.toWeb(res), {
            status: res.statusCode, headers: responseHeaders,
          });
          resolve({ response, close: async () => { res.destroy(); req.destroy(); } });
        } catch (error) {
          res.destroy();
          req.destroy();
          reject(error);
        }
      });
      req.once('error', reject);
      req.end();
    });
  };
}
export const requestPinned = createPinnedRequester();

// Proxy DNS and destination enforcement cannot be established here. Fail closed.
export async function requestVia() { throw new Error('PDF_PROXY_UNVERIFIABLE'); }
