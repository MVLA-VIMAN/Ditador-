# Ditado flutuante para Windows (Qt)
# Botão redondo sempre por cima dos programas. Clique ou Ctrl+Shift+\ para
# começar e parar. Cada ditado vira um bloco no painel, salvo entre sessões.

import ctypes
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from ctypes import wintypes

import traceback


def _falha(detalhe):
    """Sem console (pythonw): registra o erro num arquivo e mostra um aviso."""
    pasta = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Ditado")
    try:
        os.makedirs(pasta, exist_ok=True)
        with open(os.path.join(pasta, "erro.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n" + detalhe + "\n")
    except OSError:
        pass
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, "O Ditado não conseguiu abrir.\n\nDetalhes em %APPDATA%\\Ditado\\erro.log\n\n"
                                         + detalhe[-600:], "Ditado", 0x10)


try:
    from PySide6.QtCore import QObject, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
    from PySide6.QtGui import (QAction, QColor, QFont, QGuiApplication, QIcon, QLinearGradient,
                               QPainter, QPainterPath, QPen, QPixmap)
    from PySide6.QtWidgets import (QAbstractButton, QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QMenu,
                                   QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QSizeGrip, QSlider, QTextEdit, QVBoxLayout, QWidget)

    import regras
except Exception:
    _falha(traceback.format_exc())
    sys.exit(1)

WIN = sys.platform == "win32"
IDIOMA = "pt-BR"
TAXA = 16000
TRECHO_S = 50
TAM_MIN, TAM_MAX, TAM_PADRAO = 44, 96, 60
PICO_MIN = 1.5  # piso da normalização das barras (evita que ruído baixo encha as barras)
PADRAO_CFG = {"painel_fixo": True, "sensibilidade": 7, "dispositivo": "", "limpar": True,
              "pontuacao": True, "nf": True, "codigos": True, "substituicoes": [],
              "corrigir_prog": False, "nomes": False}
ATALHO_INICIO = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Microsoft", "Windows",
                             "Start Menu", "Programs", "Startup", "Ditado.lnk")
BLOCO = 1024  # amostras por pedaço de áudio (64 ms)
BANDAS = (80, 160, 300, 550, 1000, 1800, 3200, 6000)  # Hz, uma faixa por barra
PAD = 14
PASTA_DADOS = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Ditado")
ARQ_DADOS = os.path.join(PASTA_DADOS, "dados.json")


# ---------------------------------------------------------------------------
# Windows: atalho global, janela em foco e colar automático
# ---------------------------------------------------------------------------
if WIN:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    user32.VkKeyScanW.restype = ctypes.c_short

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def janela_em_foco():
    if not WIN:
        return 0
    h = user32.GetForegroundWindow()
    if not h:
        return 0
    return int(user32.GetAncestor(h, 2) or h)  # GA_ROOT


def enviar_ctrl_v():
    if not WIN:
        return
    VK_CONTROL, VK_SHIFT, VK_MENU, VK_V, UP = 0x11, 0x10, 0x12, 0x56, 0x0002
    seq = [(VK_SHIFT, UP), (VK_MENU, UP), (VK_CONTROL, 0), (VK_V, 0), (VK_V, UP), (VK_CONTROL, UP)]
    arr = (INPUT * len(seq))()
    for i, (vk, fl) in enumerate(seq):
        arr[i].type = 1
        arr[i].u.ki = KEYBDINPUT(vk, 0, fl, 0, 0)
    user32.SendInput(len(seq), arr, ctypes.sizeof(INPUT))


def nao_ativar(widget):
    """O botão não rouba o foco do programa onde você está escrevendo."""
    if not WIN:
        return
    GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x00000080
    hwnd = int(widget.winId())
    get = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
    put = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    put(hwnd, GWL_EXSTYLE, get(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)


class Atalho(QObject):
    """Ctrl+Shift+\\ em qualquer programa (tecla \\ do layout de teclado atual)."""
    disparou = Signal()
    falhou = Signal(str)

    def iniciar(self):
        if WIN:
            threading.Thread(target=self._laco, daemon=True).start()

    def _laco(self):
        MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT, WM_HOTKEY = 0x2, 0x4, 0x4000, 0x0312
        r = user32.VkKeyScanW(ord("\\"))
        vk = r & 0xFF if r != -1 else 0xDC
        if not user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, vk):
            self.falhou.emit("O atalho Ctrl+Shift+\\ já está em uso por outro programa.")
            return
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY:
                self.disparou.emit()


def microfones():
    """Entradas de áudio como [(indice, nome)]. Prefere o WASAPI: os nomes saem completos e
    iguais aos do Windows (o MME corta em 31 letras e acaba com "Mic (Realtek(")."""
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        apis = sd.query_hostapis()

        def da_api(teste):
            vistos, saida = set(), []
            for i, d in enumerate(devs):
                if d["max_input_channels"] > 0 and teste(i, d) and d["name"] not in vistos:
                    vistos.add(d["name"])
                    saida.append((i, d["name"]))
            return saida

        wasapi = da_api(lambda i, d: "WASAPI" in apis[d["hostapi"]]["name"])
        if wasapi:
            return wasapi
        padrao = sd.default.device[0]
        api = devs[padrao]["hostapi"] if isinstance(padrao, int) and 0 <= padrao < len(devs) else None
        return da_api(lambda i, d: api is None or d["hostapi"] == api)
    except Exception:
        return []


def abrir_entrada(dispositivo, callback):
    """Abre e inicia a captura em 16 kHz mono. No WASAPI pede ao Windows para converter a taxa."""
    import sounddevice as sd
    extras = []
    try:
        idx = dispositivo if dispositivo is not None else sd.default.device[0]
        if "WASAPI" in sd.query_hostapis(sd.query_devices(idx)["hostapi"])["name"]:
            extras.append(sd.WasapiSettings(auto_convert=True))
    except Exception:
        pass
    extras.append(None)
    erro = None
    for extra in extras:
        try:
            fluxo = sd.InputStream(samplerate=TAXA, channels=1, dtype="int16", blocksize=BLOCO,
                                   device=dispositivo, callback=callback, extra_settings=extra)
            fluxo.start()
            return fluxo
        except Exception as e:
            erro = e
    raise erro


def exe_ditado():
    return os.path.join(os.path.dirname(regras.PASTA), "Ditado.exe")


def definir_inicio(ligar):
    """Cria ou remove o atalho na pasta Iniciar do Windows."""
    if not WIN:
        return False
    if not ligar:
        try:
            os.remove(ATALHO_INICIO)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return not os.path.exists(ATALHO_INICIO)
    exe = exe_ditado()
    if not os.path.exists(exe):
        return False
    q = lambda x: x.replace("'", "''")
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');$s.TargetPath='%s';"
          "$s.WorkingDirectory='%s';$s.Save()") % (q(ATALHO_INICIO), q(exe), q(os.path.dirname(exe)))
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       creationflags=0x08000000, timeout=20, capture_output=True)
    except Exception:
        return False
    return os.path.exists(ATALHO_INICIO)


# ---------------------------------------------------------------------------
# Dados salvos
# ---------------------------------------------------------------------------
def carregar_dados():
    try:
        with open(ARQ_DADOS, encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, dict):
                return d
    except (OSError, ValueError):
        pass
    return {}


def salvar_dados(d):
    try:
        os.makedirs(PASTA_DADOS, exist_ok=True)
        tmp = ARQ_DADOS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, ARQ_DADOS)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Desenhos
