"""macOS's half of the desktop (desk.py has the contract): notifications, what the phones play,
Handset's icon in the menu bar, and Music and Spotify, through PyObjC, in Handset's own process.

It all happens on the main thread. There's no loop of its own: GTK 4 waits for events in Cocoa's
run loop (ports/probe/macdesk.py shows Cocoa's callbacks arriving inside GApplication.run).

Not here: gatt, sound-in and beacon (macOS doesn't give them to apps)."""

from __future__ import annotations

import io
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from gi.repository import GLib

from .desk import Desk
from .log import debug

MAC = sys.platform == "darwin"  # elsewhere only what's plain Python below can be tried


def later(heard, *args):
    """`heard(*args)` on GLib's loop, soon: what every call from Cocoa goes through. Cocoa calls
    while GLib waits (inside GTK's wait in Cocoa's run loop), on the thread GLib takes to be awake,
    so an idle added then sits until something else wakes it: it's woken here."""
    GLib.idle_add(heard, *args)
    GLib.MainContext.default().wakeup()

# The players that can be asked about in the open: (bundle id, name, what they announce, the key
# their track's length (ms) goes under).
PLAYERS = {"music": ("com.apple.Music", "Music", "com.apple.Music.playerInfo", "Total Time"),
           "spotify": ("com.spotify.client", "Spotify", "com.spotify.client.PlaybackStateChanged", "Duration")}


class Phones:
    """What each phone last said it plays, and which one the single entry macOS gives an app shows:
    the one that started last of those playing, else the one told last."""

    def __init__(self):
        self.said: dict[str, dict] = {}
        self.started: dict[str, int] = {}  # phone → when it began playing
        self.told: dict[str, int] = {}
        self.turn = 0

    def tell(self, event: dict, now: float):
        phone = event["id"]
        self.turn += 1
        before = self.said.get(phone)
        if event.get("playing") and not (before and before.get("playing")):
            self.started[phone] = self.turn
        self.said[phone] = {**event, "at": now}
        self.told[phone] = self.turn

    def gone(self, phone: str):
        for kept in (self.said, self.started, self.told):
            kept.pop(phone, None)

    def shown(self) -> dict | None:
        playing = [phone for phone, event in self.said.items() if event.get("playing")]
        if playing:
            return self.said[max(playing, key=self.started.__getitem__)]
        return self.said[max(self.told, key=self.told.__getitem__)] if self.said else None


def place(event: dict, now: float) -> float:
    """How far in it is, so long after it was told."""
    at = event.get("position") or 0.0
    if event.get("playing"):
        at += max(0.0, now - event.get("at", now))
    return min(at, event["duration"]) if event.get("duration") else at


def commands(event: dict | None) -> dict[str, bool]:
    """Which of the media controls' buttons work, by what desk.py calls them."""
    there = event is not None
    event = event or {}
    return {"play": there, "pause": there, "toggle": there, "next": bool(event.get("can_next")),
            "previous": bool(event.get("can_previous")),
            "seek": bool(event.get("can_seek") and event.get("duration"))}


def announced(key: str, info: dict) -> dict:
    """A player as "players" lists it, from what it announced."""
    length = info.get(PLAYERS[key][3]) or 0
    return {"id": key, "name": PLAYERS[key][1], "playing": str(info.get("Player State")) == "Playing",
            "duration": float(length) / 1000}


def script(key: str, command: str) -> list[str]:
    """AppleScript that plays or pauses a player, and never starts one that isn't open."""
    app = f'application id "{PLAYERS[key][0]}"'
    return ["/usr/bin/osascript", "-e", f"if {app} is running then", "-e", f"tell {app} to {command}", "-e", "end if"]


