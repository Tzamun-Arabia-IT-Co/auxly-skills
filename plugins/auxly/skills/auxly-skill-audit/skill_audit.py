#!/usr/bin/env python3
"""skill_audit.py: report which installed Claude Code skills actually get used.

Claude Code loads every installed skill's name + description into context on
every turn. This script inventories installed skills (user, command, plugin,
project, shared), counts real invocations from local session transcripts,
classifies each skill (used / referenced / duplicate / unused / broken) and
estimates the context token cost per turn.

v1 is REPORT-ONLY: it never creates, modifies, moves or deletes anything
except its own stdout and an optional --out file. Standard library only,
Python 3.8+.
"""
import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path

TOOL = "auxly-skill-audit"
SCHEMA_VERSION = 2
HUB_LIMIT = 40  # a used skill referencing more than this many skills is a hub (router/preamble)
CMD_NAME_RE = re.compile(r"<command-name>/([^<]+)</command-name>")
SKILL_MARKER_RE = re.compile(r'"name"\s*:\s*"Skill"')
SKILL_INPUT_RE = re.compile(r'"skill"\s*:\s*"([^"]+)"')
TIMESTAMP_RE = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
MCP_PLUGIN_RE = re.compile(r'"name"\s*:\s*"mcp__plugin_([^"_]+)_')
SUBAGENT_PLUGIN_RE = re.compile(r'"subagent_type"\s*:\s*"([^":]+):')
STRUCTURAL_KEYS = {"plugins", "repositories", "skills", "commands", "mcpServers"}
SAFE_RE = re.compile(r"^[A-Za-z0-9_.:@/~<>+ -]{1,200}$")
UNSAFE_NAME = "<unsafe name>"


def safe(text):
    """Report-safe form of a filesystem-derived name, plugin id, label or path.

    These values come from directory names, file stems, installed_plugins.json
    keys and project dirs (cwd may be an untrusted clone), and the Markdown
    report is read by an agent. Anything outside the whitelist (newlines,
    backticks, control characters, other Markdown) becomes <unsafe name> so it
    cannot inject text into the report; callers print no offload command line
    for such items. JSON keeps the raw values.
    """
    text = str(text)
    return text if SAFE_RE.fullmatch(text) else UNSAFE_NAME


