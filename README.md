# HomeOS File Transfer

Spooler Python qui surveille des dossiers locaux et transfère automatiquement leur contenu vers un NAS. Conçu pour tourner sur un petit hardware (Raspberry Pi, ou tout Linux amd64/arm64), sans droits root, sans montage réseau.

---

## Fonctionnement

- Chaque **job** mappe un dossier local vers un chemin distant sur le NAS (`/NomDuPartage/sous/dossier`).
- Un fichier n'est transféré que s'il est **stable** : son `mtime` n'a pas changé depuis `STABILITY_SECONDS` secondes, son extension n'est pas dans la liste de temporaires (`.part`, `.tmp`, `.crdownload`…), et aucun fichier `*.lock` n'est présent dans son dossier.
- Après un upload réussi : le fichier est **déplacé** dans `.homeos_sent/` (ou **supprimé** si `delete_after: true`).
- En cas d'échec réseau : le fichier reste en place et sera retenté au prochain scan. Le spooler ne crashe jamais.
- Côté NAS, l'écriture est atomique (SMB) : upload vers `<nom>.part` puis renommage. Un fichier existant du même nom est remplacé.

### Mode `backup` (sauvegarde régulière)

Un job avec `"mode": "backup"` envoie ses fichiers toutes les `interval` secondes **sans jamais toucher à la source** (pas de déplacement, pas de suppression). Utile pour sauvegarder une base de données qui continue d'être utilisée.

