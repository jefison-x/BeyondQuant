# BYQ ACP single-image release (adapter / product / judgment roles).
#
# One artifact serves the three ACP container roles; the role is chosen at
# runtime by the explicit, fail-closed BYQ_ACP_ROLE parameter.
#
# Boundaries preserved per role by Compose (unchanged): user/caps/read_only,
# no-new-privileges, networks, mounted volumes/sockets, profile/identity and
# secrets. No secret is baked here. The fixed official DSH source/lock and the
# authoritative build-input check for ALL THREE roles are enforced before any
# network clone.

# Node 24 includes the Undici redirect:error AbortController GC fix (#4750).
FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS official-dsh

ARG BYQ_DSH_BUILD_RELEASE_ID
ARG BYQ_DSH_BUILD_SOURCE_COMMIT
ARG BYQ_DSH_BUILD_PNPM_LOCK_SHA256
ARG BYQ_DSH_BUILD_COMPATIBILITY_FAMILY
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_PATH
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_SHA256
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_PATH
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_SHA256
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_PATH
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_SHA256
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_SHA256

COPY scripts/dsh/authoritative_version.py /opt/byq-authoritative/scripts/dsh/authoritative_version.py
COPY scripts/dsh/acp_build.py /opt/byq-authoritative/scripts/dsh/acp_build.py
COPY config/dsh/acp/authoritative.json /opt/byq-authoritative/config/dsh/acp/authoritative.json
COPY config/dsh/acp-0.3.0-rc.4.identity.json /opt/byq-authoritative/config/dsh/acp-0.3.0-rc.4.identity.json
COPY plugins/dsh-byq/profiles/acp-0.3.0-rc.4/ /opt/byq-authoritative/plugins/dsh-byq/profiles/acp-0.3.0-rc.4/

