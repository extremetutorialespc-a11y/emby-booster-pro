#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Emby Optimizer Pro (Synology Edition) - Versión ampliada
- Arranca en modo automático al ejecutarse
- Comprueba el estado cada segundo (configurable)
- Optimiza memoria, CPU, red, disco y Emby (incl. ffmpeg children)
- Controles seguros, cooldowns para acciones, logs rotativos
- Opcional: servidor HTTP de estado (puedes desactivarlo)
- Modo dry-run disponible para pruebas
- Diseñado para DSM (Synology) pero funciona en Linux genérico

Guardar como: emby_optimizer_pro.py
Requisitos: python3, psutil (pip install psutil)
Opcionales: requests (solo si quieres chequear HTTP de Emby), but socket used by default.
"""

from __future__ import annotations
import os
import sys
import time
import json
import psutil
import socket
import logging
import threading
import subprocess
import platform
import shutil
import argparse
import http.server
import socketserver
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Dict, Optional, Tuple

# ---------------------------
# CONFIGURACIÓN POR DEFECTO
# ---------------------------
APP_NAME = "EmbyOptimizerPro"
DEFAULT_CONFIG_PATH = Path.home() / ".emby_optimizer_pro.json"
LOG_DIR = Path.home() / ".emby_optimizer_logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "emby_optimizer_pro.log"

CHECK_INTERVAL_DEFAULT = 1.0  # segundos entre comprobaciones
MEMORY_CLEAN_THRESHOLD = 75     # % RAM a partir del cual intentamos liberar caches
CPU_HIGH_THRESHOLD = 90         # % CPU total para acciones agresivas
CPU_PER_PROCESS_THRESHOLD = 60  # % por proceso para considerar renice/limitar
SWAP_USAGE_THRESHOLD = 40       # % swap que provoca swapoff/swapon
NET_BYTES_PER_SEC_HIGH = 5 * 1024 * 1024  # 5 MB/s -> heurística de congestión
EMBY_DEFAULT_HOST = "127.0.0.1"
EMBY_DEFAULT_PORT = 8096

# cooldowns para evitar spam de acciones (en segundos)
COOLDOWNS = {
    "drop_caches": 60,
    "restart_emby": 30,
    "renice": 30,
    "throttle_noisy": 20,
    "adjust_net": 120,
    "readahead": 300,
    "swap_cycle": 300,
}

# ---------------------------
# LOGGING
# ---------------------------
LOG_FMT = "%(asctime)s %(levelname)s: %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FMT, handlers=[
    logging.FileHandler(LOG_FILE, encoding="utf-8"),
    logging.StreamHandler(sys.stdout)
])
logger = logging.getLogger(APP_NAME)
logger.info(f"{APP_NAME} starting (log: {LOG_FILE})")

# ---------------------------
# UTILIDADES SISTEMA
# ---------------------------
def is_synology() -> bool:
    try:
        if Path("/etc/synoinfo.conf").exists():
            return True
        return "synology" in platform.platform().lower()
    except Exception:
        return False

def run_cmd(cmd: str, capture_output: bool = False, shell: bool = True) -> Tuple[int, str]:
    """
    Ejecuta comando. Retorna (rc, stdout).
    shell=True por conveniencia para usar pipes; si necesitas mayor seguridad,
    modifica este helper para pasar listas y shell=False.
    """
    try:
        if capture_output:
            out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, shell=shell, universal_newlines=True)
            return 0, out.strip()
        else:
            rc = os.system(cmd)
            return rc, ""
    except subprocess.CalledProcessError as e:
        return e.returncode, getattr(e, "output", "") or ""
    except Exception as e:
        return -1, str(e)

def can_run_privileged_ops() -> bool:
    return os.geteuid() == 0 if hasattr(os, "geteuid") else False

def port_is_open(host: str, port: int, timeout: float=0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False

# ---------------------------
# CONFIG (GUARDAR / CARGAR)
# ---------------------------
class Config:
    def __init__(self, path: Path = DEFAULT_CONFIG_PATH):
        self.path = path
        self.data = {
            "check_interval": CHECK_INTERVAL_DEFAULT,
            "memory_clean_threshold": MEMORY_CLEAN_THRESHOLD,
            "cpu_high_threshold": CPU_HIGH_THRESHOLD,
            "cpu_process_threshold": CPU_PER_PROCESS_THRESHOLD,
            "swap_threshold": SWAP_USAGE_THRESHOLD,
            "net_high_bps": NET_BYTES_PER_SEC_HIGH,
            "emby_host": EMBY_DEFAULT_HOST,
            "emby_port": EMBY_DEFAULT_PORT,
            "dry_run": False,
            "http_status_server": False,
            "http_status_port": 8085,
            "enable_net_qos": True,
            "readahead_kb": 512,
            "apply_sysctl_net": True,
        }
        self.load()

    def load(self):
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    stored = json.load(f)
                    self.data.update(stored)
                    logger.info(f"Configuración cargada desde {self.path}")
            except Exception as e:
                logger.warning(f"No se pudo leer config {self.path}: {e}")

    def save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
            logger.info(f"Configuración guardada en {self.path}")
        except Exception as e:
            logger.warning(f"No se pudo guardar config: {e}")

# ---------------------------
# ESTADO Y COOLDOWNS
# ---------------------------
class ActionCooldowns:
    def __init__(self):
        self._last: Dict[str, datetime] = {}

    def ok(self, action: str) -> bool:
        now = datetime.now()
        last = self._last.get(action)
        cd = COOLDOWNS.get(action, 30)
        if last is None or (now - last).total_seconds() >= cd:
            self._last[action] = now
            return True
        return False

cooldowns = ActionCooldowns()

# ---------------------------
# FUNCIONES DE OPTIMIZACIÓN
# ---------------------------
class Optimizer:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._last_net = psutil.net_io_counters()
        self._last_net_time = time.time()

    # -------- Emby detection & control --------
    def detect_emby_pids(self) -> List[int]:
        matches = []
        for p in psutil.process_iter(['pid', 'name', 'cmdline']):
            try:
                name = (p.info.get('name') or "").lower()
                cmdline = " ".join(p.info.get('cmdline') or [])
                if "emby" in name or "embyserver" in name or "emby" in cmdline.lower():
                    matches.append(p.info['pid'])
            except Exception:
                pass
        return matches

    def emby_responding(self) -> bool:
        host = self.cfg.data.get("emby_host", EMBY_DEFAULT_HOST)
        port = int(self.cfg.data.get("emby_port", EMBY_DEFAULT_PORT))
        return port_is_open(host, port)

    def restart_emby_service(self) -> bool:
        if not cooldowns.ok("restart_emby"):
            logger.debug("restart_emby cooldown active")
            return False
        logger.warning("Intentando reiniciar servicio Emby")
        if self.cfg.data.get("dry_run"):
            logger.info("[dry-run] restart_emby skipped")
            return False
        # Intentamos varios métodos (DSM synopkg, synoservice, systemctl, init.d)
        methods = [
            "sudo synopkg restart EmbyServer",           # Synology package (nombre puede variar)
            "sudo synoservice --restart pkgctl-emby",    # otro intento DSM
            "sudo systemctl restart emby-server",        # systemd
            "sudo /etc/init.d/emby-server restart",      # SysV fallback
        ]
        for cmd in methods:
            rc, out = run_cmd(cmd, capture_output=True)
            if rc == 0:
                logger.info(f"Servicio Emby reiniciado correctamente con: {cmd}")
                return True
            else:
                logger.debug(f"Intento reinicio con '{cmd}' rc={rc} out={out}")
        logger.error("No se pudo reiniciar servicio Emby (intentos realizados).")
        return False

    # -------- Memory & Swap --------
    def check_and_drop_caches(self) -> bool:
        thr = int(self.cfg.data.get("memory_clean_threshold", MEMORY_CLEAN_THRESHOLD))
        mem = psutil.virtual_memory()
        logger.debug(f"Memoria usada: {mem.percent}% (umbral {thr}%)")
        if mem.percent < thr:
            return False
        if not cooldowns.ok("drop_caches"):
            logger.debug("drop_caches cooldown")
            return False
        logger.info("Intentando liberar caches (drop_caches)")
        if self.cfg.data.get("dry_run"):
            logger.info("[dry-run] drop_caches skipped")
            return True
        if not can_run_privileged_ops():
            logger.warning("No hay permisos root para drop_caches; saltando.")
            return False
        rc, out = run_cmd("sync && echo 3 > /proc/sys/vm/drop_caches", capture_output=True)
        if rc == 0:
            logger.info("drop_caches ejecutado.")
            return True
        logger.warning(f"drop_caches rc={rc} out={out}")
        return False

    def check_and_cycle_swap(self) -> bool:
        swap = psutil.swap_memory()
        thr = int(self.cfg.data.get("swap_threshold", SWAP_USAGE_THRESHOLD))
        logger.debug(f"Swap usage: {swap.percent}% (thr {thr}%)")
        if swap.percent < thr:
            return False
        if not cooldowns.ok("swap_cycle"):
            logger.debug("swap_cycle cooldown")
            return False
        logger.warning("Swap alto detectado; intentamos ciclo swapoff/swapon")
        if self.cfg.data.get("dry_run"):
            logger.info("[dry-run] swap cycle skipped")
            return True
        if not can_run_privileged_ops():
            logger.warning("Requiere root para swapoff/swapon; saltando.")
            return False
        rc, out = run_cmd("sudo swapoff -a && sudo swapon -a", capture_output=True)
        logger.info(f"swap cycle rc={rc}")
        return rc == 0

    # -------- CPU --------
    def throttle_noisy_processes(self) -> int:
        """
        Reduce prioridad (renice) a procesos ruidosos que no sean Emby y que superen CPU threshold.
        Returns: número de procesos tocados.
        """
        thr = int(self.cfg.data.get("cpu_process_threshold", CPU_PER_PROCESS_THRESHOLD))
        changed = 0
        for p in psutil.process_iter(['pid', 'name', 'cpu_percent']):
            try:
                name = (p.info.get('name') or "").lower()
                if "emby" in name:
                    continue
                cpu = p.info.get('cpu_percent') or 0.0
                if cpu >= thr:
                    if not cooldowns.ok("renice"):
                        continue
                    pid = p.info['pid']
                    logger.info(f"Renice proceso {pid} ({name}) cpu={cpu:.1f}%")
                    if self.cfg.data.get("dry_run"):
                        logger.info("[dry-run] renice skipped")
                    else:
                        try:
                            if sys.platform.startswith("linux"):
                                run_cmd(f"sudo renice +10 -p {pid}")
                            else:
                                pnice = psutil.BELOW_NORMAL_PRIORITY_CLASS
                                psutil.Process(pid).nice(pnice)
                        except Exception as e:
                            logger.debug(f"Error renice {pid}: {e}")
                    changed += 1
            except Exception:
                pass
        if changed > 0:
            logger.info(f"Renice aplicado a {changed} procesos")
        return changed

    # -------- Network --------
    def network_rate(self) -> float:
        """Devuelve bytes por segundo aproximados desde el último muestreo."""
        now = time.time()
        now_counters = psutil.net_io_counters()
        dt = max(0.1, now - self._last_net_time)
        bps = (now_counters.bytes_recv + now_counters.bytes_sent) - (self._last_net.bytes_recv + self._last_net.bytes_sent)
        self._last_net = now_counters
        self._last_net_time = now
        return bps / dt

    def apply_network_qos(self) -> bool:
        """Aplica ajustes de QoS ligeros (ej: fq_codel) si detecta congestión."""
        if not self.cfg.data.get("enable_net_qos", True):
            return False
        bps = self.network_rate()
        thr = int(self.cfg.data.get("net_high_bps", NET_BYTES_PER_SEC_HIGH))
        logger.debug(f"Net rate {bps} B/s (thr {thr} B/s)")
        if bps < thr:
            return False
        if not cooldowns.ok("adjust_net"):
            logger.debug("adjust_net cooldown")
            return False
        logger.warning(f"Tráfico alto detectado: {bps/1024/1024:.2f} MB/s -> aplicando QoS (fq_codel) si está disponible")
        if self.cfg.data.get("dry_run"):
            logger.info("[dry-run] apply_network_qos skipped")
            return True
        # Intentamos aplicar settings en eth0 (nota: en Synology la interfaz podría llamarse diferente)
        iface = "eth0"
        # comprobar interface existe
        if shutil.which("tc") is None:
            logger.warning("tc no encontrado; no se puede aplicar QoS")
            return False
        cmd = f"sudo tc qdisc replace dev {iface} root fq_codel"
        rc, out = run_cmd(cmd, capture_output=True)
        logger.info(f"tc rc={rc} out={out}")
        return rc == 0

    # -------- Disk / IO --------
    def adjust_readahead(self) -> bool:
        if not cooldowns.ok("readahead"):
            return False
        ra_kb = int(self.cfg.data.get("readahead_kb", 512))
        if self.cfg.data.get("dry_run"):
            logger.info("[dry-run] adjust_readahead skipped")
            return False
        # Encontrar dispositivo de la raíz
        try:
            df = shutil.which("df")
            if not df:
                logger.debug("df no disponible")
                return False
            out = run_cmd("df /", capture_output=True)[1]
            lines = out.splitlines()
            if len(lines) >= 2:
                dev = lines[1].split()[0]
                cmd = f"sudo blockdev --setra {ra_kb} {dev}"
                rc, out = run_cmd(cmd, capture_output=True)
                logger.info(f"Readahead {ra_kb}KB aplicado a {dev} rc={rc}")
                return rc == 0
        except Exception as e:
            logger.debug(f"Error ajustar readahead: {e}")
        return False

    # -------- ffmpeg / transcode helpers --------
    def detect_ffmpeg_children_of_emby(self, emby_pids: Optional[List[int]] = None) -> List[int]:
        if emby_pids is None:
            emby_pids = self.detect_emby_pids()
        ffmpegs = []
        emby_set = set(emby_pids)
        for p in psutil.process_iter(['pid', 'name', 'ppid', 'cmdline']):
            try:
                name = (p.info.get('name') or '').lower()
                if 'ffmpeg' in name:
                    ppid = p.info.get('ppid')
                    # si su padre está en emby_pids o cmdline sugiere emby
                    if (ppid in emby_set) or any("emby" in (c or "").lower() for c in p.info.get('cmdline') or []):
                        ffmpegs.append(p.info['pid'])
            except Exception:
                pass
        logger.debug(f"ffmpeg children detected: {ffmpegs}")
        return ffmpegs

    def apply_transcode_accelerator(self) -> bool:
        """
        Ajusta afinidad/nice/ionice para ffmpeg y Emby.
        """
        logger.info("Aplicando Transcode Accelerator...")
        emby_pids = self.detect_emby_pids()
        ffmpegs = self.detect_ffmpeg_children_of_emby(emby_pids)
        if not emby_pids and not ffmpegs:
            logger.info("No se detectó Emby ni ffmpeg activos.")
            return False
        if self.cfg.data.get("dry_run"):
            logger.info("[dry-run] apply_transcode_accelerator skipped")
            return False

        cores_total = psutil.cpu_count(logical=True) or 1
        # heurística: mitad inferior para ffmpeg
        half = max(1, cores_total // 2)
        ffmpeg_cores = list(range(half))
        emby_ctrl_core = [min(cores_total - 1, half)]  # un core alto para control

        # apply affinity + ionice + nice
        for pid in ffmpegs:
            try:
                p = psutil.Process(pid)
                p.cpu_affinity(ffmpeg_cores)
                logger.info(f"ffmpeg {pid}: afinidad {ffmpeg_cores}")
                try:
                    p.nice(-10)
                except Exception:
                    pass
                # intento ionice
                if shutil.which("ionice"):
                    run_cmd(f"sudo ionice -c 1 -n 0 -p {pid}")
            except Exception as e:
                logger.debug(f"Error aplicar transcode a {pid}: {e}")

        # Emby server: darle afinidad mezclada
        for pid in emby_pids:
            try:
                p = psutil.Process(pid)
                combined = sorted(set(ffmpeg_cores + emby_ctrl_core))
                p.cpu_affinity(combined)
                logger.info(f"Emby {pid}: afinidad {combined}")
                try:
                    p.nice(-10)
                except Exception:
                    pass
            except Exception as e:
                logger.debug(f"Error Emby affinity: {e}")

        # readahead + net buffers si corresponde
        if is_synology() or shutil.which("sysctl"):
            if self.cfg.data.get("apply_sysctl_net", True):
                self._apply_net_buffers()
        self.adjust_readahead()
        return True

    def _apply_net_buffers(self):
        if self.cfg.data.get("dry_run"):
            logger.info("[dry-run] _apply_net_buffers skipped")
            return False
        if not can_run_privileged_ops():
            logger.warning("Requiere privilegios para aplicar sysctl net buffers; saltando.")
            return False
        cmds = [
            "sudo sysctl -w net.core.rmem_max=8388608",
            "sudo sysctl -w net.core.wmem_max=8388608",
            "sudo sysctl -w net.ipv4.tcp_rmem='4096 87380 8388608'",
            "sudo sysctl -w net.ipv4.tcp_wmem='4096 65536 8388608'"
        ]
        success = True
        for c in cmds:
            rc, out = run_cmd(c, capture_output=True)
            logger.debug(f"sysctl cmd '{c}' rc={rc} out={out}")
            if rc != 0:
                success = False
        if success:
            logger.info("Buffers de red ajustados por sysctl")
        return success

    # -------- housekeeping --------
    def kill_zombies(self) -> int:
        count = 0
        for proc in psutil.process_iter(['pid', 'status']):
            try:
                if proc.info.get('status') == psutil.STATUS_ZOMBIE:
                    try:
                        proc.kill()
                        count += 1
                    except Exception:
                        pass
            except Exception:
                pass
        if count:
            logger.info(f"Eliminados {count} procesos zombie")
        return count

# ---------------------------
# HTTP STATUS SERVER (opcional)
# ---------------------------
class StatusHTTPRequestHandler(http.server.BaseHTTPRequestHandler):
    def __init__(self, optimizer: Optimizer, cfg: Config, *args, **kwargs):
        self.optimizer = optimizer
        self.cfg = cfg
        super().__init__(*args, **kwargs)

    def do_GET(self):
        if self.path not in ("/", "/status"):
            self.send_response(404)
            self.end_headers()
            return
        # construir status JSON ligero
        data = {
            "time": datetime.utcnow().isoformat()+"Z",
            "emby_up": self.optimizer.emby_responding(),
            "emby_pids": self.optimizer.detect_emby_pids(),
            "cpu_percent": psutil.cpu_percent(interval=0.1),
            "mem_percent": psutil.virtual_memory().percent,
        }
        payload = json.dumps(data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

def start_status_server(optimizer: Optimizer, cfg: Config, port: int):
    class HandlerFactory:
        def __init__(self, optimizer, cfg):
            self.optimizer = optimizer
            self.cfg = cfg
        def __call__(self, *args, **kwargs):
            StatusHTTPRequestHandler(self.optimizer, self.cfg, *args, **kwargs)
    try:
        httpd = socketserver.TCPServer(("0.0.0.0", port), HandlerFactory(optimizer, cfg))
        logger.info(f"HTTP status server listening on 0.0.0.0:{port}")
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd
    except Exception as e:
        logger.error(f"No se pudo iniciar HTTP status server: {e}")
        return None

# ---------------------------
# AUTO-OPTIMIZER LOOP
# ---------------------------
class AutoOptimizer:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.optimizer = Optimizer(cfg)
        self.running = False
        self.thread: Optional[threading.Thread] = None

    def start(self):
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()
        logger.info("Auto-optimizer iniciado")

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2)
        logger.info("Auto-optimizer detenido")

    def _run_loop(self):
        check_interval = float(self.cfg.data.get("check_interval", CHECK_INTERVAL_DEFAULT))
        while self.running:
            try:
                # 1) Comprobar Emby
                emby_up = self.optimizer.emby_responding()
                if not emby_up:
                    logger.warning("Emby no responde")
                    if self.optimizer.restart_emby_service():
                        logger.info("Emby reiniciado por falta de respuesta")
                # 2) Memoria
                self.optimizer.check_and_drop_caches()
                # 3) Swap
                self.optimizer.check_and_cycle_swap()
                # 4) CPU - renice procesos ruidosos
                self.optimizer.throttle_noisy_processes()
                # 5) Network
                self.optimizer.apply_network_qos()
                # 6) Transcode accelerator heuristics: si detecta ffmpeg, aplica acelerador
                emby_pids = self.optimizer.detect_emby_pids()
                ffmpegs = self.optimizer.detect_ffmpeg_children_of_emby(emby_pids)
                if ffmpegs:
                    logger.info(f"Detectados {len(ffmpegs)} procesos ffmpeg: aplicando transcode accelerator")
                    self.optimizer.apply_transcode_accelerator()
                # 7) Kill zombies
                self.optimizer.kill_zombies()
                # 8) Periodic readahead adjust (menos frecuente)
                # handled by cooldown inside optimizer.adjust_readahead
                self.optimizer.adjust_readahead()
            except Exception as e:
                logger.exception(f"Error en auto-loop: {e}")
            # sleep
            time.sleep(check_interval)

# ---------------------------
# CLI mínimal
# ---------------------------
def cli_interactive(cfg: Config, auto: AutoOptimizer):
    print(f"{APP_NAME} - CLI (type 'help' for commands). Dry-run: {cfg.data.get('dry_run')}")
    try:
        while True:
            cmd = input("> ").strip().lower()
            if not cmd:
                continue
            if cmd in ("q", "quit", "exit"):
                print("Saliendo...")
                auto.stop()
                break
            if cmd == "help":
                print("commands: status, detect_emby, restart_emby, transcode, drop_caches, swap_cycle, toggle_dry, logs, quit")
                continue
            if cmd == "status":
                print(json.dumps({
                    "emby_up": auto.optimizer.emby_responding(),
                    "emby_pids": auto.optimizer.detect_emby_pids(),
                    "ffmpeg_pids": auto.optimizer.detect_ffmpeg_children_of_emby(auto.optimizer.detect_emby_pids()),
                    "cpu_percent": psutil.cpu_percent(interval=0.2),
                    "mem_percent": psutil.virtual_memory().percent,
                }, indent=2))
                continue
            if cmd == "detect_emby":
                print("Emby PIDs:", auto.optimizer.detect_emby_pids())
                continue
            if cmd == "restart_emby":
                ok = auto.optimizer.restart_emby_service()
                print("restart_emby ->", ok)
                continue
            if cmd == "transcode":
                ok = auto.optimizer.apply_transcode_accelerator()
                print("apply_transcode_accelerator ->", ok)
                continue
            if cmd == "drop_caches":
                ok = auto.optimizer.check_and_drop_caches()
                print("drop_caches ->", ok)
                continue
            if cmd == "swap_cycle":
                ok = auto.optimizer.check_and_cycle_swap()
                print("swap_cycle ->", ok)
                continue
            if cmd == "toggle_dry":
                cfg.data["dry_run"] = not cfg.data.get("dry_run", False)
                cfg.save()
                print("dry_run =", cfg.data["dry_run"])
                continue
            if cmd == "logs":
                print("Log file:", LOG_FILE)
                try:
                    with open(LOG_FILE, "r", encoding="utf-8") as f:
                        print(f.read()[-2000:])
                except Exception as e:
                    print("No se puede leer log:", e)
                continue
            print("Comando desconocido. escribe 'help'.")
    except KeyboardInterrupt:
        auto.stop()
        print("\nSaliendo (SIGINT).")

# ---------------------------
# MAIN
# ---------------------------
def main():
    parser = argparse.ArgumentParser(description="Emby Optimizer Pro (Synology edition)")
    parser.add_argument("--config", "-c", help="Ruta a config JSON", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--nogui", action="store_true", help="Sin interfaz HTTP status (headless)")
    parser.add_argument("--once", action="store_true", help="Ejecutar una iteración y salir (útil para cron)")
    parser.add_argument("--dry-run", action="store_true", help="No ejecutar acciones que cambien el sistema")
    parser.add_argument("--http", action="store_true", help="Levantar servidor HTTP status (por defecto desactivado)")
    parser.add_argument("--http-port", type=int, default=8085, help="Puerto para HTTP status")
    args = parser.parse_args()

    cfg = Config(Path(args.config))
    if args.dry_run:
        cfg.data["dry_run"] = True
    if args.http:
        cfg.data["http_status_server"] = True
        cfg.data["http_status_port"] = args.http_port

    # override nogui flag
    if args.nogui:
        cfg.data["http_status_server"] = False

    cfg.save()

    auto = AutoOptimizer(cfg)
    auto.start()

    # start optional status server
    httpd = None
    if cfg.data.get("http_status_server"):
        try:
            httpd = start_status_server(auto.optimizer, cfg, int(cfg.data.get("http_status_port", 8085)))
        except Exception as e:
            logger.warning(f"No se pudo iniciar status server: {e}")

    # If --once => do single check and exit (useful for cron)
    if args.once:
        time.sleep(1.2)  # dejar que la primera iteración ocurra
        auto.stop()
        if httpd:
            try: httpd.shutdown()
            except Exception: pass
        logger.info("Ejecución única completada (--once).")
        return

    # CLI interactive main loop
    try:
        cli_interactive(cfg, auto)
    finally:
        auto.stop()
        if httpd:
            try: httpd.shutdown()
            except Exception: pass

if __name__ == "__main__":
    main()
