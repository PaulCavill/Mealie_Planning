"""Plan: the calendar, generating a plan (preview -> adjust -> save) and
swapping or removing one day's dinner, and rebuilding a week's shopping list."""
from __future__ import annotations

import threading
from datetime import date, timedelta
from urllib.parse import urlencode

import requests
from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from core import planning, recipes as recipe_ops
from core.errors import PlanningError
from core.settings import Settings, WEEKDAY_NAMES
from .. import deps, previews

router = APIRouter()

CALENDAR_WEEKS = 4
PICKER_LIMIT = 100


def _parse_date(value: str | None) -> date:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        raise PlanningError(f"'{value}' is not a date. Use the date picker, or type it as YYYY-MM-DD.") from None


def _parse_effort(value: str | None) -> int | None:
    number = deps.small_int(value)
    return number if number is not None and 1 <= number <= 5 else None


def _week_floor(settings: Settings, day: date) -> date:
    """The configured week start day on or before `day`."""
    return day - timedelta(days=(day.weekday() - settings.week_start_day) % 7)


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _plan_summary(settings: Settings) -> str:
    """One line describing what 'Generate plan' will fill, from the settings."""
    ordered = sorted(settings.plan_weekdays, key=lambda d: (d - settings.week_start_day) % 7)
    days = ", ".join(WEEKDAY_NAMES[d][:3] for d in ordered)
    weeks = f"{settings.weeks_to_plan} week{'s' if settings.weeks_to_plan != 1 else ''}"
    if settings.weeks_to_plan > 1 and settings.week_interval > 1:
        weeks += f", every {_ordinal(settings.week_interval)} week"
    return f"Dinners for {days} · {weeks}"


# --- calendar ------------------------------------------------------------------

def _calendar(client, settings: Settings, first: date, today: date) -> dict:
    last = first + timedelta(days=7 * CALENDAR_WEEKS - 1)
    by_date: dict[str, list[dict]] = {}
    for entry in planning.get_plan_range(client, first, last):
        by_date.setdefault(entry["date"], []).append(entry)
    lists = client.list_shopping_lists()

    weeks = []
    for w in range(CALENDAR_WEEKS):
        week_start = first + timedelta(weeks=w)
        days = []
        for i in range(7):
            day = week_start + timedelta(days=i)
            entries = by_date.get(day.isoformat(), [])
            dinner = next((e for e in entries if e["entry_type"] == planning.DINNER), None)
            days.append({
                "date": day,
                "iso": day.isoformat(),
                "is_today": day == today,
                "is_past": day < today,
                "plan_day": day.weekday() in settings.plan_weekdays,
                "dinner": dinner,
                "others": [e for e in entries if e is not dinner],
            })
        weeks.append({
            "start": week_start,
            "end": week_start + timedelta(days=6),
            "is_current": week_start <= today <= week_start + timedelta(days=6),
            # What the Shopping list button would use and replace: dinners with
            # a recipe from today onward, and the lists already made for the week.
            "list_dinners": sum(
                1 for d in days if not d["is_past"]
                for e in by_date.get(d["iso"], []) if e["entry_type"] == planning.DINNER and e.get("recipe_id")),
            "list_from_today": week_start < today,
            "list_replaces": " and ".join(
                f"\u201c{sl.get('name')}\u201d" for sl in planning.shopping_lists_for_week(lists, week_start)),
            "days": days,
            "planned": sum(1 for d in days if d["dinner"]),
        })
    current = _week_floor(settings, today)
    return {
        "weeks": weeks,
        "start": first.isoformat(),
        "earlier": (first - timedelta(weeks=CALENDAR_WEEKS)).isoformat(),
        "later": (first + timedelta(weeks=CALENDAR_WEEKS)).isoformat(),
        "at_today": first == current,
        "empty": not by_date,
    }


def _calendar_start(settings: Settings, start: str | None, today: date) -> date:
    return _week_floor(settings, _parse_date(start) if start else today)


@router.get("/")
def plan_home(request: Request, start: str | None = None, built: str | None = None,
              dinners: str | None = None, staples: str | None = None, old: str | None = None):
    client = deps.get_client()
    settings = deps.get_settings()
    today = date.today()
    return deps.render(request, "plan/index.html", {
        "active": "plan",
        "notice": _built_notice(built, dinners, staples, old),
        "cal": _calendar(client, settings, _calendar_start(settings, start, today), today),
        "default_start": planning.next_week_start(settings, today).isoformat(),
        "plan_summary": _plan_summary(settings),
        "draft": previews.latest_draft(),
    })


