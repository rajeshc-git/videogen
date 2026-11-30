import os
import json
import uuid
import time
import subprocess
import requests
import asyncio
# pyrefly: ignore[missing-import]
from PIL import Image

COMFY_HOST = "127.0.0.1:8188"
COMFY_URL = f"http://{COMFY_HOST}"
TEMPLATE_PATH = r"C:\Users\ABI-AI\AppData\Local\Comfy-Desktop\ComfyUI-Installs\RAJESH\standalone-env\Lib\site-packages\comfyui_workflow_templates_json\templates\video_minimax_h3_i2v.json"
SHARED_MODELS_PATH = r"C:\Users\ABI-AI\AppData\Local\Comfy-Desktop\ComfyUI-Shared\models"
SHARED_OUTPUT_PATH = r"C:\Users\ABI-AI\AppData\Local\Comfy-Desktop\ComfyUI-Shared\output"
SHARED_INPUT_PATH = r"C:\Users\ABI-AI\AppData\Local\Comfy-Desktop\ComfyUI-Shared\input"

REQUIRED_MODELS = [
    {
        "name": "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
        "category": "diffusion_models",
        "target_dir": os.path.join(SHARED_MODELS_PATH, "diffusion_models"),
        "url": "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors",
        "size_gb": 19.53,
        "desc": "MiniMax H3 INT8 ConvRot Diffusion Model (Joint Video + Native Audio)"
    },
    {
        "name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
        "category": "text_encoders",
        "target_dir": os.path.join(SHARED_MODELS_PATH, "text_encoders"),
        "url": "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
        "size_gb": 14.61,
        "desc": "Qwen3-VL 32B NVFP4/AWQ Multimodal Text & Vision Encoder"
    },
    {
        "name": "minimax_h3_video_vae_int8_convrot.safetensors",
        "alt_names": ["minimax_h3_video_vae_fp16.safetensors"],
        "category": "vae",
        "target_dir": os.path.join(SHARED_MODELS_PATH, "vae"),
        "url": "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_video_vae_int8_convrot.safetensors",
        "size_gb": 2.62,
        "desc": "MiniMax H3 Video VAE Decoder (INT8 ConvRot / FP16)"
    },
    {
        "name": "minimax_h3_audio_vae_fp32.safetensors",
        "category": "vae",
        "target_dir": os.path.join(SHARED_MODELS_PATH, "vae"),
        "url": "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_audio_vae_fp32.safetensors",
        "size_gb": 0.56,
        "desc": "MiniMax H3 Audio VAE (Stereo Audio Decoder)"
    },
    {
        "name": "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
        "category": "loras",
        "target_dir": os.path.join(SHARED_MODELS_PATH, "loras"),
        "url": "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
        "size_gb": 1.82,
        "desc": "MiniMax H3 Turbo 8-Step LoRA (Faster Generation)"
    }
]

R2V_MODELS = [
    {
        "name": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "category": "diffusion_models",
        "target_dir": os.path.join(SHARED_MODELS_PATH, "diffusion_models"),
        "url": "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "size_gb": 19.53,
        "desc": "MiniMax H3 Ref2VA Diffusion Model (Video-to-Video & Character Replace)"
    },
    {
        "name": "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
        "category": "loras",
        "target_dir": os.path.join(SHARED_MODELS_PATH, "loras"),
        "url": "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
        "size_gb": 1.82,
        "desc": "MiniMax H3 Ref2V Turbo 4-Step LoRA (Optional Speedup)"
    }
]

def _inspect_model_list(model_defs):
    status = []
    ready = True
    for m in model_defs:
        candidate_names = [m["name"]] + m.get("alt_names", [])
        found_name = m["name"]
        exists = False
        size_on_disk = 0
        found_path = os.path.join(m["target_dir"], m["name"])

        for c_name in candidate_names:
            c_path = os.path.join(m["target_dir"], c_name)
            if os.path.exists(c_path):
                s = os.path.getsize(c_path)
                if s > 1024 * 1024 * 50:  # at least 50MB
                    exists = True
                    size_on_disk = s
                    found_name = c_name
                    found_path = c_path
                    break

        status.append({
            "name": found_name,
            "category": m["category"],
            "desc": m["desc"],
            "expected_gb": m["size_gb"],
            "size_gb": round(size_on_disk / (1024**3), 2),
            "exists": exists,
            "path": found_path
        })
        if not exists:
            ready = False
    return ready, status

