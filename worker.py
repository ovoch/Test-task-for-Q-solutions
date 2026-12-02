import time
from web_service import SessionLocal, VideoRepository, init_db, run_job


def main():
    init_db()
    print("Worker started, waiting for jobs...", flush = True)

    while True:
        with SessionLocal() as session:
            job_id = VideoRepository(session).claim_next_job()

        if job_id is None:
            time.sleep(2)
            continue

        print(f"Processing job #{job_id}...", flush = True)
        try:
            with SessionLocal() as session:
                job, video = run_job(session, job_id)
                print(f"Job #{job.id} done: {video.processed_video_url}", flush = True)
        except Exception as e:
            print(f"Job #{job_id} failed: {e}", flush = True)


if __name__ == "__main__":
    main()