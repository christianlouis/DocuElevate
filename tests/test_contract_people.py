"""Contracts by person: whose contract it is and what each person pays per month."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Contract, Project, ProjectIdentifier, TaxPerson
from app.services.contract_people import INCOME, NOBODY, SELF, People, Somebody, person_of
from tests.next_pages import make_tribe, signed_in

PEOPLE = People(
    persons=[
        Somebody(SELF, "Anna", ("Anna Sonntag-Berg", "Anna Sonntag")),
        Somebody("ben", "Ben", ("Ben Sonntag",)),
        Somebody("taxperson:1", "Gerda Berg", ("Gerda Berg", "Hans Berg")),
    ],
    associations={7: Somebody("property:7", "WEG Gartenweg 5")},
    owners={8: "taxperson:1", 9: SELF},
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fields", "keys"),
    [
        ({"holder": "Anna Sonntag-Berg"}, (SELF,)),
        ({"holder": "SONNTAG, ANNA"}, (SELF,)),
        ({"holder": "A. Sonntag-Berg"}, (SELF,)),
        ({"holder": "annasonntag"}, (SELF,)),
        ({"holder": "Hans Berg"}, ("taxperson:1",)),
        ({"holder": "Anna Sonntag und Ben Sonntag"}, (SELF, "ben")),
        ({"holder": "Carla Sonntag"}, (NOBODY,)),
        ({"holder": "Olaf Fremd"}, (NOBODY,)),
        ({}, (NOBODY,)),
        ({"project_id": 8}, ("taxperson:1",)),
        ({"project_id": 9}, (SELF,)),
        ({"project_id": 8, "holder": "Anna Sonntag"}, (SELF,)),
        # Power for the building is a cost of the association; what an owner pays to it is the owner's.
        ({"project_id": 7, "holder": "Anna Sonntag", "category": "energy"}, ("property:7",)),
        ({"project_id": 7, "holder": "Anna Sonntag", "name": "Hausgeld WEG"}, (SELF,)),
        ({"project_id": 7, "holder": "WEG Gartenweg 5", "category": "home"}, ("property:7",)),
        # Rent that comes in.
        ({"provider": "Anna Sonntag", "holder": "Olaf Fremd"}, (INCOME,)),
        ({"provider": "Anna Sonntag", "holder": "Anna Sonntag"}, (SELF,)),
        ({"holder": "Anna Sonntag", "person_key": "ben"}, ("ben",)),
        ({"holder": "Anna Sonntag", "person_key": "taxperson:99"}, (SELF,)),  # that person is gone
    ],
)
def test_the_holder_says_whose_contract_it_is(fields: dict, keys: tuple) -> None:
    assert person_of(Contract(**{"provider": "Stadtwerke", "category": "energy", **fields}), PEOPLE) == keys


@pytest.mark.unit
def test_an_initial_that_fits_two_people_names_nobody() -> None:
    people = People(persons=[Somebody("a", "Anna", ("Anna Berg",)), Somebody("b", "Alma", ("Alma Berg",))])
    assert person_of(Contract(provider="X", holder="A. Berg"), people) == (NOBODY,)


@pytest.mark.integration
def test_monthly_costs_by_person(client: TestClient, db_session: Session, monkeypatch) -> None:
    for name in ("multi_user_enabled", "auth_enabled"):
        monkeypatch.setattr(settings, name, True)
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "others", {"olaf": "Olaf Fremd"}, admin="olaf")
    mother = TaxPerson(owner_id="anna", name="Gerda Berg")
    theirs = TaxPerson(owner_id="olaf", name="Ina Fremd")
    house = Project(owner_id="anna", name="WEG Gartenweg 5", kind="association", status="active")
    db_session.add_all([mother, theirs, house])
    db_session.flush()
    db_session.add(ProjectIdentifier(project_id=house.id, kind="address", value="Gartenweg 5", value_key="gartenweg5"))

    def add(holder: str | None, cents: int, owner: str = "anna", **more) -> Contract:
        fields = {"provider": "Seewerke", "status": "active", "source": "ai", "currency": "EUR", **more}
        contract = Contract(
            owner_id=owner, provider_key="x", holder=holder, price_cents=cents, period="month", **fields
        )
        db_session.add(contract)
        return contract

    mine = add("Anna Sonntag", 1000)
    add("Ben Sonntag", 2000)
    add("Gerda Berg", 3000)
    add("Anna Sonntag", 4000, category="energy", project_id=house.id)
    add("Olaf Fremd", 90000, provider="Anna Sonntag")  # a tenant
    add("Anna Sonntag", 5000, currency="USD")
    add("Anna Sonntag", 6000, status="suggested")
    add("Olaf Fremd", 7000, owner="olaf")
    db_session.commit()

    with signed_in(client, "anna"):
        data = client.get("/api/contracts").json()
        assert [(one["name"], one["monthly_cents"], one["income"]) for one in data["by_person"]] == [
            ("Anna Sonntag", 1000, False),
            ("Ben Sonntag", 2000, False),
            ("Gerda Berg", 3000, False),
            ("WEG Gartenweg 5", 4000, False),
            ("", 90000, True),
        ]
        assert data["monthly_total_cents"] == 10000
        url = f"/api/contracts/{mine.id}"
        assert client.patch(url, json={"person_key": "olaf"}).status_code == 422
        assert client.patch(url, json={"person_key": f"taxperson:{theirs.id}"}).status_code == 422
        assert client.patch(url, json={"person_key": "ben"}).status_code == 200
        rows = {one["id"]: one for one in client.get("/api/contracts").json()["contracts"]}
        assert rows[mine.id]["person"] == "ben"
    db_session.refresh(mine)
    assert mine.source == "ai"  # prices and dates still follow the letters
