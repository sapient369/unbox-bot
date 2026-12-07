from struct import pack, unpack


IDENTITY_MATRIX = (65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824)


def boxes(stream, start, end):
    """Yield bounded ISO BMFF box payload ranges without reading media data."""
    for _ in range(1024):
        if start + 8 > end:
            return
        stream.seek(start)
        size, kind = unpack(">I4s", stream.read(8))
        header = 8
        if size == 1:
            if start + 16 > end:
                return
            size, = unpack(">Q", stream.read(8))
            header = 16
        elif size == 0:
            size = end - start
        if not header <= size <= end - start:
            return
        yield kind, (start + header, start + size)
        start += size


def _read(stream, bounds, size, offset=0):
    start, end = bounds
    if start + offset + size > end:
        return b""
    stream.seek(start + offset)
    return stream.read(size)


def _descriptor_body(data, offset, tag):
    if data[offset:offset + 1] != tag:
        return None
    for index in range(offset + 1, min(offset + 5, len(data))):
        if data[index] < 128:
            return index + 1
    return None


def _aac(stream, sample):
    if _read(stream, sample, 2, 8) != b"\0\0":
        return False
    children = dict(boxes(stream, sample[0] + 28, sample[1]))
    esds = children.get(b"esds", (0, 0))
    data = _read(stream, esds, min(128, esds[1] - esds[0]))
    # Only accept the usual ES descriptor without optional URL or dependency fields.
    stream_descriptor = _descriptor_body(data, 4, b"\x03")
    if stream_descriptor is None or data[stream_descriptor + 2:stream_descriptor + 3] != b"\0":
        return False
    decoder = _descriptor_body(data, stream_descriptor + 3, b"\x04")
    return decoder is not None and data[decoder:decoder + 1] in (b"\x40", b"\x66", b"\x67", b"\x68")


def _visual_dimensions(stream, track, sample):
    track_version = _read(stream, track, 1)
    matrix_offset = {b"\0": 40, b"\x01": 52}.get(track_version)
    if matrix_offset is None:
        return {}, False
    geometry = _read(stream, track, 44, matrix_offset)
    pixels = _read(stream, sample, 4, 24)
    if not geometry or not pixels:
        return {}, False
    *matrix, display_width, display_height = unpack(">9i2I", geometry)
    width, height = unpack(">2H", pixels)
    if tuple(matrix) != IDENTITY_MATRIX:
        return {}, False
    if not width or not height or (display_width, display_height) != (width << 16, height << 16):
        return {}, False

    metadata = dict(boxes(stream, sample[0] + 78, sample[1]))
    if b"clap" in metadata:
        return {}, False
    if b"pasp" in metadata:
        ratio = _read(stream, metadata[b"pasp"], 8)
        if not ratio or ratio[:4] != ratio[4:] or ratio[:4] == b"\0\0\0\0":
            return {}, False
    avc = _read(stream, metadata.get(b"avcC", (0, 0)), 4)
    compatible = (
        len(avc) == 4 and avc[0] == 1 and avc[1] in (66, 77, 100) and 0 < avc[3] <= 42
    )
    return {"width": width, "height": height}, compatible


def preview_header(path, size):
    """Recognize plain MP4 picture geometry and a streamable H.264/AAC original."""
    with open(path, "rb") as stream:
        root = dict(reversed(list(boxes(stream, 0, size))))
        if b"ftyp" not in root or b"moov" not in root or b"mdat" not in root:
            return {}, False
        movie = list(boxes(stream, *root[b"moov"]))
        header = dict(movie).get(b"mvhd")
        if header:
            matrix_offset = {b"\0": 36, b"\x01": 48}.get(_read(stream, header, 1))
            if matrix_offset is None or _read(stream, header, 36, matrix_offset) != pack(">9i", *IDENTITY_MATRIX):
                return {}, False
        dimensions, compatible, audio_ok = {}, False, True
        for kind, track in movie:
            if kind != b"trak":
                continue
            track_boxes = dict(boxes(stream, *track))
            media = dict(boxes(stream, *track_boxes.get(b"mdia", (0, 0))))
            handler = _read(stream, media.get(b"hdlr", (0, 0)), 4, 8)
            if handler not in (b"vide", b"soun"):
                continue
            media_info = dict(boxes(stream, *media.get(b"minf", (0, 0))))
            table = dict(boxes(stream, *media_info.get(b"stbl", (0, 0))))
            start, end = table.get(b"stsd", (0, 0))
            if _read(stream, (start, end), 4, 4) != b"\0\0\0\1":
                return {}, False
            samples = list(boxes(stream, start + 8, end))
            if len(samples) != 1:
                return {}, False
            codec, sample = samples[0]
            if handler == b"soun":
                audio_ok = audio_ok and codec == b"mp4a" and _aac(stream, sample)
            else:
                if dimensions:
                    return {}, False
                dimensions, compatible = _visual_dimensions(stream, track_boxes.get(b"tkhd", (0, 0)), sample)
                if not dimensions:
                    return {}, False
                compatible = compatible and codec in (b"avc1", b"avc3")
        fast_start = root[b"moov"][0] < root[b"mdat"][0]
        quicktime = _read(stream, root[b"ftyp"], 4) == b"qt  "
        return dimensions, compatible and audio_ok and fast_start and not quicktime
