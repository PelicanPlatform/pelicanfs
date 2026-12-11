"""
Copyright (C) 2024, Pelican Project, Morgridge Institute for Research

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
import time
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from scitokens import SciToken
from scitokens.utils.keycache import KeyCache

from pelicanfs.dir_header_parser import DirectorResponse, XPelNs, XPelTokGen
from pelicanfs.token_generator import (
    TokenOperation,
    is_valid_token,
    token_is_valid_and_acceptable,
)


@pytest.fixture(scope="module")
def ec_keys():
    """Generate reusable EC (P-256) keys."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(encoding=serialization.Encoding.PEM, format=serialization.PrivateFormat.PKCS8, encryption_algorithm=serialization.NoEncryption()).decode()

    public_pem = private_key.public_key().public_bytes(encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo).decode()

    # Also return private key object for easier token creation
    return {
        "private_pem": private_pem,
        "private_key_obj": private_key,
        "public_pem": public_pem.encode("utf-8"),
        "public_key_obj": private_key.public_key(),
    }


@pytest.fixture(scope="module")
def issuer():
    return "https://issuer.test"


@pytest.fixture(scope="module", autouse=True)
def setup_keycache(issuer, ec_keys):
    """
    Register EC public key in the SciTokens key cache.
    Uses the public key object.
    """
    KeyCache.getinstance().addkeyinfo(issuer=issuer, key_id="key1", public_key=ec_keys["public_key_obj"], cache_timer=3600)  # Must match the kid used in tokens


@pytest.fixture
def scope():
    return "storage.read"


def create_token(ec_keys, issuer, exp_offset_sec, scope_val, ver=None, wlcg_ver="1.0") -> SciToken:
    """Create a signed SciToken using EC private key object."""

    # Use the private key object for signing
    token = SciToken(key=ec_keys["private_key_obj"], algorithm="ES256", key_id="key1")

    token["sub"] = "test-subject"
    token["scope"] = scope_val
    if ver:
        token["ver"] = ver
    if wlcg_ver:
        token["wlcg.ver"] = wlcg_ver

    # We can either set exp and iss as claims, or rely on serialize to set them
    # Let's rely on serialize for iss and exp, so only set sub, aud, scope here

    # Serialize with issuer and lifetime to set exp and iat automatically
    return token.serialize(issuer=issuer, lifetime=exp_offset_sec)

    # If you want to return the token object, deserialize it to reflect verified claims
    # decoded_token = SciToken.deserialize(token_bytes)

    # For your tests, you may want to return token_bytes (serialized token as bytes)
    # or return the deserialized token. Adjust as needed.
    # Here, return token_bytes for is_valid_token() compatibility


# ------------------------
# Tests: is_valid_token
# ------------------------


def test_valid_token(ec_keys, issuer, scope, caplog):
    token = create_token(ec_keys, issuer, 3600, scope)
    deserialized = SciToken.deserialize(token, insecure=True, public_key=ec_keys["public_pem"])
    with caplog.at_level(logging.WARNING):
        assert is_valid_token(deserialized, scope=scope, issuer=[issuer])
        # No warnings expected here
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_token_expiration_later(ec_keys, issuer, scope, caplog):
    token = create_token(ec_keys, issuer, 3600, scope)
    deserialized = SciToken.deserialize(token, insecure=True, public_key=ec_keys["public_pem"])

    # Simulate different expiration
    past_time = time.time() - 7200  # 2 hours ago
    deserialized.update_claims({"exp": past_time})

    with caplog.at_level(logging.WARNING):
        valid = is_valid_token(deserialized, scope=scope, issuer=[issuer])
        assert not valid
        assert any("Token expired or about to expire" in message for message in caplog.messages)


def test_issuer_mismatch(ec_keys, scope, caplog):
    token = create_token(ec_keys, "https://bad-issuer", 3600, scope)
    deserialized = SciToken.deserialize(token, insecure=True, public_key=ec_keys["public_pem"])

    with caplog.at_level(logging.WARNING):
        valid = is_valid_token(deserialized, scope=scope, issuer=["https://issuer.test"])
        assert not valid
        assert any("Token issuer" in message and "not in allowed list" in message for message in caplog.messages)


def test_scope_mismatch(ec_keys, issuer, caplog):
    token = create_token(ec_keys, issuer, 3600, "other.scope")
    deserialized = SciToken.deserialize(token, insecure=True, public_key=ec_keys["public_pem"])

    with caplog.at_level(logging.WARNING):
        valid = is_valid_token(deserialized, scope="storage.read", issuer=[issuer])
        assert not valid
        assert any("Token missing required scope" in message for message in caplog.messages)


