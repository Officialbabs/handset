#!/usr/bin/env python3
"""A stand-in for Owly's `owly` (github.com/t4t5/owly), saying what Owly 0.5.0 says, for
airdrop.py's tests. Its state is in FAKEOWLY_DIR:

  radio_fails   the radio doesn't come up; its text is what owly says why
  offers.json   what iPhones ask the receiver, in turn: [{"sender", "files": [[name, size, type]],
                "urls": [...], "fail": reason after accepting, "withdraw": true}]
  answers       what the receiver read as answers, one per line (written by it)
  ask_s         how long the receiver waits for an answer (Owly: 15)
"""

import json
import os
import select
import signal
import sys
import time

HERE = os.environ.get("FAKEOWLY_DIR", ".")


def say(text, end="\n"):
    sys.stderr.write(text + end)
    sys.stderr.flush()


def radio(seconds):
    say("bringing the radio up...")
    fails = os.path.join(HERE, "radio_fails")
    if os.path.exists(fails):
        say("owly: " + open(fails).read().strip())
        return 3
    say("awdl0 is up: fe80::1%awdl0 (02:00:00:00:00:01). Ctrl-C takes it down.")
    say("receivers on it announce 3 times 50 ms apart, every 3 s (MDNS-7)")
    stopped = []
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    end = time.monotonic() + (seconds or 3600)
    while not stopped and time.monotonic() < end:
        time.sleep(0.05)
    say("giving the radio back...")
    return 0


def receive(folder, name):
    stopped = []
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    say(f'receiving as {json.dumps(name, ensure_ascii=False)} (334daac4e2d7) on [fe80::1]:8771, flags 0x89')
    try:
        offers = json.load(open(os.path.join(HERE, "offers.json")))
    except OSError:
        offers = []
    wait = float(open(os.path.join(HERE, "ask_s")).read()) if os.path.exists(os.path.join(HERE, "ask_s")) else 15
    for offer in offers:
        say("seen by [fe80::1899:71ff:fe20:7c96%10]:56564")
        say(f'{json.dumps(offer["sender"], ensure_ascii=False)} ("iPhone") wants to send:')
        for file_name, size, kind in offer.get("files", []):
            say(f"  {json.dumps(file_name, ensure_ascii=False)} {kind} {size} bytes")
        for url in offer.get("urls", []):
            say(f"  {json.dumps(url, ensure_ascii=False)}")
        say("accept? [y/N] ", end="")
        ready, _, _ = select.select([sys.stdin], [], [], wait)
        if not ready:
            say("\ntimed out")
            continue
        answer = sys.stdin.readline().strip()
        with open(os.path.join(HERE, "answers"), "a") as file:
            file.write(answer + "\n")
        if answer.lower() != "y":
            continue
        if offer.get("withdraw"):
            say("the request was withdrawn")
            continue
        if offer.get("fail"):
            say("transfer failed: " + offer["fail"])
            continue
        for url in offer.get("urls", []):
            print(json.dumps(url, ensure_ascii=False), flush=True)
        for file_name, size, _kind in offer.get("files", []):
            path = os.path.join(folder, file_name)
            with open(path, "wb") as out:
                out.write(b"x" * size)
            print(path, flush=True)
    while not stopped:
        time.sleep(0.05)
    return 0


def main(args):
    if args[:2] == ["radio", "up"]:
        return radio(int(args[args.index("--for") + 1]) if "--for" in args else 0)
    if args[:1] == ["receive"]:
        return receive(args[args.index("--dir") + 1], args[args.index("--name") + 1])
    say(f"owly: not faked: {args}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
