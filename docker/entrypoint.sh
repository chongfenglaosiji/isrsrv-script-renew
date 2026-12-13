#!/usr/bin/env bash
#
# ir-entrypoint.sh -- container-native lifecycle for the Interstellar Rift
# dedicated server (Steam app 363360) running under Wine.
#
# Replaces the systemd units + isrsrv-script.bash wrapper. Everything the old
# wrapper did through `systemctl --user` is done directly here:
#
#   unit ExecStartPre  -> provision_prefix + install_or_update
#   unit ExecStart     -> tmux session running wine IR.exe
#   unit ExecStop      -> console `quittimer`
#   unit ExecStartPost -> nothing (no notifications by request)
#   systemd Restart=   -> exit 1 on unexpected death; let Docker restart us
#   timer-1 / timer-2  -> optional SAVE_INTERVAL_SECONDS / BACKUP_INTERVAL_SECONDS
#
# Subcommands: run (default) | update | save | backup | console | shell |
#              provision | health | version

set -Eeuo pipefail

# ---------------------------------------------------------------------------
# Configuration. Everything is env-overridable; nothing here needs a rebuild.
# ---------------------------------------------------------------------------
APP_ID="${APP_ID:-363360}"

IR_HOME="${IR_HOME:-/srv/ir}"
IR_USER="${IR_USER:-ir}"
RUN_AS_ROOT="${RUN_AS_ROOT:-0}"

WINEPREFIX="${WINEPREFIX:-$IR_HOME/prefix}"
WINEARCH="${WINEARCH:-win64}"
# Matches the layout the original script proved works: game inside drive_c.
GAME_DIR="${GAME_DIR:-$WINEPREFIX/drive_c/Games/InterstellarRift}"
# Wine creates the user tree from the unix user name; a migrated install will
# have a different one, so resolve it instead of hardcoding.
GAME_CONFIG_DIR="${GAME_CONFIG_DIR:-}"

SERVER_ID="${SERVER_ID:-01}"
SESSION="${SESSION:-IsRSrv}"
TMUX_SOCKET="${TMUX_SOCKET:-$IR_HOME/run/tmux.sock}"

LOG_DIR="${LOG_DIR:-$IR_HOME/logs}"
CONSOLE_LOG="${CONSOLE_LOG:-$LOG_DIR/console.log}"
BACKUP_DIR="${BACKUP_DIR:-$IR_HOME/backups}"
STATE_DIR="${STATE_DIR:-$IR_HOME/.state}"

# Lifecycle timings.
QUIT_GRACE_SECONDS="${QUIT_GRACE_SECONDS:-30}"
STOP_TIMEOUT="${STOP_TIMEOUT:-180}"
SAVE_TIMEOUT="${SAVE_TIMEOUT:-180}"
# The string the game console prints when a save finished. Taken from the
# original wrapper; override it if a build words it differently.
SAVE_MARKER="${SAVE_MARKER:-Save completed.}"
SAVE_INTERVAL_SECONDS="${SAVE_INTERVAL_SECONDS:-0}"
BACKUP_INTERVAL_SECONDS="${BACKUP_INTERVAL_SECONDS:-0}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-7}"
# Keep at most this many archives per instance, newest kept. 0 disables it.
# Age-based retention alone does not bound the file count: hourly backups kept
# for a week leave 168 of them, which is a lot of small archives to page through
# from the panel.
BACKUP_KEEP_COUNT="${BACKUP_KEEP_COUNT:-0}"

# Provisioning / updating.
SKIP_GAME_INSTALL="${SKIP_GAME_INSTALL:-0}"
UPDATE_ON_START="${UPDATE_ON_START:-0}"
# App 363360 is the retail "Game" package (with EULA), not an anonymously
# downloadable dedicated-server app, so installation needs an account that owns
# Interstellar Rift.
STEAM_USER="${STEAM_USER:-}"
STEAM_PASS="${STEAM_PASS:-}"
# steamcmd lives in the volume so its login state (sentry file) survives image
# rebuilds; the copy in the image is only a seed.
STEAMCMD_DIR="${STEAMCMD_DIR:-$IR_HOME/steamcmd}"
STEAMCMD_SEED="${STEAMCMD_SEED:-/opt/steamcmd}"
STEAMCMD_URL="${STEAMCMD_URL:-https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz}"
# The recipe the original wrapper used on this specific game. Override with an
# empty string to skip winetricks entirely and keep first boot fast.
WINETRICKS_PACKAGES="${WINETRICKS_PACKAGES-corefonts vcrun2012 dotnet48}"
WINETRICKS_STRICT="${WINETRICKS_STRICT:-0}"
ENABLE_XVFB="${ENABLE_XVFB:-0}"

# Wine tuning. fsync/esync is the single biggest Win32-on-Linux win.
WINE_SYNC="${WINE_SYNC:-fsync}"
WINEDEBUG="${WINEDEBUG:--all}"
WINEDLLOVERRIDES="${WINEDLLOVERRIDES:-}"
IR_EXTRA_ARGS="${IR_EXTRA_ARGS:-}"
# 1 = pass -nossl. Under Wine the master-server SSL does not work, and -nossl
# is what makes the server list register; see docs/ssl-investigation.md.
IR_NOSSL="${IR_NOSSL:-1}"
# Only change this if the build renames its binary; the layout is
# <GAME_DIR>/Build/<IR_EXE>.
IR_EXE="${IR_EXE:-IR.exe}"

