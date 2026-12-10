# BLRC Community Node
# Runs stock Blacklight: Retribution v1.40 as dedicated servers under Wine 10 + Windows Python 3.13 + Xvfb/Mesa.
FROM tobix/pywine:3.13

LABEL org.opencontainers.image.title="BLRC Community Node" \
      org.opencontainers.image.version="v1.09" \
      org.opencontainers.image.description="Blacklight: Retribution v1.40 Dedicated Server Node"

ENV DEBIAN_FRONTEND=noninteractive \
    WINEDEBUG=-all \
    WINEDLLOVERRIDES="mscoree,mshtml=" \
    DISPLAY=:99

# BLR.exe initializes a D3D11 device at startup even with viewports skipped; 32-bit + 64-bit Mesa + Xvfb satisfy WineD3D.
RUN dpkg --add-architecture i386 \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        xvfb \
        xauth \
        ca-certificates \
        procps \
        libgl1 \
        libgl1-mesa-dri \
        libglx-mesa0 \
        libvulkan1 \
        mesa-vulkan-drivers \
        mesa-utils \
        libgl1:i386 \
        libgl1-mesa-dri:i386 \
        libglx-mesa0:i386 \
        libvulkan1:i386 \
        mesa-vulkan-drivers:i386 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/blr-node

COPY requirements.txt /opt/blr-node/requirements.txt
COPY deploy /opt/blr-node/deploy
RUN if ls /opt/blr-node/deploy/wheels/*.whl >/dev/null 2>&1; then \
        xvfb-run -a wine python -m pip install --no-index --find-links 'Z:\opt\blr-node\deploy\wheels' -r 'Z:\opt\blr-node\requirements.txt'; \
    else \
        xvfb-run -a wine python -m pip install --no-cache-dir -r 'Z:\opt\blr-node\requirements.txt'; \
    fi \
    && (wineserver -w || true) \
    && rm -rf /tmp/.X*-lock /tmp/.X11-unix /opt/blr-node/deploy/wheels

COPY blr_node /opt/blr-node/blr_node
COPY tests /opt/blr-node/tests
COPY config.example.toml /opt/blr-node/config.example.toml

RUN sed -i 's/\r$//' /opt/blr-node/deploy/*.sh \
    && chmod 755 /opt/blr-node/deploy/docker-entrypoint.sh /opt/blr-node/deploy/install-linux.sh \
    && mkdir -p /data /client

VOLUME ["/data", "/client"]

# 5176/tcp = Local Node Web Panel (keep LAN/localhost only; do NOT expose publicly)
# 8999/udp = In-game server browser latency ping responder
# 7777-7790/udp = Game server instances
EXPOSE 5176/tcp 8999/udp 7777-7790/udp

ENTRYPOINT ["/opt/blr-node/deploy/docker-entrypoint.sh"]
CMD ["run"]
