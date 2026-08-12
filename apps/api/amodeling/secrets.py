from __future__ import annotations

import base64
import ctypes
import os
from ctypes import wintypes
from pathlib import Path

from cryptography.fernet import Fernet

from .config import settings


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> tuple[DATA_BLOB, ctypes.Array[ctypes.c_char]]:
    buffer = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _dpapi_protect(value: bytes) -> bytes:
    source, source_buffer = _blob(value)
    target = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptProtectData(ctypes.byref(source), "MAS", None, None, None, 0, ctypes.byref(target)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(target.pbData)
        del source_buffer


def _dpapi_unprotect(value: bytes) -> bytes:
    source, source_buffer = _blob(value)
    target = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(target.pbData)
        del source_buffer


def _fallback_fernet() -> Fernet:
    key_path = Path(settings.data_dir) / ".secret-key"
    if not key_path.exists():
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(Fernet.generate_key())
    return Fernet(key_path.read_bytes())


def encrypt_secret(value: str) -> str:
    if not value:
        return ""
    raw = value.encode("utf-8")
    if os.name == "nt":
        protected = _dpapi_protect(raw)
        return "dpapi:" + base64.b64encode(protected).decode("ascii")
    return "fernet:" + _fallback_fernet().encrypt(raw).decode("ascii")


def decrypt_secret(value: str) -> str:
    if not value:
        return ""
    if value.startswith("dpapi:"):
        return _dpapi_unprotect(base64.b64decode(value[6:])).decode("utf-8")
    if value.startswith("fernet:"):
        return _fallback_fernet().decrypt(value[7:].encode("ascii")).decode("utf-8")
    raise ValueError("未知密钥格式")