# Read-only admin panel, served from this same container. It has no Docker
# socket and never spawns a process; see admin.py. Disabled when no password
# is configured, so an unconfigured install never exposes itself.
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"
ADMIN_USER="${ADMIN_USER:-admin}"
ADMIN_BIND="${ADMIN_BIND:-0.0.0.0}"
ADMIN_PORT="${ADMIN_PORT:-8080}"
# Empty for a normal server; "1" only for `panel`, which must not drive a server.
PANEL_READONLY="${PANEL_READONLY:-}"
PANEL_PID=""
# How long to sit in "waiting for the game files" while the operator logs in
# through the panel. 30 minutes is enough for a phone approval plus a download.
GAME_WAIT_TIMEOUT="${GAME_WAIT_TIMEOUT:-1800}"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
log()  { printf '%s [ir] %s\n' "$(date -u +%FT%TZ)" "$*"; }
warn() { printf '%s [ir] WARN %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
die()  { printf '%s [ir] FATAL %s\n' "$(date -u +%FT%TZ)" "$*" >&2; exit 1; }

tmux_cmd() { tmux -S "$TMUX_SOCKET" "$@"; }
session_alive() { tmux_cmd has-session -t "$SESSION" 2>/dev/null; }

# ---------------------------------------------------------------------------
# Privilege handling: start as root, fix volume ownership, then drop.
# ---------------------------------------------------------------------------
drop_privileges() {
	[ "${IR_DROPPED:-0}" = "1" ] && return 0
	[ "$(id -u)" = "0" ] || return 0
	[ "$RUN_AS_ROOT" = "1" ] && return 0

	local uid gid
	uid=$(id -u "$IR_USER")
	gid=$(id -g "$IR_USER")
	mkdir -p "$IR_HOME"
	# Cheap recursive chown of only what we own, to keep big volumes fast.
	find "$IR_HOME" \( ! -user "$uid" -o ! -group "$gid" \) -print0 2>/dev/null |
		xargs -0 -r chown -h "$uid:$gid" 2>/dev/null || true

	log "dropping privileges to $IR_USER ($uid:$gid)"
	export IR_DROPPED=1
	exec setpriv --reuid="$uid" --regid="$gid" --init-groups -- \
		/usr/local/bin/ir-entrypoint.sh "$@"
}

# ---------------------------------------------------------------------------
# Filesystem layout
# ---------------------------------------------------------------------------
preflight() {
	mkdir -p "$IR_HOME" "$LOG_DIR" "$BACKUP_DIR" "$STATE_DIR" "$(dirname "$TMUX_SOCKET")"
	# tmux refuses to create its socket in a world-writable dir.
	chmod 0700 "$(dirname "$TMUX_SOCKET")"
	touch "$CONSOLE_LOG"

	# Keep ~ inside the volume too: steamcmd writes its sentry file and caches
	# to ~/.steam, and losing that on every image rebuild means re-passing
	# Steam Guard each time.
	export HOME="${IR_HOME}/home"
	mkdir -p "$HOME" "${HOME}/.steam"

	# Wine's own env; harmless when the prefix is already provisioned.
	export WINEPREFIX WINEARCH WINE_LARGE_ADDRESS_AWARE=1
	export WINEDEBUG WINEDLLOVERRIDES
	export WINEPREFIX

	# A valid runtime dir is not cosmetic here. Without it IR.exe dies during
	# startup inside System.Console.set_InputEncoding (via AttachConsole) with
	# "System.IO.IOException: Invalid access", which is what made the server
	# exit two seconds after launch. Verified by A/B: same launcher, only this
	# variable differs.
	export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-$IR_HOME/run/xdg}"
	mkdir -p "$XDG_RUNTIME_DIR"
	chmod 0700 "$XDG_RUNTIME_DIR"
	case "$WINE_SYNC" in
		fsync) export WINEFSYNC=1; unset WINEESYNC || true ;;
		esync) export WINEESYNC=1; unset WINEFSYNC || true ;;
		none)  unset WINEFSYNC WINEESYNC || true ;;
		*)     warn "unknown WINE_SYNC='$WINE_SYNC', using fsync"; export WINEFSYNC=1 ;;
	esac

	# esync/fsync both live or die by the fd limit.
	local nofile
	nofile=$(ulimit -n)
	if [ "$nofile" != "unlimited" ] && [ "$nofile" -lt 65535 ] 2>/dev/null; then
		ulimit -n 65535 2>/dev/null || warn "could not raise ulimit -n (currently $nofile); $WINE_SYNC may be disabled by Wine"
	fi

	resolve_config_dir
}

