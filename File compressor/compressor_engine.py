"""
Multi-Format File Compression Engine
Supports Images, Video, Audio, PDF, Office Documents (PPTX/DOCX/XLSX),
Archives (ZIP), and Structured Text/Data files.

Modes:
  - "best": Optimal compression (profiles: "balanced", "maximum", "high_quality")
  - "target_size": Compress to less than or equal to a dedicated byte size
  - "target_percent": Compress to a dedicated percentage of original size
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

import fitz  # PyMuPDF
from PIL import Image, ImageOps

# Allow large high-resolution images without DecompressionBombError crashes
Image.MAX_IMAGE_PIXELS = 300_000_000

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

IMAGE_EXTENSIONS: Set[str] = {
    "jpg", "jpeg", "png", "webp", "bmp", "tiff", "tif", "gif"
}
VIDEO_EXTENSIONS: Set[str] = {
    "mp4", "mkv", "mov", "avi", "webm", "wmv", "flv", "m4v"
}
AUDIO_EXTENSIONS: Set[str] = {
    "mp3", "m4a", "aac", "ogg", "flac", "wav", "wma"
}
PDF_EXTENSIONS: Set[str] = {"pdf"}
OFFICE_EXTENSIONS: Set[str] = {"pptx", "docx", "xlsx"}
ARCHIVE_EXTENSIONS: Set[str] = {"zip"}
TEXT_DATA_EXTENSIONS: Set[str] = {
    "json", "svg", "html", "htm", "xml", "csv", "txt", "md", "log"
}

ALL_SUPPORTED_EXTENSIONS: Set[str] = (
    IMAGE_EXTENSIONS
    | VIDEO_EXTENSIONS
    | AUDIO_EXTENSIONS
    | PDF_EXTENSIONS
    | OFFICE_EXTENSIONS
    | ARCHIVE_EXTENSIONS
    | TEXT_DATA_EXTENSIONS
)


class CancelledError(Exception):
    """Raised when compression is cancelled by the user."""


@dataclass
class CompressionConfig:
    mode: str = "best"                  # "best" | "target_size" | "target_percent"
    target_bytes: int = 1_048_576       # Used when mode == "target_size"
    target_percent: float = 50.0        # Used when mode == "target_percent" (% of original size, 1..99)
    best_profile: str = "balanced"      # "balanced" | "maximum" | "high_quality"
    size_scope: str = "per_file"        # "per_file" | "total_batch"
    allow_format_change: bool = False   # Allow container change (e.g. BMP->WebP, WAV->M4A, AVI->MP4, raw->ZIP)
    archive_unsupported: bool = True    # Compress arbitrary unsupported formats / plain text into .zip when needed
    output_dir: Optional[str] = None    # None = alongside source file
    suffix: str = "_compressed"         # Added when saving in same folder (or always if non-empty)


@dataclass
class CompressionResult:
    src_path: str
    out_path: str
    orig_bytes: int
    out_bytes: int
    note: str = ""

    @property
    def saved_bytes(self) -> int:
        return max(0, self.orig_bytes - self.out_bytes)

    @property
    def ratio_percent(self) -> float:
        if self.orig_bytes <= 0:
            return 100.0
        return (self.out_bytes / self.orig_bytes) * 100.0

    @property
    def reduction_percent(self) -> float:
        if self.orig_bytes <= 0:
            return 0.0
        return max(0.0, (1.0 - (self.out_bytes / self.orig_bytes)) * 100.0)


def format_bytes(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def classify_extension(ext: str) -> str:
    e = ext.lower().lstrip(".")
    if e in IMAGE_EXTENSIONS:
        return "Image"
    if e in VIDEO_EXTENSIONS:
        return "Video"
    if e in AUDIO_EXTENSIONS:
        return "Audio"
    if e in PDF_EXTENSIONS:
        return "PDF"
    if e in OFFICE_EXTENSIONS:
        return "Office"
    if e in ARCHIVE_EXTENSIONS:
        return "Archive"
    if e in TEXT_DATA_EXTENSIONS:
        return "Data/Text"
    return "File"


# =============================================================================
# FFMPEG DISCOVERY & PROBING
# =============================================================================
_FFMPEG_CACHE: Optional[str] = None
_ENCODERS_CACHE: Optional[Set[str]] = None


def _probe_has_x264(exe_path: str) -> bool:
    try:
        res = subprocess.run(
            [exe_path, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
        return res.returncode == 0 and "libx264" in (res.stdout or "")
    except Exception:
        return False


def get_ffmpeg_exe() -> Optional[str]:
    global _FFMPEG_CACHE
    if _FFMPEG_CACHE and os.path.isfile(_FFMPEG_CACHE):
        return _FFMPEG_CACHE

    candidates: List[str] = []

    sys_ff = shutil.which("ffmpeg")
    if sys_ff and os.path.isfile(sys_ff):
        candidates.append(sys_ff)

    local_candidate = Path(__file__).resolve().parent / "ffmpeg.exe"
    if local_candidate.is_file():
        candidates.append(str(local_candidate))

    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            candidates.append(exe)
    except Exception:
        pass

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        import glob
        search_globs = [
            os.path.join(local_app, "Programs", "*", "ffmpeg.exe"),
            os.path.join(local_app, "Programs", "*", "bin", "ffmpeg.exe"),
            os.path.join(local_app, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin", "ffmpeg.exe"),
            r"C:\ffmpeg\bin\ffmpeg.exe",
            os.path.join(local_app, "ms-playwright", "ffmpeg-*", "ffmpeg-win64.exe"),
        ]
        for pattern in search_globs:
            for match in glob.glob(pattern):
                if os.path.isfile(match) and match not in candidates:
                    candidates.append(match)

    # Prefer full-featured FFmpeg builds (with libx264) over stripped builds
    fallback: Optional[str] = None
    for cand in candidates:
        if fallback is None:
            fallback = cand
        if _probe_has_x264(cand):
            _FFMPEG_CACHE = cand
            return _FFMPEG_CACHE

    _FFMPEG_CACHE = fallback
    return _FFMPEG_CACHE


def get_available_encoders(ffmpeg_exe: str) -> Set[str]:
    global _ENCODERS_CACHE
    if _ENCODERS_CACHE is not None:
        return _ENCODERS_CACHE

    encoders: Set[str] = set()
    try:
        res = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        for line in res.stdout.splitlines():
            m = re.match(r"^\s*[VASF\.]{6}\s+(\S+)", line)
            if m:
                encoders.add(m.group(1))
    except Exception:
        pass

    _ENCODERS_CACHE = encoders
    return encoders


@dataclass
class MediaProbe:
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 30.0
    has_video: bool = False
    has_audio: bool = False


def probe_media(ffmpeg_exe: str, src_path: str) -> MediaProbe:
    info = MediaProbe()
    res = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-i", src_path],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        creationflags=CREATE_NO_WINDOW,
    )
    stderr = res.stderr or ""

    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if m_dur:
        h, m, s = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
        info.duration = max(0.05, h * 3600 + m * 60 + s)

    for line in stderr.splitlines():
        if "Stream #" in line and "Video:" in line:
            info.has_video = True
            m_res = re.search(r"(\d{2,5})x(\d{2,5})", line)
            if m_res and info.width == 0:
                info.width = int(m_res.group(1))
                info.height = int(m_res.group(2))
            m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps", line)
            if m_fps:
                info.fps = float(m_fps.group(1))
        elif "Stream #" in line and "Audio:" in line:
            info.has_audio = True

    if info.duration <= 0:
        info.duration = 1.0
    return info


def run_ffmpeg_with_progress(
    cmd: List[str],
    duration: float,
    cancel_check: Callable[[], bool],
    progress_cb: Optional[Callable[[int], None]] = None,
    pct_start: int = 0,
    pct_end: int = 100,
) -> Tuple[int, str]:
    """Execute FFmpeg with -progress pipe:1 and live cancellation support."""
    full_cmd = [cmd[0], "-hide_banner", "-nostats", "-progress", "pipe:1"] + cmd[1:]
    proc = subprocess.Popen(
        full_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    stderr_chunks: List[str] = []

    def _drain_stderr():
        try:
            if proc.stderr is not None:
                stderr_chunks.append(proc.stderr.read())
        except Exception:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_check():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise CancelledError("Compression cancelled")

            line = raw_line.strip()
            if line.startswith("out_time_us=") and duration > 0 and progress_cb:
                val_str = line.split("=", 1)[1].strip()
                if val_str.lstrip("-").isdigit():
                    sec = max(0.0, int(val_str) / 1_000_000.0)
                    frac = min(1.0, sec / duration)
                    pct = int(pct_start + frac * (pct_end - pct_start))
                    progress_cb(min(99, max(0, pct)))

        proc.wait(timeout=15)
        err_thread.join(timeout=3)
    except CancelledError:
        raise
    except Exception:
        proc.kill()
        raise

    return proc.returncode, "".join(stderr_chunks)


# =============================================================================
# BATCH BUDGET ALLOCATION
# =============================================================================
def compute_batch_targets(paths: List[str], config: CompressionConfig) -> Dict[str, Optional[int]]:
    """Compute per-file target byte budgets according to mode and scope."""
    sizes = {p: max(1, os.path.getsize(p)) for p in paths}
    if config.mode == "best":
        return {p: None for p in paths}

    if config.mode == "target_percent":
        pct = max(1.0, min(99.5, config.target_percent))
        return {p: max(64, int(sz * (pct / 100.0))) for p, sz in sizes.items()}

    # mode == "target_size"
    if config.size_scope == "total_batch" and len(paths) > 1:
        total_orig = sum(sizes.values())
        if total_orig <= config.target_bytes:
            return {p: sz for p, sz in sizes.items()}
        return {
            p: max(128, int(config.target_bytes * (sz / total_orig)))
            for p, sz in sizes.items()
        }

    return {p: max(128, config.target_bytes) for p in paths}


# =============================================================================
# MAIN COMPRESSION ENGINE
# =============================================================================
class CompressionEngine:
    def compress_file(
        self,
        src_path: str,
        config: CompressionConfig,
        file_target_bytes: Optional[int] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        progress_cb: Optional[Callable[[int], None]] = None,
    ) -> CompressionResult:
        check_cancel = cancel_check or (lambda: False)
        report_pct = progress_cb or (lambda _p: None)

        if check_cancel():
            raise CancelledError("Cancelled")

        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"File not found: {src_path}")

        orig_bytes = src.stat().st_size
        ext = src.suffix.lower().lstrip(".")

        target_bytes = file_target_bytes
        if target_bytes is None and config.mode == "target_size":
            target_bytes = config.target_bytes
        elif target_bytes is None and config.mode == "target_percent":
            target_bytes = max(64, int(orig_bytes * (config.target_percent / 100.0)))

        # Resolve initial destination extension (may adjust if allow_format_change / zip fallback)
        dst_ext = self._choose_output_ext(ext, orig_bytes, target_bytes, config)

        # Fast-path: already smaller than or equal to target size
        if target_bytes is not None and orig_bytes <= target_bytes:
            out_path = self._resolve_output_path(src, ext, config)
            shutil.copy2(src_path, out_path)
            report_pct(100)
            return CompressionResult(
                src_path=src_path,
                out_path=out_path,
                orig_bytes=orig_bytes,
                out_bytes=orig_bytes,
                note="Already within target",
            )

        if orig_bytes == 0:
            out_path = self._resolve_output_path(src, ext, config)
            shutil.copy2(src_path, out_path)
            report_pct(100)
            return CompressionResult(src_path, out_path, 0, 0, "Empty file")

        with tempfile.TemporaryDirectory(prefix="comp_") as tmp_dir:
            tmp_out = Path(tmp_dir) / f"candidate.{dst_ext}"
            note = ""

            if dst_ext == "zip" and ext != "zip":
                self._compress_into_zip(src, tmp_out, check_cancel)
                report_pct(95)
            elif ext == "gif":
                note = self._compress_gif(src, tmp_out, dst_ext, target_bytes, config, check_cancel, report_pct)
            elif ext in IMAGE_EXTENSIONS:
                note = self._compress_image(src, tmp_out, dst_ext, target_bytes, config, check_cancel, report_pct)
            elif ext in VIDEO_EXTENSIONS:
                note = self._compress_video(src, tmp_out, dst_ext, target_bytes, config, tmp_dir, check_cancel, report_pct)
            elif ext in AUDIO_EXTENSIONS:
                note = self._compress_audio(src, tmp_out, dst_ext, target_bytes, config, check_cancel, report_pct)
            elif ext in PDF_EXTENSIONS:
                note = self._compress_pdf(src, tmp_out, target_bytes, config, tmp_dir, check_cancel, report_pct)
            elif ext in OFFICE_EXTENSIONS:
                note = self._compress_office(src, tmp_out, target_bytes, config, check_cancel, report_pct)
            elif ext == "zip":
                note = self._repack_zip(src, tmp_out, target_bytes, config, check_cancel, report_pct)
            elif ext in TEXT_DATA_EXTENSIONS:
                dst_ext, tmp_out, note = self._compress_text_or_data(
                    src, ext, Path(tmp_dir), target_bytes, config, check_cancel, report_pct
                )
            else:
                if config.archive_unsupported or config.allow_format_change:
                    dst_ext = "zip"
                    tmp_out = Path(tmp_dir) / "candidate.zip"
                    self._compress_into_zip(src, tmp_out, check_cancel)
                else:
                    raise ValueError(f"Unsupported format '.{ext}' (enable ZIP archiving for raw files)")

            if check_cancel():
                raise CancelledError("Cancelled")

            if not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                raise RuntimeError("Compression failed to produce valid output")

            cand_bytes = tmp_out.stat().st_size

            # Never emit a larger file than the input!
            if cand_bytes >= orig_bytes:
                out_path = self._resolve_output_path(src, ext, config)
                shutil.copy2(src_path, out_path)
                report_pct(100)
                return CompressionResult(
                    src_path=src_path,
                    out_path=out_path,
                    orig_bytes=orig_bytes,
                    out_bytes=orig_bytes,
                    note="Already optimal",
                )

            if target_bytes is not None and cand_bytes > target_bytes and not note:
                note = "Smallest achievable"

            out_path = self._resolve_output_path(src, dst_ext, config)
            shutil.copy2(str(tmp_out), out_path)
            report_pct(100)
            return CompressionResult(
                src_path=src_path,
                out_path=out_path,
                orig_bytes=orig_bytes,
                out_bytes=cand_bytes,
                note=note,
            )

    def _choose_output_ext(
        self,
        src_ext: str,
        orig_bytes: int,
        target_bytes: Optional[int],
        config: CompressionConfig,
    ) -> str:
        if src_ext not in ALL_SUPPORTED_EXTENSIONS:
            return "zip" if (config.archive_unsupported or config.allow_format_change) else src_ext

        if not config.allow_format_change:
            return src_ext

        # Smart container upgrades when user allows format optimization
        if src_ext in {"bmp", "tiff", "tif"}:
            return "webp"
        if src_ext == "png" and target_bytes is not None and target_bytes < orig_bytes * 0.25:
            return "webp"
        if src_ext in {"avi", "wmv", "flv"}:
            return "mp4"
        if src_ext in {"wav", "wma"}:
            return "m4a"
        if src_ext == "flac" and target_bytes is not None and target_bytes < orig_bytes * 0.45:
            return "m4a"
        return src_ext

    def _resolve_output_path(self, src: Path, dst_ext: str, config: CompressionConfig) -> str:
        out_dir = Path(config.output_dir) if config.output_dir else src.parent
        out_dir.mkdir(parents=True, exist_ok=True)

        same_dir = out_dir.resolve() == src.parent.resolve()
        suffix = config.suffix if same_dir else (config.suffix or "")

        # Special clarity for zipped files (e.g., report.csv -> report_compressed.csv.zip or report_compressed.zip)
        stem = src.stem
        candidate = out_dir / f"{stem}{suffix}.{dst_ext}"
        if candidate.resolve() == src.resolve():
            candidate = out_dir / f"{stem}_compressed.{dst_ext}"

        return str(candidate)

    # =========================================================================
    # IMAGES (JPEG, PNG, WEBP, BMP, TIFF)
    # =========================================================================
    def _compress_image(
        self,
        src: Path,
        dst: Path,
        dst_ext: str,
        target_bytes: Optional[int],
        config: CompressionConfig,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> str:
        with Image.open(src) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            img.load()

        report_pct(15)
        if target_bytes is None:
            data = self._encode_image_best(img, dst_ext, config.best_profile)
            dst.write_bytes(data)
            report_pct(95)
            return ""

        data, note = self._encode_image_to_target(img, dst_ext, target_bytes, check_cancel, report_pct)
        dst.write_bytes(data)
        return note

    def _prepare_rgb(self, img: Image.Image) -> Image.Image:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            return bg
        if img.mode != "RGB":
            return img.convert("RGB")
        return img

    def _encode_image_bytes(
        self,
        img: Image.Image,
        fmt_ext: str,
        quality: int = 75,
        colors: Optional[int] = None,
    ) -> bytes:
        buf = io.BytesIO()
        e = fmt_ext.lower()

        if e in ("jpg", "jpeg"):
            rgb = self._prepare_rgb(img)
            rgb.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
        elif e == "webp":
            work = img.convert("RGBA") if ("A" in img.getbands() or "transparency" in img.info) else self._prepare_rgb(img)
            work.save(buf, format="WEBP", quality=quality, method=4)
        elif e == "png":
            work = img
            if colors is not None:
                has_alpha = "A" in work.getbands() or (work.mode == "P" and "transparency" in work.info)
                work = work.convert("RGBA" if has_alpha else "RGB")
                method = Image.Quantize.FASTOCTREE if has_alpha else Image.Quantize.MEDIANCUT
                work = work.quantize(colors=max(2, min(256, colors)), method=method)
            work.save(buf, format="PNG", optimize=True, compress_level=9)
        elif e in ("tiff", "tif"):
            rgb = self._prepare_rgb(img)
            try:
                rgb.save(buf, format="TIFF", compression="tiff_jpeg", quality=quality)
            except Exception:
                rgb.save(buf, format="TIFF", compression="tiff_adobe_deflate")
        elif e == "bmp":
            work = self._prepare_rgb(img)
            if colors is not None and colors <= 256:
                work = work.quantize(colors=max(2, colors), method=Image.Quantize.MEDIANCUT)
            work.save(buf, format="BMP")
        elif e == "gif":
            has_alpha = "A" in img.getbands() or (img.mode == "P" and "transparency" in img.info)
            work = img.convert("RGBA" if has_alpha else "RGB")
            method = Image.Quantize.FASTOCTREE if has_alpha else Image.Quantize.MEDIANCUT
            c = max(2, min(256, colors if colors is not None else 256))
            work = work.quantize(colors=c, method=method)
            work.save(buf, format="GIF", optimize=True)
        else:
            rgb = self._prepare_rgb(img)
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)

        return buf.getvalue()

    def _scale_image(self, img: Image.Image, scale: float) -> Image.Image:
        if scale >= 0.999:
            return img
        w = max(8, int(round(img.width * scale)))
        h = max(8, int(round(img.height * scale)))
        return img.resize((w, h), Image.Resampling.LANCZOS)

    def _encode_image_best(self, img: Image.Image, dst_ext: str, profile: str) -> bytes:
        e = dst_ext.lower()
        work = img
        if profile == "maximum" and max(work.width, work.height) > 2400:
            scale = 2400.0 / max(work.width, work.height)
            work = self._scale_image(work, scale)

        if e in ("jpg", "jpeg", "webp", "tiff", "tif"):
            q_map = {"high_quality": 84, "balanced": 73, "maximum": 55}
            return self._encode_image_bytes(work, e, quality=q_map.get(profile, 73))
        if e == "png":
            if profile == "high_quality":
                return self._encode_image_bytes(work, "png", colors=None)
            c_map = {"balanced": 256, "maximum": 96}
            lossless = self._encode_image_bytes(work, "png", colors=None)
            quant = self._encode_image_bytes(work, "png", colors=c_map.get(profile, 256))
            return quant if len(quant) < len(lossless) else lossless
        if e in ("bmp", "gif"):
            c = 256 if profile == "high_quality" else (128 if profile == "balanced" else 64)
            return self._encode_image_bytes(work, e, colors=c)
        return self._encode_image_bytes(work, e, quality=75)

    def _encode_image_to_target(
        self,
        img: Image.Image,
        dst_ext: str,
        target_bytes: int,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> Tuple[bytes, str]:
        e = dst_ext.lower()

        # Lossy quality-capable formats: JPEG, WebP, TIFF
        if e in ("jpg", "jpeg", "webp", "tiff", "tif"):
            # Step 1: Binary search quality at full resolution (q in [15..95])
            min_q_full = self._encode_image_bytes(img, e, quality=15)
            report_pct(35)
            if len(min_q_full) <= target_bytes:
                best = min_q_full
                lo, hi = 16, 95
                while lo <= hi:
                    if check_cancel():
                        raise CancelledError("Cancelled")
                    mid = (lo + hi) // 2
                    cand = self._encode_image_bytes(img, e, quality=mid)
                    if len(cand) <= target_bytes:
                        best = cand
                        lo = mid + 1
                    else:
                        hi = mid - 1
                report_pct(90)
                return best, ""

            # Step 2: Resolution + quality search when target is smaller than q=15 full-res
            best_under: Optional[bytes] = None
            smallest_seen = min_q_full
            lo_s, hi_s = 0.05, 0.95
            best_scale = 0.05

            for step in range(9):
                if check_cancel():
                    raise CancelledError("Cancelled")
                mid_s = (lo_s + hi_s) / 2.0
                scaled = self._scale_image(img, mid_s)
                cand = self._encode_image_bytes(scaled, e, quality=38)
                if len(cand) < len(smallest_seen):
                    smallest_seen = cand
                if len(cand) <= target_bytes:
                    best_under = cand
                    best_scale = mid_s
                    lo_s = mid_s
                else:
                    hi_s = mid_s
                report_pct(35 + step * 5)

            if best_under is not None:
                # Fine-tune quality upward at best_scale to use full byte budget cleanly
                scaled = self._scale_image(img, best_scale)
                lo_q, hi_q = 38, 82
                while lo_q <= hi_q:
                    mid_q = (lo_q + hi_q) // 2
                    cand = self._encode_image_bytes(scaled, e, quality=mid_q)
                    if len(cand) <= target_bytes:
                        best_under = cand
                        lo_q = mid_q + 1
                    else:
                        hi_q = mid_q - 1
                report_pct(92)
                return best_under, ""

            # Extreme tiny target: minimum scale & quality
            tiny = self._scale_image(img, 0.04)
            floor_cand = self._encode_image_bytes(tiny, e, quality=10)
            if len(floor_cand) < len(smallest_seen):
                smallest_seen = floor_cand
            note = "" if len(smallest_seen) <= target_bytes else "Smallest achievable"
            return smallest_seen, note

        # Palette/Lossless formats: PNG, BMP
        colors_options = [None, 256, 128, 64, 32, 16] if e == "png" else [256, 64, 16]
        smallest = None
        for idx, c in enumerate(colors_options):
            if check_cancel():
                raise CancelledError("Cancelled")
            cand = self._encode_image_bytes(img, e, colors=c)
            if smallest is None or len(cand) < len(smallest):
                smallest = cand
            if len(cand) <= target_bytes:
                report_pct(90)
                return cand, ""
            report_pct(20 + idx * 8)

        assert smallest is not None
        # Scale down via binary search to meet target_bytes while keeping format (.png / .bmp)
        best_under = None
        lo_s, hi_s = 0.05, 0.92
        palette_c = 64 if e == "png" else 256
        for step in range(9):
            if check_cancel():
                raise CancelledError("Cancelled")
            mid_s = (lo_s + hi_s) / 2.0
            scaled = self._scale_image(img, mid_s)
            cand = self._encode_image_bytes(scaled, e, colors=palette_c)
            if len(cand) < len(smallest):
                smallest = cand
            if len(cand) <= target_bytes:
                best_under = cand
                lo_s = mid_s
            else:
                hi_s = mid_s
            report_pct(65 + step * 3)

        if best_under is not None:
            return best_under, ""
        return smallest, "Smallest achievable"

    # =========================================================================
    # GIF (Static & Animated)
    # =========================================================================
    def _compress_gif(
        self,
        src: Path,
        dst: Path,
        dst_ext: str,
        target_bytes: Optional[int],
        config: CompressionConfig,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> str:
        is_animated = False
        try:
            with Image.open(src) as im:
                is_animated = getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1
        except Exception:
            pass

        ffmpeg_exe = get_ffmpeg_exe()
        if not is_animated:
            return self._compress_image(src, dst, dst_ext, target_bytes, config, check_cancel, report_pct)
        if not ffmpeg_exe:
            return self._compress_gif_pillow_fallback(src, dst, target_bytes)

        probe = probe_media(ffmpeg_exe, str(src))
        orig_w = max(64, probe.width or 480)

        if target_bytes is None:
            presets = {
                "high_quality": (1.0, min(20, max(8, int(probe.fps))), 192),
                "balanced": (0.85, min(15, max(8, int(probe.fps))), 128),
                "maximum": (0.65, 10, 64),
            }
            scale, fps, max_colors = presets.get(config.best_profile, presets["balanced"])
            w = max(48, int(orig_w * scale) // 2 * 2)
            vf = (
                f"fps={fps},scale={w}:-1:flags=lanczos,"
                f"split[s0][s1];[s0]palettegen=max_colors={max_colors}[p];"
                f"[s1][p]paletteuse=dither=bayer:bayer_scale=3"
            )
            run_ffmpeg_with_progress(
                [ffmpeg_exe, "-y", "-i", str(src), "-vf", vf, str(dst)],
                probe.duration, check_cancel, report_pct, 10, 95
            )
            return ""

        # Stepped search for animated GIF target size
        steps = [
            (1.0, 15, 128),
            (0.8, 12, 96),
            (0.65, 10, 64),
            (0.5, 8, 48),
            (0.35, 7, 32),
            (0.22, 5, 16),
        ]
        smallest_bytes = None
        for idx, (scale, fps, colors) in enumerate(steps):
            if check_cancel():
                raise CancelledError("Cancelled")
            w = max(32, int(orig_w * scale) // 2 * 2)
            vf = (
                f"fps={fps},scale={w}:-1:flags=lanczos,"
                f"split[s0][s1];[s0]palettegen=max_colors={colors}[p];"
                f"[s1][p]paletteuse=dither=bayer:bayer_scale=4"
            )
            cand_path = dst.parent / f"gif_step_{idx}.gif"
            rc, _ = run_ffmpeg_with_progress(
                [ffmpeg_exe, "-y", "-i", str(src), "-vf", vf, str(cand_path)],
                probe.duration, check_cancel, None
            )
            report_pct(15 + int((idx + 1) / len(steps) * 80))
            if rc == 0 and cand_path.is_file() and cand_path.stat().st_size > 0:
                sz = cand_path.stat().st_size
                if smallest_bytes is None or sz < smallest_bytes:
                    smallest_bytes = sz
                    shutil.copy2(cand_path, dst)
                if sz <= target_bytes:
                    return ""

        return "Smallest achievable" if (smallest_bytes and smallest_bytes > target_bytes) else ""

    def _compress_gif_pillow_fallback(self, src: Path, dst: Path, target_bytes: Optional[int]) -> str:
        with Image.open(src) as im:
            frames = []
            durations = []
            for i in range(getattr(im, "n_frames", 1)):
                im.seek(i)
                durations.append(im.info.get("duration", 100))
                frames.append(im.convert("RGBA").quantize(colors=64, method=Image.Quantize.FASTOCTREE))
            frames[0].save(
                dst,
                 format="GIF",
                save_all=True,
                append_images=frames[1:],
                optimize=True,
                duration=durations,
                loop=im.info.get("loop", 0),
            )
        if target_bytes and dst.stat().st_size > target_bytes:
            return "Smallest achievable"
        return ""

    # =========================================================================
    # VIDEO (MP4, MKV, MOV, AVI, WEBM, WMV, FLV, M4V)
    # =========================================================================
    def _select_video_codecs(self, dst_ext: str, encoders: Set[str]) -> Tuple[str, str, List[str]]:
        e = dst_ext.lower()
        extra: List[str] = []
        if e == "webm":
            vcodec = "libvpx-vp9" if "libvpx-vp9" in encoders else ("libvpx" if "libvpx" in encoders else "vp8")
            acodec = "libopus" if "libopus" in encoders else ("libvorbis" if "libvorbis" in encoders else "opus")
            extra = ["-row-mt", "1", "-cpu-used", "3"] if vcodec == "libvpx-vp9" else []
            return vcodec, acodec, extra
        if e == "wmv":
            vcodec = "wmv2" if "wmv2" in encoders else "msmpeg4"
            acodec = "wmav2" if "wmav2" in encoders else "aac"
            return vcodec, acodec, extra
        if e == "avi":
            vcodec = "libx264" if "libx264" in encoders else "mpeg4"
            acodec = "libmp3lame" if "libmp3lame" in encoders else "aac"
            return vcodec, acodec, extra

        # MP4, MKV, MOV, M4V, FLV
        vcodec = "libx264" if "libx264" in encoders else "mpeg4"
        acodec = "aac"
        if e in ("mp4", "m4v", "mov"):
            extra = ["-movflags", "+faststart"]
        return vcodec, acodec, extra

    def _compress_video(
        self,
        src: Path,
        dst: Path,
        dst_ext: str,
        target_bytes: Optional[int],
        config: CompressionConfig,
        tmp_dir: str,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> str:
        ffmpeg_exe = get_ffmpeg_exe()
        if not ffmpeg_exe:
            raise RuntimeError("FFmpeg binary not available for video compression")

        encoders = get_available_encoders(ffmpeg_exe)
        probe = probe_media(ffmpeg_exe, str(src))
        vcodec, acodec, extra_mux = self._select_video_codecs(dst_ext, encoders)

        # ---- BEST COMPRESSION MODE ----
        if target_bytes is None:
            crf_map = {"high_quality": 23, "balanced": 28, "maximum": 33}
            ab_map = {"high_quality": 128, "balanced": 96, "maximum": 64}
            max_h_map = {"high_quality": 2160, "balanced": 1080, "maximum": 720}

            crf = crf_map.get(config.best_profile, 28)
            ab_kbps = ab_map.get(config.best_profile, 96)
            max_h = max_h_map.get(config.best_profile, 1080)

            vf = self._video_scale_filter(probe.width, probe.height, max_h)
            cmd = [ffmpeg_exe, "-y", "-i", str(src)]
            if vf:
                cmd += ["-vf", vf]

            cmd += ["-c:v", vcodec]
            if vcodec == "libx264":
                cmd += ["-crf", str(crf), "-preset", "medium", "-pix_fmt", "yuv420p"]
            elif vcodec in ("libvpx-vp9", "libvpx"):
                cmd += ["-crf", str(crf + 4), "-b:v", "0"]
            else:
                q_val = "5" if config.best_profile == "high_quality" else ("8" if config.best_profile == "balanced" else "13")
                cmd += ["-q:v", q_val]

            if probe.has_audio:
                cmd += ["-c:a", acodec, "-b:a", f"{ab_kbps}k"]
            else:
                cmd += ["-an"]

            cmd += extra_mux + [str(dst)]
            rc, err = run_ffmpeg_with_progress(cmd, probe.duration, check_cancel, report_pct, 5, 95)
            if rc != 0:
                raise RuntimeError(self._clean_ffmpeg_err(err))

            # If input was already compressed and output grew, retry once with tighter CRF
            if dst.is_file() and dst.stat().st_size >= src.stat().st_size and vcodec == "libx264" and crf < 35:
                cmd_retry = [c if c != str(crf) else str(crf + 6) for c in cmd]
                run_ffmpeg_with_progress(cmd_retry, probe.duration, check_cancel, report_pct, 80, 98)
            return ""

        # ---- TARGET SIZE / TARGET PERCENT MODE (2-Pass Precision Bitrate) ----
        duration = max(0.2, probe.duration)
        total_kbps = (target_bytes * 8.0 * 0.94) / (duration * 1000.0)

        if probe.has_audio:
            if total_kbps < 80:
                audio_kbps = 24
                audio_args = ["-c:a", acodec, "-b:a", "24k", "-ac", "1", "-ar", "22050"]
            elif total_kbps < 180:
                audio_kbps = 48
                audio_args = ["-c:a", acodec, "-b:a", "48k", "-ac", "1"]
            else:
                audio_kbps = int(min(128, max(64, total_kbps * 0.14)))
                audio_args = ["-c:a", acodec, "-b:a", f"{audio_kbps}k"]
        else:
            audio_kbps = 0
            audio_args = ["-an"]

        video_kbps = max(20.0, total_kbps - audio_kbps)

        # Smart resolution floor based on video bitrate budget so output stays sharp, not blocky
        if video_kbps < 130:
            max_h = 240
        elif video_kbps < 280:
            max_h = 360
        elif video_kbps < 580:
            max_h = 480
        elif video_kbps < 1300:
            max_h = 720
        elif video_kbps < 3000:
            max_h = 1080
        else:
            max_h = max(1080, probe.height or 1080)

        vf = self._video_scale_filter(probe.width, probe.height, max_h)
        passlog = str(Path(tmp_dir) / "ff2pass")
        null_sink = "NUL" if os.name == "nt" else "/dev/null"
        mux_fmt_map = {
            "mp4": "mp4", "m4v": "mp4", "mov": "mov", "mkv": "matroska",
            "webm": "webm", "avi": "avi", "wmv": "asf", "flv": "flv"
        }
        mux_fmt = mux_fmt_map.get(dst_ext.lower(), "mp4")

        v_common = ["-c:v", vcodec, "-b:v", f"{int(video_kbps)}k", "-maxrate", f"{int(video_kbps * 1.35)}k", "-bufsize", f"{int(video_kbps * 2)}k"]
        if vcodec == "libx264":
            v_common += ["-preset", "medium", "-pix_fmt", "yuv420p"]
        if vf:
            v_common = ["-vf", vf] + v_common

        # Pass 1
        cmd_p1 = (
            [ffmpeg_exe, "-y", "-i", str(src)]
            + v_common
            + extra_mux
            + ["-pass", "1", "-passlogfile", passlog, "-an", "-f", mux_fmt, null_sink]
        )
        rc1, err1 = run_ffmpeg_with_progress(cmd_p1, duration, check_cancel, report_pct, 2, 46)

        if rc1 == 0:
            # Pass 2
            cmd_p2 = (
                [ffmpeg_exe, "-y", "-i", str(src)]
                + v_common
                + extra_mux
                + ["-pass", "2", "-passlogfile", passlog]
                + audio_args
                + [str(dst)]
            )
            rc2, err2 = run_ffmpeg_with_progress(cmd_p2, duration, check_cancel, report_pct, 46, 92)
            if rc2 != 0:
                raise RuntimeError(self._clean_ffmpeg_err(err2))
        else:
            # 1-pass ABR fallback if codec/container declines 2-pass
            cmd_1p = [ffmpeg_exe, "-y", "-i", str(src)] + v_common + audio_args + extra_mux + [str(dst)]
            rc, err = run_ffmpeg_with_progress(cmd_1p, duration, check_cancel, report_pct, 10, 92)
            if rc != 0:
                raise RuntimeError(self._clean_ffmpeg_err(err or err1))

        # Tightening pass if container overhead slightly exceeded target_bytes
        if dst.is_file() and dst.stat().st_size > target_bytes and video_kbps > 25:
            actual = dst.stat().st_size
            ratio = (target_bytes / actual) * 0.92
            adj_v_kbps = max(16, int(video_kbps * ratio))
            tight_path = Path(tmp_dir) / f"tight.{dst_ext}"
            v_tight = ["-c:v", vcodec, "-b:v", f"{adj_v_kbps}k", "-maxrate", f"{int(adj_v_kbps * 1.2)}k", "-bufsize", f"{adj_v_kbps * 2}k"]
            if vcodec == "libx264":
                v_tight += ["-preset", "fast", "-pix_fmt", "yuv420p"]
            if vf:
                v_tight = ["-vf", vf] + v_tight
            cmd_tight = [ffmpeg_exe, "-y", "-i", str(src)] + v_tight + audio_args + extra_mux + [str(tight_path)]
            rc_t, _ = run_ffmpeg_with_progress(cmd_tight, duration, check_cancel, report_pct, 92, 99)
            if rc_t == 0 and tight_path.is_file() and 0 < tight_path.stat().st_size < actual:
                shutil.copy2(tight_path, dst)

        if dst.is_file() and dst.stat().st_size > target_bytes:
            return "Smallest achievable"
        return ""

    def _video_scale_filter(self, orig_w: int, orig_h: int, max_h: int) -> str:
        if orig_h <= 0 or orig_w <= 0:
            return "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        if orig_h <= max_h:
            # Ensure even dimensions for yuv420p compatibility
            if orig_w % 2 != 0 or orig_h % 2 != 0:
                return "scale=trunc(iw/2)*2:trunc(ih/2)*2"
            return ""
        return f"scale=-2:{max_h}"

    def _clean_ffmpeg_err(self, stderr: str) -> str:
        lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
        return lines[-1][:120] if lines else "FFmpeg encoding error"

    # =========================================================================
    # AUDIO (MP3, M4A, AAC, OGG, FLAC, WAV, WMA)
    # =========================================================================
    def _compress_audio(
        self,
        src: Path,
        dst: Path,
        dst_ext: str,
        target_bytes: Optional[int],
        config: CompressionConfig,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> str:
        ffmpeg_exe = get_ffmpeg_exe()
        if not ffmpeg_exe:
            raise RuntimeError("FFmpeg binary not available for audio compression")

        encoders = get_available_encoders(ffmpeg_exe)
        probe = probe_media(ffmpeg_exe, str(src))
        duration = max(0.2, probe.duration)
        e = dst_ext.lower()

        # Lossless FLAC
        if e == "flac":
            if target_bytes is None:
                cmd = [ffmpeg_exe, "-y", "-i", str(src), "-vn", "-c:a", "flac", "-compression_level", "12", str(dst)]
                rc, err = run_ffmpeg_with_progress(cmd, duration, check_cancel, report_pct, 10, 95)
                if rc != 0:
                    raise RuntimeError(self._clean_ffmpeg_err(err))
                return ""
            # Stepped sample format/rate reduction for FLAC target size
            trials = [
                ["-compression_level", "12"],
                ["-compression_level", "12", "-sample_fmt", "s16"],
                ["-compression_level", "12", "-sample_fmt", "s16", "-ar", "32000"],
                ["-compression_level", "12", "-sample_fmt", "s16", "-ar", "22050", "-ac", "1"],
                ["-compression_level", "12", "-sample_fmt", "s16", "-ar", "12000", "-ac", "1"],
            ]
            smallest = None
            for idx, extra in enumerate(trials):
                cand = dst.parent / f"flac_{idx}.flac"
                rc, _ = run_ffmpeg_with_progress(
                    [ffmpeg_exe, "-y", "-i", str(src), "-vn", "-c:a", "flac"] + extra + [str(cand)],
                    duration, check_cancel, None
                )
                report_pct(15 + int((idx + 1) / len(trials) * 80))
                if rc == 0 and cand.is_file() and cand.stat().st_size > 0:
                    sz = cand.stat().st_size
                    if smallest is None or sz < smallest:
                        smallest = sz
                        shutil.copy2(cand, dst)
                    if sz <= target_bytes:
                        return ""
            return "Smallest achievable"

        # WAV (IMA ADPCM 4-bit inside standard .wav container gives 4:1+ compression)
        if e == "wav":
            if target_bytes is None:
                sr_args = ["-ar", "22050"] if config.best_profile == "maximum" else []
                cmd = [ffmpeg_exe, "-y", "-i", str(src), "-vn", "-c:a", "adpcm_ima_wav"] + sr_args + [str(dst)]
                rc, err = run_ffmpeg_with_progress(cmd, duration, check_cancel, report_pct, 10, 95)
                if rc != 0:
                    raise RuntimeError(self._clean_ffmpeg_err(err))
                return ""

            # ADPCM bitrate ≈ sample_rate * channels * 4.05 bits/sec
            target_bps = (target_bytes * 8.0 * 0.94) / duration
            options = [
                (44100, 2), (32000, 2), (22050, 2), (22050, 1),
                (16000, 1), (11025, 1), (8000, 1)
            ]
            chosen_sr, chosen_ch = 8000, 1
            for sr, ch in options:
                if sr * ch * 4.15 <= target_bps:
                    chosen_sr, chosen_ch = sr, ch
                    break
            cmd = [
                ffmpeg_exe, "-y", "-i", str(src), "-vn",
                "-c:a", "adpcm_ima_wav", "-ar", str(chosen_sr), "-ac", str(chosen_ch),
                str(dst)
            ]
            rc, err = run_ffmpeg_with_progress(cmd, duration, check_cancel, report_pct, 10, 95)
            if rc != 0:
                raise RuntimeError(self._clean_ffmpeg_err(err))
            return "Smallest achievable" if dst.stat().st_size > target_bytes else ""

        # Lossy Audio: MP3, M4A, AAC, OGG, WMA
        codec_map = {
            "mp3": "libmp3lame" if "libmp3lame" in encoders else "mp3",
            "m4a": "aac",
            "aac": "aac",
            "ogg": "libopus" if "libopus" in encoders else ("libvorbis" if "libvorbis" in encoders else "vorbis"),
            "wma": "wmav2",
        }
        acodec = codec_map.get(e, "aac")

        if target_bytes is None:
            kbps_map = {"high_quality": 160, "balanced": 112, "maximum": 64}
            kbps = kbps_map.get(config.best_profile, 112)
        else:
            kbps = max(16, min(320, int((target_bytes * 8.0 * 0.93) / (duration * 1000.0))))

        ch_sr_args: List[str] = []
        if kbps < 40:
            ch_sr_args = ["-ac", "1", "-ar", "22050"]
        elif kbps < 64:
            ch_sr_args = ["-ac", "1"]

        cmd = [
            ffmpeg_exe, "-y", "-i", str(src), "-vn",
            "-c:a", acodec, "-b:a", f"{kbps}k"
        ] + ch_sr_args + [str(dst)]

        rc, err = run_ffmpeg_with_progress(cmd, duration, check_cancel, report_pct, 10, 95)
        if rc != 0:
            raise RuntimeError(self._clean_ffmpeg_err(err))

        if target_bytes is not None and dst.stat().st_size > target_bytes:
            return "Smallest achievable"
        return ""

    # =========================================================================
    # PDF DOCUMENTS (Vector-preserving image optimization + Raster fallback)
    # =========================================================================
    def _compress_pdf(
        self,
        src: Path,
        dst: Path,
        target_bytes: Optional[int],
        config: CompressionConfig,
        tmp_dir: str,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> str:
        if target_bytes is None:
            preset_map = {
                "high_quality": (2000, 80),
                "balanced": (1400, 65),
                "maximum": (950, 45),
            }
            max_dim, jpg_q = preset_map.get(config.best_profile, (1400, 65))
            self._optimize_pdf_embedded_images(src, dst, max_dim=max_dim, jpg_quality=jpg_q, check_cancel=check_cancel)
            report_pct(95)
            return ""

        # Target Size / Percent Mode:
        # Phase 1: Pure lossless stream & garbage cleanup
        lossless_cand = Path(tmp_dir) / "pdf_lossless.pdf"
        self._optimize_pdf_embedded_images(src, lossless_cand, max_dim=None, jpg_quality=95, check_cancel=check_cancel)
        report_pct(20)
        best_path = lossless_cand
        best_sz = lossless_cand.stat().st_size
        if best_sz <= target_bytes:
            shutil.copy2(best_path, dst)
            return ""

        # Phase 2: Embedded image downsampling + JPEG recompression (keeps vector text sharp & selectable!)
        img_tiers = [
            (1800, 75),
            (1300, 62),
            (950, 48),
            (650, 36),
            (420, 24),
        ]
        for idx, (max_dim, q) in enumerate(img_tiers):
            if check_cancel():
                raise CancelledError("Cancelled")
            cand = Path(tmp_dir) / f"pdf_img_{idx}.pdf"
            self._optimize_pdf_embedded_images(src, cand, max_dim=max_dim, jpg_quality=q, check_cancel=check_cancel)
            report_pct(25 + idx * 10)
            if cand.is_file():
                sz = cand.stat().st_size
                if sz < best_sz:
                    best_sz = sz
                    best_path = cand
                if sz <= target_bytes:
                    shutil.copy2(cand, dst)
                    return ""

        # Phase 3: Page rasterization fallback ONLY when embedded-image compression couldn't reach target_bytes
        raster_tiers = [
            (120, 58),
            (96, 45),
            (75, 34),
            (56, 24),
        ]
        for idx, (dpi, q) in enumerate(raster_tiers):
            if check_cancel():
                raise CancelledError("Cancelled")
            cand = Path(tmp_dir) / f"pdf_rast_{idx}.pdf"
            self._rasterize_pdf(src, cand, dpi=dpi, jpg_quality=q, check_cancel=check_cancel)
            report_pct(75 + idx * 5)
            if cand.is_file():
                sz = cand.stat().st_size
                if sz < best_sz:
                    best_sz = sz
                    best_path = cand
                if sz <= target_bytes:
                    shutil.copy2(cand, dst)
                    return ""

        shutil.copy2(best_path, dst)
        return "Smallest achievable" if best_sz > target_bytes else ""

    def _optimize_pdf_embedded_images(
        self,
        src: Path,
        dst: Path,
        max_dim: Optional[int],
        jpg_quality: int,
        check_cancel: Callable[[], bool],
    ) -> None:
        doc = fitz.open(str(src))
        try:
            if doc.is_encrypted:
                raise RuntimeError("Encrypted PDF cannot be compressed without unlocking")

            if max_dim is not None:
                processed_xrefs: Set[int] = set()
                for page in doc:
                    if check_cancel():
                        raise CancelledError("Cancelled")
                    for img_info in page.get_images(full=True):
                        xref = img_info[0]
                        smask = img_info[1]
                        if xref in processed_xrefs or smask > 0:
                            # Skip images with separate soft-mask alpha channels to preserve transparency cleanly
                            continue
                        processed_xrefs.add(xref)
                        try:
                            extracted = doc.extract_image(xref)
                            if not extracted or not extracted.get("image"):
                                continue
                            orig_img_bytes: bytes = extracted["image"]
                            if len(orig_img_bytes) < 8192:
                                continue
                            with Image.open(io.BytesIO(orig_img_bytes)) as pil_im:
                                if "A" in pil_im.getbands() or "transparency" in pil_im.info:
                                    continue
                                work = pil_im
                                if max(work.width, work.height) > max_dim:
                                    scale = max_dim / float(max(work.width, work.height))
                                    work = self._scale_image(work, scale)
                                new_bytes = self._encode_image_bytes(work, "jpg", quality=jpg_quality)
                                if len(new_bytes) < len(orig_img_bytes) * 0.92:
                                    page.replace_image(xref, stream=new_bytes)
                        except Exception:
                            continue

            save_kwargs = dict(
                garbage=4,
                deflate=True,
                deflate_images=True,
                deflate_fonts=True,
                clean=True,
            )
            try:
                doc.save(str(dst), use_objstms=1, **save_kwargs)
            except TypeError:
                doc.save(str(dst), **save_kwargs)
        finally:
            doc.close()

    def _rasterize_pdf(
        self,
        src: Path,
        dst: Path,
        dpi: int,
        jpg_quality: int,
        check_cancel: Callable[[], bool],
    ) -> None:
        src_doc = fitz.open(str(src))
        out_doc = fitz.open()
        try:
            zoom = dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            for page in src_doc:
                if check_cancel():
                    raise CancelledError("Cancelled")
                pix = page.get_pixmap(matrix=mat, alpha=False)
                pil_im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                jpg_bytes = self._encode_image_bytes(pil_im, "jpg", quality=jpg_quality)
                new_page = out_doc.new_page(width=page.rect.width, height=page.rect.height)
                new_page.insert_image(new_page.rect, stream=jpg_bytes)
            out_doc.save(str(dst), garbage=4, deflate=True)
        finally:
            out_doc.close()
            src_doc.close()

    # =========================================================================
    # OFFICE DOCUMENTS (PPTX, DOCX, XLSX)
    # =========================================================================
    def _compress_office(
        self,
        src: Path,
        dst: Path,
        target_bytes: Optional[int],
        config: CompressionConfig,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> str:
        media_prefixes = ("ppt/media/", "word/media/", "xl/media/")
        recompressible_exts = {"jpg", "jpeg", "png", "bmp", "tiff", "tif", "webp"}

        with zipfile.ZipFile(src, "r") as zin:
            infos = zin.infolist()
            entries: List[Tuple[zipfile.ZipInfo, bytes, bool, str]] = []
            for info in infos:
                raw = zin.read(info.filename)
                ext = Path(info.filename).suffix.lower().lstrip(".")
                is_media = (
                    any(info.filename.startswith(p) for p in media_prefixes)
                    and ext in recompressible_exts
                    and len(raw) > 4096
                )
                entries.append((info, raw, is_media, ext))

        report_pct(20)

        # Measure non-media ZIP overhead when maximally deflated
        non_media_buf = io.BytesIO()
        with zipfile.ZipFile(non_media_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as ztest:
            for info, raw, is_media, _ in entries:
                if not is_media:
                    ztest.writestr(info.filename, raw)
        base_zip_bytes = non_media_buf.tell()
        total_media_orig = sum(len(raw) for _, raw, is_media, _ in entries if is_media)

        media_budget: Optional[int] = None
        if target_bytes is not None:
            media_budget = max(1024, target_bytes - base_zip_bytes - 2048)

        total_items = max(1, len(entries))
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zout:
            for idx, (info, raw, is_media, ext) in enumerate(entries):
                if check_cancel():
                    raise CancelledError("Cancelled")
                out_data = raw
                if is_media:
                    try:
                        with Image.open(io.BytesIO(raw)) as im:
                            im.load()
                            if media_budget is not None and total_media_orig > 0:
                                item_target = max(1024, int(media_budget * (len(raw) / total_media_orig)))
                                cand, _ = self._encode_image_to_target(im, ext, item_target, check_cancel, lambda _: None)
                            else:
                                cand = self._encode_image_best(im, ext, config.best_profile)
                            if len(cand) < len(raw):
                                out_data = cand
                    except Exception:
                        out_data = raw

                clean_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                clean_info.compress_type = zipfile.ZIP_DEFLATED
                clean_info.external_attr = info.external_attr
                zout.writestr(clean_info, out_data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
                report_pct(20 + int((idx + 1) / total_items * 75))

        if target_bytes is not None and dst.stat().st_size > target_bytes:
            return "Smallest achievable"
        return ""

    # =========================================================================
    # ARCHIVES & TEXT / DATA
    # =========================================================================
    def _repack_zip(
        self,
        src: Path,
        dst: Path,
        target_bytes: Optional[int],
        config: CompressionConfig,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> str:
        recompressible_imgs = {"jpg", "jpeg", "png", "webp"}
        with zipfile.ZipFile(src, "r") as zin:
            infos = zin.infolist()
            raw_items = [(info, zin.read(info.filename)) for info in infos]

        report_pct(25)
        # Try LZMA and Deflate-9, pick smaller valid archive
        deflate_path = dst.parent / "repack_deflate.zip"
        lzma_path = dst.parent / "repack_lzma.zip"

        total_raw = max(1, sum(len(b) for _, b in raw_items))
        for out_p, method in ((deflate_path, zipfile.ZIP_DEFLATED), (lzma_path, zipfile.ZIP_LZMA)):
            try:
                kwargs = {"compresslevel": 9} if method == zipfile.ZIP_DEFLATED else {}
                with zipfile.ZipFile(out_p, "w", compression=method, **kwargs) as zout:
                    for info, data in raw_items:
                        if check_cancel():
                            raise CancelledError("Cancelled")
                        ext = Path(info.filename).suffix.lower().lstrip(".")
                        # Recompress images inside ZIP when Maximum profile or Target Size requires it
                        if ext in recompressible_imgs and len(data) > 8192 and (
                            target_bytes is not None or config.best_profile == "maximum"
                        ):
                            try:
                                with Image.open(io.BytesIO(data)) as im:
                                    im.load()
                                    if target_bytes is not None:
                                        it_budget = max(2048, int(target_bytes * (len(data) / total_raw)))
                                        cand, _ = self._encode_image_to_target(im, ext, it_budget, check_cancel, lambda _: None)
                                    else:
                                        cand = self._encode_image_best(im, ext, "maximum")
                                    if len(cand) < len(data):
                                        data = cand
                            except Exception:
                                pass
                        zout.writestr(info.filename, data)
            except Exception:
                continue

        candidates = [p for p in (deflate_path, lzma_path) if p.is_file() and p.stat().st_size > 0]
        if not candidates:
            raise RuntimeError("Could not repack ZIP archive")
        best = min(candidates, key=lambda p: p.stat().st_size)
        shutil.copy2(best, dst)
        report_pct(95)
        if target_bytes is not None and dst.stat().st_size > target_bytes:
            return "Smallest achievable"
        return ""

    def _compress_into_zip(
        self,
        src: Path,
        dst_zip: Path,
        check_cancel: Callable[[], bool],
    ) -> None:
        if check_cancel():
            raise CancelledError("Cancelled")
        deflate_p = dst_zip.parent / "wrap_deflate.zip"
        lzma_p = dst_zip.parent / "wrap_lzma.zip"

        with zipfile.ZipFile(deflate_p, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zf.write(src, arcname=src.name)

        try:
            with zipfile.ZipFile(lzma_p, "w", compression=zipfile.ZIP_LZMA) as zf:
                zf.write(src, arcname=src.name)
        except Exception:
            pass

        cands = [p for p in (deflate_p, lzma_p) if p.is_file() and p.stat().st_size > 0]
        best = min(cands, key=lambda p: p.stat().st_size)
        shutil.copy2(best, dst_zip)

    def _compress_text_or_data(
        self,
        src: Path,
        ext: str,
        tmp_dir: Path,
        target_bytes: Optional[int],
        config: CompressionConfig,
        check_cancel: Callable[[], bool],
        report_pct: Callable[[int], None],
    ) -> Tuple[str, Path, str]:
        raw = src.read_bytes()
        minified = raw

        try:
            text = raw.decode("utf-8")
            if ext == "json":
                parsed = json.loads(text)
                minified = json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            elif ext in ("svg", "xml", "html", "htm"):
                cleaned = re.sub(r"<!--[\s\S]*?-->", "", text)
                cleaned = re.sub(r">\s+<", "><", cleaned)
                cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
                minified = cleaned.encode("utf-8")
            else:
                lines = [ln.rstrip() for ln in text.splitlines()]
                minified = "\n".join(lines).encode("utf-8")
        except Exception:
            minified = raw

        report_pct(50)
        in_format_out = tmp_dir / f"candidate.{ext}"
        in_format_out.write_bytes(minified)

        need_zip = (
            config.allow_format_change
            or (target_bytes is not None and len(minified) > target_bytes and config.archive_unsupported)
            or (ext in ("csv", "txt", "md", "log") and len(minified) >= len(raw) * 0.98 and config.archive_unsupported)
        )
        if need_zip:
            zip_out = tmp_dir / "candidate.zip"
            # Compress minified version inside the zip using original filename
            staged = tmp_dir / src.name
            staged.write_bytes(minified if len(minified) < len(raw) else raw)
            self._compress_into_zip(staged, zip_out, check_cancel)
            sz = zip_out.stat().st_size
            note = "Packed as .zip"
            if target_bytes is not None and sz > target_bytes:
                note = "Packed as .zip (smallest achievable)"
            report_pct(95)
            return "zip", zip_out, note

        note = "Smallest achievable" if (target_bytes is not None and len(minified) > target_bytes) else ""
        report_pct(95)
        return ext, in_format_out, note
