#!/usr/bin/env python3
"""80_IWAPT_adaptive_spin measurement driver (called by run.sh; do not run by hand while other jobs measure).

Spec: profile/deep/P04_materials/EXPERIMENT_SPEC_adaptive_spin.md (written before any data).

FIXED BEFORE THE RUN (do not edit after data exists):
  threads T = 4 on cores 0-3 (taskset -c 0-3), NCORES = 4
  ADAPTIVE rule: sample procs_running from /proc/stat at 10 Hz for 1 s before launch (10 samples).
    others = procs_running - 1 (the probe's own task is running while it reads /proc/stat, so it always counts
    itself; checked on this Pi 4 Dec: an idle board reads procs_running 1 from a reader process).
    threshold = (NCORES - T) + 0.5 = 0.5 runnable tasks besides the probe.
    mean(others) > threshold  ->  GOMP_SPINCOUNT=0       ("contended")
    otherwise                 ->  GOMP_SPINCOUNT=100000  ("idle")
  constants: GOMP_SPINCOUNT 0, 10000, 300000, 1000000 (set explicitly)
  conditions: A_idle; B_hog2 = two `taskset -c 0-3 sh -c 'while :; do :; done'` hogs for the whole cell (same loop and
    pinning as the published contention sweep, scripts/run_contention.sh); C_intermittent = one such hog toggled
    with SIGSTOP/SIGCONT, 50% duty, 10 s period, phase drawn per run from the seeded RNG, restarted for every run.
  workload: llama-bench -p 128 -n 128 -t 4 -r 1 -o jsonl, one invocation per repetition; the tg128 row is the measure.
    (-p 128 not -p 0: the project lab notebook records a bogus low tg from -p 0 on this build line, and the published
    campaign always used -p 128 and read the separate tg row. The pp128 row is recorded but not analysed.)
  5 repetitions per cell, the 15 cells (3 conditions x 5 policies) shuffled per pass from SEED, 4 passes.
  The probe runs before EVERY run (all five policies), so launch timing and hog phase at launch are identical across
  arms; only ADAPTIVE uses its decision. Constant arms record what the probe would have chosen.
"""
import argparse
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time

NCORES = 4
THREADS = 4
THRESH = (NCORES - THREADS) + 0.5
SC_CONTENDED = 0
SC_IDLE = 100000
PROBE_N = 10
PROBE_DT = 0.1
POLICIES = ["sc0", "sc10000", "sc300000", "sc1000000", "adaptive"]
CONST_SC = {"sc0": 0, "sc10000": 10000, "sc300000": 300000, "sc1000000": 1000000}
CONDITIONS = ["A_idle", "B_hog2", "C_intermittent"]
C_PERIOD = 10.0
C_DUTY = 0.5
N_PROMPT = 128
N_GEN = 128
RUN_TIMEOUT = 900
SETTLE_S = 2.0
HOG_SETTLE_S = 1.0
COOL_BELOW_C = 58.0
COOL_MAX_S = 90
# conservative per-run duration guesses (s) used only for the deadline check until real durations exist
DEFAULT_RUN_S = {("A_idle", p): 15 for p in POLICIES}
DEFAULT_RUN_S.update({("B_hog2", "sc0"): 20, ("B_hog2", "sc10000"): 20, ("B_hog2", "sc300000"): 50,
                      ("B_hog2", "sc1000000"): 120, ("B_hog2", "adaptive"): 25})
DEFAULT_RUN_S.update({("C_intermittent", "sc0"): 20, ("C_intermittent", "sc10000"): 20,
                      ("C_intermittent", "sc300000"): 45, ("C_intermittent", "sc1000000"): 100,
                      ("C_intermittent", "adaptive"): 30})

PROBE_ACTIVE = threading.Event()


def now():
    return time.time()


def utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log(msg, fh):
    line = "[%s] %s" % (utc(), msg)
    print(line, flush=True)
    fh.write(line + "\n")
    fh.flush()


def temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except Exception:
        return None


def vc(args):
    try:
        out = subprocess.run(["vcgencmd"] + args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=10, text=True).stdout.strip()
        return out.split("=", 1)[1] if "=" in out else out
    except Exception:
        return None


