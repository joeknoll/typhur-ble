"""Zstandard support for the Typhur envelope, with no required dependencies.

Typhur bases zstd-compress every JSON message. Home Assistant doesn't ship a
zstd module everywhere: ``compression.zstd`` exists only on Python 3.14+ builds
that were compiled with libzstd, and the ``zstandard`` wheel has been missing
from Home Assistant's wheel index for some Python versions. So this module uses
the first of these that works:

1. ``compression.zstd`` from the standard library,
2. the ``zstandard`` package, if something else installed it,
3. the pure-Python decoder below (RFC 8878).

For sending, without a library it writes a valid zstd frame made of raw
(stored) blocks. Any compliant decoder accepts that; it's just not smaller.

This module has no Home Assistant dependency, so the tests load it directly.
"""

from __future__ import annotations

from collections.abc import Callable

_MAGIC = 0xFD2FB528
_SKIPPABLE_MASK = 0xFFFFFFF0
_SKIPPABLE_MAGIC = 0x184D2A50
_MAX_BLOCK = 128 * 1024


class ZstdError(ValueError):
    """Raised for malformed zstd data."""


# ---------------------------------------------------------------------------
# Library selection
# ---------------------------------------------------------------------------


def _load_backend() -> tuple[str, Callable[[bytes], bytes] | None, Callable[[bytes, int], bytes] | None]:
    try:
        from compression import zstd as std_zstd  # type: ignore[import-not-found]

        def _std_decompress(data: bytes, max_size: int) -> bytes:
            return std_zstd.decompress(data)

        return "compression.zstd", std_zstd.compress, _std_decompress
    except ImportError:
        pass
    try:
        import zstandard  # type: ignore[import-not-found]

        def _zs_compress(data: bytes) -> bytes:
            return zstandard.ZstdCompressor().compress(data)

        def _zs_decompress(data: bytes, max_size: int) -> bytes:
            return zstandard.ZstdDecompressor().decompress(data, max_output_size=max_size)

        return "zstandard", _zs_compress, _zs_decompress
    except ImportError:
        pass
    return "pure-python", None, None


BACKEND, _lib_compress, _lib_decompress = _load_backend()


def compress(data: bytes) -> bytes:
    """Compress data into a zstd frame."""
    if _lib_compress is not None:
        return _lib_compress(data)
    return compress_stored(data)


def decompress(data: bytes, max_size: int = 1 << 20) -> bytes:
    """Decompress zstd data; max_size bounds the output."""
    if _lib_decompress is not None:
        return _lib_decompress(data, max_size)
    return decompress_pure(data, max_size)


def compress_stored(data: bytes) -> bytes:
    """Build a zstd frame of raw blocks (no compression, no library needed)."""
    size = len(data)
    # Single segment frame with the content size: FCS field 1, 2, 4 or 8 bytes.
    if size < 256:
        descriptor, fcs = 0x20, size.to_bytes(1, "little")
    elif size < 65536 + 256:
        descriptor, fcs = 0x60, (size - 256).to_bytes(2, "little")
    elif size < 1 << 32:
        descriptor, fcs = 0xA0, size.to_bytes(4, "little")
    else:
        descriptor, fcs = 0xE0, size.to_bytes(8, "little")
    out = bytearray(_MAGIC.to_bytes(4, "little"))
    out.append(descriptor)
    out += fcs
    offset = 0
    while True:
        chunk = data[offset : offset + _MAX_BLOCK]
        offset += len(chunk)
        last = offset >= size
        header = (len(chunk) << 3) | (0 << 1) | int(last)  # block type 0 = raw
        out += header.to_bytes(3, "little")
        out += chunk
        if last:
            return bytes(out)


# ---------------------------------------------------------------------------
# Pure-Python decoder (RFC 8878)
# ---------------------------------------------------------------------------


class _ForwardBits:
    """Little-endian bit reader, least significant bit first (FSE table headers)."""

    def __init__(self, data: bytes, start: int) -> None:
        self.data = data
        self.bit = start * 8

    def peek(self, n: int) -> int:
        if n == 0:
            return 0
        first = self.bit >> 3
        last = (self.bit + n + 7) >> 3
        chunk = int.from_bytes(self.data[first:last], "little")
        return (chunk >> (self.bit & 7)) & ((1 << n) - 1)

    def read(self, n: int) -> int:
        value = self.peek(n)
        self.bit += n
        return value

    def byte_pos(self) -> int:
        return (self.bit + 7) >> 3


