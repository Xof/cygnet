# test_init_false_models.py — dataclass models with `field(init=False)` columns
# through every entry point that builds or persists objects: JOIN / FOLLOW
# hydration, follow / follow_many, create and save.  test_hydration.py pins
# the row builder in isolation; these pin the callers, because each reaches
# the model through a different path (per-source builders in the join mapper,
# the SELECT behind follow, the INSERT field extractor) and an init=False
# column is the shape where positional construction and attribute reads can
# silently disagree.  FakeDB rows are laid out in declaration order, so a
# builder that skipped or reordered the init=False column would mis-assign
# every later column in the row.

from __future__ import annotations

import dataclasses
from typing import Annotated

import cygnet
from cygnet.annotations import AppKey, DBKey
from tests.conftest import FakeDB


@dataclasses.dataclass
@cygnet.table("ifo_owner")
class Owner:
    id: Annotated[int | None, DBKey] = None
    name: str = ""
    # Sits between real constructor params and the next model's columns so a
    # positional-construction slip shifts the values that follow it.
    tag: str = dataclasses.field(default="dflt", init=False)


@dataclasses.dataclass
@cygnet.table("ifo_pet")
class Pet:
    id: Annotated[int | None, DBKey] = None
    owner_id: Annotated[int | None, cygnet.ForeignKey(Owner)] = None
    nick: str = ""
    note: str = dataclasses.field(default="n0", init=False)


@dataclasses.dataclass
@cygnet.table("ifo_key")
class Keyed:
    id: Annotated[str, AppKey]
    note: str = dataclasses.field(default="k0", init=False)


OwnerT = cygnet.Table(Owner)
PetT = cygnet.Table(Pet)
KeyedT = cygnet.Table(Keyed)

OWNER_ROW = (1, "Ann", "stored-tag")
PET_ROW = (10, 1, "rex", "stored-note")


class TestJoinHydration:
    async def test_inner_join_sets_init_false_on_both_sides(self):
        db = FakeDB(rows=[OWNER_ROW + PET_ROW])
        ((owner, pet),) = await (
            cygnet.SELECT(db).FROM(OwnerT).JOIN(PetT, ON=OwnerT.id == PetT.owner_id)
        )
        assert (owner.id, owner.name, owner.tag) == OWNER_ROW
        assert (pet.id, pet.owner_id, pet.nick, pet.note) == PET_ROW

    async def test_left_join_miss_is_none_not_a_default_object(self):
        # All-NULL right side must collapse to None even though the model has
        # an init=False field whose default would let a blind build succeed.
        db = FakeDB(rows=[OWNER_ROW + (None, None, None, None)])
        ((owner, pet),) = await (
            cygnet.SELECT(db)
            .FROM(OwnerT)
            .LEFT_JOIN(PetT, ON=OwnerT.id == PetT.owner_id)
        )
        assert owner.tag == "stored-tag"
        assert pet is None

    async def test_right_join_left_side_miss(self):
        db = FakeDB(rows=[(None, None, None) + PET_ROW])
        ((owner, pet),) = await (
            cygnet.SELECT(db)
            .FROM(OwnerT)
            .RIGHT_JOIN(PetT, ON=OwnerT.id == PetT.owner_id)
        )
        assert owner is None
        assert pet.note == "stored-note"

    async def test_stored_value_beats_field_default(self):
        # The row is authoritative: the default ("dflt"/"n0") must not survive.
        db = FakeDB(rows=[OWNER_ROW + PET_ROW])
        ((owner, pet),) = await (
            cygnet.SELECT(db).FROM(OwnerT).JOIN(PetT, ON=OwnerT.id == PetT.owner_id)
        )
        assert owner.tag != "dflt"
        assert pet.note != "n0"


