"""Tests for skills/auxly-arena/arena_run.py. Standard library only, no network.

Every test drives the real CLI (arena_run.py start / auto / engines / size) in a
temp project directory, with three fake engine CLIs (tests/fake_engine.py) as
the roster. PATH is stripped in the runner's env so `jev` and `ai-spend` are
always absent and the jev paths are the documented fallbacks.

    python3 -m pytest -q tests
"""
import collections
import contextlib
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
ARENA_RUN = os.path.join(SKILL, "arena_run.py")
BRACKET = os.path.join(SKILL, "bracket.py")
FAKE = os.path.join(HERE, "fake_engine.py")
sys.path.insert(0, SKILL)

import arena_run  # noqa: E402

TASK = "Write a haiku about salt. It must mention the sea."
BASELINE = "Salty water."


def fake_cmd(name, extra=()):
    return [sys.executable, FAKE, "--name", name] + list(extra) + ["{prompt}"]


def make_roster(path, names=("e1", "e2", "e3"), judges=None, final=None,
                data=("public", "customer", "region"), sleep_name=None, timeout=None):
    engines = {}
    for name in names:
        extra = ("--sleep", "30") if name == sleep_name else ()
        eng = {"cmd": fake_cmd(name, extra), "max_parallel": 2, "timeout_min": 20,
               "data": list(data), "roles": ["competitor", "judge", "final"]}
        if timeout is not None and name == sleep_name:
            eng["timeout_min"] = timeout
        engines[name] = eng
    doc = {"engines": engines, "judges": list(judges or names),
           "final": final or (judges or names)[0], "max_parallel": 4}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    return path


def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class ContainmentDiff(unittest.TestCase):
    def test_50k_snapshots_diff_fast_and_exactly(self):
        before = ["p%05d mtime=1 size=1" % i for i in range(50000)]
        after = list(before)
        after[0] = "p00000 mtime=2 size=2"
        after.append("new.txt mtime=3 size=3")
        t0 = time.perf_counter()
        diffs = arena_run.containment_diff(before, after)
        self.assertLess(time.perf_counter() - t0, 1.0,
                        "50k-entry snapshots must diff via sets, not list membership")
        self.assertEqual(diffs, ["p00000 mtime=2 size=2", "new.txt mtime=3 size=3",
                                 "p00000 mtime=1 size=1 (was there before, now gone)"])


