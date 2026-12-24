import random
import re


SUGGESTION_SELECTORS = [
    ".q-autocomplete-suggestion",
    ".q-autocomplete-suggestions .q-autocomplete-suggestion",
    ".qwfv-suggestion",
    ".qwfv-autocomplete li",
    ".qwfv-dropdown li",
    "[class*='qwfv'] [role='option']",
    "[class*='qwfv'] li",
    "[role='option']",
    "[role='listbox'] li",
    "[role='listbox'] > div",
    ".ui-autocomplete li",
    ".ui-menu-item",
    ".autocomplete-suggestions > div",
    ".autocomplete-suggestion",
    ".pac-item",
    "ul.dropdown-menu li",
]

COUNTRY_SELECTORS = [
    "form.form-shipping-address select[name='country_id']",
    "select[name='country_id']",
    "select[name*='country']",
    "select[id*='country']",
    "select[autocomplete='country']",
    "select[autocomplete='country-name']",
]

COUNTRY_INPUT_SELECTORS = [
    "input[name='country_id']",
    "input[name*='country']",
    "input[id*='country']",
]

POSTCODE_SELECTORS = [
    "form.form-shipping-address input[name='postcode']",
    "input[name='postcode']",
    "input[name*='postcode']",
    "input[name*='zip']",
    "input[id*='postcode']",
    "input[autocomplete='postal-code']",
]

CITY_SELECTORS = [
    "form.form-shipping-address input[name='city']",
    "input[name='city']",
    "input[name*='city']",
    "input[id*='city']",
    "input[autocomplete='address-level2']",
]

STREET_SELECTORS = [
    "form.form-shipping-address input[name='street[0]']",
    "input[name='street[0]']",
    "input[name='street']",
    "input[name*='street']",
    "input[id*='street']",
    "input[autocomplete='street-address']",
    "input[autocomplete='address-line1']",
]

HOUSE_NO_SELECTORS = [
    "input[name*='housenumber']",
    "input[name*='house_number']",
    "input[name*='house_no']",
    "input[name*='hausnummer']",
    "input[id*='housenumber']",
    "input[id*='house_number']",
    "input[id*='hausnummer']",
]


def normalize_text(text):
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def normalize_german_street(text):
    val = normalize_text(text)
    val = val.replace("ß", "ss")
    val = re.sub(r"str\.(?=\s|$)", "strasse", val)
    val = re.sub(r"str(?=\s|$)", "strasse", val)
    val = re.sub(r"[^a-z0-9äöü\s]", " ", val)
    return re.sub(r"\s+", " ", val).strip()


def suggestion_matches(option_text, target_text, is_street = False):
    opt = normalize_text(option_text)
    tgt = normalize_text(target_text)
    if not opt or not tgt:
        return False
    if opt == tgt:
        return True
    if is_street:
        n_opt = normalize_german_street(opt)
        n_tgt = normalize_german_street(tgt)
        return n_opt == n_tgt or n_opt.replace(" ", "") == n_tgt.replace(" ", "")
    return False


async def find_visible_locator(page, selectors, timeout = 3000):
    for sel in selectors:
        loc = page.locator(sel)
        try:
            count = await loc.count()
        except Exception:
            continue
        for i in range(min(count, 6)):
            item = loc.nth(i)
            try:
                if await item.is_visible():
                    return item
            except Exception:
                continue

    if selectors and timeout > 0:
        try:
            first = page.locator(selectors[0]).first
            await first.wait_for(state = "visible", timeout = timeout)
            return first
        except Exception:
            pass
    return None


async def find_separate_house_no_input(page):
    loc = await find_visible_locator(page, HOUSE_NO_SELECTORS, timeout = 0)
    if loc is not None:
        return loc

    street2 = page.locator("input[name='street[1]']").first
    try:
        if await street2.count() > 0 and await street2.is_visible():
            meta = await street2.evaluate(
                """el => {
                    const label = el.id ? document.querySelector(`label[for="${el.id}"]`) : null;
                    return [
                        el.placeholder || '',
                        el.getAttribute('aria-label') || '',
                        label ? label.innerText : ''
                    ].join(' ').toLowerCase();
                }"""
            )
            if any(k in meta for k in ("hausnummer", "house number", "house no", "hausnr", "nr.")):
                return street2
    except Exception:
        pass
    return None


async def move_and_click(page, locator, timeout = 10000):
    await locator.scroll_into_view_if_needed(timeout = timeout)
    box = await locator.bounding_box()
    if box:
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2
        await page.mouse.move(cx, cy, steps = 10)
    await locator.click(timeout = timeout)


async def wait_for_checkout_form(page, timeout = 20000):
    deadline_step = 500
    waited = 0
    while waited < timeout:
        postcode = await find_visible_locator(page, POSTCODE_SELECTORS, timeout = 0)
        street = await find_visible_locator(page, STREET_SELECTORS, timeout = 0)
        if postcode is not None or street is not None:
            target = street or postcode
            try:
                await target.evaluate("el => el.scrollIntoView({ block: 'center' })")
            except Exception:
                try:
                    await target.scroll_into_view_if_needed()
                except Exception:
                    pass
            try:
                await page.locator("input[qautocomplete='on']").first.wait_for(state = "visible", timeout = 4500)
            except Exception:
                pass
            return True
        await page.wait_for_timeout(deadline_step)
        waited += deadline_step
    return False


