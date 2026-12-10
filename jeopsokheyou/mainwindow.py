# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Seunghun Jun
"""Main window: session list + tabs + split terminals + SFTP explorer."""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QGuiApplication, QKeySequence, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QDockWidget, QFontDialog, QFrame, QHBoxLayout, QLabel, QInputDialog, QLineEdit,
                               QToolTip,
                               QMainWindow, QMenu, QMessageBox, QPushButton, QSizePolicy, QSplitter,
                               QToolBar, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

from . import config, icons, paths, theme
from .config import Session, SessionStore
from .dialogs import SessionDialog
from .explorer import SftpExplorer, cleanup_temp, sh_quote
from .i18n import tr
from .ssh import ConnectWorker, ShellReader, SshConnection
from .terminal import TerminalWidget, pick_font
from . import __version__, applog, detach, diskui, shortcuts, diskusage, forwarding, library, sshconfig, vault, vaultui
from .home import HomeTab, SnippetPicker, add_edit_button
from .tunnels import (TunnelManager, ask_trust_host, error_text, import_mobaxterm_tunnels,
                      jump_credentials)

log = applog.get("session")
# the toolbar inside the menu bar's row: no frame or padding of its own (the row stays low)
CORNER_TOOLBAR = "QToolBar { background: transparent; border: none; padding: 0px; }"

# Hook the shell (bash/zsh) so the terminal reports its current folder via OSC 7 on every cd.
# The final printf doubles as the "injection done" marker and the initial location report.
FOLLOW_CMD = (
    " if [ -n \"$ZSH_VERSION\" ]; then _mt_osc7(){ printf '\\033]7;%s\\007' \"$PWD\"; };"
    " precmd_functions+=(_mt_osc7); elif [ -n \"$BASH_VERSION\" ]; then"
    " PROMPT_COMMAND='printf \"\\033]7;%s\\007\" \"$PWD\"'\"${PROMPT_COMMAND:+; $PROMPT_COMMAND}\"; fi;"
    " printf '\\033]7;%s\\007' \"$PWD\"\r"
)
OSC7_MARK = "\x1b]7;"


class TerminalPane(TerminalWidget):
    """Terminal bound to a single shell channel."""
    # The app's own commands (folder hook, cd) are hidden by holding back their echo and erasing it. Not where a
    # console host keeps its own copy of the screen (ConPTY on Windows): it would draw later input in the wrong place.
    hide_echo = True
    closed = Signal(object)
    focused = Signal(object)
    close_requested = Signal(object)

    def __init__(self, font, settings, session: Session, parent=None):
        super().__init__(font, settings.get("scrollback", 5000), session.encoding, parent)
        self.screen.reflow = bool(settings.get("terminal_reflow", True))
        scheme = (settings.get("color_schemes") or {}).get(settings.get("terminal_scheme", ""))
        if scheme:
            self.apply_scheme(scheme)
        self.settings = settings
        self.apply_highlights(settings)
        self.session = session
        self.chan = None
        self.reader = None
        # Location-sync hook injection state
        self._inject_state = "off"   # off | waiting | injecting | done
        # Whether we are hiding the echo of commands typed by the app (hook injection, sync cd): None | "inject" | "cd"
        self._hiding: str | None = None
        self._pending_cd: str | None = None
        self._late_cd: tuple[str, float] | None = None   # explorer move waiting for a slow shell's first prompt
        self._swallow = b""
        self._swallow_since = 0.0
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(350)
        self._settle.timeout.connect(self._inject)
        self._swallow_timeout = QTimer(self)
        self._swallow_timeout.setSingleShot(True)
        self._swallow_timeout.setInterval(2000)
        self._swallow_timeout.timeout.connect(self._flush_swallow)
        # Title bar (drag to move, ✕ to close) lives in the frame around the pane
        self.owner_tab = None
        self.frame = detach.PaneFrame(self, bool(settings.get("pane_title_bar", True)))
        self.close_btn = self.frame.bar.close_btn
        self._drop_zone: str | None = None
        self.setAcceptDrops(True)

    def start(self, conn: SshConnection) -> None:
        self.disconnected = False
        self._hiding = self._pending_cd = None
        self.cwd, self.at_prompt, self.input_dirty = "", False, False
        self.chan = conn.open_shell(self.screen.columns, self.screen.lines)
        self.writer = self.chan.sendall
        self.on_resize = self._resize_pty
        self.reader = ShellReader(self.chan)
        self.reader.data.connect(self._on_data)
        self.reader.closed.connect(self._on_closed)
        self.reader.start()
        if self.session.follow_cwd:
            self._inject_state = "waiting"
            self._settle.start(3000)  # Inject after 3 s even if there is no output
        if self.settings.get("log_sessions") and self.logger is None:
            self.start_log()

    # ------------------------------------------------------------ keyword highlighting / session log
    def apply_highlights(self, settings) -> None:
        from .highlights import DEFAULT_RULES, compile_rules
        on = settings.get("highlight_enabled", True)
        self.highlight_rules = compile_rules(settings.get("highlight_rules", DEFAULT_RULES)) if on else []
        self.update()

    def start_log(self) -> str:
        from . import sessionlog
        if self.logger is not None:
            return str(self.logger.path)
        base = self.settings.get("log_dir") or str(sessionlog.default_dir())
        n = 1
        tab = self.parent()
        while tab is not None and not hasattr(tab, "panes"):
            tab = tab.parent()
        if tab is not None and self in tab.panes:
            n = tab.panes.index(self) + 1
        try:
            self.logger = sessionlog.SessionLog(sessionlog.log_path(base, self.session.title(), n),
                                                bool(self.settings.get("log_timestamps", True)))
        except OSError as e:
            self.write_local("\x1b[33m" + tr("Cannot write the session log: {error}", error=e) + "\x1b[0m\r\n")
            return ""
        self.write_local("\x1b[90m" + tr("Logging to {path}", path=self.logger.path) + "\x1b[0m\r\n")
        return str(self.logger.path)

    def stop_log(self) -> None:
        if self.logger is not None:
            path = self.logger.path
            self.logger.close()
            self.logger = None
            self.write_local("\x1b[90m" + tr("Logging stopped ({path})", path=path) + "\x1b[0m\r\n")

    def _resize_pty(self, cols, rows):
        if self.chan and not self.chan.closed:
            try:
                self.chan.resize_pty(width=cols, height=rows)
            except Exception:
                pass

    def _on_data(self, data: bytes):
        if self._inject_state == "waiting":
            self._settle.start(350)  # Inject once the login banner/prompt output settles
        if not self._hiding:
            self.feed(data)
            return
        if not self.hide_echo:
            # show everything as it comes; only watch for the folder report that ends the app's command
            self._swallow = (self._swallow + data)[-4096:]
            if OSC7_MARK not in self._swallow.decode(self.encoding, errors="replace"):
                self._swallow_timeout.start()
                self.feed(data)
                return
            kind, self._hiding = self._hiding, None
            self._swallow_timeout.stop()
            self._swallow = b""
            if kind == "inject":
                self._inject_state = "done"
            self.feed(data)
            if self._pending_cd:
                path, self._pending_cd = self._pending_cd, None
                self.sync_cd(path)
            return
        self._swallow += data
        if len(self._swallow) > 65536 or time.monotonic() - self._swallow_since > 10:
            self._flush_swallow()   # Safety net: if the marker never arrives, show the output as is
            return
        self._swallow_timeout.start()  # Keep extending while echo keeps arriving
        text = self._swallow.decode(self.encoding, errors="replace")
        i = text.find(OSC7_MARK)
        if i < 0:
            return
        kind, self._hiding = self._hiding, None
        self._swallow_timeout.stop()
        self._swallow = b""
        if kind == "cd" and "cd:" in text[:i]:
            # If cd failed (permission denied etc.), show the output instead of hiding it
            self.feed(text.encode(self.encoding, errors="replace"))
        else:
            # Hide the command echo and draw the new prompt where the old one was erased
            if kind == "cd":
                self._erase_prompt()
            else:
                self.write_local("\r\x1b[K")
            self.feed(text[i:].encode(self.encoding, errors="replace"))
        if kind == "inject":
            self._inject_state = "done"
        if self._pending_cd:
            path, self._pending_cd = self._pending_cd, None
            self.sync_cd(path)

    def _erase_prompt(self):
        s = self.screen
        up = (s.sb_total + s.cursor.y) - self.prompt_start
        self.write_local("\r" + (f"\x1b[{up}A" if up > 0 else "") + "\x1b[J")

    def _hide_and_send(self, kind: str, cmd: str) -> None:
        self._hiding = kind
        self._swallow = b""
        self._swallow_since = time.monotonic()
        self._swallow_timeout.start()
        try:
            self.chan.sendall(cmd.encode(self.encoding, errors="replace"))
        except Exception:
            self._flush_swallow()

    def _inject(self):
        if self._inject_state != "waiting" or not self.chan:
            return
        self._inject_state = "injecting"
        self._hide_and_send("inject", FOLLOW_CMD)

    def _flush_swallow(self):
        if not self._hiding:
            return
        if self._hiding == "inject":
            self._inject_state = "done"
            if self._pending_cd:
                # the shell is slow to start: keep the explorer's move for its first prompt, or that prompt
                # would pull the explorer back to the shell's starting folder
                self._late_cd = (self._pending_cd, time.monotonic())
        elif self._hiding == "cd":
            # the shell is slow to answer our cd: the folder the explorer is going to (the queued one, else the
            # one sent) waits for the next prompt, so that late prompt can't pull the explorer back
            target = self._pending_cd or getattr(self, "_cd_sent", None)
            if target:
                self._late_cd = (target, time.monotonic())
        self._hiding = None
        self._pending_cd = None
        data, self._swallow = self._swallow, b""
        if data and self.hide_echo:            # (otherwise it was shown already)
            self.feed(data)

    def _on_osc7(self, path: str) -> None:
        late, self._late_cd = self._late_cd, None
        if late is not None and time.monotonic() - late[1] < 30:
            self._pending_cd = late[0]       # the explorer does not follow this report: it is moving on
        super()._on_osc7(path)
        if late is not None and self._pending_cd == late[0] and not self._hiding:
            self._pending_cd = None
            self.sync_cd(late[0])

    def sync_cd(self, path: str) -> str:
        """Quietly cd the terminal to the explorer location. Result: sent|queued|same|busy|typing|unsupported|offline"""
        if self._late_cd is not None:
            if time.monotonic() - self._late_cd[1] < 30:
                self._late_cd = (path, self._late_cd[1])   # a newer move replaces the one still waiting
                return "queued"
            self._late_cd = None
        if not self.chan or self.disconnected:
            return "offline"
        if self._hiding or self._inject_state in ("waiting", "injecting"):
            self._pending_cd = path   # Continue once the previous job finishes (even back to where it is now)
            return "queued"
        if path == self.cwd:
            self._pending_cd = None
            return "same"
        if self._inject_state != "done" or not self.cwd:
            return "unsupported"      # Shell does not send OSC 7 (not bash/zsh)
        if self.screen.alt is not None or not self.at_prompt:
            return "busy"             # vim, tail -f, etc. running
        if self.input_dirty:
            return "typing"           # Don't clobber a command being typed
        line = self.cd_command(path)
        if line is None:
            return "unsupported"
        self.at_prompt = False
        self._cd_sent = path
        self._cd_expect = (path, time.monotonic())    # the answer to this cd reports this folder
        self._hide_and_send("cd", line)
        return "sent"

    def cd_command(self, path: str) -> str | None:
        """The (hidden) command that moves this shell to ``path``."""
        return f" cd -- {sh_quote(path)}\r"

    def shown_cwd(self) -> str:
        return self.cwd

    def _on_closed(self):
        self.disconnected = True
        self.closed.emit(self)

    def close_channel(self):
        if self.logger is not None:
            self.logger.close()
            self.logger = None
        if self.chan:
            try:
                self.chan.close()
            except Exception:
                pass
        if self.reader:
            self.reader.wait(1000)

    def focusInEvent(self, e):
        self.focused.emit(self)
        super().focusInEvent(e)


    # -- docking a dragged pane onto this one
    def _accepts(self, e) -> bool:
        p = detach.dragging["pane"]
        return (e.mimeData().hasFormat(detach.MIME_PANE) and p is not None and p is not self
                and self.owner_tab is not None and getattr(p, "owner_tab", None) is self.owner_tab)

    def dragEnterEvent(self, e):
        if self._accepts(e):
            e.setDropAction(Qt.DropAction.MoveAction)
            e.accept()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        if not self._accepts(e):
            e.ignore()
            return
        zone = detach.drop_zone(self.size(), e.position().toPoint())
        if zone != self._drop_zone:
            self._drop_zone = zone
            self.update()
        e.setDropAction(Qt.DropAction.MoveAction)
        e.accept()

    def dragLeaveEvent(self, e):
        self._drop_zone = None
        self.update()
        super().dragLeaveEvent(e)

    def dropEvent(self, e):
        p, zone = detach.dragging["pane"], self._drop_zone or "right"
        self._drop_zone = None
        self.update()
        if not self._accepts(e):
            e.ignore()
            return
        e.setDropAction(Qt.DropAction.MoveAction)
        e.accept()
        QTimer.singleShot(0, lambda: self.owner_tab.dock_pane(p, self, zone))

    def paintEvent(self, e):
        super().paintEvent(e)
        if self._drop_zone:
            r = self.rect()
            w, h = r.width() // 2, r.height() // 2
            area = {"left": QRect(0, 0, w, r.height()), "right": QRect(w, 0, r.width() - w, r.height()),
                    "top": QRect(0, 0, r.width(), h), "bottom": QRect(0, h, r.width(), r.height() - h)}[self._drop_zone]
            p = QPainter(self)
            accent = QColor(theme.current().accent)
            fill = QColor(accent)
            fill.setAlpha(60)
            p.fillRect(area, fill)
            p.setPen(QPen(accent, 2))
            p.drawRect(area.adjusted(1, 1, -2, -2))
            p.end()


