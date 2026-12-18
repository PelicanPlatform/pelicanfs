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

import pickle

import fsspec
import pytest
from fsspec.spec import AbstractFileSystem
from pytest_httpserver import HTTPServer

from pelicanfs.core import OSDFFileSystem, PelicanFileSystem
from pelicanfs.exceptions import InvalidMetadata

FEDERATION = "pelican://fed.example:8443/"


@pytest.fixture(autouse=True)
def _clear_instance_cache():
    """These tests use the fsspec instance cache, so start and end each one with it empty."""
    PelicanFileSystem.clear_instance_cache()
    OSDFFileSystem.clear_instance_cache()
    yield
    PelicanFileSystem.clear_instance_cache()
    OSDFFileSystem.clear_instance_cache()


def serve_federation(server: HTTPServer, contents: str) -> str:
    """Make `server` the director and cache of a federation that has /foo/bar, and return its pelican:// URL."""
    foo_bar_url = server.url_for("/foo/bar")
    server.expect_request("/.well-known/pelican-configuration").respond_with_json({"director_endpoint": server.url_for("/")})
    server.expect_oneshot_request("/foo/bar", method="GET").respond_with_data(
        "",
        status=307,
        headers={
            "Link": f'<{foo_bar_url}>; rel="duplicate"; pri=1; depth=1',
            "Location": foo_bar_url,
            "X-Pelican-Namespace": "namespace=/foo",
        },
    )
    server.expect_request("/foo/bar", method="HEAD").respond_with_data(contents)
    server.expect_request("/foo/bar", method="GET").respond_with_data(contents)
    return f"pelican://127.0.0.1:{server.port}/"


def test_url_to_fs_gives_one_instance_per_federation(httpserver: HTTPServer, httpserver2: HTTPServer, get_client):
    url_a = serve_federation(httpserver, "from a")
    url_b = serve_federation(httpserver2, "from b")

    fs_a, path_a = fsspec.core.url_to_fs(f"{url_a}foo/bar", get_client=get_client)
    fs_b, path_b = fsspec.core.url_to_fs(f"{url_b}foo/bar", get_client=get_client)

    assert fs_a is not fs_b
    assert fs_a.discovery_url == url_a
    assert fs_b.discovery_url == url_b
    assert fs_a.cat(path_a) == b"from a"
    assert fs_b.cat(path_b) == b"from b"


def test_open_second_federation(httpserver: HTTPServer, httpserver2: HTTPServer, get_client):
    url_a = serve_federation(httpserver, "from a")
    url_b = serve_federation(httpserver2, "from b")

    for url, contents in ((url_a, b"from a"), (url_b, b"from b")):
        with fsspec.open(f"{url}foo/bar", "rb", get_client=get_client) as f:
            assert f.read() == contents


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("pelican://fed.example:8443/ns/obj", {"federation_discovery_url": FEDERATION}),
        ("pelican://fed.example/ns/obj?authz=x#frag", {"federation_discovery_url": "pelican://fed.example/"}),
        ("pelican://fed.example", {"federation_discovery_url": "pelican://fed.example/"}),
        ("/ns/obj", {}),
        ("pelican:///ns/obj", {}),
        ("osdf:///ns/obj", {}),
    ],
)
def test_kwargs_from_urls(url, expected):
    assert PelicanFileSystem._get_kwargs_from_urls(url) == expected


@pytest.mark.parametrize("url", ["osdf:///ns/obj", "osdf://ns/obj", "pelican://fed.example/ns/obj"])
def test_osdf_has_no_kwargs_from_urls(url):
    assert OSDFFileSystem._get_kwargs_from_urls(url) == {}


def test_osdf_url_to_fs_unchanged():
    fs, _ = fsspec.core.url_to_fs("osdf:///ns/obj")
    assert type(fs) is OSDFFileSystem
    assert fs.storage_args == ()
    assert fs.storage_options == {}
    assert fs is OSDFFileSystem()


def url_to_fs_instance() -> PelicanFileSystem:
    fs, _ = fsspec.core.url_to_fs(f"{FEDERATION}ns/obj")
    return fs


def learned_instance() -> PelicanFileSystem:
    fs = fsspec.filesystem("pelican")
    fs.get_mapper(f"{FEDERATION}ns")
    assert fs.discovery_url == FEDERATION
    return fs


@pytest.mark.parametrize("make_fs", [url_to_fs_instance, learned_instance])
def test_pickle_keeps_federation(make_fs):
    data = pickle.dumps(make_fs())
    # As in a new process, which has no cached instance to reuse
    PelicanFileSystem.clear_instance_cache()

    fs = pickle.loads(data)

    assert fs.discovery_url == FEDERATION
    assert fs._check_fspath("/ns/obj") == "/ns/obj"


@pytest.mark.parametrize("make_fs", [url_to_fs_instance, learned_instance])
def test_json_keeps_federation(make_fs):
    blob = make_fs().to_json()
    PelicanFileSystem.clear_instance_cache()

    fs = AbstractFileSystem.from_json(blob)

    assert type(fs) is PelicanFileSystem
    assert fs.discovery_url == FEDERATION


def test_pickle_open_files_keeps_federation():
    files = fsspec.open_files([f"{FEDERATION}ns/a", f"{FEDERATION}ns/b"])
    data = pickle.dumps(files)
    PelicanFileSystem.clear_instance_cache()

    files = pickle.loads(data)

    assert files[0].fs.discovery_url == FEDERATION
    assert files[0].fs._check_fspath(files[0].path) == "/ns/a"


def test_learned_federation_still_rejects_another():
    fs = learned_instance()
    with pytest.raises(InvalidMetadata, match="does not match"):
        fs.get_mapper("pelican://other.example/ns")


def test_explicit_federation_unchanged():
    fs = PelicanFileSystem("pelican://fed.example:8443")
    assert fs.storage_args == ("pelican://fed.example:8443",)
    assert fs.storage_options == {}
    fs.get_mapper(f"{FEDERATION}ns")
    assert fs.storage_options == {}
    with pytest.raises(InvalidMetadata, match="does not match"):
        fs.get_mapper("pelican://other.example/ns")


def test_osdf_pickle_unchanged():
    fs = OSDFFileSystem()
    fs.get_mapper("osdf:///ns")
    data = pickle.dumps(fs)
    OSDFFileSystem.clear_instance_cache()

    restored = pickle.loads(data)

    assert type(restored) is OSDFFileSystem
    assert restored.storage_options == {}
    assert restored.discovery_url == "pelican://osg-htc.org/"
