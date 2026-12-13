"""Online-only copy of the community TDB launcher; uses the existing client and project configuration."""
from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from ctypes import wintypes
from tkinter import filedialog, messagebox, scrolledtext, ttk

AQUI = Path(__file__).resolve().parent
RAIZ = AQUI.parent
sys.path.insert(0, str(AQUI))
import atualizador  # noqa: E402
import diagnostico  # noqa: E402
import idiomas  # noqa: E402

CFG_ARQ = RAIZ / "launcher" / "config.json"
CLIENTE = RAIZ / "cliente" / "cliente_conecta.py"
RESOLUCOES = ("1280x720", "1366x768", "1600x900", "1920x1080", "2560x1440", "3840x2160")
HOST = RAIZ / "host" / "servidor_host.py"
# 10/11: o Offline usa o host_otimizado (replicacao em C, sem o limite de 150 atores sempre relevantes) com os mesmos argumentos
# da VPS. O host normal (replicacao em JS a cada quadro + monitores) rodava a 9-15 quadros/s com 1 jogador: atraso e itens demorando.
HOST_OTIM = RAIZ / "host_otimizado" / "servidor_host.py"
ARGS_HOST_OFFLINE = ["--appdata-separado", "--sem-monitores"]   # 10/11: resgate de queda (resgate_queda.js) ligado dentro do host
HOST_TXT = RAIZ / "cliente" / "host.txt"
LOG_HOST = Path(os.environ.get("TEMP", ".")) / "servidor_host_headless.out"
SEM_JANELA = getattr(subprocess, "CREATE_NO_WINDOW", 0)
IMAGENS_SERVICO = {"java.exe", "node.exe", "python.exe", "pythonw.exe"}
LOG_LAUNCHER = AQUI / "launcher.log"
_trava_log = threading.Lock()


def gravar_log(texto: str) -> None:
    """Tudo que aparece na janela vai tambem para launcher\\launcher.log (para o jogador mandar quando der erro)."""
    with _trava_log:
        try:
            if LOG_LAUNCHER.exists() and LOG_LAUNCHER.stat().st_size > 2_000_000:
                os.replace(LOG_LAUNCHER, LOG_LAUNCHER.with_name("launcher.log.anterior"))
            with open(LOG_LAUNCHER, "a", encoding="utf-8") as f:
                f.write(texto.rstrip("\n") + "\n")
        except OSError:
            pass


class _SaidaParaLog:
    """No pythonw nao ha console: print e erros soltos iriam para lugar nenhum. Manda para o launcher.log."""
    def write(self, t):
        if t and t.strip():
            gravar_log(time.strftime("%H:%M:%S ") + t)

    def flush(self):
        pass


if sys.stderr is None or sys.stdout is None:
    sys.stdout = sys.stderr = _SaidaParaLog()


def frida_instalado(py: str) -> str:
    """Versao do frida no Python que vai rodar o cliente, ou '' se nao estiver instalado."""
    try:
        r = subprocess.run([py, "-I", "-c", "import frida; print(frida.__version__)"], capture_output=True, text=True,
                           errors="replace", timeout=60, creationflags=SEM_JANELA)
        return (r.stdout or "").strip() if r.returncode == 0 and r.stdout else ""
    except Exception:
        return ""


def ler_cfg() -> dict:
    try:
        return json.loads(CFG_ARQ.read_text(encoding="utf-8"))
    except Exception:
        return {}


def salvar_cfg(c: dict) -> None:
    try:
        CFG_ARQ.write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def python_console() -> str:
    """Choose an installed Python that can import Frida, including when the UI uses another Python."""
    exe = Path(sys.executable)
    atual = exe.parent / "python.exe" if exe.name.lower() == "pythonw.exe" else exe
    candidatos = [atual]
    encontrado = shutil.which("python.exe") or shutil.which("python")
    if encontrado:
        candidatos.append(Path(encontrado))
    vistos = set()
    for candidato in candidatos:
        caminho = str(candidato)
        chave = caminho.casefold()
        if chave in vistos or not candidato.is_file():
            continue
        vistos.add(chave)
        if frida_instalado(caminho):
            return caminho
    return str(candidatos[0])


def ip_servidor() -> str:
    try:
        return HOST_TXT.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


PASTA_PADRAO = r"C:\Games\THE DAY BEFORE"
EXE_REL = Path("Survival") / "Binaries" / "Win64" / "TheDayBefore.exe"


def raiz_do_jogo(pasta: str):
    """Aceita a pasta do jogo ou qualquer subpasta dela (ou o proprio .exe) e devolve a raiz (a que tem Survival\Binaries\Win64\
    TheDayBefore.exe), ou None se nao achar."""
    if not pasta:
        return None
    try:
        p = Path(pasta).resolve()
    except OSError:
        return None
    if p.is_file():
        p = p.parent
    for cand in [p, *p.parents]:
        if (cand / EXE_REL).is_file():
            return str(cand)
    return None


def porta_aberta(host: str, porta: int, timeout: float = 3) -> bool:
    try:
        with socket.create_connection((host, porta), timeout):
            return True
    except OSError:
        return False


def pids_escutando(portas: set) -> set:
    """PIDs com socket TCP em LISTENING nas portas dadas (netstat do Windows)."""
    pids = set()
    # Uma saida ausente (None) nao deve impedir o jogo de iniciar.
    for protocolo in ("TCP", "TCPv6"):
        try:
            resultado = subprocess.run(
                ["netstat", "-ano", "-p", protocolo],
                capture_output=True, text=True, errors="replace", creationflags=SEM_JANELA,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            gravar_log(f"Aviso: netstat {protocolo} falhou: {exc}")
            continue
        if resultado.returncode != 0:
            gravar_log(f"Aviso: netstat {protocolo} retornou codigo {resultado.returncode}: {(resultado.stderr or '').strip()}")
            continue
        for linha in (resultado.stdout or "").splitlines():
            campos = linha.split()
            if len(campos) < 5 or campos[3].upper() != "LISTENING":
                continue
            try:
                porta = int(campos[1].rsplit(":", 1)[1])
                pid = int(campos[4])
            except (ValueError, IndexError):
                continue
            if porta in portas:
                pids.add(pid)
    return pids


def imagem_do_pid(pid: int) -> str:
    try:
        resultado = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace", creationflags=SEM_JANELA, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if resultado.returncode != 0:
        return ""
    linha = (resultado.stdout or "").strip()
    return linha.split('","')[0].strip('"').lower() if linha.startswith('"') else ""

def matar(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=SEM_JANELA)


class _NotifyIconDataW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HANDLE),
        ("szTip", wintypes.WCHAR * 64),
    ]


class WindowsTrayIcon:
    """Small native notification-area icon; no pystray/Pillow dependency."""

    WM_APP = 0x8000
    WM_TRAY = WM_APP + 0x52
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    GWLP_WNDPROC = -4
    NIM_ADD = 0x00000000
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004

    def __init__(self, root: tk.Tk, on_open, on_menu):
        self.root = root
        self.on_open = on_open
        self.on_menu = on_menu
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self.hwnd = None
        self.old_proc = None
        self.callback = None
        self.added = False
        self.data = _NotifyIconDataW()
        self._wndproc_type = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )
        self._set_window_long = getattr(self.user32, "SetWindowLongPtrW", self.user32.SetWindowLongW)
        self._set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        self._set_window_long.restype = ctypes.c_void_p
        self._call_window_proc = self.user32.CallWindowProcW
        self._call_window_proc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                           wintypes.WPARAM, wintypes.LPARAM]
        self._call_window_proc.restype = ctypes.c_ssize_t
        self._notify = self.shell32.Shell_NotifyIconW
        self._notify.argtypes = [wintypes.DWORD, ctypes.POINTER(_NotifyIconDataW)]
        self._notify.restype = wintypes.BOOL

    def add(self) -> bool:
        self.root.update_idletasks()
        self.hwnd = self.root.winfo_id()
        self.callback = self._wndproc_type(self._window_proc)
        self.old_proc = self._set_window_long(
            self.hwnd, self.GWLP_WNDPROC, ctypes.cast(self.callback, ctypes.c_void_p)
        )
        if not self.old_proc:
            self.callback = None
            return False

        self.user32.LoadIconW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR]
        self.user32.LoadIconW.restype = wintypes.HANDLE
        app_icon_id = ctypes.cast(ctypes.c_void_p(32512), wintypes.LPCWSTR)  # IDI_APPLICATION
        icon = self.user32.LoadIconW(None, app_icon_id)

        self.data.cbSize = ctypes.sizeof(_NotifyIconDataW)
        self.data.hWnd = self.hwnd
        self.data.uID = 1
        self.data.uFlags = self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP
        self.data.uCallbackMessage = self.WM_TRAY
        self.data.hIcon = icon
        self.data.szTip = "TDB Online — игра запущена"
        self.added = bool(self._notify(self.NIM_ADD, ctypes.byref(self.data)))
        if not self.added:
            self._restore_wndproc()
        return self.added

    def _window_proc(self, hwnd, message, wparam, lparam):
        if message == self.WM_TRAY:
            event = int(lparam) & 0xFFFF
            if event in (self.WM_LBUTTONUP, self.WM_LBUTTONDBLCLK):
                self.root.after(0, self.on_open)
            elif event == self.WM_RBUTTONUP:
                self.root.after(0, self.on_menu)
            return 0
        if self.old_proc:
            return self._call_window_proc(self.old_proc, hwnd, message, wparam, lparam)
        return 0

    def _restore_wndproc(self):
        if self.hwnd and self.old_proc:
            self._set_window_long(self.hwnd, self.GWLP_WNDPROC, self.old_proc)
        self.old_proc = None
        self.callback = None

    def remove(self):
        if self.added:
            self._notify(self.NIM_DELETE, ctypes.byref(self.data))
            self.added = False
        self._restore_wndproc()


