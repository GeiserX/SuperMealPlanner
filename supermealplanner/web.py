"""The web app: Today, Week, Tasks, List, Batch, Log, Progress. Server-rendered, a PWA."""

from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__, access, pantry, push, render
from . import tasks as tasklist
from .api import router as api_router
from .db import DB
from .i18n import Translator
from .model import OUT, Data, load
from .planner import (
    ICONS,
    Plans,
    day_menu,
    meal_of,
    meals_now,
    nibbles,
    paused_days,
    plan_for,
    served_as,
    swap_label,
)
from .portions import (
    EVENING,
    MEAL_ORDER,
    away_text,
    batch_for_text,
    batch_packed,
    batch_split_text,
    duration_text,
    guests_at,
    lunch_status,
    note_away,
    person_days,
    plate,
    session_at,
    session_minutes,
    session_sheets,
    session_when,
    shopping_list,
    ticked_last,
    times,
    together,
)
from .scheduler import push_loop, tick
from .targets import current_kcal, day_factor, evaluate, reason_text, trend

log = logging.getLogger("supermealplanner")
HERE = Path(__file__).parent

# Addresses from 0.1, kept so saved links and home-screen icons still open.
LEGACY = {"/semana": "/week", "/lista": "/list", "/registro": "/log", "/progreso": "/progress"}


class App:
    def __init__(self, root: Path):
        self.root = root
        self.bot = None  # the running Telegram bot, which the app's spoken turns go through
        self.reload()

    def reload(self) -> None:
        self.data: Data = load(self.root)
        self.db = DB(self.data.state / "supermealplanner.db")
        note_away(self.db, self.data.household, self.now())

    def today(self) -> dt.date:
        return self.now().date()

    def now(self) -> dt.datetime:
        return dt.datetime.now(ZoneInfo(self.data.household.timezone))