- Le fichier distant est écrasé à chaque envoi (une seule version sur le NAS ; pour un historique, utiliser les snapshots Btrfs / Hyper Backup du Synology).
- Un fichier inchangé depuis le dernier envoi réussi n'est pas renvoyé (l'état est gardé en mémoire : tout est renvoyé une fois au redémarrage).
- Les **bases SQLite** (détectées par leur en-tête, quelle que soit l'extension) sont copiées via un snapshot cohérent (API `backup` de SQLite), qui inclut le contenu du `-wal` et ne bloque pas l'application qui écrit dedans. Les fichiers `-wal`, `-shm` et `-journal` ne sont pas envoyés séparément. Le dossier doit être accessible en écriture (pas de montage `:ro`) : un lecteur SQLite en mode WAL doit pouvoir écrire le `-shm`.
- Les autres fichiers doivent être stables (`STABILITY_SECONDS`) pour être envoyés, comme en mode normal.
- En cas d'échec, le job est retenté après `SCAN_INTERVAL` au lieu d'attendre `interval`.
- `delete_after` est interdit dans ce mode (erreur au démarrage).

---

## Installation locale

```bash
git clone <url-du-dépôt>
cd file_transfer
python -m venv .venv && source .venv/bin/activate # opt
pip install -r requirements.txt
cp config.example.py config.py   # puis éditer config.py
```

### Lancer le spooler

```bash
# Boucle continue (scan toutes les SCAN_INTERVAL secondes)
python filetransfer_sync.py

# Un seul scan (pour cron ou systemd timer)
python filetransfer_sync.py --once
```

---

## Configuration (`config.py`)

Copier `config.example.py` en `config.py` (gitignored) et remplir les champs :

```python
NAS_HOST = "192.168.1.50"       # IP ou nom d'hôte du NAS
NAS_USER = "user"               # compte non-admin avec droits R/W
NAS_PASS = ""                    # optionnel, voir ci-dessous

TRANSPORT = "smb"               # "smb" ou "filestation"
NAS_PORT  = 5000                # pour filestation uniquement
NAS_HTTPS = False               # pour filestation uniquement

STABILITY_SECONDS = 15          # attente avant de considérer un fichier stable
SCAN_INTERVAL     = 30          # intervalle entre deux scans (mode boucle)

SYNC_JOBS = [
    {
        "name": "music",
        "local": "local_folder",
        "remote": "/remote_folder",         # nom du partage Synology
        "delete_after": False,              # False = déplacer vers .homeos_sent/
        "ignore_ext": [".tmp"]
    },
    {
        "name": "sensors_db",
        "local": "/data/sensors_db",
        "remote": "/backup/sensors",
        "mode": "backup",                   # sauvegarde régulière, source conservée
        "interval": 3600,                   # toutes les heures
    },
]
```

| Clé de job | Défaut | Description |
|---|---|---|
| `name` | — | Nom affiché dans les logs |
| `local` | — | Dossier local surveillé, ou fichier unique en mode `backup` (voir ci-dessous) |
| `remote` | — | Dossier distant (`/Partage/sous/dossier`) |
| `mode` | `spool` | `spool` (transfert puis libération) ou `backup` (copie régulière) |
| `interval` | — | Période en secondes, obligatoire en mode `backup` |
| `delete_after` | `false` | `spool` uniquement : supprimer au lieu de déplacer vers `.homeos_sent/` |
| `ignore_ext` | `.part .tmp .crdownload .partial` | Extensions ignorées |

### Sauvegarde d'un fichier unique

En mode `backup`, `local` peut désigner directement un fichier (ex : une base SQLite).
Il est envoyé sous son nom dans `remote`.

```python
{
    "name": "save main db",
    "local": "/data/dashboard_data/cache.db",
    "remote": "/backup/databroker",
    "mode": "backup",
    "interval": 3600,
},
```

> Sous Docker, monter le **dossier** de la base plutôt que le fichier seul : en mode WAL, les
> dernières écritures sont dans `cache.db-wal` (à côté de la base), et un fichier monté seul
> reste lié à l'ancien inode si l'application le remplace.

### Mot de passe du NAS

Si la variable d'environnement `NAS_PASS` est définie, elle a priorité sur la valeur de `config.py`.
En production, laisser `NAS_PASS` vide dans `config.py` et injecter le mot de passe via l'environnement
(voir [Docker Compose](#docker-compose)). `NAS_PASS` dans `config.py` reste utilisable pour un usage local.

---

## Docker

### Build manuel

```bash
docker build -t homeos-file-transfer .
```

### Lancer le container

```bash
docker run -d \
  -e NAS_HOST=192.168.1.50 \
  -e NAS_USER=homeos \
  -e NAS_PASS=mot_de_passe \
  -e SYNC_JOBS='[{"name":"music","local":"/data/music","remote":"/music","delete_after":false}]' \
  -v /chemin/local/music:/data/music \
  homeos-file-transfer
```

Sans `config.py`, le container lit sa configuration depuis les variables d'environnement suivantes :

| Variable | Obligatoire | Défaut | Description |
|---|---|---|---|
| `NAS_HOST` | oui | — | IP ou nom d'hôte du NAS |
| `NAS_USER` | oui | — | Utilisateur NAS |
| `NAS_PASS` | oui | — | Mot de passe |
| `SYNC_JOBS` | oui | — | JSON (tableau de jobs, voir exemple ci-dessus) |
| `TRANSPORT` | non | `smb` | `smb` ou `filestation` |
| `NAS_PORT` | non | `5000` | Port DSM (filestation uniquement) |
| `NAS_HTTPS` | non | `false` | HTTPS pour filestation |
| `STABILITY_SECONDS` | non | `15` | Délai de stabilité en secondes |
| `SCAN_INTERVAL` | non | `30` | Intervalle de scan en secondes |

### Docker Compose

Configuration recommandée en production : `config.py` monté en lecture seule (sans mot de passe)
et `NAS_PASS` fourni par un fichier `.env` (gitignored, exclu de l'image).

```bash
echo 'NAS_PASS=mot_de_passe' > .env
chmod 600 .env
```

```yaml
services:
  file-transfer:
    build: .
    restart: unless-stopped
    env_file: .env
    volumes:
      - ./config.py:/app/config.py:ro
      - /chemin/local/music:/data/music
```


---

## Structure du dépôt

```
.
├── filetransfer_sync.py      # Script principal
├── config.example.py         # Modèle de configuration (à copier en config.py)
├── requirements.txt          # Dépendances Python
├── Dockerfile
├── .dockerignore
├── .gitignore
└── .github/
    └── workflows/
        └── docker-build.yml  # Build multi-arch + push GHCR
```
