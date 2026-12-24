# Offline qualification only. build.sh creates and verifies the local base tags.
FROM byq-qualification-rc4-upstream:local AS upstream
USER root
RUN test "$(git -C /opt/dsh rev-parse HEAD)" = 22a53e17f6b4c38096bfa655da76c46f2f9887b3 \
 && echo "e2566702685d96e83685703a4f8e2fc0c28c812199432428169f238a97335f62  /opt/dsh/pnpm-lock.yaml" | sha256sum -c - \
 && node -e 'if (process.version !== "v24.24.0") process.exit(1)' \
 && cd /opt/dsh \
 && ./node_modules/.bin/tsx scripts/generate-typert.ts \
 && (cd packages/typert/registry && ../../../node_modules/.bin/tsdown) \
 && (cd packages/api/gateway && ../../../node_modules/.bin/tsdown) \
 && for base in /opt/dsh/node_modules/@deepseek-ai /opt/dsh/apps/cli/node_modules/@deepseek-ai; do \
      ln -s /opt/dsh/packages/typert/registry "$base/dsh-typert-registry"; \
      ln -s /opt/dsh/packages/api/gateway "$base/dsh-api-gateway"; \
      test -e "$base/dsh-typert-loader" || ln -s /opt/dsh/packages/typert/loader "$base/dsh-typert-loader"; \
    done \
 && git -C /opt/dsh rev-parse HEAD > /opt/dsh/.byq-source-commit

FROM byq-qualification-rc2-base:local
USER root
RUN rm -rf /opt/dsh-runtime
COPY --from=upstream /opt/dsh /opt/dsh-runtime
# Generated upstream links refer to /opt/dsh. Preserve that address.
RUN ln -s /opt/dsh-runtime /opt/dsh
COPY --from=upstream /usr/local/bin/node /usr/local/bin/node
RUN rm -rf /app /opt/byq/runtime /opt/dsh-runtime/bundles/dsh-byq/skills \
 && mkdir -p /app/app /opt/byq/runtime /opt/dsh-runtime/bundles/dsh-byq
# The staged rootfs is assembled from the current checkout by build.sh.
COPY rootfs/ /
RUN mv /opt/byq/profiles/deployment.identity.json /opt/byq/releases/deployment.identity.json \
 && python3 /opt/byq/qualification/install.py \
 && rm /opt/byq/qualification/install.py \
 && test "$(cat /opt/dsh-runtime/.byq-source-commit)" = 22a53e17f6b4c38096bfa655da76c46f2f9887b3 \
 && node -e 'if (process.version !== "v24.24.0") process.exit(1)' \
 && test -x /opt/dsh-runtime/apps/cli/lib/bin.js
RUN mkdir -p /var/lib/byq/dsh-sessions/dsh-v0.3.0-rc.4-acp \
 && chown 0:10002 /var/lib/byq/dsh-sessions/dsh-v0.3.0-rc.4-acp \
 && chmod 0710 /var/lib/byq/dsh-sessions/dsh-v0.3.0-rc.4-acp
ENV BYQ_DSH_COMPATIBILITY_RELEASE=dsh-v0.3.0-rc.4-acp NODE_VERSION=24.24.0 NARB_DISABLE_NATIVE_CACHE=1
USER byq
WORKDIR /
ENTRYPOINT ["/usr/local/bin/byq-acp-entrypoint.sh"]