def read_text(path):
    """Return file text, or None when missing/unreadable/undecodable."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def read_json(path):
    text = read_text(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def is_inside(path, roots):
    path = os.path.realpath(path)
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def parse_frontmatter(text):
    """Tolerant YAML-ish frontmatter: key: value (quoted or not) and | /> blocks."""
    meta, key, block = {}, None, False
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return meta
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line[:1].isspace():
            m = re.match(r"^([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)$", line)
            if m:
                key, value = m.group(1), m.group(2).strip()
                block = value in ("|", "|-", ">", ">-")
                meta[key] = [] if block else strip_quotes(value)
                continue
        if key is not None and block and line[:1].isspace():
            meta[key].append(line.strip())
    return {k: (" ".join(v) if isinstance(v, list) else v) for k, v in meta.items()}


def strip_quotes(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def token_cost(name, description):
    """Approximate per-turn cost of the name + description listing."""
    return math.ceil((len(name) + len(description or "")) / 4)


def short_plugin_name(plugin):
    """Plugin short name: the part of plugin@marketplace before @."""
    return plugin.split("@", 1)[0] if plugin else plugin


def detect_provides(base):
    """Non-skill things a plugin install provides, so a disable warning can name them."""
    base = Path(base)
    manifest = None
    for rel in (os.path.join(".claude-plugin", "plugin.json"), "plugin.json"):
        data = read_json(base / rel)
        if isinstance(data, dict):
            manifest = data
            break
    provides = []
    if (base / "hooks").is_dir() or (manifest is not None and "hooks" in manifest):
        provides.append("hooks")
    if (base / ".mcp.json").is_file() or (manifest is not None and "mcpServers" in manifest):
        provides.append("MCP servers")
    if any((base / "agents").glob("*.md")):
        provides.append("agents")
    return provides


def make_record(target, kind, name, plugin=None, enabled=True, skill=True, broken=False):
    """Inventory entry for a skill dir (with SKILL.md) or a command .md file.

    plugin is the full id (plugin@marketplace, as keyed in installed_plugins.json).
    Records are named with the plugin SHORT name (before @) because Claude Code
    invokes plugin skills as <short>:<skill>; plugin_id keeps the full id.
    """
    md = target / "SKILL.md" if skill else target
    text = read_text(md) if not broken else None
    broken = broken or text is None
    desc = "" if broken else str(parse_frontmatter(text).get("description", "") or "")
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest() if not broken else ""
    marketplace = None
    if plugin and "@" in plugin:
        marketplace = plugin.split("@", 1)[1]
    full = "%s:%s" % (short_plugin_name(plugin), name) if plugin else name
    return {
        "name": full,
        "unsafe_name": safe(full) != full,
        "kind": kind,
        "plugin": plugin,
        "plugin_id": plugin,
        "marketplace": marketplace,
        "location": str(target.parent),
        "dir": str(target),
        "path": str(md),
        "realpath": os.path.realpath(str(target)),
        "is_symlink": target.is_symlink(),
        "description": desc,
        "description_chars": len(desc),
        "sha256": sha,
        "enabled": enabled,
        "broken": broken,
    }


def scan_skill_dir(base, kind, plugin=None, enabled=True):
    records = []
    if not base.is_dir():
        return records
    for child in sorted(base.iterdir()):
        if child.is_dir():
            records.append(make_record(child, kind, child.name, plugin, enabled,
                                       skill=True, broken=not (child / "SKILL.md").exists()))
    return records


def scan_commands(base, kind, plugin=None, enabled=True):
    if not base.is_dir():
        return []
    return [make_record(cmd, "command" if kind == "command" else "plugin-command", cmd.stem,
                        plugin, enabled, skill=False)
            for cmd in sorted(base.glob("*.md"))]


def find_install_paths(obj, parent_name, out):
    """Recursively collect (plugin name, install path) from any JSON shape."""
    if isinstance(obj, dict):
        for key in ("installPath", "install_path", "installLocation", "location"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                out.append((parent_name, value))
                break
        for key, value in obj.items():
            child = key if (isinstance(value, (dict, list)) and key not in STRUCTURAL_KEYS) else parent_name
            find_install_paths(value, child, out)
    elif isinstance(obj, list):
        for value in obj:
            find_install_paths(value, parent_name, out)


def load_enabled_map(config):
    """enabledPlugins map from settings.json, keyed by short and full name."""
    data = read_json(Path(config) / "settings.json")
    out = {}
    if isinstance(data, dict) and isinstance(data.get("enabledPlugins"), dict):
        for key, value in data["enabledPlugins"].items():
            out[key] = bool(value)
            out[str(key).split("@", 1)[0]] = bool(value)
    return out


def scan_plugins(config, warnings):
    records = []
    enabled_map = load_enabled_map(config)
    entries = []
    data = read_json(Path(config) / "plugins" / "installed_plugins.json")
    if data is not None:
        find_install_paths(data, None, entries)
    seen = set()
    cleaned = []
    for name, install_path in entries:
        real = os.path.realpath(os.path.expanduser(install_path))
        if real not in seen:
            seen.add(real)
            cleaned.append((name, real))
    if cleaned:
        for name, real in cleaned:
            base = Path(real)
            if not base.is_dir():
                warnings.append("plugin install path missing: %s" % real)
                continue
            pname = name or base.name
            enabled = enabled_map.get(pname, True)
            provides = detect_provides(base)
            new = scan_skill_dir(base / "skills", "plugin", pname, enabled)
            new += scan_commands(base / "commands", "plugin", pname, enabled)
            for rec in new:
                rec["provides"] = provides
            records += new
        return records
    cache = Path(config) / "plugins" / "cache"
    if not cache.is_dir():
        return records
    for pattern, scan in ((os.path.join("skills", "*", "SKILL.md"), scan_skill_dir),
                          (os.path.join("commands", "*.md"), scan_commands)):
        for found in sorted(cache.rglob(pattern)):
            parts = found.relative_to(cache).parts
            # plugin dir = everything before the skills/ or commands/ component
            idx = next((i for i, p in enumerate(parts) if p in ("skills", "commands")), None)
            plugin_parts = parts[:idx] if idx is not None else ()
            pname = plugin_parts[-1] if plugin_parts else cache.name
            enabled = enabled_map.get(pname, True)
            provides = detect_provides(cache.joinpath(*plugin_parts) if plugin_parts else cache)
            if scan is scan_skill_dir:
                rec = make_record(found.parent, "plugin", found.parent.name, pname, enabled)
                rec["provides"] = provides
                records.append(rec)
            else:
                new = [make_record(found, "plugin-command", found.stem, pname, enabled, skill=False)]
                for rec in new:
                    rec["provides"] = provides
                records += new
    return records


def collect_inventory(configs, projects, roots, warnings):
    records = []
    for config in configs:
        cpath = Path(config)
        if not cpath.is_dir():
            warnings.append("config dir missing: %s" % cpath)
            continue
        records += scan_skill_dir(cpath / "skills", "user")
        records += scan_commands(cpath / "commands", "command")
        records += scan_plugins(cpath, warnings)
    for project in projects:
        ppath = Path(project)
        if not ppath.is_dir():
            warnings.append("project dir missing: %s" % ppath)
            continue
        records += scan_skill_dir(ppath / ".claude" / "skills", "project")
    for root in roots:
        rpath = Path(root)
        if not rpath.is_dir():
            warnings.append("skills root missing: %s" % rpath)
            continue
        records += scan_skill_dir(rpath, "shared")
    return records


# --------------------------------------------------------------------------
# usage from transcripts (names and counts only; text is never stored)
# --------------------------------------------------------------------------


def iter_skill_inputs(obj):
    """Yield skill names from Skill tool_use blocks in parsed transcript JSON."""
    if isinstance(obj, dict):
        if obj.get("name") == "Skill" and isinstance(obj.get("input"), dict):
            skill = obj["input"].get("skill")
            if isinstance(skill, str) and skill:
                yield skill
        for value in obj.values():
            yield from iter_skill_inputs(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from iter_skill_inputs(value)


def find_timestamp(obj):
    if isinstance(obj, dict):
        ts = obj.get("timestamp")
        if isinstance(ts, str):
            return ts
        for value in obj.values():
            ts = find_timestamp(value)
            if ts:
                return ts
    elif isinstance(obj, list):
        for value in obj:
            ts = find_timestamp(value)
            if ts:
                return ts
    return None


def record_line(line, usage, last_used):
    if "Skill" not in line and "<command-name>" not in line:
        return
    names = set()
    if "<command-name>" in line:
        names.update(m.group(1).lstrip("/") for m in CMD_NAME_RE.finditer(line))
    obj = None
    if SKILL_MARKER_RE.search(line):
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        if obj is not None:
            names.update(iter_skill_inputs(obj))  # trust the structured parse
        else:  # tolerate lines that are not valid JSON
            names.update(m.group(1) for m in SKILL_INPUT_RE.finditer(line))
    if not names:
        return
    ts = find_timestamp(obj) if obj is not None else None
    if ts is None:
        m = TIMESTAMP_RE.search(line)
        ts = m.group(1) if m else None
    date = ts[:10] if isinstance(ts, str) and len(ts) >= 10 else None
    for name in names:
        usage[name] = usage.get(name, 0) + 1
        if date and (name not in last_used or date > last_used[name]):
            last_used[name] = date


def record_plugin_activity(line, activity):
    """Count per-plugin MCP tool calls and subagent calls (names and counts only).

    MCP tool names look like mcp__plugin_<plugin>_<server>__<tool>; the plugin
    short name is the part between mcp__plugin_ and the next underscore (plugin
    names may contain - but not _). Subagent calls carry <plugin>:<agent> in
    "subagent_type"; bare types without a plugin prefix never count.
    """
    if "mcp__plugin_" in line:
        for m in MCP_PLUGIN_RE.finditer(line):
            entry = activity.setdefault(m.group(1), {"mcp": 0, "agents": 0})
            entry["mcp"] += 1
    if "subagent_type" in line:
        for m in SUBAGENT_PLUGIN_RE.finditer(line):
            entry = activity.setdefault(m.group(1), {"mcp": 0, "agents": 0})
            entry["agents"] += 1


def scan_usage(configs, days):
    """Count Skill invocations per name plus per-plugin MCP/subagent activity."""
    cutoff = time.time() - days * 86400
    usage, last_used, activity = {}, {}, {}
    for config in configs:
        projects_dir = Path(config) / "projects"
        if not projects_dir.is_dir():
            continue
        for path in sorted(projects_dir.glob(os.path.join("*", "*.jsonl"))):
            try:
                if path.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        try:
                            record_line(line, usage, last_used)
                            record_plugin_activity(line, activity)
                        except (OSError, ValueError):
                            continue
            except OSError:
                continue  # vanished or unreadable mid-scan
    return usage, last_used, activity


# --------------------------------------------------------------------------
# shared sources and find-links
# --------------------------------------------------------------------------


def flag_shared_sources(records):
    """Flag skills whose real files live outside the tree they were found in.

    Example: a user skill in <config>/skills that is a symlink into a shared
    root used by several agent tools. --find-links adds link counts on top.
    """
    for rec in records:
        if rec["broken"] or not rec["enabled"]:
            continue
        if not is_inside(rec["realpath"], [rec["location"]]):
            rec.setdefault("flags", []).append("shared_source")


class _BudgetExceeded(Exception):
    pass


def _symlinks_under_home(home, deadline):
    links = []
    for dirpath, dirnames, filenames in os.walk(home, onerror=lambda err: None):
        rel = os.path.relpath(dirpath, home)
        depth = 0 if rel == os.curdir else rel.count(os.sep) + 1
        if depth >= 5:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames
                           if d not in ("node_modules", ".git", "Containers")
                           and d.lower() not in ("cache", "caches")]
        for name in dirnames + filenames:
            candidate = os.path.join(dirpath, name)
            try:
                if os.path.islink(candidate):
                    links.append(candidate)
            except OSError:
                continue
        if time.monotonic() > deadline:
            raise _BudgetExceeded
    return links


def find_links(records, config_strs, budget_seconds=20.0):
    """Walk $HOME (max depth 5) for symlinks pointing at inventoried skill dirs."""
    warnings = []
    home = os.environ.get("HOME")
    if not home or not os.path.isdir(home):
        return ["--find-links: HOME is not set or not a directory; skipped"]
    targets = {}
    for rec in records:
        if not rec["broken"] and rec["enabled"]:
            targets.setdefault(os.path.realpath(rec["realpath"]), []).append(rec)
    link_counts = {}
    try:
        links = _symlinks_under_home(home, time.monotonic() + budget_seconds)
    except _BudgetExceeded:
        warnings.append("--find-links: 20s time budget hit, results are partial")
        links = []
    for link in links:
        abs_link = os.path.abspath(link)  # no symlink resolution: the link itself is the Claude side
        if any(abs_link == root or abs_link.startswith(root + os.sep) for root in config_strs):
            continue
        try:
            target = os.path.realpath(link)
        except OSError:
            continue
        if target in targets:
            link_counts[target] = link_counts.get(target, 0) + 1
    for target, count in sorted(link_counts.items()):
        for rec in targets[target]:
            rec["shared_links"] = rec.get("shared_links", 0) + count
            flags = rec.setdefault("flags", [])
            if "shared_source" not in flags:
                flags.append("shared_source")
    return warnings


# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------


def usage_names(rec):
    """Transcript name forms that credit this record, in match order.

    Plugin skills: the short namespaced form (<short>:<skill>, how Claude Code
    invokes them), then the full plugin@marketplace:skill form, then the bare
    name. Plain records: their name and, when namespaced, the bare name.
    """
    base = rec["name"].split(":", 1)[1] if ":" in rec["name"] else None
    names = [rec["name"]]
    if rec.get("plugin_id") and base:
        names.append("%s:%s" % (rec["plugin_id"], base))
    if base:
        names.append(base)
    return list(dict.fromkeys(names))  # dedupe when plugin_id has no marketplace


def skill_uses(rec, usage):
    return sum(usage.get(name, 0) for name in usage_names(rec))


def skill_last_used(rec, last_used):
    dates = [last_used[n] for n in usage_names(rec) if n in last_used]
    return max(dates) if dates else None


# Reference forms worth counting, scanned in one pass per used SKILL.md:
# /name, `name`, plugin:name, Skill("name") and "skill": "name".
CANDIDATE_RE = re.compile(
    r"(?<![\w-])/([\w][\w-]*)"                     # slash form: /name
    r"|`([\w][\w-]*)`"                             # backticked: `name`
    r"|(?<![\w.-])([\w-]+):([\w-]+)"               # namespaced: plugin:base
    r'|Skill\s*\(\s*["\']?([\w:-]+)'               # Skill call: Skill(name)
    r'|["\']skill["\']\s*:\s*"([\w:-]+)"'          # JSON Skill input: "skill": "name"
)


def scan_candidates(text):
    """Reference forms found in a used skill's SKILL.md. Bare words never count."""
    cand = {"slash": set(), "back": set(), "ns_full": set(), "ns_bases": set(), "call": set()}
    for m in CANDIDATE_RE.finditer(text):
        slash, back, plug, base, call1, call2 = m.groups()
        if slash:
            cand["slash"].add(slash)
        if back:
            cand["back"].add(back)
        if plug is not None and base:
            cand["ns_full"].add("%s:%s" % (plug, base))
            cand["ns_bases"].add(base)
        if call1:
            cand["call"].add(call1)
        if call2:
            cand["call"].add(call2)
    return cand