resolve_config_dir() {
	[ -n "$GAME_CONFIG_DIR" ] && return 0
	local cand
	for cand in "$WINEPREFIX/drive_c/users"/*/AppData/Roaming/InterstellarRift; do
		[ -d "$cand" ] && { GAME_CONFIG_DIR="$cand"; break; }
	done
	[ -n "$GAME_CONFIG_DIR" ] || GAME_CONFIG_DIR="$WINEPREFIX/drive_c/users/$(id -un)/AppData/Roaming/InterstellarRift"
	export GAME_CONFIG_DIR
}

# ---------------------------------------------------------------------------
# Provisioning: create the Wine prefix once, then install the game once.
# ---------------------------------------------------------------------------
provision_prefix() {
	mkdir -p "$WINEPREFIX"

	if [ ! -f "$WINEPREFIX/system.reg" ]; then
		log "initialising Wine prefix at $WINEPREFIX ($WINEARCH)"
		# Keep wineboot's output: discarding it once turned a diagnosable failure
		# into "wineboot failed" with no reason. It goes to the state dir so it
		# survives the container and is visible through the admin panel.
		local bootlog="$STATE_DIR/wineboot.log"
		# mscoree=d keeps wineboot from trying to install Mono mid-boot.
		if ! WINEDLLOVERRIDES="mscoree=d" wineboot --init /nogui >"$bootlog" 2>&1; then
			warn "wineboot failed; last lines of $bootlog:"
			tail -n 15 "$bootlog" 2>/dev/null | while IFS= read -r line; do warn "  $line"; done
			die "wineboot failed; see $bootlog"
		fi
		# Give wineserver a moment to flush its registry files, but never hang
		# the boot on a lingering process.
		timeout 60 wineserver -w 2>/dev/null || true
	else
		log "Wine prefix already present"
	fi

	[ -f "$STATE_DIR/prefix-ready" ] && return 0
	touch "$STATE_DIR/prefix-ready"
}

# The image ships the winetricks payload (~135 MB of fonts, vcrun2012 and .NET
# 4.x) so first boot installs instead of downloading. Copy what the volume does
# not already have: an existing install keeps whatever it downloaded itself, and
# a partial image cache still helps.
WINETRICKS_CACHE_SEED="${WINETRICKS_CACHE_SEED:-/opt/winetricks-cache}"

seed_winetricks_cache() {
	local seed="$WINETRICKS_CACHE_SEED"
	local dest="${HOME:-$IR_HOME/home}/.cache/winetricks"
	[ -d "$seed" ] || return 0
	mkdir -p "$dest" 2>/dev/null || return 0

	local pkg n=0
	for pkg in "$seed"/*; do
		[ -d "$pkg" ] || continue
		[ -d "$dest/$(basename "$pkg")" ] && continue
		cp -a "$pkg" "$dest/" 2>/dev/null && n=$((n + 1))
	done
	[ "$n" -gt 0 ] && log "seeded $n winetricks package cache(s) from the image"
	return 0
}

provision_winetricks() {
	[ -f "$STATE_DIR/winetricks-done" ] && return 0
	[ -n "$WINETRICKS_PACKAGES" ] || { log "WINETRICKS_PACKAGES empty, skipping winetricks"; touch "$STATE_DIR/winetricks-done"; return 0; }

	seed_winetricks_cache

	log "installing winetricks payload: $WINETRICKS_PACKAGES (first boot only, this takes a while)"

	# winetricks' GUI installers need a display; this one never leaves the box.
	local display_ctx=()
	if [ "$ENABLE_XVFB" = "1" ] || [ -z "${DISPLAY:-}" ]; then
		display_ctx=(xvfb-run -a -s "-screen 0 1024x768x16")
	fi

	local pkg rc=0
	for pkg in $WINETRICKS_PACKAGES; do
		check_stop
		log "  winetricks $pkg"
		"${display_ctx[@]}" winetricks -q "$pkg" || { rc=$?; warn "winetricks $pkg exited $rc"; }
	done
	check_stop

	if [ "$rc" -ne 0 ] && [ "$WINETRICKS_STRICT" = "1" ]; then
		die "winetricks provisioning failed (WINETRICKS_STRICT=1); remove $STATE_DIR/winetricks-done and retry after fixing"
	fi
	touch "$STATE_DIR/winetricks-done"
	log "winetricks provisioning finished"
}

steam_login_args() {
	if [ -z "$STEAM_USER" ]; then
		printf '+login\nanonymous\n'
	elif [ -n "$STEAM_PASS" ]; then
		printf '+login\n%s\n%s\n' "$STEAM_USER" "$STEAM_PASS"
	else
		# No password given: rely on the sentry file left by `login`. steamcmd
		# will use it when it is valid, and fail loudly when it is not.
		printf '+login\n%s\n' "$STEAM_USER"
	fi
}

# steamcmd is seeded from the image into the volume so its login state persists.
ensure_steamcmd() {
	[ -x "$STEAMCMD_DIR/steamcmd.sh" ] && return 0
	mkdir -p "$STEAMCMD_DIR"
	if [ -x "$STEAMCMD_SEED/steamcmd.sh" ]; then
		log "seeding steamcmd into $STEAMCMD_DIR (one-time, keeps login state in the volume)"
		cp -a "$STEAMCMD_SEED/." "$STEAMCMD_DIR/"
	else
		log "downloading steamcmd bootstrap"
		curl -fsSL "$STEAMCMD_URL" | tar -xz -C "$STEAMCMD_DIR" ||
			die "could not download steamcmd"
		chmod +x "$STEAMCMD_DIR/steamcmd.sh"
		timeout 300 "$STEAMCMD_DIR/steamcmd.sh" +quit >/dev/null 2>&1 || true
	fi
}

# Steam's sentry (ssfn*) files let a later login skip the password and the
# Steam Guard code. They are written by `login` and live in the volume.
has_sentry() {
	[ -d "${HOME:-/nonexistent}" ] || return 1
	[ -d "$STEAMCMD_DIR" ] || return 1
	for d in "$HOME" "$HOME/Steam" "$STEAMCMD_DIR"; do
		[ -d "$d" ] || continue
		# shellcheck disable=SC2144
		if compgen -G "$d/ssfn*" >/dev/null 2>&1; then return 0; fi
	done
	return 1
}

# Turn Steam's terse failures into something actionable.
explain_steam_failure() {
	local out="$1"
	if grep -qiE 'Steam Guard mobile authenticator|confirm the login in the Steam Mobile app|Timed out waiting for confirmation'; then
		# The single most common blocker for accounts with 2FA: the password
		# path cannot wait for a human to tap "approve" on a phone.
		warn "this account uses the Steam Guard MOBILE authenticator."
		warn "A password-only login cannot approve itself, so Steam timed out."
		warn "Open the Steam app on your phone FIRST, then run:"
		warn "    docker compose run --rm ir login"
		warn "and approve the request on the phone while it waits."
		warn "That leaves a sentry file in the volume, so later runs need no approval."
	elif grep -qE 'Missing configuration' "$out"; then
		warn "Steam says 'Missing configuration' for app $APP_ID."
		warn "That appid is the retail Game package with an EULA -- it is not anonymously downloadable."
		warn "Set STEAM_USER and STEAM_PASS to an account that owns Interstellar Rift."
	elif grep -qiE 'Invalid Password|FAILED login|Account Login Denied|Invalid Login Auth Code'; then
		warn "Steam rejected the login. Check STEAM_USER/STEAM_PASS."
		if [ -z "$STEAM_PASS" ]; then
			warn "No STEAM_PASS is set and the cached sentry file was not enough --"
			warn "run 'docker compose run --rm ir login' once to authenticate interactively;"
			warn "the resulting sentry file stays in $HOME/.steam inside the volume."
		fi
	elif grep -qiE 'No subscription|not entitled'; then
		warn "the account is not entitled to app $APP_ID."
	fi
}

# steamcmd reads one argument per line when fed through readarray.
install_or_update() {
	case "$SKIP_GAME_INSTALL" in
		1) log "SKIP_GAME_INSTALL=1, leaving game files untouched"; return 0 ;;
	esac

	ensure_steamcmd
	mkdir -p "$GAME_DIR"
	log "steam: app $APP_ID -> $GAME_DIR (validate)"
	if [ -z "$STEAM_USER" ]; then
		log "no STEAM_USER given; trying anonymous (expected to fail for this appid)"
	elif [ -z "$STEAM_PASS" ] && ! has_sentry; then
		# Fail before a 90-second download attempt that cannot succeed.
		warn "STEAM_PASS is empty and no cached sentry file was found in $HOME."
		warn "Steam needs either a password or a cached login to update this app."
		warn "Run once:  docker compose run --rm ir login"
		return 1
	fi

	local args=()
	local line
	# Order matters: steamcmd applies force_install_dir only to commands that
	# follow it, so it goes before login (same order the original script used).
	args+=(+@sSteamCmdForcePlatformType windows +force_install_dir "$GAME_DIR")
	while IFS= read -r line; do args+=("$line"); done < <(steam_login_args)
	args+=(+app_update "$APP_ID" validate +quit)

	# steamcmd is chatty and returns 0 even when a depot fails, so look for the
	# success marker rather than trusting the exit status alone.
	local out="$STATE_DIR/steamcmd-last.log"
	: > "$out"

	# The panel downloads with the same steamcmd, and two instances writing one
	# steamapps/ corrupts the appmanifest. Both sides take this lock. Taken here,
	# after every early return above, so no exit path can leak it, and
	# non-blocking: if a panel download already holds it, that download is doing
	# the work and the caller waits instead of racing it.
	if ! steamcmd_lock; then
		warn "another steamcmd is running (a panel download?); not starting a second one"
		warn "see $STATE_DIR/steamcmd.lock"
		return 1
	fi

	# `set +e` on purpose: with `set -e` any steamcmd failure would abort before
	# the marker check below could explain what went wrong.
	set +e
	"$STEAMCMD_DIR/steamcmd.sh" "${args[@]}" 2>&1 | tee -a "$out"
	local rc=${PIPESTATUS[0]}
	set -e
	steamcmd_unlock

	if ! grep -qE 'Success! App .* fully installed' "$out"; then
		[ "$rc" -eq 0 ] && warn "steamcmd exited 0 without a success marker; see $out"
		[ "$rc" -ne 0 ] && warn "steamcmd exited $rc; see $out"
		explain_steam_failure "$out"
		return 1
	fi

	# The marker is not proof. steamcmd prints it when the content is only staged
	# under steamapps/downloading and the commit never ran (appmanifest keeps
	# UpdateResult=8 and an empty InstalledDepots). Trusting it marked the volume
	# ready while the binary was absent; require_game then died, and under
	# restart: unless-stopped that became a loop the panel could not break out of.
	if [ ! -f "$(game_exe)" ]; then
		warn "steamcmd reported success, but $IR_EXE is not at $(game_exe)"
		warn "content is probably staged under $GAME_DIR/steamapps/downloading"
		warn "see $out"
		explain_steam_failure "$out"
		return 1
	fi

	log "steam: app $APP_ID is up to date"
	touch "$STATE_DIR/game-ready"
}

game_exe() { printf '%s/Build/%s' "$GAME_DIR" "$IR_EXE"; }

require_game() {
	[ -f "$(game_exe)" ] ||
		die "$IR_EXE not found at $(game_exe). Run with SKIP_GAME_INSTALL=0 (default) or check $STATE_DIR/steamcmd-last.log"
}

# ---------------------------------------------------------------------------
# steamcmd mutex.
#
# The entrypoint and the admin panel both run steamcmd against the same
# steamapps/. Two at once corrupts the appmanifest, so they share a lock file.
# The entrypoint takes it non-blocking: losing the race means a panel download
# is already running, which is the outcome we want anyway.
# ---------------------------------------------------------------------------
STEAMCMD_LOCK="$STATE_DIR/steamcmd.lock"

steamcmd_lock() {
	# The redirection is scoped to the group on purpose. A bare
	# `exec 9>file 2>/dev/null` would redirect this shell's stderr to /dev/null
	# for the rest of its life, silently swallowing every warn and FATAL that
	# follows -- which is exactly how a missing warning hid this whole code path.
	{ exec 9>"$STEAMCMD_LOCK"; } 2>/dev/null || return 1
	if ! flock -n 9 2>/dev/null; then
		{ exec 9>&-; } 2>/dev/null || true
		return 1
	fi
	return 0
}

steamcmd_unlock() {
	{ exec 9>&-; } 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------
build_launch_command() {
	# Base flags are the ones the original unit proved, nothing invented.
	local launch_args="-server -serverAddition $SERVER_ID -inline -linux"
	# -nossl exists because SSL to the master server does not work under Wine.
	# Community reports (7thCore, 2021) say the server list only registers with
	# -nossl under Wine, so it is the working configuration, not a degradation.
	# See docs/ssl-investigation.md before changing it.
	[ "$IR_NOSSL" = "1" ] && launch_args="$launch_args -nossl"
	launch_args="$launch_args -noConsoleAutoComplete"
	[ -n "$IR_EXTRA_ARGS" ] && launch_args="$launch_args $IR_EXTRA_ARGS"
	# The trailing `| cat` is load-bearing, not cosmetic. IR.exe calls
	# ConsoleHelper.AttachConsole() and then System.Console.set_InputEncoding();
	# when its stdout is the raw pty it throws
	#   System.IO.IOException: Invalid access.
	# and dies before the server starts. Redirecting stdout through a pipe makes
	# that call succeed. Verified by A/B: identical launcher, only this differs.
	printf 'wine ./%s %s 2>&1 | cat' "$IR_EXE" "$launch_args"
}

start_xvfb_if_needed() {
	[ "$ENABLE_XVFB" = "1" ] || return 0
	command -v Xvfb >/dev/null || { warn "ENABLE_XVFB=1 but Xvfb missing"; return 0; }
	if ! pgrep -x Xvfb >/dev/null 2>&1; then
		Xvfb :99 -screen 0 1024x768x16 >/dev/null 2>&1 &
		export DISPLAY=:99
		log "started Xvfb on :99"
		sleep 1
	fi
}

# ---------------------------------------------------------------------------
# Queued config edits.
#
# A running IR.exe keeps its configuration in memory and writes it back to
# server_<id>.json on every save -- including the save a graceful restart makes
# on the way out. So "edit in the panel, then press restart" reverted the edit
# with the very save that made the restart graceful.
#
# The panel therefore also queues edits in .state/config-pending.json. Apply that
# here, immediately before the server reads the file, and clear it. Doing it at
# start time rather than at save time means it does not matter who wins the race
# with the game's own save.
# ---------------------------------------------------------------------------
CONFIG_PENDING="$STATE_DIR/config-pending.json"

apply_pending_config() {
	[ -f "$CONFIG_PENDING" ] || return 0

	local cfg="$GAME_CONFIG_DIR/server_${SERVER_ID}.json"
	if [ ! -f "$cfg" ]; then
		warn "queued config edits exist but $cfg is missing; leaving them queued"
		return 0
	fi

	local applied rc=0
	applied=$(python3 - "$CONFIG_PENDING" "$cfg" <<'PY'
import json, os, sys

pending_path, cfg_path = sys.argv[1], sys.argv[2]
try:
    with open(pending_path, encoding="utf-8") as fh:
        pending = json.load(fh)
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
except (OSError, ValueError) as exc:
    sys.stderr.write("cannot read queued edits or config: %s\n" % exc)
    sys.exit(2)
if not isinstance(pending, dict) or not isinstance(cfg, dict):
    sys.stderr.write("queued edits or config is not a JSON object\n")
    sys.exit(2)

applied = []
for key, value in pending.items():
    if key not in cfg:
        # The game dropped the field, or the queue is from another version.
        sys.stderr.write("ignoring queued key not in config: %s\n" % key)
        continue
    if cfg[key] != value:
        cfg[key] = value
        applied.append(key)

if applied:
    tmp = cfg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=4, ensure_ascii=False)
    os.replace(tmp, cfg_path)
print(" ".join(applied))
PY
	) || rc=$?

	if [ "$rc" -ne 0 ]; then
		warn "could not apply queued config edits; they stay queued for the next start"
		return 0
	fi

	if [ -n "$applied" ]; then
		log "applied queued config edit(s): $applied"
	else
		log "queued config edits were already in place"
	fi
	rm -f "$CONFIG_PENDING" 2>/dev/null || true
	return 0
}

start_server() {
	require_game
	apply_pending_config
	start_xvfb_if_needed

	if session_alive; then
		log "server session already exists, not starting a second one"
		return 0
	fi

	local workdir="$GAME_DIR/Build"
	local cmd
	cmd=$(build_launch_command)

	log "starting server $SERVER_ID in tmux session '$SESSION'"
	# A tmux pane is required at all: it provides the console that IR.exe's
	# ConsoleHelper.AttachConsole() needs. Starting it directly (no launcher
	# indirection) is what the A/B runs showed to be reliable.
	tmux_cmd new-session -d -s "$SESSION" -c "$workdir" "$cmd"
	# Deliberately NOT setting remain-on-exit: when the last pane dies the
	# session must disappear, because session existence is the liveness signal
	# used for both crash detection and shutdown. The console output survives in
	# $CONSOLE_LOG either way.
	# Very wide pane on purpose: the save detector greps for "Save completed."
	# and a narrow pane would wrap it across two lines. Same trick as the
	# original tmux config (resize-window -x 10000).
	tmux_cmd resize-window -t "$SESSION" -x 10000 -y 24 2>/dev/null || true
	# Everything the console prints (including wine stderr) lands here.
	tmux_cmd pipe-pane -o -t "$SESSION" "cat >> '$CONSOLE_LOG'"
}

stream_console_log() {
	# Mirror the game console into the container log so `docker logs` works.
	tail -n 0 -F "$CONSOLE_LOG" 2>/dev/null &
	TAIL_PID=$!
}

console_send() {
	session_alive || { warn "no running session to send '$1' to"; return 1; }
	tmux_cmd send-keys -t "$SESSION.0" "$1" ENTER
}

save_once() {
	local offset
	offset=$(stat -c %s "$CONSOLE_LOG" 2>/dev/null || echo 0)
	log "requesting save"
	console_send 'save' || return 1

	local deadline=$(( $(date +%s) + SAVE_TIMEOUT ))
	local chunk
	while [ "$(date +%s)" -lt "$deadline" ]; do
		# Read instead of piping into `grep -q`: under `set -o pipefail` grep
		# exits early, tail dies of SIGPIPE and the pipeline reports failure
		# even on a match -- the save would never be seen as completed.
		chunk=$(tail -c "+$((offset + 1))" "$CONSOLE_LOG" 2>/dev/null || true)
		if [[ "$chunk" == *"$SAVE_MARKER"* ]]; then
			log "save completed"
			return 0
		fi
		sleep 2
	done
	warn "save did not complete within ${SAVE_TIMEOUT}s"
	return 1
}

# Keep only the newest $BACKUP_KEEP_COUNT archives for this instance.
#
# Only files matching "*_<SERVER_ID>.tar.gz" are considered, so pointing several
# instances at one directory cannot make them delete each other's backups.
# Ordering is by mtime rather than by name: a file renamed by hand still retires
# by age instead of vanishing because its name sorts early.
prune_backup_count() {
	[ "$BACKUP_KEEP_COUNT" -gt 0 ] 2>/dev/null || return 0

	local kept=0 removed=0 mtime path
	while IFS=$'\t' read -r mtime path; do
		[ -n "${path:-}" ] || continue
		if [ "$kept" -lt "$BACKUP_KEEP_COUNT" ]; then
			kept=$((kept + 1))
			continue
		fi
		if rm -f -- "$path" 2>/dev/null; then
			removed=$((removed + 1))
			log "backup pruned over the ${BACKUP_KEEP_COUNT}-archive limit: $(basename "$path")"
		else
			warn "could not prune $(basename "$path")"
		fi
	done < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name "*_${SERVER_ID}.tar.gz" \
		-printf '%T@\t%p\n' 2>/dev/null | sort -rn)

	[ "$removed" -gt 0 ] && log "backup retention: kept $kept, pruned $removed"
	return 0
}

backup_once() {
	[ -d "$GAME_CONFIG_DIR" ] || { warn "no config dir at $GAME_CONFIG_DIR, nothing to back up"; return 1; }
	save_once || warn "backing up without a confirmed save"

	local ts out
	ts=$(date +%Y%m%d-%H%M%S)
	out="$BACKUP_DIR/${ts}_${SERVER_ID}.tar.gz"

	local -a items=()
	local f
	for f in "$GAME_CONFIG_DIR"/*_"$SERVER_ID"; do
		[ -e "$f" ] && items+=("$(basename "$f")")
	done
	# Per-instance world settings live in server_<id>.json, which does NOT match
	# the *_<id> glob (it ends in .json) -- the original wrapper's backup missed
	# it too, so it is added explicitly.
	[ -f "$GAME_CONFIG_DIR/server_${SERVER_ID}.json" ] && items+=("server_${SERVER_ID}.json")
	[ -f "$GAME_CONFIG_DIR/Config.json" ] && items+=(Config.json)
	[ "${#items[@]}" -gt 0 ] || { warn "nothing to back up in $GAME_CONFIG_DIR"; return 1; }

	log "backup -> $out"
	tar -czf "$out" -C "$GAME_CONFIG_DIR" "${items[@]}"
	log "backup written: $(du -h "$out" | cut -f1)"

	if [ "$BACKUP_RETENTION_DAYS" -gt 0 ] 2>/dev/null; then
		find "$BACKUP_DIR" -maxdepth 1 -name '*.tar.gz' -mtime "+$BACKUP_RETENTION_DAYS" -delete 2>/dev/null || true
	fi
	prune_backup_count
}

save_loop() {
	while true; do
		sleep "$SAVE_INTERVAL_SECONDS"
		session_alive && save_once || true
	done
}

# Heartbeat for the read-only admin panel. It has no Docker socket on purpose,
# so "is the server running" has to be published here: the panel treats a fresh
# heartbeat plus a live tmux session as running, and a stale one as stopped.
status_loop() {
	local f="$STATE_DIR/status.json"
	while true; do
		local alive=false
		session_alive && alive=true
		printf '{"heartbeat":%s,"pid":%s,"session_alive":%s,"server_id":"%s","console_log":"%s"}\n' \
			"$(date +%s)" "$$" "$alive" "$SERVER_ID" "$CONSOLE_LOG" > "$f.tmp" 2>/dev/null &&
			mv -f "$f.tmp" "$f" 2>/dev/null || true
		sleep 5
	done
}

backup_loop() {
	while true; do
		sleep "$BACKUP_INTERVAL_SECONDS"
		session_alive && backup_once || true
	done
}

# ---------------------------------------------------------------------------
# Shutdown. Mirrors ExecStop: ask the game to quit, then wait for it.
# ---------------------------------------------------------------------------
STOP_REQUESTED=0

# Any long phase can be interrupted by `docker stop`; without these checks the
# boot would carry on and the container would sit for the full grace period
# before being SIGKILLed.
check_stop() {
	[ "$STOP_REQUESTED" = "1" ] || return 0
	log "stop requested during boot; exiting without starting the server"
	exit 0
}

# --- in-place restart ------------------------------------------------------
# The panel drops this marker and then quits the game. A marker older than
# RESTART_MARKER_TTL is ignored, so a game that crashed on its own cannot be
# mistaken for a requested restart.
RESTART_MARKER="$STATE_DIR/restart-requested"
RESTART_MARKER_TTL="${RESTART_MARKER_TTL:-300}"

restart_requested() {
	[ -f "$RESTART_MARKER" ] || return 1
	local now mtime
	now=$(date +%s)
	mtime=$(date -r "$RESTART_MARKER" +%s 2>/dev/null || echo 0)
	[ $(( now - mtime )) -le "$RESTART_MARKER_TTL" ]
}

clear_restart_request() {
	rm -f "$RESTART_MARKER" 2>/dev/null || true
}

request_stop() {
	[ "$STOP_REQUESTED" = "1" ] && return 0
	STOP_REQUESTED=1
	log "shutdown requested; asking the server to quit (${QUIT_GRACE_SECONDS}s grace)"

	if session_alive; then
		console_send "quittimer $QUIT_GRACE_SECONDS Server shutting down in $QUIT_GRACE_SECONDS seconds!" || true
	fi

	local deadline=$(( $(date +%s) + STOP_TIMEOUT ))
	while session_alive && [ "$(date +%s)" -lt "$deadline" ]; do
		sleep 1
	done

	if session_alive; then
		warn "server did not exit within ${STOP_TIMEOUT}s; killing the session"
		tmux_cmd kill-server 2>/dev/null || true
	fi
	wineserver -k 2>/dev/null || true
	log "server stopped"
}

cleanup() {
	[ -n "${TAIL_PID:-}" ] && kill "$TAIL_PID" 2>/dev/null || true
	[ -n "${PANEL_PID:-}" ] && kill "$PANEL_PID" 2>/dev/null || true
}

# Started before provisioning so the panel is reachable while the 10-25 minute
# first-run download is happening -- that is exactly when you want to watch it.
start_admin_panel() {
	[ -n "$ADMIN_PASSWORD" ] || { log "no ADMIN_PASSWORD set; admin panel disabled"; return 0; }
	command -v python3 >/dev/null 2>&1 || { warn "python3 not found; admin panel disabled"; return 0; }

	ADMIN_USER="$ADMIN_USER" ADMIN_PASSWORD="$ADMIN_PASSWORD" \
	ADMIN_BIND="$ADMIN_BIND" ADMIN_PORT="$ADMIN_PORT" IR_HOME="$IR_HOME" \
	STEAMCMD_DIR="$STEAMCMD_DIR" APP_ID="$APP_ID" \
	TMUX_SOCKET="$TMUX_SOCKET" SESSION="$SESSION" \
	PANEL_READONLY="$PANEL_READONLY" \
		python3 /usr/local/bin/ir-admin.py >/dev/null 2>&1 &
	PANEL_PID=$!
	log "admin panel: http://$ADMIN_BIND:$ADMIN_PORT (user $ADMIN_USER)"
}

# Block until the panel (or a manual `login` + `update`) has produced the game.
# Without this the container would exit and take the panel down with it.
wait_for_game_files() {
	local deadline=$(( $(date +%s) + GAME_WAIT_TIMEOUT ))
	log "waiting for the game files: open the panel, log in with Steam, and approve on your phone"
	log "  http://<this-host>:$ADMIN_PORT  ->  下载"
	while [ ! -f "$STATE_DIR/game-ready" ] || [ ! -f "$(game_exe)" ]; do
		check_stop
		if [ "$(date +%s)" -ge "$deadline" ]; then
			warn "gave up waiting after ${GAME_WAIT_TIMEOUT}s"
			return 1
		fi
		sleep 5
	done
	log "game files are ready"
	return 0
}

cmd_run() {
	# Set these first: a `docker stop` during provisioning should still exit
	# cleanly instead of being killed after the grace period.
	trap 'request_stop' TERM INT
	trap cleanup EXIT

	preflight
	start_admin_panel
	check_stop
	provision_prefix
	check_stop
	provision_winetricks
	check_stop

	# Install when the binary is missing, or when the install marker says this
	# volume has never completed a download. Written as explicit branches: the
	# old `A || B && C` form bound as `(A || B) && C`.
	#
	# A marker can survive a download that never committed, so it is only
	# trusted alongside the binary it claims to describe.
	if [ -f "$STATE_DIR/game-ready" ] && [ ! -f "$(game_exe)" ]; then
		warn "clearing stale $STATE_DIR/game-ready: $IR_EXE is not there"
		rm -f "$STATE_DIR/game-ready"
	fi

	local need_install=0
	if [ ! -f "$(game_exe)" ]; then
		need_install=1
	elif [ "$SKIP_GAME_INSTALL" = "0" ] && [ ! -f "$STATE_DIR/game-ready" ]; then
		need_install=1
	fi

	if [ "$need_install" = "1" ]; then
		if ! install_or_update; then
			# The usual cause is Steam Guard: the account needs a human to
			# approve the login on a phone, which no unattended command can do.
			# If the panel is enabled it is the natural place to do that, so
			# stay alive and wait instead of exiting (exiting would kill the
			# panel, leaving no way to log in).
			if [ -n "$ADMIN_PASSWORD" ]; then
				wait_for_game_files || { warn "starting without the game is not possible; stopping"; exit 0; }
			else
				warn "game download did not complete, so the server was not started."
				warn "Run 'docker compose run --rm ir login' to authenticate, then start again."
				exit 0
			fi
		fi
	elif [ "$UPDATE_ON_START" = "1" ]; then
		install_or_update || warn "startup update failed; starting the installed build anyway"
	fi
	check_stop

	# Last resort before starting. If the binary is still missing and the panel
	# is enabled, wait rather than die: dying takes the panel down with it, and
	# restart: unless-stopped brings the container straight back into the same
	# state -- a loop the user cannot break out of to finish the download.
	# This also covers SKIP_GAME_INSTALL=1 with no game at hand.
	if [ ! -f "$(game_exe)" ] && [ -n "$ADMIN_PASSWORD" ]; then
		warn "$IR_EXE is still missing; waiting for the panel to finish the download"
		wait_for_game_files || { warn "gave up waiting; stopping the container"; exit 0; }
	fi

	require_game
	start_server
	stream_console_log
	[ "$SAVE_INTERVAL_SECONDS" -gt 0 ] 2>/dev/null && save_loop &
	[ "$BACKUP_INTERVAL_SECONDS" -gt 0 ] 2>/dev/null && backup_loop &
	status_loop &

	local crashed=0
	while true; do
		if ! session_alive; then
			[ "$STOP_REQUESTED" = "1" ] && break

			# A restart asked for through the panel restarts the *game*, not the
			# container: the panel, the save/backup loops and this supervisor all
			# stay up, and no restart policy is needed.
			if restart_requested; then
				clear_restart_request
				log "restart requested; starting the server again in place"
				start_server || { warn "restart failed"; crashed=1; break; }
				continue
			fi

			# No remain-on-exit: the session is gone because the game exited.
			crashed=1
			warn "server session ended unexpectedly"
			break
		fi
		sleep 2
	done

	[ "$crashed" = "1" ] && { log "exiting non-zero so the restart policy can act"; exit 1; }
	exit 0
}

cmd_health() {
	tmux -S "${TMUX_SOCKET}" has-session -t "${SESSION}" 2>/dev/null
}

cmd_update() {
	# A `docker stop` mid-update should exit at the next phase boundary rather
	# than being killed after the grace period.
	trap 'STOP_REQUESTED=1' TERM INT
	preflight
	check_stop
	provision_prefix
	check_stop
	provision_winetricks
	check_stop
	install_or_update
}

cmd_save()   { preflight; save_once; }
cmd_backup() { preflight; backup_once; }

cmd_console() {
	session_alive || die "no running session to attach to"
	exec tmux -S "$TMUX_SOCKET" attach -t "$SESSION"
}

cmd_shell()  { exec /bin/bash -l; }

# Serve only the read-only admin panel. Useful in two situations: reading the
# logs and config of an install whose Wine prefix is broken, and letting CI
# exercise the panel without needing a working Wine or the game.
cmd_panel() {
	[ -n "$ADMIN_PASSWORD" ] ||
		die "the panel needs ADMIN_PASSWORD; without one it would be an open dashboard"
	preflight
	# Observation only. A panel container given the same volume as a live server
	# shares its tmux socket, and without this it could type into that server's
	# console or restart it -- which is not what "look at the logs" means.
	PANEL_READONLY=1
	export PANEL_READONLY
	start_admin_panel
	log "panel-only mode (read-only): no server is running here, control actions are disabled"
	trap 'exit 0' TERM INT
	while true; do sleep 3600; done
}

# Interactive first login. The password and any Steam Guard code are typed by
# the operator into this terminal and are never part of the image, the compose
# file, or the environment. What survives is only the resulting sentry file in
# $HOME/.steam, which lives inside the volume -- so later unattended runs do
# not need the code again.
cmd_login() {
	ensure_steamcmd
	[ -n "$STEAM_USER" ] ||
		die "set STEAM_USER in docker/.env first (leave STEAM_PASS empty to type the password here)"

	if [ ! -t 0 ]; then
		die "login needs a terminal: use 'docker compose run --rm ir login' (not -d)"
	fi

	log "interactive Steam login as '$STEAM_USER'"
	log "enter the password when prompted"
	log "if the account has the Steam Guard MOBILE authenticator, this will print"
	log "'Please confirm the login in the Steam Mobile app' -- open the Steam app"
	log "on your phone and approve it while this waits"
	log "after the login succeeds, type 'quit' at the Steam> prompt"

	export HOME="${IR_HOME}/home"
	mkdir -p "$HOME/.steam"
	# No +quit: steamcmd must stay alive to prompt, then the operator quits it.
	exec "$STEAMCMD_DIR/steamcmd.sh" +login "$STEAM_USER"
}

cmd_version() {
	# Every probe is timeout-guarded: `wine --version` can block on the wineserver
	# of a prefix that a running server already holds, and `version` must never
	# hang a caller (or a benchmark script).
	printf 'entrypoint: 2026.12.06\n'
	printf 'wine:       %s\n' "$(timeout 10 wine --version 2>/dev/null || echo 'unavailable')"
	if [ -x "$STEAMCMD_DIR/steamcmd.sh" ]; then
		printf 'steamcmd:   %s\n' "$STEAMCMD_DIR/steamcmd.sh"
	elif [ -x "$STEAMCMD_SEED/steamcmd.sh" ]; then
		printf 'steamcmd:   %s (seed, not yet in the volume)\n' "$STEAMCMD_SEED/steamcmd.sh"
	else
		printf 'steamcmd:   missing\n'
	fi
}

usage() {
	cat <<- EOF
	usage: ir-entrypoint.sh <command>

	  run        (default) provision, install/update, start, supervise
	  login      interactive Steam login (password + Steam Guard typed here);
	             run this once before 'run' if the account uses 2FA
	  update     install or update the game files, then exit
	  save       issue one save and wait for confirmation
	  backup     one save + one archive into \$IR_HOME/backups
	  console    attach to the running tmux console
	  shell      interactive shell
	  panel      serve only the admin panel (no Wine, no server) -- for
	             inspecting a broken install or an install in progress
	  provision  create the wine prefix and run winetricks, then exit
	  health     exit 0 while the server session is alive
	  version    print component versions
	EOF
}

# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------
command="${1:-run}"
[ $# -gt 0 ] && shift || true

case "$command" in
	run)       drop_privileges run;       cmd_run ;;
	login)     drop_privileges login;     cmd_login ;;
	update)    drop_privileges update;    cmd_update ;;
	save)      drop_privileges save;      cmd_save ;;
	backup)    drop_privileges backup;    cmd_backup ;;
	console)   cmd_console ;;
	shell)     cmd_shell ;;
	panel)     drop_privileges panel;     cmd_panel ;;
	provision) drop_privileges provision; preflight; provision_prefix; provision_winetricks ;;
	health)    cmd_health ;;
	version)   cmd_version ;;
	-h|--help|help) usage ;;
	*)         usage; die "unknown command '$command'" ;;
esac
