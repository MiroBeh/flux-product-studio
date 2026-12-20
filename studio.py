"""Edit product photos into on-brand scenes with the FLUX 3.1 Image API."""

import argparse
import base64
import csv
import io
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
import yaml
from PIL import Image, ImageOps

API_URL = "https://api.bfl.ai/v1/flux-3.1-image"
SCENES_FILE = Path(__file__).with_name("scenes.yaml")
RETRY_STATUS = {429, 500, 503}
MAX_RETRIES = 5
POLL_INTERVAL_S = 0.5
POLL_TIMEOUT_S = 180
MAX_INPUT_PX = 2048  # keeps the base64 upload small, far under the 20 MB per image limit
DONE = {"Ready", "Request Moderated", "Content Moderated", "Error", "Failed", "Task not found",
        "No Card Generated"}  # anything else (Pending, Reasoning, Generating) means keep polling
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


class OutOfCredits(Exception):
    """402 from the API: no point sending more jobs."""


def call_api(method, url, **kwargs):
    """Call the BFL API, retrying network errors, rate limits and server errors with backoff."""
    headers = {"x-key": os.environ["BFL_API_KEY"], "accept": "application/json"}
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.request(method, url, headers=headers, timeout=30, **kwargs)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == MAX_RETRIES - 1:
                raise
        else:
            if resp.status_code == 402:
                raise OutOfCredits(resp.text)
            if resp.status_code not in RETRY_STATUS:
                break
        time.sleep(2**attempt + random.random())
    resp.raise_for_status()
    return resp.json()


def encode_image(path):
    """Upright, at most MAX_INPUT_PX, re-saved as JPEG so EXIF (GPS) is not sent. Returns base64."""
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
    img.thumbnail((MAX_INPUT_PX, MAX_INPUT_PX))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=95)
    return base64.b64encode(buf.getvalue()).decode()


def poll(polling_url):
    """Poll until the job reaches a final status. Returns the last poll response."""
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while time.monotonic() < deadline:
        result = call_api("GET", polling_url)
        if result.get("status") in DONE:
            return result
        time.sleep(POLL_INTERVAL_S)
    return {"status": "Timeout"}


def new_row(image_path, scene, status=""):
    return {"input": image_path.name, "scene": scene,
            "status": status, "latency_s": "", "credits": "", "output": ""}


def run_job(image_path, scene, prompt, out_dir):
    """Submit one image x scene, wait for it, save the output. Returns a report row."""
    row = new_row(image_path, scene)
    start = time.monotonic()
    try:
        job = call_api("POST", API_URL, json={
            "prompt": prompt, "images": [encode_image(image_path)],
        })
        row["credits"] = job.get("cost", "")
        result = poll(job["polling_url"])
        row["status"] = result["status"]
        if result["status"] == "Ready":
            # The signed URL expires after 1 hour, so download right away.
            image = requests.get(result["result"]["sample"], timeout=60)
            image.raise_for_status()
            out_path = out_dir / f"{image_path.stem}_{scene}.jpg"
            out_path.write_bytes(image.content)
            row["output"] = out_path.name
    except requests.HTTPError as err:  # 400/422, or retries used up
        row["status"] = f"HTTP {err.response.status_code}"
    except (requests.RequestException, KeyError, ValueError) as err:  # network, odd response
        row["status"] = f"failed: {type(err).__name__}"
    row["latency_s"] = round(time.monotonic() - start, 1)
    return row


def contact_sheet(rows, input_dir, out_dir, thumb=256):
    """One row per input image: the original, then each successful edit."""
    by_input = {}
    for row in rows:
        if row["output"]:
            by_input.setdefault(row["input"], []).append(out_dir / row["output"])
    if not by_input:
        return None
    grid = []
    for name, outputs in sorted(by_input.items()):
        line = []
        for path in [input_dir / name, *sorted(outputs)]:
            with Image.open(path) as img:
                img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((thumb, thumb))
            line.append(img)
        grid.append(line)
    # Cells sized to the largest thumbnail, so portrait photos leave no white gaps.
    cell_w = max(img.width for line in grid for img in line)
    cell_h = max(img.height for line in grid for img in line)
    cols = max(len(line) for line in grid)
    sheet = Image.new("RGB", (cols * cell_w, len(grid) * cell_h), "white")
    for y, line in enumerate(grid):
        for x, img in enumerate(line):
            sheet.paste(img, (x * cell_w, y * cell_h))
    path = out_dir / "contact-sheet.jpg"
    sheet.save(path, quality=90)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("--scenes", required=True, help="comma-separated names from scenes.yaml")
    parser.add_argument("--out", type=Path, default=Path("output"))
    parser.add_argument("--workers", type=int, default=4, help="parallel jobs (API limit: 24)")
    args = parser.parse_args(argv)

    if "BFL_API_KEY" not in os.environ:
        parser.error("set BFL_API_KEY")
    if not 1 <= args.workers <= 24:
        parser.error("--workers must be between 1 and 24")
    all_scenes = yaml.safe_load(SCENES_FILE.read_text())
    scenes = args.scenes.split(",")
    unknown = [s for s in scenes if s not in all_scenes]
    if unknown:
        parser.error(f"unknown scenes: {', '.join(unknown)}")
    images = sorted(p for p in args.input_dir.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
    if not images:
        parser.error(f"no .jpg/.png/.webp images in {args.input_dir} (export HEIC photos as JPEG)")
    args.out.mkdir(parents=True, exist_ok=True)

    jobs = [(img, s) for img in images for s in scenes]
    rows = []
    with ThreadPoolExecutor(args.workers) as pool:
        futures = [pool.submit(run_job, img, s, all_scenes[s]["prompt"], args.out)
                   for img, s in jobs]
        try:
            for future in as_completed(futures):
                row = future.result()
                rows.append(row)
                print(f"{row['input']} / {row['scene']}: {row['status']} ({row['latency_s']} s)")
        except OutOfCredits:
            print("Out of credits (402): stopping, keeping finished results.", file=sys.stderr)
            pool.shutdown(cancel_futures=True)  # waits for running jobs, drops queued ones
            rows = [f.result() if not f.cancelled() and f.exception() is None
                    else new_row(img, s, "skipped: out of credits")
                    for (img, s), f in zip(jobs, futures)]

    with open(args.out / "report.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda r: (r["input"], r["scene"])))
    contact_sheet(rows, args.input_dir, args.out)
    credits = sum(r["credits"] for r in rows if isinstance(r["credits"], (int, float)))
    print(f"{len(rows)} jobs, {credits} credits (${credits / 100:.2f}), results in {args.out}/")
    return rows


if __name__ == "__main__":
    main()
