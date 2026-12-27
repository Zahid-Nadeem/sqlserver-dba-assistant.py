"""
dba_agent_gui.py - Desktop app for sqlserver_dba_agent.py (everything in one window)

Keep this file in the SAME folder as sqlserver_dba_agent.py and your .env.
    python dba_agent_gui.py                 -> opens the app
    python dba_agent_gui.py --healthcheck   -> no window; writes the report and exits
                                               (this is what the daily schedule runs)

Optional .env setting:
    HEALTHCHECK_DBS=Db1,Db2   databases to scan for fragmentation / missing indexes
                              (default: all online user databases)
"""
import os
import re
import subprocess
import sys
import queue
import threading
import traceback
import tkinter as tk
from datetime import datetime
from tkinter import scrolledtext, simpledialog, messagebox

# Make sure the agent file and .env are found no matter how the app is launched
APP_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
os.chdir(APP_DIR)
sys.path.insert(0, APP_DIR)

REPORT_DIR = os.path.join(APP_DIR, "reports")
TASK_NAME = "DBA Agent Daily Health Check"
MAX_RAW_CHARS = 30000  # cap on raw data sent to Gemini for the summary

QUICK_ACTIONS = [
    ("Databases", "List all databases with their size and recovery model."),
    ("Backups", "Show the last backup times for every database and flag any that look overdue."),
    ("Blocking", "Is there any blocking right now?"),
    ("Failed jobs", "Were there any failed SQL Agent jobs in the last 24 hours?"),
    ("Top queries", "Show the most expensive queries by CPU and comment on them."),
    ("Fragmentation", "Check index fragmentation in all my user databases (use list_databases "
                      "first, then check each user database) and summarize what needs "
                      "REORGANIZE or REBUILD."),
    ("Missing indexes", "Show the missing index suggestions and tell me which are worth "
                        "reviewing, with caveats."),
]


def flatten(content):
    """Gemini sometimes returns a list of content blocks instead of a string."""
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


# ======================= Health-check report (shared by GUI and --healthcheck) =======================
def collect_checks(mod, progress=None):
    """Run every read-only check; returns a list of (title, output)."""
    sections = []

    def add(title, fn):
        if progress:
            progress(title)
        try:
            sections.append((title, str(fn())))
        except Exception as e:
            sections.append((title, f"Check failed: {e}"))

    add("Databases", lambda: mod.list_databases.invoke({}))
    add("Last backups", lambda: mod.last_backups.invoke({}))
    add("Current blocking", lambda: mod.current_blocking.invoke({}))
    add("Failed SQL Agent jobs (last 24h)", lambda: mod.failed_agent_jobs_last_24h.invoke({}))
    add("Top 10 queries by CPU", lambda: mod.top_expensive_queries.invoke({}))

    env_dbs = os.environ.get("HEALTHCHECK_DBS", "").strip()
    try:
        dbs = [d.strip() for d in env_dbs.split(",") if d.strip()] or mod.get_databases()
    except Exception as e:
        dbs = []
        sections.append(("Database list", f"Could not list databases: {e}"))
    for db in dbs:
        add(f"Index fragmentation - {db}",
            lambda db=db: mod.index_fragmentation.invoke({"database": db}))
    add("Missing index suggestions", lambda: mod.missing_indexes.invoke({"database": ""}))
    return sections


def ai_summary(mod, raw_text):
    prompt = (
        "You are a careful SQL Server DBA. Below is the raw output of today's read-only "
        "health checks. Write a concise summary for a DBA:\n"
        "1) Overall status: OK, WARNING or CRITICAL, with one line of reasoning.\n"
        "2) Top issues in priority order (overdue backups, failed jobs, blocking, heavy "
        "fragmentation, notable missing indexes, etc.).\n"
        "3) Recommended actions. Do NOT claim anything was executed. Treat missing-index "
        "suggestions as hints to review, not instructions.\n"
        "Use only the data given; if a check shows an error or no rows, say so. "
        "Keep it under 300 words.\n\n=== RAW DATA ===\n" + raw_text[:MAX_RAW_CHARS]
    )
    return flatten(mod.llm.invoke(prompt).content)


def run_health_check(progress=None):
    """Runs all checks, writes reports\\health_<date>.md. Returns (path, summary)."""
    import sqlserver_dba_agent as mod

    started = datetime.now()
    sections = collect_checks(mod, progress)
    raw = "\n\n".join(f"## {t}\n```\n{o}\n```" for t, o in sections)
    try:
        summary = ai_summary(mod, raw)
    except Exception as e:  # e.g. Gemini 503 - the report is still useful without it
        summary = (f"(AI summary unavailable: {e})\n"
                   "The raw findings below are complete; review them directly.")

    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, f"health_{started:%Y-%m-%d_%H%M}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# SQL Server health check - {started:%Y-%m-%d %H:%M}\n\n")
        f.write(f"Server: {os.environ.get('MSSQL_SERVER', '?')}  |  Mode: read-only\n\n")
        f.write("## Summary\n\n" + summary + "\n\n---\n\n# Raw findings\n\n" + raw + "\n")
    return path, summary


