"""Baixador do YouTube: MP3 em várias qualidades e MP4 em várias resoluções.

Servidor local (só responde em 127.0.0.1) com interface web em static/index.html.
Execute com iniciar.bat ou: python app.py
"""
from __future__ import annotations

import json
import logging
from collections import deque
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import yt_dlp
from flask import Flask, abort, jsonify, request, send_from_directory
from yt_dlp.utils import DownloadCancelled

APP_ID = "baixador-youtube"
HOST = "127.0.0.1"
FIRST_PORT = 8790
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TMP_DIR = BASE_DIR / ".tmp"
SETTINGS_FILE = BASE_DIR / "config.json"
DEFAULT_PARALLEL = 2  # downloads simultâneos, se o usuário não escolheu outro valor
MAX_PARALLEL = 10  # limite da opção "Ao mesmo tempo" na interface
MAX_LINKS = 2000  # links por arquivo importado
MAX_ENTRIES = 5000  # vídeos por lista (depois de abrir as playlists)

MP3_OPTIONS = [  # (kbps, descrição)
    (320, "Máxima"),
    (256, "Muito alta"),
    (192, "Alta"),
    (128, "Padrão"),
    (64, "Econômica"),
]
MP3_RECOMMENDED = 192
VIDEO_TAGS = {4320: "8K", 2160: "4K", 1440: "2K", 1080: "Full HD", 720: "HD", 480: "SD"}
STANDARD_HEIGHTS = [2160, 1440, 1080, 720, 480, 360, 240, 144]
PP_LABELS = {
    "Merger": "Juntando vídeo e áudio…",
    "ExtractAudio": "Convertendo para MP3…",
    "Metadata": "Gravando título e artista…",
    "EmbedThumbnail": "Adicionando capa…",
    "MoveFiles": "Finalizando…",
}
YOUTUBE_URL = re.compile(
    r"^https?://([a-z0-9-]+\.)*(youtube\.com|youtu\.be|youtube-nocookie\.com)/\S+$", re.I
)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
ACTIVE = {"queued", "downloading", "processing"}

port = FIRST_PORT
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024


# --------------------------------------------------------------------------- configurações

def default_download_dir() -> Path:
    """Pasta Downloads real do Windows (respeita redirecionamento/OneDrive) + \\YouTube."""
    downloads = Path.home() / "Downloads"
    if sys.platform == "win32":
        try:
            import winreg

            key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                raw, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
            downloads = Path(os.path.expandvars(raw))
        except OSError:
            pass
    return downloads / "YouTube"


def load_settings() -> dict:
    settings = {"download_dir": str(default_download_dir())}
    try:
        settings.update(json.loads(SETTINGS_FILE.read_text("utf-8-sig")))
    except (OSError, ValueError):
        pass
    return settings


def save_settings() -> None:
    SETTINGS_FILE.write_text(json.dumps(SETTINGS, ensure_ascii=False, indent=2), "utf-8")


SETTINGS = load_settings()


def download_dir() -> Path:
    path = Path(SETTINGS["download_dir"])
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # pasta bloqueada ou inválida: ensure_writable() avisa na hora de baixar
    return path


# --------------------------------------------------------------------------- permissão de gravação

def controlled_folder_access_on() -> bool:
    """Diz se o "Acesso controlado a pastas" do Windows Defender está bloqueando (valor 1).

    Essa proteção contra ransomware impede programas não autorizados de gravar em Documentos,
    Imagens, Vídeos, Música e Área de Trabalho, e o Windows responde com um enganoso
    "arquivo não encontrado".
    """
    if sys.platform != "win32":
        return False
    import winreg

    key = r"SOFTWARE\{}Microsoft\Windows Defender\Windows Defender Exploit Guard\Controlled Folder Access"
    for path in (key.format("Policies\\"), key.format("")):  # a política de grupo tem prioridade
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
                return winreg.QueryValueEx(k, "EnableControlledFolderAccess")[0] == 1
        except OSError:
            continue
    return False


class FolderBlocked(Exception):
    """Não foi possível criar a pasta de destino ou gravar nela."""

    def __init__(self, folder: Path, cause: OSError):
        self.folder = folder
        self.cfa = controlled_folder_access_on()
        self.reason = cause.strerror or clean_message(cause)
        super().__init__(self.message)

    @property
    def message(self) -> str:
        if self.cfa:
            return (f"O Windows bloqueou a gravação em {self.folder} (Acesso controlado a pastas). "
                    "Escolha outra pasta ou autorize o Python na proteção contra ransomware.")
        return f"Não foi possível gravar em {self.folder}: {self.reason}"

    def payload(self) -> dict:
        return {
            "error": self.message,
            "code": "folder_blocked",
            "folder": str(self.folder),
            "cfa": self.cfa,
            "reason": self.reason,
            # o processo que o Defender bloqueia é o Python base, não o lançador do .venv
            "python": getattr(sys, "_base_executable", None) or sys.executable,
        }


