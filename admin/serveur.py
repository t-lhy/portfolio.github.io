#!/usr/bin/env python3
"""Outil local d'ajout et de modification de projets au portfolio (n'utilise que Python standard).

Lancement : double-clic sur « Ajouter un projet.command », ou python3 admin/serveur.py
Le serveur n'écoute que sur cet ordinateur. Il range les fichiers dans assets/ et
ajoute ou modifie le projet dans sketch.js.
"""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading, uuid, webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKETCH, ASSETS = ROOT / 'sketch.js', ROOT / 'assets'
PORT = int(os.environ.get('PORT', 8747))
VERSION = 5                            # à augmenter avec celle de index.html
MAX_UPLOAD = 95 * 1024 * 1024          # GitHub refuse les fichiers de 100 Mo et plus
EXTS = {'jpg', 'mp4', 'pdf'}
SECTIONS = {
    'projets':    ('GRAPHISME_PROJETS',  'graphisme'),
    'video':      ('VIDEO_PROJETS',      'video'),
    'eclectique': ('ECLECTIQUE_PROJETS', 'eclectique'),
}
UPLOADS = Path(tempfile.mkdtemp(prefix='portfolio-'))
LOCK = threading.Lock()


class Erreur(Exception):
    """Erreur à montrer telle quelle dans l'interface."""


def js(v):
    return json.dumps(v, ensure_ascii=False)


def bloc(src, nom):
    m = re.search(r'const ' + nom + r' = [\[{]\n(.*?)\n[\]}];', src, re.S)
    if not m:
        raise Erreur(f'{nom} est introuvable dans sketch.js')
    return m


def categories(src):
    vus = []
    for a, b in re.findall(r"""categorie: (?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)")""", bloc(src, 'GRAPHISME_PROJETS').group(1)):
        c = re.sub(r'\\(.)', r'\1', a or b)
        if c not in vus:
            vus.append(c)
    return vus


def youtube(url):
    m = re.search(r'(?:youtu\.be/|youtube(?:-nocookie)?\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|embed/|live/))([\w-]{11})(?![\w-])', url)
    if not m:
        raise Erreur("Ce lien YouTube n'est pas reconnu")
    return f'https://www.youtube.com/embed/{m.group(1)}?controls=1'


def lien_media(url):
    """Lien YouTube ou Instagram placé parmi les images. Les Shorts gardent leur adresse : ils sont verticaux."""
    m = re.match(r'https?://(?:www\.)?instagram\.com/(?:[\w.]+/)?(p|reel|tv)/([\w-]+)', url)
    if m:
        return f'https://www.instagram.com/{m.group(1)}/{m.group(2)}/'
    code = re.search(r'/embed/([\w-]{11})', youtube(url)).group(1)
    return 'https://www.youtube.com/' + ('shorts/' if '/shorts/' in url else 'watch?v=') + code


# ── Lecture des projets existants ────────────────────────────────────────────
VIDE = re.compile(r'(?:\s|//[^\n]*|/\*.*?\*/)*', re.S)
CHAINE = re.compile(r"""'((?:\\.|[^'\\\n])*)'|"((?:\\.|[^"\\\n])*)\"""", re.S)
ECHAP = {'n': '\n', 't': '\t', 'r': '\r', 'b': '\b', 'f': '\f', 'v': '\v', '0': '\0', '\n': ''}


def lire_valeur(src, i):
    """Lit une chaîne, une liste ou un objet JS. Renvoie (valeur, fin)."""
    i = VIDE.match(src, i).end()
    m = CHAINE.match(src, i)
    if m:
        brut = m.group(1) if m.group(1) is not None else m.group(2)
        return re.sub(r'\\(?:u([0-9a-fA-F]{4})|(.))', lambda e: chr(int(e.group(1), 16)) if e.group(1)
                      else ECHAP.get(e.group(2), e.group(2)), brut, flags=re.S), m.end()
    if src[i] == '[':
        liste, i = [], i + 1
        while True:
            i = VIDE.match(src, i).end()
            if src[i] == ']':
                return liste, i + 1
            v, i = lire_valeur(src, i)
            liste.append(v)
            i = virgule(src, i, ']')
    if src[i] == '{':
        champs, fin = lire_objet(src, i)
        return {k: v for k, v, _ in champs}, fin
    raise Erreur('Projet illisible dans sketch.js, vers : ' + src[i:i + 60])


def virgule(src, i, fin):
    i = VIDE.match(src, i).end()
    if src[i] == ',':
        return i + 1
    if src[i] != fin:
        raise Erreur('Projet illisible dans sketch.js, vers : ' + src[i:i + 60])
    return i


