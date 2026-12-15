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
	docker rm -f "$NAME" "$NAME-rw" >/dev/null 2>&1 || true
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
# ... nor change the installation: these write files or run steamcmd, and were
# the endpoints left unguarded when the read-only guard was first added.
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X PUT \
	-H 'Content-Type: application/json' -d '{"changes":{"MaxPlayers":1}}' \
	"http://127.0.0.1:${PORT}/api/server")
[ "$c" = "403" ] || fail "read-only panel accepted a server config edit (HTTP $c)"
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X PUT \
	-H 'Content-Type: application/json' -d '{}' \
	"http://127.0.0.1:${PORT}/api/config/server_01.json")
[ "$c" = "403" ] || fail "read-only panel accepted a config file write (HTTP $c)"
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X POST \
	-H 'Content-Type: application/json' -d '{"user":"x","password":"y"}' \
	"http://127.0.0.1:${PORT}/api/steam/login")
[ "$c" = "403" ] || fail "read-only panel accepted a steam login (HTTP $c)"
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X POST \
	-H 'Content-Type: application/json' -d '{}' \
	"http://127.0.0.1:${PORT}/api/steam/cancel")
[ "$c" = "403" ] || fail "read-only panel accepted a steam cancel (HTTP $c)"
ok "read-only mode blocks console, restart, config edits and steam"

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
# Validation happens after the read-only check, so the read-only panel refuses
# every write before this can be exercised. Start a second, writable panel on the
# same volume: admin.py directly, with PANEL_READONLY unset.
NAME_RW="$NAME-rw"
PORT_RW=$((PORT + 1))
docker run -d --name "$NAME_RW" \
	-v "$VOL:/srv/ir" \
	-p "127.0.0.1:${PORT_RW}:8080" \
	-e ADMIN_PASSWORD="$PASS" \
	--entrypoint python3 \
	"$IMG" /usr/local/bin/ir-admin.py >/dev/null
code=""
for _ in $(seq 1 30); do
	code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 \
		-u "admin:$PASS" "http://127.0.0.1:${PORT_RW}/api/status" 2>/dev/null || true)
	[ "$code" = "200" ] && break
	sleep 1
done
[ "$code" = "200" ] || fail "writable panel did not become ready (last HTTP code=${code:-none})"
c=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -u "admin:$PASS" -X PUT \
	-H 'Content-Type: application/json' -d '{"changes":{"NotAKey":1}}' \
	"http://127.0.0.1:${PORT_RW}/api/server")
[ "$c" = "400" ] || fail "unknown key accepted (HTTP $c)"
docker rm -f "$NAME_RW" >/dev/null 2>&1 || true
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
#
# Everything here goes through a named volume rather than a bind mount of a host
# directory. The container chowns the mount to its own uid on start, and on a
# runner whose uid differs from the image's (GitHub's is 1001, the image's 1000)
# the host is then left unable to traverse *or* delete its own scratch files.
# A volume is only ever handled by containers, so that mismatch cannot bite.
V_BK="ir-smoke-bk-$$"
docker volume rm -f "$V_BK" >/dev/null 2>&1 || true
docker volume create "$V_BK" >/dev/null

# Fixture, built inside a container so the volume needs nothing from the host.
# One place builds the archive name so the fixture and the assertions cannot
# disagree about it (the first draft of this test did, and the "should be gone"
# checks then passed for the wrong reason).
docker run --rm -v "$V_BK:/srv/ir" --entrypoint bash "$IMG" -c '
set -e
CFG=/srv/ir/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift
mkdir -p "$CFG/server_01" "$CFG/userdb_01" /srv/ir/backups /srv/ir/.state /srv/ir/logs
: > /srv/ir/prefix/system.reg
printf "{\"ConfigVersion\":2,\"ServerName\":\"smoke\"}\n" > "$CFG/server_01.json"
printf "x\n" > "$CFG/server_01/data"
printf "x\n" > "$CFG/userdb_01/data"
# Five archives one to five hours old, so they sit inside BACKUP_RETENTION_DAYS
# and only the count rule can remove them.
now=$(date +%s)
for i in 1 2 3 4 5; do
    f="/srv/ir/backups/$(printf "2026010%d-000000_01.tar.gz" "$i")"
    : > "$f"
    touch -d "@$((now - (6 - i) * 3600))" "$f"
done
chown -R 1000:1000 /srv/ir
'