def ensure_writable(folder: Path) -> None:
    """Cria a pasta e grava um arquivo de teste antes de enfileirar downloads.

    Sem isso, numa pasta protegida cada vídeo da lista falharia com o mesmo erro.
    """
    missing: list[Path] = []
    try:
        missing = [p for p in (folder, *folder.parents) if not p.exists()]
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / f".baixador-teste-{uuid.uuid4().hex[:8]}.tmp"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        for p in missing:  # desfaz as pastas vazias criadas agora, da mais funda para cima
            try:
                p.rmdir()
            except OSError:
                break
        raise FolderBlocked(folder, exc) from exc


# --------------------------------------------------------------------------- yt-dlp

def js_runtimes() -> dict:
    """O YouTube exige um runtime JavaScript para liberar os formatos (Deno ou Node)."""
    return {name: {"path": p} for name in ("deno", "node", "bun") if (p := shutil.which(name))}


class _Logger:
    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        print(clean_message(msg), file=sys.stderr)


def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "color": "no_color",
        "logger": _Logger(),
        "windowsfilenames": True,
    }
    if runtimes := js_runtimes():
        opts["js_runtimes"] = runtimes
    if ffmpeg := shutil.which("ffmpeg"):
        opts["ffmpeg_location"] = str(Path(ffmpeg).parent)
    return opts


def clean_message(msg) -> str:
    text = ANSI.sub("", str(msg)).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    return re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", text)


ERROR_HINTS = [
    ("private video", "Este vídeo é privado."),
    ("confirm your age", "Vídeo com restrição de idade: o YouTube exige login para baixá-lo."),
    ("not a bot", "O YouTube pediu verificação anti-robô. Espere alguns minutos e tente de novo."),
    ("members-only", "Vídeo exclusivo para membros do canal."),
    ("join this channel", "Vídeo exclusivo para membros do canal."),
    ("premieres in", "Esta estreia ainda não começou."),
    ("live event will begin", "Esta transmissão ainda não começou."),
    ("video unavailable", "Vídeo indisponível ou removido."),
    ("this video is not available", "Vídeo indisponível no seu país ou removido."),
    ("video is unavailable", "Vídeo indisponível ou removido."),
    ("unsupported url", "Link não reconhecido. Use o link de um vídeo ou de uma playlist."),
    ("is not a valid url", "Link inválido."),
    ("requested format is not available", "Formato indisponível para este vídeo."),
    ("ffmpeg", "FFmpeg não encontrado. Instale com: winget install Gyan.FFmpeg"),
    ("http error 403", "O YouTube recusou o download (erro 403). Feche e reabra o iniciar.bat para atualizar o yt-dlp e tente de novo."),
    ("getaddrinfo failed", "Sem conexão com a internet."),
    ("failed to resolve", "Sem conexão com a internet."),
    ("timed out", "A conexão expirou. Verifique a internet e tente de novo."),
    ("no space left", "Sem espaço em disco na pasta de destino."),
    ("permission denied", "Sem permissão para gravar na pasta de destino."),
]


def friendly_error(exc: Exception) -> str:
    if isinstance(exc, FolderBlocked):
        return exc.message
    text = clean_message(exc)
    low = text.lower()
    for needle, message in ERROR_HINTS:
        if needle in low:
            return message
    return (text[:220] + "…") if len(text) > 220 else (text or "Falha desconhecida.")


def normalize_url(raw: str) -> str:
    url = (raw or "").strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if not YOUTUBE_URL.match(url):
        raise ValueError("Cole um link do YouTube (youtube.com ou youtu.be).")
    return url


# --------------------------------------------------------------------------- formatos

_NOTE_P = re.compile(r"(\d{3,4})p")


def is_video_only(f: dict) -> bool:
    return (
        f.get("vcodec") not in (None, "none")
        and f.get("acodec") in (None, "none")
        and bool(f.get("height") or f.get("width"))
    )


def is_audio_only(f: dict) -> bool:
    return f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")


def video_label(f: dict) -> int | None:
    """Rótulo de resolução como o YouTube mostra (1080p etc.), também para vídeos verticais."""
    if m := _NOTE_P.search(f.get("format_note") or ""):
        return int(m.group(1))
    w, h = f.get("width"), f.get("height")
    return min(w, h) if w and h else (h or w)


def video_rank(f: dict) -> tuple:
    vcodec = (f.get("vcodec") or "").lower()
    codec = 3 if vcodec.startswith(("avc1", "h264")) else 2 if vcodec.startswith(("vp9", "vp09")) else 1
    proto = f.get("protocol") or ""
    direct = 1 if proto.startswith("http") and "m3u8" not in proto else 0
    sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0
    # SDR (cores corretas em qualquer tela) > download direto > fps > H.264 (toca em tudo) > bitrate
    return (sdr, direct, f.get("fps") or 0, codec, f.get("tbr") or 0)


