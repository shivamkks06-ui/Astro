import json
import os
import re
import unicodedata
from datetime import datetime
from typing import Optional, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.concurrency import run_in_threadpool
from timezonefinder import TimezoneFinder
from zoneinfo import ZoneInfo, available_timezones

try:
    from emergentintegrations.llm.chat import LlmChat, UserMessage, TextDelta, StreamDone
except ImportError:
    class TextDelta:
        def __init__(self, text: str = ''):
            self.text = text
    class StreamDone:
        pass
    class UserMessage:
        def __init__(self, content: str = '', role: str = 'user', **kwargs):
            self.content = content
            self.role = role
    class LlmChat:
        def __init__(self, *args, **kwargs):
            pass
        async def send_message(self, *args, **kwargs):
            return 'AI service is temporarily running in offline/fallback mode.'
        async def stream_message(self, *args, **kwargs):
            yield TextDelta('AI service is temporarily running in offline/fallback mode.')
            yield StreamDone()


import astro_calc
import astro_extras
import astro_report
import geo
import kundli_pdf as kundli_pdf_mod
from fastapi import Response
import horoscope
from core import db, now, new_id, current_user, rate_limit, client_ip, logger

router = APIRouter(prefix="/api")
CITIES = json.loads((astro_calc.DATA / "cities.json").read_text(encoding="utf-8"))
TZS = available_timezones()
_tf = None
MAX_SAVED = 100


def _fold(s):
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


for c in CITIES:
    c["_k"] = _fold(c["n"])


def _place(c, source):
    label = ", ".join(x for x in (c["n"], c["r"], c["c"]) if x)
    return {"label": label, "name": c["n"], "region": c["r"], "country": c["c"], "lat": c["lat"], "lon": c["lon"], "tz": c["tz"], "source": source}


@router.get("/places")
async def places(request: Request, q: str = Query(..., min_length=2, max_length=80), online: bool = False, page: int = Query(0, ge=0, le=20)):
    k = _fold(q.strip())
    if not online and geo.state["ready"]:
        await rate_limit(f"places:{client_ip(request)}", 120, 60)
        return await geo.search(q, page)
    if not online:
        hits = [c for c in CITIES if c["_k"].startswith(k)]
        if len(hits) < 10:
            hits += [c for c in CITIES if k in c["_k"] and not c["_k"].startswith(k)]
        hits.sort(key=lambda c: (c["cc"] != "IN", -c["p"]))
        return {"items": [_place(c, "offline") for c in hits[:10]], "source": "offline"}
    await rate_limit(f"osm:{client_ip(request)}", 10, 60)
    await rate_limit("osm:global", 50, 60)
    try:
        async with httpx.AsyncClient(timeout=8) as hc:
            r = await hc.get("https://nominatim.openstreetmap.org/search", params={"q": q, "format": "jsonv2", "limit": 6, "addressdetails": 0},
                             headers={"User-Agent": "NakshatraVeda/1.0 (birthplace lookup)"})
            r.raise_for_status()
            rows = r.json()
    except Exception:
        raise HTTPException(502, "Worldwide place search is unavailable right now. Pick a nearby city from the list instead.")
    global _tf
    if _tf is None:
        _tf = TimezoneFinder(in_memory=True)
    items = []
    for row in rows:
        lat, lon = round(float(row["lat"]), 4), round(float(row["lon"]), 4)
        tz = _tf.timezone_at(lng=lon, lat=lat)
        if tz:
            items.append({"label": row.get("display_name", "")[:160], "name": row.get("name") or q, "region": "", "country": "",
                          "lat": lat, "lon": lon, "tz": tz, "source": "openstreetmap"})
    return {"items": items, "source": "openstreetmap", "attribution": "© OpenStreetMap contributors"}


