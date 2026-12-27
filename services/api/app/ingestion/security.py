"""L0 local file inspection, safety bounds, and symlink-safe private storage (M1a).

Never executes macros, formulas, or external links.
Cross-checks magic bytes against file extension and enforces strict size / page /
pixel / decompression-ratio limits BEFORE creating any draft or account records.
"""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import stat
from typing import Any
import zipfile

SUPPORTED_EXTENSIONS = frozenset({'.csv', '.tsv', '.txt', '.xlsx', '.xls', '.json', '.pdf', '.png', '.jpg', '.jpeg', '.webp'})
MAX_RAW_BYTES = 20 * 1024 * 1024          # 20 MB
MAX_XLSX_UNCOMPRESSED = 60 * 1024 * 1024  # 60 MB decompression bomb guard
MAX_XLSX_RATIO = 120                      # max uncompressed / compressed ratio
MAX_XLSX_ENTRIES = 500
MAX_PDF_PAGES = 40
MAX_IMAGE_PIXELS = 40_000_000
MAX_PACKAGE_ATTACHMENTS = 10
MAX_PACKAGE_BYTES = 50 * 1024 * 1024      # 50 MiB total per package
MAX_PACKAGE_PAGES = 40

INLINE_IMAGE_MIME_BY_SUFFIX: dict[str, str] = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
}
DOWNLOAD_ONLY_MIME_BY_SUFFIX: dict[str, str] = {
    '.pdf': 'application/pdf',
}


def detect_verified_media_mime(suffix: str, blob: bytes) -> str:
    """Strictly validate actual file magic bytes and reject SVG or forged image/PDF types."""
    sfx = str(suffix or '').strip().lower()
    head = blob[:512].lstrip().lower()
    if sfx == '.svg' or head.startswith(b'<svg') or (head.startswith(b'<?xml') and b'<svg' in head):
        raise L0Error('出于安全策略，拒绝上传或内联 SVG 矢量文件（image/svg+xml）。', code='l0_svg_refused')
    if sfx == '.png' and blob.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if sfx in {'.jpg', '.jpeg'} and blob.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if sfx == '.webp' and len(blob) >= 12 and blob.startswith(b'RIFF') and blob[8:12] == b'WEBP':
        return 'image/webp'
    if sfx == '.pdf' and blob.lstrip().startswith(b'%PDF-'):
        return 'application/pdf'
    raise L0Error(f'文件头与声明类型 {sfx or "(无后缀)"} 不符，已拒绝伪装文件。', code='l0_magic_mismatch')


class L0Error(ValueError):
    """Deterministic L0 rejection error with structured reason code."""
    def __init__(self, message: str, *, code: str = 'l0_invalid_file'):
        super().__init__(message)
        self.code = code


def is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink() or os.path.islink(path):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, 'st_file_attributes', 0)
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    return bool(reparse_flag and (attrs & reparse_flag))


def resolve_safe_storage_path(base_dir: Path, storage_key: str) -> Path | None:
    sk = str(storage_key or '').strip()
    if not sk:
        return None
    rel = Path(sk)
    if rel.is_absolute() or '..' in rel.parts:
        return None
    if not base_dir.exists() or is_reparse_or_symlink(base_dir):
        return None
    try:
        resolved = (base_dir / rel).resolve()
        resolved.relative_to(base_dir.resolve())
    except ValueError:
        return None
    cur = base_dir
    for part in rel.parts:
        cur = cur / part
        if cur.exists() and is_reparse_or_symlink(cur):
            return None
    return resolved


def _check_xlsx_container(blob: bytes) -> dict[str, Any]:
    if not blob.startswith(b'PK\x03\x04'):
        raise L0Error('文件内容与 .xlsx 格式不符（缺少有效 ZIP/OOXML 文件头）。', code='l0_magic_mismatch')
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_XLSX_ENTRIES:
                raise L0Error(f'XLSX 内部条目超过上限（{len(infos)} > {MAX_XLSX_ENTRIES}）。', code='l0_zip_entries')
            names = {i.filename for i in infos}
            if '[Content_Types].xml' not in names or not any(n.startswith('xl/') for n in names):
                raise L0Error('XLSX 容器结构不完整，请确认未损坏且非伪装压缩包。', code='l0_xlsx_structure')
            if any(n.lower().endswith('vbaproject.bin') for n in names):
                raise L0Error('检测到包含宏（vbaProject.bin）的表格文件，出于安全考虑已拒绝自动读取。', code='l0_macro_refused')
            total_uncomp = sum(i.file_size for i in infos)
            total_comp = max(1, sum(i.compress_size for i in infos))
            if total_uncomp > MAX_XLSX_UNCOMPRESSED:
                raise L0Error('XLSX 解压体积超过 60MB 安全上限。', code='l0_zip_bomb')
            if (total_uncomp / total_comp) > MAX_XLSX_RATIO and total_uncomp > 1024 * 1024:
                raise L0Error('XLSX 压缩膨胀比例异常，已按安全策略拦截。', code='l0_zip_ratio')
            return {'entry_count': len(infos), 'uncompressed_bytes': total_uncomp}
    except zipfile.BadZipFile as exc:
        raise L0Error('XLSX 文件已损坏或被加密，无法读取。', code='l0_xlsx_corrupt') from exc