def audio_rank(f: dict, prefer_codec: str | None = None) -> tuple:
    proto = f.get("protocol") or ""
    return (
        f.get("language_preference") or 0,  # faixa original antes das dubladas
        0 if "drc" in str(f.get("format_id")) else 1,
        1 if prefer_codec and (f.get("acodec") or "").startswith(prefer_codec) else 0,
        1 if proto.startswith("http") and "m3u8" not in proto else 0,
        f.get("abr") or f.get("tbr") or 0,
    )


def choose_video(formats: list[dict], target: int) -> dict | None:
    videos = [f for f in formats if is_video_only(f) and video_label(f)]
    if not videos:
        return None
    labels = sorted({video_label(f) for f in videos})
    fitting = [label for label in labels if label <= target]
    label = max(fitting) if fitting else min(labels)
    return max((f for f in videos if video_label(f) == label), key=video_rank)


def choose_audio(formats: list[dict], prefer_codec: str | None = None) -> dict | None:
    """prefer_codec="mp4a" escolhe AAC, que toca em qualquer player dentro de um MP4."""
    audios = [f for f in formats if is_audio_only(f)]
    return max(audios, key=lambda f: audio_rank(f, prefer_codec)) if audios else None


def estimate_size(f: dict | None, duration: float | None) -> int | None:
    if not f:
        return None
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 125 * duration
    return int(size) if size else None


def mp3_options(duration: float | None) -> list[dict]:
    return [
        {
            "q": kbps,
            "label": f"{kbps} kbps",
            "tag": tag,
            "rec": kbps == MP3_RECOMMENDED,
            "size": int(kbps * 125 * duration) if duration else None,
        }
        for kbps, tag in MP3_OPTIONS
    ]


def video_options(formats: list[dict], duration: float | None) -> list[dict]:
    by_label: dict[int, list[dict]] = {}
    for f in formats:
        if is_video_only(f) and (label := video_label(f)):
            by_label.setdefault(label, []).append(f)
    audio_size = estimate_size(choose_audio(formats, "mp4a"), duration) or 0
    options = []
    for label in sorted(by_label, reverse=True):
        group = by_label[label]
        best = max(group, key=video_rank)
        vsize = estimate_size(best, duration)
        options.append({
            "q": label,
            "label": f"{label}p",
            "tag": VIDEO_TAGS.get(label, ""),
            "fps": int(max(f.get("fps") or 0 for f in group)),
            "size": vsize + audio_size if vsize else None,
        })
    return options


def standard_video_options() -> list[dict]:
    """Resoluções para listas: cada vídeo baixa a escolhida ou a maior abaixo dela."""
    return [
        {"q": h, "label": f"{h}p", "tag": VIDEO_TAGS.get(h, ""), "fps": 0, "size": None}
        for h in STANDARD_HEIGHTS
    ]


def video_entry(vid: str, **fields) -> dict:
    """Item de uma lista de seleção (playlist ou arquivo de links)."""
    entry = {
        "id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": vid,
        "channel": "",
        "duration": None,
        "thumbnail": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        "ok": True,
        "error": None,
    }
    entry.update({k: v for k, v in fields.items() if v is not None})
    return entry


UNAVAILABLE_TITLES = {"[private video]": "Vídeo privado", "[deleted video]": "Vídeo removido"}


def playlist_entries(data: dict) -> list[dict]:
    entries = []
    for e in data.get("entries") or []:
        vid = (e or {}).get("id") or ""
        if not re.fullmatch(r"[\w-]{11}", vid):
            continue  # abas de canal, sub-playlists etc.
        title = e.get("title") or vid
        problem = UNAVAILABLE_TITLES.get(title.lower())
        entries.append(video_entry(
            vid,
            title=title,
            channel=e.get("channel") or e.get("uploader") or "",
            duration=e.get("duration"),
            ok=problem is None,
            error=problem,
        ))
    return entries


def summarize(data: dict, url: str) -> dict:
    if data.get("_type") == "playlist":
        entries = playlist_entries(data)
        if not entries:
            raise ValueError("Não encontrei vídeos neste link. Use o link de um vídeo ou de uma playlist.")
        return {
            "type": "playlist",
            "url": url,
            "title": data.get("title") or "Playlist",
            "channel": data.get("channel") or data.get("uploader") or "",
            "count": len(entries),
            "thumbnail": entries[0]["thumbnail"],
            "entries": entries,
            "duration": sum(e["duration"] or 0 for e in entries) or None,
            "audio": mp3_options(None),
            "video": standard_video_options(),
        }

    if data.get("is_live"):
        raise ValueError("Transmissões ao vivo não podem ser baixadas enquanto estão no ar.")
    duration = data.get("duration")
    formats = data.get("formats") or []
    source_audio = choose_audio(formats, "opus")  # a mesma faixa que o MP3 vai usar
    return {
        "type": "video",
        "url": data.get("webpage_url") or url,
        "id": data.get("id"),
        "title": data.get("title") or "",
        "channel": data.get("channel") or data.get("uploader") or "",
        "duration": duration,
        "thumbnail": data.get("thumbnail"),
        "source_kbps": round(source_audio.get("abr") or 0) if source_audio else None,
        "audio": mp3_options(duration),
        "video": video_options(formats, duration),
        # link de um vídeo aberto dentro de uma playlist (watch?v=...&list=...)
        "in_playlist": bool(_LIST_IN_URL.search(url)),
    }


