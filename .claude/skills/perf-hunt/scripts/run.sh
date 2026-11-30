#!/bin/bash
# One headless run of the installed app's data with a test host, on a copy of a frozen save (File 1 is what the route's presses load).
# usage: SAVE=<frozen save folder> run.sh <run folder> <seconds> <host>
# env: KEYS (DM_KEYS; default: the four presses that load File 1, keyed by frame), EXTRA ("K=V K=V"), SHOTS (seconds, ascending),
#      MSL, SHMAP, PSO, ARCH (a library, shader map, pipeline bundle or archive other than the app's), SDCARD (practice tools; turns DM_PRACTICE on)
set -u
R=$1; secs=$2; host=$3
A="/Applications/The Legend of Zelda - Ocarina of Time.app/Contents"
if pgrep -fl "/Applications/.*/MacOS/dmhost|run.sh h_|/t_[a-z_0-9]+" | grep -v pgrep; then echo "another game or test is running"; exit 1; fi
if [ -z "${SAVE:-}" ] || [ ! -d "$SAVE" ]; then echo "SAVE: the frozen save folder"; exit 1; fi
if [ -e "$R" ]; then echo "exists: $R"; exit 1; fi
case "$R" in /*) ;; *) R="$PWD/$R";; esac
free=$(df -g "$(dirname "$R")" | awk 'NR == 2 {print $4}')
if [ "$free" -lt 5 ]; then echo "only $free GiB free: a host on a full disk hangs"; exit 1; fi
mkdir -p "$R/shots" "$R/temp"
cp -R "$SAVE" "$R/save"
: > "$R/ctl.txt"
export DM_ROOT="$R" DM_ROMFS="$A/Resources/romfs.img" DM_SAVE="$R/save" DM_TEMP="$R/temp" \
  DM_MSL_DIR="${MSL:-$A/Resources/msl}" DM_FONT_DIR="$A/Resources/dm/font" DM_NVN_SHMAP="${SHMAP:-$A/Resources/dm/shader_map.tsv}" \
  DM_PSO_BUNDLE="${PSO:-$A/Resources/pso}" DM_LANG=fr DM_CTL="$R/ctl.txt" DM_MEM_CAP_GB=20 DM_WATCH_STALL=120 DM_OPMODE=1 DM_FPS_TARGET=60 \
  DM_DETCLOCK=16666667 DM_DETCLOCK_PACE=1 DM_FPS_HOLD=off \
  DM_KEYS="${KEYS:-f1740:A~f6,f2040:A~f6,f2220:A~f6,f2640:A~f6}" DM_NVN_TSV="$R/frames.tsv" DM_NVN_TSV_CALLS=0
[ -n "${ARCH:-}" ] && export DM_PSO_ARCHIVE="$ARCH"
if [ -n "${SDCARD:-}" ]; then cp -R "$SDCARD" "$R/sdcard"; export DM_PRACTICE=1 DM_SDCARD="$R/sdcard"; fi
for kv in ${EXTRA:-}; do export "$kv"; done
cp "$host" "$R/dmhost"
( prev=0; for t in ${SHOTS:-}; do sleep $((t - prev)); prev=$t; echo "shot $R/shots/t$t.png" >> "$R/ctl.txt"; done ) &
perl -e 'alarm shift; exec @ARGV' "$secs" "$R/dmhost" "$A/Resources/dm" > "$R/log.txt" 2>&1
echo "exit $? (142 is the alarm), red lines $(grep -ac '\[RED\]' "$R/log.txt")"
grep -a "GPU by process" "$R/log.txt" | tail -1 | cut -c1-200
