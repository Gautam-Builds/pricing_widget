from __future__ import annotations

import argparse
import json
import os
import secrets
from pathlib import Path

from argon2 import PasswordHasher
from dotenv import load_dotenv

from backend.app.database import init_db, utc_now_iso, write_transaction

load_dotenv()
_hasher = PasswordHasher()

DEFAULT_VIEWERS: tuple[tuple[str, str], ...] = (
    ("viewer1", "Sales Viewer 1"),
    ("viewer2", "Sales Viewer 2"),
    ("viewer3", "Sales Viewer 3"),
    ("viewer4", "Sales Viewer 4"),
    ("viewer5", "Sales Viewer 5"),
    ("viewer6", "Sales Viewer 6"),
)

SAMPLE_CATALOG: tuple[tuple[str, tuple[tuple[str, int], ...]], ...] = (
    ("Type 2", (("CTS", 12000), ("Copper Flat", 84550), ("Item B", 15025))),
    ("Type 3", (("CTS", 18000), ("Copper Round", 86275), ("Item C", 20000))),
)


def seed_database(
    db_path: Path,
    admin_username: str = "admin",
    with_sample: bool = False,
) -> list[tuple[str, str, str]]:
    init_db(db_path)
    now = utc_now_iso()
    created_creds: list[tuple[str, str, str]] = []

    accounts = [(admin_username, "Administrator", "admin")] + [
        (username, display_name, "viewer") for username, display_name in DEFAULT_VIEWERS
    ]

    with write_transaction(db_path) as conn:
        for username, display_name, role in accounts:
            existing = conn.execute(
                "SELECT id FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            if existing is not None:
                continue

            plain_pw = secrets.token_urlsafe(12)
            pw_hash = _hasher.hash(plain_pw)
            conn.execute(
                """
                INSERT INTO users (username, display_name, password_hash, role, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (username, display_name, pw_hash, role, now),
            )
            created_creds.append((username, role, plain_pw))

        if with_sample:
            has_categories = conn.execute(
                "SELECT 1 FROM categories WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            if has_categories is None:
                admin_row = conn.execute(
                    "SELECT id, display_name FROM users WHERE username = ?",
                    (admin_username,),
                ).fetchone()
                if admin_row is None:
                    raise RuntimeError(f"Admin user '{admin_username}' not found.")

                admin_id = int(admin_row["id"])
                admin_name = str(admin_row["display_name"])
                rev_row = conn.execute(
                    "SELECT current_revision FROM sync_state WHERE id = 1"
                ).fetchone()
                rev = int(rev_row["current_revision"])

                for cat_order, (cat_name, items) in enumerate(SAMPLE_CATALOG):
                    cur = conn.execute(
                        """
                        INSERT INTO categories (name, sort_order, updated_at)
                        VALUES (?, ?, ?)
                        """,
                        (cat_name, cat_order, now),
                    )
                    cat_id = int(cur.lastrowid)
                    rev += 1
                    conn.execute(
                        """
                        INSERT INTO change_events
                            (revision, event_type, entity_type, entity_id, payload_json, created_at, mutation_id)
                        VALUES (?, 'category_created', 'category', ?, ?, ?, ?)
                        """,
                        (
                            rev,
                            cat_id,
                            json.dumps({"id": cat_id, "name": cat_name, "sort_order": cat_order}),
                            now,
                            f"seed-cat-{cat_id}",
                        ),
                    )

                    for item_order, (item_name, price_paise) in enumerate(items):
                        item_cur = conn.execute(
                            """
                            INSERT INTO items
                                (category_id, name, current_price_paise, previous_price_paise,
                                 sort_order, price_updated_at, updated_at, updated_by)
                            VALUES (?, ?, ?, NULL, ?, ?, ?, ?)
                            """,
                            (cat_id, item_name, price_paise, item_order, now, now, admin_id),
                        )
                        item_id = int(item_cur.lastrowid)
                        rev += 1
                        mut_id = f"seed-item-{item_id}"

                        conn.execute(
                            """
                            INSERT INTO price_history
                                (item_id, category_name_snapshot, item_name_snapshot,
                                 previous_price_paise, new_price_paise,
                                 changed_by_user_id, changed_by_name, changed_at,
                                 revision, mutation_id)
                            VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                item_id,
                                cat_name,
                                item_name,
                                price_paise,
                                admin_id,
                                admin_name,
                                now,
                                rev,
                                mut_id,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT INTO change_events
                                (revision, event_type, entity_type, entity_id, payload_json, created_at, mutation_id)
                            VALUES (?, 'item_created', 'item', ?, ?, ?, ?)
                            """,
                            (
                                rev,
                                item_id,
                                json.dumps(
                                    {
                                        "id": item_id,
                                        "category_id": cat_id,
                                        "name": item_name,
                                        "current_price_paise": price_paise,
                                        "sort_order": item_order,
                                        "version": 1,
                                    }
                                ),
                                now,
                                mut_id,
                            ),
                        )

                conn.execute(
                    """
                    UPDATE sync_state
                    SET current_revision = ?, last_price_update = ?
                    WHERE id = 1
                    """,
                    (rev, now),
                )

    return created_creds


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize DB and seed default users.")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(os.getenv("PRICING_DB_PATH", "data/pricing.db")),
        help="Path to SQLite database file.",
    )
    parser.add_argument("--admin-user", default="admin", help="Username for the admin account.")
    parser.add_argument(
        "--with-sample",
        action="store_true",
        help="Insert sample categories and decimal prices if empty.",
    )
    args = parser.parse_args()

    created = seed_database(args.db, admin_username=args.admin_user, with_sample=args.with_sample)
    print(f"Database ready: {args.db.resolve()}")
    if created:
        print("\nGenerated credentials (save now; shown only once):")
        for username, role, password in created:
            print(f"  {username:<10} [{role:<6}]  {password}")
    else:
        print("All default accounts already exist; no passwords were changed.")


if __name__ == "__main__":
    main()
