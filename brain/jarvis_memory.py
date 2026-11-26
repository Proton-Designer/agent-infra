"""Jarvis's brain in Drive: the one place Jarvis may write inside Atlas besides in-place edits (TASK-180, Ayman 2026-11-24).

Scope: ONLY the folder Atlas/_Agents/Jarvis (identified by Drive id, never by name) and everything under it. Every call checks the
ancestry of the file or parent it touches, by id, up to that folder; the folder itself must sit inside Atlas. A folder merely NAMED
"Jarvis" somewhere else has another id and is refused. There is no trash, delete, sharing or move here.

Reading and in-place updates use the brain_write service account (scope `drive`). CREATING a note is a separate, pluggable `Creator`:
a service account has no storage quota (Drive answers 403 for any new content), so creation needs a user credential. The shipped
`UserOAuthCreator` uses scope drive.file ONLY and is OFF unless JARVIS_DRIVE_CREATOR=oauth AND Ayman has signed in once:

    uv run python -m brain.jarvis_memory auth        (one command; opens a browser; needs ~/.config/agent-infra/google-oauth-client.json)

Without a creator, create_* raises CreateUnavailable and the caller queues the note (jarvis l6_orchestrator/memory_sync.py).
CLI (JSON on stdout, text on stdin): tree | read ID | update ID [--expect TS] | create-note PARENT NAME | create-folder PARENT NAME | auth.
Every write appends a line to ~/Library/Logs/agent-infra/brain-write.log (BRAIN_WRITE_LOG overrides) with tool prefix `jarvis_`."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from brain import proposals, usage, write_guard
from brain.write_mcp import (
    ATLAS_ID,
    DOC_MIME,
    FOLDER_MIME,
    KEY_FILE,
    LOG_FILE,
    MAX_DEPTH,
    TEXT_CAP,
    GoogleWriteDrive,
    WriteRefused,
)

JARVIS_ID = "1uIk0E2DmioTFQTdUhB4I5BP7Zc9eCUBy"  # Atlas/_Agents/Jarvis; JARVIS_DRIVE_FOLDER_ID overrides (tests)
CREATOR_SCOPE = "https://www.googleapis.com/auth/drive.file"
KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT = "agent-infra-jarvis-creator", "jarvis-memory"
LIST_FIELDS = "nextPageToken,files(id,name,mimeType,parents,modifiedTime,md5Checksum,size,trashed)"
NAME_MAX = 120
WRITE_CAP = 1_000_000
NOTE_MIMES = frozenset(
    {"text/markdown", "text/plain", "text/x-markdown", "application/vnd.google-apps.document"}
)


class JarvisRefused(WriteRefused):
    """A guard said no (safe to show the caller)."""


class CreateUnavailable(JarvisRefused):
    """No creator is configured (or signed in): the caller should queue the note."""


class Creator(Protocol):
    def create_folder(self, parent_id: str, name: str) -> dict[str, Any]: ...
    def create_note(self, parent_id: str, name: str, text: str) -> dict[str, Any]: ...


class JarvisDrive(Protocol):
    def get(self, file_id: str) -> dict[str, Any]: ...
    def list_children(self, parent_id: str) -> list[dict[str, Any]]: ...
    def read_full(self, file_id: str, mime: str) -> str: ...
    def update_content(self, file_id: str, markdown: str, mime: str) -> dict[str, Any]: ...


class GoogleJarvisDrive(GoogleWriteDrive):
    def list_children(self, parent_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token = None
        while True:
            r = (
                self._svc.files()
                .list(
                    q=f"'{parent_id}' in parents and trashed=false",
                    fields=LIST_FIELDS,
                    pageSize=200,
                    pageToken=token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            out += r.get("files", [])
            token = r.get("nextPageToken")
            if not token:
                return out


class UserOAuthCreator:
    """Creates folders and notes as Ayman (his quota) with scope drive.file only. Token in the Keychain (file fallback); never in the repo.
    drive.file lets the app see only files it created: that is enough to create, and it means a stolen token cannot read Atlas."""

    def __init__(self, service: Any) -> None:
        self._svc = service

    @classmethod
    def from_store(cls, store: Any = None) -> UserOAuthCreator:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        from brain.auth import AuthError, default_store

        store = store or default_store(
            "~/.config/agent-infra/jarvis-creator-token.json", KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT
        )
        info = store.load()
        if not info or not info.get("refresh_token"):
            raise CreateUnavailable(
                "not signed in: run `uv run python -m brain.jarvis_memory auth` once"
            )
        if set(info.get("scopes") or []) != {CREATOR_SCOPE}:
            raise AuthError("the saved creator credentials are not exactly the drive.file scope")
        creds = Credentials.from_authorized_user_info(info, scopes=[CREATOR_SCOPE])
        return cls(build("drive", "v3", credentials=creds, cache_discovery=False))

    def create_folder(self, parent_id: str, name: str) -> dict[str, Any]:
        return (
            self._svc.files()
            .create(
                body={"name": name, "parents": [parent_id], "mimeType": FOLDER_MIME},
                fields="id,name,mimeType,parents,modifiedTime",
                supportsAllDrives=True,
            )
            .execute()
        )

    def create_note(self, parent_id: str, name: str, text: str) -> dict[str, Any]:
        from googleapiclient.http import MediaIoBaseUpload

        media = MediaIoBaseUpload(
            io.BytesIO(text.encode("utf-8")), mimetype="text/markdown", resumable=False
        )
        return (
            self._svc.files()
            .create(
                body={"name": name, "parents": [parent_id], "mimeType": "text/markdown"},
                media_body=media,
                fields="id,name,mimeType,parents,modifiedTime,md5Checksum",
                supportsAllDrives=True,
            )
            .execute()
        )


def sign_in(client_json: str = "~/.config/agent-infra/google-oauth-client.json") -> None:
    """The one-time interactive consent (needs a human). Stores a drive.file-only refresh token."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    from brain.auth import AuthError, authorized_user_info, default_store

    path = Path(client_json).expanduser()
    if not path.is_file():
        raise AuthError(
            f"OAuth client JSON not found at {path} (Desktop-app client, see NEEDS-USER)"
        )
    config = json.loads(path.read_text())
    flow = InstalledAppFlow.from_client_secrets_file(
        str(path), scopes=[CREATOR_SCOPE], autogenerate_code_verifier=True
    )
    creds = flow.run_local_server(
        host="127.0.0.1", bind_addr="127.0.0.1", port=0, access_type="offline", prompt="consent",
        authorization_prompt_message="Open this URL to let Jarvis create its OWN memory notes (drive.file only):\n{url}",
        success_message="Jarvis memory sign-in done: you can close this window.",
    )  # fmt: skip
    if not getattr(creds, "refresh_token", None):
        raise AuthError(
            "Google returned no refresh token; remove the app at myaccount.google.com/permissions and retry"
        )
    if set(getattr(creds, "scopes", None) or [CREATOR_SCOPE]) != {CREATOR_SCOPE}:
        raise AuthError("Google granted a different scope than drive.file: refusing")
    info = authorized_user_info(config, str(creds.refresh_token))
    info["scopes"] = [CREATOR_SCOPE]
    default_store(
        "~/.config/agent-infra/jarvis-creator-token.json", KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT
    ).save(info)


