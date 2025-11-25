import os
import base64
import json
import requests

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPO = os.environ.get("GITHUB_REPO")        # example: "althaf/doi-bot"
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")

if not GITHUB_TOKEN or not GITHUB_REPO:
    raise SystemExit("Missing GITHUB_TOKEN or GITHUB_REPO environment variables")


def get_file_sha(file_path):
    """Returns current GitHub file SHA or None if file does not exist."""
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{file_path}"
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}"}

    r = requests.get(api_url, headers=headers)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()["sha"]


def push_processed_json(local_data):
    """
    Upload local processed.json to GitHub.
    """
    file_path = "processed.json"
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{file_path}"

    sha = get_file_sha(file_path)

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

    r = requests.put(api_url, headers=headers, json=payload)

    try:
        r.raise_for_status()
        print("✓ GitHub: processed.json updated")
    except Exception as e:
        print("❌ GitHub update failed:", r.text)
        raise e


# ---------------------------------------------------------------
# NEW: Upload unprocessed.json to GitHub
# ---------------------------------------------------------------
def push_unprocessed_json(local_data):
    """
    Upload local unprocessed.json to GitHub.
    """
    file_path = "unprocessed.json"
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{file_path}"

    # Retrieve existing SHA (if file already exists)
    sha = get_file_sha(file_path)

    encoded = base64.b64encode(
        json.dumps(local_data, indent=2).encode("utf-8")
    ).decode("utf-8")

    payload = {
        "message": "Update unprocessed.json",
        "content": encoded,
        "branch": GITHUB_BRANCH,
    }

    if sha:
        payload["sha"] = sha  # required for updating existing GitHub file

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Content-Type": "application/json",
    }

    r = requests.put(api_url, headers=headers, json=payload)

    try:
        r.raise_for_status()
        print("✓ GitHub: unprocessed.json updated")
    except Exception as e:
        print("❌ GitHub update failed:", r.text)
        raise e