def check_models_status():
    """Checks which MiniMax H3 models exist on disk."""
    all_ready, status = _inspect_model_list(REQUIRED_MODELS)
    _, r2v_status = _inspect_model_list(R2V_MODELS)
    # R2V requires the ref2va diffusion model + shared encoder/VAEs; the 4-step LoRA is optional
    ref2va_model_ready = r2v_status[0]["exists"]
    shared_ready = all(m["exists"] for m in status if m["category"] in ("text_encoders", "vae"))
    r2v_ready = ref2va_model_ready and shared_ready
    return {
        "all_ready": all_ready,
        "models": status,
        "r2v_ready": r2v_ready,
        "r2v_models": r2v_status,
    }

def check_comfy_online():
    """Verifies ComfyUI server is reachable."""
    try:
        r = requests.get(f"{COMFY_URL}/system_stats", timeout=2)
        if r.status_code == 200:
            data = r.json()
            device_name = "NVIDIA GPU"
            devices = data.get("devices", [])
            if devices:
                device_name = devices[0].get("name", "NVIDIA GPU")
            return {"online": True, "device": device_name, "version": data.get("system", {}).get("comfyui_version", "0.42")}
    except Exception:
        pass
    return {"online": False, "device": None, "version": None}

def calculate_optimal_dimensions(src_w: int, src_h: int, target_aspect_ratio: str = "original") -> tuple[int, int]:
    """
    Calculates optimal (width, height) for MiniMax H3:
    1. Dimensions must be multiples of 32 (MiniMax VAE requirement).
    2. Total pixel budget is kept around ~1,032,192 pixels (e.g. 768 x 1344).
    3. If target_aspect_ratio is 'original' (or 'auto'), preserves the exact aspect
       ratio of the source image with ZERO distortion and ZERO cropping.
    """
    import math
    target_area = 1032192  # 768 * 1344 standard MiniMax H3 latent pixel area

    if not target_aspect_ratio or target_aspect_ratio.lower() in ("original", "auto", "native"):
        # Match source image aspect ratio
        r = src_w / max(1, src_h)
        w = math.sqrt(target_area * r)
        h = math.sqrt(target_area / r)
        # Snap to nearest multiple of 32 within safe tested diffusion bounds (384 to 1536)
        w = max(384, min(1536, int(round(w / 32) * 32)))
        h = max(384, min(1536, int(round(h / 32) * 32)))
        return w, h

    elif target_aspect_ratio == "16:9":
        return 1344, 768
    elif target_aspect_ratio == "1:1":
        return 960, 960
    else:  # "9:16" default
        return 768, 1344

def prepare_image_for_minimax(input_image_path: str, output_path: str, aspect_ratio: str = "original") -> tuple[str, int, int]:
    """
    Prepares the user's uploaded image for MiniMax H3:
    - If aspect_ratio == 'original' (Gemini Option A):
        Proportionally resizes to optimal diffusion resolution (multiples of 32).
        Preserves 100% of the image with ZERO cropping and ZERO stretching.
    - If a specific ratio is chosen (9:16, 16:9, 1:1):
        Uses proportional center-cover crop to match the target frame cleanly
        without squashing, stretching, or warping faces/objects.
    """
    im = Image.open(input_image_path).convert("RGB")
    src_w, src_h = im.size

    target_w, target_h = calculate_optimal_dimensions(src_w, src_h, target_aspect_ratio=aspect_ratio)

    if not aspect_ratio or aspect_ratio.lower() in ("original", "auto", "native"):
        # Direct proportional resize matching native aspect ratio
        im_resized = im.resize((target_w, target_h), Image.Resampling.LANCZOS)
    else:
        # Fixed aspect ratio: Proportional center-cover crop (NO STRETCHING)
        src_aspect = src_w / src_h
        target_aspect = target_w / target_h

        if abs(src_aspect - target_aspect) < 0.02:
            im_resized = im.resize((target_w, target_h), Image.Resampling.LANCZOS)
        elif src_aspect > target_aspect:
            # Source is wider than target: fit height, crop width center
            scale = target_h / src_h
            new_w = int(round(src_w * scale))
            im_scaled = im.resize((new_w, target_h), Image.Resampling.LANCZOS)
            left = (new_w - target_w) // 2
            im_resized = im_scaled.crop((left, 0, left + target_w, target_h))
        else:
            # Source is taller than target: fit width, crop height center
            scale = target_w / src_w
            new_h = int(round(src_h * scale))
            im_scaled = im.resize((target_w, new_h), Image.Resampling.LANCZOS)
            top = (new_h - target_h) // 2
            im_resized = im_scaled.crop((0, top, target_w, top + target_h))

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    im_resized.save(output_path, "PNG", quality=95)
    return output_path, target_w, target_h