def snapshot():
    clk = vc(["measure_clock", "arm"])
    try:
        clk_mhz = round(int(clk) / 1e6)
    except Exception:
        clk_mhz = None
    with open("/proc/loadavg") as f:
        load1 = float(f.read().split()[0])
    with open("/proc/meminfo") as f:
        memav = next(int(l.split()[1]) // 1024 for l in f if l.startswith("MemAvailable"))
    return {"temp_C": temp_c(), "throttled": vc(["get_throttled"]), "arm_MHz": clk_mhz, "load1": load1,
            "memavail_MB": memav}


def procs_running():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("procs_running"):
                return int(line.split()[1])
    return -1


def probe():
    """1 s, 10 Hz procs_running probe. Returns the raw samples and the decision of the fixed rule."""
    PROBE_ACTIVE.set()
    try:
        t0 = time.monotonic()
        raw = []
        for i in range(PROBE_N):
            d = t0 + i * PROBE_DT - time.monotonic()
            if d > 0:
                time.sleep(d)
            raw.append(procs_running())
        d = t0 + PROBE_N * PROBE_DT - time.monotonic()
        if d > 0:
            time.sleep(d)
    finally:
        PROBE_ACTIVE.clear()
    others = [x - 1 for x in raw]
    mean = sum(others) / len(others)
    contended = mean > THRESH
    return {"raw": raw, "others_mean": mean, "contended": contended,
            "sc": SC_CONTENDED if contended else SC_IDLE, "t_start": t0}


class Sidecar(threading.Thread):
    """Temperature and per-core cur_freq every 2 s from sysfs (no forks, so it cannot show up in the probe).
    Throttle flags and the vcgencmd ARM clock are read before and after every run instead."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = path
        self.stop_ev = threading.Event()

    def run(self):
        with open(self.path, "a") as f:
            if f.tell() == 0:
                f.write("epoch,temp_C,cpu0_MHz,cpu1_MHz,cpu2_MHz,cpu3_MHz\n")
            while not self.stop_ev.wait(2.0):
                if PROBE_ACTIVE.is_set():
                    continue
                fr = []
                for c in range(4):
                    try:
                        with open("/sys/devices/system/cpu/cpu%d/cpufreq/scaling_cur_freq" % c) as g:
                            fr.append(str(int(g.read()) // 1000))
                    except Exception:
                        fr.append("")
                f.write("%.1f,%s,%s\n" % (now(), temp_c(), ",".join(fr)))
                f.flush()


class Hogs:
    def __init__(self, tag):
        self.tag = tag  # extra argv so the runner's `pkill -f <jobdir>` also finds stray hogs
        self.procs = []

    def start(self, n):
        for _ in range(n):
            p = subprocess.Popen(["taskset", "-c", "0-3", "sh", "-c", "while :; do :; done", self.tag],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.procs.append(p)
        return [p.pid for p in self.procs]

    def stop(self):
        for p in self.procs:
            for sig in (signal.SIGCONT, signal.SIGKILL):
                try:
                    os.kill(p.pid, sig)
                except ProcessLookupError:
                    pass
            try:
                p.wait(timeout=10)
            except Exception:
                pass
        self.procs = []


class Toggler(threading.Thread):
    """Square wave on one hog: on while ((t - t0 + phase) mod 10) < 5. Edges by SIGSTOP / SIGCONT."""

    def __init__(self, pid, phase):
        super().__init__(daemon=True)
        self.pid = pid
        self.phase = phase
        self.t0 = time.monotonic()
        self.stop_ev = threading.Event()
        self.edges = 0

    def on_at(self, t):
        return ((t - self.t0 + self.phase) % C_PERIOD) < C_PERIOD * C_DUTY

    def on_fraction(self, a, b, step=0.01):
        if b <= a:
            return None
        n = max(1, int((b - a) / step))
        return sum(1 for i in range(n) if self.on_at(a + (i + 0.5) * (b - a) / n)) / n

    def _send(self, on):
        try:
            os.kill(self.pid, signal.SIGCONT if on else signal.SIGSTOP)
        except ProcessLookupError:
            pass

    def run(self):
        on = self.on_at(time.monotonic())
        self._send(on)
        while True:
            t = time.monotonic()
            u = (t - self.t0 + self.phase) % C_PERIOD
            wait = (C_PERIOD * C_DUTY - u) if u < C_PERIOD * C_DUTY else (C_PERIOD - u)
            if self.stop_ev.wait(max(0.0, wait)):
                break
            on = self.on_at(time.monotonic() + 1e-3)
            self._send(on)
            self.edges += 1


def make_plan(seed, passes, reps):
    rng = random.Random(seed)
    plan = []
    for p in range(1, passes + 1):
        cells = [(c, q) for c in CONDITIONS for q in POLICIES]
        rng.shuffle(cells)
        for k, (c, q) in enumerate(cells, 1):
            for r in range(1, reps + 1):
                phase = rng.uniform(0, C_PERIOD)
                plan.append({"run_id": "p%d_c%02d_%s_%s_r%d" % (p, k, c, q, r), "pass": p, "cell_order": k,
                             "cond": c, "policy": q, "rep": r, "phase_s": round(phase, 3)})
    return plan


def parse_bench(stdout):
    tg = pp = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("n_prompt") == 0 and d.get("n_gen") == N_GEN:
            tg = d
        elif d.get("n_prompt") == N_PROMPT and d.get("n_gen") == 0:
            pp = d
    return tg, pp


def cool_gate():
    t0 = now()
    while True:
        t = temp_c()
        if t is None or t < COOL_BELOW_C or now() - t0 >= COOL_MAX_S:
            return round(now() - t0, 1), t
        time.sleep(5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--passes", type=int, default=4)
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--deadline", type=float, required=True, help="epoch seconds; no new cell starts past it")
    ap.add_argument("--hog-tag", required=True)
    ap.add_argument("--expect-commit", default="d73c1d6")
    ap.add_argument("--expect-model-size", type=int, required=True)
    ap.add_argument("--model-mode", required=True)
    a = ap.parse_args()

    os.makedirs(a.out, exist_ok=True)
    raw_path = os.path.join(a.out, "raw.jsonl")
    logf = open(os.path.join(a.out, "driver_log.txt"), "a")
    status_path = os.path.join(a.out, "driver_status.json")

    def on_term(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGHUP, on_term)

    plan = make_plan(a.seed, a.passes, a.reps)
    with open(os.path.join(a.out, "plan.jsonl"), "w") as f:
        for p in plan:
            f.write(json.dumps(p) + "\n")

    done = set()
    durations = {}
    if os.path.exists(raw_path):
        for line in open(raw_path):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            done.add(d["run_id"])
            if d.get("wall_s"):
                k = (d["cond"], d["policy"])
                durations[k] = max(durations.get(k, 0), d["wall_s"])
        log("resume: %d runs already recorded" % len(done), logf)

    env_base = {k: v for k, v in os.environ.items()
                if not (k.startswith("GOMP_") or k.startswith("OMP_") or k.startswith("KMP_"))}
    env_base["LC_ALL"] = "C"
    cmd = ["taskset", "-c", "0-3", a.bin, "-m", a.model, "-p", str(N_PROMPT), "-n", str(N_GEN),
           "-t", str(THREADS), "-r", "1", "-o", "jsonl"]
    log("cmd: %s ; threshold %.1f ; adaptive sc %d/%d ; seed %d ; model_mode %s"
        % (" ".join(cmd), THRESH, SC_CONTENDED, SC_IDLE, a.seed, a.model_mode), logf)

    sidecar = Sidecar(os.path.join(a.out, "thermal.csv"))
    sidecar.start()
    hogs = Hogs(a.hog_tag)
    toggler = None
    status = {"truncated": False, "aborted": None, "runs_attempted_this_session": 0}
    verified = False

    cells = []
    for p in plan:
        key = (p["pass"], p["cell_order"])
        if not cells or cells[-1][0] != key:
            cells.append((key, []))
        cells[-1][1].append(p)

    try:
        with open(raw_path, "a") as raw:
            for (pss, k), runs in cells:
                todo = [r for r in runs if r["run_id"] not in done]
                if not todo:
                    continue
                cond, pol = todo[0]["cond"], todo[0]["policy"]
                est = len(todo) * (durations.get((cond, pol), DEFAULT_RUN_S[(cond, pol)]) * 1.3 + SETTLE_S) + COOL_MAX_S
                if now() + est > a.deadline:
                    status["truncated"] = True
                    log("deadline: stopping before pass %d cell %d (%s %s), estimate %.0f s" % (pss, k, cond, pol, est), logf)
                    break
                waited, tc = cool_gate()
                log("pass %d cell %02d %s %s: cool wait %.0f s, temp %s" % (pss, k, cond, pol, waited, tc), logf)
                hog_pids = []
                if cond == "B_hog2":
                    hog_pids = hogs.start(2)
                    time.sleep(HOG_SETTLE_S)
                for r in todo:
                    if cond == "C_intermittent":
                        hog_pids = hogs.start(1)
                        toggler = Toggler(hog_pids[0], r["phase_s"])
                        toggler.start()
                    before = snapshot()
                    pr = probe()
                    sc = pr["sc"] if pol == "adaptive" else CONST_SC[pol]
                    env = dict(env_base)
                    env["GOMP_SPINCOUNT"] = str(sc)
                    t_launch_m = time.monotonic()
                    t_launch = now()
                    rc, out, err, st = None, "", "", "ok"
                    try:
                        cp = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            timeout=RUN_TIMEOUT, text=True)
                        rc, out, err = cp.returncode, cp.stdout, cp.stderr
                    except subprocess.TimeoutExpired:
                        st = "timeout"
                    t_end_m = time.monotonic()
                    wall = now() - t_launch
                    c_info = {}
                    if toggler is not None:
                        toggler.stop_ev.set()
                        toggler.join(timeout=5)
                        c_info = {"hog_on_at_probe_frac": toggler.on_fraction(pr["t_start"], pr["t_start"] + 1.0),
                                  "hog_on_at_launch": toggler.on_at(t_launch_m),
                                  "hog_on_frac_run": toggler.on_fraction(t_launch_m, t_end_m),
                                  "edges": toggler.edges}
                        toggler = None
                        hogs.stop()
                    after = snapshot()
                    tg, pp = parse_bench(out)
                    if st == "ok" and (rc != 0 or tg is None):
                        st = "fail"
                    rec = dict(r)
                    rec.update({"utc": utc(), "status": st, "rc": rc, "sc_used": sc,
                                "probe_raw": pr["raw"], "probe_others_mean": pr["others_mean"],
                                "probe_contended": pr["contended"], "probe_sc": pr["sc"],
                                "hog_pids": hog_pids, "wall_s": round(wall, 2),
                                "tg_ts": tg["avg_ts"] if tg else None, "tg_ns": tg["avg_ns"] if tg else None,
                                "pp_ts": pp["avg_ts"] if pp else None,
                                "build_commit": (tg or pp or {}).get("build_commit"),
                                "model_size": (tg or pp or {}).get("model_size"),
                                "model_filename": (tg or pp or {}).get("model_filename"),
                                "n_threads": (tg or {}).get("n_threads"),
                                "before": before, "after": after, "stderr_tail": err[-400:] if err else ""})
                    if c_info:
                        rec["c"] = c_info
                    raw.write(json.dumps(rec) + "\n")
                    raw.flush()
                    status["runs_attempted_this_session"] += 1
                    durations[(cond, pol)] = max(durations.get((cond, pol), 0), wall)
                    log("%s %s sc=%d probe=%.2f tg=%s wall=%.1f thr=%s clk=%s/%s"
                        % (r["run_id"], st, sc, pr["others_mean"], rec["tg_ts"] and round(rec["tg_ts"], 2), wall,
                           after["throttled"], before["arm_MHz"], after["arm_MHz"]), logf)
                    if st == "ok" and not verified:
                        if rec["build_commit"] != a.expect_commit or rec["model_size"] != a.expect_model_size:
                            status["aborted"] = "identity mismatch: build %s (want %s), model_size %s (want %s)" % (
                                rec["build_commit"], a.expect_commit, rec["model_size"], a.expect_model_size)
                            log("ABORT " + status["aborted"], logf)
                            raise SystemExit(5)
                        verified = True
                    time.sleep(SETTLE_S)
                if cond == "B_hog2":
                    hogs.stop()
    finally:
        if toggler is not None:
            toggler.stop_ev.set()
        hogs.stop()
        sidecar.stop_ev.set()
        status["end_utc"] = utc()
        with open(status_path, "w") as f:
            json.dump(status, f, indent=1)
        log("driver end: %s" % json.dumps(status), logf)
    return 0


if __name__ == "__main__":
    sys.exit(main())
