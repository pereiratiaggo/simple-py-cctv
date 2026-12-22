#!/usr/bin/env python3
"""
Camera mosaic: one mpv window per camera, tiled on the screen, with a watchdog.
PT: Mosaico de câmeras: uma janela do mpv por câmera, lado a lado na tela, com vigia.

Each camera runs in its own mpv process (hardware decoding via VAAPI), so a camera
that drops or freezes never affects the others. Every few seconds the watchdog asks
each mpv (IPC socket) whether the video is still moving; a dead or frozen one is
restarted alone. Double-click a tile to toggle full screen (mpv default binding).
PT: Cada câmera roda no seu próprio mpv (decodificação pelo chip de vídeo), então uma
câmera que cai ou congela nunca afeta as outras. A cada poucos segundos o vigia
pergunta a cada mpv (socket IPC) se o vídeo continua andando; o que morreu ou travou é
reiniciado sozinho. Clique duplo num quadro alterna a tela cheia (atalho padrão do mpv).

Settings come from .env in this folder: CAM1..CAMn, SCREEN_WIDTH, SCREEN_HEIGHT,
KEEP_ASPECT (1 = black bars, 0 = stretch to fill the tile).
PT: Configuração vem do .env desta pasta: CAM1..CAMn, SCREEN_WIDTH, SCREEN_HEIGHT,
KEEP_ASPECT (1 = faixas pretas, 0 = estica para preencher o quadro).
"""
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CHECK_EVERY = 3        # seconds between watchdog rounds / PT: segundos entre rodadas do vigia
FROZEN_AFTER = 25      # seconds without new frames = frozen / PT: segundos sem imagem nova = travada
# Wi-Fi cameras at night (infrared, more data) pause 12-20 s at times and come back alone; restarting them
# every few seconds only made it worse. Each restart in a row for a frozen picture doubles the wait, up
# to FROZEN_MAX; HEALTHY_RESET seconds of moving picture bring it back to FROZEN_AFTER.
# PT: Câmeras Wi-Fi à noite (infravermelho, mais dados) às vezes param 12-20 s e voltam sozinhas; reiniciar
# a cada poucos segundos só piorava. Cada reinício seguido por imagem parada dobra a espera, até
# FROZEN_MAX; HEALTHY_RESET segundos de imagem andando voltam a espera para FROZEN_AFTER.
FROZEN_MAX = 120
HEALTHY_RESET = 300
CONNECT_GRACE = 20     # seconds a fresh mpv gets to show the first frame / PT: prazo para a primeira imagem
LOG = os.path.join(HERE, "mosaico.log")


