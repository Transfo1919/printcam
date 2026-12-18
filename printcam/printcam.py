#!/usr/bin/env python3
"""Filme l'imprimante Bambu A1 : timelapse pendant l'impression, vidéo MP4 à la fin.

Hors impression, l'état est lu par de COURTES connexions MQTT (toutes les poll_s secondes).
Deux méthodes de prise de vue, jamais en même temps :
  - par couche : une photo à chaque nouvelle couche (bien pour les pièces hautes) ;
  - par temps  : une photo toutes les interval_s secondes (bien pour les pièces de peu de couches).
Config "mode" :
  - "auto"  : choisit selon le nombre total de couches annoncé par l'imprimante :
              <= seuil_couches (50) -> par temps, au-delà -> par couche ;
  - "layer" : toujours par couche ;  "time" : toujours par temps.
Pendant l'impression, une connexion MQTT reste ouverte (couche et nombre total de couches en
direct, mises à jour ~toutes les 2 s). rpicam-still tourne en mode signal : chaque SIGUSR1 = une photo.
À la fin d'une impression réussie, un court clip vidéo de la pièce terminée (<nom>_fin.mp4)
et une fiche <nom>.json (nom, durées, couches, filaments utilisés...) sont posés à côté de la vidéo.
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
MODE = CFG.get("mode", "auto")                 # "auto", "layer" (photo par couche) ou "time"
SEUIL = int(CFG.get("seuil_couches", 50))      # mode auto : au-delà, une photo par couche
SILENCE_S = int(CFG.get("silence_s", 180))     # sans nouvelles depuis X s pendant l'impression = injoignable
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
CLIP_S = int(CFG.get("clip_fin_s", 10))        # durée du clip de la pièce terminée (0 = pas de clip)
CLIP_DELAI = int(CFG.get("clip_delai_s", 5))   # attente après la fin, le temps que l'imprimante se range

START_STATES = {"RUNNING"}
STOP_STATES = {"FINISH", "IDLE", "FAILED"}     # PAUSE : on continue de filmer

stop_flag = threading.Event()
rec = {"proc": None, "dir": None, "name": None, "watch": None, "method": None, "shots": 0,
       "ready_at": 0.0, "debut": None}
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
    appelle on_total(n) dès que le nombre total de couches est connu, et on_layer(n) à
    chaque nouvelle couche. paho se reconnecte tout seul."""

    def __init__(self, on_layer, on_total):
        self.on_layer = on_layer
        self.on_total = on_total
        self.state = "RUNNING"
        self.layer = None
        self.total = None
        self.last_msg = time.monotonic()
        self.nom = None
        self.estimation = None        # minutes annoncées par l'imprimante au début
        self.bobines = {}             # numéro de bobine -> {"type", "couleur"}
        self.utilisees = []           # bobines vues en cours d'utilisation, dans l'ordre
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
        t = p.get("total_layer_num")
        if isinstance(t, int) and t > 0 and self.total is None:
            self.total = t
            self.on_total(t)
        if p.get("subtask_name"):
            self.nom = p["subtask_name"]
        r = p.get("mc_remaining_time")
        if isinstance(r, int) and r > 0 and self.estimation is None:
            self.estimation = r
        self._filaments(p)
        n = p.get("layer_num")
        if isinstance(n, int):
            if self.layer is not None and n > self.layer:
                self.on_layer(n)
            self.layer = n

    def _filaments(self, p):
        ams = p.get("ams") or {}
        for unite in ams.get("ams") or []:
            for t in unite.get("tray") or []:
                if t.get("tray_type"):
                    num = int(unite.get("id", 0)) * 4 + int(t.get("id", 0))
                    self.bobines[num] = {"type": t["tray_type"], "couleur": t.get("tray_color", "")}
        vt = p.get("vt_tray") or {}
        if vt.get("tray_type"):
            self.bobines[254] = {"type": vt["tray_type"], "couleur": vt.get("tray_color", "")}
        now = ams.get("tray_now")
        if now is not None and str(now).isdigit() and int(now) != 255:
            if int(now) not in self.utilisees:
                self.utilisees.append(int(now))

    def fiche(self):
        """Filaments utilisés : [{"bobine", "type", "couleur"}] (couleur en #RRGGBB)."""
        out = []
        for num in self.utilisees:
            b = self.bobines.get(num, {})
            coul = b.get("couleur", "")
            out.append({"bobine": "externe" if num == 254 else f"AMS {num // 4 + 1}-{num % 4 + 1}",
                        "type": b.get("type", ""),
                        "couleur": "#" + coul[:6] if len(coul) >= 6 else ""})
        return out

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
    """Demande une photo à rpicam-still (SIGUSR1)."""
    with shot_lock:
        p = rec["proc"]
        # avant que rpicam-still soit prêt, SIGUSR1 le tuerait : on ignore
        if not p or p.poll() is not None or time.monotonic() < rec["ready_at"]:
            return
        os.kill(p.pid, signal.SIGUSR1)
        rec["shots"] += 1


def choose(total):
    """Choisit la méthode une seule fois, d'après le nombre total de couches."""
    if rec["method"]:
        return
    if MODE == "auto":
        rec["method"] = "layer" if total > SEUIL else "time"
        log(f"{total} couches (seuil {SEUIL}) : une photo",
            "par couche" if rec["method"] == "layer" else f"toutes les {INTERVAL} s")
    else:
        rec["method"] = MODE


def on_layer(n):
    if rec["method"] == "layer":
        shoot(f"couche {n}")


