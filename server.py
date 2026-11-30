import os
import time
import json
import uuid
import glob
import shutil
import asyncio
import subprocess
import warnings
from typing import Optional
import logging

class EndpointFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Suppress /api/status heartbeat from terminal access logs
        try:
            return "/api/status" not in record.getMessage()
        except Exception:
            return True

logging.getLogger("uvicorn.access").addFilter(EndpointFilter())

# Suppress benign Pydantic v2 model_ namespace warning
warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")
from fastapi import FastAPI, UploadFile, File, Form, BackgroundTasks, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import requests
# pyrefly: ignore[missing-import]
import websockets

from minimax_h3_bridge import (
    check_models_status,
    check_comfy_online,
    prepare_image_for_minimax,
    prepare_9_16_image,
    prepare_video_for_minimax,
    upload_image_to_comfy,
    upload_video_to_comfy,
    build_minimax_h3_prompt,
    build_minimax_h3_r2v_prompt,
    COMFY_URL,
    COMFY_HOST,
    SHARED_OUTPUT_PATH,
    SHARED_INPUT_PATH
)
import re
from downloader import start_model_download, get_download_status, cancel_download
from safety_guard import (
    get_safety_snapshot,
    check_preflight_safety,
    check_live_danger,
    emergency_abort_comfy,
    POST_GEN_UNLOAD_RAM_THRESHOLD_GB,
)

def cleanup_job_uploads(job_id: str, comfy_filename: Optional[str] = None, comfy_video_filename: Optional[str] = None):
    """
    Immediately deletes temporary raw and formatted uploaded media from uploads/
    and any uploaded media from ComfyUI input directory once generation finishes.
    """
    # 1. Clean from uploads/ directory
    for f in glob.glob(os.path.join(UPLOADS_DIR, f"{job_id}_*")):
        try:
            if os.path.isfile(f):
                os.remove(f)
        except Exception as e:
            print(f"Warning: could not remove upload file {f}: {e}")

    # 2. Clean from ComfyUI input directory
    if os.path.exists(SHARED_INPUT_PATH):
        patterns = [f"*{job_id}*"]
        if comfy_filename:
            patterns.append(os.path.basename(comfy_filename))
        if comfy_video_filename:
            patterns.append(os.path.basename(comfy_video_filename))
        for pat in patterns:
            for f in glob.glob(os.path.join(SHARED_INPUT_PATH, pat)):
                try:
                    if os.path.isfile(f):
                        os.remove(f)
                except Exception as e:
                    print(f"Warning: could not remove ComfyUI input file {f}: {e}")

SILENT_AUDIO_SUFFIX = " Audio: silent, completely quiet, no speech, no talking, no vocals, no background chatter, no music."
_AUDIO_INTENT_RE = re.compile(
    r'(\b(audio|sound|music|song|sing|singing|voice|vocal|vocals|speak|speaks|speaking|talk|talking|dialogue|speech|ambient|ambience|atmosphere|sfx|soundtrack|beat|synth|piano|guitar|violin|orchestra|wind|rain|thunder|noise|whisper|laugh|cry|hindi|bengali|english|arabic|spanish|french|japanese|korean|chinese)\b|<audio|["\u201c\u201d])',
    re.IGNORECASE,
)

def prepare_prompt_for_minimax(prompt: str) -> str:
    """
    If the user explicitly asks for audio/vocals/music/ambient/dialogue, passes the
    prompt raw. Otherwise appends a strict silent-audio instruction so MiniMax H3
    does not hallucinate random background chatter or gibberish speech.
    """
    clean = (prompt or "").strip()
    if not clean:
        return SILENT_AUDIO_SUFFIX.strip()
    if _AUDIO_INTENT_RE.search(clean):
        return clean
    return f"{clean}{SILENT_AUDIO_SUFFIX}"

app = FastAPI(title="VideoGen Studio - MiniMax H3 Native Audio & Video")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
UPLOADS_DIR = os.path.join(BASE_DIR, "uploads")
OUTPUTS_DIR = os.path.join(BASE_DIR, "outputs")
os.makedirs(UPLOADS_DIR, exist_ok=True)
os.makedirs(OUTPUTS_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)

# Active generation jobs state & single-job ComfyUI queue lock
jobs = {}
generation_semaphore = asyncio.Semaphore(1)

@app.on_event("startup")
async def attach_log_filter():
    # Keep console clean by suppressing /api/status heartbeat lines
    uvicorn_logger = logging.getLogger("uvicorn.access")
    uvicorn_logger.addFilter(EndpointFilter())

