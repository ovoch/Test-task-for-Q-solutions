import csv
import hashlib
import hmac
import io
import math
import os
import re
import time
from urllib.parse import quote, urlsplit, urlunsplit
import psycopg2
from flask import Flask, g, jsonify, render_template_string, request, send_from_directory
from sqlalchemy import Column, DateTime, ForeignKey, Integer, Text, create_engine, func, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import declarative_base, sessionmaker
from apply_zoom import apply_zoom

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOADS_DIR = os.path.join(BASE_DIR, "uploads")
MEDIA_TYPES = {".webm": "video/webm", ".mp4": "video/mp4", ".ogv": "video/ogg"}

UPLOAD_FORM_HTML = """
<!doctype html>
<html>
<head><meta charset="utf-8"><title>Upload Companies</title></head>
<body>
  <h2>Upload Companies CSV</h2>
  <form method="post" action="/upload_companies" enctype="multipart/form-data">
    <input type="file" name="file" accept=".csv" required>
    <button type="submit">Upload</button>
  </form>
  <p><a href="/companies">Show all companies (JSON)</a></p>
</body>
</html>
"""

WATCH_HTML = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{{ company_name }} — video</title>
</head>
<body>
  <video id="player" width="640" height="360" controls>
    <source src="{{ video_url }}" type="{{ mime_type }}">
    Your browser does not support HTML5 video.
  </video>
  <div id="endscreen" hidden>
    <a href="https://demo.magento.qaddress.com" target="_blank" rel="noopener">
      Try our Demo Shop
    </a>
  </div>
  <script>
    const TOKEN_FROM_URL = {{ token | tojson }};
    let watched = 0;
    let lastTs = null;
    let lastReported = 0;
    const video = document.getElementById('player');

    function startTimer() {
      if (lastTs === null && !video.paused && !video.ended) {
        lastTs = Date.now();
      }
    }

    function stopTimer() {
      if (lastTs !== null) {
        watched += (Date.now() - lastTs) / 1000;
        lastTs = null;
      }
    }

    function report() {
      stopTimer();
      const rounded = Math.round(watched * 10) / 10;
      if (rounded <= 0 || rounded === lastReported) {
        return;
      }
      lastReported = rounded;
      const payload = JSON.stringify({ token: TOKEN_FROM_URL, seconds: rounded });
      if (navigator.sendBeacon) {
        const blob = new Blob([payload], { type: 'application/json' });
        navigator.sendBeacon('/watch_progress', blob);
      } else {
        fetch('/watch_progress', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: payload,
          keepalive: true
        });
      }
    }

    function showEndScreen() {
      document.getElementById('endscreen').hidden = false;
    }

    video.addEventListener('play', startTimer);
    video.addEventListener('playing', startTimer);
    video.addEventListener('pause', stopTimer);
    video.addEventListener('seeking', stopTimer);
    video.addEventListener('waiting', stopTimer);
    video.addEventListener('ended', () => {
      report();
      showEndScreen();
    });
    window.addEventListener('pagehide', report);
    window.addEventListener('beforeunload', report);
  </script>