# --- swap one planned day ----------------------------------------------------------

_SWAP_EMPTY = {
    "no_dinner_recipes": "There are no dinner recipes yet. Mark some on the Recipes page, or generate new ones.",
    "no_search_match": "No dinner recipes match that search.",
    "no_effort_match": "No dinner recipes are rated at or below that effort. Rate more on the Recipes page.",
    "all_planned": "Every matching recipe is already in the upcoming plan. Widen the search.",
}


@router.get("/plan/swap")
def swap_picker(request: Request, date: str, q: str = "", effort: str = "", start: str = ""):
    client = deps.get_client()
    settings = deps.get_settings()
    target = _parse_date(date)
    options = planning.replacement_options(client, settings, target, search=q.strip() or None,
                                           effort=_parse_effort(effort))
    current = options["current"]
    note = None
    if options["hidden"] and not options["empty_reason"]:
        note = f"{options['hidden']} already in the upcoming plan {'is' if options['hidden'] == 1 else 'are'} hidden."
    context = {
        "title": f"{'Swap' if current else 'Add'} dinner · {deps._day_long(target)}",
        "subtitle": f"Currently: {current['recipe_name']}" if current else "Nothing is planned for this day yet.",
        "search_url": "/plan/swap",
        "pick_url": "/plan/swap",
        "pick_target": "#calendar",
        "hidden_fields": {"date": target.isoformat(), "start": start},
        "q": q, "effort": _parse_effort(effort),
        "recipes": options["recipes"][:PICKER_LIMIT],
        "more": max(0, len(options["recipes"]) - PICKER_LIMIT),
        "empty_message": _SWAP_EMPTY.get(options["empty_reason"]),
        "note": note,
    }
    partial = request.headers.get("hx-target") == "picker-results"
    return deps.render(request, "plan/_picker_results.html" if partial else "plan/_picker.html", context)


@router.post("/plan/swap")
def swap(request: Request, date: str = Form(...), recipe_id: str = Form(...), start: str = Form("")):
    client = deps.get_client()
    settings = deps.get_settings()
    target = _not_past(_parse_date(date))
    planning.replace_day(client, target, recipe_id)
    if not deps.is_htmx(request):
        return RedirectResponse("/" + (f"?start={start}" if start else ""), status_code=303)
    today = _today()
    return deps.render(request, "plan/_calendar.html", {
        "cal": _calendar(client, settings, _calendar_start(settings, start or None, today), today),
        "changed": target.isoformat(),
    })


@router.post("/plan/remove")
def remove(request: Request, date: str = Form(...), entry_id: str = Form(...), start: str = Form("")):
    client = deps.get_client()
    settings = deps.get_settings()
    target = _not_past(_parse_date(date))
    planning.remove_day(client, target, entry_id)
    if not deps.is_htmx(request):
        return RedirectResponse("/" + (f"?start={start}" if start else ""), status_code=303)
    today = _today()
    return deps.render(request, "plan/_calendar.html", {
        "cal": _calendar(client, settings, _calendar_start(settings, start or None, today), today),
        "changed": target.isoformat(),
    })


# --- rebuild one week's shopping list -------------------------------------------

# One rebuild at a time: two at once would delete each other's half-built list.
_list_lock = threading.Lock()


def _built_message(name: str, dinners: int, staples: int, undeleted: bool) -> str:
    message = f"Shopping list \u201c{name}\u201d built from {dinners} dinner{'s' if dinners != 1 else ''}."
    if staples:
        message += f" {staples} pantry staple{'s were' if staples != 1 else ' was'} left off."
    if undeleted:
        message += " The older list for this week could not be deleted; delete it in Mealie."
    return message


def _built_notice(built: str | None, dinners: str | None, staples: str | None, old: str | None) -> str | None:
    """The message for a rebuild made without HTMX, carried through the redirect."""
    if not built:
        return None
    try:
        week_start = date.fromisoformat(built)
    except ValueError:
        return None
    return _built_message(planning.shopping_list_name(week_start), deps.small_int(dinners) or 0,
                          deps.small_int(staples) or 0, bool(old))