# --------------------------------------------------------------------------- listas de links

_LINK = re.compile(
    r"(?:https?://)?(?:[a-z0-9-]+\.)*(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/[^\s<>\"'(),;|]+", re.I
)
_VIDEO_IN_URL = [
    re.compile(r"[?&]v=([\w-]{11})(?![\w-])"),
    re.compile(r"youtu\.be/([\w-]{11})(?![\w-])", re.I),
    re.compile(r"/(?:shorts|live|embed|v|e)/([\w-]{11})(?![\w-])", re.I),
]
_LIST_IN_URL = re.compile(r"[?&]list=([\w-]+)")
_BARE_ID = re.compile(r"[\w-]{11}")
_FALLBACK_SLOTS = threading.Semaphore(4)  # verificações completas pelo yt-dlp ao mesmo tempo


def parse_links(text: str) -> tuple[list[tuple[str, str]], int]:
    """Lê texto livre (um link por linha, CSV, texto copiado...).

    Devolve [("video" | "playlist", id)] na ordem em que aparecem e quantas linhas não tinham
    link do YouTube. Linhas vazias ou começando com # são ignoradas sem contar.
    """
    found: list[tuple[str, str]] = []
    ignored = 0
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        urls = _LINK.findall(line)
        if not urls:
            if _BARE_ID.fullmatch(line):
                found.append(("video", line))  # ID solto, ex.: dQw4w9WgXcQ
            else:
                ignored += 1
            continue
        for url in urls:
            vid = next((m.group(1) for p in _VIDEO_IN_URL if (m := p.search(url))), None)
            if vid:
                found.append(("video", vid))
            elif lst := _LIST_IN_URL.search(url):
                found.append(("playlist", lst.group(1)))
            else:
                ignored += 1  # canal, página inicial etc.
    return found, ignored


def resolve_video(vid: str) -> dict:
    """Título e canal de um vídeo. O oEmbed responde em ~0,5 s; se falhar, o yt-dlp diz o motivo."""
    url = f"https://www.youtube.com/watch?v={vid}"
    try:
        query = urlencode({"format": "json", "url": url})
        req = Request(f"https://www.youtube.com/oembed?{query}", headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(req, timeout=10) as resp:
            data = json.load(resp)
        return video_entry(vid, title=data.get("title") or vid, channel=data.get("author_name") or "")
    except Exception:  # noqa: BLE001 - privado, removido ou com incorporação bloqueada
        pass
    with _FALLBACK_SLOTS:
        try:
            with yt_dlp.YoutubeDL(base_opts()) as ydl:
                data = ydl.extract_info(url, download=False, process=False)
        except Exception as exc:  # noqa: BLE001
            return video_entry(vid, ok=False, error=friendly_error(exc))
    entry = video_entry(
        vid,
        title=data.get("title") or vid,
        channel=data.get("channel") or data.get("uploader") or "",
        duration=data.get("duration"),
    )
    if data.get("live_status") in ("is_live", "is_upcoming"):
        entry.update(ok=False, error="Transmissão ao vivo ou estreia que ainda não terminou")
    return entry


def resolve_playlist(list_id: str) -> list[dict]:
    url = f"https://www.youtube.com/playlist?list={list_id}"
    error = "Playlist vazia ou indisponível"
    try:
        with yt_dlp.YoutubeDL(base_opts() | {"extract_flat": "in_playlist", "noplaylist": False}) as ydl:
            entries = playlist_entries(ydl.extract_info(url, download=False))
        if entries:
            return entries
    except Exception as exc:  # noqa: BLE001
        error = friendly_error(exc)
    return [video_entry(f"list:{list_id}", url=url, title=f"Playlist {list_id}", thumbnail="", ok=False, error=error)]


def resolve_links(text: str, name: str) -> dict:
    found, ignored = parse_links(text)
    unique = list(dict.fromkeys(found))
    duplicates = len(found) - len(unique)
    if not unique:
        raise ValueError("Não encontrei nenhum link do YouTube. Coloque um link por linha.")
    if len(unique) > MAX_LINKS:
        raise ValueError(f"A lista tem {len(unique)} links. O limite é {MAX_LINKS} por vez: divida o arquivo.")

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(
            lambda item: resolve_video(item[1]) if item[0] == "video" else resolve_playlist(item[1]), unique
        ))
    entries, seen = [], set()
    for result in results:
        for entry in result if isinstance(result, list) else [result]:
            if entry["id"] in seen:
                duplicates += 1  # o mesmo vídeo avulso e dentro de uma playlist, por exemplo
                continue
            seen.add(entry["id"])
            entries.append(entry)
    entries = entries[:MAX_ENTRIES]
    return {
        "type": "list",
        "title": name,
        "channel": "",
        "count": len(entries),
        "thumbnail": next((e["thumbnail"] for e in entries if e["ok"] and e["thumbnail"]), ""),
        "entries": entries,
        "duration": sum(e["duration"] or 0 for e in entries) or None,
        "ignored": ignored,
        "duplicates": duplicates,
        "audio": mp3_options(None),
        "video": standard_video_options(),
    }