</body>
</html>
"""

DATABASE_URL = URL.create(
    "postgresql+psycopg2",
    username = os.getenv("DB_USER"),
    password = os.getenv("DB_PASSWORD"),
    host = os.getenv("DB_HOST", "localhost"),
    port = int(os.getenv("DB_PORT", "5432")),
    database = os.getenv("DB_NAME"),
)

engine = create_engine(DATABASE_URL, pool_pre_ping = True)
SessionLocal = sessionmaker(bind = engine, expire_on_commit = False)
Base = declarative_base()


class Video(Base):
    __tablename__ = "videos"

    id = Column(Integer, primary_key = True, autoincrement = True)
    company_name = Column(Text, nullable = False, unique = True)
    file_path = Column(Text, nullable = False)
    video_url = Column(Text, nullable = False)
    sidecar_path = Column(Text, nullable = True)
    processed_video_url = Column(Text, nullable = True)
    created_at = Column(DateTime(timezone = True), nullable = False, server_default = func.now())
    updated_at = Column(DateTime(timezone = True), nullable = False, server_default = func.now())


class VideoJob(Base):
    __tablename__ = "video_jobs"

    id = Column(Integer, primary_key = True, autoincrement = True)
    video_id = Column(Integer, ForeignKey("videos.id", ondelete = "CASCADE"), nullable = False)
    status = Column(Text, nullable = False, default = "pending")
    error = Column(Text, nullable = True)
    created_at = Column(DateTime(timezone = True), nullable = False, server_default = func.now())
    updated_at = Column(DateTime(timezone = True), nullable = False, server_default = func.now())


class Company(Base):
    __tablename__ = "companies"

    id = Column(Integer, primary_key = True, autoincrement = True)
    company_name = Column(Text, nullable = False, unique = True)
    language = Column(Text, nullable = True)
    country = Column(Text, nullable = True)
    postcode = Column(Text, nullable = True)
    city = Column(Text, nullable = True)
    street = Column(Text, nullable = True)
    house_no = Column(Text, nullable = True)
    web = Column(Text, nullable = True)
    status = Column(Integer, nullable = True)
    impressum_url = Column(Text, nullable = True)
    legal_name = Column(Text, nullable = True)
    postal_address = Column(Text, nullable = True)
    handelsregister = Column(Text, nullable = True)
    vat_number = Column(Text, nullable = True)
    phone = Column(Text, nullable = True)
    email = Column(Text, nullable = True)
    responsible_person = Column(Text, nullable = True)
    raw_json = Column(JSONB, nullable = True)
    link_token = Column(Text, nullable = True, unique = True)
    video_opened = Column(Integer, nullable = False, server_default = text("0"))
    created_at = Column(DateTime(timezone = True), nullable = False, server_default = func.now())
    updated_at = Column(DateTime(timezone = True), nullable = False, server_default = func.now())


class VideoRepository:
    def __init__(self, session):
        self.session = session

    def get_by_id(self, video_id):
        return self.session.execute(select(Video).where(Video.id == video_id)).scalar_one_or_none()

    def get_by_company_name(self, company_name):
        return self.session.execute(select(Video).where(Video.company_name == company_name)).scalar_one_or_none()

    def get_all(self):
        return self.session.execute(select(Video).order_by(Video.id)).scalars().all()

    def upsert(self, company_name, file_path, video_url, sidecar_path = None):
        stmt = insert(Video).values(
            company_name = company_name,
            file_path = file_path,
            video_url = video_url,
            sidecar_path = sidecar_path,
            processed_video_url = None,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements = ["company_name"],
            set_ = {
                "file_path": stmt.excluded.file_path,
                "video_url": stmt.excluded.video_url,
                "sidecar_path": stmt.excluded.sidecar_path,
                "processed_video_url": None,
                "updated_at": func.now(),
            },
        ).returning(Video.id)
        video_id = self.session.execute(stmt).scalar_one()
        self.session.commit()
        return video_id

    def create_job(self, video_id):
        job = VideoJob(video_id = video_id, status = "pending")
        self.session.add(job)
        self.session.commit()
        return job

    def get_job(self, job_id):
        return self.session.execute(select(VideoJob).where(VideoJob.id == job_id)).scalar_one_or_none()

    def claim_next_job(self):
        job = self.session.execute(
            select(VideoJob)
            .where(VideoJob.status == "pending")
            .order_by(VideoJob.id)
            .with_for_update(skip_locked = True)
            .limit(1)
        ).scalar_one_or_none()
        if job is None:
            return None
        job.status = "processing"
        job.updated_at = func.now()
        self.session.commit()
        return job.id


class CompanyRepository:
    def __init__(self, session):
        self.session = session

    def get_all(self, status = None):
        stmt = select(Company)
        if status is not None:
            stmt = stmt.where(Company.status == status)
        stmt = stmt.order_by(Company.id)
        return self.session.execute(stmt).scalars().all()

    def get_by_name(self, company_name):
        return self.session.execute(
            select(Company).where(Company.company_name == company_name)
        ).scalar_one_or_none()

    def upsert_csv_rows(self, rows):
        imported = 0
        updated = 0
        total_rows = 0

        for row in rows:
            clean = {
                (k.strip() if k else ""): (v.strip() if v else "")
                for k, v in row.items()
            }
            name = clean.get("Company Name")
            if not name:
                continue

            total_rows += 1
            stmt = insert(Company).values(
                company_name = name,
                language = clean.get("Language") or None,
                country = clean.get("Country") or None,
                postcode = clean.get("Postcode") or None,
                city = clean.get("City") or None,
                street = clean.get("Street") or None,
                house_no = clean.get("HouseNo") or None,
                web = clean.get("Web") or None,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements = ["company_name"],
                set_ = {
                    "language": stmt.excluded.language,
                    "country": stmt.excluded.country,
                    "postcode": stmt.excluded.postcode,
                    "city": stmt.excluded.city,
                    "street": stmt.excluded.street,
                    "house_no": stmt.excluded.house_no,
                    "web": stmt.excluded.web,
                    "updated_at": func.now(),
                },
            ).returning(text("(xmax = 0)"))

            was_inserted = self.session.execute(stmt).scalar_one()
            if was_inserted:
                imported += 1
            else:
                updated += 1

        self.session.commit()
        return imported, updated, total_rows


def init_db():
    schema_path = os.path.join(BASE_DIR, "schema.sql")
    for attempt in range(1, 31):
        try:
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE videos ADD COLUMN IF NOT EXISTS sidecar_path TEXT"))
                conn.execute(text("ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_video_url TEXT"))
                if os.path.exists(schema_path):
                    with open(schema_path, "r", encoding = "utf-8") as f:
                        conn.execute(text(f.read()))
            return
        except SQLAlchemyError as e:
            print(f"Database is not ready ({attempt}/30): {e}", flush = True)
            time.sleep(2)
    raise RuntimeError("Database is not available")


def get_db():
    if "db" not in g:
        g.db = SessionLocal()
    return g.db


def make_filename(company_name, original_name):
    safe_name = re.sub(r"[^\w\-]+", "_", company_name).strip("_")
    if not safe_name:
        safe_name = "video"
    extension = os.path.splitext(original_name or "")[1].lower()
    if extension not in MEDIA_TYPES:
        extension = ".webm"
    return safe_name + extension


def build_video_url(filename):
    return f"{request.host_url}media/{quote(filename)}"


def build_processed_url(original_video_url, filename):
    parts = urlsplit(original_video_url)
    return urlunsplit((parts.scheme, parts.netloc, f"/media/{quote(filename)}", "", ""))


def run_job(session, job_id):
    repo = VideoRepository(session)
    job = repo.get_job(job_id)
    video = repo.get_by_id(job.video_id)

    try:
        out_path, _ = apply_zoom(video.file_path, sidecar_path = video.sidecar_path)
        os.chmod(out_path, 0o644)
        video.processed_video_url = build_processed_url(video.video_url, os.path.basename(out_path))
        video.updated_at = func.now()
        job.status = "done"
        job.error = None
        job.updated_at = func.now()
        session.commit()
        return job, video
    except Exception as e:
        job.status = "failed"
        job.error = str(e)
        job.updated_at = func.now()
        session.commit()
        raise


def job_to_dict(job, video):
    return {
        "job_id": job.id,
        "video_id": job.video_id,
        "company_name": video.company_name if video else None,
        "status": job.status,
        "error": job.error,
        "video_url": video.video_url if video else None,
        "processed_video_url": video.processed_video_url if video else None,
    }


def company_to_dict(company):
    return {
        "id": company.id,
        "company_name": company.company_name,
        "language": company.language,
        "country": company.country,
        "postcode": company.postcode,
        "city": company.city,
        "street": company.street,
        "house_no": company.house_no,
        "web": company.web,
        "status": company.status,
        "impressum_url": company.impressum_url,
        "legal_name": company.legal_name,
        "postal_address": company.postal_address,
        "handelsregister": company.handelsregister,
        "vat_number": company.vat_number,
        "phone": company.phone,
        "email": company.email,
        "responsible_person": company.responsible_person,
        "raw_json": company.raw_json,
        "link_token": company.link_token,
        "video_opened": company.video_opened,
        "created_at": company.created_at.isoformat() if company.created_at else None,
        "updated_at": company.updated_at.isoformat() if company.updated_at else None,
    }


def get_pg_conn():
    return psycopg2.connect(
        host = os.getenv("DB_HOST", "localhost"),
        port = int(os.getenv("DB_PORT", "5432")),
        dbname = os.getenv("DB_NAME", "videos"),
        user = os.getenv("DB_USER", "video_user"),
        password = os.getenv("DB_PASSWORD", ""),
    )


def generate_link_token(company_id, secret = None):
    key = secret if secret is not None else os.getenv("VIDEO_LINK_SECRET", "")
    if not key:
        raise RuntimeError("VIDEO_LINK_SECRET is not set")
    return hmac.new(key.encode("utf-8"), str(company_id).encode("utf-8"), hashlib.sha256).hexdigest()


os.makedirs(UPLOADS_DIR, exist_ok = True)
if os.getenv("SKIP_INIT_DB") != "1":
    init_db()

app = Flask(__name__)


@app.teardown_appcontext
def close_db(error):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@app.route("/upload", methods = ["POST"])
def upload_video():
    file = request.files.get("file")
    company_name = request.form.get("company_name", "").strip()
    if file is None or not company_name:
        return jsonify({"error": "file and company_name are required"}), 400

    filename = make_filename(company_name, file.filename)
    file_path = os.path.join(UPLOADS_DIR, filename)
    file.save(file_path)

    sidecar_file = request.files.get("sidecar")
    sidecar_path = f"{file_path}.zoom.json"
    if sidecar_file is not None:
        sidecar_file.save(sidecar_path)
    else:
        if os.path.exists(sidecar_path):
            os.remove(sidecar_path)
        sidecar_path = None

    video_url = build_video_url(filename)
    repo = VideoRepository(get_db())
    video_id = repo.upsert(company_name, file_path, video_url, sidecar_path)

    job_id = None
    status = "uploaded"
    if sidecar_path is not None:
        job = repo.create_job(video_id)
        job_id = job.id
        status = job.status

    return jsonify({
        "company_name": company_name,
        "video_url": video_url,
        "job_id": job_id,
        "status": status,
    })


@app.route("/jobs/<int:job_id>", methods = ["GET"])
def get_job(job_id):
    repo = VideoRepository(get_db())
    job = repo.get_job(job_id)
    if job is None:
        return jsonify({"error": "Job not found"}), 404
    video = repo.get_by_id(job.video_id)
    return jsonify(job_to_dict(job, video))


@app.route("/jobs/<int:job_id>/process", methods = ["POST"])
def process_job(job_id):
    session = get_db()
    job = session.execute(
        select(VideoJob).where(VideoJob.id == job_id).with_for_update()
    ).scalar_one_or_none()
    if job is None:
        return jsonify({"error": "Job not found"}), 404

    video = VideoRepository(session).get_by_id(job.video_id)
    if job.status == "done":
        return jsonify(job_to_dict(job, video))
    if job.status == "processing":
        return jsonify(job_to_dict(job, video)), 202

    job.status = "processing"
    job.error = None
    job.updated_at = func.now()
    session.commit()

    try:
        job, video = run_job(session, job_id)
        return jsonify(job_to_dict(job, video))
    except Exception as e:
        job = VideoRepository(session).get_job(job_id)
        return jsonify({"error": str(e), **job_to_dict(job, video)}), 500


@app.route("/get_video_url")
def get_video_url():
    company_name = request.args.get("company_name", "").strip()
    if not company_name:
        return jsonify({"error": "company_name is required"}), 400

    video = VideoRepository(get_db()).get_by_company_name(company_name)
    if video is None:
        return jsonify({"error": "Company not found"}), 404
    return jsonify({
        "company_name": video.company_name,
        "video_url": video.video_url,
        "processed_video_url": video.processed_video_url,
    })


@app.route("/media/<path:filename>")
def get_media(filename):
    extension = os.path.splitext(filename)[1].lower()
    return send_from_directory(UPLOADS_DIR, filename, mimetype = MEDIA_TYPES.get(extension, "video/webm"))


@app.route("/videos")
def get_videos():
    videos = VideoRepository(get_db()).get_all()
    return jsonify([
        {
            "id": video.id,
            "company_name": video.company_name,
            "file_path": video.file_path,
            "video_url": video.video_url,
            "processed_video_url": video.processed_video_url,
            "created_at": video.created_at.isoformat(),
            "updated_at": video.updated_at.isoformat(),
        }
        for video in videos
    ])


@app.route("/upload_companies", methods = ["GET", "POST"])
def upload_companies():
    if request.method == "GET":
        return render_template_string(UPLOAD_FORM_HTML)

    file = request.files.get("file")
    if file is None and request.files:
        file = next(iter(request.files.values()))
    if file is None or not file.filename:
        return jsonify({"error": "CSV file is required"}), 400

    csv_text = file.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(csv_text), delimiter = ";", quotechar = '"')
    imported, updated, total_rows = CompanyRepository(get_db()).upsert_csv_rows(reader)
    return jsonify({"imported": imported, "updated": updated, "total_rows": total_rows})


@app.route("/companies", methods = ["GET"])
def list_companies():
    status_arg = request.args.get("status")
    status_val = None
    if status_arg is not None and status_arg != "":
        try:
            status_val = int(status_arg)
        except ValueError:
            return jsonify({"error": "status must be an integer"}), 400

    companies = CompanyRepository(get_db()).get_all(status = status_val)
    return jsonify([company_to_dict(c) for c in companies])


@app.route("/companies/<path:company_name>", methods = ["GET"])
def get_company(company_name):
    company = CompanyRepository(get_db()).get_by_name(company_name)
    if company is None:
        return jsonify({"error": "Company not found"}), 404
    return jsonify(company_to_dict(company))


@app.route("/watch", methods = ["GET"])
def watch_video():
    token = (request.args.get("id") or "").strip()
    if not token:
        return "id parameter is required", 400

    conn = get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.id, c.company_name, v.video_url
                FROM companies c
                JOIN videos v ON v.company_name = c.company_name
                WHERE c.link_token = %s
                """,
                (token,),
            )
            row = cur.fetchone()
    finally:
        conn.close()

    if not row or not row[2]:
        return "link invalid or unknown", 404

    company_name = row[1]
    video_url = row[2]
    extension = os.path.splitext(urlsplit(video_url).path)[1].lower()
    mime_type = MEDIA_TYPES.get(extension, "video/webm")
    return render_template_string(
        WATCH_HTML,
        company_name = company_name,
        video_url = video_url,
        mime_type = mime_type,
        token = token,
    )


