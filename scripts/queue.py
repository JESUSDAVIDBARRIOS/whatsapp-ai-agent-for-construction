"""Payload-free queue status and explicit dead-letter retry."""

import argparse

from fieldops.config import Settings
from fieldops.db import Database


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--retry-queue", choices=["messages", "outbox"])
    parser.add_argument("--id", type=int)
    args = parser.parse_args()
    if bool(args.retry_queue) != bool(args.id):
        parser.error("Provide both --retry-queue and --id")
    settings = Settings()
    db = Database(settings.db_path, database_url=settings.database_url)
    if args.retry_queue:
        with db.transaction() as c:
            # Queue names come from argparse's explicit allowlist.
            result = c.execute(
                f"UPDATE {args.retry_queue} SET failed=0,attempts=0,next_attempt=0 WHERE id=? AND failed=1"
                + (" AND cancelled_at IS NULL" if args.retry_queue == "outbox" else ""),
                (args.id,),
            )
        print(f"Requeued {result.rowcount} failed item(s).")
    with db.connect() as c:
        for table, pending in [
            ("messages", "response IS NULL AND channel='whatsapp'"),
            ("outbox", "sent_at IS NULL AND cancelled_at IS NULL"),
        ]:
            rows = c.execute(f"SELECT id,attempts,failed FROM {table} WHERE {pending} ORDER BY id").fetchall()
            print(f"{table}: {len(rows)} pending; {sum(r['failed'] for r in rows)} failed")
            for row in rows:
                if row["failed"]:
                    print(f"  failed id={row['id']} attempts={row['attempts']}")


if __name__ == "__main__":
    main()
