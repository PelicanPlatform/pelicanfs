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

import logging
import re

import pytest
from fsspec.asyn import sync
from pytest_httpserver import HTTPServer

from pelicanfs.core import PelicanFileSystem
from pelicanfs.exceptions import BadDirectorResponse, DirectorError, NamespaceNotFound, NoAvailableSource

# The director answers 404 for a path that no namespace serves
MISSING = "/missing/file"
MISSING_MESSAGE = "no namespace of the federation serves /missing/file"


@pytest.fixture(name="pelfs")
def fixture_pelfs(httpserver: HTTPServer, get_client, get_webdav_client):
    httpserver.expect_request("/.well-known/pelican-configuration").respond_with_json({"director_endpoint": httpserver.url_for("/")})
    httpserver.expect_request(re.compile(r"^/(api/v1\.0/director/origin/)?missing(/.*)?$")).respond_with_data("", status=404)
    return PelicanFileSystem(httpserver.url_for("/"), get_client=get_client, get_webdav_client=get_webdav_client, skip_instance_cache=True)


def test_namespace_not_found_bases():
    assert issubclass(NamespaceNotFound, FileNotFoundError)
    assert issubclass(NamespaceNotFound, DirectorError)
    assert issubclass(NamespaceNotFound, NoAvailableSource)
    error = NamespaceNotFound("x")
    assert str(error) == "x"
    assert error.errno is None


def test_exists_is_false(pelfs, caplog):
    with caplog.at_level(logging.DEBUG, logger="fsspec.pelican"):
        assert pelfs.exists(MISSING) is False
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_isfile_and_isdir_are_false(pelfs):
    assert pelfs.isfile(MISSING) is False
    assert pelfs.isdir(MISSING) is False


@pytest.mark.parametrize("method", ["info", "cat", "open", "ls"])
def test_read_raises_file_not_found(pelfs, method, caplog):
    path = "/missing/" if method == "ls" else MISSING
    with caplog.at_level(logging.DEBUG, logger="fsspec.pelican"), pytest.raises(NamespaceNotFound, match="no namespace of the federation serves /missing/"):
        getattr(pelfs, method)(path)
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_get_raises_file_not_found(pelfs, tmp_path):
    with pytest.raises(FileNotFoundError):
        pelfs.get(MISSING, str(tmp_path / "file"))


def test_mapper_lookup_raises_key_error(pelfs):
    mapper = pelfs.get_mapper("/missing")
    with pytest.raises(KeyError):
        mapper["file"]


def test_put_raises_file_not_found(pelfs):
    with pytest.raises(NamespaceNotFound, match=MISSING_MESSAGE):
        pelfs.put(__file__, MISSING)


def test_direct_reads_raise_file_not_found(httpserver: HTTPServer, get_client, pelfs):
    direct = PelicanFileSystem(httpserver.url_for("/"), get_client=get_client, skip_instance_cache=True, direct_reads=True)
    with pytest.raises(NamespaceNotFound, match=MISSING_MESSAGE):
        direct.cat(MISSING)


def test_preferred_caches_ignore_missing_namespace(httpserver: HTTPServer, get_client, pelfs):
    httpserver.expect_request(MISSING, method="HEAD").respond_with_data("", status=200)
    preferred = PelicanFileSystem(httpserver.url_for("/"), get_client=get_client, skip_instance_cache=True, preferred_caches=[httpserver.url_for("/")])

    assert sync(preferred.loop, preferred.get_working_cache, MISSING)[0] == httpserver.url_for(MISSING)


def test_director_500_is_not_file_not_found(httpserver: HTTPServer, pelfs):
    httpserver.expect_request("/broken/file", method="GET").respond_with_data("", status=500)
    with pytest.raises(DirectorError, match="500") as excinfo:
        pelfs.cat("/broken/file")
    assert not isinstance(excinfo.value, FileNotFoundError)


def test_propfind_500_without_link_is_bad_response(httpserver: HTTPServer, pelfs):
    httpserver.expect_request("/broken/", method="PROPFIND").respond_with_data("", status=500)
    with pytest.raises(BadDirectorResponse, match="500") as excinfo:
        pelfs.ls("/broken/")
    assert not isinstance(excinfo.value, FileNotFoundError)