async def set_country_deutschland(page):
    select_loc = await find_visible_locator(page, COUNTRY_SELECTORS, timeout = 5000)
    if select_loc is not None:
        await select_loc.scroll_into_view_if_needed()
        box = await select_loc.bounding_box()
        if box:
            await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, steps = 10)
        selected = False
        for opt in ({"value": "DE"}, {"label": "Deutschland"}, {"label": "Germany"}):
            try:
                await select_loc.select_option(**opt)
                selected = True
                break
            except Exception:
                continue

        if not selected:
            val = await select_loc.evaluate(
                """el => {
                    for (const o of el.options) {
                        const t = (o.textContent || '').trim().toLowerCase();
                        if (o.value === 'DE' || t === 'deutschland' || t === 'germany' || t.includes('deutschland')) {
                            return o.value;
                        }
                    }
                    return null;
                }"""
            )
            if val:
                await select_loc.select_option(value = val)

        await page.wait_for_timeout(300)
        confirmed = await select_loc.evaluate(
            """el => {
                const o = el.options[el.selectedIndex];
                return { value: el.value || '', label: o ? (o.textContent || '').trim() : '' };
            }"""
        )
        ok = (
            confirmed.get("value", "").upper() == "DE"
            or "deutschland" in confirmed.get("label", "").lower()
            or "germany" in confirmed.get("label", "").lower()
        )
        return ok, confirmed.get("label") or confirmed.get("value") or ""

    input_loc = await find_visible_locator(page, COUNTRY_INPUT_SELECTORS, timeout = 2000)
    if input_loc is not None:
        await move_and_click(page, input_loc)
        await input_loc.fill("")
        await page.keyboard.type("Deutschland", delay = 60)
        await page.wait_for_timeout(600)
        opt = await find_matching_suggestion(page, input_loc, "Deutschland", is_street = False)
        if opt is not None:
            await move_and_click(page, opt)
            await page.wait_for_timeout(300)
        val = (await input_loc.input_value()).strip()
        ok = "deutschland" in val.lower() or "germany" in val.lower() or val.upper() == "DE"
        return ok, val

    return False, ""


async def find_matching_suggestion(page, input_loc, target_value, is_street = False):
    for sel in SUGGESTION_SELECTORS:
        loc = page.locator(sel)
        try:
            count = await loc.count()
        except Exception:
            continue
        for i in range(min(count, 40)):
            item = loc.nth(i)
            try:
                if not await item.is_visible():
                    continue
                val_attr = (await item.get_attribute("val") or "").strip()
                text = (await item.inner_text()).strip()
            except Exception:
                continue
            if (val_attr and suggestion_matches(val_attr, target_value, is_street = is_street)) or suggestion_matches(text, target_value, is_street = is_street):
                return item

    try:
        input_box = await input_loc.bounding_box()
    except Exception:
        input_box = None

    if input_box:
        try:
            match_coords = await page.evaluate(
                """({ rect, target, isStreet }) => {
                    const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    const normStreet = s => norm(s)
                        .replace(/ß/g, 'ss')
                        .replace(/str\\.(?=\\s|$)/g, 'strasse')
                        .replace(/str(?=\\s|$)/g, 'strasse')
                        .replace(/[^a-z0-9äöü\\s]/g, ' ')
                        .replace(/\\s+/g, ' ')
                        .trim();
                    const tNorm = norm(target);
                    const tStreet = normStreet(target);
                    const tStreetCompact = tStreet.replace(/\\s+/g, '');

                    const nodes = document.querySelectorAll('li, [role="option"], .q-autocomplete-suggestion, .dropdown-item, div, span, a');
                    for (const el of nodes) {
                        if (el.children.length > 2) continue;
                        const style = window.getComputedStyle(el);
                        if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 20 || r.height < 12 || r.height > 80) continue;
                        const nearY = r.top >= rect.bottom - 6 && r.top <= rect.bottom + 360;
                        const nearX = r.left >= rect.left - 80 && r.left <= rect.right + 80;
                        if (!nearY || !nearX) continue;
                        const valAttr = (el.getAttribute('val') || '').trim();
                        const txt = (el.innerText || el.textContent || '').trim();
                        const candidates = [valAttr, txt].filter(Boolean);
                        for (const c of candidates) {
                            if (c.length > 120) continue;
                            const cStreet = normStreet(c);
                            const matched = norm(c) === tNorm || (isStreet && (cStreet === tStreet || cStreet.replace(/\\s+/g, '') === tStreetCompact));
                            if (matched) {
                                return { x: r.left + r.width / 2, y: r.top + r.height / 2, text: c };
                            }
                        }
                    }
                    return null;
                }""",
                {"rect": input_box, "target": target_value, "isStreet": is_street},
            )
            if match_coords:
                return match_coords
        except Exception:
            pass

    return None


