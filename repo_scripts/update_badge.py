#!/usr/bin/env python3
import json
import os
from pathlib import Path
from pprint import pprint


def install_and_import(packagename: str, pipname: str) -> None:
    import importlib

    try:
        importlib.import_module(packagename)
    except ImportError:
        import pip

        pip.main(["install", pipname])
    finally:
        globals()[packagename] = importlib.import_module(packagename)


install_and_import(packagename="github", pipname="pygithub")

from github import Auth, Clones, Github, InputFileContent, RateLimitOverview  # noqa: E402


def fetch_ghcr_downloads(owner: str, package: str) -> int | None:
    """Scrape the total download count off the public GHCR package page.

    GitHub exposes no API for container pull counts, but the package page
    renders it as <h3 title="1234">. Returns None if the page shape changed.
    """
    import re
    import urllib.request

    url = f"https://github.com/{owner}/{package}/pkgs/container/{package}"
    req = urllib.request.Request(url, headers={"User-Agent": "update_badge.py"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception as e:
        print(f"Error fetching GHCR page: {e}")
        return None

    m = re.search(r"Total downloads</span>\s*<h3 title=\"([\d,]+)\"", html)
    if not m:
        print("Could not parse download count from GHCR page — layout changed?")
        return None
    return int(m.group(1).replace(",", ""))


def _load_include_local() -> None:
    """Load VAR="value" assignments from include.local.sh next to this script."""
    path = Path(__file__).parent / "include.local.sh"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        if not _:
            continue
        value = value.strip().strip("\"'")
        os.environ.setdefault(key.strip(), value)


def main() -> None:
    _load_include_local()
    print("update_badge.py::main()")

    # --- CONFIGURATION ---
    repo_token = os.environ["REPO_TOKEN"]
    gist_token = os.environ["GIST_TOKEN"]
    gist_id = os.environ.get("GIST_ID", "")
    repo_name = os.environ.get("GITHUB_REPOSITORY", "vroomfondel/littlessollm")

    history_filename = "littlessollm_clone_history.json"
    badge_filename = "littlessollm_clone_count.json"
    ghcr_badge_filename = "littlessollm_ghcr_downloads.json"

    # --- 1. CONNECT ---
    # Gist instance (write access via PAT)
    g_gist = Github(auth=Auth.Token(gist_token))
    # Repo instance (read access via the standard token usually suffices)
    g_repo = Github(auth=Auth.Token(repo_token))

    # --- 2. FETCH DATA ---
    print(f"Fetching data for repo: {repo_name}")
    repo = g_repo.get_repo(repo_name)

    # Fetch the last 14 days of clone traffic
    clones_data: Clones.Clones | None = repo.get_clones_traffic()

    ndata: int = len(clones_data.clones) if clones_data else 0
    print(f"Data points received: {ndata}")

    # Load the previous history from the gist
    gist = g_gist.get_gist(gist_id)
    history: dict[str, dict[str, int]] = {}

    # Only a genuinely missing file may start fresh. If the history exists but is unreadable (empty/truncated/broken
    # JSON), abort - otherwise gist.edit() below would overwrite the stored total with just the last 14 days.
    if history_filename in gist.files:
        content = gist.files[history_filename].content
        if not content:
            raise RuntimeError(f"History {history_filename} exists in the gist but has no content - aborting.")
        loaded = json.loads(content)
        if not isinstance(loaded, dict):
            raise RuntimeError(f"History {history_filename} has an unexpected format ({type(loaded).__name__}).")
        history = loaded
        print(f"Loaded existing history ({len(history)} entries).")
    else:
        print("No history found, starting fresh.")

    # --- 3. MERGE DATA ---
    # Use the timestamp as key to avoid duplicates
    if clones_data is not None:
        for c in clones_data.clones:
            # Convert timestamp to a string for use as a JSON key
            key = str(c.timestamp)
            history[key] = {"count": c.count, "uniques": c.uniques}

    # --- 4. COMPUTE TOTAL ---
    total_clones = sum(d["count"] for d in history.values())
    print(f"New total clone count: {total_clones}")

    # --- 5. BUILD THE SHIELDS.IO JSON ---
    badge_data = {
        "schemaVersion": 1,
        "label": "Clones",
        "message": str(total_clones),
        "color": "blue",
        "namedLogo": "github",
        "logoColor": "white",
    }

    files: dict[str, InputFileContent | None] = {
        history_filename: InputFileContent(json.dumps(history, indent=2)),
        badge_filename: InputFileContent(json.dumps(badge_data)),
    }

    # --- 5b. GHCR DOWNLOAD COUNT ---
    # Keep the previous value on a failed scrape rather than writing a broken badge.
    owner, _, package = repo_name.partition("/")
    ghcr_downloads = fetch_ghcr_downloads(owner, package)
    if ghcr_downloads is None:
        print("Skipping GHCR badge update (keeping previous value).")
    else:
        print(f"GHCR total downloads: {ghcr_downloads}")
        files[ghcr_badge_filename] = InputFileContent(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "label": "ghcr.io pulls",
                    "message": str(ghcr_downloads),
                    "color": "blue",
                    "namedLogo": "github",
                    "logoColor": "white",
                }
            )
        )

    # --- 6. PUSH THE UPDATE ---
    gist.edit(files=files)
    print("Gist updated successfully!")


def get_usage_info() -> None:
    full_api_token: str = os.environ.get("PRIV_FULL_TOKEN", os.environ.get("REPO_TOKEN", ""))

    assert full_api_token is not None and len(full_api_token) > 0

    g = Github(auth=Auth.Token(full_api_token))

    limits: RateLimitOverview.RateLimitOverview = g.get_rate_limit()
    print(f"{type(limits)=}")
    print(limits)

    print(f"{type(limits.raw_data)=}")
    pprint(limits.raw_data)

    core = limits.resources.core
    print(f"{type(core)=}")
    print(f"{core=}")

    search = limits.resources.search
    print(f"{type(search)=}")
    print(f"{search=}")

    code_search = limits.resources.code_search
    print(f"{type(code_search)=}")
    print(f"{code_search=}")


if __name__ == "__main__":
    # get_usage_info()
    main()