def time_loop(proc):
    """Méthode par temps : une photo toutes les INTERVAL secondes, tant que la capture dure.
    Si le nombre de couches n'est toujours pas connu après 5 min, on passe par temps."""
    debut = time.monotonic()
    while rec["proc"] is proc and not stop_flag.is_set():
        if rec["method"] is None and time.monotonic() - debut > 300:
            rec["method"] = "time"
            log(f"nombre de couches inconnu : une photo toutes les {INTERVAL} s")
        if rec["method"] == "time":
            shoot("temps")
        stop_flag.wait(INTERVAL)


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
    cmd = ["rpicam-still", "-n", "-t", "0", "-s",
           "--width", str(WIDTH), "--height", str(HEIGHT), "-q", "90",
           "--autofocus-mode", "manual", "--lens-position", str(LENS),
           "-o", str(d / "f%06d.jpg")]
    if ROTATE == 180:
        cmd += ["--hflip", "--vflip"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rec.update(proc=proc, dir=d, name=folder, shots=0, ready_at=time.monotonic() + 5,
               method=None if MODE == "auto" else MODE, debut=datetime.now())
    w = LayerWatcher(on_layer, choose)
    rec["watch"] = w
    w.start()
    # première photo dès que la caméra est prête
    threading.Timer(6, shoot).start()
    threading.Thread(target=time_loop, args=(proc,), daemon=True).start()
    log(f"capture démarrée (mode {MODE}) ->", d)


def write_meta(d, w, etat):
    """Fiche de l'impression, gardée dans le dossier d'images jusqu'à l'encodage."""
    fin, debut = datetime.now(), rec["debut"] or datetime.now()
    meta = {
        "nom": (w.nom if w else None) or rec["name"],
        "debut": debut.isoformat(timespec="seconds"),
        "fin": fin.isoformat(timespec="seconds"),
        "duree_min": round((fin - debut).total_seconds() / 60),
        "estimation_min": w.estimation if w else None,
        "etat": etat,
        "couches": w.total if w else None,
        "derniere_couche": w.layer if w else None,
        "methode": rec["method"],
        "photos": rec["shots"],
        "fps": FPS,
        "filaments": w.fiche() if w else [],
    }
    try:
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    except OSError as e:
        log("fiche non écrite :", e)


def halt_capture(etat=None):
    """Arrête rpicam-still ; retourne le dossier d'images (ou None)."""
    p, d, w = rec["proc"], rec["dir"], rec["watch"]
    if not p:
        return None
    if w:
        w.stop()
    shoot("fin")                     # dernière photo : la pièce terminée
    time.sleep(3)
    if rec["shots"]:
        log(f"{rec['shots']} photo(s) prise(s)")
    write_meta(d, w, etat or (w.state if w else None))
    with shot_lock:
        rec.update(proc=None, dir=None, name=None, watch=None, method=None, debut=None)
    # en mode signal, rpicam-still ne s'arrête qu'avec SIGUSR2
    p.send_signal(signal.SIGUSR2)
    try:
        p.wait(timeout=15)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    return d


def record_clip(d):
    """Filme la pièce terminée quelques secondes (la caméra vient d'être libérée)."""
    time.sleep(CLIP_DELAI)
    cmd = ["rpicam-vid", "-n", "-t", str(CLIP_S * 1000),
           "--width", "1280", "--height", "720", "--framerate", "30",
           "--autofocus-mode", "manual", "--lens-position", str(LENS),
           "--codec", "h264", "-o", str(d / "fin.h264")]
    if ROTATE == 180:
        cmd += ["--hflip", "--vflip"]
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=CLIP_S + 60)
    log("clip de fin filmé" if r.returncode == 0 else f"clip de fin raté (code {r.returncode})")


def finish_extras(d, base):
    """Clip de fin (fin.h264 -> <nom>_fin.mp4) et fiche (meta.json -> <nom>.json)."""
    clip = None
    h264 = d / "fin.h264"
    if h264.exists() and h264.stat().st_size > 0:
        out = VIDEOS / f"{base}_fin.mp4"
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", "30",
                            "-i", str(h264), "-c", "copy", "-movflags", "+faststart", str(out)])
        if r.returncode == 0:
            clip = out.name
        else:
            out.unlink(missing_ok=True)
    m = d / "meta.json"
    if m.exists():
        try:
            meta = json.loads(m.read_text())
        except ValueError:
            meta = {}
        meta.update(video=f"{base}.mp4", clip_fin=clip)
        (VIDEOS / f"{base}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))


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
            finish_extras(d, d.name)
            shutil.rmtree(d, ignore_errors=True)
            return
        out.unlink(missing_ok=True)                # pas de fichier MP4 incomplet
        log(f"ffmpeg a échoué (essai {attempt}/3, code {r.returncode})")
        time.sleep(20)
    log("encodage abandonné, images conservées dans", d)


def finish_capture(etat=None):
    d = halt_capture(etat)
    if d:
        log("capture arrêtée")

        def suite():
            if etat == "FINISH" and CLIP_S > 0:
                try:
                    record_clip(d)
                except Exception as e:     # le clip ne doit jamais empêcher la vidéo
                    log("clip de fin raté :", e)
            encode(d)
        threading.Thread(target=suite, daemon=True).start()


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
            # capture en cours : l'état vient de la connexion ouverte, pas de sondage
            if w.state != last:
                log("état imprimante :", w.state)
                last = w.state
            if w.state in STOP_STATES:
                finish_capture(w.state)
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
                finish_capture(state)
        if rec["proc"] and shutil.disk_usage(WORK.parent).free / 1e9 < MIN_FREE_GB:
            log("disque presque plein, arrêt de la capture")
            finish_capture()
        stop_flag.wait(POLL)
    # arrêt demandé (service stoppé, redémarrage) : on garde les images, vidéo au prochain démarrage
    halt_capture()


if __name__ == "__main__":
    main()
