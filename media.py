"""Traitement et optimisation des médias uploadés (compression WebP Pillow, vidéos FFmpeg)."""

from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import subprocess
import unicodedata
import uuid
import weakref
from pathlib import Path
from typing import Tuple

from fastapi import UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError

from config import STATIC_DIR, UPLOADS_DIR

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
ALLOWED_VIDEO_EXTENSIONS = {
    ".mp4",
    ".m4v",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".3gp",
    ".3g2",
    ".ogv",
    ".ogg",
    ".mpeg",
    ".mpg",
    ".wmv",
    ".flv",
    ".ts",
    ".mts",
    ".m2ts",
}
NATIVE_WEB_VIDEO_EXTENSIONS = {".mp4", ".webm"}
_VIDEO_MIME_TO_EXT = {
    "video/mp4": ".mp4",
    "video/x-m4v": ".m4v",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "video/avi": ".avi",
    "video/3gpp": ".3gp",
    "video/3gpp2": ".3g2",
    "video/ogg": ".ogv",
    "video/mpeg": ".mpeg",
    "video/x-ms-wmv": ".wmv",
    "video/x-flv": ".flv",
    "video/mp2t": ".ts",
}
MAX_IMAGE_UPLOAD_BYTES = 12 * 1024 * 1024  # 12 Mo brut avant compression WebP
MAX_VIDEO_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 Mo brut avant compression H.264 720p
_UPLOAD_CHUNK_BYTES = 256 * 1024  # Lecture bornée par morceaux de 256 Ko

# Protection contre les images piégées (decompression bombs) sur petits serveurs Linux/ARM
Image.MAX_IMAGE_PIXELS = 40_000_000

# 1 seul encodage vidéo FFmpeg à la fois par boucle asyncio (évite tout pic CPU sur petit VPS)
_VIDEO_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_video_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _VIDEO_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _VIDEO_SEMAPHORES[loop] = sem
    return sem


async def read_upload_limited(upload: UploadFile, max_bytes: int, too_large_msg: str) -> bytes:
    """Lit un fichier uploadé par morceaux et coupe immédiatement si la limite est dépassée (anti-OOM)."""
    chunks = bytearray()
    while True:
        chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > max_bytes:
            raise ValueError(too_large_msg)
    return bytes(chunks)


def resolve_video_extension(filename: str, content_type: str = "") -> str:
    """Retourne une extension vidéo autorisée depuis le nom du fichier ou son MIME type."""
    ext = Path(filename or "").suffix.lower()
    if ext in ALLOWED_VIDEO_EXTENSIONS:
        return ext
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in _VIDEO_MIME_TO_EXT:
        return _VIDEO_MIME_TO_EXT[ct]
    if ct.startswith("video/"):
        return ".mp4"
    return ""


def is_video_upload(filename: str, content_type: str = "") -> bool:
    """Indique si un fichier uploadé est une vidéo supportée (extension ou MIME video/*)."""
    return bool(resolve_video_extension(filename, content_type))


def _is_valid_video_header(ext: str, raw: bytes) -> bool:
    """Vérifie la signature binaire réelle du conteneur vidéo (MP4/MOV/3GP, WebM/MKV, AVI, Ogg, WMV, FLV, MPEG/TS)."""
    if len(raw) < 12:
        return False
    # EBML : WebM / Matroska (MKV)
    if ext in (".webm", ".mkv"):
        return raw[:4] == b"\x1a\x45\xdf\xa3"
    # ISO BMFF : MP4 / M4V / MOV (iPhone) / 3GP / 3G2
    if ext in (".mp4", ".m4v", ".mov", ".3gp", ".3g2"):
        box_type = raw[4:8]
        return box_type in (b"ftyp", b"wide", b"free", b"moov", b"mdat", b"skip", b"pnot") or b"ftyp" in raw[:64]
    # RIFF AVI
    if ext == ".avi":
        return raw[:4] == b"RIFF" and raw[8:12] == b"AVI "
    # Ogg / OGV
    if ext in (".ogv", ".ogg"):
        return raw[:4] == b"OggS"
    # ASF / WMV
    if ext == ".wmv":
        return raw[:8] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"
    # FLV
    if ext == ".flv":
        return raw[:3] == b"FLV"
    # MPEG-PS / MPEG-TS
    if ext in (".mpeg", ".mpg", ".ts", ".mts", ".m2ts"):
        if raw[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
            return True
        if len(raw) >= 196 and ((raw[0] == 0x47 and raw[188] == 0x47) or (raw[4] == 0x47 and raw[196] == 0x47)):
            return True
        return b"\x00\x00\x01\xba" in raw[:64] or raw[0] == 0x47
    # Autre conteneur video/* reconnu par signature connue
    return (
        raw[:4] == b"\x1a\x45\xdf\xa3"
        or raw[4:8] in (b"ftyp", b"wide", b"free", b"moov", b"mdat", b"skip", b"pnot")
        or b"ftyp" in raw[:64]
        or (raw[:4] == b"RIFF" and raw[8:12] == b"AVI ")
        or raw[:4] == b"OggS"
        or raw[:3] == b"FLV"
    )


def slugify_filename(name: str) -> str:
    """Normalise un nom de fichier en ASCII minuscule (zéro bug de casse sur Linux)."""
    stem = Path(name).stem
    normalized = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    return slug[:60] or "media"


def ensure_upload_dirs() -> None:
    for sub in ("events", "gallery", "bureau", "housing", "services", "videos", "brand"):
        (UPLOADS_DIR / sub).mkdir(parents=True, exist_ok=True)


def convert_image_bytes_to_webp(
    raw_bytes: bytes,
    subdir: str,
    base_name: str,
    max_width: int = 1600,
    quality: int = 80,
    unique: bool = True,
) -> Tuple[str, int, int]:
    """Convertit des octets image en WebP optimisé et retourne (url_relative, width, height)."""
    ensure_upload_dirs()
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                img = img.convert("RGBA")
            else:
                img = img.convert("RGB")

            if img.width > max_width:
                ratio = max_width / float(img.width)
                new_height = max(1, int(round(img.height * ratio)))
                img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)

            slug = slugify_filename(base_name)
            suffix = f"-{uuid.uuid4().hex[:8]}" if unique else ""
            filename = f"{slug}{suffix}.webp"
            dest_path = UPLOADS_DIR / subdir / filename
            img.save(dest_path, format="WEBP", quality=quality, method=6)
            width, height = img.size
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise ValueError("Fichier image invalide ou corrompu (JPG, PNG ou WebP requis).") from exc

    return f"/static/uploads/{subdir}/{filename}", width, height


