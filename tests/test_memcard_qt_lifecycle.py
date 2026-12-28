"""Verify real Qt dialogs still work after stub-based UI tests."""

import os
import subprocess
import sys
import tempfile
import unittest


class MemoryCardQtLifecycleTests(unittest.TestCase):
    def test_stub_fixtures_then_real_qt_dialog_in_one_process(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as work:
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen", TMPDIR=work)
            result = subprocess.run(
                [
                    sys.executable, "-B", "-m", "unittest", "-q",
                    "tests.test_core.TestManagedConflictReview.test_grouping_combines_files_and_addresses_without_mutating_inputs",
                    "tests.test_core.TestDownloadsPanelHistoryHandling.test_delete_history_failure_shows_error_dialog",
                    "tests.test_core.TestDownloadsPanelHistoryHandling.test_clear_history_failure_shows_error_dialog",
                    "tests.test_core.TestMemoryCardPanelStatePersistence",
                    "tests.test_memcard_copy_ui.SaveCopyUiTests.test_destination_change_after_preview_aborts",
                    "tests.test_memcard_psu_conversion_ui.PsuConversionUiTests.test_changed_psu_after_inspection_is_rejected",
                ],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=120,
            )
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