@app.get("/api/status")
async def get_system_status():
    comfy = check_comfy_online()
    models = check_models_status()
    download = get_download_status()
    safety = get_safety_snapshot()
    return {
        "comfy": comfy,
        "models": models,
        "download": download,
        "safety": safety,
    }

@app.post("/api/models/download")
async def download_model(model_name: str = Form(...)):
    res = start_model_download(model_name)
    return res

@app.post("/api/models/cancel")
async def cancel_model_download():
    return cancel_download()

@app.post("/api/generate")
async def generate_video(
    background_tasks: BackgroundTasks,
    image: Optional[UploadFile] = File(None),
    video: Optional[UploadFile] = File(None),
    prompt: str = Form(""),
    duration: int = Form(5),
    aspect_ratio: str = Form("original"),
    mode: str = Form("auto"),
    generation_type: str = Form("i2v")
):
    job_id = str(uuid.uuid4())[:8]
    formatted_img_path = None
    uploaded_video_path = None

    if generation_type in ("v2v", "v2v_character"):
        if video is not None and getattr(video, "filename", None):
            safe_vid_name = os.path.basename(video.filename)
            uploaded_video_path = os.path.join(UPLOADS_DIR, f"{job_id}_video_{safe_vid_name}")
            with open(uploaded_video_path, "wb") as f:
                shutil.copyfileobj(video.file, f)

        if generation_type == "v2v_character" and image is not None and getattr(image, "filename", None):
            raw_img_path = os.path.join(UPLOADS_DIR, f"{job_id}_char_{os.path.basename(image.filename)}")
            with open(raw_img_path, "wb") as f:
                shutil.copyfileobj(image.file, f)
            formatted_img_path = os.path.join(UPLOADS_DIR, f"{job_id}_char_formatted.png")
            prepare_image_for_minimax(raw_img_path, formatted_img_path, aspect_ratio="original")

        if aspect_ratio == "9:16":
            target_w, target_h = 768, 1344
        elif aspect_ratio == "1:1":
            target_w, target_h = 960, 960
        else:
            target_w, target_h = 1344, 768
            aspect_ratio = "16:9"
        mode_label = "Video-to-Video Character Replace" if generation_type == "v2v_character" else "Video-to-Video"
        aspect_desc = f"{mode_label} {aspect_ratio} ({target_w}x{target_h})"
    # Strict isolation: if generation_type is 't2v', NEVER process or attach any input image
    elif generation_type != "t2v" and image is not None and getattr(image, "filename", None):
        raw_img_path = os.path.join(UPLOADS_DIR, f"{job_id}_raw_{image.filename}")
        with open(raw_img_path, "wb") as f:
            shutil.copyfileobj(image.file, f)

        formatted_img_path = os.path.join(UPLOADS_DIR, f"{job_id}_formatted.png")
        # Proportional preparation that completely eliminates stretching
        _, target_w, target_h = prepare_image_for_minimax(raw_img_path, formatted_img_path, aspect_ratio=aspect_ratio)
        aspect_desc = f"Original ({target_w}x{target_h})" if aspect_ratio in ("original", "auto", "native") else f"{aspect_ratio} ({target_w}x{target_h})"
    else:
        # Pure Text-to-Video mode (Zero input image reference or attachment)
        formatted_img_path = None
        if aspect_ratio == "9:16":
            target_w, target_h = 768, 1344
        elif aspect_ratio == "1:1":
            target_w, target_h = 960, 960
        else:
            target_w, target_h = 1344, 768
            aspect_ratio = "16:9"
        aspect_desc = f"Text-to-Video {aspect_ratio} ({target_w}x{target_h})"

    jobs[job_id] = {
        "id": job_id,
        "status": "queued",
        "progress": 0,
        "step": f"Initializing {aspect_desc} pipeline...",
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "resolution": f"{target_w}x{target_h}",
        "generation_type": generation_type,
        "video_url": None,
        "filename": None,
        "error": None,
        "created_at": time.time()
    }

    background_tasks.add_task(
        run_generation_task,
        job_id,
        formatted_img_path,
        prompt,
        duration,
        aspect_ratio,
        target_w,
        target_h,
        mode,
        generation_type,
        uploaded_video_path,
    )
    return {"job_id": job_id, "status": "queued", "resolution": f"{target_w}x{target_h}"}

