#!/bin/bash
# 80_IWAPT_adaptive_spin (staged 4 Dec 2026; item N2 of sweep-2026-12-03/wave2/VOICE_iwapt_items.md).
# iWAPT 2027 barrier paper: does a 1 s launch-time contention probe pick a GOMP_SPINCOUNT that lands within 5% of the
# best constant on an idle and on a contended Pi 5, and what does it do under intermittent load?
# Spec (written before any data): profile/deep/P04_materials/EXPERIMENT_SPEC_adaptive_spin.md
#
# Design as built (details and the fixed adaptive rule in driver.py's header):
#   binary  ~/llm/llama.cpp/build/bin/llama-bench, build-info d73c1d6, GGML_OPENMP=ON (libgomp), the published build
#   model   the published file: bartowski Qwen2.5-0.5B-Instruct-Q4_K_M.gguf (397808192 bytes, llama-bench model_size
#           391859712). Its old path ~/llm/models/qwen0.5b-q4km.gguf is empty on 4 Dec, so this job looks for it there,
#           then in ./model/, then downloads it ONLY if the file FETCH_OK exists in this folder (pinned revision,
#           sha256 checked). With USE_OFFICIAL_QWEN instead it runs on ~/models/qwen2.5-0.5b-instruct-q4_k_m.gguf
#           (a different Q4_K_M file; flagged as a deviation in every output). With neither it stops in 1 s, no DONE.
#   policies GOMP_SPINCOUNT 0, 10000, 300000, 1000000, ADAPTIVE (probe: procs_running at 10 Hz for 1 s; mean of
#           procs_running - 1 > 0.5 -> 0, else 100000)
#   conditions A idle; B two `taskset -c 0-3 sh -c 'while :; do :; done'` hogs (published T2 loop and pinning);
#           C one such hog, SIGSTOP/SIGCONT square wave, 50% duty, 10 s period, seeded random phase per run
#   workload llama-bench -p 128 -n 128 -t 4 -r 1 under taskset -c 0-3, tg128 row analysed (deviation from -p 0: see
#           driver.py), 5 runs per cell, 15 cells shuffled per pass (SEED), 4 passes = 300 runs
#   per run  vcgencmd get_throttled, measure_clock arm, temperature, load, MemAvailable before and after; probe samples
#   output   results/raw.jsonl (one line per run), plan.jsonl, driver_log.txt, thermal.csv (2 s, sysfs),
#            summary.txt + cell_medians.csv + table_adaptive.tex (analyze.py, run here on the Pi)
#   DONE     only if at least one pass is complete (all 15 cells with >= 3 ok runs) and identity checks passed.
# Runner: cd jobdir && timeout MAX_MIN m bash run.sh > job.out 2>&1. Writes only inside this folder (plus governor).
# Resumable: rerunning skips run_ids already in raw.jsonl (same seed, same plan).
set -u
JOB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; cd "$JOB" || exit 1
R="$JOB/results"; mkdir -p "$R"
BIN=$HOME/llm/llama.cpp/build/bin/llama-bench
BUILD=$HOME/llm/llama.cpp/build
PUB_MODEL=$HOME/llm/models/qwen0.5b-q4km.gguf
JOB_MODEL=$JOB/model/qwen0.5b-q4km.gguf
OFFICIAL=$HOME/models/qwen2.5-0.5b-instruct-q4_k_m.gguf
URL=https://huggingface.co/bartowski/Qwen2.5-0.5B-Instruct-GGUF/resolve/41ba88dbac95fed2528c92514c131d73eb5a174b/Qwen2.5-0.5B-Instruct-Q4_K_M.gguf
EXP_BYTES=397808192
EXP_SHA=6eb923e7d26e9cea28811e1a8e852009b21242fb157b26149d3b188f3a8c8653
EXP_MODEL_SIZE=391859712
EXP_COMMIT=d73c1d6
SEED=20261204
MM=$(cat "$JOB/MAX_MIN" 2>/dev/null | tr -dc 0-9); [ -n "$MM" ] || MM=360
T_START=$(date +%s)
DEADLINE=$(( T_START + (MM - 12) * 60 ))   # no new cell after this; leaves time for analysis and cleanup
ts(){ date -u +%FT%TZ; }
say(){ echo "[$(ts)] $*" | tee -a "$R/run_log.txt"; }
fail(){ say "FAILED: $*"; echo "$*" > "$R/FAILED_REASON"; exit "${2:-1}"; }
CPUF=/sys/devices/system/cpu
GOV0=$(cat $CPUF/cpu0/cpufreq/scaling_governor)
setgov(){ local c; for c in 0 1 2 3; do echo "$1" | sudo -n tee $CPUF/cpu$c/cpufreq/scaling_governor >/dev/null; done; }
DRV=""
cleanup(){ trap - EXIT TERM INT HUP
  [ -n "$DRV" ] && kill "$DRV" 2>/dev/null && sleep 2
  pkill -9 -f "$JOB/hog" 2>/dev/null          # stray hogs carry the job path as their sh \$0
  setgov "$GOV0"
  echo "[$(ts)] cleanup: governor $(cat $CPUF/cpu0/cpufreq/scaling_governor); hogs left $(pgrep -fc "$JOB/hog")" >> "$R/run_log.txt"; }
trap cleanup EXIT
trap 'exit 143' TERM INT HUP

