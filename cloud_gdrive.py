import os
from pathlib import Path
import sys
import types

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("FLET_APP_STORAGE_DATA") or APP_DIR)
DATA_DIR.mkdir(parents=True, exist_ok=True)

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
CREDENTIALS_FILE = APP_DIR / "credentials.json"
TOKEN_FILE = DATA_DIR / "token.json"
REMOTE_FOLDER_NAME = "Emulgent"


def _ensure_wsgiref_stub() -> None:
    if "wsgiref" in sys.modules:
        return
    try:
        import wsgiref.simple_server
        import wsgiref.util
    except ModuleNotFoundError:
        pkg = types.ModuleType("wsgiref")
        simple_server = types.ModuleType("wsgiref.simple_server")
        util = types.ModuleType("wsgiref.util")
        simple_server.WSGIRequestHandler = object
        simple_server.WSGIServer = object
        simple_server.make_server = lambda *args, **kwargs: None
        pkg.simple_server = simple_server
        pkg.util = util
        sys.modules["wsgiref"] = pkg
        sys.modules["wsgiref.simple_server"] = simple_server
        sys.modules["wsgiref.util"] = util


def get_drive_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = None
    if TOKEN_FILE.is_file():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            _ensure_wsgiref_stub()
            from google_auth_oauthlib.flow import InstalledAppFlow

            flow = InstalledAppFlow.from_client_secrets_file(
                str(CREDENTIALS_FILE),
                SCOPES,
            )
            creds = flow.run_local_server(port=0)

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    return build("drive", "v3", credentials=creds)


def get_or_create_folder(service, folder_name: str = REMOTE_FOLDER_NAME) -> str:
    query = (
        f"name = '{folder_name}' "
        "and mimeType = 'application/vnd.google-apps.folder' "
        "and trashed = false"
    )
    resp = service.files().list(q=query, spaces="drive", fields="files(id, name)").execute()
    files = resp.get("files", [])
    if files:
        return files[0]["id"]

    meta = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    created = service.files().create(body=meta, fields="id").execute()
    return created["id"]


def _find_file_in_folder(service, folder_id: str, filename: str) -> str | None:
    query = f"name = '{filename}' and '{folder_id}' in parents and trashed = false"
    resp = service.files().list(q=query, spaces="drive", fields="files(id, name)").execute()
    files = resp.get("files", [])
    return files[0]["id"] if files else None


def upload_file(service, folder_id: str, local_path: Path, remote_name: str | None = None) -> str:
    from googleapiclient.http import MediaFileUpload

    target_name = remote_name or local_path.name
    media = MediaFileUpload(str(local_path), resumable=True)
    existing_id = _find_file_in_folder(service, folder_id, target_name)

    if existing_id:
        updated = service.files().update(fileId=existing_id, media_body=media, fields="id").execute()
        return updated["id"]

    meta = {"name": target_name, "parents": [folder_id]}
    created = service.files().create(body=meta, media_body=media, fields="id").execute()
    return created["id"]


def download_file(service, folder_id: str, remote_name: str, destination: Path) -> Path:
    from googleapiclient.http import MediaIoBaseDownload

    file_id = _find_file_in_folder(service, folder_id, remote_name)
    if not file_id:
        raise FileNotFoundError(f"Файл {remote_name} не найден в папке {REMOTE_FOLDER_NAME}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    request = service.files().get_media(fileId=file_id)
    with destination.open("wb") as out:
        downloader = MediaIoBaseDownload(out, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return destination


def upload_backup(zip_path: Path, manifest_path: Path) -> tuple[str, str]:
    service = get_drive_service()
    folder_id = get_or_create_folder(service)
    zip_id = upload_file(service, folder_id, zip_path, "saves.zip")
    manifest_id = upload_file(service, folder_id, manifest_path, "manifest.json")
    return zip_id, manifest_id


def download_backup(target_dir: Path) -> tuple[Path, Path | None]:
    service = get_drive_service()
    folder_id = get_or_create_folder(service)
    zip_path = download_file(service, folder_id, "saves.zip", target_dir / "saves.zip")
    manifest_path: Path | None = None
    try:
        manifest_path = download_file(
            service,
            folder_id,
            "manifest.json",
            target_dir / "manifest.json",
        )
    except FileNotFoundError:
        manifest_path = None
    return zip_path, manifest_path