async def run_generation_task(
    job_id: str,
    formatted_image_path: Optional[str],
    prompt: str,
    duration: int,
    aspect_ratio: str,
    target_w: int,
    target_h: int,
    mode: str,
    generation_type: str = "i2v",
    source_video_path: Optional[str] = None,
):
    job = jobs[job_id]
    models_stat = check_models_status()
    comfy_stat = check_comfy_online()
    comfy_filename = None
    comfy_video_filename = None
    task_start_time = time.time()
    is_r2v = generation_type in ("v2v", "v2v_character")
    required_ready = models_stat.get("r2v_ready", False) if is_r2v else models_stat["all_ready"]

    try:
        # If models are not yet downloaded or user requested preview/demo mode
        if not required_ready or mode == "demo":
            job["status"] = "processing"
            job["step"] = f"Simulating MiniMax H3 diffusion ({aspect_ratio})..."
            job["progress"] = 15

            # Render video with audio using FFmpeg & test frames
            output_filename = f"MiniMaxH3_{job_id}_{aspect_ratio.replace(':', '_')}.mp4"
            out_video_path = os.path.join(OUTPUTS_DIR, output_filename)

            for step_i in range(1, 9):
                await asyncio.sleep(0.4)
                job["progress"] = int(15 + (step_i / 8) * 60)
                job["step"] = f"Sampling latents (Turbo step {step_i}/8) - Generating Video & Stereo Audio..."

            job["step"] = f"Decoding Video VAE & Audio VAE into final {aspect_ratio} MP4..."
            job["progress"] = 85
            await asyncio.sleep(0.5)

            if source_video_path and os.path.exists(source_video_path):
                cmd = [
                    "ffmpeg", "-y",
                    "-i", source_video_path,
                    "-vf", f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2",
                    "-c:v", "libx264",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-t", str(duration),
                    "-movflags", "+faststart",
                    out_video_path
                ]
            elif formatted_image_path and os.path.exists(formatted_image_path):
                cmd = [
                    "ffmpeg", "-y",
                    "-loop", "1",
                    "-i", formatted_image_path,
                    "-f", "lavfi",
                    "-i", f"sine=frequency=180:duration={duration}",
                    "-filter_complex", f"[0:v]scale={target_w}:{target_h},zoompan=z='min(zoom+0.0015,1.15)':d={duration*25}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={target_w}x{target_h}[vout]",
                    "-map", "[vout]",
                    "-map", "1:a",
                    "-c:v", "libx264",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-t", str(duration),
                    "-movflags", "+faststart",
                    out_video_path
                ]
            else:
                cmd = [
                    "ffmpeg", "-y",
                    "-f", "lavfi",
                    "-i", f"color=c=0x0a0b12:s={target_w}x{target_h}:d={duration}",
                    "-f", "lavfi",
                    "-i", f"sine=frequency=220:duration={duration}",
                    "-c:v", "libx264",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-t", str(duration),
                    "-movflags", "+faststart",
                    out_video_path
                ]

            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0 and os.path.exists(out_video_path):
                job["status"] = "completed"
                job["progress"] = 100
                job["step"] = "Generation complete! Ready to play & download."
                job["video_url"] = f"/api/videos/{output_filename}"
                job["filename"] = output_filename
                job["generation_time"] = round(time.time() - task_start_time, 1)
                return
            else:
                job["status"] = "failed"
                job["error"] = f"FFmpeg error: {res.stderr[:200]}"
                return

        # Real ComfyUI execution when models are ready (serialized to prevent concurrent OOM crashes)
        if generation_semaphore.locked():
            job["step"] = "Queued safely — waiting for active ComfyUI job to finish..."

        async with generation_semaphore:
            safe_ok, safe_err, _ = check_preflight_safety(COMFY_URL)
            if not safe_ok:
                raise Exception(safe_err)

            job["status"] = "processing"
            clean_prompt = prepare_prompt_for_minimax(prompt)

            if is_r2v:
                if not source_video_path or not os.path.exists(source_video_path):
                    raise Exception("Source video file is required for Video-to-Video mode.")
                job["step"] = "Optimizing reference video (24fps & MiniMax canvas)..."
                job["progress"] = 8
                prepared_video_path = os.path.join(UPLOADS_DIR, f"{job_id}_video_prepared.mp4")
                upload_vid_path = prepare_video_for_minimax(
                    source_video_path,
                    prepared_video_path,
                    duration_sec=duration,
                    max_w=max(target_w, target_h),
                    max_h=max(target_w, target_h),
                )
                job["step"] = "Uploading reference video to ComfyUI..."
                job["progress"] = 12
                comfy_video_filename = upload_video_to_comfy(upload_vid_path)

                if generation_type == "v2v_character" and formatted_image_path and os.path.exists(formatted_image_path):
                    job["step"] = "Uploading character reference image to ComfyUI..."
                    job["progress"] = 15
                    comfy_filename = upload_image_to_comfy(formatted_image_path)

                mode_prefix = "V2VC" if comfy_filename else "V2V"
                job_prefix = f"VidGen_{mode_prefix}_{job_id}"
                prompt_workflow = build_minimax_h3_r2v_prompt(
                    uploaded_video_filename=comfy_video_filename,
                    uploaded_image_filename=comfy_filename,
                    prompt_text=clean_prompt,
                    duration_sec=duration,
                    width=target_w,
                    height=target_h,
                    filename_prefix=job_prefix,
                )
            else:
                if formatted_image_path and os.path.exists(formatted_image_path):
                    job["step"] = "Uploading image to ComfyUI..."
                    job["progress"] = 10
                    comfy_filename = upload_image_to_comfy(formatted_image_path)
                else:
                    job["step"] = "Preparing Text-to-Video prompt conditioning..."
                    job["progress"] = 15
                    comfy_filename = None

                mode_prefix = "T2V" if not comfy_filename else "I2V"
                job_prefix = f"VidGen_{mode_prefix}_{job_id}"
                prompt_workflow = build_minimax_h3_prompt(
                    comfy_filename,
                    clean_prompt,
                    duration_sec=duration,
                    width=target_w,
                    height=target_h,
                    filename_prefix=job_prefix
                )

            client_id = str(uuid.uuid4())
            payload = {"prompt": prompt_workflow, "client_id": client_id}

            job["step"] = "Submitting MiniMax H3 workflow to ComfyUI Engine..."
            job["progress"] = 20

            r = requests.post(f"{COMFY_URL}/prompt", json=payload, timeout=10)
            if r.status_code != 200:
                raise Exception(f"ComfyUI prompt error: {r.text}")

            prompt_id = r.json().get("prompt_id")
            job["prompt_id"] = prompt_id
            job["step"] = "ComfyUI pipeline queued. Waiting for worker..."

            # Node descriptions for accurate, real-time progress updates
            node_stage_map = {
                "1": ("Loading source/character image...", 5),
                "17": ("Loading reference video...", 6),
                "18": ("Extracting video frames & audio...", 7),
                "2": ("Loading MiniMax H3 Diffusion model...", 8),
                "3": ("Loading Qwen3-VL 32B Multimodal Encoder...", 10),
                "4": ("Preparing Video VAE...", 12),
                "5": ("Preparing Audio VAE...", 13),
                "6": ("Attaching Turbo LoRA...", 14),
                "7": ("Encoding Image & Multilingual Prompt (Qwen3-VL)...", 18),
                "8": ("Configuring sampler...", 20),
                "9": ("Configuring noise scheduler...", 21),
                "10": ("Configuring BasicGuider...", 22),
                "11": ("Generating seed noise...", 23),
                "12": ("MiniMax H3 Diffusion Denoising...", 25),
                "13": ("Decoding Video Frames (Video VAE)...", 88),
                "14": ("Decoding Stereo Audio Latents (Audio VAE)...", 93),
                "15": ("Assembling Video + Native Audio Streams...", 96),
                "16": ("Finalizing & Saving MP4 to disk...", 98),
            }

            # Connect to ComfyUI WebSocket with live RAM/Thermal Safety Watchdog (zero GPU throttling)
            ws_url = f"ws://{COMFY_HOST}/ws?clientId={client_id}"
            safety_abort_reason = None
            stop_watchdog = asyncio.Event()

            async def _safety_watchdog(ws_conn):
                nonlocal safety_abort_reason
                while not stop_watchdog.is_set():
                    await asyncio.sleep(2.5)
                    if stop_watchdog.is_set():
                        break
                    snap = get_safety_snapshot(include_cpu_temp=False)
                    danger = check_live_danger(snap)
                    if danger:
                        safety_abort_reason = danger
                        emergency_abort_comfy(COMFY_URL, prompt_id)
                        try:
                            await ws_conn.close()
                        except Exception:
                            pass
                        break

            async with websockets.connect(ws_url) as ws:
                watchdog_task = asyncio.create_task(_safety_watchdog(ws))
                try:
                    while True:
                        msg = await ws.recv()
                        if isinstance(msg, str):
                            data = json.loads(msg)
                            mtype = data.get("type")
                            if mtype == "progress":
                                val = data.get("data", {}).get("value", 0)
                                max_val = data.get("data", {}).get("max", 8)
                                pct = int(24 + (val / max(1, max_val)) * 62)
                                job["progress"] = min(86, pct)
                                job["step"] = f"MiniMax H3 Denoising: Step {val}/{max_val} ({pct}%)"
                            elif mtype == "executing":
                                node = str(data.get("data", {}).get("node"))
                                if node == "None" or node is None:
                                    if job["progress"] > 70:
                                        break
                                elif node in node_stage_map:
                                    stage_text, stage_pct = node_stage_map[node]
                                    if stage_pct > job["progress"]:
                                        job["progress"] = stage_pct
                                    job["step"] = stage_text
                except Exception:
                    if not safety_abort_reason:
                        raise
                finally:
                    stop_watchdog.set()
                    watchdog_task.cancel()

            if safety_abort_reason:
                raise Exception(f"Safety Guard: {safety_abort_reason}")

            # Fetch final video by querying ComfyUI's exact history for this prompt_id
            job["step"] = "Finalizing video delivery..."
            job["progress"] = 99

            exact_video_path = None
            dest_filename = None

            # 1. Direct query of ComfyUI /history/{prompt_id} (retry up to 30 times with 0.5s pause to allow MP4 muxing to complete)
            for _ in range(30):
                try:
                    h_res = requests.get(f"{COMFY_URL}/history/{prompt_id}", timeout=2)
                    if h_res.status_code == 200:
                        h_data = h_res.json()
                        if prompt_id in h_data:
                            prompt_entry = h_data[prompt_id]
                            p_outputs = prompt_entry.get("outputs", {})
                            for n_id, n_out in p_outputs.items():
                                media_items = n_out.get("videos", []) + n_out.get("images", [])
                                for itm in media_items:
                                    fn = itm.get("filename")
                                    sub = itm.get("subfolder", "")
                                    if fn and fn.lower().endswith((".mp4", ".webm", ".mkv")):
                                        cand = os.path.join(SHARED_OUTPUT_PATH, sub, fn)
                                        if os.path.exists(cand) and os.path.getsize(cand) > 1024:
                                            exact_video_path = cand
                                            dest_filename = fn
                                            break
                            if exact_video_path:
                                break
                except Exception:
                    pass
                await asyncio.sleep(0.5)

            # 2. Search on disk for this job's unique prefix (prevents returning previous videos)
            if not exact_video_path:
                job_matches = glob.glob(os.path.join(SHARED_OUTPUT_PATH, "**", f"*{job_id}*.*"), recursive=True)
                if job_matches:
                    exact_video_path = max(job_matches, key=os.path.getmtime)
                    dest_filename = os.path.basename(exact_video_path)

            # 3. Safe fallback: only check video files created/modified during this active job
            if not exact_video_path:
                recent_vids = [
                    p for p in glob.glob(os.path.join(SHARED_OUTPUT_PATH, "**", "*.*"), recursive=True)
                    if p.lower().endswith((".mp4", ".webm", ".mkv")) and os.path.getmtime(p) >= job["created_at"] - 3.0
                ]
                if recent_vids:
                    exact_video_path = max(recent_vids, key=os.path.getmtime)
                    dest_filename = os.path.basename(exact_video_path)

            if exact_video_path and os.path.exists(exact_video_path):
                dest_path = os.path.join(OUTPUTS_DIR, dest_filename)
                try:
                    shutil.copy2(exact_video_path, dest_path)
                except Exception:
                    pass
                job["status"] = "completed"
                job["progress"] = 100
                job["step"] = "Complete! Video generated with native stereo audio."
                job["video_url"] = f"/api/videos/{dest_filename}"
                job["filename"] = dest_filename
                job["prompt_id"] = prompt_id
                job["generation_time"] = round(time.time() - task_start_time, 1)

                # Keep models in VRAM when RAM is healthy; unload only if free RAM is getting tight
                try:
                    post_snap = get_safety_snapshot(include_cpu_temp=False)
                    need_unload = post_snap["free_ram_gb"] < POST_GEN_UNLOAD_RAM_THRESHOLD_GB
                    requests.post(f"{COMFY_URL}/free", json={"unload_models": need_unload, "free_memory": True}, timeout=3)
                except Exception:
                    pass
            else:
                raise Exception("Video file not found in ComfyUI output directory.")

    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)
        job["step"] = f"Error: {e}"
    finally:
        # Immediately delete temporary raw and formatted uploaded media from uploads/
        # and delete temporary uploaded media from ComfyUI input folder
        cleanup_job_uploads(job_id, comfy_filename, comfy_video_filename)

