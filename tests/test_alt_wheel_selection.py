# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Seunghun Jun
"""A selection and the mouse wheel in a full-screen program (vi, less): the wheel makes the program move its own text,
so the selection must not stay behind on the screen over other text. It is let go (copied first when the mouse is
still held). In the normal screen the wheel scrolls the scrollback and the selection stays with its text."""
import os
import sys

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication, QMouseEvent, QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])
from jeopsokheyou.terminal import TerminalWidget, pick_font  # noqa: E402


def check(name, ok, extra=""):
    if callable(extra):                  # details computed (and printed) only when the check fails
        extra = "" if ok else extra()
    print(("PASS " if ok else "FAIL ") + name, extra)


t = TerminalWidget(pick_font("", 11))
t.resize(800, 400)
t.show()
app.processEvents()
sent = []
t.writer = sent.append


def at(col, row):
    return QPointF(col * t.cw + t.cw / 2, row * t.ch + t.ch / 2)


def mouse(kind, col, row, buttons):
    p = at(col, row)
    app.sendEvent(t, QMouseEvent(kind, p, t.mapToGlobal(p), Qt.MouseButton.LeftButton, buttons,
                                 Qt.KeyboardModifier.NoModifier))


def wheel(dy=-120):
    p = at(5, 5)
    app.sendEvent(t, QWheelEvent(p, t.mapToGlobal(p), QPoint(0, 0), QPoint(0, dy), Qt.MouseButton.NoButton,
                                 Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))


# ---- a full-screen program (alternate screen) with some text
t.feed(b"\x1b[?1049h\x1b[H" + b"".join(f"line {i:02d} of the file\r\n".encode() for i in range(15)))
check("in the alternate screen", t.screen.alt is not None)

# selected, mouse released (already copied), then the wheel
mouse(QEvent.Type.MouseButtonPress, 0, 2, Qt.MouseButton.LeftButton)
mouse(QEvent.Type.MouseMove, 6, 3, Qt.MouseButton.LeftButton)
mouse(QEvent.Type.MouseButtonRelease, 6, 3, Qt.MouseButton.NoButton)
check("a selection was made", t.sel_anchor is not None and t.selected_text().startswith("line 02"),
      lambda: repr(t.selected_text()))
sent.clear()
wheel()
check("the wheel goes to the program (arrow keys)", b"".join(x if isinstance(x, bytes) else x.encode() for x in sent)
      .count(b"B") >= 3, lambda: sent)
check("... and the selection does not stay behind on the screen", t.sel_anchor is None and t.sel_end is None)

# still dragging (mouse held), then the wheel: what was selected is copied, the drag ends
QGuiApplication.clipboard().setText("")
mouse(QEvent.Type.MouseButtonPress, 0, 4, Qt.MouseButton.LeftButton)
mouse(QEvent.Type.MouseMove, 6, 5, Qt.MouseButton.LeftButton)
wheel()
check("dragging when the wheel turns: the selection so far is copied", QGuiApplication.clipboard().text()
      .startswith("line 04"), lambda: repr(QGuiApplication.clipboard().text()))
check("... and let go (the drag ends)", t.sel_anchor is None and not t._selecting)
mouse(QEvent.Type.MouseMove, 8, 7, Qt.MouseButton.LeftButton)
check("moving the mouse afterwards selects nothing new", t.sel_anchor is None)
mouse(QEvent.Type.MouseButtonRelease, 8, 7, Qt.MouseButton.NoButton)

# ---- the normal screen: the wheel scrolls the scrollback and the selection stays with its text
t.feed(b"\x1b[?1049l")
t.feed(b"".join(f"out {i:03d}\r\n".encode() for i in range(80)))
check("back in the normal screen", t.screen.alt is None)
mouse(QEvent.Type.MouseButtonPress, 0, 2, Qt.MouseButton.LeftButton)
mouse(QEvent.Type.MouseMove, 6, 2, Qt.MouseButton.LeftButton)
mouse(QEvent.Type.MouseButtonRelease, 6, 2, Qt.MouseButton.NoButton)
before = t.selected_text()
wheel(120)                                    # scroll back up
check("normal screen: the wheel scrolls back, the selection keeps its text", t.scroll_offset > 0
      and t.sel_anchor is not None and t.selected_text() == before, lambda: (t.scroll_offset, before, t.selected_text()))
print("DONE")