_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def clean_folder_name(name) -> str:
    """Nome de subpasta seguro no Windows (sem \\ / : * ? \" < > | e sem sair da pasta base)."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", str(name or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")[:100].strip(" .")
    if name.upper() in _RESERVED_NAMES:
        name += "_"
    return name


# --------------------------------------------------------------------------- downloads

class Job:
    PUBLIC = (
        "id", "url", "kind", "quality", "label", "title", "thumbnail", "status", "stage",
        "percent", "speed", "eta", "filename", "size", "error", "created", "subfolder",
    )

    def __init__(
        self, url: str, kind: str, quality: int, title: str, thumbnail: str, batch: int, index: int, dest: Path
    ):
        self.id = uuid.uuid4().hex[:12]
        self.dest = dest  # pasta definida no momento do pedido (inclui a subpasta da playlist)
        self.subfolder = ""
        self.batch, self.index = batch, index  # ordem na tela: pedido mais novo primeiro, playlist em ordem
        self.url, self.kind, self.quality = url, kind, quality
        self.label = f"{quality} kbps" if kind == "mp3" else f"{quality}p"
        self.title, self.thumbnail = title, thumbnail
        self.status, self.stage = "queued", "Na fila"
        self.percent, self.speed, self.eta = 0.0, None, None
        self.filename = self.filepath = self.size = self.error = None
        self.created = time.time()
        self.cancel = threading.Event()
        self.parts: list[tuple[str, int]] = []  # (format_id, peso) de cada arquivo baixado
        self.final_path: str | None = None

    def public(self) -> dict:
        return {k: getattr(self, k) for k in self.PUBLIC}


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
_batch_counter = 0


def parallel_setting() -> int:
    try:
        n = int(SETTINGS.get("parallel", DEFAULT_PARALLEL))
    except (TypeError, ValueError):
        n = DEFAULT_PARALLEL
    return min(max(n, 1), MAX_PARALLEL)


class Scheduler:
    """Fila de downloads, na ordem do pedido, com limite de simultâneos que muda na hora.

    Aumentar o limite já inicia os próximos da fila; diminuir deixa os que estão em andamento
    terminarem e só segura os seguintes.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self._pending: deque[Job] = deque()
        self._running = 0
        self._lock = threading.Lock()

    def submit(self, job: Job) -> None:
        with self._lock:
            self._pending.append(job)
        self._pump()

    def set_limit(self, limit: int) -> None:
        with self._lock:
            self.limit = limit
        self._pump()

    def _pump(self) -> None:
        with self._lock:
            while self._running < self.limit and self._pending:
                job = self._pending.popleft()
                if job.cancel.is_set():  # cancelado enquanto esperava: nem ocupa vaga
                    job.status, job.stage = "cancelled", "Cancelado"
                    continue
                self._running += 1
                threading.Thread(target=self._run, args=(job,), name=f"download-{job.id}", daemon=True).start()

    def _run(self, job: Job) -> None:
        try:
            run_job(job)
        finally:
            with self._lock:
                self._running -= 1
            self._pump()


SCHEDULER = Scheduler(parallel_setting())


def audio_selector(job: Job):
    """Fonte do MP3: faixa estéreo Opus no idioma original (a de melhor qualidade no YouTube).

    O seletor padrão do yt-dlp prefere faixas 5.1 (AC-3), que só aumentam o download e
    ainda precisam ser reduzidas para estéreo no MP3.
    """

    def select(ctx):
        formats = ctx.get("formats") or []
        audio = choose_audio(formats, "opus")
        if audio is None:  # sem faixa só de áudio: extrai do melhor arquivo com som
            with_sound = [f for f in formats if f.get("acodec") not in (None, "none")]
            if not with_sound:
                return
            audio = max(with_sound, key=lambda f: f.get("abr") or f.get("tbr") or 0)
        job.parts = [(str(audio.get("format_id")), 1)]
        yield audio

    return select


