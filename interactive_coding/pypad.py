#!/usr/bin/env python3
"""PyPad: a blank white page that runs Python.

    python3 pypad.py            # scratch page, kept in ~/.pypad/main.py
    python3 pypad.py file.py    # edit and run a specific file

Ctrl+Enter or the ▶ button runs the code in a pop-out console window that
supports input().

Console:  Enter sends the typed line to the program, Ctrl+C interrupts
          (or copies a selection), Ctrl+D sends EOF, Ctrl+Enter re-runs.
          Closing the console stops the program.
Editor:   Tab / Shift+Tab indent, Ctrl+S save (it also autosaves),
          Ctrl+= / Ctrl+- zoom.
"""
from __future__ import annotations

import codecs
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont

IS_WIN = sys.platform == "win32"
SCRATCH = os.path.join(os.path.expanduser("~"), ".pypad", "main.py")
INDENT = "    "
MAX_CONSOLE_LINES = 10_000
READ_CHUNK = 4096
DRAIN_BUDGET = 64 * 1024  # bytes rendered per UI tick, so print-floods can't freeze the UI
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MONO_FONTS = ("Cascadia Mono", "Cascadia Code", "Consolas", "JetBrains Mono", "Fira Code",
              "DejaVu Sans Mono", "Ubuntu Mono", "Menlo", "Monaco", "Liberation Mono",
              "Courier New")
MODIFIER_KEYS = {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
                 "Meta_L", "Meta_R", "Super_L", "Super_R", "Caps_Lock", "Num_Lock",
                 "ISO_Level3_Shift", "Win_L", "Win_R", "App"}
CONTROL_MASK = 0x4


def python_executable() -> str:
    exe = sys.executable
    if IS_WIN and os.path.basename(exe).lower() == "pythonw.exe":
        console_exe = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(console_exe):
            return console_exe
    return exe


def mono_family() -> str:
    available = set(tkfont.families())
    for family in MONO_FONTS:
        if family in available:
            return family
    return tkfont.nametofont("TkFixedFont").actual("family")


def zoom(font: tkfont.Font, delta: int) -> str:
    font.configure(size=max(6, min(48, font.cget("size") + delta)))
    return "break"


def select_all(event) -> str:
    event.widget.tag_add("sel", "1.0", "end-1c")
    event.widget.mark_set("insert", "end-1c")
    return "break"


# ---------------------------------------------------------------- process ---

