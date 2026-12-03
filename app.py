from datetime import date, datetime, timezone
from calendar import monthrange
import sqlite3
from contextlib import asynccontextmanager, closing
from typing import Optional, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

DB_PATH = "reminders.db"

def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def init_db():
    with closing(connect()) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            title TEXT NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('salary','bill')),
            amount REAL CHECK(amount IS NULL OR amount >= 0),
            due_day INTEGER NOT NULL CHECK(due_day BETWEEN 1 AND 31),
            channel TEXT NOT NULL CHECK(channel IN ('email','push')),
            active INTEGER NOT NULL DEFAULT 1,
            next_due_date TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_due_reminders
            ON reminders(active, next_due_date);
        CREATE INDEX IF NOT EXISTS idx_user_reminders
            ON reminders(user_id, id);
        CREATE TABLE IF NOT EXISTS notification_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reminder_id INTEGER NOT NULL REFERENCES reminders(id) ON DELETE CASCADE,
            due_date TEXT NOT NULL,
            status TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            UNIQUE(reminder_id, due_date)
        );
        """)
        conn.commit()

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield

app = FastAPI(title="Monthly Reminder API", version="1.0.0", lifespan=lifespan)

def monthly_date(year: int, month: int, day: int) -> date:
    """Return the requested day, clamped to the month's last calendar day."""
    return date(year, month, min(day, monthrange(year, month)[1]))

def next_monthly_date(due_day: int, current: date) -> date:
    year, month = current.year, current.month + 1
    if month == 13:
        year, month = year + 1, 1
    return monthly_date(year, month, due_day)

def next_due_date(due_day: int, today: date) -> date:
    candidate = monthly_date(today.year, today.month, due_day)
    if candidate < today:
        candidate = next_monthly_date(due_day, today)
    return candidate

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

class ReminderIn(BaseModel):
    user_id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=100)
    category: Literal["salary", "bill"]
    amount: Optional[float] = Field(default=None, ge=0)
    due_day: int = Field(ge=1, le=31)
    channel: Literal["email", "push"] = "push"

class ReminderPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=100)
    amount: Optional[float] = Field(default=None, ge=0)
    due_day: Optional[int] = Field(default=None, ge=1, le=31)
    channel: Optional[Literal["email", "push"]] = None
    active: Optional[bool] = None

@app.get("/health")
def health():
    return {"status": "ok"}

@app.post("/reminders", status_code=201)
def create_reminder(data: ReminderIn):
    today = date.today()
    due = next_due_date(data.due_day, today)
    with closing(connect()) as conn:
        cur = conn.execute("""
            INSERT INTO reminders
            (user_id,title,category,amount,due_day,channel,active,next_due_date,created_at)
            VALUES (?,?,?,?,?,?,1,?,?)
        """, (data.user_id, data.title, data.category, data.amount, data.due_day,
              data.channel, due.isoformat(), utc_now()))
        conn.commit()
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)

@app.get("/reminders")
def list_reminders(user_id: str, limit: int = Query(50, ge=1, le=100),
                   offset: int = Query(0, ge=0)):
    with closing(connect()) as conn:
        rows = conn.execute("""
            SELECT * FROM reminders WHERE user_id=?
            ORDER BY next_due_date LIMIT ? OFFSET ?
        """, (user_id, limit, offset)).fetchall()
        return [dict(row) for row in rows]

@app.get("/reminders/{reminder_id}")
def get_reminder(reminder_id: int, user_id: str):
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id=? AND user_id=?",
                           (reminder_id, user_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Reminder not found")
        return dict(row)

@app.patch("/reminders/{reminder_id}")
def update_reminder(reminder_id: int, user_id: str, data: ReminderPatch):
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "No update fields supplied")
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id=? AND user_id=?",
                           (reminder_id, user_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Reminder not found")
        if "active" in changes:
            changes["active"] = int(changes["active"])
        if "due_day" in changes:
            changes["next_due_date"] = next_due_date(changes["due_day"], date.today()).isoformat()
        columns = ", ".join(f"{key}=?" for key in changes)
        conn.execute(f"UPDATE reminders SET {columns} WHERE id=? AND user_id=?",
                     (*changes.values(), reminder_id, user_id))
        conn.commit()
        return dict(conn.execute("SELECT * FROM reminders WHERE id=?",
                                 (reminder_id,)).fetchone())

@app.delete("/reminders/{reminder_id}", status_code=204)
def delete_reminder(reminder_id: int, user_id: str):
    with closing(connect()) as conn:
        cur = conn.execute("DELETE FROM reminders WHERE id=? AND user_id=?",
                           (reminder_id, user_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "Reminder not found")
        conn.commit()

def send_notification(channel: str, title: str, due: str):
    # Demo adapter: replace with an email/push provider in production.
    print(f"[SIMULATED {channel.upper()}] {title} is due on {due}")

def dispatch_due(today: Optional[date] = None):
    """Process due reminders. The unique key makes repeat runs safe."""
    today = today or date.today()
    sent = 0
    with closing(connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""
            SELECT * FROM reminders
            WHERE active=1 AND next_due_date<=?
            ORDER BY next_due_date LIMIT 500
        """, (today.isoformat(),)).fetchall()

        for row in rows:
            due = row["next_due_date"]
            key = f"{row['id']}:{due}"
            cur = conn.execute("""
                INSERT OR IGNORE INTO notification_logs
                (reminder_id,due_date,status,idempotency_key,created_at)
                VALUES (?,?, 'sent', ?, ?)
            """, (row["id"], due, key, utc_now()))
            if cur.rowcount == 1:
                send_notification(row["channel"], row["title"], due)
                following = next_monthly_date(row["due_day"], date.fromisoformat(due))
                conn.execute("UPDATE reminders SET next_due_date=? WHERE id=?",
                             (following.isoformat(), row["id"]))
                sent += 1
        conn.commit()
    return {"sent": sent, "checked": len(rows)}

@app.post("/internal/dispatch-due")
def dispatch_endpoint():
    return dispatch_due()

@app.get("/notifications")
def notification_history(user_id: str):
    with closing(connect()) as conn:
        rows = conn.execute("""
            SELECT n.* FROM notification_logs n
            JOIN reminders r ON r.id=n.reminder_id
            WHERE r.user_id=? ORDER BY n.created_at DESC
        """, (user_id,)).fetchall()
        return [dict(row) for row in rows]