def _valid_name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > NAME_MAX
        or any(c in name for c in "/\\\0\n\r")
    ):
        raise JarvisRefused("that is not a valid note or folder name")
    if name in (".", "..") or name != name.strip():
        raise JarvisRefused("that is not a valid note or folder name")
    return name


class JarvisMemory:
    """The guards and the audit log around a JarvisDrive (+ optional Creator). All methods block (the CLI calls them one at a time)."""

    def __init__(
        self,
        drive: JarvisDrive,
        creator: Creator | None = None,
        root_id: str = JARVIS_ID,
        atlas_id: str = ATLAS_ID,
        log_path: str | None = None,
        clock: Callable[[], float] = time.time,
        guards: bool | None = None,  # TASK-245; None = the BRAIN_WRITE_GUARDS setting
    ) -> None:
        self.drive, self.creator, self.root, self.atlas = drive, creator, root_id, atlas_id
        self.guards = write_guard.enabled() if guards is None else guards
        self.log_path = Path(
            os.path.expanduser(log_path or os.environ.get("BRAIN_WRITE_LOG") or LOG_FILE)
        )
        self.clock = clock
        self._root_ok: bool | None = None

    # ---- guards: ancestry by id ---------------------------------------------------------------------------
    def _reaches(self, file_id: str, target: str) -> bool:
        seen: set[str] = set()
        frontier = [file_id]
        for _ in range(MAX_DEPTH):
            nxt: list[str] = []
            for fid in frontier:
                if fid == target:
                    return True
                if fid in seen:
                    continue
                seen.add(fid)
                try:
                    meta = self.drive.get(fid)
                except Exception:
                    continue  # unreadable ancestor: not a route
                nxt += list(meta.get("parents") or [])
            if not nxt:
                return False
            frontier = nxt
        return False

    def _root_in_atlas(self) -> bool:
        if self._root_ok is None:
            self._root_ok = self._reaches(self.root, self.atlas)
        return self._root_ok

    def in_jarvis(self, file_id: str) -> bool:
        return self._root_in_atlas() and self._reaches(file_id, self.root)

    def _guard(self, file_id: str, *, folder_ok: bool = False) -> dict[str, Any]:
        if not isinstance(file_id, str) or not file_id.replace("-", "").replace("_", "").isalnum():
            raise JarvisRefused("not a Drive id")
        try:
            meta = self.drive.get(file_id)
        except Exception as e:
            raise JarvisRefused(f"cannot read that file ({type(e).__name__})") from None
        if meta.get("trashed"):
            raise JarvisRefused("that file is in the trash")
        mime = meta.get("mimeType")
        if mime == FOLDER_MIME and not folder_ok:
            raise JarvisRefused("folders are not notes")
        if (
            mime != FOLDER_MIME and mime not in NOTE_MIMES
        ):  # shortcuts, images, binaries: never read or overwritten here
            raise JarvisRefused("that is not a text note")
        if not self.in_jarvis(file_id):
            raise JarvisRefused("that is not inside Atlas/_Agents/Jarvis")
        return meta

    def _log(self, tool: str, meta: dict[str, Any], **extra: Any) -> None:
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())), "tool": f"jarvis_{tool}",
                "file_id": meta.get("id"), "title": meta.get("name"), **extra}  # fmt: skip
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    def _refuse(self, tool: str, found: write_guard.Refusal | None) -> None:
        if found:  # TASK-245: count the reason (never the text) and say no
            usage.record_refusal(f"jarvis_{tool}", found[0])
            raise JarvisRefused(found[1])

    # ---- reads ---------------------------------------------------------------------------------------------
    def tree(self) -> list[dict[str, Any]]:
        """Every note and folder under the Jarvis folder: path (relative, '/'-joined names), id, mimeType, modifiedTime, md5Checksum."""
        if not self._root_in_atlas():
            raise JarvisRefused("the Jarvis folder is not inside Atlas")
        out: list[dict[str, Any]] = []
        stack: list[tuple[str, str]] = [(self.root, "")]
        while stack:
            fid, prefix = stack.pop()
            for c in self.drive.list_children(fid):
                if c.get("trashed"):
                    continue
                path = prefix + c["name"]
                out.append({"path": path, "id": c["id"], "mimeType": c.get("mimeType"),
                            "modifiedTime": c.get("modifiedTime"), "md5Checksum": c.get("md5Checksum"), "size": c.get("size")})  # fmt: skip
                if c.get("mimeType") == FOLDER_MIME:
                    stack.append((c["id"], path + "/"))
        return sorted(out, key=lambda e: e["path"])

    def read(self, file_id: str) -> dict[str, Any]:
        meta = self._guard(file_id)
        return {"id": meta["id"], "title": meta.get("name"), "modifiedTime": meta.get("modifiedTime"),
                "text": self.drive.read_full(file_id, meta.get("mimeType", ""))}  # fmt: skip

    # ---- writes --------------------------------------------------------------------------------------------
    def update(
        self, file_id: str, text: str, expected_modified: str | None = None
    ) -> dict[str, Any]:
        meta = self._guard(file_id)
        if len(text) > WRITE_CAP:
            raise JarvisRefused("that note is too large")
        if expected_modified and meta.get("modifiedTime") != expected_modified:
            raise JarvisRefused(
                f"changed in Drive since you read it (now {meta.get('modifiedTime')}): pull first"
            )
        if self.guards or proposals.enabled():
            mime = meta.get("mimeType", "")
            current, doc = self.drive.read_full(file_id, mime), mime == DOC_MIME
            if self.guards:
                self._refuse(
                    "update",
                    write_guard.check_whole_replace(current, text, TEXT_CAP, doc=doc)
                    or write_guard.check(current, text, doc=doc),
                )
            # everything here lies under _Agents (one domain): only hiding or unhiding a note can change who sees it
            self._refuse(
                "update",
                write_guard.check_audience(
                    write_guard.audience(
                        current, str(meta.get("name") or ""), ["_Agents"], doc=doc
                    ),
                    write_guard.audience(text, str(meta.get("name") or ""), ["_Agents"], doc=doc),
                ),
            )
        new = self.drive.update_content(file_id, text, meta.get("mimeType", ""))
        self._log(
            "update",
            meta,
            old_modified=meta.get("modifiedTime"),
            new_modified=new.get("modifiedTime"),
            chars=len(text),
        )
        return {
            "id": new["id"],
            "modifiedTime": new.get("modifiedTime"),
            "md5Checksum": new.get("md5Checksum"),
        }

    def _creator(self) -> Creator:
        if self.creator is None:
            raise CreateUnavailable("no creator is enabled: queue the note")
        return self.creator

    def create_folder(self, parent_id: str, name: str) -> dict[str, Any]:
        self._guard(parent_id, folder_ok=True)
        if self.guards:
            self._refuse("create_folder", write_guard.scan(name, strict=True))
        meta = self._creator().create_folder(parent_id, _valid_name(name))
        self._log("create_folder", meta, parent=parent_id)
        return meta

    def create_note(self, parent_id: str, name: str, text: str) -> dict[str, Any]:
        parent = self._guard(parent_id, folder_ok=True)
        if parent.get("mimeType") != FOLDER_MIME:
            raise JarvisRefused("the parent is not a folder")
        if len(text) > WRITE_CAP:
            raise JarvisRefused("that note is too large")
        if self.guards:
            self._refuse(
                "create_note", write_guard.scan(name, strict=True) or write_guard.check(None, text)
            )
        meta = self._creator().create_note(parent_id, _valid_name(name), text)
        self._log("create_note", meta, parent=parent_id, chars=len(text))
        return meta