class _BackwardBits:
    """Reader for zstd's reversed bitstreams (Huffman and FSE payloads).

    The stream is read from its last byte towards its first, most significant
    bits first. The highest set bit of the last byte is a padding marker.
    """

    def __init__(self, data: bytes) -> None:
        if not data or data[-1] == 0:
            raise ZstdError("bitstream is empty or missing its end marker")
        self.value = int.from_bytes(data, "little")
        self.pos = len(data) * 8 - 8 + data[-1].bit_length() - 1

    def read(self, n: int) -> int:
        if n == 0:
            return 0
        self.pos -= n
        if self.pos >= 0:
            return (self.value >> self.pos) & ((1 << n) - 1)
        # Past the start of the stream: missing bits read as zeros.
        return (self.value << -self.pos) & ((1 << n) - 1)

    def peek(self, n: int) -> int:
        if self.pos >= n:
            return (self.value >> (self.pos - n)) & ((1 << n) - 1)
        return (self.value << (n - self.pos)) & ((1 << n) - 1)

    def skip(self, n: int) -> None:
        self.pos -= n

    @property
    def overflowed(self) -> bool:
        return self.pos < 0


class _FseTable:
    """FSE decoding table: per state, (symbol, number of bits, baseline)."""

    __slots__ = ("accuracy_log", "symbols", "nb_bits", "baselines")

    def __init__(self, accuracy_log: int, probs: list[int]) -> None:
        size = 1 << accuracy_log
        symbols = [0] * size
        high = size - 1
        for symbol, prob in enumerate(probs):
            if prob == -1:
                symbols[high] = symbol
                high -= 1
        step = (size >> 1) + (size >> 3) + 3
        mask = size - 1
        pos = 0
        for symbol, prob in enumerate(probs):
            for _ in range(max(prob, 0)):
                symbols[pos] = symbol
                pos = (pos + step) & mask
                while pos > high:
                    pos = (pos + step) & mask
        if pos != 0:
            raise ZstdError("invalid FSE distribution")
        next_state = [1 if p == -1 else max(p, 0) for p in probs]
        nb_bits = [0] * size
        baselines = [0] * size
        for state in range(size):
            symbol = symbols[state]
            nxt = next_state[symbol]
            next_state[symbol] += 1
            bits = accuracy_log - (nxt.bit_length() - 1)
            nb_bits[state] = bits
            baselines[state] = (nxt << bits) - size
        self.accuracy_log = accuracy_log
        self.symbols = symbols
        self.nb_bits = nb_bits
        self.baselines = baselines

    @classmethod
    def rle(cls, symbol: int) -> _FseTable:
        table = cls.__new__(cls)
        table.accuracy_log = 0
        table.symbols = [symbol]
        table.nb_bits = [0]
        table.baselines = [0]
        return table


def _read_fse_distribution(data: bytes, start: int, max_log: int) -> tuple[_FseTable, int]:
    """Read an FSE table description; returns the table and the next byte offset."""
    bits = _ForwardBits(data, start)
    accuracy_log = bits.read(4) + 5
    if accuracy_log > max_log:
        raise ZstdError("FSE accuracy log too large")
    remaining = (1 << accuracy_log) + 1
    threshold = 1 << accuracy_log
    nb = accuracy_log + 1
    probs: list[int] = []
    while remaining > 1:
        if len(probs) > 255:
            raise ZstdError("too many FSE symbols")
        biggest = (2 * threshold - 1) - remaining
        low = bits.peek(nb - 1)
        if low < biggest:
            value = low
            bits.bit += nb - 1
        else:
            value = bits.peek(nb)
            if value >= threshold:
                value -= biggest
            bits.bit += nb
        prob = value - 1
        remaining -= 1 if prob == -1 else prob
        probs.append(prob)
        if prob == 0:
            while True:
                repeat = bits.read(2)
                probs.extend([0] * repeat)
                if repeat != 3:
                    break
        while remaining < threshold:
            nb -= 1
            threshold >>= 1
    if remaining != 1:
        raise ZstdError("corrupt FSE distribution")
    return _FseTable(accuracy_log, probs), bits.byte_pos()


