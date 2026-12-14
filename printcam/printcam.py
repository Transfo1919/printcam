#!/usr/bin/env python3
"""Filme l'imprimante Bambu A1 : timelapse pendant l'impression, vidéo MP4 à la fin.

Hors impression, l'état est lu par de COURTES connexions MQTT (toutes les poll_s secondes).
Deux modes de prise de vue (config "mode") :
  - "layer" : une photo à chaque nouvelle couche. Pendant l'impression, une connexion MQTT
    reste ouverte pour recevoir le numéro de couche en direct (testé le 2026-12-06 : tient
    40 min, mises à jour ~toutes les 2 s) ; rpicam-still prend une photo à chaque SIGUSR1.
  - "time"  : une photo toutes les interval_s secondes (ancien fonctionnement).
La config est dans config.json.
"""
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import paho.mqtt.client as mqtt

BASE = Path(__file__).resolve().parent
CFG = json.loads((BASE / "config.json").read_text())
IP, SERIAL, CODE = CFG["ip"], CFG["serial"], CFG["access_code"]
POLL = int(CFG.get("poll_s", 30))              # secondes entre deux lectures de l'état
MODE = CFG.get("mode", "layer")                # "layer" (photo par couche) ou "time"
SILENCE_S = int(CFG.get("silence_s", 180))     # mode layer : sans nouvelles depuis X s = injoignable
INTERVAL = int(CFG.get("interval_s", 10))      # secondes entre deux images
FPS = int(CFG.get("fps", 30))                  # images/s de la vidéo finale
WIDTH, HEIGHT = int(CFG.get("width", 1920)), int(CFG.get("height", 1080))
VIDEO_W = int(CFG.get("video_width", 1280))    # largeur de la vidéo (1280 = léger pour 512 Mo de RAM)
LENS = float(CFG.get("lens_position", 4.0))    # dioptries : 0 = infini, 4 = 25 cm, 10 = 10 cm
ROTATE = int(CFG.get("rotate", 0))             # 180 si la caméra est à l'envers
VIDEOS = Path(CFG.get("videos_dir", Path.home() / "videos"))
WORK = Path(CFG.get("work_dir", Path.home() / "printcam_frames"))
MIN_FREE_GB = float(CFG.get("min_free_gb", 2))
FAIL_LIMIT = int(CFG.get("fail_limit", 10))    # lectures ratées d'affilée avant d'arrêter la capture

START_STATES = {"RUNNING"}
STOP_STATES = {"FINISH", "IDLE", "FAILED"}     # PAUSE : on continue de filmer

stop_flag = threading.Event()
rec = {"proc": None, "dir": None, "name": None, "watch": None, "shots": 0,
       "ready_at": 0.0}
shot_lock = threading.Lock()


def log(*a):
    print(datetime.now().strftime("%F %T"), *a, flush=True)


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name or "").strip("_")[:60] or "impression"


def new_client(on_connect, on_message):
    try:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    except AttributeError:
        c = mqtt.Client()
    c.username_pw_set("bblp", CODE)
    c.tls_set(cert_reqs=ssl.CERT_NONE)
    c.tls_insecure_set(True)
    c.on_connect, c.on_message = on_connect, on_message
    return c


def connected_ok(rc):
    return (rc == 0) if isinstance(rc, int) else not getattr(rc, "is_failure", False)


def subscribe_and_pushall(c):
    c.subscribe(f"device/{SERIAL}/report")
    c.publish(f"device/{SERIAL}/request",
              json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))


def parse(msg):
    try:
        return json.loads(msg.payload).get("print") or {}
    except ValueError:
        return {}


