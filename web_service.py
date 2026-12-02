import os
import re
import time
from urllib.parse import quote, urlsplit, urlunsplit
from flask import Flask, g, jsonify, request, send_from_directory
from sqlalchemy import Column, DateTime, ForeignKey, Integer, Text, create_engine, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import declarative_base, sessionmaker
from apply_zoom import apply_zoom

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOADS_DIR = os.path.join(BASE_DIR, "uploads")
MEDIA_TYPES = {".webm": "video/webm", ".mp4": "video/mp4", ".ogv": "video/ogg"}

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


def init_db():
    for attempt in range(1, 31):
        try:
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE videos ADD COLUMN IF NOT EXISTS sidecar_path TEXT"))
                conn.execute(text("ALTER TABLE videos ADD COLUMN IF NOT EXISTS processed_video_url TEXT"))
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


os.makedirs(UPLOADS_DIR, exist_ok = True)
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


if __name__ == "__main__":
    app.run(host = os.getenv("FLASK_HOST", "0.0.0.0"), port = int(os.getenv("FLASK_PORT", "8000")))