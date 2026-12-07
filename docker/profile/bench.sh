#!/bin/bash
#
# Benchmark driver. Produces a comparable snapshot of a running server so an
# optimisation can be argued from numbers instead of impressions.
#
#   ./bench.sh [-c container] [-d seconds] [-i interval] [-s save_probes]
#
# Output: bench-<timestamp>/ with
#   samples.csv   per-tick CPU / threads / RSS / busiest processes
#   saves.csv     save round-trip latency per probe (ms, exit code)
#   meta.txt      image digest + wine version + config, so two runs are known
#                 to be comparable
#   summary.txt   the numbers you actually quote
#
# Compare two runs with:  diff -u run-a/summary.txt run-b/summary.txt

set -u

CONTAINER="ir-server"
DURATION=120
INTERVAL=1
SAVES=5
OUT=""

while getopts "c:d:i:s:o:h" opt; do
	case "$opt" in
		c) CONTAINER="$OPTARG" ;;
		d) DURATION="$OPTARG" ;;
		i) INTERVAL="$OPTARG" ;;
		s) SAVES="$OPTARG" ;;
		o) OUT="$OPTARG" ;;
		h) sed -n '2,15p' "$0"; exit 0 ;;
		*) echo "usage: $0 [-c container] [-d seconds] [-i interval] [-s save_probes]" >&2; exit 2 ;;
	esac
done

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
	echo "container '$CONTAINER' not found; start it first" >&2
	exit 1
fi
if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" != "true" ]; then
	echo "container '$CONTAINER' is not running" >&2
	exit 1
fi

# Refuse to benchmark a server that is not up: an idle container measures nothing.
if ! docker exec "$CONTAINER" /usr/local/bin/ir-entrypoint.sh health >/dev/null 2>&1; then
	echo "server session is not healthy inside '$CONTAINER'; refusing to measure" >&2
	exit 1
fi

OUT="${OUT:-bench-$(date +%Y%m%d-%H%M%S)}"
mkdir -p "$OUT" || exit 1

IMAGE="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER")"

{
	echo "container: $CONTAINER"
	echo "image:     $IMAGE"
	echo "image_id:  $(docker inspect -f '{{.Image}}' "$CONTAINER" | cut -c1-19)"
	# Recorded from a throwaway container: calling `wine --version` against the
	# live prefix can block on its wineserver and would stall the benchmark.
	echo "wine:      $(timeout 60 docker run --rm --entrypoint /usr/bin/wine "$IMAGE" --version 2>/dev/null || echo unavailable)"
	echo "entrypoint:$(timeout 30 docker run --rm --entrypoint /usr/local/bin/ir-entrypoint.sh "$IMAGE" version 2>/dev/null | grep -c . || true) probes ok"
	echo "server_id: $(docker exec "$CONTAINER" sh -c 'printf %s "${SERVER_ID:-01}"')"
	echo "duration:  ${DURATION}s @ ${INTERVAL}s"
	echo "started:   $(date -Is)"
	echo "host:      $(uname -sr) / $(nproc) cpus"
} > "$OUT/meta.txt"

echo "sampling ${DURATION}s ..."
docker exec "$CONTAINER" /usr/local/bin/ir-sample.sh "$INTERVAL" "$DURATION" \
	> "$OUT/samples.csv" 2>"$OUT/samples.err" || true

echo "probing save latency x${SAVES} ..."
echo "elapsed_ms,exit" > "$OUT/saves.csv"
i=0
while [ "$i" -lt "$SAVES" ]; do
	i=$((i + 1))
	start=$(date +%s%3N)
	# Hard timeout: a save that never confirms must not stall the whole run.
	timeout 200 docker exec "$CONTAINER" /usr/local/bin/ir-entrypoint.sh save >/dev/null 2>&1
	rc=$?
	end=$(date +%s%3N)
	echo "$((end - start)),$rc" >> "$OUT/saves.csv"
	sleep 2
done

# --- summary -------------------------------------------------------------
awk -F',' '
	NR == 1 { next }
	{
		n++
		cpu += $2
		if ($2 > cpumax) cpumax = $2
		tot += $3
		if ($3 > tmax) tmax = $3
		rss += $4
		# accumulate per-process share from the "comm=pct|..." column
		split($5, parts, "|")
		for (k in parts) {
			split(parts[k], kv, "=")
			if (kv[1] == "-") continue
			share[kv[1]] += kv[2]
		}
	}
	END {
		if (n == 0) { print "no samples collected"; exit 1 }
		printf "samples:        %d\n", n
		printf "cpu mean:       %.2f %%\n", cpu / n
		printf "cpu max:        %.2f %%\n", cpumax
		printf "threads mean:   %.0f (max %d)\n", tot / n, tmax
		printf "rss mean:       %.1f MB\n", rss / n
		print  "cpu share by process (mean of ticks, only when busy):"
		for (p in share) printf "  %-24s %.2f %%\n", p, share[p] / n
	}
' "$OUT/samples.csv" > "$OUT/summary.txt" 2>/dev/null || true

awk -F',' 'NR > 1 { n++; s += $1; if ($1 > mx) mx = $1; if ($2 != 0) bad++ }
	END {
		if (n == 0) { print "save: no probes"; exit }
		printf "save mean:      %.0f ms\n", s / n
		printf "save max:       %d ms\n", mx
		printf "save failures:  %d / %d\n", bad + 0, n
	}' "$OUT/saves.csv" >> "$OUT/summary.txt" 2>/dev/null || true

echo
echo "=== $OUT/summary.txt ==="
cat "$OUT/summary.txt"
echo
echo "full data in $OUT/"
