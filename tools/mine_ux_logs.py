#!/usr/bin/env python3
"""Write a compact Markdown report of mill/rco CLI errors, retries, and output sizes.

Reads local tw logs through an existing snapshot.py parser, optional aed
transcripts, and rco shadow logs. Writes the report to stdout."""
from __future__ import annotations
import argparse, datetime as dt, ipaddress, importlib.util, json, os, re, shlex, shutil
import sqlite3, subprocess, sys, time
from collections import defaultdict, deque
from pathlib import Path

sys.dont_write_bytecode = True
HOME = Path.home()
CAP = 16384

def ipv6(s):
    try:
        ipaddress.IPv6Address(s)
        return True
    except ValueError:
        return False

def excluded_set(a):
    return {str(d).strip().casefold() for d in (getattr(a, "exclude_desk", None) or [])}

def is_excluded(desk, excluded):
    return desk is not None and str(desk).strip().casefold() in excluded

def scrub(value):
    s = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value if value is not None else ""))
    s = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", "[redacted]", s, flags=re.S)
    s = re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[email]", s)
    s = re.sub(r"(?i)\b(?:https?|wss?|ftp|ssh)://[^\s\"'<>]+",
               lambda m: "[redacted-url]" if re.search(r"(?i)hook|token|secret|key=|auth|signature|[?@]", m[0])
               else re.sub(r"(\d{1,3}\.){3}\d{1,3}", "[host]", m[0]), s)
    s = re.sub(r"(?i)\b(?:proxy-)?authorization[\"']?\s*[:=]\s*[^\r\n]+", "Authorization: [redacted]", s)
    s = re.sub(r"(?i)\b(?:set-cookie|cookie)[\"']?\s*[:=]\s*[^\r\n]+", "cookie: [redacted]", s)
    s = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", s)
    names = r"[\w-]*(?:token|secret|password|passwd|api[_-]?key|release[_-]?key|private[_-]?key|credential|webhook|cookie)[\w-]*"
    s = re.sub(r"(?i)(\b(?:" + names + r"|key)\b[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)", r"\1[redacted]", s)
    s = re.sub(r"(?i)(--(?:" + names + r"|key|link)\s+)(?:\"[^\"]*\"|'[^']*'|\S+)", r"\1[redacted]", s)
    s = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]*|github_pat_[A-Za-z0-9_]*|xox[a-z]-[A-Za-z0-9-]+|AKIA[A-Z0-9]{12,}|sk-[A-Za-z0-9_-]{12,})", "[redacted]", s)
    s = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?", "[redacted]", s)
    s = re.sub(r"/(?:home|Users)/[^/\s\"']+", "~", s)
    s = re.sub(r"(?i)\b[A-Z]:[\\/]+Users[\\/]+[^\\/\s\"']+", "~", s)
    s = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "[ip]", s)
    s = re.sub(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])",
               lambda m: "[ip]" if ipv6(m[0]) else m[0], s)
    s = re.sub(r"\b[A-Za-z0-9_+/=-]{32,}\b", lambda m: "[redacted]" if re.search(r"\d", m[0]) else m[0], s)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", s)

def clean(v, n=140):
    s = " ".join(scrub(v).split())
    return s if len(s) <= n else s[:n-1] + chr(0x2026)

