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

__lazy_modules__ = {
    "asyncio",
    "cachetools",
    "collections.abc",
    "copy",
    "email.utils",
    "fsspec.mapping",
    "fsspec.utils",
    "functools",
    "inspect",
    "pathlib",
    "pelican_webdav_client",
    "re",
    "threading",
    "types",
    "urllib.parse",
    "weakref",
    f"{__spec__.parent}",
    f"{__spec__.parent}.dir_header_parser",
    f"{__spec__.parent}.exceptions",
    f"{__spec__.parent}.log_utils",
    f"{__spec__.parent}.token_generator",
    f"{__spec__.parent}.transfer_stats",
}

import asyncio
import contextvars
import functools
import inspect
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from copy import copy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, TypeVar, cast, overload

import aiohttp
import cachetools
import fsspec.implementations.http as fshttp
from fsspec.asyn import AsyncFileSystem, sync, sync_wrapper
from fsspec.callbacks import DEFAULT_CALLBACK, Callback
from fsspec.mapping import FSMap
from fsspec.utils import glob_translate
from pelican_webdav_client import Client, InvalidResponseError, MethodNotAllowedError, NotFoundError, Resource, ResponseError, trace_config

from . import checksum
from .dir_header_parser import (
    DirectorResponse,
    get_collections_url,
    parse_director_response,
)
from .exceptions import (
    BadDirectorResponse,
    ChecksumMismatch,
    ChecksumMissing,
    DirectorError,
    InvalidDestinationURL,
    InvalidListing,
    InvalidMetadata,
    NamespaceNotFound,
    NoAvailableSource,
    NoCollectionsUrl,
)
from .log_utils import TRACE, TokenForLog, log_operation, redact_exception, redact_query, trace
from .token_generator import TokenGenerator, TokenOperation, _is_path_prefix
from .transfer_stats import TransferStats, _ByteCounter, _host_of, _TransferRecorder

logger = logging.getLogger("fsspec.pelican")

T = TypeVar("T")
_HTTPReadFile = fshttp.HTTPFile | fshttp.HTTPStreamFile | fshttp.AsyncStreamFile


# The most caches one read tries before it gives up and raises the last error.
MAX_CACHE_ATTEMPTS = 5

# How long before a generated token's expiry it is retired and a new one generated. A
# token sent right at its expiry would be expired by the time it reaches the server.
TOKEN_REFRESH_MARGIN = timedelta(seconds=60)
# True while PelicanFileSystem._put is running, so _makedirs can recognize fsspec's internal
# call and skip it rather than raising. A ContextVar rather than an instance attribute so that
# concurrent puts on a shared filesystem cannot see each other's state.
_put_in_progress: contextvars.ContextVar[bool] = contextvars.ContextVar("pelicanfs_put_in_progress", default=False)
_audit_veto: contextvars.ContextVar[list[Exception] | None] = contextvars.ContextVar("pelicanfs_audit_veto", default=None)


@contextmanager
def _audit_errors() -> Iterator[None]:
    """Preserve audit exceptions across error handling in fsspec and bulk operations."""
    errors = _audit_veto.get()
    if errors is None:
        errors = []
    token = _audit_veto.set(errors)
    try:
        if errors:
            raise errors[0]
        yield
    finally:
        _audit_veto.reset(token)
        if errors:
            raise errors[0]


def _audit(event: str, *args: object) -> None:
    errors = _audit_veto.get()
    if errors:
        raise errors[0]
    try:
        sys.audit(event, *args)
    except Exception as error:
        if errors is not None:
            errors.append(error)
        raise


def _audit_generator(func: Callable[..., AsyncGenerator[T, None]]) -> Callable[..., AsyncGenerator[T, None]]:
    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> AsyncGenerator[T, None]:
        iterator = func(*args, **kwargs)
        try:
            while True:
                try:
                    with _audit_errors():
                        item = await anext(iterator)
                except StopAsyncIteration:
                    return
                yield item
        finally:
            await iterator.aclose()

    return wrapper


@dataclass
class NamespaceInfo:
    """Information about a namespace including cache manager and director response"""

    cache_manager: "_CacheManager"
    director_response: DirectorResponse | None = None


class _AccessResp:
    """
    A class representing a cache response.

    Include's the full html request path, called access_path, which is a the cache's url
    and the namespace prefix. It also includes whether the access was successful and
    an error string if it exists
    """

    def __init__(self, path: str, success: bool, error: str | None = None) -> None:
        self.access_path = redact_query(path)
        self.success = success
        self.error = error

    def __repr__(self) -> str:
        if self.error:
            return f"{{NamespacePath: {self.access_path}, Success: {self.success}, Error: {self.error}}}"
        return f"{{NamespacePath: {self.access_path}, Success: {self.success}}}"


class _AccessStats:
    def __init__(self) -> None:
        """
        Manage the cache access stats

        For each namespace path, keep a list of the last three cache responses, including the
        full cache url plus the object path, a boolean which is true if the access was
        successful and false otherwise, and an optional error string if the access returned an error
        """
        self.data: dict[str, list[_AccessResp]] = {}

    def add_response(self, namespace_path: str, response: _AccessResp) -> None:
        """
        Add the most recent _CacheResp to for the namespace path, removing the oldest response if
        there are more than three responses already
        """
        if namespace_path not in self.data:
            self.data[namespace_path] = []

        if len(self.data[namespace_path]) >= 3:
            self.data[namespace_path].pop(0)

        self.data[namespace_path].append(response)

    def get_responses(self, namespace_path: str) -> tuple[list[_AccessResp], bool]:
        """
        Get the last three responses to requests for this object
        """
        if namespace_path in self.data:
            return self.data[namespace_path], True
        return [], False

    def print(self) -> None:
        """
        Print the Access Stats in a readable format
        """
        for key, value in self.data.items():
            print(f"{key}: {' '.join(map(str, value))}")  # noqa: T201


class _CacheManager:
    """
    Manage a list of caches.

    Each entry in the namespace has an associated list of caches that are willing
    to provide services to the client.  As the caches are used, if they timeout
    or otherwise cause errors, they should be skipped for future operations.
    """

    def __init__(self, cache_list: Iterable[str], director_response: DirectorResponse | None = None) -> None:
        """
        Construct a new cache manager from an ordered list of cache URLs.
        The cache URL is assumed to have the form of:
            scheme://hostname[:port]
        e.g., https://cache.example.com:8443 or http://cache2.example.com

        The list ordering is assumed to be the order of preference; the first cache
        in the list will be used until it's explicitly noted as bad.

        Args:
            cache_list: List of cache URL strings
            director_response: DirectorResponse object containing namespace information
        """
        self._lock = threading.Lock()
        self._cache_list: list[str] = []
        self.director_response = director_response
        # Work around any bugs where the director may return the same cache twice
        cache_set: set[str] = set()
        for cache_url in cache_list:
            cache_str = _host_of(cache_url)
            if cache_str in cache_set:
                continue
            cache_set.add(cache_str)
            self._cache_list.append(cache_str)

    def get_url(self, obj_name: str) -> str:
        """
        Given an object name, return the currently-preferred cache
        """
        with self._lock:
            if not self._cache_list:
                msg = f"No caches left for {obj_name}"
                raise NoAvailableSource(msg)

            return urllib.parse.urljoin(self._cache_list[0], obj_name)

    def bad_cache(self, cache_url: str) -> None:
        """
        Remove the given cache_url from the list of possible caches to try
        """
        bad_cache_url = _host_of(cache_url)
        with self._lock:
            if bad_cache_url in self._cache_list:
                self._cache_list.remove(bad_cache_url)


async def _log_request_start(_session: aiohttp.ClientSession, context: SimpleNamespace, _params: aiohttp.TraceRequestStartParams) -> None:
    context.start = time.perf_counter()


async def _log_request_redirect(_session: aiohttp.ClientSession, _context: SimpleNamespace, params: aiohttp.TraceRequestRedirectParams) -> None:
    logger.debug("HTTP %s %s -> %s to %s", params.method, params.url, params.response.status, params.response.headers.get("Location"))


async def _log_request_end(_session: aiohttp.ClientSession, context: SimpleNamespace, params: aiohttp.TraceRequestEndParams) -> None:
    logger.debug("HTTP %s %s -> %s in %.3fs", params.method, params.url, params.response.status, time.perf_counter() - context.start)


async def _log_request_exception(_session: aiohttp.ClientSession, context: SimpleNamespace, params: aiohttp.TraceRequestExceptionParams) -> None:
    logger.debug("HTTP %s %s failed after %.3fs: %s: %s", params.method, params.url, time.perf_counter() - context.start, type(params.exception).__name__, params.exception)


def _log_requests() -> aiohttp.TraceConfig:
    """
    Return a trace config that logs each HTTP request at DEBUG.

    The duration runs to the response headers, so it does not include reading the body.
    """
    trace_config = aiohttp.TraceConfig()
    trace_config.on_request_start.append(_log_request_start)
    trace_config.on_request_redirect.append(_log_request_redirect)
    trace_config.on_request_end.append(_log_request_end)
    trace_config.on_request_exception.append(_log_request_exception)
    return trace_config


@asynccontextmanager
async def get_webdav_client(options: Mapping[str, Any]) -> AsyncIterator[Client]:
    """
    Yield a WebDAV client for the host in "options", closing it on the way out.

    Recognised options are "hostname", the base URL to talk to, "token", the bearer token
    to authenticate with, "verify_ssl", which defaults to verifying, and "trace_configs",
    further aiohttp trace configs for the session.

    "verify_ssl" is handed to aiohttp as the request's "ssl" argument, so it takes a
    boolean or anything else aiohttp accepts there, including an ssl.SSLContext - which is
    how the test suite points a client at its own CA.

    The client reads or releases every response before its methods return, so nothing is
    left holding a connection between calls. The session carries the client's trace config,
    so a call also waits for the connections of the redirect hops aiohttp follows.
    """
    # The client leaves a session it is given to its owner, so the session, which carries
    # the trace configs, is closed here
    try:
        async with (
            aiohttp.ClientSession(trace_configs=[_log_requests(), trace_config(), *options.get("trace_configs", ())]) as session,
            Client(options["hostname"], token=options["token"], ssl=options.get("verify_ssl", True), session=session) as client,
        ):
            yield client
    finally:
        logger.debug("WebDAV client closed")


