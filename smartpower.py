import json
import os
import re
import urllib.parse
import urllib.request
from typing import Callable


SERPAPI_KEY = os.getenv("SERPAPI_API_KEY", "")

SEARCH_TRIGGER_RE = re.compile(
    r"\b(price|cost|pricing|rate|kitne ka|kitna|latest|news|today|aaj|current|2026|release|update|vs|versus|compare|ram|specs|model)\b",
    flags=re.IGNORECASE,
)


def needs_search(query: str) -> bool:
    """Return True if the prompt likely requires fresh or external web information."""
    return bool(SEARCH_TRIGGER_RE.search(query))


def build_search_query(user_prompt: str, llm_call: Callable[[str, str], str] | None = None) -> str:
    """Build a concise Google search query from the user's prompt."""
    cleaned = user_prompt.strip()
    if llm_call and len(cleaned.split()) > 6:
        rewriter_sys = (
            "Convert the user's message into ONE short, high-signal Google search query (max 8 words). "
            "Include 'India' or 'INR' if asking for Indian prices. Output ONLY the query, no quotes."
        )
        try:
            rewritten = llm_call(rewriter_sys, cleaned).strip().strip('"').strip("'")
            if rewritten:
                return rewritten
        except Exception:
            pass

    if re.search(r"\b(price|cost|pricing|kitne ka)\b", cleaned, flags=re.IGNORECASE) and "india" not in cleaned.lower():
        if not any(k in cleaned.lower() for k in ["fal.ai", "fal ai", "api", "dollar", "usd"]):
            return f"{cleaned} India price"
    return cleaned


def fetch_serpapi_context(search_query: str, max_results: int = 5) -> str:
    """Fetch concise search snippets and price hints from SerpAPI for India."""
    if not SERPAPI_KEY:
        return ""

    params = urllib.parse.urlencode({
        "q": search_query,
        "api_key": SERPAPI_KEY,
        "engine": "google",
        "gl": "in",
        "hl": "en",
        "num": max_results,
    })
    url = f"https://serpapi.com/search.json?{params}"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Pyrox-SearchEngine/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        lines: list[str] = []

        answer_box = data.get("answer_box", {})
        if isinstance(answer_box, dict):
            direct = answer_box.get("answer") or answer_box.get("snippet")
            if direct:
                lines.append(f"Direct: {direct}")

        kg = data.get("knowledge_graph", {})
        if isinstance(kg, dict):
            title = kg.get("title", "")
            desc = kg.get("description", "")
            if title or desc:
                lines.append(f"Overview ({title}): {desc}")

        for item in data.get("organic_results", [])[:max_results]:
            title = item.get("title", "").strip()
            snippet = item.get("snippet", "").strip()
            ext = item.get("rich_snippet", {}).get("top", {}).get("detected_extensions", {})
            price = ext.get("price", "")
            entry = f"- {title}"
            if price:
                entry += f" [{price}]"
            if snippet:
                entry += f": {snippet}"
            lines.append(entry)

        return "\n".join(lines[:6])
    except Exception as exc:
        print(f"SerpAPI error: {exc}")
        return ""


def answer_with_web_power(user_prompt: str, llm_call: Callable[[str, str], str]) -> dict:
    """Route general chats directly to the LLM and ground live queries with SerpAPI."""
    if not needs_search(user_prompt):
        sys_prompt = "You are Pyrox AI. Answer clearly, accurately, and concisely without unnecessary fluff."
        return {
            "searched": False,
            "query_used": None,
            "output": llm_call(sys_prompt, user_prompt).strip(),
        }

    search_q = build_search_query(user_prompt, llm_call=None)
    web_context = fetch_serpapi_context(search_q, max_results=5)

    if not web_context:
        sys_prompt = (
            "You are Pyrox AI. Live search data was unavailable. "
            "Do not invent exact current prices or breaking news; state clearly if live data is missing and give general guidance."
        )
        return {
            "searched": True,
            "query_used": search_q,
            "output": llm_call(sys_prompt, user_prompt).strip(),
        }

    grounded_sys = (
        "You are Pyrox AI with live web search results. "
        "Use ONLY the provided Search Results for prices, specs, dates, and current facts. "
        "If exact pricing or details are not in the results, say so clearly instead of guessing. "
        "Structure the answer cleanly with key facts and numbers first."
    )
    prompt_with_data = f"Search Query: {search_q}\n\nSearch Results:\n{web_context}\n\nUser Question: {user_prompt}"
    final_ans = llm_call(grounded_sys, prompt_with_data).strip()

    return {
        "searched": True,
        "query_used": search_q,
        "output": final_ans,
    }