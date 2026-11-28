"""Run callables on Cura's Qt main thread from HTTP worker threads."""

import sys
import threading


class MainThreadTimeout(Exception):
    """The main thread did not run the call in time (Cura busy or a modal dialog is open)."""


class MainThreadDispatcher:
    def __init__(self, post, is_main_thread=None, default_timeout=30.0):
        """
        :param post: callable(func) that schedules ``func()`` on the main thread
            (``Application.callLater`` in Cura). Must be thread-safe.
        :param is_main_thread: callable() -> bool. Defaults to comparing with
            ``threading.main_thread()``, which is Qt's GUI thread in Cura.
        """
        self._post = post
        self._is_main_thread = is_main_thread or (lambda: threading.current_thread() is threading.main_thread())
        self._default_timeout = default_timeout

    def run(self, func, *args, timeout=None, **kwargs):
        """Call ``func(*args, **kwargs)`` on the main thread and return its result.

        Exceptions raised by ``func`` are re-raised in the calling thread.
        """
        if self._is_main_thread():
            return func(*args, **kwargs)

        done = threading.Event()
        box = {}

        def runner():
            try:
                box["result"] = func(*args, **kwargs)
            except BaseException:  # re-raised in the caller's thread
                box["error"] = sys.exc_info()[1]
            finally:
                done.set()

        self._post(runner)
        wait = self._default_timeout if timeout is None else timeout
        if not done.wait(wait):
            raise MainThreadTimeout(
                "Cura's main thread did not respond within %.0f s. Cura may be busy, or a dialog may be open "
                "in the Cura window waiting for input." % wait
            )
        if "error" in box:
            raise box["error"]
        return box.get("result")
