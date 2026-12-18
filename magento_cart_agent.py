import argparse
import asyncio
import json
import os
import re
import shutil
import tempfile
import time
import urllib.request
from urllib.parse import urlparse

from dotenv import load_dotenv
from playwright.async_api import async_playwright
from browser_use import Agent, Browser, Tools

CURRENT_URL = None
CDP_URL = None

DEFAULT_STEALTH_JS = """
(() => {
    try { delete Object.getPrototypeOf(navigator).webdriver; } catch (e) {}
    try { Object.defineProperty(navigator, 'webdriver', { get: () => undefined }); } catch (e) {}
    try { Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] }); } catch (e) {}
    try { Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] }); } catch (e) {}
    try { if (!window.chrome) window.chrome = { runtime: {} }; } catch (e) {}
})();
"""

CART_READ_JS = """
(() => {
    try {
        const raw = localStorage.getItem('mage-cache-storage');
        if (raw == null) return { found: false };
        const data = JSON.parse(raw);
        return { found: true, cart: (data && data.cart) ? data.cart : null };
    } catch (e) {
        return { found: false, error: String(e) };
    }
})()
"""

INSPECT_PAGE_JS = """
(() => {
    const title = (document.title || '').toLowerCase();
    const html = (document.documentElement ? document.documentElement.innerHTML : '').slice(0, 120000).toLowerCase();
    const bodyText = (document.body ? document.body.innerText : '').slice(0, 10000).toLowerCase();
    const lsKeys = [];
    try {
        for (let i = 0; i < localStorage.length; i++) {
            lsKeys.push(localStorage.key(i));
        }
    } catch (e) {}

    const hardCfMarkers = [];
    if (title.includes('just a moment') || title.includes('attention required')) hardCfMarkers.push('title');
    if (document.querySelector('#challenge-form, #challenge-running, .cf-browser-verification, iframe[src*="challenges.cloudflare.com"]')) {
        hardCfMarkers.push('challenge_dom');
    }
    if (
        bodyText.includes('checking your browser') ||
        bodyText.includes('verify you are human') ||
        bodyText.includes('enable javascript and cookies to continue')
    ) {
        hardCfMarkers.push('challenge_text');
    }
    if ((title.includes('403') || bodyText.includes('403 forbidden')) && (html.includes('cloudflare') || bodyText.includes('cloudflare'))) {
        hardCfMarkers.push('http_403_cloudflare');
    }

    let platform = 'unknown';
    if (lsKeys.includes('mage-cache-storage') || html.includes('mage/cookies') || html.includes('magento_')) {
        platform = 'magento';
    } else if (typeof window.Shopify !== 'undefined' || html.includes('cdn.shopify.com') || html.includes('powered by shopify') || lsKeys.some(k => k && k.startsWith('shopify:'))) {
        platform = 'shopify';
    } else if (html.includes('/wp-content/') && (html.includes('woocommerce') || html.includes('/wp-json/'))) {
        platform = 'woocommerce';
    } else if (typeof window.shopware !== 'undefined' || html.includes('shopware')) {
        platform = 'shopware';
    } else if (html.includes('jtl-shop') || html.includes('jtl-')) {
        platform = 'jtl';
    }

    return {
        url: location.href,
        title: document.title || '',
        platform: platform,
        hard_cf_markers: hardCfMarkers,
    };
})()
"""


def normalize_url(url):
    url = url.strip()
    return url if "://" in url else "https://" + url