# ---------------------------------------------------------------------------
def desenhar_microfone(p, cx, cy, tam, alfa=1.0):
    p.save()
    esc = tam / 24.0
    p.translate(cx - tam / 2, cy - tam / 2)
    p.scale(esc, esc)
    cor = QColor(255, 255, 255, int(255 * alfa))
    p.setPen(Qt.NoPen)
    p.setBrush(cor)
    p.drawRoundedRect(QRectF(9, 2.5, 6, 11.5), 3, 3)
    pen = QPen(cor, 1.8, Qt.SolidLine, Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    arco = QPainterPath(QPointF(5.5, 11))
    arco.arcTo(QRectF(5.5, 4.5, 13, 13), 180, 180)
    p.drawPath(arco)
    p.drawLine(QPointF(12, 17.5), QPointF(12, 21))
    p.restore()


def icone_app():
    pm = QPixmap(256, 256)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    g = QLinearGradient(0, 16, 0, 240)
    g.setColorAt(0, QColor("#545458"))
    g.setColorAt(1, QColor("#2c2c2e"))
    p.setBrush(g)
    p.setPen(QPen(QColor(255, 255, 255, 40), 4))
    p.drawEllipse(QRectF(16, 16, 224, 224))
    desenhar_microfone(p, 128, 128, 112)
    p.end()
    return QIcon(pm)


def icone_linha(nome, cor="#aeaeb2", tam=14):
    pm = QPixmap(tam * 3, tam * 3)
    pm.setDevicePixelRatio(3)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(tam / 14, tam / 14)
    p.setPen(QPen(QColor(cor), 1.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    if nome == "mais":
        p.drawLine(QPointF(7, 2.5), QPointF(7, 11.5))
        p.drawLine(QPointF(2.5, 7), QPointF(11.5, 7))
    elif nome == "menos":
        p.drawLine(QPointF(2.5, 7), QPointF(11.5, 7))
    elif nome == "lixeira":
        path = QPainterPath(QPointF(2.5, 4))
        path.lineTo(11.5, 4)
        path.moveTo(5.5, 4)
        path.lineTo(5.5, 2.5)
        path.lineTo(8.5, 2.5)
        path.lineTo(8.5, 4)
        path.moveTo(4, 4)
        path.lineTo(4.6, 11.5)
        path.lineTo(9.4, 11.5)
        path.lineTo(10, 4)
        p.drawPath(path)
    elif nome == "engrenagem":
        p.drawEllipse(QPointF(7, 7), 2.2, 2.2)
        p.drawEllipse(QPointF(7, 7), 4.2, 4.2)
        for k in range(8):
            a = math.radians(k * 45)
            p.drawLine(QPointF(7 + 4.2 * math.cos(a), 7 + 4.2 * math.sin(a)),
                       QPointF(7 + 6.2 * math.cos(a), 7 + 6.2 * math.sin(a)))
    p.end()
    return QIcon(pm)


# ---------------------------------------------------------------------------
# Botão flutuante
# ---------------------------------------------------------------------------
class Botao(QWidget):
    clicado = Signal()
    fechar = Signal()
    historico = Signal()
    menu_pedido = Signal(QPoint)
    mudou = Signal()  # tamanho ou posição

    def __init__(self, tam):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setMouseTracking(True)
        self.tam = max(TAM_MIN, min(TAM_MAX, int(tam)))
        self.estado = "parado"
        self.hover = False
        self.controles = False
        self.niveis = [0.0] * 7
        self.alvo = [0.0] * 7
        self.giro = 0
        self.fase = 0.0
        self._acao = None
        self.setFixedSize(self.tam + 2 * PAD, self.tam + 2 * PAD)
        self.t_hover = QTimer(self, singleShot=True, interval=1000, timeout=self._mostrar_controles)
        self.t_anim = QTimer(self, interval=40, timeout=self._animar)

    # geometria
    def circulo(self):
        return QRectF(PAD, PAD, self.tam, self.tam)

    def centro_fechar(self):
        return QPointF(PAD + self.tam - 3, PAD + 3)

    def centro_redim(self):
        return QPointF(PAD + self.tam - 3, PAD + self.tam - 3)

    def centro_hist(self):
        return QPointF(PAD + 3, PAD + self.tam - 3)

    def _no_badge(self, pos, c):
        return (pos.x() - c.x()) ** 2 + (pos.y() - c.y()) ** 2 <= 12 ** 2

    def definir_estado(self, estado):
        self.estado = estado
        if estado == "gravando":
            self.niveis = [0.0] * 7
            self.alvo = [0.0] * 7
            self.controles = False
        if estado in ("gravando", "processando"):
            self.t_anim.start()
        else:
            self.t_anim.stop()
        self.update()

    def definir_bandas(self, bandas):
        self.alvo = list(bandas)

    def _animar(self):
        self.giro = (self.giro + 12) % 360
        self.fase += 0.12
        # sobe rápido e desce devagar, como um medidor de voz
        for i in range(len(self.niveis)):
            a, n = self.alvo[i], self.niveis[i]
            self.niveis[i] = n + (a - n) * (0.6 if a > n else 0.2)
        self.update()

    def _mostrar_controles(self):
        if self.hover:
            self.controles = True
            self.update()

    # pintura
    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.circulo()
        c = r.center()
        s = self.tam

        if self.estado == "gravando":
            halo = 0.18 + 0.10 * (0.5 + 0.5 * math.sin(self.fase * 2))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 69, 58, int(255 * halo)))
            p.drawEllipse(r.adjusted(-8, -8, 8, 8))

        for i in range(6, 0, -1):  # sombra suave
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 10))
            p.drawEllipse(r.adjusted(-i * 0.6, -i * 0.6 + 3, i * 0.6, i * 0.6 + 3))

        g = QLinearGradient(r.topLeft(), r.bottomLeft())
        if self.estado == "gravando":
            g.setColorAt(0, QColor("#ff5a4f"))
            g.setColorAt(1, QColor("#e0352b"))
        elif self.hover:
            g.setColorAt(0, QColor("#58585c"))
            g.setColorAt(1, QColor("#333336"))
        else:
            g.setColorAt(0, QColor("#48484a"))
            g.setColorAt(1, QColor("#2c2c2e"))
        p.setBrush(g)
        p.setPen(Qt.NoPen)
        p.drawEllipse(r)
        brilho = QPainterPath()
        brilho.arcMoveTo(r.adjusted(1, 1, -1, -1), 30)
        brilho.arcTo(r.adjusted(1, 1, -1, -1), 30, 120)
        p.setPen(QPen(QColor(255, 255, 255, 50), 1))
        p.setBrush(Qt.NoBrush)
        p.drawPath(brilho)

        if self.estado == "gravando":
            larg = s * 0.05
            esp = s * 0.085
            x0 = c.x() - 3 * esp
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("white"))
            for i in range(7):
                v = 0.14 + 0.86 * max(0.0, min(1.0, self.niveis[i]))
                h = s * 0.44 * v
                p.drawRoundedRect(QRectF(x0 + i * esp - larg / 2, c.y() - h / 2, larg, h), larg / 2, larg / 2)
        else:
            desenhar_microfone(p, c.x(), c.y(), s * 0.44, 0.55 if self.estado == "processando" else 1.0)

        if self.estado == "processando":
            p.setPen(QPen(QColor(0, 0, 0, 40), 3))
            p.drawEllipse(r.adjusted(-5, -5, 5, 5))
            p.setPen(QPen(QColor("#ff9f0a"), 3, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(r.adjusted(-5, -5, 5, 5), int(-self.giro * 16), 90 * 16)

        if self.controles and self.estado != "gravando":
            for centro, tipo in ((self.centro_fechar(), "x"), (self.centro_redim(), "r"), (self.centro_hist(), "h")):
                p.setPen(QPen(QColor(255, 255, 255, 220), 1.5))
                p.setBrush(QColor("#1c1c1e"))
                p.drawEllipse(centro, 10, 10)
                p.setPen(QPen(QColor("white"), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                x, y = centro.x(), centro.y()
                if tipo == "x":
                    p.drawLine(QPointF(x - 3.2, y - 3.2), QPointF(x + 3.2, y + 3.2))
                    p.drawLine(QPointF(x + 3.2, y - 3.2), QPointF(x - 3.2, y + 3.2))
                elif tipo == "h":
                    for dy in (-3.2, 0, 3.2):
                        p.drawLine(QPointF(x - 3.5, y + dy), QPointF(x + 3.5, y + dy))
                else:
                    p.drawLine(QPointF(x - 3.5, y + 3.5), QPointF(x + 3.5, y - 3.5))
                    p.drawPolyline([QPointF(x + 0.5, y - 3.5), QPointF(x + 3.5, y - 3.5), QPointF(x + 3.5, y - 0.5)])
                    p.drawPolyline([QPointF(x - 0.5, y + 3.5), QPointF(x - 3.5, y + 3.5), QPointF(x - 3.5, y + 0.5)])
        p.end()

    # mouse
    def enterEvent(self, e):
        self.hover = True
        self.t_hover.start()
        self.update()

    def leaveEvent(self, e):
        if self._acao == "redim":
            return
        self.hover = False
        self.controles = False
        self.t_hover.stop()
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            self.menu_pedido.emit(e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        pos = e.position()
        self._ini = e.globalPosition().toPoint()
        self._pos_janela = self.pos()
        self._tam_ini = self.tam
        if self.controles and self._no_badge(pos, self.centro_fechar()):
            self._acao = "fechar"
        elif self.controles and self._no_badge(pos, self.centro_redim()):
            self._acao = "redim"
        elif self.controles and self._no_badge(pos, self.centro_hist()):
            self._acao = "historico"
        else:
            self._acao = "clique"

    def mouseMoveEvent(self, e):
        if not (e.buttons() & Qt.LeftButton):
            on = self.controles and (self._no_badge(e.position(), self.centro_fechar())
                                     or self._no_badge(e.position(), self.centro_redim())
                                     or self._no_badge(e.position(), self.centro_hist()))
            self.setCursor(Qt.PointingHandCursor if on else Qt.ArrowCursor)
            return
        d = e.globalPosition().toPoint() - self._ini
        if self._acao == "redim":
            novo = max(TAM_MIN, min(TAM_MAX, self._tam_ini + max(d.x(), d.y())))
            if novo != self.tam:
                self.tam = novo
                self.setFixedSize(novo + 2 * PAD, novo + 2 * PAD)
                self.update()
        elif self._acao in ("clique", "arrastar"):
            if self._acao == "arrastar" or abs(d.x()) + abs(d.y()) > 4:
                self._acao = "arrastar"
                self.move(self._pos_janela + d)

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        acao, self._acao = self._acao, None
        if acao == "fechar" and self._no_badge(e.position(), self.centro_fechar()):
            self.fechar.emit()
        elif acao == "historico":
            if self._no_badge(e.position(), self.centro_hist()):
                self.historico.emit()
        elif acao == "clique":
            self.controles = False
            self.t_hover.stop()
            self.clicado.emit()
        elif acao in ("arrastar", "redim"):
            self.mudou.emit()
            if acao == "redim" and not self.rect().contains(e.position().toPoint()):
                self.leaveEvent(None)


# ---------------------------------------------------------------------------
# Painel
# ---------------------------------------------------------------------------
ESTILO = """
QWidget { color: #f5f5f7; font-family: 'Segoe UI', 'Inter', sans-serif; font-size: 13px; }
QLabel { background: transparent; }
QLabel#titulo { font-size: 14px; font-weight: 600; }
QLabel#contagem { font-size: 12px; font-weight: 600; color: #c7c7cc; background: #3a3a3c; border-radius: 9px; padding: 1px 8px; }
QLabel#mudo { color: #aeaeb2; font-size: 12px; }
QLabel#ajuste { color: #8e8e93; font-size: 11px; }
QLabel#status { color: #ffd60a; font-size: 12px; }
QLabel#vivo { color: #ff8a80; font-size: 12px; font-weight: 600; }
QLabel#chipOk { color: #7ee2a0; background: rgba(48,209,88,0.14); border-radius: 10px; padding: 3px 9px; font-size: 12px; }
QLabel#chipErr { color: #ff9f94; background: rgba(255,69,58,0.14); border-radius: 10px; padding: 3px 9px; font-size: 12px; }
QLabel#chipSug { color: #8ec5ff; background: rgba(10,132,255,0.16); border-radius: 10px; padding: 3px 9px; font-size: 12px; }
QLabel#chipSug:hover { background: rgba(10,132,255,0.30); }
QLabel#chipSugFraca { color: #b8b8be; background: rgba(255,255,255,0.07); border-radius: 10px; padding: 3px 9px; font-size: 12px; }
QLabel#chipSugFraca:hover { background: rgba(255,255,255,0.14); }
QLabel#chipOk:hover { background: rgba(48,209,88,0.24); }
QPushButton#fantasma { background: #2c2c2e; border: 1px solid rgba(255,255,255,0.10); border-radius: 8px; padding: 5px 10px; font-size: 12px; font-weight: 600; }
QPushButton#fantasma:hover { background: #3a3a3c; }
QPushButton#pequeno { background: #3a3a3c; border: 0; border-radius: 7px; padding: 4px 10px; font-size: 12px; font-weight: 600; }
QPushButton#pequeno:hover { background: #48484a; }
QPushButton#icone { background: transparent; border: 0; border-radius: 7px; min-width: 28px; max-width: 28px; min-height: 28px; max-height: 28px; }
QPushButton#icone:hover { background: #3a3a3c; }
QPushButton#perigo { background: transparent; border: 0; color: #ff8a80; font-size: 12px; font-weight: 600; padding: 4px 0; }
QFrame#bloco { background: #2c2c2e; border-radius: 12px; }
QFrame#blocoAlvo { background: #2c2c2e; border: 1px solid rgba(255,69,58,0.55); border-radius: 12px; }
QFrame#cartaoVivo { background: #2a1d1c; border: 1px solid rgba(255,69,58,0.45); border-radius: 12px; }
QFrame#cartaoProc { background: #2c2618; border: 1px solid rgba(255,159,10,0.45); border-radius: 12px; }
QFrame#linha { background: rgba(255,255,255,0.08); max-height: 1px; min-height: 1px; }
QTextEdit { background: transparent; border: 0; padding: 0; font-size: 13px; selection-background-color: #0a84ff; }
QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: 0; }
QScrollBar:vertical { background: rgba(255,255,255,0.05); width: 12px; margin: 4px 2px 4px 0; border-radius: 6px; }
QScrollBar::handle:vertical { background: #636366; border-radius: 5px; min-height: 40px; margin: 0 1px; }
QScrollBar::handle:vertical:hover { background: #8e8e93; }
QScrollBar::handle:vertical:pressed { background: #aeaeb2; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QLineEdit#busca { background: #2c2c2e; border: 1px solid rgba(255,255,255,0.10); border-radius: 8px; padding: 6px 10px; selection-background-color: #0a84ff; }
QLineEdit#busca:focus { border: 1px solid #0a84ff; }
QLabel#vivoTxt { color: #f2f2f7; font-size: 13px; }
QLabel#secao { color: #8e8e93; font-size: 11px; font-weight: 600; margin-top: 8px; }
QLabel#detalhe { color: #8e8e93; font-size: 11px; }
QSlider::groove:horizontal { height: 4px; background: #48484a; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #0a84ff; border-radius: 2px; }
QSlider::handle:horizontal { background: white; width: 16px; height: 16px; margin: -6px 0; border-radius: 8px; }
QComboBox { background: #2c2c2e; border: 1px solid rgba(255,255,255,0.10); border-radius: 8px; padding: 6px 10px; }
QComboBox::drop-down { border: 0; width: 22px; }
QComboBox QAbstractItemView { background: #2c2c2e; border: 1px solid #3a3a3c; selection-background-color: #0a84ff; outline: 0; }
QPlainTextEdit { background: #2c2c2e; border: 1px solid rgba(255,255,255,0.10); border-radius: 8px; padding: 6px 8px; selection-background-color: #0a84ff; }
QMenu { background: #2c2c2e; border: 1px solid #3a3a3c; padding: 4px; }
QMenu::item { padding: 6px 18px; border-radius: 6px; }
QMenu::item:selected { background: #0a84ff; }
"""


def rotulo_bloco(d):
    data, hora = d.get("data"), d.get("hora", "")
    ontem = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    if not data or data == time.strftime("%Y-%m-%d"):
        quando = hora
    elif data == ontem:
        quando = f"ontem {hora}"
    else:
        quando = f"{data[8:10]}/{data[5:7]} {hora}"
    return f"Bloco {d['n']} · {quando}"


class Chave(QAbstractButton):
    def __init__(self, ligado):
        super().__init__()
        self.setCheckable(True)
        self.setChecked(ligado)
        self.setFixedSize(30, 18)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#30d158" if self.isChecked() else "#48484a"))
        p.drawRoundedRect(QRectF(0, 0, 30, 18), 9, 9)
        p.setBrush(QColor("white"))
        p.drawEllipse(QRectF(14 if self.isChecked() else 2, 2, 14, 14))
        p.end()


class ChipCopiavel(QLabel):
    def __init__(self, texto, ok, copia, ao_copiar):
        super().__init__(texto)
        self.setObjectName("chipOk" if ok else "chipErr")
        self.setWordWrap(True)
        self.copia = copia
        self.ao_copiar = ao_copiar
        if copia:
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip("Clique para copiar")

    def mousePressEvent(self, e):
        if self.copia:
            self.ao_copiar(self.copia, "Programa copiado")


class ChipAcao(QLabel):
    def __init__(self, texto, acao, nome_objeto, dica):
        super().__init__(texto)
        self.setObjectName(nome_objeto)
        self.setWordWrap(True)
        self.acao = acao
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(dica)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.acao()


class TextoAuto(QTextEdit):
    def __init__(self, texto):
        super().__init__()
        self.setAcceptRichText(False)
        self.setPlainText(texto)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextEdit.WidgetWidth)
        self.document().setDocumentMargin(0)
        self.document().contentsChanged.connect(self.ajustar)

    def ajustar(self):
        self.document().setTextWidth(self.viewport().width())
        self.setFixedHeight(int(self.document().size().height()) + 4)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.ajustar()


class Bloco(QFrame):
    def __init__(self, painel, dados):
        super().__init__()
        self.painel = painel
        self.dados = dados
        self.setObjectName("bloco")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 10, 12)
        lay.setSpacing(6)

        topo = QHBoxLayout()
        topo.setSpacing(4)
        self.passa = True
        self.rotulo = QLabel(rotulo_bloco(dados))
        self.rotulo.setObjectName("mudo")
        topo.addWidget(self.rotulo)
        topo.addStretch(1)
        b_mais = QPushButton(objectName="icone", icon=icone_linha("mais"), toolTip="Continuar ditando neste bloco")
        b_mais.setCursor(Qt.PointingHandCursor)
        b_mais.clicked.connect(lambda: painel.app.continuar_bloco(self.dados["id"]))
        self.b_copiar = QPushButton("Copiar", objectName="pequeno")
        self.b_copiar.setCursor(Qt.PointingHandCursor)
        self.b_copiar.clicked.connect(self.copiar)
        b_lixo = QPushButton(objectName="icone", icon=icone_linha("lixeira"), toolTip="Apagar este bloco")
        b_lixo.setCursor(Qt.PointingHandCursor)
        b_lixo.clicked.connect(lambda: painel.app.apagar_bloco(self.dados["id"]))
        for b in (b_mais, self.b_copiar, b_lixo):
            topo.addWidget(b)
        lay.addLayout(topo)

        self.texto = TextoAuto(dados["texto"])
        self.texto.textChanged.connect(self._editado)
        lay.addWidget(self.texto)

        self.area_chips = QVBoxLayout()
        self.area_chips.setSpacing(4)
        lay.addLayout(self.area_chips)
        self.l_ajuste = QLabel(objectName="ajuste")
        self.l_ajuste.setWordWrap(True)
        lay.addWidget(self.l_ajuste)
        self.t_prog = QTimer(self, singleShot=True, interval=400, timeout=self.atualizar_programas)
        self.atualizar_programas()
        self.atualizar_ajustes()

    def marcar_alvo(self, alvo):
        self.setObjectName("blocoAlvo" if alvo else "bloco")
        self.style().unpolish(self)
        self.style().polish(self)

    def _editado(self):
        self.dados["texto"] = self.texto.toPlainText()
        self.t_prog.start()
        self.painel.app.agendar_salvar()

    def definir_texto(self, t):
        self.texto.blockSignals(True)
        self.texto.setPlainText(t)
        self.texto.blockSignals(False)
        self.texto.ajustar()
        self.atualizar_programas()
        self.atualizar_ajustes()

    def atualizar_ajustes(self):
        aj = self.dados.get("ajustes") or []
        self.l_ajuste.setText("Ajustado: " + " · ".join(aj[-6:]) if aj else "")
        self.l_ajuste.setVisible(bool(aj))

    def atualizar_programas(self):
        while self.area_chips.count():
            w = self.area_chips.takeAt(0).widget()
            if w:
                w.deleteLater()
        texto = self.dados["texto"]
        for m in regras.mencoes_programas(texto):
            if m["tipo"] == "valido":
                if m["status"] == "unico":
                    r = m["resultados"][0]
                    self.area_chips.addWidget(ChipCopiavel(r, True, r, self.painel.app.copiar_texto))
                    if not texto[m["fim"]:].startswith(" - "):
                        self.area_chips.addWidget(ChipAcao(
                            "Escrever o nome no texto", lambda m=m, r=r: self.trocar(m, r), "chipSug",
                            "Troca o código pelo código + nome oficial"))
                elif m["status"] == "multiplo":
                    for r in m["resultados"]:
                        self.area_chips.addWidget(ChipCopiavel(r, True, r, self.painel.app.copiar_texto))
                else:
                    self.area_chips.addWidget(ChipCopiavel(f'{m["bruto"]} não localizado no catálogo', False, None, None))
                    self._sugestoes(m, "Será que foi:")
            else:
                self._sugestoes(m, f'Ouvi "{m["bruto"]}" — será que foi:')
        if not regras.CATALOGO:
            aviso = QLabel("Catálogo programas.txt não encontrado na pasta do app.", objectName="ajuste")
            self.area_chips.addWidget(aviso)

    def _sugestoes(self, m, titulo):
        if not m["sugestoes"]:
            return
        self.area_chips.addWidget(QLabel(titulo, objectName="ajuste"))
        for s in m["sugestoes"]:
            nome = f'{s["code"]} - {s["desc"]}'
            self.area_chips.addWidget(ChipAcao(
                nome, lambda m=m, s=s: self.trocar(m, s["code"] + " - " + s["desc"] if self.painel.app.cfg("nomes") else s["code"]),
                "chipSug" if s["exato"] else "chipSugFraca", "Clique para trocar no texto"))

    def trocar(self, m, novo):
        t = self.dados["texto"]
        ini, fim = m["ini"], m["fim"]
        if t[ini:fim] != m["bruto"]:
            ini = t.find(m["bruto"])
            if ini < 0:
                return
            fim = ini + len(m["bruto"])
        self.dados["texto"] = t[:ini] + novo + t[fim:]
        aj = self.dados.setdefault("ajustes", [])
        aj.append(f'"{m["bruto"]}" → "{novo.split(" - ")[0]}"')
        self.definir_texto(self.dados["texto"])
        self.painel.app.agendar_salvar()

    def copiar(self):
        self.painel.app.copiar_texto(self.texto.toPlainText().strip(), "Bloco copiado")
        self.b_copiar.setText("Copiado")
        QTimer.singleShot(1200, lambda: self.b_copiar.setText("Copiar"))


class Painel(QWidget):
    def __init__(self, app, largura, altura):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.app = app
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setStyleSheet(ESTILO)
        self.setMinimumSize(320, 300)
        self.resize(largura, altura)
        self.blocos = {}
        self.msg_vazio = "Clique no botão ou aperte Ctrl+Shift+\\ e fale.\nCada ditado vira um bloco aqui."

        raiz = QVBoxLayout(self)
        raiz.setContentsMargins(1, 1, 1, 1)
        raiz.setSpacing(0)

        self.topo = QWidget()
        t = QHBoxLayout(self.topo)
        t.setContentsMargins(18, 12, 10, 10)
        t.setSpacing(8)
        t.addWidget(QLabel("Transcrições", objectName="titulo"))
        self.l_contagem = QLabel("0", objectName="contagem")
        t.addWidget(self.l_contagem)
        t.addStretch(1)
        self.b_tudo = QPushButton("Copiar tudo", objectName="fantasma")
        self.b_tudo.setCursor(Qt.PointingHandCursor)
        self.b_tudo.clicked.connect(self.app.copiar_tudo)
        t.addWidget(self.b_tudo)
        b_cfg = QPushButton(objectName="icone", icon=icone_linha("engrenagem"), toolTip="Configurações")
        b_cfg.setCursor(Qt.PointingHandCursor)
        b_cfg.clicked.connect(self.app.abrir_config)
        t.addWidget(b_cfg)
        b_rec = QPushButton(objectName="icone", icon=icone_linha("menos"), toolTip="Recolher painel")
        b_rec.setCursor(Qt.PointingHandCursor)
        b_rec.clicked.connect(self.hide)
        t.addWidget(b_rec)
        raiz.addWidget(self.topo)
        raiz.addWidget(QFrame(objectName="linha"))

        self.busca = QLineEdit(objectName="busca", placeholderText="Buscar no histórico", clearButtonEnabled=True)
        self.busca.textChanged.connect(self.filtrar)
        caixa = QHBoxLayout()
        caixa.setContentsMargins(12, 10, 12, 0)
        caixa.addWidget(self.busca)
        raiz.addLayout(caixa)

        self.l_status = QLabel(objectName="status")
        self.l_status.setWordWrap(True)
        self.l_status.setContentsMargins(18, 8, 18, 0)
        self.l_status.hide()
        raiz.addWidget(self.l_status)

        self.rolagem = QScrollArea()
        self.rolagem.setWidgetResizable(True)
        self.rolagem.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rolagem.verticalScrollBar().setSingleStep(30)
        conteudo = QWidget()
        self.lista = QVBoxLayout(conteudo)
        self.lista.setContentsMargins(12, 12, 12, 12)
        self.lista.setSpacing(10)

        self.cartao = QFrame(objectName="cartaoVivo")
        c = QVBoxLayout(self.cartao)
        c.setContentsMargins(14, 10, 14, 10)
        self.l_vivo = QLabel(objectName="vivo")
        c.addWidget(self.l_vivo)
        self.l_vivo_txt = QLabel(objectName="vivoTxt")
        self.l_vivo_txt.setWordWrap(True)
        self.l_vivo_txt.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.l_vivo_txt.hide()
        c.addWidget(self.l_vivo_txt)
        self.cartao.hide()
        self.lista.addWidget(self.cartao)

        self.vazio = QLabel(self.msg_vazio, objectName="mudo")
        self.vazio.setAlignment(Qt.AlignCenter)
        self.vazio.setContentsMargins(0, 40, 0, 40)
        self.lista.addWidget(self.vazio)
        self.lista.addStretch(1)
        self.rolagem.setWidget(conteudo)
        raiz.addWidget(self.rolagem, 1)

        raiz.addWidget(QFrame(objectName="linha"))
        rodape = QHBoxLayout()
        rodape.setContentsMargins(18, 8, 4, 4)
        self.b_limpar = QPushButton("Limpar tudo", objectName="perigo")
        self.b_limpar.setCursor(Qt.PointingHandCursor)
        self.b_limpar.clicked.connect(self._limpar_tudo)
        rodape.addWidget(self.b_limpar)
        rodape.addStretch(1)
        rotulo = QLabel("Colar automático", objectName="mudo")
        rodape.addWidget(rotulo)
        self.chave = Chave(app.dados.get("colar", True))
        self.chave.toggled.connect(app.mudar_colar)
        rodape.addWidget(self.chave)
        grip = QSizeGrip(self)
        grip.setFixedSize(16, 16)
        rodape.addWidget(grip, 0, Qt.AlignBottom | Qt.AlignRight)
        raiz.addLayout(rodape)
        self._confirmar = False

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        p.setBrush(QColor("#1c1c1e"))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14, 14)
        p.end()

    # arrastar pelo topo
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and e.position().y() < self.topo.height():
            self._arr = e.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, e):
        if getattr(self, "_arr", None) is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._arr)

    def mouseReleaseEvent(self, e):
        self._arr = None

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.app.agendar_salvar()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.app.fixo = False

    def _limpar_tudo(self):
        if not self.blocos:
            return
        if not self._confirmar:
            self._confirmar = True
            self.b_limpar.setText("Clique de novo para apagar tudo")
            QTimer.singleShot(3000, self._cancelar_limpar)
            return
        self._cancelar_limpar()
        self.app.limpar_tudo()

    def _cancelar_limpar(self):
        self._confirmar = False
        self.b_limpar.setText("Limpar tudo")

    def status(self, texto):
        self.l_status.setText(texto)
        self.l_status.setVisible(bool(texto))

    def vivo(self, texto, tipo):
        if not texto:
            self.cartao.hide()
            self.l_vivo_txt.hide()
            self.l_vivo_txt.setText("")
            return
        self.cartao.setObjectName("cartaoProc" if tipo == "proc" else "cartaoVivo")
        self.cartao.style().unpolish(self.cartao)
        self.cartao.style().polish(self.cartao)
        self.l_vivo.setStyleSheet("color: #ffcc66;" if tipo == "proc" else "")
        self.l_vivo.setText(texto)
        self.cartao.show()

    def vivo_texto(self, texto):
        self.l_vivo_txt.setText(texto)
        self.l_vivo_txt.setVisible(bool(texto))

    def adicionar(self, dados):
        b = Bloco(self, dados)
        self.blocos[dados["id"]] = b
        self.lista.insertWidget(1, b)  # o mais novo no topo, abaixo do cartão ao vivo
        self.filtrar()
        return b

    def remover(self, id_):
        b = self.blocos.pop(id_, None)
        if b:
            b.deleteLater()
        self._contar()

    def filtrar(self):
        q = regras.norm(self.busca.text().strip())
        for b in self.blocos.values():
            b.passa = (not q) or q in regras.norm(b.dados["texto"]) or q in regras.norm(b.rotulo.text())
            b.setVisible(b.passa)
        self._contar()
        self.rolagem.verticalScrollBar().setValue(0)

    def _contar(self):
        total = len(self.blocos)
        filtrando = bool(self.busca.text().strip())
        vis = sum(1 for b in self.blocos.values() if b.passa)
        self.l_contagem.setText(f"{vis}/{total}" if filtrando else str(total))
        self.vazio.setText("Nada encontrado para essa busca." if total and filtrando and not vis else self.msg_vazio)
        self.vazio.setVisible(total == 0 or (filtrando and vis == 0))

    def posicionar(self, botao):
        tela = (botao.screen() or QGuiApplication.primaryScreen()).availableGeometry()
        bg = botao.frameGeometry()
        w, h = self.width(), self.height()
        x = bg.left() - w + PAD - 4 if bg.left() - w >= tela.left() else bg.right() - PAD + 4
        y = min(max(tela.top(), bg.top() + PAD), tela.bottom() - h)
        self.move(max(tela.left(), min(x, tela.right() - w)), y)