def references_skill(rec_name, cand):
    """Does a used skill reference rec_name? Plugin skills accept fewer forms."""
    if ":" in rec_name:
        base = rec_name.split(":", 1)[1]
        return (rec_name in cand["slash"] or rec_name in cand["ns_full"]
                or base in cand["slash"] or rec_name in cand["call"] or base in cand["call"])
    return (rec_name in cand["slash"] or rec_name in cand["back"]
            or rec_name in cand["ns_bases"] or rec_name in cand["call"])


def duplicate_groups(loaded):
    """Group by identical name (2+ locations), then identical SKILL.md content."""
    groups, assigned = [], set()
    by_name = {}
    for rec in loaded:
        if not rec["broken"]:
            by_name.setdefault(rec["name"], []).append(rec)
    for name in sorted(by_name):
        if len(by_name[name]) > 1:
            groups.append({"reason": "same name in %d locations" % len(by_name[name]),
                           "members": by_name[name]})
            assigned.update(id(m) for m in by_name[name])
    by_sha = {}
    for rec in loaded:
        if not rec["broken"] and rec["sha256"] and id(rec) not in assigned:
            by_sha.setdefault(rec["sha256"], []).append(rec)
    for sha in sorted(by_sha):
        if len(by_sha[sha]) > 1:
            groups.append({"reason": "identical SKILL.md content", "members": by_sha[sha]})
            assigned.update(id(m) for m in by_sha[sha])
    for group in groups:
        keeper = sorted(group["members"], key=lambda m: (
            0 if m.get("class") == "used" else (1 if m.get("class") == "referenced" else 2),
            1 if m["is_symlink"] else 0, len(m["path"]), m["path"]))[0]
        group["keep"] = keeper["path"]
        for member in group["members"]:
            member["keep"] = member is keeper or member.get("class") in ("used", "referenced")
            if "class" not in member:
                member["class"] = "duplicate"
    # a group whose every member is kept costs nothing to remove: not a duplicate finding
    return [g for g in groups if any(not m.get("keep") for m in g["members"])]