def load_urls(path):
    urls = []
    with open(path, "r", encoding = "utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            urls.append(normalize_url(line))
    return urls


def get_base_host(url):
    if not url:
        return ""
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def host_matches(page_url, target_url):
    target_host = get_base_host(target_url)
    page_host = get_base_host(page_url)
    if not target_host or not page_host:
        return False
    return page_host == target_host or page_host.endswith("." + target_host)


def wait_for_cdp(cdp_url, timeout = 20):
    deadline = time.time() + timeout
    version_url = cdp_url.rstrip("/") + "/json/version"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(version_url, timeout = 2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"CDP endpoint did not respond in {timeout}s: {version_url}")


def parse_proxy(proxy_str):
    if not proxy_str:
        return None
    parsed = urlparse(proxy_str)
    if not parsed.scheme or not parsed.hostname:
        return {"server": proxy_str}
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    cfg = {"server": server}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


def normalize_cart_payload(raw_res, page_url):
    if not raw_res or not raw_res.get("found"):
        return {
            "found": False,
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "subtotal": None,
            "page_url": page_url,
        }

    cart = raw_res.get("cart") or {}
    items = cart.get("items") or []
    try:
        summary_count = int(cart.get("summary_count") or 0)
    except (TypeError, ValueError):
        summary_count = 0

    items_count = len(items) if isinstance(items, list) else 0
    in_cart = summary_count > 0 or items_count > 0
    subtotal = cart.get("subtotalAmount") or cart.get("subtotal")

    return {
        "found": True,
        "in_cart": in_cart,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": subtotal,
        "page_url": page_url,
    }


async def read_magento_cart_over_cdp(cdp_url, target_url):
    default_res = {
        "found": False,
        "in_cart": False,
        "summary_count": 0,
        "items_count": 0,
        "subtotal": None,
        "page_url": None,
    }
    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            best = default_res
            for ctx in cdp_browser.contexts:
                for page in reversed(ctx.pages):
                    page_url = page.url or ""
                    if not host_matches(page_url, target_url):
                        continue
                    try:
                        raw = await page.evaluate(CART_READ_JS)
                    except Exception:
                        continue
                    parsed = normalize_cart_payload(raw, page_url)
                    if parsed["in_cart"]:
                        return parsed
                    if parsed["found"] and not best["found"]:
                        best = parsed
                    elif best["page_url"] is None:
                        best = parsed
            return best
        finally:
            await cdp_browser.close()


async def inspect_site_over_cdp(cdp_url, target_url):
    info = {
        "platform": "unknown",
        "cloudflare_blocked": False,
        "cf_markers": [],
    }
    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            cookie_markers = []
            for ctx in cdp_browser.contexts:
                try:
                    cookies = await ctx.cookies()
                    target_host = get_base_host(target_url)
                    for c in cookies:
                        c_domain = (c.get("domain") or "").lstrip(".").lower()
                        if target_host and (c_domain == target_host or target_host.endswith("." + c_domain)):
                            if c.get("name") in ("_cf_bm", "cf_clearance"):
                                marker = "cookie:" + c.get("name")
                                if marker not in cookie_markers:
                                    cookie_markers.append(marker)
                except Exception:
                    pass

                for page in reversed(ctx.pages):
                    page_url = page.url or ""
                    if not host_matches(page_url, target_url):
                        continue
                    try:
                        res = await page.evaluate(INSPECT_PAGE_JS)
                    except Exception:
                        continue
                    if res.get("platform") and res["platform"] != "unknown":
                        info["platform"] = res["platform"]
                    hard_markers = res.get("hard_cf_markers") or []
                    for m in hard_markers + cookie_markers:
                        if m not in info["cf_markers"]:
                            info["cf_markers"].append(m)
                    if hard_markers:
                        info["cloudflare_blocked"] = True
                    return info

            info["cf_markers"] = cookie_markers
            return info
        finally:
            await cdp_browser.close()


async def capture_checkout_screenshot(cdp_url, target_url, out_path):
    checkout_keywords = ("checkout", "onepage", "kasse", "cassa")
    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            chosen_page = None
            fallback_page = None

            for ctx in cdp_browser.contexts:
                for page in reversed(ctx.pages):
                    page_url = (page.url or "").lower()
                    if not host_matches(page_url, target_url):
                        continue
                    if fallback_page is None:
                        fallback_page = page
                    if any(k in page_url for k in checkout_keywords):
                        chosen_page = page
                        break
                if chosen_page is not None:
                    break

            target_page = chosen_page or fallback_page
            if target_page is None:
                return None

            os.makedirs(os.path.dirname(out_path), exist_ok = True)
            await target_page.bring_to_front()
            await target_page.wait_for_timeout(500)
            await target_page.screenshot(path = out_path, full_page = False)
            return out_path
        finally:
            await cdp_browser.close()


tools = Tools()


@tools.action(
    "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the current "
    "page's localStorage and reports whether an item is actually in the cart. Call this tool "
    "after clicking 'Add to Cart' to confirm the item landed in the cart. Returns JSON "
    "with 'in_cart', 'summary_count', 'items_count', 'subtotal', and 'found'."
)
async def verify_magento_cart():
    if not CDP_URL or not CURRENT_URL:
        return json.dumps({"found": False, "in_cart": False, "error": "CDP_URL or CURRENT_URL not set"})
    res = await read_magento_cart_over_cdp(CDP_URL, CURRENT_URL)
    return json.dumps(res)


def build_llm_string(args):
    provider = (args.llm or "auto").lower()

    if provider == "auto":
        if args.api_key or os.getenv("DEEPSEEK_API_KEY"):
            provider = "deepseek"
        elif os.getenv("OPENAI_API_KEY"):
            provider = "openai"
        elif os.getenv("ANTHROPIC_API_KEY"):
            provider = "anthropic"
        elif os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY"):
            provider = "google"
        else:
            raise RuntimeError("No LLM API key found. Set DEEPSEEK_API_KEY in .env or pass --api-key.")

    if args.api_key:
        key_env_map = {
            "deepseek": "DEEPSEEK_API_KEY",
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "google": "GOOGLE_API_KEY",
        }
        if provider in key_env_map:
            os.environ[key_env_map[provider]] = args.api_key

    default_models = {
        "deepseek": os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        "openai": "gpt-4o-mini",
        "anthropic": "claude-3-5-sonnet-latest",
        "google": "gemini-3.5-flash-lite",
    }
    model = args.model or default_models.get(provider, "deepseek-chat")

    if ":" in model:
        return model
    return f"{provider}:{model}"


def build_task_prompt(url):
    return f"""Open {url} and complete the following workflow step by step:

1. Detect & inspect:
   - First inspect the page you landed on. Determine the shop platform (Magento vs Shopify / WooCommerce / Shopware / JTL / other).
   - Check if Cloudflare is blocking the site ("Just a moment...", "Attention Required", CAPTCHA interstitial, HTTP 403, challenge screen). If Cloudflare blocks you, report "blocked by Cloudflare" and finish immediately — do not retry endlessly.
   - Determine what kind of page you landed on (homepage, category grid, product page, search, CMS, cart, or error page). Look carefully, do not assume.

2. Overlays:
   - Dismiss any cookie banners, consent managers (Usercentrics, CookieFirst, eRecht24, Cookiebot), newsletter popups, age/region gates, or chat widgets.
   - Prefer clicking "Accept all" / "Alle akzeptieren" / "Alles akzeptieren", or any other dismissal button.
   - Re-check and dismiss overlays after every navigation. If a hard CAPTCHA or mandatory login wall blocks progress, report it and finish.

3. Add to cart:
   - If you are on a product page, select any required options (size, color, variant) and click "Add to Cart" / "In den Warenkorb".
   - If you are on a homepage, category grid, or listing page, open an in-stock product first, select required options if needed, and add it to the cart.

4. Verify:
   - Call verify_magento_cart as a tool / function call, NOT as Python code.
   - Only proceed to checkout after verify_magento_cart returns in_cart: true.
   - If the shop platform is NOT Magento (e.g. Shopify, WooCommerce, Shopware, JTL), verify_magento_cart will legitimately return in_cart: false because there is no mage-cache-storage. In that case, report the detected platform and finish instead of trying to fabricate a Magento cart.

5. Checkout:
   - Open the cart and click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse".
   - Reach the step that displays the delivery / shipping address form (email, name, street, ZIP/postcode, city, country, phone).
   - Do NOT fill in or submit the form. Scroll the address form into view, leave the browser on that checkout page, and finish.
   - In your final answer, clearly state the detected platform, whether Cloudflare blocked the site, and whether the checkout form was reached."""


def parse_args():
    pre = argparse.ArgumentParser(add_help = False)
    pre.add_argument("--env-file", default = ".env")
    pre_args, _ = pre.parse_known_args()
    if pre_args.env_file and os.path.exists(pre_args.env_file):
        load_dotenv(pre_args.env_file)

    parser = argparse.ArgumentParser(
        description = "AI browser agent to add a Magento product to cart and screenshot checkout"
    )
    parser.add_argument("--env-file", default = pre_args.env_file)
    parser.add_argument("--urls", default = os.getenv("MAGENTO_URLS", "urls.txt"))
    parser.add_argument("--llm", default = os.getenv("MAGENTO_LLM", "auto"), choices = ["auto", "deepseek", "openai", "anthropic", "google"])
    parser.add_argument("--model", default = os.getenv("MAGENTO_MODEL", None))
    parser.add_argument("--api-key", default = None)
    parser.add_argument("--cdp-port", type = int, default = int(os.getenv("MAGENTO_CDP_PORT", "9222")))
    parser.add_argument("--profile-dir", default = os.getenv("MAGENTO_PROFILE_DIR", None))
    parser.add_argument("--channel", default = os.getenv("MAGENTO_CHANNEL", None))
    parser.add_argument("--executable-path", default = os.getenv("MAGENTO_EXECUTABLE_PATH", None))
    parser.add_argument("--headless", action = "store_true", default = os.getenv("MAGENTO_HEADLESS", "").lower() in ("1", "true", "yes"))
    parser.add_argument("--proxy", default = os.getenv("MAGENTO_PROXY", None))
    parser.add_argument("--user-agent", default = os.getenv("MAGENTO_USER_AGENT", None))
    parser.add_argument("--cookies", default = os.getenv("MAGENTO_COOKIES", None))
    parser.add_argument("--stealth-js", default = os.getenv("MAGENTO_STEALTH_JS", None))
    parser.add_argument("--max-steps", type = int, default = int(os.getenv("MAGENTO_MAX_STEPS", "25")))
    parser.add_argument("--timeout", type = int, default = int(os.getenv("MAGENTO_TIMEOUT", "180")))
    parser.add_argument("--delay", type = int, default = int(os.getenv("MAGENTO_DELAY", "0")))
    parser.add_argument("--stop-on-success", action = "store_true")
    parser.add_argument("--screenshot-dir", default = os.getenv("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"))
    parser.add_argument("--output", default = os.getenv("MAGENTO_OUTPUT", "results.json"))
    return parser.parse_args()


def detect_platform_from_text(text, current_platform):
    if current_platform and current_platform != "unknown":
        return current_platform
    low = (text or "").lower()
    for name in ("magento", "shopify", "woocommerce", "shopware", "jtl"):
        if name in low:
            return name
    return "unknown"


def agent_reported_cf_block(text):
    if not text:
        return False
    low = text.lower()
    if re.search(r"\bno\s+cloudflare\b", low):
        return False
    if re.search(r"\b(?:not|no|never|didn'?t|did not|wasn'?t|was not)\s+(?:blocked|blocking)\b.{0,30}\bcloudflare\b", low):
        return False
    if re.search(r"\bcloudflare\b.{0,30}\b(?:did not|didn'?t|not|never|no)\s+block", low):
        return False
    if re.search(r"\bcloudflare(?:\s+(?:blocked|blocking|block|challenge))?\s*[:=-]\s*(?:no|false|none)\b", low):
        return False
    return bool(
        re.search(r"\bblocked\s+by\s+cloudflare\b", low)
        or re.search(r"\bcloudflare\s+(?:blocked|block|challenge|captcha|interstitial)\b", low)
    )


def is_fatal_llm_error(error_msg):
    if not error_msg:
        return False
    low = error_msg.lower()
    return (
        "insufficient_balance" in low
        or "status_code: 402" in low
        or "modelnotfounderror" in low
        or "status_code: 404" in low
    )


async def run_all(args):
    global CURRENT_URL, CDP_URL

    urls = load_urls(args.urls)
    if not urls:
        print(f"No URLs found in {args.urls}", flush = True)
        return

    llm_str = build_llm_string(args)
    CDP_URL = f"http://127.0.0.1:{args.cdp_port}"
    print(f"Loaded {len(urls)} URL(s), LLM = {llm_str}, CDP = {CDP_URL}", flush = True)

    temp_profile = None
    profile_dir = args.profile_dir
    if not profile_dir:
        temp_profile = tempfile.mkdtemp(prefix = "magento_cdp_profile_")
        profile_dir = temp_profile

    stealth_code = DEFAULT_STEALTH_JS
    if args.stealth_js and os.path.exists(args.stealth_js):
        with open(args.stealth_js, "r", encoding = "utf-8") as f:
            stealth_code = f.read()

    launch_args = [
        f"--remote-debugging-port={args.cdp_port}",
        "--remote-allow-origins=*",
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
    ]
    launch_kwargs = {
        "headless": args.headless,
        "viewport": {"width": 1280, "height": 720},
        "args": launch_args,
        "ignore_default_args": ["--enable-automation"],
    }
    if args.channel:
        launch_kwargs["channel"] = args.channel
    if args.executable_path:
        launch_kwargs["executable_path"] = args.executable_path
    if args.user_agent:
        launch_kwargs["user_agent"] = args.user_agent
    proxy_cfg = parse_proxy(args.proxy)
    if proxy_cfg:
        launch_kwargs["proxy"] = proxy_cfg

    results = []
    bu_browser = None
    context = None

    pw = await async_playwright().start()
    try:
        context = await pw.chromium.launch_persistent_context(profile_dir, **launch_kwargs)
        await context.add_init_script(stealth_code)

        if args.cookies and os.path.exists(args.cookies):
            with open(args.cookies, "r", encoding = "utf-8") as f:
                cookies_data = json.load(f)
            if isinstance(cookies_data, list):
                await context.add_cookies(cookies_data)

        wait_for_cdp(CDP_URL)
        print(f"Browser launched over CDP at {CDP_URL}", flush = True)

        bu_browser = Browser(cdp_url = CDP_URL, keep_alive = True)

        for idx, url in enumerate(urls, start = 1):
            CURRENT_URL = url
            print(f"\n[{idx}/{len(urls)}] Processing {url}", flush = True)

            agent_success = False
            final_result = None
            error_msg = None

            try:
                agent = Agent(
                    task = build_task_prompt(url),
                    llm = llm_str,
                    browser = bu_browser,
                    tools = tools,
                )
                run_res = await agent.run(max_steps = args.max_steps, timeout = args.timeout)
                if hasattr(run_res, "final_result"):
                    final_result = run_res.final_result() if callable(run_res.final_result) else run_res.final_result
                if hasattr(run_res, "success"):
                    agent_success = bool(run_res.success)
                if hasattr(run_res, "error") and run_res.error:
                    error_msg = str(run_res.error)
            except Exception as e:
                error_msg = str(e)
                print(f"[{url}] Agent error: {e}", flush = True)

            # Independent ground-truth verification over CDP
            cart = await read_magento_cart_over_cdp(CDP_URL, url)
            site_info = await inspect_site_over_cdp(CDP_URL, url)

            platform = detect_platform_from_text(final_result, site_info["platform"])
            if cart["found"] and platform == "unknown":
                platform = "magento"

            cf_blocked = site_info["cloudflare_blocked"] or (
                not cart["in_cart"] and agent_reported_cf_block(final_result)
            )

            screenshot_path = None
            if cart["in_cart"]:
                status = "ok"
                cf_blocked = False
                domain = re.sub(r"[^a-zA-Z0-9.-]+", "_", get_base_host(url) or "site")
                shot_file = os.path.join(args.screenshot_dir, f"{idx:02d}_{domain}.png")
                screenshot_path = await capture_checkout_screenshot(CDP_URL, url, shot_file)
            elif cf_blocked:
                status = "blocked_cloudflare"
            elif platform not in ("magento", "unknown"):
                status = "platform_mismatch"
            elif error_msg:
                status = "error"
            else:
                status = "cart_not_verified"

            entry = {
                "url": url,
                "platform": platform,
                "cloudflare": cf_blocked,
                "cf_markers": site_info["cf_markers"],
                "status": status,
                "agent_success": agent_success,
                "error": error_msg,
                "final_result": final_result,
                "cart": cart,
                "screenshot": screenshot_path,
            }
            results.append(entry)
            print(
                f"[{url}] status = {status}, platform = {platform}, "
                f"cloudflare = {cf_blocked}, in_cart = {cart['in_cart']}, screenshot = {screenshot_path}",
                flush = True,
            )

            if is_fatal_llm_error(error_msg):
                print("Stopping early due to fatal LLM API error", flush = True)
                break

            if args.stop_on_success and status == "ok":
                print("Stopping early due to --stop-on-success", flush = True)
                break

            if args.delay > 0 and idx < len(urls):
                print(f"Waiting {args.delay}s before next URL...", flush = True)
                await asyncio.sleep(args.delay)

    finally:
        if bu_browser is not None:
            try:
                await bu_browser.stop()
            except Exception:
                pass
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        await pw.stop()
        if temp_profile and os.path.exists(temp_profile):
            shutil.rmtree(temp_profile, ignore_errors = True)

    with open(args.output, "w", encoding = "utf-8") as f:
        json.dump(results, f, indent = 2, ensure_ascii = False)
    print(f"\nSaved results to {args.output}", flush = True)


def main():
    args = parse_args()
    asyncio.run(run_all(args))


if __name__ == "__main__":
    main()