# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Seunghun Jun
"""Home screens: one list of screens (the row on Home, the Home tab's ▾, View > Home screens, focus mode's ⌂) with the
current one marked everywhere; their keys go there and, pressed again, back to the terminal. The session list is the
same list in the same place on Home and next to the terminals.

Moving between these views never touches a connection: with sessions open (one split, one terminal in a window of its
own), the server sees no new connection or channel, and the terminals, explorers and idle timers stay as they were."""
import os
import shutil
import subprocess
import sys
import time

TESTS = os.path.dirname(os.path.abspath(__file__))
SP = os.path.join(TESTS, ".work", "home_nav")
shutil.rmtree(SP, ignore_errors=True)
os.makedirs(SP)
os.environ["APPDATA"] = os.path.join(SP, "appdata")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
root = os.path.join(SP, "srv")
os.makedirs(os.path.join(root, "home", "tester", "app"))
LOG = os.path.join(SP, "server.log")
sys.path.insert(0, os.path.dirname(TESTS))
sys.path.insert(0, TESTS)

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

app = QApplication([])
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
from _util import stop_server  # noqa: E402
from jeopsokheyou import home as home_mod  # noqa: E402
from jeopsokheyou.config import Session  # noqa: E402
from jeopsokheyou.mainwindow import MainWindow  # noqa: E402


def check(name, ok, extra=""):
    if callable(extra):                  # details computed (and printed) only when the check fails
        extra = "" if ok else extra()
    print(("PASS " if ok else "FAIL ") + name, extra)


def wait(cond, sec=10):
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)
        if cond():
            return True
    return False


def server_events():
    try:
        lines = open(LOG, encoding="utf-8").read().splitlines()
    except OSError:
        return {}
    out = {}
    for line in lines:
        msg = line.split(" ", 1)[1] if " " in line else line
        for key in ("ssh connection", "channel", "sftp session started", "sftp session ended"):
            if msg.startswith(key):
                out[key] = out.get(key, 0) + 1
    return out


KEYS = [k for k, _l, _i in home_mod.PAGES]

srv = subprocess.Popen([sys.executable, os.path.join(TESTS, "fake_server.py"), "2299", root], stdout=subprocess.PIPE,
                       env=dict(os.environ, FAKE_LOG=LOG))
