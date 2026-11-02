"""Scene speed: rewrite the speed fields of a scene blob that holds a list of effect pages. Pure.

Two blob framings carry the same page layout. V5 (layout 0x0A): [layout][page count], then per page [length][page
bytes]. RGBIC (sceneType 2): [page count], then per page [length][page bytes]. A SpeedConfig gives, for each page,
one value per speed level (slow, default, fast) for each adjustable field.

A third framing, the type-5 DIY blob (layout 0x50), is `[0x50][length lo][length hi]` then two blocks of
`[length][body][trailer]`. Byte 3 of each block's body is that block's speed. A DiySpeedConfig gives, for each
level, one value per block.
"""

from dataclasses import dataclass

from .values import SpeedLevel, in_range

V5_LAYOUT = 0x0A  # first byte of the V5 blobs that speed can be applied to
DIY_LAYOUT = 0x50  # first byte of the type-5 blobs that have a sender
LEVEL_COUNT = len(SpeedLevel)
Levels = tuple[int, int, int]

_PAGE_BRIGHTNESS_COUNT = 5
_PAGE_BRIGHTNESS_START = 6
_BRIGHTNESS_ENTRY_SIZE = 6
_BRIGHTNESS_SPEED = 3
_COLOR_COUNT = 3
_COLOR_HEADER_SIZE = 4
_COLOR_SPEED = 1
_RGB_SIZE = 3
_MOVE_IN_SPEED = 2  # within the 3-byte in-area move
_MOVE_ALL_SPEED = 3 + 2  # within the 4-byte area move, which follows the in-area move
_V5_COUNT_AT = 1
_RGBIC_COUNT_AT = 0
_DIY_BLOCKS_START = 3
_DIY_BODY_SPEED = 3
_DIY_BLOCK_COUNT = 2


@dataclass(frozen=True)
class PageSpeed:
    page: int
    color: Levels | None
    move_in: Levels | None
    move_all: Levels | None
    brightness: tuple[Levels | None, ...]  # one entry per brightness effect of the page, in order

    def __post_init__(self) -> None:
        in_range("page index", self.page, 0, 255)
        for levels in (self.color, self.move_in, self.move_all, *self.brightness):
            if levels is None:
                continue
            if len(levels) != LEVEL_COUNT:
                raise ValueError(f"page {self.page}: speed values must be {LEVEL_COUNT} bytes, got {levels!r}")
            for value in levels:
                in_range(f"page {self.page} speed value", value, 0, 255)


@dataclass(frozen=True)
class SpeedConfig:
    pages: tuple[PageSpeed, ...]


@dataclass(frozen=True)
class DiySpeedConfig:
    """Per speed level, the speed byte of the first and of the second block of a type-5 blob."""

    levels: tuple[tuple[int, int], ...]

    def __post_init__(self) -> None:
        if len(self.levels) != LEVEL_COUNT:
            raise ValueError(f"expected {LEVEL_COUNT} speed levels, got {len(self.levels)}")
        for pair in self.levels:
            if len(pair) != _DIY_BLOCK_COUNT:
                raise ValueError(f"each level needs {_DIY_BLOCK_COUNT} speed values, got {pair!r}")
            for value in pair:
                in_range("speed value", value, 0, 255)


def apply_speed_diy(blob: bytes, config: DiySpeedConfig, level: SpeedLevel) -> bytes:
    """Return the type-5 `blob` with the speed byte of both blocks set for `level`. Raises ValueError for any
    other layout or a blob that does not hold two well-formed blocks."""
    if blob[0] != DIY_LAYOUT:
        raise ValueError(f"diy speed is only implemented for layout 0x{DIY_LAYOUT:02x}, got 0x{blob[0]:02x}")
    out = bytearray(blob)
    pos = _DIY_BLOCKS_START
    for value in config.levels[level]:
        if pos >= len(out) or out[pos] <= _DIY_BODY_SPEED or pos + out[pos] + 2 > len(out):
            raise ValueError(f"diy blob block at byte {pos} is malformed")
        out[pos + 1 + _DIY_BODY_SPEED] = value
        pos += out[pos] + 2
    return bytes(out)


def apply_speed_v5(blob: bytes, config: SpeedConfig, level: SpeedLevel) -> bytes:
    """Return the V5 `blob` with the speed fields set for `level`. Raises ValueError for any other layout."""
    if blob[0] != V5_LAYOUT:
        raise ValueError(f"speed is only implemented for layout 0x{V5_LAYOUT:02x}, got 0x{blob[0]:02x}")
    return _apply(blob, _V5_COUNT_AT, config, level)


def apply_speed_rgbic(blob: bytes, config: SpeedConfig, level: SpeedLevel) -> bytes:
    """Return the RGBIC `blob` (page count first) with the speed fields set for `level`."""
    return _apply(blob, _RGBIC_COUNT_AT, config, level)


def _apply(blob: bytes, count_at: int, config: SpeedConfig, level: SpeedLevel) -> bytes:
    out = bytearray(blob)
    pos = count_at + 1
    for index in range(out[count_at]):
        length = out[pos]
        start = pos + 1
        page_speed = next((entry for entry in config.pages if entry.page == index), None)
        if page_speed is not None:
            page = bytearray(out[start : start + length])
            _patch_page(page, page_speed, level)
            out[start : start + length] = page
        pos = start + length
    return bytes(out)


def _patch_page(page: bytearray, speed: PageSpeed, level: SpeedLevel) -> None:
    brightness_count = page[_PAGE_BRIGHTNESS_COUNT]
    color_block = _PAGE_BRIGHTNESS_START + _BRIGHTNESS_ENTRY_SIZE * brightness_count
    color_count = page[color_block + _COLOR_COUNT]
    # The in-area move and the area move follow the color block.
    area_block = color_block + _COLOR_HEADER_SIZE + _RGB_SIZE * color_count
    if speed.color is not None:
        page[color_block + _COLOR_SPEED] = speed.color[level]
    if speed.move_in is not None:
        page[area_block + _MOVE_IN_SPEED] = speed.move_in[level]
    if speed.move_all is not None:
        page[area_block + _MOVE_ALL_SPEED] = speed.move_all[level]
    for index, levels in enumerate(speed.brightness):
        if index < brightness_count and levels is not None:
            page[_PAGE_BRIGHTNESS_START + _BRIGHTNESS_ENTRY_SIZE * index + _BRIGHTNESS_SPEED] = levels[level]
