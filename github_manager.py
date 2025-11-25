import os
import json
import base64
import requests


class GitHubFileManager:
    def __init__(self):
        self.token = os.environ["GITHUB_TOKEN"]
        self.repo = os.environ["GITHUB_REPO"]
        self.api_base = f"https://api.github.com/repos/{self.repo}/contents"

    def get_file(self, path):
        url = f"{self.api_base}/{path}"
        headers = {"Authorization": f"Bearer {self.token}"}
        r = requests.get(url, headers=headers)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def update_file(self, path, data, message="Update processed.json"):
        existing = self.get_file(path)
        sha = existing["sha"] if existing else None

        content_b64 = base64.b64encode(
            json.dumps(data, indent=2).encode()
        ).decode()

        payload = {"message": message, "content": content_b64}
        if sha:
            payload["sha"] = sha

        url = f"{self.api_base}/{path}"
        headers = {"Authorization": f"Bearer {self.token}"}

        r = requests.put(url, headers=headers, json=payload)
        r.raise_for_status()
        return r.json()
