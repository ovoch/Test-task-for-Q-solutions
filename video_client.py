import os
import time


def UploadVideo(server_url: str, video_path: str, company_name: str, wait_zoom: bool = True) -> str:
    import requests

    base = server_url.rstrip("/")
    sidecar_path = f"{video_path}.zoom.json"

    with open(video_path, "rb") as video_file:
        files = {"file": (os.path.basename(video_path), video_file)}
        if os.path.exists(sidecar_path):
            with open(sidecar_path, "rb") as sidecar_file:
                files["sidecar"] = (os.path.basename(sidecar_path), sidecar_file)
                response = requests.post(
                    f"{base}/upload",
                    files = files,
                    data = {"company_name": company_name},
                    timeout = 120,
                )
        else:
            response = requests.post(
                f"{base}/upload",
                files = files,
                data = {"company_name": company_name},
                timeout = 120,
            )

    response.raise_for_status()
    data = response.json()

    if wait_zoom and data.get("job_id"):
        job_url = f"{base}/jobs/{data['job_id']}"
        for _ in range(90):
            job = requests.get(job_url, timeout = 30)
            job.raise_for_status()
            job_data = job.json()
            if job_data["status"] == "done":
                return job_data["processed_video_url"]
            if job_data["status"] == "failed":
                raise RuntimeError(f"Zoom job failed: {job_data.get('error')}")
            time.sleep(2)
        raise TimeoutError(f"Job #{data['job_id']} timed out")

    return data["video_url"]


def GetVideoURL(server_url: str, company_name: str) -> str:
    import requests

    get_url = f"{server_url.rstrip('/')}/get_video_url"
    response = requests.get(get_url, params = {"company_name": company_name}, timeout = 30)
    response.raise_for_status()
    data = response.json()
    return data.get("processed_video_url") or data["video_url"]