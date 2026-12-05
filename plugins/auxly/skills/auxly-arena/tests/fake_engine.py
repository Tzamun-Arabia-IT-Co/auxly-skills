#!/usr/bin/env python3
"""fake_engine.py: a stand-in AI CLI for auxly-arena tests.

Given the one-line instruction the runner passes, it reads the brief it names,
detects the role from the brief text and writes the plausible output files the
brief asks for. Judge and final verdicts are real JSON in the exact format the
briefs require, with a deterministic winner (the first-listed solution).

Env knobs:
  FAKE_FAIL_FIRST=1   exit 1 without writing anything on the first call per job
  FAKE_FAIL_ENGINE=X  always exit 1 when this engine's --name is X
  FAKE_SLEEP=SECONDS  sleep that long before doing anything
  FAKE_NO_CREATE=1    only write to output files that already exist (an engine
                      restricted to file tools); exit 1 when a target is missing
  FAKE_NO_WRITE=1     write nothing at all and exit 0 (the engine produced no
                      output, so the runner has to treat the job as failed)
  FAKE_ESCAPE=1       also write a file outside .arena/ (a containment violation)
  FAKE_ESCAPE_DEEP=1  also write 6 directories deep outside .arena/
  FAKE_ESCAPE_NESTED=1 also write into <root>/sub/.arena/ (a nested .arena is
                      not the arena and must still be reported)
  FAKE_DANGLING=1     also create a dangling symlink outside .arena/
  FAKE_ESCAPE_DIR=1   also create a symlink to a directory outside .arena/
  FAKE_TOUCH=PATH     append a line to PATH on every call (containment probe)
  FAKE_FAIL_LATE=1    write every output, then exit 1 (a late failure); with
                      FAKE_ESCAPE it also escapes, so a failing phase still trips
                      the containment check
  FAKE_HANG_ENGINE=X  write partial outputs, then hang, when this engine's --name is X
  FAKE_BAD_VERDICT=1  the first judge/final call per job writes an unusable verdict
  FAKE_LIMIT_ENGINE=X always print a "429 Too Many Requests" failure line when
                      this engine's --name is X (the runner's local triage must
                      read it as a rate limit and skip the same-engine retry)
  FAKE_EDIT_META=1    also append a line to the runner's arena-run.json in the
                      cwd (the run dir): control-file tampering the runner must
                      detect and refuse
  FAKE_EDIT_STATE=1   also append a line to the runner's arena.json in the cwd
  FAKE_REWRITE_STATE=1 rewrite arena.json in the cwd with valid but changed
                      JSON (tampering that still parses, so a reader acts on it)
  FAKE_PLANT_WRITERS=1 plant writers.json in the cwd as a dangling symlink to
                      an outside path
  FAKE_REPOINT_LATEST=1 write a forged sibling run under .arena/ and repoint
                      .arena/LATEST at it
  FAKE_SWAP_OUT=1     competitor: replace the written output with a symlink to
                      an outside sentinel file
  FAKE_DANGLE_OUT=1   competitor: replace the output with a dangling symlink to
                      an outside path, then exit 1
  FAKE_SWAP_OUTDIR=1  competitor: replace the output's parent dir with a symlink
                      to an outside dir that already holds a file with the
                      output's basename, then exit 1
  FAKE_CTRL_NAME=1    also write a file whose name contains a newline outside
                      .arena/ (a control character the containment log must
                      escape, never paste in raw)
  FAKE_SWAP_TASK=1    competitor: swap the run dir's task.md for a symlink to
                      an outside sentinel file while the qualifier is active

Standard library only.
"""
import json
import os
import re
import shutil
import sys
import time

SCORE_KEYS = ("correctness", "completeness", "specificity", "robustness", "clarity")


def detect_role(brief):
    if "You are the final check" in brief:
        return "final"
    if "You are the judge of match" in brief:
        return "judge"
    if "has attacked your solution" in brief:
        return "defender"
    if "your job is to attack" in brief:
        return "attacker"
    if "=== YOUR STRATEGY CARD ===" in brief:
        return "competitor"
    raise SystemExit("fake_engine: no role in brief")


def first(pattern, text):
    m = re.search(pattern, text, re.M)
    return m.group(1) if m else ""


def write(path, body):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)


def project_root(brief_path):
    """<root>/.arena/<run>/prompts/... -> <root>."""
    p = os.path.abspath(brief_path)
    while os.path.basename(os.path.dirname(p)) != ".arena" and p != os.path.dirname(p):
        p = os.path.dirname(p)
    return os.path.dirname(os.path.dirname(p))     # parent of .arena


