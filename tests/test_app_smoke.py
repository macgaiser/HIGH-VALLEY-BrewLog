"""Rauchtest durch die echte App (HTTP): Anmeldung und die wichtigsten Seiten."""

import pytest
from fastapi.testclient import TestClient

AUTH = ("tester", "test-passwort-123")


@pytest.fixture(scope="module")
def client():
    from app.main import app

    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_ohne_anmeldung_401(client):
    assert client.get("/batches").status_code == 401


def test_falsches_passwort_401(client):
    assert client.get("/batches", auth=("tester", "falsch")).status_code == 401


def test_standard_zugang_funktioniert_nicht(client):
    assert client.get("/batches", auth=("admin", "brewlog")).status_code == 401


@pytest.mark.parametrize("path", ["/batches", "/inventory", "/settings", "/statistics", "/batches/new", "/inventory/new"])
def test_seiten_laden(client, path):
    assert client.get(path, auth=AUTH).status_code == 200


def test_lager_anlegen_zubuchen_und_anzeigen(client):
    r = client.post(
        "/inventory/new",
        auth=AUTH,
        data={"category": "malz", "name": "Testmalz", "unit": "kg", "initial_amount": "5", "color_ebc": "3,5"},
    )
    assert r.status_code == 303
    item_id = 1
    assert client.post(f"/inventory/{item_id}/restock", auth=AUTH, data={"amount": "2", "note": "Test"}).status_code == 303
    page = client.get(f"/inventory/{item_id}", auth=AUTH)
    assert page.status_code == 200
    assert "Testmalz" in page.text and "7.0 kg" in page.text


def test_sud_anlegen_ansehen_und_etikett(client):
    r = client.post(
        "/batches/new",
        auth=AUTH,
        data={
            "batch_number": "1",
            "name": "Rauchtest-Sud",
            "target_volume_l": "20",
            "target_og_plato": "12",
            "grain_inventory_id": "1",
            "grain_malt_name": "",
            "grain_amount_kg": "4",
            "grain_color_ebc": "",
        },
    )
    assert r.status_code == 303
    detail = client.get("/batches/1", auth=AUTH)
    assert detail.status_code == 200 and "Rauchtest-Sud" in detail.text
    label = client.get("/batches/1/label", auth=AUTH)
    assert label.status_code == 200 and "Rauchtest-Sud" in label.text
    assert client.get("/batches/1/edit", auth=AUTH).status_code == 200
    assert client.get("/statistics", auth=AUTH).status_code == 200


def test_neuer_sud_hinweis_nennt_die_tage_fuer_automatisches_einfrieren(client):
    from app.batch_calc import AUTO_LOCK_AGE_DAYS

    text = client.get("/batches/new", auth=AUTH).text
    assert f"Brautag-Alter von {AUTO_LOCK_AGE_DAYS} Tagen" in text


def test_vorlage_brautag_zeitplan_hat_keine_zeiten(client):
    import re

    for path in ("/batches/new", "/settings"):
        text = client.get(path, auth=AUTH).text
        werte = re.findall(r'name="task_duration_min" value="([^"]*)"', text)
        assert werte, f"keine Zeitplan-Zeilen auf {path}"
        assert all(w == "" for w in werte), f"Zeiten in der Vorlage auf {path}: {werte}"


def test_sud_ansicht_hat_bleistifte_und_info_boxen_statt_klick_hinweisen(client):
    text = client.get("/batches/1", auth=AUTH).text
    assert text.count('class="row-edit-link"') >= 3
    assert "Auf eine Zeile klicken" not in text and "Auf die Zeile klicken" not in text
    for info_id in ("ferm-hint", "boil-og-hint"):
        assert f'data-info-toggle="{info_id}"' in text and f'id="{info_id}"' in text


def test_etikett_zentriert_das_logo_optisch(client):
    text = client.get("/batches/1/label", auth=AUTH).text
    assert "centerLabelLogo" in text


def test_wasserbehandlung_mehrere_zusaetze_speichern_anzeigen_und_kopieren(client):
    r = client.post(
        "/batches/new",
        auth=AUTH,
        data={
            "batch_number": "2",
            "name": "Wasser-Sud",
            "target_volume_l": "20",
            "water_name": ["Milchsäure 80 %", "Natron (Natriumhydrogencarbonat)", "Meersalz", ""],
            "water_amount": ["3,5", "1.2", "0.8", ""],
            "water_unit": ["ml", "g", "g", "g"],
        },
    )
    assert r.status_code == 303
    detail = client.get(r.headers["location"], auth=AUTH).text
    assert "Milchsäure 80 %" in detail and "3.5 ml" in detail
    assert "Natron" in detail and "1.2 g" in detail and "Meersalz" in detail
    edit = client.get(r.headers["location"] + "/edit", auth=AUTH).text
    assert edit.count('name="water_name"') == 4  # 3 Zeilen + Vorlage
    assert 'list="water-additives"' in edit and 'name="lactic_acid_80_ml"' not in edit
    batch_id = r.headers["location"].rstrip("/").rsplit("/", 1)[-1]
    copy = client.post(f"/batches/{batch_id}/copy", auth=AUTH)
    assert copy.status_code == 303
    assert "Meersalz" in client.get(copy.headers["location"], auth=AUTH).text


def test_alte_milchsaeure_wird_in_wasserbehandlung_uebernommen(client):
    from sqlmodel import Session, select

    from app.database import _move_lactic_acid_to_water_treatments, engine
    from app.models import Batch, WaterTreatment

    with Session(engine) as session:
        batch = Batch(batch_number=99, name="Altbestand", lactic_acid_80_ml=4.0)
        session.add(batch)
        session.commit()
        _move_lactic_acid_to_water_treatments(session)
        _move_lactic_acid_to_water_treatments(session)  # zweimal: keine Doppelung
        session.refresh(batch)
        rows = session.exec(select(WaterTreatment).where(WaterTreatment.batch_id == batch.id)).all()
        assert [(w.name, w.amount, w.unit) for w in rows] == [("Milchsäure 80 %", 4.0, "ml")]
        assert batch.lactic_acid_80_ml is None


def test_malzmengen_in_der_sud_ansicht_mit_zwei_nachkommastellen(client):
    r = client.post(
        "/batches/new",
        auth=AUTH,
        data={"batch_number": "3", "name": "Malz-Sud", "target_volume_l": "20", "grain_malt_name": ["Testmalz"], "grain_amount_kg": ["4.25"], "grain_color_ebc": ["10"], "grain_inventory_id": [""]},
    )
    text = client.get(r.headers["location"], auth=AUTH).text
    assert "4.25 kg" in text and "Schüttung (4.25 kg)" in text
