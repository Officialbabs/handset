"""Does macOS's half of the desktop (handset/macdesk.py, macapp.py) work, inside a GTK app's own loop?
Run on a Mac, from a checkout or inside Handset's package:

    python macdesk.py [--control] OUT

Cocoa's side of each thing is asked from outside where it can be (osascript, launchctl, codesign).
What nobody is there to do (allow notifications, press a button on one) isn't tried, and said so."""

import json
import os
import subprocess
import sys
import traceback

import time

import gi

CONTROL = "--control" in sys.argv  # Cocoa's own loop, without GTK: what to compare with
if not CONTROL:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gtk  # noqa: E402
from gi.repository import Gio, GLib  # noqa: E402

if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import objc  # noqa: E402
from AppKit import NSApplication, NSEvent, NSRunningApplication  # noqa: E402
from Foundation import (NSBundle, NSDate, NSDefaultRunLoopMode, NSOperationQueue, NSRunLoop,  # noqa: E402
                        NSRunLoopCommonModes, NSTimer)

from handset import desk, macapp  # noqa: E402

OUT = os.path.abspath(sys.argv[-1])
os.makedirs(OUT, exist_ok=True)
heard: list[dict] = []
failed: list[str] = []


def say(*words):
    print(*words, flush=True)


def check(what, held, more=""):
    say("ok  " if held else "FAIL", what, more)
    if not held:
        failed.append(what)


def run(command, seconds=30):
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=seconds)
        return done.returncode, (done.stdout + done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as error:
        return -1, str(error)


def picture(name):
    say("picture", name, run(["/usr/sbin/screencapture", "-x", os.path.join(OUT, f"{name}.png")])[0])


# Asked through Apple's own osascript, which may still ask what plays (a private framework: here only).
REMOTE = """ObjC.import('Foundation');
$.NSBundle.bundleWithPath('/System/Library/PrivateFrameworks/MediaRemote.framework').load;
const R = $.NSClassFromString('MRNowPlayingRequest');
const item = R.localNowPlayingItem, path = R.localNowPlayingPlayerPath;
const info = item.isNil() ? null : item.nowPlayingInfo;
const word = k => { const v = info.valueForKey('kMRMediaRemoteNowPlayingInfo' + k); return v.isNil() ? null : ObjC.unwrap(v) };
JSON.stringify(info === null ? null : {app: ObjC.unwrap(path.client.displayName), title: word('Title'),
  artist: word('Artist'), duration: word('Duration'), at: word('ElapsedTime'), rate: word('PlaybackRate'),
  playing: Boolean(R.localIsPlaying)})"""
SEND = """ObjC.import('Foundation');
$.NSBundle.bundleWithPath('/System/Library/PrivateFrameworks/MediaRemote.framework').load;
ObjC.bindFunction('MRMediaRemoteSendCommand', ['bool', ['int', 'id']]);
ObjC.bindFunction('MRMediaRemoteSetElapsedTime', ['void', ['double']]);
%s"""
ANNOUNCE = """ObjC.import('Foundation');
$.NSDistributedNotificationCenter.defaultCenter.postNotificationNameObjectUserInfoDeliverImmediately(
  '%s', $(), $(%s), true);
delay(1)"""  # (gone at once, what it sends can be lost)


def jxa(script):
    return run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script])


def apart(command):
    """Run while the loop goes on: what it causes arrives here."""
    subprocess.Popen(command, stdout=open(os.path.join(OUT, "apart.log"), "a"), stderr=subprocess.STDOUT)


def events(kind):
    return [event for event in heard if event.get("on") == kind]


def remote_functions() -> dict:
    found: dict = {}
    remote = NSBundle.bundleWithPath_("/System/Library/PrivateFrameworks/MediaRemote.framework")
    objc.loadBundleFunctions(remote, found, [("MRMediaRemoteSendCommand", b"Zi@"), ("MRMediaRemoteSetElapsedTime", b"vd")])
    return found


def play_key():
    import Quartz

    for state in (0xA, 0xB):  # down, up
        key = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            14, (0, 0), state << 8, 0, 0, None, 8, (16 << 16) | (state << 8), -1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, key.CGEvent())