def analyze(records, usage, last_used, desc_limit):
    """Assign per-skill counts, tokens, flags and exactly one primary class."""
    for rec in records:
        rec["uses"] = skill_uses(rec, usage)
        rec["last_used"] = skill_last_used(rec, last_used)
        rec["tokens"] = token_cost(rec["name"], rec["description"])
        rec["flags"] = rec.get("flags", [])
        rec["keep"] = False
        rec["kept_by"] = None
        rec["shared_links"] = rec.get("shared_links", 0)
        if rec["description_chars"] > desc_limit and "oversized" not in rec["flags"]:
            rec["flags"].append("oversized")
        if not rec["enabled"]:
            rec["class"] = "disabled"  # loaded nowhere, costs nothing
    loaded = [r for r in records if r["enabled"]]
    hubs = []
    used_texts = []
    for rec in loaded:  # 1. used
        if rec["uses"] > 0:
            rec["class"] = "used"
            if not rec["broken"]:
                text = read_text(rec["path"])
                if text:
                    used_texts.append((rec["name"], text))
    for used_name, text in used_texts:  # 2. referenced: named via an explicit form
        cand = scan_candidates(text)
        refs = {r["name"] for r in loaded if r["name"] != used_name and references_skill(r["name"], cand)}
        if len(refs) > HUB_LIMIT:  # hub: router/preamble listing everything; ignore its references
            hubs.append({"name": used_name, "references": len(refs)})
        else:
            for rec in loaded:
                if "class" not in rec and rec["name"] in refs:
                    rec["class"], rec["kept_by"] = "referenced", used_name
    groups = duplicate_groups(loaded)
    for rec in loaded:  # 4. everything else
        if "class" not in rec:
            rec["class"] = "broken" if rec["broken"] else "unused"
    return loaded, groups, hubs


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------


