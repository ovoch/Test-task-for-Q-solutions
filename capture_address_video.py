import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
from urllib.parse import urljoin, urlparse

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv
from playwright.async_api import async_playwright

from address_entry import (
    move_and_click,
    run_address_entry_scenario,
    wait_for_checkout_form,
)

STATUS_OK = 0
STATUS_ADDRESS_INCOMPLETE = 3
STATUS_ERROR = 4

DISMISS_OVERLAY_JS = """
(() => {
    const patterns = [
        'alle akzeptieren',
        'alles akzeptieren',
        'accept all',
        'allow all',
        'ich stimme zu',
        'akzeptieren',
        'zustimmen',
        'einverstanden'
    ];

    function tryClickInRoot(root) {
        const els = root.querySelectorAll('button, a, [role="button"], input[type="button"], input[type="submit"]');
        for (const el of els) {
            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden') continue;
            const r = el.getBoundingClientRect();
            if (r.width < 20 || r.height < 14) continue;
            const text = ((el.innerText || el.value || el.getAttribute('aria-label') || '').trim()).toLowerCase();
            if (!text || text.length > 45) continue;
            for (const p of patterns) {
                if (text === p || text.includes(p)) {
                    el.click();
                    return text;
                }
            }
        }
        const all = root.querySelectorAll('*');
        for (const node of all) {
            if (node.shadowRoot) {
                const res = tryClickInRoot(node.shadowRoot);
                if (res) return res;
            }
        }
        return null;
    }

    return tryClickInRoot(document);
})()
"""

CART_CHECK_JS = """
(() => {
    try {
        const raw = localStorage.getItem('mage-cache-storage');
        if (!raw) return { found: false, in_cart: false, summary_count: 0 };
        const data = JSON.parse(raw);
        const cart = (data && data.cart) ? data.cart : {};
        const count = parseInt(cart.summary_count || 0, 10) || 0;
        const items = Array.isArray(cart.items) ? cart.items.length : 0;
        return { found: true, in_cart: count > 0 || items > 0, summary_count: count, items_count: items };
    } catch (e) {
        return { found: false, in_cart: false, summary_count: 0 };
    }
})()
"""


def normalize_url(url):
    url = (url or "").strip()
    return url if "://" in url else "https://" + url


def sanitize_filename(name):
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", (name or "company").strip())
    return cleaned.strip("_") or "company"


def get_db_connection():
    return psycopg2.connect(
        host = os.getenv("DB_HOST", "localhost"),
        port = int(os.getenv("DB_PORT", "5432")),
        dbname = os.getenv("DB_NAME", "videos"),
        user = os.getenv("DB_USER", "video_user"),
        password = os.getenv("DB_PASSWORD", ""),
    )


def fetch_companies_without_video(conn, company_name = None, limit = None):
    query = """
        SELECT c.*
        FROM companies c
        LEFT JOIN videos v ON v.company_name = c.company_name
        WHERE (v.company_name IS NULL OR v.video_url IS NULL OR TRIM(v.video_url) = '')
    """
    params = []
    if company_name:
        query += " AND c.company_name = %s"
        params.append(company_name)
    query += " ORDER BY c.id"
    if limit is not None:
        query += " LIMIT %s"
        params.append(int(limit))

    with conn.cursor(cursor_factory = psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, params)
        return list(cur.fetchall())


