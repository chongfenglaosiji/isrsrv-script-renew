#!/bin/bash
#
# Build the self-contained image: game files + provisioned Wine prefix baked in.
#
#   ./bake.sh /path/to/InterstellarRift [image-name]
#
# The game files are injected through a named build context, so they are never
# copied into this repository and never appear in its history.
#
# The directory you pass must be the InterstellarRift install directory, i.e.
# the one that contains Build/IR.exe.
#
# The resulting image is larger by the size of the game, and its first start is
# seconds instead of 10-25 minutes, with no Steam account needed at runtime.

set -euo pipefail

GAME_DIR="${1:-}"
IMAGE="${2:-interstellar-rift-server:baked}"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ -z "$GAME_DIR" ]; then
	sed -n '2,20p' "$0"
	exit 2
fi

GAME_DIR="$(cd "$GAME_DIR" 2>/dev/null && pwd)" || {
	echo "error: '$1' is not a directory" >&2
	exit 1
}

if [ ! -f "$GAME_DIR/Build/IR.exe" ]; then
	echo "error: $GAME_DIR/Build/IR.exe not found." >&2
	echo "       Pass the InterstellarRift directory itself (the one containing Build/)." >&2
	exit 1
fi

size=$(du -sh "$GAME_DIR" 2>/dev/null | cut -f1)
echo "game source : $GAME_DIR ($size)"
echo "target image: $IMAGE"
echo

build_args=(--build-arg "WINETRICKS_PACKAGES=${WINETRICKS_PACKAGES-corefonts vcrun2012 dotnet48}")
if [ -n "${BASE_IMAGE:-}" ]; then
	build_args+=(--build-arg "BASE_IMAGE=$BASE_IMAGE")
fi

exec docker build \
	--target baked \
	--build-context "irgame=$GAME_DIR" \
	"${build_args[@]}" \
	--tag "$IMAGE" \
	"$HERE"
