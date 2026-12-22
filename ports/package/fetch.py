"""The phone-side part Handset takes from the scrcpy project, fetched for a package as install.sh
fetches it: the version, address and checksum are the ones written there. Apache License 2.0.

    python fetch.py FOLDER"""

import hashlib
import os
import re
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def pinned() -> tuple[str, str, str]:
    """(version, address, checksum), from install.sh."""
    with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as file:
        said = dict(re.findall(r'^(SCRCPY_\w+)="?([^"\n]+)"?$', file.read(), re.M))
    version = said["SCRCPY_VERSION"]
    return version, said["SCRCPY_URL"].replace("$SCRCPY_VERSION", version), said["SCRCPY_SHA256"]


def main(folder: str) -> str:
    version, address, checksum = pinned()
    path = os.path.join(folder, f"scrcpy-server-v{version}")
    os.makedirs(folder, exist_ok=True)
    if os.path.exists(path):
        with open(path, "rb") as file:
            data = file.read()
    else:
        with urllib.request.urlopen(address, timeout=60) as reply:
            data = reply.read()
    if hashlib.sha256(data).hexdigest() != checksum:
        sys.exit("scrcpy's server isn't the one install.sh names")
    with open(path, "wb") as file:
        file.write(data)
    print(path)
    return path


if __name__ == "__main__":
    main(sys.argv[1])