class _LauncherButton(tk.Canvas):
    """Небольшая кнопка с закруглением, нарисованная Tk Canvas без сторонних пакетов."""
    def __init__(self, parent, text, command, bg, fg, activebackground,
                 font=("Segoe UI", 11, "bold"), anchor="center", radius=16,
                 height=56, width=56, outline="", state="normal",
                 disabledforeground="#7A8792"):
        self._text = text
        self._command = command
        self._normal_bg = bg
        self._fg = fg
        self._active_bg = activebackground
        self._font = font
        self._anchor = anchor
        self._radius = radius
        self._outline = outline
        self._disabled_fg = disabledforeground
        self._state = state
        self._hover = False
        super().__init__(parent, bg=parent.cget("bg"), width=width, height=height,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self._draw()

    def configure(self, cnf=None, **kwargs):
        if isinstance(cnf, dict):
            kwargs = {**cnf, **kwargs}
            cnf = None
        for key in ("text", "bg", "background", "fg", "foreground", "activebackground",
                    "font", "state", "outline", "highlightbackground"):
            if key not in kwargs:
                continue
            val = kwargs.pop(key)
            if key == "text": self._text = val
            elif key in ("bg", "background"): self._normal_bg = val
            elif key in ("fg", "foreground"): self._fg = val
            elif key == "activebackground": self._active_bg = val
            elif key == "font": self._font = val
            elif key == "state": self._state = val
            elif key in ("outline", "highlightbackground"): self._outline = val
        result = super().configure(cnf, **kwargs) if (cnf is not None or kwargs) else None
        if hasattr(self, "tk"):
            self._draw()
        return result

    config = configure

    def _draw(self):
        if not hasattr(self, "tk") or not self.winfo_exists():
            return
        self.delete("all")
        w, h = max(4, self.winfo_width()), max(4, self.winfo_height())
        rad = min(self._radius, h // 2, w // 2)
        fill = ("#202B34" if self._state == "disabled" else
                self._active_bg if self._hover else self._normal_bg)
        fg = self._disabled_fg if self._state == "disabled" else self._fg
        points = [rad, 1, w-rad, 1, w-1, 1, w-1, rad, w-1, h-rad,
                  w-1, h-1, w-rad, h-1, rad, h-1, 1, h-1, 1, h-rad,
                  1, rad, 1, 1]
        self.create_polygon(points, smooth=True, splinesteps=18, fill=fill,
                            outline=self._outline, width=1 if self._outline else 0)
        x = w // 2 if self._anchor == "center" else 24
        self.create_text(x, h // 2, text=self._text, fill=fg, font=self._font,
                         anchor=self._anchor, justify="left" if self._anchor == "w" else "center")

    def _on_enter(self, _event):
        self._hover = True
        self._draw()

    def _on_leave(self, _event):
        self._hover = False
        self._draw()

    def _on_click(self, _event):
        if self._state == "normal" and self._command:
            self._command()


class _HeaderLauncherButton:
    """Кнопка поверх фонового Canvas: скругление прозрачно показывает арт под ней."""
    def __init__(self, canvas, text, command, bg, fg, activebackground,
                 font=("Segoe UI", 11, "bold"), radius=16, outline="",
                 state="normal", disabledforeground="#7A8792"):
        self.canvas = canvas
        self._text = text
        self._command = command
        self._normal_bg = bg
        self._fg = fg
        self._active_bg = activebackground
        self._font = font
        self._radius = radius
        self._outline = outline
        self._disabled_fg = disabledforeground
        self._state = state
        self._hover = False
        self._visible = True
        self._x = self._y = 0
        self._w = self._h = 1
        self._tag = "header_button_%x" % id(self)
        self._shape_id = canvas.create_polygon(0, 0, 0, 0, 0, 0,
                                               smooth=True, splinesteps=18,
                                               tags=(self._tag,))
        self._text_id = canvas.create_text(0, 0, text=text, tags=(self._tag,))
        canvas.bind("<Motion>", self._on_motion, add="+")
        canvas.bind("<Leave>", self._on_leave, add="+")
        canvas.bind("<Button-1>", self._on_click, add="+")
        self._draw()

    def configure(self, cnf=None, **kwargs):
        if isinstance(cnf, dict):
            kwargs = {**cnf, **kwargs}
        for key in ("text", "bg", "background", "fg", "foreground", "activebackground",
                    "font", "state", "outline"):
            if key not in kwargs:
                continue
            value = kwargs.pop(key)
            if key == "text": self._text = value
            elif key in ("bg", "background"): self._normal_bg = value
            elif key in ("fg", "foreground"): self._fg = value
            elif key == "activebackground": self._active_bg = value
            elif key == "font": self._font = value
            elif key == "state": self._state = value
            elif key == "outline": self._outline = value
        self._draw()

    config = configure

    def set_geometry(self, x, y, width, height):
        self._x, self._y = int(x), int(y)
        self._w, self._h = max(4, int(width)), max(4, int(height))
        self._draw()

    def set_visible(self, visible):
        self._visible = bool(visible)
        state = "normal" if self._visible else "hidden"
        self.canvas.itemconfigure(self._shape_id, state=state)
        self.canvas.itemconfigure(self._text_id, state=state)
        if not self._visible:
            self._hover = False
        self._draw()

    def _draw(self):
        if not self._visible:
            return
        x, y, w, h = self._x, self._y, self._w, self._h
        rad = min(self._radius, h // 2, w // 2)
        points = [x+rad, y+1, x+w-rad, y+1, x+w-1, y+1,
                  x+w-1, y+rad, x+w-1, y+h-rad, x+w-1, y+h-1,
                  x+w-rad, y+h-1, x+rad, y+h-1, x+1, y+h-1,
                  x+1, y+h-rad, x+1, y+rad, x+1, y+1]
        fill = ("#202B34" if self._state == "disabled" else
                self._active_bg if self._hover else self._normal_bg)
        fg = self._disabled_fg if self._state == "disabled" else self._fg
        self.canvas.coords(self._shape_id, *points)
        self.canvas.itemconfigure(self._shape_id, fill=fill,
                                  outline=self._outline, width=1 if self._outline else 0)
        self.canvas.coords(self._text_id, x + w // 2, y + h // 2)
        self.canvas.itemconfigure(self._text_id, text=self._text, fill=fg,
                                  font=self._font, anchor="center", justify="center")

    def _contains(self, event):
        return (self._visible and self._x <= event.x < self._x + self._w and
                self._y <= event.y < self._y + self._h)

    def _on_motion(self, event):
        hover = self._contains(event) and self._state == "normal"
        if hover != self._hover:
            self._hover = hover
            self._draw()

    def _on_leave(self, _event):
        if self._hover:
            self._hover = False
            self._draw()

    def _on_click(self, event):
        if self._contains(event) and self._state == "normal" and self._command:
            self._command()


class _OnlineBadge:
    def __init__(self, parent, text, online=None):
        self.canvas = parent
        self._text = text
        self._online = online
        self.dot_id = parent.create_oval(0, 0, 14, 14, fill="#D6B25E", outline="")
        self.text_id = parent.create_text(0, 0, text=text, fill="#F3F6FB",
                                          anchor="w", font=("Segoe UI", 11, "bold"))
        self._draw()

    def configure(self, **kwargs):
        if "text" in kwargs:
            self._text = kwargs.pop("text")
        if "online" in kwargs:
            self._online = kwargs.pop("online")
        if "checking" in kwargs:
            self._online = None if kwargs.pop("checking") else self._online
        self._draw()

    def _draw(self):
        dot = "#68D532" if self._online is True else "#DE6464" if self._online is False else "#D6B25E"
        self.canvas.itemconfigure(self.dot_id, fill=dot)
        self.canvas.itemconfigure(self.text_id, text=self._text.strip())

    def position(self, canvas_width, y):
        text_width = max(150, len(self._text) * 8 + 52)
        x = canvas_width - text_width - 36
        self.canvas.coords(self.dot_id, x, y - 7, x + 14, y + 7)
        self.canvas.coords(self.text_id, x + 26, y)


class Launcher:
    def __init__(self, raiz: tk.Tk):
        self.r = raiz
        self.cfg = ler_cfg()
        self.python = python_console()
        self.idioma = self.cfg.get("idioma") if self.cfg.get("idioma") in idiomas.CODIGOS else idiomas.detectar()
        # ultimo texto (chave + valores) de cada rotulo que muda sozinho: permite repintar ao trocar de idioma
        self._ult = {"estado": ("estado_pronto", {}), "servidor": ("srv_verificando", {}),
                     "versao": ("versao", {"v": atualizador.versao_local()})}
        self.repo = self.cfg.get("repo", atualizador.REPO_PADRAO)
        self.update_check_done = threading.Event()
        self.fila = queue.Queue()
        self.proc_cliente = None
        self.proc_host = None
        self.modo = None             # "online" / "offline" / None
        self.pid_jogo = None
        self.info_atualizacao = None
        self.parando = False
        self.tray_icon = None
        self._exit_after_game = False
        self._montar()
        self.r.after(100, self._drenar)
        raiz.report_callback_exception = lambda tp, ex, tb: self.erro("err_janela", ex)
        self.estado("estado_procurando")
        self._rodar("verificar atualizacao", self._checar_atualizacao_inicial, limpar=False)
        self._rodar("verificar servidor", self._checar_servidor_laco, limpar=False)

    def _checar_atualizacao_inicial(self):
        try:
            info = self._checar_atualizacao()
            if info is None:
                self.estado("estado_nao_verif")
            else:
                self.estado("estado_pronto")
        finally:
            self.update_check_done.set()

    # ------------------------------------------------------------------ interface
    def _montar(self):
        self._montar_online_minimo()
        return

    UI_TEXT = {
        "pt": {"sessao": "SESSÃO ONLINE", "retorno": "Volte ao mundo de THE DAY AFTER",
               "host": "Conexão usando o endereço em cliente\\host.txt", "aba_config": "Configurações",
               "settings_title": "CONFIGURAÇÕES DO JOGO",
               "status": "ONLINE CLIENT", "server_online": "SERVIDOR ONLINE",
               "server_offline": "SERVIDOR OFFLINE", "server_checking": "VERIFICANDO SERVIDOR...",
               "versao": "VERSÃO", "abrir": "Abrir launcher",
               "sair": "Sair", "sobre": "SOBRE O PROJETO", "notas": "Lista de alterações",
               "notas_check": "Buscando informações da versão...", "notas_vazias": "Nenhuma nota de versão foi publicada.",
               "notas_erro": "Não foi possível carregar as notas de versão.", "sobre_desc": "Launcher da comunidade para iniciar o cliente online de THE DAY AFTER.",
               "sobre_versao": "Versão do launcher", "sobre_host": "Endereço de conexão", "checando": "Buscando atualizações...",
               "atualizada": "Você já está na versão mais recente.", "indisponivel": "Não foi possível verificar atualizações.",
               "jogo": "VERSÃO DO JOGO", "baixa": "Baixar atualização"},
        "en": {"sessao": "ONLINE SESSION", "retorno": "Return to the world of THE DAY AFTER",
               "host": "Connects to the address in cliente\\host.txt", "aba_config": "Settings",
               "settings_title": "GAME SETTINGS",
               "status": "ONLINE CLIENT", "server_online": "SERVER ONLINE",
               "server_offline": "SERVER OFFLINE", "server_checking": "CHECKING SERVER...",
               "versao": "VERSION", "abrir": "Open launcher",
               "sair": "Exit", "sobre": "ABOUT", "notas": "CHANGELOG",
               "notas_check": "Loading release notes...", "notas_vazias": "No release notes were published.",
               "notas_erro": "Could not load release notes.", "sobre_desc": "Community launcher for starting the online client of THE DAY AFTER.",
               "sobre_versao": "Launcher version", "sobre_host": "Connection address", "checando": "Checking for updates...",
               "atualizada": "You already have the latest version.", "indisponivel": "Could not check for updates.",
               "jogo": "GAME VERSION", "baixa": "Download update"},
        "es": {"sessao": "SESIÓN ONLINE", "retorno": "Vuelve al mundo de THE DAY AFTER",
               "host": "Conexión usando la dirección de cliente\\host.txt", "aba_config": "Ajustes",
               "settings_title": "AJUSTES DEL JUEGO",
               "status": "ONLINE CLIENT", "server_online": "SERVIDOR EN LÍNEA",
               "server_offline": "SERVIDOR DESCONECTADO", "server_checking": "COMPROBANDO SERVIDOR...",
               "versao": "VERSIÓN", "abrir": "Abrir launcher",
               "sair": "Salir", "sobre": "SOBRE EL PROYECTO", "notas": "LISTA DE CAMBIOS",
               "notas_check": "Buscando información de la versión...", "notas_vazias": "No se publicaron notas de versión.",
               "notas_erro": "No se pudieron cargar las notas de versión.", "sobre_desc": "Launcher de la comunidad para iniciar el cliente online de THE DAY AFTER.",
               "sobre_versao": "Versión del launcher", "sobre_host": "Dirección de conexión", "checando": "Buscando actualizaciones...",
               "atualizada": "Ya tienes la versión más reciente.", "indisponivel": "No se pudieron comprobar las actualizaciones.",
               "jogo": "VERSIÓN DEL JUEGO", "baixa": "Descargar actualización"},
        "ru": {"sessao": "ОНЛАЙН-СЕССИЯ", "retorno": "Возвращайтесь в мир THE DAY AFTER",
               "host": "Подключение к адресу из cliente\\host.txt", "aba_config": "Настройки",
               "settings_title": "НАСТРОЙКИ ИГРЫ",
               "status": "ONLINE CLIENT", "server_online": "СЕРВЕР ОНЛАЙН",
               "server_offline": "СЕРВЕР ОФЛАЙН", "server_checking": "ПРОВЕРКА СЕРВЕРА...",
               "versao": "ВЕРСИЯ", "abrir": "Открыть лаунчер",
               "sair": "Выход", "sobre": "О ПРОЕКТЕ", "notas": "Список изменений",
               "notas_check": "Загружаем сведения о версии...", "notas_vazias": "Список изменений не опубликован.",
               "notas_erro": "Не удалось загрузить список изменений.", "sobre_desc": "Лаунчер сообщества для запуска онлайн-клиента THE DAY AFTER.",
               "sobre_versao": "Версия лаунчера", "sobre_host": "Адрес подключения", "checando": "Поиск обновлений...",
               "atualizada": "Установлена последняя версия.", "indisponivel": "Не удалось проверить обновления.",
               "jogo": "ВЕРСИЯ ИГРЫ", "baixa": "Скачать обновление"},
    }

    def _ui(self, chave: str) -> str:
        return self.UI_TEXT.get(self.idioma, self.UI_TEXT["en"])[chave]

    def _rotulo_idioma(self, codigo: str) -> str:
        nome = idiomas.NOMES.get(codigo, idiomas.NOMES["en"])
        return "%s   ▴" % nome

    def _criar_bandeiras_idioma(self):
        """Ícones pequenos desenhados por pixels; não dependem da fonte de emoji do Windows/Tk."""
        largura, altura = 28, 18
        imagens = {}
        for codigo in idiomas.CODIGOS:
            imagem = tk.PhotoImage(master=self.r, width=largura, height=altura)
            for y in range(altura):
                for x in range(largura):
                    cx, cy = (largura - 1) / 2, (altura - 1) / 2
                    if codigo == "ru":
                        cor = "#FFFFFF" if y < 6 else "#0039A6" if y < 12 else "#D52B1E"
                    elif codigo == "es":
                        cor = "#AA151B" if y < 4 or y >= 14 else "#F1BF00"
                    elif codigo == "pt":
                        cor = "#046A38" if x < 11 else "#DA291C"
                        if (x - 11) ** 2 + (y - 9) ** 2 <= 8:
                            cor = "#F6C945"
                    else:  # Union Jack simplificado
                        d1 = abs(y - 17 * x / 27)
                        d2 = abs(y - 17 * (27 - x) / 27)
                        cor = "#012169"
                        if d1 < 1.8 or d2 < 1.8:
                            cor = "#FFFFFF"
                        if d1 < 0.7 or d2 < 0.7:
                            cor = "#C8102E"
                        if abs(x - cx) < 2.3 or abs(y - cy) < 2.0:
                            cor = "#FFFFFF"
                        if abs(x - cx) < 0.9 or abs(y - cy) < 0.9:
                            cor = "#C8102E"
                    if x in (0, largura - 1) or y in (0, altura - 1):
                        cor = "#53616D"
                    imagem.put(cor, to=(x, y))
            imagens[codigo] = imagem
        return imagens

    def _montar_online_minimo(self):
        r = self.r
        r.title("THE DAY AFTER Launcher")
        r.geometry("900x590")
        r.resizable(False, False)
        r.configure(bg="#0B1118")
        self.window_icon = tk.PhotoImage(master=r, width=32, height=32)
        self.window_icon.put("#63D52C", to=(3, 3, 29, 29))
        for y in range(7, 25):
            x = 30 - y
            self.window_icon.put("#14202A", to=(x, y, x + 3, y + 3))
        r.iconphoto(True, self.window_icon)
        colors = {"bg": "#0B1118", "side": "#101720", "panel": "#131B24",
                  "panel2": "#17222D", "border": "#2D3945", "white": "#EFF3F8",
                  "muted": "#A5B0BC", "accent": "#63D52C", "green": "#70D63D"}

        style = ttk.Style(r)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        shell = tk.Frame(r, bg=colors["bg"])
        shell.pack(fill="both", expand=True)
        self.sidebar = tk.Frame(shell, bg=colors["side"], width=205,
                                highlightthickness=1, highlightbackground="#26323D")
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self.sidebar_background = tk.Canvas(self.sidebar, bg=colors["side"],
                                            highlightthickness=0, bd=0)
        self.sidebar_background.place(x=0, y=0, relwidth=1, relheight=1)

        navstyle = {"bg": colors["side"], "fg": colors["white"],
                    "activebackground": "#263743", "font": ("Segoe UI", 11, "bold"),
                    "anchor": "w", "height": 48, "radius": 14}
        self.nav_play = _LauncherButton(self.sidebar, "", lambda: self._show_section("play"), **navstyle)
        self.nav_play.place(x=15, y=190, width=175, height=48)
        self.nav_settings = _LauncherButton(self.sidebar, "", lambda: self._show_section("settings"), **navstyle)
        self.nav_settings.place(x=15, y=252, width=175, height=48)
        self.nav_about = _LauncherButton(self.sidebar, "", lambda: self._show_section("about"), **navstyle)
        self.nav_about.place(x=15, y=314, width=175, height=48)

        self.lbl_estado = tk.Label(self.sidebar, text=self.t("estado_pronto"), bg=colors["side"],
                                   fg=colors["green"], font=("Segoe UI", 8), wraplength=175,
                                   justify="left", anchor="w")
        sidebar_separator = tk.Frame(self.sidebar, bg="#2B3742", height=1)
        self.lbl_idioma = tk.Label(self.sidebar, text=self.t("idioma"), bg=colors["side"],
                                   fg=colors["muted"], font=("Segoe UI", 9, "bold"))
        self._idioma_bandeiras = self._criar_bandeiras_idioma()
        self.v_idioma = tk.StringVar(value=self._rotulo_idioma(self.idioma))
        self._codigo_idioma = tk.StringVar(value=self.idioma)
        self._popup_idioma = None
        self.menu_idioma = tk.Button(
            self.sidebar, textvariable=self.v_idioma, command=self._abrir_seletor_idioma,
            image=self._idioma_bandeiras[self.idioma], compound="left",
            bg=colors["panel2"], fg=colors["white"], activebackground="#253743",
            activeforeground=colors["white"], relief="flat", bd=0,
            highlightthickness=1, highlightbackground=colors["border"],
            highlightcolor=colors["accent"], anchor="w",
            font=("Segoe UI", 9, "bold"), padx=10, pady=9, cursor="hand2")
        self.menu_idioma.pack(side="bottom", fill="x", padx=14, pady=(0, 8))
        self.lbl_idioma.pack(side="bottom", anchor="w", padx=20, pady=(0, 5))
        sidebar_separator.pack(side="bottom", fill="x", padx=18, pady=(0, 10))
        self.lbl_estado.pack(side="bottom", fill="x", padx=20, pady=(0, 14))

        self.main_area = tk.Frame(shell, bg=colors["bg"])
        self.main_area.pack(side="left", fill="both", expand=True)
        self.header_canvas = tk.Canvas(self.main_area, height=280, bg="#101820",
                                       highlightthickness=0, bd=0)
        self.header_canvas.pack(fill="x")
        self.header_photo = None
        self.header_image_id = None
        try:
            self.header_photo = tk.PhotoImage(master=r, file=str(AQUI / "assets" / "tdb-launcher-background.png"))
            self.header_image_id = self.header_canvas.create_image(0, 0, image=self.header_photo, anchor="nw")
            self.sidebar_background.create_image(0, 0, image=self.header_photo, anchor="nw")
        except (tk.TclError, OSError) as exc:
            gravar_log("Не удалось загрузить арт лаунчера: %s" % exc)
        self.sidebar_wordmark_photo = None
        try:
            wordmark = tk.PhotoImage(master=r, file=str(AQUI / "assets" / "the-day-after-wordmark.png"))
            self.sidebar_wordmark_photo = wordmark.subsample(11, 11)
            self.sidebar_background.create_image(102, 94, image=self.sidebar_wordmark_photo, anchor="center")
        except (tk.TclError, OSError) as exc:
            gravar_log("Не удалось загрузить логотип TDA: %s" % exc)
        self.header_canvas.create_text(34, 84, text="THE DAY", anchor="w",
                                       fill=colors["white"], font=("Segoe UI", 36, "bold"))
        self.header_canvas.create_text(264, 84, text="AFTER", anchor="w",
                                       fill=colors["accent"], font=("Segoe UI", 36, "bold"))
        self.header_canvas.create_line(34, 112, 34, 151, fill=colors["accent"], width=3)
        self.header_canvas.create_text(50, 134, text="L A U N C H E R",
                                       anchor="w", fill="#CFD6DF", font=("Segoe UI", 9, "bold"))

        self.lbl_header_state = _OnlineBadge(self.header_canvas, self._ui("server_checking"))
        self.b_online = _HeaderLauncherButton(
            self.header_canvas, text="▶   ИГРАТЬ ОНЛАЙН", command=self.jogar_online,
            bg=colors["accent"], fg="#10170A", activebackground="#76E642",
            font=("Segoe UI", 15, "bold"), radius=16,
            outline="#83E34B", disabledforeground="#718070")
        self.b_parar = _HeaderLauncherButton(
            self.header_canvas, text="■   ОСТАНОВИТЬ ИГРУ", command=self.parar,
            bg="#19242E", fg=colors["white"], activebackground="#263743",
            state="disabled", font=("Segoe UI", 10, "bold"), radius=16,
            outline="#3B4854", disabledforeground="#85909D")
        self.header_canvas.bind("<Configure>", self._ajustar_header)

        lower = tk.Frame(self.main_area, bg=colors["bg"])
        lower.pack(fill="both", expand=True)
        self.lower_background = tk.Canvas(lower, bg=colors["bg"], highlightthickness=0, bd=0)
        self.lower_background.place(x=0, y=0, relwidth=1, relheight=1)
        self.lower_background_image_id = None
        if self.header_photo is not None:
            self.lower_background_image_id = self.lower_background.create_image(
                0, -280, image=self.header_photo, anchor="nw")
        self.lower_background.bind("<Configure>", self._ajustar_fondo_inferior)
        self.version_row = tk.Frame(lower, bg=colors["panel2"], highlightthickness=1,
                                    highlightbackground=colors["border"], padx=10, pady=5)
        self.version_row.pack(fill="x", padx=34, pady=(5, 8))
        version_left = tk.Frame(self.version_row, bg=colors["panel2"])
        version_left.pack(side="left", fill="y", padx=(0, 9))
        tk.Label(version_left, text="◇", bg=colors["panel2"], fg=colors["white"],
                 font=("Segoe UI Symbol", 16)).pack(side="left", padx=(0, 7))
        version_text = tk.Frame(version_left, bg=colors["panel2"])
        version_text.pack(side="left")
        tk.Label(version_text, text=self._ui("jogo"), bg=colors["panel2"], fg=colors["muted"],
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        self.lbl_versao = tk.Label(version_text, text=self.t("versao", v=atualizador.versao_local()),
                                   bg=colors["panel2"], fg=colors["white"],
                                   font=("Segoe UI", 9, "bold"), anchor="w")
        self.lbl_versao.pack(anchor="w", pady=(2, 0))
        tk.Frame(self.version_row, bg="#34414D", width=1).pack(side="left", fill="y", padx=(0, 9))
        update_area = tk.Frame(self.version_row, bg=colors["panel2"])
        update_area.pack(side="left", fill="both", expand=True)
        tk.Label(update_area, text="↻", bg=colors["panel2"], fg=colors["white"],
                 font=("Segoe UI Symbol", 17)).pack(side="left", padx=(2, 9))
        self.lbl_update = tk.Label(update_area, text=self._ui("checando"),
                                   bg=colors["panel2"], fg=colors["white"],
                                   font=("Segoe UI", 9), anchor="w", justify="left",
                                   wraplength=600)
        self.lbl_update.pack(side="left", fill="both", expand=True)
        self.version_row.bind("<Configure>", self._ajustar_version_row)
        tk.Frame(self.version_row, bg="#34414D", width=1).pack(side="left", fill="y", padx=9)
        self.b_update = _LauncherButton(self.version_row, text="⇩", command=self.atualizar_manual,
                                        bg="#253341", fg=colors["white"], activebackground="#354858",
                                        font=("Segoe UI", 14, "bold"), radius=10, height=36,
                                        width=38, state="disabled", outline="#3B4854")
        self.b_update.pack(side="right", padx=(0, 0), pady=1)

        self.page_host = tk.Frame(lower, bg=colors["bg"])
        self.page_host.pack(fill="both", expand=True, padx=34, pady=(0, 10))
        self.page_background = tk.Canvas(self.page_host, bg=colors["bg"], highlightthickness=0, bd=0)
        self.page_background.place(x=0, y=0, relwidth=1, relheight=1)
        self.page_background_image_id = None
        if self.header_photo is not None:
            self.page_background_image_id = self.page_background.create_image(
                0, -420, image=self.header_photo, anchor="nw")

        self.pages = {}
        self.play_page = tk.Frame(self.page_host, bg=colors["panel"], highlightthickness=1,
                                  highlightbackground=colors["border"], padx=14, pady=10)
        self.pages["play"] = self.play_page
        notes_head = tk.Frame(self.play_page, bg=colors["panel"])
        notes_head.pack(fill="x", pady=(0, 7))
        tk.Label(notes_head, text="▤", bg=colors["panel"], fg=colors["white"],
                 font=("Segoe UI Symbol", 15)).pack(side="left", padx=(0, 8))
        self.lbl_changelog_title = tk.Label(notes_head, text=self._ui("notas"),
                                            bg=colors["panel"], fg=colors["white"],
                                            font=("Segoe UI", 12, "bold"))
        self.lbl_changelog_title.pack(side="left")
        self.lbl_changelog_version = tk.Label(notes_head, text="",
                                               bg="#26392A", fg=colors["accent"],
                                               font=("Segoe UI", 9, "bold"),
                                               padx=9, pady=3)
        self.lbl_changelog_version.pack(side="right")
        tk.Frame(self.play_page, bg="#35414C", height=1).pack(fill="x", pady=(0, 8))
        self.lbl_notes = tk.Label(self.play_page, text=self._ui("notas_check"),
                                  bg=colors["panel"], fg=colors["white"],
                                  font=("Segoe UI", 9), justify="left", anchor="nw",
                                  wraplength=850)
        self.lbl_notes.pack(fill="both", expand=True, anchor="nw")
        self.page_host.bind("<Configure>", self._ajustar_contenido)
        self.page_background.bind("<Configure>", self._ajustar_fondo_stranice)

        self.settings_page = tk.Frame(self.page_host, bg=colors["panel"],
                                      highlightthickness=1, highlightbackground=colors["border"],
                                      padx=14, pady=11)
        self.pages["settings"] = self.settings_page
        self.lbl_settings_title = tk.Label(self.settings_page, text=self._ui("settings_title"),
                                           bg=colors["panel"], fg=colors["white"],
                                           font=("Segoe UI", 12, "bold"))
        self.lbl_settings_title.pack(anchor="w", pady=(0, 9))
        self.w_pasta = tk.Label(self.settings_page, text=self.t("w_pasta"), bg=colors["panel"],
                                fg=colors["muted"], font=("Segoe UI", 9, "bold"))
        self.w_pasta.pack(anchor="w")
        pathrow = tk.Frame(self.settings_page, bg=colors["panel"])
        pathrow.pack(fill="x", pady=(5, 8))
        self.lbl_pasta = tk.Label(pathrow, text="", bg=colors["panel2"], fg=colors["white"],
                                  font=("Segoe UI", 9), anchor="w", justify="left",
                                  wraplength=600, padx=8, pady=6)
        self.lbl_pasta.pack(side="left", fill="x", expand=True)
        self.b_escolher = tk.Button(pathrow, text=self.t("b_escolher"), command=self.escolher_pasta,
                                    bg="#263847", fg=colors["white"], activebackground="#354D61",
                                    activeforeground=colors["white"], relief="flat", bd=0,
                                    font=("Segoe UI", 8, "bold"), padx=9, pady=6, cursor="hand2")
        self.b_escolher.pack(side="right", padx=(6, 0))

        display = tk.Frame(self.settings_page, bg=colors["panel"])
        display.pack(fill="x", pady=(0, 8))
        self.w_tela = tk.Label(display, text=self.t("w_tela"), bg=colors["panel"],
                               fg=colors["muted"], font=("Segoe UI", 9, "bold"))
        self.w_tela.grid(row=0, column=0, sticky="w")
        self.w_res = tk.Label(display, text=self.t("w_res"), bg=colors["panel"],
                              fg=colors["muted"], font=("Segoe UI", 9, "bold"))
        self.w_res.grid(row=0, column=1, sticky="w", padx=(22, 0))
        self.v_tela_modo = tk.StringVar()
        self.v_tela_res = tk.StringVar()
        self.menu_modo = tk.OptionMenu(display, self.v_tela_modo, "")
        self.menu_res = tk.OptionMenu(display, self.v_tela_res, "")
        for menu in (self.menu_modo, self.menu_res):
            menu.configure(bg=colors["panel2"], fg=colors["white"], activebackground="#354858",
                           activeforeground=colors["white"], relief="flat", highlightthickness=0,
                           bd=0, font=("Segoe UI", 9), cursor="hand2", padx=8, pady=6)
            menu["menu"].configure(bg=colors["panel2"], fg=colors["white"],
                                   activebackground="#354858", activeforeground=colors["white"],
                                   relief="flat", font=("Segoe UI", 10))
        self.menu_modo.grid(row=1, column=0, sticky="ew", pady=(5, 0))
        self.menu_res.grid(row=1, column=1, sticky="ew", padx=(18, 0), pady=(5, 0))
        display.columnconfigure(0, weight=1)
        display.columnconfigure(1, weight=1)
        self._montar_menus_tela()
        self.v_barras = tk.BooleanVar(value=self.cfg.get("barras_fixas", True))
        self.chk_barras = tk.Checkbutton(
            self.settings_page, text=self.t("chk_barras"), variable=self.v_barras,
            bg=colors["panel"], fg=colors["muted"], selectcolor=colors["panel2"],
            activebackground=colors["panel"], activeforeground=colors["white"],
            command=self._salvar_opcoes, font=("Segoe UI", 10), anchor="w",
            relief="flat", bd=0)
        self.chk_barras.pack(anchor="w", pady=(2, 0))
        self._mostrar_pasta()

        self.about_page = tk.Frame(self.page_host, bg=colors["panel"],
                                   highlightthickness=1, highlightbackground=colors["border"],
                                   padx=18, pady=16)
        self.pages["about"] = self.about_page
        self.lbl_about_title = tk.Label(self.about_page, text=self._ui("sobre"),
                                        bg=colors["panel"], fg=colors["white"],
                                   font=("Segoe UI", 12, "bold"))
        self.lbl_about_title.pack(anchor="w", pady=(0, 8))
        self.lbl_about_desc = tk.Label(self.about_page, text=self._ui("sobre_desc"),
                                       bg=colors["panel"], fg=colors["muted"],
                                       font=("Segoe UI", 9), justify="left", wraplength=700)
        self.lbl_about_desc.pack(anchor="w", pady=(0, 12))
        self.lbl_about_version = tk.Label(self.about_page, text="",
                                          bg=colors["panel"], fg=colors["white"],
                                          font=("Segoe UI", 9), anchor="w")
        self.lbl_about_version.pack(anchor="w", pady=3)
        self.lbl_about_host = tk.Label(self.about_page, text="",
                                       bg=colors["panel"], fg=colors["white"],
                                       font=("Segoe UI", 9), anchor="w")
        self.lbl_about_host.pack(anchor="w", pady=3)

        self.tray_menu = tk.Menu(r, tearoff=False, bg=colors["panel2"], fg=colors["white"],
                                 activebackground="#354858", activeforeground=colors["white"],
                                 relief="flat", font=("Segoe UI", 9))
        self.tray_menu.add_command(label=self._ui("abrir"), command=self._restore_from_tray)
        self.tray_menu.add_command(label=self.t("b_parar"), command=self.parar)
        self.tray_menu.add_separator()
        self.tray_menu.add_command(label=self._ui("sair"), command=self._exit_from_tray)
        r.protocol("WM_DELETE_WINDOW", self.fechar)
        self._mostrar_pasta()
        self._show_section("play")
        self._aplicar_idioma()
        r.after(250, self._appliquer_dark_titlebar)

    def _ajustar_header(self, evento):
        largeur = evento.width
        if self.header_photo is not None and self.header_image_id is not None:
            limite = max(0, self.header_photo.width() - largeur)
            crop = max(0, min(limite, int(1290 - largeur * 0.78)))
            self.header_canvas.coords(self.header_image_id, -crop, 0)
        self.lbl_header_state.position(largeur, 58)
        dispo = max(330, largeur - 52)
        play_w = max(285, int(dispo * 0.38))
        stop_w = max(190, int(dispo * 0.24))
        gap = 16
        if play_w + stop_w + gap > largeur - 48:
            ratio = max(0.7, (largeur - 48 - gap) / max(1, play_w + stop_w))
            play_w = int(play_w * ratio)
            stop_w = int(stop_w * ratio)
        self.b_online.set_geometry(26, 195, play_w, 60)
        self.b_parar.set_geometry(26 + play_w + gap, 199, stop_w, 52)

    def _ajustar_version_row(self, evento):
        if hasattr(self, "lbl_update"):
            self.lbl_update.configure(wraplength=max(300, evento.width - 390))

    def _ajustar_contenido(self, evento):
        if hasattr(self, "lbl_notes"):
            limite = max(380, evento.width - 88)
            self.lbl_notes.configure(wraplength=limite)
            self.lbl_about_desc.configure(wraplength=limite)
            self.lbl_pasta.configure(wraplength=max(380, limite - 140))

    def _ajustar_fondo_inferior(self, evento):
        if self.lower_background_image_id is None or self.header_photo is None:
            return
        limite = max(0, self.header_photo.width() - evento.width)
        crop = max(0, min(limite, int(1290 - evento.width * 0.78)))
        self.lower_background.coords(self.lower_background_image_id,
                                     -crop, -self.header_canvas.winfo_height())

    def _ajustar_fondo_stranice(self, evento):
        if self.page_background_image_id is None or self.header_photo is None:
            return
        limite = max(0, self.header_photo.width() - evento.width)
        crop = max(0, min(limite, int(1290 - evento.width * 0.78)))
        y = -(self.header_canvas.winfo_height() + self.page_host.winfo_y())
        self.page_background.coords(self.page_background_image_id, -crop, y)

    def _appliquer_dark_titlebar(self):
        try:
            hwnd = wintypes.HWND(self.r.winfo_id())
            for attribute, color in ((20, 1), (35, 0x0018110B), (34, 0x002B3742), (36, 0x00F3F6FB)):
                value = ctypes.c_int(color)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))
        except Exception:
            pass

    def _show_section(self, nome: str):
        self._active_section = nome
        if nome == "play":
            self.version_row.pack(fill="x", padx=34, pady=(5, 8), before=self.page_host)
        else:
            self.version_row.pack_forget()
        for pagina in self.pages.values():
            pagina.pack_forget()
        self.pages[nome].pack(fill="x", expand=False, anchor="n", padx=5, pady=5)
        ativo = {"play": self.nav_play, "settings": self.nav_settings, "about": self.nav_about}
        cores = {"bg": "#17232D", "fg": "#E2E8EF"}
        for chave, botao in ativo.items():
            selecionado = chave == nome
            botao.configure(bg="#58C927" if selecionado else cores["bg"],
                            fg="#10170A" if selecionado else cores["fg"],
                            activebackground="#70DC3C" if selecionado else "#263743",
                            outline="#79E24A" if selecionado else "")
        estado_controles = "normal" if nome == "play" else "hidden"
        self.b_online.set_visible(nome == "play")
        self.b_parar.set_visible(nome == "play")

    def _mostrar_update_info(self, info):
        if not hasattr(self, "lbl_update"):
            return
        local = atualizador.versao_local()
        self.lbl_versao.configure(text=self.t("versao", v=local))
        self._update_info_view = info
        if not info:
            self.lbl_update.configure(text=self._ui("checando"))
            self.b_update.configure(state="disabled")
            self.lbl_notes.configure(text=self._ui("notas_check"))
            self.lbl_changelog_version.configure(text=self.t("versao", v=local))
            return
        if not info.get("ok"):
            self.lbl_update.configure(text=self._ui("indisponivel"))
            self.b_update.configure(state="disabled")
            self.lbl_notes.configure(text=self._ui("notas_erro"))
            self.lbl_changelog_version.configure(text=self.t("versao", v=local))
            return
        versao = info.get("versao") or local
        pendentes = info.get("pendentes") or []
        if pendentes:
            self.lbl_update.configure(
                text=self.t("versao_pend", v=local, n=versao, c=len(pendentes)))
            self.b_update.configure(state="normal")
        else:
            self.lbl_update.configure(text=self._ui("atualizada"))
            self.b_update.configure(state="disabled")
        self.lbl_changelog_version.configure(text=self.t("versao", v=versao))
        notas = info.get("notas") or ""
        if isinstance(notas, dict):
            notas = notas.get(self.idioma) or notas.get("ru") or notas.get("en") or ""
        if isinstance(notas, (list, tuple)):
            linhas = [str(x).strip() for x in notas if str(x).strip()]
        else:
            linhas = [x.strip().lstrip("•*- ").strip() for x in str(notas).splitlines() if x.strip()]
        texto = "\n".join("•  " + linha for linha in linhas)
        if not texto:
            texto = self._ui("notas_vazias")
        self.lbl_notes.configure(text=texto)
        self.lbl_about_version.configure(
            text="%s: %s" % (self._ui("sobre_versao"), atualizador.versao_local()))
        self.lbl_about_host.configure(
            text="%s: %s" % (self._ui("sobre_host"), ip_servidor() or "cliente/host.txt"))

    def _montar_online_old(self):
        r = self.r
        r.title("TDB Online")
        r.geometry("500x300")
        r.resizable(False, False)
        r.configure(bg="#090D14")

        card = tk.Frame(r, bg="#111925", highlightthickness=1,
                        highlightbackground="#26364A", padx=28, pady=24)
        card.pack(fill="both", expand=True, padx=24, pady=24)

        tk.Label(card, text="THE DAY AFTER", bg="#111925", fg="#F2F6FC",
                 font=("Segoe UI", 18, "bold")).pack(pady=(15, 2))
        tk.Label(card, text="LAUNCHER", bg="#111925", fg="#91A2B8",
                 font=("Segoe UI", 9, "bold")).pack()

        self.lbl_estado = tk.Label(card, text="Готов к запуску", bg="#111925",
                                   fg="#A9E86A", font=("Segoe UI", 9, "bold"))
        self.lbl_estado.pack(pady=(22, 12))

        self.b_online = tk.Button(
            card, text="ИГРАТЬ ОНЛАЙН", command=self.jogar_online,
            bg="#B7F36B", fg="#10170A", activebackground="#C9FF8B",
            activeforeground="#10170A", disabledforeground="#7E8A98",
            relief="flat", bd=0, cursor="hand2",
            font=("Segoe UI", 11, "bold"), padx=20, pady=13,
        )
        self.b_online.pack(fill="x", padx=26)
        self.v_barras = tk.BooleanVar(value=self.cfg.get("barras_fixas", True))
        r.protocol("WM_DELETE_WINDOW", self.fechar)

        # The original full launcher layout is intentionally not built here.
        return

        r = self.r
        r.title("TDB Launcher")
        r.geometry("980x760")
        r.minsize(820, 660)

        # Палитра: тёмный игровой интерфейс с холодными акцентами
        bg = "#090D14"
        panel = "#111925"
        panel2 = "#172333"
        border = "#26364A"
        white = "#F2F6FC"
        muted = "#91A2B8"
        accent = "#B7F36B"
        blue = "#67B7FF"
        green = "#A9E86A"
        r.configure(bg=bg)

        # duas abas: Jogar (tudo o que ja existia) e Instalador (confere/instala Python, Frida, Node, Java e Firebase)
        estilo = ttk.Style()
        try:
            estilo.theme_use("clam")
        except tk.TclError:
            pass
        estilo.configure("TDB.TNotebook", background=bg, borderwidth=0, tabmargins=(30, 12, 30, 0))
        estilo.configure("TDB.TNotebook.Tab", background=panel2, foreground=muted, padding=(22, 9), font=("Segoe UI", 10, "bold"), borderwidth=0)
        estilo.map("TDB.TNotebook.Tab", background=[("selected", accent)], foreground=[("selected", "#10170A")])
        estilo.configure("TDB.Horizontal.TProgressbar", troughcolor=panel2, background=accent, borderwidth=0, thickness=8)
        self.nb = ttk.Notebook(r, style="TDB.TNotebook")
        self.nb.pack(fill="both", expand=True)
        aba1 = tk.Frame(self.nb, bg=bg); aba2 = tk.Frame(self.nb, bg=bg)
        self.nb.add(aba1, text=self.t("aba_jogar")); self.nb.add(aba2, text=self.t("aba_inst"))
        self._montar_instalador(aba2, bg, panel, panel2, border, white, muted, accent, green)
        self.nb.bind("<<NotebookTabChanged>>", self._aba_mudou)

        def card(parent, color=panel, padx=18, pady=16):
            frame = tk.Frame(parent, bg=color, highlightthickness=1,
                             highlightbackground=border, bd=0)
            frame.configure(padx=padx, pady=pady)
            return frame

        def label(parent, text, size=10, color=muted, bold=False, **kwargs):
            return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=color,
                            font=("Segoe UI", size, "bold" if bold else "normal"),
                            **kwargs)

        # Верхняя панель
        top = tk.Frame(aba1, bg=bg)
        top.pack(fill="x", padx=30, pady=(24, 18))
        brand = tk.Frame(top, bg=bg)
        brand.pack(side="left", fill="x", expand=True)
        mark = tk.Label(brand, text="TDB", bg=accent, fg="#10170A",
                        font=("Segoe UI", 13, "bold"), padx=11, pady=7)
        mark.pack(side="left", padx=(0, 13))
        heading = tk.Frame(brand, bg=bg)
        heading.pack(side="left", anchor="w")
        self.w_titulo = tk.Label(heading, text=self.t("titulo"), bg=bg, fg=white,
                                 font=("Segoe UI", 17, "bold"), anchor="w")
        self.w_titulo.pack(anchor="w")
        label(heading, "COMMUNITY EDITION  •  THE DAY BEFORE", 8, muted, True).pack(anchor="w", pady=(3, 0))

        langbox = tk.Frame(top, bg=panel, highlightthickness=1, highlightbackground=border)
        langbox.pack(side="right", padx=(12, 0))
        self.lbl_idioma = tk.Label(langbox, text=self.t("idioma"), bg=panel, fg=muted,
                                   font=("Segoe UI", 9))
        self.lbl_idioma.pack(side="left", padx=(12, 5), pady=8)
        self.v_idioma = tk.StringVar(value=idiomas.NOMES[self.idioma])
        menu = tk.OptionMenu(langbox, self.v_idioma, *idiomas.NOMES.values(), command=self._trocar_idioma)
        menu.configure(bg=panel2, fg=white, activebackground="#26384D", activeforeground=white,
                       relief="flat", highlightthickness=0, bd=0, font=("Segoe UI", 9, "bold"),
                       cursor="hand2", padx=7, pady=4)
        menu["menu"].configure(bg=panel2, fg=white, activebackground="#31465E",
                               activeforeground=white, relief="flat", font=("Segoe UI", 9))
        menu.pack(side="left", padx=(0, 8), pady=6)



        # Статусные карточки
        statuses = tk.Frame(aba1, bg=bg)
        statuses.pack(fill="x", padx=30, pady=(0, 16))
        statuses.columnconfigure(0, weight=1)
        statuses.columnconfigure(1, weight=1)
        server_card = card(statuses, panel, 15, 12)
        server_card.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        version_card = card(statuses, panel, 15, 12)
        version_card.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        label(server_card, "●  SERVER STATUS", 8, green, True).pack(anchor="w")
        self.lbl_servidor = tk.Label(server_card, text=self.t("srv_verificando"), bg=panel,
                                     fg=white, font=("Segoe UI", 10, "bold"), anchor="w")
        self.lbl_servidor.pack(anchor="w", pady=(7, 0))
        label(version_card, "↻  LAUNCHER VERSION", 8, blue, True).pack(anchor="w")
        self.lbl_versao = tk.Label(version_card,
                                   text=self.t("versao", v=atualizador.versao_local()),
                                   bg=panel, fg=white, font=("Segoe UI", 10, "bold"), anchor="w")
        self.lbl_versao.pack(anchor="w", pady=(7, 0))

        # Центральная область: запуск и настройки
        content = tk.Frame(aba1, bg=bg)
        content.pack(fill="x", padx=30, pady=(0, 14))
        play = card(content, panel, 18, 15)
        play.pack(side="left", fill="both", expand=True, padx=(0, 8))
        settings = card(content, panel, 16, 15)
        settings.pack(side="left", fill="both", expand=True, padx=(8, 0))
        label(play, "CHOOSE YOUR EXPERIENCE", 8, muted, True).pack(anchor="w", pady=(0, 12))

        buttons = tk.Frame(play, bg=panel)
        buttons.pack(fill="x")
        def game_button(parent, text, color, hover, command):
            b = tk.Button(parent, text=text, bg=color, fg="#101820",
                          activebackground=hover, activeforeground="#101820",
                          command=command, relief="flat", bd=0, cursor="hand2",
                          font=("Segoe UI", 11, "bold"), padx=14, pady=13)
            return b
        self.b_online = game_button(buttons, self.t("b_online"), accent, "#C9FF8B", self.jogar_online)
        self.b_online.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.b_offline = game_button(buttons, self.t("b_offline"), "#6DBBFF", "#91CEFF", self.jogar_offline)
        self.b_offline.pack(side="left", fill="x", expand=True, padx=(5, 0))
        self.lbl_estado = tk.Label(play, text=self.t("estado_pronto"), bg=panel, fg=green,
                                   font=("Segoe UI", 9, "bold"), anchor="w")
        self.lbl_estado.pack(anchor="w", pady=(13, 0))

        label(settings, "GAME SETTINGS", 8, muted, True).pack(anchor="w", pady=(0, 10))
        self.w_pasta = tk.Label(settings, text=self.t("w_pasta"), bg=panel, fg=white,
                                font=("Segoe UI", 9, "bold"), anchor="w")
        self.w_pasta.pack(anchor="w")
        pathrow = tk.Frame(settings, bg=panel)
        pathrow.pack(fill="x", pady=(5, 10))
        self.lbl_pasta = tk.Label(pathrow, text="", bg=panel2, fg=white,
                                  font=("Segoe UI", 8), anchor="w", justify="left",
                                  wraplength=260, padx=9, pady=8)
        self.lbl_pasta.pack(side="left", fill="x", expand=True)
        self.b_escolher = tk.Button(pathrow, text=self.t("b_escolher"), command=self.escolher_pasta,
                                    bg="#26384D", fg=white, activebackground="#354B63",
                                    activeforeground=white, relief="flat", bd=0,
                                    font=("Segoe UI", 8, "bold"), padx=10, pady=8, cursor="hand2")
        self.b_escolher.pack(side="right", padx=(7, 0))
        # modo e resolucao da tela (12/11): antes o jogo abria sempre em janela 1280x720
        telarow = tk.Frame(settings, bg=panel)
        telarow.pack(fill="x", pady=(0, 8))
        self.w_tela = tk.Label(telarow, text=self.t("w_tela"), bg=panel, fg=white, font=("Segoe UI", 9, "bold"))
        self.w_tela.pack(side="left")
        self.v_tela_modo = tk.StringVar()
        self.menu_modo = tk.OptionMenu(telarow, self.v_tela_modo, "")
        self.w_res = tk.Label(telarow, text=self.t("w_res"), bg=panel, fg=white, font=("Segoe UI", 9, "bold"))
        self.v_tela_res = tk.StringVar()
        self.menu_res = tk.OptionMenu(telarow, self.v_tela_res, "")
        for m in (self.menu_modo, self.menu_res):
            m.configure(bg=panel2, fg=white, activebackground="#26384D", activeforeground=white, relief="flat",
                        highlightthickness=0, bd=0, font=("Segoe UI", 9), cursor="hand2", padx=7, pady=3)
            m["menu"].configure(bg=panel2, fg=white, activebackground="#31465E", activeforeground=white, relief="flat", font=("Segoe UI", 9))
        self.menu_modo.pack(side="left", padx=(6, 12))
        self.w_res.pack(side="left")
        self.menu_res.pack(side="left", padx=6)
        self._montar_menus_tela()
        self.v_barras = tk.BooleanVar(value=self.cfg.get("barras_fixas", True))
        self.chk_barras = tk.Checkbutton(settings, text=self.t("chk_barras"),
                                         variable=self.v_barras, bg=panel, fg=muted,
                                         selectcolor=panel2, activebackground=panel,
                                         activeforeground=white, command=self._salvar_opcoes,
                                         font=("Segoe UI", 9), anchor="w")
        self.chk_barras.pack(anchor="w")

        # Нижняя панель инструментов
        tools = tk.Frame(aba1, bg=bg)
        tools.pack(fill="x", padx=30, pady=(0, 10))
        toolstyle = dict(bg="#1A2736", fg="#C7D3E1", activebackground="#2A3C51",
                         activeforeground=white, relief="flat", bd=0,
                         font=("Segoe UI", 9, "bold"), padx=12, pady=8, cursor="hand2")
        self.b_parar = tk.Button(tools, text=self.t("b_parar"), command=self.parar,
                                 state="disabled", **toolstyle)
        self.b_parar.pack(side="left")
        self.b_atualizar = tk.Button(tools, text=self.t("b_atualizar"),
                                     command=self.atualizar_manual, **toolstyle)
        self.b_atualizar.pack(side="left", padx=(7, 0))
        self.b_log = tk.Button(tools, text=self.t("b_log"), command=self.abrir_log_launcher, **toolstyle)
        self.b_log.pack(side="left", padx=(7, 0))
        self.b_diag = tk.Button(tools, text=self.t("b_diag"), command=self.gerar_diag, **toolstyle)   # junta logs e estado do save num .zip
        self.b_diag.pack(side="left", padx=(7, 0))
        label(tools, "TDB COMMUNITY LAUNCHER", 8, "#52657B", True).pack(side="right", pady=10)

        # Консоль логов
        logs = card(aba1, "#0D141E", 12, 10)
        logs.pack(fill="both", expand=True, padx=30, pady=(0, 22))
        loghead = tk.Frame(logs, bg="#0D141E")
        loghead.pack(fill="x", pady=(0, 7))
        tk.Label(loghead, text="SYSTEM CONSOLE", bg="#0D141E", fg=muted,
                 font=("Segoe UI", 8, "bold")).pack(side="left")
        tk.Label(loghead, text="● LIVE", bg="#0D141E", fg=green,
                 font=("Segoe UI", 8, "bold")).pack(side="right")
        self.txt = scrolledtext.ScrolledText(logs, bg="#0A1018", fg="#AFC2D8",
                                             insertbackground=white, font=("Cascadia Mono", 8),
                                             relief="flat", bd=0, height=7,
                                             padx=10, pady=8, wrap="word")
        self.txt.pack(fill="both", expand=True)
        self.txt.configure(state="disabled")
        r.protocol("WM_DELETE_WINDOW", self.fechar)
        self._mostrar_pasta()

    def _diagnostico(self):
        py = python_console()
        gravar_log("=" * 60)
        self.logk("diag", v=atualizador.versao_local(), py_ver=sys.version.split()[0], py=py, pasta=self.pasta_jogo() or "-")
        v = frida_instalado(py)
        if v:
            self.logk("frida_ok", v=v)
        else:
            self.logk("frida_falta")
            self.fila.put(("aviso", self.t("dlg_frida", py=py)))

    # ------------------------------------------------------------------ aba Instalador
    INST_COMP = (("py", "inst_c_py"), ("frida", "inst_c_frida"), ("node", "inst_c_node"), ("java", "inst_c_java"),
                 ("fb", "inst_c_fb"), ("emu", "inst_c_emu"), ("arq", "inst_c_arq"))

    def _montar_instalador(self, aba, bg, panel, panel2, border, white, muted, accent, green):
        self.inst_estado = {k: None for k, _ in self.INST_COMP}
        self.inst_ocupado = False; self.inst_verificado = False
        c = tk.Frame(aba, bg=panel, highlightthickness=1, highlightbackground=border, padx=20, pady=16)
        c.pack(fill="x", padx=30, pady=(18, 10))
        self.w_inst_titulo = tk.Label(c, text=self.t("inst_titulo"), bg=panel, fg=accent, font=("Segoe UI", 11, "bold")); self.w_inst_titulo.pack(anchor="w")
        self.w_inst_desc = tk.Label(c, text=self.t("inst_desc"), bg=panel, fg=muted, font=("Segoe UI", 9), justify="left", wraplength=860)
        self.w_inst_desc.pack(anchor="w", pady=(4, 10))
        self.inst_nomes = {}; self.inst_vals = {}
        for k, chave in self.INST_COMP:
            linha = tk.Frame(c, bg=panel); linha.pack(fill="x", pady=3)
            n = tk.Label(linha, text=self.t(chave), bg=panel, fg=white, font=("Segoe UI", 9)); n.pack(side="left")
            v = tk.Label(linha, text="", bg=panel2, fg=muted, font=("Segoe UI", 9, "bold"), padx=10, pady=2); v.pack(side="right")
            self.inst_nomes[k] = n; self.inst_vals[k] = v
        self.inst_progresso = ttk.Progressbar(c, mode="indeterminate", style="TDB.Horizontal.TProgressbar"); self.inst_progresso.pack(fill="x", pady=(12, 8))
        bot = tk.Frame(c, bg=panel); bot.pack(fill="x")
        self.b_inst_check = tk.Button(bot, text=self.t("inst_b_check"), command=self.inst_verificar, bg="#26384D", fg=white, activebackground="#354B63",
                                      activeforeground=white, relief="flat", bd=0, font=("Segoe UI", 10, "bold"), padx=16, pady=8, cursor="hand2")
        self.b_inst_check.pack(side="left")
        self.b_inst_install = tk.Button(bot, text=self.t("inst_b_install"), command=self.inst_instalar, bg=accent, fg="#10170A", activebackground="#C9FF8B",
                                        activeforeground="#10170A", relief="flat", bd=0, font=("Segoe UI", 10, "bold"), padx=16, pady=8, cursor="hand2")
        self.b_inst_install.pack(side="right")
        self.w_inst_nota = tk.Label(aba, text=self.t("inst_nota"), bg=bg, fg="#E0A050", font=("Segoe UI", 9), justify="left", wraplength=900)
        self.w_inst_nota.pack(anchor="w", padx=32, pady=(0, 8))
        self.inst_txt = scrolledtext.ScrolledText(aba, bg="#0A1018", fg="#AFC2D8", insertbackground=white, font=("Cascadia Mono", 8), relief="flat", bd=0, height=8,
                                                  padx=10, pady=8, wrap="word")
        self.inst_txt.pack(fill="both", expand=True, padx=30, pady=(0, 22)); self.inst_txt.configure(state="disabled")
        self._pintar_instalador()

    def _pintar_instalador(self):
        if not hasattr(self, "inst_vals"):
            return
        self.w_inst_titulo.configure(text=self.t("inst_titulo")); self.w_inst_desc.configure(text=self.t("inst_desc")); self.w_inst_nota.configure(text=self.t("inst_nota"))
        self.b_inst_check.configure(text=self.t("inst_b_check")); self.b_inst_install.configure(text=self.t("inst_b_install"))
        for k, chave in self.INST_COMP:
            self.inst_nomes[k].configure(text=self.t(chave))
            est = self.inst_estado.get(k)
            texto = {None: self.t("inst_nv"), True: self.t("inst_ok"), False: self.t("inst_no")}[est]
            cor = {None: "#91A2B8", True: "#A9E86A", False: "#FF8A7A"}[est]
            self.inst_vals[k].configure(text=" " + texto + " ", fg=cor)

    def _aba_mudou(self, _evento=None):
        if self.nb.index("current") == 1 and not self.inst_verificado and not self.inst_ocupado:
            self.inst_verificado = True; self.inst_verificar()

    def _inst_log(self, t: str):
        gravar_log(time.strftime("%H:%M:%S ") + "[instalador] " + t)
        self.fila.put(("inst_log", time.strftime("%H:%M:%S ") + t))

    def _inst_busy(self):
        self.inst_ocupado = True; self.inst_progresso.start(12)
        self.b_inst_check.configure(state="disabled"); self.b_inst_install.configure(state="disabled")

    @staticmethod
    def _java_versao() -> int:
        try:
            r = subprocess.run(["java", "-version"], capture_output=True, text=True, timeout=15, creationflags=SEM_JANELA)
            m = re.search(r'version "(\d+)', (r.stderr or "") + (r.stdout or ""))
            return int(m.group(1)) if m else 0
        except Exception:
            return 0

    def _inst_checar(self) -> dict:
        import shutil
        py = python_console()
        r = {"py": sys.version_info[:2] >= (3, 11), "node": bool(shutil.which("node")), "java": self._java_versao() >= 21,
             "fb": bool(shutil.which("firebase") or shutil.which("firebase.cmd")), "frida": False}
        try:
            p = subprocess.run([py, "-I", "-c", "import frida, cryptography"], capture_output=True, text=True, timeout=60, creationflags=SEM_JANELA)
            r["frida"] = p.returncode == 0
        except Exception:
            pass
        home = Path(os.environ.get("USERPROFILE", str(Path.home())))
        r["emu"] = (home / ".cache" / "firebase" / "emulators").exists()
        r["arq"] = (RAIZ / "host" / "servidor_host.py").exists() and CLIENTE.exists()
        return r

    def inst_verificar(self):
        if self.inst_ocupado:
            return
        self._inst_busy()

        def t():
            try:
                self._inst_log(self.t("inst_l_verif"))
                for k, v in self._inst_checar().items():
                    self.fila.put(("inst_dep", (k, v)))
                self._inst_log(self.t("inst_l_fim"))
            except Exception as e:
                self._inst_log("ERRO: %r" % e)
            finally:
                self.fila.put(("inst_fim", None))
        threading.Thread(target=t, daemon=True, name="inst_verificar").start()

    def inst_instalar(self):
        if self.inst_ocupado:
            return
        if not messagebox.askyesno("TDB Launcher", self.t("inst_confirma"), parent=self.r):
            return
        self._inst_busy()

        def cmd(args, cwd=None):
            self._inst_log("$ " + " ".join(map(str, args)))
            p = subprocess.Popen(args, cwd=str(cwd) if cwd else None, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                 errors="replace", bufsize=1, creationflags=SEM_JANELA)
            for linha in p.stdout:
                if linha.strip():
                    self._inst_log(linha.rstrip())
            if p.wait():
                raise RuntimeError("o comando terminou com codigo %s: %s" % (p.returncode, args[0]))

        def t():
            import shutil
            try:
                py = python_console()
                if not frida_instalado(py) or not self._inst_checar().get("frida"):
                    cmd([py, "-I", "-m", "pip", "install", "frida", "frida-tools", "cryptography"])
                if not shutil.which("node"):
                    cmd(["winget", "install", "--id", "OpenJS.NodeJS.LTS", "-e", "--accept-package-agreements", "--accept-source-agreements"])
                    self._inst_log(self.t("inst_l_reiniciar", c="Node.js")); return
                if self._java_versao() < 21:
                    cmd(["winget", "install", "--id", "EclipseAdoptium.Temurin.21.JDK", "-e", "--accept-package-agreements", "--accept-source-agreements"])
                    self._inst_log(self.t("inst_l_reiniciar", c="Java 21")); return
                npm = shutil.which("npm.cmd") or shutil.which("npm")
                if not npm:
                    self._inst_log(self.t("inst_l_reiniciar", c="Node.js")); return
                fb = shutil.which("firebase.cmd") or shutil.which("firebase")
                if not fb:
                    cmd([npm, "install", "-g", "firebase-tools"])
                    fb = shutil.which("firebase.cmd") or shutil.which("firebase") or str(Path(os.environ.get("APPDATA", "")) / "npm" / "firebase.cmd")
                emu = RAIZ / "servicos" / "firestore_emu"; emu.mkdir(parents=True, exist_ok=True)
                cmd([fb, "setup:emulators:firestore"], cwd=emu)
                self._inst_log(self.t("inst_l_inst_ok"))
            except Exception as e:
                self._inst_log("ERRO: %r" % e); gravar_log(time.strftime("%H:%M:%S ") + "ERRO instalador: %r" % e)
            finally:
                self.fila.put(("inst_fim", None))
                try:
                    for k, v in self._inst_checar().items():
                        self.fila.put(("inst_dep", (k, v)))
                except Exception:
                    pass
        threading.Thread(target=t, daemon=True, name="inst_instalar").start()

    # ------------------------------------------------------------------ tela (modo e resolucao do jogo)
    def _montar_menus_tela(self):
        modos = {"padrao": self.t("tela_padrao"), "janela": self.t("tela_janela"), "tela_cheia": self.t("tela_cheia")}
        res = {"padrao": self.t("res_padrao"), "monitor": self.t("res_monitor")}
        res.update({r: r.replace("x", " × ") for r in RESOLUCOES})
        for menu, var, tabela, chave in ((self.menu_modo, self.v_tela_modo, modos, "tela_modo"), (self.menu_res, self.v_tela_res, res, "tela_res")):
            atual = self.cfg.get(chave, "padrao")
            if atual not in tabela:
                atual = "padrao"
            var.set(tabela[atual])
            m = menu["menu"]; m.delete(0, "end")
            for cod, txt in tabela.items():
                m.add_command(label=txt, command=lambda c=cod, t=txt, v=var, k=chave: self._escolher_tela(k, c, v, t))

    def _escolher_tela(self, chave: str, cod: str, var, txt: str):
        var.set(txt); self.cfg[chave] = cod; salvar_cfg(self.cfg)

    def _salvar_opcoes(self):
        self.cfg["barras_fixas"] = bool(self.v_barras.get()); salvar_cfg(self.cfg)

    def t(self, chave: str, **kw) -> str:
        return idiomas.tr(self.idioma, chave, **kw)

    def log(self, msg: str):
        linha = time.strftime("%H:%M:%S ") + msg
        gravar_log(linha)
        self.fila.put(("log", linha))

    def logk(self, chave: str, **kw):
        """Mensagem do launcher: na janela, no idioma escolhido; no launcher.log, sempre em portugues (o dono le esse arquivo)."""
        hora = time.strftime("%H:%M:%S ")
        gravar_log(hora + idiomas.tr("pt", chave, **kw))
        self.fila.put(("log", hora + self.t(chave, **kw)))

    def erro(self, chave: str, exc: BaseException = None, **kw):
        """Registra um erro com o traceback completo (janela + launcher.log) e mostra um aviso."""
        detalhe = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if exc else ""
        hora = time.strftime("%H:%M:%S ")
        resto = (": %s" % exc) if exc else ""
        gravar_log(hora + "ERRO: " + idiomas.tr("pt", chave, **kw) + resto)
        self.fila.put(("log", hora + "ERRO: " + self.t(chave, **kw) + resto))
        for l in detalhe.rstrip().splitlines():
            self.log("    " + l)
        self.fila.put(("aviso", self.t("erro_aviso", titulo=self.t(chave, **kw), exc=exc or "", log=LOG_LAUNCHER)))

    # ------------------------------------------------------------------ idioma
    def _pintar(self, tipo: str):
        chave, kw = self._ult[tipo]
        if tipo == "estado":
            self.lbl_estado.configure(text=self.t(chave, **kw))
        elif tipo == "versao":
            local = atualizador.versao_local()
            self.lbl_versao.configure(text=self.t("versao", v=local))
            textos = {
                "versao": self._ui("checando"),
                "versao_pend": self.t(chave, **kw),
                "versao_atual": self._ui("atualizada"),
                "versao_nao_verif": self._ui("indisponivel"),
            }
            self.lbl_update.configure(text=textos.get(chave, self.t(chave, **kw)))
        elif tipo == "servidor":
            online = chave == "srv_no_ar"
            checking = chave == "srv_verificando"
            rotulo = (self._ui("server_online") if online else
                      self._ui("server_checking") if checking else self._ui("server_offline"))
            self.lbl_header_state.configure(text=rotulo, online=online, checking=checking)

    def _abrir_seletor_idioma(self):
        if self._popup_idioma is not None and self._popup_idioma.winfo_exists():
            self._fechar_seletor_idioma()
            return

        popup = tk.Frame(self.sidebar, bg="#17222D", highlightthickness=1,
                         highlightbackground="#53616D", takefocus=1)
        self._popup_idioma = popup
        painel = tk.Frame(popup, bg="#17222D")
        painel.pack(fill="both", expand=True)
        tk.Label(painel, text=self.t("idioma").upper(), bg="#17222D", fg="#A5B0BC",
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(
                     fill="x", padx=13, pady=(10, 5))

        for codigo, nome in idiomas.NOMES.items():
            selecionado = codigo == self.idioma
            tk.Button(
                painel, text=nome + ("   ✓" if selecionado else ""),
                image=self._idioma_bandeiras[codigo], compound="left", anchor="w",
                bg="#26392F" if selecionado else "#17222D",
                fg="#A9ED74" if selecionado else "#E8EDF2",
                activebackground="#30483A" if selecionado else "#253743",
                activeforeground="#C7F39E" if selecionado else "#FFFFFF",
                relief="flat", bd=0, highlightthickness=0,
                font=("Segoe UI", 9, "bold" if selecionado else "normal"),
                padx=12, pady=8, cursor="hand2",
                command=lambda c=codigo: self._seleccionar_idioma(c),
            ).pack(fill="x", padx=7, pady=3)

        popup.update_idletasks()
        largura = max(160, self.sidebar.winfo_width() - 18)
        altura = popup.winfo_reqheight()
        x = max(6, (self.sidebar.winfo_width() - largura) // 2)
        y = self.menu_idioma.winfo_y() - altura - 8
        if y < 4:
            y = self.menu_idioma.winfo_y() + self.menu_idioma.winfo_height() + 8
        if y + altura > self.sidebar.winfo_height() - 4:
            y = max(4, self.sidebar.winfo_height() - altura - 4)
        popup.place(x=x, y=y, width=largura, height=altura)
        popup.bind("<Escape>", lambda _e: self._fechar_seletor_idioma())
        popup.bind("<FocusOut>", lambda _e: popup.after_idle(
            lambda: self._fechar_idioma_se_foco_fora(popup)))
        popup.lift()
        popup.focus_set()

    def _fechar_idioma_se_foco_fora(self, popup):
        if self._popup_idioma is not popup or not popup.winfo_exists():
            return
        foco = self.r.focus_get()
        if foco is None or not str(foco).startswith(str(popup)):
            self._fechar_seletor_idioma()

    def _fechar_seletor_idioma(self):
        popup = self._popup_idioma
        self._popup_idioma = None
        if popup is not None:
            try:
                if popup.winfo_exists():
                    popup.destroy()
            except tk.TclError:
                pass

    def _seleccionar_idioma(self, codigo: str):
        self._fechar_seletor_idioma()
        self._trocar_idioma(idiomas.NOMES[codigo])

    def _trocar_idioma(self, nome: str):
        for cod, n in idiomas.NOMES.items():
            if n == nome:
                self.idioma = cod
        self.cfg["idioma"] = self.idioma; salvar_cfg(self.cfg)
        self._aplicar_idioma()

    def _aplicar_idioma(self):
        self.lbl_idioma.configure(text=self.t("idioma"))
        self._codigo_idioma.set(self.idioma)
        self.v_idioma.set(self._rotulo_idioma(self.idioma))
        self.menu_idioma.configure(image=self._idioma_bandeiras[self.idioma])
        self.nav_play.configure(text="▶   " + self.t("aba_jogar"))
        self.nav_settings.configure(text="⚙   " + self._ui("aba_config"))
        self.nav_about.configure(text="ⓘ   " + self._ui("sobre"))
        self.b_online.configure(text="▶   " + self.t("b_online"))
        self.b_parar.configure(text="■   " + self.t("b_parar"))
        self.lbl_changelog_title.configure(text=self._ui("notas"))
        self.lbl_settings_title.configure(text=self._ui("settings_title"))
        self.lbl_about_title.configure(text=self._ui("sobre"))
        self.lbl_about_desc.configure(text=self._ui("sobre_desc"))
        self.lbl_about_version.configure(text="%s: %s" % (self._ui("sobre_versao"), atualizador.versao_local()))
        self.lbl_about_host.configure(text="%s: %s" % (self._ui("sobre_host"), ip_servidor() or "cliente/host.txt"))
        self.lbl_versao.configure(text=self.t("versao", v=atualizador.versao_local()))
        self.w_pasta.configure(text=self.t("w_pasta"))
        self.b_escolher.configure(text=self.t("b_escolher"))
        self.chk_barras.configure(text=self.t("chk_barras"))
        self.w_tela.configure(text=self.t("w_tela"))
        self.w_res.configure(text=self.t("w_res"))
        self._montar_menus_tela()
        self._mostrar_pasta()
        for tipo in ("estado", "servidor", "versao"):
            self._pintar(tipo)
        self._mostrar_update_info(getattr(self, "_update_info_view", None))
        self.tray_menu.entryconfigure(0, label=self._ui("abrir"))
        self.tray_menu.entryconfigure(1, label=self.t("b_parar"))
        self.tray_menu.entryconfigure(3, label=self._ui("sair"))

    def _rodar(self, nome: str, fn, limpar=True):
        """Roda fn numa thread; qualquer excecao vira erro visivel e, se for um fluxo de jogo, o launcher volta ao estado Pronto."""
        def alvo():
            try:
                fn()
            except Exception as e:
                self.erro("err_falha", e, nome=nome)
                if limpar and self.modo:
                    try:
                        self._encerrar_processos(rapido=True)
                    except Exception as e2:
                        self.erro("err_encerrar", e2)
                    self._fim()
        threading.Thread(target=alvo, daemon=True, name=nome).start()

    def estado(self, chave: str, **kw):
        self.fila.put(("estado", (chave, kw)))

    def _drenar(self):
        try:
            while True:
                tipo, val = self.fila.get_nowait()
                if tipo == "log":
                    if hasattr(self, "txt"):
                        self.txt.configure(state="normal"); self.txt.insert("end", val + "\n")
                        if int(self.txt.index("end-1c").split(".")[0]) > 3000:
                            self.txt.delete("1.0", "500.0")
                        self.txt.see("end"); self.txt.configure(state="disabled")
                elif tipo in ("estado", "servidor", "versao"):
                    self._ult[tipo] = val; self._pintar(tipo)
                elif tipo == "update_info":
                    self._mostrar_update_info(val)
                elif tipo == "botoes":
                    self._botoes(val)
                elif tipo == "hide_launcher":
                    self._hide_to_tray()
                elif tipo == "session_finished":
                    self._show_after_game()
                elif tipo == "reiniciar":
                    self._reiniciar_launcher()
                elif tipo == "inst_log":
                    self.inst_txt.configure(state="normal"); self.inst_txt.insert("end", val + "\n"); self.inst_txt.see("end"); self.inst_txt.configure(state="disabled")
                elif tipo == "inst_dep":
                    self.inst_estado[val[0]] = val[1]; self._pintar_instalador()
                elif tipo == "inst_fim":
                    self.inst_progresso.stop(); self.inst_progresso.configure(value=0); self.inst_ocupado = False
                    self.b_inst_check.configure(state="normal"); self.b_inst_install.configure(state="normal")
                elif tipo == "info":
                    messagebox.showinfo("TDB Online", val, parent=self.r)
                elif tipo == "aviso":
                    messagebox.showerror("TDB Online", val, parent=self.r)
        except queue.Empty:
            pass
        self.r.after(100, self._drenar)

    def _botoes(self, jogando: bool):
        if hasattr(self, "b_online"):
            self.b_online.configure(state="disabled" if jogando else "normal")
        if hasattr(self, "b_parar"):
            self.b_parar.configure(state="normal" if jogando else "disabled")

    # ------------------------------------------------------------------ servidor / atualizacao
    def _checar_servidor_laco(self):
        while True:
            ip = ip_servidor()
            if not ip:
                self.fila.put(("servidor", ("srv_sem_host", {})))
            else:
                ok = porta_aberta(ip, 443)
                self.fila.put(("servidor", ("srv_no_ar" if ok else "srv_fora", {"ip": ip})))
            time.sleep(30)

    def _checar_atualizacao(self, aplicar_se_houver=False):
        info = atualizador.verificar(self.repo)
        if not info["ok"]:
            self.fila.put(("versao", ("versao_nao_verif", {"v": atualizador.versao_local()})))
            self.fila.put(("update_info", info))
            self.logk("upd_msg", e=info["erro"])
            return None
        self.info_atualizacao = info
        self.fila.put(("update_info", info))
        if info.get("aviso"):
            self.logk("upd_msg", e=info["aviso"])
        if info["pendentes"]:
            self.fila.put(("versao", ("versao_pend", {"v": atualizador.versao_local(), "n": info["versao"], "c": len(info["pendentes"])})))
            self.logk("upd_disp", n=info["versao"], arqs=", ".join(info["pendentes"][:8]) + (" ..." if len(info["pendentes"]) > 8 else ""))
            if info.get("notas"):
                self.logk("upd_notas", n=info["notas"])
        else:
            if atualizador.versao_local() != info["versao"]:
                try: atualizador.ARQ_VERSAO.write_text(info["versao"] + "\n", encoding="utf-8")
                except OSError: pass
            self.fila.put(("versao", ("versao_atual", {"v": info["versao"]})))
        return info

    def _aplicar_atualizacao(self) -> bool:
        """Aplica a atualizacao pendente (se houver). Devolve False se o launcher precisa reabrir (nao seguir para o jogo)."""
        info = self.info_atualizacao or self._checar_atualizacao()
        if not info or not info.get("pendentes"):
            return True
        self.estado("estado_atualizando", n=info["versao"])
        try:
            gravados = atualizador.aplicar(info, self.repo, log=self.log)
        except Exception as e:
            self.logk("upd_falha", e=e)
            return True
        self.info_atualizacao = None
        self.fila.put(("versao", ("versao_atual", {"v": info["versao"]})))
        info_concluida = dict(info)
        info_concluida["pendentes"] = []
        self.fila.put(("update_info", info_concluida))
        if any(g.startswith("launcher/") for g in gravados):
            self.logk("upd_reabrir")
            self.fila.put(("reiniciar", None))
            return False
        return True

    def atualizar_manual(self):
        self.b_update.configure(state="disabled")
        def t():
            self.estado("estado_procurando")
            info = self._checar_atualizacao()
            if info and info["pendentes"]:
                if self._aplicar_atualizacao():
                    self.estado("estado_atualizado")
            elif info:
                self.estado("estado_ja_recente")
            else:
                self.estado("estado_nao_verif")
        self._rodar("procurar atualizacao", t, limpar=False)

    def _reiniciar_launcher(self):
        subprocess.Popen([sys.executable, "-I", str(AQUI / "tdb_launcher.py")], cwd=str(RAIZ))
        self.r.destroy()

    # ------------------------------------------------------------------ processos
    def _ler_saida(self, proc, prefixo, ao_ler=None):
        for b in iter(proc.stdout.readline, b""):
            linha = b.decode("utf-8", "replace").rstrip()
            if not linha:
                continue
            m = re.search(r"cliente pid=(\d+)", linha)
            if m:
                self.pid_jogo = int(m.group(1))
            if ao_ler:
                ao_ler(linha)
            self.log(prefixo + linha)

    def _args_cliente(self, local: bool) -> list:
        a = [self.python, "-I", "-X", "utf8", str(CLIENTE)]
        if local:
            a.append("--local")
        if not self.v_barras.get():
            a.append("--sem-barras-fixas")
        return a

    def _env(self) -> dict:
        env = dict(os.environ)
        pasta = self.pasta_jogo()
        if pasta:
            env["TDB_JOGO"] = pasta   # lida pelo cliente_conecta.py e pelo servidor_host.py
        env["TDB_TELA_MODO"] = self.cfg.get("tela_modo", "padrao")   # padrao | janela | tela_cheia (lido pelo cliente_conecta.py)
        env["TDB_TELA_RES"] = self.cfg.get("tela_res", "padrao")     # padrao | monitor | 1920x1080 ...
        return env

    # ------------------------------------------------------------------ pasta do jogo
    def pasta_jogo(self):
        """Pasta escolhida (config.json) se for valida; senao a padrao, se existir; senao None."""
        return raiz_do_jogo(self.cfg.get("pasta_jogo", "")) or raiz_do_jogo(os.environ.get("TDB_JOGO", "")) or raiz_do_jogo(PASTA_PADRAO)

    def _mostrar_pasta(self):
        p = self.pasta_jogo()
        if p:
            self.lbl_pasta.configure(text=p, fg="#e6e6e6")
        else:
            self.lbl_pasta.configure(text=self.t("pasta_nao_achada"), fg="#e0a050")

    def escolher_pasta(self) -> bool:
        inicial = self.pasta_jogo() or (str(Path(self.cfg["pasta_jogo"]).parent) if self.cfg.get("pasta_jogo") else "C:\\")
        escolhida = filedialog.askdirectory(title=self.t("dlg_pasta_titulo"), initialdir=inicial,
                                            mustexist=True, parent=self.r)
        if not escolhida:
            return False
        raiz = raiz_do_jogo(escolhida)
        if not raiz:
            messagebox.showerror("TDB Launcher", self.t("dlg_pasta_invalida"), parent=self.r)
            return False
        self.cfg["pasta_jogo"] = raiz; salvar_cfg(self.cfg)
        self._mostrar_pasta()
        self.logk("pasta_log", p=raiz)
        return True

    def _conferir_pasta(self) -> bool:
        """Antes de jogar: exige uma pasta valida (abre o seletor se faltar)."""
        if self.pasta_jogo():
            return True
        messagebox.showinfo("TDB Launcher", self.t("dlg_primeiro"), parent=self.r)
        return self.escolher_pasta()

    def _hide_to_tray(self):
        if self.tray_icon is None:
            try:
                icon = WindowsTrayIcon(self.r, self._restore_from_tray, self._show_tray_menu)
                if not icon.add():
                    self.log("Не удалось создать значок в трее; окно свёрнуто на панель задач.")
                    self.r.iconify()
                    return
                self.tray_icon = icon
            except Exception as error:
                self.log(f"Не удалось создать значок в трее: {error}")
                self.r.iconify()
                return
        self.r.withdraw()

    def _remove_tray_icon(self):
        icon, self.tray_icon = self.tray_icon, None
        if icon is not None:
            try:
                icon.remove()
            except Exception as error:
                self.log(f"Не удалось убрать значок из трея: {error}")

    def _restore_from_tray(self):
        self._remove_tray_icon()
        self.r.deiconify()
        self.r.state("normal")
        self.r.lift()
        self.r.focus_force()

    def _show_tray_menu(self):
        try:
            self.tray_menu.tk_popup(self.r.winfo_pointerx(), self.r.winfo_pointery())
        finally:
            self.tray_menu.grab_release()

    def _exit_from_tray(self):
        if self.modo:
            self._exit_after_game = True
            self.parar()
            return
        self._remove_tray_icon()
        self.r.destroy()

    def _show_after_game(self):
        self._remove_tray_icon()
        if self._exit_after_game:
            self.r.destroy()
            return
        self._restore_from_tray()

    def _wait_online_client(self) -> int:
        """Wait for the client and recover the UI if its game process closed first."""
        proc = self.proc_cliente
        game_missing_since = None
        next_pid_check = time.monotonic() + 2.0
        while proc is not None and proc.poll() is None:
            time.sleep(0.5)
            now = time.monotonic()
            if self.pid_jogo and now >= next_pid_check:
                image = imagem_do_pid(self.pid_jogo)
                if image == "thedaybefore.exe":
                    game_missing_since = None
                elif game_missing_since is None:
                    game_missing_since = now
                elif now - game_missing_since >= 10:
                    self.log("Игровой процесс завершился; закрываю оставшийся клиентский процесс.")
                    if proc.poll() is None:
                        matar(proc.pid)
                    break
                next_pid_check = now + 2.0
        return proc.wait() if proc is not None else 0

    def _iniciar_cliente(self, local: bool):
        self.proc_cliente = subprocess.Popen(self._args_cliente(local), cwd=str(CLIENTE.parent), stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, creationflags=SEM_JANELA, env=self._env())
        threading.Thread(target=self._ler_saida, args=(self.proc_cliente, ""), daemon=True).start()

    def jogar_online(self):
        if not ip_servidor():
            messagebox.showwarning("TDB Online", self.t("dlg_falta_hosttxt"), parent=self.r); return
        if not frida_instalado(self.python):
            comando = f'"{self.python}" -I -m pip install frida frida-tools'
            messagebox.showerror(
                "Frida не найден",
                "Клиенту нужен пакет Frida в выбранном Python.\n\n"
                f"Интерпретатор: {self.python}\n\nУстановите командой:\n{comando}",
                parent=self.r,
            )
            return
        if not self._conferir_pasta():
            return
        self.modo = "online"; self.fila.put(("botoes", True))

        def t():
            self.update_check_done.wait()
            if not self._aplicar_atualizacao():
                return
            if pids_escutando({443}):
                self.logk("aviso_443")
            self.estado("estado_online", ip=ip_servidor())
            self._iniciar_cliente(local=False)
            self.fila.put(("hide_launcher", None))
            codigo = self._wait_online_client()
            if codigo:
                self.fila.put(("aviso", f"Онлайн-клиент завершился с кодом {codigo}. Подробности: {LOG_LAUNCHER}"))
            self.logk("jogo_fechado")
            self._fim()
        self._rodar("jogar online", t)

    def jogar_offline(self):
        if not HOST.exists():
            messagebox.showwarning("TDB Launcher", self.t("dlg_falta_host")); return
        if not self._conferir_pasta():
            return
        self.modo = "offline"; self.fila.put(("botoes", True))

        def t():
            if not self._aplicar_atualizacao():
                return
            self.estado("estado_subindo")
            try:
                if LOG_HOST.exists():
                    os.replace(LOG_HOST, LOG_HOST.with_name(LOG_HOST.name + ".anterior"))
            except OSError:
                pass
            host = HOST_OTIM if HOST_OTIM.exists() else HOST
            self.log("host: %s %s" % (host.parent.name, " ".join(ARGS_HOST_OFFLINE)))
            self.proc_host = subprocess.Popen([python_console(), "-I", "-X", "utf8", str(host)] + ARGS_HOST_OFFLINE, cwd=str(host.parent),
                                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=SEM_JANELA, env=self._env())
            threading.Thread(target=self._ler_saida, args=(self.proc_host, "[host] "), daemon=True).start()
            fim = time.time() + 420
            pronto = False
            while time.time() < fim and not self.parando:
                if self.proc_host.poll() is not None:
                    break
                try:
                    if "[lnat] LISTEN OK" in LOG_HOST.read_text(encoding="utf-8", errors="replace"):
                        pronto = True; break
                except OSError:
                    pass
                time.sleep(2)
            if not pronto:
                if not self.parando:
                    self.logk("host_falhou", f=LOG_HOST)
                self._parar_offline(rapido=True); self._fim(); return
            self.logk("host_pronto")
            self.estado("estado_offline")
            self._iniciar_cliente(local=True)
            self.proc_cliente.wait()
            self.logk("jogo_fechado")
            self._parar_offline(rapido=self.parando)
            self._fim()
        self._rodar("jogar offline", t)

    def _pid_host(self):
        try:
            m = re.findall(r"HOST PID (\d+)", LOG_HOST.read_text(encoding="utf-8", errors="replace"))
            return int(m[-1]) if m else None
        except OSError:
            return None

    def _parar_offline(self, rapido=False):
        self.estado("estado_fechando")
        pid = self._pid_host()
        if pid and imagem_do_pid(pid) == "thedaybefore.exe":
            matar(pid); self.logk("host_fechado", pid=pid)
        if self.proc_host and self.proc_host.poll() is None:
            try:
                self.proc_host.wait(timeout=45 if rapido else 150)   # o runner faz o export final do Firestore ao sair
            except subprocess.TimeoutExpired:
                self.logk("runner_forca")
                matar(self.proc_host.pid)
        # servicos locais (emulador do Firestore, ponte IPv6, terminador TLS) ficam soltos depois do runner: desliga
        for p in pids_escutando({443, 8081, 4400, 4500, 9150}):
            img = imagem_do_pid(p)
            if img in IMAGENS_SERVICO:
                matar(p); self.logk("servico_off", img=img, pid=p)
        self.proc_host = None

    def _encerrar_processos(self, rapido=True):
        """Fecha o jogo e o cliente na hora; no Offline, fecha tambem o host local e os servicos."""
        if self.pid_jogo and imagem_do_pid(self.pid_jogo) == "thedaybefore.exe":
            matar(self.pid_jogo); self.logk("jogo_fechado_pid", pid=self.pid_jogo)
        if self.proc_cliente and self.proc_cliente.poll() is None:
            matar(self.proc_cliente.pid)
        if self.proc_host is not None:
            self._parar_offline(rapido=rapido)

    def _fim(self):
        self.modo = None; self.pid_jogo = None; self.proc_cliente = None; self.parando = False
        self.fila.put(("botoes", False))
        self.estado("estado_pronto")
        self.fila.put(("session_finished", None))

    def parar(self):
        if not self.modo:
            return
        self.parando = True
        self.estado("estado_parando")

        def t():
            # fecha o jogo e o cliente na hora; o fluxo de jogo (jogar_*) percebe e faz o resto (fecha o host no Offline e volta a Pronto)
            if self.pid_jogo and imagem_do_pid(self.pid_jogo) == "thedaybefore.exe":
                matar(self.pid_jogo); self.logk("jogo_fechado_pid", pid=self.pid_jogo)
            if self.proc_cliente and self.proc_cliente.poll() is None:
                matar(self.proc_cliente.pid)
            # vigia: se o fluxo de jogo nao voltar sozinho (travado ou morto), encerra tudo e destrava
            fim = time.time() + 75
            while self.modo and time.time() < fim:
                time.sleep(0.5)
            if self.modo:
                self.logk("forca_tudo")
                self._encerrar_processos(rapido=True)
                self._fim()
        self._rodar("parar", t, limpar=False)

    def gerar_diag(self):
        """Gera um .zip na Area de Trabalho com logs, versoes e o estado do save local; a pessoa so envia o arquivo."""
        def t():
            try:
                arq = diagnostico.gerar(RAIZ, AQUI, self.cfg)
                self.logk("diag_gerado", arq=str(arq))
                self.fila.put(("info", self.t("dlg_diag_ok", arq=str(arq))))
                try:
                    subprocess.Popen(["explorer", "/select,", str(arq)])
                except Exception:
                    pass
            except Exception as e:
                self.erro("err_diag", e)
        self._rodar("gerar diagnostico", t, limpar=False)

    def abrir_logs(self):
        os.startfile(str(CLIENTE.parent))

    def abrir_log_launcher(self):
        gravar_log("")
        os.startfile(str(LOG_LAUNCHER))

    def fechar(self):
        if self.modo:
            self._hide_to_tray()
            return
        self._remove_tray_icon()
        self.r.destroy()


def main():
    raiz = tk.Tk()
    Launcher(raiz)
    if "--teste-janela" in sys.argv:          # abre e fecha sozinho (usado para conferir que a janela monta)
        raiz.after(int(sys.argv[sys.argv.index("--teste-janela") + 1]) if len(sys.argv) > sys.argv.index("--teste-janela") + 1 else 3000, raiz.destroy)
    raiz.mainloop()


if __name__ == "__main__":
    main()