def control():
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(1)
    app.finishLaunching()

    def pump(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                2**64 - 1, NSDate.dateWithTimeIntervalSinceNow_(0.05), NSDefaultRunLoopMode, True)
            if event is not None:
                app.sendEvent_(event)
            while GLib.MainContext.default().iteration(False):
                pass

    here = desk.here()
    for kind in ("media", "players"):
        here.listen(kind, heard.append)
    here.do("players", wanted=True)
    here.do("playing", id="c", name="Control", title="Control song", artist="", album="", art="", playing=True,
            duration=10.0, position=0.0, can_next=True, can_previous=True, can_seek=True)
    pump(1)
    apart(["/usr/bin/osascript", "-l", "JavaScript", "-e", ANNOUNCE % (
        "com.apple.Music.playerInfo", "{'Player State': 'Playing', 'Total Time': 1000}")])
    pump(3)
    apart(["/usr/bin/osascript", "-l", "JavaScript", "-e", SEND % "$.MRMediaRemoteSendCommand(2, $())"])
    pump(3)
    say("without GTK, after osascript's toggle, heard:", json.dumps(heard))
    import MediaPlayer as MP

    buttons = MP.MPRemoteCommandCenter.sharedCommandCenter()
    say("play, pause, toggle enabled:", [bool(b.isEnabled()) for b in (
        buttons.playCommand(), buttons.pauseCommand(), buttons.togglePlayPauseCommand())])
    try:
        remote = NSBundle.bundleWithPath_("/System/Library/PrivateFrameworks/MediaRemote.framework")
        found: dict = {}
        objc.loadBundleFunctions(remote, found, [("MRMediaRemoteSendCommand", b"Zi@")])
        before = len(events("media"))
        say("sent from this process:", found["MRMediaRemoteSendCommand"](2, None))
        pump(2)
        say("heard of it:", json.dumps(events("media")[before:]))
    except Exception as error:  # noqa: BLE001
        say("couldn't send from this process:", error)
    try:
        import Quartz

        before = len(events("media"))
        for state in (0xA, 0xB):  # the play key down, up
            key = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                14, (0, 0), state << 8, 0, 0, None, 8, (16 << 16) | (state << 8), -1)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, key.CGEvent())
        pump(3)
        say("after a play key, heard:", json.dumps(events("media")[before:]))
    except Exception as error:  # noqa: BLE001
        say("no play key:", error)
    desk.gone()
    pump(0.5)


opened_again: list = []


