# syntax=docker/dockerfile:1.7
#
# Interstellar Rift dedicated server (Steam app 363360) under Wine.
#
# Design goals, in order:
#   1. No systemd, no host-side script, no package. One container = one server.
#   2. Only stateful data lives in the volume; everything else is rebuildable.
#   3. Wine/prefix quirks are env-tunable so a bad guess never needs a rebuild.
#
# Build context is this directory (see .dockerignore): the image needs no
# repo files, so .git/ and built-packages/ can never leak into it again.

# Swap to debian:bookworm-slim (wine 8.0) if a newer Wine misbehaves.
ARG BASE_IMAGE=debian:trixie-slim

FROM ${BASE_IMAGE} AS runtime

ARG DEBIAN_FRONTEND=noninteractive
ARG STEAMCMD_URL="https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz"
# Winetricks is not packaged in Debian trixie; install upstream's script and pin
# the ref if you want reproducibility.
ARG WINETRICKS_REF="master"
# The original project pinned "wine <= 7.1" (the version its author verified on
# this game). Default to the distro's Wine; see README for the 7.1 route.
ARG WINE_PACKAGES="wine wine64 wine32:i386"
ARG PUID=1000
ARG PGID=1000

LABEL org.opencontainers.image.title="interstellar-rift-server" \
      org.opencontainers.image.description="Interstellar Rift dedicated server under Wine (container-native, no systemd)" \
      org.opencontainers.image.source="https://github.com/chongfenglaosiji/isrsrv-script-renew"

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TZ=UTC \
    IR_HOME=/srv/ir \
    WINEPREFIX=/srv/ir/prefix \
    WINEARCH=win64 \
    PATH="/opt/steamcmd:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"