def ts(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            return float(v) / 1000 if v > 100_000_000_000 else float(v)
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d.timestamp()
    except (ValueError, OverflowError, OSError):
        return None

_WIN_PATH_START = r"(?:[A-Za-z]:\\|\\\\(?=[^\\/\s])|\.\.?\\)"
_COMMAND_PARTS = re.compile(
    r"""'[^']*'|"[^"]*"|(?<![^\s=;&|])""" + _WIN_PATH_START + r"""[^\s'";&|]*"""
)

def literal_windows_paths(s):
    # POSIX shlex removes backslashes; keep them in Windows paths while
    # retaining normal quote parsing and other POSIX escape sequences.
    def protect(m):
        part = m.group(0)
        if part.startswith("'"):
            return part
        if part.startswith('"') and not re.match(_WIN_PATH_START, part[1:]):
            return part
        return part.replace("\\", "\\\\")
    return _COMMAND_PARTS.sub(protect, s)

def split(s):
    try:
        return shlex.split(literal_windows_paths(s), posix=True)
    except ValueError:
        return s.split()

def direct(argv, depth=0):
    if not argv or depth > 4:
        return None
    a = [str(x) for x in argv]
    while a and re.match(r"^[A-Za-z_]\w*=", a[0]):
        a.pop(0)
    if not a:
        return None
    p = a[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if p in ("tw", "env", "timeout", "nice", "command", "exec", "nohup", "time"):
        i = 1
        while i < len(a):
            x = a[i]
            if x == "--":
                i += 1
                break
            if p == "env" and re.match(r"^[A-Za-z_]\w*=", x):
                i += 1
            elif x.startswith("-"):
                i += 2 if x in ("--card", "--pr", "--cap-bytes", "-u", "--unset", "-C", "-k", "--kill-after", "-s", "--signal", "-n") else 1
            else:
                break
        if p == "timeout":
            i += 1
        r = direct(a[i:], depth+1)
        return (r[0], r[1] or p == "tw") if r else None
    rest = a[1:]
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?|py", p):
        if len(rest) < 2 or rest[0] != "-m":
            return None
        mod = rest[1]
        if mod not in ("rco", "rco.cli", "agent_coord", "agent_coord.__main__"):
            return None
        p = "rco" if mod.startswith("rco") else "mill"
        rest = rest[2:]
    if p in ("bash", "sh", "zsh"):
        for i, x in enumerate(rest[:-1]):
            if x in ("-c", "-lc", "-cl"):
                return shell_command(rest[i+1], depth+1)
        return None
    if p not in ("mill", "rco"):
        return None
    i = 0
    while i < len(rest):
        x = rest[i]
        if x in ("--office", "--format"):
            i += 2
        elif x in ("--json", "--md", "--raw", "-v", "-vv", "--") or x.startswith(("--office=", "--format=")):
            i += 1
        elif x in ("-h", "--help"):
            return p + " help", False
        elif x in ("-V", "--version"):
            return p + " version", False
        elif re.fullmatch(r"[a-z][a-z0-9-]{0,31}|--(?:for|get|search|list)", x):
            return p + " " + clean(x, 35), False
        else:
            return p, False
    return p, False

def shell_command(text, depth=0):
    """Attribute output only when a shell string contains one unambiguous target."""
    if not text or "<<" in text or not re.search(r"mill|rco|agent_coord", text):
        return None
    # shlex punctuation separates commands while preserving quoted separators.
    try:
        lex = shlex.shlex(literal_windows_paths(text.replace("\n", " ; ")), posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        return None
    segs, cur = [], []
    for tok in tokens:
        if tok and all(c in ";&|" for c in tok):
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(cur)
    found = []
    for seg in segs:
        r = direct(seg, depth+1)
        if r:
            found.append(r)
        elif seg[0] not in ("cd", "export", "set", "true", ":"):
            return None
    return found[0] if len(found) == 1 else None

def obj_error(o):
    if not isinstance(o, dict):
        return ""
    if not (o.get("ok") is False or o.get("status") in ("error", "failed", "refused") or
            isinstance(o.get("error"), (str, dict)) and o.get("error")):
        return ""
    code = str(o.get("code") or o.get("class") or "error")
    for k in ("refusal", "error", "message", "detail", "next"):
        v = o.get(k)
        if v:
            if isinstance(v, dict):
                v = v.get("message") or v.get("detail") or json.dumps(v, sort_keys=True)
            return clean(f"{code}: {v}", 300)
    return clean(code, 300)

DIAG = re.compile(
    r"(?i)^(?:(?:mill|rco)(?:\s+[\w-]+)?:\s*(?:.*\b(?:error|failed|refused|invalid|unknown|unrecognized|cannot|can't|not found|no such|ambiguous|requires|required)\b)|"
    r"(?:(?:error|fatal|failed|refused|refusal)(?:\s*:|\s+[0-9a-fA-F-]{8,}|\s*$))|"
    r"unknown (?:command|option|argument|verb)\b|"
    r"unrecognized (?:arguments|option)\b|invalid (?:choice|argument|option)\b|"
    r"[\w.]*(?:Error|Exception):\s|"
    r"(?:\S*/)?(?:bash|sh|env):\s.*(?:not found|No such file)|\S+: command not found$)"
)

def error(text, forced=False):
    text = (text or "").strip()
    if not text:
        return ""
    try:
        o = json.loads(text)
    except ValueError:
        o = None
    if isinstance(o, (dict, list)):
        e = obj_error(o)
        if e:
            return e
        if not forced:
            return ""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    hits = []
    tb = any(x.startswith("Traceback (most recent call last)") for x in lines)
    for line in lines:
        if "shadow classifier skipped" in line:
            continue
        if re.search(r"\bnot an error\b|^rco(?:\s+\w+)?:\s*\w+: exit \d+ means .*the report is complete", line, re.I):
            continue
        if re.match(r"^rco touch: \d+ matched, \d+ unmatched, \d+ ambiguous\b", line):
            continue
        if re.match(r"^rco: tests run_all \d+/\d+", line):
            continue
        if line.startswith("{"):
            try:
                e = obj_error(json.loads(line))
            except ValueError:
                e = ""
                if re.search(r'"ok"\s*:\s*false', line):
                    c = re.search(r'"code"\s*:\s*"([^"]+)"', line)
                    m = re.search(r'"(?:refusal|error|message|next)"\s*:\s*"((?:[^"\\]|\\.)*)', line)
                    e = (c[1] if c else "error") + (": " + m[1] if m else "")
            if e:
                hits.append(e)
        elif not line.startswith(("[", '"')) and DIAG.search(line):
            hits.append(line)
        elif re.search(r": error: (?:argument |unrecognized|the following|invalid)", line):
            hits.append(line)
    hits = [h for h in hits if not re.fullmatch(r"(?i)(?:error|failed|fatal)\s*:\s*.?", h)]
    if not forced:
        # source/code listings are not CLI diagnostics.
        hits = [h for h in hits if not re.match(r"(?i)^(?:failed|failure)\s*:", h)]
    if hits:
        if tb:
            for h in reversed(hits):
                if re.match(r"^[\w.]*(?:Error|Exception):", h):
                    return clean(h, 300)
        return clean(hits[0], 300)
    if forced:
        rest = []
        for line in lines:
            if line.lower().startswith("command:"):
                break
            if re.match(r"(?i)(?:exit code:|command output:|command completed in|shell state|.*cursor_untrusted_data)", line):
                continue
            if line.startswith(chr(96)*3):
                continue
            rest.append(line)
        if rest:
            if rest[0].startswith("usage:"):
                return "usage error (nonzero exit)"
            for line in reversed(rest):
                if re.search(r"(?i)error|fail|refus|invalid|unknown|required|missing|not found", line):
                    return clean(line, 300)
            return clean(rest[0], 300)
    return ""

def signature(s):
    s = scrub(s)
    s = re.sub(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b", "<id>", s)
    s = re.sub(r"(?<!\w)(?:~|\.{1,2})?/[^\s,;\"')\]]+", "<path>", s)
    s = re.sub(r"\b[0-9a-fA-F]{7,}\b", "<id>", s)
    s = re.sub(r"\d+(?:\.\d+)?", "<n>", s)
    s = re.sub(r"(['\"])([^'\"]{1,100})\1",
               lambda m: m[1] + (m[2] if re.fullmatch(r"--?[A-Za-z][\w-]*", m[2]) else "<value>") + m[1], s)
    return " ".join(s.split()).lower()[:140]

def run(desk, cmd, t, source, stream, text="", code=None, failed=False, size=0, capped=False, cap=None, ident=""):
    known = isinstance(code, int) and not isinstance(code, bool)
    if known:
        bad = code != 0
        e = error(text, True) if bad else ""
    else:
        e = error(text, bool(failed))
        bad = bool(failed or e)
    if bad and not e:
        e = f"exit {code} (no error text)" if known else "failed (no error text retained)"
    # rco documents some nonzero exits as completed reports (changes/conflicts found).
    if re.search(r"(?m)^rco(?:\s+\w+)?:\s*\w+: exit \d+ means .*(?:not an error|the report is complete)", text):
        if not e or re.search(r"not an error|the report is complete", e, re.I) or e.startswith("exit "):
            bad, e = False, ""
    return dict(desk=desk, cmd=cmd, t=t, source=source, stream=stream, failed=bad,
                inferred=bool(bad and not known and not failed), error=clean(e, 300),
                size=int(size or 0), capped=bool(capped), cap=cap, id=ident, exit_known=known,
                shadow_skips=len(re.findall("shadow classifier skipped", text)))

def transcript_command(u):
    c = u.get("cmd") or u.get("command") or ""
    if isinstance(c, str):
        c = c.strip()
        if not c:
            return None
        if not c.startswith("{"):
            return shell_command(c)
        try:
            o = json.loads(c)
        except ValueError:
            # truncated exported shell objects: extract only a complete JSON command value.
            m = re.search(r'"command"\s*:\s*("(?:\\.|[^"\\])*")', c)
            if not m:
                return None
            try:
                o = {"command": json.loads(m[1])}
            except ValueError:
                return None
    else:
        o = c
    if not isinstance(o, dict):
        return None
    if isinstance(o.get("command"), str):
        return shell_command(o["command"])
    code = o.get("code")
    if isinstance(code, str):
        tick = chr(96)
        pattern = (r"\b(?:shell|exec|execute)\s*\(\s*\{\s*command\s*:\s*(?:String\.raw)?"
                   r"(" + tick + "[^" + tick + r"]*" + tick + r'|"(?:\\.|[^"\\])*"|' + r"'(?:\\.|[^'\\])*')")
        found = []
        for m in re.finditer(pattern, code, re.S):
            lit = m[1]
            body = lit[1:-1]
            try:
                if lit[0] == tick:
                    if "$" + "{" in body:
                        return None
                elif lit[0] == '"':
                    body = json.loads(lit)
                else:
                    body = body.replace("\\'", "'")
            except ValueError:
                return None
            r = shell_command(body)
            if not r:
                return None
            found.append(r)
        return found[0] if len(found) == 1 else None
    return None

def aed_worker(req):
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import _toml_compat as tomllib
    from agent_efficiency_dashboard.collectors.transcripts import (
        _load_transcript_file, normalize_records, _exit_codes, _flags, _content_text)
    from agent_efficiency_dashboard.analysis.session_diagnostics import _result_failed, _expand
    with open(req["config"], "rb") as f:
        cfg = tomllib.load(f)
    runs, files, warnings = [], set(), 0
    for col in cfg.get("collectors", []):
        if col.get("type") != "transcripts" or not col.get("path"):
            continue
        for p in _expand(str(Path(col["path"]).expanduser())):
            if str(p.resolve()) in files:
                continue
            files.add(str(p.resolve()))
            desk = col.get("project_map", {}).get(p.stem, col.get("project") or "unknown")
            if is_excluded(desk, set(req.get("exclude_desk", []))):
                continue
            try:
                sessions = _load_transcript_file(p)
            except Exception:
                warnings += 1
                continue
            for sid, recs, at, _ in sessions:
                events = normalize_records(recs)
                stamps, last = [], None
                for e in events:
                    t = ts(e.get("ts"))
                    if t is not None:
                        last = t
                    stamps.append(last)
                nxt = at.timestamp() if at else None
                for i in range(len(stamps)-1, -1, -1):
                    if stamps[i] is None:
                        stamps[i] = nxt
                    else:
                        nxt = stamps[i]
                pending = deque()
                for i, e in enumerate(events):
                    k = str(e.get("t") or e.get("type") or "")
                    if k in ("tu", "tool_use", "call"):
                        pending.append((i, e))
                    elif k in ("tr", "tool_result", "result") and pending:
                        ui, u = pending.popleft()
                        t = stamps[ui]
                        if t is None or not req["t0"] <= t < req["t1"]:
                            continue
                        parsed = transcript_command(u)
                        if not parsed:
                            continue
                        codes, flags = _exit_codes(e), _flags(e)
                        bad = _result_failed(e) or bool(e.get("err"))
                        text = str(e.get("err") or e.get("error_message") or
                                   _content_text(e.get("content") if "content" in e else e.get("output")) or "")
                        code = next((x for x in codes if x != 0), codes[0] if codes else None)
                        if bad and code == 0:
                            code = None
                        size = e.get("len") or e.get("chars") or e.get("ch") or len(text.encode())
                        r = run(desk, parsed[0], t, "aed", f"aed:{p.name}:{sid}", text, code, bad,
                                size if isinstance(size, (int, float)) else 0,
                                e.get("truncated") or e.get("trunc") or "truncated" in flags,
                                ident=f"{p.name}:{sid}:{i}")
                        r["wrapped"] = parsed[1]
                        runs.append(r)
    return dict(runs=runs, files=len(files), warnings=warnings)

def read_json(p, warnings):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        warnings["unreadable"] += 1
        return None

def history_rows(data):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("history"), list):
            return history_rows(data["history"])
        if isinstance(data.get("result"), dict):
            return history_rows(data["result"])
        return [dict(x, desk=x.get("desk") or d) for d, rows in data.items()
                if isinstance(rows, list) for x in rows if isinstance(x, dict)]
    return []

FIELDS = ("exit_code", "capped", "cap_bytes", "start", "command", "argv", "out_bytes", "bytes_out")

def merge(dst, src):
    if isinstance(src, dict):
        dst.update({k: src[k] for k in FIELDS if src.get(k) is not None})

def local_meta(d, scanned, warnings):
    meta = defaultdict(dict)
    p = d / "route.tw.runs.json"
    if p.is_file():
        data = read_json(p, warnings)
        scanned.add(str(p.resolve()))
        if isinstance(data, dict):
            for wid, row in data.items():
                if isinstance(row, dict):
                    merge(meta[wid], row.get("undelivered_exit"))
                    merge(meta[wid], row)
    db = d / "route.tw.hops.sqlite"
    if db.is_file():
        con = None
        try:
            con = sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=.2)
            tables = {x[0] for x in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            rows = []
            if "hop_dead" in tables:
                rows += list(con.execute("SELECT watch_id, NULL, body FROM hop_dead ORDER BY id"))
            if "hop" in tables:
                cols = {x[1] for x in con.execute("PRAGMA table_info(hop)")}
                if {"watch_id", "exit_code", "record"} <= cols:
                    rows += list(con.execute("SELECT watch_id, exit_code, record FROM hop ORDER BY id"))
            for wid, code, body in rows:
                try:
                    b = json.loads(body) if body else {}
                except (ValueError, TypeError):
                    b = {}
                if isinstance(b, dict):
                    merge(meta[wid], b)
                    merge(meta[wid], b.get("record"))
                if code is not None:
                    meta[wid]["exit_code"] = code
            scanned.add(str(db.resolve()))
        except (sqlite3.Error, OSError):
            warnings["unreadable"] += 1
        finally:
            if con:
                con.close()
    return meta

def contents(p, snap, warnings):
    try:
        if os.path.getsize(p) <= 128*1024:
            text = snap.read_log({"log": p})
            if text is None:
                raise OSError()
            return text
        with open(p, "rb") as f:
            a = f.read(65536)
            f.seek(-65536, 2)
            b = f.read(65536)
        return a.decode("utf8", "replace") + "\n" + b.decode("utf8", "replace")
    except OSError:
        warnings["unreadable"] += 1
        return ""

def discover_shadow(workspace, warnings):
    cache = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "rco"
    dirs = {cache / "shadow", HOME / ".cache/rco/shadow"}
    found = set()
    if os.environ.get("RCO_FACTS_DB"):
        dirs.add(Path(os.environ["RCO_FACTS_DB"]).expanduser().parent / "shadow")
    for key in ("RCO_SUSPECTS_SHADOW_LOG", "RCO_CONCEPTS_SHADOW_LOG"):
        if os.environ.get(key):
            p = Path(os.environ[key]).expanduser()
            if p.is_file():
                found.add(p.resolve())
    def err(_):
        warnings["unreadable"] += 1
    for dp, dns, _ in os.walk(workspace, onerror=err):
        if os.path.basename(dp) == ".rco":
            if "shadow" in dns:
                dirs.add(Path(dp) / "shadow")
            dns[:] = []
        else:
            dns[:] = [d for d in dns if d not in (".git", "node_modules", "__pycache__", "site-packages")
                      and d != "venv" and not d.endswith("venv")]
    for d in dirs:
        for dp, _, fns in os.walk(d, onerror=err):
            for fn in fns:
                if re.search(r"\.jsonl(?:\.|$)", fn):
                    found.add((Path(dp)/fn).resolve())
    return sorted(found)

def mine(a):
    end = ts(a.until) if a.until else time.time()
    if end is None:
        raise SystemExit("--until must be an ISO timestamp")
    start = end - a.days*86400
    if not a.snapshot or not Path(a.snapshot).expanduser().is_file():
        raise SystemExit("mine_ux_logs: snapshot parser not found; pass --snapshot PATH or set GARDENER_SNAPSHOT")
    spec = importlib.util.spec_from_file_location("snapshot_parser", Path(a.snapshot).expanduser())
    if not spec or not spec.loader:
        raise SystemExit("Cannot load snapshot parser; pass --snapshot PATH to a Python file")
    snap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(snap)
    root = Path(a.mill_home).expanduser()
    excluded = excluded_set(a)
    scanned, warnings, runs = set(), defaultdict(int), []

    worker = None
    if not a.no_aed and a.aed_config:
        py = aed_python()
        if py and Path(a.aed_config).expanduser().is_file():
            worker = subprocess.Popen([str(py), "-B", str(Path(__file__).resolve()), "--_aed-worker"],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            worker.stdin.write(json.dumps(dict(config=str(Path(a.aed_config).expanduser()), t0=start, t1=end,
                                              exclude_desk=sorted(excluded))))
            worker.stdin.close()
            worker.stdin = None
        else:
            warnings["aed_unavailable"] += 1

    dirs = set()
    for prefix in ("*/", "*/*/"):
        for name in ("route.tw.tw-*.log", "route.tw.runs.json"):
            dirs.update(p.parent.resolve() for p in root.glob(prefix+name))
    # Include deeper legacy layouts only when present.
    dirs.update(p.parent.resolve() for p in root.glob("*/*/*/route.tw.tw-*.log"))

    hist = defaultdict(dict)
    rows = []
    history_paths = list(a.history)
    if not history_paths and not a.no_aed:
        # saved daily history supplies exit codes without a live connection.
        for hp in sorted(Path(a.workspace).expanduser().glob("aed-daily-*/mill-history.json")):
            try:
                if hp.is_file() and hp.stat().st_mtime >= start:
                    history_paths.append(str(hp))
            except OSError:
                warnings["unreadable"] += 1
    for hp in history_paths:
        rows.extend(history_rows(read_json(hp, warnings)))
        scanned.add(str(Path(hp).resolve()))
    if a.online:
        since = dt.datetime.fromtimestamp(start, dt.timezone.utc).strftime("%Y-%m-%d")
        for desk in sorted({d.name for d in dirs}):
            if is_excluded(desk, excluded):
                continue
            data, err = snap.history_runs(desk, since)
            if err or data is None:
                warnings["history_unavailable"] += 1
                break
            rows.extend(dict(x, desk=x.get("desk") or desk) for x in data)
    for h in rows:
        if h.get("desk") and h.get("watch_id"):
            merge(hist[str(h["desk"])].setdefault(str(h["watch_id"]), {}), h)

    tw_total, seen = 0, set()
    for d in sorted(dirs):
        desk = d.name
        if is_excluded(desk, excluded):
            continue
        try:
            local = snap.local_runs(str(d.parent), desk, start, end)
        except (OSError, ValueError):
            warnings["unreadable"] += 1
            continue
        meta = local_meta(d, scanned, warnings)
        for wid, h in hist.get(desk, {}).items():
            merge(meta[wid], h)
        present = set()
        for item in local:
            wid = item["watch_id"]
            present.add(wid)
            tw_total += 1
            seen.add((desk, wid))
            scanned.add(str(Path(item["log"]).resolve()))
            if (d/"route").is_file():
                scanned.add(str((d/"route").resolve()))
            m = meta.get(wid, {})
            if item.get("argv") is not None:
                av = snap.split_argv(item["argv"])
                parsed = direct(av) or shell_command(item["argv"])
                if not parsed:
                    base = snap.command_word(av) or ""
                    if base.split(" ")[0] in ("mill", "rco"):
                        parsed = (base, False)
            elif isinstance(m.get("argv"), list):
                parsed = direct(m["argv"])
            else:
                parsed = direct(split(str(m.get("command") or "")))
                warnings["missing_command"] += 1
            if parsed:
                text = contents(item["log"], snap, warnings)
                runs.append(run(desk, parsed[0], item["t"], "tw", f"tw:{d}", text,
                                m.get("exit_code"), size=item.get("bytes_out"), capped=m.get("capped"),
                                cap=m.get("cap_bytes"), ident=wid))
        for wid, m in sorted(meta.items()):
            if wid in present or (desk, wid) in seen:
                continue
            t = ts(m.get("start"))
            if t is None or not start <= t < end:
                continue
            parsed = direct(m["argv"]) if isinstance(m.get("argv"), list) else direct(split(str(m.get("command") or "")))
            if parsed:
                runs.append(run(desk, parsed[0], t, "tw", f"tw:{d}", code=m.get("exit_code"),
                                size=m.get("out_bytes", m.get("bytes_out", 0)), capped=m.get("capped"),
                                cap=m.get("cap_bytes"), ident=wid))
                seen.add((desk, wid))

    back_desks, transport = set(), defaultdict(int)
    back_files = []
    for p in sorted(root.glob("mill-backchannel.log*")):
        try:
            if not p.is_file() or p.stat().st_mtime < start:
                continue
            back_files.append(p)
            scanned.add(str(p.resolve()))
            with p.open(errors="replace") as f:
                for line in f:
                    if " err=" not in line and " verb=" not in line:
                        continue
                    m = re.search(r"\bdesk=(\S+)", line)
                    if m and is_excluded(m[1], excluded):
                        continue
                    if m:
                        back_desks.add(m[1])
                    if " err=" in line:
                        t = ts(line.split(" ", 1)[0])
                        if t is not None and start <= t < end:
                            e = re.search(r"\berr=([A-Za-z_][\w.-]*)", line)
                            transport[clean(e[1], 60) if e else "error"] += 1
        except OSError:
            warnings["unreadable"] += 1
    snap.DESKS = sorted(back_desks)
    snap.BACKCHANNEL = str(root / "mill-backchannel.log")
    back_calls = 0
    if back_files:
        _, cli = snap.backchannel(start, end)
        back_calls = sum(x.get("calls", 0) for x in (cli or {}).values())

    aed_files, duplicates = 0, 0
    if worker:
        try:
            out, _ = worker.communicate(timeout=90)
            if worker.returncode:
                raise ValueError()
            data = json.loads(out)
            aed_files = data["files"]
            warnings["unreadable"] += data["warnings"]
            candidates = defaultdict(list)
            for r in runs:
                candidates[(r["desk"], r["cmd"])].append(r)
            used = set()
            for r in sorted(data["runs"], key=lambda x: (x["t"], x["desk"], x["id"])):
                choices = []
                for j, other in enumerate(candidates[(r["desk"], r["cmd"])]):
                    delta = abs(other["t"]-r["t"])
                    key = (r["desk"], r["cmd"], j)
                    if key not in used and ((r["wrapped"] and delta <= 120) or
                                             (delta <= 5 and other["failed"] == r["failed"])):
                        choices.append((delta, j, other, key))
                if choices:
                    _, _, other, key = min(choices, key=lambda x: (x[0], x[1]))
                    used.add(key)
                    duplicates += 1
                    if not other["exit_known"] and r["failed"]:
                        other.update(failed=True, error=r["error"], inferred=r["inferred"])
                    other["capped"] |= r["capped"]
                else:
                    runs.append(r)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            worker.kill()
            worker.wait()
            warnings["aed_failed"] += 1

    runs = [r for r in runs if not is_excluded(r["desk"], excluded)]
    runs.sort(key=lambda r: (r["t"], r["desk"], r["source"], r["stream"], r["id"]))
    counts, failures, desks = defaultdict(int, {"mill": 0, "rco": 0}), defaultdict(int, {"mill": 0, "rco": 0}), defaultdict(int)
    errors, outputs = {"mill": {}, "rco": {}}, {}
    for r in runs:
        tool = r["cmd"].split()[0]
        counts[tool] += 1
        desks[r["desk"]] += 1
        if r["failed"]:
            failures[tool] += 1
            key = (r["cmd"], signature(r["error"]))
            g = errors[tool].setdefault(key, dict(command=r["cmd"], signature=key[1], count=0,
                                                  desks=set(), sample=r["error"], inferred=0))
            g["count"] += 1
            g["desks"].add(r["desk"])
            g["inferred"] += int(r["inferred"])
        o = outputs.setdefault(r["cmd"], dict(command=r["cmd"], runs=0, total_bytes=0,
                                              max_bytes=0, capped=0, over_cap_size=0))
        o["runs"] += 1
        o["total_bytes"] += r["size"]
        o["max_bytes"] = max(o["max_bytes"], r["size"])
        o["capped"] += int(r["capped"])
        cap = CAP if r["cap"] is None else r["cap"]
        o["over_cap_size"] += int(bool(cap and r["size"] > cap))

    chains, active = [], {}
    def finish(key):
        ch = active.pop(key, [])
        n = sum(x["failed"] for x in ch)
        if n < 2:
            return
        progress = []
        for x in ch:
            s = signature(x["error"]) if x["failed"] else "ok"
            if progress and progress[-1]["result"] == s:
                progress[-1]["count"] += 1
            else:
                progress.append(dict(result=s, count=1))
        chains.append(dict(desk=ch[0]["desk"], command=ch[0]["cmd"], failures=n, retries=len(ch)-1,
                           recovered=not ch[-1]["failed"], source=ch[0]["source"], progression=progress,
                           start=dt.datetime.fromtimestamp(ch[0]["t"], dt.timezone.utc).isoformat()))
    for r in runs:
        key = (r["stream"], r["cmd"])
        if key in active and r["t"]-active[key][-1]["t"] > 300:
            finish(key)
        if r["failed"]:
            active.setdefault(key, []).append(r)
        elif key in active:
            active[key].append(r)
            finish(key)
    for key in sorted(active):
        finish(key)
    chains.sort(key=lambda c: (-c["failures"], not c["recovered"], c["command"], c["desk"], c["start"]))

    shadow, status, locations = defaultdict(int), defaultdict(int, {"fail_open": 0, "skipped": 0, "error": 0, "unscored": 0}), defaultdict(int)
    untimed, unattributed = 0, 0
    for p in discover_shadow(Path(a.workspace).expanduser(), warnings):
        try:
            st = p.stat()
            if st.st_mtime < start:
                continue
            with p.open(encoding="utf8", errors="replace") as f:
                scanned.add(str(p))
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError()
                    except ValueError:
                        warnings["malformed_shadow_rows"] += 1
                        continue
                    raw = next((row[k] for k in ("ts", "timestamp", "time", "created_at") if row.get(k) is not None), None)
                    t = ts(raw)
                    if t is None and not a.until:
                        # The file existed when this live read occurred.
                        # Its filesystem timestamp can be ahead of time.time()
                        # (notably on Windows), so retain its untimed rows.
                        if st.st_mtime < start:
                            continue
                    elif not start <= (st.st_mtime if t is None else t) < end:
                        continue
                    if excluded:
                        desk = row.get("desk") or row.get("agent")
                        if is_excluded(desk, excluded):
                            continue
                        unattributed += int(not desk)
                    untimed += int(t is None)
                    model = clean(row.get("model") or p.name.split(".jsonl")[0], 70)
                    kind = row.get("command") or row.get("cmd")
                    if not kind:
                        if model.startswith("rco_suspects"):
                            kind = "suspects"
                        elif row.get("kind") in ("file", "query"):
                            kind = "map"
                        else:
                            kind = str(row.get("kind") or "unknown")
                    shadow[f"{model}/{clean(kind, 40)}"] += 1
                    test = any(x in ("tmp", "pytest", "pytest-temp", "pytest-targeted", "smoke") or
                               x.startswith(("pytest-of-", "popen-", "test_")) for x in p.parts)
                    locations["test" if test else ("workspace" if ".rco" in p.parts else "cache")] += 1
                    state = str(row.get("status") or row.get("outcome") or "").lower()
                    status["fail_open"] += int(bool(row.get("fail_open")) or state in ("fail_open", "fail-open", "fallback"))
                    status["skipped"] += int(bool(row.get("skipped") or row.get("skip") or row.get("skip_reason")) or state in ("skip", "skipped"))
                    status["error"] += int(bool(row.get("error")) or state in ("error", "failed", "failure"))
                    status["unscored"] += int(row.get("classifier_pred") == "unscored")
        except OSError:
            warnings["unreadable"] += 1

    def top_errors(tool):
        vals = sorted(errors[tool].values(), key=lambda g: (-g["count"], -len(g["desks"]), g["command"], g["signature"]))
        return [dict(g, desks=sorted(g["desks"])) for g in vals[:a.top]]

    large = sorted((o for o in outputs.values() if o["capped"] or o["over_cap_size"]),
                   key=lambda o: (-max(o["capped"], o["over_cap_size"]), -o["total_bytes"], o["command"]))
    if not large:
        large = sorted(outputs.values(), key=lambda o: (-o["max_bytes"], o["command"]))
    result = {
        "coverage": dict(days=a.days,
            excluded_desks=sorted(excluded),
            since=dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(timespec="seconds"),
            until=dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat(timespec="seconds"),
            files_scanned=len(scanned)+aed_files, tw_runs=tw_total, runs=dict(counts), failures=dict(failures),
            sources={s: {t: sum(r["source"] == s and r["cmd"].split()[0] == t for r in runs)
                         for t in ("mill", "rco")} for s in ("tw", "aed")},
            aed_files=aed_files, deduplicated=duplicates, desks=dict(sorted(desks.items())),
            known_tw_exits=sum(r["source"] == "tw" and r["exit_known"] for r in runs),
            inferred_failures=sum(r["inferred"] for r in runs),
            mill_backchannel_calls=back_calls, backchannel_errors=dict(sorted(transport.items())),
            warnings={k: v for k, v in sorted(warnings.items()) if v}),
        "mill_errors": top_errors("mill"), "rco_errors": top_errors("rco"),
        "retry_chains_total": len(chains), "retry_chains": chains[:a.top], "large_outputs": large[:a.top],
        "rco_shadow": dict(rows=sum(shadow.values()),
            by_model_command=[dict(model_command=k, rows=n) for k, n in sorted(shadow.items(), key=lambda x: (-x[1], x[0]))],
            status=dict(status), sources=dict(sorted(locations.items())), untimed_rows=untimed,
            cli_shadow_skips=sum(r["shadow_skips"] for r in runs))
    }
    if excluded:
        result["rco_shadow"]["unattributed_rows"] = unattributed
    return result

def aed_python():
    exe = shutil.which("aed")
    if exe:
        resolved = Path(exe).resolve()
        for base in (resolved.parent, Path(exe).parent):
            for name in ("python", "python3", "python.exe"):
                p = base / name
                if p.is_file():
                    return p
        try:
            with resolved.open("rb") as f:
                first = f.readline(512).decode("utf8", "replace").strip()
            if first.startswith("#!"):
                parts = shlex.split(literal_windows_paths(first[2:]), posix=True)
                if parts and Path(parts[0]).name == "env":
                    parts = [x for x in parts[1:] if x != "-S"]
                    found = shutil.which(parts[0]) if parts else None
                else:
                    found = parts[0] if parts else None
                if found and Path(found).name.lower().startswith("python") and Path(found).is_file():
                    return Path(found)
        except (OSError, ValueError):
            pass
    return Path(sys.executable) if importlib.util.find_spec("agent_efficiency_dashboard") else None

def markdown(d, n):
    c = d["coverage"]
    src = c["sources"]
    L = [f"# mill / rco UX - last {c['days']} days",
         f"- Files scanned: {c['files_scanned']}; mill {c['runs']['mill']} runs ({c['failures']['mill']} failed); rco {c['runs']['rco']} runs ({c['failures']['rco']} failed)",
         f"- tw: {src['tw']['mill']} mill/{src['tw']['rco']} rco; aed: {src['aed']['mill']} mill/{src['aed']['rco']} rco; {c['inferred_failures']} failures inferred from output",
         f"- Desks ({len(c['desks'])}): " + clean(", ".join(f"{k} {v}" for k, v in c["desks"].items()) or "none", 220),
         f"- backchannel: {c['mill_backchannel_calls']} server events (separate); errors: " +
         clean(", ".join(f"{k} {v}" for k, v in c["backchannel_errors"].items()) or "0", 160)]
    if c.get("excluded_desks"):
        note = "- Excluded desks: " + clean(", ".join(c["excluded_desks"]), 120)
        unknown = d["rco_shadow"].get("unattributed_rows", 0)
        if unknown:
            note += f"; retained {unknown} rco shadow rows without desk attribution"
        L.append(note)
    if c["warnings"]:
        L.append("- Scan notes: " + ", ".join(f"{k}={v}" for k, v in c["warnings"].items()))
    for tool in ("mill", "rco"):
        L.append(f"## {tool} errors")
        for g in d[tool+"_errors"][:n]:
            ds = ",".join(clean(x, 16) for x in g["desks"][:3])
            if len(g["desks"]) > 3:
                ds += f" +{len(g['desks'])-3}"
            detail = clean(g["sample"], 125)
            L.append(f"- {g['count']}x {clean(g['command'], 38)} [{ds}]: {detail}")
        if not d[tool+"_errors"]:
            L.append("- none")
    L.append(f"## Retry churn (>=2 failures, <=5 min apart; {d['retry_chains_total']} chains)")
    for ch in d["retry_chains"][:n]:
        pr = [clean(p["result"], 42) + (f" x{p['count']}" if p["count"] > 1 else "") for p in ch["progression"][:3]]
        if len(ch["progression"]) > 3:
            pr += [chr(0x2026)] + (["ok"] if ch["recovered"] else [])
        L.append(f"- {clean(ch['command'], 38)} [{clean(ch['desk'], 18)}]: {ch['failures']} failed/{ch['retries']} retries: " + " -> ".join(pr))
    if not d["retry_chains"]:
        L.append("- none")
    L.append("## Large / capped outputs")
    for o in d["large_outputs"][:n]:
        L.append(f"- {clean(o['command'], 38)}: {o['capped']} capped, {o['over_cap_size']} >cap size; max {o['max_bytes']/1024:.1f} KiB; total {o['total_bytes']/1024:.0f} KiB/{o['runs']} runs")
    if not d["large_outputs"]:
        L.append("- none")
    sh = d["rco_shadow"]
    L.append(f"## rco shadow - {sh['rows']} rows")
    groups = sh["by_model_command"]
    shown = groups[:min(n, 5)]
    L.append("- " + ("; ".join(f"{clean(g['model_command'], 75)} {g['rows']}" for g in shown) or "none") +
             (f"; other {sum(g['rows'] for g in groups[len(shown):])}" if len(groups)>len(shown) else ""))
    st = sh["status"]
    L.append(f"- fail-open {st['fail_open']}, skipped {st['skipped']}, errors {st['error']}, unscored {st['unscored']}; CLI shadow-skip messages {sh['cli_shadow_skips']}")
    if sh["rows"]:
        L.append("- " + ", ".join(f"{k} {v}" for k, v in sh["sources"].items()) +
                 f"; {sh['untimed_rows']} rows use file mtime (no row timestamp)")
    return scrub("\n".join(L)) + "\n"

def scrub_obj(o):
    if isinstance(o, str):
        return scrub(o)
    if isinstance(o, list):
        return [scrub_obj(x) for x in o]
    if isinstance(o, dict):
        return {scrub(k): scrub_obj(v) for k, v in o.items()}
    return o

def positive(s):
    try:
        n = int(s)
        if n > 0:
            return n
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive integer")

def env_path(name, default=None):
    return os.environ.get(name) or default

def parser():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example:
  python3 tools/mine_ux_logs.py --snapshot snapshot.py --aed-config aed.toml --exclude-desk gardener

Snapshot parser: a Python module implementing read_log, split_argv,
command_word, local_runs, backchannel, and history_runs (for --online).
CLI flags override environment defaults. Desk exclusion is case-insensitive;
rco shadow rows without a desk or agent field are retained and counted.""")
    p.add_argument("--days", type=positive, default=7, help="lookback window in days (default: 7)")
    p.add_argument("--top", type=positive, default=10, help="maximum entries per section (default: 10)")
    p.add_argument("--json", action="store_true", help="write redacted JSON instead of Markdown")
    p.add_argument("--snapshot", default=env_path("GARDENER_SNAPSHOT"), metavar="PATH",
                   help="snapshot.py parser (required unless GARDENER_SNAPSHOT is set)")
    p.add_argument("--workspace", default=env_path("UX_MINER_WORKSPACE", "."), metavar="DIR",
                   help="directory to search for rco shadow logs and aed-daily-* history (env: UX_MINER_WORKSPACE; default: current directory)")
    p.add_argument("--mill-home", default=env_path("UX_MINER_MILL_HOME", str(HOME/".mill")), metavar="DIR",
                   help="mill log directory (env: UX_MINER_MILL_HOME; default: ~/.mill)")
    p.add_argument("--aed-config", default=env_path("UX_MINER_AED_CONFIG"), metavar="PATH",
                   help="aed TOML config for transcripts (env: UX_MINER_AED_CONFIG; default: ./aed.toml if present)")
    p.add_argument("--exclude-desk", action="append", default=[], metavar="DESK",
                   help="exclude this desk's runs and attributed logs; repeat for multiple desks")
    p.add_argument("--no-aed", action="store_true", help="skip aed transcripts and automatic history discovery")
    p.add_argument("--history", action="append", default=[], metavar="JSON",
                   help="saved mill history export (repeatable)")
    p.add_argument("--online", action="store_true", help="also read mill history for recorded exit codes")
    p.add_argument("--until", metavar="ISO", help="window end, ISO timestamp; default: now")
    return p

def main(argv=None):
    if argv is None and sys.argv[1:] == ["--_aed-worker"]:
        json.dump(aed_worker(json.load(sys.stdin)), sys.stdout)
        return 0
    p = parser()
    a = p.parse_args(argv)
    if not a.snapshot:
        p.error("pass --snapshot PATH or set GARDENER_SNAPSHOT")
    if not a.no_aed and not a.aed_config and Path("aed.toml").is_file():
        a.aed_config = "aed.toml"
    d = scrub_obj(mine(a))
    if a.json:
        print(json.dumps(d, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    for n in range(min(a.top, 10), 0, -1):
        out = markdown(d, n)
        if len(out.splitlines()) <= 80 and len(out.encode()) <= 4000:
            sys.stdout.write(out)
            return 0
    # Keep all sections if even one entry per section is too large.
    lines = [clean(l, 65) for l in markdown(d, 1).splitlines()[:80]]
    sys.stdout.write(("\n".join(lines)+"\n").encode()[:4000].decode("utf8", "ignore"))
    return 0

if __name__ == "__main__":
    sys.exit(main())