def archive_for(rec, config_strs):
    for root in config_strs:
        if is_inside(rec["path"], [root]):
            return os.path.join(root, "skills-archive")
    return None


def display_path(path, config_dirs):
    """Shorten a path for display: <config>/ (or basename) inside config dirs, ~ for HOME."""
    p = str(path)
    if len(config_dirs) == 1:
        c = config_dirs[0]
        if p == c:
            return "<config>"
        if p.startswith(c + os.sep):
            return "<config>" + p[len(c):]
    else:
        for c in config_dirs:
            if p == c:
                return os.path.basename(c)
            if p.startswith(c + os.sep):
                return os.path.basename(c) + p[len(c):]
    home = os.path.realpath(os.path.expanduser("~"))
    if home and home != os.sep and (p == home or p.startswith(home + os.sep)):
        p = "~" + p[len(home):]
    return p


def unused_groups(loaded, config_dirs, plugin_activity=None):
    """Group unused skills by location: config skills dir, commands dir, plugin, project/shared root."""
    plugin_activity = plugin_activity or {}
    grouped = {}
    for rec in sorted([r for r in loaded if r["class"] == "unused"],
                      key=lambda r: (-r["description_chars"], r["name"])):
        if rec["kind"].startswith("plugin"):
            key = "plugin %s" % rec["plugin"]
            loc = rec["location"]
        else:
            key = rec["location"]
            loc = rec["location"]
        g = grouped.setdefault(key, {"label": key if key.startswith("plugin ") else display_path(loc, config_dirs),
                                     "location": loc, "members": []})
        g["members"].append(rec)
    groups = sorted(grouped.values(),
                    key=lambda g: (-sum(m["tokens"] for m in g["members"]), g["label"]))
    for g in groups:
        g["count"] = len(g["members"])
        g["tokens"] = sum(m["tokens"] for m in g["members"])
        if any("provides" in m for m in g["members"]):  # plugin group
            seen = []
            for m in g["members"]:
                for p in m.get("provides", []):
                    if p not in seen:
                        seen.append(p)
            g["provides"] = seen  # detection order: hooks, MCP servers, agents
        if g["label"].startswith("plugin "):
            act = plugin_activity.get(short_plugin_name(g["label"][7:]), {})
            g["plugin_activity"] = {"mcp": act.get("mcp", 0), "agents": act.get("agents", 0)}
    return groups


def class_totals(records, loaded):
    """Per-class count and tokens/turn. Duplicate counts extra copies only."""
    totals = {}
    for cls in ("used", "referenced", "unused", "broken"):
        rows = [r for r in loaded if r["class"] == cls]
        totals[cls] = {"count": len(rows), "tokens": sum(r["tokens"] for r in rows)}
    extras = [r for r in loaded if r["class"] == "duplicate" and not r["keep"]]
    totals["duplicate"] = {"count": len(extras), "tokens": sum(r["tokens"] for r in extras)}
    dis = [r for r in records if r["class"] == "disabled"]
    totals["disabled"] = {"count": len(dis), "tokens": sum(r["tokens"] for r in dis)}
    return totals


def _dup_group_line(group, config_dirs):
    members = group["members"]
    keep = next(m for m in members if m.get("keep"))
    extras = [m for m in members if not m.get("keep")]
    return "- `%s`: keep `%s`, extra copies at %s" % (
        safe(keep["name"]), safe(display_path(keep["path"], config_dirs)),
        ", ".join("`%s`" % safe(display_path(m["path"], config_dirs)) for m in extras))


