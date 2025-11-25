import os
import base64
import json
import requests

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPO = os.environ.get("GITHUB_REPO")        # example: "althaf/doi-bot"
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
GITHUB_FILE_PATH = "processed.json"

if not GITHUB_TOKEN or not GITHUB_REPO:
    raise SystemExit("Missing GITHUB_TOKEN or GITHUB_REPO environment variables")


API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_FILE_PATH}"


def get_file_sha():
    """Returns current GitHub file SHA or None if file does not exist."""
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}"}

    r = requests.get(API_URL, headers=headers)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()["sha"]


def push_processed_json(local_data):
    """
    Upload local processed.json to GitHub.
    local_data → Python list or dict
    """

    sha = get_file_sha()

    encoded = base64.b64encode(
        json.dumps(local_data, indent=2).encode("utf-8")
    ).decode("utf-8")

    payload = {
        "message": "Update processed.json",
        "content": encoded,
        "branch": GITHUB_BRANCH,
    }

    if sha:
        payload["sha"] = sha  # required for updating existing file

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Content-Type": "application/json",
    }

    r = requests.put(API_URL, headers=headers, json=payload)

    try:
        r.raise_for_status()
        print("✓ GitHub: processed.json updated")
    except Exception as e:
        print("❌ GitHub update failed:", r.text)
        raise e
