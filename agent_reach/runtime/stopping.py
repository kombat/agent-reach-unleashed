# -*- coding: utf-8 -*-
"""Clean up when another program asks this one to stop.

Python ends at once on SIGTERM or SIGHUP and skips every clean-up step, which
would leave a half-downloaded video behind. Turning the signal into a normal
exit lets those steps run.
"""

import signal


class Stopped(SystemExit):
    """Asked to stop: do not report it as a failed backend or try the next one."""


def _stop(signum, _frame) -> None:
    signal.signal(signum, signal.SIG_DFL)  # a second request ends the program at once
    raise Stopped(128 + signum)


def exit_cleanly_when_stopped() -> None:
    """Call from the main thread of the command-line program."""
    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        # Leave a signal alone when the caller chose to ignore it (nohup).
        if signum is not None and signal.getsignal(signum) == signal.SIG_DFL:
            signal.signal(signum, _stop)
