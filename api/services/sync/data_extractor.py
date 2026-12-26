import glob
import json
import os
import shutil


def extract_data(repo_dir):
    styli = []
    records = []

    styli_path = os.path.join(repo_dir, "data", "styli.json")
    if not os.path.isfile(styli_path):
        raise FileNotFoundError("Styli file not found: %s" % styli_path)
    with open(styli_path, "r") as f:
        styli = json.load(f)

    collection_path = os.path.join(repo_dir, "data", "collection.json")
    if not os.path.isfile(collection_path):
        raise FileNotFoundError("Collection file not found: %s" % collection_path)
    with open(collection_path, "r") as f:
        collection = json.load(f)

    missing = []
    for entry in collection:
        release_id = str(entry.get("release_id", ""))
        part = entry.get("part")
        album_name = release_id if part is None else f"{release_id}-{part}"
        album_file = os.path.join(repo_dir, "data", "albums", album_name + ".json")
        if not os.path.isfile(album_file):
            missing.append(album_file)
            continue
        with open(album_file, "r") as f:
            album_data = json.load(f)
        record = {
            "id": str(int(entry.get("id", "0"))),
            "release_id": str(entry.get("release_id", "")),
            "master_id": str(entry.get("master_id", "")),
            "title": album_data.get("title", ""),
            "artist": album_data.get("artist", ""),
            "sides": album_data.get("sides", []),
            "part": part,
        }
        records.append(record)

    if missing:
        raise FileNotFoundError("%d/%d album files missing, first: %s" % (len(missing), len(collection), missing[0]))

    return styli, records


def copy_images(repo_dir, dest_dir):
    os.makedirs(dest_dir, exist_ok=True)
    for src in glob.glob(os.path.join(repo_dir, "images", "*.jpeg")):
        shutil.copy2(src, dest_dir)
