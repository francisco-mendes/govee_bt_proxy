"""Scene speed: rewrite the speed fields of a scene blob. Pure.

Two blob framings hold a list of effect pages. V5 (layout 0x0A): [layout][page count], then per page [length][page
bytes]. RGBIC (sceneType 2): [page count], then per page [length][page bytes]. A SpeedConfig gives, for each page,
one value per speed level (slow, medium, fast) for each adjustable field.

The type-5 DIY blob (layout 0x50) has no pages: it is `[0x50][length lo][length hi]` then two blocks of
`[length][body][trailer]`. Byte 3 of each block's body is that block's speed. A DiySpeedConfig gives, for each
block, one value per level.

The blobs come only from the bundled library, so their structure is not checked here. The tests apply every level to
every scene that offers speed.
"""

from dataclasses import dataclass

from .values import SpeedLevel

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


@dataclass(frozen=True)
class PageSpeed:
    page: int
    color: Levels | None
    move_in: Levels | None
    move_all: Levels | None
    brightness: tuple[Levels | None, ...]  # one entry per brightness effect of the page, in order


@dataclass(frozen=True)
class SpeedConfig:
    pages: tuple[PageSpeed, ...]


@dataclass(frozen=True)
class DiySpeedConfig:
    """The speed byte of the first and of the second block of a type-5 blob, one value per level for each."""

    blocks: tuple[Levels, ...]


def apply_speed_diy(blob: bytes, config: DiySpeedConfig, level: SpeedLevel) -> bytes:
    """Return the type-5 `blob` with the speed byte of both blocks set for `level`."""
    out = bytearray(blob)
    pos = _DIY_BLOCKS_START
    for levels in config.blocks:
        out[pos + 1 + _DIY_BODY_SPEED] = levels[level]
        pos += out[pos] + 2
    return bytes(out)


def apply_speed_v5(blob: bytes, config: SpeedConfig, level: SpeedLevel) -> bytes:
    """Return the V5 `blob` (layout byte, then page count) with the speed fields set for `level`."""
    return _apply(blob, _V5_COUNT_AT, config, level)


def apply_speed_rgbic(blob: bytes, config: SpeedConfig, level: SpeedLevel) -> bytes:
    """Return the RGBIC `blob` (page count first) with the speed fields set for `level`."""
    return _apply(blob, _RGBIC_COUNT_AT, config, level)


def _apply(blob: bytes, count_at: int, config: SpeedConfig, level: SpeedLevel) -> bytes:
    out = bytearray(blob)
    pos = count_at + 1
    for index in range(out[count_at]):
        start = pos + 1
        end = start + out[pos]
        page_speed = next((entry for entry in config.pages if entry.page == index), None)
        if page_speed is not None:
            page = out[start:end]
            _patch_page(page, page_speed, level)
            out[start:end] = page
        pos = end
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
