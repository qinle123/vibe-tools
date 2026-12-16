import os
import pty
import sys
import tty
import unittest
from unittest.mock import patch

from fanqie_reader.ui.terminal import KEY_DOWN, KEY_ESC, KEY_UP, TerminalApp


class TestTerminal(unittest.TestCase):
    def _read_keys(self, data, count, text_input=False):
        master, slave = pty.openpty()
        try:
            tty.setcbreak(slave)
            with os.fdopen(slave, "r", encoding="utf-8") as stdin:
                os.write(master, data)
                with patch.object(sys, "stdin", stdin):
                    term = TerminalApp()
                    return [term.read_key(0.5, text_input=text_input) for _ in range(count)]
        finally:
            os.close(master)

    def test_real_pty_arrow_is_not_misread_as_escape(self):
        self.assertEqual(self._read_keys(b"\x1b[B", 1), [KEY_DOWN])

    def test_application_cursor_sequence_and_escape_after_text(self):
        self.assertEqual(
            self._read_keys("剑来\x1bOA\x1b".encode(), 3, text_input=True),
            ["剑来", KEY_UP, KEY_ESC],
        )

    def test_navigation_mode_preserves_repeated_vim_keys(self):
        self.assertEqual(self._read_keys(b"jkl", 3), ["j", "k", "l"])

    def test_navigation_mode_ignores_bracketed_paste_events(self):
        self.assertEqual(
            self._read_keys(b"\x1b[200~qcra\nhello\x1b[201~j", 1, text_input=False),
            ["j"],
        )

    def test_oversized_bracketed_paste_drains_until_end_marker(self):
        import threading

        master, slave = pty.openpty()
        try:
            tty.setcbreak(slave)
            payload = b"\x1b[200~" + (b"q" * 70000) + b"\x1b[201~j"

            def _writer():
                for i in range(0, len(payload), 1024):
                    os.write(master, payload[i:i + 1024])

            writer_t = threading.Thread(target=_writer, daemon=True)
            writer_t.start()
            with os.fdopen(slave, "r", encoding="utf-8") as stdin:
                with patch.object(sys, "stdin", stdin):
                    term = TerminalApp()
                    key = term.read_key(2.0, text_input=False)
            writer_t.join(timeout=2.0)
            self.assertEqual(key, "j")
        finally:
            os.close(master)

    def test_text_input_mode_accepts_sanitized_bracketed_paste(self):
        self.assertEqual(
            self._read_keys("\x1b[200~剑来\r\n\x1b[201~".encode("utf-8"), 1, text_input=True),
            ["剑来"],
        )

    def test_enter_and_restore_raw_mode_toggle_bracketed_paste(self):
        import io
        master, slave = pty.openpty()
        try:
            with os.fdopen(slave, "r", encoding="utf-8") as stdin:
                stdout = io.StringIO()
                with patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", stdout), patch("signal.signal"):
                    term = TerminalApp()
                    term.enter_raw_mode()
                    term.restore_mode()
                output = stdout.getvalue()
                self.assertIn("\033[?2004h", output)
                self.assertIn("\033[?2004l", output)
        finally:
            os.close(master)

    def test_sigwinch_wakes_read_key_immediately(self):
        import signal
        import threading
        import time

        master, slave = pty.openpty()
        try:
            tty.setcbreak(slave)
            with os.fdopen(slave, "r", encoding="utf-8") as stdin:
                with patch.object(sys, "stdin", stdin):
                    term = TerminalApp()
                    threading.Timer(0.05, lambda: term._on_sigwinch(signal.SIGWINCH, None)).start()
                    start = time.monotonic()
                    res = term.read_key(5.0)
                    elapsed = time.monotonic() - start
                    self.assertIsNone(res)
                    self.assertEqual(term.winch_epoch, 1)
                    self.assertLess(elapsed, 0.5)
        finally:
            os.close(master)


if __name__ == "__main__":
    unittest.main()
