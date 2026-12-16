import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from resume_automation.studio import worker
from resume_automation.studio.config import MIB, Settings
from resume_automation.studio.store import LEASE_SECONDS, Store
from resume_automation.studio.uploads import Upload


class RecoveryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(replace(Settings.load(), directory=self.root, timeout=1200))
        self.store.initialize()
        self.batch = self.store.submit("owner", "key", [Upload("resume.txt", ".txt", b"resume")] * 5)

    def test_reclaim_after_restart_preserves_completed_files_and_limits_retries(self):
        with patch("resume_automation.studio.store.time.time") as clock:
            clock.return_value = 100
            batch, lease = self.store.claim()
            for slot in range(1, 5):
                self.store.save(batch, lease, slot, "resume.docx", b"word", None, 0)
            for attempt in range(3):
                self.assertTrue(self.store.renew(batch, lease, 5))
                state = self.store.status(batch, "owner")
                self.assertEqual(state["completed"], 4)
                self.assertEqual(state["progress"][4]["retrying"], attempt > 0)
                clock.return_value += LEASE_SECONDS - 1
                self.assertIsNone(self.store.claim())
                clock.return_value += 2
                recovered = self.store.claim()
                if attempt < 2:
                    batch, lease = recovered
                else:
                    self.assertIsNone(recovered)
            self.assertEqual(self.store.status(batch, "owner")["state"], "partial")
            self.assertEqual(self.store.artifact(batch, "owner", 4, preview=False)[1], b"word")

    def test_healthy_worker_renews_without_extending_file_deadline(self):
        self.store.settings = replace(self.store.settings, timeout=50)
        child = Mock()
        now = 100

        def wait(timeout):
            nonlocal now
            now += timeout
            self.assertIsNone(self.store.claim())
            raise subprocess.TimeoutExpired("convert", timeout)

        child.wait.side_effect = wait
        with (
            patch("time.time", side_effect=lambda: now),
            patch("time.monotonic", side_effect=lambda: now),
            patch.object(worker, "memory_limit", return_value=None),
            patch.object(worker, "stop_child") as stop,
        ):
            batch, lease = self.store.claim()
            self.store.renew(batch, lease, 1)
            reason = worker.supervise(child, self.store, batch, lease, 1)
            self.assertIn("time limit", reason)
            self.assertEqual(now, 150)
            stop.assert_called_once_with(child)

    def test_container_memory_pressure_only_stops_current_file(self):
        (self.root / "memory.max").write_text(str(512 * MIB))
        (self.root / "memory.current").write_text(str(500 * MIB))
        stats = self.root / "memory.stat"
        stats.write_text(f"inactive_file {150 * MIB}\n")
        child = Mock()
        child.wait.side_effect = subprocess.TimeoutExpired("convert", 0.25)
        with (
            patch.object(worker, "CGROUP", self.root),
            patch.object(worker.subprocess, "Popen", return_value=child),
            patch.object(worker, "stop_child") as stop,
        ):
            self.assertFalse(worker.low_memory(worker.memory_limit()))
            stats.write_text("inactive_file 0\n")
            batch, lease = self.store.claim()
            self.store.renew(batch, lease, 1)
            worker.run_slot(self.store, batch, lease, 1, self.root)
            stop.assert_called_once_with(child)
            self.assertEqual(self.store.pending(batch), [2, 3, 4, 5])
            self.assertIn("memory", self.store.status(batch, "owner")["progress"][0]["error"])
