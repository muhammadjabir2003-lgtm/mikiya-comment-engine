import asyncio
from collections import deque
import hashlib
import json
import os
import random
import sqlite3
import urllib.request
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
import httpx

DB_PATH = os.getenv("DB_PATH", "mikiya_engine.db")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "mikiya_verify_token")
META_PAGE_ACCESS_TOKEN = os.getenv("META_PAGE_ACCESS_TOKEN", "")
FB_PAGE_ID = os.getenv("FB_PAGE_ID", "")
ENGINE_BASE_URL = os.getenv(
    "ENGINE_BASE_URL", "http://127.0.0.1:10000"
)
DELAY_SECONDS = 5

app = FastAPI(title="Mikiya TV Dynamic Comment Engine")

conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.execute(
    """
    CREATE TABLE IF NOT EXISTS post_contexts (
        post_id TEXT PRIMARY KEY,
        post_text TEXT NOT NULL,
        post_type TEXT DEFAULT 'general'
    )
    """
)
conn.execute(
    """
    CREATE TABLE IF NOT EXISTS seen_comments (
        comment_id TEXT PRIMARY KEY,
        post_id TEXT,
        user_id TEXT,
        reply TEXT
    )
    """
)
conn.commit()

comment_queue: deque[dict] = deque()
worker_task: asyncio.Task | None = None


class PostContext(BaseModel):
    post_id: str
    post_text: str
    post_type: str = "general"


class CommentSimulation(BaseModel):
    post_id: str
    user_id: str
    comment_id: str
    comment_text: str
    post_text: str = "Shirin Mikiya TV"
    post_type: str = "video"


def build_hausa_reply(comment_text: str, post_text: str) -> str:
    text = comment_text.strip()
    if OPENAI_API_KEY:
        try:
            req_body = json.dumps(
                {
                    "model": "gpt-4o-mini",
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "Kai mataimakin shafin Mikiya TV ne. "
                                "Amsa comments cikin Hausa mai ladabi, gajere, "
                                "kuma mai jan hankali."
                            ),
                        },
                        {
                            "role": "user",
                            "content": f"Post: {post_text}\nComment: {text}",
                        },
                    ],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                "https://api.openai.com/v1/chat/completions",
                data=req_body,
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                content = data["choices"][0]["message"]["content"].strip()
                if content:
                    return content
        except Exception as exc:
            print(f"OpenAI fallback: {exc}")

    fallbacks = [
        "Mun gode sosai da tsokacinka! Ci gaba da bibiyar Mikiya TV.",
        "Madalla! Ra'ayinka yana da muhimmanci a gare mu.",
        "Na gode da wannan sharhi, Allah ya saka da alheri.",
    ]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    idx = int(digest[:2], 16) % len(fallbacks)
    return fallbacks[idx] + (" " if random.random() < 0.0 else "")


@app.get("/health")
def health():
    return {"status": "ok", "queue_size": len(comment_queue)}


@app.post("/posts/upsert")
def upsert_post(ctx: PostContext):
    conn.execute(
        """
        INSERT INTO post_contexts (post_id, post_text, post_type)
        VALUES (?, ?, ?)
        ON CONFLICT(post_id) DO UPDATE SET
            post_text = excluded.post_text,
            post_type = excluded.post_type
        """,
        (ctx.post_id, ctx.post_text, ctx.post_type),
    )
    conn.commit()
    return {"status": "saved", "post_id": ctx.post_id}


@app.post("/simulate/comment")
def simulate_comment(item: CommentSimulation):
    row = conn.execute(
        "SELECT reply FROM seen_comments WHERE comment_id = ?",
        (item.comment_id,),
    ).fetchone()
    if row:
        return {"status": "skipped_duplicate", "reply": row[0]}

    ctx_row = conn.execute(
        "SELECT post_text FROM post_contexts WHERE post_id = ?",
        (item.post_id,),
    ).fetchone()
    post_text = ctx_row[0] if ctx_row else item.post_text

    reply = build_hausa_reply(item.comment_text, post_text)
    conn.execute(
        """
        INSERT INTO seen_comments (comment_id, post_id, user_id, reply)
        VALUES (?, ?, ?, ?)
        """,
        (item.comment_id, item.post_id, item.user_id, reply),
    )
    conn.commit()
    return {"status": "replied", "reply": reply}


async def post_reply_to_facebook(comment_id: str, message: str) -> None:
    if not PAGE_ACCESS_TOKEN:
        return
    url = f"https://graph.facebook.com/v21.0/{comment_id}/comments"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url,
            params={"access_token": PAGE_ACCESS_TOKEN},
            json={"message": message},
        )
        resp.raise_for_status()


async def queue_worker() -> None:
    while True:
        if not comment_queue:
            await asyncio.sleep(1)
            continue

        item = comment_queue.popleft()
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    f"{ENGINE_BASE_URL}/simulate/comment",
                    json=item["payload"],
                )
                resp.raise_for_status()
                data = resp.json()

            if data.get("status") != "skipped_duplicate" and data.get("reply"):
                await post_reply_to_facebook(item["comment_id"], data["reply"])
        except Exception as exc:
            print(f"Worker error for {item.get('comment_id')}: {exc}")
        finally:
            await asyncio.sleep(DELAY_SECONDS)


@app.on_event("startup")
async def startup_event() -> None:
    global worker_task
    if worker_task is None:
        worker_task = asyncio.create_task(queue_worker())


@app.get("/webhook/meta")
async def verify_webhook(
    hub_mode: str = Query(alias="hub.mode", default=""),
    hub_verify_token: str = Query(alias="hub.verify_token", default=""),
    hub_challenge: str = Query(alias="hub.challenge", default=""),
):
    if hub_mode == "subscribe" and hub_verify_token == VERIFY_TOKEN:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook/meta")
async def receive_webhook(request: Request):
    body = await request.json()
    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            comment_id = value.get("comment_id")
            message = value.get("message")
            post_id = value.get("post_id", "mikiya_post_01")
            from_data = value.get("from", {})
            user_id = from_data.get("id", "unknown_user")

            if not comment_id or not message or user_id == FB_PAGE_ID:
                continue

            comment_queue.append(
                {
                    "comment_id": comment_id,
                    "payload": {
                        "post_id": post_id,
                        "user_id": user_id,
                        "comment_id": comment_id,
                        "comment_text": message,
                        "post_text": "Shirin Mikiya TV",
                        "post_type": "video",
                    },
                }
            )
    return {"status": "queued", "queue_size": len(comment_queue)}
