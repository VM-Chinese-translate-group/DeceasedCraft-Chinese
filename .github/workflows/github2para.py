"""Preview or upload the English source files used by DeceasedCraft."""

import json
import os
from pathlib import Path, PurePosixPath

import requests

API_BASE = "https://paratranz.cn/api"
SOURCE_DIR = Path("Source")


def source_files():
    files = {}
    for local_path in sorted(SOURCE_DIR.rglob("en_us*.json")):
        relative_path = PurePosixPath(local_path.relative_to(SOURCE_DIR).as_posix())
        if relative_path.parts[0] == "original_lang":
            continue
        # Keep the hosted shard paths when uploading the locally split pack language.
        if (
            relative_path.parent == PurePosixPath("lang")
            and relative_path.name.startswith("en_us_")
        ):
            remote_path = PurePosixPath("kubejs/assets/vm/lang") / relative_path.name
        elif relative_path.name == "en_us.json":
            remote_path = relative_path
        else:
            continue
        if remote_path in files:
            raise ValueError(f"Multiple source files map to {remote_path}.")
        files[remote_path] = local_path
    if not files:
        raise ValueError("No English JSON sources found in Source.")
    return files


def request(session, method, url, **kwargs):
    try:
        response = session.request(
            method, url, timeout=(10, 120), allow_redirects=False, **kwargs
        )
    except requests.RequestException:
        raise RuntimeError(f"{method} {url} failed before a response was received.") from None
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"{method} {url} failed with HTTP {response.status_code}.")
    return response


class DuplicateJsonKey(ValueError):
    pass


def unique_json_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise DuplicateJsonKey
    return data


def json_object(content, label):
    try:
        data = json.loads(content.decode("utf-8-sig"), object_pairs_hook=unique_json_keys)
    except DuplicateJsonKey:
        raise ValueError(f"{label} contains duplicate JSON keys.") from None
    except ValueError:
        raise ValueError(f"{label} contains invalid UTF-8 JSON.") from None
    if not isinstance(data, dict):
        raise ValueError(f"{label} must contain a JSON object.")
    return data


def language_leaves(value, path=()):
    if isinstance(value, dict):
        children = value.items()
    elif isinstance(value, list):
        children = enumerate(value)
    else:
        yield path, value
        return

    for key, child in children:
        yield from language_leaves(child, (*path, key))


def normalized_file_path(name):
    return PurePosixPath(name.replace("\\", "/").lstrip("/"))


def remote_ids(session, files_url):
    response = request(session, "GET", files_url)
    try:
        entries = response.json()
    except ValueError:
        raise ValueError("ParaTranz returned an invalid file list.") from None
    if not isinstance(entries, list):
        raise ValueError("ParaTranz returned an invalid file list.")

    ids = {}
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("name"), str)
            or type(entry.get("id")) is not int
            or entry["id"] <= 0
        ):
            raise ValueError("ParaTranz returned an invalid file entry.")
        remote_path = normalized_file_path(entry["name"])
        if remote_path in ids:
            raise ValueError("ParaTranz returned duplicate file paths.")
        ids[remote_path] = entry["id"]
    return ids


def remote_source(session, file_url, remote_path):
    response = request(session, "GET", f"{file_url}/content")
    wrapper = json_object(response.content, f"Response for {remote_path}")
    content = wrapper.get("content")
    if not isinstance(content, str):
        raise ValueError(f"ParaTranz returned no source content for {remote_path}.")
    return json_object(content.encode("utf-8"), f"Remote file {remote_path}")


def confirm_upload(session, files_url, remote_path, file_id, content, response):
    result = json_object(response.content, f"Upload response for {remote_path}")
    status = result.get("status")
    if status == "hashMatched" and file_id is not None:
        old = remote_source(session, f"{files_url}/{file_id}", remote_path)
        if old == json_object(content, f"Local source for {remote_path}"):
            print(f"Already up to date {remote_path}", flush=True)
            return
    elif status is None:
        file = result.get("file", result)
        if isinstance(file, dict):
            returned_id = file.get("id")
            name = file.get("name")
            if (
                type(returned_id) is int
                and returned_id > 0
                and (file_id is None or returned_id == file_id)
                and isinstance(name, str)
                and normalized_file_path(name) == remote_path
            ):
                print(f"Uploaded {remote_path} (file ID {returned_id})", flush=True)
                return
    raise RuntimeError(f"ParaTranz did not confirm the upload for {remote_path}.")


def sync(session, files_url, apply):
    source = source_files()
    ids = remote_ids(session, files_url)
    plan = []

    for remote_path, local_path in source.items():
        try:
            content = local_path.read_bytes()
        except OSError:
            raise ValueError(f"Cannot read source file {local_path}.") from None
        new = json_object(content, str(local_path))
        file_id = ids.get(remote_path)
        if file_id is None:
            old = {}
            action = "CREATE"
        else:
            old = remote_source(session, f"{files_url}/{file_id}", remote_path)
            action = "SKIP" if new == old else "UPDATE"
        new_leaves = dict(language_leaves(new))
        old_leaves = dict(language_leaves(old))
        added = len(new_leaves.keys() - old_leaves.keys())
        modified = sum(
            new_leaves[key] != old_leaves[key] for key in new_leaves.keys() & old_leaves.keys()
        )
        removed = len(old_leaves.keys() - new_leaves.keys())
        print(f"{action} {remote_path} (+{added}, ~{modified}, -{removed})", flush=True)
        if action != "SKIP":
            plan.append((remote_path, file_id, content))

    print(f"{len(plan)} to upload, {len(source) - len(plan)} unchanged.", flush=True)
    print("Counts show added, modified and removed keys. Remote files are retained.", flush=True)
    if not apply:
        return

    for remote_path, file_id, content in plan:
        files = {"file": (remote_path.name, content, "application/json")}
        if file_id is None:
            directory = "" if remote_path.parent == PurePosixPath(".") else f"{remote_path.parent}/"
            response = request(session, "POST", files_url, data={"path": directory}, files=files)
        else:
            response = request(session, "POST", f"{files_url}/{file_id}", files=files)
        confirm_upload(session, files_url, remote_path, file_id, content, response)


def main():
    token = os.environ.get("API_TOKEN", "").strip()
    project = os.environ.get("PROJECT_ID", "").strip()
    if not token or not project.isascii() or not project.isdecimal() or int(project) <= 0:
        raise ValueError("Set API_TOKEN and a positive PROJECT_ID.")
    mode = os.environ.get("APPLY", "false")
    if mode not in {"true", "false"}:
        raise ValueError("APPLY must be true or false.")
    print("Apply mode" if mode == "true" else "Preview mode", flush=True)

    with requests.Session() as session:
        session.headers["Authorization"] = token
        sync(session, f"{API_BASE}/projects/{int(project)}/files", apply=mode == "true")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
