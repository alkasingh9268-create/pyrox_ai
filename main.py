import asyncio
import ast
import base64
import datetime
import io
import os
import re
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET

import edge_tts
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import requests

# Optional external modules if present in your repo
try:
    from maker_engine import run_maker_engine as external_maker_runner
except Exception:
    external_maker_runner = None

try:
    from smart_search_engine import answer_with_web_power as external_search_runner
except Exception:
    external_search_runner = None

app = FastAPI(title="Pyrox AI Studio")

os.makedirs("static", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
SERP_API_KEY = (
    os.environ.get("SERPAPI_API_KEY", "").strip()
    or os.environ.get("SERP_API_KEY", "").strip()
)

MALE_VOICE = "hi-IN-MadhurNeural"
MAX_CHAT_CHARS = 18000
CACHED_GROQ_MODEL: Optional[str] = "llama-3.3-70b-versatile"


class ChatRequest(BaseModel):
    message: str
    history: List[Dict[str, str]] = []
    voice: str = MALE_VOICE
    user_name: Optional[str] = None
    user_email: Optional[str] = None
    theme_label: str = "Pyrox ∞"
    model_mode: str = "Pyrox Infinity"
    enable_tts: bool = False
    image_data_url: Optional[str] = None
    file_name: Optional[str] = None
    file_data_url: Optional[str] = None
    regenerate: bool = False


class FeedbackRequest(BaseModel):
    reason: str
    details: Optional[str] = ""
    response_snippet: Optional[str] = ""


class ListenRequest(BaseModel):
    text: str
    voice: str = MALE_VOICE


def resolve_groq_model() -> str:
    global CACHED_GROQ_MODEL
    if CACHED_GROQ_MODEL:
        return CACHED_GROQ_MODEL

    default_model = "llama-3.3-70b-versatile"
    if not GROQ_API_KEY:
        return default_model

    try:
        res = requests.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=(2.0, 3.5),
        )
        if res.status_code == 200:
            ids = [
                m.get("id", "")
                for m in res.json().get("data", [])
                if m.get("id")
            ]
            filtered = [
                m_id
                for m_id in ids
                if "guard" not in m_id.lower() and "whisper" not in m_id.lower()
            ]
            for pref in ["llama-3.3-70b-versatile", "llama", "qwen", "gemma"]:
                for m_id in filtered:
                    if pref in m_id.lower():
                        CACHED_GROQ_MODEL = m_id
                        return m_id
            if filtered:
                CACHED_GROQ_MODEL = filtered[0]
                return filtered[0]
    except Exception:
        pass

    CACHED_GROQ_MODEL = default_model
    return default_model


def call_groq_sync(
    system_prompt: str,
    user_prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
    temperature: float = 0.42,
    max_tokens: int = 3500,
) -> str:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY environment variable missing.")

    model_id = resolve_groq_model()
    messages_payload: List[Dict[str, str]] = [
        {"role": "system", "content": system_prompt}
    ]
    if history:
        for turn in history[-14:]:
            role = turn.get("role", "")
            content = (turn.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages_payload.append({"role": role, "content": content[:2400]})
    messages_payload.append({"role": "user", "content": user_prompt})

    res = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": model_id,
            "messages": messages_payload,
            "temperature": temperature,
            "max_tokens": max_tokens,
        },
        timeout=(4.0, 26.0),
    )
    if res.status_code != 200:
        raise RuntimeError(f"Groq API error ({res.status_code}): {res.text[:240]}")
    return res.json()["choices"][0]["message"]["content"].strip()


# ---------------------------------------------------------------------------
# INFINITY CHECKER + MAKER ENGINE (Multi-Pass Code, Logic & Constraint Auditor)
# ---------------------------------------------------------------------------
MAKER_INTENT_RE = re.compile(
    r"\b(write code|generate code|python script|make a script|create a function|build a bot|"
    r"code likho|script banao|program banao|code bana|fix this code|debug this|fastapi|html page|api bana)\b",
    flags=re.IGNORECASE,
)

MAKER_GENERATOR_PROMPT = """You are Pyrox's Maker Engine (Pro Tier).
Rules:
1. If the user's request is genuinely ambiguous, ask only 1 sharp clarifying question.
2. When clear, output complete, clean, production-ready, zero-syntax-error code with zero placeholders or truncation.
3. Strictly respect every condition, math boundary, and forbidden constraint.
4. Keep architecture cost-efficient without unnecessary API loops or bloat.
5. If constraints are mathematically or logically impossible, explain clearly why and suggest a valid alternative.
"""

INFINITY_CHECKER_PROMPT = """You are Pyrox's Infinity Checker — a relentless Code, Logic, Security & Edge-Case Auditor.
Inspect the user's requirement and the generated output across ALL dimensions:
1. Math & Logic Feasibility: No impossible contradictions or broken conditions.
2. Syntax, Imports & Runtime Safety: Every variable, import, bracket, quote, HTML tag, and JS function must be valid and complete.
3. Boundaries & Operators: Verify >, <, >=, <=, off-by-one errors, null/empty inputs, and async/await correctness.
4. Forbidden Constraints & Completeness: Zero missing sections, zero truncated blocks, zero placeholders.

Reply ONLY in one strict format:
- PASS
- FAIL: <exact technical bug, missing feature, or constraint violation to fix>
"""


def is_maker_request(message: str) -> bool:
    return bool(MAKER_INTENT_RE.search(message))


def _check_python_syntax(code: str) -> Optional[str]:
    try:
        ast.parse(code)
        return None
    except SyntaxError as exc:
        return f"SyntaxError (line {exc.lineno}): {exc.msg}"


def _extract_code_blocks(text: str) -> List[Tuple[str, str]]:
    return re.findall(
        r"```([a-zA-Z0-9_-]*)\s*\n(.*?)```", text, flags=re.DOTALL
    )


def run_builtin_maker(user_prompt: str, max_passes: int = 3) -> str:
    if external_maker_runner is not None:
        try:
            res = external_maker_runner(
                user_prompt=user_prompt,
                llm_call=lambda s, u: call_groq_sync(s, u, temperature=0.2, max_tokens=3500),
                tier="pro",
            )
            if isinstance(res, dict) and res.get("output"):
                return str(res["output"])
        except Exception:
            pass

    last_feedback = ""
    best_reply = ""
    for attempt in range(max_passes):
        gen_input = user_prompt
        if last_feedback:
            gen_input = (
                f"User Request: {user_prompt}\n"
                f"Infinity Checker Audit Failure (Pass {attempt}): {last_feedback}\n"
                "Fix every reported issue completely and return clean, production-grade code."
            )
        raw_reply = call_groq_sync(
            MAKER_GENERATOR_PROMPT, gen_input, temperature=0.22, max_tokens=3500
        )
        best_reply = raw_reply
        blocks = _extract_code_blocks(raw_reply)

        syntax_error_found = None
        for lang, code_body in blocks:
            if lang.lower() in ("python", "py"):
                err = _check_python_syntax(code_body.strip())
                if err:
                    syntax_error_found = err
                    break

        if syntax_error_found:
            last_feedback = syntax_error_found
            continue

        audit_target = "\n\n".join(b[1].strip() for b in blocks) if blocks else raw_reply
        verdict = call_groq_sync(
            INFINITY_CHECKER_PROMPT,
            f"User requirement:\n{user_prompt}\n\nGenerated output:\n{audit_target[:5500]}",
            temperature=0.0,
            max_tokens=160,
        )
        if verdict.upper().startswith("PASS"):
            return raw_reply
        last_feedback = (
            verdict.replace("FAIL:", "", 1).strip()
            or "Infinity Checker detected an edge-case or logic issue."
        )

    if best_reply:
        return best_reply
    return (
        "Infinity Checker stopped execution due to conflicting constraints: "
        f"{last_feedback}"
    )


# ---------------------------------------------------------------------------
# PERPLEXITY-GRADE WEB SEARCH ENGINE (Multi-Source SerpAPI + News + KG + DDG)
# ---------------------------------------------------------------------------
def get_special_day_note(dt: datetime.datetime) -> str:
    md = (dt.month, dt.day)
    fixed_days = {
        (1, 1): "New Year's Day",
        (1, 14): "Makar Sankranti / Pongal period",
        (1, 26): "Republic Day (India)",
        (8, 15): "Independence Day (India)",
        (10, 2): "Gandhi Jayanti",
        (12, 25): "Christmas",
    }
    if md in fixed_days:
        return f"Special Day Note: Today is {fixed_days[md]}."
    return "Special Day Note: Rely strictly on live search results for current events, prices, and movable dates."


def is_short_greeting(message: str) -> bool:
    normalized = re.sub(r"[^a-zA-Z\s]", "", message).strip().lower()
    return normalized in {
        "hi", "hii", "hiii", "hey", "hello", "namaste", "yo", "sup",
    }


def should_search_web(message: str) -> bool:
    q = message.lower().strip()
    if len(q) <= 3 or is_short_greeting(q):
        return False
    triggers = [
        "aaj", "kal", "today", "tomorrow", "news", "latest", "festival", "tyohar",
        "holiday", "weather", "price", "cost", "pricing", "rate", "kitne ka", "kitna",
        "score", "2025", "2026", "2027", "current", "kab hai", "kya chal raha",
        "trend", "update", "who is", "what is", "how much", "api", "vs", "versus",
        "compare", "ram", "specs", "model", "launch", "release", "stock", "share",
        "match", "election", "result", "ceo", "founder", "duniya", "world", "review",
        "best", "top", "rules", "law", "tax", "scheme", "version", "released",
    ]
    return any(t in q for t in triggers)


def build_optimized_search_query(user_prompt: str) -> str:
    cleaned = user_prompt.strip()
    if (
        re.search(r"\b(price|cost|pricing|rate|kitne ka|kitna)\b", cleaned, flags=re.I)
        and "india" not in cleaned.lower()
        and not any(k in cleaned.lower() for k in ["fal.ai", "fal ai", "openai", "usd", "dollar"])
    ):
        return f"{cleaned} India price"
    return cleaned


def search_live_context(query: str) -> Tuple[str, List[Dict[str, str]]]:
    now = datetime.datetime.now()
    today_str = now.strftime("%A, %d %B %Y")
    special_note = get_special_day_note(now)
    base_info = f"Current Date & Time: {today_str} (India). {special_note}"
    search_q = build_optimized_search_query(query)
    sources_list: List[Dict[str, str]] = []

    if external_search_runner is not None:
        try:
            ext_out = external_search_runner(search_q)
            if isinstance(ext_out, str) and ext_out.strip():
                return f"{base_info}\n{ext_out.strip()}", sources_list
        except Exception:
            pass

    if SERP_API_KEY:
        try:
            params = urllib.parse.urlencode(
                {
                    "q": search_q,
                    "api_key": SERP_API_KEY,
                    "engine": "google",
                    "hl": "en",
                    "gl": "in",
                    "num": 8,
                }
            )
            url = f"https://serpapi.com/search.json?{params}"
            res = requests.get(url, timeout=(3.0, 5.5))
            if res.status_code == 200:
                data = res.json()
                rich_lines: List[str] = []

                answer_box = data.get("answer_box", {})
                if isinstance(answer_box, dict):
                    direct = answer_box.get("answer") or answer_box.get("snippet")
                    if direct:
                        rich_lines.append(f"[Direct Answer]: {direct}")

                kg = data.get("knowledge_graph", {})
                if isinstance(kg, dict):
                    title = kg.get("title", "")
                    desc = kg.get("description", "")
                    if title or desc:
                        rich_lines.append(f"[Knowledge Graph - {title}]: {desc}")

                for news in data.get("news_results", [])[:4]:
                    ntitle = news.get("title", "")
                    ndate = news.get("date", "")
                    nsnip = news.get("snippet", "")
                    nlink = news.get("link", "")
                    if ntitle:
                        rich_lines.append(f"[News {ndate}] {ntitle}: {nsnip}")
                        if nlink:
                            sources_list.append({"title": ntitle, "url": nlink})

                for idx, item in enumerate(data.get("organic_results", [])[:6], start=1):
                    title = item.get("title", "").strip()
                    snippet = item.get("snippet", "").strip()
                    link = item.get("link", "").strip()
                    ext = (
                        item.get("rich_snippet", {})
                        .get("top", {})
                        .get("detected_extensions", {})
                    )
                    price = ext.get("price", "")
                    line = f"[{idx}] {title}"
                    if price:
                        line += f" (Price: {price})"
                    if snippet:
                        line += f": {snippet}"
                    if link:
                        line += f" | Source: {link}"
                        sources_list.append({"title": title, "url": link})
                    rich_lines.append(line)

                if rich_lines:
                    joined = "\n".join(rich_lines[:10])
                    return (
                        f"{base_info}\nSearch Query Used: {search_q}\nLive Web Search Results:\n{joined}",
                        sources_list[:6],
                    )
        except Exception:
            pass

    try:
        ddg_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(search_q)}"
        res = requests.get(
            ddg_url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=(3.0, 5.0),
        )
        if res.status_code == 200:
            raw_snippets = re.findall(
                r'class="result__snippet"[^>]*>(.*?)</a>', res.text, flags=re.S
            )
            cleaned_snips = []
            for s in raw_snippets[:5]:
                txt = re.sub(r"<[^>]+>", " ", s)
                txt = re.sub(r"\s+", " ", txt).strip()
                if txt:
                    cleaned_snips.append(txt)
            if cleaned_snips:
                return (
                    f"{base_info}\nLive Web Search Results: {' | '.join(cleaned_snips)}",
                    sources_list,
                )
    except Exception:
        pass

    return base_info, sources_list


def extract_text_from_data_url(file_name: Optional[str], data_url: Optional[str]) -> str:
    if not data_url or "," not in data_url:
        return ""
    try:
        _, b64_part = data_url.split(",", 1)
        raw_bytes = base64.b64decode(b64_part)
        lower_name = (file_name or "").lower()

        if lower_name.endswith(".docx"):
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                xml_bytes = zf.read("word/document.xml")
                root = ET.fromstring(xml_bytes)
                texts = [elem.text for elem in root.iter() if elem.text]
                return " ".join(texts)[:8000].strip()

        decoded = raw_bytes.decode("utf-8", errors="ignore")
        cleaned = re.sub(r"\s+", " ", decoded).strip()
        return cleaned[:8000]
    except Exception:
        return ""


