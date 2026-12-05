"""Tests for skills/arena/bracket.py. Standard library only.

    python3 -m unittest discover -s tests -v

The headline test drives a full 100-agent tournament through the real command
line with random winners and checks it ends with exactly one survivor.
"""
import collections
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)          # bracket.py lives in the parent folder of tests/
SKILL = REPO
BRACKET = os.path.join(SKILL, "bracket.py")
sys.path.insert(0, SKILL)

import bracket as B  # noqa: E402

EM_DASH, EN_DASH = chr(0x2014), chr(0x2013)   # spelled as code points so this file stays clean


def cli(*args):
    return subprocess.run([sys.executable, BRACKET] + [str(a) for a in args],
                          capture_output=True, text=True)


def write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def load(d):
    with open(os.path.join(d, "arena.json"), encoding="utf-8") as fh:
        return json.load(fh)


class TempDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arena-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ok(self, *args):
        r = cli(*args)
        self.assertEqual(r.returncode, 0, "bracket.py %s failed:\n%s%s" % (" ".join(map(str, args)), r.stdout, r.stderr))
        return r.stdout


class SimulatedTournament(TempDir):
    """Random winners, driven only through the CLI: init, pairings, record, advance, status, winner."""

    def run_tournament(self, n, seed):
        d = os.path.join(self.tmp, "run-%d" % n)
        self.ok("init", "--agents", n, "--seed", seed, "--task", "Simulated task.", "--dir", d)
        rng = random.Random(seed)
        alive_at_start = []
        while True:
            state = load(d)
            if state["champion"]:
                break
            rd = state["rounds"][-1]
            alive_at_start.append(len(rd["alive"]))
            out = self.ok("pairings", "--dir", d)
            self.assertIn("round %d:" % rd["n"], out)
            in_round = [x for m in rd["matches"] for x in (m["a"], m["b"])] + ([rd["bye"]] if rd["bye"] else [])
            self.assertEqual(sorted(in_round), sorted(rd["alive"]), "everyone alive plays once or gets the bye")
            self.assertEqual(len(in_round), len(set(in_round)))
            for m in rd["matches"]:
                self.ok("record", m["id"], rng.choice([m["a"], m["b"]]), "--reason", "simulated", "--dir", d)
            self.ok("advance", "--dir", d)
        alive_at_start.append(1)
        return d, load(d), alive_at_start

    def test_100_agents_reach_exactly_one_survivor(self):
        d, state, sizes = self.run_tournament(100, 7)
        self.assertEqual(sizes, [100, 50, 25, 13, 7, 4, 2, 1])
        self.assertEqual(len(state["rounds"]), 7)
        alive = [a for a, v in state["agents"].items() if v["alive"]]
        self.assertEqual(alive, [state["champion"]])
        dead = [v for v in state["agents"].values() if not v["alive"]]
        self.assertEqual(len(dead), 99)
        self.assertTrue(all(v["eliminated_in"] and v["eliminated_by"] for v in dead))
        self.assertEqual(sum(len(rd["matches"]) for rd in state["rounds"]), 99)
        self.assertEqual([rd["bye"] is not None for rd in state["rounds"]],
                         [False, False, True, True, True, False, False])
        self.assertTrue(all(v["byes"] <= 1 for v in state["agents"].values()), "no agent gets two byes")
        status = self.ok("status", "--dir", d)
        self.assertIn("now: 1 alive, 99 eliminated, champion %s" % state["champion"], status)
        won = self.ok("winner", "--dir", d)
        self.assertIn("CHAMPION  %s" % state["champion"], won)
        self.assertIn("7 played, 100 agents in, 1 left", won)
        self.assertIn("last one standing", self.ok("pairings", "--dir", d))

    def test_16_agents(self):
        _, state, sizes = self.run_tournament(16, 3)
        self.assertEqual(sizes, [16, 8, 4, 2, 1])
        self.assertEqual(len(state["rounds"]), 4)
        self.assertTrue(all(rd["bye"] is None for rd in state["rounds"]))
        self.assertEqual(sum(v["alive"] for v in state["agents"].values()), 1)

    def test_7_agents_with_a_bye(self):
        _, state, sizes = self.run_tournament(7, 11)
        self.assertEqual(sizes, [7, 4, 2, 1])
        self.assertEqual(len(state["rounds"]), 3)
        self.assertIsNotNone(state["rounds"][0]["bye"])
        self.assertEqual(sum(v["alive"] for v in state["agents"].values()), 1)

    def test_1_agent_is_already_the_winner(self):
        d, state, sizes = self.run_tournament(1, 1)
        self.assertEqual(sizes, [1])
        self.assertEqual(state["rounds"], [])
        self.assertEqual(state["champion"], "a001")
        self.assertIn("0 played, 1 agents in, 1 left", self.ok("winner", "--dir", d))
        self.assertIn("last one standing", self.ok("pairings", "--dir", d))

    def test_many_sizes_and_seeds_always_end_with_one(self):
        data = B.load_strategies()
        for n in (2, 3, 5, 9, 16, 31, 64, 100, 101, 144, 250):
            for seed in range(3):
                st = B.new_state(n, seed, data, os.path.join(self.tmp, "api"))
                rng = random.Random(seed)
                sizes = []
                while not st["champion"]:
                    rd = B.current_round(st)
                    sizes.append(len(rd["alive"]))
                    for m in rd["matches"]:
                        B.record(st, m["id"], rng.choice([m["a"], m["b"]]))
                    B.advance(st)
                self.assertEqual(sizes + [1], B.bracket_sizes(n))
                self.assertEqual(len(B.alive_ids(st)), 1)


class Dealer(unittest.TestCase):
    def setUp(self):
        self.data = B.load_strategies()

    def test_card_count(self):
        self.assertEqual(len(self.data["reasoning"]), 15)
        self.assertEqual(len(self.data["workflows"]), 12)
        self.assertEqual(len(self.data["strategies"]), 12)
        self.assertEqual(B.combo_count(self.data), 2160)

    def check(self, n, seed):
        cards = B.deal(n, seed, self.data)
        self.assertEqual(len(cards), n)
        self.assertEqual(len(set(cards)), n, "no card is dealt twice")
        for dim, size in enumerate((15, 12, 12)):
            count = collections.Counter(c[dim] for c in cards)
            per = [count.get(i, 0) for i in range(size)]
            self.assertLessEqual(max(per) - min(per), 1, "balanced: n=%d seed=%d dim=%d %s" % (n, seed, dim, per))
        if n <= 144:
            for a, b in ((0, 1), (0, 2), (1, 2)):
                pairs = collections.Counter((c[a], c[b]) for c in cards)
                self.assertEqual(max(pairs.values()), 1, "two agents share two parts: n=%d seed=%d" % (n, seed))
        return cards

    def test_100_agents_unique_balanced_and_every_part_used(self):
        cards = self.check(100, 7)
        self.assertEqual(len({c[0] for c in cards}), 15)
        self.assertEqual(len({c[1] for c in cards}), 12)
        self.assertEqual(len({c[2] for c in cards}), 12)

    def test_guarantees_hold_across_sizes_and_seeds(self):
        for n in (1, 2, 7, 16, 32, 50, 99, 100, 101, 144):
            for seed in range(25):
                self.check(n, seed)
        for n in (145, 180, 500, 2160):
            self.check(n, 1)

    def test_deterministic_for_a_seed(self):
        self.assertEqual(B.deal(100, 42, self.data), B.deal(100, 42, self.data))
        self.assertNotEqual(B.deal(100, 42, self.data), B.deal(100, 43, self.data))

    def test_out_of_range(self):
        with self.assertRaises(B.ArenaError):
            B.deal(0, 1, self.data)
        with self.assertRaises(B.ArenaError):
            B.deal(2161, 1, self.data)

    def test_pairing_prefers_different_reasoning_modes(self):
        for seed in range(50):
            st = B.new_state(100, seed, self.data, "/tmp/unused")
            same = 0
            for m in st["rounds"][0]["matches"]:
                a, b = st["agents"][m["a"]], st["agents"][m["b"]]
                same += a["card"]["reasoning"]["id"] == b["card"]["reasoning"]["id"]
            self.assertLessEqual(same, 1, "at most one forced same-mode match in a 50-match round")