def menu_bar_picture(size: int = 36) -> bytes:
    """Handset's drawing as the menu bar wants one (a template: only how opaque each dot is counts;
    there's no symbolic icon to start from): the phone in front of its window."""
    import cairo

    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    cr = cairo.Context(surface)
    cr.scale(size / 18, size / 18)

    def rounded(x, y, wide, high, radius):
        cr.new_sub_path()
        cr.arc(x + wide - radius, y + radius, radius, -math.pi / 2, 0)
        cr.arc(x + wide - radius, y + high - radius, radius, 0, math.pi / 2)
        cr.arc(x + radius, y + high - radius, radius, math.pi / 2, math.pi)
        cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
        cr.close_path()

    cr.set_line_width(1.3)
    rounded(1.2, 4.2, 15.6, 10.6, 2.4)
    cr.stroke()
    cr.set_operator(cairo.OPERATOR_CLEAR)  # a gap round the phone
    rounded(2.4, 0, 9.2, 18, 3)
    cr.fill()
    cr.set_operator(cairo.OPERATOR_OVER)
    rounded(4, 1.6, 6, 14.8, 1.8)
    cr.stroke()
    rounded(5.8, 3.2, 2.4, 0.9, 0.45)
    cr.fill()
    out = io.BytesIO()
    surface.write_to_png(out)
    return out.getvalue()


if MAC:
    import objc
    from AppKit import (NSApplication, NSImage, NSMenu, NSMenuItem, NSRunningApplication, NSStatusBar,
                        NSVariableStatusItemLength, NSWorkspace, NSWorkspaceApplicationKey,
                        NSWorkspaceDidTerminateApplicationNotification)
    from Foundation import NSURL, NSBundle, NSData, NSDistributedNotificationCenter, NSObject, NSThread
    import MediaPlayer as MP
    import UserNotifications as UN

    # Told at once, also while Handset isn't the app in front: it usually isn't, and macOS would
    # keep its players' news until it is.
    AT_ONCE = 4  # NSNotificationSuspensionBehaviorDeliverImmediately

    class HandsetNoteDelegate(NSObject, protocols=[objc.protocolNamed("UNUserNotificationCenterDelegate")]):
        def userNotificationCenter_willPresentNotification_withCompletionHandler_(self, _center, _note, answer):
            # Shown while Handset is in front, as it is otherwise (one replaced has no sound).
            answer(UN.UNNotificationPresentationOptionBanner | UN.UNNotificationPresentationOptionList
                   | UN.UNNotificationPresentationOptionSound)

        def userNotificationCenter_didReceiveNotificationResponse_withCompletionHandler_(self, _center, response, answer):
            key = str(response.notification().request().identifier())
            action = str(response.actionIdentifier())
            later(self.desk._note_answered, key, action)
            answer()

    class HandsetTarget(NSObject):
        """What the menu's items and the players' announcements call."""

        def pressed_(self, item):
            later(self.desk.happened, {"on": "tray-pressed", "id": str(item.representedObject())})

        def music_(self, note):
            self.desk._heard_player("music", dict(note.userInfo() or {}))

        def spotify_(self, note):
            self.desk._heard_player("spotify", dict(note.userInfo() or {}))

        def quit_(self, note):
            app = note.userInfo()[NSWorkspaceApplicationKey]
            self.desk._player_quit(str(app.bundleIdentifier()))