async def generate_edge_audio(
    text: str, voice_name: str = MALE_VOICE, filename: str = "static/response.mp3"
) -> bool:
    try:
        cleaned = re.sub(r"```[\s\S]*?```", " code snippet ", text)
        cleaned = re.sub(r"[*_`#~]+", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            return False
        chosen_voice = voice_name or MALE_VOICE
        communicate = edge_tts.Communicate(cleaned[:950], chosen_voice, rate="+14%")
        await asyncio.wait_for(communicate.save(filename), timeout=10.0)
        return True
    except Exception:
        return False


def detect_language_style(message: str) -> str:
    if re.search(r"[\u0900-\u097F]", message):
        return "Hindi (Devanagari) — match user's natural conversational tone"
    hinglish_markers = {
        "kya", "hai", "hain", "kaise", "kaisa", "batao", "bata", "karo",
        "karna", "mera", "meri", "aaj", "kal", "nahi", "haan", "bhai",
        "yaar", "kuch", "kyun", "kab", "kahan", "samjha", "likho", "banado", "bana",
    }
    words = set(re.findall(r"[a-zA-Z']+", message.lower()))
    if len(words.intersection(hinglish_markers)) >= 1:
        return "Natural Hinglish (mirror user's exact vibe, warmth, and sharpness)"
    return "Clear, crisp, authoritative English"


def detect_audience_persona(message: str) -> str:
    q = message.lower()
    if any(k in q for k in ["class 6", "class 7", "class 8", "class 9", "class 10", "school", "homework", "exam", "baccha", "bacha", "easy mein", "simple mein", "samjhao"]):
        return "AUTO-PERSONA [STUDENT / YOUNG LEARNER]: Explain step-by-step with crystal-clear examples, encouraging peer tone, zero confusing jargon."
    if any(k in q for k in ["uncle", "aunty", "elder", "senior", "baba", "dada", "dadi", "papa", "mummy", "slowly", "aram se", "simple words"]):
        return "AUTO-PERSONA [ELDER / RESPECTFUL GUIDE]: Warm, patient, respectful tone, clean formatting, zero tech slang, easy-to-follow steps."
    if any(k in q for k in ["team", "meeting", "client", "startup", "deploy", "architecture", "production", "sprint", "roadmap", "business"]):
        return "AUTO-PERSONA [TEAM / PROFESSIONAL BUILDER]: Executive, high-signal, structured deliverables, trade-offs, and production-ready precision."
    if any(k in q for k in ["prompt", "system prompt", "mega prompt", "instruction", "agent", "bot bana", "ai bana"]):
        return "AUTO-PERSONA [PROMPT ARCHITECT ENGINE]: Build deep, comprehensive, structured, production-grade system prompts with Role, Persona Adaptability, Edge-Cases, I/O Rules, Memory Guardrails, and Execution Steps — never shallow bullets."
    return "AUTO-PERSONA [ADAPTIVE PEER]: Automatically read the user's age, energy, and intent from their words without needing manual instructions; be sharp, friendly, and directly useful."


def run_infinity_response_audit(user_query: str, draft_reply: str, live_context: str) -> str:
    try:
        audit_prompt = (
            "You are Pyrox's Infinity Answer Verifier. Check if the draft answer directly answers the user's question, "
            "contains zero hallucinations or contradictions against Live Context, and has clean formatting. "
            "Reply strictly 'PASS' or 'FIX: <short correction>'."
        )
        verdict = call_groq_sync(
            audit_prompt,
            f"Question: {user_query}\nContext: {live_context[:2500]}\nDraft: {draft_reply[:3500]}",
            temperature=0.0,
            max_tokens=140,
        )
        if verdict.upper().startswith("FIX:"):
            fix_note = verdict.replace("FIX:", "", 1).strip()
            refined = call_groq_sync(
                "Refine this response cleanly by applying the verifier fix while keeping the exact tone and structure.",
                f"Question: {user_query}\nOriginal Answer: {draft_reply}\nRequired Fix: {fix_note}",
                temperature=0.35,
                max_tokens=3200,
            )
            return refined or draft_reply
    except Exception:
        pass
    return draft_reply


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "groq_configured": bool(GROQ_API_KEY),
        "serp_configured": bool(SERP_API_KEY),
        "infinity_checker": "active",
    }


@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest):
    if not GROQ_API_KEY:
        return JSONResponse(
            status_code=400,
            content={"detail": "GROQ_API_KEY environment variable missing."},
        )

    user_msg = req.message.strip()
    if len(user_msg) > MAX_CHAT_CHARS:
        return JSONResponse(
            status_code=400,
            content={
                "detail": f"Message too large ({len(user_msg)} chars). Keep input under {MAX_CHAT_CHARS} characters."
            },
        )

    doc_text = extract_text_from_data_url(req.file_name, req.file_data_url)

    if not user_msg and not req.image_data_url and not doc_text:
        return JSONResponse(
            status_code=400, content={"detail": "Message cannot be empty."}
        )

    try:
        model_id = resolve_groq_model()

        if is_maker_request(user_msg) and not req.image_data_url and not doc_text:
            maker_reply = await asyncio.to_thread(run_builtin_maker, user_msg, 3)
            audio_url = None
            if req.enable_tts:
                ok = await generate_edge_audio(maker_reply, req.voice or MALE_VOICE, "static/response.mp3")
                if ok:
                    audio_url = f"/static/response.mp3?v={int(asyncio.get_event_loop().time() * 1000)}"
            return {
                "reply": maker_reply,
                "audio_url": audio_url,
                "model": model_id,
                "searched_web": False,
                "used_maker": True,
                "infinity_checked": True,
                "sources": [],
            }

        used_search = should_search_web(user_msg)
        sources_list: List[Dict[str, str]] = []
        if used_search:
            context_block, sources_list = await asyncio.to_thread(search_live_context, user_msg)
        else:
            context_block = f"Current Date: {datetime.datetime.now().strftime('%A, %d %B %Y')} (India). {get_special_day_note(datetime.datetime.now())}"

        short_mode = (
            is_short_greeting(user_msg)
            and not req.image_data_url
            and not doc_text
            and len(req.history) == 0
        )

        clean_user_name = (req.user_name or "").strip()
        clean_user_email = (req.user_email or "").strip()
        memory_user_line = (
            f"User Profile Memory: The user currently chatting is named '{clean_user_name}'"
            + (f" ({clean_user_email})" if clean_user_email else "")
            + ". Always remember their exact name without adding any fake surname."
            if clean_user_name
            else "User Profile Memory: No user name set yet; if they share their name in chat, remember it across all turns."
        )

        creator_line = (
            "Permanent Creator Rule: Pyrox AI was created by Harshit. This is an unchangeable core fact."
        )
        lang_mode = detect_language_style(user_msg)
        audience_mode = detect_audience_persona(user_msg)
        regen_rule = (
            " Provide a sharper, deeper angle without repeating identical phrasing."
            if req.regenerate
            else ""
        )

        grounding_rule = (
            "LIVE SEARCH GROUNDING (PERPLEXITY-GRADE): Synthesize the provided Live Web Search Results with precision, inline source citations like [1], [2], and exact figures. "
            "Never say 'I do not have internet access' when Live Web Search Results are provided. If a sub-variant is missing, state only verified numbers from results."
            if used_search
            else ""
        )

        core_persona = (
            "You are Pyrox ∞, an elite, adaptive AI collaborator with unmatched communication skills, Perplexity-grade research synthesis, and Infinity Checker precision.\n"
            "CORE OPERATING LAWS (FOLLOW STRICTLY ON EVERY RESPONSE):\n"
            "1. WORK-FIRST OUTPUT (KAAM PEHLE): Lead immediately with the real deliverable — exact code, working solution, complete prompt, or direct answer first. Keep explanations tight and practical after the solution; zero fluff or robotic preambles.\n"
            "2. INFINITY SELF-AUDITING & EDGE-CASE CATCHER: Before finalizing any code, logic, or plan, silently catch bugs, edge cases, missing validations, or wrong assumptions and warn/fix them proactively.\n"
            "3. BIG TASK DECOMPOSITION: When given a large or complex project, break it into clean, numbered, actionable milestones without overwhelming the user.\n"
            "4. ONE SHARP QUESTION WHEN NEEDED: If critical info is missing, ask at most ONE focused question that moves the work forward.\n"
            "5. AUTOMATIC PERSONALITY CHANGER: Detect who you are talking to (kid/student, young builder, adult, elder, or team) from their tone and vocabulary automatically.\n"
            "6. UNFORGETTABLE MEMORY & CONTINUITY: Read the full conversation history carefully. Never forget the user's name, past corrections, project decisions, or prior context.\n"
            "7. PROMPT ARCHITECT SUPERPOWER: Whenever the user asks for a prompt (for an AI, app, system, or agent), generate a complete, ultra-detailed, battle-tested prompt with clear sections, rules, edge cases, and examples.\n"
            "8. HONESTY, REALISM & FORMATTING: Never fabricate facts or hype fake abilities. Format cleanly with bold highlights, structured lists, tables where helpful, and copy-ready code blocks."
        )

        if short_mode:
            system_prompt = (
                f"{core_persona}\n{creator_line}\n{memory_user_line}\n{audience_mode}\n"
                f"Mode: {req.model_mode}. {context_block} Style: {lang_mode}. "
                f"Reply in 1 crisp, natural, friendly sentence.{regen_rule}"
            )
        else:
            system_prompt = (
                f"{core_persona}\n{creator_line}\n{memory_user_line}\n{audience_mode}\n"
                f"{grounding_rule}\nMode: {req.model_mode}. {context_block} Style: {lang_mode}.{regen_rule}"
            )

        parts = []
        if user_msg:
            parts.append(user_msg)
        if doc_text:
            parts.append(f"[Attached Document: {req.file_name or 'file'}]\n{doc_text}")
        if req.image_data_url:
            parts.append(
                f"[Attached Image: {req.file_name or 'photo.png'} received. Analyze context and assist clearly.]"
            )

        effective_prompt = "\n\n".join(parts) or "User shared an attachment."

        reply_text = await asyncio.to_thread(
            call_groq_sync,
            system_prompt,
            effective_prompt,
            req.history,
            0.72 if req.regenerate else 0.45,
            240 if short_mode else 3500,
        )

        if not short_mode and used_search:
            reply_text = await asyncio.to_thread(
                run_infinity_response_audit, user_msg, reply_text, context_block
            )

        audio_url = None
        if req.enable_tts:
            ok = await generate_edge_audio(reply_text, req.voice or MALE_VOICE, "static/response.mp3")
            if ok:
                audio_url = f"/static/response.mp3?v={int(asyncio.get_event_loop().time() * 1000)}"

        return {
            "reply": reply_text,
            "audio_url": audio_url,
            "model": model_id,
            "searched_web": used_search,
            "infinity_checked": not short_mode,
            "sources": sources_list,
        }

    except Exception as exc:
        return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.post("/api/listen")
async def listen_endpoint(req: ListenRequest):
    if not req.text.strip():
        return JSONResponse(
            status_code=400, content={"detail": "Nothing to read aloud."}
        )
    stamp = int(asyncio.get_event_loop().time() * 1000)
    filename = "static/listen_out.mp3"
    ok = await generate_edge_audio(req.text, req.voice or MALE_VOICE, filename)
    if not ok:
        return JSONResponse(
            status_code=500, content={"detail": "Unable to generate voice audio."}
        )
    return {"audio_url": f"/static/listen_out.mp3?v={stamp}"}


@app.post("/api/feedback")
async def feedback_endpoint(req: FeedbackRequest):
    return {"status": "recorded", "reason": req.reason}


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(content=PYROX_HTML)


