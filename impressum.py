import json
import os
import re
import time
from enum import IntEnum
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

MAX_TEXT_CHARS = 8000
HEAD_MARGIN = 100
TAIL_MARGIN = 400
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class CompanyStatus(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


SYSTEM_PROMPT = """You extract legally required company information ("Impressum" / "Imprint") from German-language website text.

Return ONLY a valid JSON object (no markdown fences, no commentary) that parses with json.loads. The JSON must have exactly these keys:
{
  "company_name": "<string or null>",
  "postal_address": {
    "street": "<string or null>",
    "house_no": "<string or null>",
    "postcode": "<string or null>",
    "city": "<string or null>",
    "country": "<string or null>"
  },
  "handelsregister": "<string or null>",
  "vat_number": "<string or null>",
  "phone": "<string or null>",
  "email": "<string or null>",
  "responsible_person": "<string or null>"
}

Rules:
- Extract ONLY information actually present in the text; use null when absent.
- Do not invent or guess values.
- phone: keep the international format when possible (e.g. +49 ...).
- vat_number: German VAT ids look like DE followed by 9 digits.
- email: lowercase.
- responsible_person: the named person or role legally responsible for the content (e.g. Geschaeftsfuehrer, Vorstand, "inhaltlich verantwortlich").
- Output valid JSON only."""


HEAD_RE = re.compile(
    r"(?:angaben\s+gem(?:ä|ae|a)ß\s*§\s*5\s*(?:tmg|ddg)|impressum|imprint|diensteanbieter|anbieter)",
    re.IGNORECASE,
)

TAIL_PATTERNS = [
    re.compile(r"(?:\+49|0049)[\s\-./()0-9]{5,}"),
    re.compile(r"\bDE\s?\d{9}\b", re.IGNORECASE),
    re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"),
    re.compile(r"\b(?:HRB|HRA)\s?\d+|Registergericht|Amtsgericht", re.IGNORECASE),
    re.compile(
        r"Verantwortlich|Vertreten\s+durch|Gesch(?:ä|ae)ftsf(?:ü|ue)hrer|Inhaltlich\s+verantwortlich",
        re.IGNORECASE,
    ),
]

NOISE_LINE_RE = re.compile(
    r"^(?:datenschutz(?:erklärung)?|agb|menü|menu|cookie(?:s|[\s\-].*)?|akzeptieren|"
    r"alle\s+akzeptieren|ablehnen|deutsch|english|français|español|"
    r"©\s*\d{4}.*|copyright\s*\d{4}.*|impressum|imprint)$",
    re.IGNORECASE,
)


def normalize_url(raw_url):
    if not raw_url:
        return None
    url = raw_url.strip()
    if not url:
        return None
    if not urlparse(url).scheme:
        url = "https://" + url
    return url


def fetch_html(url, timeout = 20):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    }
    resp = requests.get(url, headers = headers, timeout = timeout)
    resp.raise_for_status()
    if not resp.encoding:
        resp.encoding = resp.apparent_encoding
    return resp.url, resp.text


def make_soup(html):
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def find_impressum_link(html, base_url):
    soup = make_soup(html)
    links = soup.find_all("a", href = True)

    for a in links:
        text = a.get_text(" ", strip = True).lower()
        if text in ("impressum", "imprint"):
            return urljoin(base_url, a["href"].strip())

    for a in links:
        href = a["href"].strip()
        if "impressum" in href.lower() or "imprint" in href.lower():
            return urljoin(base_url, href)

    return None


def extract_visible_text(html):
    soup = make_soup(html)
    for tag in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "form"]):
        tag.decompose()

    lines = []
    for line in soup.get_text(separator = "\n").splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def clean_boilerplate(text):
    result = []
    saw_title = False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.lower() in ("impressum", "imprint"):
            if not saw_title:
                saw_title = True
                result.append(s)
            continue
        if NOISE_LINE_RE.match(s):
            continue
        result.append(s)
    return "\n".join(result)


def has_strong_signal(text):
    for pattern in TAIL_PATTERNS[:4]:
        if pattern.search(text):
            return True
    return False