RUN test -n "$BYQ_DSH_BUILD_RELEASE_ID" \
    && test -n "$BYQ_DSH_BUILD_SOURCE_COMMIT" \
    && test -n "$BYQ_DSH_BUILD_PNPM_LOCK_SHA256" \
    && test -n "$BYQ_DSH_BUILD_COMPATIBILITY_FAMILY" \
    && test -n "$BYQ_DSH_BUILD_ADAPTER_PROFILE_PATH" \
    && test -n "$BYQ_DSH_BUILD_ADAPTER_PROFILE_SHA256" \
    && test -n "$BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_PATH" \
    && test -n "$BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_SHA256" \
    && test -n "$BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_PATH" \
    && test -n "$BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_SHA256" \
    && test -n "$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_PATH" \
    && test -n "$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_SHA256" \
    && test -n "$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_PATH" \
    && test -n "$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_SHA256" \
    && test -n "$BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_PATH" \
    && test -n "$BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_SHA256" \
    && test -n "$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_PATH" \
    && test -n "$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_SHA256" \
    && test -n "$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_PATH" \
    && test -n "$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_SHA256"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates git build-essential python3 \
    && rm -rf /var/lib/apt/lists/*

# Authoritative build-input verification for every role before any network use.
# The three verifications reuse the existing acp_build.py contract; only the
# role-generic arguments differ per role. A missing or mismatched value aborts
# the build for that role.
RUN set -e; \
    BYQ_DSH_BUILD_PROFILE_PATH="$BYQ_DSH_BUILD_ADAPTER_PROFILE_PATH" \
    BYQ_DSH_BUILD_PROFILE_SHA256="$BYQ_DSH_BUILD_ADAPTER_PROFILE_SHA256" \
    BYQ_DSH_BUILD_PROFILE_IDENTITY_PATH="$BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_PATH" \
    BYQ_DSH_BUILD_PROFILE_IDENTITY_SHA256="$BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_SHA256" \
    BYQ_DSH_BUILD_RELEASE_IDENTITY_PATH="$BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_PATH" \
    BYQ_DSH_BUILD_RELEASE_IDENTITY_SHA256="$BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_SHA256" \
    python3 /opt/byq-authoritative/scripts/dsh/acp_build.py \
        --verify-build-inputs --role adapter --root /opt/byq-authoritative; \
    BYQ_DSH_BUILD_PROFILE_PATH="$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_PATH" \
    BYQ_DSH_BUILD_PROFILE_SHA256="$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_SHA256" \
    BYQ_DSH_BUILD_PROFILE_IDENTITY_PATH="$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_PATH" \
    BYQ_DSH_BUILD_PROFILE_IDENTITY_SHA256="$BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_SHA256" \
    BYQ_DSH_BUILD_RELEASE_IDENTITY_PATH="$BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_PATH" \
    BYQ_DSH_BUILD_RELEASE_IDENTITY_SHA256="$BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_SHA256" \
    python3 /opt/byq-authoritative/scripts/dsh/acp_build.py \
        --verify-build-inputs --role ordinary_runner --root /opt/byq-authoritative; \
    BYQ_DSH_BUILD_PROFILE_PATH="$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_PATH" \
    BYQ_DSH_BUILD_PROFILE_SHA256="$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_SHA256" \
    BYQ_DSH_BUILD_PROFILE_IDENTITY_PATH="$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_PATH" \
    BYQ_DSH_BUILD_PROFILE_IDENTITY_SHA256="$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_SHA256" \
    python3 /opt/byq-authoritative/scripts/dsh/acp_build.py \
        --verify-build-inputs --role judgment_runner --root /opt/byq-authoritative

WORKDIR /opt/dsh-runtime
RUN git clone --depth 1 --branch "$BYQ_DSH_BUILD_RELEASE_ID" \
    https://github.com/deepseek-ai/deepseek-harness.git . \
    && test "$(git rev-parse HEAD)" = "$BYQ_DSH_BUILD_SOURCE_COMMIT" \
    && echo "$BYQ_DSH_BUILD_PNPM_LOCK_SHA256  pnpm-lock.yaml" | sha256sum -c -
# Persist dependency installation independently from compilation. The default
# is the upstream `benchmark-emit` mode, which emits the host artifacts without
# TypeScript checking and keeps this image build within the available memory.
# A full upstream host build can be selected with
# `--build-arg BYQ_DSH_BUILD_TYPECHECK_MODE=full`.
RUN corepack pnpm install --frozen-lockfile
ARG BYQ_DSH_BUILD_TYPECHECK_MODE=benchmark-emit
RUN corepack pnpm run build:native-system \
    && case "$BYQ_DSH_BUILD_TYPECHECK_MODE" in \
        full) corepack pnpm run build:lib:host ;; \
        benchmark-emit) node --import tsx --input-type=module -e 'import { buildLibraryArtifacts } from "./scripts/compile-referenced-projects.ts"; import { resolveCommandCompiler } from "./scripts/typescript-compiler.ts"; await buildLibraryArtifacts(process.cwd(), resolveCommandCompiler(), true, "benchmark-emit")' ;; \
        *) echo "Unsupported BYQ_DSH_BUILD_TYPECHECK_MODE: $BYQ_DSH_BUILD_TYPECHECK_MODE" >&2; exit 2 ;; \
    esac \
    && corepack pnpm --filter @deepseek-ai/dsh-desktop run bundle
# rc4 publishes the generated typert registry and API gateway as workspace
# packages. Build them and expose the same resolution paths used by the CLI.
RUN node -e 'if (process.version !== "v24.24.0") process.exit(1)' \
    && ./node_modules/.bin/tsx scripts/generate-typert.ts \
    && (cd packages/typert/registry && ../../../node_modules/.bin/tsdown) \
    && (cd packages/api/gateway && ../../../node_modules/.bin/tsdown) \
    && for base in /opt/dsh-runtime/node_modules/@deepseek-ai /opt/dsh-runtime/apps/cli/node_modules/@deepseek-ai; do \
        test -e "$base/dsh-typert-registry" || ln -s /opt/dsh-runtime/packages/typert/registry "$base/dsh-typert-registry"; \
        test -e "$base/dsh-api-gateway" || ln -s /opt/dsh-runtime/packages/api/gateway "$base/dsh-api-gateway"; \
        test -e "$base/dsh-typert-loader" || ln -s /opt/dsh-runtime/packages/typert/loader "$base/dsh-typert-loader"; \
       done
RUN test -f apps/cli/lib/bin.js \
    && git rev-parse HEAD > .byq-source-commit && rm -rf .git
COPY tests/dsh_upgrade/search_abort_gc.test.mjs /tmp/search_abort_gc.test.mjs
RUN node --expose-gc --test /tmp/search_abort_gc.test.mjs
# Remove the write bit in the discarded builder so the final stage inherits
# read-only root-owned modes through COPY --from, avoiding a second recursive
# chmod/chown layer over the ~2.3GB runtime tree (identical final modes).
RUN chown -R root:root /opt/dsh-runtime \
    && chmod -R a-w /opt/dsh-runtime

FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS assembled

ARG BYQ_DSH_BUILD_RELEASE_ID
ARG BYQ_DSH_BUILD_SOURCE_COMMIT
ARG BYQ_DSH_BUILD_PNPM_LOCK_SHA256
ARG BYQ_DSH_BUILD_COMPATIBILITY_FAMILY
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_PATH
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_SHA256
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_PATH
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_SHA256
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_PROFILE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_ORDINARY_RUNNER_RELEASE_IDENTITY_SHA256
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_PATH
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_SHA256
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_PATH
ARG BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_SHA256

ENV PATH=/opt/byq-venv/bin:$PATH

# Adapter runtime (venv). Product/judgment use the system python3 explicitly in
# the dispatcher, so the venv cannot change their interpreter behavior.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv \
        poppler-utils=22.12.0-2+deb12u3 \
        tesseract-ocr=5.3.0-2 \
        tesseract-ocr-chi-sim=1:4.1.0-2 \
        tesseract-ocr-eng=1:4.1.0-2 \
        tesseract-ocr-osd=1:4.1.0-2 \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/byq-venv \
    && test -x /usr/bin/pdftoppm \
    && test -x /usr/bin/tesseract \
    && test -x /usr/bin/prlimit \
    && tesseract --list-langs 2>/dev/null | grep -Fxq chi_sim

WORKDIR /app
COPY services/runtime-adapter/requirements.acp-candidate.lock ./requirements.acp-candidate.lock
RUN pip install --no-cache-dir --require-hashes -r requirements.acp-candidate.lock \
    && pip install --no-cache-dir \
       fastapi==0.116.1 httpx==0.28.1 'uvicorn[standard]==0.35.0' pytest==9.0.3 \
    && pip check

# Adapter application and its contracts (only the adapter executes these).
COPY services/runtime-adapter/app ./app
COPY packages/contracts ./packages/contracts
COPY packages/operations ./packages/operations

# Both ACP profiles/identities and the release identity.
COPY plugins/dsh-byq/profiles/acp-0.3.0-rc.4/byq-product.patch.yml /opt/byq/profiles/byq-product.patch.yml
COPY plugins/dsh-byq/profiles/acp-0.3.0-rc.4/byq-product.identity.json /opt/byq/profiles/byq-product.identity.json
COPY plugins/dsh-byq/profiles/acp-0.3.0-rc.4/byq-research-judgment.patch.yml /opt/byq/profiles/byq-research-judgment.patch.yml
COPY plugins/dsh-byq/profiles/acp-0.3.0-rc.4/byq-research-judgment.identity.json /opt/byq/profiles/byq-research-judgment.identity.json
COPY config/dsh/acp-0.3.0-rc.4.identity.json /opt/byq/releases/deployment.identity.json

# Reviewed runtime plugins and skills (adapter + product load skills; judgment
# disables skill plugins at profile level, so the bytes stay inert for it).
COPY plugins/dsh-byq/runtime/package.json plugins/dsh-byq/runtime/byq-acp-mcp-identity.js plugins/dsh-byq/runtime/byq-continuation-budget.js plugins/dsh-byq/runtime/byq-product-policy.mjs plugins/dsh-byq/runtime/byq-judgment-tool-guard.js plugins/dsh-byq/runtime/byq-runtime-time-context.js plugins/dsh-byq/runtime/byq-pdf-read.js plugins/dsh-byq/runtime/pdf-network.mjs plugins/dsh-byq/runtime/byq-pdf-extract.js /opt/byq/runtime/
COPY plugins/dsh-byq/skills /opt/dsh/bundles/dsh-byq/skills

# Runner servers and contract modules, in their original on-image layout so the
# product runner's shared-helper import and sys.path[0] resolution are unchanged.
COPY services/acp_judgment_runner/server.py /opt/byq/acp_judgment_runner/server.py
COPY services/acp_product_runner/server.py /opt/byq/acp_product_runner/server.py
COPY services/acp_product_runner/install_prebind.py /opt/byq/acp_product_runner/install_prebind.py
COPY packages/contracts/acp_product_slot.py /opt/byq/acp_product_runner/packages/contracts/acp_product_slot.py
COPY packages/contracts/acp_product_instance.py /opt/byq/acp_product_runner/packages/contracts/acp_product_instance.py
COPY packages/contracts/acp_product_prebind.py /opt/byq/acp_product_runner/packages/contracts/acp_product_prebind.py
COPY packages/contracts/product_turn_request.py /opt/byq/acp_product_runner/packages/contracts/product_turn_request.py
COPY packages/contracts/agent_execution_options.py /opt/byq/acp_product_runner/packages/contracts/agent_execution_options.py
COPY packages/contracts/continuation_request.py /opt/byq/acp_product_runner/packages/contracts/continuation_request.py

# Explicit, fail-closed role dispatcher (PID 1 entrypoint).
COPY services/acp_unified/entrypoint.sh /usr/local/bin/byq-acp-entrypoint.sh
RUN chmod 0755 /usr/local/bin/byq-acp-entrypoint.sh

# Users/groups and every role's fixed runtime directories. The runners re-assert
# their own volume perms at startup as root PID 1; the read-only container rootfs
# only needs these paths to exist with a safe default.
RUN groupadd --system --gid 10002 byq \
    && groupadd --system --gid 10005 byq-acp-control \
    && groupadd --system --gid 10006 byq-acp-product-control \
    && useradd --system --uid 10002 --gid 10002 --no-create-home \
       --home-dir /var/lib/byq/dsh-runtime-home --shell /usr/sbin/nologin byq \
    && mkdir -p /opt/byq/acp_product_runner/packages/contracts \
       /opt/byq/acp_judgment_runner /opt/byq/profiles /opt/byq/runtime \
       /opt/byq/releases /var/lib/byq/dsh-sessions/${BYQ_DSH_BUILD_COMPATIBILITY_FAMILY} \
       /var/lib/byq/dsh-runtime-home /var/lib/byq/acp-product-runner-state \
       /var/lib/byq/approval-prompt-receipts \
       /var/lib/byq/acp-judgment-sessions /var/lib/byq/acp-runner-state \
       /run/byq-acp-product-runner /run/byq-acp-runner /tmp \
    && chown -R byq:byq /var/lib/byq/dsh-runtime-home /var/lib/byq/approval-prompt-receipts \
    && chmod 0700 /var/lib/byq/approval-prompt-receipts \
    && chown root:10002 /var/lib/byq/dsh-sessions/${BYQ_DSH_BUILD_COMPATIBILITY_FAMILY} \
    && chmod 0710 /var/lib/byq/dsh-sessions/${BYQ_DSH_BUILD_COMPATIBILITY_FAMILY} \
    && chmod 0700 /var/lib/byq/acp-product-runner-state /var/lib/byq/acp-runner-state \
       /var/lib/byq/acp-judgment-sessions \
    && chown root:10005 /run/byq-acp-runner \
    && chmod 0710 /run/byq-acp-runner \
    && chown root:10006 /run/byq-acp-product-runner \
    && chmod 0710 /run/byq-acp-product-runner \
    && chmod 1777 /tmp \
    && chown -R root:root /app /opt/byq \
    && chmod -R a-w /app /opt/byq

COPY --from=official-dsh /opt/dsh-runtime /opt/dsh-runtime
# Fixed official DSH source/lock and profile/identity readback for all roles.
RUN chmod a-w /opt/dsh-runtime && test -x /usr/local/bin/node \
    && test -f /opt/dsh-runtime/apps/cli/lib/bin.js \
    && test "$(cat /opt/dsh-runtime/.byq-source-commit)" = "$BYQ_DSH_BUILD_SOURCE_COMMIT" \
    && test "$(sha256sum /opt/dsh-runtime/pnpm-lock.yaml | cut -d ' ' -f1)" = "$BYQ_DSH_BUILD_PNPM_LOCK_SHA256" \
    && test "$(sha256sum /opt/byq/profiles/byq-product.patch.yml | cut -d ' ' -f1)" = "$BYQ_DSH_BUILD_ADAPTER_PROFILE_SHA256" \
    && test "$(sha256sum /opt/byq/profiles/byq-product.identity.json | cut -d ' ' -f1)" = "$BYQ_DSH_BUILD_ADAPTER_PROFILE_IDENTITY_SHA256" \
    && test "$(sha256sum /opt/byq/releases/deployment.identity.json | cut -d ' ' -f1)" = "$BYQ_DSH_BUILD_ADAPTER_RELEASE_IDENTITY_SHA256" \
    && test "$(sha256sum /opt/byq/profiles/byq-research-judgment.patch.yml | cut -d ' ' -f1)" = "$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_SHA256" \
    && test "$(sha256sum /opt/byq/profiles/byq-research-judgment.identity.json | cut -d ' ' -f1)" = "$BYQ_DSH_BUILD_JUDGMENT_RUNNER_PROFILE_IDENTITY_SHA256"

# The final stage inherits files only. Fail if the pinned base changes its
# runtime metadata without the matching update below.
RUN test "$NODE_VERSION" = 24.24.0 && test "$YARN_VERSION" = 1.22.22 && test "$PATH" = /opt/byq-venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Deliver the entire verified filesystem as one layer. Stereoscope can use
# its index directly without copying or merging trees for successive layers.
FROM scratch
COPY --from=assembled / /
ARG BYQ_DSH_BUILD_COMPATIBILITY_FAMILY
# Common, role-neutral image environment only. Role-specific process ownership,
# transport, composition/profile selection and DSH_MAX_TOKENS_AS_SUCCESS are
# supplied per service by Compose so one image cannot force one role's settings
# onto another.
ENV NODE_VERSION=24.24.0 \
    YARN_VERSION=1.22.22 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/byq-venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    BYQ_DSH_RUNTIME_ROOT=/opt/dsh-runtime \
    BYQ_DSH_COMPATIBILITY_RELEASE=${BYQ_DSH_BUILD_COMPATIBILITY_FAMILY} \
    NARB_DISABLE_NATIVE_CACHE=1 \
    DSH_TELEMETRY_DISABLED=1 \
    DSH_PERMISSION_MODE=read-only

# Default to the unprivileged byq identity, matching the accepted per-role
# adapter Dockerfile (USER byq, uid/gid 10002). The product/judgment root PID-1
# runners override this back to 0:0 explicitly in Compose, and the adapter
# entrypoint re-validates its effective uid/gid as a fail-closed guard, so a
# service that forgets its `user:` cannot silently launch the adapter as root.
USER byq

WORKDIR /
ENTRYPOINT ["/usr/local/bin/byq-acp-entrypoint.sh"]