def _webdav_path(url: str) -> str:
    """
    The decoded path of `url`. The WebDAV client encodes paths itself and takes "%" literally.
    urlsplit keeps a ";" in the last segment, which urlparse would split off.
    """
    return urllib.parse.unquote(urllib.parse.urlsplit(url).path)


def _listed_path(resource: Resource) -> str:
    """
    The URL-encoded path of `resource`, the form every path here takes. Characters that
    are legal in a URL path stay readable. ";" is encoded because urlparse splits on it.
    """
    return urllib.parse.quote(resource.path, safe="/:@!$&'()*+,=")


def _not_a_collection(error: Exception) -> bool:
    """
    Whether `error`, from a PROPFIND of a path's trailing-slash form, says the path is
    not a collection: it is missing, or it is an object, which origins answer with a 500
    or with a success that is not a multistatus.
    """
    match error:
        case NotFoundError() | InvalidResponseError() | ResponseError(status=500):
            return True
    return False


def _resource_entry(name: str, resource: Resource) -> dict[str, Any]:
    """
    Describe `resource` in fsspec's info form, under `name`, for both ls() and info().
    The modification time is given in the forms each has always used: "modified" a naive
    UTC datetime, "mtime" an RFC 1123 GMT string. "mtime" is rendered from the parsed
    getlastmodified, so a server sending another format still gets RFC 1123 back.
    """
    modified, mtime = None, ""
    if resource.modified:
        utc = resource.modified.astimezone(UTC)
        modified, mtime = utc.replace(tzinfo=None), format_datetime(utc, usegmt=True)
    return {
        "name": name,
        "type": "directory" if resource.is_collection else "file",
        "size": resource.size or 0,
        "mimetype": resource.content_type or "",
        "modified": modified,
        "mtime": mtime,
    }


def _path_arg_splitter(func: Callable[..., Any]) -> Callable[[tuple[Any, ...], dict[str, Any]], tuple[Any, tuple[Any, ...]]]:
    """
    Build a function that pulls `func`'s path argument out of a call, however it was passed.

    The decorators below rewrite that argument into a url before handing the call on, so
    they need it whether the caller passed it positionally or by name. fsspec's public
    API allows both -- fs.exists(path="/ns/obj") is as valid as fs.exists("/ns/obj") --
    so reaching for args[0] raises IndexError on a perfectly legal call.
    """
    # The first parameter after self is the path in every function these decorators wrap
    name = list(inspect.signature(func).parameters)[1]

    def split(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, tuple[Any, ...]]:
        if args:
            return args[0], args[1:]
        try:
            return kwargs.pop(name), ()
        except KeyError:
            msg = f"{func.__name__}() missing required argument: '{name}'"
            raise TypeError(msg) from None

    return split


def _traced(func: Callable[..., Awaitable[T]]) -> Callable[..., Coroutine[Any, Any, T]]:
    """Run a filesystem coroutine as a logged operation, named after the function."""
    split_path_arg = _path_arg_splitter(func)

    @functools.wraps(func)
    async def wrapper(self: "PelicanFileSystem", *args: Any, **kwargs: Any) -> T:
        target, rest = split_path_arg(args, kwargs)
        with _audit_errors(), log_operation(func.__name__, target):
            return await func(self, target, *rest, **kwargs)

    return wrapper


def _counted_operation(func: Callable[..., Awaitable[T]]) -> Callable[..., Coroutine[Any, Any, T]]:
    """Count a filesystem coroutine as one operation in the transfer stats, retries included."""

    @functools.wraps(func)
    async def wrapper(self: "PelicanFileSystem", *args: Any, **kwargs: Any) -> T:
        with self._transfers.operation():
            return await func(self, *args, **kwargs)

    return wrapper


def sync_generator(async_gen_func: Callable[..., AsyncIterator[T]], obj: AsyncFileSystem | None = None) -> Callable[..., Iterator[T]]:
    """Wrap an async generator method into a sync generator."""

    @functools.wraps(async_gen_func)
    def wrapper(*args: Any, **kwargs: Any) -> Iterator[Any]:
        if obj:
            self = obj
        else:
            self = args[0]
            args = args[1:]
        agen = async_gen_func(self, *args, **kwargs)
        while True:
            try:
                item = sync(self.loop, agen.__anext__)
            except StopAsyncIteration:
                break
            yield item

    return wrapper


# The WebDAV client lets aiohttp's transport errors through unwrapped
_RETRYABLE_ERRORS = (aiohttp.ClientError, ConnectionError, TimeoutError)


def _error_text(error: BaseException) -> str:
    """Return the message of error, or its type name if the message is blank, as for TimeoutError()."""
    return str(error).strip() or type(error).__name__


def _is_retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def _underlying_error(error: BaseException) -> BaseException | None:
    """Return the error that a FileNotFoundError from fsspec's _info or pelicanfs wraps."""
    return error.__cause__ if isinstance(error, FileNotFoundError) else error


def _namespace_not_found_message(url: str, path: str) -> str:
    return f"Director returned HTTP 404 for {redact_query(url)}: no namespace of the federation serves {path}"


def _http_status(error: BaseException | None) -> int | None:
    """Return the HTTP status that error reports, if any."""
    match error:
        case aiohttp.ClientResponseError(status=status) | ResponseError(status=status):
            return status
    return None


def _cache_failure(error: BaseException) -> BaseException | None:
    """
    Return the failure behind error if another cache could succeed, else None.

    As in the Go client's IsRetryable, connection failures, timeouts, 429 and 5xx are
    retryable. Other 4xx, a missing object and local errors are not.
    """
    failure = _underlying_error(error)
    status = _http_status(failure)
    if status is not None:
        return failure if _is_retryable_status(status) else None
    return failure if isinstance(failure, (*_RETRYABLE_ERRORS, ChecksumMismatch)) else None


def _url_origin(url: object) -> tuple[str, str | None, int | None]:
    """Return the scheme, host and port of `url`, with the default port filled in."""
    parts = urllib.parse.urlsplit(str(url))
    return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)


def _audit_url(url: str) -> str:
    """Remove the query and credentials from a path or URL. A query can carry an authz token."""
    parts = urllib.parse.urlsplit(url)
    return parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment="").geturl()


