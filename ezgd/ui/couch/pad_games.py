"""Which games work with a controller: asked in the order shown, for the Store's filter."""

from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer

from ezgd.ui.couch.part import CouchPart
from ezgd.ui.couch.words import T_STORE

if TYPE_CHECKING:
    from ezgd.ui.couch.window import CouchWindow


class PadGames(CouchPart):
    CTL_BATCH = 120                               # games answered from caches / ProtonDB's list per call
    CTL_SEARCHES = 3                              # titles looked up with Steam's search per call (1 s apart)

    def __init__(self, w: CouchWindow):
        super().__init__(w)
        self.controller: dict[str, dict] = {}         # game key → {"app", "controller", "pending"} (Store filter)
        self.ctl_version = 0                          # bumped whenever answers arrive
        self._ctl_queue: OrderedDict = OrderedDict()  # game key → (title, Steam App ID), in the order shown
        self._ctl_search: OrderedDict = OrderedDict() # the same, for titles that need Steam's search
        self._ctl_busy = self._ctl_searching = False

    def want_controller(self, groups) -> None:
        """Ask which of these games work with a controller, in the order shown: answers from what is known offline
        come in big batches; titles that need Steam's search go through a second, slower lane."""
        for g in groups:
            k = g.key
            if not k or k in self._ctl_queue or k in self._ctl_search:
                continue
            known = self.controller.get(k)
            if known is not None and not known.get("pending"):
                continue
            app = next((x.steam_app_id for x in g.entries if x.steam_app_id), None)
            self._ctl_queue[k] = (g.title, app)
        self._ctl_next()

    def _ctl_next(self) -> None:
        if self.w._exiting:
            return
        if not self._ctl_busy and self._ctl_queue:
            self._ctl_ask(self._ctl_queue, self.CTL_BATCH, 0, "_ctl_busy")
        if not self._ctl_searching and self._ctl_search:
            self._ctl_ask(self._ctl_search, self.CTL_SEARCHES, self.CTL_SEARCHES, "_ctl_searching")

    def _ctl_ask(self, queue: OrderedDict, n: int, searches: int, flag: str) -> None:
        batch = []
        for k in list(queue)[:n]:
            title, app = queue.pop(k)
            batch.append((k, title, app))
        setattr(self, flag, True)

        def done(res: dict) -> None:
            setattr(self, flag, False)
            later = []
            for k, info in res.items():
                if info.get("pending"):
                    later.append(next(b for b in batch if b[0] == k))
                    continue
                self.controller[k] = info
                if info.get("app") and k not in self.w.covers.title_apps:
                    self.w.covers.title_apps[k] = info["app"]       # its artwork too
            if searches:                                    # not searched yet (Steam asked to slow down): retry
                self._ctl_search = OrderedDict([(k, (t, a)) for k, t, a in later] + list(self._ctl_search.items()))
            else:                                           # needs Steam's search: the slow lane
                for k, t, a in later:
                    self._ctl_search.setdefault(k, (t, a))
            self.w.covers.load([i["app"] for i in res.values() if i.get("app")])
            self.ctl_version += 1
            store = self.w.pages.get(T_STORE)
            if store is not None and self.w.current_page() is store:
                store.items_changed()                       # repaints only when the screen changed
            if searches and len(later) == len(batch):
                setattr(self, flag, True)                   # no progress: wait a little
                QTimer.singleShot(5000, self.w, lambda: (setattr(self, flag, False), self._ctl_next()))
            else:
                self._ctl_next()

        def failed(_e) -> None:
            for k, title, app in batch:
                queue.setdefault(k, (title, app))
            QTimer.singleShot(5000, self.w, lambda: (setattr(self, flag, False), self._ctl_next()))
        self.bridge.call(self.bridge.core.controller_support(batch, searches), done, failed, owner=self.w)

    def checking_controllers(self) -> bool:
        return self._ctl_busy or self._ctl_searching or bool(self._ctl_queue) or bool(self._ctl_search)