def video_selector(job: Job):
    """Seletor de formato: melhor vídeo até a resolução pedida + melhor áudio (AAC, para MP4)."""

    def chosen(f: dict) -> str:
        # O nome do arquivo e a fila mostram a resolução que veio de fato (pode ser menor que a pedida).
        if label := video_label(f):
            job.label = f"{label}p"
        return job.label

    def select(ctx):
        formats = ctx.get("formats") or []
        video = choose_video(formats, job.quality)
        if video is None:  # sem faixas separadas: usa o melhor arquivo já combinado
            combined = [f for f in formats if f.get("vcodec") not in (None, "none")]
            if combined:
                best = max(combined, key=lambda f: ((video_label(f) or 0) <= job.quality, video_label(f) or 0))
                job.parts = [(str(best.get("format_id")), 1)]
                yield dict(best, baixador_label=chosen(best))
            return
        audio = choose_audio(formats, "mp4a")
        if audio is None:
            job.parts = [(str(video.get("format_id")), 1)]
            yield dict(video, baixador_label=chosen(video))
            return
        # mesma duração para as duas faixas: o bitrate é proporcional ao tamanho
        job.parts = [(str(f.get("format_id")), f.get("tbr") or f.get("abr") or 1) for f in (video, audio)]
        yield {
            "format_id": f"{video['format_id']}+{audio['format_id']}",
            "ext": "mp4",
            "requested_formats": [video, audio],
            "protocol": f"{video['protocol']}+{audio['protocol']}",
            "baixador_label": chosen(video),
        }

    return select


def make_hooks(job: Job):
    def progress(d: dict):
        if job.cancel.is_set():
            raise DownloadCancelled("Cancelado")
        info = d.get("info_dict") or {}
        if info.get("title") and not job.title:
            job.title = info["title"]
        if info.get("thumbnail") and not job.thumbnail:
            job.thumbnail = info["thumbnail"]

        parts = job.parts or [(str(info.get("format_id")), 1)]
        ids = [p[0] for p in parts]
        idx = ids.index(str(info.get("format_id"))) if str(info.get("format_id")) in ids else 0
        weights = [p[1] for p in parts]
        before, total_w = sum(weights[:idx]), sum(weights)

        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                frac = min((d.get("downloaded_bytes") or 0) / total, 1.0)
            elif d.get("fragment_count"):
                frac = (d.get("fragment_index") or 0) / d["fragment_count"]
            else:
                frac = 0.0
            job.status = "downloading"
            if job.kind == "mp3":
                job.stage = "Baixando áudio"
            elif len(parts) > 1:
                job.stage = "Baixando vídeo" if idx == 0 else "Baixando áudio"
            else:
                job.stage = "Baixando"
            job.percent = round((before + frac * weights[idx]) / total_w * 95, 1)
            job.speed, job.eta = d.get("speed"), d.get("eta")
        elif d["status"] == "finished":
            job.percent = round((before + weights[idx]) / total_w * 95, 1)
            job.speed = job.eta = None

    def postprocess(d: dict):
        if job.cancel.is_set():
            raise DownloadCancelled("Cancelado")
        name = d.get("postprocessor") or ""
        if d["status"] == "started" and name in PP_LABELS:
            job.status = "processing"
            job.stage = PP_LABELS[name]
            job.percent = max(job.percent, 96.0)
            job.speed = job.eta = None
        elif d["status"] == "finished":
            if path := (d.get("info_dict") or {}).get("filepath"):
                job.final_path = path

    return progress, postprocess


def build_opts(job: Job, tmp: Path) -> dict:
    progress, postprocess = make_hooks(job)
    opts = base_opts() | {
        "paths": {"home": str(job.dest), "temp": str(tmp)},
        "outtmpl": {"default": f"%(title).150B (%(baixador_label|{job.label})s).%(ext)s"},
        "progress_hooks": [progress],
        "postprocessor_hooks": [postprocess],
    }
    if job.kind == "mp3":
        opts |= {
            "format": audio_selector(job),
            "final_ext": "mp3",
            "writethumbnail": True,
            "postprocessors": [
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(job.quality)},
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ],
        }
    else:
        opts |= {
            "format": video_selector(job),
            "merge_output_format": "mp4",
            "final_ext": "mp4",
            "postprocessors": [{"key": "FFmpegMetadata", "add_metadata": True}],
        }
    return opts