def lire_objet(src, i):
    """Lit { cle: valeur, … }. Renvoie ([(cle, valeur, texte d'origine)], fin)."""
    champs, i = [], i + 1
    while True:
        i = VIDE.match(src, i).end()
        if src[i] == '}':
            return champs, i + 1
        m = re.compile(r'(\w+)\s*:\s*').match(src, i)
        if not m:
            raise Erreur('Projet illisible dans sketch.js, vers : ' + src[i:i + 60])
        v, fin = lire_valeur(src, m.end())
        champs.append((m.group(1), v, src[m.end():fin]))
        i = virgule(src, fin, '}')


def projets(src, section):
    """Liste de (début, fin, champs) pour chaque projet de la section."""
    m = re.search(r'const ' + SECTIONS[section][0] + r' = \[', src)
    if not m:
        raise Erreur(SECTIONS[section][0] + ' est introuvable dans sketch.js')
    trouves, i = [], m.end()
    while True:
        i = VIDE.match(src, i).end()
        if src[i] == ']':
            return trouves
        if src[i] != '{':
            raise Erreur('Projet illisible dans sketch.js, vers : ' + src[i:i + 60])
        champs, fin = lire_objet(src, i)
        trouves.append((i, fin, champs))
        i = virgule(src, fin, ']')


def empreinte(brut):
    return hashlib.sha1(brut.encode('utf-8')).hexdigest()


def lister():
    src = SKETCH.read_bytes().decode('utf-8')
    return {s: [{'index': n, 'empreinte': empreinte(src[a:b]), 'champs': {k: v for k, v, _ in c}}
                for n, (a, b, c) in enumerate(projets(src, s))] for s in SECTIONS}


def paire(v):
    """Forme comparable d'un texte simple ou bilingue."""
    if isinstance(v, dict):
        return (v.get('fr', ''), v.get('en') or v.get('fr', ''))
    return (v, v) if isinstance(v, str) else v


def texte(d, cle):
    return str(d.get(cle) or '').replace('\r\n', '\n').strip()


def bilingue(d, cle):
    fr, en = texte(d, cle), texte(d, cle + '_en')
    if fr and en and fr != en:
        return {'fr': fr, 'en': en}
    return fr or en


def js_champ(v):
    if isinstance(v, dict):
        return '{ ' + ', '.join(f'{k}: {js(x)}' for k, x in v.items()) + ' }'
    return js(v)


def trouver(src, section, modif):
    liste, n = projets(src, section), modif.get('index')
    if not isinstance(n, int) or not 0 <= n < len(liste) or \
            empreinte(src[liste[n][0]:liste[n][1]]) != modif.get('empreinte'):
        raise Erreur('Ce projet a changé entre-temps. Recharge la page et recommence.')
    return liste[n]


