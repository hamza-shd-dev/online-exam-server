"""
gui_client.py - a desktop window (tkinter) for one student, on top of the SAME TCP protocol.

This is only a different FRONT END for ExamClient (client.py). It does not change the
protocol or the server: it still opens one persistent TCP connection, frames every message
with a 4-byte length, retries with the same seq, and reconnects + RESUMEs after a drop.

WHY A BACKGROUND THREAD?
    Every network call (login, save, submit...) may block for a while: waiting for the
    server's commit, or retrying with backoff after a drop. If we called it directly from a
    button, the whole window would freeze. So all calls go into a queue and ONE worker
    thread runs them in order (ExamClient is not thread-safe, so one worker is enough and
    keeps requests in order). When a call finishes, the worker puts the result in a second
    queue, and the tkinter thread checks that queue every 50 ms: only the tkinter thread
    may touch the window.

        button click -> jobs queue -> worker thread -> ExamClient -> TCP -> server
        window update <- tkinter thread (every 50 ms) <- results queue

Run (the server must already be running in another terminal):
    python gui_client.py
    python gui_client.py --port 9001 --student S0042
"""

import argparse
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from client import ExamClient, ExamError
from store import default_password

PURPLE = "#5B2C8F"
HEARTBEAT_EVERY_MS = 20_000          # same heartbeat interval as the command-line client


class Worker:
    """One background thread that runs network calls one after another."""

    def __init__(self, root):
        self.root = root
        self.jobs = queue.Queue()          # tkinter thread -> worker: calls to run
        self.results = queue.Queue()       # worker -> tkinter thread: finished calls
        threading.Thread(target=self._loop, name="network", daemon=True).start()
        self._deliver()

    def run(self, call, on_done):
        """Queue call(); later on_done(result, error) runs on the tkinter thread."""
        self.jobs.put((call, on_done))

    def _loop(self):
        """Worker thread: run each call; never touch the window from here (tkinter is not thread-safe)."""
        while True:
            call, on_done = self.jobs.get()
            try:
                result, error = call(), None
            except Exception as exc:                     # ExamError, network errors after all retries
                result, error = None, exc
            self.results.put((on_done, result, error))

    def _deliver(self):
        """Tkinter thread: every 50 ms hand finished results to their callbacks."""
        while not self.results.empty():
            on_done, result, error = self.results.get()
            on_done(result, error)
        self.root.after(50, self._deliver)