def run_job(job: Job) -> None:
    if job.cancel.is_set():
        job.status, job.stage = "cancelled", "Cancelado"
        return
    job.status, job.stage = "downloading", "Preparando…"
    tmp = TMP_DIR / job.id
    try:
        try:
            job.dest.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise FolderBlocked(job.dest, exc) from exc
        with yt_dlp.YoutubeDL(build_opts(job, tmp)) as ydl:
            info = ydl.extract_info(job.url, download=True)
        path = job.final_path
        if not path or not os.path.exists(path):
            downloads = (info or {}).get("requested_downloads") or [{}]
            path = downloads[0].get("filepath") or (info or {}).get("filepath")
        if not path or not os.path.exists(path):
            raise RuntimeError("O arquivo final não foi encontrado na pasta de destino.")
        job.filepath, job.filename = path, os.path.basename(path)
        job.size = os.path.getsize(path)
        job.title = job.title or (info or {}).get("title") or job.filename
        job.status, job.stage, job.percent = "done", "Concluído", 100.0
    except Exception as exc:  # noqa: BLE001 - qualquer falha vira mensagem na interface
        if job.cancel.is_set() or isinstance(exc, DownloadCancelled):
            job.status, job.stage = "cancelled", "Cancelado"
        else:
            job.status, job.stage, job.error = "error", "Falhou", friendly_error(exc)
            print(f"[erro] {job.url}: {clean_message(exc)}", file=sys.stderr)
    finally:
        job.speed = job.eta = None
        shutil.rmtree(tmp, ignore_errors=True)


def get_job(job_id: str) -> Job:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        abort(404)
    return job


# --------------------------------------------------------------------------- rotas

@app.before_request
def guard():
    # Só aceita chamadas da própria interface (bloqueia sites externos e DNS rebinding).
    if (request.host or "").lower() not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
        abort(403)
    if request.method in ("POST", "DELETE") and request.headers.get("X-Baixador") != "1":
        abort(403)


@app.errorhandler(ValueError)
def on_value_error(exc):
    return jsonify(error=str(exc)), 400


@app.errorhandler(FolderBlocked)
def on_folder_blocked(exc):
    return jsonify(exc.payload()), 409


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html", max_age=0)


@app.get("/api/status")
def status():
    return jsonify(
        app=APP_ID,
        version=yt_dlp.version.__version__,
        ffmpeg=bool(shutil.which("ffmpeg")),
        js_runtime=next(iter(js_runtimes()), None),
        download_dir=str(download_dir()),
        parallel=SCHEDULER.limit,
        parallel_max=MAX_PARALLEL,
        parallel_default=DEFAULT_PARALLEL,
    )


@app.post("/api/info")
def info():
    body = request.get_json(silent=True) or {}
    url = normalize_url(body.get("url", ""))
    opts = base_opts() | {"skip_download": True, "extract_flat": "in_playlist"}
    if body.get("playlist"):  # "ver a playlist completa" a partir de um link watch?v=...&list=...
        opts["noplaylist"] = False
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        return jsonify(error=friendly_error(exc)), 422
    return jsonify(summarize(data, url))


@app.post("/api/links")
def links():
    """Lista de links vinda de um arquivo .txt (ou de vários links colados de uma vez)."""
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "Lista de links").strip()[:120] or "Lista de links"
    return jsonify(resolve_links(str(body.get("text") or ""), name))


@app.post("/api/download")
def download():
    body = request.get_json(silent=True) or {}
    kind = body.get("kind")
    if kind not in ("mp3", "mp4"):
        raise ValueError("Formato inválido.")
    try:
        quality = int(body.get("quality"))
    except (TypeError, ValueError):
        raise ValueError("Qualidade inválida.") from None
    if kind == "mp3" and quality not in {q for q, _ in MP3_OPTIONS}:
        raise ValueError("Qualidade de MP3 inválida.")
    if kind == "mp4" and not 100 <= quality <= 4320:
        raise ValueError("Resolução inválida.")
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        raise ValueError("Nada para baixar.")
    subfolder = clean_folder_name(body.get("subfolder"))
    dest = download_dir() / subfolder if subfolder else download_dir()
    ensure_writable(dest)  # pasta bloqueada: avisa já, em vez de cada vídeo falhar na fila

    global _batch_counter
    items = [item for item in items[:MAX_ENTRIES] if isinstance(item, dict)]
    urls = [normalize_url(str(item.get("url", ""))) for item in items]
    jobs = []
    with JOBS_LOCK:
        _batch_counter += 1
        for index, (url, item) in enumerate(zip(urls, items)):
            job = Job(
                url, kind, quality, str(item.get("title") or "")[:300],
                str(item.get("thumbnail") or ""), _batch_counter, index, dest,
            )
            job.subfolder = subfolder
            JOBS[job.id] = job
            jobs.append(job)
    for job in jobs:
        SCHEDULER.submit(job)
    return jsonify(jobs=[j.public() for j in jobs])


@app.get("/api/jobs")
def list_jobs():
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: (-j.batch, j.index))
    return jsonify(jobs=[j.public() for j in jobs], parallel=SCHEDULER.limit)


@app.post("/api/settings")
def update_settings():
    body = request.get_json(silent=True) or {}
    if "parallel" in body:
        try:
            n = int(body["parallel"])
        except (TypeError, ValueError):
            raise ValueError("Número de downloads simultâneos inválido.") from None
        if not 1 <= n <= MAX_PARALLEL:
            raise ValueError(f"Escolha de 1 a {MAX_PARALLEL} downloads ao mesmo tempo.")
        SETTINGS["parallel"] = n
        save_settings()
        SCHEDULER.set_limit(n)
    return jsonify(parallel=SCHEDULER.limit)