if ! docker run --rm -v "$V_BK:/srv/ir" \
	-e BACKUP_KEEP_COUNT=3 \
	--entrypoint /usr/local/bin/ir-entrypoint.sh "$IMG" backup >/tmp/bk.log 2>&1; then
	tail -5 /tmp/bk.log; fail "backup run failed"
fi

# Inspect from a container too: the host has no business reading this volume.
listing=$(docker run --rm -v "$V_BK:/srv/ir:ro" --entrypoint sh "$IMG" -c 'ls /srv/ir/backups' 2>/dev/null)
count=$(printf '%s\n' "$listing" | grep -c '_01\.tar\.gz$' || true)
[ "$count" -eq 3 ] || {
	printf '%s\n' "$listing" | sed 's/^/    /'
	fail "expected 3 archives, found $count"
}
for old in 1 2 3; do
	grep -qx "2026010${old}-000000_01.tar.gz" <<<"$listing" &&
		fail "archive 2026010${old} was older than the limit but survived"
done
for keep in 4 5; do
	grep -qx "2026010${keep}-000000_01.tar.gz" <<<"$listing" ||
		fail "archive 2026010${keep} was within the limit but was deleted"
done
# The run logged which archive it wrote; that one is the newest and must have
# survived. Reading the name from the log beats guessing it with a glob.
new_arch=$(grep -aoE 'backup -> /srv/ir/backups/[^[:space:]]+' /tmp/bk.log | head -1 | sed 's|.*/||')
[ -n "$new_arch" ] || { tail -5 /tmp/bk.log; fail "backup did not report writing an archive"; }
grep -qx "$new_arch" <<<"$listing" ||
	fail "the archive this run wrote ($new_arch) was pruned instead of kept"
ok "kept the newest 3 of 6 ($new_arch survived)"

docker volume rm -f "$V_BK" >/dev/null 2>&1 || true

# 0 must mean unlimited, so an existing deployment is unaffected by the default.
V_BK2="ir-smoke-bk2-$$"
docker volume rm -f "$V_BK2" >/dev/null 2>&1 || true
docker volume create "$V_BK2" >/dev/null
docker run --rm -v "$V_BK2:/srv/ir" --entrypoint bash "$IMG" -c '
set -e
CFG=/srv/ir/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift
mkdir -p "$CFG/server_01" /srv/ir/backups /srv/ir/.state /srv/ir/logs
: > /srv/ir/prefix/system.reg
printf "{\"ConfigVersion\":2}\n" > "$CFG/server_01.json"
printf "x\n" > "$CFG/server_01/data"
now=$(date +%s)
for i in 1 2 3; do
    f="/srv/ir/backups/$(printf "2026010%d-000000_01.tar.gz" "$i")"
    : > "$f"
    touch -d "@$((now - i * 3600))" "$f"
done
chown -R 1000:1000 /srv/ir
'
docker run --rm -v "$V_BK2:/srv/ir" -e BACKUP_KEEP_COUNT=0 \
	--entrypoint /usr/local/bin/ir-entrypoint.sh "$IMG" backup >/dev/null 2>&1 || true
listing2=$(docker run --rm -v "$V_BK2:/srv/ir:ro" --entrypoint sh "$IMG" -c 'ls /srv/ir/backups' 2>/dev/null)
count2=$(printf '%s\n' "$listing2" | grep -c '_01\.tar\.gz$' || true)
[ "$count2" -ge 4 ] || fail "BACKUP_KEEP_COUNT=0 removed archives (found $count2)"
ok "BACKUP_KEEP_COUNT=0 keeps everything"

docker volume rm -f "$V_BK2" >/dev/null 2>&1 || true

step "a config edit made while running survives the restart that applies it"
# A running IR.exe keeps its config in memory and writes it back on every save,
# including the graceful save a restart makes on the way out. Before the queue
# existed, "edit in the panel then press restart" reverted the edit with the very
# save that made the restart graceful. The entrypoint now re-applies the queue
# just before the next start; this drives that whole loop with a stand-in wine.
V_CP="ir-smoke-cp-$$"
N_CP="${NAME}-cp"
P_CP=18098
FAKE_DIR=$(mktemp -d)
chmod 755 "$FAKE_DIR"
cat > "$FAKE_DIR/wine" <<'FAKEWINE'
#!/bin/sh
# Stand-in for wine: answers the two console interactions the entrypoint relies
# on, and stays alive so the tmux session (the liveness signal) exists.
echo "fake wine: $*"
while IFS= read -r line; do
	case "$line" in
	save) echo "[Server]: Save completed." ;;
	quittimer*) echo "[Server]: shutting down"; exit 0 ;;
	"") : ;;
	*) echo "echo: $line" ;;
	esac