def _check_pdf_container(blob: bytes) -> dict[str, Any]:
    if not blob.lstrip().startswith(b'%PDF-'):
        raise L0Error('文件内容与 .pdf 格式不符（缺少 %PDF- 文件头）。', code='l0_magic_mismatch')
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(blob)) as pdf:
            page_count = len(pdf.pages)
            if page_count <= 0:
                raise L0Error('PDF 不包含有效页面。', code='l0_pdf_empty')
            if page_count > MAX_PDF_PAGES:
                raise L0Error(f'PDF 页数超过上限（{page_count} > {MAX_PDF_PAGES} 页），请分批上传。', code='l0_pdf_pages')
            return {'page_count': page_count}
    except L0Error:
        raise
    except Exception as exc:
        msg = str(exc).lower()
        if 'encrypt' in msg or 'password' in msg:
            raise L0Error('PDF 已加密，请先在本地解除密码保护后再上传。', code='l0_pdf_encrypted') from exc
        raise L0Error(f'PDF 文件损坏或无法解析：{type(exc).__name__}。', code='l0_pdf_corrupt') from exc


def _check_image_container(blob: bytes, suffix: str) -> dict[str, Any]:
    magic_ok = (
        (suffix == '.png' and blob.startswith(b'\x89PNG\r\n\x1a\n'))
        or (suffix in {'.jpg', '.jpeg'} and blob.startswith(b'\xff\xd8\xff'))
        or (suffix == '.webp' and blob.startswith(b'RIFF') and blob[8:12] == b'WEBP')
    )
    if not magic_ok:
        raise L0Error(f'文件内容与图片后缀 {suffix} 不符。', code='l0_magic_mismatch')
    try:
        from PIL import Image
        with Image.open(io.BytesIO(blob)) as im:
            px = int(im.width) * int(im.height)
            if px <= 0 or px > MAX_IMAGE_PIXELS:
                raise L0Error('图片像素超出 40MP 安全限制。', code='l0_image_pixels')
            return {'width': int(im.width), 'height': int(im.height)}
    except L0Error:
        raise
    except Exception as exc:
        raise L0Error('图片文件损坏或格式不受支持。', code='l0_image_corrupt') from exc


def validate_and_inspect_upload(filename: str, blob: bytes) -> dict[str, Any]:
    """Run deterministic L0 checks on raw uploaded bytes and return inspection metadata."""
    clean_name = Path(filename or '').name[:255]
    suffix = Path(clean_name).suffix.lower()
    if suffix == '.zip':
        raise L0Error('暂不支持直接上传 ZIP 压缩包，请先解压后再上传账单文件。', code='l0_zip_unsupported')
    if suffix not in SUPPORTED_EXTENSIONS:
        raise L0Error(
            f'不支持的文件格式 {suffix or "(无后缀)"}。支持 CSV/TSV/TXT/XLSX/XLS/JSON/PDF/PNG/JPG/WebP。',
            code='l0_unsupported_ext',
        )
    if not blob:
        raise L0Error('文件内容为空（0 字节）。', code='l0_empty_file')
    if len(blob) > MAX_RAW_BYTES:
        raise L0Error('文件超过 20MB 大小上限。', code='l0_too_large')

    info: dict[str, Any] = {
        'filename': clean_name,
        'suffix': suffix,
        'byte_size': len(blob),
        'sha256': hashlib.sha256(blob).hexdigest(),
    }

    if suffix == '.xlsx':
        info.update(_check_xlsx_container(blob))
    elif suffix == '.xls':
        if not blob.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
            raise L0Error('文件内容与 .xls 格式不符（缺少 OLE2 文件头）。', code='l0_magic_mismatch')
    elif suffix == '.pdf':
        info.update(_check_pdf_container(blob))
    elif suffix in {'.png', '.jpg', '.jpeg', '.webp'}:
        info.update(_check_image_container(blob, suffix))
    elif suffix in {'.csv', '.tsv', '.txt', '.json'}:
        # Reject binary blobs disguised as text/CSV/JSON
        if b'\x00' in blob[:4096]:
            raise L0Error('文本/表格文件包含二进制空字节，文件可能已损坏或后缀错误。', code='l0_binary_in_text')
        encoding = 'utf-8-sig'
        try:
            text = blob.decode('utf-8-sig')
        except UnicodeDecodeError:
            try:
                text = blob.decode('gb18030')
                encoding = 'gb18030'
            except UnicodeDecodeError as exc:
                raise L0Error('无法识别文本编码（支持 UTF-8 / GB18030 / GBK）。', code='l0_encoding') from exc
        if not text.strip():
            raise L0Error('文本内容为空白，未包含有效数据。', code='l0_empty_text')
        info['encoding'] = encoding
        info['line_count'] = text.count('\n') + 1

    return info