async def save_uploaded_image(
    upload: UploadFile,
    subdir: str,
    max_width: int = 1600,
    quality: int = 80,
) -> Tuple[str, int, int]:
    """Valide un fichier uploadé et l'enregistre en WebP compressé sans bloquer la boucle asyncio."""
    filename = upload.filename or "image.jpg"
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError("Format d'image non supporté (JPG, PNG, WebP uniquement).")
    raw = await read_upload_limited(
        upload,
        MAX_IMAGE_UPLOAD_BYTES,
        "Image trop lourde (maximum 12 Mo avant compression).",
    )
    if not raw:
        raise ValueError("Le fichier image est vide.")
    return await asyncio.to_thread(
        convert_image_bytes_to_webp,
        raw_bytes=raw,
        subdir=subdir,
        base_name=filename,
        max_width=max_width,
        quality=quality,
        unique=True,
    )


def format_duration(seconds: int) -> str:
    """Formate une durée en secondes vers MM:SS (ex : 40 -> '0:40')."""
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return ""
    mins, rem = divmod(sec, 60)
    return f"{mins}:{rem:02d}"


def probe_video_metadata(video_path: Path) -> tuple[int, int, int]:
    """Lit les dimensions d'affichage (rotation incluse) et la durée via ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not video_path.is_file():
        return 0, 0, 0
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,duration:stream_tags=rotate:stream_side_data=rotation",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return 0, 0, 0
        payload = json.loads(proc.stdout)
        streams = payload.get("streams") or []
        if not streams:
            return 0, 0, 0
        st = streams[0]
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        dur = int(round(float(st.get("duration") or 0)))

        rot = 0
        tags = st.get("tags") or {}
        if "rotate" in tags:
            try:
                rot = int(float(tags["rotate"]))
            except (TypeError, ValueError):
                rot = 0
        for sd in st.get("side_data_list") or []:
            if "rotation" in sd:
                try:
                    rot = int(float(sd["rotation"]))
                except (TypeError, ValueError):
                    pass
        if abs(rot) in (90, 270) and w and h:
            w, h = h, w
        return w, h, max(0, dur)
    except Exception:
        return 0, 0, 0


def generate_video_poster(video_path: Path, duration_sec: int = 0) -> str:
    """Extrait une miniature WebP optimisée depuis la vidéo (<nom>.poster.webp)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not video_path.is_file():
        return ""
    seek_sec = min(2.0, max(0.3, duration_sec * 0.3)) if duration_sec > 1 else 0.2
    poster_path = video_path.with_name(f"{video_path.stem}.poster.webp")
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-ss",
                f"{seek_sec:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "3",
                "-",
            ],
            capture_output=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return ""
        with Image.open(io.BytesIO(proc.stdout)) as img:
            img = img.convert("RGB")
            if img.width > 960:
                ratio = 960 / float(img.width)
                img = img.resize((960, max(1, int(round(img.height * ratio)))), Image.Resampling.LANCZOS)
            img.save(poster_path, format="WEBP", quality=80, method=6)
        return f"/static/uploads/videos/{poster_path.name}"
    except Exception:
        return ""


