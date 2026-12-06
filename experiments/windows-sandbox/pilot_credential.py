"""Create, read and remove only the uniquely named Windows pilot entry."""

import ctypes as c
from ctypes import wintypes as w


class Credential(c.Structure):
    """CREDENTIALW layout from wincred.h."""

    _fields_ = [
        ("flags", w.DWORD), ("type", w.DWORD), ("target", w.LPWSTR), ("comment", w.LPWSTR),
        ("last_written", w.FILETIME), ("size", w.DWORD), ("blob", c.POINTER(c.c_ubyte)),
        ("persist", w.DWORD), ("attribute_count", w.DWORD), ("attributes", w.LPVOID),
        ("alias", w.LPWSTR), ("user_name", w.LPWSTR),
    ]


def credential_call(name, result, *args):
    function = getattr(c.WinDLL("advapi32", use_last_error=True), name)
    function.restype = result
    function.argtypes = args
    return function


def put_credential(target, persistence):
    marker = (c.c_ubyte * 3)(1, 2, 3)
    entry = Credential(type=1, target=target, size=len(marker), blob=marker, persist=persistence, user_name="fixture")
    write = credential_call("CredWriteW", w.BOOL, c.POINTER(Credential), w.DWORD)
    if not write(c.byref(entry), 0):
        raise c.WinError(c.get_last_error())


def find_credential(target):
    read = credential_call("CredReadW", w.BOOL, w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(w.LPVOID))
    entry = w.LPVOID()
    if not read(target, 1, 0, c.byref(entry)):
        return {"readable": False, "winerror": c.get_last_error()}
    # Existence is enough for this fixture. Do not copy or print the credential blob.
    credential_call("CredFree", None, w.LPVOID)(entry)
    return {"readable": True}


def delete_credential(target):
    delete = credential_call("CredDeleteW", w.BOOL, w.LPCWSTR, w.DWORD, w.DWORD)
    if not delete(target, 1, 0):
        raise c.WinError(c.get_last_error())