def optimize_text(text, max_chars = MAX_TEXT_CHARS, company_name = ""):
    before_chars = len(text)
    before_tokens = before_chars // 4

    if before_chars <= max_chars:
        print(f"[{company_name}] Text under limit: {before_chars} chars (~{before_tokens} tokens)")
        return text

    cleaned = clean_boilerplate(text)

    head_match = HEAD_RE.search(cleaned)
    head_start = max(0, head_match.start() - HEAD_MARGIN) if head_match else 0

    last_tail = -1
    for pattern in TAIL_PATTERNS:
        for m in pattern.finditer(cleaned):
            if m.end() > last_tail:
                last_tail = m.end()

    if last_tail > head_start:
        cut = cleaned[head_start : min(len(cleaned), last_tail + TAIL_MARGIN)]
    else:
        cut = cleaned[head_start:]

    ok_head = (head_match is None) or bool(HEAD_RE.search(cut))
    ok_signal = (not has_strong_signal(cleaned)) or has_strong_signal(cut)
    if not (ok_head and ok_signal):
        cut = cleaned

    if len(cut) > max_chars:
        half = max_chars // 2
        cut = cut[:half] + "\n...\n" + cut[-half:]

    after_chars = len(cut)
    after_tokens = after_chars // 4
    print(
        f"[{company_name}] Optimized text: {before_chars} -> {after_chars} chars "
        f"(~{before_tokens} -> ~{after_tokens} tokens)"
    )
    return cut


def call_deepseek(optimized_text, api_key = None, model = None, retries = 3):
    key = api_key or os.getenv("DEEPSEEK_API_KEY")
    if not key:
        raise RuntimeError("DEEPSEEK_API_KEY is not set")

    payload = {
        "model": model or os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Extract the Impressum data from the text below and return JSON:\n\n{optimized_text}",
            },
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "temperature": 0,
    }

    for attempt in range(1, retries + 1):
        resp = requests.post(
            DEEPSEEK_URL,
            headers = {"Authorization": f"Bearer {key}"},
            json = payload,
            timeout = 60,
        )
        resp.raise_for_status()
        content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")

        if content and content.strip():
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                print(f"DeepSeek invalid JSON (attempt {attempt})")
        else:
            print(f"DeepSeek empty response (attempt {attempt})")

        if attempt < retries:
            time.sleep(attempt)

    return None


def clean_val(val):
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def parse_result(data, csv_company_name):
    empty = {
        "legal_name": None,
        "postal_address": None,
        "handelsregister": None,
        "vat_number": None,
        "phone": None,
        "email": None,
        "responsible_person": None,
        "raw_json": None,
    }
    if not data or not isinstance(data, dict):
        return CompanyStatus.PARSING_FAILED, empty

    addr = data.get("postal_address")
    if not isinstance(addr, dict):
        addr = {}

    street = clean_val(addr.get("street"))
    house_no = clean_val(addr.get("house_no"))
    postcode = clean_val(addr.get("postcode"))
    city = clean_val(addr.get("city"))
    country = clean_val(addr.get("country"))

    company = clean_val(data.get("company_name"))
    handelsregister = clean_val(data.get("handelsregister"))
    vat_number = clean_val(data.get("vat_number"))
    phone = clean_val(data.get("phone"))
    email = clean_val(data.get("email"))
    if email:
        email = email.lower()
    responsible_person = clean_val(data.get("responsible_person"))

    fields_found = [
        company, street, house_no, postcode, city, country,
        handelsregister, vat_number, phone, email, responsible_person,
    ]
    if not any(fields_found):
        return CompanyStatus.PARSING_FAILED, empty

    if all([postcode, city, street, house_no]):
        status = CompanyStatus.OK
    else:
        status = CompanyStatus.ADDRESS_INCOMPLETE

    street_part = " ".join(p for p in (street, house_no) if p)
    city_part = " ".join(p for p in (postcode, city) if p)
    postal_address = ", ".join(p for p in (street_part, city_part, country) if p) or None

    return status, {
        "legal_name": company or csv_company_name,
        "postal_address": postal_address,
        "handelsregister": handelsregister,
        "vat_number": vat_number,
        "phone": phone,
        "email": email,
        "responsible_person": responsible_person,
        "raw_json": data,
    }