class BirthIn(BaseModel):
    name: Optional[str] = Field(None, max_length=60)
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    time: str = Field(..., pattern=r"^\d{2}:\d{2}$")
    place: str = Field(..., min_length=2, max_length=160)
    lat: float = Field(..., ge=-66.5, le=66.5)
    lon: float = Field(..., ge=-180, le=180)
    tz: str
    chart_style: Literal["north", "south"] = "north"
    time_unknown: bool = False
    time_accuracy: Optional[Literal["exact", "approximate", "unknown"]] = None
    coords_source: Optional[Literal["geonames", "offline", "openstreetmap", "manual"]] = None

    @model_validator(mode="after")
    def _noon(self):
        if self.time_accuracy == "unknown":
            self.time_unknown = True
        if self.time_unknown:
            self.time = "12:00"
            self.time_accuracy = "unknown"
        return self

    @field_validator("tz")
    @classmethod
    def _tz(cls, v):
        if v not in TZS:
            raise ValueError("Unknown time zone")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return v.strip() or None if v else None


def _full(b):
    c = astro_calc.kundli(b.date, b.time, b.lat, b.lon, b.tz)
    c["navamsa"] = astro_extras.navamsa(c)
    c["dashamsa"] = astro_extras.dashamsa(c)
    c["panchang"] = astro_extras.panchang(c, datetime.fromisoformat(c["birth"]["local"]), b.lat, b.lon)
    c["manglik"] = astro_extras.manglik(c)
    c["analysis"] = astro_report.analyse(c)
    c["report"] = astro_report.report(c, c["analysis"], b.time_unknown, b.time_accuracy == "approximate")
    return c


async def _calc(b: BirthIn):
    try:
        return await run_in_threadpool(_full, b)
    except ValueError as e:
        raise HTTPException(422, str(e) if "year" in str(e) else "Invalid birth date or time")


@router.post("/kundli/pdf")
async def kundli_pdf(b: BirthIn, request: Request):
    await rate_limit(f"kundli:{client_ip(request)}", 30, 60)
    pdf = await run_in_threadpool(kundli_pdf_mod.build, b.model_dump(), await _calc(b))
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": 'attachment; filename="NakshatraVeda-Kundli.pdf"'})


@router.get("/kundlis/{kid}/pdf")
async def saved_pdf(kid: str, user=Depends(current_user)):
    r = await _own(kid, user)
    pdf = await run_in_threadpool(kundli_pdf_mod.build, r["input"], await _calc(BirthIn(**r["input"])), r.get("ai_report"))
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": 'attachment; filename="NakshatraVeda-Kundli.pdf"'})


@router.post("/kundli/calculate")
async def calculate(b: BirthIn, request: Request):
    await rate_limit(f"kundli:{client_ip(request)}", 30, 60)
    return {"input": b.model_dump(), "chart": await _calc(b)}


class MatchIn(BaseModel):
    boy: BirthIn
    girl: BirthIn


@router.post("/kundli/match")
async def match(m: MatchIn, request: Request):
    await rate_limit(f"kundli:{client_ip(request)}", 30, 60)
    boy, girl = await _calc(m.boy), await _calc(m.girl)
    return {"boy": m.boy.model_dump(), "girl": m.girl.model_dump(), "result": astro_extras.match(boy, girl)}


@router.get("/kundlis")
async def list_kundlis(user=Depends(current_user)):
    rows = await db.kundlis.find({"user_id": user["_id"]}).sort("created_at", -1).to_list(MAX_SAVED)
    return {"items": [{"id": r["_id"], **r["input"], "moon_sign": r["moon_sign"], "ascendant": r["ascendant"], "created_at": r["created_at"]} for r in rows]}


@router.post("/kundlis")
async def save_kundli(b: BirthIn, user=Depends(current_user)):
    await rate_limit(f"kundli-save:{user['_id']}", 20, 60)
    dup = await db.kundlis.find_one({"user_id": user["_id"], "input.date": b.date, "input.time": b.time, "input.lat": b.lat, "input.lon": b.lon, "input.name": b.name,
                                     "input.time_unknown": True if b.time_unknown else {"$ne": True}})
    if dup:
        return {"id": dup["_id"], "duplicate": True}
    if await db.kundlis.count_documents({"user_id": user["_id"]}) >= MAX_SAVED:
        raise HTTPException(409, f"You can save up to {MAX_SAVED} charts. Delete one to save another.")
    chart = await _calc(b)
    kid = new_id()
    await db.kundlis.insert_one({"_id": kid, "user_id": user["_id"], "input": b.model_dump(), "moon_sign": chart["moon_sign"],
                                 "ascendant": chart["ascendant"]["sign"], "created_at": now()})
    return {"id": kid, "duplicate": False}