async def click_suggestion(page, suggestion):
    if isinstance(suggestion, dict) and "x" in suggestion and "y" in suggestion:
        await page.mouse.move(suggestion["x"], suggestion["y"], steps = 10)
        await page.mouse.click(suggestion["x"], suggestion["y"])
    else:
        await move_and_click(page, suggestion)


async def type_by_letters_and_select(page, input_loc, target_value, is_street = False, min_pause_ms = 500, max_pause_ms = 700):
    await move_and_click(page, input_loc)
    await input_loc.fill("")
    await page.wait_for_timeout(150)

    for ch in target_value:
        await page.keyboard.type(ch)
        pause = random.randint(min_pause_ms, max_pause_ms)
        await page.wait_for_timeout(pause)

        suggestion = await find_matching_suggestion(page, input_loc, target_value, is_street = is_street)
        if suggestion is not None:
            await click_suggestion(page, suggestion)
            await page.wait_for_timeout(400)
            return True

    await page.wait_for_timeout(500)
    suggestion = await find_matching_suggestion(page, input_loc, target_value, is_street = is_street)
    if suggestion is not None:
        await click_suggestion(page, suggestion)
        await page.wait_for_timeout(400)
        return True

    return False


async def poll_city_autofill(page, city_loc, max_wait_ms = 2500, tick_ms = 150):
    waited = 0
    while waited < max_wait_ms:
        try:
            val = (await city_loc.input_value()).strip()
            if val:
                return val
        except Exception:
            pass
        await page.wait_for_timeout(tick_ms)
        waited += tick_ms
    return ""


async def run_address_entry_scenario(page, address):
    postcode_val = str(address["postcode"]).strip()
    city_val = str(address["city"]).strip()
    street_val = str(address["street"]).strip()
    house_no_val = str(address["house_no"]).strip()

    outcome = {
        "country": None,
        "country_confirmed": False,
        "city_autofilled": False,
        "city_suggested": False,
        "street_suggested": False,
        "house_no_separate_field": False,
    }

    country_ok, country_label = await set_country_deutschland(page)
    outcome["country"] = country_label or "Deutschland"
    outcome["country_confirmed"] = country_ok
    if not country_ok:
        raise RuntimeError(f"Could not set/confirm country = Deutschland (got: {country_label!r})")
    await page.wait_for_timeout(400)

    city_loc = await find_visible_locator(page, CITY_SELECTORS, timeout = 5000)
    if city_loc is not None and (await city_loc.input_value()).strip():
        await city_loc.fill("")
    street_loc = await find_visible_locator(page, STREET_SELECTORS, timeout = 5000)
    if street_loc is not None and (await street_loc.input_value()).strip():
        await street_loc.fill("")

    postcode_loc = await find_visible_locator(page, POSTCODE_SELECTORS, timeout = 5000)
    if postcode_loc is None:
        raise RuntimeError("Postcode input not found on checkout form")
    await move_and_click(page, postcode_loc)
    await postcode_loc.fill("")
    await page.keyboard.type(postcode_val, delay = 120)

    await page.wait_for_timeout(300)

    if city_loc is None:
        city_loc = await find_visible_locator(page, CITY_SELECTORS, timeout = 5000)
    if city_loc is None:
        raise RuntimeError("City input not found on checkout form")

    autofilled_city = await poll_city_autofill(page, city_loc, max_wait_ms = 2500, tick_ms = 150)
    if autofilled_city:
        outcome["city_autofilled"] = True
        print(f"City autofilled by extension: {autofilled_city}", flush = True)
    else:
        outcome["city_suggested"] = await type_by_letters_and_select(
            page,
            city_loc,
            city_val,
            is_street = False,
            min_pause_ms = 500,
            max_pause_ms = 700,
        )

    await page.wait_for_timeout(400)

    if street_loc is None:
        street_loc = await find_visible_locator(page, STREET_SELECTORS, timeout = 5000)
    if street_loc is None:
        raise RuntimeError("Street input not found on checkout form")

    outcome["street_suggested"] = await type_by_letters_and_select(
        page,
        street_loc,
        street_val,
        is_street = True,
        min_pause_ms = 500,
        max_pause_ms = 700,
    )
    await page.wait_for_timeout(300)

    house_loc = await find_separate_house_no_input(page)
    if house_loc is not None:
        outcome["house_no_separate_field"] = True
        await move_and_click(page, house_loc)
        await house_loc.fill("")
        await page.keyboard.type(house_no_val, delay = 100)
    else:
        raw_street = await street_loc.input_value()
        current_street = raw_street.strip()
        if not current_street.lower().endswith(house_no_val.lower()):
            await move_and_click(page, street_loc)
            await page.keyboard.press("End")
            suffix = house_no_val if raw_street.endswith(" ") else " " + house_no_val
            await page.keyboard.type(suffix, delay = 100)

    await page.wait_for_timeout(1200)
    return outcome