def create_app(root: str | Path | None = None) -> FastAPI:
    root = Path(root or os.environ.get("SMP_DATA", "/data"))
    state = App(root)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = []
        if os.environ.get("SMP_SCHEDULER", "1") == "1":
            tasks.append(asyncio.create_task(_loop(state)))
            tasks.append(
                asyncio.create_task(
                    push_loop(
                        state, vapid, lambda first, last: _words(state).kitchen_tasks(first, last)
                    )
                )
            )
        if state.data.settings.bot.enabled and os.environ.get("SMP_BOT", "1") == "1":
            from .bot import Bot

            state.bot = Bot(state)
            tasks.append(asyncio.create_task(_guard(state.bot.run(), "bot")))
        yield
        for task in tasks:
            task.cancel()

    vapid = push.load_vapid(state.db)
    app = FastAPI(title="SuperMealPlanner", version=__version__, lifespan=lifespan, docs_url=None)
    app.state.smp = state  # the running App, for tests that drive it from outside
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters["links"] = (
        render.links_html
    )  # a task's [words](page) as a link, the rest escaped

    def ctx(request: Request, **kw):
        data = state.data
        t = Translator(data.locale)
        plans = None

        def task_link(x):
            nonlocal plans
            if x.source == "auto" and x.kind == "cook":
                return f"/batch?d={x.day}#{x.key}", t("link_sheet")
            if x.kind == "shop" and not render.has_link(x.text):
                return f"/list?d={x.day}", t("link_list")
            if x.eat and x.recipe in data.recipes:
                plans = plans or Plans(data)
                dish = served_as(data, plans.day(x.eat), x.recipe)
                if b := _batch_for(state, plans, x.recipe, x.eat):
                    return f"/batch?d={b.cook}#{b.anchor}", f"{t('whole_batch')} · {dish.name}"
                if x.source == "chat" or not render.has_link(x.text):
                    return f"/recipe/{x.recipe}?d={x.eat}", dish.name
            return None

        who = request.cookies.get("who")
        if who not in {p.id for p in data.household.people}:
            who = None
        return {
            "request": request,
            "hh": data.household,
            "task_link": task_link,
            "states": state.db.task_states()
            if kw.get("tab") in ("today", "tasks", "batch")
            else {},
            "lunch_status": lambda day: lunch_status(data, state.db, Plans(data), day, t)[1],
            "link_labels": render.link_labels,
            "session_key": tasklist.session_key,
            "selected": kw.get("monday") or kw.get("day") or state.today(),
            "who": who,
            "guest": access.is_guest(request.headers),
            "version": __version__,
            "t": t,
            "lang": data.locale,
            "section_label": lambda s: data.settings.sections.get(
                s, s.replace("-", " ").capitalize()
            ),
            "reason_text": lambda raw: reason_text(t, raw),
            "batch_for_text": batch_for_text,
            "batch_packed": batch_packed,
            "batch_split_text": batch_split_text,
            "duration_text": lambda n: duration_text(t, n),
            "session_minutes": session_minutes,
            "session_when": lambda s: session_when(
                t, s.morning, session_at(data, s.date, s.morning)
            ),
            **kw,
        }

    def page(path, **options):
        """Register a web page and its HEAD response, with one OpenAPI operation."""

        def register(handler):
            app.get(path, **options)(handler)
            app.head(path, **(options | {"include_in_schema": False}))(handler)
            return handler

        return register

    def parse_day(d: str | None) -> dt.date:
        return dt.date.fromisoformat(d) if d else state.today()

    def monday(d: dt.date) -> dt.date:
        return d - dt.timedelta(days=d.weekday())

    # The phone apps: /api/v1, one bearer per paired device (api.py, devices.py). Mounted here so
    # the pages and the API are one program reading one plan — a tick on a phone shows on the laptop.
    app.include_router(api_router(state))

    @app.middleware("http")
    async def guests(request: Request, call_next):
        """Guests authenticate here. The phone API checks its own credentials."""
        if not access.is_guest(request.headers):
            return await call_next(request)
        path = request.url.path
        what = access.verdict(request.method, path, request.cookies)
        if what == "login":
            return RedirectResponse(
                "/login", status_code=303, headers={"Cache-Control": "no-store"}
            )
        if what != "pass":
            return HTMLResponse("", status_code=404)
        response = await call_next(request)
        if not path.startswith(("/api/", "/static/")):
            # The worker can cache household pages for offline use. Guest pages require a live
            # password check and must never replace a household response in that cache.
            response.headers["Cache-Control"] = "no-store"
        return response

    tries = access.Tries()  # wrong guest passwords, for the attempt limit

    @page("/login", response_class=HTMLResponse)
    def login_page(request: Request, wrong: int = 0):
        if not access.is_guest(request.headers) or access.signed_in(request.cookies):
            return RedirectResponse("/week" if access.is_guest(request.headers) else "/", 303)
        return tpl.TemplateResponse(
            request, "login.html", ctx(request, wrong=wrong, login_page=True)
        )

    @app.post("/login")
    async def login_post(request: Request, password: str = Form("")):
        if not access.is_guest(request.headers):
            return RedirectResponse("/", status_code=303)
        who = access.client(request.headers, request.client.host if request.client else "?")
        if tries.blocked(who):
            return RedirectResponse("/login?wrong=2", status_code=303)
        if not access.right_password(password):
            tries.fail(who)
            await access.wrong_wait()
            return RedirectResponse("/login?wrong=1", status_code=303)
        resp = RedirectResponse("/week", status_code=303)
        resp.set_cookie(
            access.COOKIE,
            access.token(access.password()),
            max_age=3600 * 24 * access.COOKIE_DAYS,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return resp

    @app.get("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(access.COOKIE)
        return resp

    @page("/healthz")
    def healthz():
        return {"ok": True, "version": __version__}

    def _redirect_to(new: str):
        def handler(request: Request):
            q = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(new + q, status_code=301)

        return handler

    for old, new in LEGACY.items():
        page(old, include_in_schema=False)(_redirect_to(new))

    @page("/", response_class=HTMLResponse)
    def today(request: Request, d: str | None = None):
        day = parse_day(d)
        plan = plan_for(state.data, day)
        people = person_days(state.data, state.db, plan, day) if plan else []
        pday = plan.day(day) if plan else None
        tomorrow = day + dt.timedelta(days=1)
        menu = day_menu(state.data, pday) if pday else []
        swaps = {p.id: p.swaps for p in state.data.household.people}
        picks = [
            (r, [plate(state.data, r, pd.factor, swaps.get(pd.person_id)) for pd in people])
            for meal, r in menu
            if meal == "nibble"
        ]
        eaters = {pd.person_id: pd.factor for pd in people}  # the day's: nibbles
        totals = {}
        for meal, r in menu:
            if meal == "nibble":
                continue
            guests = guests_at(state.data, pday, day, meal, r.id)
            servings = {pd.person_id: pd.plates[meal].factor for pd in people if meal in pd.plates}
            if len(servings) > 1 or guests:
                totals[meal] = together(state.data, r, servings, guests=guests)
        return tpl.TemplateResponse(
            request,
            "today.html",
            ctx(
                request,
                tab="today",
                day=day,
                plan=plan,
                pday=pday,
                paused=day in paused_days(state.data),
                picks=picks,
                pick_totals=[together(state.data, r, eaters) for r, _ in picks],
                totals=totals,
                nobody={m for m, _ in menu if state.data.household.nobody_at(day, m)},
                people=people,
                names={p.id: p.name for p in state.data.household.people},
                jobs=_words(state).kitchen_tasks(day, day),
                recipes=state.data.recipes,
                meals=MEAL_ORDER,
                dishes=dict(menu),
                swap=lambda meal: swap_label(state.data, pday, meal),
                open_meals=meals_now(state.now().time()),
                votes=state.db.ratings(request.cookies.get("who") or "-"),
                prev=day - dt.timedelta(days=1),
                next=tomorrow,
            ),
        )

    @page("/week", response_class=HTMLResponse)
    def week(request: Request, d: str | None = None):
        m = monday(parse_day(d))
        days = [m + dt.timedelta(days=i) for i in range(7)]
        plans = Plans(state.data)
        plan = plans.plan(m) or plans.plan(days[-1])
        rows = [(x, plan.day(x) if plan else None) for x in days]
        menus = {x: day_menu(state.data, pd) for x, pd in rows if pd}
        batch_days = {day for day in days if plans.sessions_on(day)}
        return tpl.TemplateResponse(
            request,
            "week.html",
            ctx(
                request,
                tab="week",
                monday=m,
                rows=rows,
                menus=menus,
                away=lambda d, meal: away_text(
                    state.data, Translator(state.data.locale), d, meal if meal != "side" else None
                ),
                icons=ICONS,
                today=state.today(),
                paused=paused_days(state.data),
                batch_days=batch_days,
                recipes=state.data.recipes,
                prev=m - dt.timedelta(days=7),
                next=m + dt.timedelta(days=7),
            ),
        )

    @page("/tasks", response_class=HTMLResponse)
    def tasks(request: Request, d: str | None = None):
        m = monday(parse_day(d))
        return tpl.TemplateResponse(
            request,
            "tasks.html",
            ctx(
                request,
                tab="tasks",
                monday=m,
                today=state.today(),
                rows=week_tasks(state, m),
                push_key=push.public_key(vapid),
                prev=m - dt.timedelta(days=7),
                next=m + dt.timedelta(days=7),
            ),
        )

    @page("/list", response_class=HTMLResponse)
    def shopping(request: Request, d: str | None = None, store: str | None = None):
        m = monday(parse_day(d))
        plans = Plans(
            state.data
        )  # every plan: an opening session may cook in a week before its own
        t = Translator(state.data.locale)
        shop = (
            shopping_list(state.data, state.db, plans, m, t, view=store, today=state.today())
            if plans.plan(m) is not None or plans.shops(m)
            else None
        )
        return tpl.TemplateResponse(
            request,
            "list.html",
            ctx(
                request,
                tab="list",
                monday=m,
                shop=shop,
                store=store,
                ticked=[i for i in state.db.tick_order(m) if not shop or i not in shop.reopened],
                ticked_last=ticked_last,
                pantry=pantry.now(state.data, state.db, state.today()),
                one_day=dt.timedelta(days=1),
                prev=m - dt.timedelta(days=7),
                next=m + dt.timedelta(days=7),
            ),
        )

    @app.post("/list/tick")
    def list_tick(
        request: Request,
        week: str = Form(...),
        item: str = Form(...),
        on: str = Form("1"),
        store: str | None = Form(None),
    ):
        """Tick or untick a line of a week's list: every phone sees the same ticks."""
        if not same_site(request):
            raise HTTPException(403, "cross-site form post")
        if item not in state.data.ingredients:
            raise HTTPException(400, "unknown ingredient")
        try:
            m = monday(dt.date.fromisoformat(week))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        pantry.tick(state.data, state.db, m, item, on == "1", state.now(), store=store)
        return JSONResponse({"ok": True})

    @app.post("/list/have")
    def list_have(
        request: Request,
        item: str = Form(...),
        on: str = Form("1"),
        back: str = Form("/list"),
    ):
        """«Ya tengo»: the item leaves the lists (pantry.at_home says for how long)."""
        if not same_site(request):
            raise HTTPException(403, "cross-site form post")
        if item not in state.data.ingredients:
            raise HTTPException(400, "unknown ingredient")
        state.db.set_have(item, on == "1", state.today())
        return RedirectResponse(back if _local(back) else "/list", status_code=303)

    @app.post("/rate")
    def rate(
        request: Request,
        recipe: str = Form(...),
        vote: str = Form(...),
        back: str = Form("/"),
    ):
        """👍/👎 on a dish, one vote per person (the «who» cookie); the same vote again takes it
        back. The next menus use them."""
        if not same_site(request):
            raise HTTPException(403, "cross-site form post")
        who = request.cookies.get("who")
        if who not in {p.id for p in state.data.household.people}:
            raise HTTPException(400, "choose who you are first")
        if recipe not in state.data.recipes or vote not in ("1", "-1"):
            raise HTTPException(400, "unknown recipe or vote")
        v = int(vote)
        if state.db.ratings(who).get(recipe) == v:
            v = 0
        state.db.rate(recipe, who, v, state.today())
        return RedirectResponse(back if _local(back) else "/", status_code=303)

    @page("/batch", response_class=HTMLResponse)
    def batch(request: Request, d: str | None = None):
        m = monday(parse_day(d))
        plans = Plans(state.data)
        jobs = _words(state).kitchen_tasks(m, m + dt.timedelta(days=6))
        days = []  # by the day the cooking happens: a Saturday's cooking for next Tuesday is Saturday
        for i in range(7):
            day = m + dt.timedelta(days=i)
            sessions = session_sheets(state.data, state.db, plans, day)
            # the planner's own cook task is the sheet itself; a chat reminder to cook stays
            todo = [x for x in jobs if x.day == day and (x.kind, x.source) != ("cook", "auto")]
            if sessions or todo:
                days.append((day, sessions, todo))
        names = {p.id: p.name for p in state.data.household.people}
        return tpl.TemplateResponse(
            request,
            "batch.html",
            ctx(
                request,
                tab="batch",
                monday=m,
                days=days,
                names=names,
                prev=m - dt.timedelta(days=7),
                next=m + dt.timedelta(days=7),
            ),
        )

    @page("/recipe/{rid}", response_class=HTMLResponse)
    def recipe(request: Request, rid: str, d: str | None = None):
        if rid not in state.data.recipes:
            raise HTTPException(404)
        day = parse_day(d)
        plans = Plans(state.data)
        pday = plans.day(day)
        batch = _batch_for(state, plans, rid, day)
        r = served_as(state.data, pday, rid)  # as that day serves it
        meal = meal_of(pday, rid)  # sized for that meal; the day's factor when it is not planned
        stale = bool(d and not meal and not (pday and r in nibbles(state.data, pday)))
        replacement = None
        if stale:
            # Search the visible plan, including later revisions and pauses.
            dates = {x.date for p in plans.raw for x in p.days if meal_of(x, rid)}
            served_on = [date for date in dates if meal_of(plans.day(date), rid)]
            replacement = min(
                (date for date in served_on if date > day), default=max(served_on, default=None)
            )
        guests = guests_at(state.data, pday, day, meal, rid)
        home = state.data.household
        nobody = bool(meal) and home.nobody_at(day, meal)
        plates = []
        for p in home.people:
            if p.away_at(day, meal) == OUT:
                continue
            f = day_factor(state.data.household, p, current_kcal(state.db, p), day, meal)
            plates.append((p, plate(state.data, r, f, p.swaps)))
        total = together(state.data, r, {p.id: pl.factor for p, pl in plates}, guests=guests)
        return tpl.TemplateResponse(
            request,
            "recipe.html",
            ctx(
                request,
                r=r,
                meal=meal,
                ahead=[] if nobody else _ahead(state, r, day if meal else None, batch),
                nobody=nobody,
                away={p.id: a for p in home.people if (a := p.away_at(day, meal))},
                stale=stale,
                replacement=replacement,
                plate_count=len(plates) + guests,
                batch=batch,
                swap=swap_label(state.data, pday, meal) if meal else "",
                day=day,
                plates=plates,
                total=total,
                show_total=len(plates) > 1 or guests > 0,
                votes=state.db.ratings(request.cookies.get("who") or "-"),
                score=state.db.ratings().get(rid, 0),
            ),
        )

    @page("/receta/{rid}")
    def receta(rid: str, d: str | None = None):
        return RedirectResponse(f"/recipe/{rid}" + (f"?d={d}" if d else ""), status_code=301)

    def same_site(request: Request) -> bool:
        """A form post must come from this app: a page elsewhere must not write health logs."""
        origin = request.headers.get("origin") or request.headers.get("referer")
        if not origin:
            return True  # not a browser cross-site post (curl, the phone shortcut)
        from urllib.parse import urlsplit

        try:
            return urlsplit(origin).netloc == request.headers.get("host")
        except ValueError:
            return False

    @app.post("/push/subscribe")
    async def push_subscribe(request: Request):
        if not same_site(request):
            raise HTTPException(403, "cross-site subscription")
        grant = None
        if access.is_guest(request.headers):
            grant = access.push_grant(request.cookies)
            if grant is None:
                raise HTTPException(404)
        current, previous = await push.read_subscription(request)
        added = await asyncio.to_thread(push.subscribe, state.db, current, previous, grant)
        if not added:
            raise HTTPException(409, "subscription unavailable")
        return {"ok": True}

    @app.post("/push/unsubscribe")
    async def push_unsubscribe(request: Request):
        if not same_site(request):
            raise HTTPException(403, "cross-site subscription")
        current, _ = await push.read_subscription(request)
        await asyncio.to_thread(state.db.remove_push_subscription, *current)
        return {"ok": True}

    @page("/who/{pid}")
    def who(request: Request, pid: str, back: str = "/log"):
        """Select a person on this browser. This does not change household data."""
        resp = RedirectResponse(
            back if _local(back) else "/", status_code=303, headers={"Cache-Control": "no-store"}
        )
        if request.method == "GET":
            resp.set_cookie("who", pid, max_age=3600 * 24 * 400, samesite="lax")
        return resp

    @page("/log", response_class=HTMLResponse)
    def log_page(request: Request, ok: str | None = None, d: dt.date | None = None):
        day = state.today()
        who = request.cookies.get("who")
        today_row = {}
        if who:
            rows = state.db.daily(who, day)
            today_row = rows[0] if rows and rows[0]["day"] == day.isoformat() else {}
        return tpl.TemplateResponse(
            request,
            "log.html",
            ctx(request, tab="log", day=day, today_row=today_row, ok=ok, selected=d or day),
        )

    @app.post("/log")
    def log_post(
        request: Request,
        person: str = Form(...),
        day: str = Form(...),
        kg: str = Form(""),
        waist: str = Form(""),
        hunger: str = Form(""),
        craving: str = Form(""),
        nausea: str = Form(""),
        water: str = Form(""),
        binge: str = Form(""),
        stool: str = Form(""),
        pills_lunch: str = Form(""),
        note: str = Form(""),
    ):
        if not same_site(request):
            raise HTTPException(403, "cross-site form post")
        if person not in {p.id for p in state.data.household.people}:
            raise HTTPException(400, "unknown person")
        try:
            d = dt.date.fromisoformat(day)
            if kg.strip():
                state.db.add_weight(person, d, float(kg.replace(",", ".")))
            if waist.strip():
                state.db.add_waist(person, d, float(waist.replace(",", ".")))
            fields = {}
            for k, v in (("hunger", hunger), ("craving", craving), ("nausea", nausea)):
                if v.strip():
                    fields[k] = max(0, min(10, int(v)))
            if water.strip():
                fields["water"] = max(0, min(40, int(water)))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        for k, v in (("binge", binge), ("stool", stool), ("pills_lunch", pills_lunch)):
            if v in ("0", "1"):
                fields[k] = int(v)
        if note.strip():
            fields["note"] = note.strip()[:500]
        state.db.set_daily(person, d, **fields)
        return RedirectResponse("/log?ok=1", status_code=303)

    @page("/progress", response_class=HTMLResponse)
    def progress(request: Request):
        today = state.today()
        out = []
        for p in state.data.household.people:
            w = state.db.weights(p.id)
            tr = trend(w)
            st = evaluate(state.db, state.data.household, p, today)
            out.append(
                {
                    "p": p,
                    "status": st,
                    "weights": w[-12:],
                    "waist": state.db.waists(p.id)[-6:],
                    "spark": _spark(tr),
                    "targets": state.db.targets(p.id)[-5:],
                }
            )
        return tpl.TemplateResponse(
            request, "progress.html", ctx(request, tab="log", rows=out, today=today)
        )

    @app.post("/api/weight")
    @app.post("/api/peso")
    async def api_weight(request: Request):
        """For a phone shortcut: Authorization: Bearer <SMP_API_TOKEN>, JSON {person, kg, day?}."""
        token = os.environ.get("SMP_API_TOKEN", "").encode()
        got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not token or not hmac.compare_digest(token, got.encode("utf-8", "replace")):
            raise HTTPException(401)
        try:
            body = await request.json()
            person = body.get("person")
            if person not in {p.id for p in state.data.household.people}:
                raise HTTPException(400, "unknown person")
            day = dt.date.fromisoformat(body["day"]) if body.get("day") else state.today()
            state.db.add_weight(person, day, float(body["kg"]), source="api")
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise HTTPException(400, f"bad request: {type(e).__name__}") from None
        return JSONResponse({"ok": True, "person": person, "day": day.isoformat()})

    @page("/manifest.webmanifest")
    def manifest():
        t = Translator(state.data.locale)
        return JSONResponse(
            {
                "name": t("app_name"),
                "short_name": t("app_short"),
                "start_url": "/",
                "display": "standalone",
                "background_color": "#f6f3ee",
                "theme_color": "#2f5d50",
                "lang": state.data.locale,
                "icons": [
                    {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                    {
                        "src": "/static/icon-maskable-512.png",
                        "sizes": "512x512",
                        "type": "image/png",
                        "purpose": "maskable",
                    },
                ],
            },
            media_type="application/manifest+json",
        )

    @page("/sw.js")
    def sw():
        return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript")

    app.state.smp = state
    return app


def _batch_for(state, plans, rid, day):
    pday = plans.day(day)
    if pday and pday.lunch == rid:
        for _, sheet in session_sheets(state.data, state.db, plans, pday.lunch_cook):
            for b in sheet:
                if b.recipe.id == rid and any(c.eat == day for c in b.containers):
                    return b
    return None


def _ahead(state, recipe, day, batch):
    """Recipe instructions, deadlines and scheduled work are distinct. Only show known times."""
    data = state.data
    t = Translator(data.locale)
    rows = []
    plans = Plans(data) if day and any(a.session for a in recipe.ahead) else None
    before = plans.sessions_before(day) if plans else []
    for a in recipe.ahead:
        due = at = None
        if day and not a.session:
            due = day - dt.timedelta(days=a.days)
        elif before:
            due = before[-1]
            slots = [session_at(data, due, s.morning) for _, s in plans.sessions_on(due)]
            if len(slots) == 1:
                at = slots[0]
        rows.append((a.step, due, at))
    jobs = [
        job
        for job in (tasklist.chat_tasks(data, state.db) if day else [])
        if job.recipe == recipe.id
        and job.eat == day
        and job.day <= day
        and job.kind not in ("buy", "move")
    ]
    asked = [job.text for job in jobs if job.kind in ("soak", "soak-fridge")]
    soaking = {x.id: data.ingredients[x.id].name for x in recipe.ingredients}
    soaking = {k: name for k, name in soaking.items() if data.ingredients[k].soak}
    for item in recipe.ingredients:
        ing = data.ingredients[item.id]
        others = [name for k, name in soaking.items() if k != ing.id]
        said = any(tasklist.soaks_it(text, ing.name, others) for text in asked)
        if ing.soak and (batch or not said):
            soak = batch.cook - dt.timedelta(days=1) if batch else None
            at = (times(data, "batch", soak) or [EVENING])[0] if soak else None
            rows.append((t("recipe_soak", name=ing.name), soak, at))
    if batch:
        rows.append((t("recipe_cook"), batch.cook, batch.at))
    for job in jobs:
        text = job.text.removeprefix("⏰ ")
        if (text, job.day, None) in rows:
            rows.remove((text, job.day, None))
        if (text, job.day, job.at) not in rows:
            rows.append((text, job.day, job.at))
    return sorted(rows, key=lambda row: (row[1] or dt.date.max, row[2] or ""))


def _local(path: str) -> bool:
    """A path on this site, never another one (a redirect after a form)."""
    return path.startswith("/") and not path.startswith(("//", "/\\"))


def _words(state: App):
    """A bot to word the tasks with (the running one, else one that never connects)."""
    if state.bot is not None:
        return state.bot
    from .bot import Bot

    return Bot(state)


def week_tasks(state: App, monday: dt.date) -> list[tuple[dt.date, list]]:
    """Each day of the week with its tasks (tasks.py): the planner's own steps, at the time the
    chat's reminder says them, and the reminders the chat set for that day."""
    days = [monday + dt.timedelta(days=i) for i in range(7)]
    jobs = _words(state).kitchen_tasks(days[0], days[-1])
    return [(d, [x for x in jobs if x.day == d]) for d in days]


def _spark(points, w: int = 280, h: int = 60) -> str:
    """An SVG polyline of the trend, or empty when there is nothing to draw."""
    if len(points) < 2:
        return ""
    xs = [(d - points[0][0]).days for d, _ in points]
    ys = [k for _, k in points]
    x0, x1 = min(xs), max(xs) or 1
    y0, y1 = min(ys), max(ys)
    if y1 - y0 < 0.5:
        y0, y1 = y0 - 0.5, y1 + 0.5
    pts = " ".join(
        f"{(x - x0) / (x1 - x0) * (w - 8) + 4:.1f},{h - 4 - (y - y0) / (y1 - y0) * (h - 8):.1f}"
        for x, y in zip(xs, ys, strict=True)
    )
    return (
        f'<svg viewBox="0 0 {w} {h}" class="spark"><polyline points="{pts}" fill="none" '
        f'stroke="currentColor" stroke-width="2"/></svg>'
    )


async def _guard(coro, name: str) -> None:
    try:
        await coro
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        from .bot import safe

        log.warning("%s stopped: %s", name, safe(e))


async def _loop(state: App) -> None:
    """Hourly: pull the data repo, keep a plan ready, run the weekly targets."""
    while True:
        try:
            await asyncio.to_thread(tick, state)
        except Exception as e:  # noqa: BLE001  keep serving; the next tick retries
            from .bot import safe

            log.warning("scheduler tick failed: %s", safe(e))
        await asyncio.sleep(3600)