def headless_health_check():
    """Used by the scheduled task: no window, errors go to reports\\scheduler.log."""
    os.makedirs(REPORT_DIR, exist_ok=True)
    log = os.path.join(REPORT_DIR, "scheduler.log")
    try:
        path, _ = run_health_check()
        msg = f"OK  report: {path}"
    except Exception:
        msg = "FAILED\n" + traceback.format_exc()
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")


# ======================= GUI =======================
class AgentApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SQL Server DBA Agent")
        self.geometry("1050x740")
        self.minsize(750, 450)
        self.q = queue.Queue()
        self.agent = None
        self.history = []  # full message history -> gives the agent memory
        self.busy = False

        # --- row 1: quick checks ---
        top = tk.Frame(self)
        top.pack(fill=tk.X, padx=8, pady=(8, 0))
        tk.Label(top, text="Quick checks:").pack(side=tk.LEFT)
        self.quick_btns = []
        for label, prompt in QUICK_ACTIONS:
            b = tk.Button(top, text=label, command=lambda p=prompt: self.send(p))
            b.pack(side=tk.LEFT, padx=3)
            self.quick_btns.append(b)
        tk.Button(top, text="New chat", command=self.new_chat).pack(side=tk.RIGHT)

        # --- row 2: health-check report + schedule ---
        top2 = tk.Frame(self)
        top2.pack(fill=tk.X, padx=8, pady=(4, 0))
        tk.Label(top2, text="Daily report:").pack(side=tk.LEFT)
        self.hc_btn = tk.Button(top2, text="Run health check now", command=self.start_health_check)
        self.hc_btn.pack(side=tk.LEFT, padx=3)
        self.quick_btns.append(self.hc_btn)
        tk.Button(top2, text="Open reports folder", command=self.open_reports).pack(side=tk.LEFT, padx=3)
        tk.Button(top2, text="Schedule daily...", command=self.schedule_daily).pack(side=tk.LEFT, padx=3)
        tk.Button(top2, text="Remove schedule", command=self.remove_schedule).pack(side=tk.LEFT, padx=3)

        # --- chat area ---
        self.chat = scrolledtext.ScrolledText(
            self, wrap=tk.WORD, state=tk.DISABLED, font=("Segoe UI", 10), padx=10, pady=10
        )
        self.chat.pack(fill=tk.BOTH, expand=True, padx=8, pady=6)
        self.chat.tag_config("user", foreground="#0b5cad", font=("Segoe UI", 10, "bold"))
        self.chat.tag_config("agent", foreground="#1a1a1a")
        self.chat.tag_config("tool", foreground="#7a4f00", font=("Consolas", 9))
        self.chat.tag_config("sys", foreground="#888888", font=("Segoe UI", 9, "italic"))
        self.chat.tag_config("err", foreground="#b00020")

        # --- input ---
        bottom = tk.Frame(self)
        bottom.pack(fill=tk.X, padx=8, pady=(0, 4))
        self.entry = tk.Text(bottom, height=3, font=("Segoe UI", 10), wrap=tk.WORD)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.entry.bind("<Return>", self.on_enter)  # Enter=send, Shift+Enter=newline
        self.send_btn = tk.Button(bottom, text="Send", width=10, command=self.send)
        self.send_btn.pack(side=tk.LEFT, padx=(8, 0), fill=tk.Y)

        self.status = tk.Label(self, text="Loading agent...", anchor="w", fg="#555")
        self.status.pack(fill=tk.X, padx=10, pady=(0, 6))

        self.set_enabled(False)
        threading.Thread(target=self.load_agent, daemon=True).start()
        self.after(100, self.poll)

    # ---------- helpers ----------
    def append(self, text, tag="agent"):
        self.chat.config(state=tk.NORMAL)
        self.chat.insert(tk.END, text, tag)
        self.chat.see(tk.END)
        self.chat.config(state=tk.DISABLED)

    def set_enabled(self, on):
        state = tk.NORMAL if on else tk.DISABLED
        self.send_btn.config(state=state)
        for b in self.quick_btns:
            b.config(state=state)

    def new_chat(self):
        if self.busy:
            return
        self.history = []
        self.chat.config(state=tk.NORMAL)
        self.chat.delete("1.0", tk.END)
        self.chat.config(state=tk.DISABLED)
        self.append("New conversation started.\n\n", "sys")

    def on_enter(self, event):
        if event.state & 0x0001:  # Shift held -> newline
            return None
        self.send()
        return "break"

    # ---------- agent chat ----------
    def load_agent(self):
        try:
            import sqlserver_dba_agent as mod  # runs load_dotenv + builds the agent
            self.agent = mod.agent
            self.q.put(("ready", None))
        except KeyError as e:
            self.q.put(("fatal", f"Missing environment variable {e}. Check your .env file "
                                 f"(it must be in {APP_DIR})."))
        except Exception as e:
            self.q.put(("fatal", f"Failed to load agent: {e}"))

    def send(self, text=None):
        if self.busy or self.agent is None:
            return
        if text is None:
            text = self.entry.get("1.0", tk.END).strip()
            self.entry.delete("1.0", tk.END)
        if not text:
            return
        self.busy = True
        self.set_enabled(False)
        self.status.config(text="Agent is working...")
        self.append(f"You: {text}\n", "user")
        threading.Thread(target=self.run_agent, args=(text,), daemon=True).start()

    def run_agent(self, text):
        try:
            before = len(self.history)
            result = self.agent.invoke({"messages": self.history + [("user", text)]})
            msgs = result["messages"]
            self.history = msgs
            for m in msgs[before:]:  # show tool calls made during this turn
                for call in getattr(m, "tool_calls", None) or []:
                    args = call.get("args") or {}
                    detail = f"  {args}" if args else ""
                    self.q.put(("tool", f"  [tool] {call['name']}{detail}\n"))
            self.q.put(("answer", flatten(msgs[-1].content)))
        except Exception as e:
            self.q.put(("err", f"Error: {e}"))

    # ---------- health-check report ----------
    def start_health_check(self):
        if self.busy or self.agent is None:
            return
        self.busy = True
        self.set_enabled(False)
        self.status.config(text="Health check running (can take a minute or two)...")
        self.append("Running full health check...\n", "sys")
        threading.Thread(target=self._health_worker, daemon=True).start()

    def _health_worker(self):
        try:
            path, summary = run_health_check(
                progress=lambda t: self.q.put(("tool", f"  [check] {t}\n")))
            self.q.put(("answer", f"{summary}\n\nFull report saved to:\n{path}"))
        except Exception as e:
            self.q.put(("err", f"Health check failed: {e}"))

    def open_reports(self):
        os.makedirs(REPORT_DIR, exist_ok=True)
        try:
            os.startfile(REPORT_DIR)  # Windows
        except Exception as e:
            self.append(f"Could not open folder: {e}\n", "err")

    # ---------- daily schedule (Windows Task Scheduler) ----------
    def schedule_daily(self):
        t = simpledialog.askstring("Schedule daily report",
                                   "Time to run every day (24-hour HH:MM):",
                                   initialvalue="07:00", parent=self)
        if not t:
            return
        t = t.strip()
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t):
            messagebox.showerror("Invalid time", "Please use HH:MM, for example 07:00 or 18:30.")
            return
        # pythonw = no console window; same folder as the current Python (keeps your venv)
        exe_dir = os.path.dirname(sys.executable)
        pythonw = os.path.join(exe_dir, "pythonw.exe")
        if not os.path.exists(pythonw):
            pythonw = sys.executable
        script = os.path.abspath(sys.argv[0])
        tr = f'"{pythonw}" "{script}" --healthcheck'
        try:
            r = subprocess.run(
                ["schtasks", "/Create", "/SC", "DAILY", "/ST", t, "/TN", TASK_NAME, "/TR", tr, "/F"],
                capture_output=True, text=True)
            if r.returncode != 0:
                self.append(f"Could not create schedule: {r.stderr.strip() or r.stdout.strip()}\n", "err")
                return
            # best effort: if the laptop was off at the scheduled time, run when it is next on
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Set-ScheduledTask -TaskName '{TASK_NAME}' -Settings "
                 "(New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
                 "-DontStopIfGoingOnBatteries)"],
                capture_output=True, text=True)
            self.append(f"Scheduled: health check runs daily at {t}. If the laptop is off then, "
                        f"it runs when it is next on. Reports go to {REPORT_DIR}; "
                        f"errors go to reports\\scheduler.log.\n\n", "sys")
        except Exception as e:
            self.append(f"Could not create schedule: {e}\n", "err")

    def remove_schedule(self):
        if not messagebox.askyesno("Remove schedule", "Remove the daily health-check schedule?"):
            return
        r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            self.append("Daily schedule removed.\n\n", "sys")
        else:
            self.append(f"Nothing removed: {r.stderr.strip() or r.stdout.strip()}\n", "err")

    # ---------- queue pump ----------
    def poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "ready":
                    self.append("Agent ready. Ask a DBA question or use a quick check.\n\n", "sys")
                    self.status.config(text="Ready (read-only mode)")
                    self.set_enabled(True)
                    self.entry.focus_set()
                elif kind == "tool":
                    self.append(payload, "tool")
                elif kind == "answer":
                    self.append(f"\nAgent: {payload}\n\n", "agent")
                    self.finish()
                elif kind == "err":
                    self.append(f"{payload}\n\n", "err")
                    self.finish()
                elif kind == "fatal":
                    self.append(f"{payload}\n", "err")
                    self.status.config(text="Agent failed to load")
        except queue.Empty:
            pass
        self.after(100, self.poll)

    def finish(self):
        self.busy = False
        self.set_enabled(True)
        self.status.config(text="Ready (read-only mode)")
        self.entry.focus_set()


if __name__ == "__main__":
    if "--healthcheck" in sys.argv:
        headless_health_check()
    else:
        AgentApp().mainloop()