srv.stdout.readline()
try:
    w = MainWindow()
    w.resize(1400, 860)
    w.show()

    # ---- one list of screens, the current one marked everywhere
    check("the Home tab's ▾ lists every Home screen", [a.text() for a in w.home_menu.actions()]
          == [w.home.nav.item(i).text() for i in range(w.home.nav.count())] and len(KEYS) == w.home_menu.actions().__len__())
    for key in KEYS:
        w.goto_home_page(key)
        app.processEvents()
        marked = [k for k, a in w.home_actions.items() if a.isChecked()]
        ok = marked == [key] and w.home.current_key() == key and w.home.nav.currentItem().data(Qt.ItemDataRole.UserRole) == key
        name = w.tabs.tabText(w.tabs.indexOf(w.home))
        ok = ok and name == ("Home" if key == "start" else w.home_actions[key].text())
        check(f"{key}: marked in the menus, selected in the row, named on the Home tab", ok,
              lambda: (marked, w.home.current_key(), name))
    opened = []
    real_exec = w.home_menu.exec
    w.home_menu.exec = lambda *a: opened.append(a)
    w.home_tab_menu_btn.click()
    w.home_menu.exec = real_exec
    check("the Home tab's ▾ opens the list of screens (one arrow, no second one drawn by Qt)",
          len(opened) == 1 and w.home_tab_menu_btn.menu() is None)
    w.home.nav.setCurrentRow(KEYS.index("history"))          # the row on Home: the same mark
    check("picking in the row on Home marks it in the menus too", w.home_actions["history"].isChecked())

    # ---- sessions open: two tabs, one split, one terminal in a window of its own
    s1 = Session(host="127.0.0.1", port=2299, user="tester", name="first")
    s2 = Session(host="127.0.0.1", port=2299, user="tester", name="second")
    w.store.upsert(s1)
    w.store.upsert(s2)
    w.reload_sessions()
    w.open_session(s1, "pw")
    t1 = w.tabs.widget(w.tabs.count() - 1)
    w.open_session(s2, "pw")
    t2 = w.tabs.widget(w.tabs.count() - 1)
    check("connected", wait(lambda: t1.state == "connected" and t2.state == "connected"
                            and t1.explorer.cwd == "/home/tester" and t2.explorer.cwd == "/home/tester", 20))
    w.tabs.setCurrentWidget(t1)
    t1.split_pane(Qt.Orientation.Horizontal)
    check("split", wait(lambda: len(t1.panes) == 2 and all(p.chan is not None for p in t1.panes), 15))
    w.tabs.setCurrentWidget(t2)
    t2.split_pane(Qt.Orientation.Horizontal)
    wait(lambda: len(t2.panes) == 2 and all(p.chan is not None for p in t2.panes), 15)
    t2.float_pane(t2.panes[1], QPoint(300, 200))
    check("a terminal in a window of its own", wait(lambda: bool(t2.pane_windows), 5))
    t1.explorer.navigate("/home/tester/app")
    wait(lambda: t1.explorer.cwd == "/home/tester/app", 10)
    for p in t1.panes + t2.panes:
        p.feed("marker-{}\r\n".format(id(p)).encode())
    wait(lambda: False, 1.5)                 # every connection, shell and SFTP session is open now
    before = {
        "events": server_events(),
        "chans": [(p, p.chan) for p in t1.panes + t2.panes],
        "conns": [(t, t.conn) for t in (t1, t2)],
        "state": [(t, t.state) for t in (t1, t2)],
        "cwd": [(t, t.explorer.cwd) for t in (t1, t2)],
        "idle": [(t, t.last_activity) for t in (t1, t2)],
        "screen": [(p, "\n".join("".join(p.screen.buffer[y][x].data for x in range(p.screen.columns))
                                 for y in range(p.screen.lines))) for p in t1.panes + t2.panes],
        "windows": list(t2.pane_windows),
    }
    check("the server log counts what is open (so 'nothing new' below means something)",
          before["events"].get("ssh connection", 0) >= 2 and before["events"].get("channel", 0) >= 4
          and before["events"].get("sftp session started", 0) >= 2, lambda: before["events"])
    w.tabs.setCurrentWidget(t1)
    dock_x = w.sessions_dock.geometry().x()

    # ---- go round every way to the Home screens and back, a few times
    for _round in range(3):
        for key in KEYS:
            w.goto_home_page(key)                           # menu bar / ▾ / row on Home (the same action)
            app.processEvents()
            w.home_actions[key].trigger()                   # its key again: back to the terminal
            app.processEvents()
        w.toggle_home()                                     # Home key: to Home ...
        app.processEvents()
        check("the session list stays in the same place on Home", w.sessions_dock.isVisible()
              and w.sessions_dock.geometry().x() == dock_x) if _round == 0 else None
        w.toggle_home()                                     # ... and back
        app.processEvents()
        w.home.back_btn.click() if w.home.back_btn.isVisible() else None
        w.toggle_focus_mode(True)
        w.show_home(page="")                                # focus mode's ⌂
        app.processEvents()
        w.back_to_terminal()
        w.toggle_focus_mode(False)
        app.processEvents()
    wait(lambda: False, 1.5)

    check("keys pressed again come back to the terminal (the one used last)", w.tabs.currentWidget() is t1,
          lambda: w.tabs.currentWidget())
    after_events = server_events()
    check("the server saw no new connection, channel or SFTP session",
          after_events == before["events"], lambda: (before["events"], after_events))
    check("every terminal keeps its channel and every tab its connection",
          all(p.chan is c for p, c in before["chans"]) and all(t.conn is c for t, c in before["conns"]))
    check("nothing disconnected or reconnected", all(t.state == s == "connected" for t, s in before["state"])
          and not any(p.disconnected for p, _c in before["chans"]))
    check("the explorers stay where they were", all(t.explorer.cwd == c for t, c in before["cwd"]),
          lambda: [(t.explorer.cwd, c) for t, c in before["cwd"]])
    check("the terminals show what they showed", all(
        "\n".join("".join(p.screen.buffer[y][x].data for x in range(p.screen.columns)) for y in range(p.screen.lines)) == s
        for p, s in before["screen"]))
    check("the terminal in its own window is still there", list(t2.pane_windows) == before["windows"]
          and all(win.isVisible() for win in t2.pane_windows))
    check("the idle timers were not moved by the views", all(t.last_activity == a for t, a in before["idle"]),
          lambda: [(t.last_activity, a) for t, a in before["idle"]])

    # ---- the session list on Home picks what the Hosts screen shows
    w.goto_home_page("hosts")
    w.store.upsert(Session(host="192.0.2.7", user="u", name="grouped", group="Lab"))
    w.reload_sessions()
    g_item = next(w.session_tree.topLevelItem(i) for i in range(w.session_tree.topLevelItemCount())
                  if w.session_tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole + 1) == "Lab")
    w.session_tree.itemClicked.emit(g_item, 0)
    check("a group clicked in the session list opens it on the Hosts screen", wait(lambda: w.home.hosts.group == "Lab", 3),
          lambda: w.home.hosts.group)
    w.settings["confirm_quit"] = False
    w.close()
finally:
    stop_server(srv)
print("DONE")
