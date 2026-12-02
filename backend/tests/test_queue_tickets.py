from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import sqlite3

import pytest
from fastapi import HTTPException

from app import main


def _ticket_database(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE queue_requests (
            id INTEGER PRIMARY KEY,
            production_points INTEGER NOT NULL,
            minutes_per_pp INTEGER NOT NULL DEFAULT 10,
            status TEXT NOT NULL,
            designer_email TEXT,
            scheduled_date TEXT,
            scheduled_start_minutes INTEGER,
            post_account TEXT,
            post_shortcode TEXT,
            updated_at TEXT,
            cancellation_reason TEXT
        );
        CREATE TABLE queue_schedule_drafts (
            request_id INTEGER PRIMARY KEY,
            coordinator_email TEXT,
            designer_email TEXT,
            scheduled_date TEXT,
            scheduled_start_minutes INTEGER,
            recommended_accounts TEXT,
            production_points INTEGER,
            minutes_per_pp INTEGER,
            updated_at TEXT
        );
        CREATE TABLE queue_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_type TEXT NOT NULL,
            requester_email TEXT NOT NULL,
            request_id INTEGER,
            status TEXT NOT NULL,
            block_category TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            scheduled_date TEXT,
            scheduled_start_minutes INTEGER,
            duration_minutes INTEGER,
            requested_production_points INTEGER,
            requested_accounts TEXT NOT NULL DEFAULT '[]',
            reason TEXT NOT NULL DEFAULT '',
            reviewer_email TEXT,
            review_note TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE queue_designer_accounts (
            designer_email TEXT NOT NULL,
            account_handle TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(designer_email, account_handle)
        );
        CREATE TABLE accounts (handle TEXT PRIMARY KEY, group_name TEXT, is_active INTEGER);
        """
    )
    conn.commit()
    conn.close()


def _isolate(monkeypatch, database, *, coordinator=False):
    @contextmanager
    def isolated_connect():
        value = sqlite3.connect(database)
        value.row_factory = sqlite3.Row
        try:
            yield value
            value.commit()
        finally:
            value.close()

    monkeypatch.setattr(main, "connect", isolated_connect)
    monkeypatch.setattr(
        main,
        "_queue_v2_access",
        lambda request, coordinator=False: (
            "vc@example.com" if coordinator else "pd@example.com",
            bool(coordinator),
            ["vc", "pd"] if coordinator else ["pd"],
        ),
    )
    monkeypatch.setattr(main, "_queue_v2_publish", lambda *args, **kwargs: 1)
    monkeypatch.setattr(main, "_queue_v2_log", lambda *args, **kwargs: None)
    return isolated_connect


def test_personal_time_ticket_is_live_then_approved(monkeypatch, tmp_path):
    database = tmp_path / "time-ticket.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)

    created = main.dashboard_queue_v2_create_time_block(
        request=None,
        category="meeting",
        scheduled_date="2026-09-01",
        scheduled_start_minutes=600,
        duration_minutes=30,
        title="Client sync",
        note="Weekly review",
    )
    assert created["ticket"]["status"] == "pending"
    assert created["ticket"]["durationMinutes"] == 30

    ticket_id = created["ticket"]["id"]
    reviewed = main.dashboard_queue_v2_review_ticket(
        ticket_id=ticket_id,
        request=None,
        action="approve",
        review_note=None,
    )
    assert reviewed["ticket"]["status"] == "approved"
    assert reviewed["ticket"]["reviewerEmail"] == "vc@example.com"

    # Approval locks the calendar hold for everyone else, not its owner. A
    # PD must be able to drag it later or resize it without reopening a ticket.
    updated = main.dashboard_queue_v2_update_time_block(
        ticket_id=ticket_id,
        request=None,
        scheduled_start_minutes=660,
        duration_minutes=50,
    )
    assert updated["ticket"]["status"] == "approved"
    assert updated["ticket"]["scheduledStartMinutes"] == 660
    assert updated["ticket"]["durationMinutes"] == 50

    with connect() as conn:
        saved = conn.execute("SELECT status, scheduled_start_minutes, duration_minutes FROM queue_tickets WHERE id = ?", (ticket_id,)).fetchone()
        assert saved["status"] == "approved"
        assert saved["scheduled_start_minutes"] == 660
        assert saved["duration_minutes"] == 50


def test_personal_time_cannot_overlap_queue_work(monkeypatch, tmp_path):
    database = tmp_path / "time-conflict.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    with connect() as conn:
        conn.execute(
            "INSERT INTO queue_requests VALUES (1, 3, 10, 'scheduled', 'pd@example.com', '2026-09-01', 600, 'chatgptricks', 'POST1', '', '')"
        )

    with pytest.raises(HTTPException) as error:
        main.dashboard_queue_v2_create_time_block(
            request=None,
            category="break",
            scheduled_date="2026-09-01",
            scheduled_start_minutes=620,
            duration_minutes=20,
            title=None,
            note=None,
        )
    assert error.value.status_code == 409


def test_personal_time_blocks_can_touch_without_reserving_a_buffer(monkeypatch, tmp_path):
    database = tmp_path / "adjacent-personal-time.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    with connect() as conn:
        conn.execute(
            """INSERT INTO queue_tickets
               (ticket_type, requester_email, status, block_category, title,
                scheduled_date, scheduled_start_minutes, duration_minutes,
                created_at, updated_at)
               VALUES ('time_block', 'pd@example.com', 'approved', 'meeting',
                       'First block', '2026-09-01', 720, 30, 'now', 'now')"""
        )

    created = main.dashboard_queue_v2_create_time_block(
        request=None,
        category="focus",
        scheduled_date="2026-09-01",
        scheduled_start_minutes=750,
        duration_minutes=30,
        title=None,
        note=None,
    )

    assert created["ticket"]["scheduledStartMinutes"] == 750


def test_post_can_start_when_personal_time_ends(monkeypatch, tmp_path):
    database = tmp_path / "post-after-personal-time.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    with connect() as conn:
        conn.execute(
            "INSERT INTO queue_requests VALUES (1, 3, 10, 'scheduled', 'pd@example.com', '2026-09-01', 750, 'chatgptricks', 'POST1', '', '')"
        )
        conn.execute(
            """INSERT INTO queue_tickets
               (ticket_type, requester_email, status, block_category, title,
                scheduled_date, scheduled_start_minutes, duration_minutes,
                created_at, updated_at)
               VALUES ('time_block', 'pd@example.com', 'approved', 'meeting',
                       'Manual block', '2026-09-01', 720, 30, 'now', 'now')"""
        )
        moved = main._queue_v2_reflow_scheduled(conn, "pd@example.com", "vc@example.com")
        scheduled = conn.execute(
            "SELECT scheduled_start_minutes FROM queue_requests WHERE id = 1"
        ).fetchone()["scheduled_start_minutes"]

    assert moved == 0
    assert scheduled == 750


def test_non_personal_time_block_tickets_never_reserve_or_break_scheduler_capacity(monkeypatch, tmp_path):
    database = tmp_path / "non-personal-tickets.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    with connect() as conn:
        conn.execute(
            "INSERT INTO queue_requests VALUES (1, 3, 10, 'scheduled', 'pd@example.com', '2026-09-01', 600, 'chatgptricks', 'POST1', '', '')"
        )
        conn.executemany(
            """INSERT INTO queue_tickets
               (ticket_type, requester_email, status, block_category, scheduled_date,
                scheduled_start_minutes, duration_minutes, created_at, updated_at)
               VALUES (?, 'pd@example.com', ?, ?, ?, ?, ?, 'now', 'now')""",
            [
                ("time_block", "pending", "account_request", None, None, None),
                ("time_block", "approved", "post_suggestion", None, None, None),
                ("time_block", "pending", "move", "2026-09-01", 600, 0),
                ("time_block", "approved", "meeting", "2026-09-01", 720, 30),
            ],
        )

    with connect() as conn:
        occupied = main._queue_v2_time_occupied(conn, "pd@example.com", "2026-09-01")
        moved = main._queue_v2_reflow_scheduled(conn, "pd@example.com", "vc@example.com")
        scheduled = conn.execute(
            "SELECT scheduled_start_minutes FROM queue_requests WHERE id = 1"
        ).fetchone()["scheduled_start_minutes"]

    assert occupied == [
        {"date": "2026-09-01", "start": 600, "duration": 30},
        {"date": "2026-09-01", "start": 720, "duration": 30, "buffer_minutes": 0},
    ]
    assert moved == 0
    assert scheduled == 600


def test_early_completion_compacts_following_jobs_with_buffer(monkeypatch, tmp_path):
    database = tmp_path / "early-completion.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "_queue_v2_log", lambda *args, **kwargs: None)
    with connect() as conn:
        conn.executescript("""
            ALTER TABLE queue_requests ADD COLUMN actual_started_at TEXT;
            ALTER TABLE queue_requests ADD COLUMN completed_at TEXT;
        """)
        conn.executemany(
            """INSERT INTO queue_requests
               (id, production_points, minutes_per_pp, status, designer_email,
                scheduled_date, scheduled_start_minutes, updated_at,
                actual_started_at, completed_at)
               VALUES (?, ?, 10, ?, 'pd@example.com', '2026-09-01', ?, '', ?, ?)""",
            [
                (1, 3, "completed", 600, "2026-09-01T10:00:00+00:00", "2026-09-01T10:20:00+00:00"),
                (2, 3, "scheduled", 640, None, None),
                (3, 2, "scheduled", 680, None, None),
            ],
        )
        moved = main._queue_v2_compact_after_completion(conn, "pd@example.com", 1, "vc@example.com")
        starts = [row["scheduled_start_minutes"] for row in conn.execute(
            "SELECT id, scheduled_start_minutes FROM queue_requests ORDER BY id"
        ).fetchall()]
    assert moved == 2
    # 20 minutes actual + the normal 10-minute handoff, then each following
    # job occupies its own planned duration plus the same buffer.
    assert starts == [600, 630, 670]


def test_completing_and_closing_preserve_scheduled_placements(monkeypatch, tmp_path):
    database = tmp_path / "completion-without-compaction.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "utc_now", lambda: "2026-09-01T10:20:00+00:00")
    with connect() as conn:
        conn.executescript("""
            ALTER TABLE queue_requests ADD COLUMN actual_started_at TEXT;
            ALTER TABLE queue_requests ADD COLUMN completed_at TEXT;
            ALTER TABLE queue_requests ADD COLUMN closed_at TEXT;
            ALTER TABLE queue_requests ADD COLUMN final_permalink TEXT;
            ALTER TABLE queue_requests ADD COLUMN final_permalinks TEXT;
        """)
        conn.executemany(
            """INSERT INTO queue_requests
               (id, production_points, status, designer_email, scheduled_date,
                scheduled_start_minutes, actual_started_at)
               VALUES (?, 3, ?, 'pd@example.com', ?, ?, ?)""",
            [
                (1, "in_progress", "2026-09-01", 600, "2026-09-01T10:00:00+00:00"),
                (2, "scheduled", "2026-09-01", 640, None),
                (3, "scheduled", "2026-09-02", 600, None),
                (4, "scheduled", "2026-09-02", 640, None),
            ],
        )

    completed = main.dashboard_queue_v2_complete(1, request=None)
    closed = main.dashboard_queue_v2_close(1, request=None, final_permalink="https://www.instagram.com/p/completed/")

    with connect() as conn:
        rows = conn.execute(
            "SELECT id, status, scheduled_date, scheduled_start_minutes FROM queue_requests ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        (1, "closed", "2026-09-01", 600),
        (2, "scheduled", "2026-09-01", 640),
        (3, "scheduled", "2026-09-02", 600),
        (4, "scheduled", "2026-09-02", 640),
    ]
    assert completed == {"ok": True, "reflowed": 0}
    assert closed == {"ok": True}


def test_pp_revision_and_cancellation_ticket_actions(monkeypatch, tmp_path):
    database = tmp_path / "request-tickets.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "_queue_v2_reflow_scheduled", lambda *args, **kwargs: 0)
    with connect() as conn:
        conn.execute(
            "INSERT INTO queue_requests VALUES (1, 3, 10, 'scheduled', 'pd@example.com', '2026-09-01', 600, 'chatgptricks', 'POST1', '', '')"
        )

    pp = main.dashboard_queue_v2_request_pp_revision(
        request=None,
        request_id=1,
        production_points=5,
        reason="More source material",
    )
    main.dashboard_queue_v2_review_ticket(
        ticket_id=pp["ticket"]["id"], request=None, action="approve", review_note=None,
    )
    with connect() as conn:
        assert conn.execute("SELECT production_points FROM queue_requests WHERE id = 1").fetchone()["production_points"] == 5

    cancellation = main.dashboard_queue_v2_request_cancellation(
        request=None,
        request_id=1,
        reason="Post no longer needed",
    )
    main.dashboard_queue_v2_review_ticket(
        ticket_id=cancellation["ticket"]["id"], request=None, action="approve", review_note=None,
    )
    with connect() as conn:
        row = conn.execute("SELECT status, cancellation_reason FROM queue_requests WHERE id = 1").fetchone()
        assert row["status"] == "cancelled"
        assert row["cancellation_reason"] == "Post no longer needed"


def test_approved_pp_revision_reflows_following_work_with_buffer(monkeypatch, tmp_path):
    database = tmp_path / "pp-reflow.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "_queue_v2_slack_log", lambda **kwargs: True)
    with connect() as conn:
        conn.execute(
            "INSERT INTO queue_requests VALUES (1, 3, 10, 'in_progress', 'pd@example.com', '2026-09-01', 600, 'chatgptricks', 'POST1', '', '')"
        )
        conn.execute(
            "INSERT INTO queue_requests VALUES (2, 3, 10, 'scheduled', 'pd@example.com', '2026-09-01', 640, 'chatgptricks', 'POST2', '', '')"
        )

    pp = main.dashboard_queue_v2_request_pp_revision(
        request=None,
        request_id=1,
        production_points=6,
        reason="The current work expanded.",
    )
    main.dashboard_queue_v2_review_ticket(
        ticket_id=pp["ticket"]["id"], request=None, action="approve", review_note=None,
    )

    with connect() as conn:
        current = conn.execute("SELECT production_points FROM queue_requests WHERE id = 1").fetchone()
        following = conn.execute("SELECT scheduled_start_minutes FROM queue_requests WHERE id = 2").fetchone()
        assert current["production_points"] == 6
        assert following["scheduled_start_minutes"] == 670


def test_trainee_can_send_canva_design_and_vc_can_approve(monkeypatch, tmp_path):
    database = tmp_path / "trainee-review.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "_queue_v2_slack_log", lambda **kwargs: True)
    monkeypatch.setattr(
        main,
        "_queue_v2_access",
        lambda request, coordinator=False: (
            "vc@example.com" if coordinator else "trainee@example.com",
            bool(coordinator),
            ["vc", "pd"] if coordinator else ["trainee", "pd"],
        ),
    )
    with connect() as conn:
        conn.execute(
            "INSERT INTO queue_requests VALUES (1, 3, 16, 'completed', 'trainee@example.com', '2026-09-01', 600, 'chatgptricks', 'POST1', '', '')"
        )

    created = main.dashboard_queue_v2_request_trainee_review(
        request=None,
        request_id=1,
        canva_link="https://www.canva.com/design/ABC123/edit",
    )
    assert created["ticket"]["type"] == "trainee_review"
    assert created["ticket"]["status"] == "pending"
    assert created["ticket"]["reason"] == "https://www.canva.com/design/ABC123/edit"

    reviewed = main.dashboard_queue_v2_review_ticket(
        ticket_id=created["ticket"]["id"],
        request=None,
        action="approve",
        review_note=None,
    )
    assert reviewed["ticket"]["status"] == "approved"
    assert reviewed["ticket"]["reviewerEmail"] == "vc@example.com"


def test_account_access_ticket_assigns_active_sentient_accounts(monkeypatch, tmp_path):
    database = tmp_path / "account-access.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "list_accounts", lambda active_only=True: [
        {"handle": "chatgptricks", "group": "sentient"},
        {"handle": "competitor", "group": "competitors"},
    ])
    with connect() as conn:
        conn.execute("INSERT INTO accounts VALUES ('chatgptricks', 'sentient', 1)")

    created = main.dashboard_queue_v2_request_account_access(
        request=None,
        accounts='["@chatgptricks", "@notaddedyet"]',
        reason="I manage both.",
    )
    assert created["ticket"]["type"] == "account_access"
    assert created["ticket"]["requestedAccounts"] == ["chatgptricks", "notaddedyet"]

    reviewed = main.dashboard_queue_v2_review_ticket(
        ticket_id=created["ticket"]["id"], request=None, action="approve", review_note=None,
    )
    assert reviewed["ticket"]["status"] == "approved"
    with connect() as conn:
        assigned = conn.execute(
            "SELECT account_handle FROM queue_designer_accounts WHERE designer_email = 'pd@example.com'"
        ).fetchall()
    assert [row["account_handle"] for row in assigned] == ["chatgptricks"]


def test_legacy_post_suggestion_cannot_approve_without_an_account(monkeypatch, tmp_path):
    database = tmp_path / "post-suggestion.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "_queue_v2_slack_log", lambda **kwargs: True)
    with connect() as conn:
        cursor = conn.execute(
            """INSERT INTO queue_tickets
               (ticket_type, requester_email, status, block_category, title, reason, created_at, updated_at)
               VALUES ('time_block', 'pd@example.com', 'pending', 'post_suggestion',
                       'https://www.instagram.com/reel/CODEX123/', 'Strong hook', '', '')"""
        )
        ticket_id = cursor.lastrowid
    with pytest.raises(HTTPException) as approval_error:
        main.dashboard_queue_v2_review_ticket(
            ticket_id=ticket_id, request=None, action="approve", review_note=None,
        )
    assert approval_error.value.status_code == 409
    assert "Choose an account" in approval_error.value.detail
    with connect() as conn:
        assert conn.execute("SELECT status FROM queue_tickets WHERE id = ?", (ticket_id,)).fetchone()[0] == "pending"
    reviewed = main.dashboard_queue_v2_review_ticket(ticket_id=ticket_id, request=None, action="reject", review_note=None)
    assert reviewed["ticket"]["status"] == "rejected"
    assert reviewed["request"] is None
    # An old frontend must ask for an account instead of silently creating
    # an unassigned request in the new workflow.
    with pytest.raises(HTTPException) as error:
        main.dashboard_queue_v2_create_post_suggestion(
            request=None, source_url="https://example.com/post", reason="Useful source.",
        )
    assert error.value.status_code == 400


def test_explicit_user_pp_duration_overrides_role_default():
    assert main._queue_v2_minutes_per_pp_for_user({"operating_roles": "[\"pd\", \"trainee\"]", "minutes_per_pp": 22}) == 22
    assert main._queue_v2_minutes_per_pp_for_user({"operating_roles": "[\"pd\", \"trainee\"]"}) == main.QUEUE_V2_TRAINEE_MINUTES_PER_PP


def test_queue_retention_removes_old_non_request_tickets(monkeypatch, tmp_path):
    database = tmp_path / "ticket-retention.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    with connect() as conn:
        conn.execute(
            """INSERT INTO queue_tickets
               (ticket_type, requester_email, status, block_category, title, reason, created_at, updated_at)
               VALUES ('time_block', 'pd@example.com', 'approved', 'post_suggestion', 'Old post', 'Old reason', '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00')"""
        )
    with connect() as conn:
        assert main._queue_v2_purge_expired(conn) == []
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS count FROM queue_tickets").fetchone()["count"] == 0


def test_queue_retention_hard_deletes_closed_history_after_ten_days(monkeypatch, tmp_path):
    database = tmp_path / "request-retention.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    old = (datetime.now(UTC) - timedelta(days=11)).isoformat(timespec="seconds")
    recent = (datetime.now(UTC) - timedelta(days=9)).isoformat(timespec="seconds")
    with connect() as conn:
        conn.executescript(
            """
            ALTER TABLE queue_requests ADD COLUMN closed_at TEXT;
            CREATE TABLE queue_request_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id INTEGER NOT NULL,
                actor_email TEXT NOT NULL,
                event_type TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            """
        )
        rows = [
            (1, "closed", old, old),
            (2, "cancelled", old, old),
            (3, "closed", recent, recent),
            (4, "completed", old, old),
            (5, "scheduled", old, old),
        ]
        for request_id, status, closed_at, updated_at in rows:
            conn.execute(
                """INSERT INTO queue_requests
                   (id, production_points, minutes_per_pp, status, post_account,
                    post_shortcode, updated_at, closed_at)
                   VALUES (?, 3, 10, ?, 'chatgptricks', ?, ?, ?)""",
                (request_id, status, f"POST{request_id}", updated_at, closed_at),
            )
            conn.execute(
                """INSERT INTO queue_schedule_drafts
                   (request_id, coordinator_email, designer_email, scheduled_date,
                    scheduled_start_minutes, recommended_accounts, updated_at)
                   VALUES (?, 'vc@example.com', 'pd@example.com', '2026-09-01', 600, '[]', ?)""",
                (request_id, updated_at),
            )
            conn.execute(
                """INSERT INTO queue_tickets
                   (ticket_type, requester_email, request_id, status, created_at, updated_at)
                   VALUES ('cancellation', 'pd@example.com', ?, 'approved', ?, ?)""",
                (request_id, updated_at, updated_at),
            )
            conn.execute(
                """INSERT INTO queue_request_events
                   (request_id, actor_email, event_type, created_at)
                   VALUES (?, 'vc@example.com', 'created', ?)""",
                (request_id, updated_at),
            )

        assert set(main._queue_v2_purge_expired(conn)) == {1, 2}

    with connect() as conn:
        assert [row["id"] for row in conn.execute("SELECT id FROM queue_requests ORDER BY id")] == [3, 4, 5]
        for table in ("queue_schedule_drafts", "queue_tickets", "queue_request_events"):
            request_ids = [row["request_id"] for row in conn.execute(f"SELECT request_id FROM {table} ORDER BY request_id")]
            assert request_ids == [3, 4, 5]


def test_admin_reset_clears_queue_state_but_preserves_accounts(monkeypatch, tmp_path):
    database = tmp_path / "queue-reset.sqlite3"
    _ticket_database(database)
    connect = _isolate(monkeypatch, database)
    monkeypatch.setattr(main, "_caller_email", lambda request: "admin@example.com")
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE post_assignments (id INTEGER PRIMARY KEY AUTOINCREMENT);
            CREATE TABLE post_assignment_events (id INTEGER PRIMARY KEY AUTOINCREMENT);
            CREATE TABLE queue_request_events (id INTEGER PRIMARY KEY AUTOINCREMENT);
            CREATE TABLE queue_user_account_onboarding (user_email TEXT PRIMARY KEY, completed_at TEXT, updated_at TEXT);
            CREATE TABLE scheduler_state (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
            """
        )
        conn.execute("INSERT INTO queue_requests VALUES (1, 3, 10, 'pool', NULL, NULL, NULL, 'chatgptricks', 'POST1', '', '')")
        conn.execute("INSERT INTO queue_tickets (ticket_type, requester_email, status, created_at, updated_at) VALUES ('cancellation', 'pd@example.com', 'pending', 'now', 'now')")
        conn.execute("INSERT INTO queue_designer_accounts VALUES ('pd@example.com', 'chatgptricks', 'now')")
        conn.execute("INSERT INTO queue_user_account_onboarding VALUES ('pd@example.com', 'now', 'now')")
        conn.execute("INSERT INTO accounts VALUES ('chatgptricks', 'sentient', 1)")
    result = main.admin_queue_reset(request=None, confirmation="RESET_QUEUE")
    assert result["ok"] is True
    assert result["deleted"]["requests"] == 1
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM queue_requests").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM queue_tickets").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM queue_designer_accounts").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM accounts").fetchone()["c"] == 1
        assert conn.execute("SELECT value FROM scheduler_state WHERE key = 'queue_hot_routing_start'").fetchone()["value"] == result["hotRoutingStart"]
