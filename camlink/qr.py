"""Zero-dependency ISO/IEC 18004 QR Code encoder (Byte mode, ECC Level M, SVG & ASCII)."""

from __future__ import annotations

# Version capacities in Byte mode at ECC Level M: (version, total_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data)
_VERSION_SPEC: list[tuple[int, int, int, int, int, int, int]] = [
    (1, 26, 10, 1, 16, 0, 0),
    (2, 44, 16, 1, 28, 0, 0),
    (3, 70, 26, 1, 44, 0, 0),
    (4, 100, 18, 2, 32, 0, 0),
    (5, 134, 24, 2, 43, 0, 0),
    (6, 172, 16, 4, 27, 0, 0),
    (7, 196, 18, 4, 31, 0, 0),
    (8, 242, 22, 2, 38, 2, 39),
    (9, 292, 22, 3, 36, 2, 37),
    (10, 346, 26, 4, 43, 1, 44),
]

_ALIGN_CENTERS: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

# GF(256) tables with primitive polynomial 0x11D
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        factor = [1, _EXP[i]]
        res = [0] * (len(poly) + 1)
        for j, a in enumerate(poly):
            for k, b in enumerate(factor):
                res[j + k] ^= _gf_mul(a, b)
        poly = res
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator_poly(ec_len)
    buf = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return buf[len(data) :]


def _encode_data(payload: bytes) -> tuple[int, list[int]]:
    n = len(payload)
    chosen = None
    for spec in _VERSION_SPEC:
        ver, _, _, g1b, g1d, g2b, g2d = spec
        data_cap = g1b * g1d + g2b * g2d
        count_bits = 8 if ver <= 9 else 16
        avail_bytes = (data_cap * 8 - 4 - count_bits) // 8
        if n <= avail_bytes:
            chosen = spec
            break
    if chosen is None:
        raise ValueError(f"QR payload too long ({n} bytes; max supported ~213 bytes)")

    ver, _, ec_len, g1b, g1d, g2b, g2d = chosen
    data_cap = g1b * g1d + g2b * g2d
    count_bits = 8 if ver <= 9 else 16

    bits: list[int] = []

    def push(val: int, width: int) -> None:
        for s in range(width - 1, -1, -1):
            bits.append((val >> s) & 1)

    push(0b0100, 4)  # Byte mode
    push(n, count_bits)
    for b in payload:
        push(b, 8)

    max_bits = data_cap * 8
    term = min(4, max_bits - len(bits))
    bits.extend([0] * term)
    while len(bits) % 8 != 0:
        bits.append(0)

    pad_bytes = [0xEC, 0x11]
    pad_idx = 0
    while len(bits) < max_bits:
        push(pad_bytes[pad_idx % 2], 8)
        pad_idx += 1

    data_cw = [0] * data_cap
    for i in range(data_cap):
        val = 0
        for b in range(8):
            val = (val << 1) | bits[i * 8 + b]
        data_cw[i] = val

    # Split into blocks and compute RS ECC
    blocks: list[list[int]] = []
    ecs: list[list[int]] = []
    offset = 0
    for count, size in ((g1b, g1d), (g2b, g2d)):
        for _ in range(count):
            blk = data_cw[offset : offset + size]
            offset += size
            blocks.append(blk)
            ecs.append(_rs_remainder(blk, ec_len))

    interleaved: list[int] = []
    max_data_len = max(len(b) for b in blocks)
    for i in range(max_data_len):
        for blk in blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_len):
        for ec in ecs:
            interleaved.append(ec[i])

    out_bits: list[int] = []
    for cw in interleaved:
        for s in range(7, -1, -1):
            out_bits.append((cw >> s) & 1)
    remainder_bits = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}[ver]
    out_bits.extend([0] * remainder_bits)
    return ver, out_bits


def _format_bits(mask_id: int) -> int:
    # ECC Level M = 0b00
    data = (0b00 << 3) | mask_id
    rem = data << 10
    gen = 0b10100110111
    for i in range(14, 9, -1):
        if (rem >> i) & 1:
            rem ^= gen << (i - 10)
    return ((data << 10) | rem) ^ 0b101010000010010


def _version_bits(ver: int) -> int:
    rem = ver << 12
    gen = 0b1111100100101
    for i in range(17, 11, -1):
        if (rem >> i) & 1:
            rem ^= gen << (i - 12)
    return (ver << 12) | rem


