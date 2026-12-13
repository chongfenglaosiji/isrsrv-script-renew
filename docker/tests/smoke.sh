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

# `panel` serves the dashboard without touching Wine or the game, so this test
# does not depend on wineboot working in the runner.
docker run -d --name "$NAME" \
	-v "$VOL:/srv/ir" \
	-p "127.0.0.1:${PORT}:8080" \
	-e ADMIN_PASSWORD="$PASS" \
	-e WINETRICKS_PACKAGES= \
	-e STOP_TIMEOUT=15 \
	--entrypoint /usr/local/bin/ir-entrypoint.sh \
	"$IMG" panel >/dev/null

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

# The container must still be running with the panel.
[ "$(docker inspect -f '{{.State.Running}}' "$NAME")" = "true" ] \
	|| fail "container exited while the test was running"
ok "container still running"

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
for k in ("running","game_installed","save","memory","backups","readonly"):
    assert k in d, "missing key: "+k
assert "bytes" in d["save"], "save.bytes missing"
assert "used" in d["memory"], "memory.used missing"
' || fail "/api/status payload unexpected"
ok "/api/status"

curl -s --max-time 5 -u "admin:$PASS" "http://127.0.0.1:${PORT}/api/console?lines=5" \
	| python3 -c '
import json,sys
d=json.load(sys.stdin)
assert "lines" in d and "alive" in d, "missing lines/alive"
' || fail "/api/console payload unexpected"
ok "/api/console (tail)"

# A panel started in observation mode must not be able to drive a server that
# shares its volume.
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X POST \
	-H 'Content-Type: application/json' -d '{"command":"help"}' \
	"http://127.0.0.1:${PORT}/api/console")
[ "$c" = "403" ] || fail "read-only panel accepted a console command (HTTP $c)"
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X POST \
	-H 'Content-Type: application/json' -d '{"grace":5}' \
	"http://127.0.0.1:${PORT}/api/restart")
[ "$c" = "403" ] || fail "read-only panel accepted a restart (HTTP $c)"
ok "read-only mode blocks console + restart"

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

# Regression: steamcmd prints "Success! App ... fully installed" while the
# content is only staged under steamapps/downloading and the commit never ran.
# Trusting that string marked the volume ready; require_game then died, and
# restart: unless-stopped turned that into a loop in which the panel died with
# the container, so nobody could finish the download. The image must instead
# keep the panel up and wait.
step "a false success marker does not mark the volume ready"
V2="ir-smoke-noc-$$"
N2="${NAME}-noc"
docker rm -f "$N2" >/dev/null 2>&1 || true
docker volume rm -f "$V2" >/dev/null 2>&1 || true
docker volume create "$V2" >/dev/null

docker run --rm --user 0:0 -v "$V2:/srv/ir" --entrypoint bash "$IMG" -c '
  set -e
  mkdir -p /srv/ir/steamcmd /srv/ir/prefix /srv/ir/.state /srv/ir/logs
  {
    echo "#!/bin/sh"
    echo "echo \"Success! App 363360 fully installed.\""
    echo "exit 0"
  } > /srv/ir/steamcmd/steamcmd.sh
  chmod +x /srv/ir/steamcmd/steamcmd.sh
  : > /srv/ir/prefix/system.reg
  chown -R 1000:1000 /srv/ir
'

# STEAM_USER empty selects the anonymous path, which is the one that reaches
# the stub instead of failing at the credential guard.
docker run -d --name "$N2" -v "$V2:/srv/ir" \
	-e ADMIN_PASSWORD="$PASS" \
	-e WINETRICKS_PACKAGES= \
	-e GAME_WAIT_TIMEOUT=900 \
	-e STEAM_USER= -e STEAM_PASS= \
	--restart no "$IMG" >/dev/null

# Capture once and match with a case statement: piping into `grep -q` makes grep
# exit early, the docker client dies of SIGPIPE and pipefail reports it.
logs2=""
for _ in $(seq 1 45); do
	sleep 2
	logs2=$(docker logs "$N2" 2>&1 || true)
	case "$logs2" in
	*"waiting for the game files"*) break ;;
	esac
done

case "$logs2" in
*"waiting for the game files"*) : ;;
*)
	printf '%s\n' "$logs2" | tail -25
	fail "did not fall back to waiting after a false success marker"
	;;
esac

[ "$(docker inspect -f '{{.State.Running}}' "$N2")" = "true" ] \
	|| fail "container exited on a false success marker"
docker run --rm -v "$V2:/v:ro" --entrypoint sh "$IMG" -c 'test ! -f /v/.state/game-ready' \
	|| fail "game-ready was set although the binary was never installed"
ok "waited instead of dying; game-ready left unset"

docker rm -f "$N2" >/dev/null 2>&1 || true
docker volume rm -f "$V2" >/dev/null 2>&1 || true