def prepare_9_16_image(input_image_path: str, output_path: str, target_width: int = 768, target_height: int = 1344) -> str:
    """Backward-compatible wrapper for prepare_image_for_minimax."""
    out_path, _, _ = prepare_image_for_minimax(input_image_path, output_path, aspect_ratio="original")
    return out_path

def upload_image_to_comfy(image_path: str) -> str:
    """Uploads an image to ComfyUI /upload/image endpoint."""
    with open(image_path, "rb") as f:
        filename = f"videogen_{int(time.time())}_{os.path.basename(image_path)}"
        files = {"image": (filename, f, "image/png")}
        r = requests.post(f"{COMFY_URL}/upload/image", files=files, timeout=15)
        if r.status_code == 200:
            return filename
        raise Exception(f"ComfyUI upload failed: {r.text}")

def build_minimax_h3_prompt(uploaded_filename: str = None, prompt_text: str = "", duration_sec: int = 5, seed: int = None, width: int = 768, height: int = 1344, filename_prefix: str = None):
    """
    Converts the official MiniMax H3 template into a runnable ComfyUI API prompt payload.
    Supports both Image-to-Video (when uploaded_filename is given) and pure Text-to-Video.
    """
    if seed is None:
        seed = int(time.time() * 1000) % 1000000000000000

    workflow = {
        "2": {
            "inputs": {
                "unet_name": "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
                "weight_dtype": "default"
            },
            "class_type": "UNETLoader"
        },
        "3": {
            "inputs": {
                "clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                "type": "minimax"
            },
            "class_type": "CLIPLoader"
        },
        "4": {
            "inputs": {
                "vae_name": "minimax_h3_video_vae_int8_convrot.safetensors" if os.path.exists(os.path.join(SHARED_MODELS_PATH, "vae", "minimax_h3_video_vae_int8_convrot.safetensors")) else "minimax_h3_video_vae_fp16.safetensors"
            },
            "class_type": "VAELoader"
        },
        "5": {
            "inputs": {
                "vae_name": "minimax_h3_audio_vae_fp32.safetensors"
            },
            "class_type": "VAELoader"
        },
        "6": {
            "inputs": {
                "model": ["2", 0],
                "lora_name": "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
                "strength_model": 1.0
            },
            "class_type": "LoraLoaderModelOnly"
        },
        "7": {
            "inputs": {
                "clip": ["3", 0],
                "vae": ["4", 0],
                "prompt": prompt_text,
                "width": width,
                "height": height,
                "length": max(5, round(duration_sec * 24)) + (5 - (max(5, round(duration_sec * 24)) % 17)) % 17,
            },
            "class_type": "MiniMaxH3ImageToVideo"
        },
        "8": {
            "inputs": {
                "sampler_name": "euler"
            },
            "class_type": "KSamplerSelect"
        },
        "9": {
            "inputs": {
                "model": ["6", 0],
                "scheduler": "simple",
                "steps": 8,
                "denoise": 1.0
            },
            "class_type": "BasicScheduler"
        },
        "10": {
            "inputs": {
                "model": ["6", 0],
                "conditioning": ["7", 0]
            },
            "class_type": "BasicGuider"
        },
        "11": {
            "inputs": {
                "noise_seed": seed
            },
            "class_type": "RandomNoise"
        },
        "12": {
            "inputs": {
                "noise": ["11", 0],
                "guider": ["10", 0],
                "sampler": ["8", 0],
                "sigmas": ["9", 0],
                "latent_image": ["7", 1]
            },
            "class_type": "SamplerCustomAdvanced"
        },
        "13": {
            "inputs": {
                "samples": ["12", 0],
                "vae": ["4", 0]
            },
            "class_type": "VAEDecode"
        },
        "14": {
            "inputs": {
                "samples": ["12", 1],
                "vae": ["5", 0]
            },
            "class_type": "VAEDecodeAudio"
        },
        "15": {
            "inputs": {
                "images": ["13", 0],
                "audio": ["14", 0],
                "fps": 24.0,
                "codec": "auto"
            },
            "class_type": "CreateVideo"
        },
        "16": {
            "inputs": {
                "video": ["15", 0],
                "filename_prefix": filename_prefix or ("VidGen_T2V" if not uploaded_filename else "VidGen_I2V"),
                "format": "auto"
            },
            "class_type": "SaveVideo"
        }
    }

    if uploaded_filename:
        workflow["1"] = {
            "inputs": {
                "image": uploaded_filename,
                "upload": "image"
            },
            "class_type": "LoadImage"
        }
        workflow["7"]["inputs"]["first_frame"] = ["1", 0]

    return workflow


