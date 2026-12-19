import re
from datetime import date, datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlmodel import Session, select

from app import formulas
from app.batch_calc import (
    AUTO_LOCK_AGE_DAYS,
    apply_frozen_cost,
    auto_lock_cost,
    compute_metrics,
    CARBONATION_NAMES,
    carbonation_rows,
    grain_pie_rows,
    resolve_color_hex,
)
from app.beerxml import BeerXmlParseError, build_recipe_xml, create_batch_from_recipe, find_inventory_item, parse_recipes_xml
from app.database import get_session
from app.inventory import sync_batch_deductions
from app.models import (
    BackgroundImage,
    Batch,
    BatchComment,
    BeerStyle,
    BorderGraphic,
    BrewDayTask,
    CarbonationEntry,
    DefaultBrewDayTask,
    DryHopAddition,
    FermentationLogEntry,
    GrainAddition,
    HopAddition,
    HopAdditionType,
    InventoryCategory,
    InventoryItem,
    InventoryTransaction,
    Logo,
    MashStep,
    WaterTreatment,
    Settings,
    WaterProfile,
    YeastAddition,
)
from app.templating import templates

router = APIRouter(prefix="/batches", tags=["batches"])

# Ab diesem Alter des Brautags wird "Lagerbuchung sperren" im Bearbeiten-
# Formular vorausgewaehlt (aendert nichts an bereits gespeicherten Suden,
# nur ein Vorschlag beim naechsten Oeffnen - wird erst mit dem Speichern
# wirksam und laesst sich vorher jederzeit wieder abwaehlen). Derselbe
# Schwellwert wie AUTO_LOCK_AGE_DAYS (batch_calc.py) fuer "Kosten
# einfrieren" - dort greift die Sperre aber automatisch, ohne manuelles
# Speichern (siehe batch_detail unten).
INVENTORY_LOCK_SUGGESTION_AGE_DAYS = AUTO_LOCK_AGE_DAYS

# Vorschlaege fuer die Wasserbehandlung (Name -> Einheit); eigene Namen lassen
# sich im Formular frei eintragen.
WATER_ADDITIVES = {
    "Milchsäure 80 %": "ml",
    "Phosphorsäure 85 %": "ml",
    "Natron (Natriumhydrogencarbonat)": "g",
    "Meersalz": "g",
    "Kochsalz": "g",
    "Gips (Calciumsulfat)": "g",
    "Calciumchlorid": "g",
    "Bittersalz (Magnesiumsulfat)": "g",
    "Campden (Kaliumdisulfit)": "g",
}
WATER_UNITS = ["ml", "g", "Stk."]

MASH_STEP_NAMES = [
    "Einmaischen",
    "1. Rast",
    "2. Rast",
    "3. Rast",
    "4. Rast",
    "5. Rast",
    "6. Rast",
    "Abmaischen",
]


def _f(value: str | None) -> float | None:
    if value is None or value.strip() == "":
        return None
    return float(value.replace(",", "."))


def _d(value: str | None) -> date | None:
    if value is None or value.strip() == "":
        return None
    return date.fromisoformat(value)


def _parse_row_checkboxes(raw_values: list[str]) -> list[bool]:
    """Ein nicht angehaktes Formular-Checkbox-Feld wird beim Absenden komplett
    weggelassen, statt "false" zu liefern - dadurch waere bei mehreren Zeilen
    die Reihenfolge in getlist() nicht mehr an die Zeilenposition gekoppelt.
    Jede Zeile rendert daher zusaetzlich ein verstecktes Feld mit Wert
    "false" direkt vor der Checkbox (Wert "true"): so liefert jede Zeile
    garantiert 1 (nicht angehakt) oder 2 (angehakt) Eintraege in fester
    Reihenfolge, aus denen sich hier wieder ein bool pro Zeile ergibt."""
    result = []
    i = 0
    n = len(raw_values)
    while i < n:
        i += 1  # das feste "false" der Zeile ueberspringen
        if i < n and raw_values[i] == "true":
            result.append(True)
            i += 1
        else:
            result.append(False)
    return result


def _inventory_options(session: Session) -> dict[str, list[InventoryItem]]:
    items = session.exec(select(InventoryItem).order_by(InventoryItem.name)).all()
    return {
        "malz": [i for i in items if i.category == InventoryCategory.malz],
        "hopfen": [i for i in items if i.category == InventoryCategory.hopfen],
        "hefe": [i for i in items if i.category == InventoryCategory.hefe],
        "sonstiges": [i for i in items if i.category == InventoryCategory.sonstiges],
    }


def _resolve_ingredient_name(session: Session, manual_name: str, inventory_item_id: int | None) -> str:
    """Der Lagerartikel ist der Normalfall (Auswahl links) - ist einer
    ausgewaehlt, bestimmt dessen Name die Zutat, auch wenn im "Alternative"-
    Feld noch Text von einer frueheren Auswahl steht (sonst wuerde ein
    Wechsel des Lagerartikels ohne manuelles Leeren dieses Felds stillschweigend
    ignoriert). Die manuelle Eingabe zaehlt nur, wenn kein Lagerartikel
    ausgewaehlt ist - fuer Zutaten, die nicht im Lager sind."""
    if inventory_item_id:
        item = session.get(InventoryItem, inventory_item_id)
        if item:
            return item.name
    return manual_name.strip()