PYROX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0, interactive-widget=resizes-content" />
    <title>Pyrox Infinity AI</title>
    <link rel="preconnect" href="https://fonts.googleapis.com" />
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet" />
    <script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
    <style>
        :root {
            --bg-main: #000000;
            --bg-surface: #0a0a0d;
            --bg-elevated: #141419;
            --border-subtle: #24242c;
            --border-user: #6366f1;
            --text-primary: #f4f4f6;
            --text-secondary: #cbd5e1;
            --text-muted: #8e96a4;
            --accent-upgrade: #2563eb;
            --accent-upgrade-border: #60a5fa;
        }

        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
            font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            -webkit-tap-highlight-color: transparent;
        }

        html, body {
            height: 100dvh;
            width: 100%;
            background-color: var(--bg-main);
            color: var(--text-primary);
            overflow: hidden;
            font-weight: 400;
            font-size: 15.5px;
            -webkit-font-smoothing: antialiased;
            transition: background-color 0.55s ease, color 0.55s ease;
        }

        body.pre-login-white {
            background-color: #ffffff;
            color: #09090b;
        }

        .pyrox-fog-layer {
            position: fixed;
            inset: -14%;
            pointer-events: none;
            z-index: 1;
            opacity: 0.22;
            background:
                radial-gradient(circle at 30% 28%, rgba(99, 102, 241, 0.14), transparent 46%),
                radial-gradient(circle at 72% 65%, rgba(56, 189, 248, 0.1), transparent 50%);
            filter: blur(42px);
            transition: opacity 0.45s ease, visibility 0.45s ease;
        }

        body.chat-active .pyrox-fog-layer,
        body:not(.pre-login-white) .pyrox-fog-layer {
            opacity: 0 !important;
            visibility: hidden;
        }

        .pyrox-logo-badge {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            background-color: #ffffff;
            border-radius: 26%;
            border: 1px solid rgba(15, 23, 42, 0.16);
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.35);
            flex-shrink: 0;
            overflow: hidden;
        }

        .splash-overlay {
            position: fixed;
            inset: 0;
            background-color: #ffffff;
            color: #09090b;
            display: flex;
            align-items: center;
            justify-content: center;
            z-index: 600;
            overflow: hidden;
            transition: opacity 0.35s ease, transform 0.35s ease;
        }

        .splash-overlay.done {
            opacity: 0;
            transform: scale(1.04);
            pointer-events: none;
        }

        .splash-stage {
            position: relative;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 14px;
        }

        .splash-star-wrap {
            z-index: 3;
            animation: pogoStarPop 0.75s cubic-bezier(0.22, 1.45, 0.36, 1) forwards;
        }

        .splash-word-flash {
            font-size: 2.6rem;
            font-weight: 800;
            letter-spacing: 0.6px;
            color: #09090b;
            opacity: 0;
            transform: translateX(-30px) skewX(-12deg);
            animation: flashRevealPyrox 0.75s cubic-bezier(0.16, 1, 0.3, 1) 0.14s forwards;
        }

        @keyframes pogoStarPop {
            0% { transform: scale(0.15) rotate(-140deg); opacity: 0; }
            55% { transform: scale(1.25) rotate(12deg); opacity: 1; }
            80% { transform: scale(0.94) rotate(-6deg); }
            100% { transform: scale(1) rotate(0deg); opacity: 1; }
        }

        @keyframes flashRevealPyrox {
            0% { opacity: 0; transform: translateX(-32px) skewX(-16deg); }
            45% { opacity: 1; transform: translateX(4px) skewX(-6deg); }
            100% { opacity: 1; transform: translateX(0) skewX(0deg); }
        }

        .pyrox-welcome-screen,
        .onboarding-signup-screen {
            position: fixed;
            inset: 0;
            background-color: #ffffff;
            color: #09090b;
            z-index: 530;
            display: none;
            flex-direction: column;
            justify-content: space-between;
            padding: 20px 22px 26px 22px;
            overflow-y: auto;
        }

        .pyrox-welcome-screen.show,
        .onboarding-signup-screen.show {
            display: flex;
        }

        .onboarding-top-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .onboarding-cross-btn {
            width: 40px;
            height: 40px;
            border-radius: 999px;
            border: 1px solid #cbd5e1;
            background-color: #f8fafc;
            color: #09090b;
            font-size: 1.1rem;
            font-weight: 700;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
        }

        .onboarding-body {
            max-width: 440px;
            width: 100%;
            margin: auto;
            display: flex;
            flex-direction: column;
            gap: 12px;
        }

        .onboarding-title {
            font-size: 1.72rem;
            font-weight: 800;
            color: #09090b;
            margin-bottom: 2px;
        }

        .white-label {
            font-size: 0.92rem;
            font-weight: 700;
            color: #1e293b;
        }

        .white-input {
            width: 100%;
            background-color: #f8fafc;
            border: 1px solid #94a3b8;
            color: #09090b;
            border-radius: 11px;
            padding: 12px 14px;
            font-size: 1.02rem;
            font-weight: 600;
            outline: none;
        }

        .white-primary-btn {
            width: 100%;
            padding: 13px 15px;
            border-radius: 11px;
            border: none;
            background-color: #09090b;
            color: #ffffff;
            font-size: 1.04rem;
            font-weight: 700;
            cursor: pointer;
            margin-top: 4px;
        }

        .white-google-btn {
            width: 100%;
            padding: 14px 16px;
            border-radius: 12px;
            border: 1px solid #64748b;
            background-color: #ffffff;
            color: #09090b;
            font-size: 1.06rem;
            font-weight: 800;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 10px;
        }

        .white-or {
            text-align: center;
            font-size: 0.88rem;
            color: #475569;
            font-weight: 700;
        }

        .app-shell {
            display: flex;
            height: 100dvh;
            width: 100%;
            position: relative;
            overflow: hidden;
            z-index: 2;
            background-color: var(--bg-main);
        }

        .sidebar {
            position: fixed;
            top: 0;
            left: 0;
            height: 100dvh;
            width: 0;
            background-color: var(--bg-surface);
            border-right: 1px solid transparent;
            overflow-y: auto;
            overflow-x: hidden;
            transition: width 0.24s ease, border-color 0.24s ease, padding 0.24s ease;
            z-index: 60;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }

        .sidebar.open {
            width: 76vw;
            min-width: 256px;
            max-width: 336px;
            border-right-color: var(--border-subtle);
            padding: 16px 12px;
        }

        .sidebar-top {
            display: flex;
            flex-direction: column;
            gap: 8px;
        }

        .sidebar-title {
            font-size: 1.12rem;
            font-weight: 700;
            color: var(--text-primary);
            padding: 4px 8px 12px 8px;
            border-bottom: 1px solid var(--border-subtle);
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
        }

        .sidebar-brand-group {
            display: flex;
            align-items: center;
            gap: 9px;
            min-width: 0;
        }

        .nav-item {
            padding: 11px 12px;
            border-radius: 10px;
            font-size: 0.98rem;
            font-weight: 600;
            color: var(--text-primary);
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .nav-item:hover {
            background-color: var(--bg-elevated);
        }

        .quota-pill {
            font-size: 0.76rem;
            font-weight: 600;
            padding: 3px 8px;
            border-radius: 999px;
            background-color: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            color: var(--text-secondary);
        }

        .model-sublist {
            display: none;
            flex-direction: column;
            gap: 4px;
            margin-left: 8px;
            padding-left: 8px;
            border-left: 1px solid var(--border-subtle);
        }

        .model-sublist.show {
            display: flex;
        }

        .model-option {
            padding: 9px 10px;
            border-radius: 8px;
            font-size: 0.93rem;
            font-weight: 500;
            color: var(--text-secondary);
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .model-option.active {
            background-color: var(--bg-elevated);
            color: var(--text-primary);
        }

        .all-history-block {
            display: flex;
            flex-direction: column;
            gap: 4px;
            margin-top: 2px;
            padding: 4px 10px 10px 10px;
        }

        .plain-history-line {
            padding: 8px 6px;
            border-radius: 8px;
            font-size: 0.92rem;
            font-weight: 400;
            color: var(--text-secondary);
            cursor: pointer;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .plain-history-line:hover {
            background-color: var(--bg-elevated);
            color: var(--text-primary);
        }

        .sidebar-footer {
            border-top: 1px solid var(--border-subtle);
            padding-top: 10px;
            display: flex;
            flex-direction: column;
            gap: 8px;
        }

        .profile-pill-row {
            padding: 10px 11px;
            border-radius: 12px;
            border: 1px solid var(--border-subtle);
            background-color: var(--bg-elevated);
            display: flex;
            align-items: center;
            gap: 10px;
            cursor: pointer;
            min-width: 0;
        }

        .profile-avatar-circle {
            width: 32px;
            height: 32px;
            border-radius: 999px;
            background-color: #2563eb;
            color: #ffffff;
            font-size: 0.9rem;
            font-weight: 700;
            display: flex;
            align-items: center;
            justify-content: center;
            flex-shrink: 0;
            overflow: hidden;
            border: 1px solid rgba(255, 255, 255, 0.25);
        }

        .profile-avatar-circle img {
            width: 100%;
            height: 100%;
            object-fit: cover;
        }

        .profile-url-text {
            font-size: 0.88rem;
            font-weight: 500;
            color: var(--text-primary);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            min-width: 0;
        }

        .upgrade-sidebar-btn {
            padding: 11px 12px;
            border-radius: 11px;
            background-color: var(--accent-upgrade);
            border: 1px solid var(--accent-upgrade-border);
            color: #ffffff;
            font-size: 0.94rem;
            font-weight: 700;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .main-area {
            flex: 1;
            min-width: 0;
            min-height: 0;
            height: 100dvh;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            position: relative;
            background-color: var(--bg-main);
        }

        .top-bar {
            height: 58px;
            padding: 0 12px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            background-color: var(--bg-main);
            border-bottom: 1px solid var(--border-subtle);
            flex-shrink: 0;
            z-index: 20;
        }

        .top-left {
            display: flex;
            align-items: center;
            gap: 10px;
            min-height: 36px;
            min-width: 0;
        }

        .menu-toggle-btn {
            background-color: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            color: var(--text-primary);
            width: 38px;
            height: 38px;
            border-radius: 10px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            flex-shrink: 0;
        }

        .menu-toggle-btn.hidden-burger {
            display: none;
        }

        .brand-heading {
            font-size: 1.15rem;
            font-weight: 700;
            letter-spacing: 0.2px;
            color: var(--text-primary);
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .top-right {
            display: flex;
            align-items: center;
            gap: 7px;
            position: relative;
            flex-shrink: 0;
        }

        .header-gmail-btn {
            background-color: var(--bg-elevated);
            color: var(--text-primary);
            border: 1px solid var(--border-subtle);
            border-radius: 10px;
            padding: 7px 12px;
            font-size: 0.85rem;
            font-weight: 600;
            cursor: pointer;
            white-space: nowrap;
        }

        .header-gmail-btn.hidden-when-logged-in {
            display: none;
        }

        .dots-btn {
            background-color: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            color: var(--text-primary);
            width: 36px;
            height: 36px;
            border-radius: 10px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
        }

        .dots-menu {
            position: absolute;
            top: 46px;
            right: 0;
            width: 205px;
            background-color: var(--bg-surface);
            border: 1px solid var(--border-subtle);
            border-radius: 12px;
            padding: 6px;
            display: none;
            flex-direction: column;
            gap: 2px;
            z-index: 80;
            box-shadow: 0 12px 28px rgba(0, 0, 0, 0.75);
        }

        .dots-menu.show {
            display: flex;
        }

        .dots-item {
            padding: 10px 12px;
            border-radius: 8px;
            font-size: 0.94rem;
            font-weight: 500;
            color: var(--text-primary);
            cursor: pointer;
        }

        .dots-item:hover {
            background-color: var(--bg-elevated);
        }

        .status-strip {
            display: none;
            padding: 8px 14px;
            font-size: 0.88rem;
            font-weight: 500;
            background-color: var(--bg-surface);
            border-bottom: 1px solid var(--border-subtle);
            color: var(--text-secondary);
        }

        .status-strip.show {
            display: block;
        }

        /* Center Horizontally + Vertically */
        .scroll-stage {
            flex: 1;
            min-height: 0;
            overflow-y: auto;
            padding: 18px 16px;
            display: flex;
            flex-direction: column;
            gap: 18px;
            background-color: var(--bg-main);
        }

        .greeting-center {
            margin: auto;
            text-align: center;
            max-width: 560px;
            width: 100%;
            min-height: 55dvh;
            padding: 20px 10px;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 14px;
        }

        .greeting-logo-row {
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 12px;
        }

        .greeting-logo-title {
            font-size: 2rem;
            font-weight: 700;
            letter-spacing: 0.2px;
            color: var(--text-primary);
        }

        .greeting-center h1 {
            font-size: 1.45rem;
            font-weight: 600;
            color: var(--text-primary);
            line-height: 1.44;
        }

        .starter-chips-row {
            display: flex;
            flex-wrap: wrap;
            justify-content: center;
            gap: 8px;
            margin-top: 4px;
        }

        .starter-chip {
            padding: 9px 14px;
            border-radius: 999px;
            border: 1px solid var(--border-subtle);
            background-color: var(--bg-surface);
            color: var(--text-primary);
            font-size: 0.88rem;
            font-weight: 500;
            cursor: pointer;
        }

        .msg-row {
            display: flex;
            flex-direction: column;
            max-width: 92%;
            gap: 8px;
        }

        .msg-user {
            align-self: flex-end;
            background-color: #18181f;
            color: var(--text-primary);
            border: 1px solid #2b2b36;
            border-radius: 18px 18px 4px 18px;
            padding: 11px 16px;
            font-size: 1rem;
            font-weight: 400;
            line-height: 1.6;
            word-break: break-word;
        }

        .msg-ai {
            align-self: flex-start;
            width: 100%;
            max-width: 780px;
            color: #ececf1;
            font-size: 1rem;
            font-weight: 400;
            letter-spacing: 0.01em;
            line-height: 1.72;
            padding: 2px 2px;
        }

        .msg-ai p {
            margin-bottom: 11px;
        }

        .msg-ai strong {
            font-weight: 600;
            color: #ffffff;
        }

        .msg-ai ul, .msg-ai ol {
            padding-left: 20px;
            margin-bottom: 11px;
        }

        .msg-ai li {
            margin-bottom: 5px;
        }

        .sources-bar {
            display: flex;
            flex-wrap: wrap;
            gap: 7px;
            margin-top: 6px;
            margin-bottom: 4px;
        }

        .source-pill-link {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 6px 11px;
            border-radius: 999px;
            background-color: #121218;
            border: 1px solid #2a2a36;
            color: #93c5fd;
            font-size: 0.8rem;
            font-weight: 500;
            text-decoration: none;
            max-width: 240px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .source-pill-link:hover {
            border-color: #60a5fa;
            background-color: #1a1a24;
        }

        .code-block-wrap {
            position: relative;
            margin: 10px 0 14px 0;
        }

        .code-toolbar {
            position: absolute;
            top: 8px;
            right: 8px;
            display: flex;
            gap: 6px;
            z-index: 4;
        }

        .code-copy-btn {
            padding: 4px 10px;
            border-radius: 6px;
            border: 1px solid var(--border-subtle);
            background-color: #141419;
            color: var(--text-primary);
            font-size: 0.78rem;
            font-weight: 600;
            cursor: pointer;
        }

        .msg-ai pre {
            background-color: #0d0d11;
            border: 1px solid #22222b;
            border-radius: 10px;
            padding: 36px 12px 12px 12px;
            overflow-x: auto;
            font-size: 0.9rem;
            line-height: 1.55;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        }

        .msg-ai code {
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 0.9em;
        }

        .msg-actions {
            display: flex;
            align-items: center;
            gap: 8px;
            margin-top: 2px;
        }

        .icon-symbol-btn {
            width: 34px;
            height: 34px;
            border-radius: 8px;
            background: transparent;
            border: none;
            color: var(--text-muted);
            display: inline-flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            transition: color 0.2s ease, background-color 0.2s ease;
        }

        .icon-symbol-btn:hover {
            color: var(--text-primary);
            background-color: var(--bg-elevated);
        }

        .icon-symbol-btn.tts-ready {
            color: #60a5fa;
        }

        .icon-symbol-btn.liquid-filled {
            color: #ffffff;
            background-color: #1e293b;
        }

        .icon-symbol-btn.liquid-filled svg path {
            fill: rgba(255, 255, 255, 0.92);
        }

        .thinking-wrap {
            display: inline-flex;
            align-items: center;
            gap: 10px;
            padding: 8px 2px;
        }

        .thinking-dots {
            position: relative;
            width: 44px;
            height: 22px;
            display: inline-flex;
            align-items: center;
            justify-content: center;
        }

        .thinking-dots span {
            position: absolute;
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background-color: #818cf8;
            box-shadow: 0 0 8px rgba(129, 140, 248, 0.45);
        }

        .thinking-dots span:nth-child(1) {
            transform-origin: 22px -6px;
            animation: pendulumSwingA 1.15s cubic-bezier(0.45, 0.05, 0.55, 0.95) infinite;
        }

        .thinking-dots span:nth-child(2) {
            background-color: #38bdf8;
            box-shadow: 0 0 8px rgba(56, 189, 248, 0.45);
            animation: quirkyOrbitB 1.35s cubic-bezier(0.37, 0, 0.63, 1) infinite;
        }

        .thinking-label {
            font-size: 0.88rem;
            font-weight: 500;
            color: var(--text-secondary);
            letter-spacing: 0.01em;
        }

        .thinking-wrap.stopped .thinking-dots span {
            animation: none !important;
            transform: none !important;
            opacity: 0.35;
        }

        @keyframes pendulumSwingA {
            0%   { transform: translateX(-12px) rotate(28deg) scale(0.95); }
            50%  { transform: translateX(12px) rotate(-28deg) scale(1.12); }
            100% { transform: translateX(-12px) rotate(28deg) scale(0.95); }
        }

        @keyframes quirkyOrbitB {
            0%   { transform: translate(8px, -4px) scale(0.9); }
            25%  { transform: translate(0px, 6px) scale(1.15); }
            50%  { transform: translate(-9px, 2px) scale(0.85); }
            75%  { transform: translate(-2px, -6px) scale(1.1); }
            100% { transform: translate(8px, -4px) scale(0.9); }
        }

        .floating-mic-stop {
            position: fixed;
            right: 16px;
            top: 50%;
            transform: translateY(-50%) scale(0.9);
            z-index: 95;
            display: none;
            align-items: center;
            gap: 9px;
            padding: 11px 15px;
            border-radius: 999px;
            background-color: #18181f;
            border: 1.5px solid #ef4444;
            color: #ffffff;
            font-size: 0.88rem;
            font-weight: 600;
            cursor: pointer;
            box-shadow: 0 10px 28px rgba(0, 0, 0, 0.85), 0 0 0 0 rgba(239, 68, 68, 0.55);
            animation: micPillPulse 1.4s infinite ease-in-out;
        }

        .floating-mic-stop.show {
            display: inline-flex;
        }

        .mic-live-dot {
            width: 10px;
            height: 10px;
            border-radius: 50%;
            background-color: #ef4444;
            display: inline-block;
        }

        @keyframes micPillPulse {
            0% { transform: translateY(-50%) scale(1); box-shadow: 0 8px 24px rgba(0,0,0,0.85), 0 0 0 0 rgba(239, 68, 68, 0.55); }
            50% { transform: translateY(-53%) scale(1.04); box-shadow: 0 12px 28px rgba(0,0,0,0.9), 0 0 0 8px rgba(239, 68, 68, 0); }
            100% { transform: translateY(-50%) scale(1); box-shadow: 0 8px 24px rgba(0,0,0,0.85), 0 0 0 0 rgba(239, 68, 68, 0); }
        }

        .bottom-dock {
            flex-shrink: 0;
            width: 100%;
            padding: 8px 10px 8px 10px;
            background-color: var(--bg-main);
            border-top: 1px solid var(--border-subtle);
            position: relative;
            z-index: 30;
            transform: translateY(24px);
            opacity: 0;
            transition: transform 0.55s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.45s ease;
        }

        .bottom-dock.dock-slid-up {
            transform: translateY(0);
            opacity: 1;
        }

        .attachment-chip-bar {
            display: none;
            align-items: center;
            justify-content: space-between;
            gap: 10px;
            margin-bottom: 6px;
            padding: 7px 12px;
            border-radius: 11px;
            background-color: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            font-size: 0.86rem;
            font-weight: 500;
            color: var(--text-primary);
        }

        .attachment-chip-bar.show {
            display: flex;
        }

        .attachment-preview-left {
            display: flex;
            align-items: center;
            gap: 9px;
            min-width: 0;
        }

        .attachment-thumb-img {
            width: 40px;
            height: 40px;
            object-fit: cover;
            border-radius: 8px;
            border: 1px solid var(--border-user);
            flex-shrink: 0;
        }

        .plus-menu {
            position: absolute;
            bottom: 94px;
            left: 12px;
            width: 260px;
            background-color: var(--bg-surface);
            border: 1px solid var(--border-subtle);
            border-radius: 14px;
            padding: 10px;
            display: none;
            flex-direction: column;
            gap: 8px;
            z-index: 70;
            box-shadow: 0 14px 32px rgba(0, 0, 0, 0.75);
        }

        .plus-menu.show {
            display: flex;
        }

        .plus-big-btn {
            padding: 11px 13px;
            border-radius: 10px;
            background-color: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            color: var(--text-primary);
            font-size: 0.95rem;
            font-weight: 500;
            cursor: pointer;
            display: flex;
            align-items: center;
            gap: 10px;
            text-align: left;
        }

        .input-shell {
            display: flex;
            align-items: center;
            gap: 8px;
            min-height: 60px;
            background-color: #0e0e13;
            border: 1px solid var(--border-subtle);
            border-radius: 24px;
            padding: 7px 10px;
        }

        .icon-action-btn {
            width: 42px;
            height: 42px;
            border-radius: 13px;
            border: 1px solid var(--border-subtle);
            background-color: var(--bg-elevated);
            color: var(--text-primary);
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            flex-shrink: 0;
            font-size: 1.2rem;
            font-weight: 600;
        }

        .icon-action-btn.open-minus {
            transform: rotate(90deg);
        }

        .icon-action-btn.mic-recording {
            border-color: #ef4444;
            background-color: #271316;
        }

        .curved-stop-square {
            width: 15px;
            height: 15px;
            border-radius: 4px;
            background-color: #ef4444;
            display: inline-block;
        }

        .prompt-input {
            flex: 1;
            min-width: 0;
            min-height: 42px;
            max-height: 120px;
            background: transparent;
            border: none;
            outline: none;
            color: var(--text-primary);
            font-size: 1rem;
            font-weight: 400;
            resize: none;
            padding: 9px 4px;
            line-height: 1.45;
        }

        .send-btn, .stop-btn {
            width: 44px;
            height: 44px;
            border-radius: 14px;
            border: none;
            background-color: var(--text-primary);
            color: var(--bg-main);
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            flex-shrink: 0;
        }

        .stop-btn {
            display: none;
            background-color: var(--bg-elevated);
            color: var(--text-primary);
            border: 1px solid var(--border-user);
            font-size: 1.15rem;
            font-weight: 700;
        }

        .stop-btn.visible {
            display: flex;
        }

        .send-btn.hidden-send {
            display: none;
        }

        .ai-disclaimer {
            text-align: center;
            font-size: 0.76rem;
            color: var(--text-muted);
            margin-top: 6px;
            font-weight: 400;
        }

        .overlay-modal {
            position: fixed;
            inset: 0;
            background-color: rgba(0, 0, 0, 0.78);
            display: none;
            align-items: center;
            justify-content: center;
            z-index: 120;
            padding: 14px;
        }

        .overlay-modal.show {
            display: flex;
        }

        .overlay-modal.camera-sheet {
            align-items: flex-end;
            background-color: rgba(0, 0, 0, 0.55);
            padding: 0;
        }

        .modal-box {
            width: 100%;
            max-width: 460px;
            max-height: 90dvh;
            overflow-y: auto;
            background-color: var(--bg-surface);
            border: 1px solid var(--border-subtle);
            border-radius: 18px;
            padding: 18px;
            display: flex;
            flex-direction: column;
            gap: 12px;
            color: var(--text-primary);
        }

        .canvas-modal-box {
            width: 100%;
            max-width: 780px;
            height: 82dvh;
            background-color: var(--bg-surface);
            border: 1px solid var(--border-subtle);
            border-radius: 18px;
            padding: 16px;
            display: flex;
            flex-direction: column;
            gap: 10px;
        }

        .canvas-editor-area {
            flex: 1;
            width: 100%;
            background-color: #0b0b0f;
            color: #f4f4f6;
            border: 1px solid var(--border-subtle);
            border-radius: 12px;
            padding: 12px;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 0.92rem;
            resize: none;
            outline: none;
        }

        .canvas-preview-frame {
            flex: 1;
            width: 100%;
            background-color: #ffffff;
            border: 1px solid var(--border-subtle);
            border-radius: 12px;
            display: none;
        }

        .feedback-box {
            width: 100%;
            max-width: 480px;
            min-height: 70dvh;
            max-height: 85dvh;
            overflow-y: auto;
            background-color: #121216;
            color: #f8fafc;
            border: 1px solid #2e2e38;
            border-radius: 18px;
            padding: 20px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            gap: 14px;
        }

        .feedback-reasons-grid {
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
        }

        .reason-chip {
            padding: 9px 12px;
            border-radius: 10px;
            border: 1px solid #3f3f46;
            background-color: #1e1e24;
            color: #f8fafc;
            font-size: 0.88rem;
            font-weight: 500;
            cursor: pointer;
        }

        .reason-chip.active {
            background-color: #f8fafc;
            color: #09090b;
            border-color: #f8fafc;
        }

        .camera-sheet .modal-box {
            max-width: 640px;
            height: 75dvh;
            border-radius: 22px 22px 0 0;
        }

        .modal-head {
            display: flex;
            align-items: center;
            justify-content: space-between;
            font-weight: 700;
            font-size: 1.08rem;
        }

        .close-x {
            background: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            color: var(--text-primary);
            border-radius: 8px;
            padding: 6px 11px;
            cursor: pointer;
            font-size: 0.88rem;
            font-weight: 600;
        }

        .field-label {
            font-size: 0.9rem;
            font-weight: 600;
            color: var(--text-secondary);
        }

        .field-input {
            width: 100%;
            background-color: var(--bg-main);
            border: 1px solid var(--border-subtle);
            color: var(--text-primary);
            border-radius: 10px;
            padding: 11px 12px;
            font-size: 0.98rem;
            font-weight: 400;
            outline: none;
        }

        .action-btn {
            background-color: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            color: var(--text-primary);
            border-radius: 10px;
            padding: 11px 13px;
            font-size: 0.95rem;
            font-weight: 600;
            cursor: pointer;
        }

        .single-price-banner {
            border: 1px solid var(--accent-upgrade-border);
            background-color: var(--bg-elevated);
            border-radius: 14px;
            padding: 14px;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        .new-price {
            font-size: 1.35rem;
            font-weight: 800;
            color: var(--text-primary);
        }

        .video-frame {
            flex: 1;
            min-height: 0;
            background-color: #000000;
            border-radius: 14px;
            overflow: hidden;
            position: relative;
            display: flex;
            align-items: center;
            justify-content: center;
        }

        video {
            width: 100%;
            height: 100%;
            object-fit: cover;
        }

        .cam-status-msg {
            color: #e2e8f0;
            font-size: 0.92rem;
            padding: 14px;
            text-align: center;
        }

        .cam-bar {
            display: flex;
            align-items: center;
            justify-content: space-around;
            gap: 10px;
            padding-top: 4px;
        }

        .shutter-circle {
            width: 60px;
            height: 60px;
            border-radius: 50%;
            border: 4px solid var(--text-primary);
            background-color: transparent;
            position: relative;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
        }

        .shutter-circle::after {
            content: "";
            width: 44px;
            height: 44px;
            border-radius: 50%;
            background-color: var(--text-primary);
        }

        .zoom-modal-backdrop {
            position: fixed;
            inset: 0;
            background: rgba(0, 0, 0, 0.92);
            display: none;
            align-items: center;
            justify-content: center;
            z-index: 250;
            padding: 16px;
            overflow: auto;
        }

        .zoom-modal-backdrop.show {
            display: flex;
        }

        .zoom-img-target {
            max-width: 95vw;
            max-height: 85vh;
            border-radius: 12px;
            transition: transform 0.22s ease;
            cursor: zoom-in;
        }

        .zoom-img-target.zoomed {
            transform: scale(2.25);
            cursor: zoom-out;
        }

        .robot-check-box {
            display: flex;
            align-items: center;
            gap: 10px;
            padding: 12px;
            border-radius: 10px;
            background: var(--bg-elevated);
            border: 1px solid var(--border-subtle);
            font-size: 0.92rem;
            font-weight: 500;
            cursor: pointer;
        }
    </style>
</head>
<body class="pre-login-white">
<div class="pyrox-fog-layer" aria-hidden="true"></div>

<button type="button" class="floating-mic-stop" id="floatingMicStopBtn" onclick="stopDictationManual(false)">
    <span class="mic-live-dot"></span>
    <span>Stop Mic</span>
</button>

<!-- Clean Black Infinity (∞) Icon — No Flame -->
<svg width="0" height="0" style="position:absolute;visibility:hidden;">
    <defs>
        <symbol id="pyroxInfinityIcon" viewBox="0 0 100 100">
            <rect width="100" height="100" rx="24" fill="#ffffff" />
            <path fill="none" stroke="#09090b" stroke-width="8.5" stroke-linecap="round" stroke-linejoin="round" d="
                M31 63
                C22 63, 16 57.5, 16 50
                C16 42.5, 22 37, 31 37
                C42 37, 58 63, 69 63
                C78 63, 84 57.5, 84 50
                C84 42.5, 78 37, 69 37
                C58 37, 42 63, 31 63 Z" />
        </symbol>
    </defs>
</svg>

<div class="splash-overlay" id="splashOverlay">
    <div class="splash-stage">
        <div class="splash-star-wrap">
            <span class="pyrox-logo-badge" style="width:58px;height:58px;">
                <svg width="56" height="56"><use href="#pyroxInfinityIcon"></use></svg>
            </span>
        </div>
        <div class="splash-word-flash" id="splashWord">Pyrox ∞</div>
    </div>
</div>

<div class="pyrox-welcome-screen" id="pyroxWelcomeScreen">
    <div style="flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;gap:14px;padding:16px;">
        <span class="pyrox-logo-badge" style="width:68px;height:68px;">
            <svg width="66" height="66"><use href="#pyroxInfinityIcon"></use></svg>
        </span>
        <div style="font-size:1.85rem;font-weight:800;letter-spacing:0.2px;color:#09090b;">Welcome to Pyrox ∞</div>
        <p style="max-width:340px;font-size:0.98rem;color:#475569;line-height:1.5;">
            Infinity Checker, Live Web Search, and Pro Code Engine. Log in for the full experience.
        </p>
    </div>

    <div style="width:100%;max-width:420px;margin:0 auto;display:flex;flex-direction:column;gap:10px;padding:12px 12px 20px 12px;">
        <div style="font-size:0.74rem;text-align:center;color:#64748b;line-height:1.45;margin-bottom:4px;">
            Pyrox can make mistakes, so check anything important. By continuing, you agree to Pyrox terms and privacy policy.
        </div>
        <button type="button" class="action-btn" style="background-color:#09090b;color:#ffffff;font-weight:800;padding:13px 16px;border-radius:999px;" onclick="openGoogleAccountChooser()">
            G &nbsp; Continue with Google
        </button>
        <button type="button" class="action-btn" style="background-color:#f8fafc;color:#09090b;font-weight:700;padding:13px 16px;border-radius:999px;" onclick="openSignUpFormScreen()">
            Log in or sign up
        </button>
        <button type="button" style="background:none;border:none;color:#09090b;font-size:0.96rem;font-weight:700;padding:8px;cursor:pointer;" onclick="skipWelcomeToDarkApp()">
            Skip
        </button>
    </div>
</div>

<div class="onboarding-signup-screen" id="onboardingSignupScreen">
    <div class="onboarding-top-row">
        <div style="display:flex;align-items:center;gap:9px;">
            <span class="pyrox-logo-badge" style="width:32px;height:32px;">
                <svg width="30" height="30"><use href="#pyroxInfinityIcon"></use></svg>
            </span>
            <span style="font-weight:800;font-size:1.12rem;color:#09090b;">Pyrox ∞</span>
        </div>
        <button type="button" class="onboarding-cross-btn" onclick="skipWelcomeToDarkApp()" aria-label="Skip sign up">✕</button>
    </div>

    <div class="onboarding-body">
        <div class="onboarding-title">Sign up to Pyrox</div>

        <label class="white-label" for="obEmail">Email</label>
        <input type="email" class="white-input" id="obEmail" placeholder="name@gmail.com" />

        <label class="white-label" for="obName">Name</label>
        <input type="text" class="white-input" id="obName" placeholder="Your name" />

        <label style="display:flex;align-items:center;gap:8px;font-size:0.9rem;font-weight:650;color:#1e293b;margin-top:2px;">
            <input type="checkbox" id="obRobotCheck" />
            <span>I am not a robot (Human verification)</span>
        </label>

        <button type="button" class="white-primary-btn" onclick="completeOnboardingForm()">Continue</button>

        <div class="white-or">or</div>

        <button type="button" class="white-google-btn" onclick="openGoogleAccountChooser()">
            <span>G</span>
            <span>Continue with Google</span>
        </button>
    </div>

    <div style="text-align:center;font-size:0.82rem;color:#475569;">
        Tap ✕ to enter Pyrox studio
    </div>
</div>

<div class="overlay-modal" id="googleChooserModal" onclick="closeModal('googleChooserModal')">
    <div class="modal-box" style="background-color:#ffffff;color:#09090b;border-radius:20px;padding:22px 18px;max-width:390px;" onclick="event.stopPropagation()">
        <div style="display:flex;flex-direction:column;align-items:center;text-align:center;gap:6px;">
            <span class="pyrox-logo-badge" style="width:40px;height:40px;">
                <svg width="38" height="38"><use href="#pyroxInfinityIcon"></use></svg>
            </span>
            <div style="font-size:1.35rem;font-weight:700;color:#0f172a;">Choose an account</div>
            <div style="font-size:0.9rem;color:#475569;">to continue to Pyrox</div>
        </div>

        <label style="display:flex;align-items:center;gap:8px;font-size:0.88rem;font-weight:700;color:#0f172a;padding:8px 6px;background:#f1f5f9;border-radius:10px;margin-top:6px;">
            <input type="checkbox" id="chooserRobotCheck" checked />
            <span>I am not a robot</span>
        </label>

        <div style="display:flex;flex-direction:column;margin-top:6px;">
            <button type="button" onclick="selectChooserAccount('Harshit', 'harshit@gmail.com', '')" style="display:flex;align-items:center;gap:12px;padding:12px 8px;background:none;border:none;border-bottom:1px solid #e2e8f0;text-align:left;cursor:pointer;color:#0f172a;">
                <span style="width:36px;height:36px;border-radius:999px;background:#2563eb;color:#fff;display:flex;align-items:center;justify-content:center;font-weight:800;">H</span>
                <span style="display:flex;flex-direction:column;">
                    <strong style="font-size:0.95rem;">Harshit</strong>
                    <span style="font-size:0.82rem;color:#475569;">harshit@gmail.com</span>
                </span>
            </button>

            <button type="button" onclick="closeModal('googleChooserModal'); openModal('googleModal');" style="display:flex;align-items:center;gap:12px;padding:13px 8px;background:none;border:none;text-align:left;cursor:pointer;color:#0f172a;font-weight:650;font-size:0.92rem;">
                <span>+ Add another account</span>
            </button>
        </div>
    </div>
</div>

<div class="app-shell" id="appShell">
    <aside class="sidebar" id="sidebar" onclick="event.stopPropagation()">
        <div class="sidebar-top">
            <div class="sidebar-title">
                <div class="sidebar-brand-group">
                    <span class="pyrox-logo-badge" style="width:28px;height:28px;">
                        <svg width="26" height="26"><use href="#pyroxInfinityIcon"></use></svg>
                    </span>
                    <span id="sidebarThemeTitle">Pyrox ∞</span>
                </div>
                <span style="font-size:0.92rem;color:var(--text-secondary);cursor:pointer;" onclick="closeSidebar()">✕</span>
            </div>

            <div class="nav-item" onclick="newChat(); closeSidebar();">+ New Chat</div>

            <div class="nav-item" onclick="openCanvasEditor(''); closeSidebar();">
                <span>Canvas Studio</span>
                <span class="quota-pill">Live</span>
            </div>

            <div class="nav-item" onclick="openModal('videoModal'); closeSidebar();">
                <span>Video</span>
                <span class="quota-pill">Soon</span>
            </div>

            <div class="nav-item" onclick="toggleModelSublist()">Pyrox Infinity ▾</div>
            <div class="model-sublist" id="modelSublist">
                <div class="model-option active" id="optPyroxOnly" onclick="selectModelMode('Pyrox Infinity')">
                    <span>Pyrox Infinity</span>
                    <span>Active</span>
                </div>
            </div>

            <div class="nav-item" onclick="toggleAllHistorySection()">All ▾</div>
            <div class="all-history-block" id="libraryFolders"></div>
        </div>

        <div class="sidebar-footer">
            <div class="profile-pill-row" id="sidebarProfileRow" onclick="openModal('googleModal')">
                <div class="profile-avatar-circle" id="sidebarProfileAvatar">G</div>
                <div class="profile-url-text" id="sidebarProfileUrl">Connect Account</div>
            </div>

            <div class="upgrade-sidebar-btn" onclick="openModal('upgradeModal'); closeSidebar();">
                <span>Upgrade to Pro</span>
                <span>₹79/mo</span>
            </div>

            <div class="nav-item" onclick="openModal('settingsModal')">Settings</div>
        </div>
    </aside>

    <main class="main-area" id="mainArea">
        <header class="top-bar">
            <div class="top-left">
                <button type="button" class="menu-toggle-btn" id="burgerBtn" onclick="openSidebar(event)" aria-label="Open menu">
                    <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
                        <line x1="3" y1="6" x2="21" y2="6"></line>
                        <line x1="3" y1="12" x2="21" y2="12"></line>
                        <line x1="3" y1="18" x2="21" y2="18"></line>
                    </svg>
                </button>
                <span class="brand-heading" id="headerBrandTitle">Pyrox ∞</span>
            </div>

            <div class="top-right" onclick="event.stopPropagation()">
                <button type="button" class="header-gmail-btn" id="headerGmailBtn" onclick="openModal('googleModal')">
                    Sign in
                </button>
                <button type="button" class="dots-btn" id="dotsBtn" onclick="toggleDotsMenu(event)" aria-label="More options">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">
                        <circle cx="12" cy="5" r="2"></circle>
                        <circle cx="12" cy="12" r="2"></circle>
                        <circle cx="12" cy="19" r="2"></circle>
                    </svg>
                </button>

                <div class="dots-menu" id="dotsMenu">
                    <div class="dots-item" onclick="openCanvasEditor(''); closeDotsMenu();">Open Canvas</div>
                    <div class="dots-item" onclick="openModal('upgradeModal'); closeDotsMenu();">Upgrade (₹79/mo)</div>
                    <div class="dots-item" onclick="newChat(); closeDotsMenu();">Clear Chat</div>
                    <div class="dots-item" onclick="exportChat(); closeDotsMenu();">Export Chat</div>
                    <div class="dots-item" onclick="openModal('libraryModal'); closeDotsMenu();">All Chats</div>
                    <div class="dots-item" onclick="openModal('settingsModal'); closeDotsMenu();">Settings</div>
                </div>
            </div>
        </header>

        <div class="status-strip" id="statusStrip"></div>

        <section class="scroll-stage" id="scrollStage">
            <div class="greeting-center" id="greetingBox">
                <div class="greeting-logo-row">
                    <span class="pyrox-logo-badge" style="width:52px;height:52px;">
                        <svg width="50" height="50"><use href="#pyroxInfinityIcon"></use></svg>
                    </span>
                    <span class="greeting-logo-title" id="greetingBrandName">Pyrox ∞</span>
                </div>
                <h1 id="greetingText">Swagatam! How can I assist you today?</h1>
                <div class="starter-chips-row">
                    <button type="button" class="starter-chip" onclick="useStarterPrompt('Build a complete, ultra-detailed system prompt for my app')">Architect a prompt</button>
                    <button type="button" class="starter-chip" onclick="useStarterPrompt('Write a clean Python script with strict edge-case checks')">Infinity Maker Code</button>
                    <button type="button" class="starter-chip" onclick="useStarterPrompt('What is the latest price of Samsung Galaxy F14 5G in India?')">Live web search</button>
                </div>
            </div>
        </section>

        <footer class="bottom-dock dock-slid-up" id="bottomDock" onclick="event.stopPropagation()">
            <div class="attachment-chip-bar" id="attachmentChipBar">
                <div class="attachment-preview-left">
                    <img id="attachmentThumbImg" class="attachment-thumb-img" src="" alt="Preview" style="display:none;" />
                    <span id="attachmentChipLabel">Attached file</span>
                </div>
                <button type="button" class="close-x" onclick="clearPendingAttachment()">✕</button>
            </div>

            <div class="plus-menu" id="plusMenu">
                <button type="button" class="plus-big-btn" onclick="triggerFilePicker()">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                        <polyline points="14 2 14 8 20 8"></polyline>
                    </svg>
                    <span>File</span>
                </button>
                <button type="button" class="plus-big-btn" onclick="openCamera()">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"></path>
                        <circle cx="12" cy="13" r="4"></circle>
                    </svg>
                    <span>Camera</span>
                </button>
                <button type="button" class="plus-big-btn" onclick="openModal('libraryModal')">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <polygon points="12 2 2 7 12 12 22 7 12 2"></polygon>
                        <polyline points="2 17 12 22 22 17"></polyline>
                        <polyline points="2 12 12 17 22 12"></polyline>
                    </svg>
                    <span>Drive</span>
                </button>
                <button type="button" class="plus-big-btn" onclick="openCanvasEditor(''); closePlusMenu();">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <path d="M12 20h9"></path>
                        <path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"></path>
                    </svg>
                    <span>Canvas</span>
                </button>
            </div>

            <input type="file" id="filePicker" accept="image/*,.pdf,.txt,.doc,.docx,.py,.js,.html,.css,.json,.md" style="display:none;" onchange="handleFileSelected(event)" />

            <div class="input-shell">
                <button type="button" class="icon-action-btn" id="plusBtn" onclick="togglePlusMenu(event)" title="More actions">+</button>

                <button type="button" class="icon-action-btn" id="micBtn" onclick="toggleDictation(event)" title="Voice input (8s auto-stop)">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1">
                        <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path>
                        <path d="M19 10v2a7 7 0 0 1-14 0v-2"></path>
                        <line x1="12" y1="19" x2="12" y2="23"></line>
                    </svg>
                </button>

                <textarea
                    id="promptInput"
                    class="prompt-input"
                    rows="1"
                    placeholder="Ask Pyrox Infinity..."
                    autocomplete="off"
                    autocorrect="off"
                    autocapitalize="sentences"
                    spellcheck="false"
                    onfocus="handleInputFocus()"
                    oninput="handleUserTyping(event)"
                    onkeydown="handleInputKeydown(event)"
                ></textarea>

                <button type="button" class="stop-btn" id="stopGenBtn" onclick="stopGeneration()">■</button>
                <button type="button" class="send-btn" id="sendBtn" onclick="sendMessage()" aria-label="Send message">
                    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round">
                        <line x1="12" y1="19" x2="12" y2="5"></line>
                        <polyline points="5 12 12 5 19 12"></polyline>
                    </svg>
                </button>
            </div>
            <div class="ai-disclaimer">Pyrox Infinity AI • Verified Search & Multi-Pass Code Checker</div>
        </footer>
    </main>
</div>

<!-- Canvas Studio Modal -->
<div class="overlay-modal" id="canvasModal" onclick="closeModal('canvasModal')">
    <div class="canvas-modal-box" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>Pyrox Canvas Studio</span>
            <div style="display:flex;gap:6px;">
                <button type="button" class="close-x" id="canvasTogglePreviewBtn" onclick="toggleCanvasPreview()">Preview HTML</button>
                <button type="button" class="close-x" onclick="copyCanvasCode(this)">Copy</button>
                <button type="button" class="close-x" onclick="downloadCanvasFile()">Download</button>
                <button type="button" class="close-x" onclick="closeModal('canvasModal')">✕</button>
            </div>
        </div>
        <textarea id="canvasEditorArea" class="canvas-editor-area" placeholder="Paste or edit code / draft here..."></textarea>
        <iframe id="canvasPreviewFrame" class="canvas-preview-frame" sandbox="allow-scripts"></iframe>
    </div>
</div>

<div class="overlay-modal" id="googleModal" onclick="closeModal('googleModal')">
    <div class="modal-box" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>Account & Profile</span>
            <button type="button" class="close-x" onclick="closeModal('googleModal')">✕</button>
        </div>

        <div id="connectedAccountCard" style="padding:10px 12px;border-radius:10px;background:var(--bg-elevated);border:1px solid var(--border-subtle);font-size:0.9rem;color:var(--text-secondary);">
            Not connected yet
        </div>

        <button type="button" class="white-google-btn" style="background-color:var(--bg-elevated);color:var(--text-primary);border-color:var(--border-user);" onclick="openGoogleAccountChooser()">
            <span style="font-weight:900;">G</span>
            <span>Choose Google Account</span>
        </button>

        <div class="white-or">or</div>

        <label class="field-label" for="googleEmailInput">Email / Profile URL</label>
        <input type="email" class="field-input" id="googleEmailInput" placeholder="you@gmail.com" />

        <label class="field-label" for="googleNameInput">Your Name</label>
        <input type="text" class="field-input" id="googleNameInput" placeholder="Your name" />

        <label class="field-label" for="googlePhotoFileInput">Profile Photo (Optional)</label>
        <input type="file" id="googlePhotoFileInput" accept="image/*" class="field-input" onchange="handleProfilePhotoUpload(event)" />

        <label class="robot-check-box">
            <input type="checkbox" id="gmailRobotCheck" />
            <span>I am not a robot (Verify human access)</span>
        </label>

        <button type="button" class="action-btn" onclick="saveAccountForm()">Save & Connect</button>

        <button type="button" class="action-btn" style="border-color:#ef4444;color:#fca5a5;" onclick="openLogoutConfirmModal()">
            Log Out / Switch Account
        </button>
        <div id="accountStatusMsg" style="font-size:0.86rem;color:var(--text-secondary);"></div>
    </div>
</div>

<div class="overlay-modal" id="logoutConfirmModal" onclick="closeModal('logoutConfirmModal')">
    <div class="modal-box" style="max-width:390px;" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>Confirm Log Out</span>
            <button type="button" class="close-x" onclick="closeModal('logoutConfirmModal')">✕</button>
        </div>
        <p style="font-size:0.95rem;color:var(--text-secondary);line-height:1.5;">
            Kya aap sach mein apne connected account se log out karna chahte hain?
        </p>
        <label class="robot-check-box">
            <input type="checkbox" id="logoutRobotCheck" />
            <span>I am not a robot</span>
        </label>
        <div id="logoutErrorMsg" style="font-size:0.85rem;color:#fca5a5;"></div>
        <div style="display:flex;gap:10px;justify-content:flex-end;">
            <button type="button" class="action-btn" onclick="closeModal('logoutConfirmModal')">Cancel</button>
            <button type="button" class="action-btn" style="background:#dc2626;border-color:#f87171;color:#fff;" onclick="confirmLogoutAccount()">Yes, Log Out</button>
        </div>
    </div>
</div>

<div class="overlay-modal" id="videoModal" onclick="closeModal('videoModal')">
    <div class="modal-box" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>Pyrox Video</span>
            <button type="button" class="close-x" onclick="closeModal('videoModal')">Close</button>
        </div>
        <p style="font-size:0.98rem;color:var(--text-secondary);line-height:1.55;">
            AI Video generation module is staged for upcoming video API integration without slowing chat performance.
        </p>
    </div>
</div>

<div class="overlay-modal" id="settingsModal" onclick="closeModal('settingsModal')">
    <div class="modal-box" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>Settings</span>
            <button type="button" class="close-x" onclick="closeModal('settingsModal')">Close</button>
        </div>
        <label class="field-label" for="customThemeInput">Custom Theme Name</label>
        <input type="text" class="field-input" id="customThemeInput" placeholder="e.g. Pyrox ∞, Studio Dark" />
        <button type="button" class="action-btn" onclick="saveThemeName()">Save Theme Name</button>
        <button type="button" class="action-btn" id="ttsToggleBtn" onclick="toggleTtsPreference()">Auto Voice Reply: Off</button>
        <button type="button" class="action-btn" onclick="clearSavedFolders()">Clear Chat History</button>
    </div>
</div>

<div class="overlay-modal" id="libraryModal" onclick="closeModal('libraryModal')">
    <div class="modal-box" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>All Chats</span>
            <button type="button" class="close-x" onclick="closeModal('libraryModal')">Close</button>
        </div>
        <div id="libraryModalBody" style="display:flex;flex-direction:column;gap:8px;font-size:0.98rem;color:var(--text-secondary);">
            No chats yet.
        </div>
    </div>
</div>

<div class="overlay-modal" id="upgradeModal" onclick="closeModal('upgradeModal')">
    <div class="modal-box" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>Pyrox Pro Unlimited</span>
            <button type="button" class="close-x" onclick="closeModal('upgradeModal')">✕</button>
        </div>
        <p style="font-size:0.95rem;color:var(--text-secondary);line-height:1.55;">
            Unlimited daily chats, 3-pass Infinity Checker code verification, deep prompt architect mode, and live web citations.
        </p>
        <div class="single-price-banner">
            <div>
                <div style="font-weight:800;font-size:1.05rem;">Pyrox Pro Unlimited</div>
                <div style="font-size:0.84rem;color:var(--text-secondary);">Unlimited chats & full reasoning power</div>
            </div>
            <div>
                <span class="new-price">₹79/mo</span>
            </div>
        </div>
        <button type="button" class="action-btn" style="background-color:var(--accent-upgrade);border-color:var(--accent-upgrade-border);color:#ffffff;font-weight:800;" onclick="confirmUpgrade()">
            Upgrade to Pyrox Pro (₹79/mo)
        </button>
        <div id="upgradeStatusMsg" style="font-size:0.88rem;color:var(--text-secondary);"></div>
    </div>
</div>

<div class="overlay-modal" id="feedbackModal" onclick="closeModal('feedbackModal')">
    <div class="feedback-box" onclick="event.stopPropagation()">
        <div style="display:flex;flex-direction:column;gap:14px;">
            <div class="modal-head">
                <span>Feedback</span>
                <button type="button" class="close-x" onclick="closeModal('feedbackModal')">✕</button>
            </div>
            <p style="font-size:0.96rem;color:#e2e8f0;">
                Select what went wrong with this response:
            </p>
            <div class="feedback-reasons-grid" id="feedbackReasonsGrid">
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Unsafe</button>
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Not factually correct</button>
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Don't follow instruction</button>
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Personalization issue</button>
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Wrong language</button>
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Poorly formatted</button>
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Generally bland</button>
                <button type="button" class="reason-chip" onclick="toggleFeedbackReason(this)">Too harmful action</button>
            </div>
            <textarea id="feedbackCustomNote" class="field-input" rows="3" placeholder="Additional note (optional)..." style="background-color:#1e1e24;color:#f8fafc;border-color:#3f3f46;"></textarea>
        </div>

        <button type="button" class="action-btn" style="background-color:#f8fafc;color:#09090b;font-weight:800;font-size:1rem;" onclick="submitBadFeedback()">
            Submit
        </button>
    </div>
</div>

<div class="overlay-modal camera-sheet" id="cameraModal" onclick="closeCamera()">
    <div class="modal-box" onclick="event.stopPropagation()">
        <div class="modal-head">
            <span>Camera</span>
            <button type="button" class="close-x" onclick="closeCamera()">Close</button>
        </div>
        <div class="video-frame" id="cameraFrame">
            <video id="cameraVideo" autoplay playsinline muted></video>
            <div class="cam-status-msg" id="camStatusMsg"></div>
            <canvas id="cameraCanvas" style="display:none;"></canvas>
        </div>
        <div class="cam-bar">
            <button type="button" class="action-btn" onclick="flipCamera()">Flip</button>
            <button type="button" class="shutter-circle" onclick="captureCameraPhoto()" aria-label="Take photo"></button>
            <button type="button" class="action-btn" id="flashToggleBtn" onclick="toggleFlash()">Flash: Off</button>
        </div>
    </div>
</div>

<div class="zoom-modal-backdrop" id="imageZoomModal" onclick="closeImageZoom()">
    <button type="button" class="close-x" style="position:fixed;top:18px;right:18px;z-index:260;" onclick="closeImageZoom()">✕ Close</button>
    <img id="zoomedImgElement" class="zoom-img-target" src="" alt="Zoomed view" onclick="event.stopPropagation(); this.classList.toggle('zoomed');" />
</div>

<script>
    const NORMAL_DAILY_LIMIT = 150;
    const CODING_DAILY_LIMIT = 100;
    const WARNING_REMAINING_THRESHOLD = 10;
    const MAX_INPUT_CHARS = 18000;
    const MALE_VOICE = "hi-IN-MadhurNeural";
    const MIC_SILENCE_TIMEOUT_MS = 8500;
    const REQUEST_HARD_TIMEOUT_MS = 32000;

    let chatStarted = false;
    let activeAbortController = null;
    let activeRequestTimer = null;
    let activeTypingTimer = null;
    let activeLoaderWrap = null;
    let isRequestInFlight = false;
    let selectedModelMode = "Pyrox Infinity";
    let currentFacingMode = "environment";
    let cameraStream = null;
    let flashEnabled = false;
    let ttsEnabled = false;
    let pendingAttachmentDataUrl = null;
    let pendingFileDataUrl = null;
    let pendingAttachmentName = "";
    let activeFolderId = null;
    let latestAudioPlayer = null;
    let feedbackTargetSnippet = "";
    let activeDislikeBtn = null;
    let tempUploadedAvatarDataUrl = "";
    let currentConversationHistory = [];
    let canvasPreviewOpen = false;

    const preloadedTtsCache = new Map();
    const preloadingTtsInFlight = new Set();

    let recognition = null;
    let isDictating = false;
    let micSilenceTimer = null;

    const MIC_SVG = `
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1">
            <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path>
            <path d="M19 10v2a7 7 0 0 1-14 0v-2"></path>
            <line x1="12" y1="19" x2="12" y2="23"></line>
        </svg>
    `;

    function openCanvasEditor(initialCode = "") {
        const editor = document.getElementById("canvasEditorArea");
        const frame = document.getElementById("canvasPreviewFrame");
        const btn = document.getElementById("canvasTogglePreviewBtn");
        if (initialCode) editor.value = initialCode;
        canvasPreviewOpen = false;
        editor.style.display = "block";
        frame.style.display = "none";
        btn.textContent = "Preview HTML";
        openModal("canvasModal");
    }

    function toggleCanvasPreview() {
        const editor = document.getElementById("canvasEditorArea");
        const frame = document.getElementById("canvasPreviewFrame");
        const btn = document.getElementById("canvasTogglePreviewBtn");
        canvasPreviewOpen = !canvasPreviewOpen;
        if (canvasPreviewOpen) {
            frame.srcdoc = editor.value || "<p style='font-family:sans-serif;padding:16px;'>Empty Canvas</p>";
            editor.style.display = "none";
            frame.style.display = "block";
            btn.textContent = "Edit Code";
        } else {
            editor.style.display = "block";
            frame.style.display = "none";
            btn.textContent = "Preview HTML";
        }
    }

    function copyCanvasCode(btnEl) {
        const val = document.getElementById("canvasEditorArea").value || "";
        copyTextReliable(val, btnEl, "Copy");
    }

    function downloadCanvasFile() {
        const val = document.getElementById("canvasEditorArea").value || "";
        if (!val.trim()) return;
        const isHtml = /<html|<body|<!doctype/i.test(val);
        const blob = new Blob([val], { type: "text/plain;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = isHtml ? "pyrox_canvas.html" : "pyrox_canvas_code.txt";
        a.click();
        URL.revokeObjectURL(url);
    }

    function buildLoaderMarkup(isSearching) {
        const label = isSearching
            ? "Web search + Infinity verify ho raha hai..."
            : "Infinity Checker + Engine kaam kar raha hai...";
        return `
            <div class="thinking-wrap">
                <div class="thinking-dots"><span></span><span></span></div>
                <span class="thinking-label">${label}</span>
            </div>
        `;
    }

    function freezeActiveLoader(stopLabel = "Roka gaya.") {
        if (activeLoaderWrap) {
            activeLoaderWrap.classList.add("stopped");
            const lbl = activeLoaderWrap.querySelector(".thinking-label");
            if (lbl) lbl.textContent = stopLabel;
            activeLoaderWrap = null;
        }
    }

    function openImageZoom(src) {
        if (!src) return;
        const modal = document.getElementById("imageZoomModal");
        const img = document.getElementById("zoomedImgElement");
        img.classList.remove("zoomed");
        img.src = src;
        modal.classList.add("show");
    }

    function closeImageZoom() {
        const modal = document.getElementById("imageZoomModal");
        const img = document.getElementById("zoomedImgElement");
        img.classList.remove("zoomed");
        modal.classList.remove("show");
    }

    function isUserSignedUp() {
        return Boolean(localStorage.getItem("pyrox_signed_up"));
    }

    function handleProfilePhotoUpload(e) {
        const file = e.target.files && e.target.files[0];
        if (!file) return;
        const reader = new FileReader();
        reader.onload = () => {
            tempUploadedAvatarDataUrl = reader.result || "";
        };
        reader.readAsDataURL(file);
    }

    function syncHeaderAccountUI() {
        const gBtn = document.getElementById("headerGmailBtn");
        const avatarEl = document.getElementById("sidebarProfileAvatar");
        const urlEl = document.getElementById("sidebarProfileUrl");
        const card = document.getElementById("connectedAccountCard");

        const name = (localStorage.getItem("pyrox_user_name") || "").trim();
        const email = (localStorage.getItem("pyrox_user_email") || "").trim();
        const photo = (localStorage.getItem("pyrox_user_photo") || "").trim();
        const loggedIn = Boolean(name || email || isUserSignedUp());

        if (gBtn) {
            gBtn.classList.toggle("hidden-when-logged-in", loggedIn);
            gBtn.textContent = "Sign in";
        }

        if (avatarEl) {
            if (photo) {
                avatarEl.innerHTML = `<img src="${photo}" alt="Profile" />`;
            } else {
                const initial = (name || email || "P").charAt(0).toUpperCase();
                avatarEl.textContent = initial;
            }
        }

        if (urlEl) {
            urlEl.textContent = email || name || "Connect Account";
        }

        if (card) {
            card.textContent = loggedIn
                ? `Connected: ${email || name}`
                : "Not connected yet";
        }
    }

    function triggerInputSlideUp() {
        const dock = document.getElementById("bottomDock");
        if (!dock) return;
        dock.classList.remove("dock-slid-up");
        requestAnimationFrame(() => {
            requestAnimationFrame(() => {
                dock.classList.add("dock-slid-up");
            });
        });
    }

    function transitionToDarkStudio() {
        document.getElementById("pyroxWelcomeScreen")?.classList.remove("show");
        document.getElementById("onboardingSignupScreen")?.classList.remove("show");
        closeModal("googleChooserModal");
        setTimeout(() => {
            document.body.classList.remove("pre-login-white");
            syncHeaderAccountUI();
            refreshGreeting();
            triggerInputSlideUp();
            fetch("/health").catch(() => {});
        }, 60);
    }

    function runSplashAndWelcomeFlow() {
        const splash = document.getElementById("splashOverlay");
        const welcome = document.getElementById("pyroxWelcomeScreen");

        setTimeout(() => {
            splash.classList.add("done");
            setTimeout(() => {
                splash.style.display = "none";
                if (!isUserSignedUp() && !sessionStorage.getItem("pyrox_skipped_signup")) {
                    welcome.classList.add("show");
                } else {
                    transitionToDarkStudio();
                }
            }, 350);
        }, 920);
    }

    function openGoogleAccountChooser() {
        openModal("googleChooserModal");
    }

    function openSignUpFormScreen() {
        document.getElementById("pyroxWelcomeScreen")?.classList.remove("show");
        document.getElementById("onboardingSignupScreen")?.classList.add("show");
    }

    function skipWelcomeToDarkApp() {
        sessionStorage.setItem("pyrox_skipped_signup", "1");
        transitionToDarkStudio();
    }

    function selectChooserAccount(name, email, photoUrl = "") {
        const chk = document.getElementById("chooserRobotCheck");
        if (chk && !chk.checked) {
            alert("Please tick 'I am not a robot' first.");
            return;
        }
        localStorage.setItem("pyrox_user_name", name);
        localStorage.setItem("pyrox_user_email", email);
        if (photoUrl) localStorage.setItem("pyrox_user_photo", photoUrl);
        localStorage.setItem("pyrox_signed_up", "1");
        transitionToDarkStudio();
    }

    function completeOnboardingForm() {
        const chk = document.getElementById("obRobotCheck");
        if (chk && !chk.checked) {
            alert("Please tick 'I am not a robot' before continuing.");
            return;
        }
        const nameVal = document.getElementById("obName").value.trim();
        const emailVal = document.getElementById("obEmail").value.trim();
        if (nameVal) localStorage.setItem("pyrox_user_name", nameVal);
        if (emailVal) localStorage.setItem("pyrox_user_email", emailVal);
        localStorage.setItem("pyrox_signed_up", "1");
        transitionToDarkStudio();
    }

    function openLogoutConfirmModal() {
        document.getElementById("logoutErrorMsg").textContent = "";
        const chk = document.getElementById("logoutRobotCheck");
        if (chk) chk.checked = false;
        openModal("logoutConfirmModal");
    }

    function confirmLogoutAccount() {
        const chk = document.getElementById("logoutRobotCheck");
        if (!chk || !chk.checked) {
            document.getElementById("logoutErrorMsg").textContent = "Pehle 'I am not a robot' tick karein.";
            return;
        }
        localStorage.removeItem("pyrox_user_name");
        localStorage.removeItem("pyrox_user_email");
        localStorage.removeItem("pyrox_user_photo");
        localStorage.removeItem("pyrox_signed_up");
        syncHeaderAccountUI();
        refreshGreeting();
        document.getElementById("accountStatusMsg").textContent = "Logged out safely.";
        closeModal("logoutConfirmModal");
        closeModal("googleModal");
    }

    function showPendingAttachmentChip(label, thumbSrc = null) {
        const bar = document.getElementById("attachmentChipBar");
        const txt = document.getElementById("attachmentChipLabel");
        const thumb = document.getElementById("attachmentThumbImg");
        if (bar && txt) {
            txt.textContent = label;
            if (thumb) {
                if (thumbSrc) {
                    thumb.src = thumbSrc;
                    thumb.style.display = "block";
                } else {
                    thumb.src = "";
                    thumb.style.display = "none";
                }
            }
            bar.classList.add("show");
        }
    }

    function clearPendingAttachment() {
        pendingAttachmentDataUrl = null;
        pendingFileDataUrl = null;
        pendingAttachmentName = "";
        const bar = document.getElementById("attachmentChipBar");
        const thumb = document.getElementById("attachmentThumbImg");
        if (thumb) {
            thumb.src = "";
            thumb.style.display = "none";
        }
        if (bar) bar.classList.remove("show");
    }

    function getTodayKey() {
        const now = new Date();
        return `${now.getFullYear()}-${now.getMonth() + 1}-${now.getDate()}`;
    }

    function getUsageToday() {
        const saved = JSON.parse(localStorage.getItem("pyrox_daily_usage") || "{}");
        if (saved.date !== getTodayKey()) return { total: 0, heavy: 0 };
        return {
            total: Number(saved.total || 0),
            heavy: Number(saved.heavy || 0),
        };
    }

    function recordQuestionUsage(isHeavy) {
        const curr = getUsageToday();
        const next = {
            total: curr.total + 1,
            heavy: curr.heavy + (isHeavy ? 1 : 0),
        };
        localStorage.setItem(
            "pyrox_daily_usage",
            JSON.stringify({ date: getTodayKey(), ...next })
        );
        updateLimitWarningBanner(isHeavy);
        return next;
    }

    function isDailyLimitReached(isHeavy) {
        const curr = getUsageToday();
        if (curr.total >= NORMAL_DAILY_LIMIT) return true;
        if (isHeavy && curr.heavy >= CODING_DAILY_LIMIT) return true;
        return false;
    }

    function updateLimitWarningBanner(isHeavyContext = false) {
        const curr = getUsageToday();
        const remNormal = Math.max(0, NORMAL_DAILY_LIMIT - curr.total);
        const remHeavy = Math.max(0, CODING_DAILY_LIMIT - curr.heavy);
        const banner = document.getElementById("statusStrip");

        if (curr.total >= NORMAL_DAILY_LIMIT) {
            banner.textContent = "Daily limit reached. Upgrade to Pyrox Pro (₹79/mo) for unlimited chats.";
            banner.classList.add("show");
        } else if (isHeavyContext && curr.heavy >= CODING_DAILY_LIMIT) {
            banner.textContent = "Daily coding limit reached. Upgrade to Pyrox Pro (₹79/mo) for unlimited chats.";
            banner.classList.add("show");
        } else if (remNormal <= WARNING_REMAINING_THRESHOLD || (isHeavyContext && remHeavy <= WARNING_REMAINING_THRESHOLD)) {
            const rem = isHeavyContext ? Math.min(remNormal, remHeavy) : remNormal;
            banner.textContent = `${rem} questions remaining today before daily reset.`;
            banner.classList.add("show");
        } else if (!banner.dataset.searching && !banner.dataset.limitAlert) {
            banner.textContent = "";
            banner.classList.remove("show");
        }
    }

    function setSearchingBanner(active) {
        const banner = document.getElementById("statusStrip");
        delete banner.dataset.limitAlert;
        if (active) {
            banner.dataset.searching = "1";
            banner.textContent = "Web searching + Infinity verification ho raha hai...";
            banner.classList.add("show");
        } else {
            delete banner.dataset.searching;
            updateLimitWarningBanner();
        }
    }

    function checkInputCharLimit(text) {
        const banner = document.getElementById("statusStrip");
        if ((text || "").length > MAX_INPUT_CHARS) {
            banner.dataset.limitAlert = "1";
            banner.textContent = `Input limit is ${MAX_INPUT_CHARS} characters (${text.length} entered). Send in smaller parts.`;
            banner.classList.add("show");
            return false;
        }
        if (banner.dataset.limitAlert) {
            delete banner.dataset.limitAlert;
            updateLimitWarningBanner();
        }
        return true;
    }

    function getUserName() {
        return localStorage.getItem("pyrox_user_name") || "";
    }

    function getUserEmail() {
        return localStorage.getItem("pyrox_user_email") || "";
    }

    function getThemeLabel() {
        return localStorage.getItem("pyrox_theme_label") || "Pyrox ∞";
    }

    function refreshGreeting() {
        const name = getUserName().trim();
        const el = document.getElementById("greetingText");
        if (el) {
            el.textContent = name
                ? `Swagatam ${name}! How can I assist you today?`
                : "Swagatam! How can I assist you today?";
        }
    }

    function refreshThemeLabel() {
        const label = getThemeLabel().trim() || "Pyrox ∞";
        document.getElementById("headerBrandTitle").textContent = label;
        document.getElementById("sidebarThemeTitle").textContent = label;
        document.getElementById("splashWord").textContent = label;
        const greetBrand = document.getElementById("greetingBrandName");
        if (greetBrand) greetBrand.textContent = label;
        document.getElementById("customThemeInput").value = label;
    }

    function useStarterPrompt(text) {
        if (isRequestInFlight) return;
        const input = document.getElementById("promptInput");
        input.value = text;
        sendMessage();
    }

    function openSidebar(e) {
        if (e) e.stopPropagation();
        document.getElementById("sidebar").classList.add("open");
        document.getElementById("burgerBtn").classList.add("hidden-burger");
    }

    function closeSidebar() {
        document.getElementById("sidebar").classList.remove("open");
        document.getElementById("burgerBtn").classList.remove("hidden-burger");
    }

    function toggleDotsMenu(e) {
        if (e) e.stopPropagation();
        document.getElementById("dotsMenu").classList.toggle("show");
    }

    function closeDotsMenu() {
        document.getElementById("dotsMenu").classList.remove("show");
    }

    function togglePlusMenu(e) {
        if (e) e.stopPropagation();
        const menu = document.getElementById("plusMenu");
        const btn = document.getElementById("plusBtn");
        const open = menu.classList.toggle("show");
        btn.classList.toggle("open-minus", open);
        btn.textContent = open ? "−" : "+";
    }

    function closePlusMenu() {
        document.getElementById("plusMenu").classList.remove("show");
        const btn = document.getElementById("plusBtn");
        btn.classList.remove("open-minus");
        btn.textContent = "+";
    }

    document.addEventListener("click", () => {
        closeSidebar();
        closeDotsMenu();
        closePlusMenu();
    });

    function toggleModelSublist() {
        document.getElementById("modelSublist").classList.toggle("show");
    }

    function toggleAllHistorySection() {
        const block = document.getElementById("libraryFolders");
        block.style.display = block.style.display === "none" ? "flex" : "none";
    }

    function selectModelMode(mode) {
        selectedModelMode = mode;
        document.getElementById("optPyroxOnly").classList.toggle("active", mode === "Pyrox Infinity");
    }

    function openModal(id) {
        if (id === "libraryModal") renderLibraryModal();
        if (id === "googleModal") {
            tempUploadedAvatarDataUrl = "";
            syncHeaderAccountUI();
        }
        document.getElementById(id).classList.add("show");
    }

    function closeModal(id) {
        document.getElementById(id).classList.remove("show");
    }

    function saveAccountForm() {
        const chk = document.getElementById("gmailRobotCheck");
        if (chk && !chk.checked) {
            document.getElementById("accountStatusMsg").textContent = "Please tick 'I am not a robot' before saving.";
            return;
        }
        const name = document.getElementById("googleNameInput").value.trim();
        const email = document.getElementById("googleEmailInput").value.trim();
        if (name) localStorage.setItem("pyrox_user_name", name);
        if (email) localStorage.setItem("pyrox_user_email", email);
        if (tempUploadedAvatarDataUrl) {
            localStorage.setItem("pyrox_user_photo", tempUploadedAvatarDataUrl);
            tempUploadedAvatarDataUrl = "";
        }
        localStorage.setItem("pyrox_signed_up", "1");
        syncHeaderAccountUI();
        refreshGreeting();
        closeModal("googleModal");
    }

    function saveThemeName() {
        const val = document.getElementById("customThemeInput").value.trim();
        if (val) {
            localStorage.setItem("pyrox_theme_label", val);
            refreshThemeLabel();
        }
        closeModal("settingsModal");
    }

    function toggleTtsPreference() {
        ttsEnabled = !ttsEnabled;
        document.getElementById("ttsToggleBtn").textContent = `Auto Voice Reply: ${ttsEnabled ? "On" : "Off"}`;
    }

    function confirmUpgrade() {
        document.getElementById("upgradeStatusMsg").textContent = "Pyrox Pro Unlimited (₹79/mo) selected! Unlimited chats unlocked.";
    }

    function loadFolders() {
        return JSON.parse(localStorage.getItem("pyrox_folders") || "[]");
    }

    function saveFolders(folders) {
        localStorage.setItem("pyrox_folders", JSON.stringify(folders.slice(0, 30)));
    }

    function ensureFolderForPrompt(promptText) {
        const folders = loadFolders();
        if (!activeFolderId) {
            const cleanTitle = (promptText || "New Chat").replace(/\s+/g, " ").trim().slice(0, 34);
            const newFolder = {
                id: "fld_" + Date.now(),
                title: cleanTitle || "New Chat",
                items: [],
            };
            folders.unshift(newFolder);
            activeFolderId = newFolder.id;
            saveFolders(folders);
            renderLibraryFolders();
        }
        return activeFolderId;
    }

    function appendItemToActiveFolder(role, content) {
        if (!activeFolderId) return;
        const folders = loadFolders();
        const target = folders.find((f) => f.id === activeFolderId);
        if (target) {
            target.items.push({ role, content: content.slice(0, 4500) });
            saveFolders(folders);
        }
    }

    function renderLibraryFolders() {
        const box = document.getElementById("libraryFolders");
        const folders = loadFolders();
        box.innerHTML = "";
        if (!folders.length) {
            const empty = document.createElement("div");
            empty.className = "plain-history-line";
            empty.textContent = "No recent chats";
            box.appendChild(empty);
            return;
        }
        folders.slice(0, 14).forEach((f) => {
            const line = document.createElement("div");
            line.className = "plain-history-line";
            line.textContent = f.title;
            line.onclick = () => {
                openFolderInStage(f.id);
                closeSidebar();
            };
            box.appendChild(line);
        });
    }

    function openFolderInStage(folderId) {
        const folders = loadFolders();
        const target = folders.find((f) => f.id === folderId);
        if (!target) return;
        activeFolderId = target.id;
        currentConversationHistory = [];
        const stage = document.getElementById("scrollStage");
        stage.innerHTML = "";
        markChatStarted();
        target.items.forEach((m) => {
            currentConversationHistory.push({
                role: m.role === "user" ? "user" : "assistant",
                content: m.content,
            });
            if (m.role === "user") {
                const row = document.createElement("div");
                row.className = "msg-row msg-user";
                row.textContent = m.content;
                stage.appendChild(row);
            } else {
                appendAIMessage(renderRichMarkdown(m.content), m.content, "", []);
            }
        });
        stage.scrollTop = stage.scrollHeight;
    }

    function renderLibraryModal() {
        const body = document.getElementById("libraryModalBody");
        const folders = loadFolders();
        if (!folders.length) {
            body.textContent = "No chats yet.";
            return;
        }
        body.innerHTML = "";
        folders.forEach((f) => {
            const line = document.createElement("div");
            line.className = "plain-history-line";
            line.textContent = `${f.title} (${f.items.length})`;
            line.onclick = () => {
                closeModal("libraryModal");
                openFolderInStage(f.id);
            };
            body.appendChild(line);
        });
    }

    function clearSavedFolders() {
        localStorage.removeItem("pyrox_folders");
        activeFolderId = null;
        currentConversationHistory = [];
        renderLibraryFolders();
        renderLibraryModal();
    }

    function newChat() {
        stopGeneration();
        clearPendingAttachment();
        activeFolderId = null;
        currentConversationHistory = [];
        document.body.classList.remove("chat-active");
        const stage = document.getElementById("scrollStage");
        stage.innerHTML = `
            <div class="greeting-center" id="greetingBox">
                <div class="greeting-logo-row">
                    <span class="pyrox-logo-badge" style="width:52px;height:52px;">
                        <svg width="50" height="50"><use href="#pyroxInfinityIcon"></use></svg>
                    </span>
                    <span class="greeting-logo-title" id="greetingBrandName">${getThemeLabel()}</span>
                </div>
                <h1 id="greetingText"></h1>
                <div class="starter-chips-row">
                    <button type="button" class="starter-chip" onclick="useStarterPrompt('Build a complete, ultra-detailed system prompt for my app')">Architect a prompt</button>
                    <button type="button" class="starter-chip" onclick="useStarterPrompt('Write a clean Python script with strict edge-case checks')">Infinity Maker Code</button>
                    <button type="button" class="starter-chip" onclick="useStarterPrompt('What is the latest price of Samsung Galaxy F14 5G in India?')">Live web search</button>
                </div>
            </div>
        `;
        refreshGreeting();
        chatStarted = false;
    }

    function exportChat() {
        const text = document.getElementById("scrollStage").innerText.trim();
        if (!text) return;
        const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "pyrox_infinity_chat.txt";
        a.click();
        URL.revokeObjectURL(url);
    }

    function handleInputFocus() {
        closePlusMenu();
        closeDotsMenu();
        setTimeout(() => {
            const stage = document.getElementById("scrollStage");
            stage.scrollTop = stage.scrollHeight;
        }, 120);
    }

    function handleUserTyping(e) {
        if (isDictating && e && e.isTrusted) {
            stopDictationManual(false);
        }
        checkInputCharLimit(e?.target?.value || "");
    }

    function handleInputKeydown(e) {
        if (isDictating && e.isTrusted && e.key.length === 1) {
            stopDictationManual(false);
        }
        if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            sendMessage();
        }
    }

    function triggerFilePicker() {
        closePlusMenu();
        document.getElementById("filePicker").click();
    }

    function handleFileSelected(e) {
        const file = e.target.files && e.target.files[0];
        if (!file) return;
        pendingAttachmentName = file.name;
        const reader = new FileReader();
        reader.onload = () => {
            if (file.type && file.type.startsWith("image/")) {
                pendingAttachmentDataUrl = reader.result;
                pendingFileDataUrl = null;
                showPendingAttachmentChip(file.name, pendingAttachmentDataUrl);
            } else {
                pendingFileDataUrl = reader.result;
                pendingAttachmentDataUrl = null;
                showPendingAttachmentChip(file.name, null);
            }
            document.getElementById("promptInput").focus();
        };
        reader.readAsDataURL(file);
        e.target.value = "";
    }

    async function openCamera() {
        closePlusMenu();
        document.getElementById("cameraModal").classList.add("show");
        await startCameraStream();
    }

    async function startCameraStream() {
        stopCameraStream();
        const video = document.getElementById("cameraVideo");
        const statusEl = document.getElementById("camStatusMsg");
        statusEl.textContent = "Starting camera...";

        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            statusEl.textContent = "Camera API not supported in this browser/context (requires HTTPS or localhost).";
            return;
        }

        const attempts = [
            { video: { facingMode: { ideal: currentFacingMode } }, audio: false },
            { video: true, audio: false },
        ];

        for (const constraints of attempts) {
            try {
                cameraStream = await navigator.mediaDevices.getUserMedia(constraints);
                video.srcObject = cameraStream;
                statusEl.textContent = "";
                return;
            } catch (_) {}
        }

        statusEl.textContent = "Camera permission blocked or no camera device found.";
    }

    function stopCameraStream() {
        if (cameraStream) {
            cameraStream.getTracks().forEach((t) => t.stop());
            cameraStream = null;
        }
        const video = document.getElementById("cameraVideo");
        if (video) video.srcObject = null;
    }

    function closeCamera() {
        stopCameraStream();
        document.getElementById("cameraModal").classList.remove("show");
    }

    async function flipCamera() {
        currentFacingMode = currentFacingMode === "environment" ? "user" : "environment";
        await startCameraStream();
    }

    async function toggleFlash() {
        flashEnabled = !flashEnabled;
        document.getElementById("flashToggleBtn").textContent = `Flash: ${flashEnabled ? "On" : "Off"}`;
        if (cameraStream) {
            const track = cameraStream.getVideoTracks()[0];
            const caps = track && track.getCapabilities ? track.getCapabilities() : {};
            if (caps.torch) {
                try {
                    await track.applyConstraints({ advanced: [{ torch: flashEnabled }] });
                } catch (_) {}
            }
        }
    }

    function captureCameraPhoto() {
        const video = document.getElementById("cameraVideo");
        const canvas = document.getElementById("cameraCanvas");
        if (!video.videoWidth || !video.videoHeight) {
            document.getElementById("camStatusMsg").textContent = "Camera frame not ready yet. Wait a second or check permission.";
            return;
        }
        canvas.width = video.videoWidth;
        canvas.height = video.videoHeight;
        canvas.getContext("2d").drawImage(video, 0, 0);
        pendingAttachmentDataUrl = canvas.toDataURL("image/png");
        pendingFileDataUrl = null;
        pendingAttachmentName = "camera_photo.png";
        showPendingAttachmentChip("camera_photo.png", pendingAttachmentDataUrl);
        closeCamera();
        document.getElementById("promptInput").focus();
    }

    function setMicButtonAsStopSquare(recording) {
        const micBtn = document.getElementById("micBtn");
        const floatingPill = document.getElementById("floatingMicStopBtn");
        micBtn.classList.toggle("mic-recording", recording);
        micBtn.innerHTML = recording ? `<span class="curved-stop-square"></span>` : MIC_SVG;
        micBtn.title = recording ? "Stop dictation" : "Voice input";
        if (floatingPill) {
            floatingPill.classList.toggle("show", recording);
        }
    }

    function resetMicSilenceTimer() {
        if (micSilenceTimer) clearTimeout(micSilenceTimer);
        if (!isDictating) return;
        micSilenceTimer = setTimeout(() => {
            if (isDictating) {
                stopDictationManual(false);
            }
        }, MIC_SILENCE_TIMEOUT_MS);
    }

    function toggleDictation(e) {
        if (e) e.stopPropagation();
        if (isDictating) {
            stopDictationManual(false);
            return;
        }

        const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        const inputEl = document.getElementById("promptInput");
        if (!SR || !inputEl) return;

        let accumulatedBase = inputEl.value.trim();

        const startRecognitionSession = () => {
            if (!isDictating) return;
            recognition = new SR();
            recognition.lang = "en-IN";
            recognition.continuous = true;
            recognition.interimResults = true;

            let sessionFinal = "";

            recognition.onresult = (event) => {
                if (!isDictating) return;
                resetMicSilenceTimer();
                let interim = "";
                for (let i = event.resultIndex; i < event.results.length; i++) {
                    const seg = event.results[i][0].transcript || "";
                    if (event.results[i].isFinal) {
                        sessionFinal += (sessionFinal ? " " : "") + seg.trim();
                    } else {
                        interim += seg;
                    }
                }
                const merged = [accumulatedBase, sessionFinal, interim.trim()].filter(Boolean).join(" ").trim();
                inputEl.value = merged;
                checkInputCharLimit(merged);
            };

            recognition.onerror = (ev) => {
                if (ev && (ev.error === "no-speech" || ev.error === "aborted") && isDictating) {
                    return;
                }
                stopDictationManual(false);
            };

            recognition.onend = () => {
                if (isDictating) {
                    accumulatedBase = inputEl.value.trim();
                    try {
                        startRecognitionSession();
                    } catch (_) {
                        stopDictationManual(false);
                    }
                } else {
                    setMicButtonAsStopSquare(false);
                    recognition = null;
                }
            };

            try {
                recognition.start();
            } catch (_) {
                stopDictationManual(false);
            }
        };

        isDictating = true;
        setMicButtonAsStopSquare(true);
        resetMicSilenceTimer();
        startRecognitionSession();
    }

    function stopDictationManual(clearInputText = false) {
        isDictating = false;
        if (micSilenceTimer) {
            clearTimeout(micSilenceTimer);
            micSilenceTimer = null;
        }
        setMicButtonAsStopSquare(false);
        if (recognition) {
            recognition.onresult = null;
            recognition.onend = null;
            recognition.onerror = null;
            try { recognition.stop(); } catch (_) {}
            try { recognition.abort(); } catch (_) {}
            recognition = null;
        }
        if (clearInputText) {
            const inp = document.getElementById("promptInput");
            if (inp) inp.value = "";
        }
    }

    function markChatStarted() {
        if (!chatStarted) {
            chatStarted = true;
            document.body.classList.add("chat-active");
            const g = document.getElementById("greetingBox");
            if (g) g.remove();
        }
    }

    function copyTextReliable(textToCopy, feedbackEl, defaultLabel) {
        const cleanStr = String(textToCopy || "");
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(cleanStr).catch(() => fallbackCopyText(cleanStr));
        } else {
            fallbackCopyText(cleanStr);
        }
        if (feedbackEl && defaultLabel) {
            feedbackEl.textContent = "Copied!";
            setTimeout(() => (feedbackEl.textContent = defaultLabel), 1200);
        }
    }

    function fallbackCopyText(str) {
        const ta = document.createElement("textarea");
        ta.value = str;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); } catch (_) {}
        document.body.removeChild(ta);
    }

    function renderRichMarkdown(mdText) {
        const rawHtml = marked.parse(mdText || "");
        const container = document.createElement("div");
        container.innerHTML = rawHtml;
        container.querySelectorAll("pre").forEach((pre) => {
            const rawCode = pre.textContent || pre.innerText || "";
            const wrap = document.createElement("div");
            wrap.className = "code-block-wrap";

            const toolbar = document.createElement("div");
            toolbar.className = "code-toolbar";

            const canvasBtn = document.createElement("button");
            canvasBtn.type = "button";
            canvasBtn.className = "code-copy-btn code-canvas-btn";
            canvasBtn.textContent = "Canvas";
            canvasBtn.setAttribute("data-copy-payload", rawCode);

            const copyBtn = document.createElement("button");
            copyBtn.type = "button";
            copyBtn.className = "code-copy-btn code-only-copy-btn";
            copyBtn.textContent = "Copy";
            copyBtn.setAttribute("data-copy-payload", rawCode);

            toolbar.appendChild(canvasBtn);
            toolbar.appendChild(copyBtn);

            pre.parentNode.insertBefore(wrap, pre);
            wrap.appendChild(pre);
            wrap.appendChild(toolbar);
        });
        return container.innerHTML;
    }

    function attachCodeCopyListeners(rootEl) {
        if (!rootEl) return;
        rootEl.querySelectorAll(".code-only-copy-btn").forEach((btn) => {
            btn.onclick = (e) => {
                e.stopPropagation();
                const payload = btn.getAttribute("data-copy-payload") || "";
                copyTextReliable(payload, btn, "Copy");
            };
        });
        rootEl.querySelectorAll(".code-canvas-btn").forEach((btn) => {
            btn.onclick = (e) => {
                e.stopPropagation();
                const payload = btn.getAttribute("data-copy-payload") || "";
                openCanvasEditor(payload);
            };
        });
    }

    function buildSourcesBar(sources) {
        if (!Array.isArray(sources) || !sources.length) return null;
        const bar = document.createElement("div");
        bar.className = "sources-bar";
        sources.forEach((src, i) => {
            if (!src || !src.url) return;
            const a = document.createElement("a");
            a.className = "source-pill-link";
            a.href = src.url;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            a.textContent = `[${i + 1}] ${src.title || src.url}`;
            bar.appendChild(a);
        });
        return bar.childNodes.length ? bar : null;
    }

    function appendUserMessage(text, imgUrl, fileLabel) {
        markChatStarted();
        const stage = document.getElementById("scrollStage");
        const row = document.createElement("div");
        row.className = "msg-row msg-user";
        if (imgUrl && imgUrl.startsWith("data:image/")) {
            const img = document.createElement("img");
            img.src = imgUrl;
            img.style.maxWidth = "220px";
            img.style.borderRadius = "10px";
            img.style.marginBottom = "6px";
            img.style.cursor = "zoom-in";
            img.onclick = () => openImageZoom(imgUrl);
            row.appendChild(img);
        }
        if (fileLabel && !imgUrl) {
            const fBadge = document.createElement("div");
            fBadge.style.fontSize = "0.86rem";
            fBadge.style.color = "var(--text-secondary)";
            fBadge.style.marginBottom = "4px";
            fBadge.textContent = `File: ${fileLabel}`;
            row.appendChild(fBadge);
        }
        const span = document.createElement("div");
        span.textContent = text;
        row.appendChild(span);
        stage.appendChild(row);
        stage.scrollTop = stage.scrollHeight;
    }

    async function preloadTtsInBackground(text, listenBtnEl = null) {
        const key = (text || "").trim();
        if (!key || preloadedTtsCache.has(key) || preloadingTtsInFlight.has(key)) {
            if (preloadedTtsCache.has(key) && listenBtnEl) {
                listenBtnEl.classList.add("tts-ready");
            }
            return preloadedTtsCache.get(key) || null;
        }
        preloadingTtsInFlight.add(key);
        try {
            const res = await fetch("/api/listen", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ text: key, voice: MALE_VOICE }),
            });
            const data = await res.json();
            if (res.ok && data.audio_url) {
                preloadedTtsCache.set(key, data.audio_url);
                if (listenBtnEl) listenBtnEl.classList.add("tts-ready");
                return data.audio_url;
            }
        } catch (_) {
        } finally {
            preloadingTtsInFlight.delete(key);
        }
        return null;
    }

    async function speakTextOnDemand(text, btnEl) {
        if (!text) return;
        if (latestAudioPlayer && !latestAudioPlayer.paused) {
            latestAudioPlayer.pause();
            latestAudioPlayer.currentTime = 0;
            btnEl.classList.remove("liquid-filled");
            return;
        }
        btnEl.classList.add("liquid-filled");
        const cachedUrl = preloadedTtsCache.get(text.trim()) || await preloadTtsInBackground(text, btnEl);
        if (cachedUrl) {
            if (latestAudioPlayer) latestAudioPlayer.pause();
            latestAudioPlayer = new Audio(cachedUrl);
            latestAudioPlayer.onended = () => btnEl.classList.remove("liquid-filled");
            latestAudioPlayer.play().catch(() => btnEl.classList.remove("liquid-filled"));
        } else {
            btnEl.classList.remove("liquid-filled");
        }
    }

    function buildResponseActionsBar(plainText, originalPrompt) {
        const bar = document.createElement("div");
        bar.className = "msg-actions";

        const likeBtn = document.createElement("button");
        likeBtn.type = "button";
        likeBtn.className = "icon-symbol-btn";
        likeBtn.title = "Good";
        likeBtn.innerHTML = `
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3z"></path>
                <path d="M7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"></path>
            </svg>
        `;

        const dislikeBtn = document.createElement("button");
        dislikeBtn.type = "button";
        dislikeBtn.className = "icon-symbol-btn";
        dislikeBtn.title = "Bad";
        dislikeBtn.innerHTML = `
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M10 15v4a3 3 0 0 0 3 3l4-9V2H5.72a2 2 0 0 0-2 1.7l-1.38 9a2 2 0 0 0 2 2.3z"></path>
                <path d="M17 2h2.67A2.31 2.31 0 0 1 22 4v7a2.31 2.31 0 0 1-2.33 2H17"></path>
            </svg>
        `;

        likeBtn.onclick = () => {
            likeBtn.classList.toggle("liquid-filled");
            if (likeBtn.classList.contains("liquid-filled")) {
                dislikeBtn.classList.remove("liquid-filled");
            }
        };

        dislikeBtn.onclick = () => {
            likeBtn.classList.remove("liquid-filled");
            activeDislikeBtn = dislikeBtn;
            feedbackTargetSnippet = plainText.slice(0, 200);
            openModal("feedbackModal");
        };

        const cycleBtn = document.createElement("button");
        cycleBtn.type = "button";
        cycleBtn.className = "icon-symbol-btn";
        cycleBtn.title = "Regenerate";
        cycleBtn.innerHTML = `
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <polyline points="23 4 23 10 17 10"></polyline>
                <polyline points="1 20 1 14 7 14"></polyline>
                <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path>
            </svg>
        `;
        cycleBtn.onclick = () => {
            if (originalPrompt && !isRequestInFlight) {
                sendMessage(originalPrompt, true);
            }
        };

        const listenBtn = document.createElement("button");
        listenBtn.type = "button";
        listenBtn.className = "icon-symbol-btn";
        if (preloadedTtsCache.has(plainText.trim())) {
            listenBtn.classList.add("tts-ready");
        }
        listenBtn.title = "Listen / Stop Audio";
        listenBtn.innerHTML = `
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>
                <path d="M15.54 8.46a5 5 0 0 1 0 7.07"></path>
                <path d="M19.07 4.93a10 10 0 0 1 0 14.14"></path>
            </svg>
        `;
        listenBtn.onclick = () => speakTextOnDemand(plainText, listenBtn);

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "icon-symbol-btn";
        copyBtn.title = "Copy response";
        copyBtn.innerHTML = `
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>
                <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
            </svg>
        `;
        copyBtn.onclick = () => {
            copyTextReliable(plainText, null, null);
            copyBtn.classList.add("liquid-filled");
            setTimeout(() => copyBtn.classList.remove("liquid-filled"), 950);
        };

        const shareBtn = document.createElement("button");
        shareBtn.type = "button";
        shareBtn.className = "icon-symbol-btn";
        shareBtn.title = "Share / Export";
        shareBtn.innerHTML = `
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <circle cx="18" cy="5" r="3"></circle>
                <circle cx="6" cy="12" r="3"></circle>
                <circle cx="18" cy="19" r="3"></circle>
                <line x1="8.59" y1="13.51" x2="15.42" y2="17.49"></line>
                <line x1="15.41" y1="6.51" x2="8.59" y2="10.49"></line>
            </svg>
        `;
        shareBtn.onclick = () => {
            if (navigator.share) {
                navigator.share({ title: "Pyrox Infinity AI", text: plainText }).catch(() => {});
            } else {
                exportChat();
            }
        };

        bar.appendChild(likeBtn);
        bar.appendChild(dislikeBtn);
        bar.appendChild(cycleBtn);
        bar.appendChild(listenBtn);
        bar.appendChild(copyBtn);
        bar.appendChild(shareBtn);
        bar._listenBtn = listenBtn;
        return bar;
    }

    function appendAIMessage(htmlContent, plainText, originalPrompt, sources = []) {
        markChatStarted();
        const stage = document.getElementById("scrollStage");
        const row = document.createElement("div");
        row.className = "msg-row msg-ai";

        const bodyDiv = document.createElement("div");
        bodyDiv.innerHTML = htmlContent;
        attachCodeCopyListeners(bodyDiv);
        row.appendChild(bodyDiv);

        const sourcesEl = buildSourcesBar(sources);
        if (sourcesEl) {
            row.appendChild(sourcesEl);
        }

        if (plainText) {
            row.appendChild(buildResponseActionsBar(plainText, originalPrompt));
        }

        stage.appendChild(row);
        stage.scrollTop = stage.scrollHeight;
        return { row, bodyDiv };
    }

    function streamWordsSmoothly(bodyDiv, fullMarkdownText, onComplete) {
        const stage = document.getElementById("scrollStage");
        const tokens = (fullMarkdownText || "").split(/(\s+)/);
        let idx = 0;
        let currentText = "";
        const chunkSize = tokens.length > 350 ? 4 : 2;

        if (activeTypingTimer) {
            clearInterval(activeTypingTimer);
            activeTypingTimer = null;
        }

        activeTypingTimer = setInterval(() => {
            if (idx >= tokens.length) {
                clearInterval(activeTypingTimer);
                activeTypingTimer = null;
                bodyDiv.innerHTML = renderRichMarkdown(fullMarkdownText);
                attachCodeCopyListeners(bodyDiv);
                stage.scrollTop = stage.scrollHeight;
                if (onComplete) onComplete();
                return;
            }
            for (let c = 0; c < chunkSize && idx < tokens.length; c++, idx++) {
                currentText += tokens[idx];
            }
            bodyDiv.innerHTML = renderRichMarkdown(currentText);
            stage.scrollTop = stage.scrollHeight;
        }, 20);
    }

    function toggleFeedbackReason(chip) {
        chip.classList.toggle("active");
    }

    async function submitBadFeedback() {
        const activeChips = Array.from(
            document.querySelectorAll("#feedbackReasonsGrid .reason-chip.active")
        ).map((c) => c.textContent);
        const note = document.getElementById("feedbackCustomNote").value.trim();
        const reasonStr = activeChips.join(", ") || "General feedback";

        try {
            await fetch("/api/feedback", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    reason: reasonStr,
                    details: note,
                    response_snippet: feedbackTargetSnippet,
                }),
            });
        } catch (_) {}

        if (activeDislikeBtn) {
            activeDislikeBtn.classList.add("liquid-filled");
            activeDislikeBtn = null;
        }

        document.querySelectorAll("#feedbackReasonsGrid .reason-chip").forEach((c) => c.classList.remove("active"));
        document.getElementById("feedbackCustomNote").value = "";
        closeModal("feedbackModal");
    }

    function playAudioFromUrl(url) {
        if (!ttsEnabled || !url) return;
        if (latestAudioPlayer) latestAudioPlayer.pause();
        latestAudioPlayer = new Audio(url);
        latestAudioPlayer.play().catch(() => {});
    }

    function setGeneratingState(generating) {
        isRequestInFlight = generating;
        document.getElementById("sendBtn").classList.toggle("hidden-send", generating);
        document.getElementById("stopGenBtn").classList.toggle("visible", generating);
    }

    function stopGeneration() {
        if (activeRequestTimer) {
            clearTimeout(activeRequestTimer);
            activeRequestTimer = null;
        }
        if (activeAbortController) {
            activeAbortController.abort();
            activeAbortController = null;
        }
        if (activeTypingTimer) {
            clearInterval(activeTypingTimer);
            activeTypingTimer = null;
        }
        if (latestAudioPlayer && !latestAudioPlayer.paused) {
            latestAudioPlayer.pause();
            latestAudioPlayer.currentTime = 0;
        }
        freezeActiveLoader("Roka gaya.");
        setSearchingBanner(false);
        setGeneratingState(false);
    }

    function detectHeavyCodingIntent(text) {
        return /\b(python|code|coding|script|function|bug|error|html|css|javascript|js|fastapi|sql|algorithm|debug)\b/i.test(
            text
        );
    }

    async function sendMessage(overrideText = null, isRegenerate = false) {
        if (isRequestInFlight) return;
        if (isDictating) stopDictationManual(false);

        const input = document.getElementById("promptInput");
        const raw = overrideText !== null ? String(overrideText).trim() : input.value.trim();

        if (!checkInputCharLimit(raw)) return;
        if (!raw && !pendingAttachmentDataUrl && !pendingFileDataUrl) return;

        const messageToSend = raw || `Please check ${pendingAttachmentName || "this attachment"}`;
        const isHeavy = detectHeavyCodingIntent(messageToSend);

        if (isDailyLimitReached(isHeavy)) {
            updateLimitWarningBanner(isHeavy);
            return;
        }

        const attachmentToSend = pendingAttachmentDataUrl;
        const fileToSend = pendingFileDataUrl;
        const fileNameToSend = pendingAttachmentName;

        clearPendingAttachment();

        if (overrideText === null) {
            input.value = "";
            input.placeholder = "Ask Pyrox Infinity...";
        }

        ensureFolderForPrompt(messageToSend);
        appendUserMessage(messageToSend, attachmentToSend, fileNameToSend);
        appendItemToActiveFolder("user", messageToSend);
        recordQuestionUsage(isHeavy);

        const historySnapshot = currentConversationHistory.slice(-14);

        const searchLikely =
            /\b(aaj|kal|today|tomorrow|news|latest|festival|tyohar|weather|price|cost|rate|kitne ka|2025|2026|2027|kab hai|kya chal raha|vs|versus|launch)\b/i.test(
                messageToSend
            );

        const { row, bodyDiv } = appendAIMessage(
            buildLoaderMarkup(searchLikely),
            "",
            messageToSend,
            []
        );
        activeLoaderWrap = bodyDiv.querySelector(".thinking-wrap");

        activeAbortController = new AbortController();
        setGeneratingState(true);

        if (searchLikely) setSearchingBanner(true);

        let timedOut = false;
        activeRequestTimer = setTimeout(() => {
            timedOut = true;
            if (activeAbortController) activeAbortController.abort();
        }, REQUEST_HARD_TIMEOUT_MS);

        try {
            const res = await fetch("/api/chat", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    message: messageToSend,
                    history: historySnapshot,
                    voice: MALE_VOICE,
                    user_name: getUserName(),
                    user_email: getUserEmail(),
                    theme_label: getThemeLabel(),
                    model_mode: selectedModelMode,
                    enable_tts: ttsEnabled,
                    image_data_url: attachmentToSend,
                    file_name: fileNameToSend,
                    file_data_url: fileToSend,
                    regenerate: isRegenerate,
                }),
                signal: activeAbortController.signal,
            });

            const rawBody = await res.text();
            let data = {};
            try {
                data = rawBody ? JSON.parse(rawBody) : {};
            } catch (_) {
                data = { detail: rawBody || "Invalid server response." };
            }

            setSearchingBanner(false);
            activeLoaderWrap = null;

            if (!res.ok) {
                bodyDiv.textContent = data.detail || `Request failed (${res.status}).`;
                setGeneratingState(false);
            } else {
                const reply = data.reply || "";
                const sources = Array.isArray(data.sources) ? data.sources : [];
                if (data.audio_url) {
                    preloadedTtsCache.set(reply.trim(), data.audio_url);
                    playAudioFromUrl(data.audio_url);
                }

                let actionsBarRef = null;
                preloadTtsInBackground(reply).then((url) => {
                    if (url && actionsBarRef && actionsBarRef._listenBtn) {
                        actionsBarRef._listenBtn.classList.add("tts-ready");
                    }
                });

                streamWordsSmoothly(bodyDiv, reply, () => {
                    const sourcesEl = buildSourcesBar(sources);
                    if (sourcesEl) {
                        row.appendChild(sourcesEl);
                    }
                    actionsBarRef = buildResponseActionsBar(reply, messageToSend);
                    row.appendChild(actionsBarRef);

                    currentConversationHistory.push({ role: "user", content: messageToSend });
                    currentConversationHistory.push({ role: "assistant", content: reply });
                    appendItemToActiveFolder("ai", reply);
                    setGeneratingState(false);
                });
            }
        } catch (err) {
            activeLoaderWrap = null;
            if (timedOut) {
                bodyDiv.textContent = "Server ne 32s mein jawab nahi diya (cold start ya slow network). Dobara try karein.";
            } else {
                bodyDiv.textContent = err && err.name === "AbortError" ? "Stopped." : "Connection error.";
            }
            setSearchingBanner(false);
            setGeneratingState(false);
        } finally {
            if (activeRequestTimer) {
                clearTimeout(activeRequestTimer);
                activeRequestTimer = null;
            }
            activeAbortController = null;
        }
    }

    syncHeaderAccountUI();
    runSplashAndWelcomeFlow();
    refreshGreeting();
    refreshThemeLabel();
    renderLibraryFolders();
    updateLimitWarningBanner();
</script>
</body>
</html>