# Predefined sequence distributions (RFC 8878 section 3.1.1.3.2.2).
_LL_DEFAULT = _FseTable(6, [4, 3, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 3, 2, 1, 1, 1, 1, 1, -1, -1, -1, -1])
_ML_DEFAULT = _FseTable(6, [1, 4, 3, 2, 2, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, -1, -1, -1, -1, -1, -1, -1])
_OF_DEFAULT = _FseTable(5, [1, 1, 1, 1, 1, 1, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, -1, -1, -1, -1, -1])

_LL_BASE = list(range(16)) + [16, 18, 20, 22, 24, 28, 32, 40, 48, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536]
_LL_BITS = [0] * 16 + [1, 1, 1, 1, 2, 2, 3, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]
_ML_BASE = [n + 3 for n in range(32)] + [35, 37, 39, 41, 43, 47, 51, 59, 67, 83, 99, 131, 259, 515, 1027, 2051, 4099, 8195, 16387, 32771, 65539]
_ML_BITS = [0] * 32 + [1, 1, 1, 1, 2, 2, 3, 3, 4, 4, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]


class _Huffman:
    """Huffman literal decoding table indexed by max_bits peeked bits."""

    __slots__ = ("max_bits", "symbols", "lengths")

    def __init__(self, weights: list[int]) -> None:
        total = sum(1 << (w - 1) for w in weights if w > 0)
        if total == 0:
            raise ZstdError("empty Huffman table")
        max_bits = total.bit_length()  # floor(log2(total)) + 1
        leftover = (1 << max_bits) - total
        if leftover & (leftover - 1):
            raise ZstdError("corrupt Huffman weights")
        weights = weights + [leftover.bit_length()]
        if max_bits > 11:
            raise ZstdError("Huffman table too deep")
        size = 1 << max_bits
        symbols = [0] * size
        lengths = [0] * size
        pos = 0
        for weight in range(1, max_bits + 1):
            for symbol, w in enumerate(weights):
                if w != weight:
                    continue
                span = 1 << (w - 1)
                length = max_bits + 1 - w
                symbols[pos : pos + span] = [symbol] * span
                lengths[pos : pos + span] = [length] * span
                pos += span
        if pos != size:
            raise ZstdError("corrupt Huffman table")
        self.max_bits = max_bits
        self.symbols = symbols
        self.lengths = lengths

    def decode_stream(self, stream: bytes, count: int) -> bytes:
        bits = _BackwardBits(stream)
        out = bytearray(count)
        max_bits, symbols, lengths = self.max_bits, self.symbols, self.lengths
        for i in range(count):
            index = bits.peek(max_bits)
            out[i] = symbols[index]
            bits.skip(lengths[index])
        if bits.pos != 0:
            raise ZstdError("Huffman stream not fully consumed")
        return bytes(out)


def _read_huffman_table(data: bytes, start: int) -> tuple[_Huffman, int]:
    header = data[start]
    pos = start + 1
    if header >= 128:
        count = header - 127
        size = (count + 1) // 2
        raw = data[pos : pos + size]
        weights = []
        for byte in raw:
            weights += [byte >> 4, byte & 0x0F]
        return _Huffman(weights[:count]), pos + size
    # FSE-compressed weights.
    end = pos + header
    table, stream_start = _read_fse_distribution(data, pos, 6)
    bits = _BackwardBits(data[stream_start:end])
    al = table.accuracy_log
    state1 = bits.read(al)
    state2 = bits.read(al)
    weights: list[int] = []
    while True:
        if len(weights) > 255:
            raise ZstdError("too many Huffman weights")
        weights.append(table.symbols[state1])
        state1 = table.baselines[state1] + bits.read(table.nb_bits[state1])
        if bits.overflowed:
            weights.append(table.symbols[state2])
            break
        weights.append(table.symbols[state2])
        state2 = table.baselines[state2] + bits.read(table.nb_bits[state2])
        if bits.overflowed:
            weights.append(table.symbols[state1])
            break
    return _Huffman(weights), end