def test_scope_unchecked(ec_keys, issuer, caplog):
    token = create_token(ec_keys, issuer, 3600, "admin.scope")
    deserialized = SciToken.deserialize(token, insecure=True, public_key=ec_keys["public_pem"])

    with caplog.at_level(logging.WARNING):
        valid = is_valid_token(deserialized, scope=None, issuer=[issuer])
        assert valid
        # No warnings expected here
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_multiple_audiences(ec_keys, issuer, scope, caplog):
    token = create_token(ec_keys, issuer, 3600, scope)
    deserialized = SciToken.deserialize(token, insecure=True, public_key=ec_keys["public_pem"])

    with caplog.at_level(logging.WARNING):
        valid = is_valid_token(deserialized, scope=scope, issuer=[issuer])
        assert valid
        # No warnings expected here
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# ------------------------
# Tests: token_is_valid_and_acceptable
# ------------------------


def mock_dir_resp(ns, issuers, base_paths=None):
    """A director response as parse_director_response builds it: scopes are relative to the base path, or to the namespace without one."""
    return DirectorResponse(
        object_servers=[],
        location=None,
        x_pel_ns_hdr=XPelNs(namespace=ns, require_token=True),
        x_pel_tok_gen_hdr=XPelTokGen(issuers=issuers, base_paths=base_paths or []),
    )


def test_token_is_acceptable_read_scope(ec_keys, issuer):
    token = create_token(ec_keys, issuer, 3600, "storage.read")

    valid, expiry = token_is_valid_and_acceptable(token, object_name="/namespace/file.txt", dir_resp=mock_dir_resp("/namespace", [issuer]), operation=TokenOperation.TokenRead)
    assert valid
    assert expiry > datetime.now(UTC)


def test_token_scope_mismatch_for_write(ec_keys, issuer):
    token = create_token(ec_keys, issuer, 3600, "storage.read")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/namespace/data", dir_resp=mock_dir_resp("/namespace", [issuer]), operation=TokenOperation.TokenWrite)
    assert not valid


def test_token_valid_shared_write(ec_keys, issuer):
    token = create_token(ec_keys, issuer, 3600, "storage.modify storage.create")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/namespace/upload", dir_resp=mock_dir_resp("/namespace", [issuer]), operation=TokenOperation.TokenSharedWrite)
    assert valid


def test_token_from_other_issuer_is_not_acceptable(ec_keys, issuer):
    other_issuer = "https://other-issuer.test"
    KeyCache.getinstance().addkeyinfo(issuer=other_issuer, key_id="key1", public_key=ec_keys["public_key_obj"], cache_timer=3600)
    token = create_token(ec_keys, other_issuer, 3600, "storage.read")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/namespace/file.txt", dir_resp=mock_dir_resp("/namespace", [issuer]), operation=TokenOperation.TokenRead)
    assert not valid


def test_path_prefix_matching(ec_keys, issuer):
    """Test that path prefix matching works correctly for directory boundaries."""
    # Scopes are relative to the /foo namespace, so /bar covers /foo/bar/...
    token1 = create_token(ec_keys, issuer, 3600, "storage.read:/bar")
    token2 = create_token(ec_keys, issuer, 3600, "storage.read:/bartest")

    # Test that /bar scope matches /foo/bar/file.txt but not /foo/barz/file.txt
    valid1, _ = token_is_valid_and_acceptable(token1, object_name="/foo/bar/file.txt", dir_resp=mock_dir_resp("/foo", [issuer]), operation=TokenOperation.TokenRead)
    assert valid1

    valid2, _ = token_is_valid_and_acceptable(token1, object_name="/foo/barz/file.txt", dir_resp=mock_dir_resp("/foo", [issuer]), operation=TokenOperation.TokenRead)
    assert not valid2

    # Test that /bartest scope doesn't match /foo/bar/file.txt
    valid3, _ = token_is_valid_and_acceptable(token2, object_name="/foo/bar/file.txt", dir_resp=mock_dir_resp("/foo", [issuer]), operation=TokenOperation.TokenRead)
    assert not valid3


def _live_dir_resp(issuer, base_paths=None):
    """Headers as the OSDF tutorial director sends them (scopes are relative to the base path)."""
    return mock_dir_resp("/osdf-tutorial", [issuer], base_paths)


@pytest.mark.parametrize("object_name", ["/osdf-tutorial/protected", "/osdf-tutorial/protected/", "/osdf-tutorial/protected/file.txt"])
def test_scope_is_relative_to_base_path(ec_keys, issuer, object_name):
    token = create_token(ec_keys, issuer, 3600, "storage.read:/protected")

    valid, _ = token_is_valid_and_acceptable(token, object_name=object_name, dir_resp=_live_dir_resp(issuer, ["/osdf-tutorial"]), operation=TokenOperation.TokenRead)
    assert valid


def test_scope_is_relative_to_namespace_without_base_path(ec_keys, issuer):
    token = create_token(ec_keys, issuer, 3600, "storage.read:/protected")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/osdf-tutorial/protected/file.txt", dir_resp=_live_dir_resp(issuer), operation=TokenOperation.TokenRead)
    assert valid


