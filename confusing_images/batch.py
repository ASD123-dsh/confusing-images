"""文件夹批量处理：递归扫描、保留层级、无覆盖编号和逐文件错误隔离。"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import ctypes
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import stat
import threading
import time
from typing import Callable

from PIL import Image

from .core import RESTORE_NOTE, RESTORE_STATUS, is_image_candidate, load_image, process_compatible, restore_selected_image, save_png, scramble_image
from .errors import ImageToolError

OUTPUT_FOLDER = "confusing_images"
_MIB = 1024 * 1024
_VIDEO_SUFFIXES = frozenset((
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".avi", ".mkv", ".webm", ".mpg", ".mpeg",
    ".mpe", ".m2v", ".ts", ".mts", ".m2ts", ".vob", ".wmv", ".asf", ".flv", ".rm", ".rmvb",
))


def _video_header(path: Path) -> bool:
    """仅探测常用视频后缀的短文件头，保留被改成视频后缀的真实图片。"""
    if path.suffix.lower() not in _VIDEO_SUFFIXES:
        return False
    with path.open("rb", buffering=0) as stream:
        header = stream.read(400)
    if header[4:8] == b"ftyp":
        # AVIF/HEIF 也用 ISO 媒体容器，图片品牌必须交给图片解码器识别。
        brands = header[8:min(len(header), int.from_bytes(header[:4], "big"))]
        if any(brand in brands for brand in (b"avif", b"avis", b"heic", b"heif", b"mif1", b"heix")):
            return False
        return header[8:12] in (b"isom", b"iso2", b"mp41", b"mp42", b"qt  ", b"avc1", b"M4V ") or header[8:11] == b"3gp"
    if header.startswith(b"RIFF"):
        return header[8:12] == b"AVI "
    if header.startswith((b"\x1a\x45\xdf\xa3", b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3",
                          b"\x30\x26\xb2\x75\x8e\x66\xcf\x11", b"FLV\x01", b".RMF")):
        return True
    return path.suffix.lower() in (".ts", ".mts", ".m2ts") and (
        header[:377:188] == b"GGG" or header[4:389:192] == b"GGG"
    )


def worker_limit() -> int:
    """自动模式限制同时打开的文件数，实际解码并发还受图片内存预算约束。"""
    return min(8, os.cpu_count() or 1)


class _MemoryStatus(ctypes.Structure):
    """对应 Windows MEMORYSTATUSEX，所有内存容量均为字节。"""

    _fields_ = [
        ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
        ("page_total", ctypes.c_uint64), ("page_available", ctypes.c_uint64),
        ("virtual_total", ctypes.c_uint64), ("virtual_available", ctypes.c_uint64),
        ("extended", ctypes.c_uint64),
    ]


def _available_memory() -> int:
    """查询实时可用物理内存，查询失败时以保守值安排并发。"""
    if os.name == "nt":
        status = _MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.available
    return 1024 * _MIB


class _DecodeBudget:
    """解码前按像素量预约工作内存，写盘后释放；超预算单图可独占处理。"""

    def __init__(self) -> None:
        """每批独立统计任务占用，避免因大量大图同时展开而频繁换页。"""
        self._condition = threading.Condition()
        self._reserved = 0

    def acquire(self, width: int, height: int) -> int:
        """为原图、输出、临时数组和补边留量，至少允许一张图推进。"""
        padded_pixels = ((width + 31) // 32 * 32) * ((height + 31) // 32 * 32)
        estimate = 12 * _MIB + padded_pixels * 40
        with self._condition:
            while self._reserved and self._reserved + estimate > _available_memory() // 2:
                self._condition.wait()
            self._reserved += estimate
        return estimate

    def release(self, amount: int) -> None:
        """成功、失败和解码异常都归还额度并唤醒等待任务。"""
        with self._condition:
            self._reserved -= amount
            self._condition.notify_all()


def format_duration(seconds: float) -> str:
    """把预计剩余时间转成分钟或小时，避免长批次只显示秒数。"""
    if 0 < seconds < 1:
        return "不足 1 秒"
    minutes, seconds = divmod(math.ceil(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {seconds} 秒"
    return f"{seconds} 秒"


@dataclass(frozen=True)
class BatchPlan:
    """保存扫描快照；图片路径相对于所选根目录，不包含输出子树。"""

    source_directory: Path
    output_directory: Path
    files: tuple[Path, ...]
    scan_errors: tuple[str, ...] = ()
    linked_entries_skipped: int = 0
    videos_skipped: int = 0


@dataclass
class BatchResult:
    """保存批量统计和路径映射，不记录用户口令，不生成额外日志文件。"""

    source_directory: Path
    output_directory: Path
    total: int
    outputs: list[tuple[Path, Path]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    scan_errors: tuple[str, ...] = ()
    linked_entries_skipped: int = 0
    cancelled: bool = False
    unverified_outputs: list[tuple[Path, Path]] = field(default_factory=list)
    unverified_notes: list[str] = field(default_factory=list)
    videos_skipped: int = 0
    elapsed: float = 0.0

    @property
    def average_speed(self) -> float:
        """按已完成尝试计算平均吞吐量，未完成时避免除零。"""
        return self.completed / self.elapsed if self.elapsed > 0 else 0.0

    @property
    def unverified(self) -> int:
        """返回已保存但无法验证正确性的手动尝试数量。"""
        return len(self.unverified_outputs)

    @property
    def succeeded(self) -> int:
        """返回已成功写入磁盘的图片数量。"""
        return len(self.outputs)

    @property
    def failed(self) -> int:
        """返回处理或保存失败的图片数量。"""
        return len(self.errors)

    @property
    def completed(self) -> int:
        """返回已经完成尝试的数量，不把尚未处理的图片计为失败。"""
        return self.succeeded + self.failed


def _is_linklike(path: Path) -> bool:
    """识别符号链接和 Windows 目录联接，防止递归循环或越出所选目录。"""
    try:
        information = path.lstat()
    except FileNotFoundError:
        return False
    attributes = getattr(information, "st_file_attributes", 0)
    return stat.S_ISLNK(information.st_mode) or bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _report(progress: Callable | None, value: float, text: str) -> None:
    """报告批量总进度，回调不要求任何图形界面对象。"""
    if progress is not None:
        progress(value, text)


def collect_images(directory: str | Path, progress: Callable | None = None) -> BatchPlan:
    """只读扫描目录，排除根输出目录和链接，不在扫描阶段创建文件夹。"""
    root = Path(directory).resolve()
    if not root.is_dir():
        raise ImageToolError("所选路径不是可读取的文件夹。")
    output = root / OUTPUT_FOLDER
    files = []
    errors = []
    linked = 0
    videos = 0
    last_update = time.monotonic()

    def scan_error(error: OSError) -> None:
        """记录无法扫描的目录，避免悄悄丢掉该子树。"""
        errors.append(f"{error.filename or root}：{error.strerror or error}")

    for parent, directories, filenames in os.walk(root, topdown=True, followlinks=False, onerror=scan_error):
        current = Path(parent)
        retained = []
        for name in directories:
            child = current / name
            if child == output:
                continue
            try:
                if _is_linklike(child):
                    linked += 1
                    continue
            except OSError as error:
                scan_error(error)
                continue
            retained.append(name)
        directories[:] = sorted(retained, key=str.casefold)
        for name in filenames:
            now = time.monotonic()
            if now - last_update >= 0.2:
                _report(progress, 0.0, f"正在扫描 · 发现 {len(files):,} 张图片 · 跳过 {videos:,} 个视频")
                last_update = now
            path = current / name
            try:
                if _is_linklike(path):
                    linked += 1
                    continue
                # 修复视频逐个走完整图片探测及 MPEG 被误计为损坏图片的问题。
                if _video_header(path):
                    videos += 1
                    continue
                if not is_image_candidate(path):
                    if path.suffix.lower() in _VIDEO_SUFFIXES:
                        videos += 1
                    continue
            except OSError as error:
                scan_error(error)
                continue
            files.append(path.relative_to(root))
    _report(progress, 0.0, f"扫描完成 · 发现 {len(files):,} 张图片 · 跳过 {videos:,} 个视频")
    files.sort(key=lambda path: (str(path).casefold(), str(path)))
    return BatchPlan(root, output, tuple(files), tuple(errors), linked, videos)


def _safe_directory(path: Path) -> None:
    """创建单层输出目录，拒绝已有文件、符号链接或 Windows 重解析点。"""
    if os.path.lexists(path) and (_is_linklike(path) or not path.is_dir()):
        raise ImageToolError(f"输出目录被文件或链接占用，未写入：{path}")
    path.mkdir(exist_ok=True)
    if _is_linklike(path) or not path.is_dir():
        raise ImageToolError(f"输出目录发生变化，未写入：{path}")


def _output_parent(output: Path, relative: Path) -> Path:
    """按原图相对层级创建安全的输出子目录。"""
    _safe_directory(output)
    current = output
    for part in relative.parent.parts:
        if part in ("", ".", ".."):
            raise ImageToolError("图片相对路径无效。")
        current = current / part
        _safe_directory(current)
    return current


def _source_path(root: Path, output: Path, relative: Path) -> Path:
    """处理前再次检查扫描快照，拒绝绝对路径、上级路径及后来替换的链接。"""
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ImageToolError("图片相对路径无效。")
    source = root
    for part in relative.parts:
        source = source / part
        if source == output or _is_linklike(source):
            raise ImageToolError("输入路径位于输出目录或已变为链接，已拒绝处理。")
    try:
        source.resolve().relative_to(root)
    except ValueError as error:
        raise ImageToolError("输入路径已越出所选目录。") from error
    return source


def _save_numbered(image: Image.Image, parent: Path, stem: str, fast_png: bool) -> Path:
    """自动编号并禁止覆盖，发生并发重名时重新选择下一个编号。"""
    number = 1
    while True:
        name = stem + ".png" if number == 1 else f"{stem}_{number}.png"
        output = parent / name
        if not os.path.lexists(output):
            try:
                return save_png(image, output, overwrite=False, fast=fast_png)
            except FileExistsError:
                # 修复检查后被其他进程创建同名文件时仍可能覆盖的问题。
                pass
        number += 1


def _process_one(
    root: Path,
    output: Path,
    relative: Path,
    password: str,
    algorithm: str,
    strength: int,
    inverse: bool,
    compatible: bool,
    budget: _DecodeBudget,
    fast_png: bool,
) -> tuple[str, Path | None, Path | None, bool, str]:
    """处理并保存单张图片，返回（状态、相对输入、相对输出、是否未校验、说明）。"""
    image = None
    transformed = None

    reserved = 0

    def reserve(width: int, height: int) -> None:
        """在打开图片头后、分配像素内存前取得本任务额度。"""
        nonlocal reserved
        reserved = budget.acquire(width, height)

    try:
        source = _source_path(root, output, relative)
        image = load_image(source, before_decode=reserve)
        if inverse:
            transformed = restore_selected_image(image, password, algorithm=algorithm, manual=compatible)
        elif compatible:
            transformed = process_compatible(image, password, algorithm, False)
        else:
            transformed = scramble_image(image, password, strength, algorithm=algorithm)
        parent = _output_parent(output, relative)
        _safe_directory(output)
        saved = _save_numbered(transformed, parent, relative.stem, fast_png)
        unverified = transformed.info.get(RESTORE_STATUS) == "unverified"
        note = transformed.info.get(RESTORE_NOTE, "结果未校验") if unverified else ""
        return ("saved", relative, saved.relative_to(output), unverified, note)
    except MemoryError:
        return ("error", relative, None, False, "可用内存不足。")
    except Exception as error:
        return ("error", relative, None, False, str(error))
    finally:
        try:
            if transformed is not None:
                transformed.close()
            if image is not None:
                image.close()
        finally:
            if reserved:
                budget.release(reserved)


def _batch_progress(result: BatchResult, stopping: bool) -> str:
    """用本批从开始到当前的平均速度估算剩余时间，停止后不再估计。"""
    text = (f"已处理 {result.completed}/{result.total} · 已保存 {result.succeeded}"
            f"（未校验 {result.unverified}）· 失败 {result.failed} · {result.average_speed:.2f} 张/秒")
    if not stopping and result.completed < result.total and result.average_speed:
        text += " · 预计剩余 " + format_duration((result.total - result.completed) / result.average_speed)
    return text


def run_batch(
    plan: BatchPlan,
    password: str = "",
    *,
    algorithm: str = "tomato",
    strength: int = 2,
    inverse: bool = False,
    compatible: bool = False,
    progress: Callable | None = None,
    cancel_event: threading.Event | None = None,
    workers: int | None = None,
    fast_png: bool = True,
) -> BatchResult:
    """多线程逐张处理并自动保存，严格还原和手动尝试分别记录，失败继续。"""
    root = plan.source_directory.resolve()
    output = root / OUTPUT_FOLDER
    if not root.is_dir() or plan.output_directory != output:
        raise ImageToolError("批量目录配置无效，请重新选择文件夹。")
    if not isinstance(password, str) or len(password.encode("utf-8")) > 1024:
        raise ImageToolError("口令必须是 UTF-8 编码后不超过 1024 字节的字符串。")
    result = BatchResult(
        root, output, len(plan.files), scan_errors=plan.scan_errors,
        linked_entries_skipped=plan.linked_entries_skipped, videos_skipped=plan.videos_skipped,
    )
    if not plan.files:
        return result
    if cancel_event is not None and cancel_event.is_set():
        result.cancelled = True
        return result
    _safe_directory(output)
    thread_count = workers if workers is not None else worker_limit()
    budget = _DecodeBudget()
    # Windows 上短批次可能在同一个系统时钟刻度内结束，使用高精度计时避免误报零速度。
    started = time.perf_counter()
    submitted = 0
    with ThreadPoolExecutor(max_workers=thread_count, thread_name_prefix="image-batch") as executor:
        futures = set()
        while futures or submitted < result.total:
            # 停止后仅收集已经提交的任务，包括正在等待内存额度的图片。
            while len(futures) < thread_count and submitted < result.total:
                if cancel_event is not None and cancel_event.is_set():
                    result.cancelled = True
                    break
                relative = plan.files[submitted]
                futures.add(executor.submit(
                    _process_one, root, output, relative, password, algorithm, strength,
                    inverse, compatible, budget, fast_png,
                ))
                submitted += 1
            if not futures:
                break
            finished, futures = wait(futures, return_when=FIRST_COMPLETED)
            for future in finished:
                status, relative, saved_path, unverified, note = future.result()
                if status == "saved":
                    pair = (relative, saved_path)
                    result.outputs.append(pair)
                    if unverified:
                        result.unverified_outputs.append(pair)
                        result.unverified_notes.append(f"{relative}：{note}")
                else:
                    result.errors.append(f"{relative}：{note}")
                result.elapsed = time.perf_counter() - started
                stopping = cancel_event is not None and cancel_event.is_set()
                _report(progress, result.completed / result.total, _batch_progress(result, stopping))
    return result
