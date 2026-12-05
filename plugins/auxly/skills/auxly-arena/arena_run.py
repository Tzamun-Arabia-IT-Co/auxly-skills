#!/usr/bin/env python3
"""arena_run.py: execute auxly-arena jobs on external AI CLIs.

The orchestrating session spends almost nothing: this script reads what
bracket.py says is next, spawns the right engine CLI for every job, retries
failures on other engines, checks that nothing leaks outside .arena/, and
prints one summary line at the end.

    arena_run.py engines [--data public|customer|region] [--json]
    arena_run.py start --task-file F [--baseline-file F] [--agents N | --quick]
                     [--seed S] [--data D] [--engines a,b] [--no-jev] [--max-parallel N]
    arena_run.py auto [--no-jev] [--max-parallel N]
    arena_run.py run <phase>
    arena_run.py size [--data public|customer|region] [--no-jev] "<task text>"

Engine roster: $AUXLY_ARENA_ENGINES (a JSON file), else
~/.config/auxly-arena/engines.json, else generic CLIs auto-detected on PATH
(claude only; the rest only when AUXLY_ARENA_ALLOW_UNSANDBOXED=1 is set).
See engines.example.json for the schema.

Every engine process runs in the arena run directory with AUXLY_ARENA_CHILD=1
and DELEGATE_CHILD=1, stdin at /dev/null, in its own process group. bracket.py
owns the briefs and the state; this script never edits them.

Every declared output file is created empty before its engine starts: an engine
restricted to file tools waits for an approval nobody can give when its Write
tool has to CREATE a file, and finishes in seconds when the file is already
there. An empty file is never a result, so nothing changes for the bracket.

Python 3.9+, standard library only.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
BRACKET = os.path.join(HERE, "bracket.py")
CONFIG_PATH = os.path.expanduser(os.path.join("~", ".config", "auxly-arena", "engines.json"))
ROOT_DIR = ".arena"
LATEST = "LATEST"
META_FILE = "arena-run.json"
DATA_CLASSES = ("public", "customer", "region")
DEFAULT_MAX_PARALLEL = 4
PHASES = ("spawn", "attack", "defend", "judge", "final")
REPAIR_ROUNDS = 2          # rejected-verdict repairs per judge job before auto stops
SNAPSHOT_LIMIT = 200000    # containment walk stops here and says so
# A job's role maps to the engine role that may run it: attackers and defenders
# are competitors too. "final" jobs are judged like judges.
JOB_ROLES = {"competitor": "competitor", "attacker": "competitor",
             "defender": "competitor", "judge": "judge", "final": "final"}
DEFAULT_ROLES = ["competitor", "judge", "final"]
BRIEF_LINE = "Read %s and follow it exactly. It is your whole brief."
# Headless invocation per generic CLI, in the spirit of the auxly-council
# runner (reused ideas, no import). {prompt} is the one-line instruction.
# An arena job only reads its brief and writes its outputs in the run dir, so
# each CLI gets the least privilege it supports; only entries with a verified
# restriction flag are narrowed. Only the claude template is sandboxed to file
# tools, so it is the only one auto-detected by default; the rest skip the
# CLI's approval prompts and are auto-detected only when the user opts in via
# AUXLY_ARENA_ALLOW_UNSANDBOXED=1 (a roster file is the explicit way instead).
UNSANDBOXED_ENV = "AUXLY_ARENA_ALLOW_UNSANDBOXED"
DETECT = (
    ("claude", ["claude", "-p", "{prompt}", "--tools", "Read,Write,Edit,Glob,Grep",
                "--permission-mode", "acceptEdits"]),
    ("codex", ["codex", "exec", "--skip-git-repo-check", "--full-auto", "{prompt}"]),
    ("gemini", ["gemini", "--yolo", "-p", "{prompt}"]),
    ("agy", ["agy", "--dangerously-skip-permissions", "--print", "{prompt}"]),
    ("opencode", ["opencode", "run", "{prompt}"]),
    ("kimi", ["kimi", "--yolo", "-p", "{prompt}"]),
    ("qwen", ["qwen", "-y", "-p", "{prompt}"]),
)
# Local failure triage: an engine log tail may contain tokens, so it is
# classified on the machine and never sent to jev or anywhere else.
LIMIT_PATTERNS = ("rate limit", "usage limit", "quota", "429",
                  "too many requests", "resource exhausted")
QUALIFIER_QUESTION = "Is this solution empty, off-topic, or clearly not an answer to the task?"


class ArenaRunError(Exception):
    pass


# ---------------------------------------------------------------- the roster

def _expand(text):
    return os.path.expandvars(os.path.expanduser(text))


def _string_list(name, raw, key, default):
    """The default applies only when the key is absent; anything that is not a
    list of strings (including []) is an error, so the caller can drop the
    engine instead of guessing."""
    val = raw.get(key, default)
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ArenaRunError("engine '%s': %s must be a list of strings" % (name, key))
    return list(val)


def norm_engine(name, raw):
    if not isinstance(raw, dict):
        raise ArenaRunError("engine '%s' must be an object" % name)
    cmd = raw.get("cmd")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
        raise ArenaRunError("engine '%s' needs a cmd list of strings" % name)
    mp = raw.get("max_parallel", 2)
    if isinstance(mp, bool) or not isinstance(mp, int) or mp < 1:
        raise ArenaRunError("engine '%s': max_parallel must be a positive integer, got %r"
                            % (name, mp))
    tm = raw.get("timeout_min", 20)
    if isinstance(tm, bool) or not isinstance(tm, (int, float)) or tm <= 0:
        raise ArenaRunError("engine '%s': timeout_min must be a positive number, got %r"
                            % (name, tm))
    fam = raw.get("family", name)              # default: each engine is its own family
    if not isinstance(fam, str):
        raise ArenaRunError("engine '%s': family must be a string, got %r" % (name, fam))
    return {
        "name": name,
        "cmd": cmd,
        "max_parallel": mp,
        "timeout_min": float(tm),
        "data": _string_list(name, raw, "data", ["public"]),
        "roles": _string_list(name, raw, "roles", DEFAULT_ROLES),
        "family": fam,
        "quota_match": raw.get("quota_match"),
        "enabled": raw.get("enabled") is not False,
    }


def load_roster():
    """$AUXLY_ARENA_ENGINES, else ~/.config/auxly-arena/engines.json, else PATH scan."""
    path = os.environ.get("AUXLY_ARENA_ENGINES")
    if path:
        if not os.path.isfile(path):
            raise ArenaRunError("AUXLY_ARENA_ENGINES points at a missing file: %s" % path)
    elif os.path.isfile(CONFIG_PATH):
        path = CONFIG_PATH
    if path:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        engines = {}
        for name, raw in (data.get("engines") or {}).items():
            if name.startswith("_"):
                continue
            try:
                engines[name] = norm_engine(name, raw)
            except ArenaRunError as e:                 # unusable, but the rest goes on
                print("warning: engine '%s' is unusable and was skipped: %s"
                      % (name, e), file=sys.stderr)
        try:
            mp = int(data.get("max_parallel", DEFAULT_MAX_PARALLEL))
        except (TypeError, ValueError):
            mp = DEFAULT_MAX_PARALLEL      # a bad roster cap must not crash the load
        return {
            "engines": engines,
            "judges": [str(j) for j in (data.get("judges") or [])],
            "final": data.get("final"),
            "max_parallel": max(1, mp),
            "auto_unsandboxed": [],
        }
    engines = {}
    allow = os.environ.get(UNSANDBOXED_ENV) == "1"
    for name, cmd in DETECT:
        if name != "claude" and not allow:
            continue
        exe = _expand(cmd[0])
        found = os.path.isfile(exe) if os.path.isabs(exe) else shutil.which(exe)
        if found:
            engines[name] = norm_engine(name, {"cmd": cmd, "data": ["public"]})
    return {"engines": engines, "judges": [], "final": None,
            "max_parallel": DEFAULT_MAX_PARALLEL,
            "auto_unsandboxed": sorted(n for n in engines if n != "claude")}


def warn_unsandboxed(roster):
    """One warning line naming the auto-detected engines whose templates skip
    approval prompts. They are on the list only because the user set
    AUXLY_ARENA_ALLOW_UNSANDBOXED=1; a roster file is the explicit way instead."""
    names = roster.get("auto_unsandboxed") or []
    if names:
        print("warning: unsandboxed auto-detected engines (their templates skip approval "
              "prompts; set via %s=1): %s" % (UNSANDBOXED_ENV, ", ".join(names)),
              file=sys.stderr, flush=True)


def resolves(eng):
    exe = _expand(eng["cmd"][0])
    if os.path.isabs(exe):
        return os.path.isfile(exe) and os.access(exe, os.X_OK)
    return shutil.which(exe) is not None


def usable(eng, data):
    return eng["enabled"] and data in eng["data"] and resolves(eng)


def quota_blocked(roster, engines):
    """Engine names whose ai-spend row shows 98% or more. Ignored when ai-spend
    is absent or fails; engines without a quota_match are never blocked."""
    wanted = {n: e["quota_match"] for n, e in engines.items() if e["quota_match"]}
    if not wanted or shutil.which("ai-spend") is None:
        return set()
    try:
        r = subprocess.run(["ai-spend", "-once"], capture_output=True, text=True, timeout=60)
    except Exception:
        return set()
    blocked = set()
    for name, pattern in wanted.items():
        for line in r.stdout.splitlines():
            if re.search(pattern, line):
                pct = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
                if pct and float(pct.group(1)) >= 98:
                    blocked.add(name)
                break
    return blocked


def usable_engines(roster, data, use_quota=True):
    engines = {n: e for n, e in roster["engines"].items() if usable(e, data)}
    if use_quota:
        for n in quota_blocked(roster, engines):
            del engines[n]
    return engines


def usable_for_role(engines, role):
    return [n for n, e in engines.items() if role in e["roles"]]


def engine_role(job, engines):
    """The engine role a job needs. A final job runs on the final engine start
    chose and recorded (arena.json final_engine) whenever that engine is usable
    -- through its final role, or through the judge role when it has none --
    and a different final-role engine is never swapped in for it. Only when the
    recorded engine is unusable and no usable engine has the final role does the
    job fall back to the judge role (start then runs the last check on a judge
    engine, so the final phase must accept one)."""
    role = JOB_ROLES[job["role"]]
    if role == "final":
        rec = job.get("engine")
        if rec in engines:
            return "final" if "final" in engines[rec]["roles"] else "judge"
        return "final" if usable_for_role(engines, "final") else "judge"
    return role


def role_pool(job, engines, judges=None):
    """(role, pool): the engine role a job needs and the engines that may run it,
    best first. For judge and final jobs the roster's judges list -- intersected
    with usable, role-capable engines -- fills the front of the pool; any other
    role-capable engine comes after, in roster order."""
    role = engine_role(job, engines)
    pool = usable_for_role(engines, role)
    if role in ("judge", "final") and judges:
        front = [n for n in judges if n in pool]
        pool = front + [n for n in pool if n not in front]
    return role, pool


# ---------------------------------------------------------------- bracket io

def family_of(fams, name):
    return fams.get(name, name)


def family_map(state, roster=None):
    """Engine name -> model family. The map bracket.py init recorded wins only
    for engines the current roster no longer knows; roster families (which
    default to the engine's own name) are the live truth."""
    fams = dict(state.get("families") or {})
    for n, e in ((roster or {}).get("engines") or {}).items():
        fams[n] = e.get("family", n)
    return fams


def bracket(root, *args, cwd=None, dir=None):
    """Run bracket.py. dir, when given, is passed as --dir after the
    subcommand, so every call is pinned to the run dir auto_loop resolved and
    a repointed .arena/LATEST can never switch this runner to another run."""
    argv = [sys.executable, BRACKET] + [str(a) for a in args]
    if dir is not None:
        argv += ["--dir", dir]
    r = subprocess.run(argv, cwd=cwd or root, capture_output=True, text=True)
    return r


def bracket_ok(root, *args, dir=None):
    r = bracket(root, *args, dir=dir)
    if r.returncode != 0:
        raise ArenaRunError("bracket.py %s failed:\n%s%s"
                            % (" ".join(map(str, args)), r.stdout, r.stderr))
    return r.stdout


def find_run(root):
    """The one strict LATEST resolver. LATEST is engine-editable: it must be a
    lone regular file (a symlink, or any other kind, is refused), it is opened
    O_NOFOLLOW, and it may name only a real directory strictly inside
    <root>/.arena -- never .arena itself, never a symlink -- so a forged or
    repointed pointer can never send the runner somewhere else. Returns the
    resolved realpath, never the raw string."""
    latest = os.path.join(root, ROOT_DIR, LATEST)
    arena_real = os.path.realpath(os.path.join(root, ROOT_DIR))
    try:
        st = os.lstat(latest)
    except OSError:
        raise ArenaRunError("no arena here: %s does not exist. Run start first, "
                            "or run auto from the directory init ran in." % latest)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ArenaRunError("%s is not a lone regular file; refusing to follow it" % latest)
    try:
        fd = os.open(latest, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise ArenaRunError("%s is not a lone regular file; refusing to follow it (%s)"
                            % (latest, e))
    try:
        # the open fd is the truth, not the earlier lstat: a swap between the
        # two (a hard link renamed over the pointer, a fifo, a directory) is
        # refused here, on the fd itself
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ArenaRunError("%s is not a lone regular file; refusing to follow it" % latest)
        fh = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        try:                               # only while the fd is still ours
            os.close(fd)
        except OSError:
            pass
        raise
    with fh:
        d = fh.read().strip()
    named = d.rstrip(os.sep)               # "<run>/" would defeat the islink check
    if os.path.islink(named):
        raise ArenaRunError("%s names %s, itself a symlink; refusing to run there"
                            % (latest, d))
    run_real = os.path.realpath(d)
    if not run_real.startswith(arena_real + os.sep):
        raise ArenaRunError("%s names %s, outside %s or %s itself; refusing to run there"
                            % (latest, d, ROOT_DIR, ROOT_DIR))
    if not os.path.isfile(os.path.join(run_real, "arena.json")):
        raise ArenaRunError("%s names a run with no arena.json in it" % latest)
    return run_real


def load_state(run_dir):
    """arena.json is a control file, but a run-dir file all the same: read it
    through read_output so a planted symlink is refused, never followed. It is
    engine-editable, and it carries the run dir every later containment check
    works from, so it must name the very run dir it was loaded from: fail
    closed on a moved or forged state, never act on it."""
    state = json.loads(read_output(run_dir, os.path.join(run_dir, "arena.json")))
    if not isinstance(state, dict):
        raise ArenaRunError("arena.json in %s is not a JSON object; refusing" % run_dir)
    named = os.path.realpath(str(state.get("dir", "")))
    if named != os.path.realpath(run_dir):
        raise ArenaRunError("arena.json in %s names dir %s, not this run dir; refusing "
                            "to act on state that was moved or edited"
                            % (run_dir, state.get("dir")))
    state["dir"] = named            # every containment check now uses the verified dir
    return state


def load_meta(run_dir, no_jev=None, max_parallel=None):
    """Read <run>/arena-run.json, which start writes before any job runs. Fail
    closed: a missing or unreadable file is an error, never a silent default
    to public data with jev enabled."""
    path = os.path.join(run_dir, META_FILE)
    if not os.path.isfile(path):
        raise ArenaRunError(
            "%s is missing in %s: start writes it before running any job, so the "
            "data class cannot be known; re-run start instead of guessing"
            % (META_FILE, run_dir))
    try:
        meta = json.loads(read_output(run_dir, path))
    except ValueError as e:
        raise ArenaRunError("%s in %s is not valid JSON (%s); fix it or re-run start"
                            % (META_FILE, run_dir, e))
    if meta.get("data") not in DATA_CLASSES:
        raise ArenaRunError("%s in %s names no known data class (%r); re-run start"
                            % (META_FILE, run_dir, meta.get("data")))
    if no_jev:
        meta["no_jev"] = True
    meta["roster"] = load_roster()
    meta["engines"] = usable_engines(meta["roster"], meta["data"])
    meta["max_parallel"] = max(1, int(max_parallel or meta.get("max_parallel")
                                     or meta["roster"]["max_parallel"] or DEFAULT_MAX_PARALLEL))
    return meta


def save_meta(run_dir, meta):
    """Persist only what resume needs: data class, jev flag, concurrency cap and
    engine NAMES. Never a resolved command definition -- no engine command
    belongs in the project (it would leak absolute paths into the run)."""
    eng = meta.get("engines")
    names = sorted(eng) if isinstance(eng, dict) else [str(n) for n in (eng or [])]
    doc = {"data": meta.get("data"), "no_jev": bool(meta.get("no_jev")),
           "max_parallel": meta.get("max_parallel"), "engines": names}
    path = safe_target(run_dir, os.path.join(run_dir, META_FILE))
    atomic_write(path, json.dumps(doc, indent=1) + "\n")


def load_writers(run_dir):
    """output path -> engine that wrote it, persisted across phases and
    invocations in <run>/writers.json so resume keeps the knowledge."""
    path = os.path.join(run_dir, "writers.json")
    if os.path.isfile(path):
        try:
            d = json.loads(read_output(run_dir, path))
            if isinstance(d, dict):
                return {str(k): str(v) for k, v in d.items()}
        except (ValueError, OSError, ArenaRunError):
            pass
    return {}


def save_writers(run_dir, writers):
    path = safe_target(run_dir, os.path.join(run_dir, "writers.json"))
    atomic_write(path, json.dumps(writers, indent=1) + "\n")


# ------------------------------------------------------------- safe writes
# Engines run inside the run dir and can swap any path there for a symlink
# (dangling included) between two runner steps. Every write the runner makes
# inside the run dir checks its target with safe_target first and replaces
# whole files with atomic_write, so a planted symlink gets an error, never a
# write through it to wherever it points.

def safe_parent(run_dir, path):
    """safe_target's ancestor walk on its own: refuse (raise) when any existing
    ancestor between path's parent and the run dir is a symlink, or when one
    resolves outside the run dir. Says nothing about path itself (a symlink AT
    path is fine here: callers that remove it do so with lstat/remove, which
    never follow) and creates nothing."""
    run = os.path.realpath(run_dir)
    anc = os.path.dirname(os.path.abspath(path))
    while True:
        if os.path.islink(anc):
            raise ArenaRunError(
                "refusing to touch %s: %s is a symlink planted inside the run dir"
                % (path, anc))
        real = os.path.realpath(anc)
        if real == run:
            return real
        if not real.startswith(run + os.sep):
            break                       # outside, or reached the root: refused below
        up = os.path.dirname(anc)
        if up == anc:
            break
        anc = up
    raise ArenaRunError("refusing to touch %s: it resolves outside the run dir %s"
                        % (path, run_dir))


def safe_target(run_dir, path):
    """Vet a write target inside the run dir and return it. Refuse (raise)
    when path itself is a symlink, dangling included, or when its parent
    resolves outside the run dir; check every existing ancestor between the
    parent and run_dir the same way, then create missing parent dirs."""
    run = os.path.realpath(run_dir)
    p = os.path.abspath(path)
    if os.path.islink(p):
        raise ArenaRunError(
            "refusing to write %s: it is a symlink planted inside the run dir" % path)
    if os.path.realpath(p) == run:         # the run dir itself is its own valid parent
        return p
    safe_parent(run_dir, p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


def atomic_write(path, text):
    """Write text via a temp file in the same directory and os.replace: the
    final rename swaps the whole file in, so a planted symlink at path is
    replaced rather than followed and no reader sees a half-written file."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                               prefix=".arena-tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _esc(text):
    """Escape control characters for one log line: paths and job ids come from
    engine-editable state, so a newline in them must never split the line."""
    return text.encode("unicode_escape").decode("ascii")


def safe_append(run_dir, path, text):
    """Append text to a runner log inside the run dir. safe_target vets the
    path, O_NOFOLLOW refuses a planted symlink, and the open fd is refused
    unless it is a lone regular file, so a hard link planted at the log is
    never appended to and the file it links stays byte-identical."""
    safe_target(run_dir, path)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ArenaRunError("refusing to append to %s: it is not a lone regular "
                                "file (a hard link is planted there)" % path)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


# ------------------------------------------------------- control file hashes
# Engines run inside the run dir and could edit the runner's control files.
# The runner records the SHA-256 it last wrote (arena-run.json, writers.json)
# or bracket.py last wrote for it (arena.json, after the runner's bracket call)
# and stops, without repairing, when a phase ends and a hash no longer matches.

CONTROLS = ("arena.json", "writers.json", META_FILE)


def file_hash(path):
    """SHA-256 of the file at path, None when it is missing. lstat first: a
    symlink (dangling included) or an entry that cannot be opened must never
    hash like a missing file, or a planted control file would pass as absent."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return "unstatable:%d" % e.errno
    if os.path.islink(path):
        return "symlink:%d:%d" % (st.st_ino, st.st_mtime_ns)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)   # a race swap is refused
        with os.fdopen(fd, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError as e:
        return "unreadable:%d" % e.errno


def snap_controls(run_dir, hashes):
    for name in CONTROLS:
        hashes[name] = file_hash(os.path.join(run_dir, name))


def check_controls(run_dir, hashes):
    for name in CONTROLS:
        if name in hashes and file_hash(os.path.join(run_dir, name)) != hashes[name]:
            raise ArenaRunError("control file changed by an engine: %s in %s; "
                                "stopping, not repairing" % (name, run_dir))


# ---------------------------------------------------------------- jev

def jev_raw(run_dir, state, args):
    """Run jev with the untrusted state written to a temp file under run_dir
    (the system temp dir when there is no run yet, e.g. for size), passed via
    the documented --state-file option, so a leading '-' in task text, a
    solution or a log tail can never be read as an option."""
    if shutil.which("jev") is None:
        return None
    fh = tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="jev-state-",
                                     suffix=".txt", dir=run_dir, delete=False)
    try:
        with fh:
            fh.write(state)
        try:
            r = subprocess.run(["jev", "--state-file", fh.name] + args,
                               capture_output=True, text=True, timeout=30)
        except Exception:
            return None
        if r.returncode != 0:
            return None
        return r.stdout.strip()
    finally:
        try:
            os.unlink(fh.name)
        except OSError:
            pass


def _nested_answer(data):
    """Real jev prints {"answers": {"<q>": {...}}, ...}; return the first answer
    object. Anything else (the old flat shape, a bare number) comes back as-is."""
    if isinstance(data, dict) and isinstance(data.get("answers"), dict) and data["answers"]:
        first = next(iter(data["answers"].values()))
        return first if isinstance(first, dict) else {}
    return data


def jev_noul(state, question, run_dir=None):
    """Probability 0..1, or None when jev is absent or fails. Reads the nested
    {"answers": {"q": {"noul": x}}} shape and falls back to a bare float."""
    out = jev_raw(run_dir, state, ["noul", question])
    if out is None:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    ans = _nested_answer(data)
    if isinstance(ans, dict):
        v = ans.get("noul")
    else:
        v = data                                  # a bare JSON number
    if v is None:
        try:
            v = float(out)                         # old shape: a bare float on stdout
        except ValueError:
            return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return min(1.0, max(0.0, v))


def jev_choice(state, question, options, run_dir=None):
    """(key, confidence); ("", 0) when jev is absent or fails. Reads the nested
    {"answers": {"q": {"choice", "confidence"}}} shape and falls back to the old
    top-level {"choice", "confidence"} shape."""
    args = ["choice", question] + ["%s=%s" % (k, v) for k, v in options.items()]
    out = jev_raw(run_dir, state, args)
    if out:
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if isinstance(data, dict):
            ans = _nested_answer(data)
            if isinstance(ans, dict):
                try:
                    conf = float(ans.get("confidence"))
                except (TypeError, ValueError):
                    conf = 0.0                     # a non-numeric confidence parses as 0.0
                return str(ans.get("choice") or ""), conf
    return "", 0.0


def jev_ready(meta):
    return not meta["no_jev"] and meta["data"] == "public" and shutil.which("jev") is not None


# ---------------------------------------------------------------- engines

def inside_run(run_dir, path):
    """True when path resolves inside the run dir. Job output paths come out of
    the state the engines can edit, so the runner refuses, never writes, when
    one resolves (through a symlink anywhere on it) outside the run dir."""
    run = os.path.realpath(run_dir)
    p = os.path.realpath(path)
    return p == run or p.startswith(run + os.sep)


def real_output(run_dir, path):
    """True only for a real engine answer: not a symlink, a lone regular file
    (st_nlink == 1, so a planted hard link to an outside file counts out),
    non-empty, and resolving inside the run dir. A symlink at path fails the
    lstat link test; a hard link fails the nlink test; both keep the runner
    from ever reading a file an engine redirected."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) \
            or st.st_nlink != 1 or st.st_size == 0:
        return False
    return inside_run(run_dir, path)


def read_output(run_dir, path, errors="strict"):
    """Read a run-dir file that any engine may have swapped: open it
    O_NOFOLLOW (the kernel refuses a planted symlink outright), then accept the
    open fd only when fstat says it is a lone regular file (st_nlink == 1, so
    a planted hard link counts out) and the path resolves inside the run dir.
    Every read of a run-dir file after any engine may have run goes through
    this, real_output alone cannot close the check-then-open race."""
    run = os.path.realpath(run_dir)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:               # O_NOFOLLOW: a planted symlink is ELOOP
        raise ArenaRunError("refusing to read %s: %s" % (path, e))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ArenaRunError("refusing to read %s: it is not a lone regular file "
                                "(a hard link is planted there)" % path)
        real = os.path.realpath(path)
        if not (real == run or real.startswith(run + os.sep)):
            raise ArenaRunError("refusing to read %s: it resolves outside the run dir %s"
                                % (path, run_dir))
        fh = os.fdopen(fd, "r", encoding="utf-8", errors=errors)
    except BaseException:
        # reached only while read_output still owns the fd: once fdopen has
        # taken ownership, closing here would be a second close of a closed
        # descriptor (EBADF at best, an unrelated fd at worst). The read
        # below runs outside this handler, so a failing read closes the fd
        # exactly once, through fh.
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with fh:
        return fh.read()


def build_cmd(eng, brief_path):
    line = BRIEF_LINE % brief_path
    filled = [_expand(x).replace("{prompt}", line).replace("{brief}", brief_path)
              for x in eng["cmd"]]
    if not any("{prompt}" in x or "{brief}" in x for x in eng["cmd"]):
        filled.append(line)
    return filled


class Attempt:
    """One engine process for one job. engine semaphore held while it runs."""

    def __init__(self, run_dir, job, eng, n, sem):
        self.run_dir = run_dir
        self.job = job
        self.eng = eng
        self.n = n
        self.sem = sem
        self.log = os.path.join(run_dir, "logs", "%s.%s.%d.log" % (job["id"], eng["name"], n))

    def open_log(self):
        """Create this attempt's log as a fresh lone regular file, open for
        writing. O_NOFOLLOW refuses a planted symlink and the fstat refuses a
        planted hard link (st_nlink != 1) BEFORE anything is truncated, so the
        linked file is never touched; the ftruncate then empties only our own
        lone file, like the old truncating open did."""
        fd = os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ArenaRunError("refusing to write %s: it is not a lone regular "
                                    "file (a hard link is planted there)" % self.log)
            os.ftruncate(fd, 0)
        except BaseException:
            os.close(fd)
            raise
        return os.fdopen(fd, "w", encoding="utf-8")

    def run(self, env_base):
        safe_target(self.run_dir, self.log)    # refuses a planted logs symlink
        bad = [p for p in self.job["outputs"] if not inside_run(self.run_dir, p)]
        if bad:
            # Refuse before pre-creating, truncating or deleting anything.
            with self.open_log() as lh:
                lh.write("arena_run: job %s refused: output(s) outside the run dir: %s\n"
                         % (_esc(self.job["id"]), ", ".join(bad)))
            return False, False
        for p in self.job["outputs"]:
            # vet every output as a write target: a symlink planted at it,
            # inside or outside the run dir, is an error, never a write
            safe_target(self.run_dir, p)
        eng = self.eng
        env = dict(env_base)
        pre = {}                                   # outputs a previous attempt left behind
        for p in self.job["outputs"]:
            try:
                pre[p] = os.stat(p).st_mtime_ns
            except OSError:
                pass
        with self.sem:
            # re-vet under the semaphore: the first checks ran before it was
            # taken, so an engine racing the runner could swap a vetted path
            # for a symlink after them and before these
            safe_target(self.run_dir, self.log)
            for p in self.job["outputs"]:
                safe_target(self.run_dir, p)
            with self.open_log() as lh:
                # Every output is created empty before the engine starts: the
                # empty file is swapped in whole via atomic_write, so a symlink
                # or hard link an engine plants at the path between the vet and
                # this write is replaced, never truncated through. An engine
                # restricted to file tools (claude --tools
                # Read,Write,Edit,Glob,Grep) waits for an approval nobody can
                # give when its Write tool has to CREATE a file, and finishes
                # in seconds when the file is already there. An empty file is
                # not a result: bracket.py counts only a non-empty output as
                # done, so a leftover empty file never passes for an answer.
                for p in self.job["outputs"]:
                    safe_target(self.run_dir, p)   # again, immediately before the write
                    try:
                        atomic_write(p, "")
                    except OSError as e:
                        lh.write("arena_run: could not create %s: %s\n" % (_esc(p), e))
                        return False, False
                try:
                    proc = subprocess.Popen(
                        build_cmd(eng, self.job["prompt"]),
                        cwd=self.run_dir, env=env, stdin=subprocess.DEVNULL,
                        stdout=lh, stderr=subprocess.STDOUT, start_new_session=True)
                except OSError as e:               # binary gone or won't exec
                    lh.write("arena_run: could not start %s: %s\n" % (eng["name"], e))
                    return False, False
                try:
                    proc.wait(timeout=eng["timeout_min"] * 60)
                    timed_out = False
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        proc.kill()
                    proc.wait()
        # A success needs exit 0, no timeout, and every output a real, lone,
        # non-empty regular file inside the run dir: not a symlink and not a
        # hard link to anything an engine redirected.
        ok = (not timed_out and proc.returncode == 0
              and all(real_output(self.run_dir, p) for p in self.job["outputs"]))
        if not ok:
            for p in self.job["outputs"]:          # drop partial output before the retry
                try:
                    # vet the parent chain first: an engine that swapped an
                    # output's parent dir for a symlink must never win a
                    # remove through it (lstat and remove follow ancestors)
                    safe_parent(self.run_dir, p)
                except (ArenaRunError, OSError) as e:
                    try:
                        safe_append(self.run_dir, self.log,
                                    "arena_run: cleanup skipped %s: %s\n"
                                    % (_esc(p), _esc(str(e))))
                    except (OSError, ArenaRunError):
                        pass                       # no safe log left: nothing to log to
                    continue
                try:
                    st = os.lstat(p)               # lstat: a planted symlink is removed itself,
                except OSError:                    # dangling included, never followed
                    continue
                # The empty file this attempt pre-created counts as created by
                # it, so it goes too: an empty output is never a result.
                if p not in pre or st.st_mtime_ns != pre[p] or st.st_size == 0:
                    try:
                        os.remove(p)               # removes a symlink itself, not its target
                    except OSError:
                        pass
        return ok, timed_out

    def triage(self):
        """Why did this attempt fail? 'limit' skips the retry on the same engine.
        Local rules only: the log tail may contain tokens, so it never goes to
        jev or anywhere else. The log is read only while it is still the lone
        regular file this attempt created."""
        try:
            tail = read_output(self.run_dir, self.log, errors="replace")[-4000:]
        except (OSError, ArenaRunError):
            tail = ""
        low = tail.lower()
        return "limit" if any(p in low for p in LIMIT_PATTERNS) else "failed"


def attempt_plan(job, engines, data, used=None, rejected=None, judges=None):
    """Engine names to try in order: the dealt engine, a retry on it, then other
    engines with the role. Clean engines -- of a FAMILY used by NEITHER
    competitor of the match and not the family of a rejected verdict's writer --
    come first, then engines whose family only wrote a rejected verdict,
    competitor families last. A dealt engine of a competitor's family (for final
    jobs: the champion's) is skipped for the first clean pool engine, and a
    competitor-family engine is only ever in the plan because nothing else is
    left; judge and final jobs get one more fresh engine after that, so a match
    is never decided by the runner."""
    role, pool = role_pool(job, engines, judges)
    if not pool:
        return []
    used = used or set()
    rejected = rejected or set()
    fam = lambda n: engines[n].get("family", n)
    clean = [n for n in pool if fam(n) not in used and fam(n) not in rejected]
    rej = [n for n in pool if fam(n) not in used and fam(n) in rejected]
    conf = [n for n in pool if fam(n) in used]
    ranked = clean + rej + conf
    if job["engine"] in clean or (not clean and job["engine"] in pool):
        prim = job["engine"]     # clean, or the repair's own pick when nothing clean is left
    elif clean:
        prim = clean[0]
    elif rej:
        prim = rej[0]
    else:
        prim = pool[0]
    others = [n for n in ranked if n != prim]
    plan = [prim, prim] + others[:1]
    if role in ("judge", "final"):
        plan.append(others[1] if len(others) > 1 else (others[0] if others else prim))
    return plan


def match_sides(state):
    """Match id -> (agent a, agent b) over every round played so far."""
    return {m["id"]: (m.get("a"), m.get("b"))
            for rd in state.get("rounds") or [] for m in rd.get("matches") or []}


def conflict_families(job, state, sides, writers=None, fams=None):
    """The model FAMILIES this job's match competitors fight with: judges avoid
    them, and the final check avoids the champion's. Uses the engine each
    competitor was dealt in arena.json AND the engines that actually wrote its
    solution, attacks or defense files (writers), which can differ after a
    retry -- compared by family, not by name."""
    writers = writers or {}
    fams = fams or {}
    if job["role"] == "judge":
        out = set()
        for a in sides.get(job["id"][:-len(".judge")]) or ():
            if a not in state["agents"]:
                continue
            eng = state["agents"][a].get("engine")
            if eng:
                out.add(family_of(fams, eng))
            out |= _written_families(state, writers, job["id"], a, fams)
        return out
    if job["role"] == "final":
        champ = state.get("champion") or ""
        if champ in state["agents"]:
            out = set()
            eng = state["agents"][champ].get("engine")
            if eng:
                out.add(family_of(fams, eng))
            sol = state["agents"][champ].get("solution")
            if sol and sol in writers:
                out.add(family_of(fams, writers[sol]))
            return out
    return set()


def _written_families(state, writers, judge_id, aid, fams):
    """Families of the engines that wrote competitor aid's solution and this
    round's attack, defense and revised-solution files -- the files the judge
    of that match actually reads (across both sides, every attack file is
    covered)."""
    out = set()
    paths = [state["agents"][aid].get("solution")]
    mid = judge_id[:-len(".judge")]
    d = os.path.join(state["dir"], "r%s" % judge_id[1:judge_id.index("-")])
    for suffix in ("attack.md", "defense.md", "solution.md"):
        paths.append(os.path.join(d, "%s.%s.%s" % (mid, aid, suffix)))
    for p in paths:
        if p and p in writers:
            out.add(family_of(fams, writers[p]))
    return out


def write_no_output(run_dir, job):
    """Mark a failed competitor job's outputs as NO OUTPUT (bracket.py counts
    only a non-empty file as done). Every target passes safe_target first, and
    the write is atomic_write: a planted symlink or hard link is swapped out
    whole, never truncated or appended through, so a file the engine linked to
    the target stays byte-identical."""
    for p in job["outputs"]:
        safe_target(run_dir, p)
    for p in job["outputs"]:
        atomic_write(p, "NO OUTPUT\n")


def execute(root, run_dir, jobs, meta, stats, writers=None):
    """Run every missing job, with the retry ladder. Returns the job ids that
    ended with NO OUTPUT. Raises ArenaRunError if a judge or final job fails.
    writers, when given, records which engine wrote each successful output."""
    engines = meta["engines"]
    data = meta["data"]
    judges = (meta.get("roster") or {}).get("judges") or []
    if writers is None:
        writers = {}
    env_base = dict(os.environ, AUXLY_ARENA_CHILD="1", DELEGATE_CHILD="1")
    sems = {}
    no_output = []
    lock = threading.Lock()
    state = load_state(run_dir)
    sides = match_sides(state)
    fams = family_map(state, meta.get("roster"))

    def work(job):
        outside = [p for p in job["outputs"] if not inside_run(run_dir, p)]
        if outside:
            raise ArenaRunError("job %s refused: output(s) outside the run dir: %s"
                                % (job["id"], ", ".join(outside)))
        comp = conflict_families(job, state, sides, writers, fams)
        rejected = {family_of(fams, writers[p]) for p in job["outputs"] if p in writers}
        role, pool = role_pool(job, engines, judges)
        plan = attempt_plan(job, engines, data, used=comp, rejected=rejected, judges=judges)
        if not plan:
            raise ArenaRunError("job %s needs role '%s' but no usable engine has it"
                                % (job["id"], role))
        i = 0
        while i < len(plan):
            name = plan[i]
            i += 1
            if family_of(fams, name) in comp and \
                    not any(family_of(fams, n) not in comp and family_of(fams, n) not in rejected
                            for n in pool):
                print("  conflict: %s runs on %s, whose family a competitor also "
                      "runs (nothing clean left)" % (job["id"], name), flush=True)
            sem = sems.setdefault(name, threading.BoundedSemaphore(
                min(engines[name]["max_parallel"], meta["max_parallel"])))
            att = Attempt(run_dir, job, engines[name], i, sem)
            ok, timed_out = att.run(env_base)
            with lock:
                stats["ran"] += 1
                stats["per_engine"].setdefault(name, {"ran": 0, "failed": 0})
                stats["per_engine"][name]["ran"] += 1
            if ok:
                if writers is not None:
                    for p in job["outputs"]:
                        writers[p] = name
                if role in ("judge", "final") and family_of(fams, name) in comp:
                    with lock:
                        stats["conflicts"] = stats.get("conflicts", 0) + 1
                        safe_append(run_dir, os.path.join(run_dir, "conflicts.log"),
                                    "%s: %s completed on %s, whose family a competitor "
                                    "also runs\n" % (time.strftime("%Y-%m-%d %H:%M:%S"),
                                                     _esc(job["id"]), name))
                    print("WARNING conflict: %s completed on %s, whose family a competitor "
                          "also runs (see conflicts.log)" % (job["id"], name), flush=True)
                return
            with lock:
                stats["failed"] += 1
                stats["per_engine"][name]["failed"] += 1
            why = att.triage()
            print("  FAIL %-24s on %s%s (%s)" % (job["id"], name,
                  ", timed out" if timed_out else "", why), flush=True)
            if i < len(plan) and plan[i] == name and why == "limit":
                skip = plan.pop(i)          # do not burn the same rate-limited engine
                with lock:
                    stats["skipped"] += 1
                print("  limit on %s, skipping its retry for %s" % (skip, job["id"]),
                      flush=True)
        if job["role"] in ("judge", "final"):
            raise ArenaRunError(
                "judge job %s failed on every judge engine (%s); stopping rather than "
                "deciding the match myself" % (job["id"], ", ".join(plan)))
        write_no_output(run_dir, job)
        no_output.append(job["id"])

    with ThreadPoolExecutor(max_workers=meta["max_parallel"]) as ex:
        list(ex.map(work, jobs))
    return no_output


# ---------------------------------------------------------------- containment

def snapshot(root):
    """(rows, truncated): every file and directory under the project root, no
    depth limit, as "path mtime_ns size" rows. .arena/ and .git/ are skipped
    only at the project root itself; a deeper one belongs to someone else and
    is watched like any other path. Directory entries come from dirnames (plain
    dirs and symlinks to dirs alike) and are recorded with lstat, like every
    file, without ever following symlinks. Catches gitignored files, re-modified
    dirty files, deep paths, nested work trees and new directory symlinks."""
    rows = []
    for dirpath, dirnames, filenames in os.walk(root):
        if dirpath == root:
            dirnames[:] = sorted(d for d in dirnames if d not in (ROOT_DIR, ".git"))
        else:
            dirnames[:] = sorted(dirnames)
        for name in sorted(dirnames) + sorted(filenames):
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            rows.append("%s mtime=%d size=%d" % (os.path.relpath(p, root),
                                                 st.st_mtime_ns, st.st_size))
            if len(rows) >= SNAPSHOT_LIMIT:
                return rows, True
    return rows, False


def containment_diff(before, after):
    old, new = set(before), set(after)
    return [x for x in after if x not in old] + \
           [x + " (was there before, now gone)" for x in before if x not in new]


def check_containment(root, run_dir, before, label, found):
    after, truncated = snapshot(root)
    diffs = containment_diff(before, after)
    if not diffs and not truncated:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = []
    if diffs:
        lines.append("%s %s: %d difference(s) outside %s" % (stamp, label, len(diffs), ROOT_DIR))
        for d in diffs:
            lines.append("  %s" % _esc(d))       # diff rows carry engine-made paths
    if truncated:
        lines.append("%s %s: containment check partial (listing truncated)" % (stamp, label))
    safe_append(run_dir, os.path.join(run_dir, "containment.log"),
                "".join(line + "\n" for line in lines))
    found.extend(diffs)
    if truncated:
        found.append("containment check partial (listing truncated)")
    if diffs:
        print("WARNING containment: %d file difference(s) outside %s after %s "
              "(see containment.log); nothing was reverted" % (len(diffs), ROOT_DIR, label),
              flush=True)
    if truncated:
        print("WARNING containment: containment check partial (listing truncated after %s)"
              % label, flush=True)


# ---------------------------------------------------------------- phases

def phase_jobs(root, phase, run_dir):
    out = bracket_ok(root, "prompts", phase, "--json", dir=run_dir)
    jobs = json.loads(out)["jobs"]
    return [j for j in jobs if not j["done"]]


def qualifier(root, run_dir, meta, hashes=None):
    """After spawn: ask jev whether a solution is not an answer at all."""
    if not jev_ready(meta):
        return
    state = load_state(run_dir)
    # task.md is read only when real_output holds: a spawn engine may swap it
    # for a symlink to anything, and its text goes straight into the jev state
    task_path = os.path.join(run_dir, "task.md")
    if not real_output(run_dir, task_path):
        raise ArenaRunError("qualifier: refusing to read %s: it is not a real file "
                            "inside the run dir (an engine swapped it)" % task_path)
    task = read_output(run_dir, task_path)
    for aid in sorted(state["agents"]):
        sol = state["agents"][aid]["solution"]
        if not inside_run(run_dir, sol):
            print("qualifier: skipping %s: %s resolves outside the run dir"
                  % (aid, sol), flush=True)
            continue
        if not real_output(run_dir, sol):
            continue
        body = read_output(run_dir, sol, errors="replace")
        prob = jev_noul(task[:3000] + body[:8000], QUALIFIER_QUESTION, run_dir=run_dir)
        if prob is None or prob < 0.85:
            continue
        r = bracket(root, "disqualify", aid, "--reason", "qualifier", dir=run_dir)
        if hashes is not None:
            hashes["arena.json"] = file_hash(os.path.join(run_dir, "arena.json"))
        if r.returncode == 0:
            print("disqualified %s: qualifier (%.2f)" % (aid, prob), flush=True)
        else:
            print("qualifier wanted %s out but bracket.py refused: %s"
                  % (aid, (r.stderr or r.stdout).strip().splitlines()[-1]), flush=True)


def quarantine(run_dir, paths):
    """Move each unusable verdict file to <run>/rejected/<name>.<n>.
    Returns {original path: quarantine path} for the files that existed."""
    dst_dir = os.path.join(run_dir, "rejected")
    moved = {}
    for p in paths:
        if not os.path.isfile(p):
            continue
        if not inside_run(run_dir, p):
            raise ArenaRunError("refusing to quarantine %s: it resolves outside the "
                                "run dir" % p)
        base = os.path.basename(p)
        n = 1
        while os.path.lexists(os.path.join(dst_dir, "%s.%d" % (base, n))):
            n += 1
        dst = safe_target(run_dir, os.path.join(dst_dir, "%s.%d" % (base, n)))
        shutil.move(p, dst)
        moved[p] = dst
    return moved


def run_phase(root, run_dir, phase, meta, stats, found, engine_override=None, writers=None,
              hashes=None):
    jobs = phase_jobs(root, phase, run_dir)
    if not jobs:
        return []
    if engine_override:
        for j in jobs:
            if j["id"] in engine_override:
                j["engine"] = engine_override[j["id"]]
    print("%s: %d job(s) to run" % (phase, len(jobs)), flush=True)
    if hashes is not None:
        # baseline: the arena.json the runner's own bracket.py call just produced
        hashes["arena.json"] = file_hash(os.path.join(run_dir, "arena.json"))
    before, _ = snapshot(root)
    try:
        no_output = execute(root, run_dir, jobs, meta, stats, writers=writers)
        if phase == "spawn":
            if hashes is not None:
                # before the qualifier reads anything: an engine may have
                # edited a control file while execute ran
                check_controls(run_dir, hashes)
            qualifier(root, run_dir, meta, hashes=hashes)
    finally:
        check_containment(root, run_dir, before, phase, found)
        if hashes is not None:
            # before saving writers: a mismatch stops the run, nothing is repaired
            check_controls(run_dir, hashes)
        if writers is not None:
            save_writers(run_dir, writers)         # resume must keep the writers
            if hashes is not None:
                hashes["writers.json"] = file_hash(os.path.join(run_dir, "writers.json"))
    return no_output


# ---------------------------------------------------------------- commands

def cmd_engines(args):
    roster = load_roster()
    warn_unsandboxed(roster)
    engines = usable_engines(roster, args.data)
    names = list(engines)
    if args.json:
        print(json.dumps({"data": args.data, "engines": names}, indent=1))
    elif names:
        print("usable engines for %s: %s" % (args.data, ", ".join(names)))
    else:
        print("no engine usable for %s" % args.data)
        return 1
    return 0


def cmd_start(args):
    if child_guard():
        return 3
    if args.quick and args.agents is not None:
        raise ArenaRunError("pass --agents or --quick, not both")
    root = os.getcwd()
    roster = load_roster()
    warn_unsandboxed(roster)
    engines = usable_engines(roster, args.data)
    if args.engines:
        picked = [p.strip() for p in args.engines.split(",") if p.strip()]
        comp = [n for n in picked if n in engines and "competitor" in engines[n]["roles"]]
        lost = [n for n in picked if n not in comp]
        if lost:
            raise ArenaRunError("not usable for data class '%s': %s"
                                % (args.data, ", ".join(lost)))
    else:
        comp = usable_for_role(engines, "competitor")
    if not comp:
        raise ArenaRunError("no engine is usable for the data class '%s'. "
                            "Check arena_run.py engines --data %s" % (args.data, args.data))
    # the judge pool is the roster's judges list restricted to usable engines
    # with the judge role; without a judges list, any usable judge will do
    judges = [n for n in roster["judges"] if n in engines and "judge" in engines[n]["roles"]]
    if not judges:
        judges = usable_for_role(engines, "judge")
    if not judges:
        raise ArenaRunError("no usable engine has the judge role; give one the 'judge' "
                            "role in the roster, or check arena_run.py engines --data %s"
                            % args.data)
    final = None
    dropped = None
    if roster.get("final") in engines and "final" in engines[roster["final"]]["roles"]:
        final = roster["final"]
        if final not in judges:
            if "judge" in engines[final]["roles"]:
                judges.append(final)     # bracket.py takes the final only from the judge pool
            else:
                dropped = final          # it cannot join the round pool without the judge role
                final = None
    if not final:
        with_final = [n for n in judges if "final" in engines[n]["roles"]]
        if with_final:
            final = with_final[0]
            if dropped:
                print("warning: final engine %s has no judge role, so it cannot be appended "
                      "to the judge pool bracket.py deals round judges from; the last check "
                      "will run on %s instead" % (dropped, final), flush=True)
        else:
            final = judges[0]
            print("warning: no usable engine has the final role; the last check will run on "
                  "%s, a judge engine" % final, flush=True)
    init = ["init", "--task-file", args.task_file, "--engines", ",".join(comp),
            "--judge-engines", ",".join(judges), "--final-engine", final]
    fams = {}
    for n in sorted(set(comp) | set(judges) | {final}):
        if engines[n]["family"] != n:
            fams[n] = engines[n]["family"]
    if fams:
        init += ["--families", ",".join("%s=%s" % (k, fams[k]) for k in sorted(fams))]
    if args.baseline_file:
        init += ["--baseline-file", args.baseline_file]
    if args.quick:
        init += ["--quick"]
    elif args.agents is not None:
        init += ["--agents", args.agents]
    if args.seed is not None:
        init += ["--seed", args.seed]
    print(bracket_ok(root, *init), end="")
    run_dir = find_run(root)
    # write the meta before any job runs, reusing the engines resolved above
    # (one ai-spend call, not two): auto and run fail closed without this file
    meta = {"data": args.data, "no_jev": bool(args.no_jev),
            "max_parallel": max(1, int(args.max_parallel or roster["max_parallel"]
                                       or DEFAULT_MAX_PARALLEL)),
            "engines": engines}
    save_meta(run_dir, meta)
    meta["roster"] = roster
    return auto_loop(root, meta)


def child_guard():
    """True, with the refusal printed, when this process is itself an arena job."""
    if os.environ.get("AUXLY_ARENA_CHILD") == "1":
        print("auxly-arena: refusing to start an arena inside an arena job", file=sys.stderr)
        return True
    return False


def cmd_auto(args):
    if child_guard():
        return 3
    root = os.getcwd()
    run_dir = find_run(root)
    meta = load_meta(run_dir, no_jev=args.no_jev, max_parallel=args.max_parallel)
    save_meta(run_dir, meta)
    return auto_loop(root, meta)


def auto_loop(root, meta):
    run_dir = find_run(root)
    stats = {"ran": 0, "failed": 0, "skipped": 0, "conflicts": 0, "per_engine": {}}
    found = []
    no_output = []
    writers = load_writers(run_dir)   # output path -> engine that wrote it
    repairs = {}                      # verdict path -> repair rounds done on it
    hashes = {}                       # control file -> SHA-256 the runner last saw
    snap_controls(run_dir, hashes)
    for _ in range(500):
        js = json.loads(bracket_ok(root, "next", "--json", dir=run_dir))
        step = js["step"]
        if step == "run":
            no_output += run_phase(root, run_dir, js["phase"], meta, stats, found,
                                   writers=writers, hashes=hashes)
        elif step == "collect":
            r = bracket(root, "collect", "--json", dir=run_dir)
            if r.returncode not in (0, 1):
                raise ArenaRunError("bracket.py collect failed:\n%s%s" % (r.stdout, r.stderr))
            try:
                res = json.loads(r.stdout or "{}")
            except ValueError:
                res = {}
            if res.get("ok"):
                print("collect: %d verdict(s) recorded" % res.get("recorded", 0), flush=True)
                continue
            invalid = [p for p in (res.get("invalid") or []) if isinstance(p, str)]
            if not invalid:
                raise ArenaRunError(
                    "bracket.py collect could not record %d verdict(s) and named none as "
                    "invalid; inspect %s and the judge logs under %s before re-running"
                    % (res.get("recorded", 0), os.path.join(run_dir, "arena.json"),
                       os.path.join(run_dir, "logs")))
            rejected = quarantine(run_dir, invalid)
            for p in invalid:
                repairs[p] = repairs.get(p, 0) + 1
                if repairs[p] > REPAIR_ROUNDS:
                    raise ArenaRunError(
                        "verdict %s was rejected %d times and quarantined as %s; stopping "
                        "rather than deciding the match itself" % (p, REPAIR_ROUNDS,
                                                                  rejected.get(p, "(moved)")))
            js2 = json.loads(bracket_ok(root, "next", "--json", dir=run_dir))
            if js2["step"] != "run":
                raise ArenaRunError(
                    "after quarantining %d rejected verdict(s) in %s the next step is '%s', "
                    "not a phase to re-run" % (len(invalid), os.path.join(run_dir, "rejected"),
                                               js2["step"]))
            jobs = phase_jobs(root, js2["phase"], run_dir)
            state = load_state(run_dir)
            sides = match_sides(state)
            fams = family_map(state, meta.get("roster"))
            judges = (meta.get("roster") or {}).get("judges") or []
            override = {}
            for p in invalid:
                job = next((j for j in jobs if p in j["outputs"]), None)
                if job is None:
                    continue
                _, pool = role_pool(job, meta["engines"], judges)
                writer = writers.get(p) or job.get("engine")
                writer_fam = family_of(fams, writer)
                used = conflict_families(job, state, sides, writers, fams)
                pick = [n for n in pool if family_of(fams, n) != writer_fam
                        and family_of(fams, n) not in used]
                if not pick:
                    pick = [n for n in pool if family_of(fams, n) != writer_fam] or pool
                    if pick:
                        print("  conflict: %s re-runs on %s, whose family a competitor "
                              "also runs (nothing clean left)" % (job["id"], pick[0]),
                              flush=True)
                if pick:
                    override[job["id"]] = pick[0]
            if override:
                print("re-judging %s on %s (previous verdict(s) rejected)"
                      % (", ".join(sorted(override)),
                         ", ".join(sorted({override[k] for k in override}))), flush=True)
            no_output += run_phase(root, run_dir, js2["phase"], meta, stats, found,
                                   engine_override=override, writers=writers,
                                   hashes=hashes)
        elif step == "advance":
            rnd = js["round"]
            print(bracket_ok(root, "advance", dir=run_dir), end="")
            state = load_state(run_dir)
            after = json.loads(bracket_ok(root, "next", "--json", dir=run_dir))
            print("Round %s done: %d of %d left." % (rnd, after["alive"], state["agents_n"]),
                  flush=True)
        else:
            print(bracket_ok(root, "winner", dir=run_dir), end="")
            state = load_state(run_dir)
            champ = state["agents"].get(state["champion"] or "", {})
            print(json.dumps({"done": True, "winner": state["champion"],
                              "engine": champ.get("engine"), "jobs": stats["ran"],
                              "failures": stats["failed"], "skipped": stats["skipped"],
                              "conflicts": stats["conflicts"],
                              "per_engine": stats["per_engine"], "containment": found,
                              "no_output": no_output}))
            return 0
    raise ArenaRunError("auto did not converge after 500 steps")


def cmd_run(args):
    if child_guard():
        return 3
    root = os.getcwd()
    run_dir = find_run(root)
    meta = load_meta(run_dir)
    stats = {"ran": 0, "failed": 0, "skipped": 0, "conflicts": 0, "per_engine": {}}
    found = []
    writers = load_writers(run_dir)
    hashes = {}                            # control files snapped before the phase
    snap_controls(run_dir, hashes)
    no_output = run_phase(root, run_dir, args.phase, meta, stats, found, writers=writers,
                          hashes=hashes)
    print("%s: %d job(s) run, %d attempt(s) failed, %d ended NO OUTPUT, %d conflict(s)"
          % (args.phase, stats["ran"] - stats["failed"], stats["failed"], len(no_output),
             stats["conflicts"]))
    return 0


def cmd_size(args):
    if child_guard():
        return 3
    # only a public-data task may reach jev; anything else answers 8 outright
    if args.data != "public" or args.no_jev:
        print("8")
        return 0
    options = {
        "retry": "too small or too fussy for a tournament, just retry the answer normally",
        "8": "an 8-agent arena, the everyday size",
        "16": "a 16-agent arena, for a task that really matters",
    }
    key, conf = jev_choice(args.task, "How many competitors should this task get "
                                       "in a single-elimination arena?", options)
    print(key if key in options and conf >= 0.6 else "8")
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="arena_run.py",
                                description="Run auxly-arena jobs on external AI CLIs.")
    sub = p.add_subparsers(dest="cmd")
    sub.required = True

    s = sub.add_parser("engines", help="usable engines after PATH, quota and data filtering")
    s.add_argument("--data", choices=DATA_CLASSES, default="public")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_engines)

    s = sub.add_parser("start", help="init a run and drive it to done")
    s.add_argument("--task-file", required=True)
    s.add_argument("--baseline-file")
    s.add_argument("--agents", type=int)
    s.add_argument("--quick", action="store_true")
    s.add_argument("--seed", type=int)
    s.add_argument("--data", choices=DATA_CLASSES, default="public")
    s.add_argument("--engines", help="comma-separated competitor engines (default: all usable)")
    s.add_argument("--no-jev", action="store_true", help="skip every jev decision")
    s.add_argument("--max-parallel", type=int, help="global concurrency cap (default 4)")
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("auto", help="resume an interrupted run and drive it to done")
    s.add_argument("--no-jev", action="store_true")
    s.add_argument("--max-parallel", type=int)
    s.set_defaults(func=cmd_auto)

    s = sub.add_parser("run", help="run only the missing jobs of one phase")
    s.add_argument("phase", choices=PHASES)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("size", help="print retry, 8 or 16 for a task")
    s.add_argument("task")
    s.add_argument("--data", choices=DATA_CLASSES, default="public",
                   help="data class of the task (default public)")
    s.add_argument("--no-jev", action="store_true", help="skip jev and print 8")
    s.set_defaults(func=cmd_size)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ArenaRunError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
