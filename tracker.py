#!/usr/bin/env python3
"""Token Tracker - live breakdown of where your Claude usage goes.

Reads what Claude leaves on this Mac (read-only), prices every message at API
rates, and serves a dashboard at http://localhost:8765.

  Claude Code    ~/.claude/projects/**.jsonl  (exact per-message tokens)
  Code sessions  ~/Library/Application Support/Claude/claude-code-sessions (titles, scheduled tasks)
  Cowork         ~/Library/Application Support/Claude/local-agent-mode-sessions (any transcripts found)
  claude.ai      a data export you drop on the page (estimated - chats keep no token counts)
  API            Usage & Cost Analytics API, if you put an Admin key in ~/.config/token-tracker/admin_key

Standard library only. Run:  python3 tracker.py   (add --port N to change port)
"""
import json, os, sys, time, threading, glob, re, io, zipfile, urllib.request, urllib.parse
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
APP = os.path.join(HOME, "Library", "Application Support", "Claude")
CODE_SESSIONS = os.path.join(APP, "claude-code-sessions")
COWORK = os.path.join(APP, "local-agent-mode-sessions")
PLAN_HISTORY = os.path.join(APP, "plan-usage-history.json")
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
CACHE_FILE = os.path.join(DATA, "scan-cache.json")
CLAUDE_AI_FILE = os.path.join(DATA, "claude-ai-chats.json")
PLAN_SNAPSHOT = os.path.join(DATA, "plan-snapshot.json")
PLAN_LIVE = os.path.join(DATA, "plan-live.json")
# Old or renamed folders -> the folder they belong to now (edit data/folder-map.json to change)
FOLDER_MAP_FILE = os.path.join(DATA, "folder-map.json")
DEFAULT_FOLDER_MAP = {}  # e.g. {"Old Name": "New Name", "Clients/Acme": "Clients"}
# Optional: the folder that holds all your projects. Chats are then grouped by their top
# folder inside it (like the Claude app's sidebar). Set it in data/settings.json as
# {"projects_root": "~/Projects"} or with the TOKEN_TRACKER_ROOT environment variable.
SETTINGS_FILE = os.path.join(DATA, "settings.json")
ADMIN_KEY_FILE = os.path.join(HOME, ".config", "token-tracker", "admin_key")
CACHE_VERSION = 5
RESCAN_SECONDS = 20

# $ per million tokens: input, output, cache read, cache write 5m, cache write 1h
PRICES = {
    "claude-fable-5-2":  (8, 40, 0.20, 10, 16),
    "claude-mythos-5-2": (8, 40, 0.20, 10, 16),
    "claude-fable-5-1":  (10, 50, 0.25, 12.5, 20),
    "claude-mythos-5-1": (10, 50, 0.25, 12.5, 20),
    "claude-fable-5":    (10, 50, 1.00, 12.5, 20),
    "claude-mythos-5":   (10, 50, 1.00, 12.5, 20),
    "claude-opus-5-5":   (4, 20, 0.20, 5, 8),
    "claude-opus-5":     (5, 25, 0.50, 6.25, 10),
    "claude-opus-4-8":   (5, 25, 0.50, 6.25, 10),
    "claude-opus-4-7":   (5, 25, 0.50, 6.25, 10),
    "claude-opus-4-6":   (5, 25, 0.50, 6.25, 10),
    "claude-sonnet-5-5": (2, 10, 0.10, 2.5, 4),
    "claude-sonnet-5":   (2, 10, 0.20, 2.5, 4),
    "claude-sonnet-4-6": (3, 15, 0.30, 3.75, 6),
    "claude-sonnet-4-5": (3, 15, 0.30, 3.75, 6),
    "claude-haiku-5-5":  (0.10, 0.50, 0.01, 0.125, 0.20),
    "claude-haiku-4-5":  (1, 5, 0.10, 1.25, 2),
}
HAIKU55_LONG = (0.50, 2.50, 0.05, 0.625, 1.0)  # prompts over 100K tokens


def price_for(model):
    m = (model or "").lower().split("[")[0]
    m = re.sub(r"-\d{8}$", "", m)
    if m in PRICES:
        return PRICES[m]
    for k in sorted(PRICES, key=len, reverse=True):
        if m.startswith(k):
            return PRICES[k]
    return PRICES["claude-opus-5-5"]


def cost_of(model, inp, out, cr, cw5, cw1, fast):
    p = price_for(model)
    if (model or "").startswith("claude-haiku-5-5") and inp + cr + cw5 + cw1 > 100_000:
        p = HAIKU55_LONG
    c = (inp * p[0] + out * p[1] + cr * p[2] + cw5 * p[3] + cw1 * p[4]) / 1e6
    return c * (2 if fast else 1)