def _build_matrix(ver: int, data_bits: list[int]) -> list[list[int]]:
    size = 17 + 4 * ver
    grid: list[list[int | None]] = [[None] * size for _ in range(size)]
    func: list[list[bool]] = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            func[r][c] = True

    def place_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < size and 0 <= c < size:
                    if dr in (-1, 7) or dc in (-1, 7):
                        set_func(r, c, 0)
                    elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                        set_func(r, c, 1)
                    else:
                        set_func(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    centers = _ALIGN_CENTERS[ver]
    for r in centers:
        for c in centers:
            if func[r][c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_func(r + dr, c + dc, val)

    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            set_func(6, i, bit)
        if not func[i][6]:
            set_func(i, 6, bit)

    # Dark module
    set_func(4 * ver + 9, 8, 1)

    # Reserve format info
    for i in range(9):
        if not func[8][i]:
            set_func(8, i, 0)
        if not func[i][8]:
            set_func(i, 8, 0)
    for i in range(8):
        set_func(8, size - 1 - i, 0)
        set_func(size - 1 - i, 8, 0)

    if ver >= 7:
        vbits = _version_bits(ver)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # Place data bits in zig-zag
    bit_idx = 0
    col = size - 1
    up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    grid[r][c] = data_bits[bit_idx] if bit_idx < len(data_bits) else 0
                    bit_idx += 1
        up = not up
        col -= 2

    def mask_fn(mask_id: int, r: int, c: int) -> bool:
        if mask_id == 0:
            return (r + c) % 2 == 0
        if mask_id == 1:
            return r % 2 == 0
        if mask_id == 2:
            return c % 3 == 0
        if mask_id == 3:
            return (r + c) % 3 == 0
        if mask_id == 4:
            return (r // 2 + c // 3) % 2 == 0
        if mask_id == 5:
            return ((r * c) % 2 + (r * c) % 3) == 0
        if mask_id == 6:
            return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
        return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0

    def apply_format(mat: list[list[int]], mask_id: int) -> None:
        fbits = _format_bits(mask_id)
        for i in range(15):
            # Bit 14 (MSB) starts at (8,0) and (size-1,8); Bit 0 (LSB) ends at (0,8) and (8,size-1).
            bit = (fbits >> (14 - i)) & 1
            if i < 6:
                mat[8][i] = bit
            elif i < 8:
                mat[8][i + 1] = bit
            elif i == 8:
                mat[7][8] = bit
            else:
                mat[14 - i][8] = bit

            if i < 7:
                mat[size - 1 - i][8] = bit
            else:
                mat[8][size - 15 + i] = bit

    def penalty(mat: list[list[int]]) -> int:
        score = 0
        # Rule 1: 5+ consecutive same color
        for r in range(size):
            run_row = 1
            run_col = 1
            for c in range(1, size):
                if mat[r][c] == mat[r][c - 1]:
                    run_row += 1
                else:
                    if run_row >= 5:
                        score += 3 + (run_row - 5)
                    run_row = 1
                if mat[c][r] == mat[c - 1][r]:
                    run_col += 1
                else:
                    if run_col >= 5:
                        score += 3 + (run_col - 5)
                    run_col = 1
            if run_row >= 5:
                score += 3 + (run_row - 5)
            if run_col >= 5:
                score += 3 + (run_col - 5)
        # Rule 2: 2x2 blocks
        for r in range(size - 1):
            for c in range(size - 1):
                v = mat[r][c]
                if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                    score += 3
        # Rule 3: finder-like patterns
        p1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
        p2 = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
        for r in range(size):
            row = mat[r]
            col_vals = [mat[k][r] for k in range(size)]
            for i in range(size - 10):
                if row[i : i + 11] == p1 or row[i : i + 11] == p2:
                    score += 40
                if col_vals[i : i + 11] == p1 or col_vals[i : i + 11] == p2:
                    score += 40
        # Rule 4: dark ratio
        dark = sum(sum(row) for row in mat)
        pct = abs((dark * 100) // (size * size) - 50) // 5
        score += pct * 10
        return score

    best_mat: list[list[int]] | None = None
    best_score = 10**9
    for mask_id in range(8):
        cand = [
            [
                (grid[r][c] ^ 1) if (not func[r][c] and mask_fn(mask_id, r, c)) else int(grid[r][c] or 0)
                for c in range(size)
            ]
            for r in range(size)
        ]
        apply_format(cand, mask_id)
        sc = penalty(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand
    assert best_mat is not None
    return best_mat


def encode_matrix(text: str) -> list[list[int]]:
    ver, bits = _encode_data(text.encode("utf-8"))
    return _build_matrix(ver, bits)


def qr_svg(text: str, box_size: int = 6, border: int = 3) -> str:
    mat = encode_matrix(text)
    n = len(mat)
    dim = (n + border * 2) * box_size
    rects = []
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                x = (c + border) * box_size
                y = (r + border) * box_size
                rects.append(f'<rect x="{x}" y="{y}" width="{box_size}" height="{box_size}"/>')
    body = "".join(rects)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<g fill="#0b0f17">{body}</g></svg>'
    )


def qr_ascii(text: str, border: int = 2) -> str:
    mat = encode_matrix(text)
    n = len(mat)
    full = [[0] * (n + border * 2) for _ in range(border)]
    for row in mat:
        full.append([0] * border + row + [0] * border)
    full.extend([[0] * (n + border * 2) for _ in range(border)])
    if len(full) % 2 == 1:
        full.append([0] * (n + border * 2))

    lines: list[str] = []
    for r in range(0, len(full), 2):
        chars: list[str] = []
        top_row = full[r]
        bot_row = full[r + 1]
        for c in range(len(top_row)):
            t, b = top_row[c], bot_row[c]
            # White background / dark module using half-block chars (inverted for dark terminals)
            if t == 0 and b == 0:
                chars.append("█")
            elif t == 1 and b == 1:
                chars.append(" ")
            elif t == 0 and b == 1:
                chars.append("▀")
            else:
                chars.append("▄")
        lines.append("".join(chars))
    return "\n".join(lines)