def poll_state():
    """Se connecte, lit gcode_state, se déconnecte. Retourne (état, nom) ou None."""
    got = {}
    ev = threading.Event()

    def on_connect(c, u, f, rc, *x):
        if connected_ok(rc):
            subscribe_and_pushall(c)

    def on_message(c, u, msg):
        p = parse(msg)
        if p.get("subtask_name") or p.get("gcode_file"):
            got["name"] = p.get("subtask_name") or p.get("gcode_file")
        if p.get("gcode_state"):
            got["state"] = p["gcode_state"]
            ev.set()

    c = new_client(on_connect, on_message)
    try:
        c.connect(IP, 8883, keepalive=20)
        c.loop_start()
        ev.wait(10)
    except OSError:
        return None
    finally:
        try:
            c.disconnect()
            c.loop_stop()
        except Exception:
            pass
    return (got["state"], got.get("name", "")) if "state" in got else None


class LayerWatcher:
    """Connexion MQTT gardée ouverte pendant l'impression : suit l'état et la couche,
    et appelle on_layer() à chaque nouvelle couche. paho se reconnecte tout seul."""

    def __init__(self, on_layer):
        self.on_layer = on_layer
        self.state = "RUNNING"
        self.layer = None
        self.last_msg = time.monotonic()
        self.c = new_client(self._on_connect, self._on_message)
        self.c.reconnect_delay_set(min_delay=2, max_delay=30)

    def _on_connect(self, c, u, f, rc, *x):
        if connected_ok(rc):
            subscribe_and_pushall(c)

    def _on_message(self, c, u, msg):
        p = parse(msg)
        self.last_msg = time.monotonic()
        if p.get("gcode_state"):
            self.state = p["gcode_state"]
        n = p.get("layer_num")
        if isinstance(n, int):
            if self.layer is not None and n > self.layer:
                self.on_layer(n)
            self.layer = n

    def start(self):
        self.c.connect_async(IP, 8883, keepalive=30)
        self.c.loop_start()

    def stop(self):
        try:
            self.c.disconnect()
            self.c.loop_stop()
        except Exception:
            pass


def shoot(reason=""):
    """Mode layer : demande une photo à rpicam-still (SIGUSR1)."""
    with shot_lock:
        p = rec["proc"]
        # avant que rpicam-still soit prêt, SIGUSR1 le tuerait : on ignore
        if not p or p.poll() is not None or time.monotonic() < rec["ready_at"]:
            return
        os.kill(p.pid, signal.SIGUSR1)
        rec["shots"] += 1


def start_capture(name):
    if rec["proc"]:
        return
    free = shutil.disk_usage(WORK.parent).free / 1e9
    if free < MIN_FREE_GB:
        log(f"disque presque plein ({free:.1f} Go), pas de capture")
        return
    folder = f"{datetime.now():%Y%m%d_%H%M%S}_{safe(name)}"
    d = WORK / folder
    d.mkdir(parents=True, exist_ok=True)
    trigger = ["-s"] if MODE == "layer" else ["--timelapse", str(INTERVAL * 1000)]
    cmd = ["rpicam-still", "-n", "-t", "0", *trigger,
           "--width", str(WIDTH), "--height", str(HEIGHT), "-q", "90",
           "--autofocus-mode", "manual", "--lens-position", str(LENS),
           "-o", str(d / "f%06d.jpg")]
    if ROTATE == 180:
        cmd += ["--hflip", "--vflip"]
    rec.update(proc=subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
               dir=d, name=folder, shots=0, ready_at=time.monotonic() + 5)
    if MODE == "layer":
        w = LayerWatcher(lambda n: shoot(f"couche {n}"))
        rec["watch"] = w
        w.start()
        # première photo dès que la caméra est prête
        threading.Timer(6, shoot).start()
    log(f"capture démarrée (mode {MODE}) ->", d)


def halt_capture():
    """Arrête rpicam-still ; retourne le dossier d'images (ou None)."""
    p, d, w = rec["proc"], rec["dir"], rec["watch"]
    if not p:
        return None
    if w:
        w.stop()
    if MODE == "layer":
        shoot("fin")                 # dernière photo : la pièce terminée
        time.sleep(3)
        if rec["shots"]:
            log(f"{rec['shots']} photo(s) prise(s)")
    with shot_lock:
        rec.update(proc=None, dir=None, name=None, watch=None)
    # en mode signal, rpicam-still ne s'arrête qu'avec SIGUSR2
    p.send_signal(signal.SIGUSR2 if MODE == "layer" else signal.SIGINT)
    try:
        p.wait(timeout=15)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    return d