def iso_to_epoch(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def short_model(m):
    m = (m or "?").replace("claude-", "")
    m = re.sub(r"-\d{8}$", "", m)
    parts = m.split("-")
    if len(parts) >= 2:
        return parts[0].capitalize() + " " + ".".join(parts[1:])
    return m


# ---------------------------------------------------------------- scanning

class FileState:
    __slots__ = ("size", "mtime", "offset", "recs", "meta")

    def __init__(self):
        self.size = 0; self.mtime = 0; self.offset = 0
        self.recs = {}  # key -> [ts, model, in, out, cr, cw5, cw1, fast, web]
        self.meta = {}


def user_text(o):
    m = o.get("message") or {}
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        for b in c:
            if isinstance(b, dict) and b.get("type") == "text":
                return b.get("text", "")
    return ""


def scan_file(path, st):
    """Read new bytes of a .jsonl transcript into st. Returns True if changed."""
    try:
        s = os.stat(path)
    except OSError:
        return False
    if s.st_size == st.size and s.st_mtime == st.mtime:
        return False
    if s.st_size < st.offset:  # file was rewritten
        st.offset = 0; st.recs = {}; st.meta = {}
    with open(path, "rb") as fh:
        fh.seek(st.offset)
        chunk = fh.read()
    end = chunk.rfind(b"\n")
    if end < 0:
        st.size, st.mtime = s.st_size, s.st_mtime
        return False
    body = chunk[: end + 1]
    st.offset += len(body)
    meta = st.meta
    for raw in body.split(b"\n"):
        if not raw:
            continue
        if b'"type":"assistant"' in raw and b'"usage"' in raw:
            try:
                o = json.loads(raw)
            except Exception:
                continue
            m = o.get("message") or {}
            u = m.get("usage") or {}
            model = m.get("model")
            if not u or not model or model.startswith("<"):
                continue
            key = (m.get("id") or o.get("uuid") or "") + "|" + (o.get("requestId") or "")
            cc = u.get("cache_creation") or {}
            cw5 = cc.get("ephemeral_5m_input_tokens"); cw1 = cc.get("ephemeral_1h_input_tokens")
            if cw5 is None and cw1 is None:
                cw5, cw1 = u.get("cache_creation_input_tokens") or 0, 0
            stu = u.get("server_tool_use") or {}
            rec = [iso_to_epoch(o.get("timestamp", "")), model, u.get("input_tokens") or 0,
                   u.get("output_tokens") or 0, u.get("cache_read_input_tokens") or 0,
                   cw5 or 0, cw1 or 0, 1 if u.get("speed") == "fast" else 0,
                   stu.get("web_search_requests") or 0]
            prev = st.recs.get(key)
            if prev is None or rec[3] >= prev[3]:
                st.recs[key] = rec
            if "cwd" not in meta and o.get("cwd"):
                meta["cwd"] = o["cwd"]
            if o.get("entrypoint"):
                meta["entry"] = o["entrypoint"]
            continue
        if b'"custom-title"' in raw or b'"agent-name"' in raw or b'"last-prompt"' in raw:
            try:
                o = json.loads(raw)
            except Exception:
                continue
            t = o.get("type")
            if t == "custom-title" and o.get("customTitle"):
                meta["title"] = o["customTitle"]
            elif t == "agent-name" and o.get("agentName"):
                meta.setdefault("agentName", o["agentName"])
            elif t == "last-prompt" and o.get("lastPrompt"):
                meta["lastPrompt"] = o["lastPrompt"][:160]
            continue
        if b'"type":"user"' in raw and b'"tool_result"' not in raw:
            try:
                o = json.loads(raw)
            except Exception:
                continue
            if o.get("type") != "user" or o.get("isMeta") or o.get("isSidechain") or o.get("isCompactSummary"):
                continue
            txt = user_text(o).strip()
            if txt and not txt.startswith(("<", "[Request interrupted", "This session is being continued")) and not o.get("isVisibleInTranscriptOnly"):
                meta.setdefault("firstPrompt", txt[:160])
                # a message you typed (not a tool result or system note)
                meta.setdefault("prompts", []).append([o.get("uuid") or "", iso_to_epoch(o.get("timestamp", ""))])
            if o.get("cwd"):
                meta.setdefault("cwd", o["cwd"])
    st.size, st.mtime = s.st_size, s.st_mtime
    meta.setdefault("born", getattr(s, "st_birthtime", s.st_ctime))
    return True


def load_desktop_sessions():
    """Map transcript (cli) session ids -> desktop Code-tab session info."""
    by_cli = {}
    for f in glob.glob(os.path.join(CODE_SESSIONS, "*", "*", "local_*.json")):
        try:
            with open(f) as fh:
                d = json.load(fh)
        except Exception:
            continue
        info = {
            "id": d.get("sessionId"),
            "title": d.get("title"),
            "cwd": d.get("cwd") or d.get("originCwd"),
            "archived": bool(d.get("isArchived")),
            "scheduledTask": d.get("scheduledTaskId"),
            "effort": d.get("effort"),
            "model": d.get("model"),
        }
        ids = [d.get("cliSessionId"), d.get("lastAssistantCliSessionId")] + list(d.get("priorCliSessionIds") or [])
        for cid in ids:
            if cid:
                by_cli[cid] = info
    return by_cli


def load_scheduled_task_names():
    names = {}
    for f in glob.glob(os.path.join(CODE_SESSIONS, "*", "*", "scheduled-tasks.json")) + \
             glob.glob(os.path.join(COWORK, "*", "*", "scheduled-tasks.json")):
        try:
            with open(f) as fh:
                for t in json.load(fh).get("scheduledTasks", []):
                    names[t.get("id")] = {"name": t.get("displayName") or t.get("id"),
                                          "cron": t.get("cronExpression"), "enabled": t.get("enabled")}
        except Exception:
            pass
    return names


def load_folder_map():
    if not os.path.exists(FOLDER_MAP_FILE):
        try:
            os.makedirs(DATA, exist_ok=True)
            with open(FOLDER_MAP_FILE, "w") as fh:
                json.dump(DEFAULT_FOLDER_MAP, fh, indent=2)
        except Exception:
            pass
        return dict(DEFAULT_FOLDER_MAP)
    try:
        with open(FOLDER_MAP_FILE) as fh:
            return json.load(fh)
    except Exception:
        return dict(DEFAULT_FOLDER_MAP)


def projects_root():
    root = os.environ.get("TOKEN_TRACKER_ROOT")
    if not root:
        try:
            with open(SETTINGS_FILE) as fh:
                root = json.load(fh).get("projects_root")
        except Exception:
            root = None
    return os.path.expanduser(root).rstrip("/") if root else None


def folder_label(cwd, fmap=None):
    """The folder a chat belongs to: its top folder inside your projects root if you set one,
    otherwise the project folder itself, after renames/moves from data/folder-map.json."""
    if not cwd:
        return "Unknown folder"
    if "/scratch-workspaces/" in cwd:
        return "Scratch (no folder)"
    cwd = cwd.split("/.claude/")[0].rstrip("/")
    root = projects_root()
    if root and cwd == root:
        return os.path.basename(root) or root
    if root and cwd.startswith(root + "/"):
        parts = [x for x in cwd[len(root) + 1:].split("/") if x]
    elif cwd == HOME:
        return "~"
    else:
        parts = [os.path.basename(cwd)]
    fmap = fmap if fmap is not None else load_folder_map()
    for n in range(len(parts), 0, -1):  # longest match first: "Clients/Acme" before "Clients"
        key = "/".join(parts[:n])
        if key in fmap:
            return fmap[key]
    return parts[0]


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.files = {}
        self.records = []      # deduped list of dicts
        self.sessions = {}     # sid -> info
        self.last_scan = 0; self.scan_seconds = 0; self.first_scan_done = False
        self.prompts = []; self.life = {}; self.tasks = {}
        self.load_cache()

    # -- cache
    def load_cache(self):
        try:
            with open(CACHE_FILE) as fh:
                d = json.load(fh)
            if d.get("v") != CACHE_VERSION:
                return
            for p, s in d["files"].items():
                st = FileState()
                st.size, st.mtime, st.offset, st.recs, st.meta = s["size"], s["mtime"], s["offset"], s["recs"], s["meta"]
                self.files[p] = st
        except Exception:
            pass

    def save_cache(self):
        os.makedirs(DATA, exist_ok=True)
        d = {"v": CACHE_VERSION, "files": {p: {"size": s.size, "mtime": s.mtime, "offset": s.offset,
                                               "recs": s.recs, "meta": s.meta} for p, s in self.files.items()}}
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(d, fh, separators=(",", ":"))
        os.replace(tmp, CACHE_FILE)

    # -- scan
    def transcript_paths(self):
        out = []
        for p in glob.glob(os.path.join(PROJECTS, "**", "*.jsonl"), recursive=True):
            out.append(("code", p))
        if os.path.isdir(COWORK):
            for p in glob.glob(os.path.join(COWORK, "**", "*.jsonl"), recursive=True):
                if "/skills-plugin/" not in p:
                    out.append(("cowork", p))
        return out

    def scan(self):
        t0 = time.time()
        changed = False
        paths = self.transcript_paths()
        live = set()
        for src, p in paths:
            live.add(p)
            st = self.files.get(p)
            if st is None:
                st = self.files[p] = FileState()
            st.meta["src"] = src
            if scan_file(p, st):
                changed = True
        for p in list(self.files):
            if p not in live:  # deleted transcript: keep its history
                pass
        desktop = load_desktop_sessions()
        tasks = load_scheduled_task_names()
        if changed or not self.first_scan_done:
            self.rebuild(desktop, tasks)
            self.save_cache()
        self.first_scan_done = True
        self.last_scan = time.time()
        self.scan_seconds = round(time.time() - t0, 2)

    def rebuild(self, desktop, tasks):
        fmap = load_folder_map()
        seen = set()
        seen_prompts = set()
        prompts = []
        recs = []
        sessions = {}
        # originals before forks: a fork copies its parent's messages, so the file created first keeps them
        order = sorted(self.files.items(), key=lambda kv: (kv[1].meta.get("born") or kv[1].mtime, kv[0]))
        # parent session ids for subagent files
        for p, st in order:
            if not st.recs:
                continue
            parts = p.split(os.sep)
            is_sub = "subagents" in parts
            if is_sub:
                sid = parts[parts.index("subagents") - 1]
            else:
                sid = os.path.splitext(parts[-1])[0]
            src = st.meta.get("src", "code")
            top = self.files.get(os.path.join(os.path.dirname(os.path.dirname(p)) + ".jsonl")) if is_sub else st
            tmeta = (top.meta if top else {}) or {}
            d = desktop.get(sid, {})
            sid = d.get("id") or sid   # one desktop chat can span several transcripts (restarts, compaction)
            s = sessions.get(sid)
            if s is None:
                cwd = d.get("cwd") or tmeta.get("cwd") or st.meta.get("cwd")
                task = d.get("scheduledTask")
                if src == "cowork":
                    product = "Cowork"
                elif task:
                    product = "Scheduled tasks"
                else:
                    product = "Claude Code"
                title = (d.get("title") if d.get("title") and d.get("title") != "New session" else None) \
                    or tmeta.get("title") or tmeta.get("agentName") or tmeta.get("firstPrompt") or tmeta.get("lastPrompt") or ("Session " + sid[:8])
                if task:
                    title = (tasks.get(task, {}).get("name") or task) + " (scheduled run)"
                s = sessions[sid] = {
                    "id": sid, "desktopId": d.get("id"), "title": title, "folder": folder_label(cwd, fmap),
                    "product": product, "task": task, "archived": d.get("archived", False),
                    "effort": d.get("effort"),
                }
            for key, r in st.recs.items():
                if key in seen:
                    continue
                seen.add(key)
                ts, model, i, o, cr, cw5, cw1, fast, web = r
                recs.append({"ts": ts, "sid": sid, "model": model, "in": i, "out": o, "cr": cr,
                             "cw": cw5 + cw1, "cw1": cw1, "fast": fast, "sub": is_sub,
                             "cost": cost_of(model, i, o, cr, cw5, cw1, fast) + web * 0.01})
            if not is_sub:
                for uid, ts in st.meta.get("prompts", []):
                    if uid in seen_prompts:
                        continue
                    seen_prompts.add(uid)
                    prompts.append((ts, sid))
        recs.sort(key=lambda r: r["ts"])
        # all-time life of each chat: first/last use and how many separate days it was used
        life = {}
        for r in recs:
            L = life.get(r["sid"])
            if L is None:
                L = life[r["sid"]] = {"first": r["ts"], "last": r["ts"], "days": set(), "models": defaultdict(float)}
            L["last"] = r["ts"]
            L["days"].add(datetime.fromtimestamp(r["ts"]).date())
            if not r["sub"]:
                L["models"][r["model"]] += r["cost"]
        for L in life.values():
            L["activeDays"] = len(L.pop("days"))
            L["spanDays"] = (datetime.fromtimestamp(L["last"]).date() - datetime.fromtimestamp(L["first"]).date()).days + 1
            ms = L.pop("models")
            L["model"] = short_model(max(ms, key=ms.get)) if ms else None
        with self.lock:
            self.records = recs
            self.sessions = sessions
            self.tasks = tasks
            self.prompts = prompts
            self.life = life


STORE = Store()


# ---------------------------------------------------------------- claude.ai export

def parse_claude_ai_export(blob):
    """Accepts the claude.ai data export (.zip) or its conversations.json."""
    convs, projects = None, {}
    if blob[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(blob))
        for n in z.namelist():
            base = n.split("/")[-1]
            if base == "conversations.json":
                convs = json.loads(z.read(n))
            elif base == "projects.json":
                try:
                    for p in json.loads(z.read(n)):
                        projects[p.get("uuid")] = p.get("name")
                except Exception:
                    pass
    else:
        convs = json.loads(blob)
    if not isinstance(convs, list):
        raise ValueError("conversations.json not found in that file")
    out = []
    for c in convs:
        msgs = c.get("chat_messages") or []
        ctx = 0; inp = 0; outp = 0; n = 0; last = c.get("updated_at") or c.get("created_at")
        for m in msgs:
            text = m.get("text") or ""
            if not text and isinstance(m.get("content"), list):
                text = "".join(b.get("text", "") or "" for b in m["content"] if isinstance(b, dict))
            att = sum(len(a.get("extracted_content") or "") for a in (m.get("attachments") or []))
            files = len(m.get("files") or []) * 1500  # images/files: rough flat guess
            tok = (len(text) + att) / 4 + files
            if m.get("sender") == "assistant":
                inp += ctx; outp += tok; n += 1
            ctx += tok
            last = m.get("created_at") or last
        pid = c.get("project_uuid") or (c.get("project") or {}).get("uuid") if isinstance(c.get("project"), dict) else c.get("project_uuid")
        out.append({
            "id": c.get("uuid"), "title": c.get("name") or "(untitled chat)",
            "project": projects.get(pid) or (c.get("project") or {}).get("name") if isinstance(c.get("project"), dict) else projects.get(pid, None),
            "ts": iso_to_epoch(last or ""), "created": iso_to_epoch(c.get("created_at") or ""),
            "turns": n, "in": int(inp), "out": int(outp),
            # rough: history mostly served from cache at Opus 5.5 rates
            "cost": (inp * 0.20 * 0.8 + inp * 4 * 0.2 + outp * 20) / 1e6,
        })
    os.makedirs(DATA, exist_ok=True)
    with open(CLAUDE_AI_FILE, "w") as fh:
        json.dump({"importedAt": time.time(), "chats": out}, fh)
    return len(out)


def load_claude_ai():
    try:
        with open(CLAUDE_AI_FILE) as fh:
            return json.load(fh)
    except Exception:
        return None


# ---------------------------------------------------------------- Cowork runs (from the Chrome link)

COWORK_FILE = os.path.join(DATA, "cowork-runs.json")


def load_cowork():
    try:
        with open(COWORK_FILE) as fh:
            return json.load(fh)
    except Exception:
        return None


ROUTINE_FOLDERS_FILE = os.path.join(DATA, "routine-folders.json")
DEFAULT_ROUTINE_FOLDERS = {}  # e.g. {"Morning brief": "Work"}: file a routine under a folder


def load_routine_folders():
    if not os.path.exists(ROUTINE_FOLDERS_FILE):
        try:
            os.makedirs(DATA, exist_ok=True)
            with open(ROUTINE_FOLDERS_FILE, "w") as fh:
                json.dump(DEFAULT_ROUTINE_FOLDERS, fh, indent=2)
        except Exception:
            pass
        return dict(DEFAULT_ROUTINE_FOLDERS)
    try:
        with open(ROUTINE_FOLDERS_FILE) as fh:
            return json.load(fh)
    except Exception:
        return dict(DEFAULT_ROUTINE_FOLDERS)


def routine_name(run):
    """The routine's name without its minute suffix ("claude hands 52" -> "claude hands")."""
    name = re.sub(r"\s+:?\d{1,2}$", "", (run.get("title") or "").strip())
    return name.replace("⚡", "").strip() or "Routine"


def cowork_group(run, rmap=None):
    """(folder, routine) for a Cowork run. Routines are filed under the folder in data/routine-folders.json."""
    if not run.get("trigger"):
        return "No folder", None
    rn = routine_name(run)
    rmap = rmap if rmap is not None else load_routine_folders()
    return rmap.get(rn, "Other"), rn


def cowork_row_id(run, tz, rmap=None):
    folder, rn = cowork_group(run, rmap)
    if rn is None:
        return "cw:" + run["id"]
    return "cw:" + rn + ":" + datetime.fromtimestamp(run["created"], tz).date().isoformat()


def cowork_rows(since):
    """One row per routine per day (a routine can run 100 times a day), one row per Cowork chat."""
    cw = load_cowork()
    if not cw:
        return []
    tz = datetime.now().astimezone().tzinfo
    rmap = load_routine_folders()
    rows = {}
    for r in cw.get("runs", []):
        ts = r.get("last") or r.get("created") or 0
        if ts < since or not r.get("cost"):
            continue
        folder, rn = cowork_group(r, rmap)
        rid = cowork_row_id(r, tz, rmap)
        if rn:
            title = rn + " · " + datetime.fromtimestamp(r["created"], tz).strftime("%a %-d %b")
        else:
            title = r.get("title") or "Cowork chat"
        x = rows.get(rid)
        if x is None:
            x = rows[rid] = {"id": rid, "title": title, "folder": folder, "product": "Cowork", "cost": 0.0, "in": 0, "out": 0, "cr": 0, "cw": 0,
                             "msgs": 0, "runs": 0, "unit": "run" if rn else None, "subCost": 0, "fastCost": 0, "first": ts, "last": ts, "peakCtx": 0,
                             "models": defaultdict(float)}
        x["cost"] += r["cost"]; x["in"] += r.get("in") or 0; x["out"] += r.get("out") or 0; x["cr"] += r.get("cr") or 0; x["cw"] += r.get("cw") or 0
        x["msgs"] += r.get("turns") or 0; x["runs"] += 1
        x["first"] = min(x["first"], r.get("created") or ts); x["last"] = max(x["last"], ts)
        x["models"][r.get("model") or "?"] += r["cost"]
    out = []
    for x in rows.values():
        if not x["unit"]:          # a Cowork chat: show it like a chat, not as runs
            x.pop("runs"); x.pop("unit")
        ms = sorted(x["models"].items(), key=lambda kv: -kv[1])
        x["models"] = [{"name": short_model(m), "cost": c} for m, c in ms]
        x["mainModel"] = x["models"][0]["name"] if ms else None
        x["lastEver"] = x["last"]; x["firstEver"] = x["first"]
        out.append(x)
    return out


# ---------------------------------------------------------------- claude.ai chats (from the Chrome link)

CHATS_LIVE_FILE = os.path.join(DATA, "claude-ai-live.json")


def chat_rows(since):
    """Estimated cost of each claude.ai chat in the period, grouped by project like folders."""
    try:
        with open(CHATS_LIVE_FILE) as fh:
            live = json.load(fh)
    except Exception:
        return None
    out = []
    for c in live.get("chats", []):
        p = price_for(c.get("model") or "claude-opus-5-5")
        turns = [t for t in c.get("turns", []) if t[0] >= since]
        if not turns:
            continue
        inp = sum(t[1] for t in turns); outp = sum(t[2] for t in turns)
        # history mostly re-read from cache: 80% cache reads, 20% fresh input
        cost = (inp * 0.8 * p[2] + inp * 0.2 * p[0] + outp * p[1]) / 1e6
        out.append({"id": "chat:" + c["id"], "title": c.get("title") or "(untitled chat)", "folder": c.get("project") or "No project",
                    "product": "claude.ai chats", "cost": cost, "in": int(inp), "out": int(outp), "cr": 0, "cw": 0,
                    "msgs": len(turns), "prompts": len(turns), "subCost": 0, "fastCost": 0, "first": turns[0][0], "last": turns[-1][0],
                    "models": [{"name": short_model(c.get("model") or ""), "cost": cost}], "mainModel": short_model(c.get("model") or "") if c.get("model") else None,
                    "estimated": True, "peakCtx": max(t[1] for t in turns), "lastEver": turns[-1][0], "firstEver": c.get("created"),
                    "points": [[t[0], round((t[1] * 0.8 * p[2] + t[1] * 0.2 * p[0] + t[2] * p[1]) / 1e6, 6), t[1], t[2], False, c.get("model")] for t in turns]})
    return out


# ---------------------------------------------------------------- API use logged by your own tools

API_LOG_DIR = os.path.join(HOME, "Library", "Application Support", "Token Tracker")
API_LOG = os.path.join(API_LOG_DIR, "api-usage.jsonl")


def api_log_rows(since):
    """Tools like Typo Fixer append one line per API request: one row per tool per day."""
    try:
        os.makedirs(API_LOG_DIR, exist_ok=True)  # tools only log when this folder exists
        with open(API_LOG) as fh:
            lines = fh.readlines()
    except Exception:
        return []
    tz = datetime.now().astimezone().tzinfo
    rows = {}
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        ts = o.get("ts") or 0
        if ts < since:
            continue
        u = o.get("usage") or {}
        cc = u.get("cache_creation") or {}
        cw1 = cc.get("ephemeral_1h_input_tokens", 0) or 0
        cw5 = (u.get("cache_creation_input_tokens", 0) or 0) - cw1
        model = o.get("model") or "?"
        inp, out, cr = u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0, u.get("cache_read_input_tokens", 0) or 0
        cost = cost_of(model, inp, out, cr, cw5, cw1, u.get("speed") == "fast")
        tool = o.get("tool") or "Other tool"
        day = datetime.fromtimestamp(ts, tz).date()
        rid = "api:" + tool + ":" + day.isoformat()
        x = rows.get(rid)
        if x is None:
            x = rows[rid] = {"id": rid, "title": day.strftime("%a %-d %b"), "folder": tool, "product": "API", "cost": 0.0,
                             "in": 0, "out": 0, "cr": 0, "cw": 0, "msgs": 0, "runs": 0, "unit": "request", "subCost": 0, "fastCost": 0,
                             "first": ts, "last": ts, "peakCtx": 0, "models": defaultdict(float), "points": []}
        x["cost"] += cost; x["in"] += inp; x["out"] += out; x["cr"] += cr; x["cw"] += cw5 + cw1
        x["msgs"] += 1; x["runs"] += 1; x["first"] = min(x["first"], ts); x["last"] = max(x["last"], ts)
        x["models"][model] += cost
        x["points"].append([ts, round(cost, 6), inp + cr + cw5 + cw1, out, False, model])
    out = []
    for x in rows.values():
        ms = sorted(x["models"].items(), key=lambda kv: -kv[1])
        x["models"] = [{"name": short_model(m), "cost": c} for m, c in ms]
        x["mainModel"] = x["models"][0]["name"] if ms else None
        x["lastEver"] = x["last"]; x["firstEver"] = x["first"]
        out.append(x)
    return out


# ---------------------------------------------------------------- API (admin key)

API_CACHE = {"at": 0, "data": None}


def admin_key():
    k = os.environ.get("ANTHROPIC_ADMIN_KEY")
    if k:
        return k.strip()
    try:
        with open(ADMIN_KEY_FILE) as fh:
            return fh.read().strip()
    except Exception:
        return None


def api_get(path, params, key):
    q = urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request("https://api.anthropic.com" + path + "?" + q, headers={
        "x-api-key": key, "anthropic-version": "2026-10-21",
        "anthropic-beta": "analytics-usage-cost-2026-08-24"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def fetch_api_usage():
    key = admin_key()
    if not key:
        return {"status": "no_key"}
    if time.time() - API_CACHE["at"] < 900 and API_CACHE["data"]:
        return API_CACHE["data"]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = (now - timedelta(days=30)).replace(hour=0)
    params = {"starting_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "ending_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "time_bucket_width": "1d", "group_by[]": ["api_key_id", "model"], "order_by": "time", "limit": 1000}
    rows = []
    try:
        page = None
        for _ in range(20):
            p = dict(params)
            if page:
                p["page"] = page
            d = api_get("/v1/organizations/analytics/cost", p, key)
            rows += d.get("data", [])
            if not d.get("has_more"):
                break
            page = d.get("next_page")
        names = {}
        try:
            k = api_get("/v1/organizations/api_keys", {"limit": 100}, key)
            names = {x.get("id"): x.get("name") for x in k.get("data", [])}
        except Exception:
            pass
        out = []
        for r in rows:
            g = r.get("group") or {}
            c = r.get("cost") or {}
            out.append({"ts": iso_to_epoch(r.get("starting_at", "")), "key": names.get(g.get("api_key_id")) or g.get("api_key_id") or "Console / Workbench",
                        "model": g.get("model") or "other", "cost": float(c.get("amount") or 0) / 100})
        res = {"status": "ok", "rows": out}
    except urllib.error.HTTPError as e:
        res = {"status": "error", "error": f"HTTP {e.code}: {e.read()[:200].decode('utf8', 'ignore')}"}
    except Exception as e:
        res = {"status": "error", "error": str(e)[:200]}
    API_CACHE.update(at=time.time(), data=res)
    return res


# ---------------------------------------------------------------- aggregation

RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "all": None}


def plan_info():
    out = {}
    try:
        with open(PLAN_LIVE) as fh:
            out["live"] = json.load(fh)
    except Exception:
        pass
    try:
        with open(PLAN_SNAPSHOT) as fh:
            out["snapshot"] = json.load(fh)
    except Exception:
        pass
    try:
        with open(PLAN_HISTORY) as fh:
            s = json.load(fh).get("samples", [])
        pass
    except Exception:
        pass
    return out


PRODUCT_KEYS = {"claude_code": ["Claude Code", "Scheduled tasks"], "cowork": ["Cowork"], "chat": ["claude.ai chats"], "other": []}


def product_share():
    """This week's usage by product, live from claude.ai, with a $ estimate.

    claude.ai only gives each product's share of the week. Claude Code's dollars are
    known exactly from the transcripts for the same window, so the others are scaled from it."""
    live = plan_info().get("live")
    if not live:
        return None
    u = live.get("usage") or {}
    b = u.get("seven_day_breakdown") or {}
    rows = b.get("rows") or []
    start = iso_to_epoch(b.get("window_started_at") or "") or (time.time() - 7 * 86400)
    with STORE.lock:
        recs = STORE.records; sessions = STORE.sessions
    code_cost = sum(r["cost"] for r in recs if r["ts"] >= start and sessions.get(r["sid"], {}).get("product") in ("Claude Code", "Scheduled tasks"))
    code_pct = next((r.get("percent") or 0 for r in rows if r.get("key") == "claude_code"), 0)
    out = []
    for r in rows:
        pct = r.get("percent") or 0
        est = code_cost if r.get("key") == "claude_code" else (code_cost * pct / code_pct if code_pct else None)
        out.append({"key": r.get("key"), "name": r.get("display_name"), "percent": pct,
                    "percentOfLimit": r.get("percent_of_limit"), "estCost": est,
                    "sections": PRODUCT_KEYS.get(r.get("key"), [])})
    return {"at": live.get("at"), "asOf": iso_to_epoch(b.get("as_of") or ""), "windowStart": start,
            "weekly": (u.get("seven_day") or {}).get("utilization"), "resetsAt": (u.get("seven_day") or {}).get("resets_at"),
            "rows": out}


def aggregate(range_key, folder=None, product=None):
    with STORE.lock:
        recs = STORE.records; sessions = STORE.sessions; prompts = STORE.prompts; life = STORE.life
    span = RANGES.get(range_key)
    now = time.time()
    since = now - span if span else 0
    hourly = range_key == "24h"
    tz = datetime.now().astimezone().tzinfo

    items = []  # unified usage items: (ts, product, folder, sid, cost, tokens, model, extra)
    sess_agg = {}
    for r in recs:
        if r["ts"] < since:
            continue
        s = sessions.get(r["sid"], {})
        prod = s.get("product", "Claude Code")
        fol = s.get("folder", "Unknown folder")
        if folder and fol != folder:
            continue
        if product and prod != product:
            continue
        a = sess_agg.get(r["sid"])
        if a is None:
            a = sess_agg[r["sid"]] = {"id": r["sid"], "title": s.get("title"), "folder": fol, "product": prod,
                                      "task": s.get("task"), "archived": s.get("archived"), "effort": s.get("effort"),
                                      "cost": 0, "in": 0, "out": 0, "cr": 0, "cw": 0, "msgs": 0,
                                      "subCost": 0, "fastCost": 0, "first": r["ts"], "last": r["ts"], "models": defaultdict(float),
                                      "peakCtx": 0}
        a["cost"] += r["cost"]; a["in"] += r["in"]; a["out"] += r["out"]; a["cr"] += r["cr"]; a["cw"] += r["cw"]
        a["msgs"] += 1; a["last"] = r["ts"]; a["models"][r["model"]] += r["cost"]
        ctx = r["in"] + r["cr"] + r["cw"]
        if ctx > a["peakCtx"] and not r["sub"]:
            a["peakCtx"] = ctx
        if r["sub"]:
            a["subCost"] += r["cost"]
        if r["fast"]:
            a["fastCost"] += r["cost"]
        items.append((r["ts"], prod, fol, r["cost"], r["in"] + r["out"] + r["cr"] + r["cw"], r["model"]))

    live_chats = chat_rows(since)
    cai = None if live_chats is not None else load_claude_ai()
    cai_rows = []
    cw_rows = []
    if live_chats and (not product or product == "claude.ai chats"):
        for c in live_chats:
            if folder and c["folder"] != folder:
                continue
            c.pop("points", None)
            cw_rows.append(c)
            items.append((c["last"], "claude.ai chats", c["folder"], c["cost"], c["in"] + c["out"], "claude.ai"))
    if cai and (not folder or folder.startswith("claude.ai")) and (not product or product == "claude.ai chats"):
        for c in cai["chats"]:
            if c["ts"] < since:
                continue
            fol = "claude.ai · " + (c.get("project") or "No project")
            if folder and fol != folder:
                continue
            cai_rows.append(c)
            items.append((c["ts"], "claude.ai chats", fol, c["cost"], c["in"] + c["out"], "claude.ai"))

    if not product or product == "Cowork":
        for c in cowork_rows(since):
            if folder and c["folder"] != folder:
                continue
            cw_rows.append(c)
            items.append((c["last"], "Cowork", c["folder"], c["cost"], c["in"] + c["out"] + c["cr"] + c["cw"], "Cowork"))

    if not product or product == "API":
        for c in api_log_rows(since):
            if folder and c["folder"] != folder:
                continue
            pts = c.pop("points")
            cw_rows.append(c)
            items.append((c["last"], "API", c["folder"], c["cost"], c["in"] + c["out"] + c["cr"] + c["cw"], "API"))

    api = fetch_api_usage()
    if api.get("status") == "ok" and (not product or product == "API") and (not folder or folder.startswith("API")):
        for r in api["rows"]:
            if r["ts"] < since:
                continue
            fol = "API · " + r["key"]
            if folder and fol != folder:
                continue
            items.append((r["ts"], "API", fol, r["cost"], 0, r["model"]))

    def group(idx):
        g = defaultdict(lambda: {"cost": 0.0, "tokens": 0, "n": 0})
        for it in items:
            x = g[it[idx]]; x["cost"] += it[3]; x["tokens"] += it[4]; x["n"] += 1
        return sorted(({"name": k, **v} for k, v in g.items()), key=lambda x: -x["cost"])

    by_product = group(1)
    by_folder = group(2)
    by_model = group(5)
    for m in by_model:
        m["label"] = short_model(m["name"]) if m["name"].startswith("claude") else m["name"]

    # sessions per folder count
    fol_sessions = defaultdict(int)
    for a in sess_agg.values():
        fol_sessions[a["folder"]] += 1
    for c in cai_rows:
        fol_sessions["claude.ai · " + (c.get("project") or "No project")] += 1
    for c in cw_rows:
        fol_sessions[c["folder"]] += 1
    for f in by_folder:
        f["sessions"] = fol_sessions.get(f["name"], 0)

    # timeline buckets stacked by folder (top 7 + Other)
    top = [f["name"] for f in by_folder[:7]]
    if hourly:
        start = int(since // 3600 * 3600)
        keys = [start + h * 3600 for h in range(25)]
        bkey = lambda ts: int(ts // 3600 * 3600)
        lab = lambda k: datetime.fromtimestamp(k, tz).strftime("%H:00")
    else:
        first = min((it[0] for it in items), default=now)
        d0 = datetime.fromtimestamp(max(first, since) if since else first, tz).date()
        d1 = datetime.fromtimestamp(now, tz).date()
        keys = []
        d = d0
        while d <= d1:
            keys.append(d.isoformat()); d += timedelta(days=1)
        bkey = lambda ts: datetime.fromtimestamp(ts, tz).date().isoformat()
        lab = lambda k: datetime.fromisoformat(k).strftime("%b %-d")
    series = {n: defaultdict(float) for n in top + ["All other folders"]}
    for it in items:
        n = it[2] if it[2] in top else "All other folders"
        series[n][bkey(it[0])] += it[3]
    timeline = {"buckets": [{"key": k, "label": lab(k)} for k in keys],
                "series": [{"name": n, "values": [round(series[n].get(k, 0), 4) for k in keys]} for n in top + ["All other folders"]
                           if any(series[n].values())]}

    pcount = defaultdict(int)
    for ts, sid in prompts:
        if ts >= since:
            pcount[sid] += 1
    sess_list = []
    for a in sess_agg.values():
        a["models"] = [{"name": short_model(m), "cost": c} for m, c in sorted(a["models"].items(), key=lambda x: -x[1])]
        a["prompts"] = pcount.get(a["id"], 0)
        L = life.get(a["id"], {})
        a["mainModel"] = L.get("model") or (a["models"][0]["name"] if a["models"] else None)
        a["activeDays"] = L.get("activeDays"); a["spanDays"] = L.get("spanDays")
        a["firstEver"] = L.get("first"); a["lastEver"] = L.get("last")
        sess_list.append(a)
    for c in cai_rows:
        sess_list.append({"id": c["id"], "title": c["title"], "folder": "claude.ai · " + (c.get("project") or "No project"),
                          "product": "claude.ai chats", "cost": c["cost"], "in": c["in"], "out": c["out"], "cr": 0, "cw": 0,
                          "msgs": c["turns"], "subCost": 0, "fastCost": 0, "first": c["created"], "last": c["ts"],
                          "models": [{"name": "estimate", "cost": c["cost"]}], "estimated": True, "peakCtx": c["in"] / max(c["turns"], 1)})
    sess_list.extend(cw_rows)
    sess_list.sort(key=lambda x: -x["cost"])

    total = sum(it[3] for it in items)
    tok = {"in": sum(a["in"] for a in sess_agg.values()), "out": sum(a["out"] for a in sess_agg.values()),
           "cr": sum(a["cr"] for a in sess_agg.values()), "cw": sum(a["cw"] for a in sess_agg.values())}
    sub_cost = sum(a["subCost"] for a in sess_agg.values())
    fast_cost = sum(a["fastCost"] for a in sess_agg.values())
    task_cost = sum(a["cost"] for a in sess_agg.values() if a["task"])

    # previous period for comparison
    prev = None
    if span:
        p0 = since - span
        prev = sum(r["cost"] for r in recs if p0 <= r["ts"] < since and
                   (not folder or sessions.get(r["sid"], {}).get("folder") == folder) and
                   (not product or sessions.get(r["sid"], {}).get("product") == product))

    insights = build_insights(total, by_model, sess_list, sub_cost, fast_cost, task_cost, tok, by_folder, prev)

    return {
        "links": {"cowork": os.path.exists(COWORK_FILE), "chats": os.path.exists(CHATS_LIVE_FILE)},
        "apiTools": ["Typo Fixer"],
        "generatedAt": now, "range": range_key, "lastScan": STORE.last_scan, "scanSeconds": STORE.scan_seconds,
        "scanning": not STORE.first_scan_done,
        "total": total, "prevTotal": prev, "tokens": tok, "messages": sum(a["msgs"] for a in sess_agg.values()),
        "subagentCost": sub_cost, "fastCost": fast_cost, "scheduledCost": task_cost,
        "byProduct": by_product, "byFolder": by_folder, "byModel": by_model,
        "timeline": timeline, "sessions": sess_list[:5000], "sessionCount": len(sess_list),
        "insights": insights, "plan": plan_info(), "productShare": product_share(),
        "sources": {
            "claudeCode": {"files": sum(1 for s in STORE.files.values() if s.meta.get("src") == "code")},
            "cowork": {"files": sum(1 for s in STORE.files.values() if s.meta.get("src") == "cowork")},
            "claudeAi": {"imported": bool(cai), "importedAt": cai and cai.get("importedAt"), "chats": cai and len(cai["chats"])},
            "api": {"status": api.get("status"), "error": api.get("error")},
        },
    }


def money(x):
    return "$" + (f"{x:,.0f}" if x >= 100 else f"{x:,.2f}")


def build_insights(total, by_model, sessions, sub_cost, fast_cost, task_cost, tok, by_folder, prev):
    out = []
    if total <= 0:
        return out
    if prev:
        ch = (total - prev) / prev * 100
        if abs(ch) >= 15:
            out.append({"tone": "warn" if ch > 0 else "good",
                        "text": f"Spend is {'up' if ch > 0 else 'down'} {abs(ch):.0f}% vs the previous period of the same length ({money(prev)} → {money(total)})."})
    if sessions:
        top = sessions[0]
        sh = top["cost"] / total * 100
        if sh >= 10:
            out.append({"tone": "warn", "text": f"One chat, “{(top['title'] or '')[:60]}”, is {sh:.0f}% of everything ({money(top['cost'])})."})
        n = max(1, len(sessions) // 10)
        top10 = sum(s["cost"] for s in sessions[:n]) / total * 100
        if len(sessions) >= 10:
            out.append({"tone": "info", "text": f"Your top {n} chats ({'10%' if n > 1 else 'top one'}) use {top10:.0f}% of the total."})
    if by_folder and by_folder[0]["cost"] / total > 0.4:
        out.append({"tone": "info", "text": f"The {by_folder[0]['name']} folder alone is {by_folder[0]['cost'] / total * 100:.0f}% of spend."})
    fab = sum(m["cost"] for m in by_model if "fable" in m["name"] or "mythos" in m["name"])
    if fab / total > 0.15:
        out.append({"tone": "warn", "text": f"Fable runs are {fab / total * 100:.0f}% of spend. Fable costs 2× Opus 5.5 per token. Switch the model for chats that don't need it."})
    if fast_cost / total > 0.05:
        out.append({"tone": "warn", "text": f"Fast mode is {fast_cost / total * 100:.0f}% of spend ({money(fast_cost)}). It bills 2× for the same tokens."})
    if sub_cost / total > 0.2:
        out.append({"tone": "info", "text": f"Subagents (background helpers, workflows) account for {sub_cost / total * 100:.0f}% ({money(sub_cost)})."})
    if task_cost / total > 0.05:
        out.append({"tone": "warn", "text": f"Scheduled tasks ran up {money(task_cost)} ({task_cost / total * 100:.0f}%) with nobody watching."})
    long = [s for s in sessions if s.get("peakCtx", 0) > 400_000 and not s.get("estimated")]
    if long:
        lc = sum(s["cost"] for s in long)
        out.append({"tone": "warn", "text": f"{len(long)} chat{'s' if len(long) > 1 else ''} ran past 400K tokens of context: every message re-reads all of it. Those cost {money(lc)}. Starting fresh chats more often saves a lot."})
    allin = tok["in"] + tok["cr"] + tok["cw"]
    if allin:
        out.append({"tone": "info", "text": f"{tok['cr'] / max(allin + tok['out'], 1) * 100:.0f}% of tokens are re-reads of chat history (cache reads). That's normal for long agent chats; it's why long chats get expensive."})
    return out


# ---------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as fh:
                return self.send(200, fh.read(), "text/html; charset=utf-8")
        if u.path == "/api/data":
            return self.send(200, aggregate(q.get("range", ["7d"])[0], q.get("folder", [None])[0], q.get("product", [None])[0]))
        if u.path == "/api/status":  # small summary for the menu bar app
            midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            with STORE.lock:
                today = sum(r["cost"] for r in STORE.records if r["ts"] >= midnight)
            ps = product_share() or {}
            return self.send(200, {"today": today, "weekly": ps.get("weekly"), "liveAt": ps.get("at"),
                                   "rows": [{"name": r["name"], "percent": r["percent"]} for r in ps.get("rows", [])],
                                   "scanned": STORE.first_scan_done})
        if u.path == "/api/session":
            sid = q.get("id", [""])[0]
            if sid.startswith("chat:"):
                row = next((x for x in (chat_rows(0) or []) if x["id"] == sid), None)
                return self.send(200, {"points": row["points"] if row else []})
            if sid.startswith("api:"):
                row = next((x for x in api_log_rows(0) if x["id"] == sid), None)
                return self.send(200, {"points": row["points"] if row else []})
            if sid.startswith("cw:"):
                cw = load_cowork() or {}
                tz = datetime.now().astimezone().tzinfo
                pts = []
                rmap = load_routine_folders()
                for r in sorted(cw.get("runs", []), key=lambda r: r.get("created") or 0):
                    if r.get("cost") and cowork_row_id(r, tz, rmap) == sid:
                        pts.append([r.get("created"), round(r["cost"], 5), (r.get("in") or 0) + (r.get("cr") or 0) + (r.get("cw") or 0), r.get("out") or 0, False, r.get("model")])
                return self.send(200, {"points": pts})
            with STORE.lock:
                rs = [r for r in STORE.records if r["sid"] == sid]
            return self.send(200, {"points": [[r["ts"], round(r["cost"], 5), r["in"] + r["cr"] + r["cw"], r["out"], r["sub"], r["model"]] for r in rs]})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/api/import":
            n = int(self.headers.get("Content-Length") or 0)
            blob = self.rfile.read(n)
            try:
                return self.send(200, {"ok": True, "chats": parse_claude_ai_export(blob)})
            except Exception as e:
                return self.send(400, {"ok": False, "error": str(e)[:300]})
        if self.path == "/api/plan":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(min(n, 200_000)))
                usage = d.get("usage") or {}
                if not isinstance(usage, dict) or "seven_day" not in usage:
                    raise ValueError("not a usage payload")
                os.makedirs(DATA, exist_ok=True)
                with open(PLAN_LIVE + ".tmp", "w") as fh:
                    json.dump({"at": time.time(), "usage": usage}, fh)
                os.replace(PLAN_LIVE + ".tmp", PLAN_LIVE)
                return self.send(200, {"ok": True})
            except Exception as e:
                return self.send(400, {"ok": False, "error": str(e)[:200]})
        if self.path == "/api/linklog":  # errors from the Chrome link, kept for troubleshooting
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(min(n, 5000)))
                with open(os.path.join(DATA, "link-errors.jsonl"), "a") as fh:
                    fh.write(json.dumps({"at": time.time(), "where": str(d.get("where"))[:40], "error": str(d.get("error"))[:300]}) + "\n")
                return self.send(200, {"ok": True})
            except Exception as e:
                return self.send(400, {"ok": False, "error": str(e)[:200]})
        if self.path == "/api/chats":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(min(n, 30_000_000)))
                chats = d.get("chats")
                if not isinstance(chats, list):
                    raise ValueError("not a chats payload")
                keep = ("id", "title", "project", "model", "created", "updated", "turns")
                chats = [{k: c.get(k) for k in keep} for c in chats if isinstance(c, dict) and c.get("id")]
                os.makedirs(DATA, exist_ok=True)
                with open(CHATS_LIVE_FILE + ".tmp", "w") as fh:
                    json.dump({"at": time.time(), "chats": chats}, fh)
                os.replace(CHATS_LIVE_FILE + ".tmp", CHATS_LIVE_FILE)
                return self.send(200, {"ok": True, "chats": len(chats)})
            except Exception as e:
                return self.send(400, {"ok": False, "error": str(e)[:200]})
        if self.path == "/api/cowork":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(min(n, 30_000_000)))
                runs = d.get("runs")
                if not isinstance(runs, list):
                    raise ValueError("not a Cowork payload")
                keep = ("id", "title", "trigger", "created", "last", "cost", "model", "in", "out", "cr", "cw", "turns")
                runs = [{k: r.get(k) for k in keep} for r in runs if isinstance(r, dict) and r.get("id")]
                os.makedirs(DATA, exist_ok=True)
                with open(COWORK_FILE + ".tmp", "w") as fh:
                    json.dump({"at": time.time(), "runs": runs}, fh)
                os.replace(COWORK_FILE + ".tmp", COWORK_FILE)
                return self.send(200, {"ok": True, "runs": len(runs)})
            except Exception as e:
                return self.send(400, {"ok": False, "error": str(e)[:200]})
        if self.path == "/api/import/clear":
            try:
                os.remove(CLAUDE_AI_FILE)
            except OSError:
                pass
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


def scanner_loop():
    while True:
        try:
            STORE.scan()
        except Exception as e:
            print("scan error:", e, file=sys.stderr)
        time.sleep(RESCAN_SECONDS)


def main():
    port = 8765
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    if "--scan-only" in sys.argv:
        STORE.scan()
        d = aggregate(sys.argv[sys.argv.index("--scan-only") + 1] if len(sys.argv) > sys.argv.index("--scan-only") + 1 else "30d")
        print(json.dumps({k: d[k] for k in ("total", "prevTotal", "messages", "sessionCount", "byProduct", "byFolder", "byModel", "insights")}, indent=1, default=str))
        print("top sessions:")
        for s in d["sessions"][:15]:
            print(f"  {s['cost']:9.2f}  {s['folder'][:22]:22}  {s['product'][:15]:15}  {s['title'][:70]}")
        print("scan seconds", STORE.scan_seconds)
        return
    threading.Thread(target=scanner_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Token Tracker running at http://localhost:{port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
