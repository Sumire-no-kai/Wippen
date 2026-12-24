"""Drive an installed CLI through a Windows console. Dependencies live in native CI only."""

from select import select
from time import monotonic

import pyte
from winpty import PtyProcess
from winpty.enums import Backend


class Console:
    def __init__(self, command, env, cwd, *, rows=24):
        self.screen = pyte.Screen(80, rows)
        self.stream = pyte.Stream(self.screen)
        self.process = PtyProcess.spawn(command, cwd=str(cwd), env=env, dimensions=(rows, 80),
                                        backend=Backend.ConPTY)

    def close(self):
        self.process.close(force=True)

    def send(self, keys):
        self.process.write(keys)

    def wait(self, *words, timeout=40):
        """Match the visible screen, including redraws. With no words, drain until exit."""
        end = monotonic() + timeout
        while True:
            screen = "\n".join(line.rstrip() for line in self.screen.display)
            if words and all(word in screen for word in words):
                return screen
            remaining = end - monotonic()
            if remaining <= 0:
                raise AssertionError(f"Timed out waiting for {words or 'exit'}:\n{screen}")
            # PtyProcess exposes the socket fed by its console reader. Keep
            # draining it even during shutdown, when ConPTY can still write.
            if select([self.process], [], [], min(remaining, 0.1))[0]:
                try:
                    self.stream.feed(self.process.read(4096))
                    continue
                except EOFError:
                    pass
            # PtyProcess.isalive marks the wrapper closed before close()
            # can release its sockets. Poll the underlying process instead.
            if not self.process.pty.isalive():
                if words or self.process.exitstatus != 0:
                    raise AssertionError(f"Exit {self.process.exitstatus} waiting for {words}:\n{screen}")
                return screen

    def quit(self):
        self.send("/exit\r")
        self.wait(timeout=15)