class _FrameState:
    def __init__(self) -> None:
        self.huffman: _Huffman | None = None
        self.ll: _FseTable | None = None
        self.of: _FseTable | None = None
        self.ml: _FseTable | None = None
        self.reps = [1, 4, 8]


def _decode_literals(data: bytes, pos: int, state: _FrameState) -> tuple[bytes, int]:
    b0 = data[pos]
    block_type = b0 & 3
    size_format = (b0 >> 2) & 3
    if block_type in (0, 1):  # raw or RLE
        if size_format in (0, 2):
            size, pos = b0 >> 3, pos + 1
        elif size_format == 1:
            size, pos = (b0 >> 4) + (data[pos + 1] << 4), pos + 2
        else:
            size, pos = (b0 >> 4) + (data[pos + 1] << 4) + (data[pos + 2] << 12), pos + 3
        if block_type == 0:
            return bytes(data[pos : pos + size]), pos + size
        return bytes([data[pos]]) * size, pos + 1

    # Compressed (2) or treeless (3) Huffman literals.
    if size_format == 0:
        streams, header_len, bits = 1, 3, 10
    elif size_format == 1:
        streams, header_len, bits = 4, 3, 10
    elif size_format == 2:
        streams, header_len, bits = 4, 4, 14
    else:
        streams, header_len, bits = 4, 5, 18
    header = int.from_bytes(data[pos : pos + header_len], "little")
    mask = (1 << bits) - 1
    regenerated = (header >> 4) & mask
    compressed = (header >> (4 + bits)) & mask
    pos += header_len
    end = pos + compressed
    if block_type == 2:
        state.huffman, pos = _read_huffman_table(data, pos)
    elif state.huffman is None:
        raise ZstdError("treeless literals without a previous Huffman table")
    huffman = state.huffman
    if streams == 1:
        return huffman.decode_stream(data[pos:end], regenerated), end
    sizes = [int.from_bytes(data[pos + 2 * i : pos + 2 * i + 2], "little") for i in range(3)]
    pos += 6
    per_stream = (regenerated + 3) // 4
    out = bytearray()
    for i in range(4):
        length = sizes[i] if i < 3 else end - pos
        count = per_stream if i < 3 else regenerated - 3 * per_stream
        out += huffman.decode_stream(data[pos : pos + length], count)
        pos += length
    return bytes(out), end


def _sequence_table(
    mode: int, data: bytes, pos: int, previous: _FseTable | None, default: _FseTable, max_log: int
) -> tuple[_FseTable, int]:
    if mode == 0:
        return default, pos
    if mode == 1:
        return _FseTable.rle(data[pos]), pos + 1
    if mode == 2:
        return _read_fse_distribution(data, pos, max_log)
    if previous is None:
        raise ZstdError("repeat sequence table without a previous table")
    return previous, pos


