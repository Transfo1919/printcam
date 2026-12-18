# Printcam : timelapse automatique d'une Bambu Lab A1 avec un Raspberry Pi

Un Raspberry Pi Zero 2 W et sa caméra filment l'imprimante 3D. Quand une impression démarre, le Pi prend des photos : une par couche pour les pièces hautes, une toutes les 10 s pour les pièces basses. À la fin, il monte les photos en vidéo MP4. Sans aucune action de ta part.

<p align="center">
  <img src="docs/img/timelapse.gif" alt="Timelapse d'une impression généré par printcam" width="420">
</p>

En plus du timelapse :

- **un direct vidéo** (WebRTC, latence inférieure à une seconde) pour surveiller l'impression depuis le téléphone ;
- **les vidéos accessibles partout** : navigateur web, partage réseau Windows, appli Android ;
- **aucun port ouvert sur la box** : l'accès à distance passe par [Tailscale](https://tailscale.com).

| Début | Milieu | Fin |
|---|---|---|
| ![](docs/img/timelapse_debut.jpg) | ![](docs/img/timelapse_milieu.jpg) | ![](docs/img/timelapse_fin.jpg) |

*Images extraites d'un timelapse réel (environ 12 h d'impression résumées en 2 min 20, en mode « time »).*

---

## Sommaire