class Plan(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(B.bracket_sizes(100), [100, 50, 25, 13, 7, 4, 2, 1])
        t = B.plan_totals(100)
        self.assertEqual((t["rounds"], t["calls"], t["waves"]), (7, 595, 70))
        t = B.plan_totals(16)
        self.assertEqual((t["rounds"], t["calls"], t["waves"]), (4, 91, 16))


class Verdicts(unittest.TestCase):
    def scores(self, c, m, s, r, cl, fatal=False):
        return {"correctness": c, "completeness": m, "specificity": s, "robustness": r, "clarity": cl, "fatal": fatal}

    def test_weights_match_the_rubric(self):
        with open(os.path.join(SKILL, "rubric.md"), encoding="utf-8") as fh:
            rows = re.findall(r"^\| (\w+) \| (\d+) \|", fh.read(), re.M)
        self.assertEqual([(k.lower(), int(w)) for k, w in rows], list(B.WEIGHTS))
        self.assertEqual(sum(w for _, w in B.WEIGHTS), 100)

    def test_total(self):
        self.assertEqual(B.weighted_total(self.scores(10, 10, 10, 10, 10)), 100.0)
        self.assertEqual(B.weighted_total(self.scores(8, 6, 7, 5, 9)), 68.5)   # (240 + 150 + 105 + 100 + 90) / 10
        self.assertIsNone(B.weighted_total({"correctness": 8}))

    def test_scores_beat_the_judges_pick(self):
        v = {"scores": {"a001": self.scores(5, 5, 5, 5, 5), "a002": self.scores(8, 8, 8, 8, 8)}, "winner": "a001"}
        w, totals, note = B.decide(v, "a001", "a002")
        self.assertEqual(w, "a002")
        self.assertIn("scores win", note)

    def test_fatal_rule(self):
        v = {"scores": {"a001": self.scores(9, 9, 9, 9, 9, fatal=True), "a002": self.scores(4, 4, 4, 4, 4)}}
        self.assertEqual(B.decide(v, "a001", "a002")[0], "a002")

    def test_tie_goes_to_fewer_standing_attacks(self):
        v = {"scores": {"a001": self.scores(7, 7, 7, 7, 7), "a002": self.scores(7, 7, 7, 7, 7)},
             "standing": {"a001": ["x", "y"], "a002": ["z"]}}
        self.assertEqual(B.decide(v, "a001", "a002")[0], "a002")

    def test_incomplete_scores_fall_back_to_the_pick(self):
        v = {"scores": {"a001": {"correctness": 3}}, "winner": "a001"}
        self.assertEqual(B.decide(v, "a001", "a002")[0], "a001")
        with self.assertRaises(B.ArenaError):
            B.decide({"scores": {}}, "a001", "a002")

    def test_json_inside_a_code_fence(self):
        self.assertEqual(B.extract_json('```json\n{"winner": "a001"}\n```'), {"winner": "a001"})
        self.assertIsNone(B.extract_json("no json here"))


class FullPipelineWithFakeAgents(TempDir):
    """Every phase, through the CLI, with fake sub-agents writing the files real ones would."""

    TASK = "Write a haiku about the sea.\nIt must mention salt.\nLiteral braces stay: {{name}} and {not_a_placeholder}."

    def fake_outputs(self, state, phase, jobs, rng):
        for j in jobs:
            for path in j["outputs"]:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            if phase == "spawn":
                body = "Salt on the wind, from %s." % j["agent"]
                write(j["outputs"][0], body)
            elif phase == "attack":
                write(j["outputs"][0], "ATTACK 1 [MINOR] too short\nWhere: line 1\nProblem: it is short.\n")
            elif phase == "defend":
                write(j["outputs"][0], "ATTACK 1: CONCEDE. Made it longer.\n")
                write(j["outputs"][1], "Salt on the long wind, revised by %s." % j["agent"])
            elif phase == "judge":
                a, b = j["a"], j["b"]
                s = lambda: {k: rng.randint(3, 10) for k, _ in B.WEIGHTS}
                v = {"match": j["match"], "scores": {a: s(), b: s()}, "winner": a, "reason": "fake",
                     "survived": ["too short"], "standing": {a: [], b: []}}
                write(j["outputs"][0], json.dumps(v))
            elif phase == "final":
                v = {"scores": {"X": {k: 8 for k, _ in B.WEIGHTS}, "Y": {k: 4 for k, _ in B.WEIGHTS}},
                     "winner": "X", "reason": "fake", "fixed": ["salt"]}
                write(j["outputs"][0], json.dumps(v))

    def test_every_phase_to_done(self):
        d = os.path.join(self.tmp, "run")
        task_file = os.path.join(self.tmp, "task.md")
        base_file = os.path.join(self.tmp, "baseline.md")
        write(task_file, self.TASK)
        write(base_file, "The sea is big.")
        self.ok("init", "--agents", 5, "--seed", 9, "--task-file", task_file, "--baseline-file", base_file, "--dir", d)
        self.assertTrue(os.path.isfile(os.path.join(d, "rubric.md")), "the run has its own rubric copy")
        rng = random.Random(9)
        seen = []
        for _ in range(200):
            out = self.ok("next", "--dir", d)
            phase = re.search(r"^(NEXT: (\w+)|DONE)", out, re.M)
            phase = "done" if phase.group(0) == "DONE" else phase.group(2)
            seen.append(phase)
            if phase == "done":
                break
            if phase in ("collect", "advance"):
                self.ok(phase, "--dir", d)
                continue
            listing = self.ok("prompts", phase, "--dir", d)
            state = load(d)
            jobs = B.phase_jobs(state, phase)
            for j in jobs:
                self.assertIn(j["prompt"], listing)
                with open(j["prompt"], encoding="utf-8") as fh:
                    brief = fh.read()
                self.assertNotIn("{{agent", brief)
                self.assertNotIn("{{out", brief)
                self.assertNotRegex(brief.replace("{{name}}", ""), r"\{\{\w+\}\}", "unfilled placeholder")
                if phase == "spawn":
                    task_block = brief.split("=== THE TASK (identical for every competitor) ===\n")[1]
                    task_block = task_block.split("\n=== END OF THE TASK ===")[0]
                    self.assertEqual(task_block, self.TASK)
                    card = state["agents"][j["agent"]]["card"]
                    self.assertIn("Reasoning mode: %s." % card["reasoning"]["name"], brief)
                    self.assertIn("NOT satisfied", brief)
                if phase == "judge":
                    self.assertNotIn("Reasoning mode", brief, "judges never see the cards")
            self.fake_outputs(state, phase, jobs, rng)
            self.ok("check", phase, "--dir", d)
        self.assertEqual(seen[-1], "done")
        self.assertIn("spawn", seen)
        self.assertIn("final", seen)
        self.assertEqual(seen.count("advance"), 3, "5 agents take 3 rounds")
        state = load(d)
        champ = state["agents"][state["champion"]]
        self.assertIn(".solution.md", champ["solution"], "the champion carries its revised solution")
        self.assertIn("revised by %s" % state["champion"], read(champ["solution"]))
        pair = {read(os.path.join(d, "final", "X.md")).strip(), read(os.path.join(d, "final", "Y.md")).strip()}
        self.assertIn("The sea is big.", pair)
        rep = json.loads(self.ok("winner", "--json", "--dir", d))
        self.assertEqual(rep["rounds"], 3)
        self.assertEqual(rep["final"]["better"], state["final"]["X"])
        self.assertTrue(rep["attacks_survived"])

    def test_spawn_briefs_share_one_task_and_differ_in_card(self):
        d = os.path.join(self.tmp, "run16")
        self.ok("init", "--quick", "--seed", 4, "--task", self.TASK, "--dir", d)
        self.ok("prompts", "spawn", "--dir", d)
        blocks, cards = set(), set()
        for name in sorted(os.listdir(os.path.join(d, "prompts", "r0"))):
            brief = read(os.path.join(d, "prompts", "r0", name))
            blocks.add(brief.split("=== THE TASK (identical for every competitor) ===\n")[1].split("\n=== END")[0])
            cards.add(brief.split("=== YOUR STRATEGY CARD ===")[1].split("=== END OF THE CARD ===")[0])
        self.assertEqual(len(os.listdir(os.path.join(d, "prompts", "r0"))), 16)
        self.assertEqual(blocks, {self.TASK}, "every competitor gets the exact same task text")
        self.assertEqual(len(cards), 16, "every competitor gets a different card")

    def test_unreadable_verdict_is_set_aside_and_rerun(self):
        d = os.path.join(self.tmp, "bad")
        self.ok("init", "--agents", 2, "--seed", 1, "--task", "t", "--dir", d)
        state = load(d)
        m = state["rounds"][0]["matches"][0]
        path = B.verdict_out(d, 1, m["id"])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write(path, "the judge rambled and wrote no json")
        r = cli("collect", "--dir", d)
        self.assertEqual(r.returncode, 1)
        self.assertIn("unreadable", r.stdout)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(path + ".unreadable"))