@app.route("/watch_progress", methods = ["POST"])
def watch_progress():
    data = request.get_json(force = True, silent = True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400

    raw_token = data.get("token")
    token = raw_token.strip() if isinstance(raw_token, str) else ""
    if not token:
        return jsonify({"error": "token is required"}), 400

    raw_seconds = data.get("seconds")
    if isinstance(raw_seconds, bool) or raw_seconds is None:
        return jsonify({"error": "seconds must be a finite non-negative number"}), 400
    try:
        seconds = float(raw_seconds)
    except (TypeError, ValueError):
        return jsonify({"error": "seconds must be a finite non-negative number"}), 400

    if not math.isfinite(seconds) or seconds < 0:
        return jsonify({"error": "seconds must be a finite non-negative number"}), 400

    seconds = min(seconds, 86400.0)

    conn = get_pg_conn()
    try:
        if seconds <= 5.0:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM companies WHERE link_token = %s", (token,))
                if cur.fetchone() is None:
                    return jsonify({"error": "link invalid or unknown"}), 404
            return jsonify({"status": "ignored", "stored": False})

        stored_seconds = max(6, int(round(seconds)))
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE companies
                SET video_opened = GREATEST(video_opened, %s), updated_at = NOW()
                WHERE link_token = %s
                RETURNING video_opened
                """,
                (stored_seconds, token),
            )
            row = cur.fetchone()
            if row is None:
                return jsonify({"error": "link invalid or unknown"}), 404
        conn.commit()
        return jsonify({"status": "ok", "video_opened": row[0]})
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(host = os.getenv("FLASK_HOST", "0.0.0.0"), port = int(os.getenv("FLASK_PORT", "8000")))