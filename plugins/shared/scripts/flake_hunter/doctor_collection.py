"""Run Flake Hunter alongside Doctor without publishing its raw artifacts."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Timer

from . import DEFAULT_DAYS


class DoctorCollection:
    def __init__(self, component, workdir, timeout, scanner, log, register, unregister, *, days=DEFAULT_DAYS):
        self.root = workdir / "flakes"
        self.root.mkdir(exist_ok=True)
        self.output = Path(tempfile.mkdtemp(prefix="run-", dir=self.root))
        self.temp = tempfile.TemporaryDirectory(prefix="doctor-presubmit-flakes-")
        self.proc = None
        self.timer = None
        self.timed_out = False
        self.unregister = unregister
        try:
            self._publish(incomplete=True)
            with log.open("w", encoding="utf-8") as stream:
                self.proc = subprocess.Popen(
                    [sys.executable, str(scanner), "--component", component, "--workdir", self.temp.name,
                     "--days", str(days)],
                    stdout=stream, stderr=subprocess.STDOUT, start_new_session=True,
                )
            register(self.proc)
            self.timer = Timer(timeout, self._timeout)
            self.timer.daemon = True
            self.timer.start()
        except BaseException:
            self.close()
            raise

    def _publish(self, incomplete):
        marker = self.output / "collection.json"
        marker.write_text(json.dumps({
            "generation": self.output.name, "incomplete": incomplete,
        }) + "\n", encoding="utf-8")
        marker.replace(self.root / "collection.json")

    def _kill(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _timeout(self):
        if self.proc.poll() is None:
            self.timed_out = True
            self._kill()

    def _save_reports(self, *, incomplete):
        for name in ("flakes.json", "deep-dive.json"):
            source = Path(self.temp.name) / name
            if source.is_file():
                if incomplete:
                    # A stopped scanner may have left a report half-written.
                    try:
                        with source.open(encoding="utf-8") as stream:
                            json.load(stream)
                    except (ValueError, RecursionError):
                        continue
                shutil.copyfile(source, self.output / name)
        self._publish(incomplete=incomplete)

    def finish(self):
        """Publish the scan even if the deep dive fails or runs out of time."""
        status = self.proc.wait()
        self._save_reports(incomplete=status != 0)
        if self.timed_out:
            return "Presubmit Flakes timed out; available reports were retained."
        if status:
            return f"Presubmit Flakes exited with code {status}; available reports were retained."
        return "Presubmit Flakes reports saved."

    def close(self, *, preserve=False):
        try:
            if self.timer is not None:
                self.timer.cancel()
                self.timer.join()
            if self.proc is not None:
                self._kill()
                status = self.proc.wait()
                self.unregister(self.proc)
                if preserve:
                    self._save_reports(incomplete=status != 0)
        finally:
            self.temp.cleanup()