@router.post("/plan/shopping-list")
def rebuild_shopping_list(request: Request, week: str = Form(...), start: str = Form("")):
    client = deps.get_client()
    settings = deps.get_settings()
    week_start = _week_floor(settings, _parse_date(week))
    today = _today()
    if week_start + timedelta(days=6) < today:
        raise PlanningError("That week is in the past, so its shopping list can't be rebuilt here.")
    if not _list_lock.acquire(blocking=False):
        raise PlanningError("A shopping list is already being built. Wait for it to finish, then try again.")
    try:
        result = planning.rebuild_shopping_list(client, settings, week_start, from_date=today)
    finally:
        _list_lock.release()
    if not deps.is_htmx(request):
        query = {"start": start, "built": week_start.isoformat(), "dinners": result["dinners"],
                 "staples": result["staples_removed"], "old": "1" if result["undeleted"] else ""}
        return RedirectResponse("/?" + urlencode({k: v for k, v in query.items() if v}), status_code=303)
    return deps.render(request, "plan/_calendar.html", {
        "cal": _calendar(client, settings, _calendar_start(settings, start or None, today), today),
        "toast": {"kind": "ok", "message": _built_message(result["shopping_list_name"], result["dinners"],
                                                          result["staples_removed"], bool(result["undeleted"]))},
    })


def _today() -> date:
    return date.today()


def _not_past(day: date) -> date:
    """Past days are history (the variety rules read them), so they can't be
    changed here even from a page that was left open overnight."""
    if day < _today():
        raise PlanningError(f"{deps._day_long(day)} is in the past, so its dinner can't be changed here. "
                            "Reload the page to see the current plan.")
    return day


# --- generate: preview ---------------------------------------------------------

@router.post("/plan/preview")
def create_preview(request: Request, start: str = Form(""), override: str | None = Form(None),
                   shopping_list: str | None = Form(None)):
    client = deps.get_client()
    settings = deps.get_settings()
    start_date = _parse_date(start) if start.strip() else planning.next_week_start(settings)
    preview = planning.preview_plan(client, settings, start_date, override=bool(override))
    preview_id = previews.create(preview, shopping_list=bool(shopping_list))
    return RedirectResponse(f"/plan/preview/{preview_id}", status_code=303)


def _preview_context(record: dict, changed: str | None = None) -> dict:
    preview = record["data"]
    by_date: dict[str, list[str]] = {}
    for warning in preview.get("warnings", []):
        by_date.setdefault(warning.get("date"), []).append(warning["message"])
    days = [d for week in preview["weeks"] for d in week["days"]]
    return {
        "active": "plan",
        "pid": record["id"],
        "preview": preview,
        "shopping_list": record["shopping_list"],
        "general_warnings": by_date.get(None, []),
        "day_warnings": by_date,
        "proposed": sum(1 for d in days if d["type"] == "recipe"),
        "kept": sum(1 for d in days if d["type"] != "recipe"),
        "changed": changed,
    }


def _draft(preview_id: str) -> dict:
    record = previews.get(preview_id)
    if record is None:
        raise PlanningError("That plan preview no longer exists. Generate a new one from the Plan page.")
    if record["status"] != "draft":
        raise PlanningError("That plan has already been saved to Mealie.")
    return record


@router.get("/plan/preview/{preview_id}")
def show_preview(request: Request, preview_id: str):
    record = previews.get(preview_id)
    if record is None:
        return deps.render(request, "error.html", {
            "active": "plan", "title": "Preview not found",
            "message": "That plan preview no longer exists. It may have been discarded, or it expired.",
        }, status_code=404)
    if record["status"] == "saved":
        return deps.render(request, "plan/saved.html", {"active": "plan", "result": record["result"],
                                                        "shopping_list": record["shopping_list"]})
    context = _preview_context(record)
    try:
        context["replaced_lists"] = planning.shopping_lists_to_replace(deps.get_client(), record["data"])
    except (requests.RequestException, deps.ConfigMissing):
        context["replaced_lists"] = []  # Mealie is unreachable; saving will say so
    return deps.render(request, "plan/preview.html", context)


