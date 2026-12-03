"""Where a player's game state is saved.

FileStore:   local mode. One JSON file on disk (save/progress.json or save/demo.json).
VolumeStore: Databricks App mode. One JSON file per player in a Unity Catalog volume,
             written via the Files API with the app's service-principal identity.
             (The app's own disk is wiped on restart/redeploy, so it can't be used.)

Both expose the same two methods: load() -> dict | None, save(dict).
"""
import hashlib
import json
import os

import dbx


class FileStore:
    def __init__(self, path):
        self.path = path

    def load(self):
        if not os.path.exists(self.path):
            return None
        with open(self.path) as f:
            return json.load(f)

    def save(self, state):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written save


def player_file_name(player):
    # Hash the email so file names don't expose who's playing; the email is kept inside the JSON.
    return hashlib.sha256(player.lower().encode()).hexdigest()[:32] + ".json"


class VolumeStore:
    def __init__(self, volume_path, player, demo):
        base = volume_path.rstrip("/")
        self.path = f"{base}/{'demo' if demo else 'live'}/{player_file_name(player)}"
        self.player = player

    def load(self):
        data = dbx.files_download(self.path)
        return json.loads(data) if data is not None else None

    def save(self, state):
        state = dict(state, player=self.player)
        dbx.files_upload(self.path, json.dumps(state, indent=2).encode())
