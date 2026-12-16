"""Windows PowerShell's serialized error stream, decoded on any platform."""

import unittest

from wippen.safety.powershell_output import plain_text

# Recorded from Windows PowerShell 5.1 on a hosted Windows runner for `Get-Item -LiteralPath 'missing-wippen-fixture'`.
RECORDED = (
    b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
    b"<S S=\"Error\">Get-Item : Cannot find path 'missing-wippen-fixture' because it does not exist._x000D__x000A_</S>"
    b'<S S="Error">At line:3 char:1_x000D__x000A_</S>'
    b"<S S=\"Error\">+ Get-Item -LiteralPath 'missing-wippen-fixture'_x000D__x000A_</S></Objs>"
)


class PowerShellOutputTests(unittest.TestCase):
    def test_error_records_become_the_text_powershell_would_print(self):
        self.assertEqual(plain_text(RECORDED), (
            b"Get-Item : Cannot find path 'missing-wippen-fixture' because it does not exist.\r\n"
            b"At line:3 char:1\r\n"
            b"+ Get-Item -LiteralPath 'missing-wippen-fixture'\r\n"
        ))

    def test_native_messages_around_serialized_records_are_kept_in_order(self):
        stream = (b"fatal: not a git repository\n#< CLIXML\r\n"
                  b'<Objs Version="1.1.0.1" xmlns="x"><S S="Error">failed_x000D__x000A_</S></Objs>tail\n')
        self.assertEqual(plain_text(stream), b"fatal: not a git repository\nfailed\r\ntail\n")

    def test_entities_and_escaped_characters_are_restored(self):
        stream = '#< CLIXML\r\n<Objs><S S="Warning">&lt;a&gt; &amp; _x005F_x 中文_x000A_</S></Objs>'.encode()
        self.assertEqual(plain_text(stream), "<a> & _x 中文\n".encode())

    def test_progress_objects_are_dropped(self):
        stream = (b'#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="x"><Obj S="progress" RefId="0">'
                  b'<MS><S N="Activity">Preparing modules for first use.</S></MS></Obj></Objs>')
        self.assertEqual(plain_text(stream), b"")

    def test_ordinary_error_text_is_unchanged(self):
        self.assertEqual(plain_text(b"plain message\r\n"), b"plain message\r\n")


if __name__ == "__main__":
    unittest.main()
