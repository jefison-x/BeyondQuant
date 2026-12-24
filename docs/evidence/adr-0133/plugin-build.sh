#!/bin/sh
# Run only inside a disposable --network none container of the pinned source image.
set -eu
cat > /tmp/input.json
node --input-type=module -e '
import {readFileSync,writeFileSync} from "node:fs";
const data=JSON.parse(readFileSync("/tmp/input.json","utf8"));
writeFileSync("/tmp/product.yml", data.recipe.patch);
writeFileSync("/tmp/judgment.yml", data.judgment);
writeFileSync("/tmp/recipe.json", JSON.stringify(data.recipe));
'
cd /opt/dsh
./node_modules/.bin/tsx scripts/generate-typert.ts
(cd packages/typert/registry && ../../../node_modules/.bin/tsdown >/tmp/registry-build.log)
(cd packages/api/gateway && ../../../node_modules/.bin/tsdown >/tmp/gateway-build.log)
for base in /opt/dsh/node_modules/@deepseek-ai /opt/dsh/apps/cli/node_modules/@deepseek-ai; do
  ln -s /opt/dsh/packages/typert/registry "$base/dsh-typert-registry"
  ln -s /opt/dsh/packages/api/gateway "$base/dsh-api-gateway"
  [ -e "$base/dsh-typert-loader" ] || ln -s /opt/dsh/packages/typert/loader "$base/dsh-typert-loader"
done
mkdir /tmp/byq-runtime
cp -R /opt/byq/runtime/. /tmp/byq-runtime/
cp /evidence/pdf-network.mjs /tmp/byq-runtime/
node --input-type=module -e '
import {readFileSync,writeFileSync} from "node:fs";
const p="/tmp/byq-runtime/byq-pdf-read.js";
const s=readFileSync(p,"utf8");
const old="load(\"@deepseek-ai/dsh-web-fetch-http/src/network.ts\")";
if(s.split(old).length!==2) throw Error("PDF source drift");
writeFileSync(p,s.replace(old, "import(\"./pdf-network.mjs\")"));
'
as_probe() {
  setpriv --reuid=10002 --regid=10002 --clear-groups -- "$@"
}
as_probe sh -ec '[ "$(id -u)" = 10002 ]'
BYQ_DSH_RUNTIME_ROOT=/opt/dsh as_probe node /evidence/pdf-plugin.test.mjs
for role in product judgment; do
  for mode in valid invalid; do
    as_probe rm -rf /tmp/sessions/research
    as_probe node /probe.mjs /opt/dsh "$role" "$mode" <"/tmp/$role.yml"
  done
done
as_probe rm -rf /tmp/sessions/research
as_probe node /probe.mjs /opt/dsh product presets </tmp/recipe.json