def _after_change(request: Request, preview_id: str, preview: dict, changed: date):
    previews.update(preview_id, preview)
    if not deps.is_htmx(request):
        return RedirectResponse(f"/plan/preview/{preview_id}", status_code=303)
    record = previews.get(preview_id) or _draft(preview_id)
    return deps.render(request, "plan/_preview_body.html", _preview_context(record, changed.isoformat()))


@router.post("/plan/preview/{preview_id}/reroll")
def reroll(request: Request, preview_id: str, date: str = Form(...)):
    record = _draft(preview_id)
    target = _parse_date(date)
    preview = planning.reroll_day(deps.get_client(), deps.get_settings(), record["data"], target)
    return _after_change(request, preview_id, preview, target)


@router.get("/plan/preview/{preview_id}/choose")
def choose_picker(request: Request, preview_id: str, date: str, q: str = "", effort: str | None = None):
    record = _draft(preview_id)
    target = _parse_date(date)
    days = [d for week in record["data"]["weeks"] for d in week["days"]]
    day = next((d for d in days if d["date"] == target.isoformat()), None)
    if day is None:
        raise PlanningError(f"{target.isoformat()} is not part of this plan.")
    # First open: start from the day's effort cap. Afterwards the select decides.
    cap = day.get("max_effort") if effort is None else _parse_effort(effort)
    in_plan = {d["recipe_id"] for d in days if d["date"] != day["date"] and d.get("recipe_id")}

    recipes = recipe_ops.list_recipes(deps.get_client(), dinner_only=True)
    empty_message = None
    if not recipes:
        empty_message = _SWAP_EMPTY["no_dinner_recipes"]
    term = q.strip().lower()
    if term:
        recipes = [r for r in recipes if term in (r["name"] or "").lower()]
        if not recipes and not empty_message:
            empty_message = _SWAP_EMPTY["no_search_match"]
    if cap is not None:
        recipes = [r for r in recipes if (r["effort"] or 99) <= cap]
        if not recipes and not empty_message:
            empty_message = "No matching dinner recipes are rated at or below that effort. Choose “Any effort” to see the rest."
    for recipe in recipes:
        recipe["in_plan"] = recipe["id"] in in_plan
        recipe["current"] = recipe["id"] == day.get("recipe_id")

    context = {
        "title": f"Choose dinner · {deps._day_long(target)}",
        "subtitle": f"Proposed: {day['recipe_name']}",
        "search_url": f"/plan/preview/{preview_id}/choose",
        "pick_url": f"/plan/preview/{preview_id}/set",
        "pick_target": "#preview-body",
        "hidden_fields": {"date": target.isoformat()},
        "q": q, "effort": cap,
        "recipes": recipes[:PICKER_LIMIT],
        "more": max(0, len(recipes) - PICKER_LIMIT),
        "empty_message": empty_message,
        "note": None,
    }
    partial = request.headers.get("hx-target") == "picker-results"
    return deps.render(request, "plan/_picker_results.html" if partial else "plan/_picker.html", context)


@router.post("/plan/preview/{preview_id}/set")
def set_day(request: Request, preview_id: str, date: str = Form(...), recipe_id: str = Form(...)):
    record = _draft(preview_id)
    target = _parse_date(date)
    preview = planning.set_preview_day(deps.get_client(), deps.get_settings(), record["data"], target, recipe_id)
    return _after_change(request, preview_id, preview, target)


@router.post("/plan/preview/{preview_id}/commit")
def commit(request: Request, preview_id: str, shopping_list: str | None = Form(None)):
    record = previews.get(preview_id)
    if record is None:
        raise PlanningError("That plan preview no longer exists. Generate a new one from the Plan page.")
    if record["status"] == "saved" or not previews.claim(preview_id):
        return RedirectResponse(f"/plan/preview/{preview_id}", status_code=303)  # saved already, or being saved
    try:
        result = planning.commit_plan(deps.get_client(read_timeout=120), deps.get_settings(), record["data"],
                                      create_shopping_list=bool(shopping_list))
    except Exception:
        previews.release(preview_id)
        raise
    previews.finish(preview_id, result, bool(shopping_list))
    return RedirectResponse(f"/plan/preview/{preview_id}", status_code=303)


@router.post("/plan/preview/{preview_id}/discard")
def discard(preview_id: str):
    record = previews.get(preview_id)
    if record and record["status"] == "draft":
        previews.delete(preview_id)
    return RedirectResponse("/", status_code=303)
