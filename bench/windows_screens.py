"""Exercise the installed Windows editor against the same local server as M4."""

import ctypes
import unittest

from m4_installed import InstalledCase, assignment, chat, records, report


class Screens(InstalledCase):
    def test_standard(self):
        self.check_screens(24)

    def test_short(self):
        self.check_screens(10)

    def check_screens(self, rows):
        name = "\u8bf4\u660e.txt"
        original = "first\r\nsecond\r\n".encode()
        path = self.work / name
        path.write_bytes(original)
        receipt = "\u672a\u786e\u8ba4"
        self.server.steps = [
            chat(tool="read_file", arguments={"path": name}),
            chat(tool="edit_file", arguments={"path": name, "old_text": "second", "new_text": "edited"}),
            chat("edit complete"),
            assignment(), lambda body: report(body, [receipt]), chat("ready"), chat("team complete"),
            "block", chat("still working"),
        ]
        terminal = self.console(self.command(teams=True), rows=rows)
        terminal.wait("Ask Wippen.")
        terminal.send("edit " + name + "\r")
        terminal.wait("allow once", "deny", name)
        self.assertEqual(path.read_bytes(), original)
        terminal.send("y")
        terminal.wait("edit complete", "Ask Wippen.")
        self.assertEqual(path.read_bytes(), b"first\r\nedited\r\n")

        # The interactive picker must actually show the selected wide label
        # and its exchange. The plain numbered fallback has no preview.
        label = "case \u7a97\u53e3"
        terminal.send("/rename " + label + "\r")
        terminal.wait("renamed", label, "Ask Wippen.")
        terminal.send("/new\r")
        terminal.wait("new session", "Ask Wippen.")
        terminal.send("/resume\r")
        screen = terminal.wait("Filter or number", label, "Ctrl+P")
        self.assertTrue(any("›" in line and label in line for line in screen.splitlines()), screen)
        terminal.send("\x10")
        terminal.wait("You: edit " + name, "Reply: edit complete")
        terminal.send("\x1b[B\r")
        terminal.wait("resumed session", "Ask Wippen.")

        terminal.send("/rewind\r")
        terminal.wait("Input number", "edit " + name)
        terminal.send("1\r")
        terminal.wait("Files and conversation")
        terminal.send("1\r")
        terminal.wait(name, "replace with the recorded copy", "Apply these changes?")
        self.assertEqual(path.read_bytes(), b"first\r\nedited\r\n")
        terminal.send("y\r")
        terminal.wait("Conversation restored", "edit " + name)
        self.assertEqual(path.read_bytes(), original)

        # Clear the restored draft, leave a real outstanding team effect,
        # then check that the user can still see it on the short screen.
        terminal.send("\x15delegate\r")
        terminal.wait("team complete", "Ask Wippen.")
        terminal.send("/tasks\r")
        terminal.wait("member rev", "waiting for a person", "Owner ", "Hold 1 / " + receipt)
        terminal.send("wait " + name + "\r")
        self.assertTrue(self.server.blocked.wait(20))
        terminal.send("\x03")
        screen = terminal.wait("with ctrl+c", "Ask Wippen.", timeout=12)
        # The timing prefix can put the right margin inside "stopped".
        self.assertIn("stopped with ctrl+c", screen.replace("\n", ""), screen)
        self.server.release.set()
        terminal.send("continue\r")
        terminal.wait("still working", "Ask Wippen.")
        terminal.quit()
        self.assertEqual(len(self.server.received), len(self.server.steps))
        events = [r["event"] for file in self.logs.glob("*.jsonl") for r in records(file)]
        self.assertIn("session.resumed", events)
        self.assertIn("conversation.rewound", events)


if __name__ == "__main__":
    # A CI launcher may pass down the flag that ignores console interrupts.
    if not ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False):
        raise ctypes.WinError()
    unittest.main()