def enregistrer(d):
    """Ajoute un projet, ou modifie celui désigné par d['modifier'] = {index, empreinte}."""
    if d.get('section') not in SECTIONS:
        raise Erreur('Choisis une section')
    section = d['section']
    const, prefixe = SECTIONS[section]
    titre, annee, categorie = texte(d, 'titre'), texte(d, 'annee'), texte(d, 'categorie')
    if not titre:
        raise Erreur('Il manque le titre')
    if section != 'video' and not re.fullmatch(r'\d{4}', annee):
        raise Erreur("L'année doit avoir 4 chiffres")
    if section == 'projets' and (not categorie or categorie == 'Tous'):
        raise Erreur('Il manque la catégorie')
    lien = texte(d, 'lien')
    if lien and not re.match(r'https?://', lien):
        raise Erreur('Le lien doit commencer par https://')

    est_video = d.get('type') == 'video'
    if section == 'video' and not est_video:
        raise Erreur('La section Vidéo attend une vidéo')

    modif = d.get('modifier')
    ancien, actuels = {}, set()
    if modif:
        ancien = {k: v for k, v, _ in trouver(SKETCH.read_bytes().decode('utf-8'), section, modif)[2]}
        actuels = {*ancien.get('imgs', []), ancien.get('img'), ancien.get('preview')} - {None}

    def recu(jeton):
        if jeton in actuels:            # fichier déjà en place, conservé tel quel
            return jeton
        if not re.fullmatch(r'[0-9a-f]{32}\.(jpg|mp4|pdf)', str(jeton)) or not (UPLOADS / jeton).is_file():
            raise Erreur("Un fichier envoyé est introuvable, recommence l'envoi")
        return UPLOADS / jeton

    medias = [lien_media(j) if j not in actuels and re.match(r'https?://', str(j)) else recu(j)
              for j in d.get('fichiers') or []]
    couverture = recu(d['couverture']) if d.get('couverture') else None
    video = recu(d['video']) if est_video and d.get('video') else None
    preview = None
    if est_video:
        if video:
            if not str(video).endswith('.mp4'):
                raise Erreur('La vidéo doit être un fichier .mp4')
        else:
            preview = texte(d, 'youtube')
            if preview != ancien.get('preview'):
                preview = youtube(preview)
        if couverture is None and (video or section == 'eclectique'):
            raise Erreur('Ajoute une image de couverture pour cette vidéo')
        medias = [couverture] if couverture else []
    elif not medias or not re.search(r'\.(jpe?g|png|webp|gif)$', str(medias[0]), re.I):
        raise Erreur('Ajoute au moins une image, en première position')
    if len(medias) > 26:
        raise Erreur('26 fichiers maximum par projet')
    if section == 'eclectique' and len(medias) > 1:
        raise Erreur("Eclectique Lab n'accepte qu'une image par projet")

    # Lignes d'images après l'ouverture, ex. « 2-1-3 ». Vide = disposition automatique du site
    disposition = texte(d, 'disposition') if section == 'projets' and not est_video else ''
    if disposition and (not re.fullmatch(r'[1-4](-[1-4])*', disposition)
                        or sum(map(int, disposition.split('-'))) != len(medias) - 1):
        raise Erreur('La disposition ne correspond pas aux images')

    with LOCK:
        src = SKETCH.read_bytes().decode('utf-8')
        nums = [int(m.group(1)) for f in ASSETS.iterdir()
                if (m := re.match(prefixe + r'_(\d+)', f.name))]
        n = max(nums, default=0) + 1
        copies = []                     # (fichier reçu, nom final)

        def ranger(f, suffixe):
            if isinstance(f, str):
                return f
            copies.append((f, f'{prefixe}_{n}{suffixe}{f.suffix}'))
            return 'assets/' + copies[-1][1]

        chemins = [ranger(f, chr(97 + i) if section == 'projets' else '') for i, f in enumerate(medias)]
        if video:
            preview = ranger(video, '_video')

        # None = champ absent du projet
        champs = {}
        if section == 'projets':
            champs['imgs'] = chemins or None
            champs['disposition'] = disposition or None
        else:
            champs['img'] = chemins[0] if chemins else None
        champs['titre'] = bilingue(d, 'titre')
        if section != 'video':
            champs['annee'], champs['client'] = annee, texte(d, 'client')
        if section == 'projets':
            champs['categorie'] = categorie
        champs['desc'] = bilingue(d, 'desc')
        if section == 'eclectique':
            champs['lien'] = lien or None
        champs['preview'] = preview
        champs['ratio'] = '9/16' if est_video and d.get('vertical') else None

        # Nouvelle catégorie avec traduction anglaise
        cat_en = texte(d, 'categorie_en')
        if section == 'projets' and cat_en and cat_en != categorie and categorie not in categories(src):
            m = bloc(src, 'CATEGORIES_EN')
            corps = m.group(1).rstrip().rstrip(',')
            src = src[:m.start(1)] + corps + f',\n  {js(categorie)}: {js(cat_en)}' + src[m.end(1):]

        if modif:
            debut, fin, avant = trouver(src, section, modif)
            sortie = []                 # les champs inchangés ou inconnus gardent leur écriture d'origine
            for k, v, brut in avant:
                if k in champs:
                    neuf = champs.pop(k)
                    if neuf is None:
                        continue
                    if paire(neuf) != paire(v):
                        brut = js_champ(neuf)
                sortie.append((k, brut))
            sortie += [(k, js_champ(v)) for k, v in champs.items() if v is not None]
            if sortie != [(k, brut) for k, _, brut in avant]:
                src = src[:debut] + '{ ' + ', '.join(f'{k}: {b}' for k, b in sortie) + ' }' + src[fin:]
        else:
            # Le nouveau projet est placé en tête de sa section
            pos = bloc(src, const).start(1)
            src = src[:pos] + '  { ' + ', '.join(f'{k}: {js_champ(v)}' for k, v in champs.items()
                                                 if v is not None) + ' },\n' + src[pos:]

        faits = []
        try:
            for f, nom in copies:
                shutil.copyfile(f, ASSETS / nom)
                faits.append(ASSETS / nom)
            tmp = SKETCH.with_name('.sketch.js.tmp')
            tmp.write_bytes(src.encode('utf-8'))
            shutil.copymode(SKETCH, tmp)
            os.replace(tmp, SKETCH)
        except OSError as e:
            for f in faits:
                f.unlink(missing_ok=True)
            raise Erreur(f"Écriture impossible : {e}")
        for f, _ in copies:
            f.unlink(missing_ok=True)
    return {'ok': True, 'titre': titre, 'fichiers': [nom for _, nom in copies]}


# ── Mise en ligne (git) ──────────────────────────────────────────────────────
PORTEE = ['--', 'sketch.js', 'assets', ':(exclude,glob)**/.DS_Store']


