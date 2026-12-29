"""Couch mode: a full-screen, controller-friendly library.

``window.py`` is the window; its parts (``part.py``) and the full-screen pages (``page.py``) have a file each."""

from ezgd.ui.couch.window import CouchGLWindow, CouchWindow, gpu_available, make_couch
from ezgd.ui.couch.words import (T_DOWNLOADS, T_FRIENDS, T_HOME, T_LIBRARY, T_SETTINGS, T_STORE, T_WISHLIST, TABS,
                                 X_INDEX)

__all__ = ["CouchGLWindow", "CouchWindow", "gpu_available", "make_couch", "TABS", "X_INDEX", "T_HOME", "T_LIBRARY",
           "T_STORE", "T_WISHLIST", "T_FRIENDS", "T_DOWNLOADS", "T_SETTINGS"]