@router.get("")
def batch_list(
    request: Request,
    q: str = "",
    fermentation_type: str = "",
    ingredient_ids: list[int] = Query(default=[]),
    session: Session = Depends(get_session),
):
    stmt = select(Batch).order_by(Batch.batch_number.desc())
    batches = session.exec(stmt).all()
    if fermentation_type:
        batches = [b for b in batches if b.fermentation_type == fermentation_type]
    if q:
        ql = q.lower()

        def matches(b: Batch) -> bool:
            if ql in str(b.batch_number) or ql in (b.name or "").lower() or ql in (b.style or "").lower():
                return True
            if any(ql in (g.malt_name or "").lower() for g in b.grain_additions):
                return True
            if any(ql in (h.hop_name or "").lower() for h in b.hop_additions):
                return True
            if any(ql in (d.hop_name or "").lower() for d in b.dry_hop_additions):
                return True
            if any(ql in (y.yeast_name or "").lower() for y in b.yeast_additions):
                return True
            return False

        batches = [b for b in batches if matches(b)]

    if ingredient_ids:
        wanted_ids = set(ingredient_ids)

        def used_ingredient_ids(b: Batch) -> set[int]:
            used: set[int] = set()
            for g in b.grain_additions:
                if g.inventory_item_id:
                    used.add(g.inventory_item_id)
            for h in b.hop_additions:
                if h.inventory_item_id:
                    used.add(h.inventory_item_id)
            for d in b.dry_hop_additions:
                if d.inventory_item_id:
                    used.add(d.inventory_item_id)
            for y in b.yeast_additions:
                if y.inventory_item_id:
                    used.add(y.inventory_item_id)
            return used

        # Kombination: der Sud muss ALLE ausgewählten Zutaten enthalten, nicht
        # nur irgendeine davon.
        batches = [b for b in batches if wanted_ids.issubset(used_ingredient_ids(b))]

    settings = session.get(Settings, 1)
    og_display: dict[int, float] = {}
    color_hex: dict[int, str] = {}
    ibu_display: dict[int, float] = {}
    abv_display: dict[int, str] = {}
    for b in batches:
        if b.post_boil_brix:
            og_display[b.id] = round(b.post_boil_brix / settings.wort_correction_factor, 1)
        elif b.target_og_plato:
            og_display[b.id] = round(b.target_og_plato, 1)
        hex_value = resolve_color_hex(b)
        if hex_value:
            color_hex[b.id] = hex_value
        metrics = compute_metrics(b, settings)
        if metrics.ibu_total:
            ibu_display[b.id] = metrics.ibu_total
        if metrics.abv_display:
            abv_display[b.id] = metrics.abv_display

    return templates.TemplateResponse(
        "batch_list.html",
        {
            "request": request,
            "batches": batches,
            "q": q,
            "fermentation_type": fermentation_type,
            "ingredient_ids": ingredient_ids,
            "inventory": _inventory_options(session),
            "og_display": og_display,
            "color_hex": color_hex,
            "ibu_display": ibu_display,
            "abv_display": abv_display,
        },
    )


@router.get("/compare")
def batch_compare(request: Request, ids: list[int] = Query(default=[]), session: Session = Depends(get_session)):
    # Muss vor der "/{batch_id}"-Route stehen (sonst versucht FastAPI
    # "compare" als batch_id zu parsen und liefert einen 422-Fehler statt
    # diese Route zu treffen).
    # Auswahl passiert auf der Sud-Übersicht selbst (Checkbox je Zeile, dort
    # auch Suche/Filter verfuegbar) - diese Route bekommt nur noch die
    # ausgewaehlten IDs und muss nicht mehr alle Sude laden.
    selected_ids = set(ids)
    selected = []
    if selected_ids:
        by_id = {b.id: b for b in session.exec(select(Batch).where(Batch.id.in_(selected_ids))).all()}
        # Reihenfolge/Deduplizierung anhand der Query-Parameter-Reihenfolge,
        # nicht anhand der DB-Reihenfolge.
        seen: set[int] = set()
        for i in ids:
            if i in by_id and i not in seen:
                selected.append(by_id[i])
                seen.add(i)
    max_counts = {
        "grain": max((len(b.grain_additions) for b in selected), default=0),
        "mash": max((len(b.mash_steps) for b in selected), default=0),
        "hops": max((len(b.hop_additions) for b in selected), default=0),
        "yeast": max((len(b.yeast_additions) for b in selected), default=0),
        "dryhop": max((len(b.dry_hop_additions) for b in selected), default=0),
        "carb": max((len(b.carbonation_entries) for b in selected), default=0),
        "schedule": max((len(b.brew_day_tasks) for b in selected), default=0),
    }
    return templates.TemplateResponse(
        "batch_compare.html",
        {
            "request": request,
            "selected": selected,
            "max_counts": max_counts,
        },
    )


@router.get("/new")
def batch_new_form(request: Request, session: Session = Depends(get_session)):
    next_number = (session.exec(select(Batch.batch_number).order_by(Batch.batch_number.desc())).first() or 0) + 1
    default_tasks = session.exec(select(DefaultBrewDayTask).order_by(DefaultBrewDayTask.position)).all()
    beer_styles = session.exec(select(BeerStyle).order_by(BeerStyle.position)).all()
    water_profiles = session.exec(select(WaterProfile).order_by(WaterProfile.name)).all()
    return templates.TemplateResponse(
        "batch_form.html",
        {
            "request": request,
            "batch": None,
            "next_number": next_number,
            "default_tasks": default_tasks,
            "mash_step_names": MASH_STEP_NAMES,
            "water_additives": WATER_ADDITIVES,
            "water_units": WATER_UNITS,
            "inventory": _inventory_options(session),
            "hop_types": list(HopAdditionType),
            "ebc_color_table": formulas.ebc_color_table(),
            "auto_lock_age_days": AUTO_LOCK_AGE_DAYS,
            "beer_styles": beer_styles,
            "water_profiles": water_profiles,
        },
    )


@router.post("/import-beerxml")
async def batch_import_beerxml(request: Request, session: Session = Depends(get_session), file: UploadFile = File(...)):
    """Spontaner Einzel-Import beim Neuanlegen eines Suds: importiert nur das
    ERSTE Rezept aus der Datei und leitet direkt auf dessen Bearbeiten-Seite
    weiter, wo Brautag/Messwerte ergänzt werden können. Für den Bulk-Import
    einer ganzen Rezept-Bibliothek auf einmal siehe /settings/import-beerxml.
    Gibt es Zutaten ohne Lagerartikel-Treffer, wird statt direkt weiterzuleiten
    erst die "Neue Lagerartikel"-Zwischenseite gezeigt (siehe
    _new_items_response unten) - der Sud selbst ist zu diesem Zeitpunkt
    bereits angelegt (mit gesperrter Lagerbuchung)."""
    data = await file.read()
    try:
        recipes = parse_recipes_xml(data)
    except BeerXmlParseError as exc:
        return RedirectResponse(f"/batches/new?error={quote(str(exc))}", status_code=303)

    next_number = (session.exec(select(Batch.batch_number).order_by(Batch.batch_number.desc())).first() or 0) + 1
    batch, unmatched = create_batch_from_recipe(session, recipes[0], next_number)
    msg = "Rezept importiert – bitte Brautag und Messwerte ergänzen."
    return_url = f"/batches/{batch.id}/edit?success={quote(msg)}"
    if unmatched:
        return _new_items_response(request, [batch.id], unmatched, return_url)
    return RedirectResponse(return_url, status_code=303)