class MacDesk(Desk):
    def __init__(self):
        super().__init__()
        NSApplication.sharedApplication()  # the menu bar wants one; GTK's is this same one
        self.target = HandsetTarget.alloc().init()
        self.target.desk = self
        self.phones = Phones()
        self.handlers: list = []  # the media controls' (command, token)
        self.artwork: tuple[str, object] = ("", None)
        self.item = None  # the menu bar's
        self.players: dict[str, dict] | None = None  # None: not followed
        # Notifications are for an app with an identity: not for Python run from a checkout.
        self.center = None
        self.asked = self.answered = False
        self.waiting: dict[str, dict] = {}  # notes held till the person has answered
        self.shown: set[str] = set()
        self.categories: dict[tuple, object] = {}
        self.pictures = ""
        self.said_wrong: set[str] = set()
        bundle = NSBundle.mainBundle()
        if bundle.bundleIdentifier() and str(bundle.bundlePath()).endswith(".app"):
            try:
                self.center = UN.UNUserNotificationCenter.currentNotificationCenter()
                self.delegate = HandsetNoteDelegate.alloc().init()
                self.delegate.desk = self
                self.center.setDelegate_(self.delegate)
            except objc.error as error:
                debug("no notifications:", error)
                self.center = None
        can = ["playing", "tray", "players"] + (["note"] if self.center else [])
        later(self.happened, {"on": "ready", "can": can})

    def do(self, kind: str, **more):
        if not NSThread.isMainThread():
            later(lambda: self.do(kind, **more) and False)
            return
        doing = {"note": self._note, "note-gone": self._note_gone, "playing": self._playing,
                 "playing-gone": self._playing_gone, "tray": self._tray, "players": self._players,
                 "player": self._player, "quit": self._quit}.get(kind)
        if doing is None:
            return
        try:
            with objc.autorelease_pool():
                doing(more)
        except (objc.error, KeyError, ValueError, OSError) as error:
            self._problem(kind, str(error))

    def _problem(self, what: str, why: str):
        later(self.happened, {"on": "problem", "what": what, "why": why})

    # ---- Notifications ----------------------------------------------------------------------

    def _note(self, note: dict):
        if not self.center:
            return
        if self.answered:
            self._post(note)
            return
        self.waiting[note["id"]] = note
        if not self.asked:
            self.asked = True

            def answer(granted, error):
                why = str(error.localizedDescription()) if error else "notifications aren't allowed for Handset"
                later(self._answered, bool(granted), why)

            self.center.requestAuthorizationWithOptions_completionHandler_(
                UN.UNAuthorizationOptionAlert | UN.UNAuthorizationOptionSound, answer)

    def _answered(self, granted: bool, why: str):
        self.answered = True
        waiting, self.waiting = self.waiting, {}
        if not granted:
            self._problem("note", why)  # allowed later in System Settings, the next ones show
            return
        for note in waiting.values():
            self.do("note", **note)

    def _category(self, buttons: list) -> str:
        """The kind of notification that has these buttons; each says when it's dismissed."""
        key = tuple((str(ident), str(label)) for ident, label in buttons)
        name = "handset-" + str(abs(hash(key)))
        if key not in self.categories:
            actions = [UN.UNNotificationAction.actionWithIdentifier_title_options_(ident, label, 0)
                       for ident, label in key]
            self.categories[key] = UN.UNNotificationCategory.categoryWithIdentifier_actions_intentIdentifiers_options_(
                name, actions, [], UN.UNNotificationCategoryOptionCustomDismissAction)
            self.center.setNotificationCategories_(set(self.categories.values()))  # all of them, each time
        return name

    def _post(self, note: dict):
        key = note["id"]
        content = UN.UNMutableNotificationContent.alloc().init()
        app, title = note.get("app") or "", note.get("title") or ""
        content.setTitle_(title or app)  # macOS says "Handset" itself
        if title and app and app != title:
            content.setSubtitle_(app)
        content.setBody_(note.get("text") or "")
        content.setCategoryIdentifier_(self._category(note.get("buttons") or []))
        if key not in self.shown:
            content.setSound_(UN.UNNotificationSound.defaultSound())
        if note.get("urgent") and content.respondsToSelector_(b"setInterruptionLevel:"):
            content.setInterruptionLevel_(UN.UNNotificationInterruptionLevelTimeSensitive)
        picture = self._picture(note.get("icon") or "")
        if picture:
            content.setAttachments_([picture])
        self.shown.add(key)

        def added(error):
            if error:
                why = str(error.localizedDescription())
                if why not in self.said_wrong:
                    self.said_wrong.add(why)
                    self._problem("note", why)

        self.center.addNotificationRequest_withCompletionHandler_(
            UN.UNNotificationRequest.requestWithIdentifier_content_trigger_(key, content, None), added)

    def _picture(self, path: str):
        """The note's icon, attached from a copy: the system moves what's attached."""
        if not os.path.isfile(path):
            return None
        if not self.pictures:
            self.pictures = tempfile.mkdtemp(prefix="handset-notes-")
        handle, copy = tempfile.mkstemp(suffix=".png", dir=self.pictures)
        os.close(handle)
        shutil.copyfile(path, copy)
        attachment, error = UN.UNNotificationAttachment.attachmentWithIdentifier_URL_options_error_(
            os.path.basename(copy), NSURL.fileURLWithPath_(copy), None, None)
        if attachment is None:
            debug("a note's icon can't be attached:", error)
            os.unlink(copy)
        return attachment

    def _note_gone(self, more: dict):
        key = more["id"]
        self.waiting.pop(key, None)
        self.shown.discard(key)
        if self.center:
            self.center.removePendingNotificationRequestsWithIdentifiers_([key])
            self.center.removeDeliveredNotificationsWithIdentifiers_([key])

    def _note_answered(self, key: str, action: str):
        self.shown.discard(key)
        if action == str(UN.UNNotificationDismissActionIdentifier):
            self.happened({"on": "note-closed", "id": key})
        else:
            button = "default" if action == str(UN.UNNotificationDefaultActionIdentifier) else action
            self.happened({"on": "note-pressed", "id": key, "button": button})

    # ---- What the phones play ----------------------------------------------------------------

    def _playing(self, event: dict):
        self.phones.tell(dict(event), time.monotonic())
        self._show()

    def _playing_gone(self, more: dict):
        self.phones.gone(more["id"])
        self._show()

    def _show(self):
        event = self.phones.shown()
        center = MP.MPNowPlayingInfoCenter.defaultCenter()
        if event is not None and not self.handlers:
            self._take_buttons()
        for command, button in self._buttons().items():
            button.setEnabled_(commands(event)[command])
        if event is None:
            center.setNowPlayingInfo_(None)
            center.setPlaybackState_(MP.MPNowPlayingPlaybackStateStopped)
            return
        info = {MP.MPMediaItemPropertyTitle: event.get("title") or event.get("name") or "",
                MP.MPMediaItemPropertyArtist: event.get("artist") or event.get("name") or "",
                MP.MPMediaItemPropertyAlbumTitle: event.get("album") or "",
                MP.MPNowPlayingInfoPropertyElapsedPlaybackTime: float(place(event, time.monotonic())),
                MP.MPNowPlayingInfoPropertyPlaybackRate: 1.0 if event.get("playing") else 0.0,
                MP.MPNowPlayingInfoPropertyDefaultPlaybackRate: 1.0}
        if event.get("duration"):
            info[MP.MPMediaItemPropertyPlaybackDuration] = float(event["duration"])
        art = self._art(event.get("art") or "")
        if art is not None:
            info[MP.MPMediaItemPropertyArtwork] = art
        center.setNowPlayingInfo_(info)
        center.setPlaybackState_(MP.MPNowPlayingPlaybackStatePlaying if event.get("playing")
                                 else MP.MPNowPlayingPlaybackStatePaused)

    def _art(self, path: str):
        if path != self.artwork[0]:
            image = NSImage.alloc().initWithContentsOfFile_(path) if path else None
            art = None
            if image is not None:
                art = MP.MPMediaItemArtwork.alloc().initWithBoundsSize_requestHandler_(image.size(), lambda _size: image)
            self.artwork = (path, art)
        return self.artwork[1]

    def _buttons(self) -> dict:
        if not self.handlers:
            return {}
        center = MP.MPRemoteCommandCenter.sharedCommandCenter()
        return {"play": center.playCommand(), "pause": center.pauseCommand(),
                "toggle": center.togglePlayPauseCommand(), "next": center.nextTrackCommand(),
                "previous": center.previousTrackCommand(), "seek": center.changePlaybackPositionCommand()}

    def _take_buttons(self):
        self.handlers = [None]  # so _buttons answers
        taken = []
        for command, button in self._buttons().items():
            def pressed(event, command=command):
                shown = self.phones.shown()
                if shown is None:
                    return MP.MPRemoteCommandHandlerStatusNoActionableNowPlayingItem
                if not commands(shown)[command]:  # off, yet it can still be sent
                    return MP.MPRemoteCommandHandlerStatusCommandFailed
                where = float(event.positionTime()) if command == "seek" else 0.0
                later(self.happened, {"on": "media", "id": shown["id"], "command": command, "place": where})
                return MP.MPRemoteCommandHandlerStatusSuccess

            taken.append((button, button.addTargetWithHandler_(pressed)))
        self.handlers = taken

    # ---- The menu bar -------------------------------------------------------------------------

    def _tray(self, more: dict):
        if self.item is None:
            self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
            png = menu_bar_picture()
            image = NSImage.alloc().initWithData_(NSData.dataWithBytes_length_(png, len(png)))
            image.setSize_((18, 18))
            image.setTemplate_(True)  # black or white, as the menu bar is
            self.item.button().setImage_(image)
        words = more.get("words") or "Handset"
        self.item.button().setToolTip_(words)
        self.item.button().setAccessibilityLabel_(words)
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        for entry in more.get("items") or []:
            if not entry:
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            ident, label, ticked = entry
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, b"pressed:", "")
            item.setTarget_(self.target)
            item.setRepresentedObject_(ident)
            item.setState_(1 if ticked else 0)
            menu.addItem_(item)
        self.item.setMenu_(menu)  # a click opens it; "open" is only an item's id here

    # ---- Music and Spotify ----------------------------------------------------------------------

    def _players(self, more: dict):
        wanted = bool(more.get("wanted"))
        news = NSDistributedNotificationCenter.defaultCenter()
        apps = NSWorkspace.sharedWorkspace().notificationCenter()
        if wanted and self.players is None:
            self.players = {}
            for key, (_bundle, _name, said, _length) in PLAYERS.items():
                news.addObserver_selector_name_object_suspensionBehavior_(self.target, key.encode() + b":", said, None,
                                                                          AT_ONCE)
            apps.addObserver_selector_name_object_(self.target, b"quit:", NSWorkspaceDidTerminateApplicationNotification,
                                                   None)
            self._tell_players()
        elif not wanted and self.players is not None:
            self.players = None
            news.removeObserver_(self.target)
            apps.removeObserver_(self.target)

    def _tell_players(self):
        later(self.happened, {"on": "players", "players": list(self.players.values())})

    def _heard_player(self, key: str, info: dict):
        if self.players is None:
            return
        now = announced(key, info)
        if self.players.get(key) != now:
            self.players[key] = now
            self._tell_players()

    def _player_quit(self, bundle: str):
        if self.players is None:
            return
        for key, player in PLAYERS.items():
            if player[0] == bundle and self.players.pop(key, None):
                self._tell_players()

    def _player(self, more: dict):
        key, command = more["id"], more["command"]
        if key not in PLAYERS or command not in ("play", "pause"):
            return
        if not NSRunningApplication.runningApplicationsWithBundleIdentifier_(PLAYERS[key][0]):
            return

        def ask():  # apart: the first time, macOS holds it until the person has answered
            try:
                done = subprocess.run(script(key, command), capture_output=True, timeout=120)
                why = done.stderr.decode(errors="replace").strip() if done.returncode else ""
            except (OSError, subprocess.SubprocessError) as error:
                why = str(error)
            if why:
                self._problem("player", why)

        threading.Thread(target=ask, daemon=True).start()

    # ---- Going ----------------------------------------------------------------------------------

    def _quit(self, _more: dict):
        self.waiting.clear()
        self.shown.clear()
        if self.center:
            self.center.removeAllPendingNotificationRequests()
            self.center.removeAllDeliveredNotifications()
        if self.pictures:
            shutil.rmtree(self.pictures, ignore_errors=True)
            self.pictures = ""
        if self.handlers:
            self.phones = Phones()
            self._show()
            for button, token in self.handlers:
                button.removeTarget_(token)
            self.handlers = []
        if self.item is not None:
            NSStatusBar.systemStatusBar().removeStatusItem_(self.item)
            self.item = None
        self._players({"wanted": False})
