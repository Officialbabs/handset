"""Handset's tests: the phones' folders (phonefs.py) go in a folder of the tests' own, never in
~/Phones."""

import atexit
import os
import shutil
import sys
import tempfile

_phones = tempfile.mkdtemp(prefix="handset-phones-")
os.environ["HANDSET_PHONES_FOLDER"] = _phones
atexit.register(shutil.rmtree, _phones, True)


def stand_in(name: str) -> str:
    """A stand-in tool of the tests' (fakeadb.py…), as this system starts one: Windows only knows
    what to do with a script through another kind of file."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    if sys.platform != "win32":
        return script
    started = os.path.join(_phones, name + ".cmd")
    with open(started, "w") as file:
        file.write(f'@"{sys.executable}" "{script}" %*\n')
    return started