class PelicanFileSystem(AsyncFileSystem):
    """
    Access a pelican namespace as if it were a file system.

    This exposes a filesystem-like API (ls, cp, open, etc.) on top of pelican

    It works by composing with an http fsspec. Whenever a function call
    is made to the PelicanFileSystem, it will call out to the director to get
    an appropriate url for the given call. This url is then passed on to the
    http fsspec which will handle the actual logic of the function.

    NOTE: Once a url is passed onto the http fsspec, that url will be the one
    used for all sub calls within the http fsspec.
    """

    protocol = "pelican"

    # What an osdf:// URL keeps after _strip_protocol, to name the OSDF federation
    _osdf_prefix = "osdf://"

    def __init__(
        self,
        federation_discovery_url: str = "",
        direct_reads: bool = False,
        preferred_caches: list[str] | None = None,
        asynchronous: bool = False,
        loop: asyncio.AbstractEventLoop | None = None,
        get_webdav_client: Callable[[dict[str, Any]], AbstractAsyncContextManager[Client]] = get_webdav_client,
        oidc_timeout_seconds: int = 300,
        pty_buffer_size: int = 1024,
        select_timeout: float = 0.1,
        verify_checksums: bool = True,
        require_checksums: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(self, asynchronous=asynchronous, loop=loop, **kwargs)

        self.get_webdav_client = get_webdav_client
        self._namespace_cache: cachetools.TTLCache[str, _CacheManager] = cachetools.TTLCache(maxsize=50, ttl=15 * 60)
        self._namespace_lock = threading.Lock()
        self._access_stats = _AccessStats()
        self._transfers = _TransferRecorder()

        headers = kwargs.get("headers") or {}
        self.token = next((value for name, value in headers.items() if name.lower() == "authorization"), None)
        # Expiry of a token this filesystem generated itself. None means no expiry is
        # known, which covers both "no token" and a token the caller supplied in headers;
        # a caller-supplied token is never re-checked here.
        self._token_expiry: datetime | None = None
        # Caches and origins that serve a require-token namespace. Only these get the token.
        self._token_origins: set[tuple[str, str | None, int | None]] = set()

        request_options = copy(kwargs)
        self.use_listings_cache = request_options.pop("use_listings_cache", False)

        # The internal filesystem
        # IMPORTANT: We need to disable caching for HTTPFileSystem to avoid shared state
        # issues. Without skip_instance_cache=True, multiple PelicanFileSystem instances
        # could share the same HTTPFileSystem, causing method binding conflicts.
        self.http_file_system = fshttp.HTTPFileSystem(asynchronous=asynchronous, loop=loop, skip_instance_cache=True, **kwargs)
        self._install_token_hook()

        if federation_discovery_url and not federation_discovery_url.endswith("/"):
            federation_discovery_url = federation_discovery_url + "/"
        self.discovery_url = federation_discovery_url
        self.director_url = ""

        self.direct_reads = direct_reads
        self.preferred_caches = preferred_caches

        # OIDC device flow configuration
        self.oidc_timeout_seconds = oidc_timeout_seconds
        self.pty_buffer_size = pty_buffer_size
        self.select_timeout = select_timeout

        # As in the Go client: get and put compare checksums with the server when it sends them
        self.verify_checksums = verify_checksums or require_checksums
        self.require_checksums = require_checksums

        # These are all not implemented in the http fsspec and as such are not implemented in the pelican fsspec
        # They will raise NotImplementedErrors when called. (mkdir/makedirs are handled by our own
        # overrides below, because fsspec's defaults for those are silent no-ops rather than errors.)
        self._rm_file = self.http_file_system._rm_file
        self._cp_file = self.http_file_system._cp_file
        self._pipe_file = self.http_file_system._pipe_file

        # Overwrite the httpsfs _ls_real call with ours with ours
        self.http_file_system._ls_real = self._ls_real
        self.http_file_system._ls = self._ls_from_http
        self.http_file_system._walk = _audit_generator(self.http_file_system._walk)

    # Note this is a class method because it's overwriting a class method for the AbstractFileSystem
    @overload
    @classmethod
    def _strip_protocol(cls, path: str) -> str: ...

    @overload
    @classmethod
    def _strip_protocol(cls, path: list[str]) -> list[str]: ...

    @classmethod
    def _strip_protocol(cls, path: str | list[str]) -> str | list[str]:
        """
        Keep the federation in the path, so that _check_fspath reads the result like the original.

        fsspec calls this before the path reaches _check_fspath, and removing the scheme
        would turn the first component of the path into a hostname. Like for HTTP, a URL
        stays a URL. Only the osdf://host/path spelling changes, to osdf:///host/path.
        """
        if isinstance(path, list):
            return [cls._strip_protocol(p) for p in path]
        if path.startswith("osdf://"):
            namespace_path = path[7:]
            return cls._osdf_prefix + (namespace_path if namespace_path.startswith("/") else f"/{namespace_path}")
        return path

    @classmethod
    def _get_kwargs_from_urls(cls, path: str) -> dict[str, Any]:
        """
        Give the federation of a pelican://host/... URL to the constructor.

        Then fsspec makes one cached instance for each federation, and the instance
        keeps its federation when it is pickled.
        """
        parsed = urllib.parse.urlparse(path)
        if parsed.scheme != "pelican" or not parsed.netloc:
            return {}
        # The same form that _check_fspath gives
        return {"federation_discovery_url": parsed._replace(path="/", fragment="", query="", params="").geturl()}

    @staticmethod
    def _remove_host_from_path(path: str) -> str:
        parsed_url = urllib.parse.urlparse(path)
        updated_url = parsed_url._replace(netloc="", scheme="")
        return urllib.parse.urlunparse(updated_url)

    @staticmethod
    def _remove_host_from_paths(paths: Any, inplace: bool = False) -> Any:
        """Remove the host from a path, list, or dict of paths.

        If `inplace` is True, modify the input paths in-place, mainly to support
        `walk` operations where the caller needs to be able to modify the dirnames
        object (second entry in walk tuple) before the iteration continues.
        """
        if isinstance(paths, list):
            if not inplace:
                paths = list(paths)
            for i, path in enumerate(paths):
                paths[i] = PelicanFileSystem._remove_host_from_paths(path)

        if isinstance(paths, dict):
            if "name" in paths:
                path = paths["name"]
                paths["name"] = PelicanFileSystem._remove_host_from_path(path)
                if "url" in paths:
                    url = paths["url"]
                    paths["url"] = PelicanFileSystem._remove_host_from_path(url)
                    return paths
            else:
                if not inplace:
                    paths = paths.copy()
                for key in list(paths):
                    new_key = PelicanFileSystem._remove_host_from_path(key)
                    new_item = PelicanFileSystem._remove_host_from_paths(paths.pop(key))
                    paths[new_key] = new_item
                return paths

        if isinstance(paths, str):
            return PelicanFileSystem._remove_host_from_path(paths)

        return paths

    def _get_token(self) -> str | None:
        """
        Returns the token for the given namespace location
        """
        if self.token:
            return self.token.removeprefix("Bearer ")
        return None

    def _webdav_options(self, url: str) -> dict[str, Any]:
        """
        Connection options for a webdav client rooted at `url`'s host.
        """
        parts = urllib.parse.urlparse(url)
        return {
            "hostname": f"{parts.scheme}://{parts.netloc}",
            "token": self._get_token(),
            "trace_configs": [self._transfers.trace_config],
        }

    def _get_token_operation(self, func_name: str) -> TokenOperation:
        """
        Determine the token operation based on the function being called.

        Args:
            func_name: Name of the function being called

        Returns:
            TokenOperation: The appropriate token operation for the function
        """
        # Read operations. These are the names that actually reach this function --
        # decorated functions arrive as func.__name__, the rest are passed as literal
        # strings at their call sites. Unknown names default to read below.
        read_operations = {
            "_cat_file",
            "_checksums",
            "_exists_via_cache",
            "_info",
            "_info_from_cache",
            "_get_file_from_cache",
            "_is_collection",
            "get_working_cache",
            "_ls",
            "_find",
            "_isfile",
            "open",
            "open_async",
        }

        # Write operations (if any are implemented)
        write_operations = {"_put_file"}

        if func_name in read_operations:
            return TokenOperation.TokenRead
        if func_name in write_operations:
            return TokenOperation.TokenWrite
        # Default to read for unknown operations
        return TokenOperation.TokenRead

    def _install_token_hook(self) -> None:
        """
        Make each session of the HTTP filesystem call `_add_token_header` before a request.

        fsspec only forwards its request kwargs on some paths and a per-call `headers`
        replaces them, so the header is added in aiohttp, after all of that. A custom
        `get_client` must pass its keyword arguments to `aiohttp.ClientSession`.

        This is set after construction to keep the hook out of `storage_options`, and the
        hook holds a weak reference because fsspec keeps the session alive until the HTTP
        filesystem is collected, which a strong reference here would prevent.
        """
        add_token_header = weakref.WeakMethod(self._add_token_header)

        async def on_request_start(_session: aiohttp.ClientSession, _context: object, params: aiohttp.TraceRequestStartParams) -> None:
            if (add := add_token_header()) is not None:
                add(params)

        trace_config = aiohttp.TraceConfig()
        trace_config.on_request_start.append(on_request_start)
        client_kwargs = self.http_file_system.client_kwargs
        self.http_file_system.client_kwargs = {**client_kwargs, "trace_configs": [*client_kwargs.get("trace_configs", ()), trace_config, _log_requests(), self._transfers.trace_config]}

    def _add_token_header(self, params: aiohttp.TraceRequestStartParams) -> None:
        """Add the current token to a request for a token origin, unless the request has its own."""
        token = self._get_token()
        if token and "Authorization" not in params.headers and _url_origin(params.url) in self._token_origins:
            params.headers["Authorization"] = f"Bearer {token}"

    def _token_is_expiring(self) -> bool:
        return self._token_expiry is not None and self._token_expiry <= datetime.now(UTC) + TOKEN_REFRESH_MARGIN

    async def _handle_token_generation(self, url: str, director_response: DirectorResponse, operation: TokenOperation) -> str | None:
        """
        Handle token generation if required by the director response.

        Args:
            url: The destination URL
            director_response: The director response containing namespace information
            operation: The token operation type

        Returns:
            str: The generated token or None if no token is required
        """
        if not director_response or not director_response.x_pel_ns_hdr:
            return None

        if not director_response.x_pel_ns_hdr.require_token:
            return None

        _audit("pelicanfs.token.prepare", _audit_url(url), operation.name)
        self._token_origins.add(_url_origin(url))

        # A token we generated earlier is only good until it expires; once it has, or is
        # about to, forget it so a fresh one is generated below instead of being sent
        # until the server rejects it.
        if self._token_is_expiring():
            logger.debug("Remembered token expires at %s, regenerating for %s", self._token_expiry, url)
            self.token = None
            self._token_expiry = None

        # Check if we already have a token, either from kwargs headers or generated earlier
        existing_token = self._get_token()
        if logger.isEnabledFor(TRACE):
            trace(logger, "_handle_token_generation path=%s token=%s", urllib.parse.urlsplit(url).path, TokenForLog(existing_token))
        if existing_token:
            logger.debug("Using existing token from headers for %s", url)
            return existing_token

        # Outside the try, which would swallow a hook's veto
        _audit("pelicanfs.token.acquire", _audit_url(url), operation.name)
        try:
            # Ensure director URL is set (for token generation validation)
            await self._set_director_url()

            # Construct pelican:// URL for OIDC device flow
            pelican_url = None
            if self.discovery_url and url:
                # Extract federation host from discovery URL
                parsed_discovery = urllib.parse.urlparse(self.discovery_url)
                federation_host = parsed_discovery.netloc

                # Extract path from the data URL
                parsed_url = urllib.parse.urlparse(url)
                path = parsed_url.path

                # Construct pelican://<federation-host>/<path>
                pelican_url = f"pelican://{federation_host}{path}"
                logger.debug("Constructed pelican URL for token generation: %s", pelican_url)

            # Create token generator with OIDC configuration
            token_generator = TokenGenerator(
                destination_url=url,
                dir_resp=director_response,
                operation=operation,
                pelican_url=pelican_url,
                oidc_timeout_seconds=self.oidc_timeout_seconds,
                pty_buffer_size=self.pty_buffer_size,
                select_timeout=self.select_timeout,
            )

            # Get token (TokenContentIterator will automatically discover token location)
            token = token_generator.get_token()
            trace(logger, "generated token=%s", TokenForLog(token))
            if token:
                self.token = f"Bearer {token}"
                # Remember when it expires so the check above can retire it in time
                self._token_expiry = token_generator.token.Expiry if token_generator.token else None
            else:
                logger.warning("token_generator.get_token returned falsy value: %r", token)
            return token
        except Exception as e:
            logger.warning("Failed to generate token for %s: %s", url, _error_text(e))
            trace(logger, "token generation failed", exc_info=True)
            return None

    def get_access_data(self) -> _AccessStats:
        """
        Return the access stats represeting all the recent accesses of each namespace path
        using the PelicanFS object
        """
        return self._access_stats

    def get_transfer_stats(self) -> TransferStats:
        """
        Return the request counts, success rates, and data rate of this object so far.
        """
        return self._transfers.snapshot()

    async def _discover_federation_metadata(self, disc_url: str) -> dict[str, Any]:
        """
        Returns the json response from a GET call to the metadata discovery url of the federation
        """
        # Parse the url for federation discovery
        logger.debug("Running federation discovery...")
        discovery_url = urllib.parse.urlparse(disc_url)
        discovery_url = discovery_url._replace(scheme="https", path="/.well-known/pelican-configuration")
        _audit("pelicanfs.discover", _audit_url(discovery_url.geturl()))
        session = await self.http_file_system.set_session()
        async with session.get(discovery_url.geturl()) as resp:
            if resp.status != 200:
                msg = redact_query(f"Federation discovery at {discovery_url.geturl()} returned HTTP {resp.status}")
                logger.error("%s", msg)
                raise InvalidMetadata(msg)
            return await resp.json(content_type="")

    async def get_director_headers(self, fileloc: str, origin: bool = False) -> Mapping[str, str]:
        """
        Returns the header response from a GET call to the director
        """
        path = urllib.parse.urlsplit(fileloc).path
        if fileloc[0] == "/":
            fileloc = fileloc[1:]

        if not self.director_url:
            logger.debug("Director URL not set, geting from discovery url")
            metadata_json = await self._discover_federation_metadata(self.discovery_url)
            # Ensure the director url has a '/' at the end
            director_url = metadata_json.get("director_endpoint")
            if not director_url:
                msg = redact_query(f"No director_endpoint in the metadata for {self.discovery_url}")
                logger.error("%s", msg)
                raise InvalidMetadata(msg)

            if not director_url.endswith("/"):
                director_url = director_url + "/"
            self.director_url = director_url

        logger.debug("Getting headers from director: %s", self.director_url)
        if origin:  # noqa: SIM108
            url = urllib.parse.urljoin(self.director_url, "/api/v1.0/director/origin/") + fileloc
        else:
            url = urllib.parse.urljoin(self.director_url, fileloc)
        session = await self.http_file_system.set_session()
        async with session.get(url, allow_redirects=False) as resp:
            if resp.status == 404:
                msg = _namespace_not_found_message(url, path)
                # A normal answer for exists()
                logger.debug("%s", msg)
                raise NamespaceNotFound(msg)
            if resp.status >= 400:
                msg = f"Director returned HTTP {resp.status} for {redact_query(url)}"
                logger.error("%s", msg)
                raise DirectorError(msg)
            return resp.headers

    async def get_working_cache(self, fileloc: str) -> tuple[str, DirectorResponse]:
        """
        Returns a tuple of (cache url, director_response) for the given namespace location
        """
        namespace = None
        logger.debug("Choosing a cache for %s...", fileloc)
        fparsed = urllib.parse.urlsplit(fileloc)
        known = self._known_cache(fileloc)
        if known is not None:
            logger.debug("Found previously working cache: %s", known[0])
            return known

        # Calculate the list of applicable caches; this takes into account the
        # preferredCaches for the filesystem.  If '+' is a preferred cache, we
        # add all the director-provided caches to the list (doing a round of de-dup)
        logger.debug("No previous working cache found, finding a new one")
        cache_list: list[str] = []

        # Always check with director to get namespace information and require-token
        try:
            headers = await self.get_director_headers(fileloc)
        except DirectorError:
            # Preferred caches do not depend on the director's answer
            if not self.preferred_caches:
                raise
            headers = {}
        director_response = parse_director_response(headers)

        # Extract data directly from director_response
        namespace = director_response.x_pel_ns_hdr.namespace if director_response.x_pel_ns_hdr else ""

        if self.preferred_caches:
            # Use preferred caches if specified
            cache_list = [urllib.parse.urlparse(urllib.parse.urljoin(cache, fileloc))._replace(query=fparsed.query).geturl() if cache != "+" else "+" for cache in self.preferred_caches]
            # If '+' is in preferred caches, merge with director-provided caches
            if "+" in self.preferred_caches:
                old_cache_list = cache_list
                cache_list = []
                cache_set: set[str] = set()
                new_caches = [urllib.parse.urlparse(server)._replace(query=fparsed.query).geturl() for server in director_response.object_servers]
                for cache in old_cache_list:
                    if cache == "+":
                        for new_cache_url in new_caches:
                            if new_cache_url not in cache_set:
                                cache_set.add(new_cache_url)
                                cache_list.append(new_cache_url)
                    else:
                        cache_set.add(cache)
                        cache_list.append(cache)
                if not cache_list:
                    cache_list = new_caches
        else:
            # Use director-provided caches
            cache_list = [urllib.parse.urlparse(server)._replace(query=fparsed.query).geturl() for server in director_response.object_servers]

        require_token = bool(director_response.x_pel_ns_hdr and director_response.x_pel_ns_hdr.require_token)
        refused_token: list[str] = []
        failures: list[str] = []

        while cache_list:
            updated_url = cache_list[0]
            # Timeout response in seconds - the default response is 5 minutes
            timeout = aiohttp.ClientTimeout(total=5)
            logger.debug("Finding a working cache...")
            session = await self.http_file_system.set_session()

            # Handle token generation for cache requests if required
            if require_token:
                operation = self._get_token_operation("get_working_cache")
                await self._handle_token_generation(updated_url, director_response, operation)

            try:
                logger.debug("Checking to see if the cache at %s is working and returns a valid response code", updated_url)
                async with session.head(updated_url, timeout=timeout) as resp:
                    # A 404 or an auth error is an answer from a working cache, and
                    # the request that follows reports it to the caller. A cache that
                    # refuses a token may lack the issuer's keys, so try the others first.
                    if require_token and resp.status in {401, 403}:
                        refused_token.append(updated_url)
                    elif not _is_retryable_status(resp.status):
                        logger.debug("Cache found (status %d)", resp.status)
                        break
                    failure = f"HTTP {resp.status}"
            except _RETRYABLE_ERRORS as e:
                failure = redact_query(_error_text(e))
            failures.append(f"{redact_query(updated_url)}: {failure}")
            logger.warning("Cache probe failed for %s", failures[-1])
            cache_list = cache_list[1:]

        # If no other cache works, the caller sees the auth error from the first of these
        cache_list += refused_token

        if not cache_list:
            detail = "; ".join(failures) or "the director listed no caches"
            msg = f"No working cache for {fparsed.path}: {detail}"
            logger.error("%s", msg)
            raise NoAvailableSource(msg)

        working_url = cache_list[0]
        with self._namespace_lock:
            self._namespace_cache[namespace] = _CacheManager(cache_list, director_response)

        return working_url, director_response

    async def get_origin_url(self, fileloc: str) -> tuple[str, DirectorResponse]:
        """
        Returns a tuple of (origin url, director_response) for the given namespace location
        """
        headers = await self.get_director_headers(fileloc, origin=True)
        origin = headers.get("Location")
        if not origin:
            msg = f"The director listed no origin for {urllib.parse.urlsplit(fileloc).path}"
            raise NoAvailableSource(msg)

        # Parse the headers to get the full director response
        director_response = parse_director_response(headers)

        return origin, director_response

    async def _set_director_url(self) -> None:
        if not self.director_url:
            metadata_json = await self._discover_federation_metadata(self.discovery_url)
            # Ensure the director url has a '/' at the end
            director_url = metadata_json.get("director_endpoint")
            if not director_url:
                msg = redact_query(f"No director_endpoint in the metadata for {self.discovery_url}")
                raise InvalidMetadata(msg)

            if not director_url.endswith("/"):
                director_url = director_url + "/"
            self.director_url = director_url

    async def get_dirlist_url(self, fileloc: str) -> tuple[str, DirectorResponse]:
        """
        Returns a tuple of (dirlist url, director_response) for the given namespace location
        """
        logger.debug("Finding the collections endpoint for %s...", fileloc)

        # Check for cached namespace info (similar to get_working_cache). urlsplit keeps a
        # ";" in the last segment, which urlparse would split off.
        fparsed = urllib.parse.urlsplit(fileloc)
        namespace_info = self._get_prefix_info(fparsed.path)

        if namespace_info and namespace_info.cache_manager.director_response:
            # We have cached director response, extract collections URL from it
            director_response = namespace_info.cache_manager.director_response
            collections_url = director_response.x_pel_ns_hdr.collections_url if director_response.x_pel_ns_hdr else None
        else:
            # No cache, query the director
            await self._set_director_url()
            url = urllib.parse.urljoin(self.director_url, fileloc)

            # Timeout response in seconds - the default response is 5 minutes
            timeout = aiohttp.ClientTimeout(total=5)
            session = await self.http_file_system.set_session()
            async with session.request("PROPFIND", url, timeout=timeout, allow_redirects=False) as resp:
                if "Link" not in resp.headers:
                    if resp.status == 404:
                        msg = _namespace_not_found_message(url, fparsed.path)
                        logger.debug("%s", msg)
                        raise NamespaceNotFound(msg)
                    msg = f"Director returned HTTP {resp.status} with no Link header for {redact_query(url)}"
                    raise BadDirectorResponse(msg)
                collections_url = get_collections_url(resp.headers)

                # Parse the headers to get the full director response
                director_response = parse_director_response(resp.headers)

                # Cache the director response for future use
                namespace = director_response.x_pel_ns_hdr.namespace if director_response.x_pel_ns_hdr else ""
                if namespace:
                    with self._namespace_lock:
                        existing = self._namespace_cache.get(namespace)
                        # Cache if namespace doesn't exist or existing entry has no director_response
                        if not existing or not existing.director_response:
                            self._namespace_cache[namespace] = _CacheManager(existing._cache_list if existing else [], director_response)

        if not collections_url:
            msg = f"No collections endpoint found for {fparsed.path}"
            # Not an error in itself: info() and isdir() go on without one
            logger.debug("%s", msg)
            raise NoCollectionsUrl(msg)

        dirlist_url = urllib.parse.urljoin(collections_url, fparsed.path)
        director_response.location = dirlist_url

        return dirlist_url, director_response

    async def _collections_url(self, path: str, operation: str) -> str:
        """
        The collections-endpoint url for the namespace path `path`, with any token the
        request needs already in place. `operation` names the caller, for the token's
        scope. Raises NoCollectionsUrl if the namespace has no collections endpoint.
        """
        url, director_response = await self.get_dirlist_url(path)
        _audit("pelicanfs.list", _audit_url(path), _audit_url(url))
        await self._handle_token_generation(url, director_response, self._get_token_operation(operation))
        return url

    def _get_prefix_info(self, path: str) -> NamespaceInfo | None:
        """
        Get information about the namespace for a given path.
        Returns None if no namespace information is available.
        """
        with self._namespace_lock:
            # Find the longest matching prefix
            for prefix in sorted(self._namespace_cache.keys(), key=len, reverse=True):
                if _is_path_prefix(path, prefix.rstrip("/")):
                    cache_manager = self._namespace_cache.get(prefix)
                    if cache_manager:
                        return NamespaceInfo(cache_manager, cache_manager.director_response)
                    break
        return None

    def _known_cache(self, fileloc: str) -> tuple[str, DirectorResponse] | None:
        """
        Return the current cache for fileloc from memory, or None if the namespace
        is unknown or has no caches left.
        """
        fparsed = urllib.parse.urlsplit(fileloc)
        try:
            cached_url, director_response = self._match_namespace(fparsed.path)
        except NoAvailableSource:
            # Namespace exists but cache list is empty (e.g., from get_dirlist_url caching)
            logger.debug("Namespace found but no caches available")
            return None
        if not cached_url or director_response is None:
            return None
        # _CacheManager keeps bare scheme://host entries, so a namespace hit
        # comes back without the query string the caller asked for. Put it back:
        # it can carry an authz token, and dropping it turns an authorized
        # request into an unauthorized one.
        if fparsed.query:
            cached_url = urllib.parse.urlparse(cached_url)._replace(query=fparsed.query).geturl()
        return cached_url, director_response

    def _match_namespace(self, fileloc: str) -> tuple[str | None, DirectorResponse | None]:
        """
        Search for a matching namespace and return both the cache URL and requires_token status
        """
        logger.debug("Searching memory for matching namespace for %s...", fileloc)
        namespace_info = self._get_prefix_info(fileloc)
        if not namespace_info:
            return None, None

        cache_url = namespace_info.cache_manager.get_url(fileloc)
        logger.debug("Matching namespace found, using cache at %s", cache_url)
        return cache_url, namespace_info.cache_manager.director_response

    def _record_failed_access(self, url: str, e: BaseException) -> None:
        """Add a failed access to the stats. A missing object is not a failed access."""
        if not isinstance(e, FileNotFoundError):
            self._access_stats.add_response(urllib.parse.urlsplit(url).path, _AccessResp(url, False, redact_query(_error_text(e))))

    def _bad_cache(self, url: str, e: BaseException) -> None:
        """
        Given a URL of a cache transfer that failed, record
        the corresponding cache as a "bad cache" in the namespace
        cache.
        """
        redact_exception(e)
        logger.debug("Marking cache at %s as bad: %s", url, e)
        path = urllib.parse.urlsplit(url).path
        bad_cache = _host_of(url)

        self._record_failed_access(url, e)

        namespace_info = self._get_prefix_info(path)
        if not namespace_info:
            return
        namespace_info.cache_manager.bad_cache(bad_cache)

    @staticmethod
    def _dirlist_dec(func: Callable[..., Awaitable[T]]) -> Callable[..., Coroutine[Any, Any, T]]:
        """
        Decorator function which, when given a namespace location, get the url for the dirlist location from the headers
        and uses that url for the given function. It then normalizes the paths or list of paths returned by the function

        This is for functions which need to retrieve information from origin directories such as "find", "ls", "info", etc.
        """
        split_path_arg = _path_arg_splitter(func)

        async def wrapper(self: "PelicanFileSystem", *args: Any, **kwargs: Any) -> T:
            raw_path, rest = split_path_arg(args, kwargs)
            data_url = await self._collections_url(self._check_fspath(raw_path), func.__name__)
            logger.debug("Running %s with url: %s", func, data_url)
            return await func(self, data_url, *rest, **kwargs)

        functools.update_wrapper(wrapper, func)
        return _traced(wrapper)

    @_dirlist_dec
    async def _ls(self, path: str, detail: bool = True, **kwargs: Any) -> Any:
        """
        This _ls call will mimic the httpfs _ls call and call our version of _ls_real
        """
        return self._remove_host_from_paths(await self._ls_cached(path, detail))

    async def _ls_from_http(self, url: str, detail: bool = True, **kwargs: Any) -> Any:
        """
        This _ls is called from HTTPFileSystem and receives a cache URL.
        We need to convert it to a namespace path and then to a collections URL.
        Note: We do NOT remove hosts from the results because HTTPFileSystem needs
        full URLs to download files.
        """

        # Extract the path from the URL
        parsed = urllib.parse.urlsplit(url)
        path = parsed.path
        trace(logger, "_ls_from_http path=%s", path)

        collections_url = await self._collections_url(path, "_ls")

        return await self._ls_cached(collections_url, detail)

    async def _ls_cached(self, url: str, detail: bool) -> Any:
        """
        List the collections URL `url` through the listings cache. As in fsspec, the cache
        always holds the detailed listing, so one entry serves both values of `detail`.
        """
        out: list[dict[str, Any]] | set[str]
        if self.use_listings_cache and url in self.dircache:
            out = self.dircache[url]
        else:
            out = cast("list[dict[str, Any]] | set[str]", await self._ls_real(url, detail=True))
            self.dircache[url] = out
        if isinstance(out, set):
            # An object
            return out
        if not detail:
            return sorted({self._remove_host_from_path(item["name"]) for item in out})
        # _remove_host_from_paths changes the dicts in place, so give out copies
        return [dict(item) for item in out]

    async def _ls_real(self, url: str, detail: bool = True, client: Client | None = None) -> list[dict[str, Any]] | list[str] | set[str]:
        """
        This _ls_real uses a webdavclient listing rather than an https call. This lets pelicanfs identify whether an object
        is a file or a collection. This is important for functions which are expected to recurse or walk the collection url
        such as find/glob/walk
        """
        # ignoring URL-encoded arguments
        logger.debug(url)
        parts = urllib.parse.urlparse(url)
        base_url = f"{parts.scheme}://{parts.netloc}"

        # If a client is provided, use it; otherwise, create one
        if client is None:
            async with self.get_webdav_client(self._webdav_options(url)) as client_ctx:
                return await self._ls_real(url, detail=detail, client=client_ctx)

        # Now that we have a client, we can proceed with the listing
        remote_dir = _webdav_path(url)
        try:
            resources = await client.list(remote_dir)
        except (ResponseError, InvalidResponseError) as e:
            if not _not_a_collection(e):
                raise
            # Either an object or nothing at all
            if await client.exists(remote_dir.removesuffix("/")):
                return set()
            raise FileNotFoundError from e

        # A recursive get() turns listed names into local paths, so a ".." in one could
        # write outside the destination. Nothing is named "..", so no listing needs one.
        # A ".." in a path the caller passes is the caller's choice, and is not checked.
        #
        # A listing also names only what is inside the collection it lists. The client
        # resolves a relative href before we see it, so "../../x" arrives with no ".."
        # left in it and is caught here instead, as a name outside the collection.
        inside = f"{remote_dir.rstrip('/')}/"
        for resource in resources:
            if ".." in resource.path.split("/"):
                msg = f'The listing of {redact_query(url)} names {resource.path!r}, which has a ".." in it'
                raise InvalidListing(msg)
            if not resource.path.startswith(inside):
                msg = f"The listing of {redact_query(url)} names {resource.path!r}, which is outside the collection"
                raise InvalidListing(msg)

        if detail:
            # A resource's path carries a trailing slash exactly when it is a collection
            return [_resource_entry(f"{base_url}{_listed_path(resource)}", resource) for resource in resources]
        return sorted({_listed_path(resource) for resource in resources})

    async def _isdir(self, path: str) -> bool:
        """
        Whether `path` is a collection. Accepts any path a caller may pass; the work is
        done by _is_collection, which needs a namespace path.
        """
        return await self._is_collection(self._check_fspath(path))

    async def _is_collection(self, path: str) -> bool:
        """
        Whether the namespace path `path` names a collection.

        We ask the resource what it is rather than listing it, because a webdav listing
        leaves out the collection itself: an empty collection lists as nothing, which
        is indistinguishable from an object. Asking directly also costs one small
        request instead of a whole listing.
        """
        try:
            list_url = await self._collections_url(path, "_is_collection")
        except (NoCollectionsUrl, NamespaceNotFound):
            # No collections endpoint means nothing in this namespace can be listed,
            # so nothing in it is usefully a collection
            return False

        # Probe the trailing-slash form: origins answer a collection's slash form
        # directly and reject an object's with a 500 -- the same convention _ls_real
        # keys on to tell the two apart
        probe_path = f"{_webdav_path(list_url).removesuffix('/')}/"
        async with self.get_webdav_client(self._webdav_options(list_url)) as client:
            try:
                return await client.is_collection(probe_path)
            except (ResponseError, InvalidResponseError) as e:
                # A 405 is something PROPFIND cannot describe, which is no collection
                # either. Any other failure must not quietly classify the path as "not
                # a collection".
                if _not_a_collection(e) or isinstance(e, MethodNotAllowedError):
                    return False
                raise

    @_traced
    async def _find(self, path: str, maxdepth: int | None = None, withdirs: bool = False, **kwargs: Any) -> Any:
        path = self._check_fspath(path)
        data_url, director_response = await self.get_dirlist_url(path)
        if withdirs:
            # fsspec checks the root's type before it starts the walk.
            _audit("pelicanfs.list", _audit_url(path), _audit_url(data_url))
        await self._handle_token_generation(data_url, director_response, self._get_token_operation("_find"))
        results = await self.http_file_system._find(data_url, maxdepth, withdirs, **kwargs)
        return self._remove_host_from_paths(results)

    @_traced
    async def _glob(self, path: str, maxdepth: int | None = None, **kwargs: Any) -> list[str] | dict[str, dict[str, Any]]:
        """
        Find files by glob-matching.

        This implementation is based of the one in HTTPSFileSystem,
        except it cleans the path url of double '//' and checks for
        the dirlisthost ahead of time
        """
        logger.debug("Starting glob...")
        if maxdepth is not None and maxdepth < 1:
            msg = "maxdepth must be at least 1"
            raise ValueError(msg)

        ends_with_slash = path.endswith("/")
        path = self._check_fspath(path)
        append_slash_to_dirname = ends_with_slash or path.endswith(("/**", "/*"))
        idx_star = path.find("*") if path.find("*") >= 0 else len(path)
        idx_brace = path.find("[") if path.find("[") >= 0 else len(path)

        min_idx = min(idx_star, idx_brace)

        detail = kwargs.pop("detail", False)

        if not fshttp.has_magic(path):
            if await self._exists(path, **kwargs):
                if not detail:
                    return [path]
                return {path: await self._info(path, **kwargs)}
            if not detail:
                return []  # glob of non-existent returns empty
            return {}
        if "/" in path[:min_idx]:
            min_idx = path[:min_idx].rindex("/")
            root = path[: min_idx + 1]
            depth = path[min_idx + 1 :].count("/") + 1
        else:
            root = ""
            depth = path[min_idx + 1 :].count("/") + 1

        if "**" in path:
            if maxdepth is not None:
                idx_double_stars = path.find("**")
                depth_double_stars = path[idx_double_stars:].count("/") + 1
                depth = depth - depth_double_stars + maxdepth
            else:
                depth = None

        logger.debug("Running find within glob with root=%s", root)
        allpaths = await self._find(root, maxdepth=depth, withdirs=True, detail=True, **kwargs)

        pattern = glob_translate(path + ("/" if ends_with_slash else ""))
        pattern = re.compile(pattern)

        out = {(p.rstrip("/") if not append_slash_to_dirname and info["type"] == "directory" and p.endswith("/") else p): info for p, info in sorted(allpaths.items()) if pattern.match(p.rstrip("/"))}

        if detail:
            return out

        return list(out)

    @_traced
    async def _du(self, path: str, total: bool = True, maxdepth: int | None = None, **kwargs: Any) -> int | dict[str, int]:
        # Don't use @_dirlist_dec here because http_file_system._du will call
        # _walk which calls _ls_from_http which handles the collections URL conversion
        path = self._check_fspath(path)
        return await self.http_file_system._du(path, total, maxdepth, **kwargs)

    @_traced
    async def _isfile(self, path: str) -> bool:
        path = self._check_fspath(path)
        try:
            items = await self._ls_real(await self._collections_url(path, "_isfile"), detail=False)
        except (FileNotFoundError, ValueError, InvalidListing):
            # No namespace, nothing to list, or a listing refused for what it names --
            # and a listing with names in it is a collection's
            return False
        if items:
            # A non-empty listing is a collection
            return False
        # An empty listing is an object or an *empty* collection -- a webdav listing
        # excludes the collection itself -- so ask the resource's own type
        return not await self._is_collection(urllib.parse.urlsplit(path).path)

    # Not using a decorator because it requires a yield
    async def _walk(self, path: str, maxdepth: int | None = None, on_error: str = "omit", **kwargs: Any) -> AsyncIterator[tuple[str, Any, Any]]:
        path = self._check_fspath(path)
        list_url, _director_response = await self.get_dirlist_url(path)
        async with self.get_webdav_client(self._webdav_options(list_url)) as client:
            async for url, dirs, files in self.http_file_system._walk(
                list_url,
                maxdepth=maxdepth,
                on_error=on_error,
                client=client,
                **kwargs,
            ):
                yield (
                    self._remove_host_from_path(cast("str", url)),
                    self._remove_host_from_paths(dirs, inplace=True),
                    self._remove_host_from_paths(files, inplace=True),
                )

    def walk(self, path: str, maxdepth: int | None = None, topdown: bool = True, on_error: str | Callable[[OSError], None] = "omit", **kwargs: Any) -> Generator[Any, None, None]:
        """Preserve hook exceptions in fsspec's synchronous walker."""
        iterator = super().walk(path, maxdepth=maxdepth, topdown=topdown, on_error=cast("Any", on_error), **kwargs)
        try:
            while True:
                try:
                    with _audit_errors():
                        item = next(iterator)
                except StopIteration:
                    return
                yield item
        finally:
            iterator.close()

    fastwalk = sync_generator(_walk)

    def _next_cache_after_failure(self, path: str, failed_url: str, error: Exception, attempt: int) -> tuple[str, DirectorResponse] | None:
        """
        Return the cache to retry on after error, marking the cache behind failed_url
        as bad if it is to blame. attempt counts the attempts of this request so far.

        An expired token is not the cache's fault: the request repeats on the same
        cache, and the retry generates a new token.

        Returns None when the request should not be retried: direct reads, an error
        that _cache_failure rejects, the MAX_CACHE_ATTEMPTS limit, or no cache left for
        the namespace. Only caches already in memory are considered; rediscovery would
        hand back the cache that just failed. Reads are idempotent, so repeating them
        on another cache is safe.
        """
        redact_exception(error)
        if isinstance(_underlying_error(error), aiohttp.ClientPayloadError):
            self._transfers.add_body_failure(failed_url)
        if self.direct_reads:
            return None
        failure = _cache_failure(error)
        if failure is not None:
            self._bad_cache(failed_url, failure)
        else:
            self._record_failed_access(failed_url, error)
            if _http_status(_underlying_error(error)) not in {401, 403} or not self._token_is_expiring():
                return None
        if attempt >= MAX_CACHE_ATTEMPTS:
            logger.debug("Tried %d caches for %s, giving up", attempt, path)
            return None
        retry = self._known_cache(path)
        if retry is None:
            logger.debug("No further cache to retry %s on", path)
            return None
        logger.warning("Cache %s failed for %s (%s); retrying on %s", failed_url, path, _error_text(failure or error), retry[0])
        return retry

    async def _with_cache_retry(self, path: str, operation: TokenOperation, attempt: Callable[[str], Awaitable[T]]) -> T:
        """
        Call attempt(data_url) on the current cache, moving to the next cache on failure.
        Records a successful access and returns attempt's result.
        """
        data_url, director_response = await (self.get_origin_url(path) if self.direct_reads else self.get_working_cache(path))
        tries = 1
        while True:
            # Outside the try below: a hook's veto says nothing about the cache
            _audit("pelicanfs.read", _audit_url(path), _audit_url(data_url))
            await self._handle_token_generation(data_url, director_response, operation)
            try:
                result = await attempt(data_url)
                break
            except Exception as e:
                retry = self._next_cache_after_failure(path, data_url, e, tries)
                if retry is None:
                    raise
                data_url, director_response = retry
                tries += 1
        if not self.direct_reads:
            self._access_stats.add_response(path, _AccessResp(data_url, True))
        return result

    async def _retarget_after_failure(self, fp: _HTTPReadFile, path: str, error: Exception, attempt: int) -> bool:
        """
        Point an open fsspec http file at the next cache after a read failed. Range-based
        files resume at the current offset. A streaming file can only be restarted before
        any data was read: its response is dropped, and the next read opens a new one.
        Prepares the token for the next cache. Returns False when the read should not be
        retried.
        """
        retry = self._next_cache_after_failure(path, fp.url, error, attempt)
        if retry is None:
            return False
        url, director_response = retry
        match fp:
            case fshttp.HTTPFile():
                pass
            case fshttp.AsyncStreamFile(loc=0) | fshttp.HTTPStreamFile(loc=0):
                if fp.r is not None:
                    fp.r.close()
                    fp.r = None
            case _:
                return False
        _audit("pelicanfs.read", _audit_url(path), _audit_url(url))
        await self._handle_token_generation(url, director_response, self._get_token_operation("open"))
        fp.url = url
        return True

    @staticmethod
    async def _open_stream_response(fp: fshttp.HTTPStreamFile | fshttp.AsyncStreamFile) -> aiohttp.ClientResponse:
        """
        Start the GET behind an fsspec stream file, as fsspec does, but close the response
        if its status is an error: a retry can reach this once per cache.
        """
        session = await fp.fs.set_session()
        r = await session.get(fp.fs.encode_url(fp.url), **fp.kwargs).__aenter__()
        try:
            fp.fs._raise_not_found_for_status(r, fp.url)
        except BaseException:
            r.close()
            raise
        return r

    def _io_wrapper(self, fp: fshttp.HTTPFile | fshttp.HTTPStreamFile, path: str) -> Callable[..., bytes]:
        """
        Wrap fp.read so a failure marks the cache as bad and the read is retried
        on the next cache.
        """
        read = fp.read

        @self._transfers.operation()
        def io_wrapper(*args: Any, **kwargs: Any) -> bytes:
            tries = 1
            while True:
                try:
                    with self._transfers.cache_active(_host_of(fp.url)):
                        if isinstance(fp, fshttp.HTTPStreamFile) and fp.r is None:
                            fp.r = sync(self.loop, self._open_stream_response, fp)
                        result = read(*args, **kwargs)
                except Exception as e:
                    if not sync(self.loop, self._retarget_after_failure, fp, path, e, tries):
                        raise
                    tries += 1
                else:
                    if tries > 1:
                        self._access_stats.add_response(path, _AccessResp(fp.url, True))
                    self._transfers.add_read(len(result), _host_of(fp.url))
                    return result

        return io_wrapper

    def _async_io_wrapper(self, fp: fshttp.AsyncStreamFile, path: str) -> Callable[..., Awaitable[bytes]]:
        """
        Async counterpart of _io_wrapper.
        """
        read = fp.read

        @self._transfers.async_operation()
        async def io_wrapper(*args: Any, **kwargs: Any) -> bytes:
            tries = 1
            while True:
                try:
                    with self._transfers.cache_active(_host_of(fp.url)):
                        if fp.r is None:
                            fp.r = await self._open_stream_response(fp)
                        result = await read(*args, **kwargs)
                except Exception as e:
                    if not await self._retarget_after_failure(fp, path, e, tries):
                        raise
                    tries += 1
                else:
                    if tries > 1:
                        self._access_stats.add_response(path, _AccessResp(fp.url, True))
                    self._transfers.add_read(len(result), _host_of(fp.url))
                    return result

        return io_wrapper

    def _validate_discovery_url(self, discovery_str: str) -> None:
        """
        Validate that the given discovery URL matches the filesystem's discovery URL.
        If no discovery URL is set, set it to the given value.
        Raises InvalidMetadata if the URLs don't match.
        """
        if not self.discovery_url:
            self.discovery_url = discovery_str
            # Pickle and to_json rebuild the filesystem from storage_options
            self.storage_options = {**self.storage_options, "federation_discovery_url": discovery_str}
        elif self.discovery_url != discovery_str:
            msg = redact_query(f"Discovery URL {self.discovery_url} does not match {discovery_str}")
            logger.error("%s", msg)
            raise InvalidMetadata(msg)

    def _check_fspath(self, path: str) -> str:
        """
        Given a path, check that if it is a URL, that the scheme is pelican:// or osdf:// and return
        the path component of the URL. If the path is an absolute path (starts with /), return it unchanged.
        Relative paths are treated as pelican URLs where the first component is the hostname.
        """
        logger.debug("Ensuring that %s is a pelican compatible path...", path)
        parsed = urllib.parse.urlparse(path)
        discovery_url = None

        if parsed.scheme == "osdf":
            # Handle osdf:// URLs - these always use the OSDF federation
            discovery_url = "pelican://osg-htc.org/"
            self._validate_discovery_url(discovery_url)
            # osdf:///path parses as: scheme='osdf', netloc='', path='/path'
            path = parsed.path
            if parsed.netloc:
                # Handle malformed osdf://host/path by treating netloc as part of path
                path = f"/{parsed.netloc}{parsed.path}"
        elif parsed.scheme == "pelican":
            discovery_url = parsed._replace(path="/", fragment="", query="", params="").geturl()
            self._validate_discovery_url(discovery_url)
            path = parsed.path
        elif parsed.scheme != "":
            msg = f"Invalid scheme: {parsed.scheme} - only pelican:// and osdf:// are supported"
            raise InvalidDestinationURL(msg)
        elif path and not path.startswith("/"):
            # When path has no scheme and is not absolute (e.g., "host.example.com/path"),
            # treat it as a pelican URL where the first component is the hostname
            # This is necessary because some upstream libraries (e.g., xarray) will pass in a path and
            # hostname without a scheme.
            pelican_url = urllib.parse.urlparse("pelican://" + path)
            discovery_url = pelican_url._replace(path="/", fragment="", query="", params="").geturl()
            self._validate_discovery_url(discovery_url)
            path = pelican_url.path
        else:
            # Path has no scheme, so the filesystem object must have a discovery URL
            if not self.discovery_url:
                msg = "No discovery URL set"
                raise InvalidMetadata(msg)
            discovery_url = self.discovery_url

        # A URL with no path component is the root of the federation
        path = path or "/"
        logger.debug("Compatible path: %s", path)
        return path

    @overload
    def _check_fspaths(self, path: str) -> str: ...

    @overload
    def _check_fspaths(self, path: Iterable[str]) -> list[str]: ...

    def _check_fspaths(self, path: str | Iterable[str]) -> str | list[str]:
        """
        _check_fspath over a single path or a list of paths, preserving which was given.
        """
        if isinstance(path, str):
            return self._check_fspath(path)
        return [self._check_fspath(p) for p in path]

    @_traced
    @_counted_operation
    async def _put_file(self, lpath: str, rpath: str, callback: Callback = DEFAULT_CALLBACK, **kwargs: Any) -> None:
        path = self._check_fspath(rpath)
        self._require_verifiable(lpath, kwargs)
        data_url, director_response = await self.get_origin_url(path)
        _audit("pelicanfs.write", _audit_url(path), _audit_url(data_url))

        operation = self._get_token_operation("_put_file")
        await self._handle_token_generation(data_url, director_response, operation)

        logger.debug("Running put_file from %s to %s...", lpath, data_url)

        async def upload_file() -> None:
            await self.http_file_system._put_file(lpath, data_url, method="put", callback=_ByteCounter(callback, self._transfers.add_written), **kwargs)

        try:
            await asyncio.create_task(upload_file())
            await self._verify_transfer(lpath, data_url, **kwargs)
        except Exception as e:
            redact_exception(e)
            raise

    @_traced
    async def _put(self, lpath: str | list[str], rpath: str | list[str], *args: Any, **kwargs: Any) -> Any:
        # fsspec's _put calls _makedirs for each local directory in a recursive upload before
        # uploading the objects inside it. Those uploads are what create the collections in
        # Pelican, so the _makedirs step is redundant here and must not raise. Mark the call so
        # _makedirs can tell it apart from a caller asking for a collection on its own.
        token = _put_in_progress.set(True)
        try:
            return await super()._put(lpath, rpath, *args, **kwargs)
        finally:
            _put_in_progress.reset(token)

    # fsspec's default _mkdir/_makedirs are silent no-ops ("may not have directories").
    # Pelican has no standalone "create a collection" operation: collections come into
    # existence when objects are uploaded under a namespace prefix. Raise instead of
    # pretending the call succeeded so callers do not assume a collection now exists.
    async def _mkdir(self, *args: Any, **kwargs: Any) -> NoReturn:
        msg = "mkdir is not supported: Pelican collections are created implicitly by uploading objects with put() or pipe()."
        raise NotImplementedError(msg)

    async def _makedirs(self, *args: Any, **kwargs: Any) -> None:
        if _put_in_progress.get():
            return
        msg = "makedirs is not supported: Pelican collections are created implicitly by uploading objects with put() or pipe()."
        raise NotImplementedError(msg)

    def get_mapper(self, root: str = "", *args: Any, **kwargs: Any) -> FSMap:
        # FSMap makes keys by slicing its root off listed paths, which are namespace paths
        return super().get_mapper(self._check_fspath(root), *args, **kwargs)

    def open(self, path: str, mode: str = "rb", **kwargs: Any) -> Any:
        # _open takes a namespace path, and _strip_protocol keeps URLs
        return super().open(self._check_fspath(path), mode, **kwargs)

    async def _open_with_cache_retry(self, path: str, name: str, attempt: Callable[[str], Awaitable[T]]) -> T:
        """Open through `_with_cache_retry` as a logged operation."""
        with log_operation(name, path):
            return await self._with_cache_retry(path, self._get_token_operation(name), attempt)

    def _open(self, path: str, mode: str = "rb", **kwargs: Any) -> fshttp.HTTPFile | fshttp.HTTPStreamFile:
        """Open the binary file. fsspec's open adds any compression and text layers on top."""
        # Check if this is a write mode (w, wb, a, ab, x, xb, w+, r+, etc.)
        if any(char in mode for char in ["w", "a", "x", "+"]):
            msg = "Write mode is not supported for open(). Use put() or pipe() to write files."
            raise NotImplementedError(msg)

        async def attempt(data_url: str) -> Any:
            logger.debug("Running open on %s...", data_url)
            # A thread, since the sync open blocks on this event loop
            return await asyncio.to_thread(self.http_file_system.open, data_url, mode, **kwargs)

        fp = cast("fshttp.HTTPFile | fshttp.HTTPStreamFile", sync(self.loop, self._open_with_cache_retry, path, "open", attempt))  # type: ignore[misc]
        fp.read = self._io_wrapper(fp, path)  # type: ignore[method-assign]
        return fp

    async def open_async(self, path: str, mode: str = "rb", **kwargs: Any) -> Any:
        path = self._check_fspath(path)

        # Check if this is a write mode (w, wb, a, ab, x, xb, w+, r+, etc.)
        if any(char in mode for char in ["w", "a", "x", "+"]):
            msg = "Write mode is not supported for open_async(). Use put() or pipe() to write files."
            raise NotImplementedError(msg)

        async def attempt(data_url: str) -> fshttp.AsyncStreamFile:
            logger.debug("Running open_async on %s...", data_url)
            return await self.http_file_system.open_async(data_url, **kwargs)

        fp = await self._open_with_cache_retry(path, "open_async", attempt)
        fp.read = self._async_io_wrapper(fp, path)
        return fp

    @staticmethod
    def _cache_dec(func: Callable[..., Awaitable[T]]) -> Callable[..., Coroutine[Any, Any, T]]:
        """
        Decorator function which, when given a namespace location, finds the best working cache that serves the namespace,
        then calls the sub function with that namespace


        Note: This will find the nearest cache even if provided with a valid url. The reason being that if that url was found
        via an "ls" call, then that url points to an origin, not the cache. So it cannot be assumed that a valid url points to
        a cache
        """
        split_path_arg = _path_arg_splitter(func)

        async def wrapper(self: "PelicanFileSystem", *args: Any, **kwargs: Any) -> T:
            raw_path, rest = split_path_arg(args, kwargs)
            path = self._check_fspath(raw_path)

            async def attempt(data_url: str) -> T:
                logger.debug("Calling %s using the following url: %s", func, data_url)
                return await func(self, data_url, *rest, **kwargs)

            return await self._with_cache_retry(path, self._get_token_operation(func.__name__), attempt)

        functools.update_wrapper(wrapper, func)
        return _traced(wrapper)

    @_counted_operation
    @_cache_dec
    async def _cat_file(self, path: str, start: int | None = None, end: int | None = None, **kwargs: Any) -> bytes:
        """
        Read an object, with start and end clamped as slice bounds.

        fsspec does not clamp them, so its Range header can get a 416. A range that
        starts past the end of the object is not clamped, and still gets a 416. With
        no end, the Range header is valid as it is, and the server does the clamping.
        """
        if end is not None:
            start = start or 0
            if start < 0 or end < 0:
                size = (await self.http_file_system._info(path))["size"]
                start = max(size + start, 0) if start < 0 else start
                end = max(size + end, 0) if end < 0 else end
            if start >= end:
                return b""
        with self._transfers.cache_active(_host_of(path)):
            result = await self.http_file_system._cat_file(path, start, end, **kwargs)
        self._transfers.add_read(len(result), _host_of(path))
        return result

    async def _exists(self, path: str, **kwargs: Any) -> bool:
        try:
            self._check_fspath(path)
        except (InvalidDestinationURL, InvalidMetadata, ValueError):
            return False
        try:
            return await self._exists_via_cache(path, **kwargs)
        except NamespaceNotFound:
            return False

    @_cache_dec
    async def _exists_via_cache(self, path: str, **kwargs: Any) -> bool:
        async with self.get_webdav_client(self._webdav_options(path)) as client:
            try:
                return await client.exists(_webdav_path(path))
            except ResponseError as e:
                # A cache refuses to describe a collection: 409, "is a directory". That
                # is a refusal to say more about the path, not a denial that it exists.
                if e.status == 409:
                    return True
                raise

    async def _get_file(self, rpath: str, lpath: str, _collection_roots: set[str] | None = None, **kwargs: Any) -> None:
        """
        Copy a single object to a local file, creating collections rather than fetching them.

        A recursive get asks for every collection it walked through as well as the
        objects inside them, and a collection just needs to exist on disk.
        """
        if rpath.endswith("/") or (_collection_roots and rpath.rstrip("/") in _collection_roots):
            Path(lpath).mkdir(parents=True, exist_ok=True)
            return None
        if Path(lpath).is_dir() and await self._is_collection(rpath):
            return None
        return await self._get_file_from_cache(rpath, lpath, **kwargs)

    @_counted_operation
    @_cache_dec
    async def _get_file_from_cache(self, rpath: str, lpath: str, callback: Callback = DEFAULT_CALLBACK, **kwargs: Any) -> None:
        self._require_verifiable(lpath, kwargs)
        cache = _host_of(rpath)
        with self._transfers.cache_active(cache):
            await self.http_file_system._get_file(rpath, lpath, callback=_ByteCounter(callback, functools.partial(self._transfers.add_read, cache=cache)), **kwargs)
        try:
            await self._verify_transfer(lpath, rpath, retry_on_cache=True, **kwargs)
        except Exception:
            Path(lpath).unlink(missing_ok=True)
            raise

    async def _fetch_digests(self, url: str, **kwargs: Any) -> dict[str, bytes]:
        """Ask the server at the full url `url` for the digests of the object, with a HEAD and Want-Digest."""
        session = await self.http_file_system.set_session()
        kw = {**self.http_file_system.kwargs, **kwargs}
        kw.setdefault("allow_redirects", True)
        headers = {k: v for k, v in (kw.pop("headers", None) or {}).items() if k.lower() != "want-digest"}
        headers["Want-Digest"] = checksum.WANT_DIGEST
        async with session.head(url, headers=headers, **kw) as r:
            r.raise_for_status()
            return checksum.parse_digest(r.headers.getall("Digest", ()))

    def _unverifiable(self, lpath: object, kwargs: dict[str, Any]) -> str | None:
        """Return why a transfer of `lpath` with `kwargs` cannot be verified, or None if it can."""
        if not isinstance(lpath, str | os.PathLike):
            return "the local side is a file object"
        headers = kwargs.get("headers", self.http_file_system.kwargs.get("headers")) or {}
        if any(key.lower() == "range" for key in headers):
            # The digest is for the full object
            return "the request has a Range header"
        return None

    def _require_verifiable(self, lpath: object, kwargs: dict[str, Any]) -> None:
        """Refuse, before any data moves, a transfer that `require_checksums` demands but that cannot be verified."""
        if self.require_checksums and (reason := self._unverifiable(lpath, kwargs)):
            msg = f"Checksum verification is required, but {reason}"
            raise ChecksumMissing(msg)

    async def _verify_transfer(self, lpath: object, url: str, *, retry_on_cache: bool = False, **kwargs: Any) -> None:
        """
        Compare the local file `lpath` with the digests the server at `url` sends. A server
        that cannot answer is not an error unless `require_checksums` is set. With
        `retry_on_cache`, a transient failure of the checksum request is raised as it is.
        """
        # The isinstance check repeats _unverifiable, to narrow the type
        if not self.verify_checksums or self._unverifiable(lpath, kwargs) or not isinstance(lpath, str | os.PathLike):
            return
        kwargs.pop("chunk_size", None)
        kwargs.pop("mode", None)
        try:
            remote = await self._fetch_digests(url, **kwargs)
        except _RETRYABLE_ERRORS as e:
            if self.require_checksums:
                # A transient failure stays as it is, so that a get tries the next cache
                if retry_on_cache and _cache_failure(e) is not None:
                    raise
                msg = f"Checksum verification is required, but the checksum request for {url} failed: {_error_text(e)}"
                raise ChecksumMissing(msg) from e
            logger.warning("Cannot fetch checksums for %s: %s. Continuing without verification.", url, _error_text(e))
            return
        algorithms = [name for name in checksum.ALGORITHMS if name in remote]
        local = await asyncio.to_thread(checksum.file_digests, lpath, algorithms) if algorithms else {}
        checksum.verify(url, local, remote, require=self.require_checksums)

    @_cache_dec
    async def _checksums(self, path: str) -> dict[str, str]:
        """
        Return the checksums the server reports for the object at `path`, as hex strings
        keyed by RFC 3230 algorithm name (md5, crc32c, crc32, sha). The server can send
        any or none of them.
        """
        try:
            return checksum.to_hex(await self._fetch_digests(path))
        except aiohttp.ClientResponseError as e:
            if e.status == 404:
                raise FileNotFoundError(path) from e
            raise

    checksums = sync_wrapper(_checksums)

    @_traced
    async def _info(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """
        Describe the object or collection at `path`.

        Asked of the collections endpoint first: caches refuse a PROPFIND on a collection
        (409, "is a directory"), and report their fetch time as an object's mtime. The
        caches answer when the namespace has no collections endpoint, or when the origin
        fails in a way a cache could recover from. Any other answer from the origin is
        final, and so is its failure if the caches cannot answer either. Only the origin's
        own failure leads to the caches, not the director's.
        """
        path = self._check_fspath(path)
        try:
            list_url = await self._collections_url(path, "_info")
        except NoCollectionsUrl:
            return await self._info_from_cache(path)
        try:
            return await self._info_from_origin(path, list_url)
        except Exception as origin_error:
            if _cache_failure(origin_error) is None:
                raise
            logger.debug("Collections endpoint failed for %s, asking the caches: %r", path, origin_error)
            try:
                return await self._info_from_cache(path)
            except Exception as cache_error:
                raise origin_error from cache_error

    @_cache_dec
    async def _info_from_cache(self, path: str) -> dict[str, Any]:
        return await self._stat(path)

    async def _info_from_origin(self, path: str, list_url: str) -> dict[str, Any]:
        """
        Describe `path` from its collections-endpoint url `list_url`. An expiring token is
        not the origin's fault, so a 401 or 403 then asks once more, with a new token.
        """
        try:
            return await self._stat(list_url)
        except ResponseError as e:
            if e.status not in {401, 403} or not self._token_is_expiring():
                raise
        logger.debug("Token expiring for %s, asking the collections endpoint again", path)
        return await self._stat(await self._collections_url(path, "_info"))

    async def _stat(self, path: str) -> dict[str, Any]:
        """
        PROPFIND the resource at the full url `path` and describe it in fsspec's info form.
        """
        async with self.get_webdav_client(self._webdav_options(path)) as client:
            try:
                resource = await client.stat(_webdav_path(path))
            except NotFoundError:
                # Not described: a 404, or a multistatus that names other resources. A
                # reply that is not a multistatus at all is not a miss, and is raised as is.
                raise FileNotFoundError(path) from None
            # Match the names _ls_real gives collections
            if resource.is_collection and not path.endswith("/"):
                path += "/"
            return self._remove_host_from_paths(_resource_entry(path, resource))

    @_traced
    async def _get(self, rpath: str | list[str], lpath: str | list[str], **kwargs: Any) -> Any:
        """
        Copy an object, or a whole collection, to local files.

        We expand the source list ourselves, in namespace paths, rather than letting the
        http filesystem do it. Across two hosts that prefix shrinks to
        "https:", and the caller ends up with a directory per host:

            get("/foo/bar", "dest")  ->  dest/cache.example.com/foo/bar     (empty)
                                         dest/origin.example.com/foo/bar/*  (the objects)

        Namespace paths share the prefix "/foo/bar", so the same call gives dest/bar.
        Each object then picks its own cache in _get_file.
        """
        rpath = self._check_fspaths(rpath)
        await self._warm_namespace_cache(rpath)

        # Work out which of the requested roots are collections, so _get_file can tell
        # them apart later.
        if kwargs.get("recursive"):
            roots = [rpath] if isinstance(rpath, str) else rpath
            literals = [root for root in roots if not fshttp.has_magic(root)]
            # return_exceptions so a failing probe doesn't strand its siblings
            # mid-flight; the first failure is re-raised once all have settled
            probes = await asyncio.gather(*(self._is_collection(root) for root in literals), return_exceptions=True)
            for probe in probes:
                if isinstance(probe, BaseException):
                    raise probe
            collection_roots = {root.rstrip("/") for root, is_collection in zip(literals, probes, strict=True) if is_collection}
            for pattern in (root for root in roots if fshttp.has_magic(root)):
                matches = await self._glob(pattern, detail=True, maxdepth=kwargs.get("maxdepth"))
                collection_roots |= {p.rstrip("/") for p, info in matches.items() if info.get("type") == "directory"}
            kwargs["_collection_roots"] = collection_roots
        return await super()._get(rpath, lpath, **kwargs)

    @_traced
    async def _cat(self, path: str | list[str], recursive: bool = False, on_error: str = "raise", batch_size: int | None = None, **kwargs: Any) -> Any:
        """
        Read the contents of one or more objects.

        Expanded here rather than by the http filesystem for the same reason as _get:
        it would list from the collections endpoint and then read every object from
        there, never touching a cache. Working in namespace paths lets _cat_file pick a
        cache per object.
        """
        path = self._check_fspaths(path)
        await self._warm_namespace_cache(path)
        return await super()._cat(path, recursive=recursive, on_error=on_error, batch_size=batch_size, **kwargs)

    async def _warm_namespace_cache(self, path: str | Sequence[str]) -> None:
        """
        Ask the director about `path` once, before a bulk read fans out.

        Returns nothing: the point is the side effect. get_working_cache stores the
        caches it is told about in self._namespace_cache, keyed by namespace prefix, and
        every later lookup for a path under that prefix is answered from memory.
        """
        first = path if isinstance(path, str) else next(iter(path), None)
        if self.direct_reads or not isinstance(first, str) or fshttp.has_magic(first):
            return
        with _audit_errors():
            try:
                await self.get_working_cache(first)
            except NamespaceNotFound:
                # Each object fails with the same error, so a warning adds nothing
                pass
            except Exception as e:
                # Still best effort, but worth saying out loud: if warming fails
                # systematically, every object goes back to the director on its own --
                # exactly the stampede this function exists to prevent.
                logger.warning("Could not pre-resolve a cache for %s; each object will consult the director individually: %s", first, _error_text(e))

    async def _expand_path(self, path: str | list[str], recursive: bool = False, maxdepth: int | None = None, **kwargs: Any) -> list[str]:
        """
        Turn a path, glob, or list of either into the list of paths it refers to.

        Expansion is a listing operation, so it has to go through our _glob/_find/
        _exists, which ask the collections endpoint and answer in namespace paths.
        Handing a cache url to the http filesystem's expansion instead would mix hosts
        in the result: the root would keep the cache's host while everything found
        underneath it would come back on the collections endpoint's host. See _get.

        kwargs pass through to fsspec untouched, so newer arguments -- 2026.x expands
        glob results with assume_literal=True -- keep working against the older
        releases this package also supports.
        """
        paths = self._check_fspaths(path)
        if isinstance(paths, str):
            paths = [paths]

        # Decide what counts as a glob the way HTTPFileSystem does -- "*" and "[" only.
        # fsspec also counts "?", but a pelican path can legitimately carry a query
        # string (an authz token, say), and treating that as a glob would send a plain
        # path down the glob route instead of using it as given. Note this only rescues
        # paths whose "?" is their sole magic: one that also contains "*" or "[" still
        # globs, and fsspec's pattern translation treats its "?" as a wildcard. That
        # limitation is inherited from HTTPFileSystem and is not handled here.
        if not recursive and not any(fshttp.has_magic(p) for p in paths):
            return sorted(set(paths))

        return await super()._expand_path(paths, recursive=recursive, maxdepth=maxdepth, **kwargs)


class OSDFFileSystem(PelicanFileSystem):
    """
    A FSSpec AsyncFileSystem representing the OSDF
    """

    protocol = "osdf"

    # This filesystem is always on the OSDF federation, so the path does not need to name it
    _osdf_prefix = ""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__("pelican://osg-htc.org", **kwargs)

    @classmethod
    def _get_kwargs_from_urls(cls, path: str) -> dict[str, Any]:  # noqa: ARG003
        """The federation is always the OSDF, and __init__ takes no federation_discovery_url."""
        return {}


def PelicanMap(root: str, pelfs: PelicanFileSystem, check: bool = False, create: bool = False) -> FSMap:
    """
    Returns and FSMap object assigning creating a mutable mapper at the root location
    """
    return pelfs.get_mapper(root, check=check, create=create)
