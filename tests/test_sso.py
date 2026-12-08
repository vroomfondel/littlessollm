"""Unit tests for littlessollm.sso: userinfo to OpenID mapping."""

from littlessollm import sso


def test_openid_from_userinfo_maps_keycloak_claims() -> None:
    openid = sso._openid_from_userinfo(
        {
            "sub": "a84aa5a3",
            "email": "user@example.com",
            "given_name": "Ada",
            "family_name": "Lovelace",
            "preferred_username": "ada",
        }
    )
    assert openid.id == "a84aa5a3"
    assert openid.email == "user@example.com"
    assert openid.first_name == "Ada"
    assert openid.last_name == "Lovelace"
    assert openid.display_name == "ada"


def test_openid_from_userinfo_without_email_stays_empty() -> None:
    assert sso._openid_from_userinfo({"sub": "x"}).email is None
