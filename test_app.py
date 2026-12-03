from datetime import date
from fastapi.testclient import TestClient
import app

def test_month_end_clamping():
    assert app.monthly_date(2027, 2, 31) == date(2027, 2, 28)
    assert app.monthly_date(2028, 2, 31) == date(2028, 2, 29)

def test_next_due_date():
    assert app.next_due_date(5, date(2027, 3, 4)) == date(2027, 3, 5)
    assert app.next_due_date(5, date(2027, 3, 6)) == date(2027, 4, 5)

def test_next_monthly_date():
    assert app.next_monthly_date(31, date(2027, 1, 31)) == date(2027, 2, 28)
    assert app.next_monthly_date(5, date(2027, 12, 5)) == date(2028, 1, 5)

def test_crud_and_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DB_PATH", str(tmp_path / "test.db"))
    sent = []
    monkeypatch.setattr(app, "send_notification",
                        lambda channel, title, due: sent.append((channel, title, due)))
    with TestClient(app.app) as client:
        payload = {
            "user_id": "user-1",
            "title": "Cook salary",
            "category": "salary",
            "amount": 12000,
            "due_day": date.today().day,
            "channel": "push"
        }
        created = client.post("/reminders", json=payload)
        assert created.status_code == 201
        reminder_id = created.json()["id"]

        assert client.get("/reminders?user_id=user-1").status_code == 200
        assert client.get(f"/reminders/{reminder_id}?user_id=other").status_code == 404
        assert client.patch(f"/reminders/{reminder_id}?user_id=user-1",
                            json={"due_day": 32}).status_code == 422
        assert client.patch(f"/reminders/{reminder_id}?user_id=user-1",
                            json={"title": "Updated salary"}).status_code == 200

        # Force the reminder to be due today for a deterministic dispatch test.
        with app.connect() as conn:
            conn.execute("UPDATE reminders SET next_due_date=? WHERE id=?",
                         (date.today().isoformat(), reminder_id))
            conn.commit()

        first = client.post("/internal/dispatch-due")
        second = client.post("/internal/dispatch-due")
        assert first.json()["sent"] == 1
        assert second.json()["sent"] == 0
        assert len(sent) == 1
        assert len(client.get("/notifications?user_id=user-1").json()) == 1

        assert client.delete(f"/reminders/{reminder_id}?user_id=user-1").status_code == 204
        assert client.get(f"/reminders/{reminder_id}?user_id=user-1").status_code == 404
