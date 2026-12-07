#!/usr/bin/env bash
#
# Smoke test for the container image.
#
# Runs without the game and without Steam credentials, so it works in CI. It
# verifies the parts that are actually ours: the admin panel, the config API,
# the CLI subcommands, and that the container reaches a serving state.
#
#   ./tests/smoke.sh [image]
#
# Exits non-zero on the first failed expectation.

set -euo pipefail

IMG="${1:-interstellar-rift-server:latest}"
NAME="ir-smoke-$$"
VOL="ir-smoke-$$"
PORT="${SMOKE_PORT:-18099}"
PASS="smoketest123"

CURRENT_STEP="(startup)"

# `fail` exits directly, which does not trigger the ERR trap, so it prints the
# marker itself. The trap covers implicit failures such as a docker command
# returning non-zero under `set -e`.
fail() {
	printf '\033[31mFAIL\033[0m %s\n' "$*" >&2
	printf '\033[31mFAILED at step: %s\033[0m\n' "$CURRENT_STEP" >&2
	exit 1
}
ok()   { printf '\033[32m ok \033[0m %s\n' "$*"; }
step() { CURRENT_STEP="$*"; printf '\n── %s\n' "$*"; }

on_err() {
	local rc=$?
	printf '\033[31mFAILED at step: %s (exit %s)\033[0m\n' "$CURRENT_STEP" "$rc" >&2
}
trap on_err ERR

cleanup() {
	docker rm -f "$NAME" >/dev/null 2>&1 || true
	docker volume rm -f "$VOL" >/dev/null 2>&1 || true
}
trap cleanup EXIT

step "image exists"
docker image inspect "$IMG" >/dev/null 2>&1 || fail "image $IMG not found"
ok "$IMG"

step "cli subcommands"
# Use a case statement rather than `| grep -q`: grep exits early, the docker
# client dies of SIGPIPE, and `set -o pipefail` reports that as a failure.
ver=$(docker run --rm --entrypoint /usr/local/bin/ir-entrypoint.sh "$IMG" version)
case "$ver" in
	*wine:*) : ;;
	*) fail "version output missing wine: $ver" ;;
esac
ok "version"

# The panel refuses to start without a password; that is a safety property.
rc=0
docker run --rm -e ADMIN_PASSWORD= --entrypoint python3 "$IMG" /usr/local/bin/ir-admin.py \
	>/dev/null 2>&1 || rc=$?
[ "$rc" -ne 0 ] || fail "admin panel started without a password"
ok "refuses to start without ADMIN_PASSWORD (exit $rc)"

step "python and shell syntax inside the image"
docker run --rm --entrypoint bash "$IMG" -c '
  python3 -m py_compile /usr/local/bin/ir-admin.py &&
  bash -n /usr/local/bin/ir-entrypoint.sh &&
  bash -n /usr/local/bin/ir-sample.sh
' || fail "syntax check failed inside image"
ok "py_compile + bash -n"

step "start container (no game, no steam)"
docker volume create "$VOL" >/dev/null
# Create a server config so the config API has something real to serve, but
# deliberately do NOT create IR.exe or the game-ready marker. That keeps the
# entrypoint in its "waiting for the game files" state, so the container stays
# up for the whole test. Creating them would make it try to launch the game,
# the fake binary would exit immediately, and the container would take the
# panel down with it -- which is exactly what made this test flaky in CI.
docker run --rm --user 0:0 -v "$VOL:/srv/ir" --entrypoint bash "$IMG" -c '
  set -e
  CFG=/srv/ir/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift
  mkdir -p "$CFG" /srv/ir/.state
  cat > "$CFG/server_01.json" <<JSON
  {
      "ConfigVersion": 2,
      "ServerName": "smoke",
      "MaxPlayers": 8,
      "AutoSaveDelay": 300.0,
      "CreateGhostClients": true
  }
JSON
  chown -R 1000:1000 /srv/ir
'

# STEAM_USER without STEAM_PASS and without a sentry file makes the install
# guard fail immediately and offline, so the entrypoint waits for a panel login
# instead of retrying Steam.
docker run -d --name "$NAME" \
	-v "$VOL:/srv/ir" \
	-p "127.0.0.1:${PORT}:8080" \
	-e ADMIN_PASSWORD="$PASS" \
	-e STEAM_USER=smoke \
	-e WINETRICKS_PACKAGES= \
	-e GAME_WAIT_TIMEOUT=600 \
	-e STOP_TIMEOUT=15 \
	"$IMG" >/dev/null

# The panel is started before provisioning, so it should answer quickly.
code=""
for _ in $(seq 1 90); do
	code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 \
		-u "admin:$PASS" "http://127.0.0.1:${PORT}/api/status" 2>/dev/null || true)
	[ "$code" = "200" ] && break
	sleep 1
done
if [ "$code" != "200" ]; then
	echo "--- container logs ---"
	docker logs "$NAME" 2>&1 | tail -40
	echo "--- container state ---"
	docker inspect "$NAME" --format 'status={{.State.Status}} exit={{.State.ExitCode}}' 2>/dev/null
	fail "panel did not become ready (last HTTP code=${code:-none})"
fi
ok "panel ready on port $PORT"

# The container must still be running with the panel: if the game had been
# started, an immediate exit would have taken the panel down.
[ "$(docker inspect -f '{{.State.Running}}' "$NAME")" = "true" ] \
	|| fail "container exited while the test was running"
ok "container still running (waiting for the game)"

step "auth is enforced"
[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:${PORT}/api/status")" = "401" ] \
	|| fail "unauthenticated request was not rejected"
[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u 'admin:wrong' "http://127.0.0.1:${PORT}/api/status")" = "401" ] \
	|| fail "wrong password was not rejected"
ok "401 without/with wrong credentials"

step "api shape"
curl -s --max-time 5 -u "admin:$PASS" "http://127.0.0.1:${PORT}/api/status" \
	| python3 -c '
import json,sys
d=json.load(sys.stdin)
for k in ("running","game_installed","disk","backups"):
    assert k in d, "missing key: "+k
' || fail "/api/status payload unexpected"
ok "/api/status"

curl -s --max-time 5 -u "admin:$PASS" "http://127.0.0.1:${PORT}/api/server" \
	| python3 -c '
import json,sys
d=json.load(sys.stdin)
assert "items" in d and "other" in d, "missing items/other"
assert any(i["name"] == "MaxPlayers" for i in d["items"]), "MaxPlayers not translated"
' || fail "/api/server payload unexpected"
ok "/api/server (config items present)"

step "path traversal is rejected"
for p in 'config/..%2F..%2Fetc%2Fpasswd' 'backups/..%2F..%2F.env'; do
	c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" "http://127.0.0.1:${PORT}/api/$p")
	[ "$c" != "200" ] || fail "traversal succeeded for $p"
done
ok "traversal blocked"

step "unknown config keys are rejected"
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X PUT \
	-H 'Content-Type: application/json' -d '{"changes":{"NotAKey":1}}' \
	"http://127.0.0.1:${PORT}/api/server")
[ "$c" = "400" ] || fail "unknown key accepted (HTTP $c)"
ok "400 on unknown key"

step "graceful stop"
docker stop -t 40 "$NAME" >/dev/null || fail "docker stop failed"
ok "stopped"

printf '\n\033[32mall smoke checks passed\033[0m\n'
