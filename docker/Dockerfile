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

# ---------------------------------------------------------------------------
# Pre-download the winetricks payload: fonts, vcrun2012 and .NET 4.x.
#
# Those files are ~135 MB fetched from Microsoft and GitHub the first time
# winetricks runs. Fetching them here turns first boot from a download into a
# local install, and removes the slowest part of the setup on a fresh host.
#
# This winetricks version has no --download-only, and it probes cmd.exe before
# doing anything, so the verbs cannot be run just to fill the cache. The files
# are fetched directly instead, using the URLs and sha256 that the pinned
# winetricks release records, and each one is verified.
#
# Every file is best-effort: if one cannot be fetched or fails its checksum it
# is dropped, and winetricks downloads it at runtime exactly as before. An
# unreachable font mirror must not be able to fail a release.
#
# Placed before our own scripts are copied so that editing those does not
# invalidate this layer.
# ---------------------------------------------------------------------------
RUN set -eux; \
    W=/opt/winetricks-cache; \
    mkdir -p "$W/corefonts" "$W/dotnet48" "$W/dotnet40" "$W/vcrun2012"; \
    get() { \
        if curl -fsSL --connect-timeout 10 --retry 2 --retry-delay 2 --max-time 180 \
                -o "$W/$1" "$2"; then \
            if echo "$3  $W/$1" | sha256sum -c - >/dev/null 2>&1; then \
                echo "  ok   $1"; \
            else \
                echo "  BAD  $1 (checksum mismatch, dropped)"; rm -f "$W/$1"; \
            fi; \
        else \
            echo "  SKIP $1 (download failed, runtime will fetch it)"; rm -f "$W/$1"; \
        fi; \
    }; \
    get dotnet48/ndp48-x86-x64-allos-enu.exe \
        "https://download.visualstudio.microsoft.com/download/pr/7afca223-55d2-470a-8edc-6a1739ae3252/abd170b4b0ec15ad0222a809b761a036/ndp48-x86-x64-allos-enu.exe" \
        95889d6de3f2070c07790ad6cf2000d33d9a1bdfc6a381725ab82ab1c314fd53; \
    get dotnet40/dotNetFx40_Full_x86_x64.exe \
        "https://download.microsoft.com/download/9/5/A/95A9616B-7A37-4AF6-BC36-D6EA96C8DAAE/dotNetFx40_Full_x86_x64.exe" \
        65e064258f2e418816b304f646ff9e87af101e4c9552ab064bb74d281c38659f; \
    get vcrun2012/vcredist_x64.exe \
        "https://download.microsoft.com/download/5/D/8/5D8C65CB-C849-4025-8E95-C3966CAFD8AE/vcredist_x64.exe" \
        c5e273a4a16ab4d5471e91c7477719a2f45ddadb76c7f98a38fa5074a6838654; \
    get vcrun2012/vcredist_x86.exe \
        "https://download.microsoft.com/download/5/D/8/5D8C65CB-C849-4025-8E95-C3966CAFD8AE/vcredist_x86.exe" \
        8742bcbf24ef328a72d2a27b693cc7071e38d3bb4b9b44dec42aa3d2c8d61d92; \
    get corefonts/andale32.exe "https://github.com/pushcx/corefonts/raw/master/andale32.exe" \
        0524fe42951adc3a7eb870e32f0920313c71f170c859b5f770d82b4ee111e970; \
    get corefonts/arial32.exe "https://github.com/pushcx/corefonts/raw/master/arial32.exe" \
        85297a4d146e9c87ac6f74822734bdee5f4b2a722d7eaa584b7f2cbf76f478f6; \
    get corefonts/arialb32.exe "https://github.com/pushcx/corefonts/raw/master/arialb32.exe" \
        a425f0ffb6a1a5ede5b979ed6177f4f4f4fdef6ae7c302a7b7720ef332fec0a8; \
    get corefonts/comic32.exe "https://github.com/pushcx/corefonts/raw/master/comic32.exe" \
        9c6df3feefde26d4e41d4a4fe5db2a89f9123a772594d7f59afd062625cd204e; \
    get corefonts/courie32.exe "https://github.com/pushcx/corefonts/raw/master/courie32.exe" \
        bb511d861655dde879ae552eb86b134d6fae67cb58502e6ff73ec5d9151f3384; \
    get corefonts/georgi32.exe "https://github.com/pushcx/corefonts/raw/master/georgi32.exe" \
        2c2c7dcda6606ea5cf08918fb7cd3f3359e9e84338dc690013f20cd42e930301; \
    get corefonts/impact32.exe "https://github.com/pushcx/corefonts/raw/master/impact32.exe" \
        6061ef3b7401d9642f5dfdb5f2b376aa14663f6275e60a51207ad4facf2fccfb; \
    get corefonts/times32.exe "https://github.com/pushcx/corefonts/raw/master/times32.exe" \
        db56595ec6ef5d3de5c24994f001f03b2a13e37cee27bc25c58f6f43e8f807ab; \
    get corefonts/trebuc32.exe "https://github.com/pushcx/corefonts/raw/master/trebuc32.exe" \
        5a690d9bb8510be1b8b4fe49f1f2319651fe51bbe54775ddddd8ef0bd07fdac9; \
    get corefonts/verdan32.exe "https://github.com/pushcx/corefonts/raw/master/verdan32.exe" \
        c1cb61255e363166794e47664e2f21af8e3a26cb6346eb8d2ae2fa85dd5aad96; \
    get corefonts/webdin32.exe "https://github.com/pushcx/corefonts/raw/master/webdin32.exe" \
        64595b5abc1080fba8610c5c34fab5863408e806aafe84653ca8575bed17d75a; \
    echo "--- winetricks cache: $(find "$W" -type f | wc -l) files, $(du -sh "$W" | cut -f1) ---"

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