# ---------------------------------------------------------------- 0. preflight
say "start; host $(hostname); kernel $(uname -r); governor $GOV0; MAX_MIN $MM; deadline $(date -u -d @$DEADLINE +%FT%TZ)"
OTHERS=$(pgrep -af "llama-benc[h]|mlsyslab.agen[t]" | grep -v "^$$ ")
[ -z "$OTHERS" ] || fail "other measurement processes running: $OTHERS" 2
[ -x "$BIN" ] || fail "no llama-bench at $BIN" 2
grep -q '^GGML_OPENMP:BOOL=ON' "$BUILD/CMakeCache.txt" || fail "build is not GGML_OPENMP=ON" 2
ldd "$BUILD/bin/libggml-cpu.so" | grep -q libgomp || fail "libggml-cpu.so does not link libgomp" 2
grep -q "LLAMA_COMMIT = \"$EXP_COMMIT\"" "$BUILD/common/build-info.cpp" 2>/dev/null \
  || say "WARNING build-info.cpp does not name $EXP_COMMIT; the driver checks build_commit in the first JSON"
FREE_MB=$(df -Pm "$JOB" | awk 'NR==2{print $4}')
AVAIL_MB=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
say "disk free ${FREE_MB} MB, MemAvailable ${AVAIL_MB} MB, temp $(vcgencmd measure_temp), throttled $(vcgencmd get_throttled)"
[ "$FREE_MB" -ge 1200 ] || fail "need 1200 MB free disk, have $FREE_MB" 2
[ "$AVAIL_MB" -ge 900 ] || fail "need 900 MB MemAvailable, have $AVAIL_MB" 2

# ---------------------------------------------------------------- 1. model
DOWNLOADED=0; MODEL=""; MODE=""
verify(){ local b s; b=$(stat -c %s "$1"); s=$(sha256sum "$1" | cut -d' ' -f1)
  echo "file $1 bytes $b (expected $EXP_BYTES) sha256 $s (expected $EXP_SHA)" >> "$R/model_info.txt"
  [ "$b" -eq "$EXP_BYTES" ] && [ "$s" = "$EXP_SHA" ]; }
if [ -s "$PUB_MODEL" ] && verify "$PUB_MODEL"; then MODEL=$PUB_MODEL; MODE=published_original_path
elif [ -s "$JOB_MODEL" ] && verify "$JOB_MODEL"; then MODEL=$JOB_MODEL; MODE=published_refetched
elif [ -f "$JOB/FETCH_OK" ]; then
  mkdir -p "$JOB/model"; say "downloading the published model file (397.8 MB) from huggingface.co (FETCH_OK present)"
  curl -fsSL --retry 3 --retry-delay 10 -o "$JOB_MODEL.part" "$URL" || fail "download failed" 3
  mv "$JOB_MODEL.part" "$JOB_MODEL"; verify "$JOB_MODEL" || fail "downloaded file fails size/sha256 check" 3
  MODEL=$JOB_MODEL; MODE=published_refetched; DOWNLOADED=1
elif [ -f "$JOB/USE_OFFICIAL_QWEN" ] && [ -s "$OFFICIAL" ]; then
  MODEL=$OFFICIAL; MODE=DEVIATION_official_qwen_q4km_not_the_published_file; EXP_MODEL_SIZE=485452288
  echo "file $OFFICIAL bytes $(stat -c %s "$OFFICIAL") sha256 $(sha256sum "$OFFICIAL" | cut -d' ' -f1) (DEVIATION: not the published file)" >> "$R/model_info.txt"
else
  fail "published model missing ($PUB_MODEL). Create FETCH_OK (downloads 397.8 MB from huggingface.co) or USE_OFFICIAL_QWEN in $JOB" 3
fi
say "model $MODEL ($MODE)"

# ---------------------------------------------------------------- 2. measure
setgov performance
say "governor $(cat $CPUF/cpu0/cpufreq/scaling_governor); driver start"
python3 "$JOB/driver.py" --bin "$BIN" --model "$MODEL" --out "$R" --seed "$SEED" --passes 4 --reps 5 \
  --deadline "$DEADLINE" --hog-tag "$JOB/hog" --expect-commit "$EXP_COMMIT" \
  --expect-model-size "$EXP_MODEL_SIZE" --model-mode "$MODE" >> "$R/driver_stdout.txt" 2>&1 &
DRV=$!
wait "$DRV"; DRC=$?; DRV=""
say "driver exit $DRC"
setgov "$GOV0"

# ---------------------------------------------------------------- 3. analyse (on the Pi)
python3 "$JOB/analyze.py" "$R" > /dev/null 2> "$R/analyze_stderr.txt"; ARC=$?
{ echo; echo "model_mode $MODE"; echo "driver_exit $DRC analyze_exit $ARC"; } >> "$R/summary.txt"
say "analysis exit $ARC; summary at $R/summary.txt"
cat "$R/summary.txt"
if [ "$DRC" -eq 0 ] && [ "$ARC" -eq 0 ]; then
  [ "$DOWNLOADED" -eq 1 ] && rm -f "$JOB_MODEL" && rmdir "$JOB/model" 2>/dev/null && say "removed the downloaded model (sha256 in model_info.txt)"
  say "end: DONE"
  touch "$JOB/DONE"
elif [ "$ARC" -eq 0 ]; then
  say "end: driver exit $DRC but at least one pass complete; DONE"
  touch "$JOB/DONE"
else
  say "end: no complete pass; no DONE (rerun resumes from raw.jsonl)"
  exit 1
fi