def fetch_company_by_id(conn, company_id):
    with conn.cursor(cursor_factory = psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM companies WHERE id = %s", (company_id,))
        return cur.fetchone()


def get_address_dict(row):
    return {
        "postcode": (row.get("postcode") or "").strip(),
        "city": (row.get("city") or "").strip(),
        "street": (row.get("street") or "").strip(),
        "house_no": (row.get("house_no") or "").strip(),
    }


def address_is_complete(addr):
    return all(bool(addr.get(k)) for k in ("postcode", "city", "street", "house_no"))


def extract_address_from_raw_json(raw_json):
    if not raw_json:
        return {}
    if isinstance(raw_json, str):
        try:
            raw_json = json.loads(raw_json)
        except Exception:
            return {}
    if not isinstance(raw_json, dict):
        return {}
    pa = raw_json.get("postal_address")
    if not isinstance(pa, dict):
        return {}
    return {
        "postcode": str(pa.get("postcode") or "").strip(),
        "city": str(pa.get("city") or "").strip(),
        "street": str(pa.get("street") or "").strip(),
        "house_no": str(pa.get("house_no") or "").strip(),
    }


def update_company_address_and_status(conn, company_id, addr, status = None):
    with conn.cursor() as cur:
        if status is not None:
            cur.execute(
                """
                UPDATE companies
                SET postcode = COALESCE(NULLIF(TRIM(postcode), ''), %s),
                    city     = COALESCE(NULLIF(TRIM(city), ''), %s),
                    street   = COALESCE(NULLIF(TRIM(street), ''), %s),
                    house_no = COALESCE(NULLIF(TRIM(house_no), ''), %s),
                    status   = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    addr.get("postcode") or None,
                    addr.get("city") or None,
                    addr.get("street") or None,
                    addr.get("house_no") or None,
                    status,
                    company_id,
                ),
            )
        else:
            cur.execute(
                """
                UPDATE companies
                SET postcode = COALESCE(NULLIF(TRIM(postcode), ''), %s),
                    city     = COALESCE(NULLIF(TRIM(city), ''), %s),
                    street   = COALESCE(NULLIF(TRIM(street), ''), %s),
                    house_no = COALESCE(NULLIF(TRIM(house_no), ''), %s),
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    addr.get("postcode") or None,
                    addr.get("city") or None,
                    addr.get("street") or None,
                    addr.get("house_no") or None,
                    company_id,
                ),
            )
    conn.commit()


def run_task3_impressum_fallback(conn, row):
    addr = get_address_dict(row)
    if address_is_complete(addr):
        return addr, "DB"

    from_raw = extract_address_from_raw_json(row.get("raw_json"))
    merged = {k: addr[k] or from_raw.get(k, "") for k in ("postcode", "city", "street", "house_no")}
    if address_is_complete(merged):
        update_company_address_and_status(conn, row["id"], merged, status = None)
        return merged, "DB"

    print(f"[{row['company_name']}] Address incomplete in DB -> running Task 3 Impressum extraction", flush = True)
    enrich_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "enrich_companies.py")
    if os.path.exists(enrich_script):
        cmd = [sys.executable, enrich_script, "--company", row["company_name"]]
        proc = subprocess.run(cmd, capture_output = True, text = True)
        if proc.stdout:
            print(proc.stdout.strip(), flush = True)
        if proc.returncode != 0 and proc.stderr:
            print(f"[{row['company_name']}] enrich_companies.py stderr: {proc.stderr.strip()}", flush = True)

    refreshed = fetch_company_by_id(conn, row["id"]) or row
    db_after = get_address_dict(refreshed)
    raw_after = extract_address_from_raw_json(refreshed.get("raw_json"))

    final_addr = {}
    for k in ("postcode", "city", "street", "house_no"):
        final_addr[k] = addr[k] or db_after[k] or raw_after.get(k, "")

    if address_is_complete(final_addr):
        update_company_address_and_status(conn, row["id"], final_addr, status = None)
        return final_addr, "Impressum"

    update_company_address_and_status(conn, row["id"], final_addr, status = STATUS_ADDRESS_INCOMPLETE)
    return final_addr, "Impressum"


def upload_video_to_server(server_url, video_path, company_name):
    try:
        import video_client
        if hasattr(video_client, "UploadVideo"):
            res = video_client.UploadVideo(server_url, video_path, company_name)
            if isinstance(res, dict):
                return res.get("video_url") or res.get("url") or str(res)
            return str(res) if res else None
    except Exception as e:
        print(f"[{company_name}] video_client.UploadVideo fallback to requests: {e}", flush = True)

    upload_url = server_url.rstrip("/") + "/upload"
    with open(video_path, "rb") as f:
        resp = requests.post(
            upload_url,
            files = {"file": (os.path.basename(video_path), f, "video/webm")},
            data = {"company_name": company_name},
            timeout = 120,
        )
    resp.raise_for_status()
    try:
        payload = resp.json()
        return payload.get("video_url") or payload.get("url") or payload.get("filename") or upload_url
    except Exception:
        return resp.text.strip() or upload_url