done
FAKEWINE
chmod 755 "$FAKE_DIR/wine"

docker rm -f "$N_CP" >/dev/null 2>&1 || true
docker volume rm -f "$V_CP" >/dev/null 2>&1 || true
docker volume create "$V_CP" >/dev/null

docker run --rm -v "$V_CP:/srv/ir" --entrypoint bash "$IMG" -c '
set -e
CFG=/srv/ir/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift
mkdir -p "$CFG" /srv/ir/prefix/drive_c/Games/InterstellarRift/Build \
         /srv/ir/.state /srv/ir/logs /srv/ir/backups /srv/ir/run
: > /srv/ir/prefix/system.reg
: > /srv/ir/prefix/drive_c/Games/InterstellarRift/Build/IR.exe
: > /srv/ir/.state/game-ready
printf "%s\n" "{\"ConfigVersion\":2,\"ServerName\":\"smoke\",\"MaxPlayers\":8}" > "$CFG/server_01.json"
chown -R 1000:1000 /srv/ir
'

docker run -d --name "$N_CP" -v "$V_CP:/srv/ir" \
	-v "$FAKE_DIR/wine:/usr/local/bin/wine:ro" \
	-p "127.0.0.1:${P_CP}:8080" \
	-e ADMIN_PASSWORD="$PASS" -e WINETRICKS_PACKAGES= \
	-e SAVE_INTERVAL_SECONDS=0 -e BACKUP_INTERVAL_SECONDS=0 \
	"$IMG" >/dev/null

CP="http://127.0.0.1:${P_CP}"
for _ in $(seq 1 40); do
	sleep 2
	[ "$(curl -s -o /dev/null -w '%{http_code}' -u "admin:$PASS" "$CP/api/status")" = "200" ] && break
done
cp_status=""
for _ in $(seq 1 30); do
	sleep 2
	cp_status=$(curl -s -u "admin:$PASS" "$CP/api/status" 2>/dev/null || true)
	case "$cp_status" in
	*'"running": true'*) break ;;
	esac
done
case "$cp_status" in
*'"running": true'*) : ;;
*) fail "the server never reported running under the stand-in wine" ;;
esac

saved=$(curl -s -u "admin:$PASS" -X PUT -H 'Content-Type: application/json' \
	-d '{"changes":{"MaxPlayers":42}}' "$CP/api/server")
case "$saved" in
*'"queued": true'*) : ;;
*) echo "    $saved"; fail "the panel did not queue the edit" ;;
esac
docker exec "$N_CP" sh -c 'test -f /srv/ir/.state/config-pending.json' ||
	fail "no config-pending.json was written"

# What the game does on its shutdown save: put its in-memory value back.
docker exec "$N_CP" python3 -c '
import json
p = "/srv/ir/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift/server_01.json"
d = json.load(open(p)); d["MaxPlayers"] = 8
json.dump(d, open(p, "w"), indent=4)
'

curl -s -u "admin:$PASS" -X POST -H 'Content-Type: application/json' \
	-d '{"grace":2}' "$CP/api/restart" >/dev/null

applied=""
for _ in $(seq 1 45); do
	sleep 2
	applied=$(docker exec "$N_CP" python3 -c '
import json
p = "/srv/ir/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift/server_01.json"
print(json.load(open(p)).get("MaxPlayers"))
' 2>/dev/null)
	[ "$applied" = "42" ] && break
done
[ "$applied" = "42" ] || fail "the edit was reverted by the restart (MaxPlayers=$applied, expected 42)"
docker exec "$N_CP" sh -c 'test ! -f /srv/ir/.state/config-pending.json' ||
	fail "the queue was applied but not cleared"
ok "edit made while running is applied by the restart"

docker rm -f "$N_CP" >/dev/null 2>&1 || true
docker volume rm -f "$V_CP" >/dev/null 2>&1 || true
rm -rf "$FAKE_DIR"

step "graceful stop"
docker stop -t 40 "$NAME" >/dev/null || fail "docker stop failed"
ok "stopped"

printf '\n\033[32mall smoke checks passed\033[0m\n'
