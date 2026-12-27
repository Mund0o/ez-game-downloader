"""Home: the newest games of every site, the games played last, and whether the sites answer."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from ezgd.catalog.search import group_duplicates
from ezgd.ui import theme
from ezgd.ui.widgets.common import Banner, button, label
from ezgd.ui.widgets.jump_back import JumpBack
from ezgd.ui.widgets.page_head import GAP, SIDE, PageHead, SearchBox
from ezgd.ui.widgets.showcase import GameShowcase
from ezgd.ui.widgets.sources_box import SourcesBox


class HomePage(QWidget):
    def __init__(self, actions, parent=None):
        super().__init__(parent)
        self.actions = actions
        self.bridge = actions.bridge
        go = actions.navigate.emit
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = PageHead()
        self.search = head.add(SearchBox("Search games on all your sites"), 1)
        self.search.returnPressed.connect(self._search)
        for b in (button("Search", variant="primary", on_click=self._search),
                  button("Add download", "plus", on_click=lambda: actions.add_download_dialog(self))):
            b.setFixedHeight(44)
            b.setStyleSheet("padding: 0px 20px; font-size: 10.8pt;")
            head.add(b)
        outer.addWidget(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(SIDE, 2, SIDE, 18)
        lay.setSpacing(GAP)
        self.system_banner = Banner("warning", "")
        self.system_banner.add_action("Fix it", lambda: go("system-check"), "settings")
        self.system_banner.hide()
        lay.addWidget(self.system_banner)

        self.recent = GameShowcase(actions, "Recently added", ("Browse all", "grid", lambda: go("games")), self)
        self.recent_note = self.recent.note_label
        self.recent.activated_group.connect(self._open)
        lay.addWidget(self.recent)

        bottom = QHBoxLayout()
        bottom.setSpacing(GAP)
        played = QFrame()
        played.setObjectName("card")
        pl = QVBoxLayout(played)
        pl.setContentsMargins(18, 14, 18, 12)
        pl.setSpacing(10)
        row = QHBoxLayout()
        row.addWidget(label("Jump back in", "h2"), 1)
        row.addWidget(button("Library", "library", on_click=lambda: go("library")))
        pl.addLayout(row)
        self.played = JumpBack(actions.covers)
        self.played.opened.connect(lambda eid: go(f"library:{eid}"))
        pl.addWidget(self.played)
        pl.addStretch(1)
        bottom.addWidget(played, 1)
        self.sources = SourcesBox()
        self.sources.setFixedWidth(300)
        bottom.addWidget(self.sources)
        lay.addLayout(bottom)
        lay.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

    def resizeEvent(self, e) -> None:                                            # noqa: N802
        super().resizeEvent(e)
        self.sources.setFixedWidth(230 if self.width() < 1000 else 300)
        self.recent.fit(self.height())

    # ---------------------------------------------------------------- data
    def load(self) -> None:
        core = self.bridge.core
        self.bridge.call(core.cached_recent(30), self._recent_cached, owner=self)
        # each source on its own, so a slow site does not hold up the others
        self._live_gen = getattr(self, "_live_gen", 0) + 1
        self._live: dict[str, object] = {}
        self._live_sources: set[str] = set()
        self._live_errors: dict[str, str] = {}
        for sid in list(theme.SOURCE_NAMES):
            self.bridge.call(core.latest(1, [sid]), lambda res, g=self._live_gen, s=sid: self._recent_live(res, g, s),
                             owner=self)
        self.load_sources()
        self.check_system()

    def check_system(self) -> None:
        self.bridge.call(self.bridge.core.system_status(), self._system, owner=self)

    def _system(self, st: dict) -> None:
        problems = []
        if st["missing_required"]:
            problems.append(f"{', '.join(st['missing_required'])} is missing, so downloaded RAR archives cannot "
                            f"be extracted")
        if not st["can_run_windows_games"]:
            problems.append("nothing that can run Windows games (umu-launcher or Steam's Proton) is installed")
        self.system_banner.setVisible(bool(problems))
        if problems:
            self.system_banner.set_text("Setup is incomplete: " + "; ".join(problems) + ". One click installs "
                                        "everything.")

    def load_sources(self) -> None:
        self.bridge.call(self.bridge.core.get_sources(), self.sources.show_sources, owner=self)

    def _recent_cached(self, games) -> None:
        self._cached_recent = list(games or [])
        if games and not self.recent.model_.groups:
            self.recent.set_groups(group_duplicates(games))
            self.recent_note.setText("Looking for newer ones…")

    def _recent_live(self, res, gen: int | None = None, sid: str | None = None) -> None:
        if gen is not None and gen != self._live_gen:
            return
        if sid is not None:
            self._live_sources.add(sid)
        for g in res.games:
            self._live.setdefault(g.id, g)
        self._live_errors.update(res.errors)
        # sources that have not answered yet keep their cached games until they do
        waiting = [g for g in getattr(self, "_cached_recent", []) if g.source not in self._live_sources]
        games = sorted({**{g.id: g for g in waiting}, **self._live}.values(), key=lambda g: g.sort_time,
                       reverse=True)
        if games:
            self.recent.set_groups(group_duplicates(games))
        pending = len(set(theme.SOURCE_NAMES) - self._live_sources)
        if not self._live_errors:
            err_summary, err_tip = "", ""
        elif len(self._live_errors) == 1:
            k, v = next(iter(self._live_errors.items()))
            err_summary = f", {theme.source_name(k)} does not answer"
            err_tip = f"{theme.source_name(k)}: {v}"
        else:
            err_summary = f", {len(self._live_errors)} sites do not answer"
            err_tip = "\n".join(f"{theme.source_name(k)}: {v}" for k, v in self._live_errors.items())
        self.recent_note.setToolTip(err_tip)
        self.recent_note.setText("The newest games from all your sites" + err_summary)
        if not pending:
            self.load_sources()

    def set_library(self, entries) -> None:
        self.played.set_entries(entries)

    def _search(self) -> None:
        q = self.search.text().strip()
        if q:
            self.actions.navigate.emit("games:" + q)

    def apply_card_size(self, key: str) -> None:
        self.recent.set_card_size(key)

    def hide_ids(self, ids: set[str]) -> None:
        self.recent.hide_ids(ids)

    def refresh_installed(self) -> None:
        self.recent.set_installed(self.actions.installed_keys)

    def _open(self, group) -> None:
        from ezgd.ui.dialogs.game_details import GameDetailsDialog
        GameDetailsDialog(self.actions, group, self).exec()
