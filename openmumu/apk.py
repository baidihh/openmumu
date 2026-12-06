from __future__ import annotations

import struct
import zipfile

RES_XML_TYPE = 0x0003
RES_STRING_POOL_TYPE = 0x0001
RES_XML_START_ELEMENT_TYPE = 0x0102
UTF8_FLAG = 0x100


def _decode_length(data: bytes, offset: int, utf8: bool):
    if utf8:
        first = data[offset]
        if first & 0x80:
            return ((first & 0x7F) << 8) | data[offset + 1], offset + 2
        return first, offset + 1
    first = struct.unpack_from("<H", data, offset)[0]
    if first & 0x8000:
        second = struct.unpack_from("<H", data, offset + 2)[0]
        return ((first & 0x7FFF) << 16) | second, offset + 4
    return first, offset + 2


def _parse_string_pool(data: bytes, start: int):
    header_size = struct.unpack_from("<H", data, start + 2)[0]
    size = struct.unpack_from("<I", data, start + 4)[0]
    string_count = struct.unpack_from("<I", data, start + 8)[0]
    flags = struct.unpack_from("<I", data, start + 16)[0]
    strings_start = struct.unpack_from("<I", data, start + 20)[0]
    offsets = [
        struct.unpack_from("<I", data, start + header_size + 4 * i)[0]
        for i in range(string_count)
    ]
    utf8 = bool(flags & UTF8_FLAG)
    strings = []
    for rel in offsets:
        pos = start + strings_start + rel
        length, pos = _decode_length(data, pos, utf8)
        if utf8:
            _, pos = _decode_length(data, pos, utf8)
            raw = data[pos : pos + length]
            strings.append(raw.decode("utf-8", "replace"))
        else:
            raw = data[pos : pos + length * 2]
            strings.append(raw.decode("utf-16-le", "replace"))
    return strings, size


def package_name(apk_path: str) -> str | None:
    try:
        with zipfile.ZipFile(apk_path) as archive:
            data = archive.read("AndroidManifest.xml")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    if len(data) < 8:
        return None
    chunk_type = struct.unpack_from("<H", data, 0)[0]
    if chunk_type != RES_XML_TYPE:
        return None

    strings: list[str] = []
    offset = 8
    total = len(data)
    while offset + 8 <= total:
        ctype, header_size, size = struct.unpack_from("<HHI", data, offset)
        if size < 8 or offset + size > total:
            break
        if ctype == RES_STRING_POOL_TYPE:
            strings, _ = _parse_string_pool(data, offset)
        elif ctype == RES_XML_START_ELEMENT_TYPE:
            ext = offset + 16
            name_index = struct.unpack_from("<I", data, ext + 4)[0]
            attr_start = struct.unpack_from("<H", data, ext + 8)[0]
            attr_size = struct.unpack_from("<H", data, ext + 10)[0]
            attr_count = struct.unpack_from("<H", data, ext + 12)[0]
            element = strings[name_index] if name_index < len(strings) else ""
            attrs_at = ext + attr_start
            for i in range(attr_count):
                base = attrs_at + i * attr_size
                if base + 20 > offset + size:
                    break
                _, attr_name_index, raw_index = struct.unpack_from("<III", data, base)
                attr_name = (
                    strings[attr_name_index]
                    if attr_name_index < len(strings)
                    else ""
                )
                if element == "manifest" and attr_name == "package":
                    if raw_index != 0xFFFFFFFF and raw_index < len(strings):
                        return strings[raw_index]
                    td_type = data[base + 15]
                    td_data = struct.unpack_from("<I", data, base + 16)[0]
                    if td_type == 0x03 and td_data < len(strings):
                        return strings[td_data]
        offset += size
    return None
