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


def run_query(sql, params = None, fetch = False):
    conn = get_conn()
    try:
        with conn:
            cursor_factory = RealDictCursor if fetch else None
            with conn.cursor(cursor_factory = cursor_factory) as cur:
                cur.execute(sql, params)
                if fetch:
                    return cur.fetchall()
    finally:
        conn.close()


def init_schema():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
    with open(path, "r", encoding = "utf-8") as f:
        run_query(f.read())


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

    return run_query(sql, params, fetch = True)


def set_status(company_id, status):
    run_query(
        "UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s",
        (int(status), company_id),
    )


def save_result(company_id, status, impressum_url, data):
    run_query(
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


def process_row(row, dry_run = False):
    company_id = row["id"]
    name = row["company_name"]

    home_url = normalize_url(row["web"])
    if not home_url:
        print(f"[{name}] Empty web -> NO_WEBSITE", flush = True)
        if not dry_run:
            set_status(company_id, CompanyStatus.NO_WEBSITE)
        return

    try:
        resolved_home, home_html = fetch_html(home_url)
    except requests.RequestException as e:
        print(f"[{name}] Home page error ({home_url}): {e}", flush = True)
        if not dry_run:
            set_status(company_id, CompanyStatus.ERROR)
        return

    impressum_url = find_impressum_link(home_html, resolved_home)
    if not impressum_url:
        print(f"[{name}] No Impressum link on {resolved_home}", flush = True)
        if not dry_run:
            set_status(company_id, CompanyStatus.NO_IMPRESSUM_LINK_FOUND)
        return

    print(f"[{name}] Impressum URL: {impressum_url}", flush = True)

    try:
        resolved_imp, imp_html = fetch_html(impressum_url)
    except requests.RequestException as e:
        print(f"[{name}] Impressum page error ({impressum_url}): {e}", flush = True)
        if not dry_run:
            set_status(company_id, CompanyStatus.ERROR)
        return

    visible_text = extract_visible_text(imp_html)
    optimized = optimize_text(visible_text, company_name = name)

    if dry_run:
        preview = optimized[:400].replace("\n", " | ")
        print(f"[{name}] DRY RUN preview: {preview}", flush = True)
        return

    try:
        extracted = call_deepseek(optimized)
    except (requests.RequestException, RuntimeError) as e:
        print(f"[{name}] DeepSeek API error: {e}", flush = True)
        set_status(company_id, CompanyStatus.ERROR)
        return

    status, fields = parse_result(extracted, name)
    save_result(company_id, status, resolved_imp, fields)
    print(f"[{name}] Done -> {status.name} ({int(status)})", flush = True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--company", default = None)
    parser.add_argument("--limit", type = int, default = None)
    parser.add_argument("--status", type = int, default = None)
    parser.add_argument("--dry-run", action = "store_true")
    args = parser.parse_args()

    init_schema()
    rows = load_companies(company = args.company, status = args.status, limit = args.limit)
    print(f"Companies to process: {len(rows)}", flush = True)

    for i, row in enumerate(rows):
        process_row(row, dry_run = args.dry_run)
        if i + 1 < len(rows):
            time.sleep(1)


if __name__ == "__main__":
    main()