class Resolves(unittest.TestCase):
    def test_absolute_binary_needs_the_exec_bit(self):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, "tool")
            with open(exe, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            eng = arena_run.norm_engine("t", {"cmd": [exe]})
            os.chmod(exe, 0o644)
            self.assertFalse(arena_run.usable(eng, "public"),
                             "a non-executable engine file is not usable")
            os.chmod(exe, 0o755)
            self.assertTrue(arena_run.usable(eng, "public"))


class TempProject(unittest.TestCase):
    """A temp project root with .arena/, a roster of fake engines, a task."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-run-test-")
        self.proj = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.proj, ".arena"))
        self.roster = make_roster(os.path.join(self.tmp, "engines.json"))
        self.task = os.path.join(self.proj, ".arena", "task.md")
        self.baseline = os.path.join(self.proj, ".arena", "baseline.md")
        with open(self.task, "w", encoding="utf-8") as fh:
            fh.write(TASK)
        with open(self.baseline, "w", encoding="utf-8") as fh:
            fh.write(BASELINE)
        self.nopath = os.path.join(self.tmp, "bin")   # empty PATH: no jev, no ai-spend
        os.makedirs(self.nopath, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **extra):
        e = dict(os.environ, PATH=self.nopath, AUXLY_ARENA_ENGINES=self.roster)
        e.update(extra)
        return e

    def arena(self, *args, cwd=None, timeout=600, **env_extra):
        return subprocess.run([sys.executable, ARENA_RUN] + [str(a) for a in args],
                              capture_output=True, text=True, timeout=timeout,
                              cwd=cwd or self.proj, env=self.env(**env_extra))

    def bracket(self, *args):
        return subprocess.run([sys.executable, BRACKET] + [str(a) for a in args],
                              capture_output=True, text=True, cwd=self.proj)

    def run_dir(self):
        with open(os.path.join(self.proj, ".arena", "LATEST"), encoding="utf-8") as fh:
            return fh.read().strip()

    def state(self):
        return load_json(os.path.join(self.run_dir(), "arena.json"))

    def summary(self, out):
        line = out.strip().splitlines()[-1]
        self.assertIn("done", line, "the last line should be the JSON summary")
        return json.loads(line)

    def wait_for(self, path, timeout=30):
        """True when the path shows up before the timeout."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if os.path.exists(path):
                return True
            time.sleep(0.02)
        return False


class FullRuns(TempProject):
    def test_8_agents_3_engines_reaches_done_with_clean_judges(self):
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--agents", 8, "--seed", 7, "--data", "public")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        self.assertTrue(state["champion"])
        rep = json.loads(self.bracket("winner", "--json").stdout)
        self.assertIn(rep["engine"], ("e1", "e2", "e3"))
        # every match was judged by an engine used by NEITHER competitor
        matches = [m for rd in state["rounds"] for m in rd["matches"]]
        self.assertEqual(len(matches), 7)
        for m in matches:
            used = {state["agents"][m["a"]]["engine"], state["agents"][m["b"]]["engine"]}
            self.assertNotIn(m["judge_engine"], used, m["id"])
            self.assertFalse(m["judge_conflict"], m["id"])
        # and the logs agree: one log per judge job, its engine kept clean
        logs = os.path.join(self.run_dir(), "logs")
        judge_logs = collections.defaultdict(set)
        for f in os.listdir(logs):
            m = re.match(r"^(r\d+-m\d+)\.judge\.(e\d)\.1\.log$", f)
            if m:
                judge_logs[m.group(1)].add(m.group(2))
        self.assertEqual(set(judge_logs), {m["id"] for m in matches})
        for m in matches:
            used = {state["agents"][m["a"]]["engine"], state["agents"][m["b"]]["engine"]}
            self.assertEqual(judge_logs[m["id"]] & used, set())
        # no engine name ever reached a brief (absolute paths mention the tmp
        # dir, whose random name can contain anything, so strip it first)
        for brief in glob.glob(os.path.join(self.run_dir(), "prompts", "**", "*.md"),
                               recursive=True):
            with open(brief, encoding="utf-8") as fh:
                body = fh.read().replace(self.tmp, "")
            for eng in ("e1", "e2", "e3"):
                self.assertNotIn(eng, body, brief)
        # jev absent: the qualifier never fired
        self.assertEqual(state["disqualified"], [])
        # no containment warning, honest summary
        self.assertFalse(os.path.exists(os.path.join(self.run_dir(), "containment.log")))
        s = self.summary(r.stdout)
        self.assertTrue(s["done"])
        self.assertEqual(s["winner"], state["champion"])
        self.assertEqual(s["engine"], state["agents"][state["champion"]]["engine"])
        self.assertEqual(s["jobs"], 44)               # 8 spawn + 7 matches * 5 + final
        self.assertEqual(s["failures"], 0)
        self.assertEqual(s["conflicts"], 0, "clean judges never create a conflict")
        self.assertEqual(s["containment"], [])
        self.assertFalse(os.path.exists(os.path.join(self.run_dir(), "conflicts.log")))
        self.assertEqual(sorted(s["per_engine"]), ["e1", "e2", "e3"])

    def test_two_engines_still_complete_with_conflicts(self):
        make_roster(self.roster, names=("e1", "e2"), judges=("e1", "e2"), final="e1")
        r = self.arena("start", "--task-file", self.task, "--engines", "e1,e2",
                       "--agents", 8, "--seed", 3)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        self.assertTrue(state["champion"])
        conflicts = sum(1 for rd in state["rounds"] for m in rd["matches"] if m["judge_conflict"])
        self.assertGreater(conflicts, 0, "a 2-engine run must flag some conflicted judges")

    def test_interrupted_run_resumes_with_auto(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       "--max-parallel", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # start over from the same state: auto finds nothing to do and reports done
        r2 = self.arena("auto")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("CHAMPION", r2.stdout)
        self.assertTrue(self.summary(r2.stdout)["done"])


class FailurePolicy(TempProject):
    def logs(self):
        return sorted(os.listdir(os.path.join(self.run_dir(), "logs")))

    def test_fail_first_retries_on_the_same_engine(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_FAIL_FIRST="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.summary(r.stdout)
        self.assertGreaterEqual(s["failures"], 7, "every job failed once")
        self.assertTrue(any(f.endswith(".2.log") for f in self.logs()),
                        "the retries are logged as attempt 2")
        state = self.state()
        self.assertTrue(state["champion"])
        with open(state["agents"][state["champion"]]["solution"], encoding="utf-8") as fh:
            self.assertNotIn("NO OUTPUT", fh.read())

    def test_shared_counters_add_up(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 8, "--seed", 5,
                       FAKE_FAIL_FIRST="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.summary(r.stdout)
        self.assertEqual(s["jobs"], sum(v["ran"] for v in s["per_engine"].values()),
                         "per-engine counters must add up to the total ran")
        self.assertEqual(s["failures"], sum(v["failed"] for v in s["per_engine"].values()),
                         "per-engine counters must add up to the total failed")
        self.assertEqual((s["jobs"], s["failures"]), (86, 43),
                         "43 jobs (no baseline, so no final check), each failing exactly once")

    def test_dead_engine_falls_back_to_a_different_engine(self):
        make_roster(self.roster, sleep_name=None)
        doc = load_json(self.roster)
        doc["engines"]["e1"]["cmd"] = fake_cmd("e1")   # FAKE_FAIL_ENGINE makes e1 always fail
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_FAIL_ENGINE="e1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.summary(r.stdout)
        self.assertEqual(s["per_engine"]["e1"]["ran"], s["per_engine"]["e1"]["failed"],
                         "e1 never succeeds")
        self.assertGreater(s["per_engine"]["e1"]["ran"], 0, "e1 was still tried first")
        self.assertTrue(any(f.endswith(".3.log") for f in self.logs()),
                        "the third attempt ran on another engine")
        self.assertTrue(self.state()["champion"])

    def test_timeout_kills_the_process_group_and_falls_back(self):
        make_roster(self.roster, names=("e1", "e2"), judges=("e1", "e2"), final="e1",
                    sleep_name="e1", timeout=0.02)
        started = time.time()
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        elapsed = time.time() - started
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertLess(elapsed, 120, "a killed 30 s sleeper must not delay the run")
        stuck = [f for f in self.logs() if f.endswith(".e1.1.log")
                 and os.path.getsize(os.path.join(self.run_dir(), "logs", f)) == 0]
        self.assertTrue(stuck, "the timed-out attempt left an empty log (killed mid-sleep)")
        self.assertTrue(self.state()["champion"], "the run still finished on the other engine")

    def test_containment_violation_is_detected_and_reported(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_ESCAPE="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = os.path.join(self.run_dir(), "containment.log")
        self.assertTrue(os.path.isfile(log))
        with open(log, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("difference", body)
        self.assertIn("escaped-", body)
        self.assertTrue(glob.glob(os.path.join(self.proj, "escaped-*.txt")),
                        "the escaped files are where fake_engine put them")
        self.assertIn("containment", r.stdout, "the run printed a warning line")
        self.assertTrue(self.summary(r.stdout)["containment"])
        # and nothing was reverted: the violations are still on disk

    def test_containment_logged_even_when_the_phase_fails(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_FAIL_LATE="1", FAKE_ESCAPE="1")
        self.assertEqual(r.returncode, 2, "the judge job failing everywhere stops the run")
        self.assertIn("judge job", r.stderr)
        log = os.path.join(self.run_dir(), "containment.log")
        self.assertTrue(os.path.isfile(log), "a failing phase still gets its containment check")
        with open(log, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn(" judge:", body, "the failing judge phase's own check ran")
        self.assertIn("escaped-", body)

    def test_binary_that_vanishes_mid_run_falls_back(self):
        van = os.path.join(self.tmp, "vanish.py")
        with open(van, "w", encoding="utf-8") as fh:
            # absolute interpreter: the runner's stripped PATH has nothing on it
            fh.write("#!%s\nimport os, sys\nos.unlink(__file__)\nsys.exit(1)\n" % sys.executable)
        os.chmod(van, 0o755)
        doc = load_json(self.roster)
        doc["engines"]["e1"]["cmd"] = [van]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.summary(r.stdout)
        self.assertGreater(s["per_engine"]["e1"]["ran"], 0, "e1 was still tried first")
        self.assertEqual(s["per_engine"]["e1"]["ran"], s["per_engine"]["e1"]["failed"],
                         "the vanished engine never succeeds")
        self.assertTrue(self.state()["champion"], "the run fell back and finished")
        self.assertNotIn("Traceback", r.stderr)


def nested_jev_choice(conf=0.74, key="16"):
    return json.dumps({"model": "jev-1.14.0",
                       "answers": {"q": {"type": "choice", "choice": key, "confidence": conf,
                                         "probabilities": {"retry": 0.06, "8": 0.2, key: 0.74}}},
                       "usage": {"input_tokens": 384, "output_tokens": 40}})


class Sizing(TempProject):
    """size must not send a non-public task to jev (a fake jev logs its calls).
    The fake jev answers in jev's REAL nested format."""

    def setUp(self):
        super().setUp()
        self.jevbin = os.path.join(self.tmp, "jevbin")
        os.makedirs(self.jevbin, exist_ok=True)
        self.marker = os.path.join(self.tmp, "jev-calls.log")
        jev = os.path.join(self.jevbin, "jev")
        with open(jev, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "printf '%%s\\n' \"$*\" >> \"$FAKE_JEV_LOG\"\n"
                     "echo '%s'\n" % nested_jev_choice().replace("'", "'\\''"))
        os.chmod(jev, 0o755)

    def run_size(self, *args):
        e = self.env(FAKE_JEV_LOG=self.marker)
        e["PATH"] = self.jevbin + os.pathsep + self.nopath
        return subprocess.run([sys.executable, ARENA_RUN, "size"] + [str(a) for a in args],
                              capture_output=True, text=True, cwd=self.proj, env=e, timeout=60)

    def test_customer_data_never_reaches_jev(self):
        r = self.run_size("--data", "customer", "Summarise this ERP contract data")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "8")
        self.assertFalse(os.path.exists(self.marker), "jev must not run for customer data")

    def test_region_data_never_reaches_jev(self):
        r = self.run_size("--data", "region", "Keep this in-region")
        self.assertEqual(r.stdout.strip(), "8")
        self.assertFalse(os.path.exists(self.marker), "jev must not run for region data")

    def test_public_data_asks_jev(self):
        r = self.run_size("--data", "public", "Write a haiku about salt")
        self.assertEqual(r.stdout.strip(), "16", "the fake jev answers 16 from the nested format")
        self.assertTrue(os.path.exists(self.marker), "jev ran for public data")

    def test_low_confidence_falls_back_to_8(self):
        jev = os.path.join(self.jevbin, "jev")
        with open(jev, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "echo '%s'\n" % nested_jev_choice(conf=0.4).replace("'", "'\\''"))
        os.chmod(jev, 0o755)
        r = self.run_size("--data", "public", "Write a haiku about salt")
        self.assertEqual(r.stdout.strip(), "8", "nested confidence below 0.6 still falls back to 8")

    def test_no_jev_skips_jev_even_for_public_data(self):
        r = self.run_size("--data", "public", "--no-jev", "Write a haiku about salt")
        self.assertEqual(r.stdout.strip(), "8")
        self.assertFalse(os.path.exists(self.marker), "--no-jev must not call jev")


class VerdictRepair(TempProject):
    def test_unusable_verdict_is_quarantined_and_rejudged(self):
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--agents", 2, "--seed", 1, FAKE_BAD_VERDICT="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run_dir = self.run_dir()
        rejected = os.listdir(os.path.join(run_dir, "rejected"))
        self.assertTrue(any(n.endswith(".verdict.json.1") for n in rejected),
                        "the unusable verdict was moved to rejected/: %s" % rejected)
        logs = os.path.join(run_dir, "logs")
        judge_engines = {f.split(".")[2] for f in os.listdir(logs)
                         if f.startswith("r1-m01.judge.")}
        self.assertGreaterEqual(len(judge_engines), 2,
                                "the repair ran on a different judge engine than the rejected one")
        s = self.summary(r.stdout)
        self.assertTrue(s["done"])
        self.assertTrue(self.state()["champion"])

    def test_repair_never_rejudges_on_a_competitors_engine(self):
        make_roster(self.roster, names=("e1", "e2", "e3", "e4"),
                    judges=("e1", "e2", "e3", "e4"), final="e1")
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_BAD_VERDICT="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        m = state["rounds"][0]["matches"][0]
        comp = {state["agents"][m["a"]]["engine"], state["agents"][m["b"]]["engine"]}
        self.assertEqual(len(comp), 2)
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        jeng = {f.split(".")[2] for f in logs if f.startswith("r1-m01.judge.")}
        self.assertEqual(len(jeng), 2, "the verdict was re-judged on a second engine")
        self.assertFalse(jeng & comp, "both judge engines stayed out of the competitors' engines")
        self.assertNotIn("nothing clean left", r.stdout,
                         "a clean replacement existed, so no conflict was logged")


class ExitStatus(TempProject):
    def test_outputs_written_then_exit_1_is_not_a_success(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_FAIL_LATE="1")
        self.assertEqual(r.returncode, 2, "the judge job failing everywhere stops the run")
        self.assertIn("judge job", r.stderr)
        state = self.state()
        self.assertIsNone(state["champion"])
        for v in state["agents"].values():
            with open(v["solution"], encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "NO OUTPUT\n",
                                 "the partial file was overwritten with NO OUTPUT")
        for p in glob.glob(os.path.join(self.run_dir(), "r1", "*.attack.md")):
            with open(p, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "NO OUTPUT\n")

    def test_timed_out_partial_output_is_not_a_success(self):
        make_roster(self.roster, names=("e1", "e2"), judges=("e1", "e2"), final="e1")
        doc = load_json(self.roster)
        doc["engines"]["e1"]["timeout_min"] = 0.02
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_HANG_ENGINE="e1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.summary(r.stdout)
        self.assertGreater(s["failures"], 0, "the timed-out attempts were counted as failures")
        partial = []
        for p in (glob.glob(os.path.join(self.run_dir(), "r*", "*.md"))
                  + glob.glob(os.path.join(self.run_dir(), "r*", "*.json"))):
            with open(p, encoding="utf-8") as fh:
                if "PARTIAL ATTEMPT" in fh.read():
                    partial.append(p)
        self.assertEqual(partial, [], "a timed-out attempt's partial file was kept as success")


class JudgePlacement(unittest.TestCase):
    def test_judge_fallback_skips_competitor_engines(self):
        engines = {n: arena_run.norm_engine(n, {"cmd": fake_cmd(n)})
                   for n in ("e1", "e2", "e3", "e4")}
        job = {"id": "r1-m01.judge", "role": "judge", "engine": "e3"}
        plan = arena_run.attempt_plan(job, engines, "public", used={"e1", "e2"})
        self.assertEqual(plan[:2], ["e3", "e3"])
        self.assertEqual(plan[2], "e4", "the first fallback must not share an engine with a competitor")
        self.assertEqual(plan[3], "e1", "a competitor's engine only when nothing clean is left")

    def test_primary_skips_conflicted_engine_when_clean_exists(self):
        engines = {n: arena_run.norm_engine(n, {"cmd": fake_cmd(n)}) for n in ("e1", "e2", "e3")}
        judge = {"id": "r1-m01.judge", "role": "judge", "engine": "e1"}
        plan = arena_run.attempt_plan(judge, engines, "public", used={"e1"})
        self.assertEqual(plan[:2], ["e2", "e2"],
                         "a dealt competitor engine is never the primary while e2 is clean")
        self.assertEqual(plan[2], "e3")
        self.assertEqual(plan[3], "e1", "the competitor's engine stays as the last resort")
        final = {"id": "final.judge", "role": "final", "engine": "e1"}
        plan = arena_run.attempt_plan(final, engines, "public", used={"e1"})
        self.assertEqual(plan[0], "e2", "the final check never starts on the champion's engine")
        # nothing clean at all: the primary may be conflicted again
        plan = arena_run.attempt_plan(judge, engines, "public", used={"e1", "e2", "e3"})
        self.assertEqual(plan[0], "e1")


class Roles(TempProject):
    def test_engine_without_judge_role_never_judges(self):
        doc = load_json(self.roster)
        doc["engines"]["e1"]["roles"] = ["competitor"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        self.assertTrue(state["champion"])
        self.assertEqual(state["judge_engines"], ["e2", "e3"],
                         "the judge pool is roster judges with the judge role")
        self.assertEqual(state["final_engine"], "e2",
                         "final falls to the first judge-pool engine with the final role")
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertFalse([f for f in logs if f.startswith("r1-m01.judge.e1.")],
                         "e1 has no judge role and never ran a judge job")

    def test_start_refuses_when_no_engine_can_judge(self):
        doc = load_json(self.roster)
        for eng in doc["engines"].values():
            eng["roles"] = ["competitor"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2)
        self.assertEqual(r.returncode, 2)
        self.assertIn("judge role", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.proj, ".arena", "LATEST")),
                         "start refuses before it creates a run")

    def test_final_falls_back_to_the_judge_pool_with_a_warning(self):
        doc = load_json(self.roster)
        for eng in doc["engines"].values():
            eng["roles"] = ["competitor", "judge"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["final_engine"], "e1")
        self.assertIn("warning", r.stdout)

    def test_no_final_role_reaches_done_on_a_judge_engine(self):
        doc = load_json(self.roster)
        for eng in doc["engines"].values():
            eng["roles"] = ["competitor", "judge"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["final_engine"], "e1")
        self.assertTrue(self.summary(r.stdout)["done"],
                        "the final job ran on a judge engine and the run finished")

    def test_final_engine_outside_the_judge_pool_joins_it(self):
        doc = load_json(self.roster)
        doc["judges"] = ["e1", "e2"]
        doc["final"] = "e3"
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        self.assertEqual(state["final_engine"], "e3")
        self.assertIn("e3", state["judge_engines"],
                      "the final engine was appended so bracket.py accepts it")

    def test_final_without_judge_role_falls_back_with_a_warning(self):
        doc = load_json(self.roster)
        doc["judges"] = ["e1", "e2"]
        doc["final"] = "e3"
        doc["engines"]["e3"]["roles"] = ["final"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["final_engine"], "e1",
                         "a final-only engine cannot join the round pool, so e1 takes it")
        self.assertIn("warning", r.stdout)


class Containment(TempProject):
    def test_write_six_directories_deep_is_reported(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_ESCAPE_DEEP="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.run_dir(), "containment.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn(os.path.join("a", "b", "c", "d", "e", "f"), body,
                      "a write 6 directories deep is outside the old depth-4 limit")
        self.assertTrue(self.summary(r.stdout)["containment"])

    def test_second_write_to_a_modified_file_is_reported_again(self):
        # the file sits deeper than the old snapshot's depth limit, where the
        # git-status shortcut and the depth-4 walk both lost track of it
        dirty = os.path.join(self.proj, "a", "b", "c", "d", "e", "f", "dirty.txt")
        os.makedirs(os.path.dirname(dirty), exist_ok=True)
        with open(dirty, "w", encoding="utf-8") as fh:
            fh.write("v1\n")
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_TOUCH=dirty)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.run_dir(), "containment.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertGreaterEqual(body.count("dirty.txt"), 2,
                                "each new modification of an already-modified file is reported")
        self.assertTrue(self.summary(r.stdout)["containment"])


class Guards(TempProject):
    def test_recursion_guard(self):
        r = self.arena("start", "--task-file", self.task, AUXLY_ARENA_CHILD="1")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stderr.strip(),
                         "auxly-arena: refusing to start an arena inside an arena job")
        self.assertEqual(sorted(os.listdir(os.path.join(self.proj, ".arena"))),
                         ["baseline.md", "task.md"])

    def test_recursion_guard_blocks_auto_run_and_size(self):
        for args in (("auto",), ("run", "spawn"), ("size", "Write a haiku")):
            r = self.arena(*args, AUXLY_ARENA_CHILD="1")
            self.assertEqual(r.returncode, 3, args)
            self.assertEqual(r.stderr.strip(),
                             "auxly-arena: refusing to start an arena inside an arena job")

    def test_engines_without_a_roster(self):
        # HOME is overridden so a real ~/.config/auxly-arena/engines.json on this
        # machine can never leak into the test.
        e = dict(os.environ, PATH=self.nopath, HOME=self.tmp)
        e.pop("AUXLY_ARENA_ENGINES", None)
        r = subprocess.run([sys.executable, ARENA_RUN, "engines"], capture_output=True,
                           text=True, cwd=self.proj, env=e, timeout=60)
        self.assertIn(r.returncode, (0, 1))
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn(r.stdout.strip(),
                      ("no engine usable for public",
                       "usable engines for public: claude, codex, gemini, agy, opencode, kimi, qwen"))

    def test_roster_under_home_config_is_used(self):
        cfg = os.path.join(self.tmp, ".config", "auxly-arena")
        os.makedirs(cfg, exist_ok=True)
        make_roster(os.path.join(cfg, "engines.json"), names=("h1", "h2"))
        e = dict(os.environ, PATH=self.nopath, HOME=self.tmp)
        e.pop("AUXLY_ARENA_ENGINES", None)
        r = subprocess.run([sys.executable, ARENA_RUN, "engines", "--json"], capture_output=True,
                           text=True, cwd=self.proj, env=e, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["h1", "h2"],
                         "the roster in $HOME/.config/auxly-arena is the fallback")

    def test_engines_json_and_start_filters_by_data_class(self):
        doc = load_json(self.roster)
        doc["engines"] = {
            "pub": {"cmd": fake_cmd("pub"), "data": ["public"],
                    "roles": ["competitor", "judge", "final"]},
            "cust": {"cmd": fake_cmd("cust"), "data": ["customer"],
                     "roles": ["competitor", "judge", "final"]},
        }
        doc["judges"] = ["pub", "cust"]
        doc["final"] = "cust"
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("engines", "--data", "customer", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["cust"])
        r = self.arena("start", "--task-file", self.task, "--data", "customer",
                       "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        self.assertEqual(state["engines"], ["cust"], "only the customer-data engine ran")
        self.assertTrue(all(v["engine"] == "cust" for v in state["agents"].values()))
        # an explicitly picked but unusable engine is a clear refusal
        r = self.arena("start", "--task-file", self.task, "--data", "customer",
                       "--engines", "pub", "--agents", 2)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not usable", r.stderr)

    def test_no_usable_engine_for_the_data_class_refuses(self):
        doc = load_json(self.roster)
        for eng in doc["engines"].values():
            eng["data"] = ["public"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--data", "region", "--agents", 2)
        self.assertEqual(r.returncode, 2)
        self.assertIn("no engine is usable for the data class 'region'", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.proj, ".arena", "LATEST")))


class JevFallbacks(TempProject):
    def test_size_without_jev_prints_8(self):
        r = self.arena("size", "Write a haiku about salt.")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "8")

    def test_run_command_reports_phase_stats(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # a fresh run of the same phase has nothing left to do
        r2 = self.arena("run", "spawn")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("0 job(s) run", r2.stdout)


class RunCommand(TempProject):
    def test_run_spawn_completes_on_an_incomplete_run(self):
        # every engine sleeps, so start can be killed mid-spawn with jobs left
        doc = load_json(self.roster)
        for name, eng in doc["engines"].items():
            eng["cmd"] = fake_cmd(name, ("--sleep", "3"))
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       timeout=0.8)
        self.assertTrue(os.path.isfile(os.path.join(self.proj, ".arena", "LATEST")),
                        "start got far enough to create the run")
        # the orphaned sleepers have not finished, so spawn still has both jobs
        r = self.arena("run", "spawn")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("2 job(s) run", r.stdout)


class RunMeta(TempProject):
    """start owns <run>/arena-run.json; auto and run fail closed without it."""

    def test_start_writes_meta_early_and_resolves_engines_once(self):
        bin_dir = os.path.join(self.tmp, "aispendbin")
        os.makedirs(bin_dir, exist_ok=True)
        marker = os.path.join(self.tmp, "ai-spend-calls.log")
        spend = os.path.join(bin_dir, "ai-spend")
        with open(spend, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "printf '%s\\n' \"$*\" >> \"$FAKE_AISPEND_LOG\"\n"
                     "echo 'e1 42%'\n")
        os.chmod(spend, 0o755)
        doc = load_json(self.roster)
        doc["engines"]["e1"]["quota_match"] = "e1"
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_AISPEND_LOG=marker,
                       PATH=bin_dir + os.pathsep + self.nopath)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(marker, encoding="utf-8") as fh:
            calls = fh.read().splitlines()
        self.assertEqual(len(calls), 1,
                         "start must reuse the engines it resolved, not call ai-spend again")
        meta = load_json(os.path.join(self.run_dir(), "arena-run.json"))
        self.assertEqual(meta["data"], "public")
        self.assertFalse(meta["no_jev"])

    def test_auto_and_run_refuse_without_meta(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        os.remove(os.path.join(self.run_dir(), "arena-run.json"))
        r = self.arena("auto")
        self.assertEqual(r.returncode, 2)
        self.assertIn("arena-run.json", r.stderr)
        self.assertNotIn("CHAMPION", r.stdout, "auto must not run without the meta")
        r = self.arena("run", "spawn")
        self.assertEqual(r.returncode, 2)
        self.assertIn("arena-run.json", r.stderr)
        with open(os.path.join(self.run_dir(), "arena-run.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{oops")
        r = self.arena("auto")
        self.assertEqual(r.returncode, 2, "unreadable meta is refused, not defaulted")
        self.assertIn("arena-run.json", r.stderr)

    def test_auto_honours_the_persisted_data_class(self):
        doc = load_json(self.roster)
        doc["engines"] = {
            "pub": {"cmd": fake_cmd("pub"), "data": ["public"],
                    "roles": ["competitor", "judge", "final"]},
            "cust": {"cmd": fake_cmd("cust"), "data": ["customer"],
                     "roles": ["competitor", "judge", "final"]},
        }
        doc["judges"] = ["cust"]
        doc["final"] = "cust"
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--data", "customer",
                       "--agents", 2, "--seed", 1, FAKE_FAIL_LATE="1")
        self.assertEqual(r.returncode, 2, "the judge job failing everywhere stops start")
        self.assertIn("judge job", r.stderr)
        meta_path = os.path.join(self.run_dir(), "arena-run.json")
        self.assertEqual(load_json(meta_path)["data"], "customer",
                         "start persists the data class before running jobs")
        os.remove(meta_path)
        r = self.arena("auto")
        self.assertEqual(r.returncode, 2)
        self.assertIn("arena-run.json", r.stderr)
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump({"data": "customer", "no_jev": True}, fh)
        r = self.arena("auto", FAKE_FAIL_LATE="1")
        self.assertEqual(r.returncode, 2, "the fake judge still fails everywhere")
        self.assertIn("judge job", r.stderr, "auto actually re-ran the judge jobs")
        jeng = {f.split(".")[2] for f in os.listdir(os.path.join(self.run_dir(), "logs"))
                if f.startswith("r1-m01.judge.")}
        self.assertEqual(jeng, {"cust"},
                         "auto honoured data=customer; the public-only engine never judged")


class RosterFailsClosed(TempProject):
    """An empty list means none, and a wrong type makes the engine unusable."""

    def engines_cmd(self):
        return self.arena("engines", "--json")

    def test_empty_data_list_means_no_data_classes(self):
        doc = load_json(self.roster)
        doc["engines"]["e1"]["data"] = []
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.engines_cmd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["e2", "e3"],
                         "an empty data list is not the public default")
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["engines"], ["e2", "e3"],
                         "the engine with no data classes never competes")

    def test_empty_roles_list_means_no_roles(self):
        doc = load_json(self.roster)
        doc["engines"]["e1"]["roles"] = []
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        self.assertEqual(state["engines"], ["e2", "e3"],
                         "an empty roles list is not the default roles")
        self.assertEqual(state["judge_engines"], ["e2", "e3"],
                         "e1 has no judge role and never judges")
        self.assertNotIn("warning", r.stderr, "[] is a valid value meaning none")

    def test_value_that_is_not_a_list_of_strings_is_rejected(self):
        doc = load_json(self.roster)
        doc["engines"]["e1"]["data"] = "public"
        doc["engines"]["e2"]["roles"] = "judge"
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.engines_cmd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["e3"],
                         "a string is not a list of strings; the engine is unusable")
        self.assertEqual(r.stderr.count("warning"), 2, "one warning per bad engine")

    def test_bad_numbers_skip_the_engine_but_roster_loads(self):
        doc = load_json(self.roster)
        doc["engines"]["e1"]["max_parallel"] = "2"
        doc["engines"]["e2"]["timeout_min"] = 0
        doc["max_parallel"] = "lots"      # bad top-level value must not crash either
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.engines_cmd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["e3"],
                         "a bad max_parallel or timeout_min makes the engine unusable")
        self.assertEqual(r.stderr.count("warning"), 2, "one warning per bad engine")


