"""
Zero-overhead Safety Guard for VidGen + ComfyUI.
Does NOT throttle GPU or CPU performance during normal operation.
Only intervenes before/during generation if:
  1. System RAM / Commit memory is critically low (VRAM overflow risk -> BSOD/freeze).
  2. GPU or CPU temperature reaches critical thermal limits.
"""

import ctypes
import subprocess
import logging
import requests

log = logging.getLogger("vidgen.safety")

# Thresholds (tuned for 48 GB RAM + 16 GB RTX 5080 running MiniMax H3)
MIN_PREFLIGHT_FREE_RAM_GB = 3.5
MIN_PREFLIGHT_FREE_COMMIT_GB = 4.0
CRITICAL_LIVE_FREE_RAM_GB = 1.5
CRITICAL_LIVE_MEM_LOAD_PCT = 96
CRITICAL_LIVE_FREE_COMMIT_GB = 2.0
POST_GEN_UNLOAD_RAM_THRESHOLD_GB = 6.0

CRITICAL_GPU_TEMP_C = 90
CRITICAL_CPU_TEMP_C = 95


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def get_system_memory() -> dict:
    """Read Windows physical RAM and commit/pagefile availability in <1ms."""
    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
    gb = 1024 ** 3
    return {
        "mem_load_pct": int(stat.dwMemoryLoad),
        "total_ram_gb": round(stat.ullTotalPhys / gb, 2),
        "free_ram_gb": round(stat.ullAvailPhys / gb, 2),
        "free_commit_gb": round(stat.ullAvailPageFile / gb, 2),
    }


def get_gpu_telemetry() -> dict:
    """Query NVIDIA GPU temperature and VRAM via nvidia-smi."""
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=temperature.gpu,memory.used,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=2,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).strip()
        first_line = out.splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        return {
            "gpu_temp_c": int(float(parts[0])),
            "vram_used_mb": int(float(parts[1])),
            "vram_total_mb": int(float(parts[2])),
            "vram_free_mb": int(float(parts[3])),
        }
    except Exception:
        return {"gpu_temp_c": None, "vram_used_mb": None, "vram_total_mb": None, "vram_free_mb": None}


def get_cpu_temp_c() -> float | None:
    """Best-effort Windows WMI thermal zone check (returns None if unsupported by motherboard)."""
    try:
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty CurrentTemperature)",
            ],
            text=True,
            timeout=2,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).strip()
        if out and out.isdigit():
            # WMI returns tenths of Kelvin
            return round((int(out) / 10.0) - 273.15, 1)
    except Exception:
        pass
    return None


def get_safety_snapshot(include_cpu_temp: bool = False) -> dict:
    """Collect current RAM, GPU, and optional CPU thermal telemetry."""
    mem = get_system_memory()
    gpu = get_gpu_telemetry()
    cpu_temp = get_cpu_temp_c() if include_cpu_temp else None
    return {**mem, **gpu, "cpu_temp_c": cpu_temp}


def check_preflight_safety(comfy_url: str) -> tuple[bool, str | None, dict]:
    """
    Verify system has enough RAM/commit and safe temperatures before starting a job.
    If RAM is tight, tries freeing ComfyUI cache first.
    """
    snap = get_safety_snapshot(include_cpu_temp=True)

    if snap["gpu_temp_c"] is not None and snap["gpu_temp_c"] >= CRITICAL_GPU_TEMP_C:
        return False, f"GPU temperature too high ({snap['gpu_temp_c']}°C >= {CRITICAL_GPU_TEMP_C}°C). Waiting for cooldown.", snap

    if snap["cpu_temp_c"] is not None and snap["cpu_temp_c"] >= CRITICAL_CPU_TEMP_C:
        return False, f"CPU temperature too high ({snap['cpu_temp_c']}°C >= {CRITICAL_CPU_TEMP_C}°C). Waiting for cooldown.", snap

    if snap["free_ram_gb"] < MIN_PREFLIGHT_FREE_RAM_GB or snap["free_commit_gb"] < MIN_PREFLIGHT_FREE_COMMIT_GB:
        log.warning("Low preflight memory (RAM: %.2f GB free, Commit: %.2f GB free). Requesting ComfyUI /free...", snap["free_ram_gb"], snap["free_commit_gb"])
        try:
            requests.post(f"{comfy_url}/free", json={"unload_models": True, "free_memory": True}, timeout=4)
        except Exception:
            pass
        snap = get_safety_snapshot(include_cpu_temp=False)
        if snap["free_ram_gb"] < MIN_PREFLIGHT_FREE_RAM_GB or snap["free_commit_gb"] < MIN_PREFLIGHT_FREE_COMMIT_GB:
            return (
                False,
                f"Safety Guard: Insufficient system memory (RAM free: {snap['free_ram_gb']} GB, Commit free: {snap['free_commit_gb']} GB) to safely run MiniMax H3.",
                snap,
            )

    return True, None, snap


def check_live_danger(snap: dict) -> str | None:
    """Return a danger reason string if system is about to OOM-crash or overheat."""
    if snap["free_ram_gb"] < CRITICAL_LIVE_FREE_RAM_GB:
        return f"Critical low System RAM ({snap['free_ram_gb']} GB free) — aborted to prevent system crash."
    if snap["mem_load_pct"] >= CRITICAL_LIVE_MEM_LOAD_PCT and snap["free_commit_gb"] < CRITICAL_LIVE_FREE_COMMIT_GB:
        return f"Critical memory pressure ({snap['mem_load_pct']}% RAM, {snap['free_commit_gb']} GB commit free) — aborted to prevent freeze."
    if snap["gpu_temp_c"] is not None and snap["gpu_temp_c"] >= CRITICAL_GPU_TEMP_C:
        return f"Critical GPU temperature ({snap['gpu_temp_c']}°C) — aborted to protect hardware."
    return None


def emergency_abort_comfy(comfy_url: str, prompt_id: str | None = None) -> None:
    """Interrupt active ComfyUI execution and unload models to immediately reclaim RAM/VRAM."""
    try:
        payload = {"prompt_id": prompt_id} if prompt_id else {}
        requests.post(f"{comfy_url}/interrupt", json=payload, timeout=2)
    except Exception:
        pass
    try:
        requests.post(f"{comfy_url}/free", json={"unload_models": True, "free_memory": True}, timeout=3)
    except Exception:
        pass
