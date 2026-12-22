from __future__ import annotations

import sys
from pathlib import Path

import deferimport

# Before anything of pymux loads, so every import under it is lazy:
# completion spends 60% fewer instructions, a frame none more.
# `DEFERIMPORT=eager` turns it off. hypothesis and asyncssh register
# themselves on import. Lillecarl/pyterm#698. olefile is optional to
# Pillow, which loads a plugin in a `try` and drops it on ImportError:
# lazy, the missing module failed later, outside that `try`, and
# `Image.open` raised on a file that was no image. truststore's
# `__init__` imports `from ._api` and then runs `del _api`, a name only
# an eager import binds: lazy, every HTTPS client that httpx2 made in
# the server raised NameError (a pymux-ai plugin's).
#
# The virtualenv's build writes every rewrite into its own `share`, so
# no start parses a module on the server's loop: the user's cache is
# keyed by the virtualenv's path, which every build moves, and a cold
# start took 5.8 s against 0.5 s warm.
deferimport.install("deny=hypothesis,asyncssh,olefile,truststore", prebuilt=Path(sys.prefix) / "share" / "deferimport")