def test_relative_scope_does_not_match_other_directory(ec_keys, issuer):
    token = create_token(ec_keys, issuer, 3600, "storage.read:/protected")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/osdf-tutorial/public/file.txt", dir_resp=_live_dir_resp(issuer, ["/osdf-tutorial"]), operation=TokenOperation.TokenRead)
    assert not valid


def test_object_outside_namespace_is_not_acceptable(ec_keys, issuer):
    token = create_token(ec_keys, issuer, 3600, "storage.read:/")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/other/file.txt", dir_resp=_live_dir_resp(issuer, ["/osdf-tutorial"]), operation=TokenOperation.TokenRead)
    assert not valid


def test_root_scope_matches_every_path(ec_keys, issuer):
    token = create_token(ec_keys, issuer, 3600, "storage.read:/")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/osdf-tutorial/protected/file.txt", dir_resp=_live_dir_resp(issuer, ["/osdf-tutorial"]), operation=TokenOperation.TokenRead)
    assert valid
    valid, _ = token_is_valid_and_acceptable(token, object_name="/foo/bar", dir_resp=mock_dir_resp("/foo", [issuer]), operation=TokenOperation.TokenRead)
    assert valid


@pytest.mark.parametrize("ver", ["scitoken:2.0", "scitokens:2.0"])
@pytest.mark.parametrize(
    ("scope_val", "operation"),
    [
        ("read:/foo", TokenOperation.TokenRead),
        ("read", TokenOperation.TokenSharedRead),
        ("write:/foo", TokenOperation.TokenWrite),
        ("write", TokenOperation.TokenSharedWrite),
    ],
)
def test_scitoken_scopes_accepted(ec_keys, issuer, ver, scope_val, operation):
    token = create_token(ec_keys, issuer, 3600, scope_val, ver=ver, wlcg_ver=None)

    valid, _ = token_is_valid_and_acceptable(token, object_name="/ns/foo/file.txt", dir_resp=mock_dir_resp("/ns", [issuer]), operation=operation)

    assert valid


@pytest.mark.parametrize(
    ("scope_val", "operation"),
    [
        ("storage.read:/foo", TokenOperation.TokenRead),
        ("storage.create:/foo", TokenOperation.TokenWrite),
        ("storage.modify:/foo", TokenOperation.TokenWrite),
    ],
)
def test_wlcg_scopes_accepted(ec_keys, issuer, scope_val, operation):
    token = create_token(ec_keys, issuer, 3600, scope_val)

    valid, _ = token_is_valid_and_acceptable(token, object_name="/ns/foo/file.txt", dir_resp=mock_dir_resp("/ns", [issuer]), operation=operation)

    assert valid


@pytest.mark.parametrize("scope_val", ["read:/foo", "storage.read:/foo"])
def test_token_with_both_profiles_accepts_both_scope_styles(ec_keys, issuer, scope_val):
    token = create_token(ec_keys, issuer, 3600, scope_val, ver="scitoken:2.0")

    valid, _ = token_is_valid_and_acceptable(token, object_name="/ns/foo/file.txt", dir_resp=mock_dir_resp("/ns", [issuer]), operation=TokenOperation.TokenRead)

    assert valid


@pytest.mark.parametrize(
    ("scope_val", "ver", "wlcg_ver", "operation", "object_name"),
    [
        ("read:/foo", "scitoken:2.0", None, TokenOperation.TokenWrite, "/ns/foo/file.txt"),
        ("write:/foo", "scitoken:2.0", None, TokenOperation.TokenRead, "/ns/foo/file.txt"),
        ("read:/foo", "scitoken:2.0", None, TokenOperation.TokenRead, "/ns/bar/file.txt"),
        ("read:/foo", "scitoken:1.0", None, TokenOperation.TokenRead, "/ns/foo/file.txt"),
        ("read:/foo", None, None, TokenOperation.TokenRead, "/ns/foo/file.txt"),
        ("read:/foo", None, "1.0", TokenOperation.TokenRead, "/ns/foo/file.txt"),
        ("write:/foo", None, "1.0", TokenOperation.TokenWrite, "/ns/foo/file.txt"),
        ("storage.read:/foo", "scitoken:2.0", None, TokenOperation.TokenRead, "/ns/foo/file.txt"),
        ("storage.create:/foo", "scitoken:2.0", None, TokenOperation.TokenWrite, "/ns/foo/file.txt"),
        ("storage.modify:/foo", "scitoken:2.0", None, TokenOperation.TokenWrite, "/ns/foo/file.txt"),
        ("storage.read:/foo", None, None, TokenOperation.TokenRead, "/ns/foo/file.txt"),
    ],
)
def test_token_scopes_rejected(ec_keys, issuer, scope_val, ver, wlcg_ver, operation, object_name):
    token = create_token(ec_keys, issuer, 3600, scope_val, ver=ver, wlcg_ver=wlcg_ver)

    valid, _ = token_is_valid_and_acceptable(token, object_name=object_name, dir_resp=mock_dir_resp("/ns", [issuer]), operation=operation)

    assert not valid