def optimize_video_file(
    video_path: Path,
    *,
    rotate_ccw_90: bool = False,
    target_mp4_path: Path | None = None,
) -> tuple[Path, int, int, int, str, bool]:
    """Convertit/optimise tout format vidéo en MP4 H.264 + AAC faststart universel et génère sa miniature WebP.

    Retourne (chemin_final, width, height, duration_sec, poster_url, converted_ok).
    """
    ffmpeg = shutil.which("ffmpeg")
    final_path = video_path
    converted_ok = False
    if ffmpeg and video_path.is_file():
        out_path = target_mp4_path or video_path.with_suffix(".mp4")
        tmp_path = out_path.with_name(f"{out_path.stem}.opt.mp4")
        # Dimensions paires garanties pour libx264/yuv420p (même sur captures d'écran ou vidéos iPhone rognées)
        scale_filter = (
            "scale=w='min(1280,iw)':h='min(1280,ih)':force_original_aspect_ratio=decrease,"
            "pad=ceil(iw/2)*2:ceil(ih/2)*2"
        )
        vf = f"transpose=2,{scale_filter}" if rotate_ccw_90 else scale_filter
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-sn",
            "-dn",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-profile:v",
            "main",
            "-level:v",
            "4.0",
            "-preset",
            "fast",
            "-crf",
            "27",
            "-maxrate",
            "1600k",
            "-bufsize",
            "3200k",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(tmp_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=240, check=False)
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 1_024:
                shutil.move(str(tmp_path), str(out_path))
                if video_path.resolve() != out_path.resolve() and video_path.is_file():
                    video_path.unlink(missing_ok=True)
                final_path = out_path
                converted_ok = True
            elif tmp_path.is_file():
                tmp_path.unlink(missing_ok=True)
        except Exception:
            if tmp_path.is_file():
                tmp_path.unlink(missing_ok=True)

    w, h, dur = probe_video_metadata(final_path)
    poster_url = generate_video_poster(final_path, duration_sec=dur)
    return final_path, (w or 1280), (h or 720), dur, poster_url, converted_ok


async def save_uploaded_video(
    upload: UploadFile,
    max_bytes: int = MAX_VIDEO_UPLOAD_BYTES,
) -> tuple[str, int, int, int, str]:
    """Accepte tout format vidéo courant, convertit automatiquement en MP4 H.264 universel et génère la miniature."""
    ensure_upload_dirs()
    filename = upload.filename or "video.mp4"
    content_type = getattr(upload, "content_type", "") or ""
    ext = resolve_video_extension(filename, content_type)
    if not ext:
        raise ValueError(
            "Format vidéo non supporté (MP4, MOV, WebM, MKV, AVI, 3GP, M4V, OGV, MPEG, WMV, FLV, TS)."
        )
    mb = max(1, max_bytes // (1024 * 1024))
    raw = await read_upload_limited(upload, max_bytes, f"Vidéo trop lourde (maximum {mb} Mo).")
    if not raw:
        raise ValueError("Le fichier vidéo est vide.")
    ffmpeg_available = bool(shutil.which("ffmpeg"))
    if not _is_valid_video_header(ext, raw):
        # Si ffmpeg n'est pas disponible ou si le fichier ne ressemble à aucune vidéo connue, on rejette
        if not ffmpeg_available or not content_type.lower().startswith("video/"):
            raise ValueError("Fichier vidéo invalide ou corrompu.")
    if ext not in NATIVE_WEB_VIDEO_EXTENSIONS and not ffmpeg_available:
        raise ValueError(
            "Conversion vidéo indisponible sur ce serveur : utilisez un fichier MP4 ou WebM."
        )

    slug = slugify_filename(filename)
    token = uuid.uuid4().hex[:8]
    src_name = f"{slug}-{token}{ext}"
    dest_src = UPLOADS_DIR / "videos" / src_name
    target_mp4 = UPLOADS_DIR / "videos" / f"{slug}-{token}.mp4"
    await asyncio.to_thread(dest_src.write_bytes, raw)
    async with _get_video_semaphore():
        final_path, w, h, dur, poster_url, converted_ok = await asyncio.to_thread(
            optimize_video_file,
            dest_src,
            target_mp4_path=target_mp4,
        )
    if ext not in NATIVE_WEB_VIDEO_EXTENSIONS and not converted_ok:
        # Nettoie les fichiers temporaires si la conversion d'un format non-web a échoué
        dest_src.unlink(missing_ok=True)
        if final_path.is_file():
            final_path.unlink(missing_ok=True)
        if poster_url:
            delete_upload_file(poster_url)
        raise ValueError("Impossible de convertir cette vidéo (fichier corrompu ou codec non lisible).")
    return f"/static/uploads/videos/{final_path.name}", w, h, dur, poster_url


def delete_upload_file(url_path: str) -> None:
    """Supprime proprement un fichier dans static/uploads si possible."""
    if not url_path or not url_path.startswith("/static/uploads/"):
        return
    rel = url_path.removeprefix("/static/")
    full_path = (STATIC_DIR / rel).resolve()
    try:
        full_path.relative_to(UPLOADS_DIR.resolve())
    except ValueError:
        return
    if full_path.is_file():
        full_path.unlink(missing_ok=True)
    # Supprime aussi la miniature poster associée si c'est une vidéo
    if full_path.suffix.lower() in ALLOWED_VIDEO_EXTENSIONS:
        poster = full_path.with_name(f"{full_path.stem}.poster.webp")
        if poster.is_file():
            poster.unlink(missing_ok=True)