@app.get("/api/progress/{job_id}")
async def get_progress(job_id: str):
    if job_id in jobs:
        return jobs[job_id]
    return JSONResponse(status_code=404, content={"error": "Job not found"})

def resolve_video_path(filename: str) -> Optional[str]:
    base_name = os.path.basename(filename)
    p1 = os.path.join(OUTPUTS_DIR, base_name)
    if os.path.isfile(p1):
        return p1
    p2 = os.path.join(SHARED_OUTPUT_PATH, base_name)
    if os.path.isfile(p2):
        return p2
    matches = glob.glob(os.path.join(SHARED_OUTPUT_PATH, "**", base_name), recursive=True)
    for m in matches:
        if os.path.isfile(m):
            return m
    return None

@app.api_route("/api/videos/{filename}", methods=["GET", "HEAD"])
async def get_video(filename: str):
    file_path = resolve_video_path(filename)
    if file_path and os.path.exists(file_path):
        return FileResponse(file_path, media_type="video/mp4", filename=os.path.basename(file_path))
    return JSONResponse(status_code=404, content={"error": "Video not found"})

@app.api_route("/api/download/{filename}", methods=["GET", "HEAD"])
async def download_video(filename: str):
    file_path = resolve_video_path(filename)
    if file_path and os.path.exists(file_path):
        return FileResponse(
            file_path, 
            media_type="video/mp4", 
            filename=os.path.basename(file_path),
            content_disposition_type="attachment"
        )
    return JSONResponse(status_code=404, content={"error": "Video not found"})