class Runner:
    """Runs one Python file in a child process.

    Output arrives on ``self.output`` as ("out", bytes) items followed by a
    single ("exit", returncode). Plain pipes (not a pty) so it behaves the
    same on Linux and Windows; -u keeps the child's stdout unbuffered so
    input() prompts show up immediately.
    """

    def __init__(self, path: str, cwd: str):
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        if IS_WIN:
            extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                     | subprocess.CREATE_NO_WINDOW}
        else:
            extra = {"start_new_session": True}  # own process group: kill() gets grandchildren too
        self.proc = subprocess.Popen(
            [python_executable(), "-u", path], cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=0, **extra)
        self.started = time.monotonic()
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.output: queue.Queue = queue.Queue(maxsize=256)  # bounded => back-pressure on floods
        self._cancelled = threading.Event()
        threading.Thread(target=self._pump, daemon=True).start()

    def _put(self, item) -> None:
        while not self._cancelled.is_set():
            try:
                self.output.put(item, timeout=0.2)
                return
            except queue.Full:
                pass

    def _pump(self) -> None:
        # A raw read() returns as soon as *any* bytes arrive, so a prompt with
        # no trailing newline (input("Name: ")) is shown right away.
        while True:
            try:
                data = self.proc.stdout.read(READ_CHUNK)
            except (OSError, ValueError):
                data = b""
            if not data:
                break
            self._put(("out", data))
        self._put(("exit", self.proc.wait()))

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def send(self, text: str) -> None:
        try:
            self.proc.stdin.write(text.encode("utf-8"))
        except (OSError, ValueError):
            pass  # program already exited or closed its stdin

    def send_eof(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def interrupt(self) -> None:
        if IS_WIN:  # no console to deliver Ctrl+C to, so terminate instead
            self._terminate()
        else:
            self._signal_group(signal.SIGINT)

    def kill(self) -> None:
        """Stop the program for good; its remaining output is discarded."""
        self._cancelled.set()
        self._terminate()

    def _terminate(self) -> None:
        if not IS_WIN:
            self._signal_group(signal.SIGKILL)
        elif self.running:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            if self.running:
                self.proc.kill()

    def _signal_group(self, sig) -> None:
        try:
            os.killpg(self.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


# ---------------------------------------------------------------- console ---

class GuardedText(tk.Text):
    """Text widget where the user may only edit after the 'input_start' mark,
    i.e. the line currently being typed; everything before it is output.

    Same trick IDLE's shell uses: the widget's Tcl command is renamed and
    replaced by a Python proxy that vets every insert/delete, so no binding
    (paste, Ctrl+K, middle-click, ...) can modify the program's output.
    """

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        self.locked = False  # True once the program has exited: no edits at all
        self._raw_cmd = self._w + "_raw"
        self.tk.call("rename", self._w, self._raw_cmd)
        self.tk.createcommand(self._w, self._dispatch)
        self.mark_set("input_start", "1.0")
        self.mark_gravity("input_start", "left")  # text typed at the mark stays after it

    def raw(self, *args):
        """Run a widget command without the guard (used for program output)."""
        return self.tk.call((self._raw_cmd,) + args)

    def _dispatch(self, cmd, *args):
        try:
            if cmd in ("insert", "delete", "replace") and args:
                args = self._guard(cmd, args)
                if args is None:
                    return ""
            return self.raw(cmd, *args)
        except tk.TclError:
            # An exception can't travel back through Tcl from here without
            # aborting mainloop, so (like IDLE) a failed command yields "".
            return ""

    def _before_input(self, index) -> bool:
        return self.tk.getboolean(self.raw("compare", index, "<", "input_start"))

    def _guard(self, cmd, args):
        if self.locked:
            return None
        if cmd == "insert":
            if self._before_input(args[0]):  # typing inside the output: go to the input line
                self.raw("mark", "set", "insert", "end-1c")
                return ("end-1c",) + args[1:]
            return args
        if cmd == "delete" and len(args) > 2:
            return None  # multi-range deletes: no standard binding uses them
        first = args[0]
        if not self._before_input(first):
            return args
        last = args[1] if len(args) > 1 else f"{first}+1c"
        if self.tk.getboolean(self.raw("compare", last, "<=", "input_start")):
            return None
        return ("input_start",) + args[1:]  # trim the part that touches output

    def destroy(self):
        try:
            self.tk.deletecommand(self._w)
            self.tk.call("rename", self._raw_cmd, self._w)
        except tk.TclError:
            pass
        super().destroy()


class Console(tk.Toplevel):
    BG = "#0c0c0c"
    FG = "#cccccc"
    STDIN = "#7ee2a8"
    NOTE = "#8b949e"

    def __init__(self, app: "App"):
        super().__init__(app.root, bg=self.BG)
        self.app = app
        self.finished = False
        self._pending_cr = False
        x, y = app.root.winfo_rootx() + 70, app.root.winfo_rooty() + 70
        self.geometry(f"820x460+{x}+{y}")
        self.protocol("WM_DELETE_WINDOW", app.close_console)

        self.font = tkfont.Font(family=app.font.cget("family"), size=11)
        bar = tk.Scrollbar(self, bg="#2b2b2b", troughcolor=self.BG, activebackground="#3c3c3c",
                           bd=0, highlightthickness=0, relief="flat", width=12)
        self.text = GuardedText(
            self, bg=self.BG, fg=self.FG, insertbackground=self.FG, selectbackground="#264f78",
            selectforeground="#ffffff", inactiveselectbackground="#264f78", font=self.font,
            wrap="char", bd=0, highlightthickness=0, padx=12, pady=10, undo=False,
            yscrollcommand=bar.set)
        bar.configure(command=self.text.yview)
        bar.pack(side="right", fill="y")
        self.text.pack(fill="both", expand=True)
        self.text.tag_configure("stdin", foreground=self.STDIN)
        self.text.tag_configure("note", foreground=self.NOTE)

        t = self.text
        for seq in ("<Return>", "<KP_Enter>"):
            t.bind(seq, self._on_return)
        for seq in ("<Control-Return>", "<Control-KP_Enter>"):
            t.bind(seq, app.run)
        for seq in ("<Control-c>", "<Control-C>"):
            t.bind(seq, self._on_ctrl_c)
        for seq in ("<Control-d>", "<Control-D>"):
            t.bind(seq, self._on_ctrl_d)
        t.bind("<Control-a>", select_all)
        t.bind("<Control-equal>", lambda e: zoom(self.font, +1))
        t.bind("<Control-plus>", lambda e: zoom(self.font, +1))
        t.bind("<Control-minus>", lambda e: zoom(self.font, -1))
        t.bind("<Key>", self._on_key)
        self.reset()

    # -- lifecycle --------------------------------------------------------
    def reset(self) -> None:
        self.finished = False
        self._pending_cr = False
        self.text.locked = False
        self.text.raw("delete", "1.0", "end")
        self.text.mark_set("input_start", "1.0")
        self.text.mark_set("insert", "1.0")
        self.title(f"{os.path.basename(self.app.path)} - Python "
                   f"{sys.version_info.major}.{sys.version_info.minor}")

    def show(self) -> None:
        self.deiconify()
        self.lift()
        self.text.focus_force()
        # A brand-new window can't take focus until it's mapped; ask again once it is.
        self.after(120, lambda: self.winfo_exists() and self.text.focus_force())

    def write(self, text: str) -> None:
        """Append program output, keeping any half-typed input line after it."""
        text = ANSI_ESCAPE.sub("", text)
        if self._pending_cr:
            text, self._pending_cr = "\r" + text, False
        if text.endswith("\r"):  # might be the first half of \r\n
            text, self._pending_cr = text[:-1], True
        parts = text.replace("\r\n", "\n").split("\r")
        if not any(parts):
            return
        t = self.text
        at_bottom = t.yview()[1] >= 0.999
        t.mark_gravity("input_start", "right")  # so the mark moves past what we insert
        t.raw("insert", "input_start", parts[0])
        for part in parts[1:]:  # bare \r: overwrite the current line (progress bars)
            t.raw("delete", "input_start linestart", "input_start")
            t.raw("insert", "input_start", part)
        t.mark_gravity("input_start", "left")
        excess = int(t.index("end-1c").split(".")[0]) - MAX_CONSOLE_LINES
        if excess > 0:
            t.raw("delete", "1.0", f"{excess + 1}.0")
        if at_bottom:
            t.see("end")

    def finish(self, code: int | None, elapsed: float) -> None:
        self.finished = True
        self.text.locked = True
        if code is None:
            status = "The program could not be started."
        elif code < 0:
            try:
                name = signal.Signals(-code).name
            except ValueError:
                name = f"signal {-code}"
            status = f"Process was killed by {name} after {elapsed:.2f}s."
        else:
            status = f"Process exited with code {code} after {elapsed:.2f}s."
        lead = "" if self.text.get("end-2c") == "\n" else "\n"
        self.text.raw("insert", "end-1c",
                      f"{lead}\n{status}\nPress any key to close this window . . .", "note")
        self.text.mark_set("insert", "end-1c")
        self.text.see("end")
        self.title(self.title() + " (finished)")

    # -- keys -------------------------------------------------------------
    def _on_return(self, event):
        if self.finished:
            self.app.close_console()
            return "break"
        t = self.text
        line = t.get("input_start", "end-1c")
        t.raw("insert", "end-1c", "\n")
        t.tag_add("stdin", "input_start", "end-1c")
        t.mark_set("input_start", "end-1c")
        t.mark_set("insert", "end-1c")
        t.see("end")
        if self.app.runner:
            self.app.runner.send(line + "\n")
        return "break"

    def _on_ctrl_c(self, event):
        if self.text.tag_ranges("sel"):
            self.text.event_generate("<<Copy>>")
        elif not self.finished and self.app.runner:
            self.app.runner.interrupt()  # -> KeyboardInterrupt in the program
        return "break"

    def _on_ctrl_d(self, event):
        if not self.finished and self.app.runner:
            self.app.runner.send_eof()
        return "break"

    def _on_key(self, event):
        if (self.finished and event.keysym not in MODIFIER_KEYS
                and not event.state & CONTROL_MASK):
            self.app.close_console()
            return "break"
        return None


# ----------------------------------------------------------------- editor ---

class App:
    def __init__(self, root: tk.Tk, path: str | None = None):
        self.root = root
        self.path = os.path.abspath(path) if path else SCRATCH
        self.cwd = os.path.dirname(self.path) if path else os.getcwd()
        self.runner: Runner | None = None
        self.console: Console | None = None
        self._poll_job = None

        root.title(f"PyPad - {os.path.basename(self.path)}")
        root.geometry("900x640")
        root.configure(bg="white")
        root.protocol("WM_DELETE_WINDOW", self.quit)

        self.font = tkfont.Font(family=mono_family(), size=12)
        self.editor = tk.Text(
            root, bg="white", fg="#1f2328", insertbackground="#1f2328", insertwidth=2,
            selectbackground="#cfe3ff", selectforeground="#1f2328",
            inactiveselectbackground="#e4ecf7", font=self.font, wrap="none", undo=True,
            autoseparators=True, maxundo=-1, bd=0, highlightthickness=0, padx=28, pady=24,
            tabs=(self.font.measure(INDENT),))
        self.editor.pack(fill="both", expand=True)

        # Drawn, not a ▶ glyph: some Tk builds (e.g. conda's non-Xft one) can't render it.
        play = tk.Canvas(root, width=36, height=36, bg="white", bd=0, highlightthickness=0,
                         cursor="hand2")
        halo = play.create_oval(1, 1, 35, 35, fill="white", outline="")
        play.create_polygon(13, 9, 13, 27, 28, 18, fill="#16a34a", outline="#16a34a")
        play.place(relx=1.0, x=-14, y=12, anchor="ne")
        play.bind("<Button-1>", self.run)
        play.bind("<Enter>", lambda e: play.itemconfigure(halo, fill="#e8f5ec"))
        play.bind("<Leave>", lambda e: play.itemconfigure(halo, fill="white"))

        e = self.editor
        for seq in ("<Control-Return>", "<Control-KP_Enter>"):
            e.bind(seq, self.run)
        e.bind("<Return>", self._on_return)
        e.bind("<Tab>", self._on_tab)
        e.bind("<Shift-Tab>", self._on_shift_tab)
        try:
            e.bind("<ISO_Left_Tab>", self._on_shift_tab)  # what X11 sends for Shift+Tab
        except tk.TclError:
            pass
        e.bind("<BackSpace>", self._on_backspace)
        e.bind("<<Paste>>", self._on_paste)
        e.bind("<Control-a>", select_all)
        e.bind("<Control-s>", lambda ev: (self.save(), "break")[1])
        e.bind("<Control-y>", self._redo)
        e.bind("<Control-Z>", self._redo)  # Ctrl+Shift+Z
        e.bind("<Control-equal>", lambda ev: self._zoom(+1))
        e.bind("<Control-plus>", lambda ev: self._zoom(+1))
        e.bind("<Control-minus>", lambda ev: self._zoom(-1))

        self._saved = ""
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8", errors="replace") as f:
                self._saved = f.read()
            e.insert("1.0", self._saved)
            e.edit_reset()
            e.mark_set("insert", "1.0")
        e.focus_set()
        self.root.after(3000, self._autosave)

    # -- running ----------------------------------------------------------
    def run(self, event=None):
        error = self.save()
        self._stop()
        if self.console is None:
            self.console = Console(self)
        else:
            self.console.reset()
        self.console.show()
        try:
            if error:
                raise OSError(f"could not save {self.path}: {error}")
            self.runner = Runner(self.path, self.cwd)
        except OSError as exc:
            self.console.write(f"PyPad: {exc}\n")
            self.console.finish(None, 0.0)
            return "break"
        self._poll_job = self.root.after(10, self._poll)
        return "break"

    def _poll(self) -> None:
        self._poll_job = None
        runner = self.runner
        if runner is None or self.console is None:
            return
        chunks, size, exit_code, exited = [], 0, None, False
        while size < DRAIN_BUDGET:
            try:
                kind, payload = runner.output.get_nowait()
            except queue.Empty:
                break
            if kind == "exit":
                exit_code, exited = payload, True
                break
            chunks.append(payload)
            size += len(payload)
        text = runner.decoder.decode(b"".join(chunks), final=exited) if (chunks or exited) else ""
        if text:
            self.console.write(text)
        if exited:
            self.console.finish(exit_code, time.monotonic() - runner.started)
            self.runner = None
            return
        self._poll_job = self.root.after(15, self._poll)

    def _stop(self) -> None:
        if self._poll_job is not None:
            self.root.after_cancel(self._poll_job)
            self._poll_job = None
        if self.runner is not None:
            self.runner.kill()
            self.runner = None

    def close_console(self) -> None:
        self._stop()
        if self.console is not None:
            self.console.destroy()
            self.console = None
        self.root.focus_force()
        self.editor.focus_set()

    # -- files ------------------------------------------------------------
    def save(self) -> str | None:
        """Write the page to disk; returns an error message on failure."""
        text = self.editor.get("1.0", "end-1c")
        if text == self._saved and os.path.exists(self.path):
            return None
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        except OSError as exc:
            return str(exc)
        self._saved = text
        return None

    def _autosave(self) -> None:
        self.save()
        self.root.after(3000, self._autosave)

    def quit(self) -> None:
        self._stop()
        self.save()
        self.root.destroy()

    # -- editing ----------------------------------------------------------
    def _selected_lines(self) -> tuple[int, int]:
        e = self.editor
        if e.tag_ranges("sel"):
            first = int(e.index("sel.first").split(".")[0])
            last_line, last_col = map(int, e.index("sel.last").split("."))
            last = last_line - 1 if last_col == 0 and last_line > first else last_line
            return first, last
        line = int(e.index("insert").split(".")[0])
        return line, line

    def _shift_lines(self, indent: bool) -> None:
        e = self.editor
        first, last = self._selected_lines()
        had_selection = bool(e.tag_ranges("sel"))
        e.edit_separator()
        for n in range(first, last + 1):
            line = e.get(f"{n}.0", f"{n}.end")
            if indent:
                if line.strip():
                    e.insert(f"{n}.0", INDENT)
            elif line.startswith("\t"):
                e.delete(f"{n}.0", f"{n}.1")
            else:
                spaces = min(len(line) - len(line.lstrip(" ")), len(INDENT))
                if spaces:
                    e.delete(f"{n}.0", f"{n}.{spaces}")
        e.edit_separator()
        if had_selection:
            e.tag_remove("sel", "1.0", "end")
            e.tag_add("sel", f"{first}.0", f"{last}.end")

    def _on_tab(self, event):
        e = self.editor
        first, last = self._selected_lines()
        if e.tag_ranges("sel") and first != last:
            self._shift_lines(indent=True)
        else:
            if e.tag_ranges("sel"):
                e.delete("sel.first", "sel.last")
            e.insert("insert", INDENT)
        return "break"

    def _on_shift_tab(self, event):
        self._shift_lines(indent=False)
        return "break"

    def _on_return(self, event):
        e = self.editor
        if e.tag_ranges("sel"):
            e.delete("sel.first", "sel.last")
        before = e.get("insert linestart", "insert")
        indent = before[:len(before) - len(before.lstrip(" \t"))]
        if before.rstrip().endswith(":"):
            indent += INDENT
        if before and not before.strip():  # leaving a whitespace-only line: clear it
            e.delete("insert linestart", "insert")
        e.insert("insert", "\n" + indent)
        e.see("insert")
        return "break"

    def _on_backspace(self, event):
        e = self.editor
        if e.tag_ranges("sel"):
            return None
        before = e.get("insert linestart", "insert")
        if before and not before.strip(" "):  # in leading spaces: delete back one indent level
            e.delete(f"insert-{(len(before) - 1) % len(INDENT) + 1}c", "insert")
            return "break"
        return None

    def _on_paste(self, event):
        e = self.editor
        try:
            clip = e.clipboard_get()
        except tk.TclError:
            return "break"
        e.edit_separator()
        if e.tag_ranges("sel"):  # replace the selection (Tk on X11 doesn't by default)
            e.mark_set("insert", "sel.first")
            e.delete("sel.first", "sel.last")
        e.insert("insert", clip)
        e.edit_separator()
        e.see("insert")
        return "break"

    def _redo(self, event):
        try:
            self.editor.edit_redo()
        except tk.TclError:
            pass
        return "break"

    def _zoom(self, delta: int) -> str:
        zoom(self.font, delta)
        self.editor.configure(tabs=(self.font.measure(INDENT),))
        return "break"


def main() -> None:
    if IS_WIN:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on HiDPI screens
        except Exception:
            pass
    root = tk.Tk(className="PyPad")
    App(root, sys.argv[1] if len(sys.argv) > 1 else None)
    root.mainloop()


if __name__ == "__main__":
    main()
