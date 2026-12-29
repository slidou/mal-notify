"""Shared state persistence and Discord delivery helpers."""
import json
import math
import os
import subprocess
import tempfile


def atomic_save(path, state):
    fd, filename = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(state, file, indent=1)
            file.flush()
            os.fsync(file.fileno())
        os.replace(filename, path)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def publish_state(*paths):
    """Publie les fichiers d'état sur la branche Actions avant un envoi."""
    ref = os.environ.get("MAL_NOTIFY_STATE_REF")
    if not ref:
        return
    if not ref.startswith("refs/heads/"):
        raise ValueError("MAL Notify requires a branch for state persistence.")
    git_paths = [os.fspath(path) for path in paths]
    subprocess.run(["git", "add", "--", *git_paths], check=True, timeout=30)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet", "--", *git_paths], timeout=30)
    if diff.returncode not in (0, 1):
        diff.check_returncode()
    if diff.returncode == 0:
        return
    subprocess.run(["git", "commit", "--only", "-m", "state update", "--", *git_paths],
                   check=True, timeout=30)
    # Un push non fast-forward échoue avant le POST Discord, sans fusion de l'état.
    subprocess.run(["git", "push", "origin", f"HEAD:{ref}"], check=True, timeout=30)


def deliver_embed(http, webhook, embed, sleep):
    """True: accepted; False: definitely rejected; None: uncertain, do not resend."""
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    for attempt in range(3):
        try:
            response = http.post(webhook, json=payload, timeout=15, allow_redirects=False)
        except Exception:
            print("Discord delivery uncertain (network error).")
            return None
        code = response.status_code
        if code in (200, 204):
            return True
        if code == 429:
            try:
                raw = response.headers.get("Retry-After") or response.json().get("retry_after", 2)
                delay = float(raw)
                if not math.isfinite(delay) or delay < 0:
                    delay = 2
            except (TypeError, ValueError, AttributeError):
                delay = 2
            if delay > 30 or attempt == 2:
                return False
            sleep(delay)
            continue
        if 400 <= code < 500 and code != 408:
            print(f"Discord refused delivery (HTTP {code}).")
            return False
        print(f"Discord delivery uncertain (HTTP {code}).")
        return None
    return False


if __name__ == "__main__":
    publish_state("state.json", "state_manga.json")
