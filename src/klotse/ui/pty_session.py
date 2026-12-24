"""A program running in a pseudo-terminal, for the embedded terminal. Windows uses pywinpty (ConPTY, MIT); macOS and Linux use the
standard `pty` module. No Qt here: output and the end of the program come back through two callbacks, called from the reader
thread. `argv` is always a list (never a shell string), so nothing is re-parsed on the way."""
import os
import queue
import select
import signal
import sys
import threading
import time

READ_SIZE = 65536
KILL_AFTER_S = 3.0  # POSIX: SIGTERM first, SIGKILL if the program is still there after this long


class PtySession:
    def __init__(self, argv, cols=100, rows=28, env=None):
        self.argv = list(argv)
        self.cols, self.rows = int(cols), int(rows)
        self.env = dict(env if env is not None else os.environ)
        self.on_output = lambda data: None  # bytes, from the reader thread
        self.on_exit = lambda: None  # once, from the reader thread
        self.running = False
        self._exit_called = False
        self._lock = threading.Lock()
        self._input = queue.SimpleQueue()  # bytes for the program; None ends the writer thread
        self._process = None  # winpty.PtyProcess
        self._pid = -1
        self._fd = -1
        self._wake = -1  # POSIX: closing this end of a pipe releases a writer that waits for room in the pty

    # ---- start ------------------------------------------------------------------------------------------------
    def start(self):
        """Start the program. Raises OSError (or whatever the platform layer raises) when it cannot."""
        if not self.argv:
            raise OSError("no command to run")
        if sys.platform == "win32":
            self._start_windows()
        else:
            self._start_posix()
        self.running = True
        fd = wake = -1
        if sys.platform != "win32":
            # The writer's own descriptor: `_finish` closes `_fd`, whose number may then be reused while a write is still pending
            fd = os.dup(self._fd)
            wake, self._wake = os.pipe()
        threading.Thread(name="Klotse terminal writer", target=self._write_loop, args=(fd, wake), daemon=True).start()
        threading.Thread(name="Klotse terminal reader", target=self._read_loop, daemon=True).start()

    def _start_windows(self):
        import winpty
        env = {k: str(v) for k, v in self.env.items()}
        try:
            self._process = winpty.PtyProcess.spawn(self.argv, dimensions=(self.rows, self.cols), env=env)
        except Exception:  # noqa: BLE001 - ConPTY not available (very old Windows): the older winpty agent
            self._process = winpty.PtyProcess.spawn(self.argv, dimensions=(self.rows, self.cols), env=env, backend=1)

    def _start_posix(self):
        import fcntl
        import pty
        import struct
        import termios
        env = dict(self.env)
        env.setdefault("TERM", "xterm-256color")
        env["COLUMNS"], env["LINES"] = str(self.cols), str(self.rows)
        pid, fd = pty.fork()
        if pid == 0:  # the child: become the program; never return into the GUI process
            try:
                os.execvpe(self.argv[0], self.argv, env)
            except OSError as e:
                os.write(2, f"Cannot run {self.argv[0]}: {e}\r\n".encode("utf-8", "replace"))
            os._exit(127)
        self._pid, self._fd = pid, fd
        # Linux does not wake a blocking write when the program dies, so the writer must never block inside one
        os.set_blocking(fd, False)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))

    # ---- reading ----------------------------------------------------------------------------------------------
    def _read_loop(self):
        try:
            while self.running:
                if sys.platform == "win32":
                    text = self._process.read(READ_SIZE)
                    data = text.encode("utf-8", "replace") if isinstance(text, str) else text
                else:
                    # shortcut: select takes no descriptor of 1024 or higher (ValueError), use selectors if the open-file limit is raised
                    select.select([self._fd], [], [])
                    try:
                        data = os.read(self._fd, READ_SIZE)
                    except BlockingIOError:
                        continue
                if not data:
                    if sys.platform == "win32":
                        continue
                    break
                self.on_output(data)
        except (EOFError, OSError):
            pass  # the program ended
        finally:
            self._finish()

    # ---- writing ----------------------------------------------------------------------------------------------
    def _write_loop(self, fd, wake):
        """Write queued input in order. A program that does not read blocks this thread, never the caller of `write`."""
        while (data := self._input.get()) is not None and self.running:
            try:
                if fd < 0:
                    self._process.write(data.decode("utf-8", "replace"))
                else:
                    left = memoryview(data)
                    while left:
                        if select.select([wake], [fd], [])[0]:
                            break  # the session ended
                        try:
                            left = left[os.write(fd, left):]
                        except BlockingIOError:  # no room after all: keep the rest, and do not spin if this repeats
                            if select.select([wake], [], [], 0.01)[0]:
                                break
            except Exception:  # noqa: BLE001 - the program ended; the reader reports that
                pass
        if fd >= 0:
            os.close(fd)
            os.close(wake)

    def _finish(self):
        with self._lock:
            self.running = False
            if self._exit_called:
                return
            self._exit_called = True
        self._input.put(None)
        if sys.platform != "win32":
            for fd in (self._wake, self._fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.waitpid(self._pid, 0)  # reap it, so no zombie is left
            except (ChildProcessError, OSError):
                pass
        self.on_exit()

    # ---- input, size, stop ------------------------------------------------------------------------------------
    def write(self, data):
        """Send keys to the program (bytes or str). Returns at once: the writer thread does the writing."""
        if self.running:
            self._input.put(data.encode("utf-8", "replace") if isinstance(data, str) else bytes(data))

    def resize(self, cols, rows):
        self.cols, self.rows = max(2, int(cols)), max(2, int(rows))
        if not self.running:
            return
        try:
            if sys.platform == "win32":
                self._process.setwinsize(self.rows, self.cols)
            else:
                import fcntl
                import struct
                import termios
                fcntl.ioctl(self._fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))
        except (OSError, EOFError, ValueError):
            pass

    def stop(self):
        """End the program: the process itself is stopped, so no kubectl outlives its tab."""
        if not self.running:
            return
        if sys.platform == "win32":
            try:
                self._process.terminate(force=True)
            except Exception:  # noqa: BLE001 - already gone is fine
                pass
            return
        try:
            os.kill(self._pid, signal.SIGTERM)
        except OSError:
            return

        def kill_later(pid=self._pid):
            time.sleep(KILL_AFTER_S)
            if not self.running:  # it ended and was reaped: the pid may belong to someone else by now
                return
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        threading.Thread(target=kill_later, daemon=True).start()
