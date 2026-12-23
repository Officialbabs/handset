"""Handset's own tests, on macOS or Windows: the ones for what's shared by every system, a module to a
process, a few at a time. The rest are of Linux's parts (Bluetooth, media controls, the file manager).

    python suite.py [JOBS]"""

import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SHARED = ("adbtool", "adbwifi", "ams", "androidmedia", "apps", "background", "body", "choose", "clipboard", "closing", "covers", "decoder", "deskparts", "discover", "finder",
          "gestures", "keys", "launchers", "look", "notifications", "package", "pairing", "phonedav", "phones_window", "popout",
          "quickshare", "screenoff", "scrolling", "service", "sound",
          "sps", "system", "window_shape")
MOST_S = 150


def run(module):
    began = time.monotonic()
    try:
        done = subprocess.run([sys.executable, "-W", "ignore", "-m", "unittest", f"tests.test_{module}"], cwd=ROOT,
                              capture_output=True, timeout=MOST_S, stdin=subprocess.DEVNULL)
        code, said = done.returncode, (done.stdout + done.stderr).decode(errors="replace")
    except subprocess.TimeoutExpired as late:
        code, said = -1, f"still going after {MOST_S} s\n" + ((late.stdout or b"") + (late.stderr or b"")).decode(errors="replace")
    count = re.search(r"^Ran (\d+)", said, re.M)
    return module, code, int(count[1]) if count else 0, time.monotonic() - began, said


if __name__ == "__main__":
    with ThreadPoolExecutor(int(sys.argv[1]) if len(sys.argv) > 1 else 3) as pool:
        results = list(pool.map(run, SHARED))
    bad = [result for result in results if result[1]]
    for module, _code, _count, _took, said in bad:
        print(f"\n===== test_{module}\n{said[-3500:]}")
    text = (f"Handset's shared tests: {sum(r[2] for r in results)} in {len(results)} modules, "
            + (f"{len(bad)} modules with failures: " + ", ".join(
                f"{r[0]} ({', '.join(re.findall(r'^(?:FAIL|ERROR): (\S+)', r[4], re.M)) or 'ended early'})" for r in bad) if bad else "all pass"))
    print("\n" + text + "\nslowest: " + ", ".join(f"{r[0]} {r[3]:.0f}s" for r in sorted(results, key=lambda r: -r[3])[:4]))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(text + "\n\n")
    sys.exit(1 if bad else 0)
