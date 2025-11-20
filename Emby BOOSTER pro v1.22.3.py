#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, sys, time, threading, subprocess
from pathlib import Path
import psutil

# ---------------------------------------------------
# CONFIGURACIÓN GENERAL
# ---------------------------------------------------
EMBY_MATCHES = ["embyserver", "emby"]
LOG_DIR = Path("/var/log/emby_booster")
CHECK_INTERVAL = 1  # segundos

# Funciones básicas
def is_linux(): return sys.platform.startswith("linux")
def log(msg): 
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(LOG_DIR / "emby_booster.log", "a", encoding="utf-8") as f:
        f.write(line+"\n")

def run_cmd(cmd, capture=False):
    try:
        if capture:
            out = subprocess.check_output(cmd, shell=True, stderr=subprocess.DEVNULL)
            return 0, out.decode()
        else:
            ret = os.system(cmd)
            return ret, ""
    except Exception as e:
        log(f"Error ejecutando '{cmd}': {e}")
        return -1, ""

# ---------------------------------------------------
# DETECCIÓN DE PROCESOS
# ---------------------------------------------------
def detect_emby():
    pids = []
    for p in psutil.process_iter(['pid','name']):
        name = (p.info.get('name') or '').lower()
        if any(m in name for m in EMBY_MATCHES):
            pids.append(p.info['pid'])
    return pids

def detect_ffmpeg_children(emby_pids):
    ffmpegs = []
    emby_set = set(emby_pids)
    for p in psutil.process_iter(['pid','name','ppid']):
        if 'ffmpeg' in (p.info.get('name') or '').lower():
            try:
                if p.info['ppid'] in emby_set:
                    ffmpegs.append(p.info['pid'])
            except Exception:
                continue
    return ffmpegs

# ---------------------------------------------------
# OPTIMIZACIONES
# ---------------------------------------------------
def apply_nice(pid, nice_val=-10):
    try:
        proc = psutil.Process(pid)
        proc.nice(nice_val)
        log(f"PID {pid}: prioridad ajustada ({nice_val})")
    except Exception:
        pass

def apply_affinity(pid, cores):
    try:
        psutil.Process(pid).cpu_affinity(cores)
        log(f"PID {pid}: afinidad aplicada {cores}")
    except Exception:
        pass

def apply_ionice(pid, ionice_class=2, ionice_prio=0):
    if is_linux():
        cmd = f"ionice -c {ionice_class} -n {ionice_prio} -p {pid}"
        run_cmd(cmd)

def bring_all_cores_online():
    if is_linux():
        for cpu_dir in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):
            online_file = cpu_dir / "online"
            if online_file.exists():
                run_cmd(f"echo 1 | sudo tee {online_file} > /dev/null")

def set_governor_performance():
    if is_linux():
        for cpu_dir in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):
            gov_file = cpu_dir / "cpufreq" / "scaling_governor"
            if gov_file.exists():
                run_cmd(f"echo performance | sudo tee {gov_file} > /dev/null")

def drop_caches():
    if is_linux():
        run_cmd("sync")
        run_cmd("echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null")
        log("Caché liberada")

def adjust_readahead(ra_kb=512):
    if is_linux():
        media_mounts = ["/volume1/video","/volume1/media","/"]
        for mount in media_mounts:
            try:
                out = subprocess.check_output(["df", mount], stderr=subprocess.DEVNULL).decode().splitlines()
                dev = out[1].split()[0]
                run_cmd(f"sudo blockdev --setra {ra_kb} {dev}")
                break
            except Exception:
                continue

def adjust_net_buffers():
    if is_linux():
        cmds = [
            "sudo sysctl -w net.core.rmem_max=8388608",
            "sudo sysctl -w net.core.wmem_max=8388608",
            "sudo sysctl -w net.ipv4.tcp_rmem='4096 87380 8388608'",
            "sudo sysctl -w net.ipv4.tcp_wmem='4096 65536 8388608'"
        ]
        for c in cmds: run_cmd(c)
        log("Buffers de red optimizados")

# ---------------------------------------------------
# REDUCCIÓN DE PROCESOS RUIDOSOS
# ---------------------------------------------------
def throttle_noisy_processes(max_count=20):
    noisy = []
    for p in psutil.process_iter(['pid','name','cpu_percent']):
        name = (p.info.get('name') or '').lower()
        if any(m in name for m in EMBY_MATCHES):
            continue
        if (p.info.get('cpu_percent') or 0) > 10:
            noisy.append(p.info['pid'])
    for pid in noisy[:max_count]:
        try:
            proc = psutil.Process(pid)
            if is_linux():
                proc.nice(10)
            else:
                proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            log(f"PID {pid}: prioridad reducida (ruidoso)")
        except Exception:
            pass

# ---------------------------------------------------
# OPTIMIZACIÓN AUTOMÁTICA
# ---------------------------------------------------
def optimize_loop():
    cores_total = psutil.cpu_count()
    while True:
        try:
            emby_pids = detect_emby()
            ffmpegs = detect_ffmpeg_children(emby_pids)

            # Afinidad y prioridad Emby y ffmpeg
            if emby_pids:
                apply_affinity(emby_pids[0], list(range(cores_total)))
                apply_nice(emby_pids[0], -10)

            for pid in ffmpegs:
                apply_affinity(pid, list(range(cores_total//2)))
                apply_nice(pid, -15)
                apply_ionice(pid)

            # Ajustes del sistema
            bring_all_cores_online()
            set_governor_performance()
            drop_caches()
            adjust_readahead(512)
            adjust_net_buffers()

            # Reducir procesos ruidosos
            throttle_noisy_processes()

            # Logs resumidos cada ciclo
            cpu = psutil.cpu_percent()
            ram = psutil.virtual_memory().percent
            log(f"Optimización ciclo: CPU={cpu:.1f}% RAM={ram:.1f}% Emby={len(emby_pids)} ffmpeg={len(ffmpegs)}")

        except Exception as e:
            log(f"Error en optimización: {e}")
        time.sleep(CHECK_INTERVAL)

# ---------------------------------------------------
# MAIN
# ---------------------------------------------------
if __name__ == "__main__":
    log("Emby Booster Pro iniciando en modo automático...")
    threading.Thread(target=optimize_loop, daemon=True).start()

    # Mantener el script vivo
    try:
        while True:
            time.sleep(10)
    except KeyboardInterrupt:
        log("Emby Booster Pro detenido por usuario")
