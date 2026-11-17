"""The two accounts the `accounts` fixture configures, and signing in as one of them."""

OWNER = {"username": "owner.shivam", "password": "owner-password", "name": "Shivam"}
TESTER = {"username": "tester", "password": "tester-password", "name": "Priya"}


def login(client, who=OWNER):
    """Sign `client` in as `who` (OWNER or TESTER). Returns the response."""
    res = client.post(
        "/api/auth/login", json={"username": who["username"], "password": who["password"]}
    )
    assert res.status_code == 200, res.text
    return res