def _new_items_response(request: Request, batch_ids: list[int], unmatched, return_url: str):
    """Rendert die "Neue Lagerartikel aus Import"-Zwischenseite, gemeinsam
    genutzt vom spontanen Einzel-Import hier und vom Bulk-Import unter
    /settings/import-beerxml."""
    return templates.TemplateResponse(
        "beerxml_new_items.html",
        {
            "request": request,
            "batch_ids": batch_ids,
            "suggestions": unmatched,
            "return_url": return_url,
        },
    )


@router.post("/import-beerxml/apply-new-items")
async def batch_import_apply_new_items(request: Request, session: Session = Depends(get_session)):
    """Verarbeitet die Auswahl von der "Neue Lagerartikel"-Zwischenseite:
    legt fuer jede ausgewaehlte Zutat einen neuen Lagerartikel an (Bestand 0)
    und verknuepft ihn nachtraeglich mit allen Zutatenzeilen gleichen Namens
    (innerhalb der passenden Kategorie) in den zuvor importierten Suden."""
    form = await request.form()
    batch_ids = [int(v) for v in form.getlist("batch_id")]
    return_url = form.get("return_url") or "/batches"

    categories = form.getlist("category")
    names = form.getlist("name")
    units = form.getlist("unit")
    specs = form.getlist("spec")
    accepted = _parse_row_checkboxes(form.getlist("accept_flag"))

    for category_value, name, unit, spec, accept in zip(categories, names, units, specs, accepted):
        name = name.strip()
        if not accept or not name:
            continue
        category = InventoryCategory(category_value)
        # Schutz gegen ein versehentliches Doppel-Absenden (z.B. Zurueck-
        # Button): existiert bereits ein Lagerartikel mit diesem Namen in
        # der Kategorie, wird darauf verlinkt statt ein Duplikat anzulegen.
        item = find_inventory_item(session, category, name)
        if not item:
            item = InventoryItem(
                category=category,
                name=name,
                spec=spec.strip() if category == InventoryCategory.hopfen else "",
                unit=unit.strip() or ("kg" if category == InventoryCategory.malz else "g"),
                amount=0,
            )
            session.add(item)
            session.commit()
            session.refresh(item)

        name_norm = name.lower()
        if category == InventoryCategory.malz:
            for b_id in batch_ids:
                for g in session.exec(select(GrainAddition).where(GrainAddition.batch_id == b_id)).all():
                    if (g.malt_name or "").strip().lower() == name_norm:
                        g.inventory_item_id = item.id
                        session.add(g)
        elif category == InventoryCategory.hopfen:
            for b_id in batch_ids:
                for h in session.exec(select(HopAddition).where(HopAddition.batch_id == b_id)).all():
                    if (h.hop_name or "").strip().lower() == name_norm:
                        h.inventory_item_id = item.id
                        session.add(h)
                for dh in session.exec(select(DryHopAddition).where(DryHopAddition.batch_id == b_id)).all():
                    if (dh.hop_name or "").strip().lower() == name_norm:
                        dh.inventory_item_id = item.id
                        session.add(dh)
        elif category == InventoryCategory.hefe:
            for b_id in batch_ids:
                for y in session.exec(select(YeastAddition).where(YeastAddition.batch_id == b_id)).all():
                    if (y.yeast_name or "").strip().lower() == name_norm:
                        y.inventory_item_id = item.id
                        session.add(y)
        session.commit()

    return RedirectResponse(return_url, status_code=303)