def git(*args):
    r = subprocess.run(['git', '-c', 'core.quotepath=off', *args], cwd=ROOT, capture_output=True,
                       text=True, timeout=600, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    if r.returncode:
        raise Erreur((r.stderr or r.stdout).strip() or 'Erreur git')
    return r.stdout


def etat():
    lignes = git('status', '--porcelain', '--untracked-files=all', *PORTEE).splitlines()
    try:
        avance = int(git('rev-list', '--count', '@{u}..HEAD'))
    except Erreur:
        avance = 0
    return {'fichiers': [l[3:] for l in lignes], 'commits': avance,
            'branche': git('rev-parse', '--abbrev-ref', 'HEAD').strip()}


def publier(d):
    with LOCK:
        if etat()['fichiers']:
            git('add', '-A', *PORTEE)
            git('commit', '-m', texte(d, 'message') or 'Ajout projet', *PORTEE)
        git('push')
    return {'ok': True}


class Handler(SimpleHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def repondre(self, obj, code=200):
        corps = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)

    def hote_ok(self):
        return self.headers.get('Host') in (f'localhost:{PORT}', f'127.0.0.1:{PORT}')

    def do_GET(self):
        if not self.hote_ok():
            return self.send_error(403)
        chemin = self.path.split('?')[0]
        try:
            if chemin == '/api/infos':
                src = SKETCH.read_text(encoding='utf-8')
                return self.repondre({'version': VERSION, 'categories': categories(src)})
            if chemin == '/api/projets':
                return self.repondre(lister())
            if chemin == '/api/etat':
                return self.repondre(etat())
        except Exception as e:
            return self.repondre({'erreur': str(e)}, 400)
        if self.headers.get('Range') and self.envoyer_extrait():
            return
        super().do_GET()

    def envoyer_extrait(self):
        """Lecture partielle, indispensable à Safari pour les vidéos."""
        f = Path(self.translate_path(self.path))
        m = re.fullmatch(r'bytes=(\d+)-(\d*)', self.headers['Range'])
        if not m or not f.is_file():
            return False
        taille = f.stat().st_size
        debut, fin = int(m.group(1)), min(int(m.group(2) or taille - 1), taille - 1)
        if debut > fin:
            return False
        self.send_response(206)
        self.send_header('Content-Type', self.guess_type(str(f)))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Range', f'bytes {debut}-{fin}/{taille}')
        self.send_header('Content-Length', str(fin - debut + 1))
        self.end_headers()
        with f.open('rb') as h:
            h.seek(debut)
            reste = fin - debut + 1
            try:
                while reste:
                    b = h.read(min(65536, reste))
                    if not b:
                        break
                    self.wfile.write(b)
                    reste -= len(b)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        return True

    def do_POST(self):
        # L'en-tête X-Portfolio empêche un autre site web d'envoyer des requêtes ici
        if not self.hote_ok() or self.headers.get('X-Portfolio') != '1':
            self.close_connection = True
            return self.repondre({'erreur': 'Requête refusée'}, 403)
        try:
            taille = int(self.headers.get('Content-Length') or 0)
            if self.path.startswith('/api/fichier/'):
                ext = self.path.rsplit('/', 1)[1]
                if ext not in EXTS:
                    raise Erreur('Format non accepté')
                if not 0 < taille <= MAX_UPLOAD:
                    raise Erreur('Fichier trop lourd (95 Mo maximum) : passe par YouTube')
                nom = f'{uuid.uuid4().hex}.{ext}'
                with (UPLOADS / nom).open('wb') as h:
                    reste = taille
                    while reste:
                        b = self.rfile.read(min(1 << 20, reste))
                        if not b:
                            raise Erreur('Envoi interrompu')
                        h.write(b)
                        reste -= len(b)
                return self.repondre({'jeton': nom})
            if taille > 1 << 20:
                raise Erreur('Requête trop longue')
            d = json.loads(self.rfile.read(taille) or b'{}')
            if self.path == '/api/projet':
                return self.repondre(enregistrer(d))
            if self.path == '/api/publier':
                return self.repondre(publier(d))
            self.repondre({'erreur': 'Inconnu'}, 404)
        except Exception as e:
            self.close_connection = True
            self.repondre({'erreur': str(e)}, 400)


if __name__ == '__main__':
    # Si une ancienne fenêtre occupe déjà le port, on prend le suivant : la version ouverte est toujours à jour
    for PORT in range(PORT, PORT + 20):
        try:
            serveur = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
            break
        except OSError:
            continue
    else:
        sys.exit("Trop de fenêtres de l'outil sont ouvertes : ferme-les et recommence.")
    url = f'http://localhost:{PORT}/admin/'
    print('Outil ouvert sur', url, '\nLaisse cette fenêtre ouverte. Ctrl+C pour arrêter.')
    if '--sans-navigateur' not in sys.argv:
        webbrowser.open(url)
    try:
        serveur.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(UPLOADS, ignore_errors=True)
