"""Does the packaged Handset open every time on a Mac that has never had it? Opened TIMES times as if for
the first time, each for a few seconds; how each ended, and macOS's reports of the ones that crashed.

    python firststart.py HANDSET OUT [--times 12] [--seconds 4]"""

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

parser = argparse.ArgumentParser()
parser.add_argument("handset")
parser.add_argument("out")
parser.add_argument("--times", type=int, default=12)
parser.add_argument("--seconds", type=float, default=4)
arguments = parser.parse_args()
HANDSET, OUT = os.path.abspath(arguments.handset), os.path.abspath(arguments.out)
os.makedirs(OUT, exist_ok=True)
REPORTS = os.path.expanduser("~/Library/Logs/DiagnosticReports/*.ips")
before = set(glob.glob(REPORTS))
ends = []
for turn in range(arguments.times):
    # (Where test build 1 kept GStreamer's list of plugins: in the app itself.)
    for kept in glob.glob(os.path.join(os.path.dirname(HANDSET), "..", "*", "registry.bin")):
        os.unlink(kept)
    home = tempfile.mkdtemp(prefix="handset-first-")
    env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "TMPDIR") if key in os.environ}
    env.update(PATH="/usr/bin:/bin", HANDSET_DEBUG="1", HANDSET_APP_ID=f"io.github.Officialbabs.Handset.First{turn}")
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        env[key] = os.path.join(home, key.lower())
        os.makedirs(env[key], mode=0o700)
    with open(os.path.join(OUT, f"first-{turn}.log"), "wb") as out:
        process = subprocess.Popen([HANDSET, "--phones"], env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        try:
            ends.append(process.wait(arguments.seconds))
        except subprocess.TimeoutExpired:
            ends.append("open")
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
    shutil.rmtree(home, ignore_errors=True)
time.sleep(3)  # macOS writes its reports a moment later
crashes = []
for path in sorted(set(glob.glob(REPORTS)) - before):
    shutil.copy(path, OUT)
    with open(path) as file:
        report = json.loads(file.read().split("\n", 1)[1])
    thread = next((t for t in report["threads"] if t.get("triggered")), {"frames": []})
    crashes.append((report.get("procName"), thread.get("name") or thread.get("queue"), [f.get("symbol") for f in thread["frames"][:5]]))
stayed = ends.count("open")
print(f"opened {len(ends)} times as if for the first: {stayed} stayed open; the others ended with "
      f"{[end for end in ends if end != 'open']}; {len(crashes)} crash reports")
for crash in crashes:
    print("   ", *crash)
sys.exit(stayed != len(ends))