async def _apply_form_to_batch(batch: Batch, form, session: Session) -> None:
    batch.batch_number = int(form.get("batch_number"))
    batch.name = form.get("name", "").strip()
    batch.style = form.get("style", "").strip()
    batch.fermentation_type = form.get("fermentation_type", "").strip()
    batch.brew_date = _d(form.get("brew_date"))
    batch.bottling_date = _d(form.get("bottling_date"))
    batch.inventory_deduction_locked = form.get("inventory_deduction_locked") == "on"
    batch.cost_locked = form.get("cost_locked") == "on"
    batch.target_volume_l = _f(form.get("target_volume_l"))
    batch.color_ebc = _f(form.get("color_ebc"))
    batch.main_water_l = _f(form.get("main_water_l"))
    batch.sparge_water_l = _f(form.get("sparge_water_l"))
    water_profile_id = form.get("water_profile_id")
    batch.water_profile_id = int(water_profile_id) if water_profile_id else None
    batch.boil_time_min = _f(form.get("boil_time_min"))
    batch.carbonation_ferm_temp_c = _f(form.get("carbonation_ferm_temp_c"))
    batch.target_og_plato = _f(form.get("target_og_plato"))
    # pre_lauter_brix/post_lauter_brix/post_lauter_volume_l/water_adjustment_l/
    # post_boil_brix/post_boil_volume_l werden bewusst NICHT hier gesetzt -
    # die werden über die eigenen Mess-Kacheln auf der Sud-Detailseite
    # gepflegt (siehe /measurements/lautering und /measurements/boil unten),
    # nicht über dieses Formular, damit ein Speichern hier ihre Werte nicht
    # loescht.
    batch.updated_at = datetime.utcnow()
    session.add(batch)
    session.commit()
    session.refresh(batch)

    # Maischplan-Kommentare werden in der Sud-Ansicht gepflegt (nicht hier im
    # Formular), muessen das Loeschen+Neuanlegen der Zeilen unten also
    # ueberleben - nur ueber die Position zuordenbar, da die Zeilen dabei
    # ihre ID verlieren.
    old_mash_comments = [s.comment for s in sorted(batch.mash_steps, key=lambda s: s.position)]

    # Bestehende Unterlisten ersetzen (einfacher & robuster als Diffs)
    for existing in list(batch.grain_additions):
        session.delete(existing)
    for existing in list(batch.mash_steps):
        session.delete(existing)
    for existing in list(batch.water_treatments):
        session.delete(existing)
    for existing in list(batch.hop_additions):
        session.delete(existing)
    for existing in list(batch.yeast_additions):
        session.delete(existing)
    for existing in list(batch.dry_hop_additions):
        session.delete(existing)
    for existing in list(batch.carbonation_entries):
        session.delete(existing)
    for existing in list(batch.brew_day_tasks):
        session.delete(existing)
    session.flush()

    names = form.getlist("grain_malt_name")
    amounts = form.getlist("grain_amount_kg")
    inv_ids = form.getlist("grain_inventory_id")
    ebcs = form.getlist("grain_color_ebc")
    for i in range(len(names)):
        inv_id = int(inv_ids[i]) if i < len(inv_ids) and inv_ids[i] else None
        if not names[i].strip() and not inv_id:
            continue
        session.add(
            GrainAddition(
                batch_id=batch.id,
                position=i,
                malt_name=_resolve_ingredient_name(session, names[i], inv_id),
                amount_kg=_f(amounts[i]) or 0,
                inventory_item_id=inv_id,
                # Manuelle EBC nur ohne Lagerartikel - sonst gilt dessen Eigenfarbe.
                color_ebc=None if inv_id else (_f(ebcs[i]) if i < len(ebcs) else None),
            )
        )

    names = form.getlist("water_name")
    amounts = form.getlist("water_amount")
    units = form.getlist("water_unit")
    for i, name in enumerate(names):
        if not name.strip():
            continue
        unit = units[i] if i < len(units) and units[i] in WATER_UNITS else WATER_ADDITIVES.get(name.strip(), "g")
        session.add(
            WaterTreatment(
                batch_id=batch.id,
                position=i,
                name=name.strip(),
                amount=_f(amounts[i]) if i < len(amounts) else None,
                unit=unit,
            )
        )

    names = form.getlist("mash_name")
    temps = form.getlist("mash_temperature_c")
    durations = form.getlist("mash_duration_min")
    for i, name in enumerate(names):
        if not name.strip():
            continue
        session.add(
            MashStep(
                batch_id=batch.id,
                position=i,
                name=name.strip(),
                temperature_c=_f(temps[i]) if i < len(temps) else None,
                duration_min=_f(durations[i]) if i < len(durations) else None,
                comment=old_mash_comments[i] if i < len(old_mash_comments) else "",
            )
        )

    names = form.getlist("hop_name")
    alphas = form.getlist("hop_alpha")
    hop_amounts = form.getlist("hop_amount_g")
    times = form.getlist("hop_time_min")
    hop_temps = form.getlist("hop_temperature_c")
    types = form.getlist("hop_type")
    hop_inv_ids = form.getlist("hop_inventory_id")
    show_flags = _parse_row_checkboxes(form.getlist("hop_show_on_label"))
    for i in range(len(names)):
        hop_inv_id = int(hop_inv_ids[i]) if i < len(hop_inv_ids) and hop_inv_ids[i] else None
        if not names[i].strip() and not hop_inv_id:
            continue
        alpha = _f(alphas[i]) if i < len(alphas) else None
        session.add(
            HopAddition(
                batch_id=batch.id,
                position=i,
                hop_name=_resolve_ingredient_name(session, names[i], hop_inv_id),
                alpha_acid_percent=round(alpha, 1) if alpha is not None else None,
                amount_g=_f(hop_amounts[i]) or 0,
                time_min=_f(times[i]) if i < len(times) else None,
                temperature_c=_f(hop_temps[i]) if i < len(hop_temps) else None,
                addition_type=HopAdditionType(types[i]) if i < len(types) and types[i] else HopAdditionType.kochen,
                inventory_item_id=hop_inv_id,
                show_on_label=show_flags[i] if i < len(show_flags) else True,
            )
        )

    names = form.getlist("yeast_name")
    generations = form.getlist("yeast_generation")
    yeast_amounts = form.getlist("yeast_amount")
    yeast_units = form.getlist("yeast_unit")
    yeast_temps = form.getlist("yeast_temperature_c")
    yeast_comments = form.getlist("yeast_comment")
    yeast_inv_ids = form.getlist("yeast_inventory_id")
    for i in range(len(names)):
        yeast_inv_id = int(yeast_inv_ids[i]) if i < len(yeast_inv_ids) and yeast_inv_ids[i] else None
        if not names[i].strip() and not yeast_inv_id:
            continue
        session.add(
            YeastAddition(
                batch_id=batch.id,
                position=i,
                yeast_name=_resolve_ingredient_name(session, names[i], yeast_inv_id),
                generation_label=generations[i].strip() if i < len(generations) else "",
                amount=_f(yeast_amounts[i]) if i < len(yeast_amounts) else None,
                unit=yeast_units[i].strip() if i < len(yeast_units) and yeast_units[i] else "g",
                pitch_temperature_c=_f(yeast_temps[i]) if i < len(yeast_temps) else None,
                comment=yeast_comments[i].strip() if i < len(yeast_comments) else "",
                inventory_item_id=yeast_inv_id,
            )
        )

    names = form.getlist("dryhop_name")
    timings = form.getlist("dryhop_timing")
    dryhop_amounts = form.getlist("dryhop_amount_g")
    dryhop_inv_ids = form.getlist("dryhop_inventory_id")
    for i in range(len(names)):
        dryhop_inv_id = int(dryhop_inv_ids[i]) if i < len(dryhop_inv_ids) and dryhop_inv_ids[i] else None
        if not names[i].strip() and not dryhop_inv_id:
            continue
        session.add(
            DryHopAddition(
                batch_id=batch.id,
                position=i,
                hop_name=_resolve_ingredient_name(session, names[i], dryhop_inv_id),
                timing_label=timings[i].strip() if i < len(timings) else "",
                amount_g=_f(dryhop_amounts[i]) or 0,
                inventory_item_id=dryhop_inv_id,
            )
        )

    kinds = form.getlist("carb_kind")
    sugars = form.getlist("carb_sugar_g")
    bottles = form.getlist("carb_bottle_l")
    pressures = form.getlist("carb_pressure_bar")
    temps = form.getlist("carb_temperature_c")

    def _at(values: list[str], i: int) -> str:
        return values[i] if i < len(values) else ""

    for i in range(max(len(kinds), len(sugars))):
        kind = _at(kinds, i) if _at(kinds, i) in ("keg", "traubenzucker") else "zucker"
        if kind == "keg":
            pressure = _f(_at(pressures, i))
            if pressure is None:
                continue
            session.add(
                CarbonationEntry(
                    batch_id=batch.id,
                    position=i,
                    kind="keg",
                    label="Keg",
                    pressure_bar=pressure,
                    temperature_c=_f(_at(temps, i)),
                )
            )
        else:
            if not _at(sugars, i).strip():
                continue
            session.add(
                CarbonationEntry(
                    batch_id=batch.id,
                    position=i,
                    sugar_g=_f(_at(sugars, i)) or 0,
                    bottle_volume_l=_f(_at(bottles, i)) or 0.5,
                    kind=kind,
                    label=CARBONATION_NAMES[kind],
                )
            )

    task_names = form.getlist("task_name")
    task_durations = form.getlist("task_duration_min")
    task_notes = form.getlist("task_note")
    task_starts = form.getlist("task_start_time")
    task_ends = form.getlist("task_end_time")
    for i, name in enumerate(task_names):
        if not name.strip():
            continue
        session.add(
            BrewDayTask(
                batch_id=batch.id,
                position=i,
                task_name=name.strip(),
                start_time=task_starts[i].strip() or None if i < len(task_starts) else None,
                end_time=task_ends[i].strip() or None if i < len(task_ends) else None,
                planned_duration_min=_f(task_durations[i]) if i < len(task_durations) else None,
                note=task_notes[i].strip() if i < len(task_notes) else "",
            )
        )

    session.commit()
    session.refresh(batch)

    # Kosten-Schnappschuss (siehe Batch.cost_locked/batch_calc.apply_frozen_
    # cost): erst NACH dem Speichern der Zutatenzeilen oben berechnen, damit
    # er die gerade eingegebenen Mengen/Verknüpfungen dieses Speicherns
    # widerspiegelt. Wird bei jedem Speichern mit angehaktem Haken neu
    # erstellt (schützt vor künftigen Preisänderungen im Lager, nicht vor
    # eigenen Korrekturen an diesem Sud); beim Abwählen wird er verworfen.
    if batch.cost_locked:
        settings = session.get(Settings, 1)
        snapshot = compute_metrics(batch, settings)
        batch.frozen_total_cost = snapshot.total_cost
        batch.frozen_cost_is_incomplete = snapshot.cost_is_incomplete
    else:
        batch.frozen_total_cost = None
        batch.frozen_cost_is_incomplete = None
    session.add(batch)
    session.commit()

    sync_batch_deductions(session, batch)


