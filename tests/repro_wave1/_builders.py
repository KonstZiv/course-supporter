"""Hand-built hostile inputs for the reproduction tests.

Built byte by byte rather than through ``tarfile``/``zipfile`` writers: the
writers would have to hold the hostile header body in memory to produce it,
and some shapes (a member name with a newline) they refuse or rewrite.
"""

from __future__ import annotations

import io
import zipfile
import zlib

_MIB = 1024 * 1024


def _pad(data: bytes) -> bytes:
    return data + b"\0" * (-len(data) % 512)


def _ustar_header(name: bytes, size: int, typeflag: bytes) -> bytes:
    header = bytearray(512)
    header[0 : len(name)] = name
    header[100:108] = b"0000644\0"
    header[108:116] = b"0000000\0"
    header[116:124] = b"0000000\0"
    header[124:136] = b"%011o\0" % size
    header[136:148] = b"%011o\0" % 0
    header[148:156] = b" " * 8
    header[156:157] = typeflag
    header[257:265] = b"ustar  \0"
    header[148:156] = b"%06o\0 " % sum(header)
    return bytes(header)


def tar_gz_with_huge_header(kind: str, body_mib: int) -> bytes:
    """A small ``.tar.gz``: one oversized meta header, then ``a.py``.

    Args:
        kind: ``"gnulong"`` -- a GNU long-name header (type ``L``) whose body
            is ``body_mib`` MiB of ``a``; ``"pax"`` -- a PAX extended header
            (type ``x``) whose body is ``body_mib`` MiB of zeros.
        body_mib: Size of the header body. It compresses ~1000:1, so the
            file is roughly ``body_mib`` KiB.
    """
    if kind == "gnulong":
        meta, chunk = _ustar_header(b"././@LongLink", body_mib * _MIB, b"L"), b"a"
    elif kind == "pax":
        meta, chunk = _ustar_header(b"././@PaxHeader", body_mib * _MIB, b"x"), b"\0"
    else:
        raise ValueError(kind)
    payload = b"print('hi')\n"
    comp = zlib.compressobj(9, zlib.DEFLATED, 31)  # wbits 31 = gzip framing
    parts = [comp.compress(meta)]
    block = chunk * _MIB
    parts.extend(comp.compress(block) for _ in range(body_mib))
    parts.append(comp.compress(_ustar_header(b"a.py", len(payload), b"0")))
    parts.append(comp.compress(_pad(payload)))
    parts.append(comp.compress(b"\0" * 1024))
    parts.append(comp.flush())
    return b"".join(parts)


def zip_of(members: dict[str, bytes]) -> bytes:
    """A stored (uncompressed) zip with exactly these member names."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in members.items():
            # ZipInfo keeps the name verbatim, newlines included.
            zf.writestr(zipfile.ZipInfo(name), data)
    return buf.getvalue()


def stored_gzip(data: bytes) -> bytes:
    """A gzip member at compression level 0: the payload stays readable."""
    comp = zlib.compressobj(0, zlib.DEFLATED, 31)
    return comp.compress(data) + comp.flush()
