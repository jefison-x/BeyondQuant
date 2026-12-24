// Only exchange network transports. Preserve HTTP, ACP identity and MCP body bytes.
import net from 'node:net';
import {chmodSync} from 'node:fs';
function bridge(target) {
  return net.createServer(client=>{
    const peer=net.connect(target);
    peer.on('error',()=>client.destroy());
    client.on('error',()=>peer.destroy());
    peer.pipe(client).pipe(peer);
  });
}
bridge('/api/backend.sock').listen(8000,'127.0.0.1');
bridge({port:8300,host:'127.0.0.1'}).listen('/relay/mcp.sock',()=>chmodSync('/relay/mcp.sock',0o666));
