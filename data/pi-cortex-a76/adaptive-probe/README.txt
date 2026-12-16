80_IWAPT_adaptive_spin (staged 4 Dec 2026; N2 in sweep-2026-12-03/wave2/VOICE_iwapt_items.md, approved by Manu 4 Dec).
iWAPT 2027 barrier paper ("No Constant Fits"): a launch-time contention probe sets GOMP_SPINCOUNT; compared with four
constants (0, 10000, 300000, 1000000) on an idle Pi 5, with two CPU hogs, and with one hog at 50% duty / 10 s period.
Spec: profile/deep/P04_materials/EXPERIMENT_SPEC_adaptive_spin.md. Published build ~/llm/llama.cpp/build (d73c1d6,
OpenMP); published model file (bartowski Qwen2.5-0.5B-Instruct Q4_K_M), which is no longer on the Pi:
  touch FETCH_OK          -> the job downloads it (397.8 MB, huggingface.co, pinned revision, sha256 checked) and
                             deletes it after DONE
  touch USE_OFFICIAL_QWEN -> runs on ~/models/qwen2.5-0.5b-instruct-q4_k_m.gguf instead (DEVIATION, flagged)
  neither                 -> stops at once, no DONE.
300 llama-bench runs (-p 128 -n 128 -t 4 -r 1, tg128 analysed), 4 seeded passes, about 2 to 3 h expected, MAX_MIN 360.
Governor performance during the job, restored on exit. Output: results/raw.jsonl, results/summary.txt (primary and
secondary analyses computed on the Pi), cell_medians.csv, table_adaptive.tex, thermal.csv, driver_log.txt.
Resumable from raw.jsonl. DONE only if at least one pass is complete.