async def _own(kid, user):
    r = await db.kundlis.find_one({"_id": kid, "user_id": user["_id"]})
    if not r:
        raise HTTPException(404, "Chart not found")
    return r


@router.get("/kundlis/{kid}")
async def get_kundli(kid: str, user=Depends(current_user)):
    r = await _own(kid, user)
    try:
        b = BirthIn(**r["input"])
    except ValueError:
        raise HTTPException(422, "This saved chart has invalid birth details. Delete it and create it again.")
    return {"id": r["_id"], "input": r["input"], "chart": await _calc(b), "ai_report": r.get("ai_report")}


AI_SYSTEM = ("You are a careful Vedic astrology writer for NakshatraVeda. Use ONLY the calculated facts given. Never invent placements, dates or yogas. "
             "Write balanced guidance: no guarantees, no fear, no medical diagnosis, no death or illness predictions, no marriage or divorce dates, "
             "never push gemstones, pujas or paid services. Plain English, warm and respectful.")
AI_KEYS = ["personality", "career", "finance", "relationships", "education", "wellbeing", "dasha"]


def _facts(c, r):
    return {"d10_lagna": c["dashamsa"]["ascendant"]["sign"], "d9_lagna": c["navamsa"]["ascendant"]["sign"], "time_unknown": r["input"].get("time_unknown", False), "summary": c["report"]["summary"],
            "planets": c["analysis"]["planets"], "houses": [{k: h[k] for k in ("house", "sign", "lord", "lord_in_house", "occupants")} for h in c["analysis"]["houses"]],
            "yogas": [y["name"] for y in c["analysis"]["yogas"]], "doshas": [d["name"] for d in c["analysis"]["doshas"]], "dasha_current": c["dasha"]["current"]}


CHAT_LIMIT = 3


class ChatIn(BaseModel):
    text: str = Field(min_length=2, max_length=500)
    lang: Literal["en", "hi"] = "en"


def _today_key(uid):
    return f"{uid}:{datetime.now(ZoneInfo('Asia/Kolkata')):%Y-%m-%d}"


@router.get("/kundlis/{kid}/chat")
async def chat_history(kid: str, user=Depends(current_user)):
    await _own(kid, user)
    msgs = await db.kundli_chats.find({"kundli_id": kid, "user_id": user["_id"]}, {"_id": 0, "role": 1, "text": 1}).sort("at", 1).to_list(100)
    u = await db.astro_ai_usage.find_one({"_id": _today_key(user["_id"])})
    return {"messages": msgs, "left": max(0, CHAT_LIMIT - (u or {}).get("n", 0)), "limit": CHAT_LIMIT}


@router.post("/kundlis/{kid}/chat")
async def chat_send(kid: str, m: ChatIn, user=Depends(current_user)):
    r = await _own(kid, user)
    key = _today_key(user["_id"])
    u = await db.astro_ai_usage.find_one_and_update({"_id": key, "n": {"$lt": CHAT_LIMIT}}, {"$inc": {"n": 1}}, upsert=False, return_document=True)
    if not u:
        try:
            await db.astro_ai_usage.insert_one({"_id": key, "n": 1})
        except Exception:
            raise HTTPException(429, "You have used today's 5 Astro AI questions. Come back tomorrow.")
    try:
        c = await _calc(BirthIn(**r["input"]))
        hist = await db.kundli_chats.find({"kundli_id": kid, "user_id": user["_id"]}, {"_id": 0, "role": 1, "text": 1}).sort("at", -1).to_list(6)
        convo = "\n".join(f"{h['role']}: {h['text']}" for h in reversed(hist))
        lang = "simple Hindi (Devanagari)" if m.lang == "hi" else "simple English"
        prompt = ("Calculated chart facts:\n" + json.dumps(_facts(c, r), default=str) + "\nEarlier conversation:\n" + (convo or "none") +
                  f"\nUser question: {m.text}\nAnswer in {lang}, 4-8 sentences, citing the specific placements or dasha you rely on. "
                  "If the question is not about this chart or astrology, politely decline. If time_unknown is true, avoid Lagna/house claims.")
        text = (await _call_gemini(AI_SYSTEM.replace("Plain English, warm", "Warm, concise"), prompt, max_tokens=300)).strip()
        text = text.strip()[:3000]
        if not text:
            raise ValueError("empty")
    except Exception as exc:
        logger.exception("astro ai chat failed")
        await db.astro_ai_usage.update_one({"_id": key}, {"$inc": {"n": -1}})
        raise HTTPException(502, "Astro AI could not answer right now. Your question was not counted.")
    t0 = now()
    await db.kundli_chats.insert_many([{"kundli_id": kid, "user_id": user["_id"], "role": "user", "text": m.text, "at": t0},
                                       {"kundli_id": kid, "user_id": user["_id"], "role": "ai", "text": text, "at": now()}])
    got = await db.astro_ai_usage.find_one({"_id": key})
    return {"reply": text, "left": max(0, CHAT_LIMIT - got["n"])}