async def verify_extension_loaded(context, timeout = 10000):
    workers = list(context.service_workers)
    if not workers:
        try:
            sw = await context.wait_for_event("serviceworker", timeout = 1000)
            workers.append(sw)
        except Exception:
            pass

    for w in workers:
        if w.url.startswith("chrome-extension://"):
            ext_id = w.url.split("/")[2]
            return ext_id, w.url

    check_page = await context.new_page()
    check_url = "https://qwfv-extension-check.invalid/"
    try:
        async def handle_route(route):
            await route.fulfill(
                status = 200,
                content_type = "text/html",
                body = "<html><head></head><body></body></html>",
            )

        await check_page.route(check_url, handle_route)
        await check_page.goto(check_url, wait_until = "domcontentloaded")
        link = check_page.locator("link[href^='chrome-extension://']").first
        await link.wait_for(state = "attached", timeout = timeout)
        href = await link.get_attribute("href")
        if href and href.startswith("chrome-extension://"):
            ext_id = href.split("/")[2]
            return ext_id, href
    except Exception:
        pass
    finally:
        try:
            await check_page.unroute(check_url)
        except Exception:
            pass
        try:
            await check_page.close()
        except Exception:
            pass

    return None, None


async def dismiss_overlays(page):
    for _ in range(3):
        try:
            clicked = await page.evaluate(DISMISS_OVERLAY_JS)
        except Exception:
            clicked = None
        if not clicked:
            break
        await page.wait_for_timeout(700)


async def select_required_product_options(page):
    try:
        await page.evaluate(
            """() => {
                const groups = document.querySelectorAll('.swatch-attribute');
                for (const g of groups) {
                    if (g.querySelector('.swatch-option.selected')) continue;
                    const opt = g.querySelector('.swatch-option:not(.disabled)');
                    if (opt) opt.click();
                }
            }"""
        )
    except Exception:
        pass

    selects = page.locator("form#product_addtocart_form select, .product-options-wrapper select")
    try:
        count = await selects.count()
    except Exception:
        count = 0
    for i in range(min(count, 5)):
        sel = selects.nth(i)
        try:
            if not await sel.is_visible():
                continue
            val = await sel.evaluate(
                """el => {
                    for (const o of el.options) {
                        if (o.value && !o.disabled) return o.value;
                    }
                    return null;
                }"""
            )
            if val:
                await sel.select_option(value = val)
                await page.wait_for_timeout(200)
        except Exception:
            continue


async def try_add_current_page_to_cart(page):
    add_btn_selectors = [
        "#product-addtocart-button",
        "button.action.primary.tocart",
        "button.tocart",
        "button:has-text('In den Warenkorb')",
        "button:has-text('Add to Cart')",
        "button[type='submit'][title*='Warenkorb']",
        "button[type='submit'][title*='Cart']",
    ]
    btn = None
    for sel in add_btn_selectors:
        loc = page.locator(sel).first
        try:
            if await loc.count() > 0 and await loc.is_visible():
                btn = loc
                break
        except Exception:
            continue

    if btn is None:
        return False

    try:
        await select_required_product_options(page)
        await move_and_click(page, btn, timeout = 8000)
    except Exception:
        return False

    for _ in range(16):
        await page.wait_for_timeout(500)
        cart = await page.evaluate(CART_CHECK_JS)
        if cart.get("in_cart"):
            return True
    return False


async def find_product_or_category_links(page):
    return await page.evaluate(
        """() => {
            const origin = location.origin;
            const productLinks = [];
            const categoryLinks = [];
            const seen = new Set();

            const prodNodes = document.querySelectorAll(
                'a.product-item-link, a.product-item-photo, .product-item a[href], .products-grid a[href]'
            );
            for (const a of prodNodes) {
                const href = a.href || '';
                if (!href.startsWith(origin) || seen.has(href)) continue;
                if (href.includes('#') || href.includes('/customer/') || href.includes('/checkout/')) continue;
                seen.add(href);
                productLinks.push(href);
                if (productLinks.length >= 6) break;
            }

            const navNodes = document.querySelectorAll(
                'nav a[href], .navigation a[href], header a[href], .category-item a[href]'
            );
            for (const a of navNodes) {
                const href = a.href || '';
                if (!href.startsWith(origin) || seen.has(href)) continue;
                if (
                    href === origin + '/' ||
                    href.includes('#') ||
                    href.includes('impressum') ||
                    href.includes('kontakt') ||
                    href.includes('contact') ||
                    href.includes('datenschutz') ||
                    href.includes('/customer/') ||
                    href.includes('/checkout/')
                ) continue;
                seen.add(href);
                categoryLinks.push(href);
                if (categoryLinks.length >= 5) break;
            }

            return { productLinks, categoryLinks };
        }"""
    )


