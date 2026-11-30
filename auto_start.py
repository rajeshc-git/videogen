"""
VidGen Auto-Start Orchestrator
1. Launches Comfy Desktop and waits for ComfyUI (port 8188). If Comfy Desktop
   does not auto-start the RAJESH instance in time, launches RAJESH ComfyUI directly.
2. Starts VidGen FastAPI frontend (server.py on port 7860).
3. Starts a fresh Cloudflare Quick Tunnel pointing to http://localhost:7860.
4. Emails the generated https://*.trycloudflare.com URL via Office365 SMTP.
5. Keeps supervising the frontend and tunnel processes.
"""

import os
import re
import sys
import time
import socket
import smtplib
import logging
import argparse
import subprocess
from datetime import datetime
from email.message import EmailMessage
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGS_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOGS_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(LOGS_DIR, "autostart.log"), encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("vidgen.autostart")


def load_env(env_path: str) -> dict[str, str]:
    """Load key=value pairs from .env without external dependencies."""
    cfg: dict[str, str] = {}
    if not os.path.isfile(env_path):
        return cfg
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            cfg[key.strip()] = val.strip().strip('"').strip("'")
    return cfg


def is_http_ready(url: str, timeout: float = 2.0) -> bool:
    """Return True if an HTTP GET returns 200."""
    try:
        r = requests.get(url, timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def wait_for_http(url: str, timeout_sec: int, label: str) -> bool:
    """Poll an HTTP endpoint until it returns 200 or timeout expires."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if is_http_ready(url):
            log.info("%s is online at %s", label, url)
            return True
        time.sleep(2)
    return False


def ensure_comfyui_running(cfg: dict[str, str]) -> bool:
    """Launch Comfy Desktop and ensure ComfyUI API on port 8188 is ready."""
    comfy_url = cfg.get("COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
    stats_url = f"{comfy_url}/system_stats"

    if is_http_ready(stats_url):
        log.info("ComfyUI is already running at %s", comfy_url)
        return True

    desktop_exe = cfg.get("COMFY_DESKTOP_EXE", "")
    if desktop_exe and os.path.isfile(desktop_exe):
        log.info("Launching Comfy Desktop: %s", desktop_exe)
        subprocess.Popen(
            [desktop_exe],
            cwd=os.path.dirname(desktop_exe),
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        if wait_for_http(stats_url, timeout_sec=15, label="ComfyUI (via Comfy Desktop)"):
            return True
        log.warning("Comfy Desktop did not bring up port 8188 within 15s; launching RAJESH ComfyUI backend directly.")

    # Direct fallback for the single installed RAJESH ComfyUI flow
    py_exe = cfg.get("COMFY_PYTHON_EXE", "")
    main_py = cfg.get("COMFY_MAIN_PY", "")
    if not (os.path.isfile(py_exe) and os.path.isfile(main_py)):
        log.error("ComfyUI fallback binaries not found (%s / %s)", py_exe, main_py)
        return False

    shared_dir = cfg.get("COMFY_SHARED_DIR", "")
    model_yaml = cfg.get("COMFY_MODEL_PATHS_YAML", "")
    cmd = [py_exe, main_py, "--listen", "127.0.0.1", "--port", "8188", "--enable-manager"]
    if model_yaml and os.path.isfile(model_yaml):
        cmd.extend(["--extra-model-paths-config", model_yaml])
    if shared_dir and os.path.isdir(shared_dir):
        cmd.extend([
            "--input-directory", os.path.join(shared_dir, "input"),
            "--output-directory", os.path.join(shared_dir, "output"),
        ])

    comfy_log = open(os.path.join(LOGS_DIR, "comfyui.log"), "a", encoding="utf-8")
    log.info("Starting RAJESH ComfyUI backend directly...")
    subprocess.Popen(
        cmd,
        cwd=os.path.dirname(main_py),
        stdout=comfy_log,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if wait_for_http(stats_url, timeout_sec=90, label="ComfyUI (RAJESH backend)"):
        return True

    log.error("ComfyUI failed to become ready on %s", comfy_url)
    return False


def ensure_frontend_running(port: int) -> subprocess.Popen | None:
    """Start VidGen server.py on the configured port if not already running."""
    status_url = f"http://127.0.0.1:{port}/api/status"
    if is_http_ready(status_url):
        log.info("VidGen frontend already running on port %d", port)
        return None

    server_log = open(os.path.join(LOGS_DIR, "vidgen_server.log"), "a", encoding="utf-8")
    log.info("Starting VidGen frontend (server.py) on port %d...", port)
    proc = subprocess.Popen(
        [sys.executable, os.path.join(BASE_DIR, "server.py")],
        cwd=BASE_DIR,
        stdout=server_log,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if not wait_for_http(status_url, timeout_sec=30, label="VidGen Frontend"):
        log.error("VidGen frontend did not respond on port %d", port)
    return proc


def start_fresh_cloudflare_tunnel(cloudflared_exe: str, port: int) -> tuple[subprocess.Popen, str]:
    """Kill any stale cloudflared process and start a fresh Quick Tunnel."""
    if not os.path.isfile(cloudflared_exe):
        raise FileNotFoundError(f"cloudflared.exe not found at {cloudflared_exe}")

    subprocess.run(
        ["taskkill", "/F", "/IM", "cloudflared.exe"],
        capture_output=True,
        text=True,
    )
    time.sleep(1)

    log.info("Starting fresh Cloudflare Tunnel for http://localhost:%d ...", port)
    proc = subprocess.Popen(
        [cloudflared_exe, "tunnel", "--url", f"http://localhost:{port}", "--no-autoupdate"],
        cwd=BASE_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    tunnel_log_path = os.path.join(LOGS_DIR, "cloudflared.log")
    url_pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
    tunnel_url = None
    deadline = time.time() + 45

    with open(tunnel_log_path, "w", encoding="utf-8") as cf_log:
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"cloudflared exited early with code {proc.returncode}")
            line = proc.stdout.readline()
            if line:
                cf_log.write(line)
                cf_log.flush()
                match = url_pattern.search(line)
                if match:
                    tunnel_url = match.group(0)
                    log.info("Cloudflare Tunnel URL acquired: %s", tunnel_url)
                    break
            else:
                time.sleep(0.2)

    if not tunnel_url:
        raise TimeoutError("Timed out waiting for trycloudflare.com URL from cloudflared")

    return proc, tunnel_url


def send_tunnel_email(cfg: dict[str, str], tunnel_url: str, comfy_ready: bool, port: int) -> None:
    """Send the latest Cloudflare tunnel URL via Office365 SMTP."""
    host = cfg["SMTP_HOST"]
    port_smtp = int(cfg.get("SMTP_PORT", "587"))
    secure = cfg.get("SMTP_SECURE", "false").lower() == "true"
    user = cfg["SMTP_USER"]
    password = cfg["SMTP_PASSWORD"]
    recipients = [addr.strip() for addr in cfg["EMAIL_TO"].split(",") if addr.strip()]

    hostname = socket.gethostname()
    now_str = datetime.now().strftime("%Y-%m-%d %I:%M %p")
    comfy_badge = "Online (port 8188)" if comfy_ready else "Starting / Check Logs"

    msg = EmailMessage()
    msg["Subject"] = f"VidGen Studio Ready — {tunnel_url}"
    msg["From"] = user
    msg["To"] = ", ".join(recipients)

    msg.set_content(
        f"VidGen Studio has started on {hostname} ({now_str}).\n\n"
        f"Public Cloudflare URL: {tunnel_url}\n"
        f"Local URL: http://localhost:{port}\n"
        f"ComfyUI Status: {comfy_badge}\n"
    )
    msg.add_alternative(
        f"""
        <html>
          <body style="font-family:Segoe UI,Arial,sans-serif;color:#111827;line-height:1.5;">
            <h2 style="margin-bottom:8px;">VidGen Studio is Online</h2>
            <p>Your PC (<strong>{hostname}</strong>) booted and started ComfyUI, VidGen, and a fresh Cloudflare Tunnel at <strong>{now_str}</strong>.</p>
            <p style="margin:18px 0;">
              <a href="{tunnel_url}" style="background:#111827;color:#ffffff;padding:12px 20px;border-radius:8px;text-decoration:none;font-weight:600;display:inline-block;">
                Open VidGen Studio
              </a>
            </p>
            <p><strong>Tunnel URL:</strong> <a href="{tunnel_url}">{tunnel_url}</a><br/>
               <strong>Local URL:</strong> http://localhost:{port}<br/>
               <strong>ComfyUI:</strong> {comfy_badge}</p>
          </body>
        </html>
        """,
        subtype="html",
    )

    last_err = None
    for attempt in range(1, 4):
        try:
            if secure:
                with smtplib.SMTP_SSL(host, port_smtp, timeout=20) as server:
                    server.login(user, password)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(host, port_smtp, timeout=20) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(user, password)
                    server.send_message(msg)
            log.info("Email sent successfully to %s (attempt %d)", ", ".join(recipients), attempt)
            return
        except Exception as exc:
            last_err = exc
            log.warning("Email send attempt %d failed: %s", attempt, exc)
            time.sleep(5)

    raise RuntimeError(f"Failed to send email after 3 attempts: {last_err}")


def main() -> int:
    parser = argparse.ArgumentParser(description="VidGen Auto-Start Orchestrator")
    parser.add_argument("--test-email", action="store_true", help="Send a test email and exit")
    args = parser.parse_args()

    cfg = load_env(os.path.join(BASE_DIR, ".env"))
    port = int(cfg.get("FRONTEND_PORT", "7860"))

    if args.test_email:
        send_tunnel_email(cfg, "https://test-check.trycloudflare.com", comfy_ready=True, port=port)
        return 0

    comfy_ready = ensure_comfyui_running(cfg)
    frontend_proc = ensure_frontend_running(port)

    cf_proc, tunnel_url = start_fresh_cloudflare_tunnel(
        cfg.get("CLOUDFLARED_EXE", r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        port,
    )

    try:
        send_tunnel_email(cfg, tunnel_url, comfy_ready, port)
    except Exception as exc:
        log.error("Could not send tunnel email: %s", exc)

    # Keep draining cloudflared output and supervising child processes
    tunnel_log_path = os.path.join(LOGS_DIR, "cloudflared.log")
    with open(tunnel_log_path, "a", encoding="utf-8") as cf_log:
        while cf_proc.poll() is None:
            line = cf_proc.stdout.readline()
            if line:
                cf_log.write(line)
                cf_log.flush()
            else:
                time.sleep(1)

    if frontend_proc and frontend_proc.poll() is not None:
        log.warning("Frontend process exited with code %s", frontend_proc.returncode)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
