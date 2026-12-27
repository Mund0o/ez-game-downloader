"""Which games are on the wishlist, for the hearts on game cards."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal


class Wishes(QObject):
    changed = Signal()

    def __init__(self, actions):
        super().__init__(actions)
        self.actions, self.bridge = actions, actions.bridge
        self.keys: set[str] = set()
        self.apps: set[int] = set()

    def load(self) -> None:
        def got(d: dict) -> None:
            keys, apps = set(d["keys"]), set(d["apps"])
            if (keys, apps) != (self.keys, self.apps):
                self.keys, self.apps = keys, apps
                self.changed.emit()
        self.bridge.call(self.bridge.core.wishlist_keys(), got, owner=self)

    def has(self, group) -> bool:
        return group.key in self.keys or any(e.steam_app_id in self.apps for e in group.entries if e.steam_app_id)

    def toggle(self, group) -> None:
        def done(on: bool) -> None:
            self.load()
            self.actions.toasts.show("Added to your wishlist" if on else "Removed from your wishlist", group.title,
                                     "success" if on else "info")
        self.bridge.call(self.bridge.core.wishlist_toggle(group.primary.id), done,
                         lambda e: self.actions.fail("Wishlist", e), owner=self)