@router.post("/kundlis/{kid}/ai-report")
async def ai_report(kid: str, user=Depends(current_user)):
    r = await _own(kid, user)
    if r.get("ai_report"):
        return r["ai_report"]
    got = await db.kundlis.find_one_and_update({"_id": kid, "user_id": user["_id"], "ai_pending": {"$ne": True}}, {"$set": {"ai_pending": True}})
    if not got:
        raise HTTPException(409, "The AI interpretation is already being written. Try again in a minute.")
    try:
        await rate_limit(f"kundli-ai:{user['_id']}", 5, 3600)
        c = await _calc(BirthIn(**r["input"]))
        facts = _facts(c, r)
        prompt = ("Calculated chart facts:\n" + json.dumps(facts, default=str) + "\nReturn JSON only: {" + ", ".join(f'\"{k}\": \"...\"' for k in AI_KEYS) +
                  "}. Each value is 5-7 sentences in this order: (1) the actual chart evidence from the facts, (2) the traditional reasoning, "
                  "(3) positive potential, (4) challenges and limits, (5) one or two practical recommendations. Be specific to these facts; avoid generic filler and repetition. "
                  "If time_unknown is true, avoid Lagna and house-based claims and say so.")
        raw = await _call_gemini(AI_SYSTEM, prompt, max_tokens=1500, json_mode=True)
        data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        out = {"sections": {k: str(data.get(k, ""))[:1500] for k in AI_KEYS}, "model": "claude-sonnet-4-5", "created_at": now()}
        await db.kundlis.update_one({"_id": kid}, {"$set": {"ai_report": out}})
        return out
    except HTTPException:
        raise
    except Exception:
        logger.exception("kundli ai report failed")
        raise HTTPException(502, "The AI interpretation could not be written right now. Please try again later.")
    finally:
        await db.kundlis.update_one({"_id": kid}, {"$unset": {"ai_pending": ""}})


HI_SYSTEM = ("You translate Vedic astrology report text from English to natural, respectful Hindi (Devanagari). Keep numbers, degrees, dates and "
             "symbols unchanged. Use standard Hindi astrology terms (lagna, bhava, rashi, nakshatra, dasha, yoga). Do not add or remove meaning.")


def _hi_strings(rep, ai):
    out = []
    for s in rep["sections"]:
        out += [s["title"], *s["facts"], *s["text"], *s["unavailable"]]
        for it in s.get("items", []):
            out += [it["title"]] + [str(x) for row in it["rows"] for x in row]
        out += [d["task"] for d in (s.get("checklist") or [])]
    out += list(((ai or {}).get("sections") or {}).values())
    return [x for x in dict.fromkeys(out) if isinstance(x, str) and re.search("[A-Za-z]{2}", x)]


async def _hi_batch(kid, i, chunk):
    raw = await _call_gemini(HI_SYSTEM, prompt, max_tokens=1500, json_mode=True)
    arr = json.loads(re.search(r"\[.*\]", text, re.S).group(0))
    return [[a, str(b)] for a, b in zip(chunk, arr) if b] if len(arr) == len(chunk) else []


