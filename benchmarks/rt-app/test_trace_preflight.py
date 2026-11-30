"""Preflight never hides unrelated kernel messages or edits benchmark logs."""
import unittest

from trace_preflight import startup_messages


class PreflightTest(unittest.TestCase):
    def test_only_the_documented_first_use_notice_is_accepted(self):
        before = '[  1.000000] boot complete\n'
        notice = '[   87.886230] tracebox[1392]: memfd_create() called without MFD_EXEC or MFD_NOEXEC_SEAL set'
        self.assertEqual(startup_messages(before, before + notice + '\n'), [notice])
        self.assertEqual(startup_messages(before, before), [])

    def test_unrelated_warning_and_log_replacement_are_rejected(self):
        before = '[  1.000000] boot complete\n'
        with self.assertRaisesRegex(RuntimeError, 'Unexpected kernel message'):
            startup_messages(before, before + '[ 2.000000] warning: unexpected driver error\n')
        with self.assertRaisesRegex(RuntimeError, 'changed unexpectedly'):
            startup_messages(before, '')


if __name__ == '__main__':
    unittest.main()
