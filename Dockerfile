# One non-root process owner; no Docker socket, broker, host cron or capabilities.
ARG NODE_IMAGE=node:24.23.0-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f
ARG DEBIAN_SNAPSHOT=20261201T000000Z
ARG SOURCE_DATE_EPOCH=1796250718
FROM ${NODE_IMAGE} AS runtime
ARG DEBIAN_SNAPSHOT
ARG SOURCE_DATE_EPOCH
RUN sed -i -e "s|^URIs: http://deb.debian.org/debian$|URIs: http://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}|" \
           -e "s|^URIs: http://deb.debian.org/debian-security$|URIs: http://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}|" \
           /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Check-Valid-Until=false -o Acquire::Retries=3 update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       python3=3.11.2-1+b1 \
       tzdata=2026f-0+deb12u1 \
       ca-certificates=20250419~deb12u2 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /var/log/apt/* /var/log/dpkg.log /var/cache/ldconfig/aux-cache
COPY --chown=0:0 LICENSE /usr/share/licenses/seedrelay/LICENSE
COPY --chown=0:0 production/pim/release/VERSION /opt/seedrelay/pim/release/VERSION
COPY --chown=0:0 production/pim/release/runtime/ /opt/seedrelay/pim/release/runtime/
COPY --chown=0:0 production/pim/release/shared/ /opt/seedrelay/pim/release/shared/
COPY --chown=0:0 production/pim/release/worker/engine.js production/pim/release/worker/queue.js /opt/seedrelay/pim/release/worker/
COPY --chown=0:0 production/cleaner/cleaner.py /opt/seedrelay/cleaner/cleaner.py
COPY --chown=0:0 production/v2/*.py production/v2/*.js /opt/seedrelay/v2/
RUN python3 /opt/seedrelay/v2/manifest.py /opt/seedrelay \
    && chmod -R a+rX /opt/seedrelay
ARG SEEDRELAY_COMMIT=unknown
LABEL org.opencontainers.image.title="SeedRelay V2 (beta)" \
      org.opencontainers.image.description="Single non-root container for PIM and Cleaner V2 (dry-run by default; qBit deregistration deleteFiles=false and revalidated disk/pin/guard cleanup under explicit residual TOCTOU limits)." \
      org.opencontainers.image.version="2.0.0-beta.1" \
      org.opencontainers.image.source="https://github.com/demdream/seedrelay" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.revision="${SEEDRELAY_COMMIT}"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SEEDRELAY_CONFIG_FILE=/config/config.json SEEDRELAY_VERSION="2.0.0-beta.1" SEEDRELAY_COMMIT="${SEEDRELAY_COMMIT}"
USER 99:100
STOPSIGNAL SIGTERM
ENTRYPOINT ["python3", "/opt/seedrelay/v2/service.py"]
CMD ["serve"]
