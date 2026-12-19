import hashlib
import json
import os
import random
import sqlite3
import urllib.request
from fastapi import FastAPI
from pydantic import BaseModel

DB_PATH = os.getenv("DB_PATH", "mikiya_engine.db")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

app = FastAPI(title="Mikiya TV Dynamic Comment Engine")

conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.execute("""
CREATE TABLE IF NOT EXISTS post_contexts (
    post_id TEXT PRIMARY KEY,
    post_text TEXT NOT NULL,
    post_type TEXT DEFAULT 'general',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")
conn.execute("""
CREATE TABLE IF NOT EXISTS comment_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT UNIQUE NOT NULL,
    post_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    comment_id TEXT NOT NULL,
    intent TEXT NOT NULL,
    reply_text TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")
conn.commit()

REPLY_BANK = {
    "question": [
        "Tambaya mai kyau! Mun lura da abin da ka/kika rubuta a kan wannan post ɗin — za mu ɗora ƙarin bayani nan ba da daɗewa ba.",
        "Gaskiya ka/kin kawo batu mai muhimmanci; ga yadda abin yake a taƙaice.",
    ],
    "agreement_hype": [
        "Gaskiya ɗin nan! Kai ka/kin gane abin da muke nufi 🔥",
        "Haka ne fa! Mun gode da goyon baya da tsokaci 👏",
    ],
    "debate_disagree": [
        "Akwai banbancin ra'ayi a ciki — me ya sa ka/kika ga haka? 🤔",
        "Wannan ce fa fa'idar tattaunawa; mu ji ra'ayin sauran mutane.",
    ],
    "joke_banter": [
        "Kai! Wannan barkwancin ya yi zafi 😂",
        "Ku ji wannan mutumin fa 😅 ya kawo dariya a taron.",
    ],
}

class PostUpsert(BaseModel):
    post_id: str
    post_text: str
    post_type: str = "general"

class IncomingComment(BaseModel):
    post_id: str
    user_id: str
    comment_id: str
    comment_text: str
    post_text: str | None = None
    post_type: str | None = None

def dedupe_key(post_id: str, user_id: str) -> str:
    return hashlib.sha256(f"{post_id}:{user_id}".encode("utf-8")).hexdigest()

def classify_comment(comment_text: str) -> str:
    t = comment_text.lower()
    if "?" in t or any(w in t for w in ["yaya", "me ya sa", "wane", "ina", "how", "why", "what"]):
        return "question"
    if any(w in t for w in ["haha", "lol", "😂", "🤣", "barkwanci", "tsokana"]):
        return "joke_banter"
    if any(w in t for w in ["a'a", "ba haka", "karya", "disagree", "wrong", "ban yarda"]):
        return "debate_disagree"
    return "agreement_hype"

def classify_with_llm_or_fallback(post_text: str, comment_text: str) -> tuple[str, str | None]:
    if not OPENAI_API_KEY:
        return classify_comment(comment_text), None

    prompt = (
        "Kai mataimakin Mikiya TV ne. Karanta post da comment sannan ka fitar da JSON kawai: "
        '{"intent":"question|agreement_hype|debate_disagree|joke_banter","reply":"amsa a Hausa"}.\n'
        f"POST: {post_text}\nCOMMENT: {comment_text}"
    )
    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
    }
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            content = data["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            intent = parsed.get("intent", "agreement_hype")
            if intent not in REPLY_BANK:
                intent = "agreement_hype"
            return intent, parsed.get("reply")
    except Exception:
        return classify_comment(comment_text), None

@app.get("/health")
def health():
    return {"status": "ok", "engine": "mikiya-dynamic-comment-engine"}

@app.post("/posts/upsert")
def upsert_post(post: PostUpsert):
    conn.execute("""
        INSERT INTO post_contexts (post_id, post_text, post_type)
        VALUES (?, ?, ?)
        ON CONFLICT(post_id) DO UPDATE SET
            post_text = excluded.post_text,
            post_type = excluded.post_type,
            updated_at = CURRENT_TIMESTAMP
    """, (post.post_id, post.post_text, post.post_type))
    conn.commit()
    return {"status": "saved", "post_id": post.post_id}

@app.post("/simulate/comment")
def process_comment(event: IncomingComment):
    key = dedupe_key(event.post_id, event.user_id)
    cur = conn.cursor()
    cur.execute("SELECT reply_text, intent FROM comment_replies WHERE dedupe_key = ?", (key,))
    row = cur.fetchone()
    if row:
        return {"status": "skipped_duplicate", "reply": row[0], "intent": row[1]}

    if event.post_text:
        upsert_post(PostUpsert(
            post_id=event.post_id,
            post_text=event.post_text,
            post_type=event.post_type or "general",
        ))
    cur.execute("SELECT post_text, post_type FROM post_contexts WHERE post_id = ?", (event.post_id,))
    post_row = cur.fetchone()
    post_context = post_row[0] if post_row else ""

    intent, llm_reply = classify_with_llm_or_fallback(post_context, event.comment_text)
    reply = llm_reply.strip() if llm_reply else random.choice(REPLY_BANK[intent])

    cur.execute("""
        INSERT INTO comment_replies (dedupe_key, post_id, user_id, comment_id, intent, reply_text)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (key, event.post_id, event.user_id, event.comment_id, intent, reply))
    conn.commit()

    return {
        "status": "replied_once",
        "post_id": event.post_id,
        "has_post_context": bool(post_context),
        "intent": intent,
        "reply": reply,
    }
