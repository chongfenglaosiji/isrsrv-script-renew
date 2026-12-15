#!/bin/bash
#
# In-container sampler. Emits one CSV line per tick:
#
#   ts,total_cpu_pct,threads,rss_mb,top
#
# total_cpu_pct is the *instantaneous* CPU of every process in this container's
# PID namespace (100% == one full core), computed from /proc/<pid>/stat utime+
# stime deltas -- not ps's lifetime average, which is useless for profiling.
# `top` is the three busiest processes as "comm=pct|comm=pct|comm=pct".
#
# Runs inside the server container:
#   docker exec ir-server ir-sample.sh [interval_seconds] [duration_seconds]
# Writes to stdout only, so the caller redirects to a file.

set -u

interval="${1:-1}"
duration="${2:-60}"
hz="${HZ:-$(getconf CLK_TCK 2>/dev/null || echo 100)}"
command -v awk >/dev/null || exit 1

snapshot() {
	local out="$1"
	: > "$out"
	local stat status pid line comm rest cpu threads rss
	for stat in /proc/[0-9]*/stat; do
		pid="${stat#/proc/}"
		pid="${pid%/stat}"
		[ -r "$stat" ] || continue
		line="$(cat "$stat" 2>/dev/null)" || continue
		# comm may contain spaces and parentheses: take everything between the
		# first '(' and the last ')'.
		comm="${line#*(}"
		comm="${comm%%)*}"
		rest="${line##*) }"
		# rest starts at field 3 (state); utime/stime are fields 14/15.
		cpu="$(printf '%s\n' "$rest" | awk '{print $12 + $13}')"
		status="/proc/${pid}/status"
		threads="$(awk '/^Threads:/{print $2}' "$status" 2>/dev/null)"
		rss="$(awk '/^VmRSS:/{print $2}' "$status" 2>/dev/null)"
		printf '%s\t%s\t%s\t%s\t%s\n' \
			"$pid" "${cpu:-0}" "${threads:-0}" "${rss:-0}" "${comm:-?}" >> "$out"
	done
}

tmp1="$(mktemp)"
tmp2="$(mktemp)"
trap 'rm -f "$tmp1" "$tmp2"' EXIT

deadline=$(( $(date +%s) + duration ))
while [ "$(date +%s)" -lt "$deadline" ]; do
	snapshot "$tmp1"
	sleep "$interval"
	snapshot "$tmp2"

	awk -F'\t' -v interval="$interval" -v hz="$hz" -v ts="$(date +%s)" '
		FNR == NR { prev[$1] = $2; comm[$1] = $5; threads[$1] = $3; rss[$1] = $4; next }
		{
			pid = $1
			if (!(pid in prev)) next
			delta_ticks = $2 - prev[pid]
			if (delta_ticks < 0) next
			pct[pid] = (delta_ticks / (interval * hz)) * 100
			cname[pid] = $5
			tot_threads += $3
			tot_rss += $4
			total += pct[pid]
			n++
		}
		END {
			# top three by cpu, ignored when idle
			m = 0
			for (p in pct) {
				if (pct[p] <= 0.05) continue
				order[++m] = p
			}
			for (i = 2; i <= m; i++) {
				v = order[i]
				for (j = i - 1; j >= 1 && pct[order[j]] < pct[v]; j--) order[j + 1] = order[j]
				order[j + 1] = v
			}
			top = ""
			for (i = 1; i <= m && i <= 3; i++) {
				p = order[i]
				top = top (top == "" ? "" : "|") cname[p] "=" sprintf("%.1f", pct[p])
			}
			if (top == "") top = "-"
			printf "%s,%.2f,%d,%.1f,%s\n", ts, total, tot_threads, tot_rss / 1024, top
		}
	' "$tmp1" "$tmp2"
done