def render_markdown(data, full=False):
    skills = data["skills"]
    s = data["summary"]
    cfg = data["config_dirs"]
    out = ["# Skill audit", "",
           "**%d skills loaded, %d used in the last %d days, about %d tokens per turn, "
           "about %d tokens/turn of potential savings.** Token numbers are approximations "
           "(about one token per 4 characters of name + description)."
           % (s["loaded_skills"], s["used_skills"], data["days"], s["tokens_per_turn"],
              s["potential_savings_tokens"])]

    def sec(title):
        out.extend(["", "## " + title, ""])

    sec("Classes")
    out += ["| Class | Skills | Tokens/turn |", "|---|---|---|"]
    for cls, label in (("used", "Used"), ("referenced", "Referenced"), ("duplicate", "Duplicates (extra copies)"),
                       ("unused", "Unused"), ("broken", "Broken"), ("disabled", "Disabled")):
        t = data["class_totals"][cls]
        out.append("| %s | %d | ~%d |" % (label, t["count"], t["tokens"]))

    merged = {}
    for rec in skills:
        if rec["class"] == "used":
            merged.setdefault(rec["name"], []).append(rec)
    rows = sorted(merged.items(), key=lambda kv: (-sum(r["uses"] for r in kv[1]), kv[0]))
    sec("Used (top %d)" % min(15, len(rows)))
    if rows:
        for name, recs in rows[:15]:
            kinds = ", ".join(sorted({r["kind"] for r in recs}))
            uses = sum(r["uses"] for r in recs)
            last = max([r["last_used"] for r in recs if r["last_used"]] or ["unknown"])
            out.append("- `%s` (%s, %d use%s, last %s%s)" % (
                safe(name), kinds, uses, "" if uses == 1 else "s", safe(last),
                ", %d copies" % len(recs) if len(recs) > 1 else ""))
    else:
        out.append("- none")

    groups = data["_unused_groups"]
    sec("Unused by location")
    if groups:
        for g in groups:
            out.append("### %s (%d skills, ~%d tokens/turn)" % (safe(g["label"]), g["count"], g["tokens"]))
            names = ["`%s`" % safe(m["name"]) for m in g["members"][:10]]
            out.append("- " + ", ".join(names))
            if g["count"] > 10:
                out.append("- and %d more" % (g["count"] - 10))
    else:
        out.append("- none")

    detail = data["_dup_detail"]
    extras = data["class_totals"]["duplicate"]
    sec("Duplicates")
    if detail:
        out.append("%d group(s), %d extra copies, ~%d tokens/turn" % (len(detail), extras["count"], extras["tokens"]))
        for group in sorted(detail, key=lambda g: g["keep"])[:15]:
            out.append(_dup_group_line(group, cfg))
    else:
        out.append("- none")

    oversized = sorted([r for r in skills if "oversized" in r["flags"]],
                       key=lambda r: (-r["description_chars"], r["name"]))
    sec("Oversized descriptions (over %d chars)" % data["desc_limit"])
    if oversized:
        out.append("%d oversized; longest:" % len(oversized))
        out += ["- `%s` (%s, %d chars)" % (safe(r["name"]), r["class"], r["description_chars"])
                for r in oversized[:10]]
    else:
        out.append("- none")

    sec("Caveats")
    scanned = "config %s; project %s" % (", ".join(safe(display_path(c, cfg)) for c in cfg),
                                         ", ".join(safe(display_path(p, cfg)) for p in data["project_dirs"]))
    if data["skills_roots"]:
        scanned += "; skills roots %s" % ", ".join(safe(display_path(r, cfg)) for r in data["skills_roots"])
    out += [
        "- Scanned locations: %s. The project dir is scanned because Claude Code loads project "
        "skills from there." % scanned,
        "- Usage comes from Claude Code transcripts in the scanned config dirs only. Usage in other "
        "AI tools (codex, gemini, opencode, kimi, qwen, ...) is NOT visible here.",
        "- Only the last %d days count; older transcripts are ignored." % data["days"],
        "- Token counts are approximations: about one token per 4 characters, covering the name + "
        "description listing only, not skill bodies.",
        "- v1 changes nothing: this script is read-only (it writes only the optional --out file).",
    ]
    skipped = sum(1 for r in skills if r["unsafe_name"])
    if skipped:
        out.append("- Skipped %d unsafe names: filesystem values that failed the safety check are "
                   "shown as %s and get no offload command." % (skipped, UNSAFE_NAME))
    for hub in data["hubs"]:
        out.append("- Hub skill `%s` references %d other skills; treated as a router/preamble and its "
                   "references were ignored (none of them are counted as referenced)." % (safe(hub["name"]), hub["references"]))
    shared = [r for r in skills if "shared_source" in r["flags"]]
    if shared:
        out.append("- Shared sources: %d skill(s) live outside the tree or are linked into other tools "
                   "(%s%s); offloading one removes it from every tool that links to it."
                   % (len(shared), ", ".join("`%s`" % safe(r["name"]) for r in shared[:10]),
                      ", ..." if len(shared) > 10 else ""))
    out += ["- Note: %s" % safe(w) for w in data["warnings"]]

    sec("Next steps")
    steps = []
    plug_unused = {}
    for g in groups:
        if g["label"].startswith("plugin "):
            plug_unused[g["label"][7:]] = g
    enabled_by_plugin = {}
    for r in skills:
        if r["enabled"] and r.get("plugin"):
            enabled_by_plugin.setdefault(r["plugin"], []).append(r)
    for pname, g in sorted(plug_unused.items(), key=lambda kv: -kv[1]["tokens"]):
        enabled = enabled_by_plugin.get(pname, [])
        in_use = sum(1 for r in enabled if r["class"] in ("used", "referenced"))
        act = data["plugin_activity"].get(short_plugin_name(pname), {})
        calls = act.get("mcp", 0) + act.get("agents", 0)
        if in_use:
            # disabling would also remove skills the user still runs: keep, just say so
            steps.append("- plugin %s: %d of %d skills unused, partly in use, keep"
                         % (safe(pname), g["count"], len(enabled)))
        elif calls:
            # its MCP server or subagents ran in the window: disabling would break them
            steps.append("- plugin %s: %d unused skills, but its MCP server/agents were used %d times, keep"
                         % (safe(pname), g["count"], calls))
        else:
            line = "- Disable plugin %s: %d unused skills, ~%d tokens/turn" % (safe(pname), g["count"], g["tokens"])
            if g.get("provides"):
                line += "; disabling also removes its %s" % ", ".join(g["provides"])
            steps.append(line)
    for g in groups:
        if not g["label"].startswith("plugin "):
            steps.append("- Offload %d unused skills from %s: ~%d tokens/turn" % (g["count"], safe(g["label"]), g["tokens"]))
    if extras["count"]:
        steps.append("- Remove %d duplicate copies: ~%d tokens/turn" % (extras["count"], extras["tokens"]))
    if not steps:
        steps.append("Nothing to offload: every loaded skill was used, referenced, or is the only copy.")
    if not full and len(steps) > 10:  # the cap is for the default report only
        steps = steps[:10] + ["- ...and %d more suggestions; run with --full for per-skill detail"
                              % (len(steps) - 10)]
    if shared:
        steps.append("- Shared sources: %d skill(s) are linked into other tools; check those tools "
                     "before offloading them." % len(shared))
    steps.append("- v1 changes nothing: you do the moves.")
    out += steps

    if full:
        sec("Referenced (kept)")
        out += ["- `%s` - kept: referenced by `%s`" % (safe(r["name"]), safe(r.get("kept_by", "?")))
                for r in sorted([r for r in skills if r["class"] == "referenced"], key=lambda r: r["name"])] or ["- none"]
        sec("Duplicates (detail)")
        for group in detail:
            out.append("- %s:" % group["reason"])
            for rec in group["members"]:
                if rec.get("keep") and rec["class"] in ("used", "referenced"):
                    tag = "%s, keep" % rec["class"]
                elif rec.get("keep"):
                    tag = "keep"
                else:
                    tag = "offload, ~%d tokens" % rec["tokens"]
                out.append("  - `%s` at `%s` (%s)" % (safe(rec["name"]), safe(rec["path"]), tag))
        sec("Unused (full, largest descriptions first)")
        for g in groups:
            out.append("### %s (%d skills, ~%d tokens/turn)" % (safe(g["label"]), g["count"], g["tokens"]))
            out += ["- `%s` (%d chars, ~%d tokens)%s" % (safe(m["name"]), m["description_chars"], m["tokens"],
                    ", shared source" if "shared_source" in m["flags"] else "") for m in g["members"]]
        sec("Offload candidates (detail)")
        candidates = sorted([r for r in skills if r["class"] == "unused"
                             or (r["class"] == "duplicate" and not r["keep"])],
                            key=lambda r: (-r["tokens"], r["name"]))
        if not candidates:
            out.append("- none")
        for rec in candidates:
            if (rec["unsafe_name"] or safe(rec["path"]) != rec["path"]
                    or safe(rec["dir"]) != rec["dir"]):
                # a command built from an unsafe value could be dangerous: no command line at all
                out.append("- %s: unsafe name or path; no offload command offered." % UNSAFE_NAME)
                continue
            if "shared_source" in rec["flags"]:
                out.append("- `%s` is a shared source (%s); offloading it removes it from every tool that "
                           "links to it (%d link(s) found). Decide manually." % (safe(rec["name"]), rec["class"], rec["shared_links"]))
            elif rec["kind"] in ("plugin", "plugin-command"):
                out.append("- `%s`: disable the whole plugin instead of moving files (in Claude Code: "
                           "/plugin, or set it to false in enabledPlugins in settings.json). Saves ~%d "
                           "tokens/turn." % (safe(rec["name"]), rec["tokens"]))
            else:
                archive = archive_for(rec, cfg)
                offload = rec["path"] if rec["kind"] in ("command", "plugin-command") else rec["dir"]
                if archive:
                    out.append("- `mv '%s' '%s/'` - moves `%s` out of context, reversible, ~%d tokens/turn "
                               "saved." % (safe(offload), safe(archive), safe(rec["name"]), rec["tokens"]))
                else:
                    out.append("- `%s` at `%s`: move it out of the skills root it lives in, reversible, "
                               "~%d tokens/turn saved." % (safe(rec["name"]), safe(rec["dir"]), rec["tokens"]))
        broken = sorted([r for r in skills if r["class"] == "broken"], key=lambda r: r["name"])
        sec("Broken (no readable SKILL.md)")
        out += ["- `%s` at `%s`" % (safe(r["name"]), safe(display_path(r["dir"], cfg))) for r in broken] or ["- none"]
        sec("Disabled plugins (no token cost)")
        by_plugin = {}
        for rec in [r for r in skills if not r["enabled"]]:
            by_plugin.setdefault(rec["plugin"] or rec["location"], []).append(rec)
        out += ["- %s: %s" % (safe(p), ", ".join("`%s`" % safe(r["name"]) for r in rs))
                for p, rs in sorted(by_plugin.items())] or ["- none"]
    out.append("")
    return "\n".join(out)


