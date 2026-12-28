import os
import shutil
import subprocess
import sys
import time
import unittest

SCRIPT = """
import os, subprocess
from catt.hq_stream import kill_with_us
process = subprocess.Popen(
    ["ffmpeg", "-nostdin", "-loglevel", "quiet", "-re", "-f", "lavfi",
     "-i", "testsrc", "-t", "30", "-f", "null", "-"],
    stdout=subprocess.DEVNULL,
)
watcher = kill_with_us(process)
print(process.pid, flush=True)
os.kill(os.getpid(), 9)
"""


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
@unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
class KillWithUs(unittest.TestCase):
    def test_ffmpeg_dies_if_catt_is_killed(self):
        out = subprocess.run(
            [sys.executable, "-c", SCRIPT], stdout=subprocess.PIPE, timeout=20
        ).stdout
        path = "/proc/{}".format(int(out))
        deadline = time.monotonic() + 5
        while os.path.exists(path) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
