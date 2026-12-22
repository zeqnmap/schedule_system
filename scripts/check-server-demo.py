"""Verify the bundled demo with the same CSRF and cookie flow as the login page."""

import http.cookiejar
import json
import os
import sys
import urllib.request


def main(base_url: str) -> None:
    client = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )

    with client.open(f"{base_url}/health", timeout=10) as response:
        if json.load(response) != {"status": "ok"}:
            raise RuntimeError("The demo did not report a healthy database")

    with client.open(f"{base_url}/", timeout=10) as response:
        if response.url != f"{base_url}/html/login.html":
            raise RuntimeError("The demo did not redirect to the login page")

    with client.open(f"{base_url}/auth/csrf", timeout=10) as response:
        token = json.load(response)["token"]

    login = "demo-admin"
    request = urllib.request.Request(
        f"{base_url}/auth/login",
        data=json.dumps({"login": login, "password": os.environ["ADMIN_PASSWORD"]}).encode(),
        headers={
            "Content-Type": "application/json",
            "Origin": base_url,
            "X-CSRF-Token": token,
        },
    )
    with client.open(request, timeout=10) as response:
        if json.load(response)["login"] != login:
            raise RuntimeError("The demo did not authenticate the administrator")

    with client.open(f"{base_url}/auth/me", timeout=10) as response:
        if json.load(response)["login"] != login:
            raise RuntimeError("The demo session cookie was not accepted")

    with client.open(f"{base_url}/", timeout=10) as response:
        if response.url != f"{base_url}/html/index.html":
            raise RuntimeError("The schedule page did not open after login")

    print("Verified: database health, login page, sign-in, session and schedule page")


if __name__ == "__main__":
    main(sys.argv[1])