def log(msg):
    # Append a timestamped line to mosaico.log (kept short by rotation below).
    # PT: Grava uma linha com data e hora no mosaico.log (girado abaixo para não crescer).
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_env():
    # Minimal .env reader (KEY=VALUE lines), no external packages.
    # PT: Leitor simples do .env (linhas CHAVE=VALOR), sem pacotes externos.
    env = {}
    with open(os.path.join(HERE, ".env")) as f:
        for raw in f:
            raw = raw.strip()
            if raw and not raw.startswith("#") and "=" in raw:
                k, v = raw.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Tile:
    """One camera: its mpv process, IPC socket and freeze tracking.
    PT: Uma câmera: o processo do mpv, o socket IPC e o controle de travamento."""

    def __init__(self, index, url, geometry, keep_aspect):
        self.index = index
        self.url = url
        self.geometry = geometry
        self.keep_aspect = keep_aspect
        self.sock_path = f"/tmp/mosaico-cam{index + 1}.sock"
        self.proc = None
        self.started = 0.0
        self.last_pos = None
        self.last_move = 0.0
        self.restarts = 0
        self.placed = False
        self.freeze_streak = 0

    def start(self):
        # Launch mpv for this camera at its place on the screen.
        # PT: Abre o mpv desta câmera no seu lugar da tela.
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        cmd = [
            "mpv", self.url,
            f"--title=CFTV {self.index + 1}",
            f"--geometry={self.geometry}",
            "--no-border", "--ontop", "--force-window=immediate",
            "--hwdec=vaapi", "--vo=gpu",
            "--profile=low-latency", "--cache=no", "--untimed",
            "--rtsp-transport=tcp", "--network-timeout=8",
            "--no-audio", "--osc=no", "--osd-level=0", "--no-input-cursor",
            "--cursor-autohide=1000", "--background=#000000",
            f"--keepaspect={'yes' if self.keep_aspect else 'no'}",
            "--keep-open=no", "--idle=no", "--really-quiet", "--auto-window-resize=no",
            f"--input-ipc-server={self.sock_path}",
        ]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.started = time.time()
        self.last_pos = None
        self.last_move = self.started
        self.placed = False

    def place(self):
        # Put the window in its tile and keep it above the desktop panel.
        # The window manager ignores mpv's own --geometry, so wmctrl does it.
        # PT: Coloca a janela no seu quadro e acima do painel da área de trabalho.
        # O gerenciador de janelas ignora o --geometry do mpv, então o wmctrl faz isso.
        title = f"CFTV {self.index + 1}"
        listing = subprocess.run(["wmctrl", "-l"], capture_output=True, text=True).stdout
        if not any(line.endswith(" " + title) for line in listing.splitlines()):
            return
        w, rest = self.geometry.split("x")
        h, x, y = rest.split("+")
        subprocess.run(["wmctrl", "-F", "-r", title, "-b", "remove,maximized_vert,maximized_horz"])
        subprocess.run(["wmctrl", "-F", "-r", title, "-e", f"0,{x},{y},{w},{h}"])
        subprocess.run(["wmctrl", "-F", "-r", title, "-b", "add,above,skip_taskbar"])
        self.placed = True

    def stop(self):
        # Close mpv gently, then force it if it does not leave.
        # PT: Fecha o mpv com calma e força se ele não sair.
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def playback_position(self):
        # Ask mpv for the current playback time; None if it does not answer.
        # PT: Pergunta ao mpv o tempo atual do vídeo; None se ele não responder.
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(2)
                s.connect(self.sock_path)
                s.sendall(b'{"command":["get_property","playback-time"]}\n')
                data = b""
                while b"\n" not in data:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            for line in data.splitlines():
                msg = json.loads(line)
                if "error" in msg:
                    return msg.get("data") if msg["error"] == "success" else None
        except (OSError, ValueError):
            return None
        return None

    def check(self):
        # Restart this camera if mpv exited or the picture stopped moving.
        # PT: Reinicia esta câmera se o mpv saiu ou a imagem parou de andar.
        now = time.time()
        if self.proc is None or self.proc.poll() is not None:
            self.restart("o mpv fechou (câmera caiu ou fim do stream)")
            return
        if not self.placed:
            self.place()
        pos = self.playback_position()
        if pos is not None and pos != self.last_pos:
            if self.last_pos is None:
                # First frame: place again in case mpv resized the window to the video.
                # PT: Primeira imagem: recoloca, caso o mpv tenha redimensionado a janela.
                self.place()
            self.last_pos = pos
            self.last_move = now
            if self.freeze_streak and now - self.started > HEALTHY_RESET:
                self.freeze_streak = 0
            return
        frozen_limit = min(FROZEN_AFTER * 2 ** self.freeze_streak, FROZEN_MAX)
        limit = CONNECT_GRACE if self.last_pos is None else frozen_limit
        if now - self.last_move > limit:
            self.freeze_streak += 1
            self.restart(f"imagem parada há {int(now - self.last_move)} s")

    def restart(self, reason):
        self.restarts += 1
        log(f"cam{self.index + 1}: reiniciando ({reason}); reinícios: {self.restarts}")
        self.stop()
        self.start()


def main():
    env = load_env()
    cams = [env[k] for k in sorted((k for k in env if re.fullmatch(r"CAM\d+", k)),
                                   key=lambda k: int(k[3:]))]
    if not cams:
        log("Nenhuma câmera no .env (CAM1=...).")
        sys.exit(1)
    width = int(env.get("SCREEN_WIDTH", 1920))
    height = int(env.get("SCREEN_HEIGHT", 1080))
    keep_aspect = env.get("KEEP_ASPECT", "1") != "0"

    # Grid as square as possible (4 cameras = 2x2).
    # PT: Grade o mais quadrada possível (4 câmeras = 2x2).
    cols = math.ceil(math.sqrt(len(cams)))
    rows = math.ceil(len(cams) / cols)
    cw, ch = width // cols, height // rows
    tiles = []
    for i, url in enumerate(cams):
        r, c = divmod(i, cols)
        tiles.append(Tile(i, url, f"{cw}x{ch}+{c * cw}+{r * ch}", keep_aspect))

    def shutdown(*_):
        log("encerrando o mosaico")
        for t in tiles:
            t.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    log(f"iniciando: {len(cams)} câmeras, grade {cols}x{rows}, quadro {cw}x{ch}")
    for t in tiles:
        t.start()
    while True:
        time.sleep(CHECK_EVERY)
        for t in tiles:
            t.check()


if __name__ == "__main__":
    main()