# ---------------------------------------------------------------------------
# Runtime dependencies.
#   wine/wine64  : the whole point.
#   wine32:i386  : winetricks' installers (dotnet48, vcrun2012) are 32-bit.
#   lib32gcc-s1  : steamcmd is a 32-bit binary. On Debian this is an amd64
#                  package that ships /usr/lib32 -- there is no :i386 variant.
#   xvfb         : winetricks GUI installers need an X server; games do not.
#   cabextract   : winetricks extracts .cab payloads.
#   python3      : the built-in admin panel (standard library only).
# ---------------------------------------------------------------------------
RUN set -eux; \
    dpkg --add-architecture i386; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl wget gnupg xz-utils tzdata \
        tini util-linux procps psmisc lsof \
        tmux rsync cabextract unzip zip file \
        ${WINE_PACKAGES} \
        xvfb xauth \
        libgl1 libglx-mesa0 libglu1-mesa libfreetype6 libfontconfig1 libasound2t64 \
        lib32gcc-s1 lib32stdc++6; \
    rm -rf /var/lib/apt/lists/*

# The admin panel needs a Python interpreter. Installed in its own layer on
# purpose: adding it to the big apt layer above would invalidate that layer and
# force a full re-download of wine and the i386 stack on every rebuild.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends python3; \
    rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------------------
# Winetricks: Debian trixie has no candidate, so take upstream's script.
# ---------------------------------------------------------------------------
RUN set -eux; \
    curl -fsSL "https://raw.githubusercontent.com/Winetricks/winetricks/${WINETRICKS_REF}/src/winetricks" \
        -o /usr/local/bin/winetricks; \
    chmod 0755 /usr/local/bin/winetricks; \
    winetricks --version

# ---------------------------------------------------------------------------
# SteamCMD (Valve's own tarball: no non-free repo needed, no AUR).
# This copy is a *seed*: the entrypoint copies it into the volume on first run
# so steamcmd's login state (sentry file) and caches survive image rebuilds.
# The tarball is only a bootstrap; running it once here downloads the real
# binary, so first boot does not have to.
# ---------------------------------------------------------------------------
RUN set -eux; \
    mkdir -p /opt/steamcmd; \
    curl -fsSL "$STEAMCMD_URL" | tar -xz -C /opt/steamcmd; \
    chmod +x /opt/steamcmd/steamcmd.sh; \
    /opt/steamcmd/steamcmd.sh +quit; \
    test -x /opt/steamcmd/steamcmd.sh

# ---------------------------------------------------------------------------
# Unprivileged runtime user. The entrypoint starts as root only long enough to
# fix volume ownership, then drops to this user via setpriv.
# ---------------------------------------------------------------------------
RUN set -eux; \
    groupadd --gid "$PGID" ir; \
    useradd --uid "$PUID" --gid "$PGID" --create-home --shell /bin/bash ir; \
    mkdir -p "$IR_HOME"; \
    chown -R ir:ir "$IR_HOME" /opt/steamcmd

COPY entrypoint.sh /usr/local/bin/ir-entrypoint.sh
COPY profile/ir-sample.sh /usr/local/bin/ir-sample.sh
COPY admin.py /usr/local/bin/ir-admin.py
# The panel UI. Vue is vendored here instead of loaded from a CDN because a
# gameserver on a LAN often has no internet access.
COPY assets/ /usr/local/share/ir-admin/
RUN chmod 0755 /usr/local/bin/ir-entrypoint.sh /usr/local/bin/ir-sample.sh \
              /usr/local/bin/ir-admin.py \
    && chmod 0644 /usr/local/share/ir-admin/*

VOLUME ["/srv/ir"]
WORKDIR /srv/ir
EXPOSE 8905/udp
EXPOSE 8080

# Container liveness: the wrapper keeps the tmux session, the game runs inside it.
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
    CMD ["/usr/local/bin/ir-entrypoint.sh", "health"]

# tini reaps the zombie tree wine leaves behind; without it PID 1 is bash and
# orphans accumulate until the pid table or memory runs out.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/ir-entrypoint.sh"]
CMD ["run"]

# ===========================================================================
# Optional stage: self-contained image.
#
#   ./bake.sh /path/to/InterstellarRift
#
# Puts the game AND a fully provisioned Wine prefix into the image, so the
# first start is seconds instead of 10-25 minutes and no Steam account is ever
# needed at runtime.
#
# The game files arrive through a *named build context* and are never part of
# this repository. Whether you may redistribute the resulting image is a
# separate question from whether you may build it -- see docker/README.md.
# ===========================================================================
FROM runtime AS baked

ARG WINETRICKS_PACKAGES="corefonts vcrun2012 dotnet48"

ENV WINEPREFIX=/srv/ir/prefix \
    WINEARCH=win64 \
    WINEDEBUG=-all \
    HOME=/srv/ir/home

# 1. prefix + winetricks, as the unprivileged user so the registry paths match
#    what the running container will use
# 2. game files from the named context
# 3. state markers, so the entrypoint skips provisioning and downloading
RUN set -eux; \
    mkdir -p "$WINEPREFIX" /srv/ir/home /srv/ir/logs /srv/ir/backups \
             /srv/ir/.state /srv/ir/run /srv/ir/steamcmd; \
    chown -R ir:ir /srv/ir; \
    su -s /bin/bash -c 'export HOME=/srv/ir/home WINEPREFIX=/srv/ir/prefix WINEARCH=win64; \
        WINEDLLOVERRIDES="mscoree=d" wineboot --init /nogui; \
        timeout 180 wineserver -w' ir; \
    if [ -n "$WINETRICKS_PACKAGES" ]; then \
        for pkg in $WINETRICKS_PACKAGES; do \
            su -s /bin/bash -c "export HOME=/srv/ir/home WINEPREFIX=/srv/ir/prefix WINEARCH=win64; \
                xvfb-run -a -s '-screen 0 1024x768x16' winetricks -q $pkg" ir \
                || echo "bake: winetricks $pkg failed (continuing)"; \
        done; \
    fi; \
    mkdir -p /srv/ir/prefix/drive_c/Games/InterstellarRift; \
    test -f /srv/ir/prefix/system.reg || \
        { echo "ERROR: wineboot did not finish; the prefix is incomplete"; exit 1; }

COPY --from=irgame / /srv/ir/prefix/drive_c/Games/InterstellarRift/

RUN set -eux; \
    test -f /srv/ir/prefix/drive_c/Games/InterstellarRift/Build/IR.exe \
        || { echo "ERROR: the irgame context has no Build/IR.exe"; exit 1; }; \
    chown -R ir:ir /srv/ir; \
    touch /srv/ir/.state/prefix-ready \
          /srv/ir/.state/winetricks-done \
          /srv/ir/.state/game-ready; \
    chown -R ir:ir /srv/ir/.state

# ===========================================================================
# Default target.
#
# The LAST stage in a Dockerfile is what a plain `docker build .` produces, so
# without this alias the normal (download-at-runtime) build would resolve the
# `irgame` context that only bake.sh provides, and every ordinary build would
# fail. Keeping `runtime` as the default makes the baked image strictly opt-in.
# ===========================================================================
FROM runtime AS final
