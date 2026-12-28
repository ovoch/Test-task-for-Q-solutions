import argparse
import hashlib
import hmac
import os

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv


def get_conn():
    return psycopg2.connect(
        host = os.getenv("DB_HOST", "localhost"),
        port = int(os.getenv("DB_PORT", "5432")),
        dbname = os.getenv("DB_NAME", "videos"),
        user = os.getenv("DB_USER", "video_user"),
        password = os.getenv("DB_PASSWORD", "video_pass"),
    )


def generate_token(company_id, secret):
    return hmac.new(secret.encode("utf-8"), str(company_id).encode("utf-8"), hashlib.sha256).hexdigest()


def ensure_columns(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            ALTER TABLE companies
                ADD COLUMN IF NOT EXISTS link_token TEXT UNIQUE,
                ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0
            """
        )
    conn.commit()


def build_links(conn, secret, base_url, company_name = None, force = False):
    query = """
        SELECT c.id, c.company_name, c.link_token
        FROM companies c
        JOIN videos v ON v.company_name = c.company_name
        WHERE v.video_url IS NOT NULL AND TRIM(v.video_url) <> ''
    """
    params = []
    if not force:
        query += " AND (c.link_token IS NULL OR TRIM(c.link_token) = '')"
    if company_name:
        query += " AND c.company_name = %s"
        params.append(company_name)
    query += " ORDER BY c.id"

    with conn.cursor(cursor_factory = psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, params)
        rows = cur.fetchall()

    results = []
    base = base_url.rstrip("/")
    with conn.cursor() as cur:
        for row in rows:
            token = generate_token(row["id"], secret)
            cur.execute(
                "UPDATE companies SET link_token = %s, updated_at = NOW() WHERE id = %s",
                (token, row["id"]),
            )
            url = f"{base}/watch?id={token}"
            results.append((row["company_name"], url))
    conn.commit()
    return results


def parse_args():
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--company", default = None)
    parser.add_argument("--base-url", default = os.getenv("VIDEO_BASE_URL", "http://localhost:8000"))
    parser.add_argument("--force", action = "store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    secret = os.getenv("VIDEO_LINK_SECRET", "").strip()
    if not secret:
        raise RuntimeError("VIDEO_LINK_SECRET is not set")

    conn = get_conn()
    try:
        ensure_columns(conn)
        links = build_links(conn, secret, args.base_url, company_name = args.company, force = args.force)
        for company_name, url in links:
            print(f"{company_name}: {url}", flush = True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