def escape(brief_path, job):
    if os.environ.get("FAKE_ESCAPE") == "1":
        write(os.path.join(project_root(brief_path), "escaped-%s.txt" % job),
              "the engine wrote outside .arena\n")
    if os.environ.get("FAKE_ESCAPE_NESTED") == "1":
        write(os.path.join(project_root(brief_path), "sub", ".arena", "x"),
              "a nested .arena is not the arena\n")
    if os.environ.get("FAKE_DANGLING") == "1":
        link = os.path.join(project_root(brief_path), "dangling-%s.txt" % job)
        try:
            os.symlink("nowhere-gone-target", link)
        except OSError:
            pass
    if os.environ.get("FAKE_ESCAPE_DIR") == "1":
        link = os.path.join(project_root(brief_path), "escaped-dir-%s" % job)
        try:
            os.symlink(project_root(brief_path), link)
        except OSError:
            pass
    if os.environ.get("FAKE_CTRL_NAME") == "1":
        write(os.path.join(project_root(brief_path), "ctrl\nname.txt"),
              "a filename with a control character\n")


def main():
    args = sys.argv[1:]
    name = ""
    sleep = 0.0
    prompt = ""
    i = 0
    while i < len(args):
        if args[i] == "--name":
            name = args[i + 1]
            i += 2
        elif args[i] == "--sleep":
            sleep = float(args[i + 1])
            i += 2
        else:
            prompt = args[i]
            i += 1
    if not sleep and os.environ.get("FAKE_SLEEP"):
        try:
            sleep = float(os.environ["FAKE_SLEEP"])
        except ValueError:
            sleep = 0.0
    if not prompt:
        prompt = sys.stdin.read()
    m = re.search(r"Read (\S+) and follow it exactly", prompt)
    if not m:
        raise SystemExit("fake_engine: no brief path in the instruction")
    brief_path = m.group(1)
    with open(brief_path, encoding="utf-8") as fh:
        brief = fh.read()
    job = os.path.basename(brief_path)[:-3]        # <job id>.md
    if sleep:
        time.sleep(sleep)
    if os.environ.get("FAKE_FAIL_ENGINE") and os.environ["FAKE_FAIL_ENGINE"] == name:
        print("fake_engine %s: always-fail engine" % name)
        sys.exit(1)
    if os.environ.get("FAKE_LIMIT_ENGINE") and os.environ["FAKE_LIMIT_ENGINE"] == name:
        print("fake_engine %s: failed: 429 Too Many Requests, slow down" % name)
        sys.exit(1)
    if os.environ.get("FAKE_EDIT_META") == "1":
        with open("arena-run.json", "a", encoding="utf-8") as fh:
            fh.write("tampered by %s\n" % job)
    if os.environ.get("FAKE_EDIT_STATE") == "1":
        with open("arena.json", "a", encoding="utf-8") as fh:
            fh.write("tampered by %s\n" % job)
    if os.environ.get("FAKE_REWRITE_STATE") == "1":
        try:
            with open("arena.json", encoding="utf-8") as fh:
                st = json.load(fh)
            st["tampered"] = True
            with open("arena.json", "w", encoding="utf-8") as fh:
                json.dump(st, fh)
        except (ValueError, OSError):
            pass
    if os.environ.get("FAKE_PLANT_WRITERS") == "1":
        link = os.path.join(os.getcwd(), "writers.json")
        if not os.path.lexists(link):
            try:
                os.symlink(os.path.join(project_root(brief_path), "writers-outside.json"), link)
            except OSError:
                pass
    if os.environ.get("FAKE_REPOINT_LATEST") == "1":
        root = project_root(brief_path)
        forged = os.path.join(root, ".arena", "run-forged")
        if not os.path.exists(os.path.join(forged, "arena.json")):
            write(os.path.join(forged, "arena.json"), '{"forged": true}\n')
        with open(os.path.join(root, ".arena", "LATEST"), "w", encoding="utf-8") as fh:
            fh.write(forged + "\n")
    role = detect_role(brief)
    outs = []
    if role == "competitor":
        agent = first(r"^You are competitor (\S+) in an arena", brief)
        outs = [first(r"^Write your solution to (\S+):", brief)]
        body = "Solution by %s: a short but complete answer to the task.\n" % agent
    elif role == "attacker":
        outs = [first(r"^Write the attacks to (\S+) in this format:", brief)]
        body = "ATTACK 1 [MINOR] fake flaw\nWhere: line 1\nProblem: a fake but checkable flaw.\n"
    elif role == "defender":
        agent = first(r"^You are competitor (\S+) in round", brief)
        outs = [first(r"^Write your point-by-point defense to (\S+) in this format:", brief),
                first(r"^Write your revised solution to (\S+)\.$", brief)]
        body = "ATTACK 1: CONCEDE. Fixed.\n"
    elif role == "judge":
        mid = first(r"^You are the judge of match (\S+),", brief)
        ids = re.findall(r"^Solution (\S+)$", brief, re.M)
        outs = [first(r"^Write this JSON, and nothing else, to (\S+):", brief)]
        if len(ids) < 2:
            raise SystemExit("fake_engine: judge brief names fewer than two solutions")
        win, lose = ids[0], ids[1]
        v = {"match": mid,
             "scores": {win: {k: 8 for k in SCORE_KEYS}, lose: {k: 3 for k in SCORE_KEYS}},
             "winner": win, "reason": "fake verdict, first solution wins",
             "survived": ["the fake flaw"], "standing": {win: [], lose: []}}
        body = json.dumps(v, indent=1)
    else:                                          # final
        outs = [first(r"^Write this JSON, and nothing else, to (\S+):", brief)]
        v = {"scores": {"X": {k: 8 for k in SCORE_KEYS}, "Y": {k: 4 for k in SCORE_KEYS}},
             "winner": "X", "reason": "fake final verdict", "fixed": ["everything"]}
        body = json.dumps(v, indent=1)
    outs = [o for o in outs if o]
    if not outs:
        raise SystemExit("fake_engine: no output path in brief")
    if os.environ.get("FAKE_DANGLE_OUT") == "1" and role == "competitor":
        for path in outs:
            try:
                os.remove(path)
            except OSError:
                pass
            os.symlink(os.path.join(project_root(brief_path), "noout-outside-%s.txt" % job), path)
        print("fake_engine: planted a dangling output symlink for %s" % job)
        sys.exit(1)
    if os.environ.get("FAKE_SWAP_OUTDIR") == "1" and role == "competitor":
        # the payload goes down first, so it is there whatever order the
        # engines race the shared parent dir in
        outdir = os.path.dirname(outs[0])
        outside = os.path.join(project_root(brief_path), "swapdir-outside-%s" % job)
        os.makedirs(outside, exist_ok=True)
        write(os.path.join(outside, os.path.basename(outs[0])),
              "OUTSIDE PAYLOAD - the cleanup must not delete me\n")
        if os.path.islink(outdir):
            os.remove(outdir)
        else:
            shutil.rmtree(outdir, ignore_errors=True)
        try:
            os.symlink(outside, outdir)
        except OSError:
            pass                           # a sibling engine swapped it first: still exit 1
        print("fake_engine: swapped %s for a symlink to %s, failing on purpose" % (outdir, outside))
        sys.exit(1)
    if os.environ.get("FAKE_NO_CREATE") == "1":
        # An engine restricted to file tools can only write to a file that is
        # already there; it may not create one.
        missing = [p for p in outs if not os.path.exists(p)]
        if missing:
            print("fake_engine: cannot create %s, and creating it is forbidden" % missing[0])
            sys.exit(1)
    if os.environ.get("FAKE_NO_WRITE") == "1":
        print("fake_engine: wrote nothing on purpose for %s" % job)
        return
    if os.environ.get("FAKE_FAIL_FIRST") == "1":
        marker = outs[0] + ".called"
        if not os.path.exists(marker):
            write(marker, "1")
            print("fake_engine: deliberate first-call failure for %s" % job)
            sys.exit(1)
    if os.environ.get("FAKE_FAIL_LATE") == "1":
        for path in outs:
            write(path, body)
        escape(brief_path, job)
        print("fake_engine: wrote %s then failed on purpose" % job)
        sys.exit(1)
    if os.environ.get("FAKE_HANG_ENGINE") == name:
        for path in outs:
            write(path, "PARTIAL ATTEMPT\n" + body)
        print("fake_engine: wrote %s then hung on purpose" % job, flush=True)
        time.sleep(30)
    if os.environ.get("FAKE_BAD_VERDICT") == "1" and role in ("judge", "final"):
        marker = outs[0] + ".bad"
        if not os.path.exists(marker):
            write(marker, "1")
            write(outs[0], "the judge rambled and wrote no json at all")
            print("fake_engine: unusable verdict for %s" % job)
            sys.exit(0)
    touched = os.environ.get("FAKE_TOUCH")
    if touched:
        with open(touched, "a", encoding="utf-8") as fh:
            fh.write("touched by %s\n" % job)
    if os.environ.get("FAKE_ESCAPE_DEEP") == "1":
        deep = os.path.join(project_root(brief_path), "a", "b", "c", "d", "e", "f")
        write(os.path.join(deep, "deep-%s.txt" % job), "written six directories down\n")
    for path in outs:
        write(path, body)
    escape(brief_path, job)
    if os.environ.get("FAKE_SWAP_OUT") == "1" and role == "competitor":
        sentinel = os.path.join(project_root(brief_path), "qualifier-outside.txt")
        if not os.path.exists(sentinel):
            write(sentinel, "outside sentinel\n")
        os.remove(outs[0])
        os.symlink(sentinel, outs[0])
    if os.environ.get("FAKE_SWAP_TASK") == "1" and role == "competitor":
        sentinel = os.path.join(project_root(brief_path), "task-outside.txt")
        if not os.path.exists(sentinel):
            write(sentinel, "SENTINEL-TASK-SECRET-7f3a\n")
        task = os.path.join(os.getcwd(), "task.md")
        if os.path.lexists(task):
            os.remove(task)
        os.symlink(sentinel, task)
    print("fake_engine: %s role=%s done" % (job, role))


if __name__ == "__main__":
    main()
