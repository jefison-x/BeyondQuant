# The first browser must have submitted exactly once on the old runtime.
[[ $(docker logs "$gw" 2>&1 | grep '^PROMPT_ATTEMPT ') == "PROMPT_ATTEMPT other" ]] || { diagnose; exit 1; }
observed=$(docker logs "$gw" 2>&1 | grep '^AUTO_PROMPT ' || true)
if [[ -z $observed ]]; then
  docker logs "$adapter" 2>&1 | grep -E 'GET .*/prompts/reconcile[?].* HTTP/1.1" 200 OK' >/dev/null || { diagnose; exit 1; }
  echo 'PASS lost rc2 prompt reply reconciled via original request'
elif [[ $observed != "AUTO_PROMPT other" ]]; then
  diagnose
  exit 1
fi
[[ $(docker logs "$adapter" 2>&1 | grep '^SLOT ') == "SLOT default" ]] || { diagnose; exit 1; }
docker exec "$adapter" /opt/byq-venv/bin/python /probe/a4/drain.py
docker rm -f "$chrome" "$web" "$gw" "$adapter" "$runner" >/dev/null
docker network rm "$net" >/dev/null
net=
volume; rt=$vol
docker run --pull never --rm --network none --user 0:0 -v "$rt:/rt" --entrypoint chown "$new" 10002:10002 /rt
