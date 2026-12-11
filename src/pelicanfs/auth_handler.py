"""
Copyright (C) 2026, Pelican Project, Morgridge Institute for Research

Licensed under the Apache License, Version 2.0 (the "License"); you
may not use this file except in compliance with the License.  You may
obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

from typing import Protocol

__all__ = ["AuthHandler", "get_auth_handler", "set_auth_handler"]


class AuthHandler(Protocol):
    """
    The user interface for the OIDC device flow, for a program that owns the screen (such as a TUI).

    The methods are called from the thread that runs the I/O, not the caller's thread,
    unless the filesystem is asynchronous: then it is the event loop thread, so a
    handler must not wait on that loop. An exception from ``show`` or ``ask_password``
    stops the flow.
    """

    def show(self, text: str, url: str | None = None) -> None:
        """Show one line of pelican output (no line ending). ``url`` is the device URL, if the line has one."""

    def ask_password(self, prompt: str) -> str | None:
        """Return the password for the local credential file, or None to cancel. This blocks the flow."""
        ...

    def cancelled(self) -> bool:
        """Polled while pelican runs (not during ``ask_password``). True stops the flow."""
        ...

    def finish(self, success: bool) -> None:
        """Called once when the flow ends. ``success`` tells if a token was obtained."""


_METHODS = ("show", "ask_password", "cancelled", "finish")
_handler: AuthHandler | None = None


def set_auth_handler(handler: AuthHandler | None) -> AuthHandler | None:
    """Set the handler for all filesystems in this process (None for the default). Returns the previous one."""
    global _handler
    if handler is not None:
        missing = [name for name in _METHODS if not callable(getattr(handler, name, None))]
        if missing:
            msg = f"An auth handler must have these methods: {', '.join(missing)}"
            raise TypeError(msg)
    previous, _handler = _handler, handler
    return previous


def get_auth_handler() -> AuthHandler | None:
    return _handler
