import asyncio
from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import threading
import urllib.parse
import urllib.request
import zipfile
import flet as ft
import cloud_gdrive


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("FLET_APP_STORAGE_DATA") or APP_DIR)
DATA_DIR.mkdir(parents=True, exist_ok=True)
LIBRARY_FILE = DATA_DIR / "library.json"
COVERS_DIR = DATA_DIR / "covers"
INCOMING_DIR = DATA_DIR / "incoming"
GAME_EXTENSIONS = ["iso", "cso", "chd", "pbp", "bin", "cue"]
IMAGE_EXTENSIONS = ["png", "jpg", "jpeg", "webp"]
PSP_MAX_BYTES = int(1.8 * 1024 * 1024 * 1024)
THUMB_REPOS = {
    "psp": "libretro-thumbnails/Sony_-_PlayStation_Portable",
    "ps2": "libretro-thumbnails/Sony_-_PlayStation_2",
    "ps1": "libretro-thumbnails/Sony_-_PlayStation_1",
}
LAN_HTTP_PORT = 8765
LAN_UDP_PORT = 8766
LAN_DISCOVER_MAGIC = b"SYNCEMU_DISCOVER_V1"
SYNC_ITEM_WIDTH = 220
_repo_index_cache: dict[str, list[str]] = {}


def pack_saves(source_folder: Path) -> tuple[Path, Path, str]:
    zip_path = source_folder.parent / "saves.zip"
    manifest_path = source_folder.parent / "manifest.json"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(source_folder.rglob("*")):
            if file_path.is_file():
                zf.write(file_path, arcname=file_path.relative_to(source_folder))

    sha256 = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    manifest = {
        "sha256": sha256,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "deviceName": platform.node(),
        "platform": platform.system().lower(),
        "sourceFolder": source_folder.name,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return zip_path, manifest_path, sha256


def unpack_saves_with_rollback(zip_path: Path, target_folder: Path) -> Path | None:
    rollback_dir = None
    if target_folder.is_dir() and any(target_folder.iterdir()):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        rollback_dir = target_folder.parent / "_rollback" / f"{target_folder.name}_{stamp}"
        rollback_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(target_folder, rollback_dir)

    target_folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(target_folder)
    return rollback_dir


def detect_platform(file_path: Path) -> str:
    lower_path = str(file_path).lower()
    if "ps1" in lower_path or "duckstation" in lower_path or "psx" in lower_path:
        return "ps1"
    if file_path.suffix.lower() in {".bin", ".cue"}:
        return "ps1"
    if "ps2" in lower_path or "pcsx2" in lower_path:
        return "ps2"
    if "psp" in lower_path or "ppsspp" in lower_path:
        return "psp"
    if file_path.suffix.lower() in {".cso", ".pbp"}:
        return "psp"
    try:
        if file_path.stat().st_size > PSP_MAX_BYTES:
            return "ps2"
    except OSError:
        pass
    return "psp"


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} Б"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} КБ"
    return f"{num_bytes / (1024 * 1024):.1f} МБ"


def describe_backup(zip_path: Path, manifest_path: Path | None) -> str:
    if not zip_path.is_file():
        return "копия не найдена"

    size_text = format_size(zip_path.stat().st_size)
    updated_at = "дата неизвестна"
    device_name = "устройство неизвестно"
    if manifest_path and manifest_path.is_file():
        try:
            meta = json.loads(manifest_path.read_text(encoding="utf-8"))
            updated_at = str(meta.get("updatedAt") or updated_at)
            device_name = str(meta.get("deviceName") or device_name)
        except (OSError, json.JSONDecodeError):
            pass
    return f"{size_text} | {updated_at} | {device_name}"