1. [Matériel](#matériel)
2. [Architecture](#architecture)
3. [Fonctionnement](#fonctionnement)
4. [Installation](#installation)
5. [Configuration](#configuration)
6. [Direct vidéo (MediaMTX)](#direct-vidéo-mediamtx)
7. [Récupérer les vidéos](#récupérer-les-vidéos)
8. [Dépannage](#dépannage)
9. [Limites connues](#limites-connues)

---

## Matériel

| Élément | Détail |
|---|---|
| Imprimante | Bambu Lab A1, **mode LAN activé** (pour le code d'accès) |
| Ordinateur | Raspberry Pi Zero 2 W (512 Mo de RAM) |
| Caméra | Raspberry Pi Camera Module 3 (capteur IMX708), avec une nappe CSI adaptée au Zero |
| Système | Raspberry Pi OS Lite (Debian 13 « trixie »), sans bureau |
| Stockage | carte microSD : compter environ 5 à 70 Mo par vidéo |

La caméra est placée à environ 25 cm du plateau. La mise au point est **fixe** (`lens_position: 4`, soit 4 dioptries ≈ 25 cm). Sans ça, l'autofocus fait « pomper » l'image d'une photo à l'autre.

<p align="center">
  <img src="docs/img/live_frame.jpg" alt="Vue de la caméra pendant une impression" width="640"><br>
  <em>Ce que voit la caméra : une photo prise pendant une impression.</em>
</p>

---

## Architecture

![Architecture](docs/img/architecture.png)

Trois services tournent sur le Pi :

| Service | Rôle | Port |
|---|---|---|
| `printcam.service` | suit l'impression, prend les photos, fabrique le MP4 | — |
| `mediamtx.service` | direct vidéo de la caméra | 8889 (WebRTC), 8888 (HLS) |
| `filebrowser.service` | parcourir et télécharger les vidéos depuis un navigateur | 8081 |

Un partage **Samba** sert aussi le dossier des vidéos pour l'ouvrir directement dans l'explorateur Windows.

> **Une seule caméra pour deux usages.** Le module caméra ne peut être utilisé que par un programme à la fois. Pendant une capture, le direct MediaMTX ne fonctionne donc pas. C'est pourquoi MediaMTX n'allume la caméra qu'à la demande (`sourceOnDemand`) et la libère 15 s après la fermeture du lecteur.

> 📝 Les schémas sont faits avec [draw.io](https://app.diagrams.net). Les sources se trouvent dans [`docs/diagrams/`](docs/diagrams) et s'ouvrent directement dans draw.io ou dans l'extension VS Code « Draw.io Integration ».

---

## Fonctionnement

### Le cycle d'une impression

![Cycle d'une impression](docs/img/cycle.png)

L'imprimante A1 publie son état sur un **broker MQTT** (port 8883, en TLS), sur le topic `device/<numéro de série>/report`. Le champ `gcode_state` vaut par exemple `IDLE`, `PREPARE`, `RUNNING`, `PAUSE` ou `FINISH`.

1. **Veille.** Toutes les 30 s, `printcam.py` ouvre une connexion MQTT, demande l'état complet (`pushall`), lit `gcode_state`, puis se **déconnecte**.
   Pourquoi pas une connexion permanente ? En veille, elle empêchait Bambu Studio de se connecter à l'imprimante. Les connexions courtes évitent ce conflit.
2. **Capture.** Dès que l'état passe à `RUNNING`, le script lance `rpicam-still` et commence à prendre des photos. Une pause (`PAUSE`) n'interrompt pas la capture.
3. **Arrêt.** La capture s'arrête quand l'état devient `FINISH`, `IDLE` ou `FAILED`, quand l'imprimante ne répond plus, ou quand il reste moins de 2 Go sur la carte SD.
4. **Encodage.** `ffmpeg` assemble les photos en MP4 (30 images/s, 1280 px de large), dans `~/videos/AAAAMMJJ_HHMMSS_<nom de l'impression>.mp4`. Les photos sont ensuite supprimées.
5. **Clip de fin et fiche.** Si l'impression s'est terminée normalement (`FINISH`), le Pi attend 5 s puis filme 10 s de la pièce terminée avec `rpicam-vid` : `<nom>_fin.mp4` (1280 × 720). Dans tous les cas, il écrit à côté de la vidéo une fiche `<nom>.json` avec ce que l'imprimante a annoncé :

   ```json
   {"nom": "Hello_Kitty_1_project", "duree_min": 26, "estimation_min": 26, "etat": "FINISH",
    "couches": 11, "methode": "time", "photos": 157,
    "filaments": [{"bobine": "AMS 1-3", "type": "PLA", "couleur": "#F6DA5A"}],
    "video": "….mp4", "clip_fin": "…_fin.mp4"}
   ```

   Les filaments sont les bobines vues en cours d'utilisation pendant l'impression (`ams.tray_now`). Ces fichiers servent à monter des Shorts automatiquement.

### Deux méthodes, choisies selon la hauteur de la pièce

| Pièce | Méthode | Pourquoi |
|---|---|---|
| **50 couches ou moins** | une photo toutes les `interval_s` (10 s) | peu de couches donneraient une vidéo de quelques images seulement |
| **plus de 50 couches** | une photo par couche | la pièce « pousse » couche après couche, sans images en double |

![Mode auto : choix de la méthode selon le nombre de couches](docs/img/mode-auto.png)

C'est le mode **« auto »**, par défaut. Les deux méthodes ne tournent jamais en même temps : le choix est fait une seule fois, dès que l'imprimante annonce le nombre total de couches (`total_layer_num`), et noté dans le journal. Le seuil se règle avec `seuil_couches`. Si le nombre de couches n'arrive pas dans les 5 minutes, la capture passe en photo toutes les 10 s.

- Pendant l'impression **seulement**, une connexion MQTT reste ouverte (classe `LayerWatcher`). L'imprimante y envoie le numéro de couche `layer_num` et le total `total_layer_num` environ toutes les 2 s.
- `rpicam-still` tourne en continu en **mode signal** (`-s`) : la caméra reste allumée et réglée, et chaque signal `SIGUSR1` déclenche une photo immédiatement. C'est le programme qui envoie les signaux : à chaque nouvelle couche, ou toutes les `interval_s` secondes, selon la méthode choisie.
- À la fin, une dernière photo montre la pièce terminée, puis `SIGUSR2` arrête `rpicam-still`.

Pour forcer une méthode : `"mode": "layer"` (toujours par couche) ou `"mode": "time"` (toujours par temps).

La méthode par couche, en détail :

![Méthode par couche](docs/img/mode-couche.png)

### Robustesse

- **Peu de mémoire (512 Mo).** `ffmpeg` tourne avec un seul fil, en priorité basse (`nice`), avec le preset `ultrafast` et sans images B. S'il est tué par manque de mémoire, il réessaie jusqu'à 3 fois et garde les photos en cas d'échec.
- **Coupure de courant ou redémarrage.** Les photos d'une capture interrompue restent dans `~/printcam_frames/`. Au démarrage suivant, le service les encode automatiquement.
- **Imprimante injoignable.** Après 10 lectures ratées d'affilée en veille, ou 180 s sans message pendant l'impression, la capture en cours est arrêtée puis encodée.
- **Service systemd.** Avec `Restart=always`, le script repart tout seul s'il plante.

---

## Installation

### 1. Préparer le Pi

Installer Raspberry Pi OS Lite, activer SSH, brancher la caméra, puis vérifier qu'elle est détectée :

```bash
rpicam-hello --list-cameras
# 0 : imx708 [4608x2592 10-bit] ...
```

### 2. Récupérer les identifiants de l'imprimante

Sur l'écran de l'A1 : **Paramètres → Réseau → Mode LAN uniquement**. Note :

- l'**adresse IP** de l'imprimante ;
- le **code d'accès** (8 caractères) ;
- le **numéro de série** (Paramètres → Appareil, ou dans Bambu Studio).

> 💡 Réserve l'adresse IP de l'imprimante dans le DHCP de ta box. Sinon elle peut changer, et printcam ne la trouvera plus.

### 3. Installer printcam

```bash
git clone https://github.com/<toi>/printcam.git
cd printcam
./install.sh
```

Le script installe `python3-paho-mqtt`, `ffmpeg` et `rpicam-apps`, copie `printcam.py` dans `~/printcam/`, crée `config.json` à partir de l'exemple et active le service.

### 4. Remplir la configuration et démarrer

```bash
nano ~/printcam/config.json     # ip, serial, access_code
sudo systemctl start printcam
journalctl -u printcam -f       # suivre le journal
```

Exemple de journal pendant une impression :

```
état imprimante : PREPARE - rail_manuel
état imprimante : RUNNING - rail_manuel
capture démarrée (mode auto) -> /home/pi/printcam_frames/20261214_220029_rail_manuel
412 couches (seuil 50) : une photo par couche
état imprimante : FINISH
412 photo(s) prise(s)
capture arrêtée
encodage de 412 images -> 20261214_220029_rail_manuel.mp4
vidéo créée : /home/pi/videos/20261214_220029_rail_manuel.mp4
```

---

## Configuration

Toutes les options se règlent dans `~/printcam/config.json` (voir [`config.example.json`](printcam/config.example.json)) :

| Clé | Défaut | Rôle |
|---|---|---|
| `ip` | — | adresse IP de l'imprimante |
| `serial` | — | numéro de série de l'imprimante |
| `access_code` | — | code d'accès du mode LAN |
| `mode` | `auto` | `auto` = choisit selon `seuil_couches`, `layer` = toujours une photo par couche, `time` = toujours une photo toutes les `interval_s` |
| `seuil_couches` | 50 | mode auto : au-delà de ce nombre de couches, une photo par couche ; sinon une photo toutes les `interval_s` |
| `poll_s` | 30 | secondes entre deux lectures de l'état en veille |
| `silence_s` | 180 | arrêt si l'imprimante est muette depuis ce délai pendant l'impression |
| `interval_s` | 10 | secondes entre deux photos, avec la méthode par temps |
| `fps` | 30 | images par seconde de la vidéo finale |
| `width` / `height` | 1920 / 1080 | résolution des photos |
| `video_width` | 1280 | largeur de la vidéo (la hauteur suit) |
| `lens_position` | 4.0 | mise au point en dioptries (0 = infini, 4 ≈ 25 cm, 10 ≈ 10 cm) |
| `rotate` | 0 | `180` si la caméra est montée à l'envers |
| `videos_dir` | `~/videos` | dossier des vidéos finales |
| `work_dir` | `~/printcam_frames` | dossier temporaire des photos |
| `min_free_gb` | 2 | espace disque minimum pour filmer |
| `fail_limit` | 10 | lectures ratées d'affilée avant d'arrêter la capture |
| `clip_fin_s` | 10 | durée du clip de la pièce terminée (`0` = pas de clip) |
| `clip_delai_s` | 5 | attente entre la fin de l'impression et le clip |

`config.json` contient le code d'accès de l'imprimante. Il est exclu du dépôt par `.gitignore` et l'installation le crée avec les droits `600`.

---

## Direct vidéo (MediaMTX)

1. Télécharge la version **arm64** de [MediaMTX](https://github.com/bluenviron/mediamtx/releases) dans `~/mediamtx/`.
2. Copie [`mediamtx/mediamtx.yml`](mediamtx/mediamtx.yml) à côté, puis renseigne tes adresses dans `webrtcAdditionalHosts` et change le mot de passe.
3. Installe [`systemd/mediamtx.service`](systemd/mediamtx.service) en remplaçant `pi` par ton utilisateur.

Le direct est ensuite disponible à `http://<pi>:8889/cam/` (WebRTC) ou `http://<pi>:8888/cam/` (HLS). Il est en 1280×720 à 15 images/s, ce que le Zero 2 W encode sans difficulté.

---

## Récupérer les vidéos

| Moyen | Adresse | Utilisation |
|---|---|---|
| **File Browser** | `http://<pi>:8081` | depuis n'importe quel navigateur, téléphone compris |
| **Samba** | `\\<pi>\videos` | depuis l'explorateur Windows, comme un dossier normal |
| **Appli Android** | — | « Imprimante 3D » : affiche le direct et les vidéos (WebView sur les deux pages ci-dessus) |
| **SSH / scp** | `scp pi@<pi>:videos/*.mp4 .` | pour les scripts |

Exemple de partage Samba (`/etc/samba/smb.conf`), limité au réseau local et à Tailscale :

```ini
[global]
   hosts allow = 100.64.0.0/10 192.168.1.0/24 127.0.0.1
   hosts deny  = 0.0.0.0/0

[videos]
   path = /home/pi/videos
   read only = no
   valid users = pi
```

```bash
sudo smbpasswd -a pi
sudo systemctl restart smbd
```

> ⚠️ Le projet File Browser est archivé et ne reçoit plus de correctifs de sécurité. Garde-le derrière Tailscale, jamais exposé sur Internet.

### Accès à distance avec Tailscale

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Avec Tailscale installé sur le téléphone et le PC, le Pi est joignable partout par son adresse `100.x.y.z` ou son nom (`http://<nom-du-pi>:8889/cam/`), sans rien ouvrir sur la box.

---

## Dépannage

| Symptôme | Cause probable | Solution |
|---|---|---|
| `imprimante injoignable` dans le journal | l'IP de l'imprimante a changé (DHCP) | trouver la nouvelle IP (port 8883 ouvert sur le réseau), mettre `config.json` à jour, puis réserver l'IP dans la box |
| Le direct ne s'affiche pas | une capture est en cours | normal : une seule application à la fois peut utiliser la caméra |
| `ffmpeg a échoué (essai 1/3…)` | manque de mémoire pendant l'encodage | il réessaie seul ; sinon baisser `video_width` |
| Photos floues | mauvaise mise au point | ajuster `lens_position` (plus grand = plus près) |
| Image à l'envers | caméra montée retournée | `"rotate": 180` |
| Bambu Studio ne voit plus l'imprimante | un outil garde une connexion MQTT ouverte en permanence | vérifier qu'aucun autre programme (Home Assistant, script…) ne reste connecté à l'imprimante |

Pour trouver l'imprimante sur le réseau :

```bash
sudo apt install nmap
nmap -p 8883 --open 192.168.1.0/24
```

---

## Limites connues

- L'A1 envoie `layer_num` environ toutes les 2 s : sur des couches très rapides, une photo peut être sautée.
- Le seuil compte des **couches**, pas une durée : une pièce basse mais très large (beaucoup de temps par couche) reste en photo toutes les 10 s, ce qui est voulu ; une pièce de 51 couches très rapides passe en photo par couche.
- Il n'y a pas de G-code de « parking » de la tête avant chaque photo : la buse apparaît à différents endroits d'une image à l'autre. C'est un choix de simplicité ; parker la tête rallongerait l'impression.
- Pendant une impression, la connexion MQTT reste ouverte. Je n'ai pas encore vérifié que Bambu Studio peut toujours se connecter en local pendant ce temps.
- Le code source de l'appli Android n'est pas inclus dans ce dépôt.

---

## Arborescence

```
printcam/
├── printcam/
│   ├── printcam.py            # le script principal (un seul fichier)
│   └── config.example.json
├── systemd/                   # printcam, mediamtx, filebrowser
├── mediamtx/mediamtx.yml      # configuration du direct
├── docs/
│   ├── diagrams/*.drawio      # sources des schémas
│   └── img/                   # schémas exportés (architecture, cycle, mode auto, méthode par couche) et captures
└── install.sh
```

## Licence

[MIT](LICENSE)