step "backup count limit keeps only the newest archives"
# Age-based retention alone does not bound the file count: hourly backups kept
# for a week leave 168 archives. BACKUP_KEEP_COUNT caps it.
B_DIR=$(mktemp -d)
# mktemp gives 0700, and the container chowns the mount to its own uid on start.
# On a runner whose uid differs from that (GitHub's is 1001, the image's is
# 1000) the host can then no longer even traverse the directory to check the
# result, which fails the assertions with EACCES instead of a real verdict.
# Widen it now, while the creating user still owns it.
chmod 755 "$B_DIR"
B_CFG="$B_DIR/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift"
mkdir -p "$B_CFG/server_01" "$B_CFG/userdb_01" "$B_DIR/backups" "$B_DIR/.state" "$B_DIR/logs"
: > "$B_DIR/prefix/system.reg"
printf '{"ConfigVersion":2,"ServerName":"smoke"}\n' > "$B_CFG/server_01.json"
printf 'x\n' > "$B_CFG/server_01/data"
printf 'x\n' > "$B_CFG/userdb_01/data"

# Five older archives with distinct mtimes, oldest first. They must stay inside
# BACKUP_RETENTION_DAYS (7 by default) or the age-based prune removes them first
# and this test would be measuring the wrong rule.
# One place builds the archive name, so the fixture and the assertions cannot
# disagree about it (the first draft did, and the assertion silently matched a
# file that never existed).
bk_name() { printf '2026010%d-000000_01.tar.gz' "$1"; }

now=$(date +%s)
for i in 1 2 3 4 5; do
	f="$B_DIR/backups/$(bk_name "$i")"
	: > "$f"
	touch -d "@$((now - (6 - i) * 3600))" "$f"
done

if ! docker run --rm -v "$B_DIR:/srv/ir" \
	-e BACKUP_KEEP_COUNT=3 \
	--entrypoint /usr/local/bin/ir-entrypoint.sh "$IMG" backup >/tmp/bk.log 2>&1; then
	tail -5 /tmp/bk.log; fail "backup run failed"
fi

count=$(find "$B_DIR/backups" -maxdepth 1 -name '*_01.tar.gz' | wc -l)
[ "$count" -eq 3 ] || {
	find "$B_DIR/backups" -maxdepth 1 -type f | sed "s|$B_DIR/backups/|    |"
	fail "expected 3 archives, found $count"
}
for old in 1 2 3; do
	[ -f "$B_DIR/backups/$(bk_name "$old")" ] &&
		fail "archive $(bk_name "$old") was older than the limit but survived"
done
for keep in 4 5; do
	[ -f "$B_DIR/backups/$(bk_name "$keep")" ] ||
		fail "archive $(bk_name "$keep") was within the limit but was deleted"
done
# The run logged which archive it wrote; that one is the newest and must have
# survived. Reading the name from the log beats trying to guess it with a glob.
new_arch=$(grep -aoE 'backup -> /srv/ir/backups/[^[:space:]]+' /tmp/bk.log | head -1 | sed 's|.*/||')
[ -n "$new_arch" ] || { tail -5 /tmp/bk.log; fail "backup did not report writing an archive"; }
[ -f "$B_DIR/backups/$new_arch" ] ||
	fail "the archive this run wrote ($new_arch) was pruned instead of kept"
ok "kept the newest 3 of 6 ($new_arch survived)"

# 0 must mean unlimited, so an existing deployment is unaffected by the default.
B_DIR2=$(mktemp -d)
chmod 755 "$B_DIR2"
B_CFG2="$B_DIR2/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift"
mkdir -p "$B_CFG2/server_01" "$B_DIR2/backups" "$B_DIR2/.state" "$B_DIR2/logs"
: > "$B_DIR2/prefix/system.reg"
printf '{"ConfigVersion":2}\n' > "$B_CFG2/server_01.json"
printf 'x\n' > "$B_CFG2/server_01/data"
for i in 1 2 3; do
	f="$B_DIR2/backups/$(bk_name "$i")"
	: > "$f"
	touch -d "@$((now - i * 3600))" "$f"
done
docker run --rm -v "$B_DIR2:/srv/ir" -e BACKUP_KEEP_COUNT=0 \
	--entrypoint /usr/local/bin/ir-entrypoint.sh "$IMG" backup >/dev/null 2>&1 || true
count2=$(find "$B_DIR2/backups" -maxdepth 1 -name '*_01.tar.gz' | wc -l)
[ "$count2" -ge 4 ] || fail "BACKUP_KEEP_COUNT=0 removed archives (found $count2)"
ok "BACKUP_KEEP_COUNT=0 keeps everything"

rm -rf "$B_DIR" "$B_DIR2"

step "graceful stop"
docker stop -t 40 "$NAME" >/dev/null || fail "docker stop failed"
ok "stopped"

printf '\n\033[32mall smoke checks passed\033[0m\n'