@router.post("/kundlis/{kid}/hindi")
async def hindi_report(kid: str, user=Depends(current_user)):
    r = await _own(kid, user)
    c = await _calc(BirthIn(**r["input"]))
    have = {a: b for a, b in r.get("hi_pairs", [])}
    todo = [x for x in _hi_strings(c["report"], r.get("ai_report")) if x not in have]
    if todo:
        await rate_limit(f"kundli-hi:{user['_id']}", 6, 3600)
        import asyncio
        try:
            res = await asyncio.gather(*[_hi_batch(kid, i, todo[i:i + 60]) for i in range(0, len(todo), 60)])
        except Exception:
            logger.exception("hindi report failed")
            raise HTTPException(502, "Hindi report could not be prepared right now. Please try again.")
        for part in res:
            have.update({a: b for a, b in part})
        await db.kundlis.update_one({"_id": kid}, {"$set": {"hi_pairs": [[a, b] for a, b in have.items()]}})
    return {"map": have, "missing": len([x for x in todo if x not in have])}


@router.delete("/kundlis/{kid}")
async def delete_kundli(kid: str, user=Depends(current_user)):
    await _own(kid, user)
    await db.kundlis.delete_one({"_id": kid, "user_id": user["_id"]})
    return {"ok": True}


@router.get("/horoscope/daily")
async def daily(date: Optional[str] = None):
    try:
        return await horoscope.daily(date)
    except ValueError as e:
        raise HTTPException(422, str(e))



_TODAY = {}


@router.get("/panchang/today")
async def panchang_today(lat: float = Query(28.6139, ge=-66.5, le=66.5), lon: float = Query(77.2090, ge=-180, le=180),
                         tz: str = "Asia/Kolkata", place: str = Query("New Delhi", max_length=120)):
    if tz not in TZS:
        raise HTTPException(422, "Unknown time zone")
    local = datetime.now(ZoneInfo(tz)).replace(second=0, microsecond=0)
    key = f"{local:%Y-%m-%d %H}|{lat:.3f}|{lon:.3f}|{tz}"
    if key not in _TODAY:
        def work():
            c = astro_calc.kundli(local.strftime("%Y-%m-%d"), local.strftime("%H:%M"), lat, lon, tz)
            p = astro_extras.panchang(c, local, lat, lon)
            return {"date": local.strftime("%Y-%m-%d"), "tz": tz, "tithi": p["tithi"], "paksha": p["paksha"],
                    "nakshatra": p["nakshatra"], "yoga": p["yoga"], "vara": p["vara"], "muhurta": astro_extras.muhurta(local, lat, lon)}
        if len(_TODAY) > 500:
            _TODAY.clear()
        _TODAY[key] = await run_in_threadpool(work)
    return {**_TODAY[key], "place": place}

async def _call_gemini(system: str, prompt: str, max_tokens: int = 350, json_mode: bool = False) -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set")

    primary = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite").strip()
    models = []
    for m in [primary, "gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-flash-latest"]:
        if m and m not in models:
            models.append(m)

    gen_cfg = {"maxOutputTokens": max_tokens, "temperature": 0.4}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    last_exc = None
    async with httpx.AsyncClient(timeout=35.0) as client:
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            for attempt in range(2):
                r = await client.post(
                    url,
                    params={"key": api_key},
                    json={
                        "system_instruction": {"parts": [{"text": system}]},
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": gen_cfg,
                    },
                )
                if r.status_code == 429:
                    logger.warning("Gemini 429 on %s (attempt %s)", model, attempt + 1)
                    last_exc = RuntimeError(f"429 rate limit on {model}")
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                if r.status_code == 404:
                    logger.warning("Gemini 404 on %s, trying next model", model)
                    last_exc = RuntimeError(f"404 on {model}")
                    break
                if r.status_code >= 400:
                    logger.error("Gemini HTTP %s (%s): %s", r.status_code, model, r.text[:300])
                    r.raise_for_status()

                data = r.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    raise RuntimeError("Gemini returned no candidates")
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(part.get("text", "") for part in parts).strip()
                if not text:
                    raise RuntimeError("Gemini returned empty text")
                return text

    raise last_exc or RuntimeError("All Gemini models failed")
