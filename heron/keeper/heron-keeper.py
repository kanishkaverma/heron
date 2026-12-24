#!/usr/bin/env python3
"""heron-keeper: keeps the one Heron chat running on an available computer.

Runs on every Heron computer (launchd / systemd user service), next to Zeron.
Every few seconds it finds the Heron chat (the top-level chat whose working
folder is `~/heron`, oldest first) and:

- if this computer hosts it: makes sure the chat uses this computer's Heron
  model (`~/heron/.pi/settings.json`), because a bare model id reported by Pi
  can resolve to a provider whose login has lapsed here;
- if its computer has been offline for OFFLINE_SECS and this is the
  first computer in PRIORITY that is online: takes the chat over (Zeron's
  `setChatHost`). Messages waiting for the dead computer run here, and the
  Heron Pi extension catches the new session up from the chat's transcript.

Config (optional): ~/.heron/keeper.json
  {"priority": ["nishka-server", "zeph", "Kanishka’s MacBook Pro"],
   "offline_secs": 120, "interval_secs": 15}
Talks to the local engine only: `zeron mcp` for reads, the engine's IPC for
the two writes. Logs to stdout (one line per decision).
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
CONFIG = os.path.join(HOME, ".heron", "keeper.json")
DEFAULTS = {
    "priority": ["nishka-server", "zeph", "Kanishka\u2019s MacBook Pro"],
    "offline_secs": 120,
    "interval_secs": 10,
}
HERON_CWDS = {"~/heron", "~/heron/"}


def log(*parts):
    print(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


def config():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.load(open(CONFIG)))
    except Exception:
        pass
    return cfg


def zeron_exe():
    app = "/Applications/Zeron.app/Contents/MacOS/zeron"
    if os.path.exists(app):
        return app
    return shutil.which("zeron") or os.path.join(HOME, ".local", "bin", "zeron")


# ---------------------------------------------------------------- MCP reads

class Mcp:
    def __init__(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ZERON_CHAT")}
        self.p = subprocess.Popen([zeron_exe(), "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, env=env)
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "heron-keeper", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()

    def rpc(self, method, params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("zeron mcp closed")
            msg = json.loads(line)
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(json.dumps(msg["error"]))
                return msg["result"]

    def tool(self, name, args=None):
        res = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise RuntimeError(text)
        return json.loads(text)

    def close(self):
        try:
            self.p.terminate()
        except Exception:
            pass


# ---------------------------------------------------------------- IPC writes

def ipc(method, params):
    """One call on the engine's IPC WebSocket (node is on every Heron computer)."""
    token_file = os.path.join(HOME, ".zeron", "ipc-token")
    script = r"""
const fs = require("fs");
const [method, params, tokenFile, port] = process.argv.slice(1);
const token = fs.readFileSync(tokenFile, "utf8").trim();
const ws = new WebSocket(`ws://127.0.0.1:${port}`, { headers: { Authorization: `Bearer ${token}` } });
ws.onopen = () => ws.send(JSON.stringify({ id: 1, method, params: JSON.parse(params) }));
ws.onmessage = (m) => { const d = JSON.parse(m.data); if (d.id === 1) { console.log(JSON.stringify(d)); process.exit(0); } };
ws.onerror = (e) => { console.error(String(e.message || e)); process.exit(1); };
setTimeout(() => process.exit(2), 15000);
"""
    node = shutil.which("node") or "/opt/homebrew/bin/node"
    out = subprocess.run([node, "-e", script, method, json.dumps(params), token_file,
                          os.environ.get("ZERON_IPC_PORT", "27654")],
                         capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError(f"ipc {method}: {out.stderr.strip() or out.returncode}")
    reply = json.loads(out.stdout.strip().splitlines()[-1])
    if "error" in reply or "err" in reply:
        raise RuntimeError(f"ipc {method}: {reply}")
    return reply


# ---------------------------------------------------------------- decisions

MODELS = os.path.join(HOME, ".heron", "models.json")        # working models here, best first
MODEL_STATE = os.path.join(HOME, ".heron", "model-state.json")  # {"index", "until"}: a fallback in use
# {"chat", "model"}: the model the keeper last put the chat on while this computer hosts it.
# A different model after that is the person's pick from the app, and stays.
MODEL_APPLIED = os.path.join(HOME, ".heron", "model-applied.json")
MODEL_TROUBLE = re.compile(r"rate.?limit|session limit|usage limit|quota|429|401|403|authenticat|expired|overloaded|subscription", re.I)
FALLBACK_SECS = 3600
# "You've hit your session limit · resets 2pm (America/Vancouver)"
LIMIT_RESET = re.compile(r"resets\s+(\d{1,2})(?::(\d\d))?\s*([ap])\.?m\.?\s*\(([^)]+)\)", re.I)


def limit_reset(text, now=None):
    """When the limit in `text` resets (epoch seconds), or None if it doesn't say."""
    m = LIMIT_RESET.search(text or "")
    if not m:
        return None
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(m.group(4).strip())
    except Exception:
        return None
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
    local = datetime.datetime.fromtimestamp(time.time() if now is None else now, tz)
    at = local.replace(hour=hour, minute=int(m.group(2) or 0), second=0, microsecond=0)
    if at <= local:
        at += datetime.timedelta(days=1)
    return at.timestamp()


def heron_models():
    try:
        lst = json.load(open(MODELS))
        if isinstance(lst, list) and lst:
            return lst
    except Exception:
        pass
    try:
        s = json.load(open(os.path.join(HOME, "heron", ".pi", "settings.json")))
        if s.get("defaultProvider") and s.get("defaultModel"):
            return [f"{s['defaultProvider']}/{s['defaultModel']}"]
    except Exception:
        pass
    return []


def heron_model():
    """The model Heron's chat uses here: the first that works, or the
    fallback switched to after a limit (for an hour)."""
    models = heron_models()
    if not models:
        return None
    try:
        st = json.load(open(MODEL_STATE))
        if st.get("until", 0) > time.time():
            return models[st.get("index", 0) % len(models)]
    except Exception:
        pass
    return models[0]


def fall_back(mcp, chat):
    """The chat's last reply failed on a limit or a login: switch to the next
    working model until the limit resets (an hour when the error doesn't say)
    and have Heron redo the request."""
    if chat.get("sessionStatus") != "errored":
        return
    models = heron_models()
    if len(models) < 2:
        return
    msgs = mcp.tool("read_chat", {"chat": chat["id"], "limit": 3}).get("messages", [])
    bad = next((m for m in reversed(msgs) if m.get("role") == "assistant" and m.get("errors")), None)
    if not bad or not MODEL_TROUBLE.search(" ".join(bad["errors"])):
        return
    try:
        st = json.load(open(MODEL_STATE))
    except Exception:
        st = {}
    if st.get("handled") == bad["id"]:
        return
    current = chat.get("model")
    index = (models.index(current) + 1) % len(models) if current in models else 1
    reset = limit_reset(" ".join(bad["errors"]))
    until = reset + 120 if reset and reset - time.time() < 8 * 3600 else time.time() + FALLBACK_SECS
    json.dump({"index": index, "until": until, "handled": bad["id"]}, open(MODEL_STATE, "w"))
    set_model(mcp, chat, models[index])
    mcp.tool("send_message", {"chat": chat["id"], "text": f"\u27f3 {current} hit a limit; now on {models[index]}. Please redo my last request."})
    log(f"model trouble on {current}: switched {chat['id'][:8]} to {models[index]}")


def set_model(mcp, chat, want):
    full = mcp.tool("get_chat", {"chat": chat["id"]})
    ipc("Mutate", {"op": "setChatConfig", "chatId": chat["id"], "config": {
        "harness": full.get("harness") or "pi", "model": want, "reasoning": full.get("reasoning"),
        "modelOptions": {}, "sandbox": "danger-full-access"}})


def iso_age(ts):
    if not ts:
        return 1e12
    t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()


def find_heron_chat(mcp):
    """The Heron chat: top-level, working in ~/heron, live before archived,
    the oldest first. An archived one is brought back (never two Herons)."""
    chats = mcp.tool("list_chats", {"limit": 500, "include_archived": True})["chats"]
    mine = [c for c in chats if not c.get("parentChatId") and (c.get("cwd") or "") in HERON_CWDS
            and c.get("title") == "Heron"]
    mine.sort(key=lambda c: (bool(c.get("archived")), c.get("createdAt") or ""))
    if not mine:
        return None
    chat = mine[0]
    if chat.get("archived"):
        mcp.tool("archive_chat", {"chat": chat["id"], "archived": False})
        log(f"brought {chat['id'][:8]} back from Archived")
    return chat


# ---------------------------------------------------------------- tasks
#
# Background tasks live in ~/.heron/threads, the same on every computer
# (Syncthing). The leader (first online computer in priority order) leases
# each task that needs running to the least busy online computer, and moves
# a task whose computer has gone offline to another one (attempt + 1). Every
# keeper runs the tasks leased to its own computer (runner.mjs) and stops
# local runs of tasks leased elsewhere. Who writes which file: runner.mjs.

THREADS = os.path.join(HOME, ".heron", "threads")
RUNS = os.path.join(HOME, ".heron", "runs")  # this computer only: pid per task
FINAL = {"done", "failed", "stopped"}
MAX_RESTARTS = 2


def read_json(path, default=None):
    try:
        return json.load(open(path))
    except Exception:
        return default


def write_json(path, value):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(value, f, indent=2)
    os.replace(tmp, path)


def tasks():
    try:
        names = sorted(os.listdir(THREADS))
    except FileNotFoundError:
        return []
    out = []
    for name in names:
        d = os.path.join(THREADS, name)
        request = read_json(os.path.join(d, "request.json"))
        if not request or not os.path.exists(os.path.join(d, "spec.json")):
            continue
        out.append({
            "id": name, "dir": d, "request": request,
            "lease": read_json(os.path.join(d, "lease.json"), {}),
            "status": read_json(os.path.join(d, "status.json"), {}),
            "stop": read_json(os.path.join(d, "stop.json"), {}),
        })
    return out


def needs_run(t):
    req, st = t["request"]["req"], t["status"]
    if t["stop"].get("req") == req:
        return False
    return not (st.get("req") == req and st.get("state") in FINAL)


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def local_run(tid):
    run = read_json(os.path.join(RUNS, f"{tid}.json"), {})
    return run if pid_alive(run.get("pid")) else None


def kill_run(tid, run, sig):
    import signal
    try:
        os.killpg(run["pid"], getattr(signal, sig))
    except OSError:
        try:
            os.kill(run["pid"], getattr(signal, sig))
        except OSError:
            pass


def start_run(t, attempt, resume):
    os.makedirs(RUNS, exist_ok=True)
    runner = os.path.join(HOME, "heron", ".pi", "extensions", "heron", "runner.mjs")
    node = shutil.which("node") or "/opt/homebrew/bin/node"
    pi = shutil.which("pi") or os.path.join(HOME, ".local", "bin", "pi")
    req = t["request"]["req"]
    args = [node, runner, t["dir"], str(req), str(attempt)] + (["--resume"] if resume else [])
    env = {k: v for k, v in os.environ.items() if not k.startswith("ZERON_")}
    env["HERON_PI"] = pi
    p = subprocess.Popen(args, cwd=t["dir"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    write_json(os.path.join(RUNS, f"{t['id']}.json"), {"pid": p.pid, "req": req, "attempt": attempt, "at": time.time()})
    log(f"task {t['id']}: started request {req} attempt {attempt}{' (resuming)' if resume else ''}")


def schedule(devices, me, online, cfg):
    """`devices`/`online` are None when Zeron is unreachable: then only run
    what is already leased here."""
    all_tasks = tasks()
    if devices is not None:
        heron = [d for name in cfg["priority"] for d in devices if d["name"] == name]
        up = [d for d in heron if online(d)]
        if up and up[0]["id"] == me["id"]:
            lead(all_tasks, heron, up)
    for t in all_tasks:
        own_duties(t, me)


def lead(all_tasks, heron, up):
    by_id = {d["id"]: d for d in heron}
    load = {d["id"]: 0 for d in up}
    for t in all_tasks:
        lease = t["lease"]
        if needs_run(t) and lease.get("req") == t["request"]["req"] and lease.get("owner") in load:
            load[lease["owner"]] += 1

    def least(exclude=None):
        cands = [d for d in up if d["id"] != exclude]
        return min(cands, key=lambda d: load[d["id"]]) if cands else None

    for t in all_tasks:
        if not needs_run(t):
            continue
        req, lease = t["request"]["req"], t["lease"]
        if lease.get("req") != req:
            d = least()
            write_json(os.path.join(t["dir"], "lease.json"),
                       {"req": req, "attempt": 1, "owner": d["id"], "ownerName": d["name"], "at": time.time()})
            load[d["id"]] += 1
            log(f"task {t['id']}: request {req} -> {d['name']}")
        elif lease.get("owner") not in load:
            d = least(exclude=lease.get("owner"))
            if not d:
                continue
            gone = by_id.get(lease.get("owner"), {}).get("name", lease.get("ownerName"))
            write_json(os.path.join(t["dir"], "lease.json"),
                       {"req": req, "attempt": lease.get("attempt", 1) + 1, "owner": d["id"], "ownerName": d["name"],
                        "at": time.time(), "movedFrom": gone})
            load[d["id"]] += 1
            log(f"task {t['id']}: {gone} is offline, moved to {d['name']} (attempt {lease.get('attempt', 1) + 1})")


def own_duties(t, me):
    req, lease, st = t["request"]["req"], t["lease"], t["status"]
    run = local_run(t["id"])
    mine = lease.get("req") == req and lease.get("owner") == me["id"]
    if run and (not mine or run.get("req") != req or run.get("attempt") != lease.get("attempt")):
        # The task moved to another computer (or on to a newer request).
        kill_run(t["id"], run, "SIGKILL")
        log(f"task {t['id']}: stopped the local run (now leased to {lease.get('ownerName')})")
        return
    if not mine:
        return
    if t["stop"].get("req") == req:
        if run:
            kill_run(t["id"], run, "SIGTERM")
            log(f"task {t['id']}: stopped on request")
        return
    if not needs_run(t) or run:
        return
    attempt = lease.get("attempt", 1)
    same = st.get("req") == req and st.get("attempt") == attempt
    if same and st.get("state") == "running":
        # Ours, marked running, but no process: the run died (a restart?).
        if st.get("restarts", 0) >= MAX_RESTARTS:
            write_json(os.path.join(t["dir"], "status.json"),
                       {**st, "state": "failed", "error": "The task's run kept dying.", "endedAt": time.time() * 1000})
            log(f"task {t['id']}: gave up after {MAX_RESTARTS} restarts")
            return
        start_run(t, attempt, resume=True)
    elif not same:
        start_run(t, attempt, resume=attempt > 1)


# ---------------------------------------------------------------- status board
#
# The board (~/.heron/shared/status: `st`, status.json, index.html) is served
# from one computer (BOARD_HOST). Its keeper mirrors every thread there each
# tick as job "t:<thread id>" with "auto": true. Heron's own entries (`st job`,
# no "auto") are never touched.

BOARD_DIR = os.path.join(HOME, ".heron", "shared", "status")
BOARD_HOST = "nishka-server"
BOARD_KEEP_SECS = 24 * 3600   # finished threads stay this long
BOARD_KEEP_FINISHED = 15       # and at most this many of them
BOARD_RENDER_SECS = 60         # re-render (the "ago"s) at least this often
board_state = {"rendered": 0}


def board_module():
    from importlib.machinery import SourceFileLoader
    import importlib.util
    path = os.path.join(BOARD_DIR, "st")
    loader = SourceFileLoader("heron_status_board", path)
    spec = importlib.util.spec_from_loader("heron_status_board", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def clip(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def first_sentence(text):
    text = re.sub(r"\*\*|`|^\s*[#>]+\s*", "", text or "", flags=re.M).strip()
    m = re.match(r"(.+?[.!?])(\s|$)", " ".join(text.split()))
    return m.group(1) if m else text


def thread_board_entry(t, now):
    """The board entry for one thread, or None to leave it off."""
    req, st, lease = t["request"]["req"], t["status"], t["lease"]
    spec = read_json(os.path.join(t["dir"], "spec.json"), {})
    title = clip(spec.get("title") or t["id"], 80)
    mine = st.get("req") == req
    where = (st.get("host") if mine else None) or lease.get("ownerName") or ""
    on = f"on {where}" if where else ""
    stopping = t["stop"].get("req") == req
    if mine and st.get("state") in FINAL:
        state = st["state"]
        at = (st.get("endedAt") or 0) / 1000 or now
        if now - at > BOARD_KEEP_SECS:
            return None
        if state == "done":
            result = ""
            try:
                result = open(os.path.join(t["dir"], f"result-{req}.md")).read()
            except OSError:
                try:
                    result = open(os.path.join(t["dir"], "result.md")).read()
                except OSError:
                    pass
            note = clip(first_sentence(result), 140) or on
        elif state == "failed":
            note = clip(f"{on}: {st.get('error') or 'failed'}", 140)
        else:
            note = "Stopped."
    elif mine and st.get("state") == "running":
        state, at = "running", (st.get("startedAt") or 0) / 1000 or now
        note = on
        if st.get("attempt", 1) > 1:
            note += f" (attempt {st['attempt']})"
        if st.get("waitingOn"):
            note += " · waiting on: " + "; ".join(clip(w, 60) for w in st["waitingOn"][:2])
        if stopping:
            note += " · stopping"
    elif stopping:
        return None
    else:
        state = "queued"
        at = (lease.get("at") if lease.get("req") == req else None) or (spec.get("createdAt") or 0) / 1000 or now
        note = f"starting {on}" if lease.get("req") == req else "waiting for a computer"
    return {"title": title, "state": state, "note": clip(note, 160), "t": at, "auto": True,
            "computer": where, "thread": t["id"]}


def sync_board(me):
    """Mirror the threads into the status board (only on BOARD_HOST)."""
    if me.get("name") != config().get("board_host", BOARD_HOST):
        return
    if not os.path.exists(os.path.join(BOARD_DIR, "st")):
        return
    now = time.time()
    want = {}
    for t in tasks():
        e = thread_board_entry(t, now)
        if e:
            want[f"t:{t['id']}"] = e
    finished = sorted((k for k, e in want.items() if e["state"] in FINAL), key=lambda k: -want[k]["t"])
    for k in finished[BOARD_KEEP_FINISHED:]:
        del want[k]
    st = board_module()
    import fcntl
    with open(os.path.join(HOME, ".heron", ".board.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        d = st.load()
        jobs = d.setdefault("jobs", {})
        have = {k: v for k, v in jobs.items() if v.get("auto")}
        changed = have != want
        if changed:
            for k in have:
                if k not in want:
                    del jobs[k]
            for k, e in want.items():
                if have.get(k) != e:
                    jobs[k] = e
                    log(f"board: {k} {e['state']}")
            st.save(d)
        if changed or now - board_state["rendered"] >= BOARD_RENDER_SECS:
            st.render(d)
            board_state["rendered"] = now


def drop_mcp(state):
    mcp = state.pop("mcp", None)
    if mcp:
        mcp.close()


def connect(state):
    """The MCP client, kept between ticks: (mcp, devices). devices is None on a
    new client. One that died, lost the engine or runs an older zeron than the
    installed one is replaced, so a failure here means what it always did."""
    try:
        build = os.stat(zeron_exe()).st_mtime_ns
    except OSError:
        build = None
    mcp = state.get("mcp")
    if mcp and state.get("mcp_build") == build:
        try:
            return mcp, mcp.tool("list_devices")["devices"]
        except Exception:
            pass
    drop_mcp(state)
    state["mcp"] = Mcp()
    state["mcp_build"] = build
    return state["mcp"], None


def tick(cfg, state):
    try:
        mcp, devices = connect(state)
    except Exception as e:
        log("zeron unreachable:", str(e)[:200])
        if state.get("me"):
            schedule(None, state["me"], None, cfg)
            try:
                sync_board(state["me"])
            except Exception as e:
                log("board error:", str(e)[:200])
        return
    try:
        if devices is None:
            devices = mcp.tool("list_devices")["devices"]
        me = next(d for d in devices if d.get("local"))
        state["me"] = me
        offline = cfg["offline_secs"]
        online = lambda d: d.get("local") or iso_age(d.get("lastSeenAt")) < offline
        try:
            keep_chat(mcp, cfg, devices, me, online)
        finally:
            schedule(devices, me, online, cfg)
            try:
                sync_board(me)
            except Exception as e:
                log("board error:", str(e)[:200])
    except Exception as e:
        drop_mcp(state)
        if state.get("me"):
            schedule(None, state["me"], None, cfg)
        raise e


NUDGE = "\u27f3 Background results are ready."
NUDGE_AFTER_SECS = 45
nudged = {}


def nudge_for_reports(mcp, chat):
    """A task finished but no live Heron agent reported it (the chat moved
    here and nobody has written since): post a short note into the chat so
    its agent starts and delivers the waiting reports."""
    now = time.time()
    waiting = []
    for t in tasks():
        req, st = t["request"]["req"], t["status"]
        spec = read_json(os.path.join(t["dir"], "spec.json"), {})
        if spec.get("chat") not in (None, chat["id"]):
            continue
        if st.get("req") != req or st.get("state") not in FINAL:
            continue
        if os.path.exists(os.path.join(t["dir"], f"notified-{req}")):
            continue
        delivering = read_json(os.path.join(t["dir"], f"delivering-{req}"), None)
        if delivering and now - (delivering.get("at") or 0) / 1000 < 180:
            continue
        if now - (st.get("endedAt") or now * 1000) / 1000 < NUDGE_AFTER_SECS:
            continue
        if now - nudged.get((t["id"], req), 0) < 300:
            continue
        waiting.append((t["id"], req))
    if not waiting or (chat.get("sessionStatus") or "idle") in ("working", "awaitingInput"):
        return
    mcp.tool("send_message", {"chat": chat["id"], "text": NUDGE})
    for key in waiting:
        nudged[key] = now
    log(f"nudged {chat['id'][:8]}: {len(waiting)} report(s) waiting")


def keep_chat(mcp, cfg, devices, me, online):
        chat = find_heron_chat(mcp)
        offline = cfg["offline_secs"]
        if not chat:
            # No Heron chat yet (first run, or it was archived): the first
            # online computer in priority order makes one here, in ~/heron.
            first = next((d for name in cfg["priority"] for d in devices if d["name"] == name and online(d)), None)
            if first and first["id"] == me["id"]:
                made = mcp.tool("create_chat", {"kind": "chat", "device": me["id"], "harness": "pi",
                                                "cwd": "~/heron", "title": "Heron"})
                log(f"made the Heron chat {made.get('chatId', '')[:8]} here")
            return
        host = next((d for d in devices if d["id"] == chat["deviceId"]), None)
        if chat["deviceId"] == me["id"]:
            fall_back(mcp, chat)
            nudge_for_reports(mcp, chat)
            want = heron_model()
            applied = {"chat": chat["id"], "model": want}
            if want and read_json(MODEL_APPLIED) != applied:
                if chat.get("model") != want:
                    set_model(mcp, chat, want)
                    log(f"model {chat.get('model')} -> {want} on {chat['id'][:8]}")
                write_json(MODEL_APPLIED, applied)
            return
        # Hosted elsewhere: when it comes back, put it on this computer's model again.
        if os.path.exists(MODEL_APPLIED):
            os.remove(MODEL_APPLIED)
        if host and online(host):
            # Fail back: the chat is on a lower-priority computer (it took
            # over while this one was down), this is the first online one, and
            # the chat has been quiet for a while: bring it home.
            order = [d["id"] for name in cfg["priority"] for d in devices if d["name"] == name and online(d)]
            quiet = (chat.get("sessionStatus") or "idle") not in ("working", "awaitingInput") \
                and iso_age(chat.get("lastMessageAt")) > cfg.get("failback_quiet_secs", 600)
            if order and order[0] == me["id"] and host["id"] in order and quiet:
                ipc("Mutate", {"op": "setChatHost", "chatId": chat["id"], "deviceId": me["id"]})
                log(f"took {chat['id'][:8]} back from {host['name']} (quiet, this computer is preferred)")
            return
        # The host is gone: the first online computer in priority order takes over.
        names = {d["name"]: d for d in devices}
        for name in cfg["priority"]:
            d = names.get(name)
            if not d or d["id"] == chat["deviceId"] or not online(d):
                continue
            if d["id"] != me["id"]:
                return  # someone ahead of us will take it
            ipc("Mutate", {"op": "setChatHost", "chatId": chat["id"], "deviceId": me["id"]})
            log(f"took over {chat['id'][:8]} from {host['name'] if host else chat['deviceId']} "
                f"(last seen {int(iso_age(host.get('lastSeenAt')) if host else -1)}s ago)")
            return


PI_SYNC_EVERY = 1800


def maybe_pi_sync(state):
    """Every 30 minutes, in the background: make this computer's Pi setup
    match the others (pi_sync.py: skills, extensions, packages, MCP, version)."""
    proc = state.get("pi_sync")
    if proc and proc.poll() is None:
        return
    state.setdefault("pi_sync_at", time.time() - PI_SYNC_EVERY + 60)  # first run a minute after start
    if time.time() - state["pi_sync_at"] < PI_SYNC_EVERY:
        return
    state["pi_sync_at"] = time.time()
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pi_sync.py")
    if os.path.exists(script):
        state["pi_sync"] = subprocess.Popen([sys.executable, script], stdout=sys.stdout, stderr=sys.stdout,
                                            stdin=subprocess.DEVNULL, start_new_session=True)


def main():
    once = "--once" in sys.argv
    state = {}
    log("heron-keeper started", zeron_exe(), "model", heron_model())
    while True:
        cfg = config()
        try:
            tick(cfg, state)
        except Exception as e:
            log("error:", str(e)[:300])
        if once:
            drop_mcp(state)
            break
        try:
            maybe_pi_sync(state)
        except Exception as e:
            log("pi-sync error:", str(e)[:200])
        time.sleep(cfg["interval_secs"])


if __name__ == "__main__":
    main()
