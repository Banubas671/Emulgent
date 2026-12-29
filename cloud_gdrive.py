import io
import os
from pathlib import Path
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("FLET_APP_STORAGE_DATA") or APP_DIR)
DATA_DIR.mkdir(parents=True, exist_ok=True)
CREDENTIALS_FILE = APP_DIR / "credentials.json"
TOKEN_FILE = DATA_DIR / "token.json"
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
DRIVE_FOLDER_NAME = "Emulgent"
FOLDER_MIME = "application/vnd.google-apps.folder"


def get_drive_service():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    creds = None
    if TOKEN_FILE.is_file():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDENTIALS_FILE.is_file():
                raise FileNotFoundError(
                    f"Не найден файл credentials.json рядом с программой: {CREDENTIALS_FILE}"
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(CREDENTIALS_FILE),
                SCOPES,
            )
            creds = flow.run_local_server(port=0)

        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    return build("drive", "v3", credentials=creds, cache_discovery=False)


def get_or_create_folder(service, folder_name: str = DRIVE_FOLDER_NAME) -> str:
    query = (
        f"name = '{folder_name}' and "
        f"mimeType = '{FOLDER_MIME}' and trashed = false"
    )
    resp = (
        service.files()
        .list(q=query, spaces="drive", fields="files(id, name)", pageSize=10)
        .execute()
    )
    files = resp.get("files", [])
    if files:
        return files[0]["id"]

    meta = {
        "name": folder_name,
        "mimeType": FOLDER_MIME,
    }
    created = service.files().create(body=meta, fields="id").execute()
    return created["id"]


def _find_file_in_folder(service, folder_id: str, filename: str) -> str | None:
    escaped = filename.replace("'", "\\'")
    query = (
        f"name = '{escaped}' and '{folder_id}' in parents and trashed = false"
    )
    resp = (
        service.files()
        .list(q=query, spaces="drive", fields="files(id, name)", pageSize=10)
        .execute()
    )
    files = resp.get("files", [])
    return files[0]["id"] if files else None


def upload_file(local_path: Path, remote_name: str | None = None) -> str:
    path = Path(local_path)
    if not path.is_file():
        raise FileNotFoundError(f"Файл не найден: {path}")

    target_name = remote_name or path.name
    service = get_drive_service()
    folder_id = get_or_create_folder(service)
    existing_id = _find_file_in_folder(service, folder_id, target_name)
    media = MediaFileUpload(str(path), resumable=True)

    if existing_id:
        updated = (
            service.files()
            .update(fileId=existing_id, media_body=media, fields="id")
            .execute()
        )
        return updated["id"]

    meta = {
        "name": target_name,
        "parents": [folder_id],
    }
    created = (
        service.files()
        .create(body=meta, media_body=media, fields="id")
        .execute()
    )
    return created["id"]


def upload_backup(zip_path: Path, manifest_path: Path) -> tuple[str, str]:
    zip_id = upload_file(zip_path, "saves.zip")
    manifest_id = upload_file(manifest_path, "manifest.json")
    return zip_id, manifest_id


def download_file(remote_name: str, local_target: Path) -> Path:
    service = get_drive_service()
    folder_id = get_or_create_folder(service)
    file_id = _find_file_in_folder(service, folder_id, remote_name)
    if not file_id:
        raise FileNotFoundError(
            f"Файл '{remote_name}' не найден в папке '{DRIVE_FOLDER_NAME}' на Google Диске."
        )

    target = Path(local_target)
    target.parent.mkdir(parents=True, exist_ok=True)
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(str(target), "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return target


def download_backup(target_dir: Path) -> tuple[Path, Path]:
    dest = Path(target_dir)
    dest.mkdir(parents=True, exist_ok=True)
    zip_file = download_file("saves.zip", dest / "saves.zip")
    manifest_file = download_file("manifest.json", dest / "manifest.json")
    return zip_file, manifest_file
