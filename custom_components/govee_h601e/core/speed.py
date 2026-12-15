"""Scene speed: rewrite the speed fields of a scene blob. Pure.

Two blob framings hold a list of effect pages. V5 (layout 0x0A): [layout][page count], then per page [length][page
bytes]. RGBIC (sceneType 2): [page count], then per page [length][page bytes]. A SpeedConfig gives, for each page,
one value per speed level (slow, medium, fast) for each adjustable field.

The type-5 DIY blob (layout 0x50) has no pages: it is `[0x50][length lo][length hi]` then two blocks of
`[length][body][trailer]`. Byte 3 of each block's body is that block's speed. A DiySpeedConfig gives, for each
block, one value per level.
"""

from dataclasses import dataclass

from .values import SpeedLevel, in_range

V5_LAYOUT = 0x0A  # first byte of the V5 blobs that have a sender, and that speed can be applied to
DIY_LAYOUT = 0x50  # first byte of the type-5 blobs that have a sender, and that speed can be applied to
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
DIY_BLOCK_COUNT = 2


def _layout_text(blob: bytes) -> str:
    return f"0x{blob[0]:02x}" if blob else "an empty blob"


def _check_levels(what: str, levels: Levels) -> None:
    if len(levels) != LEVEL_COUNT:
        raise ValueError(f"{what}: speed values must be {LEVEL_COUNT} bytes, got {levels!r}")
    for value in levels:
        in_range(f"{what} speed value", value, 0, 255)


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
            if levels is not None:
                _check_levels(f"page {self.page}", levels)


@dataclass(frozen=True)
class SpeedConfig:
    pages: tuple[PageSpeed, ...]

    def __post_init__(self) -> None:
        if not self.pages:
            raise ValueError("a speed config needs at least one page")


@dataclass(frozen=True)
class DiySpeedConfig:
    """The speed byte of the first and of the second block of a type-5 blob, one value per level for each."""

    blocks: tuple[Levels, ...]

    def __post_init__(self) -> None:
        if len(self.blocks) != DIY_BLOCK_COUNT:
            raise ValueError(f"expected speeds for {DIY_BLOCK_COUNT} blocks, got {len(self.blocks)}")
        for index, levels in enumerate(self.blocks):
            _check_levels(f"block {index}", levels)


def apply_speed_diy(blob: bytes, config: DiySpeedConfig, level: SpeedLevel) -> bytes:
    """Return the type-5 `blob` with the speed byte of both blocks set for `level`. Raises ValueError for any
    other layout, an unknown level, or a blob that does not hold two well-formed blocks."""
    level = SpeedLevel(level)
    if not blob or blob[0] != DIY_LAYOUT:
        raise ValueError(f"diy speed is only implemented for layout 0x{DIY_LAYOUT:02x}, got {_layout_text(blob)}")
    out = bytearray(blob)
    pos = _DIY_BLOCKS_START
    for levels in config.blocks:
        if pos >= len(out) or out[pos] <= _DIY_BODY_SPEED or pos + out[pos] + 2 > len(out):
            raise ValueError(f"diy blob block at byte {pos} is malformed")
        out[pos + 1 + _DIY_BODY_SPEED] = levels[level]
        pos += out[pos] + 2
    return bytes(out)


def apply_speed_v5(blob: bytes, config: SpeedConfig, level: SpeedLevel) -> bytes:
    """Return the V5 `blob` with the speed fields set for `level`. Raises ValueError for any other layout."""
    if not blob or blob[0] != V5_LAYOUT:
        raise ValueError(f"speed is only implemented for layout 0x{V5_LAYOUT:02x}, got {_layout_text(blob)}")
    return _apply(blob, _V5_COUNT_AT, config, level)


def apply_speed_rgbic(blob: bytes, config: SpeedConfig, level: SpeedLevel) -> bytes:
    """Return the RGBIC `blob` (page count first) with the speed fields set for `level`."""
    return _apply(blob, _RGBIC_COUNT_AT, config, level)


def _apply(blob: bytes, count_at: int, config: SpeedConfig, level: SpeedLevel) -> bytes:
    """Raises ValueError for an unknown level, when the blob ends inside a page, or when a page is shorter than its
    own fields say."""
    level = SpeedLevel(level)
    out = bytearray(blob)
    if count_at >= len(out):
        raise ValueError("blob is too short to hold a page count")
    pos = count_at + 1
    for index in range(out[count_at]):
        if pos >= len(out) or pos + 1 + out[pos] > len(out):
            raise ValueError(f"page {index} runs past the end of the blob")
        length = out[pos]
        start = pos + 1
        page_speed = next((entry for entry in config.pages if entry.page == index), None)
        if page_speed is not None:
            page = bytearray(out[start : start + length])
            try:
                _patch_page(page, page_speed, level)
            except IndexError:
                raise ValueError(f"page {index} is shorter than its fields say") from None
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