@router.post("/new")
async def batch_create(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    batch = Batch(batch_number=int(form.get("batch_number")))
    await _apply_form_to_batch(batch, form, session)
    return RedirectResponse(f"/batches/{batch.id}", status_code=303)


@router.get("/{batch_id}")
def batch_detail(batch_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    settings = session.get(Settings, 1)
    if batch and auto_lock_cost(batch, settings, date.today()):
        session.add(batch)
        session.commit()
    metrics = compute_metrics(batch, settings)
    apply_frozen_cost(batch, metrics)
    prev_batch = None
    next_batch = None
    if batch:
        prev_batch = session.exec(
            select(Batch).where(Batch.batch_number < batch.batch_number).order_by(Batch.batch_number.desc())
        ).first()
        next_batch = session.exec(
            select(Batch).where(Batch.batch_number > batch.batch_number).order_by(Batch.batch_number.asc())
        ).first()
    return templates.TemplateResponse(
        "batch_detail.html",
        {
            "request": request,
            "batch": batch,
            "m": metrics,
            "grain_rows": grain_pie_rows(batch) if batch else [],
            "carbonation": carbonation_rows(batch) if batch else None,
            "today": date.today().isoformat(),
            "prev_batch": prev_batch,
            "next_batch": next_batch,
        },
    )


@router.get("/{batch_id}/measurements/lautering")
def measurements_lautering_form(batch_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    return templates.TemplateResponse(
        "measurement_lautering_form.html",
        {"request": request, "batch": batch},
    )


@router.post("/{batch_id}/measurements/lautering")
async def measurements_lautering_update(batch_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    batch = session.get(Batch, batch_id)
    if batch:
        batch.pre_lauter_brix = _f(form.get("pre_lauter_brix"))
        batch.post_lauter_brix = _f(form.get("post_lauter_brix"))
        batch.post_lauter_volume_l = _f(form.get("post_lauter_volume_l"))
        session.add(batch)
        session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.get("/{batch_id}/measurements/boil")
def measurements_boil_form(batch_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    return templates.TemplateResponse(
        "measurement_boil_form.html",
        {"request": request, "batch": batch},
    )


@router.post("/{batch_id}/measurements/boil")
async def measurements_boil_update(batch_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    batch = session.get(Batch, batch_id)
    if batch:
        batch.water_adjustment_l = _f(form.get("water_adjustment_l"))
        batch.post_boil_brix = _f(form.get("post_boil_brix"))
        batch.post_boil_volume_l = _f(form.get("post_boil_volume_l"))
        session.add(batch)
        session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.get("/{batch_id}/export/beerxml")
def batch_export_beerxml(batch_id: int, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    settings = session.get(Settings, 1)
    metrics = compute_metrics(batch, settings)
    xml_str = build_recipe_xml(batch, settings, metrics)
    filename = f"sud-{batch.batch_number}-{(batch.name or 'rezept').strip().replace(' ', '-')}.xml"
    return Response(
        content=xml_str,
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


_LABEL_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _selected_choice(stored: int | None, known: dict) -> str:
    """Wert fuer die Auswahl im Etikett-Dialog: "default" (Standard aus den
    Einstellungen), "0" (eingebaut/keins) oder die ID des gewaehlten Bildes.
    Eine inzwischen nicht mehr vorhandene ID faellt auf "default" zurueck."""
    if stored is None:
        return "default"
    if stored == 0:
        return "0"
    return str(stored) if stored in known else "default"


def _parse_label_choice(raw: str | None, known_ids: set[int]) -> int | None:
    raw = (raw or "default").strip()
    if raw == "0":
        return 0
    if raw.isdigit() and int(raw) in known_ids:
        return int(raw)
    return None


@router.post("/{batch_id}/label")
async def batch_label_save(batch_id: int, request: Request, session: Session = Depends(get_session)):
    """Speichert die Etikett-Auswahl (Logo, Rahmengrafik, Hintergrundbild,
    Akzentfarben, dunkler Hintergrund) dauerhaft fuer diesen Sud. Eine Farbe,
    die dem aktuellen Standard aus den Einstellungen entspricht, wird als
    "Standard folgen" (None) gespeichert."""
    batch = session.get(Batch, batch_id)
    if not batch:
        return RedirectResponse("/batches", status_code=303)
    settings = session.get(Settings, 1)
    form = await request.form()

    batch.label_logo_id = _parse_label_choice(form.get("logo"), {l.id for l in session.exec(select(Logo)).all()})
    batch.label_border_graphic_id = _parse_label_choice(
        form.get("border_graphic"), {g.id for g in session.exec(select(BorderGraphic)).all()}
    )
    batch.label_background_image_id = _parse_label_choice(
        form.get("background"), {b.id for b in session.exec(select(BackgroundImage)).all()}
    )

    def _color(raw: str | None, default: str) -> str | None:
        raw = (raw or "").strip().lower()
        if not _LABEL_HEX_RE.match(raw) or raw == default.lower():
            return None
        return raw

    batch.label_accent_light = _color(form.get("accent_light"), settings.label_accent_light)
    batch.label_accent_dark = _color(form.get("accent_dark"), settings.label_accent_dark)
    batch.label_dark = form.get("dark") == "on"

    session.add(batch)
    session.commit()
    return RedirectResponse(f"/batches/{batch_id}/label", status_code=303)


@router.post("/{batch_id}/label/reset")
def batch_label_reset(batch_id: int, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    if batch:
        batch.label_logo_id = None
        batch.label_border_graphic_id = None
        batch.label_background_image_id = None
        batch.label_accent_light = None
        batch.label_accent_dark = None
        batch.label_dark = False
        session.add(batch)
        session.commit()
    return RedirectResponse(f"/batches/{batch_id}/label", status_code=303)


@router.get("/{batch_id}/label")
def batch_label(batch_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    settings = session.get(Settings, 1)
    metrics = compute_metrics(batch, settings)

    # Reihenfolge nach eingesetzter Menge (meiste Menge zuerst) statt nach
    # Eingabereihenfolge - mehrere Gaben derselben Sorte (z.B. Kochen +
    # Whirlpool) werden dafür zu einer Gesamtmenge aufsummiert.
    hop_amounts: dict[str, float] = {}
    for h in batch.hop_additions:
        if h.hop_name and h.show_on_label:
            hop_amounts[h.hop_name] = hop_amounts.get(h.hop_name, 0) + (h.amount_g or 0)
    hop_names_sorted = sorted(hop_amounts, key=lambda name: hop_amounts[name], reverse=True)
    hop_names = ", ".join(hop_names_sorted) if hop_names_sorted else "–"

    # Schriftgroesse der Hopfenzeile nach Textlaenge gestuft, damit sowohl
    # ein einzelner Hopfen (grosse Schrift) als auch eine lange Liste (auf
    # zwei Zeilen, kleinere Schrift) noch in die reservierte Flaeche passt.
    if len(hop_names) <= 26:
        hop_names_size = 1
    elif len(hop_names) <= 48:
        hop_names_size = 2
    elif len(hop_names) <= 75:
        hop_names_size = 3
    else:
        hop_names_size = 4

    logos = session.exec(select(Logo).order_by(Logo.uploaded_at.desc())).all()
    border_graphics = session.exec(select(BorderGraphic).order_by(BorderGraphic.uploaded_at.desc())).all()
    background_images = session.exec(select(BackgroundImage).order_by(BackgroundImage.uploaded_at.desc())).all()
    logos_by_id = {l.id: l for l in logos}
    graphics_by_id = {g.id: g for g in border_graphics}
    backgrounds_by_id = {b.id: b for b in background_images}

    # Je Sud gewaehlte Grafik, sonst der Standard aus den Einstellungen
    # (None = Standard folgen, 0 = bewusst eingebaut/keins, siehe Batch.label_*).
    logo_id = batch.label_logo_id if batch.label_logo_id is not None else settings.active_logo_id
    logo = logos_by_id.get(logo_id) if logo_id else None
    logo_url = f"/logos/{logo.filename}" if logo else "/static/img/label-default-mug.svg"
    logo_scale = logo.scale_percent if logo else settings.default_logo_scale

    # Keine eingebaute Standardgrafik (frueher eine Hopfenranke) - die war
    # lizenzpflichtig und darf im oeffentlich verfuegbaren Code nicht mit
    # ausgeliefert werden. Ohne eigenen Upload unter Einstellungen bleibt
    # der Rahmen oben/unten schlicht leer.
    graphic_id = batch.label_border_graphic_id if batch.label_border_graphic_id is not None else settings.active_border_graphic_id
    graphic = graphics_by_id.get(graphic_id) if graphic_id else None
    border_graphic_url = f"/border-graphics/{graphic.filename}" if graphic else None

    background_id = (
        batch.label_background_image_id if batch.label_background_image_id is not None else settings.active_background_image_id
    )
    background = backgrounds_by_id.get(background_id) if background_id else None
    background_url = f"/background-images/{background.filename}" if background else "/static/img/bg-valley.png"

    default_logo = logos_by_id.get(settings.active_logo_id) if settings.active_logo_id else None
    default_graphic = graphics_by_id.get(settings.active_border_graphic_id) if settings.active_border_graphic_id else None
    default_background = (
        backgrounds_by_id.get(settings.active_background_image_id) if settings.active_background_image_id else None
    )

    return templates.TemplateResponse(
        "label.html",
        {
            "request": request,
            "batch": batch,
            "m": metrics,
            "hop_names": hop_names,
            "hop_names_size": hop_names_size,
            "label_count": range(10),
            "brand_name": settings.label_brand_name,
            "brand_line1": settings.label_brand_line1,
            "brand_line1_size": settings.label_brand_line1_size,
            "brand_line2_size": settings.label_brand_line2_size,
            "logo_url": logo_url,
            "logo_scale": logo_scale,
            "border_graphic_url": border_graphic_url,
            "background_url": background_url,
            "label_accent_light": batch.label_accent_light or settings.label_accent_light,
            "label_accent_dark": batch.label_accent_dark or settings.label_accent_dark,
            "logos": logos,
            "border_graphics": border_graphics,
            "background_images": background_images,
            "default_logo_url": f"/logos/{default_logo.filename}" if default_logo else "/static/img/label-default-mug.svg",
            "default_border_graphic_url": f"/border-graphics/{default_graphic.filename}" if default_graphic else None,
            "default_background_url": (
                f"/background-images/{default_background.filename}" if default_background else "/static/img/bg-valley.png"
            ),
            "selected_logo": _selected_choice(batch.label_logo_id, logos_by_id),
            "selected_border_graphic": _selected_choice(batch.label_border_graphic_id, graphics_by_id),
            "selected_background": _selected_choice(batch.label_background_image_id, backgrounds_by_id),
        },
        # Ohne das hier landet nach einem Logo-Wechsel in den Einstellungen
        # (oder ueber die Browser-Historie/das Back-Forward-Cache) leicht
        # eine veraltete Fassung dieser Seite im Browser-Cache - mit dem
        # noch aktiven, inzwischen aber ausgetauschten Logo. Die Seite
        # zeigt live Daten und soll deshalb nie aus dem Cache bedient werden.
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{batch_id}/edit")
def batch_edit_form(batch_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    beer_styles = session.exec(select(BeerStyle).order_by(BeerStyle.position)).all()
    water_profiles = session.exec(select(WaterProfile).order_by(WaterProfile.name)).all()
    # Nur ein Vorschlag fuers Formular, kein Automatismus in der DB: bei
    # Suden mit altem Brautag, deren Lagerbuchung noch nicht gesperrt ist,
    # ist die Checkbox beim Oeffnen des Formulars schon angehakt (siehe
    # INVENTORY_LOCK_SUGGESTION_AGE_DAYS oben) - wirksam wird das erst,
    # wenn tatsaechlich gespeichert wird, und laesst sich vorher jederzeit
    # wieder abwaehlen.
    suggest_inventory_lock = bool(
        batch
        and not batch.inventory_deduction_locked
        and batch.brew_date
        and batch.brew_date < date.today() - timedelta(days=INVENTORY_LOCK_SUGGESTION_AGE_DAYS)
    )
    return templates.TemplateResponse(
        "batch_form.html",
        {
            "request": request,
            "batch": batch,
            "default_tasks": [],
            "mash_step_names": MASH_STEP_NAMES,
            "water_additives": WATER_ADDITIVES,
            "water_units": WATER_UNITS,
            "inventory": _inventory_options(session),
            "hop_types": list(HopAdditionType),
            "ebc_color_table": formulas.ebc_color_table(),
            "beer_styles": beer_styles,
            "water_profiles": water_profiles,
            "suggest_inventory_lock": suggest_inventory_lock,
            "auto_lock_age_days": AUTO_LOCK_AGE_DAYS,
        },
    )


@router.post("/{batch_id}/edit")
async def batch_update(batch_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    form = await request.form()
    await _apply_form_to_batch(batch, form, session)
    return RedirectResponse(f"/batches/{batch.id}", status_code=303)


@router.post("/{batch_id}/delete")
def batch_delete(batch_id: int, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    if batch:
        for tx in session.exec(
            select(InventoryTransaction).where(InventoryTransaction.batch_id == batch_id)
        ).all():
            item = session.get(InventoryItem, tx.item_id)
            if item:
                item.amount -= tx.delta
                session.add(item)
            session.delete(tx)
        session.delete(batch)
        session.commit()
    return RedirectResponse("/batches", status_code=303)


@router.post("/{batch_id}/copy")
def batch_copy(batch_id: int, session: Session = Depends(get_session)):
    source = session.get(Batch, batch_id)
    next_number = (session.exec(select(Batch.batch_number).order_by(Batch.batch_number.desc())).first() or 0) + 1

    copy = Batch(
        batch_number=next_number,
        name=source.name,
        style=source.style,
        fermentation_type=source.fermentation_type,
        target_volume_l=source.target_volume_l,
        color_ebc=source.color_ebc,
        main_water_l=source.main_water_l,
        sparge_water_l=source.sparge_water_l,
        water_profile_id=source.water_profile_id,
        boil_time_min=source.boil_time_min,
        target_og_plato=source.target_og_plato,
        carbonation_ferm_temp_c=source.carbonation_ferm_temp_c,
    )
    session.add(copy)
    session.commit()
    session.refresh(copy)

    for g in source.grain_additions:
        session.add(
            GrainAddition(
                batch_id=copy.id,
                position=g.position,
                malt_name=g.malt_name,
                amount_kg=g.amount_kg,
                inventory_item_id=g.inventory_item_id,
                color_ebc=g.color_ebc,
            )
        )
    for w in source.water_treatments:
        session.add(WaterTreatment(batch_id=copy.id, position=w.position, name=w.name, amount=w.amount, unit=w.unit))
    for s in source.mash_steps:
        session.add(
            MashStep(
                batch_id=copy.id,
                position=s.position,
                name=s.name,
                temperature_c=s.temperature_c,
                duration_min=s.duration_min,
                comment=s.comment,
            )
        )
    for h in source.hop_additions:
        session.add(
            HopAddition(
                batch_id=copy.id,
                position=h.position,
                hop_name=h.hop_name,
                alpha_acid_percent=h.alpha_acid_percent,
                amount_g=h.amount_g,
                time_min=h.time_min,
                temperature_c=h.temperature_c,
                addition_type=h.addition_type,
                inventory_item_id=h.inventory_item_id,
                show_on_label=h.show_on_label,
            )
        )
    for y in source.yeast_additions:
        session.add(
            YeastAddition(
                batch_id=copy.id,
                position=y.position,
                yeast_name=y.yeast_name,
                generation_label=y.generation_label,
                amount=y.amount,
                unit=y.unit,
                pitch_temperature_c=y.pitch_temperature_c,
                comment=y.comment,
                inventory_item_id=y.inventory_item_id,
            )
        )
    for d in source.dry_hop_additions:
        session.add(
            DryHopAddition(
                batch_id=copy.id,
                position=d.position,
                hop_name=d.hop_name,
                timing_label=d.timing_label,
                amount_g=d.amount_g,
                inventory_item_id=d.inventory_item_id,
            )
        )
    for c in source.carbonation_entries:
        session.add(
            CarbonationEntry(
                batch_id=copy.id,
                position=c.position,
                sugar_g=c.sugar_g,
                bottle_volume_l=c.bottle_volume_l,
                label=c.label,
                kind=c.kind,
                pressure_bar=c.pressure_bar,
                temperature_c=c.temperature_c,
            )
        )
    # Zeitplan wird nicht vom Quell-Sud uebernommen, sondern immer (wie bei
    # "Neuer Sud") aus der Standard-Vorlage der Einstellungen neu befuellt -
    # der individuelle Zeitplan eines Suds (Zeiten, Notizen) gehoert zu genau
    # diesem Brautag und soll bei einer Kopie nicht mit uebernommen werden.
    default_tasks = session.exec(select(DefaultBrewDayTask).order_by(DefaultBrewDayTask.position)).all()
    for dt in default_tasks:
        session.add(
            BrewDayTask(
                batch_id=copy.id,
                position=dt.position,
                task_name=dt.task_name,
                planned_duration_min=dt.planned_duration_min,
                note=dt.note,
            )
        )
    # Gärverlauf und Kommentare sind sud-spezifisch und werden bewusst nicht
    # übernommen.

    session.commit()
    return RedirectResponse(f"/batches/{copy.id}/edit", status_code=303)


@router.get("/{batch_id}/schedule/{task_id}")
def schedule_task_form(batch_id: int, task_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    task = session.get(BrewDayTask, task_id)
    return templates.TemplateResponse(
        "schedule_task_form.html",
        {"request": request, "batch": batch, "task": task},
    )


@router.post("/{batch_id}/schedule/{task_id}")
async def schedule_task_update(batch_id: int, task_id: int, request: Request, session: Session = Depends(get_session)):
    """Speichert Beginn/Ende/Dauer/Notiz einer einzelnen Brautag-Zeitplan-
    Position - aufgerufen aus dem kleinen Dialog, der beim Klick auf eine
    Zeile in der Sud-Detailseite geoeffnet wird (analog zum Kommentar-Dialog
    beim Maischplan), statt über die grosse Bearbeiten-Maske gehen zu
    müssen."""
    form = await request.form()
    task = session.get(BrewDayTask, task_id)
    if task and task.batch_id == batch_id:
        task.start_time = form.get("start_time", "").strip() or None
        task.end_time = form.get("end_time", "").strip() or None
        task.planned_duration_min = _f(form.get("duration_min"))
        task.note = form.get("note", "").strip()
        session.add(task)
        session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.get("/{batch_id}/mash/{step_id}/comment")
def mash_step_comment_form(batch_id: int, step_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    step = session.get(MashStep, step_id)
    return templates.TemplateResponse(
        "mash_comment_form.html",
        {"request": request, "batch": batch, "step": step},
    )


@router.post("/{batch_id}/mash/{step_id}/comment")
async def mash_step_comment_update(batch_id: int, step_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    step = session.get(MashStep, step_id)
    step.comment = form.get("comment", "").strip()
    session.add(step)
    session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.post("/{batch_id}/fermentation")
async def add_fermentation_entry(batch_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    batch = session.get(Batch, batch_id)
    position = len(batch.fermentation_entries)
    session.add(
        FermentationLogEntry(
            batch_id=batch_id,
            position=position,
            entry_date=_d(form.get("entry_date")) or date.today(),
            brix=_f(form.get("brix")),
            comment=form.get("comment", "").strip(),
        )
    )
    session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.get("/{batch_id}/fermentation/{entry_id}/edit")
def fermentation_entry_edit_form(batch_id: int, entry_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    entry = session.get(FermentationLogEntry, entry_id)
    return templates.TemplateResponse(
        "fermentation_entry_form.html",
        {"request": request, "batch": batch, "entry": entry, "today": date.today().isoformat()},
    )


@router.post("/{batch_id}/fermentation/{entry_id}/edit")
async def fermentation_entry_update(batch_id: int, entry_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    entry = session.get(FermentationLogEntry, entry_id)
    entry.entry_date = _d(form.get("entry_date")) or date.today()
    entry.brix = _f(form.get("brix"))
    entry.comment = form.get("comment", "").strip()
    session.add(entry)
    session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.post("/{batch_id}/fermentation/{entry_id}/delete")
def fermentation_entry_delete(batch_id: int, entry_id: int, session: Session = Depends(get_session)):
    entry = session.get(FermentationLogEntry, entry_id)
    if entry:
        session.delete(entry)
        session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.post("/{batch_id}/comments")
async def add_comment(batch_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    batch = session.get(Batch, batch_id)
    text = form.get("text", "").strip()
    if text:
        position = len(batch.comments)
        session.add(
            BatchComment(
                batch_id=batch_id,
                position=position,
                entry_date=_d(form.get("entry_date")) or date.today(),
                text=text,
            )
        )
        session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.get("/{batch_id}/comments/{comment_id}/edit")
def comment_edit_form(batch_id: int, comment_id: int, request: Request, session: Session = Depends(get_session)):
    batch = session.get(Batch, batch_id)
    comment = session.get(BatchComment, comment_id)
    return templates.TemplateResponse(
        "comment_form.html",
        {"request": request, "batch": batch, "comment": comment, "today": date.today().isoformat()},
    )


@router.post("/{batch_id}/comments/{comment_id}/edit")
async def comment_update(batch_id: int, comment_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    comment = session.get(BatchComment, comment_id)
    comment.entry_date = _d(form.get("entry_date")) or date.today()
    comment.text = form.get("text", "").strip()
    session.add(comment)
    session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.post("/{batch_id}/comments/{comment_id}/delete")
def comment_delete(batch_id: int, comment_id: int, session: Session = Depends(get_session)):
    comment = session.get(BatchComment, comment_id)
    if comment:
        session.delete(comment)
        session.commit()
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)