def _decode_block(data: bytes, out: bytearray, state: _FrameState) -> None:
    literals, pos = _decode_literals(data, 0, state)
    b0 = data[pos]
    if b0 == 0:
        out += literals
        return
    if b0 < 128:
        count, pos = b0, pos + 1
    elif b0 < 255:
        count, pos = ((b0 - 128) << 8) + data[pos + 1], pos + 2
    else:
        count, pos = data[pos + 1] + (data[pos + 2] << 8) + 0x7F00, pos + 3
    modes = data[pos]
    pos += 1
    state.ll, pos = _sequence_table(modes >> 6, data, pos, state.ll, _LL_DEFAULT, 9)
    state.of, pos = _sequence_table((modes >> 4) & 3, data, pos, state.of, _OF_DEFAULT, 8)
    state.ml, pos = _sequence_table((modes >> 2) & 3, data, pos, state.ml, _ML_DEFAULT, 9)
    ll_t, of_t, ml_t = state.ll, state.of, state.ml

    bits = _BackwardBits(data[pos:])
    ll_state = bits.read(ll_t.accuracy_log)
    of_state = bits.read(of_t.accuracy_log)
    ml_state = bits.read(ml_t.accuracy_log)
    reps = state.reps
    lit_pos = 0
    for n in range(count):
        of_code = of_t.symbols[of_state]
        ml_code = ml_t.symbols[ml_state]
        ll_code = ll_t.symbols[ll_state]
        if of_code > 31 or ml_code > 52 or ll_code > 35:
            raise ZstdError("invalid sequence code")
        offset_value = (1 << of_code) + bits.read(of_code)
        match_length = _ML_BASE[ml_code] + bits.read(_ML_BITS[ml_code])
        literal_length = _LL_BASE[ll_code] + bits.read(_LL_BITS[ll_code])

        if offset_value > 3:
            offset = offset_value - 3
            reps[:] = [offset, reps[0], reps[1]]
        else:
            index = offset_value - 1 + (1 if literal_length == 0 else 0)
            if index == 0:
                offset = reps[0]
            elif index == 1:
                offset = reps[1]
                reps[:] = [reps[1], reps[0], reps[2]]
            elif index == 2:
                offset = reps[2]
                reps[:] = [reps[2], reps[0], reps[1]]
            else:
                offset = reps[0] - 1
                if offset <= 0:
                    raise ZstdError("invalid repeat offset")
                reps[:] = [offset, reps[0], reps[1]]

        if lit_pos + literal_length > len(literals):
            raise ZstdError("sequence reads past the literals")
        out += literals[lit_pos : lit_pos + literal_length]
        lit_pos += literal_length
        if offset > len(out):
            raise ZstdError("match offset before the start of the output")
        start = len(out) - offset
        if offset >= match_length:
            out += out[start : start + match_length]
        else:
            for i in range(match_length):
                out.append(out[start + i])

        if n != count - 1:
            ll_state = ll_t.baselines[ll_state] + bits.read(ll_t.nb_bits[ll_state])
            ml_state = ml_t.baselines[ml_state] + bits.read(ml_t.nb_bits[ml_state])
            of_state = of_t.baselines[of_state] + bits.read(of_t.nb_bits[of_state])
    if bits.pos != 0:
        raise ZstdError("sequence bitstream not fully consumed")
    out += literals[lit_pos:]


def decompress_pure(data: bytes, max_size: int = 1 << 20) -> bytes:
    """Decompress one or more zstd frames in pure Python."""
    data = bytes(data)
    out = bytearray()
    pos = 0
    while pos < len(data):
        if len(data) - pos < 4:
            raise ZstdError("truncated frame")
        magic = int.from_bytes(data[pos : pos + 4], "little")
        pos += 4
        if magic & _SKIPPABLE_MASK == _SKIPPABLE_MAGIC:
            pos += 4 + int.from_bytes(data[pos : pos + 4], "little")
            continue
        if magic != _MAGIC:
            raise ZstdError("not a zstd frame")
        descriptor = data[pos]
        pos += 1
        fcs_flag = descriptor >> 6
        single_segment = (descriptor >> 5) & 1
        checksum = (descriptor >> 2) & 1
        dict_flag = descriptor & 3
        if descriptor & 0x08:
            raise ZstdError("reserved frame header bit set")
        if not single_segment:
            pos += 1  # window descriptor
        dict_size = (0, 1, 2, 4)[dict_flag]
        if dict_size and int.from_bytes(data[pos : pos + dict_size], "little"):
            raise ZstdError("dictionaries are not supported")
        pos += dict_size
        pos += (1 if single_segment else 0, 2, 4, 8)[fcs_flag]

        frame = bytearray()
        state = _FrameState()
        while True:
            if pos + 3 > len(data):
                raise ZstdError("truncated block header")
            header = int.from_bytes(data[pos : pos + 3], "little")
            pos += 3
            last = header & 1
            block_type = (header >> 1) & 3
            size = header >> 3
            if block_type == 0:
                frame += data[pos : pos + size]
                pos += size
            elif block_type == 1:
                frame += bytes([data[pos]]) * size
                pos += 1
            elif block_type == 2:
                if pos + size > len(data):
                    raise ZstdError("truncated block")
                _decode_block(data[pos : pos + size], frame, state)
                pos += size
            else:
                raise ZstdError("reserved block type")
            if len(out) + len(frame) > max_size:
                raise ZstdError("decompressed data exceeds the size limit")
            if last:
                break
        if checksum:
            pos += 4
        out += frame
    return bytes(out)