def build(*, with_creator: bool | None = None) -> JarvisMemory:
    drive = GoogleJarvisDrive(GoogleWriteDrive.from_key_file(KEY_FILE)._svc)
    creator: Creator | None = None
    if (
        with_creator
        if with_creator is not None
        else os.environ.get("JARVIS_DRIVE_CREATOR") == "oauth"
    ):
        try:
            creator = UserOAuthCreator.from_store()
        except CreateUnavailable:
            creator = None
    return JarvisMemory(drive, creator, root_id=os.environ.get("JARVIS_DRIVE_FOLDER_ID", JARVIS_ID),
                        atlas_id=os.environ.get("BRAIN_WRITE_ROOT_ID", ATLAS_ID))  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="brain.jarvis_memory")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tree")
    sub.add_parser("auth")
    sub.add_parser("status")
    r = sub.add_parser("read")
    r.add_argument("id")
    u = sub.add_parser("update")
    u.add_argument("id")
    u.add_argument("--expect")
    for n in ("create-note", "create-folder"):
        c = sub.add_parser(n)
        c.add_argument("parent")
        c.add_argument("name")
    a = p.parse_args(argv)
    try:
        if a.cmd == "auth":
            sign_in()
            out: Any = {"ok": True, "scope": CREATOR_SCOPE}
        else:
            jm = build()
            if a.cmd == "tree":
                out = jm.tree()
            elif a.cmd == "status":
                out = {"root": jm.root, "creator": "oauth" if jm.creator else None}
            elif a.cmd == "read":
                out = jm.read(a.id)
            elif a.cmd == "update":
                out = jm.update(a.id, sys.stdin.read(), a.expect)
            elif a.cmd == "create-folder":
                out = jm.create_folder(a.parent, a.name)
            else:
                out = jm.create_note(a.parent, a.name, sys.stdin.read())
    except CreateUnavailable as e:
        print(json.dumps({"error": "create_unavailable", "message": str(e)}))
        return 3
    except WriteRefused as e:
        print(json.dumps({"error": "refused", "message": str(e)}))
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