def count_by_platform(games: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for game in games:
        plat = game["platform"]
        counts[plat] = counts.get(plat, 0) + 1
    return counts


def load_library() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if LIBRARY_FILE.is_file():
        try:
            data = json.loads(LIBRARY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("games", [])
                emus = data.setdefault("emulators", {})
                if isinstance(emus, dict):
                    emus.setdefault("psp", "")
                    emus.setdefault("ps2", "")
                    emus.setdefault("ps1", "")
                data.setdefault("theme", "dark")
                data.setdefault("lanPeer", "")
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "games": [],
        "emulators": {"psp": "", "ps2": "", "ps1": ""},
        "theme": "dark",
        "lanPeer": "",
    }


def save_library(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LIBRARY_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _clean_title(text: str) -> str:
    no_tags = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text.lower())
    no_serial = re.sub(r"\b[a-z]{4}[-_ ]?\d{5}\b", " ", no_tags)
    no_sep = re.sub(r"[^a-z0-9а-яё]+", " ", no_serial)
    return re.sub(r"\s+", " ", no_sep).strip()


def _tokenize(text: str) -> list[str]:
    cleaned = _clean_title(text)
    return [tok for tok in cleaned.split(" ") if tok]


def _get_boxart_names(plat: str) -> list[str]:
    if plat in _repo_index_cache:
        return _repo_index_cache[plat]

    repo = THUMB_REPOS.get(plat)
    if not repo:
        return []

    tree_url = f"https://api.github.com/repos/{repo}/git/trees/HEAD?recursive=1"
    req = urllib.request.Request(tree_url, headers={"User-Agent": "Emulgent/0.27"})
    names: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            tree_data = json.loads(resp.read().decode("utf-8"))
        prefix = "Named_Boxarts/"
        for entry in tree_data.get("tree", []):
            path_str = str(entry.get("path", ""))
            if path_str.startswith(prefix) and path_str.lower().endswith(".png"):
                names.append(path_str[len(prefix):])
    except Exception:
        fallback_url = f"https://api.github.com/repos/{repo}/contents/Named_Boxarts"
        req_fb = urllib.request.Request(fallback_url, headers={"User-Agent": "Emulgent/0.27"})
        with urllib.request.urlopen(req_fb, timeout=15) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        names = [
            item["name"]
            for item in items
            if isinstance(item, dict) and str(item.get("name", "")).lower().endswith(".png")
        ]

    _repo_index_cache[plat] = names
    return names


def _is_subsequence(short: str, full: str) -> bool:
    idx = 0
    for ch in full:
        if idx < len(short) and ch == short[idx]:
            idx += 1
    return idx == len(short)


def _score_boxart(query_clean: str, query_tokens: list[str], filename: str) -> float:
    stem = filename[:-4]
    cand_clean = _clean_title(stem)
    cand_tokens = [tok for tok in cand_clean.split(" ") if tok]
    if not cand_tokens:
        return 0.0

    score = 0.0
    if query_clean == cand_clean:
        score += 10.0
    elif query_clean in cand_clean or cand_clean in query_clean:
        score += 5.5

    ratio = SequenceMatcher(None, query_clean, cand_clean).ratio()
    score += ratio * 4.5

    for q_tok in query_tokens:
        best_tok = 0.0
        for c_tok in cand_tokens:
            if q_tok == c_tok:
                best_tok = max(best_tok, 2.6)
            elif len(q_tok) >= 3 and (c_tok.startswith(q_tok) or q_tok in c_tok):
                best_tok = max(best_tok, 1.9)
            else:
                tok_ratio = SequenceMatcher(None, q_tok, c_tok).ratio()
                if tok_ratio >= 0.72:
                    best_tok = max(best_tok, tok_ratio * 2.0)
        score += best_tok

    initials = "".join(tok[0] for tok in cand_tokens if tok)
    sig_initials = "".join(
        tok[0] for tok in cand_tokens if tok not in {"the", "of", "and", "a", "an"}
    )
    compact_query = "".join(query_tokens)
    if len(compact_query) >= 3:
        if initials.startswith(compact_query) or sig_initials.startswith(compact_query):
            score += 6.0
        elif _is_subsequence(compact_query, initials) or _is_subsequence(compact_query, sig_initials):
            score += 3.5

    lower_name = filename.lower()
    if "(usa)" in lower_name:
        score += 0.35
    elif "(europe)" in lower_name:
        score += 0.25

    return score


def fetch_online_cover(title: str, plat: str, game_id: str) -> str | None:
    repo = THUMB_REPOS.get(plat)
    if not repo:
        return None

    query_clean = _clean_title(title)
    query_tokens = _tokenize(title)
    if not query_tokens:
        return None

    names = _get_boxart_names(plat)
    best_name = None
    best_score = 0.0

    for filename in names:
        score = _score_boxart(query_clean, query_tokens, filename)
        if score > best_score:
            best_score = score
            best_name = filename

    if not best_name or best_score < 2.4:
        return None

    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    target = COVERS_DIR / f"{game_id}.png"
    encoded = urllib.parse.quote(best_name)
    raw_url = f"https://raw.githubusercontent.com/{repo}/HEAD/Named_Boxarts/{encoded}"
    req = urllib.request.Request(raw_url, headers={"User-Agent": "Emulgent/0.27"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        target.write_bytes(resp.read())
    return str(target)


def make_game_id(game_path: str) -> str:
    return hashlib.sha1(game_path.lower().encode("utf-8")).hexdigest()[:12]


def _get_local_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def _normalize_peer_base(raw_peer: str) -> str:
    cleaned = raw_peer.strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        parsed = urllib.parse.urlparse(cleaned)
        host = parsed.hostname or ""
        port = parsed.port or LAN_HTTP_PORT
        return f"http://{host}:{port}"
    if ":" in cleaned:
        return f"http://{cleaned}"
    return f"http://{cleaned}:{LAN_HTTP_PORT}"


def start_udp_responder(stop_event: threading.Event, http_port: int = LAN_HTTP_PORT) -> None:
    def _loop():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", LAN_UDP_PORT))
            sock.settimeout(0.5)
        except OSError:
            sock.close()
            return

        payload = json.dumps(
            {
                "name": platform.node() or "Emulgent",
                "platform": platform.system().lower(),
                "port": http_port,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        try:
            while not stop_event.is_set():
                try:
                    data, addr = sock.recvfrom(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if data.strip() == LAN_DISCOVER_MAGIC:
                    try:
                        sock.sendto(payload, addr)
                    except OSError:
                        pass
        finally:
            sock.close()

    threading.Thread(target=_loop, daemon=True).start()


def discover_lan_peers(timeout: float = 1.6) -> list[dict]:
    local_ip = _get_local_ip()
    targets = {"255.255.255.255"}
    try:
        net = ipaddress.ip_network(f"{local_ip}/24", strict=False)
        targets.add(str(net.broadcast_address))
    except ValueError:
        pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.25)

    peers: dict[str, dict] = {}
    try:
        for target in targets:
            try:
                sock.sendto(LAN_DISCOVER_MAGIC, (target, LAN_UDP_PORT))
            except OSError:
                pass

        loop_end = datetime.now(timezone.utc).timestamp() + timeout
        while datetime.now(timezone.utc).timestamp() < loop_end:
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break

            sender_ip = addr[0]
            if sender_ip == local_ip:
                continue
            try:
                info = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue

            port = int(info.get("port") or LAN_HTTP_PORT)
            key = f"{sender_ip}:{port}"
            peers[key] = {
                "address": key,
                "name": str(info.get("name") or sender_ip),
                "platform": str(info.get("platform") or ""),
            }
    finally:
        sock.close()

    return sorted(peers.values(), key=lambda item: item["address"])


def start_lan_server(get_saves_folder, on_incoming_backup, port: int = LAN_HTTP_PORT) -> ThreadingHTTPServer:
    class LanHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            folder = Path(get_saves_folder())
            if self.path == "/saves.zip":
                if not folder.is_dir():
                    self.send_response(404)
                    self.end_headers()
                    return
                zip_path, _, _ = pack_saves(folder)
                payload = zip_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path == "/manifest.json":
                if not folder.is_dir():
                    self.send_response(404)
                    self.end_headers()
                    return
                _, manifest_path, _ = pack_saves(folder)
                payload = manifest_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path != "/saves.zip":
                self.send_response(404)
                self.end_headers()
                return

            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            INCOMING_DIR.mkdir(parents=True, exist_ok=True)
            tmp_zip = INCOMING_DIR / "lan_push_saves.zip"
            tmp_zip.write_bytes(body)
            target_folder = Path(get_saves_folder())
            on_incoming_backup(target_folder, tmp_zip, None)
            self.send_response(200)
            self.end_headers()

    server = ThreadingHTTPServer(("0.0.0.0", port), LanHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def push_saves_lan(raw_peer: str, source_folder: Path) -> None:
    base = _normalize_peer_base(raw_peer)
    if not base or not source_folder.is_dir():
        return
    zip_path, _, _ = pack_saves(source_folder)
    data = zip_path.read_bytes()
    req = urllib.request.Request(
        f"{base}/saves.zip",
        data=data,
        method="POST",
        headers={"Content-Type": "application/zip"},
    )
    with urllib.request.urlopen(req, timeout=20):
        pass


def fetch_saves_lan(raw_peer: str, dest_dir: Path) -> tuple[Path, Path | None]:
    base = _normalize_peer_base(raw_peer)
    if not base:
        raise ValueError("Empty peer address")
    dest_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dest_dir / "saves.zip"
    manifest_path: Path | None = dest_dir / "manifest.json"
    with urllib.request.urlopen(f"{base}/saves.zip", timeout=20) as resp:
        zip_path.write_bytes(resp.read())
    try:
        with urllib.request.urlopen(f"{base}/manifest.json", timeout=10) as resp:
            manifest_path.write_bytes(resp.read())
    except Exception:
        manifest_path = None
    return zip_path, manifest_path


def main(page: ft.Page):
    page.title = "Emulgent 0.27"
    page.window.width = 760
    page.window.height = 840
    page.padding = 0

    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    library = load_library()
    page.theme_mode = (
        ft.ThemeMode.DARK if library.get("theme") == "dark" else ft.ThemeMode.LIGHT
    )

    tab_order = ["all", "psp", "ps1", "ps2"]
    active_filter = "all"
    selected_game: dict | None = None
    anim_ticket = 0
    tab_anim_ticket = 0
    lan_server: ThreadingHTTPServer | None = None
    udp_stop_event: threading.Event | None = None
    pending_apply = None

    confirm_body = ft.Text("", text_align=ft.TextAlign.CENTER)

    def close_confirm_dialog(_=None):
        confirm_dialog.open = False
        page.update()

    def apply_pending_backup(_):
        confirm_dialog.open = False
        page.update()
        if pending_apply is not None:
            threading.Thread(target=pending_apply, daemon=True).start()

    confirm_dialog = ft.AlertDialog(
        modal=True,
        title=ft.Text(
            "Предупреждение",
            color=ft.Colors.AMBER,
            weight=ft.FontWeight.BOLD,
            text_align=ft.TextAlign.CENTER,
        ),
        content=confirm_body,
        actions_alignment=ft.MainAxisAlignment.CENTER,
        actions=[
            ft.TextButton("Отмена", on_click=close_confirm_dialog),
            ft.Button("Заменить сохранения", on_click=apply_pending_backup),
        ],
    )
    page.overlay.append(confirm_dialog)

    def ask_overwrite_confirmation(
        target_folder: Path,
        incoming_zip: Path,
        incoming_manifest: Path | None,
    ):
        nonlocal pending_apply
        local_zip = target_folder.parent / "saves.zip"
        local_manifest = target_folder.parent / "manifest.json"
        confirm_body.value = (
            "Текущие сохранения в выбранной папке будут заменены "
            "(резервная копия сохранится в _rollback).\n\n"
            f"Локально:\n{describe_backup(local_zip, local_manifest)}\n\n"
            f"Новая копия:\n{describe_backup(incoming_zip, incoming_manifest)}"
        )

        def _apply():
            unpack_saves_with_rollback(incoming_zip, target_folder)

        pending_apply = _apply
        confirm_dialog.open = True
        page.update()

    page.drawer = ft.NavigationDrawer(
        controls=[
            ft.NavigationDrawerDestination(
                icon=ft.Icons.SPORTS_ESPORTS_OUTLINED,
                label="Игры",
            ),
            ft.NavigationDrawerDestination(
                icon=ft.Icons.CLOUD_OUTLINED,
                label="Синхронизация (облако)",
            ),
            ft.NavigationDrawerDestination(
                icon=ft.Icons.WIFI,
                label="Синхронизация (локально)",
            ),
            ft.NavigationDrawerDestination(
                icon=ft.Icons.SETTINGS_OUTLINED,
                label="Настройки",
            ),
        ]
    )

    async def open_drawer(_):
        await page.show_drawer()

    top_bar = ft.Container(
        height=56,
        padding=ft.Padding.symmetric(horizontal=8),
        opacity=1,
        animate_opacity=ft.Animation(420, ft.AnimationCurve.EASE_OUT),
        content=ft.Row(
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=8,
            controls=[
                ft.IconButton(
                    icon=ft.Icons.MENU,
                    on_click=open_drawer,
                ),
                ft.Text(
                    "Emulgent 0.27",
                    size=20,
                    weight=ft.FontWeight.W_500,
                ),
            ],
        ),
    )

    games_grid = ft.GridView(
        expand=True,
        max_extent=200,
        child_aspect_ratio=0.64,
        spacing=12,
        run_spacing=12,
        padding=ft.Padding.all(4),
    )

    grid_carousel_holder = ft.Container(
        expand=True,
        offset=ft.Offset(0, 0),
        opacity=1,
        animate_offset=ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_opacity=ft.Animation(220, ft.AnimationCurve.EASE_OUT),
        content=games_grid,
    )

    saves_input = ft.TextField(
        label="Папка сохранений эмулятора",
        value=str(DATA_DIR / "saves"),
        text_align=ft.TextAlign.CENTER,
        width=SYNC_ITEM_WIDTH - 40,
    )
    lan_peer_input = ft.TextField(
        label="IP или IP:порт устройства",
        value=str(library.get("lanPeer", "")),
        text_align=ft.TextAlign.CENTER,
        width=SYNC_ITEM_WIDTH - 40,
        on_change=lambda e: (
            library.__setitem__("lanPeer", e.control.value.strip()),
            save_library(library),
        ),
    )
    lan_peers_column = ft.Column(
        spacing=8,
        horizontal_alignment=ft.CrossAxisAlignment.START,
    )

    def make_centered_button(label: str, on_click) -> ft.Button:
        return ft.Button(
            content=ft.Text(
                label,
                text_align=ft.TextAlign.CENTER,
                max_lines=2,
            ),
            width=SYNC_ITEM_WIDTH - 40,
            style=ft.ButtonStyle(
                alignment=ft.Alignment(0, 0),
                padding=ft.Padding.symmetric(horizontal=10, vertical=12),
            ),
            on_click=on_click,
        )

    def make_sync_category(title: str, items: list[ft.Control]) -> ft.Container:
        return ft.Container(
            width=SYNC_ITEM_WIDTH + 28,
            padding=ft.Padding.symmetric(horizontal=14, vertical=12),
            border_radius=ft.BorderRadius.all(12),
            bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
            border=ft.Border.all(1, ft.Colors.OUTLINE_VARIANT),
            content=ft.Column(
                spacing=10,
                horizontal_alignment=ft.CrossAxisAlignment.START,
                controls=[
                    ft.Text(
                        title,
                        size=15,
                        weight=ft.FontWeight.W_600,
                        width=SYNC_ITEM_WIDTH,
                    ),
                    *items,
                ],
            ),
        )

    def build_cover_widget(game: dict) -> ft.Control:
        cover_path = game.get("cover", "")
        if cover_path and Path(cover_path).is_file():
            return ft.Container(
                left=0,
                top=0,
                right=0,
                bottom=0,
                border_radius=ft.BorderRadius.all(10),
                clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
                bgcolor=ft.Colors.BLACK,
                alignment=ft.Alignment(0, 0),
                content=ft.Image(
                    src=cover_path,
                    fit=ft.BoxFit.CONTAIN,
                    width=float("inf"),
                    height=float("inf"),
                ),
            )
        return ft.Container(
            left=0,
            top=0,
            right=0,
            bottom=0,
            alignment=ft.Alignment(0, 0),
            border_radius=ft.BorderRadius.all(10),
            bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST,
            padding=8,
            content=ft.Text(
                f"{game['platform'].upper()}\n{game['title']}",
                text_align=ft.TextAlign.CENTER,
            ),
        )

    overlay_cover_holder = ft.Container(
        width=285,
        height=440,
        border_radius=ft.BorderRadius.all(14),
        clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
        opacity=0,
        scale=0.88,
        offset=ft.Offset(-0.45, 0),
        animate_opacity=ft.Animation(520, ft.AnimationCurve.EASE_OUT),
        animate_scale=ft.Animation(520, ft.AnimationCurve.EASE_OUT_CUBIC),
        animate_offset=ft.Animation(520, ft.AnimationCurve.EASE_OUT_CUBIC),
        content=ft.Stack(expand=True),
    )
    overlay_title = ft.Text("", size=24, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE)
    overlay_platform = ft.Text("", size=16, color=ft.Colors.WHITE_70)

    async def close_game_overlay(_=None):
        nonlocal anim_ticket
        anim_ticket += 1
        current_ticket = anim_ticket

        top_bar.opacity = 1
        overlay_backdrop.opacity = 0
        overlay_cover_holder.opacity = 0
        overlay_cover_holder.scale = 0.88
        overlay_cover_holder.offset = ft.Offset(-0.45, 0)
        overlay_actions.opacity = 0
        overlay_actions.offset = ft.Offset(0.32, 0)
        page.update()

        await asyncio.sleep(0.56)
        if anim_ticket == current_ticket:
            overlay_root.visible = False
            page.update()

    async def launch_game(game: dict):
        plat = game["platform"]
        if page.platform == ft.PagePlatform.ANDROID:
            game_uri = Path(game["path"]).as_uri()
            await page.launch_url(game_uri)
            return

        exe_str = library["emulators"].get(plat, "")
        exe_path = Path(exe_str) if exe_str else None
        if not exe_path or not exe_path.is_file():
            return

        subprocess.Popen(
            [str(exe_path), game["path"]],
            cwd=str(exe_path.parent),
        )

    def set_overlay_cover(game: dict):
        overlay_cover_holder.content = ft.Stack(
            expand=True,
            controls=[build_cover_widget(game)],
        )

    def auto_cover_for_game(game: dict):
        def worker():
            try:
                cover_path = fetch_online_cover(
                    game["title"],
                    game["platform"],
                    game["id"],
                )
            except Exception:
                return

            if cover_path:
                game["cover"] = cover_path
                save_library(library)
                if selected_game and selected_game["id"] == game["id"]:
                    set_overlay_cover(game)
                render_games()

        threading.Thread(target=worker, daemon=True).start()

    async def pick_custom_cover(game: dict):
        files = await ft.FilePicker().pick_files(
            allow_multiple=False,
            allowed_extensions=IMAGE_EXTENSIONS,
        )
        if not files or not files[0].path:
            return

        src = Path(files[0].path)
        dst = COVERS_DIR / f"{game['id']}{src.suffix.lower()}"
        shutil.copy2(src, dst)
        game["cover"] = str(dst)
        save_library(library)
        if selected_game and selected_game["id"] == game["id"]:
            set_overlay_cover(game)
        render_games()

    async def on_overlay_play(_):
        if selected_game:
            await launch_game(selected_game)
        await close_game_overlay()

    overlay_button_style = ft.ButtonStyle(
        padding=ft.Padding.symmetric(horizontal=24, vertical=18),
        text_style=ft.TextStyle(size=17, weight=ft.FontWeight.W_600),
    )

    overlay_actions = ft.Container(
        width=285,
        opacity=0,
        offset=ft.Offset(0.32, 0),
        animate_opacity=ft.Animation(520, ft.AnimationCurve.EASE_OUT),
        animate_offset=ft.Animation(520, ft.AnimationCurve.EASE_OUT_CUBIC),
        content=ft.Column(
            tight=True,
            spacing=14,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            controls=[
                overlay_title,
                overlay_platform,
                ft.Button(
                    "Играть",
                    height=54,
                    style=overlay_button_style,
                    on_click=on_overlay_play,
                ),
                ft.Button(
                    "Обложка",
                    height=54,
                    style=overlay_button_style,
                    on_click=lambda _: (
                        page.run_task(pick_custom_cover, selected_game)
                        if selected_game
                        else None
                    ),
                ),
                ft.Button(
                    "Из сети",
                    height=54,
                    style=overlay_button_style,
                    on_click=lambda _: (
                        auto_cover_for_game(selected_game)
                        if selected_game
                        else None
                    ),
                ),
                ft.TextButton(
                    "Закрыть",
                    style=ft.ButtonStyle(
                        padding=ft.Padding.symmetric(horizontal=20, vertical=14),
                        text_style=ft.TextStyle(size=16),
                    ),
                    on_click=close_game_overlay,
                ),
            ],
        ),
    )

    overlay_backdrop = ft.Container(
        left=0,
        top=0,
        right=0,
        bottom=0,
        bgcolor=ft.Colors.with_opacity(0.86, ft.Colors.BLACK),
        opacity=0,
        animate_opacity=ft.Animation(420, ft.AnimationCurve.EASE_OUT),
        on_click=close_game_overlay,
    )

    overlay_root = ft.Stack(
        visible=False,
        left=0,
        top=0,
        right=0,
        bottom=0,
        controls=[
            overlay_backdrop,
            ft.Container(
                left=0,
                top=0,
                right=0,
                bottom=0,
                padding=ft.Padding.symmetric(horizontal=34, vertical=24),
                content=ft.Row(
                    expand=True,
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        overlay_cover_holder,
                        overlay_actions,
                    ],
                ),
            ),
        ],
    )

    async def open_game_overlay(game: dict):
        nonlocal selected_game, anim_ticket
        anim_ticket += 1
        current_ticket = anim_ticket

        selected_game = game
        overlay_title.value = game["title"]
        overlay_platform.value = f"Платформа: {game['platform'].upper()}"
        set_overlay_cover(game)
        overlay_backdrop.opacity = 0
        overlay_cover_holder.opacity = 0
        overlay_cover_holder.scale = 0.88
        overlay_cover_holder.offset = ft.Offset(-0.45, 0)
        overlay_actions.opacity = 0
        overlay_actions.offset = ft.Offset(0.32, 0)
        overlay_root.visible = True
        page.update()

        await asyncio.sleep(0.03)
        if anim_ticket != current_ticket:
            return

        top_bar.opacity = 0
        overlay_backdrop.opacity = 1
        overlay_cover_holder.opacity = 1
        overlay_cover_holder.scale = 1.05
        overlay_cover_holder.offset = ft.Offset(0, 0)
        overlay_actions.opacity = 1
        overlay_actions.offset = ft.Offset(0, 0)
        page.update()

    def build_game_tile(game: dict) -> ft.Control:
        dim_layer = ft.Container(
            left=0,
            top=0,
            right=0,
            bottom=0,
            border_radius=ft.BorderRadius.all(10),
            bgcolor=ft.Colors.with_opacity(0.45, ft.Colors.BLACK),
            opacity=0,
            animate_opacity=ft.Animation(180, ft.AnimationCurve.EASE_OUT),
        )
        glow_layer = ft.Container(
            left=0,
            top=0,
            right=0,
            bottom=0,
            border_radius=ft.BorderRadius.all(10),
            bgcolor=ft.Colors.with_opacity(0.14, ft.Colors.WHITE),
            border=ft.Border.all(2, ft.Colors.with_opacity(0.75, ft.Colors.WHITE)),
            opacity=0,
            animate_opacity=ft.Animation(180, ft.AnimationCurve.EASE_OUT),
        )

        tile_inner = ft.Container(
            expand=True,
            scale=1.0,
            animate_scale=ft.Animation(180, ft.AnimationCurve.EASE_OUT_CUBIC),
            border_radius=ft.BorderRadius.all(10),
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            content=ft.Stack(
                expand=True,
                controls=[
                    ft.Container(
                        left=0,
                        top=0,
                        right=0,
                        bottom=0,
                        on_click=lambda _, g=game: page.run_task(launch_game, g),
                        content=ft.Stack(
                            expand=True,
                            controls=[
                                build_cover_widget(game),
                                dim_layer,
                                glow_layer,
                            ],
                        ),
                    ),
                    ft.Container(
                        right=6,
                        top=6,
                        border_radius=ft.BorderRadius.all(20),
                        border=ft.Border.all(1.5, ft.Colors.WHITE),
                        content=ft.IconButton(
                            icon=ft.Icons.MORE_VERT,
                            icon_color=ft.Colors.WHITE,
                            icon_size=18,
                            width=32,
                            height=32,
                            padding=ft.Padding.all(0),
                            on_hover=lambda e: (
                                setattr(dim_layer, "opacity", 1 if e.data else 0),
                                page.update(),
                            ),
                            on_click=lambda _, g=game: page.run_task(open_game_overlay, g),
                        ),
                    ),
                ],
            ),
        )

        def on_tile_hover(e):
            hovered = bool(e.data)
            tile_inner.scale = 1.04 if hovered else 1.0
            glow_layer.opacity = 1 if hovered else 0
            page.update()

        return ft.Container(
            expand=True,
            on_hover=on_tile_hover,
            content=tile_inner,
        )

    emu_psp_btn = ft.Button(
        "Эмулятор PSP",
        visible=False,
        on_click=lambda _: page.run_task(choose_emulator, "psp"),
    )
    emu_ps1_btn = ft.Button(
        "Эмулятор PS1",
        visible=False,
        on_click=lambda _: page.run_task(choose_emulator, "ps1"),
    )
    emu_ps2_btn = ft.Button(
        "Эмулятор PS2",
        visible=False,
        on_click=lambda _: page.run_task(choose_emulator, "ps2"),
    )

    def sync_emu_buttons():
        emu_psp_btn.visible = active_filter == "psp"
        emu_ps1_btn.visible = active_filter == "ps1"
        emu_ps2_btn.visible = active_filter == "ps2"

    def render_games():
        games_grid.controls.clear()
        filtered = [
            g for g in library["games"]
            if active_filter == "all" or g["platform"] == active_filter
        ]
        for game in filtered:
            games_grid.controls.append(build_game_tile(game))
        sync_emu_buttons()
        page.update()

    def add_game_paths(paths: list[Path]) -> int:
        existing = {g["path"].lower() for g in library["games"]}
        added = []
        for path in paths:
            if not path.is_file() or path.suffix.lstrip(".").lower() not in GAME_EXTENSIONS:
                continue
            key = str(path).lower()
            if key in existing:
                continue
            item = {
                "id": make_game_id(str(path)),
                "title": path.stem,
                "platform": detect_platform(path),
                "path": str(path),
                "cover": "",
            }
            library["games"].append(item)
            existing.add(key)
            added.append(item)

        if added:
            library["games"].sort(key=lambda g: g["title"].lower())
            save_library(library)
            render_games()
            for item in added:
                auto_cover_for_game(item)
        return len(added)

    async def add_games_files(_):
        files = await ft.FilePicker().pick_files(
            allow_multiple=True,
            allowed_extensions=GAME_EXTENSIONS,
        )
        if not files:
            return
        add_game_paths([Path(f.path) for f in files if f.path])

    async def add_games_folder(_):
        selected = await ft.FilePicker().get_directory_path()
        if not selected:
            return
        folder = Path(selected)
        paths = [
            p for p in folder.iterdir()
            if p.is_file() and p.suffix.lstrip(".").lower() in GAME_EXTENSIONS
        ]
        add_game_paths(paths)

    async def choose_emulator(plat: str):
        if page.platform == ft.PagePlatform.ANDROID:
            exts = ["apk"]
        else:
            exts = ["exe"]
        files = await ft.FilePicker().pick_files(
            allow_multiple=False,
            allowed_extensions=exts,
        )
        if not files or not files[0].path:
            return
        library["emulators"][plat] = files[0].path
        save_library(library)

    async def set_filter(platform_key: str):
        nonlocal active_filter, tab_anim_ticket
        if platform_key == active_filter:
            return

        old_idx = tab_order.index(active_filter)
        new_idx = tab_order.index(platform_key)
        direction = 1 if new_idx > old_idx else -1

        tab_anim_ticket += 1
        current_ticket = tab_anim_ticket

        grid_carousel_holder.offset = ft.Offset(-0.35 * direction, 0)
        grid_carousel_holder.opacity = 0
        page.update()

        await asyncio.sleep(0.16)
        if tab_anim_ticket != current_ticket:
            return

        active_filter = platform_key
        games_grid.controls.clear()
        filtered = [
            g for g in library["games"]
            if active_filter == "all" or g["platform"] == active_filter
        ]
        for game in filtered:
            games_grid.controls.append(build_game_tile(game))
        sync_emu_buttons()

        grid_carousel_holder.animate_offset = None
        grid_carousel_holder.offset = ft.Offset(0.35 * direction, 0)
        page.update()

        await asyncio.sleep(0.02)
        if tab_anim_ticket != current_ticket:
            return

        grid_carousel_holder.animate_offset = ft.Animation(260, ft.AnimationCurve.EASE_OUT_CUBIC)
        grid_carousel_holder.offset = ft.Offset(0, 0)
        grid_carousel_holder.opacity = 1
        page.update()

    async def choose_folder(_):
        select = await ft.FilePicker().get_directory_path()
        if select:
            saves_input.value = select
            page.update()

    def on_pack(_):
        folder = Path(saves_input.value.strip())
        if not folder.is_dir():
            return
        pack_saves(folder)

    def on_upload_cloud(_):
        folder = Path(saves_input.value.strip())
        if not folder.is_dir():
            return

        def worker():
            try:
                zip_path, manifest_path, _ = pack_saves(folder)
                cloud_gdrive.upload_backup(zip_path, manifest_path)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def on_download_cloud(_):
        folder = Path(saves_input.value.strip())
        if not str(folder).strip():
            return

        def worker():
            try:
                INCOMING_DIR.mkdir(parents=True, exist_ok=True)
                zip_path, manifest_path = cloud_gdrive.download_backup(INCOMING_DIR)
                ask_overwrite_confirmation(folder, zip_path, manifest_path)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def on_toggle_lan_server(_):
        nonlocal lan_server, udp_stop_event
        if lan_server is None:
            try:
                lan_server = start_lan_server(
                    lambda: saves_input.value.strip(),
                    ask_overwrite_confirmation,
                    port=LAN_HTTP_PORT,
                )
                udp_stop_event = threading.Event()
                start_udp_responder(udp_stop_event, http_port=LAN_HTTP_PORT)
                lan_server_btn.content = ft.Text(
                    "Выключить приём по сети",
                    text_align=ft.TextAlign.CENTER,
                    max_lines=2,
                )
            except OSError:
                return
        else:
            if udp_stop_event is not None:
                udp_stop_event.set()
                udp_stop_event = None
            lan_server.shutdown()
            lan_server.server_close()
            lan_server = None
            lan_server_btn.content = ft.Text(
                "Включить приём по сети",
                text_align=ft.TextAlign.CENTER,
                max_lines=2,
            )
        page.update()

    def on_discover_lan(_=None):
        def worker():
            peers = discover_lan_peers()
            lan_peers_column.controls.clear()
            for peer in peers:
                addr = peer["address"]
                label = f"{peer['name']} ({addr})"
                lan_peers_column.controls.append(
                    make_centered_button(
                        label,
                        lambda _, a=addr: (
                            setattr(lan_peer_input, "value", a),
                            library.__setitem__("lanPeer", a),
                            save_library(library),
                            page.update(),
                        ),
                    )
                )
            page.update()

        threading.Thread(target=worker, daemon=True).start()

    def on_push_lan(_):
        peer = lan_peer_input.value.strip()
        folder = Path(saves_input.value.strip())
        if not peer or not folder.is_dir():
            return
        library["lanPeer"] = peer
        save_library(library)

        def worker():
            try:
                push_saves_lan(peer, folder)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def on_pull_lan(_):
        peer = lan_peer_input.value.strip()
        folder = Path(saves_input.value.strip())
        if not peer or not str(folder).strip():
            return
        library["lanPeer"] = peer
        save_library(library)

        def worker():
            try:
                zip_path, manifest_path = fetch_saves_lan(peer, INCOMING_DIR)
                ask_overwrite_confirmation(folder, zip_path, manifest_path)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def on_theme_change(e):
        is_dark = bool(e.control.value)
        library["theme"] = "dark" if is_dark else "light"
        page.theme_mode = ft.ThemeMode.DARK if is_dark else ft.ThemeMode.LIGHT
        save_library(library)
        page.update()

    dark_theme_switch = ft.Switch(
        label="Тёмная тема",
        value=library.get("theme") == "dark",
        on_change=on_theme_change,
    )

    lan_server_btn = make_centered_button("Включить приём по сети", on_toggle_lan_server)

    games_view = ft.Container(
        left=0,
        top=0,
        right=0,
        bottom=0,
        padding=ft.Padding.all(14),
        content=ft.Column(
            expand=True,
            controls=[
                ft.Row(
                    alignment=ft.MainAxisAlignment.CENTER,
                    controls=[
                        ft.Button("Всё", on_click=lambda _: page.run_task(set_filter, "all")),
                        ft.Button("PSP", on_click=lambda _: page.run_task(set_filter, "psp")),
                        ft.Button("PS1", on_click=lambda _: page.run_task(set_filter, "ps1")),
                        ft.Button("PS2", on_click=lambda _: page.run_task(set_filter, "ps2")),
                    ],
                ),
                grid_carousel_holder,
                ft.Container(
                    width=float("inf"),
                    content=ft.Row(
                        wrap=True,
                        alignment=ft.MainAxisAlignment.CENTER,
                        run_alignment=ft.MainAxisAlignment.CENTER,
                        controls=[
                            ft.Button("Добавить игры", on_click=add_games_files),
                            ft.Button("Папка с играми", on_click=add_games_folder),
                            emu_psp_btn,
                            emu_ps1_btn,
                            emu_ps2_btn,
                        ],
                    ),
                ),
            ],
        ),
    )
    sync_view = ft.Container(
        visible=False,
        left=0,
        top=0,
        right=0,
        bottom=0,
        padding=ft.Padding.all(14),
        content=ft.Column(
            spacing=14,
            scroll=ft.ScrollMode.AUTO,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                make_sync_category(
                    "Папка сохранений",
                    [
                        saves_input,
                        make_centered_button("Выбрать папку сохранений", choose_folder),
                        make_centered_button("Упаковать в saves.zip", on_pack),
                    ],
                ),
                make_sync_category(
                    "Обмен с Google Диском",
                    [
                        make_centered_button("Загрузить в Google Диск", on_upload_cloud),
                        make_centered_button("Скачать из Google Диска", on_download_cloud),
                    ],
                ),
            ],
        ),
    )
    lan_view = ft.Container(
        visible=False,
        left=0,
        top=0,
        right=0,
        bottom=0,
        padding=ft.Padding.all(14),
        content=ft.Column(
            spacing=14,
            scroll=ft.ScrollMode.AUTO,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                make_sync_category(
                    "Подключение и поиск",
                    [
                        lan_peer_input,
                        lan_server_btn,
                        make_centered_button("Найти устройства", on_discover_lan),
                        lan_peers_column,
                    ],
                ),
                make_sync_category(
                    "Передача сохранений",
                    [
                        make_centered_button("Выбрать папку сохранений", choose_folder),
                        make_centered_button("Отправить по сети", on_push_lan),
                        make_centered_button("Получить по сети", on_pull_lan),
                    ],
                ),
            ],
        ),
    )
    settings_view = ft.Container(
        visible=False,
        left=0,
        top=0,
        right=0,
        bottom=0,
        padding=ft.Padding.all(14),
        content=ft.Column(
            spacing=12,
            controls=[
                dark_theme_switch,
            ],
        ),
    )

    async def on_drawer_change(e):
        idx = e.control.selected_index
        games_view.visible = idx == 0
        sync_view.visible = idx == 1
        lan_view.visible = idx == 2
        settings_view.visible = idx == 3
        if idx == 2:
            on_discover_lan()
        await page.close_drawer()
        page.update()

    page.drawer.on_change = on_drawer_change
    page.add(
        ft.Stack(
            expand=True,
            controls=[
                ft.Column(
                    left=0,
                    top=0,
                    right=0,
                    bottom=0,
                    spacing=0,
                    controls=[
                        top_bar,
                        ft.Stack(
                            expand=True,
                            controls=[
                                games_view,
                                sync_view,
                                lan_view,
                                settings_view,
                            ],
                        ),
                    ],
                ),
                overlay_root,
            ],
        )
    )
    render_games()


ft.run(main)
