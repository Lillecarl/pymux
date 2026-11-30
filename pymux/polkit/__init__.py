"""
pymux as the polkit authentication agent of the logind session it runs
in, so a privileged request from a pane, a job or a window pane asks the
person in a box, the way a desktop asks in a dialog. Lillecarl/pyterm#1093.

Four layers, each blind to the ones above it:

- `conversation`: the PAM conversation with polkit's helper, as lines.
- `requests`: a request, and the run that holds its conversation.
- `policy`: who sees a request and who may answer it, from the options.
- `agent`: the D-Bus side. The only module that imports dbus-fast.

The box a client draws lives in `pymux/layout/auth_box.py`.
"""

from __future__ import annotations