async def reach_checkout_deterministic(page, base_url):
    await page.goto(base_url, wait_until = "domcontentloaded", timeout = 45000)
    await page.wait_for_timeout(1500)
    await dismiss_overlays(page)

    cart = await page.evaluate(CART_CHECK_JS)
    added = bool(cart.get("in_cart"))

    if not added:
        added = await try_add_current_page_to_cart(page)

    if not added:
        links = await find_product_or_category_links(page)
        product_urls = list(links.get("productLinks") or [])

        if not product_urls:
            for cat_url in (links.get("categoryLinks") or [])[:3]:
                try:
                    await page.goto(cat_url, wait_until = "domcontentloaded", timeout = 35000)
                    await page.wait_for_timeout(1200)
                    await dismiss_overlays(page)
                    cat_links = await find_product_or_category_links(page)
                    product_urls = list(cat_links.get("productLinks") or [])
                    if product_urls:
                        break
                except Exception:
                    continue

        for prod_url in product_urls[:4]:
            try:
                await page.goto(prod_url, wait_until = "domcontentloaded", timeout = 35000)
                await page.wait_for_timeout(1200)
                await dismiss_overlays(page)
                if await try_add_current_page_to_cart(page):
                    added = True
                    break
            except Exception:
                continue

    if not added:
        return False, "Could not add a product to the Magento cart deterministically"

    parsed = urlparse(page.url or base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    checkout_candidates = [urljoin(origin, "/checkout/")]
    parts = [p for p in parsed.path.split("/") if p]
    if parts and len(parts[0]) == 2:
        checkout_candidates.insert(0, urljoin(origin, f"/{parts[0]}/checkout/"))

    for checkout_url in checkout_candidates:
        try:
            await page.goto(checkout_url, wait_until = "domcontentloaded", timeout = 45000)
            await page.wait_for_timeout(1500)
            await dismiss_overlays(page)
            if await wait_for_checkout_form(page, timeout = 15000):
                await dismiss_overlays(page)
                return True, None
        except Exception:
            continue

    return False, "Checkout address form did not appear"


async def reach_checkout_via_task4_agent(context, cdp_url, base_url, args):
    import magento_cart_agent as task4
    from browser_use import Agent, Browser

    task4.CDP_URL = cdp_url
    task4.CURRENT_URL = base_url

    agent_args = argparse.Namespace(
        llm = args.llm,
        model = args.model,
        api_key = args.api_key,
    )
    llm_str = task4.build_llm_string(agent_args)
    bu_browser = Browser(cdp_url = cdp_url, keep_alive = True)
    try:
        agent = Agent(
            task = task4.build_task_prompt(base_url),
            llm = llm_str,
            browser = bu_browser,
            tools = task4.tools,
        )
        await agent.run(max_steps = args.max_steps, timeout = args.timeout)
    finally:
        try:
            await bu_browser.stop()
        except Exception:
            pass

    chosen_page = None
    for p in reversed(context.pages):
        p_url = (p.url or "").lower()
        if task4.host_matches(p_url, base_url) and any(k in p_url for k in ("checkout", "onepage", "kasse", "cassa")):
            chosen_page = p
            break

    if chosen_page is None:
        return None, "Task 4 agent did not reach checkout page"

    await chosen_page.bring_to_front()
    await dismiss_overlays(chosen_page)
    ok = await wait_for_checkout_form(chosen_page, timeout = 15000)
    if not ok:
        return None, "Checkout address form not visible after Task 4 agent run"
    return chosen_page, None


def parse_args():
    pre = argparse.ArgumentParser(add_help = False)
    pre.add_argument("--env-file", default = ".env")
    pre_args, _ = pre.parse_known_args()
    if pre_args.env_file and os.path.exists(pre_args.env_file):
        load_dotenv(pre_args.env_file)

    parser = argparse.ArgumentParser(
        description = "Record postal-address entry on Magento checkout with QWFV extension"
    )
    parser.add_argument("--env-file", default = pre_args.env_file)
    parser.add_argument("--company", default = None, help = "Process a single company by name")
    parser.add_argument("--limit", type = int, default = None, help = "Max number of companies to process")
    parser.add_argument(
        "--extension-dir",
        default = os.getenv("QWFV_EXTENSION_DIR", os.path.join("extensions", "qwfv-integration-chrome-extension-1.0.0")),
        help = "Path to unpacked QWFV extension folder containing manifest.json",
    )
    parser.add_argument(
        "--profile-dir",
        default = os.getenv("QWFV_PROFILE_DIR", ".chrome-profile"),
        help = "Persistent Chrome profile directory (user_data_dir)",
    )
    parser.add_argument("--server", default = os.getenv("QWFV_SERVER", "http://localhost:8000"))
    parser.add_argument("--video-dir", default = os.getenv("QWFV_VIDEO_DIR", "recorded_videos"))
    parser.add_argument("--width", type = int, default = int(os.getenv("QWFV_WIDTH", "1440")))
    parser.add_argument("--height", type = int, default = int(os.getenv("QWFV_HEIGHT", "900")))
    parser.add_argument("--stop-on-first", action = "store_true")
    parser.add_argument("--output", default = os.getenv("QWFV_OUTPUT", "task5_results.json"))

    parser.add_argument(
        "--cart-mode",
        choices = ["deterministic", "agent", "auto"],
        default = os.getenv("QWFV_CART_MODE", "deterministic"),
        help = "How to add product and reach checkout (deterministic Playwright, Task 4 agent, or auto fallback)",
    )
    parser.add_argument("--cdp-port", type = int, default = int(os.getenv("QWFV_CDP_PORT", "9222")))
    parser.add_argument("--llm", default = os.getenv("MAGENTO_LLM", "auto"), choices = ["auto", "deepseek", "openai", "anthropic", "google"])
    parser.add_argument("--model", default = os.getenv("MAGENTO_MODEL", None))
    parser.add_argument("--api-key", default = None)
    parser.add_argument("--max-steps", type = int, default = int(os.getenv("MAGENTO_MAX_STEPS", "25")))
    parser.add_argument("--timeout", type = int, default = int(os.getenv("MAGENTO_TIMEOUT", "180")))
    return parser.parse_args()


async def run_all(args):
    ext_path = os.path.abspath(args.extension_dir)
    manifest_path = os.path.join(ext_path, "manifest.json")
    if not os.path.exists(manifest_path):
        raise FileNotFoundError(
            f"Extension manifest.json not found at {manifest_path}. "
            "Unzip qwfv-integration-chrome-extension-1.0.0.zip into --extension-dir first."
        )

    profile_dir = os.path.abspath(args.profile_dir)
    os.makedirs(profile_dir, exist_ok = True)
    os.makedirs(args.video_dir, exist_ok = True)

    conn = get_db_connection()
    results = []
    context = None

    try:
        companies = fetch_companies_without_video(conn, company_name = args.company, limit = args.limit)
        print(f"Companies without video to process: {len(companies)}", flush = True)
        if not companies:
            with open(args.output, "w", encoding = "utf-8") as f:
                json.dump(results, f, indent = 2, ensure_ascii = False)
            return

        launch_args = [
            f"--disable-extensions-except={ext_path}",
            f"--load-extension={ext_path}",
            "--disable-blink-features=AutomationControlled",
        ]
        if args.cart_mode in ("agent", "auto"):
            launch_args.extend([
                f"--remote-debugging-port={args.cdp_port}",
                "--remote-allow-origins=*",
            ])

        cdp_url = f"http://127.0.0.1:{args.cdp_port}"

        pw = await async_playwright().start()
        try:
            context = await pw.chromium.launch_persistent_context(
                profile_dir,
                headless = False,
                args = launch_args,
                viewport = {"width": args.width, "height": args.height},
                ignore_default_args = ["--enable-automation"],
            )

            ext_id, ext_worker_url = await verify_extension_loaded(context, timeout = 10000)
            if not ext_id:
                raise RuntimeError(
                    "QWFV extension did not load (no chrome-extension:// service worker or injected stylesheet detected). "
                    "Make sure you use Playwright bundled Chromium in headed mode with a persistent profile."
                )
            print(f"QWFV extension loaded: id = {ext_id} ({ext_worker_url})", flush = True)

            for idx, row in enumerate(companies, start = 1):
                company_name = row["company_name"]
                web = row.get("web") or ""
                print(f"\n[{idx}/{len(companies)}] Processing {company_name} ({web})", flush = True)

                entry = {
                    "company_name": company_name,
                    "web": web,
                    "status": "error",
                    "video_path": None,
                    "video_url": None,
                    "address_source": None,
                    "country": None,
                    "city_autofilled": False,
                    "city_suggested": False,
                    "street_suggested": False,
                    "error": None,
                }

                if not web:
                    entry["error"] = "Company has no web URL"
                    results.append(entry)
                    continue

                addr, address_source = run_task3_impressum_fallback(conn, row)
                entry["address_source"] = address_source
                if not address_is_complete(addr):
                    entry["status"] = "address_incomplete"
                    entry["error"] = f"Missing address fields after Impressum extraction: {addr}"
                    print(f"[{company_name}] Skipping: {entry['error']}", flush = True)
                    results.append(entry)
                    continue

                base_url = normalize_url(web)
                checkout_page = None
                reach_error = None

                if args.cart_mode in ("deterministic", "auto"):
                    page = await context.new_page()
                    try:
                        ok, reach_error = await reach_checkout_deterministic(page, base_url)
                    except Exception as e:
                        ok, reach_error = False, str(e)
                    if ok:
                        checkout_page = page
                    else:
                        try:
                            await page.close()
                        except Exception:
                            pass

                if checkout_page is None and args.cart_mode in ("agent", "auto"):
                    try:
                        checkout_page, reach_error = await reach_checkout_via_task4_agent(
                            context,
                            cdp_url,
                            base_url,
                            args,
                        )
                    except Exception as e:
                        checkout_page, reach_error = None, str(e)

                if checkout_page is None:
                    entry["status"] = "checkout_not_reached"
                    entry["error"] = reach_error or "Could not reach checkout address form"
                    print(f"[{company_name}] {entry['error']}", flush = True)
                    results.append(entry)
                    continue

                video_filename = f"{idx:02d}_{sanitize_filename(company_name)}.webm"
                video_path = os.path.abspath(os.path.join(args.video_dir, video_filename))
                recording_started = False

                try:
                    await checkout_page.bring_to_front()
                    await checkout_page.screencast.show_actions(cursor = "pointer", duration = 600)
                    await checkout_page.screencast.start(
                        path = video_path,
                        size = {"width": args.width, "height": args.height},
                    )
                    recording_started = True
                    print(f"[{company_name}] Recording started -> {video_path}", flush = True)

                    outcome = await run_address_entry_scenario(checkout_page, addr)
                    entry["country"] = outcome["country"]
                    entry["city_autofilled"] = outcome["city_autofilled"]
                    entry["city_suggested"] = outcome["city_suggested"]
                    entry["street_suggested"] = outcome["street_suggested"]
                except Exception as e:
                    entry["error"] = str(e)
                    print(f"[{company_name}] Address entry error: {e}", flush = True)
                finally:
                    if recording_started:
                        try:
                            await checkout_page.screencast.stop()
                            print(f"[{company_name}] Recording stopped -> {video_path}", flush = True)
                        except Exception as stop_err:
                            print(f"[{company_name}] Screencast stop error: {stop_err}", flush = True)
                    try:
                        await checkout_page.close()
                    except Exception:
                        pass

                if not entry["error"] and os.path.exists(video_path):
                    entry["video_path"] = video_path
                    try:
                        video_url = upload_video_to_server(args.server, video_path, company_name)
                        entry["video_url"] = video_url
                        update_company_address_and_status(conn, row["id"], addr, status = STATUS_OK)
                        entry["status"] = "ok"
                        print(f"[{company_name}] Uploaded -> {video_url}", flush = True)
                    except Exception as up_err:
                        entry["error"] = f"Upload/DB update failed: {up_err}"
                        print(f"[{company_name}] {entry['error']}", flush = True)

                results.append(entry)

                if args.stop_on_first and entry["status"] == "ok":
                    print("Stopping early due to --stop-on-first", flush = True)
                    break

        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            await pw.stop()
    finally:
        conn.close()

    with open(args.output, "w", encoding = "utf-8") as f:
        json.dump(results, f, indent = 2, ensure_ascii = False)
    print(f"\nSaved results to {args.output}", flush = True)


def main():
    args = parse_args()
    asyncio.run(run_all(args))


if __name__ == "__main__":
    main()