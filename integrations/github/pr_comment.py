"""Create or update the review comment on a pull request. Report on stdin; runs in the reviewer image (stdlib only)."""

import json
import os
import sys
import urllib.request

MARKER = "<!-- acr-review -->"


def call(method: str, url: str, data: dict | None = None):
    req = urllib.request.Request(url, method=method, data=json.dumps(data).encode() if data is not None else None)  # noqa: S310
    req.add_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
    req.add_header("Accept", "application/vnd.github+json")
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
        return json.load(r)


def main() -> None:
    api = f"{os.environ.get('GITHUB_API_URL') or 'https://api.github.com'}/repos/{os.environ['GITHUB_REPOSITORY']}/issues"
    issue = f"{api}/{int(os.environ['PR_NUMBER'])}/comments"
    body = f"{MARKER}\n{sys.stdin.read()}"[:65000]
    page, existing = 1, None
    while existing is None:
        batch = call("GET", f"{issue}?per_page=100&page={page}")
        existing = next((c["id"] for c in batch if MARKER in (c.get("body") or "")), None)
        if len(batch) < 100:
            break
        page += 1
    done = call("PATCH", f"{api}/comments/{existing}", {"body": body}) if existing else call("POST", issue, {"body": body})
    print(f"{'updated' if existing else 'created'} {done.get('html_url', 'comment')}")


if __name__ == "__main__":
    main()