def steps(app):
    """Each thing in turn; a number yielded is how long the loop runs before the next."""
    here = desk.here()
    check("desk.here() is macOS's", type(here).__name__ == "MacDesk")
    for kind in ("ready", "problem", "media", "tray-pressed", "players", "note-pressed", "note-closed"):
        here.listen(kind, heard.append)
    say("bundle:", macapp.bundle(), "executable:", macapp.executable())

    # ---- Does Cocoa's run loop go round inside GTK's? -----------------------------------------
    got = []
    NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.3, False, lambda _timer: got.append("timer"))
    NSOperationQueue.mainQueue().addOperationWithBlock_(lambda: got.append("main queue"))
    yield 1.5
    check("an NSTimer fires inside GApplication.run", "timer" in got)
    check("the main queue's blocks run", "main queue" in got)
    check("ready was said", bool(events("ready")), str(sorted(here.can)))
    from handset.macdesk import later

    for how, add in (("GLib.idle_add alone", GLib.idle_add), ("macdesk.later", later)):
        ran, began = [], time.monotonic()

        def fire(_timer, add=add, ran=ran, began=began):  # (a timer's block returns nothing)
            add(lambda: ran.append(time.monotonic() - began) and False)

        NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.3, False, fire)
        yield 4
        yield 0.5
        say(f"added from a Cocoa callback at 0.3 s with {how}: ran at", [round(at, 2) for at in ran], "s")

    # ---- Opened again -------------------------------------------------------------------------
    if macapp.bundle():
        apart(["/usr/bin/open", "-a", macapp.bundle()])
        yield 3
        check("open -a while it runs, no window: heard", bool(opened_again))

    # ---- Players --------------------------------------------------------------------------------
    here.do("players", wanted=True)
    yield 0.5
    apart(["/usr/bin/osascript", "-l", "JavaScript", "-e", ANNOUNCE % (
        "com.apple.Music.playerInfo", "{'Player State': 'Playing', 'Name': 'A song', 'Total Time': 200000}")])
    apart(["/usr/bin/osascript", "-l", "JavaScript", "-e", ANNOUNCE % (
        "com.spotify.client.PlaybackStateChanged", "{'Player State': 'Paused', 'Duration': 90000}")])
    yield 4
    last = events("players")[-1]["players"] if events("players") else []
    check("Music's and Spotify's announcements arrive (posted by another program; Handset not in front)",
          {p["id"]: (p["playing"], p["duration"]) for p in last} == {"music": (True, 200.0), "spotify": (False, 90.0)},
          json.dumps(last))
    here.do("player", id="music", command="pause")
    yield 1
    check("asking a closed Music to pause doesn't open it",
          not NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.apple.Music"))
    here.do("players", wanted=False)

    # ---- Notifications ------------------------------------------------------------------------
    art = os.path.join(OUT, "icon.png")
    from handset.apps import letter_icon

    with open(art, "wb") as file:
        file.write(letter_icon("Chats"))
    if here.center is None:
        say("no notifications here (no bundle); can =", sorted(here.can))
    else:
        note = {"id": "n1", "app": "Chats (Probe phone)", "title": "Ada", "text": "Are you there?", "icon": art,
                "buttons": [["accept", "Accept"], ["decline", "Decline"]], "urgent": False}
        here.do("note", **note)
        yield 6
        settings = []
        here.center.getNotificationSettingsWithCompletionHandler_(lambda s: settings.append(s.authorizationStatus()))
        yield 1
        say("authorization status (0 not asked or unanswered, 1 denied, 2 allowed):", settings,
            "| answered:", here.answered, "| held:", list(here.waiting))
        picture("note-asked")
        # Past the question, to see what the system says of the note itself.
        here.answered = True
        here.do("note", **note)
        yield 3
        found = []
        here.center.getDeliveredNotificationsWithCompletionHandler_(
            lambda notes: found.append([str(n.request().identifier()) for n in notes]))
        kinds = []
        here.center.getNotificationCategoriesWithCompletionHandler_(
            lambda all_: kinds.append([(str(c.identifier()), [str(a.identifier()) for a in c.actions()]) for c in all_]))
        yield 1
        say("delivered:", found, "| categories:", kinds, "| problems:", events("problem"))
        picture("note-posted")
        here.do("note-gone", id="n1")

    # ---- Now playing --------------------------------------------------------------------------
    one = {"id": "p1", "name": "Probe phone", "title": "First song", "artist": "Someone", "album": "An album",
           "art": art, "playing": True, "duration": 240.0, "position": 30.0, "can_next": True,
           "can_previous": False, "can_seek": True}
    here.do("playing", **one)
    here.do("playing", **{**one, "id": "p2", "title": "Second song", "playing": False})
    yield 3
    code, seen = jxa(REMOTE)
    say("the system says it plays:", code, seen)
    check("the playing phone is the one shown", "First song" in seen)
    picture("playing")
    send = remote_functions()
    for command, press in (("toggle", lambda: send["MRMediaRemoteSendCommand"](2, None)),
                           ("next", lambda: send["MRMediaRemoteSendCommand"](4, None)),
                           ("pause", lambda: send["MRMediaRemoteSendCommand"](1, None)),
                           ("seek", lambda: send["MRMediaRemoteSetElapsedTime"](100.0)),
                           ("previous", lambda: send["MRMediaRemoteSendCommand"](5, None))):
        before = len(events("media"))
        press()
        yield 2.5
        new = events("media")[before:]
        if command == "previous":
            check("a button that's off isn't delivered", not new, json.dumps(new))
        else:
            check(f"{command} arrives", [e["command"] for e in new] == [command] and new[0]["id"] == "p1", json.dumps(new))
    before = len(events("media"))
    try:
        play_key()
        yield 2.5
        say("after a play key:", json.dumps(events("media")[before:]))
    except Exception as error:  # noqa: BLE001
        say("no play key:", error)
    here.do("playing", **{**one, "playing": False, "position": 100.0})
    yield 2
    say("paused:", jxa(REMOTE)[1])
    here.do("playing-gone", id="p1")
    here.do("playing-gone", id="p2")
    yield 2
    say("after both are gone:", jxa(REMOTE)[1])

    # ---- The menu bar ---------------------------------------------------------------------------
    here.do("tray", words="Handset: Probe phone", items=[["open", "Open Handset", None], [],
                                                         ["sound", "Play Sound Here", True], ["quit", "Quit", None]])
    yield 1.5
    picture("menu-bar")
    button = here.item.button()
    # (The screen's picture leaves other apps' things out without permission: its own drawing of itself.)
    drawn = button.bitmapImageRepForCachingDisplayInRect_(button.bounds())
    button.cacheDisplayInRect_toBitmapImageRep_(button.bounds(), drawn)
    drawn.representationUsingType_properties_(4, {}).writeToFile_atomically_(os.path.join(OUT, "status-item.png"), True)
    window = button.window()
    say("status item:", window.frame())
    opened = []

    def look(_timer):
        opened.append(True)
        picture("menu-open")
        here.item.menu().cancelTracking()

    timer = NSTimer.timerWithTimeInterval_repeats_block_(1.5, False, look)
    NSRunLoop.mainRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
    size = window.frame().size
    for kind in (1, 2):  # left mouse down, up: queued, so GTK's own wait reads it as it would a person's
        click = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
            kind, (size.width / 2, size.height / 2), 0, 0, window.windowNumber(), None, 0, 1, 1.0)
        NSApplication.sharedApplication().postEvent_atStart_(click, False)
    yield 4
    say("a queued click on the menu bar icon: the look after it ran", bool(opened), "(see menu-open.png)")
    here.item.menu().performActionForItemAtIndex_(2)
    yield 0.5
    check("a menu item says tray-pressed", events("tray-pressed") == [{"on": "tray-pressed", "id": "sound"}],
          json.dumps(events("tray-pressed")))

    # ---- The Dock -------------------------------------------------------------------------------
    window = Gtk.ApplicationWindow(application=app, title="Probe", default_width=300, default_height=200)
    window.present()
    yield 1.5
    say("with a window:", run(["/usr/bin/lsappinfo", "info", "-only", "ApplicationType", str(os.getpid())])[1])
    if macapp.bundle():
        for how in ("open", "minimised"):
            if how == "minimised":
                window.minimize()
                yield 2
            opened_again.clear()
            apart(["/usr/bin/open", "-a", macapp.bundle()])
            yield 3
            say(how, "window, after open -a:", [(bool(w.isVisible()), bool(w.isMiniaturized())) for w in
                                                NSApplication.sharedApplication().windows() if w.canBecomeMainWindow()])
            check(f"open -a with a window ({how}) leaves it to the window", not opened_again)
    window.close()
    macapp.in_dock(False)
    yield 1.5
    check("out of the Dock", NSApplication.sharedApplication().activationPolicy() == 1,
          run(["/usr/bin/lsappinfo", "info", "-only", "ApplicationType", str(os.getpid())])[1])
    if macapp.bundle():  # as it is once its last window has closed
        opened_again.clear()
        apart(["/usr/bin/open", "-a", macapp.bundle()])
        yield 3
        check("and again, out of the Dock", bool(opened_again))
    macapp.in_dock(True)
    yield 1
    check("back in it", NSApplication.sharedApplication().activationPolicy() == 0)

    # ---- At sign-in -----------------------------------------------------------------------------
    job = f"gui/{os.getuid()}/{macapp.LABEL}"
    macapp.start_at_login(True)
    macapp.start_at_login(True)
    check("starts at login", macapp.starts_at_login())
    say(run(["/usr/bin/plutil", "-p", macapp.agent_path()])[1])
    say("loaded now?", run(["/bin/launchctl", "print", job])[0], "(not 0: not loaded)")
    macapp.start_at_login(False)
    macapp.start_at_login(False)
    check("and no longer", not macapp.starts_at_login() and not os.path.exists(macapp.agent_path()))
    say("after taking it off, loaded?", run(["/bin/launchctl", "print", job])[0])
    run(["/bin/launchctl", "bootout", job])

    # ---- The phone apps' own apps -----------------------------------------------------------------
    folder = os.path.expanduser("~/Applications/Phone Apps")
    mark = os.path.join(OUT, "launched.txt")
    start = [macapp.executable(), "--desk-launched", mark, "a b"]
    many = [os.path.join(folder, f"App {n} (Probe phone).app") for n in range(200)]
    began = time.monotonic()
    made = [macapp.make_launcher(path, f"io.github.Officialbabs.Handset.App.p{n}", f"App {n} (Probe phone)", art, start)
            for n, path in enumerate(many)]
    took = time.monotonic() - began
    began = time.monotonic()
    macapp.register(many)
    check("200 launchers are made", all(made), f"in {took:.2f} s, registered in {time.monotonic() - began:.2f} s")
    path = many[7]
    say("signed?", run(["/usr/bin/codesign", "-dv", path])[1])
    say("attributes:", repr(run(["/usr/bin/xattr", "-lr", path])[1][:300]))
    say("plist:", run(["/usr/bin/plutil", "-lint", path + "/Contents/Info.plist"])[1])
    say("icns:", run(["/usr/bin/iconutil", "-c", "iconset", path + "/Contents/Resources/icon.icns", "-o",
                      os.path.join(OUT, "launcher.iconset")])[0])
    if macapp.bundle():
        say("open:", run(["/usr/bin/open", path]))
        yield 6
        said = open(mark).read() if os.path.exists(mark) else ""
        check("opening an unsigned one runs Handset with its words", "a b" in said, said)
        os.unlink(mark) if said else None
        say("open -a by its name:", run(["/usr/bin/open", "-a", "App 9 (Probe phone)"]))
        yield 5
        check("found by name and run", os.path.exists(mark))
    check("made again over itself", macapp.make_launcher(path, "x", "App 7 (Probe phone)", art, start))
    other = os.path.join(folder, "Not Handset's.app")
    os.makedirs(os.path.join(other, "Contents"), exist_ok=True)
    check("another's is left alone", not macapp.make_launcher(other, "x", "x", art, start)
          and macapp.remove_launcher(other) is None and os.path.isdir(other))
    began = time.monotonic()
    for one_ in many:
        macapp.remove_launcher(one_)
    check("and taken away", os.listdir(folder) == ["Not Handset's.app"], f"in {time.monotonic() - began:.2f} s")

    # ---- AirDrop --------------------------------------------------------------------------------
    offered = macapp.airdrop([art])
    say("airdrop() said", offered)
    check("airdrop of nothing is refused", not macapp.airdrop([]) and not macapp.airdrop(["/nonexistent"]))
    yield 4
    picture("airdrop")

    # ---- Going ----------------------------------------------------------------------------------
    here.do("playing", **one)
    yield 1
    desk.gone()
    yield 2
    say("after quit:", jxa(REMOTE)[1])
    check("the menu bar icon is taken off", here.item is None)


def main():
    if CONTROL:
        control()
        return 0
    app = Adw.Application(application_id="io.github.Officialbabs.Handset.Probe", flags=Gio.ApplicationFlags.NON_UNIQUE)

    def started(app):
        app.hold()
        waiting = steps(app)

        def on():
            try:
                seconds = next(waiting)
            except StopIteration:
                app.quit()
            except Exception:  # noqa: BLE001 (it's written down)
                failed.append("the probe itself")
                say(traceback.format_exc())
                app.quit()
            else:
                GLib.timeout_add(int(seconds * 1000), on)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(on)

    app.connect("startup", lambda _app: macapp.on_reopen(lambda: opened_again.append(True)))  # as __main__ does
    app.connect("activate", started)
    app.run([])
    say("FAILED: " + "; ".join(failed) if failed else "all checks held")
    return 1 if failed else 0


sys.exit(main())
