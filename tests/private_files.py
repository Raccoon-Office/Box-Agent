"""Private bootstrap fixtures for native filesystem permission checks."""

import ctypes
import json
import os
import struct

from box_agent.desktop_memory import windows_files as module


def native_fixture(tmp_path, body=b'{"synthetic":true}'):
    """Create only owned Windows test files with explicit owner/protected DACL at creation."""
    api = module.WindowsFileAPI()
    user = api.user_sid()
    user_text = "S-1-" + str(int.from_bytes(user[2:8], "big")) + "".join(
        "-" + str(value) for value in struct.unpack("<" + "I" * user[1], user[8:]))
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.restype = ctypes.c_int32
    convert.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    create_directory = kernel.CreateDirectoryW
    create_directory.restype = ctypes.c_int32
    create_directory.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
    write = kernel.WriteFile
    write.restype = ctypes.c_int32
    write.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    set_security = security.SetFileSecurityW
    set_security.restype = ctypes.c_int32
    set_security.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p]

    class Attributes(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("descriptor", ctypes.c_void_p), ("inherit", ctypes.c_int32)]

    descriptor = ctypes.c_void_p()
    sddl = f"O:{user_text}D:P(A;OICI;FA;;;{user_text})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    assert convert(sddl, 1, ctypes.byref(descriptor), None)
    directory = tmp_path / "private-unicode-用户"
    filename = directory / "bootstrap.json"
    try:
        attributes = Attributes(ctypes.sizeof(Attributes), descriptor.value, 0)
        assert create_directory(str(directory), ctypes.byref(attributes))
        handle = api._create(str(filename), 0x40000000, 1, ctypes.byref(attributes), 1, 0x80, None)
        assert handle not in {None, 0, ctypes.c_void_p(-1).value}
        try:
            data, used = ctypes.create_string_buffer(body), ctypes.c_uint32()
            assert write(handle, data, len(body), ctypes.byref(used), None)
            assert used.value == len(body)
        finally:
            api.close(handle)
    finally:
        api._free(descriptor)

    def grant_world(target):
        descriptor = ctypes.c_void_p()
        assert convert(f"O:{user_text}D:P(A;;FA;;;{user_text})(A;;FR;;;WD)", 1, ctypes.byref(descriptor), None)
        try:
            assert set_security(str(target), 0x80000004, descriptor)
        finally:
            api._free(descriptor)

    return filename, api, grant_world


def private_bootstrap(tmp_path, bootstrap):
    body = json.dumps(bootstrap).encode("utf-8")
    if os.name == "nt":
        return native_fixture(tmp_path, body)[0]
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "bootstrap.json"
    path.write_bytes(body)
    path.chmod(0o600)
    return path