def build(config_dirs=None, project_dirs=None, skills_roots=None, days=30, desc_limit=300,
          find_links_flag=False):
    warnings = []
    if not config_dirs:
        config_dirs = [os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join("~", ".claude")]
    configs = [str(Path(c).expanduser().resolve()) for c in config_dirs]
    projects = [str(Path(p).expanduser().resolve()) for p in (project_dirs or [os.getcwd()])]
    roots = [str(Path(r).expanduser().resolve()) for r in (skills_roots or [])]
    records = collect_inventory(configs, projects, roots, warnings)
    flag_shared_sources(records)
    if find_links_flag:
        warnings += find_links(records, configs)
    usage, last_used, plugin_activity = scan_usage(configs, days)
    loaded, groups, hubs = analyze(records, usage, last_used, desc_limit)
    savings = sum(r["tokens"] for r in loaded
                  if r["class"] == "unused" or (r["class"] == "duplicate" and not r["keep"]))
    detail = [{"reason": g["reason"], "keep": g["keep"], "members": g["members"]} for g in groups]
    data = {
        "tool": TOOL,
        "schema_version": SCHEMA_VERSION,
        "days": days,
        "desc_limit": desc_limit,
        "config_dirs": configs,
        "project_dirs": projects,
        "skills_roots": roots,
        "find_links": bool(find_links_flag),
        "warnings": warnings,
        "summary": {
            "loaded_skills": len(loaded),
            "used_skills": len([r for r in loaded if r["class"] == "used"]),
            "tokens_per_turn": sum(r["tokens"] for r in loaded),
            "potential_savings_tokens": savings,
        },
        "class_totals": class_totals(records, loaded),
        "plugin_activity": plugin_activity,
        "groups": [dict({"label": g["label"], "location": g["location"], "count": g["count"],
                         "tokens": g["tokens"]},
                        **({"provides": g["provides"]} if "provides" in g else {}),
                        **({"plugin_activity": g["plugin_activity"]} if "plugin_activity" in g else {}))
                   for g in unused_groups(loaded, configs, plugin_activity)],
        "_unused_groups": unused_groups(loaded, configs, plugin_activity),
        "hubs": hubs,
        "skills": sorted(records, key=lambda r: (r["class"], r["name"], r["path"])),
        "duplicate_groups": [
            {"reason": d["reason"], "keep": d["keep"], "members": [m["path"] for m in d["members"]]}
            for d in detail
        ],
        "_dup_detail": detail,
    }
    return data


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="skill_audit",
        description="Report which installed Claude Code skills are used, duplicated or unused, "
        "and what they cost in context tokens. Report-only.")
    parser.add_argument("--config-dir", action="append", metavar="DIR",
                        help="Claude config dir (repeatable). Default: $CLAUDE_CONFIG_DIR or ~/.claude")
    parser.add_argument("--project-dir", action="append", metavar="DIR",
                        help="project dir whose .claude/skills count (repeatable). Default: cwd")
    parser.add_argument("--skills-root", action="append", metavar="DIR",
                        help="extra shared skill source (repeatable), e.g. ~/.agents/skills")
    parser.add_argument("--days", type=int, default=30, metavar="N", help="usage window (default 30)")
    parser.add_argument("--desc-limit", type=int, default=300, metavar="N",
                        help="flag descriptions longer than N chars (default 300)")
    parser.add_argument("--find-links", action="store_true",
                        help="walk $HOME (max depth 5, 20s budget) for symlinks sharing skills into other tools")
    parser.add_argument("--full", action="store_true",
                        help="append the per-skill detail sections to the report")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of Markdown")
    parser.add_argument("--out", metavar="FILE", help="also write the report to FILE")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    data = build(
        config_dirs=args.config_dir,
        project_dirs=args.project_dir,
        skills_roots=args.skills_root,
        days=args.days,
        desc_limit=args.desc_limit,
        find_links_flag=args.find_links,
    )
    text = json.dumps({k: v for k, v in data.items() if not k.startswith("_")}, indent=2) \
        if args.json else render_markdown(data, full=args.full)
    print(text)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as err:
            print("skill_audit: cannot write %s: %s" % (args.out, err), file=sys.stderr)
            return 2
        print("skill_audit: report written to %s" % args.out, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