class TestFollowJoin:
    async def test_follow_hydrates_both_sides(self):
        db = FakeDB(rows=[PET_ROW + OWNER_ROW])
        ((pet, owner),) = await cygnet.SELECT(db).FROM(PetT).FOLLOW(PetT.owner_id)
        assert "INNER JOIN ifo_owner ON ifo_pet.owner_id = ifo_owner.id" in db.last_sql
        assert (pet.nick, pet.note) == ("rex", "stored-note")
        assert (owner.name, owner.tag) == ("Ann", "stored-tag")

    async def test_left_follow_null_fk_yields_none(self):
        db = FakeDB(rows=[(11, None, "stray", "n") + (None, None, None)])
        ((pet, owner),) = await cygnet.SELECT(db).FROM(PetT).LEFT_FOLLOW(PetT.owner_id)
        assert pet.note == "n"
        assert owner is None


class TestFollowHelpers:
    async def test_follow_sets_init_false_on_target(self):
        pet = Pet(id=10, owner_id=1, nick="rex")
        db = FakeDB(rows=[OWNER_ROW])
        owner = await cygnet.follow(db, pet, PetT.owner_id)
        assert owner is not None
        assert (owner.id, owner.name, owner.tag) == OWNER_ROW

    async def test_follow_many_sets_init_false_on_targets(self):
        pets = [Pet(id=10, owner_id=1, nick="a"), Pet(id=11, owner_id=2, nick="b")]
        db = FakeDB(rows=[(1, "Ann", "t1"), (2, "Bob", "t2")])
        owners = await cygnet.follow_many(db, pets, PetT.owner_id)
        assert [(o.name, o.tag) for o in owners] == [("Ann", "t1"), ("Bob", "t2")]

    async def test_follow_from_source_with_init_false_field(self):
        # The *source* object carries an init=False column; reading its FK
        # attribute must not depend on how that object was constructed.
        pet = Pet(owner_id=1)
        pet.note = "changed"
        db = FakeDB(rows=[OWNER_ROW])
        owner = await cygnet.follow(db, pet, PetT.owner_id)
        assert owner is not None and owner.tag == "stored-tag"
        assert db.last_params == [1]


class TestCreateAndSave:
    async def test_create_writes_init_false_value_and_sets_pk(self):
        db = FakeDB(rows=[(5,)])
        owner = Owner(name="x")
        owner.tag = "mine"
        out = await cygnet.create(db, owner)
        assert (
            db.last_sql
            == "INSERT INTO ifo_owner (name, tag) VALUES ($1, $2) RETURNING id"
        )
        assert db.last_params == ["x", "mine"]
        assert out is owner and owner.id == 5 and owner.tag == "mine"

    async def test_create_writes_field_default_when_untouched(self):
        db = FakeDB(rows=[(5,)])
        await cygnet.create(db, Owner(name="x"))
        assert db.last_params == ["x", "dflt"]

    async def test_save_new_dbkey_row_inserts_and_populates_pk(self):
        db = FakeDB(rows=[(5,)])
        owner = Owner(name="x")
        owner.tag = "mine"
        await cygnet.save(db, owner)
        assert (
            db.last_sql
            == "INSERT INTO ifo_owner (name, tag) VALUES ($1, $2) RETURNING id"
        )
        assert owner.id == 5

    async def test_save_existing_dbkey_row_upserts_init_false_column(self):
        db = FakeDB()
        owner = Owner(id=3, name="x")
        owner.tag = "mine"
        await cygnet.save(db, owner)
        assert db.last_sql == (
            "INSERT INTO ifo_owner (id, name, tag) VALUES ($1, $2, $3) "
            "ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, tag = EXCLUDED.tag"
        )
        assert db.last_params == [3, "x", "mine"]

    async def test_save_appkey_upserts_init_false_column(self):
        db = FakeDB()
        key = Keyed("a")
        key.note = "z"
        await cygnet.save(db, key)
        assert db.last_sql == (
            "INSERT INTO ifo_key (id, note) VALUES ($1, $2) "
            "ON CONFLICT (id) DO UPDATE SET note = EXCLUDED.note"
        )
        assert db.last_params == ["a", "z"]

    async def test_create_appkey_writes_init_false_column(self):
        db = FakeDB()
        key = Keyed("a")
        key.note = "z"
        await cygnet.create(db, key)
        assert db.last_sql == "INSERT INTO ifo_key (id, note) VALUES ($1, $2)"
        assert db.last_params == ["a", "z"]