class Medidor(QWidget):
    """Nível do microfone em dB, com a linha laranja do corte de sensibilidade."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(30)
        self.nivel = 0.0
        self.pico = 0.0
        self.limiar = 0.01

    @staticmethod
    def _pos(v):
        if v <= 1e-5:
            return 0.0
        return max(0.0, min(1.0, (20 * math.log10(v) + 60) / 60))

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#2c2c2e"))
        p.drawRoundedRect(QRectF(0, 8, w, 14), 7, 7)
        x = self._pos(self.nivel) * w
        if x > 1:
            p.setBrush(QColor("#30d158") if self.nivel >= self.limiar else QColor("#636366"))
            p.drawRoundedRect(QRectF(0, 8, x, 14), 7, 7)
        xp = self._pos(self.pico) * w
        if xp > 2:
            p.setPen(QPen(QColor(255, 255, 255, 200), 2))
            p.drawLine(QPointF(xp, 9), QPointF(xp, 21))
        xl = self._pos(self.limiar) * w
        p.setPen(QPen(QColor("#ff9f0a"), 2))
        p.drawLine(QPointF(xl, 3), QPointF(xl, 27))
        p.end()


FRASE_TESTE = "Hoje eu vou verificar a nota fiscal do cliente"


class SinalComparar(QObject):
    texto = Signal(int, str)


class Configuracoes(QWidget):
    def __init__(self, app):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.app = app
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setStyleSheet(ESTILO)
        self.resize(420, 660)
        self.teste = None
        self._rms = 0.0
        self.timer = QTimer(self, interval=50, timeout=self._tique_teste)

        raiz = QVBoxLayout(self)
        raiz.setContentsMargins(1, 1, 1, 1)
        raiz.setSpacing(0)
        self.topo = QWidget()
        t = QHBoxLayout(self.topo)
        t.setContentsMargins(18, 12, 10, 10)
        t.addWidget(QLabel("Configurações", objectName="titulo"))
        t.addStretch(1)
        fechar = QPushButton("×", objectName="icone")
        fechar.setStyleSheet("font-size: 18px;")
        fechar.setCursor(Qt.PointingHandCursor)
        fechar.clicked.connect(self.close)
        t.addWidget(fechar)
        raiz.addWidget(self.topo)
        raiz.addWidget(QFrame(objectName="linha"))

        rol = QScrollArea()
        rol.setWidgetResizable(True)
        rol.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        cont = QWidget()
        L = QVBoxLayout(cont)
        L.setContentsMargins(18, 8, 18, 16)
        L.setSpacing(10)
        rol.setWidget(cont)
        raiz.addWidget(rol, 1)

        L.addWidget(QLabel("PAINEL", objectName="secao"))
        lay, _ = self._interruptor("Manter o painel aberto ao clicar em outro programa", app.cfg("painel_fixo"),
                                   lambda v: app.definir_cfg("painel_fixo", v),
                                   "Desligado: o painel recolhe sozinho quando você muda de programa.")
        L.addLayout(lay)

        L.addWidget(QLabel("MICROFONE", objectName="secao"))
        self.cb = QComboBox()
        self.cb.addItem("Padrão do Windows", "")
        for _, nome in microfones():
            self.cb.addItem(nome, nome)
        i = self.cb.findData(app.cfg("dispositivo"))
        self.cb.setCurrentIndex(max(0, i))
        self.cb.currentIndexChanged.connect(self._mudou_mic)
        L.addWidget(self.cb)

        cab = QHBoxLayout()
        cab.addWidget(QLabel("Sensibilidade"))
        cab.addStretch(1)
        self.l_sens = QLabel("", objectName="detalhe")
        cab.addWidget(self.l_sens)
        L.addLayout(cab)
        self.sl = QSlider(Qt.Horizontal)
        self.sl.setRange(1, 10)
        self.sl.setValue(int(app.cfg("sensibilidade")))
        self.sl.valueChanged.connect(self._mudou_sens)
        L.addWidget(self.sl)
        ext = QHBoxLayout()
        ext.addWidget(QLabel("Só voz alta e perto", objectName="detalhe"))
        ext.addStretch(1)
        ext.addWidget(QLabel("Capta tudo", objectName="detalhe"))
        L.addLayout(ext)

        self.med = Medidor()
        self.med.limiar = app.limiar_cfg()
        L.addWidget(self.med)
        self.b_teste = QPushButton("Testar microfone", objectName="fantasma")
        self.b_teste.setCursor(Qt.PointingHandCursor)
        self.b_teste.clicked.connect(self.alternar_teste)
        L.addWidget(self.b_teste, 0, Qt.AlignLeft)
        self.aviso = QLabel("", objectName="status")
        self.aviso.setWordWrap(True)
        self.aviso.hide()
        L.addWidget(self.aviso)
        dica = QLabel("Fale normalmente e depois peça a um colega falar ao fundo. Diminua a sensibilidade "
                      "até a barra passar da linha laranja só com a sua voz. Quem fala mais baixo que a "
                      "linha é cortado antes da transcrição.", objectName="detalhe")
        dica.setWordWrap(True)
        L.addWidget(dica)

        L.addWidget(QLabel("QUAL MICROFONE É O MELHOR?", objectName="secao"))
        d2 = QLabel("Grava todos os microfones ao mesmo tempo enquanto você lê uma frase e mostra qual "
                    "captou melhor. Os nomes são os mesmos do Windows.", objectName="detalhe")
        d2.setWordWrap(True)
        L.addWidget(d2)
        self.b_comp = QPushButton("Comparar microfones", objectName="fantasma")
        self.b_comp.setCursor(Qt.PointingHandCursor)
        self.b_comp.clicked.connect(self.iniciar_comparacao)
        L.addWidget(self.b_comp, 0, Qt.AlignLeft)
        self.l_comp = QLabel("", objectName="status")
        self.l_comp.setWordWrap(True)
        self.l_comp.hide()
        L.addWidget(self.l_comp)
        self.cx_comp = QVBoxLayout()
        self.cx_comp.setSpacing(6)
        L.addLayout(self.cx_comp)
        self.comp = []
        self.comp_fluxos = []
        self.comp_t = QTimer(self, interval=100, timeout=self._tique_comp)
        self.sinal_comp = SinalComparar()
        self.sinal_comp.texto.connect(self._texto_comp)

        L.addWidget(QLabel("TEXTO", objectName="secao"))
        for chave, titulo, det in (
                ("pontuacao", "Pontuação falada", 'Diga "vírgula", "ponto final", "dois pontos", "nova linha".'),
                ("nf", 'NF no lugar de "nota fiscal" e "not"', 'Também entende "ene efe" e "nota 3310".'),
                ("codigos", "Códigos de programa", 'Entende "ti 549" como TE549 e confere no catálogo.'),
                ("corrigir_prog", "Corrigir programa mal ouvido sozinho",
                 'Troca "de 503" por TE0503 quando só existe uma opção exata. As outras ficam como sugestão no bloco.'),
                ("nomes", "Escrever o nome oficial do programa", 'Deixa "TE0549 - Nome do programa" no texto.'),
                ("limpar", "Limpar repetições e hesitações", 'Tira "ahn" e palavras repetidas.')):
            lay, _ = self._interruptor(titulo, app.cfg(chave), lambda v, c=chave: app.definir_cfg(c, v), det)
            L.addLayout(lay)
        lay, _ = self._interruptor("Colar automático", app.dados.get("colar", True),
                                   lambda v: app.painel.chave.setChecked(v),
                                   "Ao parar de falar, o texto entra no campo onde estava o cursor.")
        L.addLayout(lay)

        L.addWidget(QLabel("MINHAS SUBSTITUIÇÕES", objectName="secao"))
        d = QLabel("Uma por linha, assim: palavra = troca. Deixe a troca vazia para apagar a palavra.",
                   objectName="detalhe")
        d.setWordWrap(True)
        L.addWidget(d)
        self.subs = QPlainTextEdit()
        self.subs.setPlaceholderText("not = NF\nnumero = nº")
        self.subs.setFixedHeight(96)
        self.subs.setPlainText("\n".join(f"{a} = {b}" for a, b in app.cfg("substituicoes")))
        self.t_subs = QTimer(self, singleShot=True, interval=500, timeout=self._salvar_subs)
        self.subs.textChanged.connect(self.t_subs.start)
        L.addWidget(self.subs)

        L.addWidget(QLabel("SISTEMA", objectName="secao"))
        pode = WIN and os.path.exists(exe_ditado())
        lay, self.ch_inicio = self._interruptor(
            "Iniciar com o Windows", os.path.exists(ATALHO_INICIO), self._inicio,
            "O botão aparece sozinho quando você liga o computador." if pode
            else "Disponível no Windows, usando o Ditado.exe.")
        self.ch_inicio.setEnabled(bool(pode))
        L.addLayout(lay)
        a = QLabel("Atalho para ditar: Ctrl+Shift+\\", objectName="detalhe")
        L.addWidget(a)
        L.addStretch(1)
        self._mudou_sens(self.sl.value(), salvar=False)

    def _msg(self, texto):
        self.aviso.setText(texto)
        self.aviso.setVisible(bool(texto))

    def _interruptor(self, texto, ligado, ao_mudar, detalhe=""):
        lay = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(1)
        l = QLabel(texto)
        l.setWordWrap(True)
        col.addWidget(l)
        if detalhe:
            d = QLabel(detalhe, objectName="detalhe")
            d.setWordWrap(True)
            col.addWidget(d)
        lay.addLayout(col, 1)
        ch = Chave(bool(ligado))
        ch.toggled.connect(ao_mudar)
        lay.addWidget(ch, 0, Qt.AlignTop)
        return lay, ch

    def _mudou_sens(self, v, salvar=True):
        if salvar:
            self.app.definir_cfg("sensibilidade", int(v))
        self.l_sens.setText(f"{int(v)} de 10")
        self.med.limiar = self.app.limiar_cfg()
        self.med.update()

    def _mudou_mic(self):
        self.app.definir_cfg("dispositivo", self.cb.currentData() or "")
        if self.teste:
            self.parar_teste()
            self.iniciar_teste()

    def _salvar_subs(self):
        pares = []
        for linha in self.subs.toPlainText().splitlines():
            if "=" in linha:
                de, para = linha.split("=", 1)
                if de.strip():
                    pares.append([de.strip(), para.strip()])
        self.app.definir_cfg("substituicoes", pares)

    def _inicio(self, v):
        if not definir_inicio(v):
            self.ch_inicio.blockSignals(True)
            self.ch_inicio.setChecked(not v)
            self.ch_inicio.blockSignals(False)
            self._msg("Não foi possível alterar a inicialização com o Windows.")

    # ---- teste do microfone ----
    def alternar_teste(self):
        if self.teste:
            self.parar_teste()
        else:
            self.iniciar_teste()

    def iniciar_teste(self):
        if self.app.estado != "parado":
            self._msg("Termine o ditado para testar o microfone.")
            return
        try:
            import numpy as np
            import sounddevice as sd

            def cb(indata, frames, t, status):
                x = indata[:, 0].astype("float32") / 32768.0
                self._rms = float(np.sqrt(np.mean(x * x)))

            self.teste = abrir_entrada(self.app.resolver_dispositivo(), cb)
        except Exception as erro:
            self.teste = None
            self._msg(f"Não foi possível usar o microfone: {erro}")
            return
        self._msg("")
        self.b_teste.setText("Parar teste")
        self.timer.start()

    def parar_teste(self):
        self.timer.stop()
        if self.teste:
            try:
                self.teste.stop()
                self.teste.close()
            except Exception:
                pass
        self.teste = None
        self._rms = 0.0
        self.med.nivel = self.med.pico = 0.0
        self.med.update()
        self.b_teste.setText("Testar microfone")

    def _tique_teste(self):
        self.med.nivel = self._rms
        self.med.pico = max(self._rms, self.med.pico * 0.985)
        self.med.update()

    # ---- comparação de microfones ----
    def iniciar_comparacao(self):
        if self.app.estado != "parado":
            self._msg("Termine o ditado para comparar os microfones.")
            return
        self.parar_teste()
        sd_ok = True
        try:
            import numpy as np  # noqa: F401
        except Exception:
            sd_ok = False
        lista = microfones()[:8]
        if not sd_ok or not lista:
            self._msg("Nenhum microfone encontrado.")
            return
        self._msg("")
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass
        self.comp = []
        self.comp_fluxos = []
        for i, nome in lista:
            reg = {"i": i, "nome": nome, "blocos": [], "erro": "", "texto": None, "metr": None}

            def cb(indata, frames, t, status, reg=reg):
                reg["blocos"].append(indata[:, 0].copy())

            try:
                self.comp_fluxos.append(abrir_entrada(i, cb))
            except Exception as erro:
                reg["erro"] = str(erro).splitlines()[0][:80] if str(erro) else "indisponível"
            self.comp.append(reg)
        if not self.comp_fluxos:
            self.comp_fluxos = []
            self._render_comp()
            self.l_comp.setText("Não foi possível abrir nenhum microfone.")
            self.l_comp.show()
            return
        self.b_comp.setEnabled(False)
        self.comp_fim = time.monotonic() + 6.0
        self.comp_t.start()
        self._tique_comp()
        while self.cx_comp.count():
            w = self.cx_comp.takeAt(0).widget()
            if w:
                w.deleteLater()

    def _tique_comp(self):
        falta = self.comp_fim - time.monotonic()
        if falta > 0:
            self.l_comp.setText(f'●  Gravando {len(self.comp_fluxos)} microfones · leia: “{FRASE_TESTE}” · {falta:0.0f}s')
            self.l_comp.show()
            return
        self.comp_t.stop()
        for f in self.comp_fluxos:
            try:
                f.stop()
                f.close()
            except Exception:
                pass
        self.comp_fluxos = []
        self.b_comp.setEnabled(True)
        self._analisar_comp()

    def _analisar_comp(self):
        import numpy as np
        for reg in self.comp:
            if reg["erro"] or not reg["blocos"]:
                continue
            dados = np.concatenate(reg["blocos"])
            reg["dados"] = dados
            x = dados.astype("float32") / 32768.0
            n = len(x) // BLOCO
            if n < 3:
                reg["erro"] = "não gravou áudio"
                continue
            r = np.sqrt(np.mean(x[:n * BLOCO].reshape(n, BLOCO) ** 2, axis=1))
            ruido, voz, pico = float(np.percentile(r, 10)), float(np.percentile(r, 90)), float(np.abs(x).max())
            snr = 20 * math.log10((voz + 1e-6) / (ruido + 1e-6))
            reg["metr"] = {"voz": voz, "ruido": ruido, "pico": pico, "snr": snr}
        self.l_comp.setText("Entendendo o que cada microfone gravou…")
        self.l_comp.show()
        self.comp_pendentes = sum(1 for r in self.comp if r["metr"])
        if not self.comp_pendentes:
            self.l_comp.hide()
        for k, reg in enumerate(self.comp):
            if reg["metr"]:
                threading.Thread(target=self._reconhecer_comp, args=(k, reg["dados"]), daemon=True).start()
        self._render_comp()

    def _reconhecer_comp(self, k, dados):
        try:
            import speech_recognition as sr
            rec = sr.Recognizer()
            t = rec.recognize_google(sr.AudioData(dados.tobytes(), TAXA, 2), language=IDIOMA).strip()
        except Exception as erro:
            nome = type(erro).__name__
            t = "" if nome == "UnknownValueError" else None
        self.sinal_comp.texto.emit(k, t if t is not None else "\0sem internet")

    def _texto_comp(self, k, texto):
        if k < len(self.comp):
            self.comp[k]["texto"] = texto
        self.comp_pendentes = max(0, getattr(self, "comp_pendentes", 1) - 1)
        if not self.comp_pendentes:
            self.l_comp.hide()
        self._render_comp()

    @staticmethod
    def _acerto(texto):
        import difflib
        a = [regras.norm(w) for w in re.findall(r"[^\W_]+", FRASE_TESTE)]
        b = [regras.norm(w) for w in re.findall(r"[^\W_]+", texto or "")]
        return int(round(100 * difflib.SequenceMatcher(None, a, b).ratio()))

    def _pontos(self, reg):
        m = reg["metr"]
        if not m:
            return -1000
        pts = min(40.0, max(0.0, m["snr"])) * 0.6
        if reg["texto"] is not None and not reg["texto"].startswith("\0"):
            pts += self._acerto(reg["texto"])
        if m["voz"] < 0.01:
            pts -= 40
        if m["pico"] >= 0.98:
            pts -= 25
        return pts

    def _render_comp(self):
        while self.cx_comp.count():
            w = self.cx_comp.takeAt(0).widget()
            if w:
                w.deleteLater()
        ordem = sorted(self.comp, key=lambda r: -self._pontos(r))
        melhor = ordem[0] if ordem and ordem[0]["metr"] and ordem[0]["metr"]["voz"] >= 0.01 else None
        for reg in ordem:
            cartao = QFrame(objectName="bloco")
            lay = QVBoxLayout(cartao)
            lay.setContentsMargins(12, 9, 10, 9)
            lay.setSpacing(4)
            topo = QHBoxLayout()
            nome = QLabel(reg["nome"])
            nome.setWordWrap(True)
            topo.addWidget(nome, 1)
            if reg is melhor:
                topo.addWidget(QLabel("Melhor", objectName="chipOk"), 0, Qt.AlignTop)
            lay.addLayout(topo)
            m = reg["metr"]
            if not m:
                lay.addWidget(QLabel(reg["erro"] or "sem sinal", objectName="detalhe"))
            else:
                volume = "fraca" if m["voz"] < 0.01 else "estourando" if m["pico"] >= 0.98 else \
                         "baixa" if m["voz"] < 0.03 else "boa"
                fundo = "alto" if m["ruido"] > 0.012 else "médio" if m["ruido"] > 0.004 else "baixo"
                txt = reg["texto"]
                if txt is None:
                    acerto = "…"
                elif txt.startswith("\0"):
                    acerto = "sem internet"
                else:
                    acerto = f"{self._acerto(txt)}%"
                lay.addWidget(QLabel(f"Voz: {volume} · Ruído de fundo: {fundo} · Acerto: {acerto}", objectName="detalhe"))
                if txt and not txt.startswith("\0"):
                    lt = QLabel(f"“{txt}”", objectName="detalhe")
                    lt.setWordWrap(True)
                    lay.addWidget(lt)
                elif txt == "":
                    lay.addWidget(QLabel("Não entendeu nada", objectName="detalhe"))
                bot = QHBoxLayout()
                b_ouvir = QPushButton("Ouvir", objectName="pequeno")
                b_ouvir.setCursor(Qt.PointingHandCursor)
                b_ouvir.clicked.connect(lambda _=False, d=reg["dados"]: self._ouvir(d))
                em_uso = self.app.cfg("dispositivo") == reg["nome"]
                b_usar = QPushButton("Em uso" if em_uso else "Usar este", objectName="pequeno")
                b_usar.setEnabled(not em_uso)
                b_usar.setCursor(Qt.PointingHandCursor)
                b_usar.clicked.connect(lambda _=False, n=reg["nome"]: self._usar_mic(n))
                bot.addWidget(b_ouvir)
                bot.addWidget(b_usar)
                bot.addStretch(1)
                lay.addLayout(bot)
            self.cx_comp.addWidget(cartao)

    def _ouvir(self, dados):
        try:
            import sounddevice as sd
            sd.stop()
            sd.play(dados, TAXA)
        except Exception as erro:
            self._msg(f"Não foi possível tocar a gravação: {erro}")

    def _usar_mic(self, nome):
        self.app.definir_cfg("dispositivo", nome)
        self.cb.blockSignals(True)
        i = self.cb.findData(nome)
        self.cb.setCurrentIndex(max(0, i))
        self.cb.blockSignals(False)
        self._render_comp()

    def hideEvent(self, e):
        super().hideEvent(e)
        self.parar_teste()
        self.comp_t.stop()
        for f in self.comp_fluxos:
            try:
                f.stop()
                f.close()
            except Exception:
                pass
        self.comp_fluxos = []
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        p.setBrush(QColor("#1c1c1e"))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14, 14)
        p.end()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and e.position().y() < self.topo.height():
            self._arr = e.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, e):
        if getattr(self, "_arr", None) is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._arr)

    def mouseReleaseEvent(self, e):
        self._arr = None


# ---------------------------------------------------------------------------
# Aplicativo
# ---------------------------------------------------------------------------
class Ponte(QObject):
    resultado = Signal(object)
    parcial = Signal(str)


class Ditado(QObject):
    def __init__(self, qapp):
        super().__init__()
        self.qapp = qapp
        self.fixo = False
        self.dados = carregar_dados()
        self.dados.setdefault("blocos", [])
        self.dados.setdefault("config", {})
        self.cfg_janela = None
        self.dados.setdefault("proximo", len(self.dados["blocos"]) + 1)
        self.estado = "parado"
        self.blocos_audio = []
        self.stream = None
        self.alvo_bloco = None
        self.alvo_janela = 0
        self.inicio = 0.0
        self.ponte = Ponte()
        self.ponte.resultado.connect(self._resultado)
        self.ponte.parcial.connect(self._parcial)

        self.botao = Botao(self.dados.get("tamanho", TAM_PADRAO))
        self.botao.setWindowIcon(icone_app())
        tela = QGuiApplication.primaryScreen().availableGeometry()
        pos = self.dados.get("posicao")
        if pos and any(s.availableGeometry().contains(QPoint(*pos)) for s in QGuiApplication.screens()):
            self.botao.move(*pos)
        else:
            self.botao.move(tela.right() - self.botao.width() - 16, tela.center().y() - self.botao.height())
        self.botao.clicado.connect(self.alternar)
        self.botao.fechar.connect(self.sair)
        self.botao.historico.connect(self.alternar_historico)
        self.botao.mudou.connect(self.agendar_salvar)
        self.botao.menu_pedido.connect(self.menu)

        tam_p = self.dados.get("painel", [380, 560])
        self.painel = Painel(self, *tam_p)
        self.painel.setWindowIcon(icone_app())
        for d in self.dados["blocos"]:
            self.painel.adicionar(d)

        self.t_salvar = QTimer(self, singleShot=True, interval=600, timeout=self.salvar)
        self.t_vivo = QTimer(self, interval=250, timeout=self._tique)
        self.t_nivel = QTimer(self, interval=40, timeout=self._nivel_tique)
        self.t_foco = QTimer(self, interval=300, timeout=self._vigiar_foco)
        self.foco_ao_mostrar = 0
        self.painel_ativado = False
        self.t_foco.start()

        self.atalho = Atalho()
        self.atalho.disparou.connect(self.alternar)
        self.atalho.falhou.connect(lambda m: self.mostrar_painel(m))
        self.atalho.iniciar()

        self.botao.show()
        nao_ativar(self.botao)

    # ---- painel e foco ----
    def nossas_janelas(self):
        return {int(self.botao.winId()), int(self.painel.winId())}

    # ---- configurações ----
    def cfg(self, chave):
        return self.dados.setdefault("config", {}).get(chave, PADRAO_CFG[chave])

    def definir_cfg(self, chave, valor):
        self.dados.setdefault("config", {})[chave] = valor
        self.agendar_salvar()

    def cfg_texto(self):
        return {k: self.cfg(k) for k in ("limpar", "pontuacao", "nf", "codigos", "substituicoes",
                                                  "corrigir_prog", "nomes")}

    def limiar_cfg(self):
        """Volume mínimo (RMS) para valer como voz: sensibilidade 10 capta tudo, 1 só voz alta e perto."""
        s = max(1, min(10, int(self.cfg("sensibilidade"))))
        return 0.006 * 10 ** ((10 - s) / 9.0)

    def resolver_dispositivo(self):
        nome = self.cfg("dispositivo")
        if nome:
            lista = microfones()
            for i, n in lista:
                if n == nome:
                    return i
            for i, n in lista:  # nome salvo por versão antiga (MME, cortado)
                if n.startswith(nome) or nome.startswith(n):
                    return i
        return None

    def abrir_config(self):
        if self.cfg_janela is not None and self.cfg_janela.isVisible():
            self.cfg_janela.raise_()
            return
        if self.cfg_janela is not None:
            self.cfg_janela.deleteLater()
        self.cfg_janela = Configuracoes(self)
        tela = QGuiApplication.primaryScreen().availableGeometry()
        self.cfg_janela.move(tela.center() - self.cfg_janela.rect().center())
        self.cfg_janela.show()
        self.cfg_janela.raise_()

    def alternar_historico(self):
        if self.painel.isVisible():
            self.painel.hide()
        else:
            self.mostrar_painel()

    def mostrar_painel(self, status=None, fixo=False):
        if status is not None:
            self.painel.status(status)
        if fixo:
            self.fixo = True
        if not self.painel.isVisible():
            self.painel.posicionar(self.botao)
            self.painel.show()
            self.foco_ao_mostrar = janela_em_foco()
            self.painel_ativado = False
        self.painel.raise_()

    def _vigiar_foco(self):
        if not WIN or not self.painel.isVisible() or self.estado != "parado" or self.cfg("painel_fixo"):
            return
        fg = janela_em_foco()
        if not fg:
            return
        if fg in self.nossas_janelas():
            self.painel_ativado = True
            return
        if self.painel_ativado or fg != self.foco_ao_mostrar:
            self.painel.hide()

    def menu(self, ponto):
        m = QMenu()
        m.setStyleSheet(ESTILO)
        m.addAction("Histórico", lambda: self.mostrar_painel())
        m.addAction("Configurações", self.abrir_config)
        a = QAction("Colar automático", m, checkable=True, checked=self.dados.get("colar", True))
        a.toggled.connect(lambda v: self.painel.chave.setChecked(v))
        m.addAction(a)
        m.addSeparator()
        m.addAction("Sair", self.sair)
        m.exec(ponto)

    # ---- gravação ----
    def alternar(self):
        if self.estado == "parado":
            self.comecar()
        elif self.estado == "gravando":
            self.parar()

    def continuar_bloco(self, id_):
        if self.estado != "parado":
            return
        self.alvo_bloco = id_
        for i, b in self.painel.blocos.items():
            b.marcar_alvo(i == id_)
        self.comecar(continuar=True)

    def comecar(self, continuar=False):
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as erro:
            self.mostrar_painel(f"Não foi possível carregar o áudio: {erro}")
            return
        if self.cfg_janela is not None:
            self.cfg_janela.parar_teste()
        if not continuar:
            self.alvo_bloco = None
        fg = janela_em_foco()
        self.alvo_janela = fg if fg not in self.nossas_janelas() else self.alvo_janela
        self.blocos_audio = []
        self.rms = []
        self._ultimo = None
        self._picos = [PICO_MIN] * 7
        self._parar = False

        def cb(indata, frames, t, status):
            x = indata[:, 0].astype("float32") / 32768.0
            self.blocos_audio.append(indata.copy())
            self.rms.append(float(np.sqrt(np.mean(x * x))))
            self._ultimo = x

        try:
            self.stream = abrir_entrada(self.resolver_dispositivo(), cb)
        except Exception as erro:
            self.stream = None
            self.mostrar_painel(f"Não foi possível usar o microfone: {erro}")
            return
        self.estado = "gravando"
        self.inicio = time.monotonic()
        self.botao.definir_estado("gravando")
        self.painel.status("")
        self.painel.vivo_texto("")
        self._tique()
        self.t_vivo.start()
        self.t_nivel.start()
        self.mostrar_painel()
        self.painel.rolagem.verticalScrollBar().setValue(0)
        threading.Thread(target=self._laco_voz, daemon=True).start()

    def _tique(self):
        if self.estado == "gravando":
            seg = int(time.monotonic() - self.inicio)
            if self.alvo_bloco and self.alvo_bloco in self.painel.blocos:
                n = self.painel.blocos[self.alvo_bloco].dados["n"]
                txt = f"●  Ouvindo · continuando o Bloco {n} · {seg // 60}:{seg % 60:02d}"
            else:
                txt = f"●  Ouvindo · Bloco {self.dados['proximo']} · {seg // 60}:{seg % 60:02d}"
            self.painel.vivo(txt, "vivo")

    def _nivel_tique(self):
        """Barras do ícone: cada uma acompanha uma faixa de frequência da sua voz."""
        x = self._ultimo
        if self.estado != "gravando" or x is None:
            return
        import numpy as np
        rms = float(np.sqrt(np.mean(x * x)))
        if rms < self.limiar_cfg() * 0.7:  # abaixo do corte de sensibilidade
            self.botao.definir_bandas([0.0] * 7)
            return
        mag = np.abs(np.fft.rfft(x * np.hanning(len(x))))
        freq = np.fft.rfftfreq(len(x), 1.0 / TAXA)
        forca = min(1.0, 0.3 + rms * 14)
        alvo = []
        for i, (lo, hi) in enumerate(zip(BANDAS[:-1], BANDAS[1:])):
            m = mag[(freq >= lo) & (freq < hi)]
            v = float(m.mean()) if len(m) else 0.0
            self._picos[i] = max(self._picos[i] * 0.997, v, PICO_MIN)
            alvo.append(min(1.0, (v / self._picos[i]) ** 0.8 * forca))
        self.botao.definir_bandas(alvo)

    def parar(self):
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass
        self.stream = None
        self.t_vivo.stop()
        self.t_nivel.stop()
        self.botao.definir_bandas([0.0] * 7)
        self._parar = True
        self.estado = "processando"
        self.botao.definir_estado("processando")
        self.painel.vivo("Finalizando…", "proc")

    def _parcial(self, texto):
        if self.estado in ("gravando", "processando"):
            self.painel.vivo_texto(regras.ajustar_texto(texto, self.cfg_texto())[0])
            self.painel.rolagem.verticalScrollBar().setValue(0)

    def _laco_voz(self):
        """Transcreve enquanto você fala: trechos fechados numa pausa viram texto confirmado."""
        try:
            import numpy as np
            import speech_recognition as sr
        except Exception as erro:
            self.ponte.resultado.emit(("erro", f"Falta uma biblioteca: {erro}"))
            return
        rec = sr.Recognizer()
        confirmado, ini, ult_parcial, falha = [], 0, 0.0, None
        por_bloco = BLOCO / TAXA

        def transcrever(chunks, rseg, lim):
            # porta de ruído: o que ficou abaixo do corte (vozes distantes) vira silêncio
            manter = [False] * len(chunks)
            for i, v in enumerate(rseg):
                if v > lim * 0.8:
                    for j in range(max(0, i - 3), min(len(chunks), i + 4)):
                        manter[j] = True
            if not any(manter):
                return ""
            dados = np.concatenate([c if k else np.zeros_like(c) for c, k in zip(chunks, manter)])
            if len(dados) < TAXA * 0.5:
                return ""
            try:
                return rec.recognize_google(sr.AudioData(dados.tobytes(), TAXA, 2), language=IDIOMA).strip()
            except sr.UnknownValueError:
                return ""

        def juntar(extra=""):
            return " ".join(t for t in confirmado + [extra] if t)

        while True:
            time.sleep(0.3)
            parando = self._parar
            total = min(len(self.blocos_audio), len(self.rms))
            seg = self.blocos_audio[ini:total]
            r = np.array(self.rms[:total]) if total else np.zeros(1)
            # corte = o da sensibilidade, ou o ruído de fundo medido (nunca acima de 0,02)
            limiar = max(self.limiar_cfg(), min(0.02, float(np.percentile(r, 10)) * 2.5))
            rseg = r[ini:total]
            voz = rseg > limiar
            try:
                if parando:
                    if seg and voz.any():
                        confirmado.append(transcrever(seg, rseg, limiar))
                    break
                if not seg:
                    continue
                if not voz.any():
                    ini = total  # só silêncio: não acumula
                    continue
                cauda = 0
                for v in voz[::-1]:
                    if v:
                        break
                    cauda += 1
                dur = len(seg) * por_bloco
                if (cauda * por_bloco >= 0.8 and dur >= 0.6) or dur >= 15:
                    t = transcrever(seg, rseg, limiar)
                    if t:
                        confirmado.append(t)
                    ini, ult_parcial = total, 0.0
                    self.ponte.parcial.emit(juntar())
                elif dur >= 1.2 and time.monotonic() - ult_parcial >= 2.0:
                    ult_parcial = time.monotonic()
                    self.ponte.parcial.emit(juntar(transcrever(seg, rseg, limiar)))
            except Exception as erro:  # sem internet: tenta de novo no próximo ciclo
                falha = erro
                if parando:
                    break
        texto = juntar()
        if falha and parando and not texto:
            self.ponte.resultado.emit(("erro", f"Não foi possível transcrever (verifique a internet): {falha}"))
        else:
            aviso = "Parte do áudio não foi transcrita (sem internet)." if falha and parando else ""
            self.ponte.resultado.emit(("ok", texto, aviso))

    def _resultado(self, r):
        tipo, valor = r[0], r[1]
        aviso = r[2] if len(r) > 2 else ""
        self.estado = "parado"
        self.botao.definir_estado("parado")
        self.painel.vivo("", "")
        alvo, self.alvo_bloco = self.alvo_bloco, None
        for b in self.painel.blocos.values():
            b.marcar_alvo(False)
        if tipo == "erro":
            self.mostrar_painel(valor)
            return
        if not valor:
            self.mostrar_painel("Não entendi o áudio. Tente de novo.")
            return
        texto, ajustes = regras.ajustar_texto(valor, self.cfg_texto())
        if alvo and alvo in self.painel.blocos:
            b = self.painel.blocos[alvo]
            atual = b.dados["texto"]
            b.dados["texto"] = atual + (" " if atual and not atual.endswith((" ", "\n")) else "") + texto
            b.dados["ajustes"] = (b.dados.get("ajustes") or []) + ajustes
            b.definir_texto(b.dados["texto"])
        else:
            d = {"id": f"b{self.dados['proximo']}_{int(time.time() * 1000)}", "n": self.dados["proximo"],
                 "hora": time.strftime("%H:%M"), "data": time.strftime("%Y-%m-%d"), "texto": texto, "ajustes": ajustes}
            self.dados["proximo"] += 1
            self.dados["blocos"].append(d)
            self.painel.adicionar(d)
        self.painel.status(aviso)
        self.agendar_salvar()
        self.mostrar_painel()
        self.painel.rolagem.verticalScrollBar().setValue(0)
        if self.dados.get("colar", True):
            self._colar(texto)

    def _colar(self, texto):
        QGuiApplication.clipboard().setText(texto)
        fg = janela_em_foco()
        if WIN and self.alvo_janela and fg == self.alvo_janela and fg not in self.nossas_janelas():
            QTimer.singleShot(120, enviar_ctrl_v)
        else:
            self.painel.status("Texto copiado. Cole com Ctrl+V onde quiser.")

    # ---- ações ----
    def copiar_texto(self, t, aviso):
        if not t:
            return
        QGuiApplication.clipboard().setText(t)
        self.painel.status("")
        self.painel.l_status.setStyleSheet("color: #7ee2a0;")
        self.painel.status(aviso)
        QTimer.singleShot(1500, lambda: (self.painel.status(""), self.painel.l_status.setStyleSheet("")))

    def copiar_tudo(self):
        textos = [d["texto"].strip() for d in self.dados["blocos"] if d["texto"].strip()]
        self.copiar_texto("\n\n".join(textos), "Todos os blocos copiados")

    def apagar_bloco(self, id_):
        self.dados["blocos"] = [d for d in self.dados["blocos"] if d["id"] != id_]
        self.painel.remover(id_)
        self.agendar_salvar()

    def limpar_tudo(self):
        for d in list(self.dados["blocos"]):
            self.painel.remover(d["id"])
        self.dados["blocos"] = []
        self.dados["proximo"] = 1
        self.agendar_salvar()

    def mudar_colar(self, v):
        self.dados["colar"] = bool(v)
        self.agendar_salvar()

    def agendar_salvar(self):
        if hasattr(self, "t_salvar"):
            self.t_salvar.start()

    def salvar(self):
        self.dados["tamanho"] = self.botao.tam
        self.dados["posicao"] = [self.botao.x(), self.botao.y()]
        self.dados["painel"] = [self.painel.width(), self.painel.height()]
        salvar_dados(self.dados)

    def sair(self):
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        self.salvar()
        self.qapp.quit()


def main():
    if WIN:
        kernel32.CreateMutexW(None, False, "Local\\DitadoFlutuanteVSOPME")
        if kernel32.GetLastError() == 183:  # já está aberto
            return
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VSOPME.DitadoFlutuante")
        except Exception:
            pass
    qapp = QApplication(sys.argv)
    qapp.setQuitOnLastWindowClosed(False)
    qapp.setApplicationName("Ditado")
    qapp.setWindowIcon(icone_app())
    app = Ditado(qapp)
    sys.exit(qapp.exec())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        _falha(traceback.format_exc())
