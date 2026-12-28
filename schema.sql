CREATE TABLE IF NOT EXISTS companies (
    id                 SERIAL PRIMARY KEY,
    company_name       TEXT NOT NULL UNIQUE,
    language           TEXT,
    country            TEXT,
    postcode           TEXT,
    city               TEXT,
    street             TEXT,
    house_no           TEXT,
    web                TEXT,
    status             INTEGER,
    impressum_url      TEXT,
    legal_name         TEXT,
    postal_address     TEXT,
    handelsregister    TEXT,
    vat_number         TEXT,
    phone              TEXT,
    email              TEXT,
    responsible_person TEXT,
    raw_json           JSONB,
    link_token         TEXT UNIQUE,
    video_opened       INTEGER NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE companies
    ADD COLUMN IF NOT EXISTS link_token TEXT UNIQUE,
    ADD COLUMN IF NOT EXISTS video_opened INTEGER NOT NULL DEFAULT 0;