def prepare_video_for_minimax(input_video_path: str, output_video_path: str, duration_sec: int = 5, max_w: int = 1344, max_h: int = 1344) -> str:
    """
    Pre-processes the uploaded reference video with FFmpeg before ComfyUI GetVideoComponents:
    - Trims to min(duration_sec, 15) seconds (MiniMax H3 R2V max)
    - Resamples to 24 fps
    - Scales down (preserving aspect ratio, never upscaling) to fit within max_w x max_h
    Prevents ComfyUI GetVideoComponents from decoding 4K/long videos into 30+ GB of System RAM.
    """
    clip_sec = max(1, min(int(duration_sec or 5), 15))
    os.makedirs(os.path.dirname(os.path.abspath(output_video_path)), exist_ok=True)
    # Keep aspect ratio, cap bounding box to max_w x max_h, ensure even dimensions for libx264
    vf = (
        f"fps=24,"
        f"scale='min({max_w},iw)':'min({max_h},ih)':force_original_aspect_ratio=decrease,"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )
    cmd = [
        "ffmpeg", "-y",
        "-i", input_video_path,
        "-t", str(clip_sec),
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        output_video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0 and os.path.exists(output_video_path) and os.path.getsize(output_video_path) > 1024:
        return output_video_path
    # Fallback if source has no audio or unusual stream: retry without audio mapping issues
    cmd_no_audio = [
        "ffmpeg", "-y",
        "-i", input_video_path,
        "-t", str(clip_sec),
        "-vf", vf,
        "-an",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "18",
        "-pix_fmt", "yuv420p",
        output_video_path,
    ]
    res2 = subprocess.run(cmd_no_audio, capture_output=True, text=True)
    if res2.returncode == 0 and os.path.exists(output_video_path) and os.path.getsize(output_video_path) > 1024:
        return output_video_path
    return input_video_path


def upload_video_to_comfy(video_path: str) -> str:
    """Uploads a video file to ComfyUI /upload/image endpoint into its input folder."""
    ext = os.path.splitext(video_path)[1].lower() or ".mp4"
    mime = "video/webm" if ext == ".webm" else ("video/x-matroska" if ext == ".mkv" else "video/mp4")
    with open(video_path, "rb") as f:
        filename = f"videogen_{int(time.time())}_{os.path.basename(video_path)}"
        files = {"image": (filename, f, mime)}
        r = requests.post(f"{COMFY_URL}/upload/image", files=files, timeout=60)
        if r.status_code == 200:
            data = r.json()
            return data.get("name", filename)
        raise Exception(f"ComfyUI video upload failed: {r.text}")


def format_r2v_prompt(prompt_text: str, has_character_image: bool) -> str:
    """Ensures MiniMax H3 R2V reference tags (<Video 1>, <Picture 1>) are present."""
    clean = (prompt_text or "").strip()
    if has_character_image:
        if "<Picture 1>" not in clean and "<Video 1>" not in clean:
            return f"Replace the character in <Video 1> with the character from <Picture 1>. {clean}".strip()
        return clean
    if "<Video 1>" not in clean:
        return f"Based on <Video 1>, {clean}".strip() if clean else "Recreate <Video 1> with smooth cinematic motion."
    return clean


def build_minimax_h3_r2v_prompt(
    uploaded_video_filename: str,
    uploaded_image_filename: str = None,
    prompt_text: str = "",
    duration_sec: int = 5,
    seed: int = None,
    width: int = 1344,
    height: int = 768,
    filename_prefix: str = None,
):
    """
    Builds a ComfyUI API workflow using MiniMaxH3ReferenceToVideo (ref2va)
    for Video-to-Video with Prompt and Video-to-Video with Character Replace.
    """
    if seed is None:
        seed = int(time.time() * 1000) % 1000000000000000

    turbo_lora_name = "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"
    has_turbo_lora = os.path.exists(os.path.join(SHARED_MODELS_PATH, "loras", turbo_lora_name))
    steps = 4 if has_turbo_lora else 20

    formatted_prompt = format_r2v_prompt(prompt_text, bool(uploaded_image_filename))
    video_vae_name = (
        "minimax_h3_video_vae_int8_convrot.safetensors"
        if os.path.exists(os.path.join(SHARED_MODELS_PATH, "vae", "minimax_h3_video_vae_int8_convrot.safetensors"))
        else "minimax_h3_video_vae_fp16.safetensors"
    )

    r2v_inputs = {
        "clip": ["3", 0],
        "vae": ["4", 0],
        "audio_vae": ["5", 0],
        "prompt": formatted_prompt,
        "width": width,
        "height": height,
        "length": max(5, round(duration_sec * 24)) + (5 - (max(5, round(duration_sec * 24)) % 17)) % 17,
        "ref_image_size": "match",
        "ref_videos.ref_video_0": ["18", 0],
        "ref_video_audios.ref_video_audio_0": ["18", 1],
    }

    workflow = {
        "2": {
            "inputs": {
                "unet_name": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
                "weight_dtype": "default",
            },
            "class_type": "UNETLoader",
        },
        "3": {
            "inputs": {
                "clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                "type": "minimax",
            },
            "class_type": "CLIPLoader",
        },
        "4": {
            "inputs": {"vae_name": video_vae_name},
            "class_type": "VAELoader",
        },
        "5": {
            "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"},
            "class_type": "VAELoader",
        },
        "17": {
            "inputs": {"file": uploaded_video_filename},
            "class_type": "LoadVideo",
        },
        "18": {
            "inputs": {"video": ["17", 0]},
            "class_type": "GetVideoComponents",
        },
        "7": {
            "inputs": r2v_inputs,
            "class_type": "MiniMaxH3ReferenceToVideo",
        },
        "8": {
            "inputs": {"sampler_name": "res_multistep"},
            "class_type": "KSamplerSelect",
        },
        "9": {
            "inputs": {
                "model": ["6", 0] if has_turbo_lora else ["2", 0],
                "scheduler": "simple",
                "steps": steps,
                "denoise": 1.0,
            },
            "class_type": "BasicScheduler",
        },
        "10": {
            "inputs": {
                "model": ["6", 0] if has_turbo_lora else ["2", 0],
                "conditioning": ["7", 0],
            },
            "class_type": "BasicGuider",
        },
        "11": {
            "inputs": {"noise_seed": seed},
            "class_type": "RandomNoise",
        },
        "12": {
            "inputs": {
                "noise": ["11", 0],
                "guider": ["10", 0],
                "sampler": ["8", 0],
                "sigmas": ["9", 0],
                "latent_image": ["7", 1],
            },
            "class_type": "SamplerCustomAdvanced",
        },
        "13": {
            "inputs": {"samples": ["12", 0], "vae": ["4", 0]},
            "class_type": "VAEDecode",
        },
        "14": {
            "inputs": {"samples": ["12", 1], "vae": ["5", 0]},
            "class_type": "VAEDecodeAudio",
        },
        "15": {
            "inputs": {
                "images": ["13", 0],
                "audio": ["14", 0],
                "fps": 24.0,
                "codec": "auto",
            },
            "class_type": "CreateVideo",
        },
        "16": {
            "inputs": {
                "video": ["15", 0],
                "filename_prefix": filename_prefix or ("VidGen_V2VC" if uploaded_image_filename else "VidGen_V2V"),
                "format": "auto",
            },
            "class_type": "SaveVideo",
        },
    }

    if has_turbo_lora:
        workflow["6"] = {
            "inputs": {
                "model": ["2", 0],
                "lora_name": turbo_lora_name,
                "strength_model": 1.0,
            },
            "class_type": "LoraLoaderModelOnly",
        }

    if uploaded_image_filename:
        workflow["1"] = {
            "inputs": {"image": uploaded_image_filename, "upload": "image"},
            "class_type": "LoadImage",
        }
        workflow["7"]["inputs"]["ref_images.ref_image_0"] = ["1", 0]

    return workflow