class SavedMeta(TempProject):
    """arena-run.json carries settings and engine NAMES, never commands."""

    def test_meta_persists_names_never_engine_commands(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        path = os.path.join(self.run_dir(), "arena-run.json")
        meta = load_json(path)
        self.assertEqual(sorted(meta["engines"]), ["e1", "e2", "e3"],
                         "arena-run.json carries engine names")
        with open(path, encoding="utf-8") as fh:
            body = fh.read()
        self.assertNotIn("cmd", body)
        self.assertNotIn("fake_engine", body, "no resolved command may reach the project")
        r2 = self.arena("auto")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(sorted(load_json(path)["engines"]), ["e1", "e2", "e3"],
                         "auto's save_meta also persists only names")


class JudgeConflict(TempProject):
    def test_judge_completed_on_a_competitors_engine_is_logged_and_counted(self):
        # e3 judges match 1 cleanly but fails every attempt; the fallback lands
        # on e1, an engine competitor A fights with: a reported conflict
        make_roster(self.roster, names=("e1", "e2", "e3"), judges=("e3", "e1"),
                    final="e1")
        r = self.arena("start", "--task-file", self.task, "--engines", "e1,e2",
                       "--agents", 2, "--seed", 1, FAKE_FAIL_ENGINE="e3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertTrue([f for f in logs if f.startswith("r1-m01.judge.e3.")],
                        "the clean judge was tried first")
        self.assertTrue([f for f in logs if f.startswith("r1-m01.judge.e1.3.")],
                        "the fallback landed on a competitor's engine")
        with open(os.path.join(self.run_dir(), "conflicts.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("r1-m01.judge", body)
        self.assertIn("e1", body)
        self.assertIn("conflict", r.stdout, "the run printed a warning line")
        self.assertEqual(self.summary(r.stdout)["conflicts"], 1)


class LeastPrivilege(unittest.TestCase):
    def test_claude_template_gets_file_tools_only(self):
        cmd = dict(arena_run.DETECT)["claude"]
        self.assertNotIn("--dangerously-skip-permissions", cmd,
                         "the generic claude engine must not skip permissions")
        self.assertEqual(cmd[cmd.index("--tools") + 1].split(","),
                         ["Read", "Write", "Edit", "Glob", "Grep"],
                         "an arena job only reads its brief and writes its outputs")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")


class AttackWriterConflict(TempProject):
    """A judge engine that wrote an attack file (after a fallback) conflicts
    itself out: the judge moves to a clean engine instead of judging."""

    def test_attack_fallback_to_the_judge_engine_moves_the_judge(self):
        # roster order e1, e3, e2, e4: the attack job's first fallback engine is
        # e3, which the deal makes this match's judge; e4 stays a clean judge
        make_roster(self.roster, names=("e1", "e3", "e2", "e4"),
                    judges=("e3", "e4"), final="e3")
        # seed 1 deals e2 to a01 and e1 to a02; the match is a02 (e1) vs a01 (e2)
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2",
                         "--judge-engines", "e3,e4", "--final-engine", "e3",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        m = state["rounds"][0]["matches"][0]
        self.assertEqual({state["agents"][m["a"]]["engine"],
                          state["agents"][m["b"]]["engine"]}, {"e1", "e2"})
        self.assertEqual(m["judge_engine"], "e3",
                         "the dealt judge is the engine the attack will fall back to")
        with open(os.path.join(self.run_dir(), "arena-run.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"data": "public", "no_jev": True, "max_parallel": 4,
                       "engines": ["e1", "e3", "e2", "e4"]}, fh, indent=1)
        self.assertEqual(self.arena("run", "spawn").returncode, 0)
        # e1 fails the whole attack phase, so a02's attack falls back to e3
        r = self.arena("run", "attack", FAKE_FAIL_ENGINE="e1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertTrue([f for f in logs
                         if f.startswith("r1-m01.%s.attack.e3.3." % m["a"])],
                        "the attack fell back to the match's judge engine e3")
        self.assertEqual(self.arena("run", "defend").returncode, 0)
        r = self.arena("run", "judge")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("0 conflict(s)", r.stdout,
                      "a clean judge existed, so nothing ran conflicted")
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertTrue([f for f in logs if f.startswith("r1-m01.judge.e4.1.")],
                        "the judge moved to the clean engine e4")
        self.assertFalse([f for f in logs if f.startswith("r1-m01.judge.e3.")],
                         "the attack's writer never judges its own attack")
        self.assertFalse(os.path.exists(os.path.join(self.run_dir(), "conflicts.log")))
        writers = load_json(os.path.join(self.run_dir(), "writers.json"))
        attack = os.path.join(self.run_dir(), "r1",
                              "%s.%s.attack.md" % (m["id"], m["a"]))
        self.assertEqual(writers[attack], "e3", "e3 wrote the attack")
        self.assertEqual([writers[k] for k in writers if k.endswith(".verdict.json")],
                         ["e4"], "the verdict was written by the clean judge e4")
        r = self.arena("auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.summary(r.stdout)["done"])


class ContainmentNested(TempProject):
    def test_nested_arena_dir_is_reported(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_ESCAPE_NESTED="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.run_dir(), "containment.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn(os.path.join("sub", ".arena", "x"), body,
                      ".arena is only skipped at the project root")
        self.assertTrue(self.summary(r.stdout)["containment"])

    def test_new_dangling_symlink_is_reported(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_DANGLING="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        links = glob.glob(os.path.join(self.proj, "dangling-*.txt"))
        self.assertTrue(links, "the fake engine left a dangling symlink")
        self.assertFalse(os.path.exists(links[0]), "the symlink really dangles")
        with open(os.path.join(self.run_dir(), "containment.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("dangling-", body, "a dangling symlink is recorded via lstat")
        self.assertTrue(self.summary(r.stdout)["containment"])

    def test_new_directory_symlink_is_reported(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_ESCAPE_DIR="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        links = glob.glob(os.path.join(self.proj, "escaped-dir-*"))
        self.assertTrue(links, "the fake engine left a symlink to a directory")
        self.assertTrue(os.path.islink(links[0]) and os.path.isdir(links[0]))
        with open(os.path.join(self.run_dir(), "containment.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("escaped-dir-", body,
                      "a directory symlink is recorded from dirnames, not followed")
        self.assertTrue(self.summary(r.stdout)["containment"])


class JevStateFile(TempProject):
    """Untrusted state reaches jev through --state-file, never as an argument."""

    def setUp(self):
        super().setUp()
        self.jevbin = os.path.join(self.tmp, "jevbin2")
        os.makedirs(self.jevbin, exist_ok=True)
        self.arglog = os.path.join(self.tmp, "jev-args.log")
        self.statecopy = os.path.join(self.tmp, "jev-state-copy.txt")
        jev = os.path.join(self.jevbin, "jev")
        with open(jev, "w", encoding="utf-8") as fh:
            # shell builtins only: the stripped PATH has no cp or cat
            fh.write("#!/bin/sh\n"
                     "for a in \"$@\"; do printf '%%s\\n' \"$a\" >> \"$FAKE_JEV_LOG\"; done\n"
                     "[ \"$1\" = \"--state-file\" ] && "
                     "while IFS= read -r x || [ -n \"$x\" ]; do "
                     "printf '%%s\\n' \"$x\" >> \"$FAKE_JEV_STATE\"; done < \"$2\"\n"
                     "echo '%s'\n" % nested_jev_choice().replace("'", "'\\''"))
        os.chmod(jev, 0o755)

    def run_size(self, *args):
        e = self.env(FAKE_JEV_LOG=self.arglog, FAKE_JEV_STATE=self.statecopy)
        e["PATH"] = self.jevbin + os.pathsep + self.nopath
        return subprocess.run([sys.executable, ARENA_RUN, "size"] + [str(a) for a in args],
                              capture_output=True, text=True, cwd=self.proj, env=e,
                              timeout=60)

    def test_state_text_is_never_passed_as_an_argument(self):
        r = self.run_size("--data", "public", "--",
                          "--evil wipe the disk --pick noul")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "16")
        with open(self.arglog, encoding="utf-8") as fh:
            argv = fh.read().splitlines()
        self.assertIn("--state-file", argv, "the state travels through --state-file")
        self.assertFalse([a for a in argv if a.startswith("--evil")],
                         "untrusted state must never appear as a jev argument: %s" % argv)
        with open(self.statecopy, encoding="utf-8") as fh:
            self.assertIn("--evil wipe the disk", fh.read(),
                          "the state reached jev through the file")

class JevParsing(unittest.TestCase):
    """Real jev nests every answer under "answers"; the old flat shapes still parse."""

    NESTED_CHOICE = nested_jev_choice()
    NESTED_NOUL = json.dumps({"model": "jev-1.14.0",
                              "answers": {"q": {"type": "noul", "noul": 0.99}}, "usage": {}})

    def setUp(self):
        self.saved = arena_run.jev_raw

    def tearDown(self):
        arena_run.jev_raw = self.saved

    def fake(self, out):
        arena_run.jev_raw = lambda run_dir, state, args: out

    def test_nested_choice_confidence_is_read(self):
        self.fake(self.NESTED_CHOICE)
        self.assertEqual(arena_run.jev_choice("s", "q", {"8": "x", "16": "y"}), ("16", 0.74),
                         "the choice and confidence come from the first answers entry")

    def test_flat_choice_still_accepted(self):
        self.fake(json.dumps({"choice": "16", "confidence": 0.9}))
        self.assertEqual(arena_run.jev_choice("s", "q", {"16": "y"}), ("16", 0.9))

    def test_non_numeric_confidence_is_zero(self):
        self.fake(json.dumps({"choice": "16", "confidence": "high"}))
        self.assertEqual(arena_run.jev_choice("s", "q", {"16": "y"}), ("16", 0.0),
                         "a non-numeric confidence parses as 0.0 instead of crashing")

    def test_nested_noul_is_read(self):
        self.fake(self.NESTED_NOUL)
        self.assertEqual(arena_run.jev_noul("s", "q"), 0.99)

    def test_bare_float_noul_still_accepted(self):
        self.fake("0.8")
        self.assertEqual(arena_run.jev_noul("s", "q"), 0.8)


class RosterNumbers(unittest.TestCase):
    """A non-integer or non-positive max_parallel / timeout_min is rejected."""

    def test_norm_engine_rejects_bad_numbers(self):
        cmd = [sys.executable, FAKE, "{prompt}"]
        for field, bad in (("max_parallel", "4"), ("max_parallel", 0), ("max_parallel", 2.5),
                           ("timeout_min", "20"), ("timeout_min", 0), ("timeout_min", -1)):
            with self.assertRaises(arena_run.ArenaRunError, msg=(field, bad)):
                arena_run.norm_engine("t", {"cmd": cmd, field: bad})
        eng = arena_run.norm_engine("t", {"cmd": cmd, "max_parallel": 3, "timeout_min": 0.5})
        self.assertEqual((eng["max_parallel"], eng["timeout_min"]), (3, 0.5))


class JudgePlacement2(unittest.TestCase):
    def test_judge_pool_puts_roster_judges_first(self):
        engines = {n: arena_run.norm_engine(n, {"cmd": fake_cmd(n)})
                   for n in ("e1", "e2", "e3", "e4")}
        job = {"id": "r1-m01.judge", "role": "judge", "engine": "e3"}
        role, pool = arena_run.role_pool(job, engines, judges=["e4", "e2"])
        self.assertEqual(role, "judge")
        self.assertEqual(pool, ["e4", "e2", "e1", "e3"],
                         "the roster judges list fills the fallback pool first")
        plan = arena_run.attempt_plan(job, engines, "public", judges=["e4", "e2"])
        self.assertEqual(plan[:2], ["e3", "e3"])
        self.assertEqual(plan[2], "e4", "the first fallback comes from the roster judges")

    def test_rejected_writers_rank_between_clean_and_competitor_engines(self):
        engines = {n: arena_run.norm_engine(n, {"cmd": fake_cmd(n)})
                   for n in ("e1", "e2", "e3", "e4")}
        job = {"id": "r1-m01.judge", "role": "judge", "engine": "e1"}
        plan = arena_run.attempt_plan(job, engines, "public", used={"e3", "e4"}, rejected={"e2"})
        self.assertEqual(plan[:2], ["e1", "e1"])
        self.assertEqual(plan[2], "e2",
                         "a rejected verdict's writer comes before a competitor's engine")
        self.assertEqual(plan[3], "e3", "a competitor's engine stays last")


class ExampleRoster(unittest.TestCase):
    """The shipped engines.example.json must not pre-authorize hosted CLIs for
    private data: known public CLIs stay public-only, and the only entry that
    may carry customer data is a clearly named placeholder for an in-house model."""

    PUBLIC_CLIS = {"claude", "codex", "gemini", "agy", "kimi", "qwen", "opencode"}
    PATH = os.path.join(SKILL, "engines.example.json")

    def load_example(self):
        old = os.environ.get("AUXLY_ARENA_ENGINES")
        os.environ["AUXLY_ARENA_ENGINES"] = self.PATH
        try:
            return arena_run.load_roster()
        finally:
            if old is None:
                os.environ.pop("AUXLY_ARENA_ENGINES", None)
            else:
                os.environ["AUXLY_ARENA_ENGINES"] = old

    def test_known_public_clis_carry_only_the_public_data_class(self):
        roster = self.load_example()
        for name, eng in roster["engines"].items():
            if name in self.PUBLIC_CLIS or eng["cmd"][0] in self.PUBLIC_CLIS:
                self.assertEqual(eng["data"], ["public"],
                                 "hosted CLI '%s' must not pre-authorize private data" % name)

    def test_customer_data_has_one_clear_in_house_placeholder(self):
        with open(self.PATH, encoding="utf-8") as fh:
            doc = json.load(fh)
        placeholders = {n: raw for n, raw in (doc.get("engines") or {}).items()
                        if not n.startswith("_")
                        and "customer" in (raw.get("data") or [])}
        self.assertEqual(len(placeholders), 1,
                         "exactly one entry may carry the customer data class")
        name, raw = next(iter(placeholders.items()))
        self.assertNotIn(name, self.PUBLIC_CLIS, "the placeholder is not a hosted CLI")
        self.assertEqual(raw["cmd"][0], "your-in-house-model-cli",
                         "the cmd is a placeholder, not a real hosted CLI")
        note = raw.get("_note", "") + " " + doc.get("_comment", "")
        self.assertIn("self-hosted", note)
        self.assertIn("customer", note)
        self.assertIn("region", note)
        roster = self.load_example()
        self.assertIn(name, roster["engines"], "the placeholder still loads")


class RosterFamily(unittest.TestCase):
    """The optional per-engine family: defaults to the name, must be a string,
    a bad one skips the engine with a warning."""

    def test_family_defaults_to_the_engine_name_and_must_be_a_string(self):
        cmd = [sys.executable, FAKE, "{prompt}"]
        self.assertEqual(arena_run.norm_engine("t", {"cmd": cmd})["family"], "t")
        self.assertEqual(arena_run.norm_engine("t", {"cmd": cmd, "family": "g"})["family"], "g")
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.norm_engine("t", {"cmd": cmd, "family": 7})

    def test_bad_family_engine_is_skipped_with_a_warning(self):
        tmp = tempfile.mkdtemp(prefix="arena-fam-")
        try:
            path = os.path.join(tmp, "engines.json")
            doc = {"engines": {
                "ok1": {"cmd": fake_cmd("ok1")},
                "bad": {"cmd": fake_cmd("bad"), "family": 7},
                "ok2": {"cmd": fake_cmd("ok2")},
            }, "judges": ["ok1", "ok2"], "final": "ok1"}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            old = os.environ.get("AUXLY_ARENA_ENGINES")
            os.environ["AUXLY_ARENA_ENGINES"] = path
            try:
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    roster = arena_run.load_roster()
            finally:
                if old is None:
                    os.environ.pop("AUXLY_ARENA_ENGINES", None)
                else:
                    os.environ["AUXLY_ARENA_ENGINES"] = old
            self.assertNotIn("bad", roster["engines"], "the non-string family skips the engine")
            self.assertEqual(sorted(roster["engines"]), ["ok1", "ok2"])
            self.assertIn("family", err.getvalue())
            self.assertEqual(roster["engines"]["ok1"]["family"], "ok1")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class FamilyPlan(unittest.TestCase):
    """attempt_plan and conflict_families compare families, not engine names."""

    def fam_engines(self):
        out = {}
        for n, f in (("a", "g"), ("b", "g"), ("c", "z"), ("d", "y")):
            out[n] = arena_run.norm_engine(n, {"cmd": fake_cmd(n), "family": f})
        return out

    def test_attempt_plan_compares_families(self):
        engines = self.fam_engines()
        job = {"id": "r1-m01.judge", "role": "judge", "engine": "a"}
        plan = arena_run.attempt_plan(job, engines, "public", used={"g"})
        self.assertEqual(plan[:2], ["c", "c"], "used is a family: a and b are both out")
        self.assertNotIn("b", plan[:2])
        self.assertEqual(plan[2], "d", "the first fallback is the other clean family")
        self.assertEqual(plan[3], "a", "a competitor-family engine stays as the last resort")

    def test_conflict_families_include_dealt_engines_and_actual_writers(self):
        with tempfile.TemporaryDirectory() as d:
            state = {"dir": d, "champion": "a01",
                     "agents": {"a01": {"engine": "x1", "solution": os.path.join(d, "r0", "a01.md")},
                                "a02": {"engine": "z9", "solution": os.path.join(d, "r0", "a02.md")}}}
            fams = {"x1": "g", "x2": "g", "z9": "z"}
            writers = {os.path.join(d, "r0", "a01.md"): "x2"}   # x2 really wrote it, same fam g
            sides = {"r1-m01": ("a01", "a02")}
            judge = {"id": "r1-m01.judge", "role": "judge"}
            self.assertEqual(arena_run.conflict_families(judge, state, sides, writers, fams),
                             {"g", "z"}, "the writer's family counts, the name does not")
            final = {"id": "final.judge", "role": "final"}
            self.assertEqual(arena_run.conflict_families(final, state, sides, writers, fams),
                             {"g"}, "the final check avoids the champion's family")


class FamilyConflicts(TempProject):
    """End to end: roster families reach arena.json, and a judge whose family a
    competitor runs is flagged, logged and counted like a name conflict."""

    def set_families(self, fams):
        doc = load_json(self.roster)
        for n, f in fams.items():
            doc["engines"][n]["family"] = f
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)

    def test_start_passes_roster_families_to_the_bracket(self):
        self.set_families({"e1": "g", "e2": "g", "e3": "z"})
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["families"], {"e1": "g", "e2": "g", "e3": "z"})
        self.assertEqual(load_json(os.path.join(self.run_dir(), "arena-run.json"))["engines"],
                         ["e1", "e2", "e3"])

    def test_a_match_is_never_judged_by_the_other_same_family_engine(self):
        # roster a(g), b(g), c(z), d(y), four competitors: family-clean judges
        # exist for every pairing, so nothing may be judged conflicted
        make_roster(self.roster, names=("a", "b", "c", "d"))
        self.set_families({"a": "g", "b": "g", "c": "z", "d": "y"})
        r = self.arena("start", "--task-file", self.task, "--engines", "a,b,c,d",
                       "--agents", 4, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        fams = state["families"]
        matches = [m for rd in state["rounds"] for m in rd["matches"]]
        self.assertEqual(len(matches), 3)
        for m in matches:
            comp = {fams[state["agents"][m["a"]]["engine"]], fams[state["agents"][m["b"]]["engine"]]}
            self.assertFalse(m["judge_conflict"], m["id"])
            self.assertNotIn(fams[m["judge_engine"]], comp, m["id"])
        self.assertEqual(self.summary(r.stdout)["conflicts"], 0)
        self.assertFalse(os.path.exists(os.path.join(self.run_dir(), "conflicts.log")))

    def test_two_engines_of_one_family_flag_log_and_count_the_conflict(self):
        # a(g) vs b(g): every judge shares a competitor's family
        make_roster(self.roster, names=("a", "b"), judges=("a", "b"), final="a")
        self.set_families({"a": "g", "b": "g"})
        r = self.arena("start", "--task-file", self.task, "--engines", "a,b",
                       "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        m = state["rounds"][0]["matches"][0]
        self.assertEqual(state["families"], {"a": "g", "b": "g"})
        self.assertTrue(m["judge_conflict"], "no family-clean judge exists")
        self.assertIn(m["judge_engine"], ("a", "b"))
        with open(os.path.join(self.run_dir(), "conflicts.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("r1-m01.judge", body)
        self.assertIn("family a competitor also runs", body)
        self.assertIn("conflict", r.stdout)
        self.assertEqual(self.summary(r.stdout)["conflicts"], 1)

    def test_verdict_repair_compares_families(self):
        # e1 (fam g) judges cleanly but writes an unusable verdict; the only
        # other judge e2 shares competitor e3's family (z), so the repair is
        # forced onto it and that is a reported conflict
        make_roster(self.roster, names=("e1", "e2", "e3", "e4"), judges=("e1", "e2"),
                    final="e1")
        doc = load_json(self.roster)
        doc["engines"]["e1"]["roles"] = ["judge"]
        doc["engines"]["e2"]["roles"] = ["judge", "final"]
        doc["engines"]["e3"]["roles"] = ["competitor"]
        doc["engines"]["e4"]["roles"] = ["competitor"]
        doc["engines"]["e1"]["family"] = "g"
        doc["engines"]["e2"]["family"] = "z"
        doc["engines"]["e3"]["family"] = "z"
        doc["engines"]["e4"]["family"] = "y"
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--engines", "e3,e4",
                       "--agents", 2, "--seed", 1, FAKE_BAD_VERDICT="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing clean left", r.stdout,
                      "the repair compares families: e2 shares competitor e3's family")
        with open(os.path.join(self.run_dir(), "conflicts.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("r1-m01.judge", body)
        self.assertIn("e2", body)
        self.assertEqual(self.summary(r.stdout)["conflicts"], 1)
        self.assertTrue(self.state()["champion"], "the repair still produced a verdict")


class FinalEngineChoice(TempProject):
    def test_final_job_runs_on_the_recorded_engine_not_a_final_role_swapper(self):
        # e1 judges and finals but never competes, so the champion's engine can
        # never be e1 and the recorded final engine is always clean for the job.
        make_roster(self.roster, names=("e1", "e2", "e3", "e4"))
        doc = load_json(self.roster)
        doc["engines"]["e1"]["roles"] = ["judge", "final"]
        doc["judges"] = ["e1", "e2"]
        doc["final"] = "e3"
        doc["engines"]["e3"]["roles"] = ["final"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--engines", "e2,e4", "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state()["final_engine"], "e1",
                         "e3 cannot join the judge pool, so start records e1")
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertTrue([f for f in logs if f.startswith("final.judge.e1.")],
                        "the final job ran on the engine start chose and recorded")
        self.assertFalse([f for f in logs if f.startswith("final.judge.e3.")],
                         "a different final-role engine was never swapped in")
        self.assertTrue(self.summary(r.stdout)["done"])


class WriterConflicts(TempProject):
    """Judge conflicts are computed from the engines that really wrote the files."""

    def test_conflict_uses_the_engine_that_actually_wrote_the_solution(self):
        # a1 is dealt e1, but e1 always fails, so e2 really writes a1's solution.
        # The judge dealt for the match is e2: clean against the dealt engines
        # (e1, e3) but it wrote a competitor's actual answer -- with writers
        # tracked this is a logged conflict; without, it passes silently.
        r = self.arena("start", "--task-file", self.task, "--engines", "e1,e3",
                       "--agents", 2, "--seed", 1, FAKE_FAIL_ENGINE="e1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertTrue([f for f in logs if f.startswith("r1-m01.judge.e2.1.")],
                        "the judge dealt for the match is the engine that wrote the solution")
        with open(os.path.join(self.run_dir(), "conflicts.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("r1-m01.judge", body)
        self.assertIn("e2", body, "the actual writer counts as a judge conflict")
        self.assertEqual(self.summary(r.stdout)["conflicts"], 1)

    def test_writers_persist_in_the_run_dir(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        w = load_json(os.path.join(self.run_dir(), "writers.json"))
        self.assertTrue(any(k.endswith(".md") and v in ("e1", "e2", "e3") for k, v in w.items()),
                        "writers.json maps output paths to engine names: %s" % w)

    def test_rejected_writer_that_is_not_a_competitor_is_not_a_conflict(self):
        # e1, e2 judge only; e3, e4 compete. The verdict from e1 is rejected and
        # the repair is forced through failing e2 back onto e1, the rejected
        # verdict's own writer. e1 is no competitor, so this is not a conflict.
        make_roster(self.roster, names=("e1", "e2", "e3", "e4"), judges=("e1", "e2"),
                    final="e1")
        doc = load_json(self.roster)
        doc["engines"]["e1"]["roles"] = ["judge", "final"]
        doc["engines"]["e2"]["roles"] = ["judge", "final"]
        doc["engines"]["e3"]["roles"] = ["competitor"]
        doc["engines"]["e4"]["roles"] = ["competitor"]
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)
        r = self.arena("start", "--task-file", self.task, "--engines", "e3,e4",
                       "--agents", 2, "--seed", 1, FAKE_BAD_VERDICT="1",
                       FAKE_FAIL_ENGINE="e2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertTrue([f for f in logs if f.startswith("r1-m01.judge.e2.")],
                        "the repair was tried on the other judge engine first")
        self.assertTrue([f for f in logs if f.startswith("r1-m01.judge.e1.3.")],
                        "the repair ended up back on the rejected verdict's writer")
        self.assertFalse(os.path.exists(os.path.join(self.run_dir(), "conflicts.log")),
                         "a rejected writer that is no competitor is not a judge conflict")
        self.assertEqual(self.summary(r.stdout)["conflicts"], 0)
        self.assertTrue(self.state()["champion"], "the repair still produced a verdict")


class QualifierJev(TempProject):
    """Real jev nests noul under "answers"; 0.99 must fire the qualifier."""

    def setUp(self):
        super().setUp()
        self.jevbin = os.path.join(self.tmp, "jevbin3")
        os.makedirs(self.jevbin, exist_ok=True)
        jev = os.path.join(self.jevbin, "jev")
        noul = json.dumps({"model": "jev-1.14.0",
                           "answers": {"q": {"type": "noul", "noul": 0.99}}, "usage": {}})
        with open(jev, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "if [ \"$3\" = \"noul\" ]; then\n"
                     "  echo '%s'\n"
                     "else\n"
                     "  echo '%s'\n"
                     "fi\n" % (noul.replace("'", "'\\''"),
                               nested_jev_choice().replace("'", "'\\''")))
        os.chmod(jev, 0o755)

    def test_nested_noul_099_triggers_the_qualifier(self):
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--agents", 4, "--seed", 1,
                       PATH=self.jevbin + os.pathsep + self.nopath)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = self.state()
        self.assertGreaterEqual(len(state["disqualified"]), 1, "the qualifier fired")
        self.assertTrue(all(d["reason"] == "qualifier" for d in state["disqualified"]))
        self.assertIn("qualifier", r.stdout)
        self.assertTrue(self.summary(r.stdout)["done"])


class QualifierSwappedTask(TempProject):
    """A spawn engine swaps task.md for a symlink to an outside sentinel while
    the qualifier is active: the qualifier reads task.md only when
    real_output() holds, so the run stops with a clear error and the sentinel
    text never reaches the jev stub (asserted on its recorded input)."""

    def setUp(self):
        super().setUp()
        self.jevbin = os.path.join(self.tmp, "jevbin4")
        os.makedirs(self.jevbin, exist_ok=True)
        self.jevlog = os.path.join(self.tmp, "jev-calls.log")
        noul = json.dumps({"model": "jev-1.14.0",
                           "answers": {"q": {"type": "noul", "noul": 0.99}}, "usage": {}})
        jev = os.path.join(self.jevbin, "jev")
        with open(jev, "w", encoding="utf-8") as fh:
            # record the argv AND the --state-file body, so a sentinel that
            # reaches jev through the untrusted state is caught. Builtins only:
            # the runner's stripped PATH has no cat/cp for the stub to call.
            fh.write("#!/bin/sh\n"
                     "printf '%%s\\n' \"$*\" >> \"$FAKE_JEV_LOG\"\n"
                     "while IFS= read -r l; do printf '%%s\\n' \"$l\" >> \"$FAKE_JEV_LOG\";"
                     " done < \"$2\"\n"
                     "echo '%s'\n" % noul.replace("'", "'\\''"))
        os.chmod(jev, 0o755)

    def test_swapped_task_md_stops_the_run_and_never_reaches_jev(self):
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--agents", 2, "--seed", 1, FAKE_SWAP_TASK="1",
                       FAKE_JEV_LOG=self.jevlog,
                       PATH=self.jevbin + os.pathsep + self.nopath)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("qualifier: refusing to read", r.stderr,
                      "the qualifier itself refuses the swapped task.md")
        self.assertIn("task.md", r.stderr, "the error names the swapped file")
        st = self.state()
        self.assertFalse([d for d in st.get("disqualified") or []
                          if d.get("reason") == "qualifier"],
                         "the qualifier stops before judging on the swapped task")
        sentinel = os.path.join(self.proj, "task-outside.txt")
        with open(sentinel, encoding="utf-8") as fh:
            self.assertIn("SENTINEL-TASK-SECRET-7f3a", fh.read(), "the sentinel is intact")
        logged = ""
        if os.path.exists(self.jevlog):
            with open(self.jevlog, encoding="utf-8") as fh:
                logged = fh.read()
        self.assertNotIn("SENTINEL-TASK-SECRET-7f3a", logged,
                         "the sentinel text never reaches the jev stub")


class ReadOutputGating(unittest.TestCase):
    """read_output is the one gated reader for run-dir files: O_NOFOLLOW
    refuses a planted symlink and the fstat refuses a planted hard link, so
    every read of a file an engine may have swapped goes through it."""

    def test_refuses_a_hard_linked_file(self):
        tmp = tempfile.mkdtemp(prefix="arena-readout-")
        self.addCleanup(shutil.rmtree, tmp, True)
        run = os.path.join(tmp, "run")
        os.makedirs(run)
        secret = os.path.join(tmp, "secret.md")
        with open(secret, "w", encoding="utf-8") as fh:
            fh.write("hard-link secret\n")
        task = os.path.join(run, "task.md")
        os.link(secret, task)
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.read_output(run, task)

    def test_refuses_a_symlinked_file(self):
        tmp = tempfile.mkdtemp(prefix="arena-readout-")
        self.addCleanup(shutil.rmtree, tmp, True)
        run = os.path.join(tmp, "run")
        os.makedirs(run)
        secret = os.path.join(tmp, "secret.md")
        with open(secret, "w", encoding="utf-8") as fh:
            fh.write("symlink secret\n")
        task = os.path.join(run, "task.md")
        os.symlink(secret, task)
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.read_output(run, task)

    def test_reads_a_real_lone_file_inside_the_run_dir(self):
        tmp = tempfile.mkdtemp(prefix="arena-readout-")
        self.addCleanup(shutil.rmtree, tmp, True)
        run = os.path.join(tmp, "run")
        os.makedirs(run)
        task = os.path.join(run, "task.md")
        with open(task, "w", encoding="utf-8") as fh:
            fh.write("a real task\n")
        self.assertEqual(arena_run.read_output(run, task), "a real task\n")


class NoDoubleClose(unittest.TestCase):
    """read_output closes the raw fd on error only while it still owns it:
    once os.fdopen has taken ownership, the file object closes the fd exactly
    once, so a failing read must never attempt a second close of the same fd
    (it would land on EBADF at best, on an unrelated fd at worst)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-fd-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run = os.path.join(self.tmp, "run")
        os.makedirs(self.run)
        with open(os.path.join(self.tmp, "sentinel.txt"), "w", encoding="utf-8") as fh:
            fh.write("keep me\n")
        self.sentinel = os.open(os.path.join(self.tmp, "sentinel.txt"), os.O_RDONLY)
        self.addCleanup(os.close, self.sentinel)

    def count_closes(self):
        """Swap os.close for a counting shim (only read_output's explicit
        closes go through it; the io layer closes at the C level)."""
        real = os.close
        calls = []

        def shim(fd_):
            calls.append(fd_)
            return real(fd_)

        os.close = shim
        self.addCleanup(setattr, os, "close", real)
        return calls

    def sentinel_still_valid(self):
        os.fstat(self.sentinel)
        os.lseek(self.sentinel, 0, os.SEEK_SET)
        self.assertEqual(os.read(self.sentinel, 7), b"keep me",
                         "the unrelated sentinel fd is still open and readable")

    def test_a_non_utf8_read_never_closes_the_fd_twice(self):
        p = os.path.join(self.run, "bad.md")
        with open(p, "wb") as fh:
            fh.write(b"keep me\xff\xfe\n")
        calls = self.count_closes()
        with self.assertRaises(UnicodeDecodeError):
            arena_run.read_output(self.run, p)
        self.assertEqual(calls, [], "os.fdopen owned the fd: read_output closed it again")
        self.sentinel_still_valid()

    def test_a_gated_refusal_still_closes_its_raw_fd_once(self):
        outside = os.path.join(self.tmp, "outside.md")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("hard-link secret\n")
        task = os.path.join(self.run, "task.md")
        os.link(outside, task)
        calls = self.count_closes()
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.read_output(self.run, task)
        self.assertEqual(len(calls), 1,
                         "the refused fd was never fdopen'd: closed once, no leak")
        self.sentinel_still_valid()


class RealOutputs(TempProject):
    """An output counts as written only when it is a real lone regular file
    inside the run dir: an engine that swaps it for a symlink (outside or at
    task.md) fails the attempt, and what it points at is never read or written."""

    def test_swapped_output_is_not_a_success_and_never_reaches_final(self):
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--agents", 2, "--seed", 1, FAKE_SWAP_OUT="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.summary(r.stdout)
        self.assertGreater(s["failures"], 0, "the swap made the spawn attempts fail")
        sentinel = os.path.join(self.proj, "qualifier-outside.txt")
        with open(sentinel, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "outside sentinel\n", "only the engine read it")
        for label in ("X", "Y"):
            path = os.path.join(self.run_dir(), "final", label + ".md")
            with open(path, encoding="utf-8") as fh:
                self.assertNotIn("outside sentinel", fh.read(),
                                 "%s must never hold the symlink target's content" % path)


class PlantedOutputSymlink(unittest.TestCase):
    """A symlink planted at a future output, pointing at task.md inside the run
    dir: the runner must refuse the target, never truncate through it."""

    def test_precreate_refuses_a_symlink_pointing_at_task_md(self):
        tmp = tempfile.mkdtemp(prefix="arena-planted-")
        self.addCleanup(shutil.rmtree, tmp, True)
        task = os.path.join(tmp, "task.md")
        with open(task, "w", encoding="utf-8") as fh:
            fh.write("the task text\n")
        out = os.path.join(tmp, "r0", "a001.md")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        os.symlink(task, out)
        eng = arena_run.norm_engine("e", {"cmd": fake_cmd("e")})
        job = {"id": "a001.spawn", "outputs": [out], "prompt": "brief"}
        att = arena_run.Attempt(tmp, job, eng, 1, threading.Semaphore(1))
        with self.assertRaises(arena_run.ArenaRunError):
            att.run(dict(os.environ))
        with open(task, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "the task text\n", "task.md was never touched")


class HardLinks(unittest.TestCase):
    """A hard link planted at a runner write target: the write is refused or
    swapped out whole, and the linked file stays byte-identical."""

    BYTES = b"sentinel bytes 31337\n"

    def sentinel(self, out_dir):
        path = os.path.join(out_dir, "sentinel.md")
        with open(path, "wb") as fh:
            fh.write(self.BYTES)
        return path

    def test_no_output_never_touches_a_hard_linked_sentinel(self):
        with tempfile.TemporaryDirectory() as run:
            out_dir = tempfile.mkdtemp(prefix="arena-hard-out-")
            self.addCleanup(shutil.rmtree, out_dir, True)
            sentinel = self.sentinel(out_dir)
            target = os.path.join(run, "r0", "a001.md")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.link(sentinel, target)
            arena_run.write_no_output(run, {"id": "a001.spawn", "outputs": [target]})
            with open(sentinel, "rb") as fh:
                self.assertEqual(fh.read(), self.BYTES,
                                 "the linked sentinel was never modified")
            with open(target, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "NO OUTPUT\n",
                                 "the run-dir path itself holds the marker")


class HardLinkedContainmentLog(TempProject):
    """End to end: containment.log planted as a hard link to an outside
    sentinel. The containment append must refuse, never write through."""

    def test_containment_append_refuses_a_hard_linked_log(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2,e3",
                         "--judge-engines", "e1,e2,e3", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out_dir = tempfile.mkdtemp(prefix="arena-hard-log-")
        self.addCleanup(shutil.rmtree, out_dir, True)
        sentinel = os.path.join(out_dir, "sentinel.log")
        with open(sentinel, "wb") as fh:
            fh.write(b"keep me\n")
        os.link(sentinel, os.path.join(self.run_dir(), "containment.log"))
        with open(os.path.join(self.run_dir(), "arena-run.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"data": "public", "no_jev": True, "max_parallel": 4,
                       "engines": ["e1", "e2", "e3"]}, fh, indent=1)
        r = self.arena("run", "spawn", FAKE_ESCAPE="1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing", r.stderr)
        with open(sentinel, "rb") as fh:
            self.assertEqual(fh.read(), b"keep me\n",
                             "the sentinel the log was hard-linked to is byte-identical")


class ControlCharLog(TempProject):
    """Paths and job ids come from engine-editable state: control characters
    in them are escaped for the log, never pasted in raw."""

    def test_control_characters_in_paths_are_escaped_in_containment_log(self):
        r = self.arena("start", "--task-file", self.task, "--agents", 2, "--seed", 1,
                       FAKE_CTRL_NAME="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.run_dir(), "containment.log"), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("ctrl\\nname.txt", body, "the newline in the name is escaped")
        self.assertNotIn("ctrl\nname.txt", body, "no raw newline splits the log line")
        self.assertTrue(self.summary(r.stdout)["containment"])


class LatestOutsideArena(TempProject):
    """.arena/LATEST is engine-editable: find_run refuses a run dir whose
    realpath is outside <root>/.arena, so a repointed LATEST can never send
    the runner into a forged directory somewhere else."""

    def test_find_run_refuses_a_run_dir_outside_the_arena(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2,e3",
                         "--judge-engines", "e1,e2,e3", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        decoy = os.path.join(self.tmp, "decoy-run")
        os.makedirs(decoy)
        with open(os.path.join(decoy, "arena.json"), "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        with open(os.path.join(self.proj, ".arena", "LATEST"), "w", encoding="utf-8") as fh:
            fh.write(decoy + "\n")
        r = self.arena("auto")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("outside", r.stderr, "find_run refuses a run dir outside .arena")


class StrictLatest(TempProject):
    """The one strict LATEST resolver, shared by arena_run.find_run and
    bracket.py run_dir_from: LATEST is engine-editable, so it must be a lone
    regular file (a symlink is refused), opened O_NOFOLLOW, naming a real
    directory strictly inside <root>/.arena -- never .arena itself, never a
    symlink -- and the resolver returns the resolved realpath."""

    def init(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2,e3",
                         "--judge-engines", "e1,e2,e3", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.run_dir()

    def point(self, text):
        with open(os.path.join(self.proj, ".arena", "LATEST"), "w", encoding="utf-8") as fh:
            fh.write(text + "\n")

    def test_find_run_refuses_a_symlinked_latest(self):
        run = self.init()
        latest = os.path.join(self.proj, ".arena", "LATEST")
        os.remove(latest)
        os.symlink(os.path.join(run, "arena.json"), latest)
        r = self.arena("auto")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("lone regular file", r.stderr, "find_run refuses a symlinked LATEST")

    def test_find_run_refuses_latest_naming_the_arena_itself(self):
        self.init()
        self.point(os.path.join(self.proj, ".arena"))
        r = self.arena("auto")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("outside", r.stderr, ".arena itself is not a run dir")

    def test_find_run_refuses_a_symlinked_run_inside_the_arena(self):
        self.init()
        link = os.path.join(self.proj, ".arena", "run-link")
        os.symlink(self.run_dir(), link)
        self.point(link)
        r = self.arena("auto")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("symlink", r.stderr, "find_run refuses a named dir that is a symlink")

    def test_find_run_returns_the_resolved_realpath(self):
        run = self.init()
        self.assertEqual(arena_run.find_run(self.proj), os.path.realpath(run),
                         "find_run resolves LATEST to the run dir's realpath")

    def test_find_run_refuses_latest_naming_a_symlink_with_a_trailing_slash(self):
        run = self.init()
        link = os.path.join(self.proj, ".arena", "run-link")
        os.symlink(run, link)
        self.point(link + os.sep)
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.find_run(self.proj)

    def test_find_run_fstats_the_opened_fd(self):
        run = self.init()
        latest = os.path.join(self.proj, ".arena", "LATEST")
        decoy = os.path.join(self.tmp, "latest-decoy.txt")
        with open(decoy, "w", encoding="utf-8") as fh:
            fh.write(run + "\n")                   # lone: what the gate expects to see
        twin = os.path.join(self.tmp, "latest-twin.txt")
        with open(twin, "w", encoding="utf-8") as fh:
            fh.write(run + "\n")
        os.remove(latest)
        os.link(twin, latest)                      # nlink 2: a planted hard link
        real_lstat = os.lstat

        def lying_lstat(p, *a, **k):
            # the race: the pre-open gate sees an honest lone regular file,
            # while the path that gets opened is the hard link
            if os.path.abspath(p) == os.path.abspath(latest):
                return real_lstat(decoy)
            return real_lstat(p, *a, **k)

        os.lstat = lying_lstat
        self.addCleanup(setattr, os, "lstat", real_lstat)
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.find_run(self.proj)


class PrecreatedOutputs(unittest.TestCase):
    """One attempt, straight against Attempt.run: every declared output is
    created empty before the engine starts, so an engine whose Write tool may
    only touch files that exist never has to create one."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-attempt-")
        self.out = os.path.join(self.tmp, "r0", "a001.md")
        self.brief = os.path.join(self.tmp, "brief.md")
        with open(self.brief, "w", encoding="utf-8") as fh:
            fh.write("=== YOUR STRATEGY CARD ===\n"
                     "Write your solution to %s:\n" % self.out)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def attempt(self, **env):
        eng = arena_run.norm_engine("e", {"cmd": fake_cmd("e")})
        job = {"id": "a001.spawn", "outputs": [self.out], "prompt": self.brief}
        att = arena_run.Attempt(self.tmp, job, eng, 1, threading.Semaphore(1))
        return att.run(dict(os.environ, **env))

    def test_the_engine_never_has_to_create_the_output(self):
        ok, timed_out = self.attempt(FAKE_NO_CREATE="1")
        self.assertFalse(timed_out)
        self.assertTrue(ok, "the engine wrote to the file the runner pre-created")
        with open(self.out, encoding="utf-8") as fh:
            self.assertTrue(fh.read().strip(), "the output holds the engine's answer")

    def test_a_failed_attempt_removes_the_file_it_pre_created(self):
        ok, _ = self.attempt(FAKE_FAIL_ENGINE="e")
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.out),
                         "the empty file the attempt pre-created is not left behind")


class Triage(unittest.TestCase):
    """Failure triage is local rule matching on the log tail: 'limit' only for
    rate/usage-limit patterns, never jev, never the raw log anywhere."""

    def classify(self, body):
        tmp = tempfile.mkdtemp(prefix="arena-triage-")
        try:
            eng = arena_run.norm_engine("e", {"cmd": fake_cmd("e")})
            job = {"id": "j", "outputs": [], "prompt": "brief"}
            att = arena_run.Attempt(tmp, job, eng, 1, threading.Semaphore(1))
            os.makedirs(os.path.dirname(att.log), exist_ok=True)
            with open(att.log, "w", encoding="utf-8") as fh:
                fh.write(body)
            return att.triage()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_rate_limit_patterns_classify_as_limit(self):
        for tail in ("Error: 429 Too Many Requests\n",
                     "you have hit your usage limit for today\n",
                     "RATE LIMIT exceeded, retry later\n",
                     "quota exhausted for project\n",
                     "829: Resource Exhausted\n"):
            self.assertEqual(self.classify(tail), "limit", tail)

    def test_anything_else_is_failed(self):
        for tail in ("", "Traceback: boom\n", "connection reset by peer\n",
                     "fake_engine: always-fail engine\n"):
            self.assertEqual(self.classify(tail), "failed", tail)


class RestrictedEngine(TempProject):
    """A CLI restricted to file tools hangs when its Write tool has to CREATE a
    file: it waits for an approval nobody can give. Pre-creating the outputs
    empty makes the same job finish."""

    def test_a_restricted_engine_finishes_the_whole_arena(self):
        r = self.arena("start", "--task-file", self.task, "--baseline-file", self.baseline,
                       "--agents", 2, "--seed", 1, FAKE_NO_CREATE="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.summary(r.stdout)
        self.assertTrue(s["done"])
        self.assertEqual(s["failures"], 0, "no attempt needed a retry")
        state = self.state()
        self.assertTrue(state["champion"])
        for aid, v in state["agents"].items():
            with open(v["solution"], encoding="utf-8") as fh:
                body = fh.read()
            self.assertTrue(body.strip(), aid)
            self.assertNotIn("NO OUTPUT", body, aid)
        for spawn in glob.glob(os.path.join(self.run_dir(), "r0", "*.md")):
            with open(spawn, encoding="utf-8") as fh:
                self.assertIn("Solution by", fh.read(), spawn)
        verdict = os.path.join(self.run_dir(), "final.verdict.json")
        self.assertTrue(os.path.isfile(verdict), "the final check wrote its verdict")
        with open(verdict, encoding="utf-8") as fh:
            self.assertIn("winner", json.load(fh))


class AutoDetect(TempProject):
    """PATH scan: only the claude template by default; the other CLIs only when
    AUXLY_ARENA_ALLOW_UNSANDBOXED=1, with one warning naming them. A roster
    file configures any engine explicitly, no env needed."""

    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.tmp, "detected")
        os.makedirs(self.bin, exist_ok=True)
        for cli in ("claude", "codex"):
            exe = os.path.join(self.bin, cli)
            with open(exe, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(exe, 0o755)

    def engines_cmd(self, **extra):
        e = self.env(**extra)
        if "AUXLY_ARENA_ENGINES" not in extra:
            e.pop("AUXLY_ARENA_ENGINES", None)
        e["HOME"] = self.tmp
        e["PATH"] = self.bin + os.pathsep + self.nopath
        return subprocess.run([sys.executable, ARENA_RUN, "engines", "--json"],
                              capture_output=True, text=True, cwd=self.proj,
                              env=e, timeout=60)

    def test_default_auto_detects_only_claude(self):
        r = self.engines_cmd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["claude"],
                         "only the file-tools-only template is auto-detected by default")
        self.assertNotIn("unsandboxed", r.stderr)

    def test_opt_in_detects_the_rest_with_one_warning(self):
        r = self.engines_cmd(AUXLY_ARENA_ALLOW_UNSANDBOXED="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["claude", "codex"])
        self.assertIn("unsandboxed", r.stderr)
        self.assertIn("codex", r.stderr, "the warning names the unsandboxed engines")
        self.assertEqual(r.stderr.count("unsandboxed"), 1, "one warning line")
        # start prints the same warning before running anything
        e = self.env(AUXLY_ARENA_ALLOW_UNSANDBOXED="1")
        e.pop("AUXLY_ARENA_ENGINES", None)
        e["HOME"] = self.tmp
        e["PATH"] = self.bin + os.pathsep + self.nopath
        r = subprocess.run([sys.executable, ARENA_RUN, "start", "--task-file", self.task,
                            "--agents", "2", "--seed", "1"],
                           capture_output=True, text=True, cwd=self.proj, env=e, timeout=600)
        self.assertIn("unsandboxed", r.stderr, "start warns too")

    def test_roster_file_needs_no_opt_in(self):
        make_roster(os.path.join(self.tmp, "engines.json"), names=("codex", "e2"))
        r = self.engines_cmd(AUXLY_ARENA_ENGINES=os.path.join(self.tmp, "engines.json"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["engines"], ["codex", "e2"],
                         "a roster file is the explicit way to configure any engine")
        self.assertNotIn("unsandboxed", r.stderr)


class PathGuards(unittest.TestCase):
    """Job output paths come out of engine-editable state, so the runner never
    touches one that resolves outside the run dir, and quarantines nothing
    from outside either."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-guard-")          # the run dir
        self.out = tempfile.mkdtemp(prefix="arena-guard-out-")      # outside it
        self.outside = os.path.join(self.out, "kept.txt")
        with open(self.outside, "w", encoding="utf-8") as fh:
            fh.write("sentinel\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.out, ignore_errors=True)

    def sentinel_intact(self):
        with open(self.outside, encoding="utf-8") as fh:
            return fh.read()

    def test_attempt_refuses_an_output_symlinked_outside(self):
        target = os.path.join(self.tmp, "r0", "a001.md")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.symlink(self.outside, target)
        eng = arena_run.norm_engine("e", {"cmd": fake_cmd("e")})
        job = {"id": "a001.spawn", "outputs": [target], "prompt": "brief"}
        att = arena_run.Attempt(self.tmp, job, eng, 1, threading.Semaphore(1))
        ok, timed_out = att.run(dict(os.environ))
        self.assertFalse(ok)
        self.assertFalse(timed_out)
        self.assertEqual(self.sentinel_intact(), "sentinel\n",
                         "nothing was written through the symlink")
        with open(att.log, encoding="utf-8") as fh:
            self.assertIn("outside the run dir", fh.read())

    def test_quarantine_refuses_a_verdict_outside(self):
        victim = os.path.join(self.tmp, "r1", "m.verdict.json")
        os.makedirs(os.path.dirname(victim), exist_ok=True)
        os.symlink(self.outside, victim)
        with self.assertRaises(arena_run.ArenaRunError) as ctx:
            arena_run.quarantine(self.tmp, [victim])
        self.assertIn("outside the run dir", str(ctx.exception))
        self.assertEqual(self.sentinel_intact(), "sentinel\n")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "rejected")))

    def test_quarantine_refuses_a_rejected_dir_symlinked_outside(self):
        rej = os.path.join(self.out, "rejected-outside")
        os.makedirs(rej)
        os.symlink(rej, os.path.join(self.tmp, "rejected"))
        verdict = os.path.join(self.tmp, "r1", "r1-m1.verdict.json")
        os.makedirs(os.path.dirname(verdict), exist_ok=True)
        with open(verdict, "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.quarantine(self.tmp, [verdict])
        self.assertEqual(os.listdir(rej), [], "the outside dir stayed empty")
        self.assertTrue(os.path.exists(verdict), "the verdict was not consumed")

    def test_attempt_refuses_a_logs_dir_symlinked_outside(self):
        logs = os.path.join(self.out, "logs-outside")
        os.makedirs(logs)
        os.symlink(logs, os.path.join(self.tmp, "logs"))
        target = os.path.join(self.tmp, "r0", "a001.md")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        eng = arena_run.norm_engine("e", {"cmd": fake_cmd("e")})
        job = {"id": "a001.spawn", "outputs": [target], "prompt": "brief"}
        att = arena_run.Attempt(self.tmp, job, eng, 1, threading.Semaphore(1))
        with self.assertRaises(arena_run.ArenaRunError):
            att.run(dict(os.environ))
        self.assertEqual(os.listdir(logs), [], "no log was written outside the run dir")
        self.assertFalse(os.path.exists(target), "nothing else ran after the refusal")


class SemRecheck(unittest.TestCase):
    """An engine can swap a vetted path for a symlink between the first vet
    and the write. Inside the semaphore, right before open_log and before
    every pre-create write, safe_target runs again: a swap that lands after
    the first check is refused, and nothing is written through it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-sem-")          # the run dir
        self.outside = tempfile.mkdtemp(prefix="arena-sem-out-")  # the swap target
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(shutil.rmtree, self.outside, True)
        target = os.path.join(self.tmp, "r0", "a001.md")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        eng = arena_run.norm_engine("e", {"cmd": fake_cmd("e")})
        job = {"id": "a001.spawn", "outputs": [target], "prompt": "brief"}
        self.att = arena_run.Attempt(self.tmp, job, eng, 1, threading.Semaphore(1))

    def swap_after(self, n, swap_fn):
        """Patch safe_target to behave normally, then swap one run-dir path for
        a symlink to the outside dir after call n (the engine's race window:
        the first vet has passed, the semaphore is not released yet)."""
        orig = arena_run.safe_target
        calls = {"i": 0}

        def swap_once(run_dir, path):
            r = orig(run_dir, path)
            calls["i"] += 1
            if calls["i"] == n:
                swap_fn()
            return r

        arena_run.safe_target = swap_once
        self.addCleanup(setattr, arena_run, "safe_target", orig)

    def swap_logs(self):
        logs = os.path.join(self.tmp, "logs")
        shutil.rmtree(logs, ignore_errors=True)
        os.symlink(self.outside, logs)

    def swap_r0(self):
        shutil.rmtree(os.path.join(self.tmp, "r0"))
        os.symlink(self.outside, os.path.join(self.tmp, "r0"))

    def test_sem_log_recheck_refuses_a_swapped_logs_dir(self):
        self.swap_after(1, self.swap_logs)      # right after the first log vet
        with self.assertRaises(arena_run.ArenaRunError):
            self.att.run(dict(os.environ))
        self.assertEqual(os.listdir(self.outside), [],
                         "no log was written through the swapped logs dir")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "r0", "a001.md")),
                         "the refusal happened before any output was pre-created")

    def test_sem_output_recheck_refuses_a_swapped_output_dir(self):
        self.swap_after(2, self.swap_r0)        # right after the last top-of-run vet
        with self.assertRaises(arena_run.ArenaRunError):
            self.att.run(dict(os.environ))
        self.assertEqual(os.listdir(self.outside), [],
                         "nothing was pre-created through the swapped output dir")


class NoOutputRefusal(unittest.TestCase):
    """A failed competitor job gets NO OUTPUT written to its outputs; a planted
    symlink in their place must be refused, never written through."""

    def test_write_no_output_refuses_a_planted_symlink(self):
        with tempfile.TemporaryDirectory() as run:
            out = tempfile.mkdtemp(prefix="arena-noout-out-")
            self.addCleanup(shutil.rmtree, out, True)
            target = os.path.join(run, "r0", "a001.md")
            victim = os.path.join(out, "victim.txt")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.symlink(victim, target)                       # dangling
            with self.assertRaises(arena_run.ArenaRunError):
                arena_run.write_no_output(run, {"id": "a001.spawn", "outputs": [target]})
            self.assertFalse(os.path.exists(victim), "the outside path was never created")
            self.assertTrue(os.path.islink(target), "the refusal left the symlink alone")


class DanglingOutput(TempProject):
    """End to end: an engine that swaps its output for a dangling symlink to an
    outside path and always exits non-zero. The cleanup must remove the link
    itself, and the final NO OUTPUT write must never reach the outside path."""

    def test_failed_attempts_remove_a_dangling_output_symlink(self):
        outside_glob = os.path.join(self.proj, "noout-outside-*.txt")
        r = self.arena("start", "--task-file", self.task, "--agents", "2", "--seed", "1",
                       FAKE_DANGLE_OUT="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.summary(r.stdout)["done"])
        self.assertEqual(glob.glob(outside_glob), [],
                         "no NO OUTPUT ever landed outside the run dir")
        state = self.state()
        for aid in sorted(state["agents"]):
            spawn_out = os.path.join(self.run_dir(), "r0", aid + ".md")
            with open(spawn_out, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "NO OUTPUT\n",
                                 "%s's spawn output ended with the runner's marker" % aid)


class SwappedOutputDir(TempProject):
    """End to end: a failing engine replaces the output's parent dir (r0/) with
    a symlink to an outside dir that already holds a file with the output's
    basename. The failure cleanup vets the parent chain first and skips: the
    swap never wins a remove through it, and the skip is logged escaped."""

    def test_cleanup_never_follows_a_swapped_parent_dir(self):
        outside_glob = os.path.join(self.proj, "swapdir-outside-*")
        r = self.arena("start", "--task-file", self.task, "--agents", "2", "--seed", "1",
                       FAKE_SWAP_OUTDIR="1")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        kept = glob.glob(outside_glob)
        self.assertTrue(kept, "the engines really planted the swapped dirs")
        for d in kept:
            files = sorted(os.listdir(d))
            self.assertEqual(len(files), 1, "one payload per swapped dir: %s" % files)
            with open(os.path.join(d, files[0]), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "OUTSIDE PAYLOAD - the cleanup must not delete me\n",
                                 "%s was never removed" % files[0])
        body = ""
        for name in os.listdir(os.path.join(self.run_dir(), "logs")):
            with open(os.path.join(self.run_dir(), "logs", name),
                      encoding="utf-8", errors="replace") as fh:
                body += fh.read()
        self.assertIn("cleanup skipped", body, "every skipped output is logged")
        self.assertIn("symlink planted", body, "the skip log names the planted symlink")


class OutsideOutput(TempProject):
    """End to end: a declared output that resolves outside the run dir refuses
    the job and the run, and the outside file is never touched."""

    def test_declared_output_outside_the_run_dir_is_refused(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2",
                         "--judge-engines", "e1,e2", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        outside = os.path.join(self.tmp, "elsewhere.md")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("")                              # empty: the job is not done
        aid = sorted(self.state()["agents"])[0]
        target = self.state()["agents"][aid]["solution"]
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.symlink(outside, target)
        with open(os.path.join(self.run_dir(), "arena-run.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"data": "public", "no_jev": True, "max_parallel": 4,
                       "engines": ["e1", "e2", "e3"]}, fh, indent=1)
        r = self.arena("run", "spawn")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("outside the run dir", r.stderr)
        self.assertEqual(os.path.getsize(outside), 0,
                         "the outside file was never written")


class LimitTriage(TempProject):
    """Failure triage is local: a '429 Too Many Requests' log tail classifies
    the attempt as a limit and skips the same-engine retry, and the log tail is
    never sent to jev."""

    def setUp(self):
        super().setUp()
        self.jevbin = os.path.join(self.tmp, "jevbin4")
        os.makedirs(self.jevbin, exist_ok=True)
        self.statecopy = os.path.join(self.tmp, "jev-state-copy.txt")
        jev = os.path.join(self.jevbin, "jev")
        with open(jev, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "[ \"$1\" = \"--state-file\" ] && "
                     "while IFS= read -r x || [ -n \"$x\" ]; do "
                     "printf '%s\\n' \"$x\" >> \"$FAKE_JEV_STATE\"; done < \"$2\"\n"
                     "exit 0\n")
        os.chmod(jev, 0o755)

    def test_limit_log_skips_retry_and_never_reaches_jev(self):
        r = self.arena("start", "--task-file", self.task, "--agents", "2", "--seed", "1",
                       FAKE_LIMIT_ENGINE="e1",
                       FAKE_JEV_STATE=self.statecopy,
                       PATH=self.jevbin + os.pathsep + self.nopath)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        logs = os.listdir(os.path.join(self.run_dir(), "logs"))
        self.assertTrue([f for f in logs if f.endswith(".e1.1.log")], "e1 was tried")
        self.assertFalse([f for f in logs if ".e1.2." in f],
                         "a rate-limited engine gets no same-engine retry: %s" % logs)
        with open(self.statecopy, encoding="utf-8") as fh:
            state = fh.read()
        self.assertNotIn("429", state, "the log tail never went to jev")
        self.assertNotIn("Too Many Requests", state)
        self.assertTrue(self.state()["champion"], "the run fell back and finished")


class ControlTamper(TempProject):
    """Engines run inside the run dir; if one edits a runner control file, auto
    stops with a clear error and repairs nothing."""

    def tamper_case(self, knob, control):
        r = self.arena("start", "--task-file", self.task, "--agents", "2", "--seed", "1",
                       **{knob: "1"})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("control file changed by an engine", r.stderr)
        with open(os.path.join(self.run_dir(), control), encoding="utf-8") as fh:
            self.assertIn("tampered by", fh.read(), "the runner must not repair the file")

    def test_engine_editing_arena_run_json_stops_auto(self):
        self.tamper_case("FAKE_EDIT_META", "arena-run.json")

    def test_engine_editing_arena_json_stops_auto(self):
        self.tamper_case("FAKE_EDIT_STATE", "arena.json")


class KilledRunResume(TempProject):
    """A killed run leaves the pre-created output empty. bracket.py counts only
    a non-empty output as done, so auto re-runs the job."""

    def test_killed_run_leaves_an_empty_output_that_auto_reruns(self):
        # the engines are slow, so the runner can be killed mid-spawn; what it
        # leaves behind is the empty file it pre-created for the job
        log = os.path.join(self.tmp, "killed.log")
        with open(log, "w", encoding="utf-8") as fh:
            proc = subprocess.Popen(
                [sys.executable, ARENA_RUN, "start", "--task-file", self.task,
                 "--agents", "2", "--seed", "1"],
                stdout=fh, stderr=subprocess.STDOUT, cwd=self.proj,
                env=self.env(FAKE_SLEEP="30", FAKE_NO_WRITE="1"))
            try:
                self.assertTrue(self.wait_for(os.path.join(self.proj, ".arena", "LATEST")),
                                "the run was created")
                state = load_json(os.path.join(self.run_dir(), "arena.json"))
                out = state["agents"][sorted(state["agents"])[0]]["solution"]
                self.assertTrue(self.wait_for(out),
                                "the runner pre-created the output before the engine ran")
                self.assertEqual(os.path.getsize(out), 0,
                                 "the pre-created output is empty")
            finally:
                proc.kill()
                proc.wait()
        # the killed run left the empty file behind
        self.assertEqual(os.path.getsize(out), 0, "the killed run left it empty")
        # bracket.py counts only a non-empty output as done
        r = self.bracket("check", "spawn")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("missing", r.stdout)
        # so auto re-runs the job, and the run finishes
        r = self.arena("auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.summary(r.stdout)["done"])
        with open(out, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("Solution by", body, "the re-run job wrote a real answer")
        writers = load_json(os.path.join(self.run_dir(), "writers.json"))
        self.assertIn(out, writers, "the re-run engine is recorded as the writer")


class FileHash(unittest.TestCase):
    """file_hash must never confuse a planted symlink, an unstattable entry or
    an unreadable file with a control file that was simply never written."""

    def test_symlink_directory_and_missing_never_hash_alike(self):
        with tempfile.TemporaryDirectory() as d:
            real = os.path.join(d, "real.json")
            with open(real, "w", encoding="utf-8") as fh:
                fh.write("{}\n")
            content = arena_run.file_hash(real)
            self.assertEqual(len(content), 64)
            missing = os.path.join(d, "never-written.json")
            self.assertIsNone(arena_run.file_hash(missing), "missing is None")
            link = os.path.join(d, "planted.json")
            os.symlink(os.path.join(d, "target-outside.json"), link)      # dangling
            planted = arena_run.file_hash(link)
            self.assertIsNotNone(planted, "a dangling symlink is not a missing file")
            self.assertNotEqual(planted, content)
            self.assertNotEqual(planted, arena_run.file_hash(missing))
            adir = os.path.join(d, "swapped-for-a-dir")
            os.makedirs(adir)
            h = arena_run.file_hash(adir)
            self.assertIsNotNone(h, "an entry that cannot be opened is not missing either")
            self.assertNotIn(h, (content, planted, arena_run.file_hash(missing)))


class QualifierTamper(TempProject):
    """The qualifier decides on live state the engines can rewrite: the control
    check must run right after execute() and before the qualifier acts on it,
    and a solution that resolves outside the run dir is skipped, never read
    and never sent to jev."""

    def setUp(self):
        super().setUp()
        self.jevbin = os.path.join(self.tmp, "jevbin5")
        os.makedirs(self.jevbin, exist_ok=True)
        jev = os.path.join(self.jevbin, "jev")
        noul = json.dumps({"model": "jev-1.14.0",
                           "answers": {"q": {"type": "noul", "noul": 0.99}}, "usage": {}})
        with open(jev, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho '%s'\n" % noul.replace("'", "'\\''"))
        os.chmod(jev, 0o755)

    def arena_jev(self, *args, **env_extra):
        return self.arena(*args, PATH=self.jevbin + os.pathsep + self.nopath, **env_extra)

    def test_control_check_stops_before_the_qualifier_acts(self):
        r = self.arena_jev("start", "--task-file", self.task, "--baseline-file", self.baseline,
                           "--agents", "2", "--seed", "1", FAKE_REWRITE_STATE="1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("control file changed by an engine", r.stderr)
        self.assertNotIn("disqualified", r.stdout, "the qualifier never got to act")
        self.assertFalse(os.path.exists(os.path.join(self.run_dir(), "disqualified")),
                         "no solution was moved on tampered state")
        r0 = os.path.join(self.run_dir(), "r0")
        for name in sorted(os.listdir(r0)):
            with open(os.path.join(r0, name), encoding="utf-8") as fh:
                self.assertIn("Solution by", fh.read(),
                              "%s was moved or rewritten: the qualifier acted" % name)

    def test_qualifier_never_sees_a_swapped_output(self):
        sentinel = os.path.join(self.proj, "qualifier-outside.txt")
        r = self.arena_jev("start", "--task-file", self.task, "--baseline-file", self.baseline,
                           "--agents", "2", "--seed", "1", FAKE_SWAP_OUT="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # a swapped output is not a success, so no solution ever resolves
        # outside the run dir and the qualifier never reads the sentinel
        self.assertNotIn("resolves outside the run dir", r.stdout)
        with open(sentinel, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "outside sentinel\n", "the engine read it, nobody else")
        r0 = os.path.join(self.run_dir(), "r0")
        for name in sorted(os.listdir(r0)):
            with open(os.path.join(r0, name), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "NO OUTPUT\n",
                                 "%s ended as the runner's marker" % name)


class PlantedControls(TempProject):
    """writers.json planted as a dangling symlink must read as changed, not
    missing: the run stops and the symlink target is never created."""

    def test_dangling_writers_symlink_stops_the_run(self):
        outside = os.path.join(self.proj, "writers-outside.json")
        r = self.arena("start", "--task-file", self.task, "--agents", "2", "--seed", "1",
                       FAKE_PLANT_WRITERS="1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("control file changed by an engine", r.stderr)
        self.assertFalse(os.path.exists(outside),
                         "the runner wrote through the planted symlink")


class PinnedRunDir(TempProject):
    """auto_loop resolves the run dir once and passes it everywhere, with
    --dir on every bracket.py call: an engine that repoints .arena/LATEST at a
    forged sibling run mid-run never switches the runner over."""

    def test_repointed_latest_never_switches_runs(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2,e3",
                         "--judge-engines", "e1,e2,e3", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run = self.run_dir()                       # the real run, before any tampering
        with open(os.path.join(run, "arena-run.json"), "w", encoding="utf-8") as fh:
            json.dump({"data": "public", "no_jev": True, "max_parallel": 4,
                       "engines": ["e1", "e2", "e3"]}, fh, indent=1)
        r = self.arena("auto", FAKE_REPOINT_LATEST="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.summary(r.stdout)["done"], "the run finished on the original dir")
        with open(os.path.join(run, "arena.json"), encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["champion"],
                            "the original run was driven to a champion")
        forged = os.path.join(self.proj, ".arena", "run-forged", "arena.json")
        with open(forged, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), '{"forged": true}\n',
                             "the forged arena.json was never read or rewritten")


class PinnedStateDir(TempProject):
    """arena.json carries the run dir it belongs to in "dir". It is
    engine-editable, so both readers fail closed unless that name really is the
    run dir the file was loaded from: a moved or forged state can never
    repoint the commands (and their containment checks) somewhere else."""

    def init(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2,e3",
                         "--judge-engines", "e1,e2,e3", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.run_dir()

    def repoint(self, run, outside):
        st = self.state()
        st["dir"] = outside
        with open(os.path.join(run, "arena.json"), "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)

    def test_runner_load_state_refuses_an_edited_dir(self):
        run = self.init()
        outside = os.path.join(self.tmp, "outside-run")
        self.repoint(run, outside)
        with self.assertRaises(arena_run.ArenaRunError):
            arena_run.load_state(run)
        self.assertFalse(os.path.exists(outside), "the outside path got no files or dirs")

    def test_run_refuses_an_edited_dir_and_creates_nothing_outside(self):
        run = self.init()
        outside = os.path.join(self.tmp, "outside-run")
        os.makedirs(outside)
        # a decoy complete enough that prompts would really write its briefs
        # there if the edited "dir" were followed
        for name in ("task.md", "baseline.md", "rubric.md"):
            if os.path.exists(os.path.join(run, name)):
                shutil.copy(os.path.join(run, name), os.path.join(outside, name))
        keep = sorted(os.listdir(outside))
        self.repoint(run, outside)
        with open(os.path.join(run, "arena-run.json"), "w", encoding="utf-8") as fh:
            json.dump({"data": "public", "no_jev": True, "max_parallel": 4,
                       "engines": ["e1", "e2", "e3"]}, fh, indent=1)
        r = self.arena("run", "spawn")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(sorted(os.listdir(outside)), keep,
                         "the outside path got no new files or dirs")

    def test_an_honest_dir_still_loads(self):
        run = self.init()
        st = arena_run.load_state(run)
        self.assertEqual(st["agents_n"], 2, "an untouched arena.json still loads")


class RunTamper(TempProject):
    """`arena_run.py run <phase>` snaps the control hashes too: tampering with
    arena-run.json during the phase stops it with the control-file error."""

    def test_run_spawn_stops_on_meta_tampering(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2,e3",
                         "--judge-engines", "e1,e2,e3", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.run_dir(), "arena-run.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"data": "public", "no_jev": True, "max_parallel": 4,
                       "engines": ["e1", "e2", "e3"]}, fh, indent=1)
        r = self.arena("run", "spawn", FAKE_EDIT_META="1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("control file changed by an engine", r.stderr)


class RunnerLogTamper(TempProject):
    """conflicts.log and containment.log are runner writes inside the run dir:
    a planted symlink in their place is refused, never written through. The
    roster is 2 engines of one family, so every judge shares a competitor's
    family and the judge phase always writes conflicts.log."""

    def setUp(self):
        super().setUp()
        engines = {}
        for name in ("e1", "e2"):
            engines[name] = {"cmd": fake_cmd(name), "max_parallel": 2, "timeout_min": 20,
                             "data": ["public"], "roles": ["competitor", "judge", "final"],
                             "family": "onefamily"}
        doc = {"engines": engines, "judges": ["e1", "e2"], "final": "e1", "max_parallel": 4}
        self.roster = os.path.join(self.tmp, "engines.json")
        with open(self.roster, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1)

    def seeded_run(self):
        r = self.bracket("init", "--task-file", self.task, "--engines", "e1,e2",
                         "--judge-engines", "e1,e2", "--final-engine", "e1",
                         "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.run_dir(), "arena-run.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"data": "public", "no_jev": True, "max_parallel": 4,
                       "engines": ["e1", "e2"]}, fh, indent=1)

    def test_a_conflicted_judge_is_still_logged(self):
        r = self.arena("start", "--task-file", self.task, "--agents", "2", "--seed", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.run_dir(), "conflicts.log"), encoding="utf-8") as fh:
            self.assertIn("whose family a competitor also runs", fh.read())

    def test_planted_conflicts_log_is_refused(self):
        self.seeded_run()
        run = self.run_dir()
        for phase in ("spawn", "attack", "defend"):
            r = self.arena("run", phase)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        outside = os.path.join(self.proj, "conflicts-outside.log")
        os.symlink(outside, os.path.join(run, "conflicts.log"))    # dangling
        r = self.arena("run", "judge")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing", r.stderr)
        self.assertFalse(os.path.exists(outside), "nothing landed outside the run dir")

    def test_planted_containment_log_is_refused(self):
        self.seeded_run()
        outside = os.path.join(self.proj, "containment-outside.log")
        os.symlink(outside, os.path.join(self.run_dir(), "containment.log"))  # dangling
        r = self.arena("run", "spawn", FAKE_ESCAPE="1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing", r.stderr)
        self.assertFalse(os.path.exists(outside), "nothing landed outside the run dir")


if __name__ == "__main__":
    unittest.main(verbosity=2)