@app.get("/api/history")
async def get_history():
    # 1. Fetch ComfyUI history to associate prompt_id and prompt text with outputs
    file_to_info = {}
    try:
        r = requests.get(f"{COMFY_URL}/history", timeout=2)
        if r.status_code == 200:
            comfy_history = r.json()
            for pid, val in comfy_history.items():
                outputs = val.get("outputs", {})
                prompt_data = val.get("prompt", [])
                prompt_txt = ""
                if len(prompt_data) > 2 and isinstance(prompt_data[2], dict):
                    for n_id, n_info in prompt_data[2].items():
                        inputs = n_info.get("inputs", {})
                        if "prompt" in inputs and isinstance(inputs["prompt"], str):
                            if len(inputs["prompt"]) > len(prompt_txt):
                                prompt_txt = inputs["prompt"]

                # Extract exact ComfyUI generation execution time from status messages
                start_ts = None
                end_ts = None
                for msg in val.get("status", {}).get("messages", []):
                    if isinstance(msg, (list, tuple)) and len(msg) >= 2:
                        m_type = msg[0]
                        m_data = msg[1] if isinstance(msg[1], dict) else {}
                        if m_type == "execution_start":
                            start_ts = m_data.get("timestamp")
                        elif m_type == "execution_success":
                            end_ts = m_data.get("timestamp")

                gen_time_sec = None
                gen_time_str = None
                if start_ts and end_ts and end_ts > start_ts:
                    gen_time_sec = round((end_ts - start_ts) / 1000.0, 1)
                    if gen_time_sec >= 60:
                        m = int(gen_time_sec // 60)
                        s = int(gen_time_sec % 60)
                        gen_time_str = f"{m}m {s}s"
                    else:
                        gen_time_str = f"{gen_time_sec}s"

                for node_id, node_out in outputs.items():
                    items = node_out.get("images", []) + node_out.get("videos", [])
                    for itm in items:
                        fn = itm.get("filename")
                        if fn and fn.lower().endswith((".mp4", ".webm", ".mkv")):
                            meta = itm.get("metadata", {})
                            dur = meta.get("duration")
                            file_to_info[fn] = {
                                "prompt_id": pid,
                                "prompt": prompt_txt,
                                "duration": round(float(dur), 1) if dur else None,
                                "generation_time": gen_time_sec,
                                "generation_time_str": gen_time_str
                            }
    except Exception:
        pass

    # 2. Gather all video files from SHARED_OUTPUT_PATH and OUTPUTS_DIR
    all_files = {}
    # First search SHARED_OUTPUT_PATH
    for p in glob.glob(os.path.join(SHARED_OUTPUT_PATH, "**", "*.*"), recursive=True):
        if p.lower().endswith((".mp4", ".webm", ".mkv")):
            fn = os.path.basename(p)
            all_files[fn] = p

    # Also search OUTPUTS_DIR
    for p in glob.glob(os.path.join(OUTPUTS_DIR, "*.*")):
        if p.lower().endswith((".mp4", ".webm", ".mkv")):
            fn = os.path.basename(p)
            if fn not in all_files:
                all_files[fn] = p

    history = []
    for fn, fpath in all_files.items():
        try:
            st = os.stat(fpath)
            fsize = st.st_size
            mtime = st.st_mtime
            info = file_to_info.get(fn, {})

            p_text = info.get("prompt", "")
            if p_text:
                p_text = (
                    p_text.replace(SILENT_AUDIO_SUFFIX, "")
                    .replace(SILENT_AUDIO_SUFFIX.strip(), "")
                    .replace(" Audio: silent, quiet natural ambient background, no speech, no vocals, no music.", "")
                    .strip()
                )

            gen_time = info.get("generation_time")
            gen_time_str = info.get("generation_time_str")

            # Fallback to in-memory jobs if not found in ComfyUI history
            if not gen_time:
                for j_id, j_data in jobs.items():
                    if j_data.get("filename") == fn and j_data.get("generation_time"):
                        gen_time = j_data.get("generation_time")
                        if gen_time >= 60:
                            gen_time_str = f"{int(gen_time // 60)}m {int(gen_time % 60)}s"
                        else:
                            gen_time_str = f"{gen_time}s"
                        break

            history.append({
                "filename": fn,
                "url": f"/api/videos/{fn}",
                "prompt_id": info.get("prompt_id"),
                "prompt": p_text if p_text else None,
                "duration": info.get("duration"),
                "generation_time": gen_time,
                "generation_time_str": gen_time_str or (f"{gen_time}s" if gen_time else None),
                "size_mb": round(fsize / (1024 * 1024), 2),
                "date": time.strftime("%Y-%m-%d %I:%M %p", time.localtime(mtime)),
                "mtime": mtime
            })
        except Exception:
            pass

    history.sort(key=lambda x: x["mtime"], reverse=True)
    return history

@app.post("/api/history/delete")
async def delete_history_item(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    filename = data.get("filename")
    prompt_id = data.get("prompt_id")

    if not filename and not prompt_id:
        return JSONResponse(status_code=400, content={"error": "filename or prompt_id required"})

    deleted_comfy = False

    # If prompt_id was not directly sent, look it up from ComfyUI history
    if not prompt_id and filename:
        try:
            r = requests.get(f"{COMFY_URL}/history", timeout=2)
            if r.status_code == 200:
                comfy_history = r.json()
                for pid, val in comfy_history.items():
                    outputs = val.get("outputs", {})
                    for node_id, node_out in outputs.items():
                        for itm in node_out.get("images", []) + node_out.get("videos", []):
                            if itm.get("filename") == filename:
                                prompt_id = pid
                                break
                    if prompt_id:
                        break
        except Exception:
            pass

    # 1. Delete from ComfyUI history & queue across standard and /api/ endpoints
    if prompt_id:
        for ep in [f"{COMFY_URL}/history", f"{COMFY_URL}/api/history"]:
            try:
                r_del = requests.post(ep, json={"delete": [prompt_id]}, timeout=3)
                if r_del.status_code == 200:
                    deleted_comfy = True
            except Exception as e:
                print(f"Error deleting from ComfyUI history at {ep}: {e}")

        for q_ep in [f"{COMFY_URL}/queue", f"{COMFY_URL}/api/queue"]:
            try:
                requests.post(q_ep, json={"delete": [prompt_id]}, timeout=3)
            except Exception:
                pass

        try:
            requests.post(f"{COMFY_URL}/interrupt", json={"prompt_id": prompt_id}, timeout=2)
        except Exception:
            pass

    # 2. Delete file from disk in both OUTPUTS_DIR and SHARED_OUTPUT_PATH
    deleted_files = []
    if filename:
        base_name = os.path.basename(filename)
        # In OUTPUTS_DIR
        p1 = os.path.join(OUTPUTS_DIR, base_name)
        if os.path.exists(p1):
            try:
                os.remove(p1)
                deleted_files.append(p1)
            except Exception:
                pass
        # In SHARED_OUTPUT_PATH
        p2 = os.path.join(SHARED_OUTPUT_PATH, base_name)
        if os.path.exists(p2):
            try:
                os.remove(p2)
                deleted_files.append(p2)
            except Exception:
                pass
        # Recursive in SHARED_OUTPUT_PATH subfolders
        for m in glob.glob(os.path.join(SHARED_OUTPUT_PATH, "**", base_name), recursive=True):
            if os.path.exists(m):
                try:
                    os.remove(m)
                    deleted_files.append(m)
                except Exception:
                    pass

        # Also purge any residual uploaded image matching this video's job ID
        m_job = re.search(r"(?:VidGen_(?:[IT]2V|V2VC?)_|MiniMaxH3_)([a-f0-9]{8})", base_name)
        if m_job:
            cleanup_job_uploads(m_job.group(1))

    return {
        "status": "deleted",
        "filename": filename,
        "prompt_id": prompt_id,
        "comfy_deleted": deleted_comfy,
        "files_removed": len(deleted_files)
    }

@app.post("/api/history/clear")
async def clear_history():
    # 1. Wipe ComfyUI history & queue across standard and /api/ paths
    comfy_history_cleared = False
    for ep in [f"{COMFY_URL}/history", f"{COMFY_URL}/api/history"]:
        try:
            r_hist = requests.post(ep, json={"clear": True}, timeout=3)
            if r_hist.status_code == 200:
                comfy_history_cleared = True
        except Exception as e:
            print(f"Error clearing ComfyUI history at {ep}: {e}")

    for q_ep in [f"{COMFY_URL}/queue", f"{COMFY_URL}/api/queue"]:
        try:
            requests.post(q_ep, json={"clear": True}, timeout=3)
        except Exception:
            pass

    # 2. Clear outputs directory
    for f in glob.glob(os.path.join(OUTPUTS_DIR, "*.*")):
        if f.lower().endswith((".mp4", ".webm", ".mkv", ".png", ".jpg")):
            try:
                os.remove(f)
            except Exception:
                pass

    # 3. Clear VidGen and VideoGen videos from ComfyUI shared output
    for pattern in ["*VidGen*.*", "*VideoGen*.*"]:
        for f in glob.glob(os.path.join(SHARED_OUTPUT_PATH, "**", pattern), recursive=True):
            try:
                os.remove(f)
            except Exception:
                pass

    # 4. Clear all temporary uploaded images from uploads/
    for f in glob.glob(os.path.join(UPLOADS_DIR, "*.*")):
        try:
            if os.path.isfile(f) and not f.endswith(".gitkeep"):
                os.remove(f)
        except Exception:
            pass

    # 5. Clear all temporary videogen_* images from ComfyUI input directory
    if os.path.exists(SHARED_INPUT_PATH):
        for f in glob.glob(os.path.join(SHARED_INPUT_PATH, "videogen_*")):
            try:
                if os.path.isfile(f):
                    os.remove(f)
            except Exception:
                pass

    jobs.clear()
    return {"status": "cleared", "comfy_cleared": comfy_history_cleared}

@app.post("/api/system/free")
async def free_system_memory():
    try:
        requests.post(f"{COMFY_URL}/free", json={"unload_models": True, "free_memory": True}, timeout=5)
    except Exception:
        pass
    return {"status": "memory_freed"}

@app.get("/")
async def serve_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    response = FileResponse(index_file, media_type="text/html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/favicon.ico")
async def serve_favicon():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.ico"), media_type="image/x-icon")

@app.get("/favicon-light.ico")
async def serve_favicon_light_ico():
    return FileResponse(os.path.join(STATIC_DIR, "favicon-light.ico"), media_type="image/x-icon")

@app.get("/favicon.svg")
async def serve_favicon_svg():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.svg"), media_type="image/svg+xml")

@app.get("/favicon-light.svg")
async def serve_favicon_light_svg():
    return FileResponse(os.path.join(STATIC_DIR, "favicon-light.svg"), media_type="image/svg+xml")

@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
async def serve_apple_touch_icon():
    return FileResponse(os.path.join(STATIC_DIR, "apple-touch-icon.png"), media_type="image/png")

@app.get("/og-image.png")
async def serve_og_image():
    return FileResponse(os.path.join(STATIC_DIR, "og-image.png"), media_type="image/png")

@app.get("/og-image-light.png")
async def serve_og_image_light():
    return FileResponse(os.path.join(STATIC_DIR, "og-image-light.png"), media_type="image/png")

@app.get("/site.webmanifest")
async def serve_webmanifest():
    return FileResponse(os.path.join(STATIC_DIR, "site.webmanifest"), media_type="application/manifest+json")

app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=7860, reload=False)
