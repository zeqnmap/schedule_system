"""Verify the bundled installation with the same CSRF and cookie flow as the login page."""

import http.cookiejar
import json
import os
import sys
import urllib.request


def main(base_url: str, stage: str) -> None:
    client = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )

    with client.open(f"{base_url}/health", timeout=10) as response:
        if json.load(response) != {"status": "ok"}:
            raise RuntimeError("The installation did not report a healthy database")

    with client.open(f"{base_url}/", timeout=10) as response:
        if response.url != f"{base_url}/html/login.html":
            raise RuntimeError("The installation did not redirect to the login page")

    with client.open(f"{base_url}/auth/csrf", timeout=10) as response:
        token = json.load(response)["token"]

    login = os.environ["ADMIN_LOGIN"]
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
            raise RuntimeError("The installation did not authenticate the administrator")

    with client.open(f"{base_url}/auth/me", timeout=10) as response:
        if json.load(response)["login"] != login:
            raise RuntimeError("The installation session cookie was not accepted")

    with client.open(f"{base_url}/", timeout=10) as response:
        if response.url != f"{base_url}/html/index.html":
            raise RuntimeError("The schedule page did not open after login")

    with client.open(f"{base_url}/groups/", timeout=10) as response:
        groups = [group["number"] for group in json.load(response)]

    if stage == "empty":
        if groups:
            raise RuntimeError("The new installation already contains groups")
        for path in ("/academic-years/", "/teachers/", "/rooms/", "/subjects/", "/course_plans/", "/schedule/"):
            with client.open(f"{base_url}{path}", timeout=10) as response:
                if json.load(response):
                    raise RuntimeError(f"The new installation already contains data at {path}")
        with client.open(f"{base_url}/auth/csrf", timeout=10) as response:
            token = json.load(response)["token"]
        create_group = urllib.request.Request(
            f"{base_url}/groups/",
            data=json.dumps({"number": 12345, "course": 1}).encode(),
            headers={
                "Content-Type": "application/json",
                "Origin": base_url,
                "X-CSRF-Token": token,
            },
        )
        with client.open(create_group, timeout=10) as response:
            if json.load(response)["number"] != 12345:
                raise RuntimeError("The persistence check could not create a group")
    elif groups != [12345]:
        raise RuntimeError("The group was not preserved during deployment")

    print(f"Verified {stage}: health, sign-in, session and expected application data")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