class SessionTab(QWidget):
    title_changed = Signal(object, str)

    def __init__(self, session: Session, main: "MainWindow", password: str = "", passphrase: str = ""):
        super().__init__()
        self.session = session
        self.main = main
        self.password = password or session.password
        self.passphrase = passphrase or session.passphrase
        self.conn: SshConnection | None = None
        self.worker: ConnectWorker | None = None
        self.panes: list[TerminalPane] = []
        self.active: TerminalPane | None = None
        self.state = "idle"
        self.last_activity = time.monotonic()
        self._close_reason = ""
        self.forward_runners: list[forwarding.ForwardRunner] = []
        self._jump_cache: dict = {}
        self.pane_windows: list = []          # windows holding panes torn off this tab
        self.maximized = None                 # pane filling the tab (title bar double-click)
        self.empty_card = None                # shown when every terminal of this tab is in another window

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        # Idle auto-disconnect warning banner
        self.idle_banner = QFrame()
        self.idle_banner.setObjectName("IdleBanner")
        bl = QHBoxLayout(self.idle_banner)
        bl.setContentsMargins(14, 6, 8, 6)
        self.idle_label = QLabel()
        keep = QPushButton(tr("Stay connected"))
        keep.setDefault(True)
        keep.clicked.connect(self.touch)
        bl.addWidget(self.idle_label, 1)
        bl.addWidget(keep)
        self.idle_banner.hide()
        lay.addWidget(self.idle_banner)
        # Low disk space banner (only when a disk is below the user's warning level)
        self.disk_banner = QFrame()
        self.disk_banner.setObjectName("DiskBanner")
        self.disk_banner.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        dl = QHBoxLayout(self.disk_banner)
        dl.setContentsMargins(14, 5, 6, 5)
        self.disk_label = QLabel()
        self.disk_label.setObjectName("DiskBannerText")
        disk_more = QPushButton(tr("Details"))
        disk_more.setObjectName("DiskBannerButton")
        disk_more.clicked.connect(lambda: self.explorer.show_disk_card())
        disk_close = QToolButton()
        disk_close.setAutoRaise(True)
        disk_close.setToolTip(tr("Hide until the next connection"))
        icons.bind(disk_close, "close")
        disk_close.clicked.connect(self._dismiss_disk_banner)
        dl.addWidget(self.disk_label, 1)
        dl.addWidget(disk_more)
        dl.addWidget(disk_close)
        self.disk_banner.hide()
        self._disk_dismissed = False
        lay.addWidget(self.disk_banner)
        self.idle_timer = QTimer(self)
        self.idle_timer.setInterval(1000)
        self.idle_timer.timeout.connect(self._check_idle)
        self.idle_timer.start()
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.explorer = SftpExplorer(session.id, main.settings)
        self.explorer.follow_chk.setChecked(session.follow_cwd)
        self.explorer.cd_requested.connect(self._cd)
        self.explorer.navigated.connect(self._sync_terminal)
        self.explorer.connect_as_requested.connect(main.open_quick)
        self.explorer.disk_name = session.name
        self.explorer.disk_updated.connect(lambda _s: self.update_disk_banner())
        self.term_split = QSplitter(Qt.Orientation.Horizontal)
        self.term_split.is_root = True
        self.split.addWidget(self.explorer)
        self.split.addWidget(self.term_split)
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([440, 820])
        # Dragging the divider stops at each side's minimum width instead of folding a pane away
        # (the explorer is hidden with View > Show/hide SFTP explorer, Ctrl+Shift+B).
        self.split.setCollapsible(0, False)
        self.split.setCollapsible(1, False)
        self.explorer_strip = detach.explorer_strip(lambda: self.main.toggle_explorer())
        self.explorer.visibility_set.connect(lambda shown: self.explorer_strip.setVisible(not shown))
        self.explorer.hide_requested.connect(lambda: self.main.toggle_explorer())
        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        rl.addWidget(self.explorer_strip)
        rl.addWidget(self.split, 1)
        lay.addWidget(row, 1)                  # the terminals take the room; banners above only their own height
        self._add_pane()

    # ------------------------------------------------------------ pane
    def _new_pane(self) -> TerminalPane:
        return TerminalPane(self.main.term_font, self.main.settings, self.session)

    def _add_pane(self, orientation=None) -> TerminalPane:
        pane = self._new_pane()
        pane.closed.connect(self._pane_closed)
        pane.focused.connect(self._pane_focused)
        pane.close_requested.connect(self.close_terminal)
        pane.cwd_changed.connect(lambda path, p=pane: self._pane_cwd(p, path))
        pane.reconnect_requested.connect(self.connect)
        pane.font_zoom.connect(self.main.zoom_font)
        pane.title_changed.connect(lambda t: self.title_changed.emit(self, t))
        pane.cwd_changed.connect(lambda _p, p=pane: self._update_bar(p))
        pane.owner_tab = self
        self.restore_layout()
        if orientation is not None and self.active is not None:
            parent = self.active.frame.parentWidget()
            if isinstance(parent, QSplitter):
                if parent.count() == 1:
                    parent.setOrientation(orientation)
                    parent.addWidget(pane.frame)
                elif parent.orientation() == orientation:
                    parent.insertWidget(parent.indexOf(self.active.frame) + 1, pane.frame)
                else:
                    # Different orientation: nest a new splitter in the current pane's place
                    idx = parent.indexOf(self.active.frame)
                    sizes = parent.sizes()
                    sub = QSplitter(orientation)
                    parent.insertWidget(idx, sub)
                    sub.addWidget(self.active.frame)
                    sub.addWidget(pane.frame)
                    parent.setSizes(sizes)
                self._equalize(pane.frame.parentWidget())
        else:
            self._hide_empty_card()
            self.term_split.addWidget(pane.frame)
        self.panes.append(pane)
        self.active = pane
        self._update_close_buttons()
        self._update_bar(pane)
        return pane

    # ------------------------------------------------------------ title bars, full-tab view, empty area
    def _update_bar(self, pane):
        cwd = pane.shown_cwd() or ""
        pane.frame.bar.set_title(self.session.title() + (f"  ·  {cwd}" if cwd else ""))
        win = pane.window()
        if isinstance(win, detach.PaneWindow):
            win.retitle()
        for p in self.panes:
            p.frame.bar.set_active(p is self.active)

    def toggle_maximize(self, pane):
        """Title bar double-click: this terminal fills the tab; again to bring the others back."""
        if self.maximized is not None:
            self.restore_layout()
            return
        if not self.term_split.isAncestorOf(pane.frame):
            return
        self.maximized = pane

        def apply(w):
            for i in range(w.count()):
                c = w.widget(i)
                if c is pane.frame:
                    c.show()
                elif isinstance(c, QSplitter):
                    c.setVisible(c.isAncestorOf(pane.frame))
                    apply(c)
                else:
                    c.hide()
        apply(self.term_split)
        pane.setFocus()

    def restore_layout(self):
        if self.maximized is None:
            return
        self.maximized = None

        def apply(w):
            for i in range(w.count()):
                c = w.widget(i)
                c.show()
                if isinstance(c, QSplitter):
                    apply(c)
        apply(self.term_split)
        if self.empty_card is not None and self.term_split.indexOf(self.empty_card) < 0:
            self.empty_card.hide()

    def _terminals_here(self) -> list:
        return [p for p in self.panes if self.term_split.isAncestorOf(p)]

    def _show_empty_card(self):
        if self.empty_card is None:
            self.empty_card = detach.EmptyTerminalCard(self)
        if self.term_split.indexOf(self.empty_card) < 0:
            self.term_split.addWidget(self.empty_card)
        self.empty_card.show()
        self._title()

    def _hide_empty_card(self):
        if self.empty_card is not None and self.term_split.indexOf(self.empty_card) >= 0:
            self.empty_card.hide()
            self.empty_card.setParent(None)
            self._title()

    def _sync_empty_card(self):
        if self._terminals_here():
            self._hide_empty_card()
        elif self.panes:
            self._show_empty_card()

    def new_terminal_here(self):
        self.active = None
        pane = self._add_pane()
        if self.state == "connected":
            try:
                pane.start(self.conn)
            except Exception as e:
                pane.write_local("\x1b[31m" + tr("Cannot open shell: {error}", error=e) + "\x1b[0m\n")
        pane.setFocus()

    @staticmethod
    def _equalize(sp: QSplitter):
        n = sp.count()
        total = sum(sp.sizes()) or 1000
        sp.setSizes([total // n] * n)

    def split_pane(self, orientation):
        if self.state != "connected":
            return
        pane = self._add_pane(orientation)
        try:
            pane.start(self.conn)
        except Exception as e:
            pane.write_local("\x1b[31m" + tr("Cannot open shell: {error}", error=e) + "\x1b[0m\n")
        pane.setFocus()

    def _explorer_for(self, pane):
        """A terminal in a window of its own goes with that window's explorer, the others with the tab's."""
        win = pane.window() if pane is not None else None
        if isinstance(win, detach.PaneWindow):
            return win.explorer
        return self.explorer

    def _terminal_for(self, explorer):
        """The terminal an explorer moves (and follows): the one last used next to it."""
        if explorer is not self.explorer:
            win = explorer.window()
            panes = win.panes() if isinstance(win, detach.PaneWindow) else []
            return win.active_pane if win.active_pane in panes else (panes[0] if panes else None)
        if self.active is not None and self._explorer_for(self.active) is self.explorer:
            return self.active
        here = [p for p in self.panes if self._explorer_for(p) is self.explorer]
        last = getattr(self, "_tab_pane", None)
        return last if last in here else (here[0] if here else None)

    def _pane_focused(self, pane):
        self.active = pane
        for p in self.panes:
            p.frame.bar.set_active(p is pane)
        ex = self._explorer_for(pane)
        if ex is self.explorer:
            before = getattr(self, "_tab_pane", None)
            self._tab_pane = pane
        else:
            before = pane.window().active_pane
            pane.window().active_pane = pane
        if before is pane:
            return      # the same terminal again (back from another program or tab): the explorer stays where it is
        # In split view, clicking another terminal moves the explorer to that terminal's location — not while
        # this terminal is still on its way to where the explorer just went (its location is out of date)
        catching_up = (pane._pending_cd or pane._hiding == "cd" or pane._late_cd is not None
                       or getattr(pane, "_cd_expect", None) is not None)
        if pane.cwd and not catching_up:
            ex.follow(pane.cwd, from_terminal=False)

    def _pane_cwd(self, pane, path: str):
        # While the explorer's next folder is still queued for this terminal, this report is the terminal
        # catching up with an earlier one: following it would pull the explorer back. The same goes for a
        # report that arrives while the app's own cd is still on its way (its answer is read after that).
        ex = self._explorer_for(pane)
        expect = getattr(pane, "_cd_expect", None)
        if expect is not None:
            if path == expect[0]:
                pane._cd_expect = None
                return              # the answer to the explorer's own cd: it only confirms; the explorer may have moved on
            if time.monotonic() - expect[1] <= 5:
                return              # an earlier report arriving late: not where it is going
            pane._cd_expect = None  # long gone (the cd failed): follow the terminal again
        if pane is self._terminal_for(ex) and not pane._pending_cd and not pane._hiding:
            ex.follow(path)

    SYNC_MSG = {
        "busy": "A command is running in the terminal, so the terminal location was left unchanged",
        "typing": "A command is being typed in the terminal, so the terminal location was left unchanged",
        "unsupported": "This shell does not support location sync (bash/zsh required) — use the 'Move the terminal to this folder' button",
        "remote": "The terminal is connected to another computer, so its location was left unchanged",
    }

    def _sync_terminal(self, path: str, explorer=None):
        """When the user moves to another folder in the explorer, move the terminal there too."""
        explorer = explorer or self.explorer
        pane = self._terminal_for(explorer)
        if not explorer.follow_chk.isChecked() or not pane:
            return
        msg = self.SYNC_MSG.get(pane.sync_cd(path))
        if msg:
            explorer.keep_info(tr(msg))     # stays readable (the listing that follows would replace it at once)

    # ------------------------------------------------------------ moving panes (drag the grip)
    def _take_out(self, pane: TerminalPane) -> None:
        """Lift a pane out of where it sits (a splitter here or in a pane window); the shell keeps running."""
        self.restore_layout()
        parent = pane.frame.parentWidget()
        pane.frame.setParent(None)
        while isinstance(parent, QSplitter) and not getattr(parent, "is_root", False) and parent.count() == 0:
            gp = parent.parentWidget()
            parent.setParent(None)
            parent.deleteLater()
            parent = gp
        self._close_empty_windows()

    def _close_empty_windows(self):
        for win in list(self.pane_windows):
            if win.split.count() == 0:
                win.close_quietly()

    def drag_pane(self, pane: TerminalPane) -> None:
        detach.start_pane_drag(self, pane)

    def float_pane(self, pane: TerminalPane, pos) -> None:
        if pane.window() is not self.window() and len([p for p in self.panes if p.window() is pane.window()]) == 1:
            pane.window().move(pos - QPoint(40, 16))          # already alone in its own window: just move it
            return
        size = pane.frame.size()
        self._take_out(pane)
        win = detach.PaneWindow(self)
        self.pane_windows.append(win)
        win.split.addWidget(pane.frame)
        pane.frame.bar.hide()                                 # its window title says what it is
        pane.frame.show()
        win.active_pane = pane
        win.start_explorer()
        win.retitle()
        self._sync_empty_card()
        win.resize(max(520, size.width()), max(320, size.height()))
        win.move(pos - QPoint(40, 16))
        win.show()
        win.raise_()
        win.activateWindow()
        self.active = pane
        pane.setFocus()
        self._update_close_buttons()

    def dock_pane(self, pane: TerminalPane, target: TerminalPane, zone: str) -> None:
        """Put ``pane`` on the ``zone`` side (left/right/top/bottom) of ``target``."""
        if pane is target or pane not in self.panes or target not in self.panes:
            return
        self._take_out(pane)
        sp = target.frame.parentWidget()
        if not isinstance(sp, QSplitter):
            return
        orientation = Qt.Orientation.Horizontal if zone in ("left", "right") else Qt.Orientation.Vertical
        after = zone in ("right", "bottom")
        idx = sp.indexOf(target.frame)
        if sp.count() == 1:
            sp.setOrientation(orientation)
        if sp.orientation() == orientation:
            sp.insertWidget(idx + (1 if after else 0), pane.frame)
            self._equalize(sp)
        else:
            sizes = sp.sizes()
            sub = QSplitter(orientation)
            sp.insertWidget(idx, sub)
            sub.addWidget(target.frame)
            sub.insertWidget(1 if after else 0, pane.frame)
            sp.setSizes(sizes)
            self._equalize(sub)
        pane.frame.bar.setVisible(bool(self.main.settings.get("pane_title_bar", True)))
        pane.frame.show()
        self._close_empty_windows()
        self._sync_empty_card()
        self.active = pane
        pane.setFocus()
        self._update_close_buttons()

    def dock_pane_back(self, pane: TerminalPane) -> None:
        """A pane window was closed: its panes come back to the right of this tab's terminals."""
        self.restore_layout()
        self._hide_empty_card()
        self._take_out(pane)
        if self.term_split.count() == 1 and self.term_split.orientation() != Qt.Orientation.Horizontal:
            self.term_split.setOrientation(Qt.Orientation.Horizontal)
        self.term_split.addWidget(pane.frame)
        self._equalize(self.term_split)
        pane.frame.bar.setVisible(bool(self.main.settings.get("pane_title_bar", True)))
        pane.frame.show()
        self.active = pane
        pane.setFocus()
        self._update_close_buttons()

    def _remove_pane(self, pane: TerminalPane):
        if self.maximized is pane:
            self.restore_layout()
        self.panes.remove(pane)
        parent = pane.frame.parentWidget()
        pane.frame.setParent(None)
        pane.frame.deleteLater()
        # Clean up nested splitters left empty
        while isinstance(parent, QSplitter) and not getattr(parent, "is_root", False) and parent.count() == 0:
            gp = parent.parentWidget()
            parent.setParent(None)
            parent.deleteLater()
            parent = gp
        self._close_empty_windows()
        self._sync_empty_card()
        self.active = self.panes[-1]
        self.active.setFocus()
        self._update_close_buttons()

    def close_terminal(self, pane: TerminalPane) -> None:
        """✕ on a title bar or closing a terminal's own window: end that shell; the last one ends the session."""
        if pane not in self.panes:
            return
        if not self.close_pane(pane):
            self.main.close_session_tab(self)

    def close_pane(self, pane: TerminalPane | None = None) -> bool:
        """Close one split pane. Returns False for the last pane (the caller decides whether to close the tab)."""
        pane = pane or self.active
        if pane is None or pane not in self.panes or len(self.panes) <= 1:
            return False
        pane.closed.disconnect(self._pane_closed)
        pane.close_channel()
        self._remove_pane(pane)
        return True

    def _update_close_buttons(self):
        for p in self.panes:
            p.close_btn.setVisible(True)
            p.frame.bar.set_active(p is self.active)
            p.frame.bar.focus_btn.setVisible(self.main.focus_mode)    # a terminal added in focus mode too
            p.frame.bar.setFixedHeight(detach.BAR_HEIGHT_FOCUS if self.main.focus_mode else detach.BAR_HEIGHT)
        self.main.refresh_focus_chips()          # the top-left terminal may have changed

    def _pane_closed(self, pane: TerminalPane):
        if pane not in self.panes:
            return
        if len(self.panes) > 1:
            self._remove_pane(pane)
            return
        # Last shell closed -> treat as disconnected
        self.state = "closed"
        log.info("disconnected: %s%s", self._who(), " (idle)" if self._close_reason == "idle" else "")
        self._title()
        self.idle_banner.hide()
        if self._close_reason == "idle":
            mins = self.idle_limit() // 60
            pane.write_local("\n\x1b[33m[" + tr("Disconnected automatically after {mins} min of inactivity. "
                                                   "Press Enter or R to reconnect", mins=mins) + "]\x1b[0m\n")
        else:
            pane.write_local("\n\x1b[33m[" + tr("Connection closed. Press Enter or R to reconnect") + "]\x1b[0m\n")
        self._close_reason = ""
        self.explorer.detach()
        self.explorer.info.setText(tr("Disconnected"))
        for win in self.pane_windows:
            win.explorer.detach()
            win.explorer.info.setText(tr("Disconnected"))
        self._stop_forwards()
        if self.conn:
            self.conn.close()

    # ------------------------------------------------------------ low disk space banner
    def update_disk_banner(self):
        s = self.explorer.disk_summary
        settings = self.main.settings
        worst = s.worst() if s is not None else None
        if (worst is None or self._disk_dismissed or not settings.get("disk_show", True)
                or not settings.get("disk_banner", True)):
            self.disk_banner.hide()
            return
        warn, crit = diskui.thresholds(settings)
        lv = diskusage.level(worst.free_pct, warn, crit)
        if lv == "ok":
            self.disk_banner.hide()
            return
        low = [d for d in s.measured if diskusage.level(d.free_pct, warn, crit) != "ok"]
        text = tr("Low disk space · {mount} has {pct} free ({free})", mount=worst.mount,
                  pct=diskui.pct_text(worst.free_pct), free=diskui.size_text(worst.avail))
        if len(low) > 1:
            text += "  " + tr("(+{n} more)", n=len(low) - 1)
        self.disk_label.setText(text)
        self.disk_banner.setProperty("level", lv)
        self.disk_banner.style().unpolish(self.disk_banner)
        self.disk_banner.style().polish(self.disk_banner)
        for w in self.disk_banner.findChildren(QWidget):
            w.style().unpolish(w)
            w.style().polish(w)
        self.disk_banner.show()

    def _dismiss_disk_banner(self):
        self._disk_dismissed = True
        self.disk_banner.hide()

    def _cd(self, path: str, explorer=None):
        pane = self._terminal_for(explorer or self.explorer)
        line = pane.cd_command(path) if pane else None
        if pane and not pane.disconnected and line:
            pane.send_text(line)
            pane.setFocus()

    # ------------------------------------------------------------ connection
    def _title(self):
        prefix = {"connecting": "⏳ ", "closed": "✕ ", "failed": "✕ "}.get(self.state, "")
        if not prefix and self.empty_card is not None and self.term_split.indexOf(self.empty_card) >= 0:
            prefix = "⧉ "                                  # its terminals are in other windows
        self.title_changed.emit(self, prefix + self.session.title())

    def connect(self):
        if self.state == "connecting":
            return
        s = self.session
        if not s.user:                               # who first, then the password for that user
            user, ok = QInputDialog.getText(self, tr("User"), tr("Login user for {host}:", host=s.host))
            if not ok or not user.strip():
                self.state = "failed"
                self._title()
                return
            s.user = user.strip()
        if s.auth == "password" and not self.password:
            from .dialogs import ask_password_saving
            pw = ask_password_saving(self, tr("Password for {target}:", target=f"{s.user}@{s.host}"), s,
                                     self.main.store if self.main.store.get(s.id) else None)
            if pw is None:
                self.state = "failed"
                self._title()
                return
            self.password = pw
        jumps = jump_credentials(self, self.main.store, s, self._jump_cache)
        if jumps is None:
            self.state = "failed"
            self._title()
            return
        self.state = "connecting"
        self._title()
        pane = self.panes[0]
        via = " → ".join(j.title() for j, _pw, _pp in jumps)
        pane.write_local("\x1b[90m" + tr("Connecting to {target}…", target=f"{s.user}@{s.host}:{s.port}")
                         + (" (" + tr("via {hosts}", hosts=via) + ")" if via else "") + "\x1b[0m\n")
        self.conn = SshConnection(s, self.password, self.passphrase, jumps)
        self.worker = ConnectWorker(self.conn)
        self.worker.ok.connect(self._on_ok)
        self.worker.failed.connect(self._on_failed)
        self.worker.auth_failed.connect(self._on_auth_failed)
        self.worker.unknown_host.connect(self._on_unknown_host)
        self.worker.start()

    # ------------------------------------------------------------ idle auto-disconnect
    def idle_limit(self) -> int:
        """Seconds until auto-disconnect (0 = off). The session setting wins, otherwise the global setting."""
        m = self.session.idle_minutes
        if m is None or m < 0:
            m = int(self.main.settings.get("idle_minutes", 30) or 0)
        return max(0, int(m)) * 60

    def touch(self):
        """Mark as in use — called on keyboard/mouse activity or file transfer."""
        self.last_activity = time.monotonic()
        if self.idle_banner.isVisible():
            self.idle_banner.hide()

    def _check_idle(self):
        limit = self.idle_limit()
        if self.state != "connected" or not limit:
            self.idle_banner.hide()
            return
        if self.explorer.transfer_active():
            self.touch()          # Never disconnect during a file transfer
            return
        idle = time.monotonic() - self.last_activity
        left = limit - idle
        warn = min(60, limit // 2)
        if left <= 0:
            self.idle_disconnect()
        elif left <= warn:
            self.idle_label.setText(tr("Idle — disconnecting in {seconds} s", seconds=int(left) + 1))
            self.idle_banner.show()
        else:
            self.idle_banner.hide()

    def idle_disconnect(self):
        self._close_reason = "idle"
        self.idle_banner.hide()
        for p in list(self.panes[1:]):
            self.close_pane(p)
        if self.conn:
            self.conn.close()     # When the shell channel closes, _pane_closed cleans up and shows a notice

    def _on_ok(self):
        self.state = "connected"
        log.info("connected: %s", self._who())
        self._save_new_host()
        self.touch()
        self._title()
        # Clean up leftover panes, then start the shell in the first pane
        pane = self.panes[0]
        pane.write_local("\x1b[2J\x1b[H")
        try:
            pane.start(self.conn)
        except Exception as e:
            self._on_failed(tr("Failed to open shell: {error}", error=e))
            return
        pane.setFocus()
        self._disk_dismissed = False
        self.explorer.attach(self.conn, self.session.init_dir)
        for win in self.pane_windows:
            win.start_explorer()
        self._start_forwards()
        try:
            library.add_history(self.session)
        except OSError:
            pass

    # ------------------------------------------------------------ port forwarding
    def _start_forwards(self):
        self._stop_forwards()
        if not self.session.forwards or not self.conn or not self.conn.transport:
            return
        self.forward_runners = forwarding.start_all(self.session.forwards, self.conn.transport)
        pane = self.panes[0]
        for r in self.forward_runners:
            rule = r.fwd.describe()
            if r.fwd.kind == "R" and r.fwd.bind_port == 0:
                rule += f" (:{r.bound_port})"
            if r.running:
                pane.write_local("\x1b[90m" + tr("Port forwarding {rule}", rule=rule) + " ✓\x1b[0m\r\n")
            else:
                pane.write_local("\x1b[33m" + tr("Port forwarding {rule} failed: {error}", rule=rule,
                                                  error=error_text(r.error)) + "\x1b[0m\r\n")

    def _stop_forwards(self):
        for r in self.forward_runners:
            r.stop()
        self.forward_runners = []

    def _save_new_host(self):
        """A quick connection to a host that isn't saved yet: once the login works, keep it in Hosts
        (with the password, encrypted, when Settings say so). No duplicate of an already saved host."""
        s, main = self.session, self.main
        if main.store.get(s.id) or any(m.user == s.user for m in main.saved_matches(s)):
            return
        try:
            if s.auth == "password" and self.password and main.settings.get("save_passwords", True):
                s.password = self.password
            main.store.upsert(s)
        except Exception as e:
            log.warning("could not save the new host: %s", e)
            return
        log.info("saved new host: %s", self._who())
        main.reload_sessions()

    def _who(self) -> str:
        s = self.session
        return f"{s.title()} ({s.user + '@' if s.user else ''}{s.host}:{s.port or 22})"

    def _on_failed(self, msg: str):
        log.info("connection failed: %s: %s", self._who(), msg)
        self._jump_cache.clear()     # a typed jump-host password may have been wrong
        self.state = "failed"
        self._title()
        pane = self.panes[0]
        pane.disconnected = True
        pane.write_local(f"\x1b[31m{msg}\x1b[0m\n\x1b[33m[{tr('Enter or R: reconnect')}]\x1b[0m\n")

    def _on_auth_failed(self, msg: str):
        self.password = ""
        self.state = "failed"
        self.panes[0].write_local(f"\x1b[31m{msg}\x1b[0m\n")
        if self.session.auth == "password":
            QTimer.singleShot(0, self.connect)
        else:
            self._on_failed(tr("Key authentication failed. Check the key file/passphrase."))

    def _on_unknown_host(self, hostname: str, key):
        trusted = ask_trust_host(self, hostname, key)
        self.state = "failed"
        if trusted:
            self.connect()
        else:
            self._on_failed(tr("Connection cancelled."))

    def shutdown(self):
        self._stop_forwards()
        self.explorer.detach()
        for p in self.panes:
            p.close_channel()
        if self.conn:
            self.conn.close()
        for win in list(self.pane_windows):
            win.close_quietly()


GROUP_ROLE = Qt.ItemDataRole.UserRole + 1   # group name for group items
LOCAL_ROLE = Qt.ItemDataRole.UserRole + 2   # a shell of this computer (profile key)
LOCAL_GROUP = "\x00local"                   # the "This computer" section of the session list
DEFAULT_THEME = "light"
THEME_CHOICES = (("light", "Light (default)"), ("dark", "Dark"), ("system", "Follow Windows setting"))


class SessionTree(QTreeWidget):
    """Session list (on Home and next to the terminals). Drag hosts and groups onto a group, or onto empty space for
    the top level; they can also go onto a group card on the Hosts screen (the move is redrawn from the store)."""
    sessions_dropped = Signal(list, str)   # session ids, target group ("" = no group)

    def __init__(self):
        super().__init__()
        self.main = None                   # the main window (set by it): the Hosts screen moves what is dropped
        self._drop_rect = None
        self.setHeaderHidden(True)
        self.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)
        self.setDragDropMode(QTreeWidget.DragDropMode.DragDrop)

    press_on_arrow = False

    def mousePressEvent(self, e):
        # Record whether the press hit the arrow (indent area) so it doesn't clash with the group-name click toggle
        it = self.itemAt(e.position().toPoint())
        self.press_on_arrow = bool(it) and e.position().x() < self.visualItemRect(it).x()
        super().mousePressEvent(e)

    def selected_session_ids(self) -> list[str]:
        return [it.data(0, Qt.ItemDataRole.UserRole) for it in self.selectedItems()
                if it.data(0, Qt.ItemDataRole.UserRole)]

    def target_group(self, item, indicator) -> str:
        """Drop position -> target group name."""
        if item is None:
            return ""                                    # empty area -> no group
        g = item.data(0, GROUP_ROLE)
        if g is not None:
            Pos = QTreeWidget.DropIndicatorPosition
            return g if indicator == Pos.OnItem else ""   # on a group = into it, between groups = out
        parent = item.parent()                           # next to a session -> that session's group
        return parent.data(0, GROUP_ROLE) if parent is not None else ""

    def _hosts_page(self):
        home = getattr(self.main, "home", None)
        return home.hosts if home is not None else None

    def startDrag(self, _actions):
        hosts, groups = [], []
        for it in self.selectedItems():
            g = it.data(0, GROUP_ROLE)
            if g is not None:
                if g != LOCAL_GROUP:
                    groups.append(g)
            elif it.data(0, Qt.ItemDataRole.UserRole):
                hosts.append(it.data(0, Qt.ItemDataRole.UserRole))
        page = self._hosts_page()
        if page is not None:
            page.start_drag(hosts, groups, self)

    def drop_target(self, pos):
        """(row to mark, group) for a drop at ``pos``: a group, the group of a host, or the top level; None = no."""
        it = self.itemAt(pos)
        if it is None:
            return None, ""                              # empty space: top level
        if it.data(0, LOCAL_ROLE) or it.data(0, GROUP_ROLE) == LOCAL_GROUP:
            return it, None                              # servers don't go into "This computer"
        g = it.data(0, GROUP_ROLE)
        if g is not None:
            return it, g
        parent = it.parent()                             # onto a host: that host's group
        return parent, (parent.data(0, GROUP_ROLE) if parent is not None else "")

    def _payload(self, e):
        from .home import read_payload
        return read_payload(e.mimeData())

    def _show(self, item, ok: bool):
        rect = None
        if ok:
            rect = self.viewport().rect().adjusted(2, 2, -2, -2) if item is None else \
                self.visualItemRect(item).adjusted(1, 0, -1, 0)
        if rect != self._drop_rect:
            self._drop_rect = rect
            self.viewport().update()

    def dragEnterEvent(self, e):
        if self._payload(e) is not None:
            e.setDropAction(Qt.DropAction.MoveAction)
            e.accept()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        item, group = self.drop_target(e.position().toPoint())
        page = self._hosts_page()
        ok = group is not None and page is not None and page.can_drop(self._payload(e), group)
        self._show(item, ok)
        if ok:
            e.setDropAction(Qt.DropAction.MoveAction)
            e.accept()
        else:
            e.ignore()

    def dragLeaveEvent(self, e):
        self._show(None, False)
        super().dragLeaveEvent(e)

    def dropEvent(self, e):
        item, group = self.drop_target(e.position().toPoint())
        payload = self._payload(e)
        page = self._hosts_page()
        self._show(None, False)
        if group is not None and page is not None and page.can_drop(payload, group):
            e.setDropAction(Qt.DropAction.MoveAction)
            e.accept()                                   # the store moves them; the list is redrawn
            page.drop(payload, group)
        else:
            e.ignore()

    def paintEvent(self, e):
        super().paintEvent(e)
        if self._drop_rect is not None:
            p = QPainter(self.viewport())
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor(theme.current().accent), 2))
            p.drawRoundedRect(QRectF(self._drop_rect), 6, 6)
            p.end()