class ExamWindow:
    def __init__(self, root, host, port, student):
        self.root = root
        self.worker = Worker(root)
        self.client = None
        self.questions = []                # from GET_PAPER
        self.current = None                # question id shown on the right
        self.deadline = None               # time.monotonic() when the exam ends (from server remaining_ms)

        root.title("Online Exam - student client")
        scale = root.winfo_fpixels("1i") / 96          # 1.0 at 100 % display scaling, 1.25 at 125 %, ...
        root.geometry(f"{int(920 * scale)}x{int(640 * scale)}")
        root.configure(bg="white")
        style = ttk.Style()
        style.configure("Purple.TButton", foreground=PURPLE, font=("Segoe UI", 10, "bold"))

        # ---- top bar: who, timer, connection state ----
        top = tk.Frame(root, bg=PURPLE)
        top.pack(fill="x")
        self.who = tk.Label(top, text="Not logged in", fg="white", bg=PURPLE, font=("Segoe UI", 12, "bold"))
        self.who.pack(side="left", padx=12, pady=8)
        self.timer = tk.Label(top, text="--:--", fg="white", bg=PURPLE, font=("Consolas", 18, "bold"))
        self.timer.pack(side="right", padx=12)
        self.conn = tk.Label(top, text="● offline", fg="#ffb3b3", bg=PURPLE, font=("Segoe UI", 10))
        self.conn.pack(side="right", padx=12)

        # ---- login screen ----
        self.login_frame = tk.Frame(root, bg="white")
        self.login_frame.pack(expand=True)
        tk.Label(self.login_frame, text="Exam login", fg=PURPLE, bg="white",
                 font=("Georgia", 20, "bold")).grid(row=0, column=0, columnspan=2, pady=(0, 16))
        self.entries = {}
        for row, (label, value) in enumerate([("Server", host), ("Port", str(port)),
                                              ("Student ID", student), ("Password", "")], start=1):
            tk.Label(self.login_frame, text=label, bg="white").grid(row=row, column=0, sticky="e", padx=6, pady=4)
            entry = ttk.Entry(self.login_frame, width=28, show="*" if label == "Password" else "")
            entry.insert(0, value)
            entry.grid(row=row, column=1, pady=4)
            self.entries[label] = entry
        tk.Label(self.login_frame, text="(empty password = simulated default, e.g. S0001 -> pw0001)",
                 fg="gray", bg="white").grid(row=5, column=0, columnspan=2)
        self.login_btn = ttk.Button(self.login_frame, text="Log in", style="Purple.TButton", command=self.login)
        self.login_btn.grid(row=6, column=0, columnspan=2, pady=12)

        # ---- exam screen (built now, shown after login) ----
        self.exam_frame = tk.Frame(root, bg="white")
        left = tk.Frame(self.exam_frame, bg="white")
        left.pack(side="left", fill="y", padx=(10, 4), pady=10)
        tk.Label(left, text="Questions", fg=PURPLE, bg="white", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        self.saved_label = tk.Label(left, text="Saved 0/0", fg="gray", bg="white", font=("Segoe UI", 9))
        self.saved_label.pack(anchor="w", pady=(0, 4))
        self.qlist = tk.Listbox(left, width=24, height=22, activestyle="none", selectbackground=PURPLE)
        self.qlist.pack(fill="y", expand=True)
        self.qlist.bind("<<ListboxSelect>>", lambda e: self.show_question())

        right = tk.Frame(self.exam_frame, bg="white")
        right.pack(side="left", fill="both", expand=True, padx=(4, 10), pady=10)
        self.qtext = tk.Label(right, text="", bg="white", wraplength=600, justify="left", font=("Segoe UI", 12))
        self.qtext.pack(anchor="w", pady=(0, 8))
        self.choice = tk.StringVar()
        self.mcq = tk.Frame(right, bg="white")
        for option in "ABCD":
            tk.Radiobutton(self.mcq, text=option, value=option, variable=self.choice, bg="white",
                           font=("Segoe UI", 11)).pack(side="left", padx=8)
        self.answer = tk.Text(right, height=6, wrap="word", font=("Segoe UI", 11))
        buttons = tk.Frame(right, bg="white")
        buttons.pack(side="bottom", fill="x", pady=(8, 0))
        self.save_btn = ttk.Button(buttons, text="Save answer", style="Purple.TButton", command=self.save)
        self.save_btn.pack(side="left")
        ttk.Button(buttons, text="Simulate Wi-Fi drop", command=self.drop).pack(side="left", padx=8)
        self.submit_btn = ttk.Button(buttons, text="Submit exam", command=self.submit)
        self.submit_btn.pack(side="right")
        self.log = tk.Text(right, height=9, state="disabled", bg="#f7f3fc", font=("Consolas", 9))
        self.log.pack(side="bottom", fill="x", pady=(8, 0))
        self.answer_area = right

        self.tick()

    # ------------------------------------------------------------------ helpers
    def write_log(self, text):
        """Add one line to the event log at the bottom of the exam screen."""
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S ") + text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_online(self, online, text=None):
        self.conn.configure(text=text or ("● connected" if online else "● offline"),
                            fg="#b9f6ca" if online else "#ffb3b3")

    def sync_timer(self):
        """The SERVER clock decides: restart our countdown from the server's remaining_ms."""
        if self.client and self.client.remaining_ms is not None:
            self.deadline = time.monotonic() + self.client.remaining_ms / 1000

    def tick(self):
        """Update the countdown every 0.5 s (between server replies we count down locally)."""
        if self.deadline is not None:
            left = max(0, int(self.deadline - time.monotonic()))
            self.timer.configure(text=f"{left // 60:02d}:{left % 60:02d}")
        self.root.after(500, self.tick)

    def report_error(self, error, action):
        if isinstance(error, ExamError):
            self.write_log(f"{action} refused: {error.code}")
            messagebox.showwarning("Exam", f"{action} refused by the server:\n{error}")
        else:
            self.set_online(False)
            self.write_log(f"{action} failed: {error}")
            messagebox.showerror("Exam", f"{action} failed (is the server running?)\n{error}")

    # ------------------------------------------------------------------ login + paper
    def login(self):
        host = self.entries["Server"].get().strip()
        port = int(self.entries["Port"].get())
        student = self.entries["Student ID"].get().strip()
        password = self.entries["Password"].get() or default_password(student)
        self.client = ExamClient(host, port, student, password)
        self.login_btn.configure(state="disabled", text="Connecting...")

        def call():
            login = self.client.login()
            paper = self.client.get_paper()
            return login, paper

        def done(result, error):
            self.login_btn.configure(state="normal", text="Log in")
            if error:
                self.report_error(error, "Login")
                return
            login, paper = result
            self.questions = paper["paper"]["questions"]
            self.login_frame.pack_forget()
            self.exam_frame.pack(fill="both", expand=True)
            self.who.configure(text=f"{student}  ·  {paper.get('title', 'Exam')}")
            self.set_online(True)
            self.sync_timer()
            self.refresh_list()
            self.qlist.selection_set(0)
            self.show_question()
            self.write_log(f"LOGIN_OK token={login['token'][:8]}...  server already holds: {login.get('saved') or 'nothing'}")
            if login.get("submitted"):
                self.write_log("this student has already submitted")
            self.root.after(HEARTBEAT_EVERY_MS, self.heartbeat)

        self.worker.run(call, done)

    def refresh_list(self):
        """Show a tick next to every question the server has ACKed (or said it holds after RESUME)."""
        keep = self.qlist.curselection()
        self.qlist.delete(0, "end")
        held = dict(self.client.server_saved)
        held.update({q: seq for q, (seq, _) in self.client.acked.items()})
        saved_count = 0
        for q in self.questions:
            if q["id"] in held:
                saved_count += 1
                mark = f"  ✓ seq {held[q['id']]}"
            else:
                mark = ""
            self.qlist.insert("end", f"{q['id']} ({q['marks']} marks){mark}")
        self.saved_label.configure(text=f"Saved {saved_count}/{len(self.questions)}")
        if keep:
            self.qlist.selection_set(keep[0])

    def show_question(self):
        sel = self.qlist.curselection()
        if not sel:
            return
        q = self.questions[sel[0]]
        self.current = q
        self.qtext.configure(text=q["text"])
        saved = self.client.acked.get(q["id"], (None, ""))[1]
        self.mcq.pack_forget()
        self.answer.pack_forget()
        if q["kind"] == "mcq":
            self.choice.set(saved or "")
            self.mcq.pack(anchor="w")
        else:
            self.answer.delete("1.0", "end")
            self.answer.insert("1.0", saved or "")
            self.answer.pack(fill="x")

    # ------------------------------------------------------------------ exam actions
    def save(self):
        q = self.current
        text = self.choice.get() if q["kind"] == "mcq" else self.answer.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo("Exam", "Write or choose an answer first.")
            return
        before = dict(self.client.stats)
        self.save_btn.configure(state="disabled", text="Saving...")

        def done(reply, error):
            self.save_btn.configure(state="normal", text="Save answer")
            if error:
                self.report_error(error, "Save")
                return
            self.after_reply(before)
            dup = "  (duplicate: already stored)" if reply.get("duplicate") else ""
            self.write_log(f"ACK {q['id']} seq={reply['ack_seq']}  -> stored on the server's disk{dup}")
            self.refresh_list()

        self.worker.run(lambda: self.client.save(q["id"], text), done)

    def submit(self):
        if not messagebox.askyesno("Submit", "Submit the exam? Answers cannot be changed afterwards."):
            return
        before = dict(self.client.stats)

        def done(reply, error):
            if error:
                self.report_error(error, "Submit")
                return
            self.after_reply(before)
            dup = " (duplicate: already submitted)" if reply.get("duplicate") else ""
            self.write_log(f"SUBMIT_ACK{dup}")
            self.save_btn.configure(state="disabled")
            self.submit_btn.configure(state="disabled")
            messagebox.showinfo("Exam", "Your exam has been submitted.")

        self.worker.run(self.client.submit, done)

    def drop(self):
        """Cut the TCP connection on purpose; the next request reconnects and RESUMEs automatically."""
        self.worker.run(self.client.drop_connection, lambda r, e: None)
        self.set_online(False, "● dropped (will reconnect)")
        self.write_log("connection dropped on purpose: the next request will reconnect + RESUME")

    def heartbeat(self):
        """Every 20 s tell the server we are alive (and get the server's remaining time)."""
        if self.client is None or self.client.submitted:
            return
        before = dict(self.client.stats)

        def done(reply, error):
            if error:
                self.set_online(False)
            else:
                self.after_reply(before)
            self.root.after(HEARTBEAT_EVERY_MS, self.heartbeat)

        self.worker.run(self.client.heartbeat, done)

    def after_reply(self, before):
        """After any successful call: update the timer, and log a reconnect/RESUME if one happened."""
        self.set_online(True)
        self.sync_timer()
        stats = self.client.stats
        if stats["reconnects"] > before["reconnects"]:
            self.write_log(f"reconnected + RESUME: server holds {self.client.server_saved}")
        if stats["retries"] > before["retries"]:
            self.write_log(f"request was retried {stats['retries'] - before['retries']}x with the SAME seq")


def sharp_on_windows():
    """On Windows with display scaling (125 %, 150 %), ask for sharp text instead of a blurry stretched window."""
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass                                   # not Windows, or an old Windows version


def main():
    sharp_on_windows()
    parser = argparse.ArgumentParser(description="Online exam GUI client (tkinter)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--student", default="S0001")
    args = parser.parse_args()
    root = tk.Tk()
    ExamWindow(root, args.host, args.port, args.student)
    root.mainloop()


if __name__ == "__main__":
    main()
