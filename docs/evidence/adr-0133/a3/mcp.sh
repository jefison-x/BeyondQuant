# Sourced by run.sh only. MCP has a private network and no database connectivity.
volume; relay=$vol
docker run --pull never --rm --network none --user 0:0 -v "$relay:/relay" --entrypoint chown "$new" 1000:1000 /relay
mcp_sources=(-v "$PWD/services/mcp/src:/app/src:ro")
mcp=$(docker run --pull never -d --network none -v "$relay:/relay" -v "$api_socket:/api:ro" \
  -e BYQ_MCP_BACKEND_PROOF_TOKEN="$proof" -e BYQ_MCP_TOKEN="$(openssl rand -hex 32)" \
  -e BYQ_MCP_ACP_SIGNING_KEY="$signing" -e BYQ_MCP_ACP_DISCOVERY_TOKEN="$discovery" \
  -e BYQ_BACKEND_URL=http://127.0.0.1:8000 "${mcp_sources[@]}" \
  -v "$PWD/services/mcp/tests:/app/tests:ro" -v "$dir/a3/relay.mjs:/relay.mjs:ro" \
  -v "$PWD/services/mcp/package.json:/app/package.json:ro" -v "$PWD/services/mcp/tsconfig.json:/app/tsconfig.json:ro" \
  --tmpfs /app/dist:rw,mode=1777 --entrypoint sh \
  sha256:d519a5d1f3eac5dc6401473594ea9b9337890dc09847dc3488bdb6d4d7df0bf7 \
  -ec "npm run build && (node /relay.mjs & exec node dist/src/server.js)")
containers+=("$mcp")
for i in {1..60}; do
  docker exec "$mcp" test -S /relay/mcp.sock && break
  sleep 0.5
done
docker exec "$mcp" test -S /relay/mcp.sock || { docker logs --tail 10 "$mcp"; exit 1; }
