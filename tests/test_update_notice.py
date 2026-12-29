import io
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import enumerate as threads
from unittest.mock import Mock, patch
from urllib.error import URLError

from prompt_toolkit.output.plain_text import PlainTextOutput

from wippen import update_notice
from wippen.config import ConfigError, load_config
from wippen.repl.display import BannerInfo, TerminalDisplay


def wheel(version: str, **fields) -> dict:
    return {"filename": f"wippen-{version}-py3-none-any.whl", "requires-python": ">=3.13", "yanked": False, **fields}


def index(*files: dict) -> bytes:
    return json.dumps({"meta": {"api-version": "1.4"}, "name": "wippen", "files": list(files)}).encode()


class UpdateNoticeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name, "cache")
        self.cache = self.root / "versions.json"
        self.package = Mock(version="0.1.0b7")
        self.package.read_text.return_value = None
        # The check may only reach the network through `urlopen`.
        self.urlopen = Mock(side_effect=lambda *args, **kwargs: io.BytesIO(index(wheel("0.1.0b8"))))
        for patched in (patch.object(update_notice, "distribution", return_value=self.package),
                        patch.object(update_notice, "urlopen", self.urlopen),
                        patch.object(sys, "prefix", str(Path(directory.name, "environment")))):
            patched.start()
            self.addCleanup(patched.stop)

    def start(self) -> str | None:
        """One session start, with the background check finished before the next one."""
        suggested = update_notice.newer_version(root=self.root)
        for thread in threads():
            if thread.name == "update-check":
                thread.join(10)
        return suggested

    def test_a_check_is_shown_from_the_next_start_and_repeated_after_a_day(self):
        self.assertIsNone(self.start())
        self.assertEqual(self.start(), "0.1.0b8")
        self.assertEqual(self.urlopen.call_count, 1)
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://pypi.org/simple/wippen/")
        self.assertEqual(dict(request.header_items()),
                         {"Accept": "application/vnd.pypi.simple.v1+json", "User-agent": "wippen"})
        # A clock that was set back must not postpone the check either.
        for offset in (-update_notice.CHECK_SECONDS - 1, 3600):
            moment = self.cache.stat().st_mtime + offset
            os.utime(self.cache, (moment, moment))
            count = self.urlopen.call_count
            self.assertEqual(self.start(), "0.1.0b8")
            self.assertEqual(self.urlopen.call_count, count + 1)

    def test_the_notice_ends_once_the_version_is_installed(self):
        self.start()
        self.package.version = "0.1.0b8"
        self.assertIsNone(self.start())

    def test_a_failed_check_keeps_the_last_answer_and_is_tried_again(self):
        self.start()
        os.utime(self.cache, (0, 0))
        for failure in (URLError("offline"), TimeoutError("slow"), io.BytesIO(b"<html>"), io.BytesIO(b"[]"),
                        io.BytesIO(b" " * (update_notice.ANSWER_LIMIT + 1))):
            with self.subTest(failure=failure):
                self.urlopen.side_effect = [failure]
                count = self.urlopen.call_count
                self.assertEqual(self.start(), "0.1.0b8")
                self.assertEqual(self.urlopen.call_count, count + 1)

    def test_an_unreadable_cache_is_replaced(self):
        self.root.mkdir(parents=True)
        for content in (b'["0.1.0b', b'{"0.1.0b9": 1}', b"[9]", b"\xff"):
            with self.subTest(content=content):
                self.cache.write_bytes(content)
                self.assertIsNone(self.start())
                self.assertEqual(self.start(), "0.1.0b8")

    def test_only_versions_that_the_update_can_install_are_saved(self):
        listed = update_notice._installable(json.loads(index(
            wheel("0.1.0b7"), wheel("0.1.0b8", yanked="broken"), wheel("0.1.0b9", yanked=True),
            wheel("0.2.0", **{"requires-python": ">=3.99"}), wheel("0.3.0", **{"requires-python": None}),
            {"filename": "wippen-0.4.0.tar.gz", "requires-python": ">=3.13", "yanked": False}, {}, {"filename": 5},
        )))
        self.assertEqual(listed, ["0.1.0b7"])

    def test_the_suggestion_follows_the_installed_kind_of_release(self):
        for current, published, expected in (
            ("0.1.0b7", ["0.1.0b9", "0.1.0b10", "0.1.0b8"], "0.1.0b10"),
            ("0.1.0b7", ["0.1.0rc1", "0.1.0b8"], "0.1.0rc1"),
            ("0.1.0b7", ["0.1.0", "0.2.0b1"], "0.1.0"),
            ("0.2.0b1", ["0.1.0", "0.2.0b2"], "0.2.0b2"),
            ("0.1.0", ["0.2.0b1"], None),
            ("0.1.0", ["0.2.0b1", "0.1.1", "0.1.10"], "0.1.10"),
            ("0.1.0b7", ["0.1.0b7", "0.1.0b6"], None),
            ("0.1.0b7", ["0.2.0.dev1", "1", "9.9.9+local", "\x1b[31m9.9.9", ""], None),
            ("0.1.0b7.dev1", ["0.1.0b8"], None),
        ):
            with self.subTest(current=current, published=published):
                self.assertEqual(update_notice._suggestion(current, published), expected)

    def test_a_copy_that_the_update_does_not_follow_never_checks(self):
        with self.subTest("checkout or local file"):
            self.package.read_text.return_value = '{"url": "file:///wippen"}'
            self.assertIsNone(self.start())
        self.package.read_text.return_value = None
        with self.subTest("not installed"), patch.object(
                update_notice, "distribution", side_effect=update_notice.PackageNotFoundError):
            self.assertIsNone(self.start())
        tools = self.root.parent / "tools"
        tools.mkdir()
        with patch.object(sys, "prefix", str(tools / "wippen")):
            (tools / ".wippen-install").write_text("wippen-installer-v1\nwippen==0.1.0b7\n", encoding="ascii")
            with self.subTest("pinned by the installer"):
                self.assertIsNone(self.start())
            self.urlopen.assert_not_called()
            (tools / ".wippen-install").write_text("wippen-installer-v1\nwippen\n", encoding="ascii")
            self.start()
            self.assertEqual(self.start(), "0.1.0b8")

    def test_the_banner_names_the_version_and_the_command(self):
        for newer, expected in ((None, False), ("0.1.0b8", True)):
            shown = io.StringIO()
            TerminalDisplay(PlainTextOutput(shown)).banner(
                BannerInfo("0.1.0b7", "model", "anthropic", "~/work", "no AGENTS.md", "12345678", newer_version=newer), 80)
            lines = [line.strip() for line in shown.getvalue().splitlines()]
            self.assertEqual("wippen 0.1.0b8 is available · quit and run wippen update" in lines, expected)
            self.assertEqual("available" in shown.getvalue(), expected)

    def test_only_the_user_configuration_can_turn_the_check_off(self):
        project = self.root.parent / "project"
        (project / ".wippen").mkdir(parents=True)
        user = self.root.parent / "config"
        (user / "wippen").mkdir(parents=True)
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(user)}):
            self.assertTrue(load_config(project, {}).update_check)
            (user / "wippen" / "config.json").write_text('{"update_check": false}', encoding="utf-8")
            self.assertFalse(load_config(project, {}).update_check)
            (user / "wippen" / "config.json").write_text('{"update_check": "no"}', encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "update_check"):
                load_config(project, {})
            (user / "wippen" / "config.json").write_text("{}", encoding="utf-8")
            (project / ".wippen" / "config.json").write_text('{"update_check": true}', encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "user configuration"):
                load_config(project, {})


if __name__ == "__main__":
    unittest.main()