def encode(d):
    """Assemble les images d'un dossier en MP4 puis supprime les images."""
    frames = sorted(d.glob("f*.jpg"))
    if len(frames) < 2:
        shutil.rmtree(d, ignore_errors=True)
        return
    VIDEOS.mkdir(parents=True, exist_ok=True)
    out = VIDEOS / f"{d.name}.mp4"
    log(f"encodage de {len(frames)} images -> {out.name}")
    # Le Pi Zero 2 W n'a que 512 Mo : ffmpeg peut être tué par manque de mémoire (OOM).
    # On limite ses fils d'exécution et on réessaie ; les images restent en cas d'échec.
    for attempt in range(1, 4):
        r = subprocess.run(["nice", "-n", "10", "ffmpeg", "-y", "-loglevel", "error",
                            "-threads", "1", "-framerate", str(FPS), "-i", str(d / "f%06d.jpg"),
                            "-vf", f"scale={VIDEO_W}:-2",
                            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
                            "-pix_fmt", "yuv420p",
                            "-x264-params", "rc-lookahead=0:ref=1:bframes=0:sync-lookahead=0:threads=1",
                            "-movflags", "+faststart", str(out)])
        if r.returncode == 0:
            log("vidéo créée :", out)
            shutil.rmtree(d, ignore_errors=True)
            return
        out.unlink(missing_ok=True)                # pas de fichier MP4 incomplet
        log(f"ffmpeg a échoué (essai {attempt}/3, code {r.returncode})")
        time.sleep(20)
    log("encodage abandonné, images conservées dans", d)


def finish_capture():
    d = halt_capture()
    if d:
        log("capture arrêtée")
        threading.Thread(target=encode, args=(d,), daemon=True).start()


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: stop_flag.set())
    signal.signal(signal.SIGINT, lambda *_: stop_flag.set())
    # images restées d'une coupure : on en refait une vidéo (en tâche de fond)
    for d in sorted(WORK.iterdir()):
        if d.is_dir():
            threading.Thread(target=encode, args=(d,), daemon=True).start()
    last, fails = None, 0
    while not stop_flag.is_set():
        w = rec["watch"]
        if w:
            # mode layer en cours : l'état vient de la connexion ouverte, pas de sondage
            if w.state != last:
                log("état imprimante :", w.state)
                last = w.state
            if w.state in STOP_STATES:
                finish_capture()
            elif time.monotonic() - w.last_msg > SILENCE_S:
                log(f"imprimante muette depuis {SILENCE_S} s, arrêt de la capture")
                finish_capture()
            elif shutil.disk_usage(WORK.parent).free / 1e9 < MIN_FREE_GB:
                log("disque presque plein, arrêt de la capture")
                finish_capture()
            stop_flag.wait(2)
            continue
        res = poll_state()
        if res is None:
            fails += 1
            if fails in (1, FAIL_LIMIT):
                log(f"imprimante injoignable ({fails} lecture(s) ratée(s))")
            if rec["proc"] and fails >= FAIL_LIMIT:
                finish_capture()
        else:
            fails = 0
            state, name = res
            if state != last:
                log("état imprimante :", state, "-", name)
                last = state
            if state in START_STATES:
                start_capture(name)
            elif state in STOP_STATES:
                finish_capture()
        if rec["proc"] and shutil.disk_usage(WORK.parent).free / 1e9 < MIN_FREE_GB:
            log("disque presque plein, arrêt de la capture")
            finish_capture()
        stop_flag.wait(POLL)
    # arrêt demandé (service stoppé, redémarrage) : on garde les images, vidéo au prochain démarrage
    halt_capture()


if __name__ == "__main__":
    main()
