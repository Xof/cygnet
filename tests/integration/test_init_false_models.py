# test_init_false_models.py — Real-PG coverage for dataclass models with
# `field(init=False)` columns (unit counterpart: tests/test_init_false_models.py).
# FakeDB rows prove the hydration order; here PG stores and returns the values,
# so the checks are that an init=False column is written by create / save,
# survives the round trip through JOIN / FOLLOW / follow / follow_many, and that
# the stored value — not the field default — is what the object ends up with.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import AppKey, DBKey
from cygnet.psycopg_db import PsycopgDB

pytestmark = pytest.mark.integration


@dataclasses.dataclass
@cygnet.table("ifp_owner")
class POwner:
    id: Annotated[int | None, DBKey] = None
    name: str = ""
    tag: str = dataclasses.field(default="dflt", init=False)


@dataclasses.dataclass
@cygnet.table("ifp_pet")
class PPet:
    id: Annotated[int | None, DBKey] = None
    owner_id: Annotated[int | None, cygnet.ForeignKey(POwner)] = None
    nick: str = ""
    note: str = dataclasses.field(default="n0", init=False)


@dataclasses.dataclass
@cygnet.table("ifp_key")
class PKeyed:
    id: Annotated[str, AppKey]
    note: str = dataclasses.field(default="k0", init=False)


OwnerT = cygnet.Table(POwner)
PetT = cygnet.Table(PPet)
KeyedT = cygnet.Table(PKeyed)


@pytest.fixture(scope="module")
async def db(conn):
    await conn.execute(
        "CREATE TEMP TABLE ifp_owner (id SERIAL PRIMARY KEY, name TEXT NOT NULL, "
        "tag TEXT NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE ifp_pet (id SERIAL PRIMARY KEY, "
        "owner_id INTEGER REFERENCES ifp_owner(id), nick TEXT NOT NULL, "
        "note TEXT NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE ifp_key (id TEXT PRIMARY KEY, note TEXT NOT NULL)"
    )
    yield PsycopgDB(conn)


@pytest.fixture
async def seeded(db):
    """Two owners and three pets, every init=False column holding a stored
    value that differs from its field default."""
    await db.execute(
        "TRUNCATE ifp_owner, ifp_pet, ifp_key RESTART IDENTITY CASCADE", []
    )
    await db.execute("INSERT INTO ifp_owner VALUES (1, 'Ann', 'ann-tag')", [])
    await db.execute("INSERT INTO ifp_owner VALUES (2, 'Bob', 'bob-tag')", [])
    await db.execute("INSERT INTO ifp_pet VALUES (10, 1, 'rex', 'rex-note')", [])
    await db.execute("INSERT INTO ifp_pet VALUES (11, 2, 'tom', 'tom-note')", [])
    await db.execute("INSERT INTO ifp_pet VALUES (12, NULL, 'stray', 'stray-note')", [])
    # Explicit ids above bypass the sequences; move them past the seeds so
    # create / save of new rows do not collide.
    await db.execute("SELECT setval('ifp_owner_id_seq', 100)", [])
    await db.execute("SELECT setval('ifp_pet_id_seq', 100)", [])
    return db


class TestHydration:
    async def test_join_hydrates_stored_values_on_both_sides(self, seeded):
        rows = await (
            cygnet.SELECT(seeded)
            .FROM(OwnerT)
            .JOIN(PetT, ON=OwnerT.id == PetT.owner_id)
            .ORDER_BY(PetT.id)
        )
        assert [(o.tag, p.note) for o, p in rows] == [
            ("ann-tag", "rex-note"),
            ("bob-tag", "tom-note"),
        ]

    async def test_left_join_miss_is_none(self, seeded):
        rows = await (
            cygnet.SELECT(seeded)
            .FROM(PetT)
            .LEFT_JOIN(OwnerT, ON=OwnerT.id == PetT.owner_id)
            .WHERE(PetT.id == 12)
        )
        ((pet, owner),) = rows
        assert (pet.nick, pet.note) == ("stray", "stray-note")
        assert owner is None

    async def test_follow_join(self, seeded):
        rows = await (
            cygnet.SELECT(seeded).FROM(PetT).FOLLOW(PetT.owner_id).ORDER_BY(PetT.id)
        )
        assert [(p.nick, p.note, o.name, o.tag) for p, o in rows] == [
            ("rex", "rex-note", "Ann", "ann-tag"),
            ("tom", "tom-note", "Bob", "bob-tag"),
        ]

    async def test_left_follow_keeps_orphan_with_none(self, seeded):
        rows = await (
            cygnet.SELECT(seeded)
            .FROM(PetT)
            .LEFT_FOLLOW(PetT.owner_id)
            .ORDER_BY(PetT.id)
        )
        assert [o and o.tag for _, o in rows] == ["ann-tag", "bob-tag", None]


class TestFollowHelpers:
    async def test_follow(self, seeded):
        (pet,) = await cygnet.SELECT(seeded).FROM(PetT).WHERE(PetT.id == 10)
        owner = await cygnet.follow(seeded, pet, PetT.owner_id)
        assert (owner.name, owner.tag) == ("Ann", "ann-tag")

    async def test_follow_many_aligns_and_hydrates(self, seeded):
        pets = await cygnet.SELECT(seeded).FROM(PetT).ORDER_BY(PetT.id)
        owners = await cygnet.follow_many(seeded, pets, PetT.owner_id)
        assert [o and (o.name, o.tag) for o in owners] == [
            ("Ann", "ann-tag"),
            ("Bob", "bob-tag"),
            None,
        ]


class TestCreateAndSave:
    async def test_create_persists_init_false_value(self, seeded):
        owner = POwner(name="Cy")
        owner.tag = "cy-tag"
        await cygnet.create(seeded, owner)
        assert owner.id is not None
        (back,) = await cygnet.SELECT(seeded).FROM(OwnerT).WHERE(OwnerT.id == owner.id)
        assert (back.name, back.tag) == ("Cy", "cy-tag")

    async def test_create_untouched_field_stores_its_default(self, seeded):
        owner = await cygnet.create(seeded, POwner(name="Di"))
        (back,) = await cygnet.SELECT(seeded).FROM(OwnerT).WHERE(OwnerT.id == owner.id)
        assert back.tag == "dflt"

    async def test_save_new_row_inserts(self, seeded):
        owner = POwner(name="Ed")
        owner.tag = "ed-tag"
        await cygnet.save(seeded, owner)
        assert owner.id is not None
        (back,) = await cygnet.SELECT(seeded).FROM(OwnerT).WHERE(OwnerT.id == owner.id)
        assert back.tag == "ed-tag"

    async def test_save_existing_row_updates_init_false_column(self, seeded):
        (owner,) = await cygnet.SELECT(seeded).FROM(OwnerT).WHERE(OwnerT.id == 1)
        assert owner.tag == "ann-tag"
        owner.tag = "changed"
        await cygnet.save(seeded, owner)
        (back,) = await cygnet.SELECT(seeded).FROM(OwnerT).WHERE(OwnerT.id == 1)
        assert back.tag == "changed"

    async def test_appkey_create_then_save_updates(self, seeded):
        key = PKeyed("k1")
        key.note = "first"
        await cygnet.create(seeded, key)
        key.note = "second"
        await cygnet.save(seeded, key)
        (back,) = await cygnet.SELECT(seeded).FROM(KeyedT)
        assert (back.id, back.note) == ("k1", "second")
