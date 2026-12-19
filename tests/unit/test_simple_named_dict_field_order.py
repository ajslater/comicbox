"""
An unsorted SimpleNamedDictField keeps a list of names in the order given.

The names used to pass through a set on their way to a dict, so a list of
stories came back in hash order, which changes with PYTHONHASHSEED, and the
title joined from them followed it.
"""

from __future__ import annotations

import pytest

from comicbox.formats.base.fields.comicbox import SimpleNamedDictField

# Eight names out of alphabetical order, so that neither a sort nor a set's
# hash order is likely to give them back as listed.
NAMES = ("Hotel", "Delta", "Alpha", "Golf", "Charlie", "Echo", "Bravo", "Foxtrot")


def _keys(value: object, *, sort: bool = False) -> list[str]:
    return list(SimpleNamedDictField(sort=sort).deserialize(value))


def test_a_list_of_names_keeps_its_order() -> None:
    assert _keys(list(NAMES)) == list(NAMES)


def test_a_string_of_names_keeps_its_order() -> None:
    assert _keys("; ".join(NAMES)) == list(NAMES)


def test_a_name_given_twice_keeps_its_first_place() -> None:
    assert _keys([*NAMES, "Alpha", "Hotel"]) == list(NAMES)


def test_a_dict_keeps_its_order() -> None:
    assert _keys({name: {} for name in NAMES}) == list(NAMES)


def test_a_sorted_field_reads_the_same_names() -> None:
    assert sorted(_keys(list(NAMES), sort=True)) == sorted(NAMES)


@pytest.mark.parametrize("sort", [False, True], ids=["unsorted", "sorted"])
def test_no_names_are_nothing(*, sort: bool) -> None:
    assert SimpleNamedDictField(sort=sort).deserialize([]) is None
