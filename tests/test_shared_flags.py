"""Fields that share a flag bit are written together or refused.

A conditional field is on the wire exactly when its bit is set, so value fields
on one bit are all there or none are. Writing half of them used to set the bit
and leave the reader a field short; now the write raises instead.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import TypeVar

import pytest

from sunnygram.errors import TLSerializationError
from sunnygram.raw import types
from sunnygram.raw.all import find
from sunnygram.tl import TLObject

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "codegen"))

import gen_tl  # noqa: E402
import parser as schema  # noqa: E402


def message(**fields: object) -> types.Message:
    return types.Message(
        id=1, peer_id=types.PeerUser(user_id=2), date=3, message="", **fields
    )


T = TypeVar("T", bound=TLObject)


def round_trip(obj: T) -> T:
    return type(obj).from_bytes(obj.to_bytes())


class TestValuesOnOneBit:
    def test_both_set_round_trips(self) -> None:
        again = round_trip(message(views=10, forwards=3))
        assert (again.views, again.forwards) == (10, 3)

    def test_neither_set_round_trips(self) -> None:
        again = round_trip(message())
        assert (again.views, again.forwards) == (None, None)

    @pytest.mark.parametrize("fields", [{"views": 10}, {"forwards": 3}])
    def test_one_without_the_other_is_refused(self, fields: dict[str, int]) -> None:
        with pytest.raises(
            TLSerializationError, match="views, forwards share flags.10"
        ):
            message(**fields).to_bytes()

    def test_members_that_are_not_adjacent(self) -> None:
        # intensity sits between second_background_color and rotation on the wire.
        settings = types.WallPaperSettings(
            second_background_color=1, intensity=50, rotation=90
        )
        again = round_trip(settings)
        assert (again.second_background_color, again.intensity, again.rotation) == (
            1,
            50,
            90,
        )
        with pytest.raises(TLSerializationError):
            types.WallPaperSettings(second_background_color=1, intensity=50).to_bytes()


class TestAFlagOnABitWithValues:
    def user(self, **fields: object) -> types.User:
        return types.User(id=1, **fields)

    def test_the_flag_with_its_value_round_trips(self) -> None:
        again = round_trip(self.user(bot=True, bot_info_version=7))
        assert again.bot and again.bot_info_version == 7

    def test_the_flag_without_its_value_is_refused(self) -> None:
        with pytest.raises(TLSerializationError, match="user.bot shares flags.14"):
            self.user(bot=True).to_bytes()

    def test_the_value_without_its_flag_still_writes(self) -> None:
        # Readable bytes either way, so this stays allowed; the flag reads back raised.
        again = round_trip(self.user(bot_info_version=7))
        assert again.bot and again.bot_info_version == 7

    def test_a_flag_naming_several_values(self) -> None:
        with pytest.raises(TLSerializationError):
            types.StarGift(
                id=1,
                sticker=types.DocumentEmpty(id=0),
                stars=1,
                convert_stars=1,
                auction=True,
            ).to_bytes()


def test_every_shared_bit_in_the_schema_is_guarded() -> None:
    """Each definition with a shared bit has the check in its generated writer."""
    shared = [d for d in schema.parse_all() if gen_tl.shared_bits(d)]
    for definition in shared:
        cls = find(definition.id)
        assert cls is not None, definition.name
        assert "TLSerializationError" in inspect.getsource(cls.write_body), (
            definition.name
        )
    # Layer 228 has 73, functions included. A schema refresh may move this; it is
    # here so a generator change that finds none at all cannot pass quietly.
    assert len(shared) > 50


def test_a_bit_of_flags_alone_is_not_shared() -> None:
    line = "p#1 flags:# a:flags.0?true b:flags.0?true c:flags.1?int = P;"
    (definition,) = schema.parse_schema(line, "api")
    assert gen_tl.shared_bits(definition) == []
