"""What differs from one system to the next, behind one set of names: linux.py, mac.py and
windows.py each give all of them, and everything else in Handset asks here instead of looking at
which system it's on.

  NAME              the system, as people call it
  HAS               what Handset can do here, of the parts not every system has (PARTS)
  DECODERS          GStreamer's video decoders to try, best first, for each codec
  WHOLE_PICTURES    whether decoders are told each packet is one whole picture, in order
  CLIPBOARD_ANYTIME whether a program may set the clipboard while another is in front
  WINDOW_BUTTONS_FIRST
                    whether close, minimize and maximize are at a window's start, close first
  ADB_FROM_GOOGLE   Google's name for this system in its list of tools, where Handset can fetch adb
                    itself (None: adb is a package of the system's)
  DOCK_PINS         whether Handset may keep an app in the dock itself (elsewhere the person does)
  FILES             what the file manager is called
  EXE               how a program's name ends
  config_dir(), data_dir(), cache_dir(), runtime_dir()
                    where a person's settings, data, throwaway files and this session's go
  adb_places()      where adb may be besides the PATH
  SANS              the system's own font, as CSS names it
  desk(w, h)        the part of a monitor of that size windows can have
  settle(shadow)    new windows moved to where all of them shows, where the system doesn't see to it
  file_name(name)   a name from a phone as a file here can have it
  lock(file)        an open file locked for this process alone; False when another has it
  nice()            this process behind the others, for work nobody is waiting on
  show_in_folder(path)
                    the file selected in the file manager; False where that's asked another way
  computer_name()   its name as other devices see it ("": asked another way)
  starts_at_sign_in(), start_at_sign_in(wanted, command)
                    whether Handset starts then (None: an autostart entry says), and `command` to, or not
  usbmuxd(timeout)  a socket to the system's iPhone service, connected (OSError when it isn't there)
  iphones()         whether that service is there, where it's the person who installs it; IPHONES_NEED
                    is what to tell them when it isn't
  shortcut(keys)    a shortcut as people press it here ("<Control>w", as GTK writes them)
  said(keys)        the same as people read it ("Ctrl+W")
  when_told_to_go(heard)  `heard()` once Handset's installer wants its files (Windows')
  missing(words)    what to tell the person when a part Handset needs isn't there (`words` where
                    it's a package of the system's)
  prepare()         once, before anything else

Nothing here needs GTK."""

import sys

# notifications: the phones', on this computer. background: the sync that runs without a window.
# auto_pause: one thing playing at a time. launchers: phone apps among the computer's.
# files_folder: a phone as a folder in the file manager. nearby: AirDrop and Quick Share.
# iphone: iPhones (Handset's helper). bluetooth: phones over Bluetooth. webcam: a phone's camera as one.
PARTS = frozenset({"notifications", "background", "auto_pause", "launchers", "files_folder", "nearby", "iphone",
                   "bluetooth", "webcam"})

if sys.platform == "darwin":
    from .mac import (ADB_FROM_GOOGLE, CLIPBOARD_ANYTIME, DECODERS, DOCK_PINS, EXE, FILES, HAS, IPHONES_NEED, NAME, SANS,
                      WHOLE_PICTURES, WINDOW_BUTTONS_FIRST, adb_places, cache_dir, computer_name, config_dir,
                      data_dir, desk, file_name, iphones, lock, missing, nice, prepare, runtime_dir, said, settle,
                      shortcut, show_in_folder, start_at_sign_in, starts_at_sign_in, usbmuxd, when_told_to_go)
elif sys.platform == "win32":
    from .windows import (ADB_FROM_GOOGLE, CLIPBOARD_ANYTIME, DECODERS, DOCK_PINS, EXE, FILES, HAS, IPHONES_NEED, NAME, SANS,
                          WHOLE_PICTURES, WINDOW_BUTTONS_FIRST, adb_places, cache_dir, computer_name, config_dir,
                          data_dir, desk, file_name, iphones, lock, missing, nice, prepare, runtime_dir, said, settle,
                          shortcut, show_in_folder, start_at_sign_in, starts_at_sign_in, usbmuxd, when_told_to_go)
else:
    from .linux import (ADB_FROM_GOOGLE, CLIPBOARD_ANYTIME, DECODERS, DOCK_PINS, EXE, FILES, HAS, IPHONES_NEED, NAME, SANS,
                        WHOLE_PICTURES, WINDOW_BUTTONS_FIRST, adb_places, cache_dir, computer_name, config_dir,
                        data_dir, desk, file_name, iphones, lock, missing, nice, prepare, runtime_dir, said, settle,
                        shortcut, show_in_folder, start_at_sign_in, starts_at_sign_in, usbmuxd, when_told_to_go)

__all__ = ["ADB_FROM_GOOGLE", "CLIPBOARD_ANYTIME", "DECODERS", "DOCK_PINS", "EXE", "FILES", "HAS", "IPHONES_NEED", "NAME",
           "SANS", "WHOLE_PICTURES", "WINDOW_BUTTONS_FIRST", "adb_places", "cache_dir", "computer_name", "config_dir",
           "data_dir", "desk", "file_name", "iphones", "lock", "missing", "nice", "prepare", "runtime_dir", "said",
           "settle", "shortcut", "show_in_folder", "start_at_sign_in", "starts_at_sign_in", "usbmuxd", "when_told_to_go",
           "PARTS"]
