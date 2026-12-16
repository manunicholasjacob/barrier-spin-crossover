#!/usr/bin/env python3
"""80_IWAPT_adaptive_spin analysis, pre-registered in the spec before any data. Pure Python (no numpy).

Usage: python3 analyze.py RESULTS_DIR  -> writes summary.txt, cell_medians.csv, table_adaptive.tex in RESULTS_DIR.
Exit 0 if at least one pass is complete (every one of its 15 cells has >= 3 ok runs), else 4.

Measure: llama-bench tg128 tok/s per run (status ok only).
Primary: per condition, median(adaptive) / max over constants of median(constant), all reps of all passes pooled.
  95% interval: bootstrap over passes (resample the passes present with replacement, pool their reps, recompute the
  ratio with the best constant re-selected inside each resample), 10000 resamples, seed 80. A second interval keeps the
  full-data best constant fixed. With 4 passes there are only 35 distinct resamples, so the interval is coarse.
Success (spec): ratio >= 0.95 in A and in B (point estimate). C is reported as measured.
Secondary: regret of each constant = max over A, B, C of (1 - median_c / median_best_constant). Adaptive's value on
  the same scale is printed for comparison.
"""
import collections
import json
import os
import random
import statistics as st
import sys

POLICIES = ["sc0", "sc10000", "sc300000", "sc1000000", "adaptive"]
CONSTS = POLICIES[:4]
CONDS = ["A_idle", "B_hog2", "C_intermittent"]
NBOOT = int(os.environ.get("ANALYZE_NBOOT", "10000"))  # override only for dry tests
BOOT_SEED = 80
SUCCESS = 0.95


def pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return float("nan")
    i = q * (len(xs) - 1)
    lo, hi = int(i), min(int(i) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


def main():
    R = sys.argv[1]
    recs = [json.loads(l) for l in open(os.path.join(R, "raw.jsonl")) if l.strip()]
    ok = [d for d in recs if d["status"] == "ok" and d.get("tg_ts")]
    data = collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(list)))
    for d in ok:
        data[d["cond"]][d["policy"]][d["pass"]].append(d["tg_ts"])
    status = {}
    try:
        status = json.load(open(os.path.join(R, "driver_status.json")))
    except Exception:
        pass

    out = []
    w = out.append
    w("80_IWAPT_adaptive_spin summary (computed on the Pi by analyze.py)")
    w("records %d, ok %d, failed %d, timeout %d" % (len(recs), len(ok), sum(d["status"] == "fail" for d in recs),
                                                    sum(d["status"] == "timeout" for d in recs)))
    passes = sorted({d["pass"] for d in recs})
    complete = []
    for p in passes:
        if all(len(data[c][q].get(p, [])) >= 3 for c in CONDS for q in POLICIES):
            complete.append(p)
    w("passes seen %s; complete passes (all 15 cells with >= 3 ok runs) %s; truncated by deadline %s; aborted %s"
      % (passes, complete, status.get("truncated"), status.get("aborted")))
    w("build_commit %s; model_size %s; model %s; n_threads %s"
      % (sorted({str(d.get("build_commit")) for d in ok}), sorted({str(d.get("model_size")) for d in ok}),
         sorted({str(d.get("model_filename")) for d in ok}), sorted({str(d.get("n_threads")) for d in ok})))
    thr = collections.Counter()
    clk = []
    temps = []
    for d in recs:
        for s in ("before", "after"):
            thr[d[s].get("throttled")] += 1
            if d[s].get("arm_MHz"):
                clk.append(d[s]["arm_MHz"])
            if d[s].get("temp_C") is not None:
                temps.append(d[s]["temp_C"])
    w("get_throttled values (before+after every run): %s" % dict(thr))
    if clk:
        w("ARM clock MHz before/after runs: min %d max %d (runs with either below 2400: %d)"
          % (min(clk), max(clk), sum(1 for d in recs if any((d[s].get("arm_MHz") or 0) < 2400 for s in ("before", "after")))))
    if temps:
        w("temperature C before/after runs: min %.1f max %.1f" % (min(temps), max(temps)))
    w("")

    def med(c, q, sel=None):
        if sel is None:
            xs = [x for v in data[c][q].values() for x in v]
        else:
            xs = [x for p in sel for x in data[c][q].get(p, [])]
        return st.median(xs) if xs else None

    # ---------------------------------------------------------------- cell table
    w("Cell medians, tg128 tok/s (n ok runs; min to max)")
    w("%-15s %s" % ("condition", "  ".join("%-22s" % q for q in POLICIES)))
    rows = []
    for c in CONDS:
        cells = []
        for q in POLICIES:
            xs = [x for v in data[c][q].values() for x in v]
            if xs:
                cells.append("%6.2f (n%2d; %5.2f-%5.2f)" % (st.median(xs), len(xs), min(xs), max(xs)))
                rows.append((c, q, len(xs), st.median(xs), min(xs), max(xs),
                             [round(st.median(data[c][q][p]), 3) if data[c][q].get(p) else "" for p in passes]))
            else:
                cells.append("%-22s" % "no data")
        w("%-15s %s" % (c, "  ".join(cells)))
    with open(os.path.join(R, "cell_medians.csv"), "w") as f:
        f.write("condition,policy,n_ok,median_tok_s,min,max," + ",".join("pass%d_median" % p for p in passes) + "\n")
        for c, q, n, m, lo, hi, pm in rows:
            f.write("%s,%s,%d,%.4f,%.4f,%.4f,%s\n" % (c, q, n, m, lo, hi, ",".join(str(x) for x in pm)))
    w("")

    # ---------------------------------------------------------------- primary
    w("PRIMARY: adaptive median as a fraction of the best constant's median, per condition")
    w("  bootstrap 95%% interval over passes, %d resamples, seed %d; [re-selected best] and [fixed best]" % (NBOOT, BOOT_SEED))
    rng = random.Random(BOOT_SEED)
    prim = {}
    for c in CONDS:
        P = sorted(p for p in passes if all(data[c][q].get(p) for q in POLICIES))
        if not P:
            w("  %-15s no pass with data for all five policies" % c)
            continue
        m = {q: med(c, q, P) for q in POLICIES}
        best = max(CONSTS, key=lambda q: m[q])
        ratio = m["adaptive"] / m[best]
        boot_r, boot_f = [], []
        for _ in range(NBOOT):
            sel = [rng.choice(P) for _ in P]
            mb = {q: med(c, q, sel) for q in POLICIES}
            boot_r.append(mb["adaptive"] / max(mb[q] for q in CONSTS))
            boot_f.append(mb["adaptive"] / mb[best])
        per_pass = [round(med(c, "adaptive", [p]) / max(med(c, q, [p]) for q in CONSTS), 3) for p in P]
        prim[c] = (ratio, best, m[best], m["adaptive"])
        w("  %-15s ratio %.3f  [%.3f, %.3f] re-selected  [%.3f, %.3f] fixed  best constant %s (%.2f tok/s), "
          "adaptive %.2f tok/s; passes %s; per-pass ratios %s"
          % (c, ratio, pct(boot_r, 0.025), pct(boot_r, 0.975), pct(boot_f, 0.025), pct(boot_f, 0.975),
             best, m[best], m["adaptive"], P, per_pass))
    if "A_idle" in prim and "B_hog2" in prim:
        met = prim["A_idle"][0] >= SUCCESS and prim["B_hog2"][0] >= SUCCESS
        w("  PRE-REGISTERED SUCCESS (>= %.2f of best constant in A and B, point estimate): %s (A %.3f, B %.3f)"
          % (SUCCESS, "MET" if met else "NOT MET", prim["A_idle"][0], prim["B_hog2"][0]))
    else:
        w("  PRE-REGISTERED SUCCESS: cannot be evaluated (A or B missing)")
    if "C_intermittent" in prim:
        w("  C (intermittent) as measured: %.3f of best constant (%s); reported whatever it shows"
          % (prim["C_intermittent"][0], prim["C_intermittent"][1]))
    w("")

    # ---------------------------------------------------------------- secondary
    w("SECONDARY: regret = max over conditions of (1 - median / best constant's median), all passes pooled")
    allm = {c: {q: med(c, q) for q in POLICIES} for c in CONDS}
    have = [c for c in CONDS if all(allm[c][q] for q in POLICIES)]
    for q in POLICIES:
        if not have:
            break
        per = {c: 1 - allm[c][q] / max(allm[c][k] for k in CONSTS) for c in have}
        worst = max(per, key=per.get)
        w("  %-10s regret %.3f (worst in %s); per condition %s%s"
          % (q, per[worst], worst, ", ".join("%s %.3f" % (c, per[c]) for c in have),
             "  [policy, not a constant; shown for comparison]" if q == "adaptive" else ""))
    w("  conditions included: %s" % have)
    w("")

    # ---------------------------------------------------------------- probe diagnostics
    w("PROBE (runs before every run; mean of procs_running - 1 over 10 samples; rule: > 0.5 -> sc 0 else sc 100000)")
    for c in CONDS:
        v = [d for d in recs if d["cond"] == c]
        if not v:
            continue
        pm = [d["probe_others_mean"] for d in v]
        w("  %-15s n %3d  mean %.2f  min %.2f  max %.2f  said contended %d/%d"
          % (c, len(v), st.mean(pm), min(pm), max(pm), sum(d["probe_contended"] for d in v), len(v)))
        ad = [d for d in v if d["policy"] == "adaptive"]
        if ad:
            w("  %-15s adaptive arm chose sc: %s" % ("", dict(collections.Counter(d["sc_used"] for d in ad))))
    a_bad = [d for d in recs if d["cond"] == "A_idle" and d["probe_contended"]]
    if a_bad:
        w("  NOTE probe said contended on an idle board in %d runs (spurious runnable tasks)" % len(a_bad))
    w("")
    w("C (intermittent): tg tok/s by hog state at launch (median, n); hog-on fraction over the run (median)")
    for q in POLICIES:
        v = [d for d in ok if d["cond"] == "C_intermittent" and d["policy"] == q and d.get("c")]
        if not v:
            continue
        on = [d["tg_ts"] for d in v if d["c"]["hog_on_at_launch"]]
        off = [d["tg_ts"] for d in v if not d["c"]["hog_on_at_launch"]]
        fr = [d["c"]["hog_on_frac_run"] for d in v if d["c"]["hog_on_frac_run"] is not None]
        w("  %-10s on-at-launch %s (n %d)  off-at-launch %s (n %d)  hog-on fraction %s"
          % (q, "%.2f" % st.median(on) if on else "-", len(on), "%.2f" % st.median(off) if off else "-", len(off),
             "%.2f" % st.median(fr) if fr else "-"))
    ad = [d for d in ok if d["cond"] == "C_intermittent" and d["policy"] == "adaptive" and d.get("c")]
    if ad:
        agree = sum(1 for d in ad if d["probe_contended"] == (d["c"]["hog_on_frac_run"] >= 0.5))
        w("  adaptive in C: probe decision matched the majority hog state over the run in %d/%d runs" % (agree, len(ad)))
    w("")
    fails = collections.Counter((d["cond"], d["policy"]) for d in recs if d["status"] != "ok")
    w("non-ok runs per cell: %s" % (dict(fails) if fails else "none"))

    # ---------------------------------------------------------------- LaTeX table (generated, for the \ifadaptive section)
    with open(os.path.join(R, "table_adaptive.tex"), "w") as f:
        f.write("% generated by analyze.py from raw.jsonl; do not edit by hand\n")
        f.write("\\begin{tabular}{l" + "r" * len(POLICIES) + "r}\n\\hline\n")
        f.write("Condition & " + " & ".join(q.replace("sc", "sc ") for q in POLICIES) + " & adaptive/best\\\\\n\\hline\n")
        for c in CONDS:
            if c not in prim:
                continue
            f.write(c.replace("_", "\\_") + " & " + " & ".join("%.2f" % allm[c][q] for q in POLICIES)
                    + " & %.3f\\\\\n" % prim[c][0])
        f.write("\\hline\n\\end{tabular}\n")

    text = "\n".join(out) + "\n"
    with open(os.path.join(R, "summary.txt"), "w") as f:
        f.write(text)
    print(text)
    return 0 if complete else 4


if __name__ == "__main__":
    sys.exit(main())
