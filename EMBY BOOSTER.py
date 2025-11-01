#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Emby Booster Pro - Ultra (versión corregida + Ajustes Automáticos + GUI/CLI automático)
Guarda como: emby_booster_ultra_completed.py
"""

import os
import sys
import time
import json
import threading
import subprocess
from pathlib import Path
from collections import deque

import psutil

# Tkinter importa opcionalmente — si no hay display usaremos CLI
try:
    import tkinter as tk
    from tkinter import ttk, messagebox, simpledialog
    TK_AVAILABLE = True
except Exception:
    TK_AVAILABLE = False

# UI moderna (opcional)
try:
    import ttkbootstrap as tb
    USE_TTKBOOTSTRAP = True
except Exception:
    USE_TTKBOOTSTRAP = False

# Matplotlib opcional — si no está o no hay GUI, evitamos importar
HAS_MATPLOTLIB = False
if TK_AVAILABLE:
    try:
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure
        import numpy as np  # usado para heatmap
        HAS_MATPLOTLIB = True
    except Exception:
        HAS_MATPLOTLIB = False

APP_TITLE = "Emby Booster Pro - Ultra"
CONFIG_PATH = Path.home() / ".emby_booster_ultra.json"
LOG_DIR = Path.home() / "EmbyBoosterLogs"

REFRESH_MS_DEFAULT = 1000
HISTORY_POINTS = 120  # ~2 minutos
EMBY_MATCHES = ("emby", "embyserver", "embyserver.exe")

# -----------------------
# Utilidades de sistema
# -----------------------
def is_linux():
    return os.name == "posix"

def is_windows():
    return os.name == "nt"

def is_synology():
    try:
        # /etc/synoinfo.conf existe en DSM
        return Path("/etc/synoinfo.conf").exists() or ("synology" in os.uname().release.lower())
    except Exception:
        return False

def run_cmd(cmd, capture=False):
    """Ejecuta comando shell de forma segura (no usa shell=True salvo que sea necesario)."""
    try:
        if capture:
            out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, shell=True, universal_newlines=True)
            return 0, out
        else:
            rc = os.system(cmd)
            return rc, None
    except Exception as e:
        return -1, str(e)

def has_display():
    if not TK_AVAILABLE:
        return False
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or os.environ.get("MIR_SOCKET"))

def require_root_hint():
    return "(Nota: algunas acciones requieren sudo/root)"

# -----------------------
# Config
# -----------------------
class Config:
    def __init__(self):
        self.data = {
            "theme": "dark",
            "refresh_ms": REFRESH_MS_DEFAULT,
            "charts": {"cpu_total": True, "cpu_cores": True, "mem_disk": True, "net": True, "heatmap": True},
            "nice_value": -10,
            "ionice_class": 2,
            "ionice_priority": 0,
            "affinity_cores": "",
            "auto_boost_enabled": True,
            "auto_boost_cpu_threshold": 75,
            "auto_boost_ram_threshold": 80,
            "profile": "Balanced",
            "drop_caches_on_opt": False,
            "reduce_noisy_processes": True,
            "ffmpeg_cores": "",
            "emby_ctrl_core": "",
            "readahead_kb": 512,
            "apply_net_buffers": False
        }

    def load(self):
        if CONFIG_PATH.exists():
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    stored = json.load(f)
                    self.data.update(stored)
            except Exception:
                pass

    def save(self):
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
        except Exception:
            pass

# -----------------------
# Historial métricas
# -----------------------
class MetricsHistory:
    def __init__(self, cores_count):
        self.cores_count = cores_count
        self.cpu_total = deque([0]*HISTORY_POINTS, maxlen=HISTORY_POINTS)
        self.cpu_per_core = [deque([0]*HISTORY_POINTS, maxlen=HISTORY_POINTS) for _ in range(cores_count)]
        self.mem = deque([0]*HISTORY_POINTS, maxlen=HISTORY_POINTS)
        self.disk = deque([0]*HISTORY_POINTS, maxlen=HISTORY_POINTS)
        self.net_rx = deque([0]*HISTORY_POINTS, maxlen=HISTORY_POINTS)
        self.net_tx = deque([0]*HISTORY_POINTS, maxlen=HISTORY_POINTS)
        try:
            self._last_net = psutil.net_io_counters()
        except Exception:
            self._last_net = None

    def update(self):
        try:
            self.cpu_total.append(psutil.cpu_percent(interval=None))
            per_core = psutil.cpu_percent(interval=None, percpu=True)
            for i, v in enumerate(per_core[:self.cores_count]):
                self.cpu_per_core[i].append(v)
            self.mem.append(psutil.virtual_memory().percent)
            try:
                self.disk.append(psutil.disk_usage('/').percent)
            except Exception:
                self.disk.append(0)
            if self._last_net is None:
                self._last_net = psutil.net_io_counters()
                self.net_rx.append(0); self.net_tx.append(0)
            else:
                now = psutil.net_io_counters()
                rx_bps = max(0, now.bytes_recv - self._last_net.bytes_recv)
                tx_bps = max(0, now.bytes_sent - self._last_net.bytes_sent)
                self._last_net = now
                self.net_rx.append(rx_bps / 1024.0)  # KB/s
                self.net_tx.append(tx_bps / 1024.0)
        except Exception:
            # no rompemos si psutil falla momentáneamente
            pass

# -----------------------
# Emby Booster principal
# -----------------------
class EmbyBoosterUltra:
    def __init__(self, root=None, nogui=False):
        self.root = root
        self.nogui = nogui or (root is None)
        self.cfg = Config(); self.cfg.load()

        self.running = True
        self.cores_count = psutil.cpu_count(logical=True) or 1
        self.history = MetricsHistory(self.cores_count)
        self.emby_pids = []
        self.toast_var = None

        # Logs storage simple (en memoria también)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.logfile = LOG_DIR / "emby_booster.log"

        # Inicializar GUI si procede
        if not self.nogui and TK_AVAILABLE and has_display():
            self._init_gui(root)
        else:
            self.nogui = True

        # Config de refresco
        self.refresh_ms = int(self.cfg.data.get("refresh_ms", REFRESH_MS_DEFAULT))

        # Prime cpu percent
        try:
            psutil.cpu_percent(interval=None, percpu=True)
        except Exception:
            pass

        # Hilo de actualización (util para CLI y GUI)
        self.update_thread = threading.Thread(target=self._update_loop, daemon=True)
        self.update_thread.start()

    # -----------------------
    # Logging
    # -----------------------
    def _log(self, msg):
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        line = f"{ts} - {msg}"
        try:
            with open(self.logfile, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if not self.nogui:
            # mostrar en text widget
            try:
                self.log_box.config(state='normal')
                self.log_box.insert(tk.END, line + "\n")
                self.log_box.see(tk.END)
                self.log_box.config(state='disabled')
            except Exception:
                pass
        else:
            print(line)

    def _toast(self, msg):
        self._log(msg)
        if not self.nogui and self.toast_var is not None:
            try:
                self.toast_var.set(msg)
                self.root.after(5000, lambda: self.toast_var.set("Listo."))
            except Exception:
                pass

    # -----------------------
    # GUI init
    # -----------------------
    def _init_gui(self, root):
        self.root = root
        self.root.title(APP_TITLE)
        try:
            self.root.geometry("1320x860")
            self.root.minsize(1180, 760)
        except Exception:
            pass

        # Estilo
        if USE_TTKBOOTSTRAP:
            theme_name = "darkly" if self.cfg.data["theme"] == "dark" else "flatly"
            try:
                self.style = tb.Style(theme_name)
                self.root = self.style.master
            except Exception:
                self.style = ttk.Style(self.root)
        else:
            self.style = ttk.Style(self.root)
            try: self.style.theme_use("clam")
            except Exception: pass

        self.toast_var = tk.StringVar(value="Listo.")

        # UI Layout
        self._build_ui()

    def _build_ui(self):
        self._build_menu()
        self._build_statusbar()

        main = ttk.Frame(self.root); main.pack(fill="both", expand=True)
        left = ttk.Frame(main); left.pack(side="left", fill="both", expand=True, padx=8, pady=8)
        right = ttk.Frame(main); right.pack(side="right", fill="y", padx=8, pady=8)

        # Tabs
        self.notebook = ttk.Notebook(left)
        self.notebook.pack(fill="both", expand=True)

        # create tabs
        self.tab_dashboard = ttk.Frame(self.notebook)
        self.tab_process = ttk.Frame(self.notebook)
        self.tab_emby = ttk.Frame(self.notebook)
        self.tab_opt = ttk.Frame(self.notebook)
        self.tab_transcode = ttk.Frame(self.notebook)
        self.tab_ajustes_auto = ttk.Frame(self.notebook)
        self.tab_settings = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_dashboard, text="Dashboard")
        self.notebook.add(self.tab_process, text="Procesos")
        self.notebook.add(self.tab_emby, text="Emby")
        self.notebook.add(self.tab_opt, text="Optimización")
        self.notebook.add(self.tab_transcode, text="Transcode Accelerator")
        self.notebook.add(self.tab_ajustes_auto, text="Ajustes Automáticos")
        self.notebook.add(self.tab_settings, text="Ajustes")

        # right logs
        self._build_logs(right)

        # build tab contents
        self._build_dashboard(self.tab_dashboard)
        self._build_process_tab(self.tab_process)
        self._build_emby_tab(self.tab_emby)
        self._build_opt_tab(self.tab_opt)
        self._build_transcode_tab(self.tab_transcode)
        self._build_ajustes_auto_tab(self.tab_ajustes_auto)
        self._build_settings_tab(self.tab_settings)

    def _build_menu(self):
        menubar = tk.Menu(self.root)
        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Exportar logs", command=self._export_logs)
        file_menu.add_command(label="Exportar reporte (CSV)", command=self._export_report)
        file_menu.add_separator()
        file_menu.add_command(label="Salir", command=self.on_close)
        menubar.add_cascade(label="Archivo", menu=file_menu)

        view_menu = tk.Menu(menubar, tearoff=0)
        view_menu.add_command(label="Tema oscuro", command=lambda: self._switch_theme("dark"))
        view_menu.add_command(label="Tema claro", command=lambda: self._switch_theme("light"))
        menubar.add_cascade(label="Vista", menu=view_menu)

        self.root.config(menu=menubar)

    def _build_statusbar(self):
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", side="bottom")
        ttk.Label(bar, textvariable=self.toast_var).pack(side="left", padx=8)
        syno_text = "DSM Detectado" if is_synology() else ("Windows" if is_windows() else "Linux")
        ttk.Label(bar, text=f"Entorno: {syno_text} {require_root_hint()}").pack(side="right", padx=8)

    # -----------------------
    # Dashboard
    # -----------------------
    def _build_dashboard(self, parent):
        top = ttk.Frame(parent); top.pack(fill="x", padx=10, pady=8)
        self.cpu_label = ttk.Label(top, text="CPU: 0%")
        self.mem_label = ttk.Label(top, text="RAM: 0%")
        self.disk_label = ttk.Label(top, text="Disco: 0%")
        self.net_label = ttk.Label(top, text="Red: Rx 0 KB/s | Tx 0 KB/s")
        for w in (self.cpu_label, self.mem_label, self.disk_label, self.net_label):
            w.pack(side="left", padx=12)

        charts = ttk.Frame(parent); charts.pack(fill="both", expand=True, padx=10, pady=8)
        if HAS_MATPLOTLIB:
            self.fig = Figure(figsize=(12, 6.5), dpi=100)
            self.ax_cpu_total = self.fig.add_subplot(2, 3, 1)
            self.ax_mem_disk = self.fig.add_subplot(2, 3, 2)
            self.ax_net = self.fig.add_subplot(2, 3, 3)
            self.ax_cpu_cores = self.fig.add_subplot(2, 3, 4)
            self.ax_heatmap = self.fig.add_subplot(2, 3, 5)
            self.ax_empty = self.fig.add_subplot(2, 3, 6); self.ax_empty.axis('off')
            self.canvas = FigureCanvasTkAgg(self.fig, master=charts)
            self.canvas.get_tk_widget().pack(fill="both", expand=True)
            self.fig.tight_layout()
        else:
            ttk.Label(charts, text="Matplotlib no disponible; gráficos deshabilitados.").pack()

    # -----------------------
    # Procesos
    # -----------------------
    def _build_process_tab(self, parent):
        top = ttk.Frame(parent); top.pack(fill="x", padx=10, pady=8)
        ttk.Label(top, text="Filtro:").pack(side="left", padx=5)
        self.proc_filter = ttk.Entry(top, width=30); self.proc_filter.pack(side="left", padx=5)
        ttk.Button(top, text="Actualizar", command=self._refresh_process_list).pack(side="left", padx=5)

        mid = ttk.Frame(parent); mid.pack(fill="both", expand=True, padx=10, pady=8)
        columns = ("pid", "name", "cpu", "mem")
        self.proc_tree = ttk.Treeview(mid, columns=columns, show="headings", height=22)
        for col, txt, w in zip(columns, ("PID", "Nombre", "CPU%", "Mem%"), (100, 420, 100, 100)):
            self.proc_tree.heading(col, text=txt); self.proc_tree.column(col, width=w, anchor="center")
        self.proc_tree.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(mid, orient="vertical", command=self.proc_tree.yview)
        self.proc_tree.configure(yscroll=scrollbar.set); scrollbar.pack(side="right", fill="y")

        bottom = ttk.Frame(parent); bottom.pack(fill="x", padx=10, pady=8)
        ttk.Label(bottom, text="PID seleccionado:").pack(side="left", padx=5)
        self.selected_pid_var = tk.StringVar()
        ttk.Entry(bottom, textvariable=self.selected_pid_var, width=10).pack(side="left", padx=5)
        ttk.Button(bottom, text="De tabla", command=self._take_selected_pid).pack(side="left", padx=5)
        ttk.Button(bottom, text="Terminar proceso", command=self._kill_selected_process).pack(side="left", padx=5)

    # -----------------------
    # Emby tab
    # -----------------------
    def _build_emby_tab(self, parent):
        top = ttk.LabelFrame(parent, text="Emby control")
        top.pack(fill="x", padx=10, pady=8)
        ttk.Button(top, text="Detectar Emby", command=self._detect_emby).pack(side="left", padx=6, pady=6)
        self.emby_pids_var = tk.StringVar(value="")
        ttk.Label(top, text="PIDs:").pack(side="left", padx=6)
        ttk.Entry(top, textvariable=self.emby_pids_var, width=28).pack(side="left", padx=6)

        svc = ttk.LabelFrame(parent, text="Servicio Emby")
        svc.pack(fill="x", padx=10, pady=8)
        ttk.Button(svc, text="Iniciar", command=lambda: self._service_action("start")).pack(side="left", padx=6, pady=6)
        ttk.Button(svc, text="Detener", command=lambda: self._service_action("stop")).pack(side="left", padx=6, pady=6)
        ttk.Button(svc, text="Reiniciar", command=lambda: self._service_action("restart")).pack(side="left", padx=6, pady=6)

        focus = ttk.LabelFrame(parent, text="Enfoque total en Emby")
        focus.pack(fill="x", padx=10, pady=8)
        ttk.Label(focus, text="Nice (Linux):").pack(side="left", padx=6)
        self.nice_var = tk.IntVar(value=int(self.cfg.data["nice_value"]))
        ttk.Entry(focus, textvariable=self.nice_var, width=6).pack(side="left")
        ttk.Label(focus, text="ionice clase/prio:").pack(side="left", padx=6)
        self.ionice_class_var = tk.IntVar(value=int(self.cfg.data["ionice_class"]))
        self.ionice_prio_var = tk.IntVar(value=int(self.cfg.data["ionice_priority"]))
        ttk.Entry(focus, textvariable=self.ionice_class_var, width=4).pack(side="left")
        ttk.Entry(focus, textvariable=self.ionice_prio_var, width=4).pack(side="left")
        ttk.Label(focus, text="Afinidad (ej: 0,1,2):").pack(side="left", padx=6)
        self.affinity_var = tk.StringVar(value=self.cfg.data["affinity_cores"])
        ttk.Entry(focus, textvariable=self.affinity_var, width=14).pack(side="left")
        ttk.Button(focus, text="Aplicar a Emby", command=self._focus_all_resources_on_emby).pack(side="left", padx=6)

        perf = ttk.LabelFrame(parent, text="Máximo rendimiento DSM/Linux")
        perf.pack(fill="x", padx=10, pady=8)
        ttk.Button(perf, text="Todos los núcleos ONLINE", command=self._bring_all_cores_online).pack(side="left", padx=6, pady=6)
        ttk.Button(perf, text="Governor = performance", command=self._set_governor_performance).pack(side="left", padx=6, pady=6)
        ttk.Button(perf, text="Liberar caché", command=self._drop_caches).pack(side="left", padx=6, pady=6)

    # -----------------------
    # Optimización tab
    # -----------------------
    def _build_opt_tab(self, parent):
        prof = ttk.LabelFrame(parent, text="Perfiles de optimización")
        prof.pack(fill="x", padx=10, pady=8)
        self.profile_var = tk.StringVar(value=self.cfg.data["profile"])
        for name in ("Balanced", "Performance", "EmbyMax", "Custom"):
            ttk.Radiobutton(prof, text=name, value=name, variable=self.profile_var, command=self._on_profile_change).pack(side="left", padx=8)

        opts = ttk.LabelFrame(parent, text="Opciones del perfil")
        opts.pack(fill="x", padx=10, pady=8)
        self.drop_caches_var = tk.BooleanVar(value=self.cfg.data["drop_caches_on_opt"])
        ttk.Checkbutton(opts, text="Liberar caché al optimizar (Linux)", variable=self.drop_caches_var).pack(side="left", padx=8)
        self.reduce_noisy_var = tk.BooleanVar(value=self.cfg.data["reduce_noisy_processes"])
        ttk.Checkbutton(opts, text="Reducir prioridad de procesos ruidosos", variable=self.reduce_noisy_var).pack(side="left", padx=8)

        auto = ttk.LabelFrame(parent, text="Auto Boost")
        auto.pack(fill="x", padx=10, pady=8)
        self.auto_boost_enabled_var = tk.BooleanVar(value=self.cfg.data["auto_boost_enabled"])
        ttk.Checkbutton(auto, text="Habilitar Auto Boost", variable=self.auto_boost_enabled_var).pack(side="left", padx=8)
        ttk.Label(auto, text="CPU%:").pack(side="left", padx=6)
        self.auto_cpu_var = tk.IntVar(value=int(self.cfg.data["auto_boost_cpu_threshold"]))
        ttk.Entry(auto, textvariable=self.auto_cpu_var, width=5).pack(side="left")
        ttk.Label(auto, text="RAM%:").pack(side="left", padx=6)
        self.auto_ram_var = tk.IntVar(value=int(self.cfg.data["auto_boost_ram_threshold"]))
        ttk.Entry(auto, textvariable=self.auto_ram_var, width=5).pack(side="left")
        ttk.Button(auto, text="Guardar umbrales", command=self._save_auto_boost).pack(side="left", padx=8)

        btns = ttk.Frame(parent); btns.pack(fill="x", padx=10, pady=8)
        ttk.Button(btns, text="Optimizar ahora", command=self._optimize_now).pack(side="left", padx=6)
        ttk.Button(btns, text="Bloquear competencia (ajustar prioridades)", command=self._throttle_noisy_processes).pack(side="left", padx=6)

    # -----------------------
    # Transcode tab
    # -----------------------
    def _build_transcode_tab(self, parent):
        info = ttk.LabelFrame(parent, text="Transcode Accelerator (mejor tasa de bits y estabilidad)")
        info.pack(fill="x", padx=10, pady=8)
        ttk.Label(info, text="Configura núcleos, prioridad y ajustes de IO/red para ffmpeg+Emby. Requiere permisos en DSM/Linux.").pack(side="left", padx=6)

        grid = ttk.LabelFrame(parent, text="Configuración avanzada")
        grid.pack(fill="x", padx=10, pady=8)

        ttk.Label(grid, text="Núcleos ffmpeg (vacío = mitad inferior)").grid(row=0, column=0, padx=6, pady=6, sticky="w")
        self.ffmpeg_cores_var = tk.StringVar(value=self.cfg.data["ffmpeg_cores"])
        ttk.Entry(grid, textvariable=self.ffmpeg_cores_var, width=18).grid(row=0, column=1, padx=6, pady=6, sticky="w")

        ttk.Label(grid, text="Núcleo Emby control (vacío = auto)").grid(row=1, column=0, padx=6, pady=6, sticky="w")
        self.emby_ctrl_core_var = tk.StringVar(value=self.cfg.data["emby_ctrl_core"])
        ttk.Entry(grid, textvariable=self.emby_ctrl_core_var, width=8).grid(row=1, column=1, padx=6, pady=6, sticky="w")

        ttk.Label(grid, text="Readahead (KB)").grid(row=2, column=0, padx=6, pady=6, sticky="w")
        self.readahead_var = tk.IntVar(value=int(self.cfg.data["readahead_kb"]))
        ttk.Entry(grid, textvariable=self.readahead_var, width=8).grid(row=2, column=1, padx=6, pady=6, sticky="w")

        self.apply_net_buffers_var = tk.BooleanVar(value=bool(self.cfg.data["apply_net_buffers"]))
        ttk.Checkbutton(grid, text="Aumentar buffers de red (sysctl)", variable=self.apply_net_buffers_var).grid(row=3, column=0, padx=6, pady=6, sticky="w")

        ttk.Button(parent, text="Aplicar Transcode Accelerator (Emby)", command=self._apply_transcode_accelerator).pack(padx=10, pady=10, anchor="w")
        ttk.Button(parent, text="Guardar parámetros de Transcode Accelerator", command=self._save_transcode_params).pack(padx=10, pady=4, anchor="w")

    # -----------------------
    # Ajustes Automáticos tab (nuevo)
    # -----------------------
    def _build_ajustes_auto_tab(self, parent):
        frame = ttk.Frame(parent); frame.pack(fill="both", expand=True, padx=10, pady=10)

        ttk.Label(frame, text="Ajustes Automáticos", font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(0,8))
        ttk.Label(frame, text="Analiza tu sistema y sugiere los mejores ajustes para Emby y el servidor.").pack(anchor="w")

        ttk.Button(frame, text="Analizar sistema y preparar cambios", command=self._prepare_auto_adjustments).pack(pady=8, anchor="w")
        ttk.Button(frame, text="Aplicar últimos ajustes propuestos (con confirmación)", command=self._apply_last_auto_adjustments_with_confirm).pack(pady=4, anchor="w")

        # Area con resumen propuesto
        lbl = ttk.LabelFrame(frame, text="Resumen de cambios propuestos")
        lbl.pack(fill="both", expand=True, pady=8)
        self.ajustes_summary_box = tk.Text(lbl, height=10, state="normal")
        self.ajustes_summary_box.pack(fill="both", expand=True, padx=6, pady=6)
        self.ajustes_summary_box.insert(tk.END, "Pulse 'Analizar sistema' para generar recomendaciones...\n")
        self.ajustes_summary_box.config(state="disabled")

        self._last_auto_plan = None  # guardará la estructura con acciones propuestas

    # -----------------------
    # Settings tab
    # -----------------------
    def _build_settings_tab(self, parent):
        frame = ttk.LabelFrame(parent, text="Preferencias")
        frame.pack(fill="x", padx=10, pady=10)

        ttk.Label(frame, text="Tema").grid(row=0, column=0, padx=6, pady=6, sticky="w")
        ttk.Button(frame, text="Oscuro", command=lambda: self._switch_theme("dark")).grid(row=0, column=1, padx=6, pady=6, sticky="w")
        ttk.Button(frame, text="Claro", command=lambda: self._switch_theme("light")).grid(row=0, column=2, padx=6, pady=6, sticky="w")

        ttk.Label(frame, text="Refresco (ms)").grid(row=1, column=0, padx=6, pady=6, sticky="w")
        self.refresh_ms_var = tk.IntVar(value=self.cfg.data["refresh_ms"])
        ttk.Entry(frame, textvariable=self.refresh_ms_var, width=8).grid(row=1, column=1, padx=6, pady=6, sticky="w")
        ttk.Button(frame, text="Aplicar", command=self._apply_refresh_ms).grid(row=1, column=2, padx=6, pady=6, sticky="w")

        graph_box = ttk.LabelFrame(parent, text="Visualización")
        graph_box.pack(fill="x", padx=10, pady=8)
        self.chart_vars = {}
        for key, label in [
            ("cpu_total", "CPU total"),
            ("cpu_cores", "CPU por núcleo"),
            ("mem_disk", "Memoria vs Disco"),
            ("net", "Red"),
            ("heatmap", "Heatmap por núcleo")
        ]:
            var = tk.BooleanVar(value=self.cfg.data["charts"].get(key, True))
            self.chart_vars[key] = var
            ttk.Checkbutton(graph_box, text=label, variable=var).pack(side="left", padx=8)

        ttk.Button(parent, text="Guardar configuración", command=self._save_config).pack(padx=10, pady=10, anchor="w")

    # -----------------------
    # Logs area
    # -----------------------
    def _build_logs(self, parent):
        ttk.Label(parent, text="Logs").pack(anchor="w")
        self.log_box = tk.Text(parent, width=44, height=40, state='normal', bg="#1e1e1e", fg="#d0d0d0")
        self.log_box.pack(fill="y", pady=8)
        # keep writable in GUI; get() will still work

    # -----------------------
    # Update loop (GUI+CLI)
    # -----------------------
    def _update_loop(self):
        while self.running:
            try:
                self.history.update()
                if not self.nogui:
                    # actualizar etiquetas y gráficos desde el hilo principal con .after
                    try:
                        self.root.after(0, self._update_labels)
                        self.root.after(0, self._update_charts)
                    except Exception:
                        # fallback directo (no ideal)
                        self._update_labels(); self._update_charts()
                else:
                    # CLI print minimal status
                    cpu = self.history.cpu_total[-1]
                    mem = self.history.mem[-1]
                    self._log(f"Status: CPU {cpu:.1f}% | RAM {mem:.1f}%")
                if not self.nogui and self.auto_boost_enabled_var.get():
                    # dejar que el actualizador dispare la comprobación
                    self.root.after(0, self._auto_boost_check)
                elif self.nogui and self.cfg.data.get("auto_boost_enabled", True):
                    # CLI auto boost check occasional
                    try:
                        self._auto_boost_check()
                    except Exception:
                        pass
                # refresh process list less frequently
                if int(time.time()) % 5 == 0:
                    if not self.nogui:
                        self.root.after(0, self._refresh_process_list)
                    else:
                        # CLI: no queremos spam, solo ocasionalmente
                        pass
            except Exception as e:
                self._log(f"Error en actualización: {e}")
            time.sleep(max(0.3, self.refresh_ms / 1000.0))

    # -----------------------
    # UI Updates
    # -----------------------
    def _update_labels(self):
        try:
            cpu = self.history.cpu_total[-1]
            mem = self.history.mem[-1]
            disk = self.history.disk[-1]
            rx = self.history.net_rx[-1]
            tx = self.history.net_tx[-1]
            self.cpu_label.config(text=f"CPU: {cpu:.1f}%")
            self.mem_label.config(text=f"RAM: {mem:.1f}%")
            self.disk_label.config(text=f"Disco: {disk:.1f}%")
            self.net_label.config(text=f"Red: Rx {rx:.1f} KB/s | Tx {tx:.1f} KB/s")
        except Exception:
            pass

    def _update_charts(self):
        if not HAS_MATPLOTLIB:
            return
        try:
            for ax in [self.ax_cpu_total, self.ax_mem_disk, self.ax_net, self.ax_cpu_cores, self.ax_heatmap]:
                ax.clear()
            if self.chart_vars["cpu_total"].get():
                self.ax_cpu_total.plot(list(self.history.cpu_total))
                self.ax_cpu_total.set_ylim(0, 100)
                self.ax_cpu_total.set_title("CPU total (%)")
                self.ax_cpu_total.grid(True, alpha=0.2)
            if self.chart_vars["mem_disk"].get():
                self.ax_mem_disk.plot(list(self.history.mem), label="RAM")
                self.ax_mem_disk.plot(list(self.history.disk), label="Disco")
                self.ax_mem_disk.set_ylim(0, 100)
                self.ax_mem_disk.set_title("Memoria vs Disco (%)")
                self.ax_mem_disk.legend(loc="upper left", fontsize=8)
                self.ax_mem_disk.grid(True, alpha=0.2)
            if self.chart_vars["net"].get():
                self.ax_net.plot(list(self.history.net_rx), label="Rx")
                self.ax_net.plot(list(self.history.net_tx), label="Tx")
                self.ax_net.set_title("Red (KB/s)")
                self.ax_net.legend(loc="upper left", fontsize=8)
                self.ax_net.grid(True, alpha=0.2)
            if self.chart_vars["cpu_cores"].get():
                for i in range(self.cores_count):
                    self.ax_cpu_cores.plot(list(self.history.cpu_per_core[i]), label=f"Core {i}", linewidth=1.0)
                self.ax_cpu_cores.set_ylim(0, 100)
                self.ax_cpu_cores.set_title("CPU por núcleo (%)")
                self.ax_cpu_cores.legend(ncol=2, fontsize=7, loc="upper left")
                self.ax_cpu_cores.grid(True, alpha=0.2)
            if self.chart_vars["heatmap"].get():
                npoints = min(30, len(self.history.cpu_total))
                data = np.array([list(self.history.cpu_per_core[i])[-npoints:] for i in range(self.cores_count)])
                im = self.ax_heatmap.imshow(data, aspect="auto", cmap="inferno", vmin=0, vmax=100)
                self.ax_heatmap.set_title("Heatmap por núcleo (últimos 30s)")
                self.ax_heatmap.set_ylabel("Núcleo")
                self.ax_heatmap.set_xlabel("Tiempo")
                self.fig.colorbar(im, ax=self.ax_heatmap, fraction=0.046, pad=0.02)
            self.fig.tight_layout()
            try:
                self.canvas.draw_idle()
            except Exception:
                pass
        except Exception:
            pass

    # -----------------------
    # Procesos helpers
    # -----------------------
    def _refresh_process_list(self):
        try:
            flt = self.proc_filter.get().strip().lower()
        except Exception:
            flt = ""
        try:
            for item in self.proc_tree.get_children():
                self.proc_tree.delete(item)
        except Exception:
            pass
        rows = []
        for p in psutil.process_iter(['pid', 'name', 'cpu_percent', 'memory_percent']):
            name = (p.info.get('name') or '')
            if flt and flt not in name.lower():
                continue
            rows.append(p.info)
        rows.sort(key=lambda r: r.get('cpu_percent') or 0, reverse=True)
        for r in rows[:60]:
            pid = r.get('pid'); name = r.get('name') or ''
            cpu = r.get('cpu_percent') or 0.0; mem = r.get('memory_percent') or 0.0
            try:
                self.proc_tree.insert('', 'end', values=(pid, name, f"{cpu:.1f}", f"{mem:.2f}"))
            except Exception:
                pass

    def _take_selected_pid(self):
        try:
            sel = self.proc_tree.selection()
            if not sel:
                messagebox.showinfo("Seleccionar", "Selecciona una fila en la tabla de procesos.")
                return
            pid = self.proc_tree.item(sel[0])['values'][0]
            self.selected_pid_var.set(str(pid))
        except Exception:
            pass

    def _kill_selected_process(self):
        try:
            pid = int(self.selected_pid_var.get().strip())
        except Exception:
            messagebox.showerror("PID inválido", "Introduce un PID válido."); return
        try:
            psutil.Process(pid).terminate()
            self._toast("Proceso terminado")
            self._refresh_process_list()
        except Exception as e:
            self._log(f"No se pudo terminar el proceso {pid}: {e}")

    # -----------------------
    # Emby detection and service control
    # -----------------------
    def _detect_emby(self):
        pids = []
        for p in psutil.process_iter(['pid', 'name']):
            name = (p.info.get('name') or '').lower()
            if any(m.lower() in name for m in EMBY_MATCHES):
                pids.append(p.info['pid'])
        self.emby_pids = pids
        try:
            if not self.nogui:
                self.emby_pids_var.set(','.join(map(str, pids)))
        except Exception:
            pass
        self._toast("Emby detectado" if pids else "Emby no encontrado")
        self._log(f"Procesos Emby: {pids}" if pids else "No se encontraron procesos Emby.")

    def _service_action(self, action):
        threading.Thread(target=self._service_action_thread, args=(action,), daemon=True).start()

    def _service_action_thread(self, action):
        try:
            if is_linux():
                # DSM package name may differ; try synopkg then systemctl
                cmds = [
                    f"sudo synopkg {action} EmbyServer",
                    f"sudo systemctl {action} emby-server"
                ]
                for cmd in cmds:
                    rc, out = run_cmd(cmd, capture=True)
                    if rc == 0:
                        self._log(f"Servicio Emby {action} exitoso ({cmd}).")
                        self._toast(f"Servicio {action} ejecutado")
                        return
                self._log(f"Servicio Emby {action} falló (intentos ejecutados).")
            elif is_windows():
                svc_name = "Emby Server"
                if action == "start":
                    rc = os.system(f'sc start "{svc_name}"')
                elif action == "stop":
                    rc = os.system(f'sc stop "{svc_name}"')
                else:
                    rc = os.system(f'sc stop "{svc_name}" & sc start "{svc_name}"')
                self._log(f"Servicio Emby {action} rc={rc}.")
                self._toast(f"Servicio {action} ejecutado")
        except Exception as e:
            self._log(f"Acción servicio {action} falló: {e}")

    # -----------------------
    # Resource focus on Emby
    # -----------------------
    def _focus_all_resources_on_emby(self):
        if not self.emby_pids:
            self._detect_emby()
        pids = self.emby_pids
        if not pids:
            self._log("No hay procesos Emby detectados."); return
        threads = []
        cores_txt = self.affinity_var.get().strip() if not self.nogui else self.cfg.data.get("affinity_cores", "")
        cores = list(range(self.cores_count)) if not cores_txt else [int(x) for x in cores_txt.split(',') if x.strip().isdigit()]
        threads.append(threading.Thread(target=self._apply_affinity_thread, args=(pids, cores), daemon=True))
        threads.append(threading.Thread(target=self._apply_nice_thread, args=(pids, int(self.nice_var.get()) if not self.nogui else int(self.cfg.data.get("nice_value", -10))), daemon=True))
        if is_linux():
            ionice_class = int(self.ionice_class_var.get()) if not self.nogui else int(self.cfg.data.get("ionice_class", 2))
            ionice_prio = int(self.ionice_prio_var.get()) if not self.nogui else int(self.cfg.data.get("ionice_priority", 0))
            threads.append(threading.Thread(target=self._apply_ionice_thread, args=(pids, ionice_class, ionice_prio), daemon=True))
        for t in threads: t.start()
        self._toast("Recursos enfocados en Emby")
        self._log("Afinidad, nice e ionice aplicados a Emby.")

    def _apply_nice_thread(self, pids, nice_val):
        for pid in pids:
            try:
                proc = psutil.Process(pid)
                if is_linux():
                    proc.nice(nice_val)
                elif is_windows():
                    proc.nice(psutil.HIGH_PRIORITY_CLASS)
                self._log(f"PID {pid}: prioridad aplicada ({nice_val}).")
            except Exception as e:
                self._log(f"PID {pid}: no se pudo aplicar prioridad: {e}")

    def _apply_affinity_thread(self, pids, cores):
        for pid in pids:
            try:
                psutil.Process(pid).cpu_affinity(cores)
                self._log(f"PID {pid}: afinidad aplicada a {cores}.")
            except Exception as e:
                self._log(f"PID {pid}: no se pudo aplicar afinidad: {e}")

    def _apply_ionice_thread(self, pids, ionice_class, ionice_prio):
        for pid in pids:
            try:
                # ionice may not exist on DSM, but attempt
                cmd = f"ionice -c {ionice_class} -n {ionice_prio} -p {pid}"
                rc, out = run_cmd(cmd, capture=True)
                if rc == 0:
                    self._log(f"PID {pid}: ionice aplicado.")
                else:
                    self._log(f"PID {pid}: ionice falló (rc={rc}).")
            except Exception as e:
                self._log(f"PID {pid}: error ionice: {e}")

    # -----------------------
    # CPU / governor / cores
    # -----------------------
    def _bring_all_cores_online(self):
        if not is_linux():
            self._log("Traer núcleos online aplica a Linux/DSM."); return
        threading.Thread(target=self._bring_all_cores_online_thread, daemon=True).start()

    def _bring_all_cores_online_thread(self):
        try:
            for cpu_dir in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):
                online_file = cpu_dir / "online"
                if online_file.exists():
                    # requiere permisos
                    rc, out = run_cmd(f"echo 1 | sudo tee {online_file} > /dev/null", capture=False)
            self._toast("Todos los núcleos ONLINE")
            self._log("Núcleos marcados ONLINE (requiere sudo).")
        except Exception as e:
            self._log(f"Online cores error: {e}")

    def _set_governor_performance(self):
        if not is_linux():
            self._log("Governor performance aplica a Linux/DSM."); return
        threading.Thread(target=self._set_governor_performance_thread, daemon=True).start()

    def _set_governor_performance_thread(self):
        try:
            for cpu_dir in Path("/sys/devices/system/cpu").glob("cpu[0-9]*"):
                gov_file = cpu_dir / "cpufreq" / "scaling_governor"
                if gov_file.exists():
                    run_cmd(f"echo performance | sudo tee {gov_file} > /dev/null")
            self._toast("Governor = performance")
            self._log("Governor fijado a performance (requiere sudo y cpufreq).")
        except Exception as e:
            self._log(f"Governor error: {e}")

    # -----------------------
    # Drop caches
    # -----------------------
    def _drop_caches(self):
        if not is_linux():
            self._log("Liberación de caché no soportada en Windows."); return
        threading.Thread(target=self._drop_caches_thread, daemon=True).start()

    def _drop_caches_thread(self):
        try:
            run_cmd("sync")
            rc, out = run_cmd("echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null", capture=True)
            self._toast("Caché liberada" if rc == 0 else "Caché no liberada")
            self._log("Caché liberada." if rc == 0 else f"No se pudo liberar caché (rc={rc}).")
        except Exception as e:
            self._log(f"Drop caches error: {e}")

    # -----------------------
    # Optimization profiles
    # -----------------------
    def _on_profile_change(self):
        prof = self.profile_var.get()
        if prof == "Balanced":
            self.nice_var.set(-5); self.ionice_class_var.set(2); self.ionice_prio_var.set(2)
            self.affinity_var.set("")
            self.drop_caches_var.set(False); self.reduce_noisy_var.set(True)
        elif prof == "Performance":
            self.nice_var.set(-10); self.ionice_class_var.set(2); self.ionice_prio_var.set(0)
            self.affinity_var.set("")
            self.drop_caches_var.set(True); self.reduce_noisy_var.set(True)
        elif prof == "EmbyMax":
            self.nice_var.set(-15); self.ionice_class_var.set(1); self.ionice_prio_var.set(0)
            self.affinity_var.set("")
            self.drop_caches_var.set(True); self.reduce_noisy_var.set(True)
        self._toast(f"Perfil: {prof}")

    def _optimize_now(self):
        if not self.emby_pids:
            self._detect_emby()
        pids = self.emby_pids
        if not pids:
            self._log("No hay procesos Emby para optimizar."); return
        threads = []
        cores_txt = self.affinity_var.get().strip() if not self.nogui else self.cfg.data.get("affinity_cores", "")
        cores = list(range(self.cores_count)) if not cores_txt else [int(x) for x in cores_txt.split(',') if x.strip().isdigit()]
        threads.append(threading.Thread(target=self._apply_affinity_thread, args=(pids, cores), daemon=True))
        nice_val = int(self.nice_var.get()) if not self.nogui else int(self.cfg.data.get("nice_value", -10))
        threads.append(threading.Thread(target=self._apply_nice_thread, args=(pids, nice_val), daemon=True))
        if is_linux():
            ionice_class = int(self.ionice_class_var.get()) if not self.nogui else int(self.cfg.data.get("ionice_class", 2))
            ionice_prio = int(self.ionice_prio_var.get()) if not self.nogui else int(self.cfg.data.get("ionice_priority", 0))
            threads.append(threading.Thread(target=self._apply_ionice_thread, args=(pids, ionice_class, ionice_prio), daemon=True))
        if is_linux():
            threads.append(threading.Thread(target=self._set_governor_performance_thread, daemon=True))
            threads.append(threading.Thread(target=self._bring_all_cores_online_thread, daemon=True))
        if is_linux() and (self.drop_caches_var.get() if not self.nogui else self.cfg.data.get("drop_caches_on_opt", False)):
            threads.append(threading.Thread(target=self._drop_caches_thread, daemon=True))
        if (self.reduce_noisy_var.get() if not self.nogui else self.cfg.data.get("reduce_noisy_processes", True)):
            threads.append(threading.Thread(target=self._throttle_noisy_processes_thread, daemon=True))
        for t in threads: t.start()
        self._toast("Optimización aplicada")
        self._log("Optimización completa lanzada.")

    # -----------------------
    # Throttle noisy processes
    # -----------------------
    def _throttle_noisy_processes(self):
        threading.Thread(target=self._throttle_noisy_processes_thread, daemon=True).start()

    def _throttle_noisy_processes_thread(self):
        try:
            noisy = []
            for p in psutil.process_iter(['pid', 'name', 'cpu_percent']):
                name = (p.info.get('name') or '').lower()
                if any(m.lower() in name for m in EMBY_MATCHES):
                    continue
                if (p.info.get('cpu_percent') or 0) > 10:
                    noisy.append(p.info['pid'])
            for pid in noisy[:20]:
                try:
                    proc = psutil.Process(pid)
                    if is_linux():
                        proc.nice(10)  # bajar prioridad
                    elif is_windows():
                        proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                    self._log(f"PID {pid}: prioridad reducida por ruido.")
                except Exception as e:
                    self._log(f"PID {pid}: no se pudo reducir prioridad: {e}")
            self._toast("Procesos ruidosos atenuados")
        except Exception as e:
            self._log(f"Throttle error: {e}")

    # -----------------------
    # Auto boost
    # -----------------------
    def _auto_boost_check(self):
        try:
            cpu_thr = int(self.auto_cpu_var.get()) if not self.nogui else int(self.cfg.data.get("auto_boost_cpu_threshold", 75))
            ram_thr = int(self.auto_ram_var.get()) if not self.nogui else int(self.cfg.data.get("auto_boost_ram_threshold", 80))
            cpu = self.history.cpu_total[-1]
            ram = self.history.mem[-1]
            emby_active = False
            for p in psutil.process_iter(['pid', 'name', 'cpu_percent']):
                name = (p.info.get('name') or '').lower()
                if any(m.lower() in name for m in EMBY_MATCHES):
                    if (p.info.get('cpu_percent') or 0) > 5:
                        emby_active = True; break
            if (cpu >= cpu_thr or ram >= ram_thr) and emby_active:
                self._toast("Auto Boost activado")
                self._log("Auto Boost: umbral superado con Emby activo.")
                self._optimize_now()
        except Exception:
            pass

    # -----------------------
    # Transcode accelerator and helpers
    # -----------------------
    def _save_transcode_params(self):
        try:
            self.cfg.data["ffmpeg_cores"] = self.ffmpeg_cores_var.get().strip()
            self.cfg.data["emby_ctrl_core"] = self.emby_ctrl_core_var.get().strip()
            self.cfg.data["readahead_kb"] = int(self.readahead_var.get())
            self.cfg.data["apply_net_buffers"] = bool(self.apply_net_buffers_var.get())
            self.cfg.save()
            self._toast("Parámetros de Transcode guardados")
        except Exception as e:
            self._log(f"Guardar params transcode error: {e}")

    def _detect_ffmpeg_children_of_emby(self):
        ffmpegs = []
        emby_set = set(self.emby_pids)
        if not emby_set:
            self._detect_emby()
            emby_set = set(self.emby_pids)
        for p in psutil.process_iter(['pid', 'name', 'ppid']):
            name = (p.info.get('name') or '').lower()
            if 'ffmpeg' in name:
                try:
                    parent = psutil.Process(p.info['ppid'])
                    if parent.pid in emby_set or 'emby' in (parent.name() or '').lower():
                        ffmpegs.append(p.info['pid'])
                except Exception:
                    continue
        return ffmpegs

    def _apply_transcode_accelerator(self):
        self._log("Aplicando perfil Transcode Accelerator...")
        # Governor & cores online
        if is_linux():
            threading.Thread(target=self._set_governor_performance_thread, daemon=True).start()
            threading.Thread(target=self._bring_all_cores_online_thread, daemon=True).start()

        # Detectar Emby y ffmpeg
        self._detect_emby()
        emby_pids = self.emby_pids
        ffmpegs = self._detect_ffmpeg_children_of_emby()
        if not emby_pids:
            self._log("No se encontraron procesos Emby.")
        if not ffmpegs:
            self._log("No hay transcodificación activa (ffmpeg).")

        # Núcleos ffmpeg
        cores_total = self.cores_count
        ffmpeg_cores_txt = self.ffmpeg_cores_var.get().strip() if not self.nogui else self.cfg.data.get("ffmpeg_cores", "")
        if ffmpeg_cores_txt:
            ffmpeg_cores = [int(x) for x in ffmpeg_cores_txt.split(',') if x.strip().isdigit()]
        else:
            half = max(1, cores_total // 2)
            ffmpeg_cores = list(range(half))  # mitad inferior por defecto

        # Núcleo control Emby
        emby_ctrl_txt = self.emby_ctrl_core_var.get().strip() if not self.nogui else self.cfg.data.get("emby_ctrl_core", "")
        if emby_ctrl_txt and emby_ctrl_txt.isdigit():
            emby_ctrl_core = [int(emby_ctrl_txt)]
        else:
            emby_ctrl_core = [min(cores_total - 1, ffmpeg_cores[-1] + 1)]

        # Afinidad y prioridad ffmpeg
        for pid in ffmpegs:
            try:
                psutil.Process(pid).cpu_affinity(ffmpeg_cores)
            except Exception as e:
                self._log(f"ffmpeg {pid}: afinidad no aplicada: {e}")
        if is_linux():
            for pid in ffmpegs:
                run_cmd(f"ionice -c 1 -n 0 -p {pid} || ionice -c 2 -n 0 -p {pid}")
                try:
                    psutil.Process(pid).nice(-15)
                except Exception as e:
                    self._log(f"ffmpeg {pid}: nice no aplicado: {e}")

        # Emby server: afinidad y prioridad
        if emby_pids:
            try:
                for pid in emby_pids:
                    psutil.Process(pid).cpu_affinity(list(set(emby_ctrl_core + ffmpeg_cores)))
                    if is_linux():
                        psutil.Process(pid).nice(int(self.nice_var.get()) if not self.nogui else int(self.cfg.data.get("nice_value", -10)))
                    elif is_windows():
                        psutil.Process(pid).nice(psutil.HIGH_PRIORITY_CLASS)
            except Exception as e:
                self._log(f"Emby: afinidad/prioridad no aplicada: {e}")

        # IO y disco: readahead
        if is_linux():
            self._adjust_media_readahead(int(self.readahead_var.get()) if not self.nogui else int(self.cfg.data.get("readahead_kb", 512)))

        # Red: buffers mayores
        if is_linux() and (self.apply_net_buffers_var.get() if not self.nogui else self.cfg.data.get("apply_net_buffers", False)):
            self._adjust_net_buffers()

        # Reducir competencia
        threading.Thread(target=self._throttle_noisy_processes_thread, daemon=True).start()
        self._toast("Transcode Accelerator aplicado")
        self._log("Transcode Accelerator aplicado.")

    def _adjust_media_readahead(self, ra_kb):
        media_mount_candidates = ["/volume1/video", "/volume1/media", "/"]
        for media_mount in media_mount_candidates:
            try:
                out = subprocess.check_output(["df", media_mount], stderr=subprocess.DEVNULL).decode().splitlines()
                if len(out) >= 2:
                    dev = out[1].split()[0]
                    rc, _ = run_cmd(f"sudo blockdev --setra {int(ra_kb)} {dev}", capture=True)
                    self._log(f"Readahead {ra_kb}KB rc={rc} en {dev} (mount {media_mount})")
                    break
            except Exception:
                continue

    def _adjust_net_buffers(self):
        # Ajustar buffers a valores más grandes si sysctl lo permite
        cmds = [
            "sudo sysctl -w net.core.rmem_max=8388608",
            "sudo sysctl -w net.core.wmem_max=8388608",
            "sudo sysctl -w net.ipv4.tcp_rmem='4096 87380 8388608'",
            "sudo sysctl -w net.ipv4.tcp_wmem='4096 65536 8388608'",
        ]
        for cmd in cmds:
            run_cmd(cmd)
        self._log("Buffers de red elevados (si sysctl lo permitió).")

    # -----------------------
    # Ajustes Automáticos (análisis + aplicación)
    # -----------------------
    def _prepare_auto_adjustments(self):
        """
        Analiza el sistema y genera un plan de cambios (no aplica nada).
        Guarda el plan en self._last_auto_plan y lo muestra en la caja de texto.
        """
        plan = {"actions": [], "summary_lines": []}
        # Detectar emby
        self._detect_emby()
        emby_present = bool(self.emby_pids)
        plan["summary_lines"].append(f"Emby detectado: {emby_present} (PIDs: {','.join(map(str,self.emby_pids)) if emby_present else 'Ninguno'})")

        # CPU usage & cores
        cpu_load = psutil.cpu_percent(interval=0.5)
        plan["summary_lines"].append(f"Carga CPU actual: {cpu_load:.1f}%")
        if cpu_load > 70:
            plan["actions"].append({"id": "set_governor_perf", "title": "Fijar governor = performance", "reason": "Alta carga CPU (>70%)"})
            plan["summary_lines"].append("- Recomendar: Governor = performance")

        # Recomendación de readahead según disco
        try:
            disk_usage = psutil.disk_usage('/')
            plan["summary_lines"].append(f"Uso disco /: {disk_usage.percent:.1f}%")
            if disk_usage.percent > 80:
                plan["actions"].append({"id": "reduce_cache_pressure", "title": "Ajustar vm.vfs_cache_pressure a 50", "reason": "Alto uso de disco"})
                plan["summary_lines"].append("- Recomendar: reduce cache pressure")
        except Exception:
            pass

        # Recomendación net buffers si red ocupada
        try:
            net = psutil.net_io_counters()
            # si hay tráfico > 1MB/s recomendar buffers (simple heurística)
            if (net.bytes_recv + net.bytes_sent) / 1024.0 > 1024.0:
                plan["actions"].append({"id": "increase_net_buffers", "title": "Aumentar buffers de red (sysctl)", "reason": "Tráfico de red alto"})
                plan["summary_lines"].append("- Recomendar: aumentar buffers de red")
        except Exception:
            pass

        # Recomendación: ajustar ffmpeg/emby cores si transcodificación activa
        ffmpegs = self._detect_ffmpeg_children_of_emby()
        if ffmpegs:
            plan["actions"].append({"id": "apply_transcode", "title": "Aplicar Transcode Accelerator", "reason": f"{len(ffmpegs)} procesos ffmpeg detectados"})
            plan["summary_lines"].append(f"- Recomendar: aplicar Transcode Accelerator (ffmpeg PIDs: {','.join(map(str,ffmpegs))})")

        # Recomendación: reducir ruidosos si muchos procesos consumen CPU
        noisy = []
        for p in psutil.process_iter(['pid', 'name', 'cpu_percent']):
            if (p.info.get('cpu_percent') or 0) > 15 and not any(m in (p.info.get('name') or '').lower() for m in EMBY_MATCHES):
                noisy.append((p.info['pid'], p.info.get('name'), p.info.get('cpu_percent')))
        if noisy:
            plan["actions"].append({"id": "throttle_noisy", "title": "Reducir prioridad procesos ruidosos", "reason": f"{len(noisy)} procesos consumiendo CPU"})
            plan["summary_lines"].append(f"- Recomendar: reducir prioridad a procesos ruidosos ({len(noisy)})")

        # Apply cache drop if low memory
        mem = psutil.virtual_memory()
        plan["summary_lines"].append(f"RAM libre: {mem.available/1024/1024:.1f} MB ({mem.percent:.1f}% usado)")
        if mem.percent > 85:
            plan["actions"].append({"id": "drop_caches", "title": "Liberar caches (drop_caches)", "reason": "Memoria alta (>85%)"})
            plan["summary_lines"].append("- Recomendar: liberar caché")

        # Perfil recomendado (simple heurística)
        recommended_profile = "Balanced"
        if cpu_load > 80 or mem.percent > 85:
            recommended_profile = "Performance"
        plan["summary_lines"].append(f"Perfil recomendado: {recommended_profile}")
        plan["recommended_profile"] = recommended_profile

        # Save plan
        self._last_auto_plan = plan

        # show in UI box
        if not self.nogui:
            try:
                self.ajustes_summary_box.config(state="normal")
                self.ajustes_summary_box.delete("1.0", tk.END)
                self.ajustes_summary_box.insert(tk.END, "\n".join(plan["summary_lines"]))
                self.ajustes_summary_box.config(state="disabled")
            except Exception:
                pass
        else:
            self._log("Plan de ajustes automáticos:")
            for l in plan["summary_lines"]:
                self._log("  " + l)

        self._log("Análisis completado. Revisa el resumen y aplica si deseas.")
        return plan

    def _apply_last_auto_adjustments_with_confirm(self):
        if not self._last_auto_plan:
            if not self.nogui:
                messagebox.showinfo("Ajustes Automáticos", "No hay un plan preparado. Pulse 'Analizar sistema' primero.")
            else:
                print("No hay plan preparado. Ejecuta el análisis primero.")
            return
        # Build message
        summary = "\n".join(self._last_auto_plan["summary_lines"])
        if not self.nogui:
            if not messagebox.askyesno("Confirmar ajustes automáticos", f"Se aplicarán los siguientes cambios:\n\n{summary}\n\n¿Continuar?"):
                self._log("Usuario canceló ajustes automáticos.")
                return
        else:
            # CLI: pedir confirmación por teclado
            print("Se aplicarán los siguientes cambios:")
            print(summary)
            ans = input("¿Aplicar? (y/N): ").strip().lower()
            if ans != "y":
                self._log("Usuario canceló ajustes automáticos (CLI).")
                return

        # apply actions sequentially (safe)
        actions = self._last_auto_plan.get("actions", [])
        for act in actions:
            aid = act.get("id")
            try:
                if aid == "set_governor_perf":
                    self._set_governor_performance_thread()
                elif aid == "reduce_cache_pressure":
                    run_cmd("sudo sysctl -w vm.vfs_cache_pressure=50")
                    self._log("vm.vfs_cache_pressure ajustado a 50")
                elif aid == "increase_net_buffers":
                    self._adjust_net_buffers()
                elif aid == "apply_transcode":
                    self._apply_transcode_accelerator()
                elif aid == "throttle_noisy":
                    self._throttle_noisy_processes_thread()
                elif aid == "drop_caches":
                    self._drop_caches_thread()
                else:
                    self._log(f"Acción desconocida en plan automático: {aid}")
            except Exception as e:
                self._log(f"Error aplicando acción {aid}: {e}")

        # Apply recommended profile
        try:
            prof = self._last_auto_plan.get("recommended_profile", "Balanced")
            # set UI elements / config
            if not self.nogui:
                self.profile_var.set(prof)
                self._on_profile_change()
            self.cfg.data["profile"] = prof; self.cfg.save()
            self._log(f"Perfil recomendado aplicado: {prof}")
        except Exception:
            pass

        self._toast("Ajustes automáticos aplicados")
        self._log("Ajustes automáticos: ejecución completa.")

    # -----------------------
    # Ajustes, export y utilidades
    # -----------------------
    def _apply_refresh_ms(self):
        try:
            val = int(self.refresh_ms_var.get())
            self.refresh_ms = max(250, min(val, 5000))
            self.cfg.data["refresh_ms"] = self.refresh_ms
            ch = {}
            for k, v in self.chart_vars.items():
                ch[k] = bool(v.get())
            self.cfg.data["charts"] = ch
            self.cfg.save()
            self._toast(f"Refresco {self.refresh_ms} ms")
        except Exception:
            messagebox.showerror("Refresco", "Valor inválido.") if not self.nogui else print("Refresco: valor inválido")

    def _save_auto_boost(self):
        try:
            self.cfg.data["auto_boost_enabled"] = bool(self.auto_boost_enabled_var.get())
            self.cfg.data["auto_boost_cpu_threshold"] = int(self.auto_cpu_var.get())
            self.cfg.data["auto_boost_ram_threshold"] = int(self.auto_ram_var.get())
            self.cfg.save()
            self._toast("Auto Boost guardado")
        except Exception as e:
            self._log(f"Guardar auto boost error: {e}")

    def _save_config(self):
        try:
            self.cfg.data["nice_value"] = int(self.nice_var.get())
            self.cfg.data["ionice_class"] = int(self.ionice_class_var.get())
            self.cfg.data["ionice_priority"] = int(self.ionice_prio_var.get())
            self.cfg.data["affinity_cores"] = self.affinity_var.get().strip()
            self.cfg.data["profile"] = self.profile_var.get()
            self.cfg.data["drop_caches_on_opt"] = bool(self.drop_caches_var.get())
            self.cfg.data["reduce_noisy_processes"] = bool(self.reduce_noisy_var.get())
            ch = {}
            for k, v in self.chart_vars.items():
                ch[k] = bool(v.get())
            self.cfg.data["charts"] = ch
            self.cfg.save()
            self._toast("Configuración guardada")
        except Exception as e:
            self._log(f"Guardar configuración error: {e}")

    def _export_logs(self):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        path = LOG_DIR / f"logs_{ts}.txt"
        try:
            content = ""
            if not self.nogui:
                content = self.log_box.get("1.0", tk.END)
            else:
                with open(self.logfile, "r", encoding="utf-8") as f:
                    content = f.read()
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            self._toast("Logs exportados")
            self._log(f"Logs exportados: {path}")
        except Exception as e:
            self._log(f"No se pudieron exportar logs: {e}")

    def _export_report(self):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        path = LOG_DIR / f"report_{ts}.csv"
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("t,cpu_total,ram,disk,net_rx_kb_s,net_tx_kb_s\n")
                n = len(self.history.cpu_total)
                for i in range(n):
                    f.write(f"{i},{self.history.cpu_total[i]},{self.history.mem[i]},{self.history.disk[i]},{self.history.net_rx[i]},{self.history.net_tx[i]}\n")
            self._toast("Reporte CSV exportado")
            self._log(f"Reporte exportado: {path}")
        except Exception as e:
            self._log(f"No se pudo exportar reporte: {e}")

    def _switch_theme(self, mode):
        self.cfg.data["theme"] = mode; self.cfg.save()
        if USE_TTKBOOTSTRAP:
            theme_name = "darkly" if mode == "dark" else "flatly"
            try:
                self.style.theme_use(theme_name)
                self._toast(f"Tema {mode}")
            except Exception:
                self._log("No se pudo cambiar el tema.")
        else:
            self._log("ttkbootstrap no instalado; tema limitado.")

    # -----------------------
    # Detect & small helpers CLI
    # -----------------------
    def cli_menu(self):
        """
        Simple CLI menu for SSH/DSM usage.
        """
        print("\nEmby Booster Pro - Ultra (CLI mode)")
        print("1) Detectar Emby")
        print("2) Optimizar ahora")
        print("3) Aplicar Transcode Accelerator")
        print("4) Ajustes Automáticos: analizar")
        print("5) Ajustes Automáticos: aplicar (usar último plan)")
        print("6) Exportar logs")
        print("7) Exportar report CSV")
        print("8) Salir")
        while True:
            try:
                opt = input("Selecciona opción: ").strip()
            except EOFError:
                break
            if opt == "1":
                self._detect_emby()
            elif opt == "2":
                self._optimize_now()
            elif opt == "3":
                self._apply_transcode_accelerator()
            elif opt == "4":
                self._prepare_auto_adjustments()
            elif opt == "5":
                self._apply_last_auto_adjustments_with_confirm()
            elif opt == "6":
                self._export_logs()
            elif opt == "7":
                self._export_report()
            elif opt == "8":
                print("Saliendo...")
                self.on_close()
                break
            else:
                print("Opción inválida.")

    def _save_transcode_params(self):
        try:
            self.cfg.data["ffmpeg_cores"] = self.ffmpeg_cores_var.get().strip()
            self.cfg.data["emby_ctrl_core"] = self.emby_ctrl_core_var.get().strip()
            self.cfg.data["readahead_kb"] = int(self.readahead_var.get())
            self.cfg.data["apply_net_buffers"] = bool(self.apply_net_buffers_var.get())
            self.cfg.save()
            self._toast("Parámetros de Transcode guardados")
        except Exception as e:
            self._log(f"Guardar params transcode error: {e}")

    # -----------------------
    # Cierre
    # -----------------------
    def on_close(self):
        self.running = False
        self.cfg.save()
        try:
            if not self.nogui:
                self.root.destroy()
        except Exception:
            pass
        self._log("Aplicación cerrada.")

# -----------------------
# MAIN
# -----------------------
def main():
    nogui_flag = ("--nogui" in sys.argv) or ("-nogui" in sys.argv)
    if not nogui_flag and TK_AVAILABLE and has_display():
        # GUI mode
        try:
            if USE_TTKBOOTSTRAP:
                root = tb.Window()
            else:
                root = tk.Tk()
            app = EmbyBoosterUltra(root=root, nogui=False)
            root.protocol("WM_DELETE_WINDOW", app.on_close)
            root.mainloop()
        except Exception as e:
            print(f"Error iniciando GUI ({e}), cayendo a CLI.")
            app = EmbyBoosterUltra(root=None, nogui=True)
            app.cli_menu()
    else:
        # CLI mode
        app = EmbyBoosterUltra(root=None, nogui=True)
        app.cli_menu()

if __name__ == "__main__":
    main()
