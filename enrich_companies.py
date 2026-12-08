import argparse
import os
import time

import psycopg2
from psycopg2.extras import Json, RealDictCursor
import requests

from impressum import (
    CompanyStatus,
    call_deepseek,
    extract_visible_text,
    fetch_html,
    find_impressum_link,
    normalize_url,
    optimize_text,
    parse_result,
)


def get_conn():
    return psycopg2.connect(
        host = os.getenv("DB_HOST", "localhost"),
        port = int(os.getenv("DB_PORT", "5432")),
        dbname = os.getenv("DB_NAME", "videos"),
        user = os.getenv("DB_USER", "video_user"),
        password = os.getenv("DB_PASSWORD", "video_pass"),
    )


def init_schema():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
    with open(path, "r", encoding = "utf-8") as f:
        sql = f.read()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)


def load_companies(company = None, status = None, limit = None):
    where = []
    params = []

    if company:
        where.append("company_name = %s")
        params.append(company)
        if status is not None:
            where.append("status = %s")
            params.append(status)
    elif status is not None:
        where.append("status = %s")
        params.append(status)
    else:
        where.append("(status IS NULL OR status <> %s)")
        params.append(int(CompanyStatus.OK))

    sql = "SELECT id, company_name, web FROM companies WHERE " + " AND ".join(where)
    sql += " ORDER BY id ASC"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)

    with get_conn() as conn:
        with conn.cursor(cursor_factory = RealDictCursor) as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def set_status(company_id, status):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s",
                (int(status), company_id),
            )


def save_result(company_id, status, impressum_url, data):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE companies
                SET status = %s,
                    impressum_url = %s,
                    legal_name = %s,
                    postal_address = %s,
                    handelsregister = %s,
                    vat_number = %s,
                    phone = %s,
                    email = %s,
                    responsible_person = %s,
                    raw_json = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    int(status),
                    impressum_url,
                    data["legal_name"],
                    data["postal_address"],
                    data["handelsregister"],
                    data["vat_number"],
                    data["phone"],
                    data["email"],
                    data["responsible_person"],
                    Json(data["raw_json"]) if data["raw_json"] is not None else None,
                    company_id,
                ),
            )


def process_row(row):
    company_id = row["id"]
    name = row["company_name"]

    home_url = normalize_url(row["web"])
    if not home_url:
        print(f"[{name}] Empty web -> NO_WEBSITE")
        set_status(company_id, CompanyStatus.NO_WEBSITE)
        return

    try:
        resolved_home, home_html = fetch_html(home_url)
    except requests.RequestException as e:
        print(f"[{name}] Home page error ({home_url}): {e}")
        set_status(company_id, CompanyStatus.ERROR)
        return

    impressum_url = find_impressum_link(home_html, resolved_home)
    if not impressum_url:
        print(f"[{name}] No Impressum link on {resolved_home}")
        set_status(company_id, CompanyStatus.NO_IMPRESSUM_LINK_FOUND)
        return

    try:
        resolved_imp, imp_html = fetch_html(impressum_url)
    except requests.RequestException as e:
        print(f"[{name}] Impressum page error ({impressum_url}): {e}")
        set_status(company_id, CompanyStatus.ERROR)
        return

    visible_text = extract_visible_text(imp_html)
    optimized = optimize_text(visible_text, company_name = name)

    try:
        extracted = call_deepseek(optimized)
    except (requests.RequestException, RuntimeError) as e:
        print(f"[{name}] DeepSeek API error: {e}")
        set_status(company_id, CompanyStatus.ERROR)
        return

    status, fields = parse_result(extracted, name)
    save_result(company_id, status, resolved_imp, fields)
    print(f"[{name}] Done -> {status.name} ({int(status)})")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--company", default = None)
    parser.add_argument("--limit", type = int, default = None)
    parser.add_argument("--status", type = int, default = None)
    args = parser.parse_args()

    init_schema()
    rows = load_companies(company = args.company, status = args.status, limit = args.limit)
    print(f"Companies to process: {len(rows)}")

    for i, row in enumerate(rows):
        process_row(row)
        if i + 1 < len(rows):
            time.sleep(1)


if __name__ == "__main__":
    main()