@app.post("/api/jobs/<job_id>/cancel")
def cancel_job(job_id):
    job = get_job(job_id)
    job.cancel.set()
    if job.status == "queued":
        job.status, job.stage = "cancelled", "Cancelado"
    return jsonify(job.public())


@app.post("/api/jobs/cancel-all")
def cancel_all():
    with JOBS_LOCK:
        active = [j for j in JOBS.values() if j.status in ACTIVE]
    for job in active:
        job.cancel.set()
        if job.status == "queued":
            job.status, job.stage = "cancelled", "Cancelado"
    return jsonify(cancelled=len(active))


@app.delete("/api/jobs/<job_id>")
def delete_job(job_id):
    job = get_job(job_id)
    if job.status in ACTIVE:
        raise ValueError("Cancele o download antes de removê-lo da lista.")
    with JOBS_LOCK:
        JOBS.pop(job_id, None)
    return jsonify(ok=True)


@app.post("/api/jobs/clear")
def clear_jobs():
    with JOBS_LOCK:
        for job_id in [j.id for j in JOBS.values() if j.status not in ACTIVE]:
            del JOBS[job_id]
    return jsonify(ok=True)


@app.post("/api/jobs/<job_id>/open")
def open_file(job_id):
    job = get_job(job_id)
    if not job.filepath or not os.path.exists(job.filepath):
        raise ValueError("O arquivo não está mais na pasta.")
    os.startfile(job.filepath)  # abre no player padrão
    return jsonify(ok=True)


@app.post("/api/jobs/<job_id>/reveal")
def reveal_file(job_id):
    job = get_job(job_id)
    if not job.filepath or not os.path.exists(job.filepath):
        raise ValueError("O arquivo não está mais na pasta.")
    subprocess.Popen(["explorer", "/select,", os.path.normpath(job.filepath)])
    return jsonify(ok=True)


@app.post("/api/folder/open")
def open_folder():
    folder = download_dir()
    if not folder.is_dir():
        raise ValueError("A pasta de downloads não existe ou não pôde ser criada.")
    os.startfile(folder)
    return jsonify(ok=True)


_PICK_FOLDER = """
import sys, tkinter as tk
from tkinter import filedialog
root = tk.Tk(); root.withdraw(); root.attributes("-topmost", True)
path = filedialog.askdirectory(initialdir=sys.argv[1], title="Escolha onde salvar os downloads")
sys.stdout.write(path or "")
"""


@app.post("/api/folder/choose")
def choose_folder():
    env = os.environ | {"PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(
        [sys.executable, "-c", _PICK_FOLDER, str(download_dir())],
        capture_output=True, timeout=900, env=env,
    )
    chosen = result.stdout.decode("utf-8", "replace").strip()
    if chosen:
        ensure_writable(Path(chosen))  # não salva uma pasta onde não dá para gravar
        SETTINGS["download_dir"] = str(Path(chosen))
        save_settings()
    return jsonify(download_dir=str(download_dir()), changed=bool(chosen))


# --------------------------------------------------------------------------- inicialização

def _already_running(p: int) -> bool:
    try:
        with urlopen(f"http://{HOST}:{p}/api/status", timeout=0.8) as resp:
            return json.load(resp).get("app") == APP_ID
    except Exception:  # noqa: BLE001
        return False


def _port_free(p: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HOST, p))
            return True
        except OSError:
            return False


def main() -> None:
    global port
    open_browser = "--sem-navegador" not in sys.argv
    for candidate in range(FIRST_PORT, FIRST_PORT + 10):
        if _already_running(candidate):
            print(f"O Baixador já está aberto em http://{HOST}:{candidate}")
            if open_browser:
                webbrowser.open(f"http://{HOST}:{candidate}")
            return
        if _port_free(candidate):
            port = candidate
            break
    else:
        sys.exit(f"Nenhuma porta livre entre {FIRST_PORT} e {FIRST_PORT + 9}.")

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    url = f"http://{HOST}:{port}"
    print()
    print("  Baixador do YouTube")
    print(f"  Interface:   {url}")
    print(f"  Downloads:   {download_dir()}")
    if not shutil.which("ffmpeg"):
        print("  AVISO: FFmpeg não encontrado (winget install Gyan.FFmpeg)")
    if not js_runtimes():
        print("  AVISO: Node.js/Deno não encontrado; o YouTube pode bloquear downloads")
    print()
    print("  Deixe esta janela aberta enquanto usa. Feche-a para encerrar.")
    print()

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    import flask.cli

    flask.cli.show_server_banner = lambda *a, **k: None
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    app.run(host=HOST, port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