class CollectJson(TempDir):
    """collect --json: one JSON object for the runner, text collect unchanged."""

    def write_verdicts(self, d, garbage=()):
        st = load(d)
        paths = []
        for m in st["rounds"][0]["matches"]:
            path = B.verdict_out(d, 1, m["id"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            paths.append(path)
            if m["id"] in garbage:
                write(path, "the judge rambled; no json here")
            else:
                v = {"scores": {m["a"]: {k: 9 for k, _ in B.WEIGHTS},
                                m["b"]: {k: 4 for k, _ in B.WEIGHTS}},
                     "winner": m["a"], "reason": "clear"}
                write(path, json.dumps(v))
        return paths

    def test_collect_json_lists_invalid_without_renaming(self):
        d = os.path.join(self.tmp, "bad")
        self.ok("init", "--agents", 2, "--seed", 1, "--task", "t", "--dir", d)
        paths = self.write_verdicts(d, garbage=("r1-m01",))
        r = cli("collect", "--json", "--dir", d)
        self.assertEqual(r.returncode, 1)
        js = json.loads(r.stdout)
        self.assertFalse(js["ok"])
        self.assertEqual(js["recorded"], 0)
        self.assertEqual(js["invalid"], [os.path.realpath(p) for p in paths],
                         "every verdict it could not use, by absolute path")
        self.assertTrue(os.path.isfile(paths[0]),
                        "the file is left in place for the runner to quarantine")
        self.assertFalse(os.path.exists(paths[0] + ".unreadable"),
                         "only the text command sets verdicts aside")
        # the text command keeps its old contract: rename, exit 1
        r = cli("collect", "--dir", d)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(os.path.exists(paths[0]))
        self.assertTrue(os.path.exists(paths[0] + ".unreadable"))

    def test_collect_json_ok_when_every_verdict_counts(self):
        d = os.path.join(self.tmp, "good")
        self.ok("init", "--agents", 2, "--seed", 1, "--task", "t", "--dir", d)
        self.write_verdicts(d)
        r = cli("collect", "--json", "--dir", d)
        self.assertEqual(r.returncode, 0)
        js = json.loads(r.stdout)
        self.assertTrue(js["ok"])
        self.assertEqual(js["recorded"], 1)
        self.assertEqual(js["invalid"], [])


class Guards(TempDir):
    def test_init_refuses_to_overwrite_and_bad_sizes(self):
        d = os.path.join(self.tmp, "run")
        self.ok("init", "--agents", 4, "--task", "t", "--dir", d)
        self.assertEqual(cli("init", "--agents", 4, "--task", "t", "--dir", d).returncode, 2)
        self.assertEqual(cli("init", "--agents", 0, "--task", "t", "--dir", d + "2").returncode, 2)
        self.assertEqual(cli("init", "--agents", 2161, "--task", "t", "--dir", d + "3").returncode, 2)
        self.assertEqual(cli("init", "--quick", "--agents", 8, "--task", "t", "--dir", d + "4").returncode, 2)
        self.assertEqual(cli("init", "--agents", 4, "--task", "   ", "--dir", d + "5").returncode, 2)

    def test_quick_is_16(self):
        d = os.path.join(self.tmp, "quick")
        self.ok("init", "--quick", "--task", "t", "--dir", d)
        self.assertEqual(load(d)["agents_n"], 16)

    def test_init_through_symlink_stores_realpaths(self):
        # macOS /var -> /private/var, or any project reached through a link:
        # init must store the run dir and every path in it as realpaths, or the
        # reload pin in load_state makes stored and rebuilt paths disagree.
        real = os.path.realpath(os.path.join(self.tmp, "real-run"))
        link = os.path.join(self.tmp, "link-run")
        os.mkdir(real)
        os.symlink(real, link)
        self.ok("init", "--agents", "4", "--seed", "3", "--task", "t", "--dir", link)
        st = load(link)
        self.assertEqual(st["dir"], real, "the state names the realpath, not the link")
        for v in st["agents"].values():
            self.assertTrue(v["solution"].startswith(real + os.sep),
                            "solution %s stored under the realpath" % v["solution"])
        # a reload accepts the stored dir: next --json works and agrees
        js = json.loads(cli("next", "--json", "--dir", link).stdout)
        self.assertEqual(js["step"], "run")
        self.assertEqual(js["alive"], 4)
        # prompts --json outputs and prompt paths match what init stored
        jobs = json.loads(cli("prompts", "spawn", "--json", "--dir", link).stdout)["jobs"]
        self.assertEqual(len(jobs), 4)
        for j in jobs:
            self.assertEqual(j["outputs"], [st["agents"][j["agent"]]["solution"]],
                             "rebuilt output path equals the stored one")
            self.assertTrue(j["prompt"].startswith(real + os.sep),
                            "prompt %s written under the realpath" % j["prompt"])
            self.assertTrue(os.path.isfile(j["prompt"]))

    def test_record_rejects_an_outsider(self):
        d = os.path.join(self.tmp, "rec")
        self.ok("init", "--agents", 4, "--seed", 2, "--task", "t", "--dir", d)
        m = load(d)["rounds"][0]["matches"][0]
        outsider = next(a for a in load(d)["agents"] if a not in (m["a"], m["b"]))
        self.assertEqual(cli("record", m["id"], outsider, "--dir", d).returncode, 2)
        self.assertEqual(cli("advance", "--dir", d).returncode, 2, "cannot advance with open matches")

    def test_templates_are_all_in_skill_md(self):
        self.assertEqual(sorted(B.load_templates()), sorted(B.TEMPLATES))

    def test_no_em_dashes_anywhere(self):
        for root, dirs, files in os.walk(REPO):
            dirs[:] = [x for x in dirs if x not in (".git", "__pycache__")]
            for name in files:
                path = os.path.join(root, name)
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
                self.assertNotIn(EM_DASH, text, "em dash in %s" % os.path.relpath(path, REPO))
                self.assertNotIn(EN_DASH, text, "en dash in %s" % os.path.relpath(path, REPO))


class Defaults(unittest.TestCase):
    def test_plan_and_init_default_to_8(self):
        self.assertIn("8 agents", cli("plan").stdout)
        self.assertEqual(json.loads(cli("plan", "--json").stdout)["agents"], 8)
        self.assertIn("default 8", cli("plan", "--help").stdout)
        tmp = tempfile.mkdtemp(prefix="arena-def-")
        try:
            d = os.path.join(tmp, "run")
            r = subprocess.run([sys.executable, BRACKET, "init", "--seed", "1", "--task", "t", "--dir", d],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(os.path.join(d, "arena.json"), encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["agents_n"], 8)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


ENGINES3 = ["zzglm", "zzgo", "zzagy"]


class EngineSetup(TempDir):
    """Engines dealt as a card dimension: balance, determinism, judge pool, round-1 pairing."""

    def init_engines(self, d, n=8, seed=5, engines=",".join(ENGINES3), extra=()):
        self.ok("init", "--agents", n, "--seed", seed, "--task", "t", "--engines", engines,
                "--dir", d, *extra)
        return load(d)

    def test_deal_engines_is_balanced_and_deterministic(self):
        for n in (1, 2, 5, 8, 9):
            got = B.deal_engines(n, 7, ENGINES3)
            self.assertEqual(len(got), n)
            count = collections.Counter(got)
            self.assertLessEqual(max(count.values()) - min(count.values()), 1)
        self.assertEqual(B.deal_engines(8, 7, ENGINES3), B.deal_engines(8, 7, ENGINES3))
        self.assertNotEqual(B.deal_engines(8, 7, ENGINES3), B.deal_engines(8, 8, ENGINES3))
        self.assertEqual(B.deal_engines(4, 1, []), [None] * 4)

    def test_state_stores_engines_judges_and_final_engine(self):
        st = self.init_engines(os.path.join(self.tmp, "a"))
        self.assertEqual(st["engines"], ENGINES3)
        self.assertEqual(st["judge_engines"], ENGINES3, "judge pool defaults to the engine list")
        self.assertEqual(st["final_engine"], "zzglm", "final engine defaults to the first judge engine")
        counts = collections.Counter(v["engine"] for v in st["agents"].values())
        self.assertEqual(set(counts), set(ENGINES3))
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_judge_pool_and_final_engine_overrides(self):
        st = self.init_engines(os.path.join(self.tmp, "b"),
                               engines="zzglm,zzgo,zzagy",
                               extra=("--judge-engines", "zzk2,zzk1", "--final-engine", "zzk1"))
        self.assertEqual(st["judge_engines"], ["zzk2", "zzk1"])
        self.assertEqual(st["final_engine"], "zzk1")
        self.assertEqual(sorted({v["engine"] for v in st["agents"].values()}), ["zzagy", "zzglm", "zzgo"])
        for rd in st["rounds"]:
            for m in rd["matches"]:
                self.assertIn(m["judge_engine"], ("zzk2", "zzk1"))
        self.assertEqual(cli("init", "--agents", "4", "--seed", "1", "--task", "t", "--engines", "e1",
                             "--judge-engines", "j1", "--final-engine", "j9",
                             "--dir", os.path.join(self.tmp, "bad")).returncode, 2)

    def test_round1_pairs_different_engines(self):
        for seed in range(12):
            st = self.init_engines(os.path.join(self.tmp, "s%d" % seed), seed=seed)
            for m in st["rounds"][0]["matches"]:
                self.assertNotEqual(st["agents"][m["a"]]["engine"], st["agents"][m["b"]]["engine"],
                                    "seed %d, %s" % (seed, m["id"]))

    def test_judge_engines_rotated_deterministically(self):
        seen = []
        for tag in ("x", "y"):
            st = self.init_engines(os.path.join(self.tmp, tag), seed=33)
            seen.append([(m["a"], m["b"], m["judge_engine"], m["judge_conflict"])
                         for rd in st["rounds"] for m in rd["matches"]])
        self.assertEqual(seen[0], seen[1])
        st = load(os.path.join(self.tmp, "x"))
        for rd in st["rounds"]:
            for m in rd["matches"]:
                self.assertFalse(m["judge_conflict"])

    def test_without_engines_every_field_is_null(self):
        d = os.path.join(self.tmp, "plain")
        self.ok("init", "--agents", "4", "--seed", "2", "--task", "t", "--dir", d)
        st = load(d)
        self.assertEqual(st["engines"], [])
        self.assertEqual(st["judge_engines"], [])
        self.assertIsNone(st["final_engine"])
        self.assertTrue(all(v["engine"] is None for v in st["agents"].values()))
        for m in st["rounds"][0]["matches"]:
            self.assertIsNone(m["judge_engine"])
            self.assertIsNone(m["judge_conflict"])
        jobs = json.loads(self.ok("prompts", "spawn", "--json", "--dir", d))["jobs"]
        self.assertTrue(all(j["engine"] is None for j in jobs))


class EngineRuns(TempDir):
    """Full engine runs through the CLI, with fake outputs and recorded verdicts."""

    def fake_outputs(self, state, phase, jobs, rng):
        for j in jobs:
            for path in j["outputs"]:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            if phase == "spawn":
                write(j["outputs"][0], "Salt on the wind, from %s." % j["agent"])
            elif phase == "attack":
                write(j["outputs"][0], "ATTACK 1 [MINOR] too short\nWhere: line 1\nProblem: it is short.\n")
            elif phase == "defend":
                write(j["outputs"][0], "ATTACK 1: CONCEDE. Made it longer.\n")
                write(j["outputs"][1], "Salt on the long wind, revised by %s." % j["agent"])
            elif phase == "judge":
                a, b = j["a"], j["b"]
                s = lambda: {k: rng.randint(3, 10) for k, _ in B.WEIGHTS}
                v = {"match": j["match"], "scores": {a: s(), b: s()}, "winner": a, "reason": "fake",
                     "survived": ["too short"], "standing": {a: [], b: []}}
                write(j["outputs"][0], json.dumps(v))
            elif phase == "final":
                v = {"scores": {"X": {k: 8 for k, _ in B.WEIGHTS}, "Y": {k: 4 for k, _ in B.WEIGHTS}},
                     "winner": "X", "reason": "fake", "fixed": ["salt"]}
                write(j["outputs"][0], json.dumps(v))

    def next_agrees(self, d):
        """next --json must agree with the text next in this exact state."""
        text = self.ok("next", "--dir", d)
        js = json.loads(self.ok("next", "--json", "--dir", d))
        self.assertEqual(sorted(js), ["alive", "command", "phase", "round", "step"])
        m = re.search(r"^(NEXT: (\w+)|DONE)", text, re.M)
        if m.group(0) == "DONE":
            step, phase = "done", None
        else:
            phase = m.group(2)
            step = "run" if phase in B.PHASES else phase
        self.assertEqual(js["step"], step, text)
        self.assertEqual(js["phase"], phase if step == "run" else None, text)
        self.assertIn(js["command"], text)
        rm = re.search(r"^round (\d+) of \d+, (\d+) alive$", text, re.M)
        if rm:
            self.assertEqual(js["round"], int(rm.group(1)))
            self.assertEqual(js["alive"], int(rm.group(2)))
        if js["phase"] == "spawn":
            self.assertEqual(js["round"], 0)
            self.assertIn("spawn: %d competitors" % js["alive"], text)
        if step == "done":
            self.assertIsNone(js["round"])
            self.assertIn("champion:", text)
        return js

    def watch_blind(self, engines):
        def watch(phase, js_jobs):
            for jk in js_jobs["jobs"]:
                for p in [jk["prompt"]] + jk["outputs"]:
                    self.assertTrue(all(e not in p for e in engines), "engine in path %s" % p)
                with open(jk["prompt"], encoding="utf-8") as fh:
                    brief = fh.read()
                for e in engines:
                    self.assertNotIn(e, brief, "%s leaked into %s" % (e, jk["prompt"]))
        return watch

    def drive(self, d, rng, watch=None):
        for _ in range(200):
            js = self.next_agrees(d)
            if js["step"] == "done":
                return
            if js["step"] in ("collect", "advance"):
                self.ok(js["step"], "--dir", d)
                continue
            phase = js["phase"]
            self.ok("prompts", phase, "--dir", d)
            js_jobs = json.loads(self.ok("prompts", phase, "--json", "--dir", d))
            state = load(d)
            jobs = B.phase_jobs(state, phase)
            self.assertEqual(js_jobs["phase"], phase)
            self.assertEqual(js_jobs["wave"], state["wave"])
            self.assertEqual(js_jobs["round"], 0 if phase == "spawn" else
                             (None if phase == "final" else state["rounds"][-1]["n"]))
            self.assertEqual([j["id"] for j in js_jobs["jobs"]], [j["id"] for j in jobs])
            for jk in js_jobs["jobs"]:
                self.assertEqual(sorted(jk), ["agent", "done", "engine", "id", "outputs", "prompt", "role"])
                job = next(x for x in jobs if x["id"] == jk["id"])
                self.assertEqual(jk["role"], job["kind"])
                self.assertEqual(jk["engine"], job.get("engine"))
                self.assertEqual(jk["agent"], job.get("agent"))
                self.assertEqual(jk["outputs"], job["outputs"])
                self.assertTrue(os.path.isfile(jk["prompt"]))
                self.assertEqual(jk["done"],
                                 all(os.path.isfile(p) and os.path.getsize(p) > 0 for p in job["outputs"]))
            if watch:
                watch(phase, js_jobs)
            self.fake_outputs(state, phase, jobs, rng)
            self.ok("check", phase, "--dir", d)
        self.fail("the run did not finish")

    def test_full_8_agent_run_with_three_engines_is_engine_blind(self):
        d = os.path.join(self.tmp, "e3")
        task_file = os.path.join(self.tmp, "task.md")
        base_file = os.path.join(self.tmp, "base.md")
        write(task_file, "Write a haiku about salt.")
        write(base_file, "Salty.")
        self.ok("init", "--agents", "8", "--seed", "21", "--task-file", task_file,
                "--baseline-file", base_file, "--engines", ",".join(ENGINES3), "--dir", d)
        self.drive(d, random.Random(21), watch=self.watch_blind(ENGINES3))
        state = load(d)
        counts = collections.Counter(v["engine"] for v in state["agents"].values())
        self.assertEqual(set(counts), set(ENGINES3))
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)
        matches = [m for rd in state["rounds"] for m in rd["matches"]]
        self.assertEqual(len(matches), 7)
        for m in matches:
            used = {state["agents"][m["a"]]["engine"], state["agents"][m["b"]]["engine"]}
            self.assertNotIn(m["judge_engine"], used, m["id"])
            self.assertFalse(m["judge_conflict"], m["id"])
        final_jobs = json.loads(self.ok("prompts", "final", "--json", "--dir", d))
        self.assertEqual(final_jobs["jobs"], [], "the final verdict is already collected")
        status = self.ok("status", "--dir", d)
        self.assertNotIn("warning:", status)
        self.assertIn("engines: zzglm, zzgo, zzagy. judges: zzglm, zzgo, zzagy. final judge: zzgo.", status)
        self.assertIn("=", status.split("final judge: zzgo.")[1].splitlines()[1], "alive engines are listed")
        rep = json.loads(self.ok("winner", "--json", "--dir", d))
        self.assertIn(rep["engine"], ENGINES3)
        self.assertIn("engine    %s" % rep["engine"], self.ok("winner", "--dir", d))

    def test_two_engines_flag_judge_conflicts(self):
        d = os.path.join(self.tmp, "e2")
        self.ok("init", "--agents", "8", "--seed", "7", "--task", "t", "--engines", "zzglm,zzgo", "--dir", d)
        self.drive(d, random.Random(7))
        state = load(d)
        matches = [m for rd in state["rounds"] for m in rd["matches"]]
        flagged = [m for m in matches if m["judge_conflict"]]
        self.assertTrue(flagged, "expected at least one conflicted judge in a 2-engine run")
        for m in matches:
            used = {state["agents"][m["a"]]["engine"], state["agents"][m["b"]]["engine"]}
            self.assertIn(m["judge_engine"], used | set(state["judge_engines"]))
            self.assertEqual(m["judge_conflict"], m["judge_engine"] in used, m["id"])
        status = self.ok("status", "--dir", d)
        self.assertIn("warning: %d match(es) have a judge sharing a competitor's engine" % len(flagged), status)
        sj = json.loads(self.ok("status", "--json", "--dir", d))
        self.assertEqual(sj["judge_conflicts"], len(flagged))
        self.assertEqual(sj["engines"], ["zzglm", "zzgo"])
        self.assertEqual(sorted(sj["agent_engines"]), sorted(state["agents"]))


class Disqualify(TempDir):
    def setup_run(self, d, n=8):
        self.ok("init", "--agents", n, "--seed", "5", "--task", "t", "--dir", d)
        st = load(d)
        for aid, v in st["agents"].items():
            os.makedirs(os.path.dirname(v["solution"]), exist_ok=True)
            write(v["solution"], "solution by %s" % aid)
        return st

    def test_moves_the_file_and_records_the_reason(self):
        d = os.path.join(self.tmp, "dq")
        st = self.setup_run(d)
        src = st["agents"]["a003"]["solution"]
        self.ok("disqualify", "a03", "--reason", "plagiarised the baseline", "--dir", d)
        self.assertEqual(read(src), "NO OUTPUT\n")
        self.assertEqual(read(os.path.join(d, "disqualified", "a003.md")), "solution by a003")
        self.assertEqual(load(d)["disqualified"], [{"agent": "a003", "reason": "plagiarised the baseline"}])

    def drive(self, d):
        """Take a run from next to done through the CLI, faking every job output."""
        for _ in range(200):
            js = json.loads(self.ok("next", "--json", "--dir", d))
            step = js["step"]
            if step == "done":
                return
            if step in ("collect", "advance"):
                out = self.ok(step, "--json", "--dir", d) if step == "collect" else self.ok(step, "--dir", d)
                if step == "collect":
                    res = json.loads(out)
                    self.assertTrue(res["ok"], res)
                continue
            phase = js["phase"]
            self.ok("prompts", phase, "--dir", d)
            jobs = B.phase_jobs(load(d), phase)
            self.assertTrue(jobs, "phase %s has no jobs but next said to run it" % phase)
            for j in jobs:
                for p in j["outputs"]:
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                if phase == "spawn":
                    write(j["outputs"][0], "solution by %s" % j["agent"])
                elif phase == "attack":
                    write(j["outputs"][0], "ATTACK 1 [MINOR] too short\nWhere: line 1\nProblem: short.\n")
                elif phase == "defend":
                    write(j["outputs"][0], "ATTACK 1: CONCEDE.\n")
                    write(j["outputs"][1], "revised by %s" % j["agent"])
                elif phase == "judge":
                    a, b = j["a"], j["b"]
                    v = {"match": j["match"], "scores": {a: {k: 9 for k, _ in B.WEIGHTS},
                                                         b: {k: 4 for k, _ in B.WEIGHTS}},
                         "winner": a, "reason": "fake", "standing": {a: [], b: []}}
                    write(j["outputs"][0], json.dumps(v))
                elif phase == "final":
                    v = {"scores": {"X": {k: 8 for k, _ in B.WEIGHTS}, "Y": {k: 4 for k, _ in B.WEIGHTS}},
                         "winner": "X", "reason": "fake", "fixed": []}
                    write(j["outputs"][0], json.dumps(v))

    def fake_round_jobs(self, d):
        """Run prompts attack/defend/judge and fake every output they list."""
        for phase in ("attack", "defend", "judge"):
            self.ok("prompts", phase, "--dir", d)
            jobs = B.phase_jobs(load(d), phase)
            for j in jobs:
                for p in j["outputs"]:
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                if phase == "attack":
                    write(j["outputs"][0], "ATTACK 1 [MINOR] too short\n")
                elif phase == "defend":
                    write(j["outputs"][0], "ATTACK 1: CONCEDE.\n")
                    write(j["outputs"][1], "revised by %s" % j["agent"])
                else:
                    a, b = j["a"], j["b"]
                    v = {"match": j["match"], "scores": {a: {k: 9 for k, _ in B.WEIGHTS},
                                                         b: {k: 4 for k, _ in B.WEIGHTS}},
                         "winner": a, "reason": "fake", "standing": {a: [], b: []}}
                    write(j["outputs"][0], json.dumps(v))

    def test_disqualified_agent_gets_no_jobs_and_forfeits_round_1(self):
        d = os.path.join(self.tmp, "forfeit")
        st = self.setup_run(d)
        m0 = st["rounds"][0]["matches"][0]
        dq_agent, opp = m0["a"], m0["b"]
        self.ok("disqualify", dq_agent, "--reason", "cheated", "--dir", d)
        for phase in ("attack", "defend", "judge"):
            jobs = json.loads(self.ok("prompts", phase, "--json", "--dir", d))["jobs"]
            self.assertFalse([j for j in jobs if j.get("agent") == dq_agent],
                             "%s still lists a job for the disqualified agent" % phase)
        judge_jobs = json.loads(self.ok("prompts", "judge", "--json", "--dir", d))["jobs"]
        self.assertFalse([j for j in judge_jobs if j.get("match") == m0["id"]],
                         "the forfeited match still has a judge job")
        self.fake_round_jobs(d)
        res = json.loads(self.ok("collect", "--json", "--dir", d))
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["recorded"], 1, "the forfeit is recorded like a verdict")
        st = load(d)
        m = next(x for x in st["rounds"][0]["matches"] if dq_agent in (x["a"], x["b"]))
        self.assertEqual(m["winner"], opp, "the healthy opponent wins by forfeit")
        self.assertEqual(m["loser"], dq_agent)
        self.assertEqual(m["reason"], "disqualified")
        self.ok("advance", "--dir", d)
        st = load(d)
        self.assertFalse(st["agents"][dq_agent]["alive"])
        self.assertEqual(st["agents"][dq_agent]["eliminated_in"], 1)
        self.assertEqual(st["agents"][dq_agent]["eliminated_by"], opp)
        self.drive(d)
        st = load(d)
        alive = [a for a, v in st["agents"].items() if v["alive"]]
        self.assertEqual(alive, [st["champion"]], "exactly one champion")
        self.assertNotEqual(st["champion"], dq_agent)
        self.assertEqual(len(st["agents"]), 8)

    def test_disqualified_agent_never_keeps_the_bye(self):
        d = os.path.join(self.tmp, "bye")
        st = self.setup_run(d, n=7)
        rd = st["rounds"][0]
        self.assertIsNotNone(rd["bye"], "7 agents: round 1 has a bye")
        holder = rd["bye"]
        self.ok("disqualify", holder, "--reason", "cheated", "--dir", d)
        rd = load(d)["rounds"][0]
        self.assertNotEqual(rd["bye"], holder, "the bye must move to a real competitor")
        in_match = [x for m in rd["matches"] for x in (m["a"], m["b"])]
        self.assertIn(holder, in_match, "the disqualified agent forfeits inside a match instead")
        self.assertNotIn(rd["bye"], in_match, "the new bye holder is not also paired")
        for phase in ("attack", "defend", "judge"):
            jobs = json.loads(self.ok("prompts", phase, "--json", "--dir", d))["jobs"]
            self.assertFalse([j for j in jobs if j.get("agent") == holder],
                             "%s still lists a job for the disqualified bye holder" % phase)
        self.fake_round_jobs(d)
        res = json.loads(self.ok("collect", "--json", "--dir", d))
        self.assertTrue(res["ok"], res)
        self.ok("advance", "--dir", d)
        st = load(d)
        self.assertFalse(st["agents"][holder]["alive"])
        self.assertEqual(len(st["rounds"][-1]["alive"]), 4, "3 match winners plus the moved bye")
        self.drive(d)
        st = load(d)
        alive = [a for a, v in st["agents"].items() if v["alive"]]
        self.assertEqual(alive, [st["champion"]])
        self.assertNotEqual(st["champion"], holder)

    def test_both_sides_disqualified_are_both_eliminated(self):
        d = os.path.join(self.tmp, "both")
        st = self.setup_run(d, n=4)
        m0 = st["rounds"][0]["matches"][0]
        for aid in (m0["a"], m0["b"]):
            self.ok("disqualify", aid, "--reason", "cheated", "--dir", d)
        for phase in ("attack", "defend", "judge"):
            jobs = json.loads(self.ok("prompts", phase, "--json", "--dir", d))["jobs"]
            self.assertFalse([j for j in jobs if j.get("match") == m0["id"]],
                             "%s still lists a job for the all-disqualified match" % phase)
        self.fake_round_jobs(d)
        res = json.loads(self.ok("collect", "--json", "--dir", d))
        self.assertTrue(res["ok"], res)
        self.ok("advance", "--dir", d)
        st = load(d)
        dq = {e["agent"] for e in st["disqualified"]}
        self.assertFalse(st["agents"][m0["a"]]["alive"], "both disqualified sides are out")
        self.assertFalse(st["agents"][m0["b"]]["alive"], "both disqualified sides are out")
        for aid in (m0["a"], m0["b"]):
            self.assertEqual(st["agents"][aid]["eliminated_in"], 1,
                             "%s stays eliminated in the round it forfeited" % aid)
        for rd in st["rounds"][1:]:
            self.assertFalse(dq & set(rd["alive"]),
                             "round %d keeps a disqualified agent alive" % rd["n"])
            for m in rd["matches"]:
                self.assertFalse(dq & {m["a"], m["b"]},
                                 "round %d pairs a disqualified agent" % rd["n"])
        self.drive(d)
        st = load(d)
        alive = [a for a, v in st["agents"].items() if v["alive"]]
        self.assertEqual(alive, [st["champion"]], "exactly one champion")
        self.assertNotIn(st["champion"], dq, "the champion is not a disqualified agent")
        for aid in (m0["a"], m0["b"]):
            self.assertNotIn(aid, alive)
            self.assertEqual(st["agents"][aid]["eliminated_in"], 1,
                             "%s stays eliminated in the round it forfeited" % aid)

    def test_disqualified_pair_never_leaks_into_a_later_round(self):
        d = os.path.join(self.tmp, "both8")
        st = self.setup_run(d, n=8)
        m0 = st["rounds"][0]["matches"][0]
        for aid in (m0["a"], m0["b"]):
            self.ok("disqualify", aid, "--reason", "cheated", "--dir", d)
        self.fake_round_jobs(d)
        res = json.loads(self.ok("collect", "--json", "--dir", d))
        self.assertTrue(res["ok"], res)
        self.ok("advance", "--dir", d)
        st = load(d)
        dq = {e["agent"] for e in st["disqualified"]}
        rd2 = st["rounds"][1]
        self.assertEqual(len(rd2["alive"]), 3, "the 3 healthy match winners survive round 1")
        self.assertFalse(dq & set(rd2["alive"]), "round 2 keeps a disqualified agent alive")
        for m in rd2["matches"]:
            self.assertFalse(dq & {m["a"], m["b"]}, "round 2 pairs a disqualified agent")
        self.drive(d)
        st = load(d)
        alive = [a for a, v in st["agents"].items() if v["alive"]]
        self.assertEqual(alive, [st["champion"]], "exactly one champion")
        self.assertNotIn(st["champion"], dq, "the champion is not a disqualified agent")
        for aid in (m0["a"], m0["b"]):
            self.assertFalse(st["agents"][aid]["alive"])
            self.assertEqual(st["agents"][aid]["eliminated_in"], 1,
                             "%s stays eliminated in the round it forfeited" % aid)
        for rd in st["rounds"][1:]:
            self.assertFalse(dq & set(rd["alive"]),
                             "round %d keeps a disqualified agent alive" % rd["n"])
            for m in rd["matches"]:
                self.assertFalse(dq & {m["a"], m["b"]},
                                 "round %d pairs a disqualified agent" % rd["n"])

    def test_refuses_before_spawn_is_done(self):
        d = os.path.join(self.tmp, "early")
        self.ok("init", "--agents", "4", "--seed", "1", "--task", "t", "--dir", d)
        r = cli("disqualify", "a001", "--reason", "x", "--dir", d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("spawn is not finished", r.stdout + r.stderr)
        self.assertEqual(load(d)["disqualified"], [])

    def test_refuses_after_a_round1_verdict(self):
        d = os.path.join(self.tmp, "late")
        self.setup_run(d)
        st = load(d)
        m = st["rounds"][0]["matches"][0]
        path = B.verdict_out(d, 1, m["id"])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        v = {"scores": {m["a"]: {k: 9 for k, _ in B.WEIGHTS}, m["b"]: {k: 4 for k, _ in B.WEIGHTS}},
             "winner": m["a"], "reason": "fake"}
        write(path, json.dumps(v))
        r = cli("collect", "--dir", d)   # exit 1: other verdicts missing, but m1 is recorded
        self.assertEqual(r.returncode, 1)
        r = cli("disqualify", "a002", "--reason", "x", "--dir", d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("before any round-1 verdict", r.stdout + r.stderr)

    def test_refuses_unknown_duplicate_and_past_half(self):
        d = os.path.join(self.tmp, "half")
        self.setup_run(d, n=8)
        self.assertEqual(cli("disqualify", "a099", "--reason", "x", "--dir", d).returncode, 2)
        for aid in ("a001", "a002", "a003", "a004"):
            self.ok("disqualify", aid, "--reason", "x", "--dir", d)
        self.assertEqual(cli("disqualify", "a001", "--reason", "x", "--dir", d).returncode, 2)
        r = cli("disqualify", "a005", "--reason", "x", "--dir", d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("half", r.stdout + r.stderr)
        self.assertEqual(len(load(d)["disqualified"]), 4)


class Families(TempDir):
    """--families: two engine names can run one model family, and a judge from
    that family is not neutral. Engines a(fam g), b(fam g), c(fam z), d(fam y)."""

    def setUp(self):
        super().setUp()
        self.data = B.load_strategies()

    def fam_state(self, d, seed, judges=None):
        return B.new_state(4, seed, self.data, d, engines=["a", "b", "c", "d"],
                           judge_engines=judges, families={"a": "g", "b": "g", "c": "z", "d": "y"})

    def init_fam(self, d, seed=5, extra=()):
        self.ok("init", "--agents", 4, "--seed", seed, "--task", "t",
                "--engines", "a,b,c,d", "--families", "a=g,b=g,c=z,d=y", "--dir", d, *extra)
        return load(d)

    def test_families_are_stored_and_default_to_engine_names(self):
        st = self.init_fam(os.path.join(self.tmp, "m"))
        self.assertEqual(st["families"], {"a": "g", "b": "g", "c": "z", "d": "y"})
        d = os.path.join(self.tmp, "plain")
        self.ok("init", "--agents", "4", "--seed", "1", "--task", "t", "--engines", "a,b", "--dir", d)
        self.assertEqual(load(d)["families"], {}, "no --families: every engine is its own family")

    def test_family_flag_is_validated_like_the_other_fields(self):
        d = os.path.join(self.tmp, "v")
        for fams in ("a-g", "a=", "=g", "a=g,,b=h", "a=g,zz=h"):
            r = cli("init", "--agents", "4", "--seed", "1", "--task", "t", "--engines", "a,b,c,d",
                    "--families", fams, "--dir", d)
            self.assertEqual(r.returncode, 2, fams)

    def test_a_vs_c_is_never_judged_by_b(self):
        hit = None
        for seed in range(60):
            st = self.fam_state(os.path.join(self.tmp, "s%d" % seed), seed)
            for m in st["rounds"][0]["matches"]:
                fa = B.family_of(st, st["agents"][m["a"]]["engine"])
                fb = B.family_of(st, st["agents"][m["b"]]["engine"])
                self.assertFalse(m["judge_conflict"], m["id"])
                self.assertNotIn(B.family_of(st, m["judge_engine"]), (fa, fb), m["id"])
            m1 = st["rounds"][0]["matches"][0]
            if {st["agents"][m1["a"]]["engine"], st["agents"][m1["b"]]["engine"]} == {"a", "c"}:
                hit = m1
                break
        self.assertIsNotNone(hit, "no seed paired a(g) with c(z)")
        self.assertEqual(hit["judge_engine"], "d",
                         "a(g) vs c(z) has exactly one family-clean judge: d(y)")

    def test_only_same_family_judges_flags_and_counts_the_conflict(self):
        hit = None
        for seed in range(60):
            st = self.fam_state(os.path.join(self.tmp, "s%d" % seed), seed, judges=["a", "b"])
            for m in st["rounds"][0]["matches"]:
                if {st["agents"][m["a"]]["engine"], st["agents"][m["b"]]["engine"]} == {"a", "b"}:
                    hit = m
                    break
            if hit:
                break
        self.assertIsNotNone(hit, "no seed matched the two fam-g engines")
        self.assertTrue(hit["judge_conflict"], "both judges share a competitor's family")
        self.assertIn(hit["judge_engine"], ("a", "b"))
        self.assertEqual(B.judge_conflicts(st), 1)
        d = os.path.join(self.tmp, "cli")
        self.init_fam(d, extra=("--judge-engines", "a,b"))
        out = self.ok("status", "--dir", d)
        m = [x for rd in load(d)["rounds"] for x in rd["matches"]]
        self.assertEqual([x["judge_conflict"] for x in m].count(True), 1)
        self.assertIn("warning: 1 match(es) have a judge sharing a competitor's engine family", out)
        self.assertEqual(json.loads(self.ok("status", "--json", "--dir", d))["judge_conflicts"], 1)

    def test_final_check_avoids_the_champions_family(self):
        def run(tag, fam_g):
            st = B.new_state(6, 3, self.data, os.path.join(self.tmp, tag), has_baseline=True,
                             engines=["a", "b", "c"], judge_engines=["a", "c"],
                             families={"a": "g", "b": "g", "c": "z"})
            self.assertEqual(st["final_engine"], "a")
            champ = next(a for a, v in sorted(st["agents"].items())
                         if (v["engine"] in ("a", "b")) == fam_g)
            for aid, v in st["agents"].items():
                v["alive"] = aid == champ
            B.open_round(st, [champ])
            self.assertEqual(st["champion"], champ)
            return st
        self.assertEqual(run("f1", False)["final_engine"], "a",
                         "champion fam z: the fam-g final judge is already clean")
        self.assertEqual(run("f2", True)["final_engine"], "c",
                         "champion fam g: the final check moves to the fam-z judge")


class SkillDocs(unittest.TestCase):
    """The skill text must carry the ${CLAUDE_SKILL_DIR} fallback and the
    honest blind-judging limit."""

    TEXT = read(os.path.join(SKILL, "SKILL.md"))

    def test_skill_dir_fallback_is_documented_at_the_top_of_the_steps(self):
        head = self.TEXT[self.TEXT.index("1. **If env"):self.TEXT.index("3. **Size it.**")]
        flat = " ".join(head.split())
        self.assertIn("${CLAUDE_SKILL_DIR}` means the folder that contains this SKILL.md", flat)
        self.assertIn("if it was not filled in, use the absolute path of that folder", flat)

    def test_blind_judging_limit_is_stated_in_the_rules(self):
        rules = self.TEXT.split("## Rules for the orchestrator", 1)[1].split("## ", 1)[0]
        self.assertIn("blind at the brief level only", rules)
        for name in ("arena.json", "writers.json", "log file names"):
            self.assertIn(name, rules)

    def test_example_roster_documents_family(self):
        with open(os.path.join(SKILL, "engines.example.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertIn("family", doc["_comment"])


class RecursionGuard(TempDir):
    def test_init_refuses_inside_an_arena_job(self):
        d = os.path.join(self.tmp, "child")
        env = dict(os.environ, AUXLY_ARENA_CHILD="1")
        r = subprocess.run([sys.executable, BRACKET, "init", "--agents", "4", "--task", "t", "--dir", d],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stderr.strip(), "auxly-arena: refusing to start an arena inside an arena job")
        self.assertFalse(os.path.exists(d), "nothing is written")

    def test_unset_or_other_values_still_init(self):
        d = os.path.join(self.tmp, "ok")
        env = dict(os.environ, AUXLY_ARENA_CHILD="0")
        r = subprocess.run([sys.executable, BRACKET, "init", "--agents", "4", "--task", "t", "--dir", d],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)


class SafeTargets(TempDir):
    """Engines run inside the run dir and can swap any path there for a symlink
    between two bracket.py calls; every write refuses such a target instead of
    following it outside the run dir."""

    def setup(self, d, n=8, baseline=False):
        args = ["init", "--agents", n, "--seed", "5", "--task", "t", "--dir", d]
        if baseline:
            bf = os.path.join(self.tmp, "baseline.md")
            write(bf, "the rejected baseline answer\n")
            args += ["--baseline-file", bf]
        self.ok(*args)
        st = load(d)
        for aid, v in st["agents"].items():
            os.makedirs(os.path.dirname(v["solution"]), exist_ok=True)
            write(v["solution"], "solution by %s" % aid)
        return st

    def plant_outside(self, d, name):
        outside = os.path.join(self.tmp, "outside-" + name)
        os.makedirs(outside)
        os.symlink(outside, os.path.join(d, name))
        return outside

    def test_prompts_refuses_a_planted_prompts_dir(self):
        d = os.path.join(self.tmp, "pdir")
        self.setup(d)
        outside = self.plant_outside(d, "prompts")
        r = cli("prompts", "spawn", "--dir", d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(os.listdir(outside), [], "no prompt was written outside the run dir")

    def test_prompts_refuses_a_planted_output_dir(self):
        d = os.path.join(self.tmp, "odir")
        self.setup(d)
        shutil.rmtree(os.path.join(d, "r0"))       # make room for the planted symlink
        outside = self.plant_outside(d, "r0")
        r = cli("prompts", "spawn", "--dir", d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(os.listdir(outside), [], "nothing was created outside the run dir")

    def test_final_prompts_refuse_a_planted_final_dir(self):
        d = os.path.join(self.tmp, "fdir")
        st = self.setup(d, n=2, baseline=True)
        m = st["rounds"][0]["matches"][0]
        self.ok("record", m["id"], m["a"], "--reason", "x", "--dir", d)
        self.ok("advance", "--dir", d)
        self.assertTrue(load(d)["champion"], "the final check is pending")
        outside = self.plant_outside(d, "final")
        r = cli("prompts", "final", "--dir", d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(os.listdir(outside), [], "no blind copy left the run dir")

    def test_disqualify_refuses_a_planted_disqualified_dir(self):
        d = os.path.join(self.tmp, "dqdir")
        self.setup(d)
        outside = self.plant_outside(d, "disqualified")
        r = cli("disqualify", "a003", "--reason", "cheated", "--dir", d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(os.listdir(outside), [], "the solution stayed inside the run dir")
        self.assertEqual(load(d)["disqualified"], [], "nothing was recorded either")

    def test_disqualify_refuses_a_symlinked_solution(self):
        d = os.path.join(self.tmp, "dqsrc")
        st = self.setup(d)
        src = st["agents"]["a003"]["solution"]
        victim = os.path.join(self.tmp, "dq-victim.md")
        write(victim, "the planted outside file\n")
        os.remove(src)
        os.symlink(victim, src)
        r = cli("disqualify", "a003", "--reason", "cheated", "--dir", d)
        self.assertEqual(r.returncode, 2)
        # a symlinked solution is not a real output, so spawn counts as unfinished
        self.assertIn("spawn is not finished", r.stdout + r.stderr)
        self.assertEqual(read(victim), "the planted outside file\n", "never touched")
        self.assertEqual(load(d)["disqualified"], [])
        self.assertFalse(os.path.lexists(os.path.join(d, "disqualified", "a003.md")))

    def test_record_refuses_a_symlinked_arena_json(self):
        d = os.path.join(self.tmp, "sj")
        st = self.setup(d, n=4)
        m = st["rounds"][0]["matches"][0]
        copy = os.path.join(self.tmp, "arena-copy.json")
        shutil.copy(os.path.join(d, "arena.json"), copy)
        os.remove(os.path.join(d, "arena.json"))
        os.symlink(copy, os.path.join(d, "arena.json"))
        before = read(copy)
        r = cli("record", m["id"], m["a"], "--reason", "x", "--dir", d)
        self.assertEqual(r.returncode, 2, "the runner refuses to rewrite a control symlink")
        self.assertEqual(read(copy), before, "the outside copy was never rewritten")
        self.assertTrue(os.path.islink(os.path.join(d, "arena.json")), "it is left alone")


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
            B.read_output(self.run, p)
        self.assertEqual(calls, [], "os.fdopen owned the fd: read_output closed it again")
        self.sentinel_still_valid()

    def test_a_gated_refusal_still_closes_its_raw_fd_once(self):
        outside = os.path.join(self.tmp, "outside.md")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("hard-link secret\n")
        task = os.path.join(self.run, "task.md")
        os.link(outside, task)
        calls = self.count_closes()
        with self.assertRaises(B.ArenaError):
            B.read_output(self.run, task)
        self.assertEqual(len(calls), 1,
                         "the refused fd was never fdopen'd: closed once, no leak")
        self.sentinel_still_valid()


class InitWrites(TempDir):
    """init writes every file it creates through safe_target plus atomic_write:
    a symlink planted at a future file in an existing run dir is refused, never
    followed; on the clean path the same write is a whole-file replace."""

    def init(self, d):
        env = dict(os.environ, AUXLY_ARENA_CHILD="")
        return subprocess.run([sys.executable, BRACKET, "init", "--agents", "2",
                               "--seed", "1", "--task", "t", "--dir", d],
                              capture_output=True, text=True, env=env)

    def test_a_planted_task_md_is_refused_never_followed_then_replaced(self):
        d = os.path.join(self.tmp, "pre")
        os.makedirs(d)                             # an existing, empty run dir
        victim = os.path.join(self.tmp, "task-victim.md")
        write(victim, "SENTINEL\n")
        os.symlink(victim, os.path.join(d, "task.md"))
        r = self.init(d)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(read(victim), "SENTINEL\n", "never wrote through the planted link")
        self.assertTrue(os.path.islink(os.path.join(d, "task.md")), "the link was left alone")
        os.remove(os.path.join(d, "task.md"))
        r2 = self.init(d)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertFalse(os.path.islink(os.path.join(d, "task.md")))
        self.assertEqual(read(os.path.join(d, "task.md")), "t\n", "task.md written in whole")
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "..", "rubric.md"), encoding="utf-8") as fh:
            self.assertEqual(read(os.path.join(d, "rubric.md")), fh.read(),
                             "the rubric copy is byte for byte the skill's rubric")


class PinnedStateDir(TempDir):
    """arena.json carries the run dir it belongs to in "dir". It is
    engine-editable, so load_state fails closed unless that name really is the
    run dir the file was loaded from: a moved or forged state can never
    repoint the commands (and their containment checks) somewhere else."""

    def test_next_prompts_collect_refuse_an_edited_dir(self):
        d = os.path.join(self.tmp, "pin")
        self.ok("init", "--agents", 2, "--seed", "1", "--task", "t", "--dir", d)
        outside = os.path.join(self.tmp, "outside-run")
        os.makedirs(outside)
        # a decoy complete enough that prompts would really write its briefs
        # there if the edited "dir" were followed
        for name in ("task.md", "baseline.md", "rubric.md"):
            if os.path.exists(os.path.join(d, name)):
                shutil.copy(os.path.join(d, name), os.path.join(outside, name))
        keep = sorted(os.listdir(outside))
        st = load(d)
        st["dir"] = outside
        write(os.path.join(d, "arena.json"), json.dumps(st, indent=1) + "\n")
        for sub in (["next"], ["next", "--json"], ["prompts", "spawn"], ["collect"]):
            r = cli(*sub, "--dir", d)
            self.assertEqual(r.returncode, 2, "%s: %s%s" % (sub, r.stdout, r.stderr))
            self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(sorted(os.listdir(outside)), keep,
                         "the outside path got no new files or dirs")

    def test_an_honest_dir_still_loads_and_is_the_verified_dir(self):
        d = os.path.join(self.tmp, "honest")
        self.ok("init", "--agents", 2, "--seed", "1", "--task", "t", "--dir", d)
        st = B.load_state(B.build_parser().parse_args(["next", "--dir", d]))
        self.assertEqual(st["dir"], os.path.realpath(d),
                         "load_state hands every later check the verified dir")

    def test_a_non_object_state_is_refused(self):
        d = os.path.join(self.tmp, "list")
        self.ok("init", "--agents", 2, "--seed", "1", "--task", "t", "--dir", d)
        write(os.path.join(d, "arena.json"), "[1, 2]\n")
        r = cli("next", "--dir", d)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)


class MissingDirs(TempDir):
    """prompts vets the dirs its jobs write into; the vet must also create the
    dir itself (safe_target only makes the parent), so plain bracket.py use
    without the runner still leaves scratch/<aid>/ and every round dir behind."""

    def test_prompts_creates_scratch_and_round_dirs(self):
        d = os.path.join(self.tmp, "dirs")
        self.ok("init", "--agents", 4, "--seed", 1, "--task", "t", "--dir", d)
        self.ok("prompts", "spawn", "--dir", d)
        st = load(d)
        for aid in st["agents"]:
            self.assertTrue(os.path.isdir(os.path.join(d, "scratch", aid)),
                            "prompts spawn did not create scratch/%s/" % aid)
        self.assertTrue(os.path.isdir(os.path.join(d, "r0")), "the spawn round dir is missing")
        self.ok("prompts", "attack", "--dir", d)
        self.assertTrue(os.path.isdir(os.path.join(d, "r1")), "the attack round dir is missing")


class LatestPointer(TempDir):
    """.arena/LATEST is a runner write target: init refuses a symlink there
    and writes the pointer with atomic_write, so a planted link is swapped out
    whole and the file it points at is never touched."""

    def test_init_refuses_a_symlinked_latest_and_never_touches_it(self):
        proj = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(proj, ".arena"))
        victim = os.path.join(self.tmp, "latest-victim.txt")
        write(victim, "do not touch\n")
        os.symlink(victim, os.path.join(proj, ".arena", "LATEST"))
        task = os.path.join(self.tmp, "task.md")
        write(task, "t")
        env = dict(os.environ, AUXLY_ARENA_CHILD="")
        r = subprocess.run([sys.executable, BRACKET, "init", "--seed", "1",
                            "--task-file", task],
                           capture_output=True, text=True, cwd=proj, env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing", r.stdout + r.stderr)
        self.assertEqual(read(victim), "do not touch\n", "the linked file was never touched")

    def test_init_writes_latest_as_a_whole_file(self):
        proj = os.path.join(self.tmp, "proj2")
        os.makedirs(os.path.join(proj, ".arena"))
        task = os.path.join(self.tmp, "task2.md")
        write(task, "t")
        env = dict(os.environ, AUXLY_ARENA_CHILD="")
        r = subprocess.run([sys.executable, BRACKET, "init", "--seed", "1",
                            "--task-file", task],
                           capture_output=True, text=True, cwd=proj, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        latest = os.path.join(proj, ".arena", "LATEST")
        self.assertFalse(os.path.islink(latest), "LATEST is a real file")
        d = read(latest).strip()
        self.assertTrue(os.path.isfile(os.path.join(d, "arena.json")), "it names the new run")


class StrictLatest(TempDir):
    """bracket.py uses the one strict LATEST resolver: without --dir it accepts
    only a lone regular .arena/LATEST naming a real directory strictly inside
    .arena (never a symlinked LATEST, never .arena itself, never a run outside,
    never a symlinked run inside) and returns the resolved realpath."""

    class Args:
        dir = None

    def seeded(self, name):
        proj = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(proj, ".arena"))
        task = os.path.join(self.tmp, name + "-task.md")
        write(task, "t")
        env = dict(os.environ, AUXLY_ARENA_CHILD="")
        r = subprocess.run([sys.executable, BRACKET, "init", "--seed", "1",
                            "--task-file", task, "--agents", "2"],
                           capture_output=True, text=True, cwd=proj, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return proj, read(os.path.join(proj, ".arena", "LATEST")).strip()

    def cwd(self, proj):
        old = os.getcwd()
        os.chdir(proj)
        self.addCleanup(os.chdir, old)

    def test_run_dir_from_refuses_a_symlinked_latest(self):
        proj, run = self.seeded("s1")
        latest = os.path.join(proj, ".arena", "LATEST")
        os.remove(latest)
        os.symlink(os.path.join(run, "arena.json"), latest)
        self.cwd(proj)
        with self.assertRaises(B.ArenaError):
            B.run_dir_from(self.Args())

    def test_run_dir_from_refuses_latest_naming_the_arena_itself(self):
        proj, _ = self.seeded("s2")
        write(os.path.join(proj, ".arena", "LATEST"), os.path.join(proj, ".arena") + "\n")
        self.cwd(proj)
        with self.assertRaises(B.ArenaError):
            B.run_dir_from(self.Args())

    def test_run_dir_from_refuses_a_run_outside_the_arena(self):
        proj, _ = self.seeded("s3")
        decoy = os.path.join(self.tmp, "decoy-run")
        os.makedirs(decoy)
        write(os.path.join(decoy, "arena.json"), "{}\n")
        write(os.path.join(proj, ".arena", "LATEST"), decoy + "\n")
        self.cwd(proj)
        with self.assertRaises(B.ArenaError):
            B.run_dir_from(self.Args())

    def test_run_dir_from_refuses_a_symlinked_run_inside_the_arena(self):
        proj, run = self.seeded("s4")
        link = os.path.join(proj, ".arena", "run-link")
        os.symlink(run, link)
        write(os.path.join(proj, ".arena", "LATEST"), link + "\n")
        self.cwd(proj)
        with self.assertRaises(B.ArenaError):
            B.run_dir_from(self.Args())

    def test_run_dir_from_returns_the_resolved_realpath(self):
        proj, run = self.seeded("s5")
        self.cwd(proj)
        self.assertEqual(B.run_dir_from(self.Args()), os.path.realpath(run))

    def test_run_dir_from_refuses_latest_naming_a_symlink_with_a_trailing_slash(self):
        proj, run = self.seeded("s7")
        link = os.path.join(proj, ".arena", "run-link")
        os.symlink(run, link)
        write(os.path.join(proj, ".arena", "LATEST"), link + os.sep + "\n")
        self.cwd(proj)
        with self.assertRaises(B.ArenaError):
            B.run_dir_from(self.Args())

    def test_resolve_latest_fstats_the_opened_fd(self):
        proj, run = self.seeded("s8")
        latest = os.path.join(proj, ".arena", "LATEST")
        decoy = os.path.join(self.tmp, "latest-decoy.txt")
        write(decoy, run + "\n")                   # lone: what the gate expects to see
        twin = os.path.join(self.tmp, "latest-twin.txt")
        write(twin, run + "\n")
        os.remove(latest)
        os.link(twin, latest)                      # nlink 2: a planted hard link
        self.cwd(proj)
        real_lstat = os.lstat

        def lying_lstat(p, *a, **k):
            # the race: the pre-open gate sees an honest lone regular file,
            # while the path that gets opened is the hard link
            if os.path.abspath(p) == os.path.abspath(latest):
                return real_lstat(decoy)
            return real_lstat(p, *a, **k)

        os.lstat = lying_lstat
        self.addCleanup(setattr, os, "lstat", real_lstat)
        with self.assertRaises(B.ArenaError):
            B.resolve_latest()

    def test_winner_without_dir_refuses_a_forged_latest(self):
        proj, run = self.seeded("s6")
        latest = os.path.join(proj, ".arena", "LATEST")

        def forge(text):
            if os.path.islink(latest):        # never write through a planted link
                os.remove(latest)
            write(latest, text + "\n")

        forgeries = []
        # LATEST itself as a symlink
        os.remove(latest)
        os.symlink(os.path.join(run, "arena.json"), latest)
        forgeries.append("symlinked latest")
        # LATEST naming .arena itself
        forge(os.path.join(proj, ".arena"))
        forgeries.append("latest names .arena")
        # LATEST naming a run outside .arena
        forge(self.tmp)
        forgeries.append("latest names a run outside")
        # LATEST naming a symlink inside .arena that points at the real run
        link = os.path.join(proj, ".arena", "run-link")
        os.symlink(run, link)
        forge(link)
        forgeries.append("latest names a symlinked run")
        for what in forgeries:
            r = subprocess.run([sys.executable, BRACKET, "winner"], capture_output=True,
                               text=True, cwd=proj, env=dict(os.environ, AUXLY_ARENA_CHILD=""))
            self.assertEqual(r.returncode, 2, "%s: %s%s" % (what, r.stdout, r.stderr))
        # and the honest pointer still works without --dir: it reads the real
        # run's state and reports no winner yet (rc 1), not a refusal (rc 2)
        forge(run)
        r = subprocess.run([sys.executable, BRACKET, "winner"], capture_output=True,
                           text=True, cwd=proj, env=dict(os.environ, AUXLY_ARENA_CHILD=""))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no winner yet", r.stdout + r.stderr)


class EliminatedCounts(TempDir):
    """Eliminated counts reflect who is actually out: a both-sides forfeit is
    2 eliminated, and status_rows agrees with the status totals."""

    def test_both_sides_forfeit_round_reports_two_eliminated(self):
        d = os.path.join(self.tmp, "both2")
        self.ok("init", "--agents", "2", "--seed", "5", "--task", "t", "--dir", d)
        st = load(d)
        for aid, v in st["agents"].items():
            os.makedirs(os.path.dirname(v["solution"]), exist_ok=True)
            write(v["solution"], "solution by %s" % aid)
        m = st["rounds"][0]["matches"][0]
        st["disqualified"] = [{"agent": m["a"], "reason": "cheated"},
                              {"agent": m["b"], "reason": "cheated"}]
        st["rounds"][0]["matches"][0].update(winner=m["a"], loser=m["b"],
                                             reason="disqualified", source="forfeit")
        with open(os.path.join(d, "arena.json"), "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        out = self.ok("advance", "--dir", d)
        self.assertIn("0 through, 2 eliminated", out, "both sides are out, not just 1")
        rows = B.status_rows(load(d))
        self.assertEqual(rows[0]["eliminated"], 2)
        sj = json.loads(self.ok("status", "--json", "--dir", d))
        self.assertEqual(sj["alive"], 0)
        self.assertEqual(sj["eliminated"], 2)
        self.assertEqual(sum(r["eliminated"] for r in sj["rounds"]), 2,
                         "status_rows agrees with the status total")

    def test_advance_reports_real_eliminated_count(self):
        d = os.path.join(self.tmp, "count")
        self.ok("init", "--agents", "4", "--seed", "5", "--task", "t", "--dir", d)
        st = load(d)
        for aid, v in st["agents"].items():
            os.makedirs(os.path.dirname(v["solution"]), exist_ok=True)
            write(v["solution"], "solution by %s" % aid)
        m0 = st["rounds"][0]["matches"][0]
        for aid in (m0["a"], m0["b"]):
            self.ok("disqualify", aid, "--reason", "cheated", "--dir", d)
        for phase in ("attack", "defend", "judge"):
            self.ok("prompts", phase, "--dir", d)
            for j in B.phase_jobs(load(d), phase):
                os.makedirs(os.path.dirname(j["outputs"][0]), exist_ok=True)
                if phase == "attack":
                    write(j["outputs"][0], "ATTACK 1 [MINOR] x\n")
                elif phase == "defend":
                    write(j["outputs"][0], "ATTACK 1: CONCEDE.\n")
                    write(j["outputs"][1], "revised by %s" % j["agent"])
                else:
                    a, b = j["a"], j["b"]
                    v = {"match": j["match"], "scores": {a: {k: 9 for k, _ in B.WEIGHTS},
                                                         b: {k: 4 for k, _ in B.WEIGHTS}},
                         "winner": a, "reason": "fake", "standing": {a: [], b: []}}
                    write(j["outputs"][0], json.dumps(v))
        self.ok("collect", "--dir", d)
        out = self.ok("advance", "--dir", d)
        self.assertIn("1 through, 3 eliminated", out,
                      "2 from the all-disqualified match plus 1 beaten loser")
        sj = json.loads(self.ok("status", "--json", "--dir", d))
        self.assertEqual(sj["rounds"][0]["eliminated"], 3)
        self.assertEqual(sj["eliminated"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