class MainWindow(QMainWindow):
    local_shells_found = Signal()           # the shells of this computer are known (looked up in the background)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"JeopsokHeyou {__version__}")
        self.resize(1400, 850)
        self.settings = config.load_settings()
        self.store = SessionStore()
        self.term_font = pick_font(self.settings.get("font_family", ""), int(self.settings.get("font_size", 11)))

        self.tabs = detach.make_tabs(self)       # session tabs can be dragged out into their own window
        detach.set_blocked_apps(self.settings.get("drag_block_apps", ""))
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tab_windows: list = []
        self.setCentralWidget(self.tabs)
        self.focus_mode = False                  # menus and tabs hidden (not kept over a restart)
        self._focus_keys = False
        self._chips_timer = QTimer(self)         # the open connections on a title bar in focus mode
        self._chips_timer.setSingleShot(True)
        self._chips_timer.setInterval(0)
        self._chips_timer.timeout.connect(self._fill_focus_chips)
        self.tabs.currentChanged.connect(lambda _i: self.apply_focus_mode(self))
        self.tabs.tabBar().tabMoved.connect(lambda *_a: self.refresh_focus_chips())
        QApplication.instance().focusChanged.connect(self._sync_focus_ui)   # another window in use

        self._build_sessions_dock()
        self._build_toolbar()
        self._build_menu()
        self.reload_sessions()
        self.tunnels = TunnelManager(self.store, self)
        self.snippets = library.SnippetStore()
        # Home tab (menu: Start page, Hosts, Keychain, Port Forwarding, …) — always the first tab
        self.home = HomeTab(self)
        self.tabs.insertTab(0, self.home, icons.line("home"), tr("Home"))
        home_btn = QToolButton()
        home_btn.setObjectName("HomeTabMenu")
        home_btn.setText("▾")
        home_btn.setAutoRaise(True)
        home_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        home_btn.setToolTip(tr("Home screens"))
        # the menu is opened by hand (a menu set on the button would draw a second arrow next to "▾")
        home_btn.clicked.connect(lambda: self.home_menu.exec(home_btn.mapToGlobal(home_btn.rect().bottomLeft())))
        self.home_tab_menu_btn = home_btn
        self.tabs.tabBar().setTabButton(0, self.tabs.tabBar().ButtonPosition.RightSide, home_btn)
        self.tabs.setCurrentIndex(0)
        self.home_page_changed(self.home.current_key())
        self.last_session_tab: SessionTab | None = None
        self.tabs.currentChanged.connect(self._on_tab_changed)
        # Session list on the left: shown with terminal tabs (Home has its own menu)
        self._apply_sessions_panel()
        # Optional master password: ask to unlock whenever a saved secret is needed, lock when idle
        vaultui.install_unlock_hook(self.store, self)
        self._last_input = time.monotonic()
        self._started = False
        self.vault_timer = QTimer(self)
        self.vault_timer.setInterval(15000)
        self.vault_timer.timeout.connect(self._auto_lock)
        self.vault_timer.start()
        QApplication.instance().installEventFilter(self)   # Detect keyboard/mouse activity (idle auto-disconnect)
        QTimer.singleShot(3000, cleanup_temp)   # Clean up old temp copies (slightly delayed to keep startup light)

    # ------------------------------------------------------------ UI setup
    def _build_sessions_dock(self):
        dock = QDockWidget(tr("Sessions"), self)
        dock.setObjectName("sessions")
        dock.setTitleBarWidget(QWidget())   # No title bar, like the Finder sidebar
        w = QWidget()
        w.setObjectName("Sidebar")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 10, 8, 8)
        lay.setSpacing(6)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText(tr("Search sessions"))
        self.filter.addAction(icons.line("server"), QLineEdit.ActionPosition.LeadingPosition)
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self.reload_sessions)
        self.filter.returnPressed.connect(self._connect_first_visible)
        self.session_tree = SessionTree()
        self.session_tree.main = self
        from .home import prepare_edit_column
        prepare_edit_column(self.session_tree)
        self.session_tree.itemDoubleClicked.connect(self._on_session_double)
        self.session_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.session_tree.customContextMenuRequested.connect(self._session_menu)
        self.session_tree.sessions_dropped.connect(self._move_sessions)
        self.session_tree.setIndentation(16)
        self.session_tree.setExpandsOnDoubleClick(False)
        self.session_tree.itemClicked.connect(self._toggle_group)   # Clicking a group name collapses/expands it, like Finder
        self.session_tree.itemClicked.connect(self._session_clicked_on_home)
        self.session_tree.itemCollapsed.connect(lambda it: self._collapsed.add(it.data(0, GROUP_ROLE) or ""))
        self.session_tree.itemExpanded.connect(lambda it: self._collapsed.discard(it.data(0, GROUP_ROLE) or ""))
        self._collapsed: set[str] = set()
        add = QPushButton(tr("New session"))
        add.setObjectName("Flat")
        icons.bind(add, "plus")
        add.clicked.connect(self.new_session)
        add_group = QPushButton(tr("Group"))
        add_group.setObjectName("Flat")
        icons.bind(add_group, "plus")
        add_group.clicked.connect(self.add_group)
        btns = QHBoxLayout()
        btns.addWidget(add, 1)
        btns.addWidget(add_group)
        top = QHBoxLayout()
        top.setSpacing(4)
        top.addWidget(self.filter, 1)
        self.sessions_collapse_btn = QToolButton()
        icons.bind(self.sessions_collapse_btn, "fold_sessions")
        self.sessions_collapse_btn.setToolTip(tr("Hide session list (Ctrl+Shift+S)"))
        self.sessions_collapse_btn.clicked.connect(self.toggle_sessions_panel)
        top.addWidget(self.sessions_collapse_btn)
        lay.addLayout(top)
        lay.addWidget(self.session_tree, 1)
        lay.addLayout(btns)
        w.setMinimumWidth(200)
        # Collapsed: a slim strip with a button to bring the list back
        strip = QWidget()
        strip.setObjectName("Sidebar")
        sl = QVBoxLayout(strip)
        sl.setContentsMargins(4, 10, 4, 8)
        self.sessions_expand_btn = QToolButton()
        icons.bind(self.sessions_expand_btn, "fold_sessions")
        self.sessions_expand_btn.setToolTip(tr("Show session list (Ctrl+Shift+S)"))
        self.sessions_expand_btn.clicked.connect(self.toggle_sessions_panel)
        sl.addWidget(self.sessions_expand_btn)
        sl.addStretch(1)
        self.sessions_full, self.sessions_strip = w, strip
        from PySide6.QtWidgets import QStackedWidget
        self.sessions_stack = QStackedWidget()
        self.sessions_stack.addWidget(w)
        self.sessions_stack.addWidget(strip)
        dock.setWidget(self.sessions_stack)
        self._sessions_resizing = False
        w.installEventFilter(self)              # its width (dragged by the user) is remembered
        dock.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetMovable)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock)
        self.resizeDocks([dock], [240], Qt.Orientation.Horizontal)
        self.sessions_dock = dock

    def _build_toolbar(self):
        tb = QToolBar(tr("Tools"))
        tb.setObjectName("quick")
        self.main_toolbar = tb
        tb.setMovable(False)
        tb.setIconSize(QSize(18, 18))

        self.home_btn = self._toolbar_buttons(tb, home=False)    # the Home tab is always there
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        self.quick = QLineEdit()
        self.quick.setPlaceholderText(tr("Quick connect — user@host:port"))
        self.quick.setFixedWidth(300)
        self.quick.addAction(icons.line("bolt"), QLineEdit.ActionPosition.LeadingPosition)
        self.quick.returnPressed.connect(self.quick_connect)
        tb.addWidget(self.quick)
        # the buttons sit at the right end of the menu bar: one row for both (more room for the terminals)
        tb.setStyleSheet(CORNER_TOOLBAR)
        self.menuBar().setCornerWidget(tb, Qt.Corner.TopRightCorner)
        self._toolbars = [tb]
        tb.setVisible(bool(self.settings.get("show_toolbar", True)))
        # unchecking it from the right-click menu is the same setting
        tb.toggleViewAction().triggered.connect(lambda on: self.set_toolbar_shown(on))

    def _toolbar_buttons(self, tb: QToolBar, home: bool = True) -> QToolButton | None:
        """Home, new session, split and explorer buttons (they work on the window they are in)."""
        def tool(name, tip, slot):
            b = QToolButton()
            icons.bind(b, name)
            b.setIconSize(QSize(18, 18))
            b.setToolTip(tip)
            b.clicked.connect(slot)
            tb.addWidget(b)
            return b
        def tip(label, sid):
            return f"{tr(label)} ({shortcuts.text(sid, first_only=True)})"
        gap = QWidget()
        gap.setFixedWidth(5)                 # the toolbar's own padding is kept small (a lower toolbar)
        tb.addWidget(gap)
        home_btn = tool("home", tip("Home", "home"), lambda: self.show_home()) if home else None
        tool("plus", tip("New session", "new_session"), self.new_session)
        term = tool("terminal", tip("New local terminal", "local_terminal"), lambda: self.open_local())
        term.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        menu = QMenu(term)
        menu.aboutToShow.connect(lambda m=menu: self.fill_local_menu(m))
        term.setMenu(menu)
        tb.addSeparator()
        tool("split_h", tip("Split left/right", "split_lr"), lambda: self.split(Qt.Orientation.Horizontal))
        tool("split_v", tip("Split top/bottom", "split_tb"), lambda: self.split(Qt.Orientation.Vertical))
        tb.focus_btn = tool("focus", tip("Focus mode (menus and tabs hidden)", "focus_mode"),
                            lambda: self.toggle_focus_mode())
        return home_btn

    def window_toolbar(self) -> QToolBar:
        """The main window's toolbar for a detached window."""
        tb = QToolBar(tr("Tools"))
        tb.setObjectName("quick")
        tb.setStyleSheet(CORNER_TOOLBAR)
        tb.setMovable(False)
        tb.setIconSize(QSize(18, 18))
        self._toolbar_buttons(tb)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        quick = QLineEdit()
        quick.setPlaceholderText(tr("Quick connect — user@host:port"))
        quick.setFixedWidth(300)
        quick.addAction(icons.line("bolt"), QLineEdit.ActionPosition.LeadingPosition)

        def go():
            text = quick.text()
            quick.clear()
            self._bring_forward()           # the new tab opens in the main window
            self.quick.setText(text)
            self.quick_connect()
        quick.returnPressed.connect(go)
        tb.addWidget(quick)
        tb.setVisible(bool(self.settings.get("show_toolbar", True)))
        tb.toggleViewAction().triggered.connect(lambda on: self.set_toolbar_shown(on))
        self._toolbars.append(tb)
        tb.destroyed.connect(lambda _o=None, tb=tb: self._toolbars.remove(tb) if tb in self._toolbars else None)
        return tb

    def set_toolbar_shown(self, on: bool):
        """View > Toolbar: the row of buttons on every window (more room for the terminals when off)."""
        self.settings["show_toolbar"] = bool(on)
        config.save_settings(self.settings)
        for tb in list(self._toolbars):
            try:
                tb.setVisible(bool(on))
            except RuntimeError:
                self._toolbars.remove(tb)
        if hasattr(self, "toolbar_act"):
            self.toolbar_act.setChecked(bool(on))

    def _build_menu(self):
        mb = self.menuBar()
        m = mb.addMenu(tr("&File"))
        self._act(m, tr("New session…"), self.new_session, "new_session")
        self._act(m, tr("New local terminal"), lambda: self.open_local(), "local_terminal")
        self.local_submenu = m.addMenu(tr("New local terminal with"))
        self.local_submenu.aboutToShow.connect(lambda: self.fill_local_menu(self.local_submenu))
        self._act(m, tr("Quick connect"), self._focus_quick, "quick_connect")
        self._act(m, tr("Import PuTTY sessions"), self.import_putty)
        self._act(m, tr("Import Tabby sessions"), self.import_tabby)
        self._act(m, tr("Import MobaXterm sessions…"), self.import_mobaxterm)
        self._act(m, tr("Import OpenSSH config…"), self.import_ssh_config)
        self._act(m, tr("Import iTerm2 profiles…"), self.import_iterm)
        self._act(m, tr("Import SecureCRT sessions…"), self.import_securecrt)
        m.addSeparator()
        self._act(m, tr("Lock saved passwords"), self.lock_vault, "lock")
        self._act(m, tr("Exit"), self.close)

        m = mb.addMenu(tr("&Terminal"))
        self._act(m, tr("Split horizontally (left/right)"), lambda: self.split(Qt.Orientation.Horizontal), "split_lr")
        self._act(m, tr("Split vertically (top/bottom)"), lambda: self.split(Qt.Orientation.Vertical), "split_tb")
        self._act(m, tr("Duplicate tab (new connection to the same server)"), self.duplicate_tab, "duplicate_tab")
        self._act(m, tr("Close pane (split pane → tab)"), self.close_pane_or_tab, "close_pane")
        self._act(m, tr("Next tab"), lambda: self._cycle(1), "next_tab")
        self._act(m, tr("Previous tab"), lambda: self._cycle(-1), "prev_tab")
        self._act(m, tr("Snippets…"), self.pick_snippet, "snippets")
        # Find: ⌘F on macOS (iTerm2), Ctrl+Shift+F on Windows (Windows Terminal); Ctrl+F belongs to the shell
        self._act(m, tr("Find…"), self.find_in_terminal, "find")
        self._act(m, tr("Start/stop logging this pane"), self.toggle_log)
        self._act(m, tr("Open log folder"), self.open_log_folder)
        m.addSeparator()
        copy_keys, paste_keys = shortcuts.TERMINAL_KEYS[0], shortcuts.TERMINAL_KEYS[1]
        self._act(m, tr("Copy the selection") + f"  ({shortcuts.terminal_text(*copy_keys[1:])})", lambda: None)
        self._act(m, tr("Paste") + f"  ({shortcuts.terminal_text(*paste_keys[1:])})", lambda: None)

        m = mb.addMenu(tr("&View"))
        self._act(m, tr("Home"), lambda: self.toggle_home(), "home")
        self._build_home_actions()
        home_menu = m.addMenu(icons.line("home"), tr("Home screens"))
        for a in self.home_actions.values():
            home_menu.addAction(a)
        self.explorer_act = self._act(m, tr("Show/hide SFTP explorer"), self.toggle_explorer, "explorer")
        self.sessions_act = QAction(tr("Session list panel"), self)
        self.sessions_act.setCheckable(True)
        self.sessions_act.setChecked(bool(self.settings.get("show_sessions", True)))
        self.sessions_act.setShortcuts(shortcuts.keys("sessions_panel"))
        self.sessions_act.triggered.connect(lambda _c=False: self.toggle_sessions_panel())
        m.addAction(self.sessions_act)
        self.toolbar_act = QAction(tr("Toolbar"), self)
        self.toolbar_act.setCheckable(True)
        self.toolbar_act.setChecked(bool(self.settings.get("show_toolbar", True)))
        self.toolbar_act.triggered.connect(self.set_toolbar_shown)
        m.addAction(self.toolbar_act)
        self.focus_act = self._act(m, tr("Focus mode (menus and tabs hidden)"), lambda: self.toggle_focus_mode(),
                                   "focus_mode")
        self.focus_act.setCheckable(True)
        m.addSeparator()
        self._act(m, tr("Font…"), self.choose_font)
        self._act(m, tr("Larger text"), lambda: self.zoom_font(1), "zoom_in")
        self._act(m, tr("Smaller text"), lambda: self.zoom_font(-1), "zoom_out")
        m.addSeparator()
        self._theme_actions = {}
        tm = m.addMenu(tr("Appearance"))
        grp = QActionGroup(self)
        for mode, label in THEME_CHOICES:
            a = tm.addAction(tr(label))
            a.setCheckable(True)
            a.triggered.connect(lambda _=False, mode=mode: self.apply_appearance(mode=mode))
            grp.addAction(a)
            self._theme_actions[mode] = a
        self._font_actions = {}
        fm = m.addMenu(tr("UI font"))
        grp2 = QActionGroup(self)
        for key, (label, _fam, _px) in theme.UI_FONTS.items():
            a = fm.addAction(tr(label))
            a.setCheckable(True)
            a.triggered.connect(lambda _=False, key=key: self.apply_appearance(ui_font=key))
            grp2.addAction(a)
            self._font_actions[key] = a
        m.addSeparator()
        self._act(m, tr("Settings…"), self.open_settings, "settings")
        self._act(m, tr("Master password…"), self.open_vault_settings)
        self._sync_appearance_menu()

        m = mb.addMenu(tr("T&ools"))
        for key in ("forwarding", "keychain", "known_hosts", "history"):    # the same actions (one key each)
            m.addAction(self.home_actions[key])

        m = mb.addMenu(tr("&Help"))
        self._act(m, tr("Keyboard shortcuts"), self.show_shortcuts, "shortcuts")
        self._act(m, tr("Getting started guide"), lambda: self.start_tour(from_help=True))
        # go to tab 1-9 (Ctrl+Alt+1… on Windows, ⌘1… on macOS); 9 is the last tab
        for n in range(1, 10):
            a = QAction(self)
            a.setShortcuts(shortcuts.keys(f"tab_{n}"))
            a.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
            a.triggered.connect(lambda _c=False, n=n: self.go_to_tab(n))
            self.addAction(a)
        self._act(m, tr("Open app log folder"), self.open_app_log_folder)
        self._act(m, tr("About JeopsokHeyou"), self.show_about)
        # detached windows share these menus: enable what makes sense in the window in front
        QGuiApplication.instance().focusWindowChanged.connect(self._sync_window_actions)

    def _sync_window_actions(self, _window=None):
        aw = QApplication.activeWindow()
        self.sessions_act.setEnabled(not isinstance(aw, (detach.PaneWindow, detach.TabWindow)))

    def _bring_forward(self):
        """Commands that show something in the main window bring it to the front when used elsewhere."""
        if self.isVisible() and isinstance(QApplication.activeWindow(), (detach.PaneWindow, detach.TabWindow)):
            if self.isMinimized():
                self.showNormal()
            self.raise_()
            self.activateWindow()

    def _focus_quick(self):
        self._bring_forward()
        self.quick.setFocus()

    def show_about(self):
        from . import __version__
        notices = (paths.DOCS_DIR / "THIRD-PARTY-NOTICES.md").as_uri()
        license_ = (paths.DOCS_DIR / "LICENSE").as_uri()
        QMessageBox.about(self, tr("About JeopsokHeyou"), (
            f"<h3>JeopsokHeyou {__version__}</h3>"
            f"<p>{tr('A tabbed SSH terminal and SFTP explorer for Windows and macOS.')}</p>"
            "<p>© 2026 Seunghun Jun<br/>"
            f"{tr('Free software under the GNU General Public License v3.0 or later.')}</p>"
            f"<p><a href='{license_}'>{tr('License')}</a> · "
            f"<a href='{notices}'>{tr('Third-party notices')}</a></p>"
            f"<p><small>{tr('Provided as is, without warranty of any kind.')}</small></p>"))

    def _sync_appearance_menu(self):
        mode = self.settings.get("theme", DEFAULT_THEME)
        font = self.settings.get("ui_font", "default")
        for k, a in self._theme_actions.items():
            a.setChecked(k == mode)
        for k, a in self._font_actions.items():
            a.setChecked(k == font)

    def apply_appearance(self, mode: str | None = None, ui_font: str | None = None):
        """Change the appearance (light/dark/Windows setting) and UI font; apply and save immediately."""
        if mode:
            self.settings["theme"] = mode
        if ui_font:
            self.settings["ui_font"] = ui_font
        config.save_settings(self.settings)
        theme.manager.apply(QApplication.instance(), self.settings.get("theme", DEFAULT_THEME),
                            self.settings.get("ui_font", "default"))
        self._sync_appearance_menu()
        self.reload_sessions()   # Repaint section/icon colors
        for w in self.session_tabs():
            w.explorer.refresh()

    # Backward-compatible old name
    def set_theme(self, mode: str):
        self.apply_appearance(mode=mode)

    def open_settings(self):
        from .dialogs import SettingsDialog
        d = SettingsDialog(self.settings, self.term_font, self)
        if d.exec():
            v = d.values()
            self.settings["idle_minutes"] = v["idle_minutes"]
            self.settings["terminal_reflow"] = v["terminal_reflow"]
            self.settings["terminal_scheme"] = v["terminal_scheme"]
            for key in ("log_sessions", "log_timestamps", "log_dir", "highlight_enabled", "highlight_rules",
                        "disk_show", "disk_banner", "disk_card", "disk_warn_pct", "disk_crit_pct",
                        "download_confirm_gb", "download_confirm_files", "card_last_connected",
                        "save_passwords", "explorer_tree", "pane_title_bar", "drag_block_apps"):
                self.settings[key] = v[key]
            for tab in self.session_tabs():
                if True:
                    tab.explorer.refresh()
                    if v["disk_show"] and tab.explorer.disk_summary is None:
                        tab.explorer.refresh_disk()
                    tab.explorer.apply_disk_settings()
                    tab.update_disk_banner()
            self.home.refresh_current()
            scheme = (self.settings.get("color_schemes") or {}).get(v["terminal_scheme"])
            detach.set_blocked_apps(v["drag_block_apps"])
            for tab in self.session_tabs():
                for p in tab.panes:
                    p.frame.bar.setVisible(v["pane_title_bar"])
                    p.screen.reflow = v["terminal_reflow"]
                    p.apply_scheme(scheme)
                    p.apply_highlights(self.settings)
            if v["language"] != self.settings.get("language", "system"):
                self.settings["language"] = v["language"]
                config.save_settings(self.settings)
                QMessageBox.information(self, tr("Language"),
                                        tr("The new language will be used the next time JeopsokHeyou starts."))
            self.term_font = pick_font(v["term_family"], v["term_size"])
            self._apply_font()
            self.apply_appearance(mode=v["theme"], ui_font=v["ui_font"])

    _ACTIVITY_EVENTS = None

    def eventFilter(self, obj, e):
        if e.type() == QEvent.Type.Resize and obj is getattr(self, "sessions_full", None) and obj.isVisible() \
                and bool(self.settings.get("show_sessions", True)) and obj.width() >= 200:
            self.settings["sessions_width"] = obj.width()      # dragged by the user: kept for next time
        if MainWindow._ACTIVITY_EVENTS is None:
            T = QEvent.Type
            MainWindow._ACTIVITY_EVENTS = {T.KeyPress, T.MouseButtonPress, T.Wheel, T.InputMethod}
        if e.type() in MainWindow._ACTIVITY_EVENTS and isinstance(obj, QWidget):
            self._last_input = time.monotonic()
            t = self.tabs.currentWidget()
            if isinstance(t, SessionTab) and (obj is t or t.isAncestorOf(obj)):
                t.touch()
        return False

    def showEvent(self, e):
        super().showEvent(e)
        theme.style_window(self, theme.current())
        if not self._started:
            self._started = True
            QTimer.singleShot(0, self._startup)

    def _startup(self):
        """After the window first appears: unlock (when a master password is set), then autostart tunnels."""
        if vault.enabled() and not vault.unlocked():
            vaultui.ask_unlock(self.store, self)
        self.tunnels.autostart()

    def _auto_lock(self):
        mins = int(self.settings.get("vault_lock_minutes", vaultui.DEFAULT_LOCK_MINUTES) or 0)
        if mins and vault.unlocked() and time.monotonic() - self._last_input > mins * 60:
            vault.lock()

    def lock_vault(self):
        if not vault.enabled():
            QMessageBox.information(self, tr("Master password"),
                                    tr("No master password is set. Turn it on in Settings → Master password."))
            return
        vault.lock()

    def open_vault_settings(self):
        vaultui.VaultDialog(self.store, self.settings, self).exec()

    # ------------------------------------------------------------ Home screens (views only: no connection is touched)
    HOME_KEYS = {"hosts": "hosts", "keychain": "keychain", "forwarding": "port_forwarding", "history": "history"}

    def _build_home_actions(self) -> None:
        from .home import PAGES
        self.home_group = QActionGroup(self)
        self.home_group.setExclusive(True)
        self.home_actions: dict[str, QAction] = {}
        for key, label, icon in PAGES:
            a = QAction(icons.line(icon), tr(label), self)
            a.setCheckable(True)
            sid = self.HOME_KEYS.get(key)
            if sid:
                a.setShortcuts(shortcuts.keys(sid))
                a.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
            a.triggered.connect(lambda _c=False, key=key: self.goto_home_page(key, toggle=True))
            self.home_group.addAction(a)
            self.home_actions[key] = a
        self.home_menu = QMenu(self)
        for a in self.home_actions.values():
            self.home_menu.addAction(a)

    def home_page_changed(self, key: str) -> None:
        """Home shows another screen: mark it in every menu (● in the Home tab's ▾) and name the Home tab after it."""
        if not hasattr(self, "home_actions"):
            return
        a = self.home_actions.get(key)
        if a is not None and not a.isChecked():
            a.setChecked(True)
        if hasattr(self, "home"):
            idx = self.tabs.indexOf(self.home)
            if idx >= 0:
                self.tabs.setTabText(idx, tr("Home") if key == "start" else a.text())

    def goto_home_page(self, key: str, toggle: bool = False) -> None:
        """Show a Home screen. With ``toggle`` (its key or menu item again while it is shown): back to the terminal."""
        if toggle and self.tabs.currentWidget() is self.home and self.home.current_key() == key \
                and QApplication.activeWindow() in (self, None) and self.last_terminal() is not None:
            self.back_to_terminal()
            return
        self.show_home(key)
        self.home_page_changed(key)       # also when it was already that screen (the mark stays right)

    def toggle_home(self) -> None:
        """Home key: to Home (the screen it showed last), or back to the terminal when Home is shown."""
        if self.tabs.currentWidget() is self.home and QApplication.activeWindow() in (self, None) \
                and self.last_terminal() is not None:
            self.back_to_terminal()
        else:
            self.show_home(page="")

    def last_terminal(self):
        """The terminal tab the user was on last (still open), else any terminal tab."""
        t = self.last_session_tab
        if t is not None and self.tab_widget_of(t) is not None:
            return t
        return next(iter(self.session_tabs()), None)

    def back_to_terminal(self) -> None:
        t = self.last_terminal()
        if t is None:
            return
        tabs = self.tab_widget_of(t)
        if tabs is not self.tabs:
            tabs.window().raise_()
            tabs.window().activateWindow()
        tabs.setCurrentWidget(t)
        t.setFocus()

    def _act(self, menu: QMenu, text, slot, shortcut=None):
        a = QAction(text, self)
        a.triggered.connect(slot)
        if shortcut:
            # an id from shortcuts.KEYS (this system's usual keys) or a literal key string
            a.setShortcuts(shortcuts.keys(shortcut) if shortcut in shortcuts.KEYS else [QKeySequence(shortcut)])
            a.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        menu.addAction(a)
        return a

    # ------------------------------------------------------------ session list
    def reload_sessions(self):
        q = self.filter.text().strip().lower() if hasattr(self, "filter") else ""
        tree = self.session_tree
        tree.clear()
        t = theme.current()
        comp = icons.line_selectable("server", t.accent, t.accent_text)
        section_font = QFont(self.font())
        section_font.setPixelSize(11)
        section_font.setBold(True)
        Flag = Qt.ItemFlag
        groups: dict[str, QTreeWidgetItem] = {}
        # Subgroups ("A / B") are shown nested under their parent; missing parent levels are filled in
        paths = set()
        for name in self.store.groups():
            parts = name.split(config.GROUP_SEP)
            for i in range(1, len(parts) + 1):
                paths.add(config.GROUP_SEP.join(parts[:i]))
        for name in sorted(paths, key=lambda x: (x.count(config.GROUP_SEP), x.lower())):
            g = QTreeWidgetItem([config.group_leaf(name)])
            g.setFont(0, section_font)
            g.setForeground(0, QColor(t.faint))
            g.setData(0, GROUP_ROLE, name)
            # Groups: sessions and groups can be dropped in, and a group can be dragged with everything in it
            g.setFlags(Flag.ItemIsEnabled | Flag.ItemIsSelectable | Flag.ItemIsDropEnabled | Flag.ItemIsDragEnabled)
            parent = groups.get(config.group_parent(name))
            if parent is not None:
                parent.addChild(g)
            else:
                tree.addTopLevelItem(g)
            groups[name] = g
        for s in sorted(self.store.sessions, key=lambda x: x.title().lower()):
            hay = f"{s.title()} {s.host} {s.user} {s.group}".lower()
            if q and q not in hay:
                continue
            it = QTreeWidgetItem([s.title()])
            it.setIcon(0, comp)
            it.setToolTip(0, f"{s.user}@{s.host}:{s.port}")
            it.setData(0, Qt.ItemDataRole.UserRole, s.id)
            it.setFlags(Flag.ItemIsEnabled | Flag.ItemIsSelectable | Flag.ItemIsDragEnabled)
            if s.group in groups:
                # A group's own sessions come right under it, before its subgroups
                g = groups[s.group]
                pos = sum(1 for i in range(g.childCount()) if g.child(i).data(0, GROUP_ROLE) is None)
                g.insertChild(pos, it)
            else:
                tree.addTopLevelItem(it)
            add_edit_button(tree, it, lambda _c=False, s=s: self.edit_session(s))
        self._add_local_section(tree, q, section_font, t)

        def sessions_under(name: str) -> int:
            return sum(1 for s in self.store.sessions if config.in_group(s.group, name)
                       and (not q or q in f"{s.title()} {s.host} {s.user} {s.group}".lower()))
        for name, g in groups.items():
            n = sessions_under(name)
            if q and n == 0 and q not in name.lower():
                g.setHidden(True)  # Hide groups with no results while searching
            g.setExpanded(bool(q) or name not in self._collapsed)
            g.setToolTip(0, tr("{name} — {count} sessions", name=name, count=n))
        if hasattr(self, "home"):
            self.home.hosts.refresh()
            self.home.start.refresh()

    def _add_local_section(self, tree, q: str, section_font, t) -> None:
        """"This computer" at the end of the session list: its shells (found in the background at start)."""
        from . import localshell
        found = localshell.profiles(self.settings, wait=False)
        if localshell.detected_if_ready() is None and not getattr(self, "_local_lookup", False):
            self._local_lookup = True
            import threading

            def look():
                localshell.detect_shells()
                try:
                    self.local_shells_found.emit()
                except RuntimeError:
                    pass                          # the window is gone
            self.local_shells_found.connect(self.reload_sessions)
            threading.Thread(target=look, daemon=True).start()
        shown = [p for p in found if not q or q in p.name.lower()]
        if not shown:
            return
        Flag = Qt.ItemFlag
        g = QTreeWidgetItem([tr("This computer")])
        g.setFont(0, section_font)
        g.setForeground(0, QColor(t.faint))
        g.setData(0, GROUP_ROLE, LOCAL_GROUP)
        g.setFlags(Flag.ItemIsEnabled | Flag.ItemIsSelectable)
        tree.insertTopLevelItem(0, g)           # first: this computer, then the servers
        icon = icons.line_selectable("terminal", t.accent, t.accent_text)
        for p in shown:
            it = QTreeWidgetItem([p.name])
            it.setIcon(0, icon)
            it.setToolTip(0, tr("Open a terminal on this computer") + "\n" + " ".join(p.argv[:1]))
            it.setData(0, LOCAL_ROLE, p.key())
            it.setFlags(Flag.ItemIsEnabled | Flag.ItemIsSelectable)
            g.addChild(it)
        g.setExpanded(bool(q) or LOCAL_GROUP not in self._collapsed)

    def _local_profile(self, key: str):
        from . import localshell
        return next((p for p in localshell.profiles(self.settings) if p.key() == key), None)

    def _toggle_group(self, item, _col=0):
        if item.data(0, GROUP_ROLE) is None or not item.childCount():
            return
        if self.session_tree.press_on_arrow:
            return   # A click on the arrow itself is already handled by the tree
        item.setExpanded(not item.isExpanded())

    def _session_clicked_on_home(self, item, _col=0):
        """On the Hosts screen the session list picks what the cards show (a group) or the host (one click)."""
        if not hasattr(self, "home") or self.tabs.currentWidget() is not self.home:
            return
        group = item.data(0, GROUP_ROLE)
        sid = item.data(0, Qt.ItemDataRole.UserRole)
        if group is not None and group != LOCAL_GROUP:
            self.goto_home_page("hosts")
            self.home.hosts.open_group(group)
        elif sid and self.store.get(sid) is not None and self.home.current_key() == "hosts":
            self.home.hosts._host_clicked(self.store.get(sid))

    def _connect_first_visible(self):
        tree = self.session_tree

        def first_session(items):   # depth first, through subgroups
            for it in items:
                if it.isHidden():
                    continue
                if it.data(0, GROUP_ROLE) is None:
                    return it
                found = first_session([it.child(i) for i in range(it.childCount())])
                if found is not None:
                    return found
            return None
        tops = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
        servers = [x for x in tops if x.data(0, GROUP_ROLE) != LOCAL_GROUP]
        local = [x for x in tops if x.data(0, GROUP_ROLE) == LOCAL_GROUP]
        it = first_session(servers) or first_session(local)      # a server first, a shell only if nothing else
        if it is not None:
            self._on_session_double(it)

    def _on_session_double(self, item, _col=0):
        key = item.data(0, LOCAL_ROLE)
        if key:
            p = self._local_profile(key)
            if p is not None:
                self.open_local(p)
            return
        sid = item.data(0, Qt.ItemDataRole.UserRole)
        s = self.store.get(sid) if sid else None
        if s:
            self.open_session(s)

    def _session_menu(self, pos):
        item = self.session_tree.itemAt(pos)
        m = QMenu(self)
        sid = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        group = item.data(0, GROUP_ROLE) if item else None
        if item is not None and (item.data(0, LOCAL_ROLE) or group == LOCAL_GROUP):
            key = item.data(0, LOCAL_ROLE)
            if key:
                m.addAction(tr("Open"), lambda: self._on_session_double(item))
            m.addAction(tr("Local terminals…"), self.edit_local_shells)
            m.exec(self.session_tree.viewport().mapToGlobal(pos))
            return
        s = self.store.get(sid) if sid else None
        if s:
            ids = self.session_tree.selected_session_ids() or [s.id]
            m.addAction(tr("Connect"), lambda: self.open_session(s))
            m.addAction(tr("Edit…"), lambda: self.edit_session(s))
            m.addAction(tr("Duplicate"), lambda: self._clone_session(s))
            mv = m.addMenu(tr("Move to group"))
            for g in self.store.groups():
                a = mv.addAction(g, lambda g=g: self._move_sessions(ids, g))
                a.setEnabled(g != s.group or len(ids) > 1)
            mv.addSeparator()
            mv.addAction(tr("(No group)"), lambda: self._move_sessions(ids, "")).setEnabled(bool(s.group) or len(ids) > 1)
            mv.addAction(tr("Move to new group…"), lambda: self.add_group(move_ids=ids))
            m.addAction(tr("New tunnel through this host…"), lambda: self.home.new_tunnel(s.id))
            m.addAction(tr("Delete"), lambda: self._delete_session(s))
            m.addSeparator()
        elif group is not None:
            m.addAction(tr("Open"), lambda: (self.goto_home_page("hosts"), self.home.hosts.open_group(group)))
            m.addAction(tr("New session in this group…"), lambda: self.new_session(group))
            m.addAction(tr("New subgroup…"), lambda: self.add_group(parent=group))
            m.addAction(tr("Rename group…"), lambda: self.rename_group(group))
            from .home import add_color_menu
            add_color_menu(m, self, group)
            from .home import add_color_menu
            add_color_menu(m, self, group)
            m.addAction(tr("Delete group"), lambda: self.remove_group(group))
            m.addSeparator()
        m.addAction(tr("New session…"), self.new_session)
        m.addAction(tr("Add group…"), self.add_group)
        m.addSeparator()
        m.addAction(tr("Import PuTTY sessions"), self.import_putty)
        m.addAction(tr("Import Tabby sessions"), self.import_tabby)
        m.addAction(tr("Import MobaXterm sessions…"), self.import_mobaxterm)
        m.addAction(tr("Import OpenSSH config…"), self.import_ssh_config)
        m.addAction(tr("Import iTerm2 profiles…"), self.import_iterm)
        m.addAction(tr("Import SecureCRT sessions…"), self.import_securecrt)
        m.exec(self.session_tree.viewport().mapToGlobal(pos))

    def _groups(self):
        return self.store.groups()

    # ------------------------------------------------------------ groups
    def add_group(self, move_ids: list[str] | None = None, parent: str = ""):
        label = tr("Name of the new group inside '{parent}':", parent=parent) if parent else tr("Group name:")
        name, ok = QInputDialog.getText(self, tr("Add group"), label)
        name = name.strip().replace(config.GROUP_SEP.strip(), "-") if ok else ""
        if not ok or not name:
            return
        if parent:
            name = parent + config.GROUP_SEP + name
        if name in self.store.groups() and not move_ids:
            QMessageBox.information(self, tr("Add group"), tr("Group '{name}' already exists.", name=name))
            return
        self.store.add_group(name)
        if move_ids:
            self.store.move_sessions(move_ids, name)
        self._collapsed.discard(name)
        self.reload_sessions()

    def rename_group(self, old: str):
        new, ok = QInputDialog.getText(self, tr("Rename group"), tr("New name:"), text=config.group_leaf(old))
        new = new.strip().replace(config.GROUP_SEP.strip(), "-") if ok else ""
        if not ok or not new:
            return
        if config.group_parent(old):
            new = config.group_parent(old) + config.GROUP_SEP + new
        if new == old:
            return
        if not self.store.rename_group(old, new):
            QMessageBox.information(self, tr("Rename group"), tr("Group '{name}' already exists.", name=new))
            return
        if old in self._collapsed:
            self._collapsed.discard(old)
            self._collapsed.add(new)
        self.reload_sessions()

    def remove_group(self, name: str):
        n = sum(1 for s in self.store.sessions if config.in_group(s.group, name))
        msg = tr("Delete group '{name}'?", name=name)
        if n:
            msg += "\n\n" + tr("The {n} sessions in it won't be deleted; they will be moved out of the group.", n=n)
        if QMessageBox.question(self, tr("Delete group"), msg) != QMessageBox.StandardButton.Yes:
            return
        self.store.remove_group(name)
        self._collapsed.discard(name)
        self.reload_sessions()

    def set_group_color(self, group: str, color: str):
        self.store.set_group_color(group, color)
        self.reload_sessions()

    def _move_sessions(self, ids: list[str], group: str):
        if ids and self.store.move_sessions(ids, group):
            self.reload_sessions()

    def move_items(self, host_ids: list[str], groups: list[str], target: str) -> bool:
        """Hosts and groups dropped onto ``target`` ("" = top level) in the Hosts screen."""
        groups = [g for g in groups if not any(o != g and config.in_group(g, o) for o in groups)]
        moved, failed = False, []
        page = self.home.hosts
        for g in groups:
            if config.group_parent(g) == target:
                continue
            new = self.store.move_group(g, target)
            if new is None:
                failed.append(g)
                continue
            moved = True
            if page.group and config.in_group(page.group, g):     # keep the open group open after the move
                page.group = new + page.group[len(g):]
        if host_ids and self.store.move_sessions(host_ids, target):
            moved = True
        if moved:
            self.reload_sessions()
        if failed:
            QMessageBox.information(self, tr("Move group"),
                                    tr("Couldn't move {names}: a group with the same name is already there.",
                                       names=", ".join(config.group_leaf(g) for g in failed)))
        return moved

    def new_session(self, group: str = ""):
        d = SessionDialog(None, self._groups(), self, sessions=self.store.sessions)
        if isinstance(group, str) and group:
            d.group.setCurrentText(group)
        if d.exec():
            self.store.upsert(d.session)
            self.reload_sessions()
            self.open_session(d.session, d.transient_password, d.transient_passphrase)

    def edit_session(self, s: Session):
        d = SessionDialog(Session.from_dict(dict(s.__dict__)), self._groups(), self, sessions=self.store.sessions)
        if d.exec():
            self.store.upsert(d.session)
            self.reload_sessions()

    def _clone_session(self, s: Session):
        c = Session.from_dict({k: v for k, v in s.__dict__.items() if k != "id"})
        c.name = (s.name or s.title()) + " " + tr("(copy)")
        # Secrets are tied to the session id (macOS Keychain), so store them again for the copy
        c.password = s.password if s.password_enc else ""
        c.passphrase = s.passphrase if s.passphrase_enc else ""
        self.store.upsert(c)
        self.reload_sessions()

    def _delete_session(self, s: Session):
        if QMessageBox.question(self, tr("Delete session"), tr("Delete session '{name}'?", name=s.title())) == QMessageBox.StandardButton.Yes:
            self.store.remove(s.id)
            self.reload_sessions()

    def _import_sessions(self, label: str, found: list[Session], note: str):
        existing = {(s.host, s.port, s.user): s.id for s in self.store.sessions}
        new = [s for s in found if (s.host, s.port, s.user) not in existing]
        # Jump hosts that were already present: point to the existing session instead
        remap = {s.id: existing[(s.host, s.port, s.user)] for s in found if (s.host, s.port, s.user) in existing}
        for s in new:
            s.jump = remap.get(s.jump, s.jump)
        for s in new:
            self.store.sessions.append(s)
        self.store.save()
        self.reload_sessions()
        dup = len(found) - len(new)
        QMessageBox.information(self, tr("Import {source}", source=label),
                                tr("Imported {new} of {total} {source} sessions.",
                                   new=len(new), total=len(found), source=label)
                                + ("\n" + tr("({dup} already present were skipped)", dup=dup) if dup else "")
                                + f"\n\n{note}")

    def import_putty(self):
        self._import_sessions("PuTTY", config.import_putty_sessions(),
                              tr("PuTTY does not store passwords, so enter the password when you first connect."))

    def import_securecrt(self):
        from PySide6.QtWidgets import QFileDialog
        from . import securecrt
        found = securecrt.default_dirs()
        start = str(found[0]) if found else str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, tr("Select the SecureCRT Sessions folder"), start)
        if not folder:
            return
        sessions, skipped = securecrt.import_securecrt_sessions(Path(folder))
        note = tr("Sub-folders became groups. Saved passwords are not imported; enter them when you first connect.")
        if skipped:
            note += "\n" + tr("{n} sessions that are not SSH (Telnet, Serial, RDP, …) were skipped.", n=skipped)
        self._import_sessions("SecureCRT", sessions, note)

    def import_iterm(self):
        from PySide6.QtWidgets import QFileDialog
        from . import itermimport
        found = itermimport.default_files()
        start = str(found[0]) if found else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Select iTerm2 profiles"), start,
            tr("iTerm2 profiles (*.plist *.json)") + ";;" + tr("All files (*)"))
        if not path:
            return
        sessions, skipped = itermimport.import_iterm_sessions(Path(path))
        note = tr("Profiles that run ssh became sessions; their first tag became the group. "
                  "Passwords are not stored in iTerm2 profiles; enter them when you first connect.")
        if skipped:
            note += "\n" + tr("{n} profiles without an ssh command (local shells) were skipped.", n=skipped)
        self._import_sessions("iTerm2", sessions, note)

    def import_mobaxterm(self):
        from PySide6.QtWidgets import QFileDialog
        found = config.mobaxterm_default_files()
        start = str(found[0]) if found else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Select a MobaXterm session file"), start,
            tr("MobaXterm sessions (MobaXterm.ini *.mxtsessions)") + ";;" + tr("All files (*)"))
        if not path:
            return
        note = tr("Passwords are kept in MobaXterm's own store and are not imported; enter them when you first connect.")
        # The same file also holds the MobaSSHTunnel list
        added, dup, _new = import_mobaxterm_tunnels(Path(path), self.store, self.tunnels.tunnels)
        if added or dup:
            self.tunnels.changed.emit()
            note += "\n\n" + tr("Port forwarding: imported {n} MobaSSHTunnel tunnels (Tools → Port forwarding).", n=added) \
                + (" " + tr("({dup} already present were skipped)", dup=dup) if dup else "") \
                + "\n" + tr("Autostart and auto-reconnect are not stored in MobaXterm.ini — set them in each tunnel.") \
                + "\n" + tr("Tunnels that listened on all network interfaces now listen on this PC only (127.0.0.1).")
        self._import_sessions("MobaXterm", config.import_mobaxterm_sessions(Path(path)), note)

    def import_ssh_config(self):
        from PySide6.QtWidgets import QFileDialog
        default = sshconfig.default_file()
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Select an OpenSSH config file"), str(default if default.exists() else default.parent),
            tr("OpenSSH config (config *.conf *.config)") + ";;" + tr("All files (*)"))
        if not path:
            return
        self._import_sessions("SSH config", sshconfig.import_ssh_config(Path(path)),
                              tr("Passwords are not part of an SSH config file; enter them when you first connect."))

    def import_tabby(self):
        if not config.TABBY_CONFIG.exists():
            QMessageBox.information(self, tr("Import {source}", source="Tabby"),
                                    tr("Tabby settings file not found.\n{path}", path=config.TABBY_CONFIG))
            return
        try:
            found = config.import_tabby_sessions()
        except ImportError:
            QMessageBox.warning(self, tr("Import {source}", source="Tabby"),
                                tr("pyyaml is not installed.\nReinstall with run.bat, or run: {cmd}",
                                   cmd=".venv\\Scripts\\pip install pyyaml"))
            return
        self._import_sessions("Tabby", found,
                              tr("Passwords are kept in Tabby's vault and were not imported — enter them when you first connect.\n"
                                 "Profiles without a user name were imported as root, as Tabby does."))

    def quick_connect(self):
        s = Session.parse_quick(self.quick.text())
        if s:
            self.quick.clear()
            self.open_quick(s)

    def saved_matches(self, s: Session) -> list:
        """Saved hosts for a quick-connect target: same host and port (and user, when one was typed)."""
        host = s.host.strip().lower()
        return [x for x in self.store.sessions
                if x.host.strip().lower() == host and int(x.port or 22) == int(s.port or 22)
                and (not s.user or x.user == s.user)]

    def open_quick(self, s: Session):
        """Quick connect: when the host is already saved, offer the saved one (its user, key, password)."""
        matches = self.saved_matches(s)
        if matches:
            target = f"{s.user + '@' if s.user else ''}{s.host}" + (f":{s.port}" if int(s.port or 22) != 22 else "")
            if len(matches) == 1:
                m = matches[0]
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Question)
                box.setWindowTitle(tr("Quick connect"))
                box.setText(tr("{target} is already saved as \"{name}\".", target=target, name=m.title()))
                box.setInformativeText(tr("Use the saved host (its user, key and saved password)?"))
                use = box.addButton(tr("Use the saved host"), QMessageBox.ButtonRole.AcceptRole)
                box.addButton(tr("Connect without it"), QMessageBox.ButtonRole.ActionRole)
                cancel = box.addButton(QMessageBox.StandardButton.Cancel)
                box.setDefaultButton(use)
                box.exec()
                clicked = box.clickedButton()
                if clicked is cancel:
                    return
                if clicked is use:
                    self.open_session(m)
                    return
            else:
                other = tr("Connect without a saved host")
                names = [f"{m.title()}  ({m.user + '@' if m.user else ''}{m.host})" for m in matches] + [other]
                choice, ok = QInputDialog.getItem(self, tr("Quick connect"),
                                                  tr("{target} is saved more than once. Connect with:", target=target),
                                                  names, 0, False)
                if not ok:
                    return
                if choice != other:
                    self.open_session(matches[names.index(choice)])
                    return
        self.open_session(s)

    # ------------------------------------------------------------ tabs
    def open_session(self, s: Session, password: str = "", passphrase: str = ""):
        if self.store.get(s.id):
            recent = [x for x in self.settings.get("recent", []) if x != s.id]
            self.settings["recent"] = [s.id] + recent[:19]
            config.save_settings(self.settings)
        tab = SessionTab(s, self, password, passphrase)
        tab.title_changed.connect(self._on_tab_title)
        idx = self.tabs.addTab(tab, s.title())
        self.tabs.setCurrentIndex(idx)
        tab.explorer.setVisible(self.settings.get("show_explorer", True))
        tab.connect()

    def _on_tab_title(self, tab, text):
        self.refresh_focus_chips()
        tabs = self.tab_widget_of(tab)
        idx = tabs.indexOf(tab) if tabs is not None else -1
        if idx >= 0:
            if text.startswith(("⏳", "✕", "⧉")) or not text:
                tabs.setTabText(idx, text or tab.session.title())
            else:
                # Window titles sent by the shell go to the tooltip only (the tab keeps the session name)
                if tab.state == "connected" and text != tab.session.title():
                    tabs.setTabToolTip(idx, text)
                    tabs.setTabText(idx, tab.session.title())
                else:
                    tabs.setTabText(idx, text)

    # ------------------------------------------------------------ tabs in several windows
    @staticmethod
    def is_session_tab(w) -> bool:
        return isinstance(w, SessionTab)

    def tab_widgets(self) -> list:
        return [self.tabs] + [w.tabs for w in self.tab_windows]

    def session_tabs(self) -> list:
        return [tw.widget(i) for tw in self.tab_widgets() for i in range(tw.count())
                if isinstance(tw.widget(i), SessionTab)]

    def tab_widget_of(self, tab):
        for tw in self.tab_widgets():
            if tw.indexOf(tab) >= 0:
                return tw
        return None

    def move_tab(self, tab, dest, index: int) -> None:
        src = self.tab_widget_of(tab)
        if src is None or not isinstance(tab, SessionTab):
            return
        i = src.indexOf(tab)
        text, tip, tab_icon = src.tabText(i), src.tabToolTip(i), src.tabIcon(i)
        if src is dest and i < index:
            index -= 1
        src.removeTab(i)
        index = max(1 if dest is self.tabs else 0, min(index, dest.count()))   # Home stays first
        dest.insertTab(index, tab, text)
        dest.setTabToolTip(index, tip)
        dest.setTabIcon(index, tab_icon)
        tab.explorer.setVisible(self.explorer_shown(dest))   # a moved tab takes the window's explorer setting
        dest.setCurrentWidget(tab)
        tab.show()
        win = dest.window()
        win.raise_()
        win.activateWindow()
        if tab.active is not None:
            tab.active.setFocus()

    def float_tab(self, tab, pos) -> None:
        """Give a session tab a window of its own."""
        win = detach.TabWindow(self)
        win.tabs.explorer_shown = not tab.explorer.isHidden()   # the new window starts the way the tab was
        self.tab_windows.append(win)
        size = tab.size()
        self.move_tab(tab, win.tabs, 0)
        win.resize(max(700, size.width()), max(420, size.height() + 40))
        win.move(pos - QPoint(60, 20))
        win.show()
        win.raise_()
        win.activateWindow()
        win._retitle()
        if tab.active is not None:
            tab.active.setFocus()

    def close_session_tab(self, tab) -> None:
        tabs = self.tab_widget_of(tab)
        if tabs is None or not isinstance(tab, SessionTab):
            return
        tab.shutdown()
        tabs.removeTab(tabs.indexOf(tab))
        tab.deleteLater()
        self.refresh_focus_chips()

    def current_tab(self) -> SessionTab | None:
        aw = QApplication.activeWindow()
        if isinstance(aw, detach.TabWindow):
            w = aw.current()
            return w if isinstance(w, SessionTab) else None
        if isinstance(aw, detach.PaneWindow):
            return aw.tab
        w = self.tabs.currentWidget()
        return w if isinstance(w, SessionTab) else None

    def close_tab(self, idx: int):
        self.close_session_tab(self.tabs.widget(idx))

    def close_pane_or_tab(self):
        """Close only the selected pane if split, otherwise close the tab."""
        t = self.current_tab()
        if t and t.close_pane():
            return
        if t is not None and self.tab_widget_of(t) is not self.tabs:
            self.close_session_tab(t)        # a tab in a separate window: that one, not the main window's
            return
        self.close_tab(self.tabs.currentIndex())

    def duplicate_tab(self):
        t = self.current_tab()
        if t and getattr(t, "profile", None) is not None:
            self.open_local(t.profile)
        elif t:
            self.open_session(t.session, t.password, t.passphrase)

    def open_local(self, profile=None):
        """A terminal on this computer (the default shell, or the one picked)."""
        from . import localshell
        from .localtab import LocalSessionTab
        profile = profile or localshell.default_profile(self.settings)
        if profile is None:
            QMessageBox.information(self, tr("Local terminal"), tr("No shell was found on this computer."))
            return
        entry = "local:" + profile.key()                  # recent list (Home): shells too, newest first
        recent = [x for x in self.settings.get("recent", []) if x != entry]
        self.settings["recent"] = [entry] + recent[:19]
        config.save_settings(self.settings)
        tab = LocalSessionTab(profile, self)
        tab.title_changed.connect(self._on_tab_title)
        idx = self.tabs.addTab(tab, profile.name)
        self.tabs.setTabIcon(idx, icons.line("terminal"))
        self.tabs.setTabToolTip(idx, tr("This computer") + " · " + profile.name)
        self.tabs.setCurrentIndex(idx)
        tab.explorer.setVisible(self.explorer_shown(self.tabs))
        tab.connect()
        if hasattr(self, "home"):
            self.home.start.refresh()

    def fill_local_menu(self, m: QMenu) -> None:
        """Shells of this computer, for the terminal button and the File menu."""
        from . import localshell
        m.clear()
        for p in localshell.profiles(self.settings):
            a = m.addAction(icons.line("terminal"), p.name)
            a.triggered.connect(lambda _c=False, p=p: self.open_local(p))
        m.addSeparator()
        m.addAction(tr("Local terminals…"), self.edit_local_shells)

    def edit_local_shells(self):
        from .localtab import LocalShellsDialog
        if LocalShellsDialog(self.settings, self).exec():
            config.save_settings(self.settings)
            self.reload_sessions()

    def split(self, orientation):
        t = self.current_tab()
        if t:
            t.split_pane(orientation)

    def explorer_shown(self, tabs) -> bool:
        """Whether the explorer shows in this window's tabs: the main window keeps it in Settings,
        a separate window on its own."""
        if tabs is self.tabs:
            return bool(self.settings.get("show_explorer", True))
        return bool(getattr(tabs, "explorer_shown", True))

    # ------------------------------------------------------------ focus mode: only the terminals (and explorer)
    def toggle_focus_mode(self, on: bool | None = None) -> None:
        """Hide the menu bar and the tab bars of every window (the same key brings them back)."""
        on = not self.focus_mode if on is None else bool(on)
        if on and not self._focus_keys:
            # the menus' shortcuts keep working while the menu bar is hidden
            for a in self.findChildren(QAction):
                if not a.shortcut().isEmpty():
                    self.addAction(a)
            self._focus_keys = True
        self.focus_mode = on
        self._sync_focus_ui()
        for win in [self] + list(self.tab_windows):
            self.apply_focus_mode(win)
        for tab in self.session_tabs():
            for pw in tab.pane_windows:
                self.apply_focus_mode(pw)
            for p in tab.panes:
                p.frame.bar.focus_btn.setVisible(on)
                p.frame.bar.setFixedHeight(detach.BAR_HEIGHT_FOCUS if on else detach.BAR_HEIGHT)   # room for the chips
        if on:
            key = shortcuts.text("focus_mode", first_only=True)
            w = self.window()
            QToolTip.showText(w.mapToGlobal(QPoint(max(0, w.width() // 2 - 160), 8)),
                              tr("Focus mode — {key} shows the menus and tabs again", key=key), w, QRect(), 4000)

    def apply_focus_mode(self, win) -> None:
        """A window's menu bar and tab bar follow focus mode (also a window opened while it is on). Only over
        terminals: on Home there is no title bar to leave it from, so the menus and tabs stay."""
        tabs = getattr(win, "tabs", None)
        hide = self.focus_mode and (tabs is None or isinstance(tabs.currentWidget(), SessionTab))
        bar = win.menuBar() if isinstance(win, QMainWindow) else getattr(win, "menu_bar", None)
        if bar is not None:
            bar.setVisible(not hide)
        if tabs is not None:
            tabs.tabBar().setVisible(not hide)
        self.refresh_focus_chips()
        self._sync_focus_ui()

    def _focus_on_home(self) -> bool:
        """The main window shows Home (not a terminal) and is the window in use: focus mode rests there."""
        aw = QApplication.activeWindow()
        return (aw is None or aw is self) and not isinstance(self.tabs.currentWidget(), SessionTab)

    def _sync_focus_ui(self, *_a) -> None:
        """Menu item and button: checked while focus mode is on over terminals; on Home it rests (unchecked,
        greyed) and comes back with the next terminal."""
        if not hasattr(self, "focus_act"):
            return
        try:
            home = self._focus_on_home()
            self.focus_act.setEnabled(not home)
            self.focus_act.setChecked(self.focus_mode and not home)
            btn = getattr(self.main_toolbar, "focus_btn", None)
            if btn is not None:
                btn.setEnabled(not home)
                key = shortcuts.text("focus_mode", first_only=True)
                btn.setToolTip(tr("Focus mode works on terminals") if home
                               else f"{tr('Focus mode (menus and tabs hidden)')} ({key})")
        except RuntimeError:
            pass        # the window is closing (the focus moves while its widgets are already gone)

    def refresh_focus_chips(self) -> None:
        if hasattr(self, "_chips_timer"):
            self._chips_timer.start()

    def _fill_focus_chips(self) -> None:
        """Focus mode: the open connections of each window, on the title bar of its top-left terminal (one place,
        so a split tab does not show them twice)."""
        for tab in self.session_tabs():
            for p in tab.panes:
                p.frame.bar.set_chips([])
        if not self.focus_mode:
            return
        for tabs in self.tab_widgets():
            cur = tabs.currentWidget()
            if not isinstance(cur, SessionTab):
                continue
            here = [p for p in cur.panes if cur._explorer_for(p) is cur.explorer and p.frame.isVisible()]
            if not here:
                continue

            def corner(p, cur=cur):
                at = p.frame.mapTo(cur, QPoint(0, 0))
                return at.y(), at.x()
            first = min(here, key=corner)
            items = [(tr("Home screens"), False, lambda _c=False: self.show_home(page=""), "screens",
                      self.home_menu)]   # the management screens
            for i in range(tabs.count()):
                w = tabs.widget(i)
                if isinstance(w, SessionTab):
                    items.append((tabs.tabText(i), w is cur, lambda _c=False, t=tabs, w=w: t.setCurrentWidget(w)))
            first.frame.bar.set_chips(items)

    def toggle_explorer(self):
        """Show or hide the explorer in the active window only (the main window or a separate one)."""
        aw = QApplication.activeWindow()
        if isinstance(aw, detach.PaneWindow):
            aw.explorer.setVisible(aw.explorer.isHidden())     # a lone terminal window: its own explorer
            return
        tabs = aw.tabs if isinstance(aw, detach.TabWindow) else self.tabs
        show = not self.explorer_shown(tabs)
        if tabs is self.tabs:
            self.settings["show_explorer"] = show
            config.save_settings(self.settings)
        else:
            tabs.explorer_shown = show
        for i in range(tabs.count()):
            w = tabs.widget(i)
            if isinstance(w, SessionTab):
                w.explorer.setVisible(show)

    def go_to_tab(self, n: int):
        """Tab n of the active window (9 = the last one); Home is not counted in the main window."""
        aw = QApplication.activeWindow()
        tabs = aw.tabs if isinstance(aw, detach.TabWindow) else self.tabs
        first = 1 if tabs is self.tabs else 0
        count = tabs.count() - first
        if count <= 0:
            return
        idx = first + (count - 1 if n == 9 else n - 1)
        if idx < tabs.count():
            tabs.setCurrentIndex(idx)
            t = tabs.currentWidget()
            if isinstance(t, SessionTab) and t.active:
                t.active.setFocus()

    def show_shortcuts(self):
        from .dialogs import ShortcutsDialog
        ShortcutsDialog(self).exec()

    def _cycle(self, d):
        aw = QApplication.activeWindow()
        tabs = aw.tabs if isinstance(aw, detach.TabWindow) else self.tabs   # the tabs of the window in front
        n = tabs.count()
        if n:
            tabs.setCurrentIndex((tabs.currentIndex() + d) % n)
            t = self.current_tab()
            if t and t.active:
                t.active.setFocus()

    # ------------------------------------------------------------ fonts
    def _apply_font(self):
        self.settings["font_family"] = self.term_font.family()
        self.settings["font_size"] = self.term_font.pointSize()
        config.save_settings(self.settings)
        for w in self.session_tabs():
            for p in w.panes:
                p.set_font(self.term_font)

    def zoom_font(self, d: int):
        size = max(6, min(40, self.term_font.pointSize() + d))
        self.term_font.setPointSize(size)
        self._apply_font()

    def choose_font(self):
        ok, font = QFontDialog.getFont(self.term_font, self, tr("Terminal font"),
                                       QFontDialog.FontDialogOption.MonospacedFonts)
        if ok:
            self.term_font = pick_font(font.family(), font.pointSize())
            self._apply_font()

    def show_tunnels(self):
        self.goto_home_page("forwarding")

    def show_home(self, page: str = "start"):
        self._bring_forward()
        self.tabs.setCurrentWidget(self.home)
        if page:
            self.home.show_page(page)

    def _on_tab_changed(self, idx: int):
        w = self.tabs.widget(idx)
        if isinstance(w, SessionTab):
            self.last_session_tab = w
        elif w is self.home:
            self.home.refresh_current()
        self._apply_sessions_panel()

    def _apply_sessions_panel(self):
        """The session list on the left, on Home and next to the terminals alike (full, or folded to a slim
        strip); its width is remembered."""
        expanded = bool(self.settings.get("show_sessions", True))
        dock = self.sessions_dock
        dock.setVisible(True)
        if expanded:
            self.sessions_stack.setCurrentWidget(self.sessions_full)
            self.sessions_stack.setMaximumWidth(16777215)
            self.sessions_stack.setMinimumWidth(200)
            width = int(self.settings.get("sessions_width") or self.settings.get("host_tree_width") or 240)
            if abs(dock.width() - width) > 4 and not self._sessions_resizing:
                self.resizeDocks([dock], [max(200, min(600, width))], Qt.Orientation.Horizontal)
        else:
            self.sessions_stack.setCurrentWidget(self.sessions_strip)
            self.sessions_stack.setMinimumWidth(0)
            self.sessions_stack.setMaximumWidth(36)
            self.resizeDocks([dock], [36], Qt.Orientation.Horizontal)
        if hasattr(self, "sessions_act"):
            self.sessions_act.setChecked(expanded)

    def toggle_sessions_panel(self):
        self.settings["show_sessions"] = not bool(self.settings.get("show_sessions", True))
        self._apply_sessions_panel()

    def _snippet_target(self) -> "SessionTab | None":
        t = self.current_tab()
        if t is None and self.last_session_tab is not None and self.tab_widget_of(self.last_session_tab) is not None:
            t = self.last_session_tab
        return t

    def send_snippet(self, snip):
        tab = self._snippet_target()
        pane = (tab.active or tab.panes[0]) if tab and tab.panes else None
        if pane is None or pane.disconnected:
            QMessageBox.information(self, tr("Snippets"), tr("Open a connected terminal first."))
            return
        tabs = self.tab_widget_of(tab)
        if tabs is not None:
            tabs.setCurrentWidget(tab)
        pane.send_text(snip.text_to_send())
        pane.setFocus()

    def toggle_log(self):
        tab = self.current_tab()
        pane = (tab.active or tab.panes[0]) if tab and tab.panes else None
        if pane is None:
            QMessageBox.information(self, tr("Session log"), tr("Open a connected terminal first."))
            return
        if pane.logger is not None:
            pane.stop_log()
        else:
            pane.start_log()

    def open_log_folder(self):
        from . import sessionlog
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        d = Path(self.settings.get("log_dir") or sessionlog.default_dir())
        d.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    def start_tour(self, from_help: bool = False):
        from . import tour
        return tour.start(self, from_help=from_help)

    def open_app_log_folder(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(applog.log_dir())))

    def find_in_terminal(self):
        tab = self.current_tab()
        pane = (tab.active or tab.panes[0]) if tab and tab.panes else None
        if pane is not None:
            pane.open_search()

    def pick_snippet(self):
        if not self.snippets.snippets:
            QMessageBox.information(self, tr("Snippets"), tr("No snippets yet. Add one on Home → Snippets."))
            self.show_home("snippets")
            return
        d = SnippetPicker(self.snippets, self)
        if d.exec() and d.chosen:
            self.send_snippet(d.chosen)

    def quit_question(self) -> str:
        """What quitting would end, or "" when nothing is open (no need to ask)."""
        tabs = [t for t in self.session_tabs() if t.state in ("connected", "connecting")]
        tunnels = self.tunnels.running_count()
        if not tabs and not tunnels:
            return ""
        lines = []
        if tabs:
            lines.append(tr("{n} open connection(s) will be closed.", n=len(tabs)))
            windows = len(self.tab_windows) + sum(len(t.pane_windows) for t in self.session_tabs())
            if windows:
                lines.append(tr("This includes {n} separate window(s).", n=windows))
        if any(t.explorer.transfer_active() for t in tabs) or \
                any(win.explorer.transfer_active() for t in tabs for win in t.pane_windows):
            lines.append(tr("A file transfer is still running."))
        if tunnels:
            lines.append(tr("{n} port forwarding tunnel(s) will stop.", n=tunnels))
        return "\n".join(lines)

    def closeEvent(self, e):
        # ask first when quitting would end connections, transfers or tunnels (Settings can turn it off)
        if self.settings.get("confirm_quit", True) and not getattr(self, "_quitting", False):
            text = self.quit_question()
            if text:
                answer = QMessageBox.question(self, tr("Quit JeopsokHeyou"), tr("Quit JeopsokHeyou?") + "\n\n" + text,
                                              QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                              QMessageBox.StandardButton.Cancel)
                if answer != QMessageBox.StandardButton.Yes:
                    e.ignore()
                    return
        self._quitting = True
        self.tunnels.stop_all()
        config.save_settings(self.settings)
        for w in self.session_tabs():
            w.shutdown()
        for win in list(self.tab_windows):
            win.close_quietly()
        super().closeEvent(e)


def apply_dark_theme(app: QApplication):
    """Backward-compatible old name — apply the saved appearance/font settings."""
    st = config.load_settings()
    theme.manager.apply(app, st.get("theme", DEFAULT_THEME), st.get("ui_font", "default"))
