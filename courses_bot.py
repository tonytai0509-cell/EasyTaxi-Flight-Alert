#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot Telegram de gestion de courses entre chauffeurs.

Fonctionnement :
  - Clavier fixe en bas du groupe : « 🚖 Donner une course » | « 🟢 Je suis libre » (commande /clavier).
  - Appui : le bot affiche 60 s un bouton « Ouvrir le formulaire » (mini-application : heure avec bouton
    Maintenant, départ, arrivée avec suggestions d'adresses, commentaire). Sans COURSES_APP_LINK, il pose
    les questions une par une dans le groupe.
  - Il poste une carte dans le groupe avec ✅ Accepter / ❌ Refuser.
  - Le premier qui accepte prend la course (la carte devient « Prise par X »).
  - Chaque refus ajoute une ligne « X ne peut pas ».
  - Tant que la course est libre : rappel toutes les 5 minutes.
  - Le donneur dispose de 🤝 Trouvé ailleurs (course réglée hors groupe) et 🗑 Annuler.

Variables d'environnement :
  COURSES_TOKEN                token du bot (BotFather)
  COURSES_CHAT_ID              id du groupe (ex : -1001234567890)
  DATA_DIR                     dossier de l'état persistant (défaut : .)
  COURSES_RAPPEL_SECONDES      délai entre rappels (défaut : 300)
  COURSES_EXPIRATION_MINUTES   arrêt des rappels si personne ne prend la course (défaut : 120)
  COURSES_WIZARD_TIMEOUT       délai max d'une saisie abandonnée, en secondes (défaut : 180)
  COURSES_APP_LINK             lien direct de la mini-application (ex : https://t.me/MonBot/course).
                               Si défini : le bouton du groupe ouvre un formulaire à 3 cases + commentaire.
  PORT                         port du petit serveur web du formulaire (fourni par Railway)
"""
import hashlib
import hmac
import html
import json
import logging
import os
import random
import re
import secrets
import contextlib
import contextvars
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

import prix

TOKEN = os.getenv("COURSES_TOKEN")
CHAT_ID = os.getenv("COURSES_CHAT_ID")
# Deuxième groupe (Easy Web Group, courses du site) : mêmes fonctions, plus le transfert
# manuel d'une course vers le groupe principal (EasyTaxi Group).
WEB_CHAT_ID = os.getenv("COURSES_WEB_CHAT_ID", "-1003978779077").strip()
# Réservations du site internet -> groupe Easy Web. Mot de passe partagé avec le site
# (DISPATCH_CLE côté Cloudflare), saisi par Tony lui-même dans les variables.
SITE_CLE = os.getenv("COURSES_SITE_CLE", "").strip()
SITE_URL = os.getenv("COURSES_SITE_URL", "https://taxi-conventionne06.fr").strip().rstrip("/")
TAGS_SITE = {"ads": "🌐 <b>Site · nouveau client</b>", "site": "🔎 <b>Site · recherche Google</b>",
             "qr": "🔳 <b>QR code</b>", "client_tony": "⭐ <b>Ancien client · Tony</b>"}
NOM_GROUPE = os.getenv("COURSES_NOM_GROUPE", "EasyTaxi Group")
DATA_DIR = os.getenv("DATA_DIR", ".")
STATE_FILE = os.getenv("COURSES_STATE_FILE", os.path.join(DATA_DIR, "courses_state.json"))
RAPPEL_SECONDES = int(os.getenv("COURSES_RAPPEL_SECONDES", "300"))
# Course non prise : la bulle est reposée en bas du groupe toutes les 3 min, 2 fois (la 2e en rouge).
RELANCE_SECONDES = int(os.getenv("COURSES_RELANCE_SECONDES", "180"))
RELANCES_MAX = 2
# Course « maintenant » : minuteur de 60 s affiché dans la bulle, mis à jour toutes les 5 s
# (pas à la seconde : Telegram freine un bot qui modifie trop souvent ses messages).
MINUTEUR_SECONDES = 60
MINUTEUR_PAS = 5          # 1 ou 2 courses en cours de minuteur
MINUTEUR_PAS_CHARGE = 10  # 3 courses ou plus en même temps : moins de mises à jour
EXPIRATION_MINUTES = int(os.getenv("COURSES_EXPIRATION_MINUTES", "120"))
WIZARD_TIMEOUT_SECONDES = int(os.getenv("COURSES_WIZARD_TIMEOUT", "180"))
CONSERVATION_JOURS = 7
PORT = int(os.getenv("PORT", "0") or 0)
APP_LINK = os.getenv("COURSES_APP_LINK", "").strip()
LOCK = threading.RLock()

TZ = ZoneInfo("Europe/Paris")
API = f"https://api.telegram.org/bot{TOKEN}"
BOUTON_DONNER = "Donner une course ›"
ANCIENS_BOUTONS_DONNER = {"🚖 Donner une course"}  # claviers pas encore rafraîchis
BOUTON_LIBRE = "🟢 Je suis libre"
BOUTON_POSITION = "📍 Me localiser"
POS_ACTIVE_SECONDS = 600   # position « en ligne » si mise à jour il y a moins de 10 min
POS_GARDE_SECONDS = 3600   # au-delà d'1 h sans mise à jour, on oublie la position
ASTUCE_SECONDS = 25        # durée d'affichage des petits messages position
RAPPEL_POSITION_SECONDS = 3 * 3600
LIBRE_SECONDS = 30 * 60
MAX_CHAMP = 120

ORDRE_ETAPES = ["heure", "depart", "arrivee", "commentaire"]
QUESTIONS = {
    "heure": "⏰ À quelle heure ? <i>(ex : 14h30, ou « maintenant »)</i>",
    "depart": "📍 Départ ?",
    "arrivee": "🏁 Arrivée ?",
    "commentaire": "💬 Commentaire <i>(facultatif)</i> : écris-le, ou appuie sur Passer.",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("courses_bot")

state = {"offset": 0, "next_id": 1, "courses": {}, "wizards": {}, "bouton_id": None, "invitations": {}, "libres": {}, "positions": {}, "astuces": {}, "pos_rappel": {},
         "boutons": {}, "claviers_jour": {}, "epingles": {}, "lots": {}, "suivis": {}, "caree_msg": {}}
INVITATION_SECONDS = 60  # durée d'affichage du bouton « Ouvrir le formulaire »


# --------------------------------------------------------------------------- état

def charger_etat():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Toute la mémoire (y compris les cases ajoutées en cours de route : clavier_jour, …).
        state.update(data)
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.error(f"Lecture de l'état impossible, démarrage à vide : {e}")


def sauver_etat():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        logger.error(f"Sauvegarde de l'état impossible : {e}")


# --------------------------------------------------------------------------- groupes

_GROUPE = contextvars.ContextVar("groupe", default=None)


def groupe():
    """Groupe en cours de traitement (celui du message, du bouton ou de la course)."""
    return _GROUPE.get() or CHAT_ID


def est_groupe(chat_id):
    return str(chat_id) in {str(CHAT_ID), str(WEB_CHAT_ID)} - {"", "None"}


def est_web(chat_id=None):
    return bool(WEB_CHAT_ID) and str(chat_id or groupe()) == str(WEB_CHAT_ID)


@contextlib.contextmanager
def dans(chat_id):
    jeton = _GROUPE.set(str(chat_id or CHAT_ID))
    try:
        yield
    finally:
        _GROUPE.reset(jeton)


def cle_u(uid):
    """Clé par personne et par groupe (on garde l'ancienne clé pour le groupe principal)."""
    return f"{groupe()}|{uid}" if est_web() else str(uid)


# --------------------------------------------------------------------------- Telegram

def api(method, _timeout=30, **params):
    try:
        r = requests.post(f"{API}/{method}", json=params, timeout=_timeout)
        data = r.json()
        if not data.get("ok") and "not modified" not in str(data.get("description", "")):
            logger.warning(f"{method} refusé : {data.get('description')}")
        return data
    except Exception as e:
        logger.error(f"{method} en erreur : {e}")
        return {"ok": False}


def envoyer(texte, reply_markup=None, reply_to=None, silencieux=False):
    params = {"chat_id": groupe(), "text": texte, "parse_mode": "HTML",
              "link_preview_options": {"is_disabled": True}}
    if silencieux:
        params["disable_notification"] = True
    if reply_markup:
        params["reply_markup"] = reply_markup
    if reply_to:
        params["reply_to_message_id"] = reply_to
        params["allow_sending_without_reply"] = True
    d = api("sendMessage", **params)
    return (d.get("result") or {}).get("message_id") if d.get("ok") else None


def supprimer(message_id, chat_id=None):
    if message_id:
        api("deleteMessage", chat_id=chat_id or groupe(), message_id=message_id)


def repondre_callback(cb_id, texte=None, alerte=False):
    params = {"callback_query_id": cb_id}
    if texte:
        params["text"] = texte
        params["show_alert"] = alerte
    api("answerCallbackQuery", **params)


def inviter_formulaire(user):
    """Appui sur le bouton fixe du bas : affiche (60 s) le bouton qui ouvre le formulaire."""
    uid = cle_u(user["id"])
    ancienne = state["invitations"].pop(uid, None)
    if ancienne:
        supprimer(ancienne["id"], ancienne.get("chat"))
    lien = lien_formulaire()
    mid = envoyer(
        f"👇 {echapper(nom_affiche(user))}, voici le formulaire.",
        reply_markup={"inline_keyboard": [[{"text": "📝 Ouvrir le formulaire", "url": lien}]]},
        silencieux=True,
    )
    if mid:
        state["invitations"][uid] = {"id": mid, "ts": time.time(), "chat": groupe()}


def declarer_libre(user):
    """Bouton « Je suis libre » : un petit message discret, remplacé si on rappuie, effacé après 30 min."""
    uid = cle_u(user["id"])
    ancien = state["libres"].pop(uid, None)
    if ancien:
        supprimer(ancien["id"], ancien.get("chat"))
    lien = lien_libre()
    clavier = {"inline_keyboard": [[{"text": "📍 Confirmer ma position", "url": lien}]]} if lien else None
    mid = envoyer(f"🟢 <b>{echapper(nom_affiche(user))}</b> est libre", reply_markup=clavier, silencieux=True)
    if mid:
        state["libres"][uid] = {"id": mid, "ts": time.time(), "chat": groupe(), "nom": nom_affiche(user)}


def confirmer_libre(user):
    """Position reçue : le message « est libre » prend un ✓ et perd son bouton."""
    l = state["libres"].get(cle_u(user["id"]))
    if l and not l.get("confirme"):
        r = api("editMessageText", chat_id=l.get("chat") or groupe(), message_id=l["id"],
                text=f"🟢 <b>{echapper(l.get('nom') or nom_affiche(user))}</b> est libre ✓",
                parse_mode="HTML", reply_markup={"inline_keyboard": []})
        if r and r.get("ok"):
            l["confirme"] = True


def retirer_libre(uid):
    ancien = state["libres"].pop(cle_u(uid), None)
    if ancien:
        supprimer(ancien["id"], ancien.get("chat"))


def retirer_invitation(uid):
    inv = state["invitations"].pop(cle_u(uid), None)
    if inv:
        supprimer(inv["id"], inv.get("chat"))


def lien_bot():
    m = re.match(r"https?://t\.me/([^/?#]+)", APP_LINK or "")
    return f"https://t.me/{m.group(1)}" if m else ""


def lien_libre():
    """Petite page qui prend la position (2 appuis) pour afficher « Ryan 4 min » sous les courses."""
    if not APP_LINK:
        return ""
    return APP_LINK + ("&" if "?" in APP_LINK else "?") + ("startapp=librew" if est_web() else "startapp=libre")


def lien_carte():
    if not APP_LINK:
        return ""
    return APP_LINK + ("&" if "?" in APP_LINK else "?") + "startapp=carte"


def position_active(uid):
    p = state["positions"].get(str(uid))
    return bool(p and time.time() - p["ts"] < POS_ACTIVE_SECONDS and time.time() < p["fin"] + 120)


def enregistrer_position(user, m, edite):
    loc = m.get("location") or {}
    if "latitude" not in loc or "longitude" not in loc:
        return
    date = m.get("date") or time.time()
    ts = m.get("edit_date") or date
    live = loc.get("live_period")
    fin = date + live if live else ts + 600
    if fin < time.time():
        return
    state["positions"][str(user["id"])] = {
        "nom": nom_affiche(user), "lat": loc["latitude"], "lon": loc["longitude"],
        "ts": ts, "fin": fin,
    }


def statut_membre(uid, chat_id):
    return (api("getChatMember", chat_id=chat_id, user_id=uid).get("result")) or {}


def membre_de(uid, chat_id):
    infos = statut_membre(uid, chat_id)
    return infos.get("status") in ("creator", "administrator", "member") or (
        infos.get("status") == "restricted" and infos.get("is_member"))


def membre_du_groupe(uid):
    """Membre du groupe principal ou d'Easy Web."""
    return membre_de(uid, CHAT_ID) or (bool(WEB_CHAT_ID) and membre_de(uid, WEB_CHAT_ID))


def liste_positions():
    now = time.time()
    res = []
    for uid, p in state["positions"].items():
        if now > p["fin"] + 120 or now - p["ts"] > POS_GARDE_SECONDS:
            continue
        res.append({"id": uid, "nom": p["nom"], "lat": p["lat"], "lon": p["lon"],
                    "age": int(now - p["ts"]), "actif": now - p["ts"] < POS_ACTIVE_SECONDS})
    res.sort(key=lambda r: r["age"])
    return res


def envoyer_astuce(texte, markup=None):
    return envoyer(texte, reply_markup=markup, silencieux=True)


def aide_position(user):
    """Bouton « Me localiser » : explication courte + accès à la carte, effacée après quelques secondes."""
    uid = str(user["id"])
    ancien = state["astuces"].pop(uid, None)
    if ancien:
        supprimer(ancien["id"])
    if position_active(uid):
        texte = f"✅ {echapper(nom_affiche(user))} · position visible"
        duree = 10
    else:
        duree = ASTUCE_SECONDS
        texte = (f"📍 {echapper(nom_affiche(user))} : ouvre le bot en privé, puis 📎 → Position → "
                 f"<b>Partager en direct</b> (8 h). Tu apparais sur la carte.")
    boutons = []
    if lien_bot() and not position_active(uid):
        boutons.append({"text": "💬 Ouvrir le bot", "url": lien_bot()})
    if lien_carte():
        boutons.append({"text": "🗺️ Carte", "url": lien_carte()})
    mid = envoyer_astuce(texte, {"inline_keyboard": [boutons]} if boutons else None)
    if mid:
        state["astuces"][uid] = {"id": mid, "ts": time.time() - (ASTUCE_SECONDS - duree)}


def rappeler_position(user):
    """Après « Je suis libre » : un petit rappel, au plus une fois par 3 h, si la position n'est pas partagée."""
    uid = str(user["id"])
    if position_active(uid) or time.time() - state["pos_rappel"].get(uid, 0) < RAPPEL_POSITION_SECONDS:
        return
    state["pos_rappel"][uid] = time.time()
    ancien = state["astuces"].pop(uid, None)
    if ancien:
        supprimer(ancien["id"])
    boutons = [{"text": "📍 Comment ?", "callback_data": "posinfo:"}]
    mid = envoyer_astuce(f"📍 {echapper(nom_affiche(user))}, partage ta position pour apparaître sur la carte.",
                         {"inline_keyboard": [boutons]})
    if mid:
        state["astuces"][uid] = {"id": mid, "ts": time.time()}


def lien_formulaire():
    return APP_LINK + (("&" if "?" in APP_LINK else "?") + "startapp=web" if est_web() else "")


def epingler_formulaire():
    """Message épinglé avec le bouton du formulaire : dans la barre épinglée en haut du groupe,
    un seul appui ouvre le formulaire. Posé une fois par groupe (refait si on le supprime)."""
    if not APP_LINK:
        return
    epingles = state.setdefault("epingles", {})
    if epingles.get(groupe()):
        return
    # Après un redémarrage (état non conservé), on reprend le message déjà épinglé
    # au lieu d'en reposter un nouveau.
    # Un seul bouton : Telegram ne l'affiche dans la barre épinglée (1 appui) que s'il est seul.
    # La liste Caree est dans l'onglet « 📲 Caree » du formulaire.
    clavier = {"inline_keyboard": [[{"text": "Donner une course ›", "url": lien_formulaire()}]]}
    epingle = ((api("getChat", chat_id=groupe()).get("result") or {}).get("pinned_message")) or {}
    boutons_ep = ((epingle.get("reply_markup") or {}).get("inline_keyboard")) or []
    if epingle.get("message_id") and any(b.get("url", "").startswith(APP_LINK) for r in boutons_ep for b in r):
        epingles[groupe()] = epingle["message_id"]
        if boutons_ep != clavier["inline_keyboard"]:
            api("editMessageReplyMarkup", chat_id=groupe(), message_id=epingle["message_id"], reply_markup=clavier)
        return
    mid = envoyer("Nouvelle course : appuie sur le bouton.", reply_markup=clavier, silencieux=True)
    if mid:
        epingles[groupe()] = mid
        api("pinChatMessage", chat_id=groupe(), message_id=mid, disable_notification=True)


def envoyer_clavier():
    """/clavier, démarrage et chaque matin : pose le clavier fixe (Donner une course | Je suis libre).
    Le nouveau message est envoyé AVANT d'effacer l'ancien : effacer d'abord faisait
    parfois disparaître les boutons chez les chauffeurs."""
    boutons = state.setdefault("boutons", {})
    jours = state.setdefault("claviers_jour", {})
    ancien = boutons.get(groupe()) if est_web() else state.get("bouton_id")
    mid = envoyer(
        "Boutons actifs en bas de l'écran.",
        reply_markup={
            "keyboard": [[{"text": BOUTON_DONNER}, {"text": BOUTON_LIBRE}]],
            "resize_keyboard": True,
            "is_persistent": True,
        },
        silencieux=True,
    )
    if mid:
        jour = datetime.now(TZ).strftime("%Y-%m-%d")
        if est_web():
            boutons[groupe()], jours[groupe()] = mid, jour
        else:
            state["bouton_id"], state["clavier_jour"] = mid, jour
        if ancien and ancien != mid:
            supprimer(ancien)
        epingler_formulaire()


# --------------------------------------------------------------------------- textes

def echapper(t):
    return html.escape(str(t or ""), quote=False)


def nettoyer_champ(t):
    return " ".join((t or "").split())[:MAX_CHAMP]


def nom_affiche(user):
    return nettoyer_champ(user.get("first_name") or user.get("username") or "Quelqu'un")


def mention(uid, nom):
    return f'<a href="tg://user?id={uid}">{echapper(nom)}</a>'


def normaliser_heure(txt):
    t = txt.strip()
    m = re.fullmatch(r"(\d{1,2})\s*[hH:]\s*(\d{2})?", t)
    if m and int(m.group(1)) < 24 and (not m.group(2) or int(m.group(2)) < 60):
        return f"{int(m.group(1))}h{m.group(2) or '00'}"
    m = re.fullmatch(r"(\d{2})(\d{2})", t)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return f"{int(m.group(1))}h{m.group(2)}"
    return t


# Bouton Copier : Telegram affiche déjà son icône « deux carrés », on met un texte invisible.
# Si Telegram refuse un texte invisible, on retombe automatiquement sur le mot « Copier ».
COPIER_LABEL = "\u2800"


def ligne_patient(c):
    p = c.get("patient") or {}
    if not (p.get("nom") or p.get("telephone")):
        return ""
    tels = " / ".join(t for t in (p.get("telephone"), p.get("telephone2")) if t)
    return f"👤 {p.get('nom') or '?'}" + (f" · 📞 {tels}" if tels else "")


def patient_visible(c):
    """Nom et téléphone du patient dans le groupe : seulement les réservations du site pour le jour même."""
    return bool(c.get("patient")) and not c.get("caree")


def texte_copie(c, avec_patient=None):
    """Texte à copier/coller (sans le nom du donneur)."""
    # Une seule ligne simple : « 14h30 Départ > Arrivée (commentaire) ».
    ligne = f"{c['heure']} {c['depart']} > {c['arrivee']}"
    if c.get("commentaire"):
        ligne += f" ({c['commentaire']})"
    l = [ligne]
    if (patient_visible(c) if avec_patient is None else avec_patient) and ligne_patient(c):
        l.append(ligne_patient(c))
    return "\n".join(l)[:256]


def adresse_cliquable(adresse):
    """L'adresse elle-même est le lien : ouvre l'application de cartes."""
    url = "https://www.google.com/maps/search/?api=1&amp;query=" + urllib.parse.quote(adresse, safe="")
    return f'<a href="{url}">{echapper(adresse)}</a>'


# Blancs invisibles en fin de 1re ligne : la bulle s'élargit à peu près à la largeur des
# boutons en dessous (Telegram règle la bulle sur le texte, pas sur les boutons).
# Désactivé (0) : sur Android la bulle reste plus étroite que les boutons, le bourrage ne
# faisait que couper la 1re ligne en deux.
LARGEUR_CARTE = int(os.getenv("COURSES_LARGEUR_CARTE", "0"))


def bourrage(texte_visible):
    return "\u2800" * max(0, LARGEUR_CARTE - len(texte_visible))


def texte_course(c):
    entete = f"🕐 {c['heure']} · {c['donneur_nom']}, {c['poste_a']}"
    lignes = [
        f"🕐 <b>{echapper(c['heure'])}</b> · <i>{echapper(c['donneur_nom'])}, {c['poste_a']}</i>{bourrage(entete)}",
        f"📍 <b>{adresse_cliquable(c['depart'])}</b>",
        f"🏁 <b>{adresse_cliquable(c['arrivee'])}</b>",
    ]
    if c.get("commentaire"):
        lignes.append(f"💬 {echapper(c['commentaire'])}")
    if c["refus"]:
        lignes.append("❌ " + ", ".join(echapper(n.split()[0]) for n in c["refus"].values() if n.strip()))
    statut = c["statut"]
    if statut == "prise":
        # Le nom est un lien vers le profil du chauffeur (pour lui écrire).
        nom = mention(c["pris_par_id"], c["pris_par_nom"]) if c.get("pris_par_id") else echapper(c["pris_par_nom"])
        lignes.append(f"✅ <b>Prise par {nom}</b>")
    elif statut == "trouvee":
        lignes.append("🤝 <b>Trouvée en dehors du groupe</b>")
    elif statut == "transferee":
        lignes.append(f"↪️ <b>Envoyée sur {echapper(NOM_GROUPE)} par {echapper(c.get('transfere_par', ''))}</b>")
        copie = state["courses"].get(c.get("transfert_vers") or "")
        if not copie:
            pass
        elif copie["statut"] == "prise":
            nom = mention(copie["pris_par_id"], copie["pris_par_nom"]) if copie.get("pris_par_id") else echapper(copie["pris_par_nom"])
            lignes.append(f"✅ <b>Prise par {nom} · {echapper(NOM_GROUPE)}</b>")
        elif copie["statut"] == "open":
            lignes.append(f"⏳ En attente sur {echapper(NOM_GROUPE)}")
        elif copie["statut"] == "trouvee":
            lignes.append(f"🤝 Trouvée en dehors de {echapper(NOM_GROUPE)}")
        elif copie["statut"] == "annulee":
            lignes.append(f"🗑 Annulée sur {echapper(NOM_GROUPE)}")
        elif copie["statut"] == "arretee":
            lignes.append(f"⏹ Arrêtée sur {echapper(NOM_GROUPE)}")
        elif copie["statut"] == "expiree":
            lignes.append(f"⌛ Personne ne l'a prise sur {echapper(NOM_GROUPE)}")
    elif statut == "annulee":
        lignes.append("🗑 <b>Course annulée</b>")
    elif statut == "arretee":
        lignes.append(f"⏹ <b>Arrêtée par {echapper(c.get('arretee_par', ''))}</b>")
    elif statut == "expiree":
        lignes.append("⌛ <b>Personne n'a pris cette course</b>")
    return "\n".join(lignes)


def bouton_ecrire(c):
    """« 💬 Écrire à X » sous une course prise : ouvre la conversation privée avec le chauffeur."""
    if c["statut"] != "prise" or not c.get("pris_par_id"):
        return None
    prenom = (c.get("pris_par_nom") or "au chauffeur").split()[0]
    url = f"https://t.me/{c['pris_par_username']}" if c.get("pris_par_username") else f"tg://user?id={c['pris_par_id']}"
    return {"text": f"💬 Écrire à {prenom}", "url": url}


def clavier_course(c, avec_ecrire=True):
    if c["statut"] == "transferee":
        copie = state["courses"].get(c.get("transfert_vers") or "")
        b = bouton_ecrire(copie) if (avec_ecrire and copie) else None
        return {"inline_keyboard": [[b]] if b else []}
    if c["statut"] != "open":
        b = bouton_ecrire(c) if avec_ecrire else None
        return {"inline_keyboard": [[b]] if b else []}
    cid = c["id"]
    return {"inline_keyboard": [
        [{"text": "✅ Accepter", "callback_data": f"acc:{cid}"},
         {"text": "❌ Refuser", "callback_data": f"ref:{cid}"}],
        # 2e ligne en icônes (Trouvé, Annuler, Copier, Envoyer) pour prendre moins de place.
        [{"text": "🤝", "callback_data": f"found:{cid}"},
         {"text": "🗑", "callback_data": f"cancel:{cid}"},
         {"text": COPIER_LABEL, "copy_text": {"text": texte_copie(c)}}]
        + ([{"text": "↪️ ET", "callback_data": f"tr:{cid}"}] if est_web(c.get("chat")) else []),
    ]}


def maj_carte(c):
    with dans(c.get("chat")):
        _maj_carte(c)
    # Course transférée : la carte d'origine (Easy Web) suit ce qui se passe ici.
    src = state["courses"].get(c.get("source") or "")
    if src:
        with dans(src.get("chat")):
            _maj_carte(src)


def _maj_carte(c):
    global COPIER_LABEL
    if not c.get("message_id"):
        maj_lot(c.get("lot"))
        return
    d = api("editMessageText", chat_id=groupe(), message_id=c["message_id"],
            text=texte_course(c), parse_mode="HTML", reply_markup=clavier_course(c),
            link_preview_options={"is_disabled": True})
    if not d.get("ok") and "not modified" not in str(d.get("description", "")) and bouton_ecrire(c):
        # Profil privé sans nom d'utilisateur : Telegram refuse le bouton.
        # On garde la carte sans bouton (le nom reste cliquable dans le texte).
        d = api("editMessageText", chat_id=groupe(), message_id=c["message_id"],
                text=texte_course(c), parse_mode="HTML", reply_markup=clavier_course(c, avec_ecrire=False),
                link_preview_options={"is_disabled": True})
    if not d.get("ok") and COPIER_LABEL != "Copier" and "not modified" not in str(d.get("description", "")):
        COPIER_LABEL = "Copier"
        api("editMessageText", chat_id=groupe(), message_id=c["message_id"],
            text=texte_course(c), parse_mode="HTML", reply_markup=clavier_course(c),
            link_preview_options={"is_disabled": True})


# --------------------------------------------------------------------------- tableau Easy Web
# Easy Web : un seul message, une ligne (un bouton) par course. 1er appui = détail,
# 2e appui dans les 10 s = on prend la course.

CONFIRMATION_SECONDES = 10
ANNULATION_SECONDES = 60
_confirmations = {}   # (uid, action, ref) -> horodatage du 1er appui
_mode_annuler = {}    # uid admin -> horodatage
TYPES_VOIE = {"boulevard", "bd", "bld", "avenue", "av", "ave", "rue", "chemin", "ch", "route", "rte", "place",
              "pl", "allee", "allée", "impasse", "imp", "quai", "promenade", "prom", "square", "montee", "montée",
              "corniche", "traverse", "esplanade", "cours", "passage", "residence", "résidence", "lotissement"}
GENERIQUES = {"hôpital", "hopital", "clinique", "polyclinique", "centre", "institut", "maison", "ehpad"}
PETITS_MOTS = {"de", "du", "des", "la", "le", "les", "l", "d", "et"}


def adresse_courte(a):
    """« 73 boulevard Édouard Herriot, Nice » -> « Herriot »."""
    t = (a or "").split(",")[0].strip()
    mots = [m for m in re.split(r"[\s']+", t) if m]
    while mots and (re.fullmatch(r"\d+\s*(bis|ter)?[a-z]?", mots[0].lower()) or mots[0].lower() in ("bis", "ter")):
        mots.pop(0)
    if mots and mots[0].lower().strip(".") in TYPES_VOIE:
        mots.pop(0)
        while len(mots) > 1 and mots[0].lower() in PETITS_MOTS:
            mots.pop(0)
    elif len(mots) > 1 and mots[0].lower() in GENERIQUES:
        mots.pop(0)
        while len(mots) > 1 and mots[0].lower() in PETITS_MOTS:
            mots.pop(0)
    court = " ".join(mots) or t
    m = re.search(r"terminal\s*(\d)", court, re.IGNORECASE)
    if m:
        return f"Aéroport T{m.group(1)}"
    if len(court) > 16:
        longs = [x for x in mots if len(x) >= 3 and not x.isdigit()]
        court = longs[-1] if longs else court
    return court[:18]


def prenom(nom):
    return (nom or "").split()[0] if (nom or "").strip() else "?"


def est_admin(uid):
    return statut_membre(uid, groupe()).get("status") in ("creator", "administrator")


def copie_de(c):
    return state["courses"].get(c.get("transfert_vers") or "")


def echapper_rien(t):
    return str(t or "")


def statut_tableau(c):
    """Dernière ligne d'une course du tableau (vide si elle est libre)."""
    s, copie = c["statut"], copie_de(c)
    def pris(x):
        return mention(x["pris_par_id"], x["pris_par_nom"]) if x.get("pris_par_id") else echapper(x.get("pris_par_nom") or "")
    if s == "prise":
        return f"✅ <b>Prise par {pris(c)}</b>"
    if s == "transferee":
        if copie and copie["statut"] == "prise":
            return f"✅ <b>Prise par {pris(copie)} · {echapper(NOM_GROUPE)}</b>"
        if copie and copie["statut"] == "open":
            return f"↪️ En attente sur {echapper(NOM_GROUPE)}"
        return f"⌛ Fermée sur {echapper(NOM_GROUPE)}"
    return {"open": "", "trouvee": "🤝 <b>Prise ailleurs</b>", "annulee": "🗑 <b>Annulée</b>",
            "arretee": "⏹ <b>Arrêtée</b>", "expiree": "⌛ <b>Personne ne l'a prise</b>"}.get(s, "")


def bloc_tableau(n, c, complet=True):
    l = [f"🕐 <b>{echapper(c['heure'])}</b>"]
    if complet:
        l += [f"📍 {adresse_cliquable(c['depart'])}", f"🏁 {adresse_cliquable(c['arrivee'])}"]
        if c.get("commentaire"):
            l.append(f"💬 {echapper(c['commentaire'])}")
    else:
        l[0] += f" · {echapper(adresse_courte(c['depart']))} → {echapper(adresse_courte(c['arrivee']))}"
    st = statut_tableau(c)
    if st:
        l.append(st)
    return "\n".join(l)


def niveau_relance(c):
    """0 : pas relancée ; 1 : 1re relance ; 2 : 2e relance (urgente, en rouge)."""
    if c["statut"] != "open" or not c.get("lot"):
        return 0
    return state.get("lots", {}).get(c["lot"], {}).get("relance", 0)


def minuteur(c, now=None, pas=None):
    """Secondes restantes (par pas de 5 ou 10), 0 si le délai est écoulé, None si pas de minuteur."""
    pas = pas or state.get("minuteur_pas") or MINUTEUR_PAS
    if (c["statut"] != "open" or str(c.get("heure", "")).lower() != "maintenant" or c.get("caree")
            or c.get("demain") or c.get("tirage") or not c.get("lot")):
        return None
    reste = MINUTEUR_SECONDES - ((now or time.time()) - c["cree_ts"])
    return max(0, -(-int(reste) // pas) * pas) if reste > 0 else 0


def boucle_minuteurs():
    """Toutes les secondes : met à jour les bulles dont le minuteur affiché a changé."""
    while True:
        time.sleep(1)
        try:
            with LOCK:
                now = time.time()
                # Plusieurs courses en compte à rebours : un pas de 10 s pour ne pas se faire freiner par Telegram.
                actives = sum(1 for c in state["courses"].values()
                              if minuteur(c, now, MINUTEUR_PAS) not in (None, 0))
                state["minuteur_pas"] = MINUTEUR_PAS_CHARGE if actives >= 3 else MINUTEUR_PAS
                for lot, info in list(state.get("lots", {}).items()):
                    courses = courses_lot(lot)
                    valeurs = [minuteur(c, now) for c in courses]
                    if all(v is None for v in valeurs):
                        continue
                    if any(v is not None and now - c["cree_ts"] > MINUTEUR_SECONDES + 30
                           for v, c in zip(valeurs, courses)) and info.get("minuteur_aff") is None:
                        continue   # course ancienne (avant une mise à jour) : pas de minuteur après coup
                    if valeurs != info.get("minuteur_aff"):
                        info["minuteur_aff"] = valeurs
                        with dans(info.get("chat")):
                            maj_lot(lot)
        except Exception:
            logger.exception("Minuteur des courses")


def relancable(c):
    return (c["statut"] == "open" and not c.get("caree") and not c.get("demain")
            and not c.get("tirage"))


def pastille(c):
    s, copie = c["statut"], copie_de(c)
    if s == "open":
        return "🔴" if (c.get("urgent") or niveau_relance(c) >= 2) else "🎲" if c.get("tirage") else "🟠" if c.get("caree") else "🟢"
    if s == "caree":
        return "📲"
    if s == "prise" or (s == "transferee" and copie and copie["statut"] == "prise"):
        return "✅"
    if s == "transferee":
        return "↪️" if copie and copie["statut"] == "open" else "⌛"
    return {"trouvee": "🤝", "annulee": "🗑", "arretee": "⏹", "expiree": "⌛"}.get(s, "•")


def ligne_bulle(c):
    """Une course en une ligne : pastille, heure, départ → arrivée (GPS), commentaire, donneur."""
    urg = "URGENT " if (c.get("urgent") and c["statut"] == "open") else ""
    t = (f"{pastille(c)} <b>{urg}{echapper(c['heure'])}</b> {'↩️ ' if c.get('retour_de') else ''}"
         f"{adresse_cliquable(c['depart'])} → {adresse_cliquable(c['arrivee'])}")
    extra = [echapper(c["commentaire"])] if c.get("commentaire") else []
    if c.get("retour_de"):
        extra.append("retour")
    if c.get("donneur_nom"):
        extra.append(echapper(c["donneur_nom"]))
    s, copie = c["statut"], copie_de(c)
    if s == "caree":
        extra.append(f"📲 sur Caree par {echapper(c.get('caree_par') or '?')} {'✅' if c.get('caree_fait') else '⏳'}")
    pris = chauffeur_de(c)
    if pris and pris.get("pris_par_id") and not pris.get("pris_par_username"):
        # Pas de nom d'utilisateur Telegram : le bouton ne peut pas ouvrir sa conversation,
        # mais son prénom écrit ici est cliquable (profil → Message).
        extra.append(f"prise par {mention(pris['pris_par_id'], pris.get('pris_par_nom') or '?')}")
    if s == "transferee" and not (copie and copie["statut"] == "prise"):
        extra.append(f"sur {echapper(NOM_GROUPE)}" if copie and copie["statut"] == "open" else f"fermée sur {echapper(NOM_GROUPE)}")
    elif s in ("trouvee", "annulee", "arretee", "expiree"):
        extra.append({"trouvee": "prise ailleurs", "annulee": "annulée", "arretee": "arrêtée",
                      "expiree": "personne ne l'a prise"}[s])
    if extra:
        t += " <i>· " + " · ".join(extra) + "</i>"
    if c.get("site"):
        t = TAGS_SITE.get(c["site"].get("origine"), "🌐 <b>Site</b>") + "\n" + t
    if patient_visible(c) and ligne_patient(c):
        # Le numéro écrit en clair devient cliquable dans Telegram (Appeler / SMS).
        p = c["patient"]
        tels = " / ".join(echapper(x) for x in (p.get("telephone"), p.get("telephone2")) if x)
        t += f"\n👤 <b>{echapper(p.get('nom') or '?')}</b>" + (f" · 📞 {tels}" if tels else "")
    if s == "open" and niveau_relance(c) == 1 and relancable(c):
        t += f"\n🔁 <b>Toujours libre</b> · relance 1/{RELANCES_MAX}"
    m = minuteur(c)
    if m is not None:
        t += f"\n⏱ <b>{m} s</b> pour réagir" if m > 0 else "\n⌛ <b>Délai écoulé</b>"
    if s == "open" and c.get("refus"):
        t += "\n❌ " + ", ".join(echapper(prenom(n)) for n in c["refus"].values())
    if s == "open" and c.get("proches"):
        t += "\n🚕 Libres près du départ : " + " · ".join(
            (f"<b>{echapper(n)} {m} min</b>" if i == 0 else f"{echapper(n)} {m} min") for i, (n, m) in enumerate(c["proches"]))
    if s == "open" and c.get("tirage"):
        noms = ", ".join(echapper(i["nom"].split()[0]) for i in c.get("inscrits", {}).values())
        if c.get("tirage_fin"):
            fin = datetime.fromtimestamp(c["tirage_fin"], TZ).strftime("%Hh%M")
            t += f"\n🎲 <b>Tirage à {fin}</b> · {noms}"
        else:
            t += "\n🎲 <b>Tirage au sort</b> : inscris-toi, le dé tranche 2 min après le 1er inscrit"
    return t


BANDE_ROUGE = "🟥" * 14


def texte_lot(courses):
    t = "\n".join(ligne_bulle(c) for c in courses)
    if any(relancable(c) and niveau_relance(c) >= RELANCES_MAX for c in courses):
        # 2e relance : « cadre » rouge (Telegram ne colore pas le contour des bulles).
        t = f"{BANDE_ROUGE}\n🚨 <b>URGENT · personne ne l'a prise</b>\n{t}\n{BANDE_ROUGE}"
    return t[:4096]


def bouton_tableau(n, c):
    s, copie = c["statut"], copie_de(c)
    num = f" {n}" if n else ""
    if s == "open":
        t = f"✅{num}" if n else "✅ Prendre"   # plusieurs courses : juste le numéro (sinon coupé sur téléphone)
    elif s == "prise":
        t = f"✔️{num} {prenom(c['pris_par_nom'])}"
    elif s == "transferee":
        t = (f"✔️{num} {prenom(copie['pris_par_nom'])}" if copie and copie["statut"] == "prise"
             else f"↪️{num} ET" if copie and copie["statut"] == "open" else f"⌛{num} ET")
    else:
        t = {"trouvee": "🤝 ailleurs", "annulee": "🗑", "arretee": "⏹", "expiree": "⌛"}.get(s, "•") + num
    return {"text": t, "callback_data": f"t:{c['id']}"}


def bouton_action(c, avec_lien=True, avec_style=True):
    """Bouton sous la bulle : « Prendre », puis « 💬 Prénom » (conversation privée) une fois prise."""
    s, copie = c["statut"], copie_de(c)
    cb = f"t:{c['id']}"
    if s == "open" and c.get("tirage"):
        n = len(c.get("inscrits", {}))
        return {"text": f"🎲 Je participe{f' ({n})' if n else ''}", "callback_data": cb}
    if s == "open" and c.get("caree"):
        return {"text": "📲 Caree", "callback_data": cb}
    if s == "caree":
        return {"text": f"📲 Caree · {prenom(c.get('caree_par'))} {'✅' if c.get('caree_fait') else '⏳'}",
                "callback_data": f"cf:{c['id']}" if not c.get("caree_fait") else cb}
    if s == "prise" and c.get("site") and c["site"].get("origine") == "client_tony" and not c.get("pris_par_id"):
        return {"text": "⭐ Tony", "callback_data": cb}
    if s == "open":
        b = {"text": "Prendre", "callback_data": cb}
        if avec_style and (c.get("urgent") or niveau_relance(c) >= 2):
            b["style"] = "danger"   # bouton rouge (versions récentes de Telegram)
        return b
    pris = c if s == "prise" else copie if (s == "transferee" and copie and copie["statut"] == "prise") else None
    if pris:
        ecrire = bouton_ecrire(pris) if avec_lien else None
        nom = prenom(pris.get("pris_par_nom"))
        nom = nom if len(nom) <= 8 else nom[:7] + "."   # 3 boutons sur la ligne : sinon coupé
        return {"text": f"💬 {nom}", "url": ecrire["url"]} if ecrire else {"text": f"✅ {nom}", "callback_data": cb}
    if s == "transferee":
        return {"text": "↪️ sur ET" if copie and copie["statut"] == "open" else "⌛ ET", "callback_data": cb}
    return {"text": {"trouvee": "🤝 Ailleurs", "annulee": "🗑 Annulée", "arretee": "⏹ Arrêtée",
                     "expiree": "⌛ Expirée"}.get(s, "•"), "callback_data": cb}


def clavier_lot(lot, courses, avec_lien=True, avec_style=True):
    lignes = []
    for c in courses:
        rang = [bouton_action(c, avec_lien, avec_style), {"text": "Copier", "copy_text": {"text": texte_copie(c)}}]
        if c["statut"] == "open" and not c.get("caree"):
            # Pas disponible : le prénom s'ajoute dans la bulle (au lieu d'écrire « N » dans le groupe).
            rang.append({"text": "❌", "callback_data": f"ref:{c['id']}"})
        if c["statut"] not in ("open", "caree") and not c.get("retour_de"):
            # Retour à la demande (1 h ou 2 après) : un appui, la course inverse part en « maintenant ».
            rang.append({"text": "↩️ Retour", "callback_data": f"ret:{c['id']}"})
        lignes.append(rang)
        if est_web() and c["statut"] == "open":
            lignes.append([{"text": "↪️ Envoyer sur EasyTaxi", "callback_data": f"tall:{lot}"}])
    return {"inline_keyboard": lignes}


def courses_lot(lot):
    return sorted((c for c in state["courses"].values() if lot and c.get("lot") == lot), key=lambda c: c["cree_ts"])


def maj_lot(lot, nouveau=False, silencieux=False):
    """Met à jour (ou poste, si nouveau) le message d'un envoi, dans le groupe courant."""
    courses = courses_lot(lot)
    if not courses:
        return
    info = state.setdefault("lots", {}).setdefault(lot, {"chat": str(groupe()), "mid": None})
    texte = texte_lot(courses)
    # Si Telegram refuse : d'abord sans la couleur rouge, puis sans le lien privé
    # (profil sans nom d'utilisateur), puis sans les deux.
    for avec_lien, avec_style in ((True, True), (True, False), (False, True), (False, False)):
        clavier = clavier_lot(lot, courses, avec_lien, avec_style)
        if info.get("mid") and not nouveau:
            d = api("editMessageText", chat_id=info["chat"], message_id=info["mid"], text=texte, parse_mode="HTML",
                    reply_markup=clavier, link_preview_options={"is_disabled": True})
            if d.get("ok") or "not modified" in str(d.get("description", "")):
                return
        else:
            mid = envoyer(texte, reply_markup=clavier, silencieux=silencieux)
            if mid:
                info["mid"] = mid
                return


def detail_course(c):
    l = [f"🕐 {c['heure']}", f"📍 {c['depart']}", f"🏁 {c['arrivee']}"]
    if c.get("commentaire"):
        l.append(f"💬 {c['commentaire']}")
    if c.get("donneur_nom"):
        l.append(f"👤 Donnée par {c['donneur_nom']}")
    elif c.get("site"):
        l.append("🌐 Réservée sur le site")
    return "\n".join(l)


def bandeau(cb_id, titre, c, pied):
    """1er appui : petit bandeau qui disparaît seul (pas de « OK » à toucher, la ligne reste disponible)."""
    det = f"{c['heure']} · {c['depart']} → {c['arrivee']}"
    if c.get("commentaire"):
        det += f" · {c['commentaire']}"
    det = re.sub(r"\b\d{5}\s+", "", det) + f" · {c['donneur_nom']}"
    place = 200 - len(titre) - len(pied) - 2
    if len(det) > place:
        det = det[:max(0, place - 1)] + "…"
    repondre_callback(cb_id, f"{titre} {det}\n{pied}")


def fiche(titre, c, pied=""):
    """Fenêtre d'une course (200 caractères max) : on raccourcit le détail, jamais le titre ni la consigne."""
    place = 200 - len(titre) - len(pied) - 4
    det = re.sub(r"\b\d{5}\s+", "", detail_course(c))   # sans code postal, pour garder la place
    if len(det) > place:
        det = det[:max(0, place - 1)] + "…"
    return f"{titre}\n\n{det}" + (f"\n\n{pied}" if pied else "")


def alerte(cb_id, texte):
    if len(texte) > 200:
        texte = texte[:199] + "…"
    repondre_callback(cb_id, texte, alerte=True)


def deuxieme_appui(uid, action, ref):
    """True si c'est le 2e appui dans les 10 s ; sinon mémorise ce 1er appui."""
    now = time.time()
    for k, t in list(_confirmations.items()):
        if now - t > CONFIRMATION_SECONDES:
            del _confirmations[k]
    cle = (uid, action, ref)
    if cle in _confirmations:
        del _confirmations[cle]
        return True
    _confirmations[cle] = now
    return False


def callback_tableau(cb_id, user, uid, nom, action, ref):
    if action == "tann":
        if not est_admin(uid):
            alerte(cb_id, "Réservé aux administrateurs. Le donneur touche deux fois sa ligne pour la marquer prise ailleurs.")
            return
        _mode_annuler[uid] = time.time()
        alerte(cb_id, "Prise ailleurs (60 s) : touche deux fois la ligne concernée.")
        return
    if action == "tall":
        libres = [c for c in courses_lot(ref) if c["statut"] == "open"]
        if not est_admin(uid):
            alerte(cb_id, "Réservé aux administrateurs.")
        elif not libres:
            alerte(cb_id, "Aucune course libre à envoyer.")
        elif not deuxieme_appui(uid, "tall", ref):
            repondre_callback(cb_id, f"↪️ Envoyer sur {NOM_GROUPE} ? 👉 Touche encore pour confirmer")
        else:
            n = 0
            for c in libres:
                n += bool(transferer(c, user, silencieux=n > 0))
            repondre_callback(cb_id, f"Envoyée sur {NOM_GROUPE} ✅" if n == 1 else f"{n} courses envoyées sur {NOM_GROUPE} ✅")
        return
    c = state["courses"].get(ref)
    if not c:
        repondre_callback(cb_id, "Course introuvable.")
        return
    if c["statut"] == "trouvee" and (uid == c["donneur_id"] or est_admin(uid)):
        c["statut"], c["ferme_ts"] = "open", None
        maj_carte(c)
        repondre_callback(cb_id, "🟢 Course remise, elle est de nouveau libre.")
        return
    if c["statut"] != "open":
        copie = copie_de(c)
        if c["statut"] == "prise":
            info = f"✔️ Prise par {c['pris_par_nom']}"
        elif c["statut"] == "transferee" and copie and copie["statut"] == "prise":
            info = f"✔️ Prise par {copie['pris_par_nom']} sur {NOM_GROUPE}"
        elif c["statut"] == "transferee":
            info = f"Envoyée sur {NOM_GROUPE}"
        else:
            info = {"trouvee": "Trouvée ailleurs", "annulee": "Annulée", "arretee": "Arrêtée",
                    "expiree": "Personne ne l'a prise",
                    "caree": f"📲 Sur Caree par {c.get('caree_par') or '?'}"}.get(c["statut"], "Clôturée")
        alerte(cb_id, fiche(info, c))
        return
    # Sur un tirage, le donneur peut aussi s'inscrire : son appui l'inscrit (au lieu de « prise ailleurs »).
    # Pour la marquer prise ailleurs, un admin passe par « 🤝 Ailleurs ».
    annuler = (uid == c["donneur_id"] and not c.get("tirage")) \
        or (time.time() - _mode_annuler.get(uid, 0) < ANNULATION_SECONDES and est_admin(uid))
    if annuler:
        # Un seul appui ; une erreur se corrige en retouchant « 🤝 Ailleurs » (la course redevient libre).
        _mode_annuler.pop(uid, None)
        cloturer(c, "trouvee")
        repondre_callback(cb_id, "🤝 Prise ailleurs. Retouche le bouton pour la remettre.")
        return
    if c.get("tirage"):
        # Tirage : un appui inscrit, un 2e désinscrit ; le dé tranche 2 min après le 1er inscrit.
        if c.get("tirage_gagnant"):
            repondre_callback(cb_id, "🎲 Le dé roule déjà !")
            return
        ins = c.setdefault("inscrits", {})
        if str(uid) in ins:
            del ins[str(uid)]
            repondre_callback(cb_id, "Tu n'es plus inscrit au tirage.")
        else:
            ins[str(uid)] = {"nom": nom, "username": user.get("username")}
            c.setdefault("tirage_fin", None)
            if not c["tirage_fin"]:
                c["tirage_fin"] = time.time() + TIRAGE_SECONDES
            repondre_callback(cb_id, "🎲 Inscrit au tirage ! Retouche pour te désinscrire.")
        if not ins:
            c["tirage_fin"] = None
        maj_carte(c)
        return
    if c.get("caree"):
        # Réservation du site pour un autre jour : celui qui touche la rentre dans Caree.
        prendre_caree(c, uid, nom)
        repondre_callback(cb_id)
        return
    # Les infos sont dans la bulle : un seul appui suffit pour prendre la course.
    c.setdefault("refus", {}).pop(str(uid), None)
    c["pris_par_id"], c["pris_par_nom"] = uid, nom
    c["pris_par_username"] = user.get("username")
    cloturer(c, "prise")
    signaler_site(c, nom)
    retirer_libre(uid)
    repondre_callback(cb_id, "Course prise ✅")


# --------------------------------------------------------------------------- courses

def cloturer(c, statut):
    c["statut"] = statut
    c["ferme_ts"] = time.time()
    supprimer(c.get("rappel_id"), c.get("chat"))
    c["rappel_id"] = None
    maj_carte(c)


def envoyer_rappel(c):
    supprimer(c.get("rappel_id"))
    c["dernier_rappel_ts"] = time.time()
    c["nb_rappels"] = c.get("nb_rappels", 0) + 1
    # 1er rappel discret ; à partir du 2e, une alerte plus visible.
    titre = ("⏰ <b>Course toujours libre</b>" if c["nb_rappels"] == 1
             else f"🚨 <b>ATTENTION · course toujours dans le besoin</b> ({c['nb_rappels']}e rappel)")
    c["rappel_id"] = envoyer(
        f"{titre} · {echapper(c['heure'])}\n"
        f"{echapper(c['depart'])} → {echapper(c['arrivee'])}\n"
        f"<i>Donnée par {echapper(c['donneur_nom'])}</i>",
        reply_markup={"inline_keyboard": [[
            {"text": "✅ Accepter", "callback_data": f"acc:{c['id']}"},
            {"text": "❌ Refuser", "callback_data": f"ref:{c['id']}"},
            {"text": "⏹ Stop", "callback_data": f"stop:{c['id']}"},
        ]]},
        reply_to=c["message_id"],
    )


def publier_course(w):
    with dans(w.get("chat")):
        return _publier_course(w)


def _publier_course(w):
    cid = str(state["next_id"])
    state["next_id"] += 1
    c = {
        "id": cid,
        "chat": groupe(),
        "source": w.get("source"),
        "donneur_id": w["uid"],
        "donneur_nom": w["nom"],
        "heure": w["heure"],
        "depart": w["depart"],
        "arrivee": w["arrivee"],
        "commentaire": w.get("commentaire", ""),
        "demain": bool(w.get("demain")),
        "urgent": bool(w.get("urgent")),
        "retour_de": w.get("retour_de"),
        "site": w.get("site"),
        "caree": bool(w.get("caree")),
        "jour": w.get("jour"),
        "patient": w.get("patient"),
        "tirage": bool(w.get("tirage")),
        "inscrits": {},
        "poste_a": datetime.now(TZ).strftime("%H:%M"),
        "cree_ts": time.time(),
        "dernier_rappel_ts": time.time(),
        "statut": "open",
        "pris_par_id": None,
        "pris_par_nom": None,
        "refus": {},
        "message_id": None,
        "rappel_id": None,
    }
    if w.get("deja_tony"):
        # Ancien client de Tony : la course arrive déjà à son nom.
        c["statut"], c["pris_par_nom"], c["ferme_ts"] = "prise", "Tony", time.time()
    if True:
        # Les deux groupes : pas de carte, un message par envoi (lot), mis à jour sur place.
        c["lot"] = w.get("lot") or cid
        state["courses"][cid] = c
        if not w.get("sans_tableau"):
            maj_lot(c["lot"], nouveau=True, silencieux=bool(w.get("silencieux")))
        if not c["demain"]:
            lancer_proches(cid)
        return c
    # Plusieurs courses d'un coup : seule la 1re fait sonner les téléphones.
    mid = envoyer(texte_course(c), reply_markup=clavier_course(c), silencieux=bool(w.get("silencieux")))
    if not mid:
        global COPIER_LABEL
        if COPIER_LABEL != "Copier":
            COPIER_LABEL = "Copier"
            mid = envoyer(texte_course(c), reply_markup=clavier_course(c))
    if not mid:
        envoyer("⚠️ La course n'a pas pu être publiée, réessaie.")
        return
    c["message_id"] = mid
    state["courses"][cid] = c
    return c


# --------------------------------------------------------------------------- saisie guidée

def envoyer_question(w):
    etape = w["step"]
    boutons = [{"text": "❌ Annuler", "callback_data": f"wcancel:{w['uid']}"}]
    if etape == "commentaire":
        boutons.insert(0, {"text": "⏭ Passer", "callback_data": f"wskip:{w['uid']}"})
    w["prompt_id"] = envoyer(
        f"🚖 <b>Course de {echapper(w['nom'])}</b>\n{QUESTIONS[etape]}",
        reply_markup={"inline_keyboard": [boutons]},
    )


def demarrer_saisie(user):
    uid = user["id"]
    ancien = state["wizards"].pop(str(uid), None)
    if ancien:
        supprimer(ancien.get("prompt_id"))
    w = {"uid": uid, "nom": nom_affiche(user), "step": "heure", "debut": time.time(), "prompt_id": None, "chat": groupe()}
    state["wizards"][str(uid)] = w
    envoyer_question(w)


def terminer_saisie(w):
    state["wizards"].pop(str(w["uid"]), None)
    publier_course(w)


def avancer_saisie(w, texte):
    supprimer(w.get("prompt_id"))
    valeur = nettoyer_champ(texte)
    etape = w["step"]
    w[etape] = normaliser_heure(valeur) if etape == "heure" else valeur
    w["debut"] = time.time()
    suivante = ORDRE_ETAPES.index(etape) + 1
    if suivante < len(ORDRE_ETAPES):
        w["step"] = ORDRE_ETAPES[suivante]
        envoyer_question(w)
    else:
        terminer_saisie(w)



# --------------------------------------------------------------------------- mini-application (formulaire)

PAGE_FORMULAIRE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>Donner une course</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@500;600;700&display=swap" rel="stylesheet">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:var(--tg-theme-bg-color,#ffffff);--fg:var(--tg-theme-text-color,#111);--hint:var(--tg-theme-hint-color,#7d8590);
--btn:var(--tg-theme-button-color,#2481cc);--btnfg:var(--tg-theme-button-text-color,#fff);--card:var(--tg-theme-secondary-bg-color,#f1f3f5);
--line:rgba(127,127,127,.25)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;padding:22px 18px 40px;background:var(--bg);color:var(--fg);font:16px/1.3 "Poppins",-apple-system,Roboto,"Segoe UI",sans-serif}
h1{margin:6px 0 4px;text-align:center;font-size:27px;font-weight:700;letter-spacing:.2px}
.trait{width:56px;height:4px;border-radius:4px;background:var(--btn);margin:10px auto 26px}
label{display:block;font-size:12px;font-weight:600;letter-spacing:.8px;text-transform:uppercase;color:var(--hint);margin:18px 4px 7px}
input{width:100%;padding:15px 16px;font:500 18px "Poppins",-apple-system,Roboto,sans-serif;border:2px solid transparent;border-radius:14px;background:var(--card);color:var(--fg);outline:none;transition:border-color .15s}
input:focus{border-color:var(--btn)}
input::placeholder{color:var(--hint);opacity:.7;font-weight:400}
.ligne{display:flex;gap:10px}
.ligne input{flex:1;min-width:0}
.hm{flex:1;display:flex;align-items:center;gap:8px;min-width:0}
.hm span{font-size:26px;font-weight:600;color:var(--hint)}
.hm input{text-align:center;font-size:24px;font-weight:600;padding-left:0;padding-right:0}
.micro{position:absolute;right:8px;top:50%;transform:translateY(-50%);width:38px;height:38px;border:0;border-radius:19px;background:transparent;font-size:20px;padding:0}
.micro.ecoute{background:rgba(229,72,77,.3)}
.jour{display:flex;gap:8px;margin-top:8px}
.jour button{flex:1;padding:9px;border:2px solid var(--line);border-radius:12px;background:transparent;color:var(--hint);font:600 15px "Poppins",-apple-system,Roboto,sans-serif}
.jour button.actif{border-color:var(--btn);background:var(--btn);color:var(--btnfg)}
.maintenant{flex:0 0 auto;padding:0 18px;border:2px solid var(--btn);border-radius:14px;background:transparent;color:var(--btn);font:600 16px "Poppins",-apple-system,Roboto,sans-serif}
.maintenant.actif{background:var(--btn);color:var(--btnfg)}
.champ{position:relative}
.raccourcis{display:flex;gap:6px;margin:6px 0 2px;white-space:nowrap}
.raccourcis button{flex:1;min-width:0;border:1px solid var(--line);background:var(--card);color:var(--text);border-radius:999px;padding:5px 4px;font-size:12.5px;font-weight:600;line-height:1.2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.raccourcis button.choisi{background:#2481cc;border-color:#2481cc;color:#fff}
.liste{position:absolute;left:0;right:0;top:calc(100% + 6px);z-index:20;background:var(--bg);border:1px solid var(--line);border-radius:14px;box-shadow:0 10px 28px rgba(0,0,0,.28);overflow:hidden;display:none}
.liste div{padding:12px 16px;border-top:1px solid var(--line);font-size:16px;font-weight:500}
.liste div:first-child{border-top:0}
.liste div small{display:block;color:var(--hint);font-size:13px;font-weight:400;margin-top:1px}
.liste div:active{background:var(--card)}
.envoyer{width:100%;margin-top:30px;padding:17px;font:600 18px "Poppins",-apple-system,Roboto,sans-serif;border:0;border-radius:14px;background:var(--btn);color:var(--btnfg)}
.envoyer:disabled{opacity:.55}
.urgent{width:100%;margin-top:22px;padding:13px;font:700 16px "Poppins",-apple-system,Roboto,sans-serif;border:2px solid #e5484d;border-radius:14px;background:transparent;color:#e5484d}
.urgent.actif{background:#e5484d;color:#fff}
.options{display:flex;gap:10px}.options button{flex:1}
.tirage{width:100%;margin-top:22px;padding:13px;font:700 16px "Poppins",-apple-system,Roboto,sans-serif;border:2px solid #8b5cf6;border-radius:14px;background:transparent;color:#8b5cf6}
.tirage.actif{background:#8b5cf6;color:#fff}
.ajouter{display:none;width:100%;margin-top:22px;padding:14px;font:600 16px "Poppins",-apple-system,Roboto,sans-serif;border:2px dashed var(--line);border-radius:14px;background:transparent;color:var(--btn)}
.lot{display:flex;align-items:center;gap:10px;background:var(--card);border-radius:12px;padding:10px 12px;margin-bottom:8px;font-size:14px;font-weight:500}
.lot span{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.lot small{color:var(--hint);font-weight:600}
.lot button{border:0;background:transparent;color:var(--hint);font-size:18px;padding:0 4px}
.onglets{display:flex;gap:6px;background:var(--card);border-radius:14px;padding:4px;margin:0 0 6px}
.onglets button{flex:1;border:0;border-radius:11px;padding:10px 4px;background:transparent;color:var(--hint);font:600 13px "Poppins",-apple-system,Roboto,sans-serif}
.onglets button.actif{background:var(--btn);color:var(--btnfg)}
.ret{display:flex;align-items:center;gap:10px;background:var(--card);border-radius:14px;padding:12px;margin-top:10px;font-size:14px;line-height:1.35}
.ret span{flex:1;min-width:0}.ret small{display:block;color:var(--hint);margin-top:3px}
.ret button{border:0;border-radius:10px;padding:10px 12px;background:var(--btn);color:var(--btnfg);font:600 14px "Poppins",-apple-system,Roboto,sans-serif;white-space:nowrap}
.ret button:disabled{opacity:.45}
.ret{flex-wrap:wrap}.ret .bts{display:flex;gap:8px;width:100%}.ret .bts button{flex:1}
.ret .lien{background:#16a34a}
.ret .url{width:100%;display:flex;gap:8px;align-items:center;background:var(--bg);border-radius:10px;padding:8px 10px;font-size:13px;word-break:break-all}
.ret .url span{flex:1}.ret .url button{background:transparent;color:var(--btn);padding:4px 6px}
.cl{display:flex;align-items:center;gap:8px;padding:10px 2px;border-bottom:1px solid var(--line);font-size:14px;line-height:1.3}
.cl span{flex:1;min-width:0}.cl small{display:block;color:var(--hint);font-size:12px;margin-top:2px}
.cl button{flex:none;width:42px;height:42px;border:0;border-radius:11px;background:var(--card);font-size:17px}
.cl .f{background:#16a34a}.cl .p{background:#b45309}
.ch{font-size:11px;font-weight:700;letter-spacing:.8px;color:var(--hint);margin:16px 2px 2px}
#msg-caree{margin-top:14px;color:var(--hint);text-align:center;font-size:15px;white-space:pre-line}
#msg-ret{margin-top:14px;color:var(--hint);text-align:center;font-size:15px}
#msg{margin-top:14px;color:#e5484d;min-height:22px;font-size:15px;text-align:center}
</style></head><body>
<h1>Donner une course</h1>
<div class="trait"></div>
<div class="onglets"><button type="button" id="o-nouv" class="actif">Nouvelle course</button><button type="button" id="o-ret">📋 Mes courses</button><button type="button" id="o-caree">📲 Caree</button></div>
<div id="p-caree" style="display:none"><div id="liste-caree"></div><div id="msg-caree"></div></div>
<div id="p-ret" style="display:none"><div id="liste-ret"></div><div id="msg-ret"></div></div>
<div id="p-nouv">
<div id="lot"></div>

<label for="hh">Heure</label>
<div class="ligne">
  <div class="hm"><input id="hh" inputmode="numeric" pattern="[0-9]*" placeholder="--" autocomplete="off" maxlength="2"><span>:</span><input id="mm" inputmode="numeric" pattern="[0-9]*" placeholder="--" autocomplete="off" maxlength="2"></div>
  <button type="button" class="maintenant" id="maintenant">Maintenant</button>
</div>
<div class="jour"><button type="button" id="auj" class="actif">Aujourd'hui</button><button type="button" id="dem">Demain</button></div>

<label for="depart">Départ</label>
<div class="champ"><input id="depart" placeholder="Ex : Gare de Nice" autocomplete="off" maxlength="120"><div class="liste" id="liste-depart"></div></div>
<div class="raccourcis" data-pour="depart"><button type="button" data-adr="Hôpital Les Sources, Nice">Sources</button><button type="button" data-adr="Cyclotron, 227 avenue de la Lanterne, Nice">Cyclotron</button><button type="button" data-adr="Hôpital Pasteur 2, Nice">Pasteur</button><button type="button" data-adr="Hôpital de l'Archet, Nice">L'Archet</button></div>

<label for="arrivee">Arrivée</label>
<div class="champ"><input id="arrivee" placeholder="Ex : Aéroport Nice" autocomplete="off" maxlength="120"><div class="liste" id="liste-arrivee"></div></div>
<div class="raccourcis" data-pour="arrivee"><button type="button" data-adr="Hôpital Les Sources, Nice">Sources</button><button type="button" data-adr="Cyclotron, 227 avenue de la Lanterne, Nice">Cyclotron</button><button type="button" data-adr="Hôpital Pasteur 2, Nice">Pasteur</button><button type="button" data-adr="Hôpital de l'Archet, Nice">L'Archet</button></div>

<label for="commentaire">Commentaire (facultatif)</label>
<input id="commentaire" placeholder="Ex : 2 passagers, bagages" autocomplete="off" maxlength="120">

<div class="options"><button class="urgent" id="urgent" type="button">🚨 Urgent</button><button class="tirage" id="tirage" type="button">🎲 Tirage</button></div>
<button class="ajouter" id="plus" type="button">＋ Ajouter une course</button>
<button class="envoyer" id="ok" type="button">Envoyer au groupe</button>
<div id="msg"></div>
</div>

<script>
var tg=(window.Telegram&&window.Telegram.WebApp)||{ready:function(){},expand:function(){},close:function(){},initData:""};
try{tg.ready();tg.expand();}catch(e){}
try{var sp=(tg.initDataUnsafe||{}).start_param||"";if(sp==="carte"){location.replace("/carte"+location.hash);}else if(sp.indexOf("libre")===0){location.replace("/libre"+location.hash);}}catch(e){}
var $=function(id){return document.getElementById(id)};
function tap(){try{tg.HapticFeedback.impactOccurred("light");}catch(e){}}

/* Heure + bouton Maintenant */
var maintenant=false;
function majMaintenant(actif){
  maintenant=actif;
  $("maintenant").classList.toggle("actif",actif);
  if(actif){$("hh").value="";$("mm").value="";}
}
$("maintenant").addEventListener("click",function(){tap();majMaintenant(!maintenant);});
/* Heure en deux cases HH : MM, clavier numérique, saut automatique vers les minutes */
function deux(v){v=String(v||"");return v.length<2?("0"+v).slice(-2):v;}
function getHeure(){
  var h=$("hh").value.replace(/[^0-9]/g,""),m=$("mm").value.replace(/[^0-9]/g,"");
  if(!h)return "";
  return deux(h)+"h"+deux(m||"00");
}
$("hh").addEventListener("input",function(){
  var v=this.value.replace(/[^0-9]/g,"").slice(0,2);
  if(v.length===1&&+v>2){v="0"+v;}            /* 9 -> 09 */
  if(v.length===2&&+v>23){v="23";}
  this.value=v;
  if(v&&maintenant){majMaintenant(false);this.value=v;}
  if(v.length===2){$("mm").focus();}
});
$("mm").addEventListener("input",function(){
  var v=this.value.replace(/[^0-9]/g,"").slice(0,2);
  if(v.length===1&&+v>5){v="0"+v;}            /* 7 -> 07 */
  if(v.length===2&&+v>59){v="59";}
  this.value=v;
  if(maintenant&&v){majMaintenant(false);this.value=v;}
});
$("hh").addEventListener("blur",function(){if(this.value.length===1){this.value=deux(this.value);}});
$("mm").addEventListener("blur",function(){if(this.value.length===1){this.value=deux(this.value);}});
["hh","mm"].forEach(function(id){$(id).addEventListener("focus",function(){if(maintenant){majMaintenant(false);}});});
majMaintenant(true); /* « Maintenant » coché d'office : on gagne un geste en roulant */

/* Aujourd'hui / Demain : pour demain, l'heure est obligatoire (pas de « Maintenant ») */
var demain=false;
function majJour(d){
  demain=d;
  $("auj").classList.toggle("actif",!d);
  $("dem").classList.toggle("actif",d);
  $("maintenant").style.display=d?"none":"";
  if(d){majMaintenant(false);$("hh").focus();}
  else{majMaintenant(true);}
}
$("auj").addEventListener("click",function(){tap();majJour(false);});
$("dem").addEventListener("click",function(){tap();majJour(true);});

/* Adresses : suggestions (facultatives, on peut toujours écrire librement) */
function suggestions(idInput,idListe){
  var inp=$(idInput),liste=$(idListe),minuteur=null,ctl=null,appui=null;
  function cacher(){
    /* Liste qui se ferme (choix, défilement, clavier qui se range) : les raccourcis en dessous
       ignorent les appuis pendant un court instant, pour ne pas être touchés par erreur. */
    if(liste.style.display==="block")window.__choixAdresse=Date.now();
    liste.style.display="none";liste.innerHTML="";appui=null;
  }
  function libelle(f){
    var p=f.properties||{};
    var principal=p.name||p.street||"";
    var lieu=p.city||p.locality||p.district||p.county||"";
    if(!principal)return null;
    return {texte:principal+(lieu&&lieu!==principal?", "+lieu:""),principal:principal,lieu:(lieu&&lieu!==principal)?lieu:""};
  }
  function locaux(q){
    var n=sansAccents(q),res=[];
    if(n.length<2)return res;
    ETAB.forEach(function(e){
      /* raccourci exact d'abord (« che »), puis début de raccourci, puis nom qui contient le texte */
      var rang=e[1].indexOf(n)>=0?0:e[1].some(function(a){return a.indexOf(n)===0;})?1
        :(n.length>=3&&sansAccents(e[0]).indexOf(n)>=0)?2:-1;
      if(rang>=0){var p=e[0].split(", ");res.push({rang:rang,texte:e[0],principal:p[0],lieu:p.slice(1).join(", ")});}
    });
    res.sort(function(x,y){return x.rang-y.rang;});
    return res.slice(0,3);
  }
  function afficher(features){
    var vus={},items=[];
    locaux(inp.value).forEach(function(l){vus[l.texte]=1;items.push(l);});
    (features||[]).forEach(function(f){
      var l=libelle(f);
      if(l&&!vus[l.texte]){vus[l.texte]=1;items.push(l);}
    });
    liste.innerHTML="";
    if(!items.length){cacher();return;}
    items.slice(0,5).forEach(function(l){
      var d=document.createElement("div");
      d.appendChild(document.createTextNode(l.principal));
      if(l.lieu){var s=document.createElement("small");s.textContent=l.lieu;d.appendChild(s);}
      /* Une adresse n'est choisie que sur un vrai appui (doigt posé puis levé sans bouger) :
         faire défiler la page avec le doigt posé sur la liste ne choisit plus rien. */
      d.addEventListener("pointerdown",function(e){appui={x:e.clientX,y:e.clientY,t:Date.now()};});
      d.addEventListener("pointerup",function(e){
        if(!appui)return;
        var bouge=Math.abs(e.clientY-appui.y)>8||Math.abs(e.clientX-appui.x)>8,long=Date.now()-appui.t>600;
        appui=null;
        if(bouge||long)return;
        /* La liste se ferme juste après : le « clic » qui suit le doigt levé tomberait sur les
           raccourcis d'hôpitaux en dessous. On note l'instant pour que ces raccourcis l'ignorent. */
        window.__choixAdresse=Date.now();
        inp.value=l.texte;cacher();tap();
      });
      d.addEventListener("pointercancel",function(){appui=null;});
      d.addEventListener("mousedown",function(e){e.preventDefault();});
      liste.appendChild(d);
    });
    liste.style.display="block";
  }
  function chercher(q){
    if(ctl){try{ctl.abort();}catch(e){}}
    ctl=(window.AbortController?new AbortController():null);
    /* Deux sources en parallèle : base nationale des adresses (IGN) puis OpenStreetMap (Photon).
       Si l'une ne répond pas, l'autre suffit. */
    var opt=ctl?{signal:ctl.signal}:{},ban=[],osm=[];
    function maj(){if(inp.value.trim()===q&&document.activeElement===inp)afficher(ban.concat(osm));}
    fetch("https://data.geopf.fr/geocodage/search?autocomplete=1&limit=5&lat=43.70&lon=7.26&q="+encodeURIComponent(q),opt)
      .then(function(r){return r.json();}).then(function(j){ban=j.features||[];maj();}).catch(function(){});
    fetch("https://photon.komoot.io/api/?lang=fr&limit=6&lat=43.70&lon=7.26&location_bias_scale=0.7&q="+encodeURIComponent(q),opt)
      .then(function(r){return r.json();}).then(function(j){osm=j.features||[];maj();}).catch(function(){});
  }
  inp.addEventListener("input",function(){
    clearTimeout(minuteur);
    var q=inp.value.trim();
    if(q.length<2){cacher();return;}
    afficher([]);
    if(q.length<3)return;
    minuteur=setTimeout(function(){chercher(q);},260);
  });
  inp.addEventListener("blur",function(){setTimeout(function(){if(!appui)cacher();},250);});
  /* Dès qu'on fait défiler la page, la liste se ferme : elle ne gêne plus pour descendre. */
  window.addEventListener("scroll",function(){if(liste.style.display==="block"&&!appui)cacher();},{passive:true});
  liste.addEventListener("touchmove",function(){appui=null;cacher();},{passive:true});
}
suggestions("depart","liste-depart");
suggestions("arrivee","liste-arrivee");
/* Raccourcis sous Départ / Arrivée : un appui remplit l'adresse */
document.querySelectorAll(".raccourcis").forEach(function(r){
  var inp=$(r.getAttribute("data-pour"));
  function maj(){Array.prototype.forEach.call(r.children,function(b){b.classList.toggle("choisi",b.getAttribute("data-adr")===inp.value);});}
  Array.prototype.forEach.call(r.children,function(b){
    b.addEventListener("click",function(e){
      /* Ignoré juste après le choix d'une adresse dans la liste, ou si une liste est ouverte
         au-dessus : c'était un appui sur la liste, pas sur ce raccourci. */
      var listeOuverte=Array.prototype.some.call(document.querySelectorAll(".liste"),function(l){return l.style.display==="block";});
      if(listeOuverte||Date.now()-(window.__choixAdresse||0)<800){e.preventDefault();return;}
      inp.value=b.getAttribute("data-adr");maj();tap();inp.dispatchEvent(new Event("change"));
    });
  });
  inp.addEventListener("input",maj);inp.addEventListener("change",maj);
  r.maj=maj;
});

/* Raccourcis à l'écrit : taper « pasteur », « tzanck », « T2 »... en sortant du champ le remplace par le nom complet */
var ETAB=[
 ["Hôpital Pasteur 2, Nice",["pasteur","pasteur 2","p2","pst"]],
 ["Hôpital Pasteur 1, 30 voie Romaine, Nice",["pasteur 1","p1"]],
 ["Hôpital de l'Archet, Nice",["archet","archet 1","archet 2","l'archet","arc","a1","a2"]],
 ["Hôpital Lenval, Nice",["lenval","len"]],
 ["Hôpital Saint-Roch, Nice",["saint roch","saint-roch","st roch","str"]],
 ["Hôpital de Cimiez, Nice",["cimiez","cim"]],
 ["Hôpital Les Sources, Nice",["les sources","les sources b1","sources","src"]],
 ["Centre Antoine Lacassagne, Nice",["lacassagne","antoine lacassagne","cal","cac"]],
 ["Centre Antoine Lacassagne (bâtiment A), 33 avenue de Valombrose, Nice",["cal a","lacassagne a"]],
 ["Centre Antoine Lacassagne (bâtiment B), 33 avenue de Valombrose, Nice",["cal b","lacassagne b"]],
 ["Clinique Saint-George, Nice",["saint george","saint georges","saint-george","saint-georges","st george","stg","csg"]],
 ["Clinique du Parc Impérial, Nice",["parc imperial","cpi"]],
 ["Clinique Saint-Antoine, Nice",["saint antoine","saint-antoine","st antoine","sta"]],
 ["Clinique Saint-François, Nice",["saint francois","saint-francois","st francois","stf"]],
 ["Centre de Haute Énergie (CHE), 10 boulevard Pasteur, Nice",["che","haute energie","centre haute energie"]],
 ["Polyclinique Santa Maria, Nice",["santa maria","psm"]],
 ["Polyclinique Saint-Jean, Cagnes-sur-Mer",["saint jean","st jean","stj"]],
 ["Institut Arnault Tzanck, Saint-Laurent-du-Var",["tzanck","tz","iat","crc nice","iat st lo","iat saint laurent","iat slv"]],
 ["Hôpital Privé Arnault Tzanck, 122 avenue du Docteur Maurice Donat, Mougins",["iat mougins","tzanck mougins"]],
 ["Hôpital Sainte-Marie, 87 avenue Joseph Raybaud, Nice",["ste marie","sainte marie","st marie"]],
 ["Centre Hélio-Marin, 1090 avenue Julia, Vallauris",["chm","helio marin","centre helio marin"]],
 ["Centre Hospitalier Princesse Grace (CHPG), Monaco",["chpg","princesse grace"]],
 ["Aéroport Nice Côte d'Azur - Terminal 1",["t1","terminal 1"]],
 ["Aéroport Nice Côte d'Azur - Terminal 2",["t2","terminal 2"]],
 ["Aéroport Nice Côte d'Azur",["aeroport","aeroport de nice","aeroport nice"]],
 ["Gare de Nice-Ville",["gare","gare nice","gare de nice","thiers","sncf"]]
];
function sansAccents(t){return t.normalize("NFD").replace(/[\u0300-\u036f]/g,"").replace(/[’]/g,"'").toLowerCase().replace(/ +/g," ").trim();}
function resoudre(v){
  v=(v||"").trim();
  if(!v||/[0-9]{2,}/.test(v))return null;
  var n=sansAccents(v),exact=null,pref=[];
  ETAB.forEach(function(e){e[1].forEach(function(a){
    if(a===n){exact=e;}
    else if(n.length>=4&&a.indexOf(n)===0&&pref.indexOf(e)<0){pref.push(e);}
  });});
  if(exact)return exact[0];
  return pref.length===1?pref[0][0]:null;
}
["depart","arrivee"].forEach(function(id){
  $(id).addEventListener("blur",function(){var r=resoudre($(id).value);if(r)$(id).value=r;});
});

/* Dictée des adresses : bouton micro seulement si le navigateur sait écouter */
var SR=window.SpeechRecognition||window.webkitSpeechRecognition;
function micro(id){
  if(!SR)return;
  var inp=$(id),bt=document.createElement("button"),rec=null;
  bt.type="button";bt.className="micro";bt.textContent="🎙";
  inp.parentNode.appendChild(bt);inp.style.paddingRight="52px";
  bt.addEventListener("click",function(){
    tap();
    if(rec){try{rec.stop();}catch(e){}return;}
    try{
      rec=new SR();rec.lang="fr-FR";rec.interimResults=false;rec.maxAlternatives=1;
      bt.classList.add("ecoute");
      rec.onresult=function(e){
        var t=((e.results[0]||[])[0]||{}).transcript||"";t=t.trim();
        if(t){inp.value=t.charAt(0).toUpperCase()+t.slice(1);var r=resoudre(inp.value);if(r)inp.value=r;}
      };
      rec.onerror=function(){$("msg").textContent="Micro indisponible ici : utilise le micro du clavier.";};
      rec.onend=function(){rec=null;bt.classList.remove("ecoute");};
      rec.start();
    }catch(x){rec=null;bt.classList.remove("ecoute");$("msg").textContent="Micro indisponible ici : utilise le micro du clavier.";}
  });
}
micro("depart");micro("arrivee");

/* Envoi (Easy Web : plusieurs courses d'un coup avec « Ajouter une course ») */
var WEB=false;try{WEB=(tg.initDataUnsafe||{}).start_param==="web";}catch(e){}
var lot=[],urgent=false,tirage=false;
$("tirage").addEventListener("click",function(){tap();tirage=!tirage;$("tirage").classList.toggle("actif",tirage);});
$("urgent").addEventListener("click",function(){tap();urgent=!urgent;$("urgent").classList.toggle("actif",urgent);});
function courante(){
  var d={urgent:urgent,tirage:tirage,demain:demain,heure:maintenant?"maintenant":getHeure(),depart:$("depart").value.trim(),arrivee:$("arrivee").value.trim(),commentaire:$("commentaire").value.trim()};
  d.depart=resoudre(d.depart)||d.depart;d.arrivee=resoudre(d.arrivee)||d.arrivee;
  return d;
}
function vide(d){return !d.depart&&!d.arrivee&&!d.commentaire&&(maintenant||!getHeure());}
function verifier(d){
  if(demain&&!getHeure()){$("msg").textContent="Choisis l'heure de demain.";return false;}
  if(!d.heure||!d.depart||!d.arrivee){$("msg").textContent="Remplis l'heure, le départ et l'arrivée.";return false;}
  return true;
}
function libelleOk(){
  var n=lot.length+(vide(courante())?0:1);
  $("ok").textContent=n>1?"Envoyer les "+n+" courses":"Envoyer au groupe";
}
function afficherLot(){
  var z=$("lot");z.innerHTML="";
  lot.forEach(function(d,i){
    var r=document.createElement("div");r.className="lot";
    var s=document.createElement("span");
    s.textContent=(d.urgent?"🚨 ":"")+(d.tirage?"🎲 ":"")+(d.demain?"demain ":"")+(d.heure==="maintenant"?"maint.":d.heure)+" · "+d.depart.split(",")[0]+" → "+d.arrivee.split(",")[0];
    var k=document.createElement("small");k.textContent=(i+1)+".";
    var x=document.createElement("button");x.type="button";x.textContent="✕";
    x.addEventListener("click",function(){tap();lot.splice(i,1);afficherLot();});
    r.appendChild(k);r.appendChild(s);r.appendChild(x);z.appendChild(r);
  });
  libelleOk();
}
$("plus").style.display="block";
["depart","arrivee","commentaire","hh","mm"].forEach(function(id){$(id).addEventListener("input",libelleOk);});
$("plus").addEventListener("click",function(){
  var d=courante();
  if(!verifier(d))return;
  if(lot.length>=9){$("msg").textContent="10 courses maximum par envoi.";return;}
  tap();lot.push(d);$("msg").textContent="";
  $("depart").value="";$("arrivee").value="";$("commentaire").value="";$("hh").value="";$("mm").value="";
  document.querySelectorAll(".raccourcis").forEach(function(r){if(r.maj)r.maj();});
  urgent=false;$("urgent").classList.remove("actif");tirage=false;$("tirage").classList.remove("actif");
  if(demain){$("hh").focus();}else{majMaintenant(true);}   /* le jour reste celui de la course d'avant */
  afficherLot();window.scrollTo(0,0);
});
function envoyer(){
  var d=courante(),liste=lot.slice();
  if(!(liste.length&&vide(d))){if(!verifier(d))return;liste.push(d);}
  $("ok").disabled=true;$("ok").textContent="Envoi…";$("msg").textContent="";
  var corps=liste.length>1?{courses:liste}:liste[0];
  corps.initData=tg.initData;
  fetch("/api/course",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(corps)})
    .then(function(r){return r.json();})
    .then(function(j){
      if(j.ok){try{tg.HapticFeedback.notificationOccurred("success");}catch(e){}tg.close();setTimeout(function(){tg.close();},400);}
      else{$("msg").textContent=j.erreur||"Erreur, réessaie.";$("ok").disabled=false;libelleOk();}
    })
    .catch(function(){$("msg").textContent="Pas de connexion, réessaie.";$("ok").disabled=false;libelleOk();});
}
$("ok").addEventListener("click",envoyer);
/* Onglet « Retour » : mes courses du jour, un appui envoie le retour en « maintenant » */
function onglet(n){
  ["nouv","ret","caree"].forEach(function(k){$("o-"+k).classList.toggle("actif",k===n);$("p-"+k).style.display=k===n?"":"none";});
  if(n==="ret")chargerRetours();
  if(n==="caree")chargerCaree();
}
$("o-nouv").addEventListener("click",function(){tap();onglet("nouv");});
$("o-ret").addEventListener("click",function(){tap();onglet("ret");});
$("o-caree").addEventListener("click",function(){tap();onglet("caree");});
/* L'onglet Caree ne sert qu'à Easy Web (réservations du site) : caché dans EasyTaxi Group */
try{var spc=String((tg.initDataUnsafe||{}).start_param||"");if(spc.indexOf("web")!==0){$("o-caree").style.display="none";}
  if(spc==="webcaree"){onglet("caree");}}catch(e){}
/* Onglet « Caree » : mes courses à rentrer (✅ au bout de la ligne) et celles que personne n'a prises */
function apiCaree(chemin,id,ok){
  fetch(chemin,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData,id:id})})
    .then(function(r){return r.json();}).then(function(k){if(k.ok){try{tg.HapticFeedback.notificationOccurred("success");}catch(e){}ok();}else{$("msg-caree").textContent=k.erreur||"Erreur, réessaie.";}})
    .catch(function(){$("msg-caree").textContent="Pas de connexion, réessaie.";});
}
function copierTexte(t,b){
  var fait=function(){b.textContent="✔️";};
  if(navigator.clipboard){navigator.clipboard.writeText(t).then(fait,function(){prompt("Copie :",t);});}else{prompt("Copie :",t);}
}
function ligneCaree(c,mienne){
  var d=document.createElement("div");d.className="cl";
  var s=document.createElement("span");var b0=document.createElement("b");b0.textContent=c.heure+" ";s.appendChild(b0);
  s.appendChild(document.createTextNode(court(c.depart)+" → "+court(c.arrivee)));
  var sm=document.createElement("small");sm.textContent=c.depart+" → "+c.arrivee+(c.infos?" · "+c.infos:"");s.appendChild(sm);
  if(c.patient){var pp=document.createElement("small");pp.style.color="var(--fg)";pp.appendChild(document.createTextNode("👤 "+(c.patient.nom||"?")));
    [c.patient.tel,c.patient.tel2].forEach(function(t){if(!t)return;pp.appendChild(document.createTextNode(" · 📞 "));
      var a=document.createElement("a");a.href="tel:"+t.replace(/ /g,"");a.textContent=t;a.style.color="var(--btn)";pp.appendChild(a);});
    s.appendChild(pp);}
  var bc=document.createElement("button");bc.type="button";bc.textContent="⧉";bc.addEventListener("click",function(){tap();copierTexte(c.copie,bc);});
  d.appendChild(s);d.appendChild(bc);
  if(mienne==="faite"){d.style.opacity=".55";var ok=document.createElement("button");ok.type="button";ok.textContent="✔️";ok.disabled=true;d.appendChild(ok);return d;}
  var ba=document.createElement("button");ba.type="button";ba.className=mienne?"f":"p";ba.textContent=mienne?"✅":"📲";
  ba.addEventListener("click",function(){
    tap();
    var faire=function(){ba.disabled=true;
      apiCaree(mienne?"/api/caree_fait":"/api/caree_prendre",c.id,function(){
        chargerCaree(mienne?"✅ Notée comme rentrée dans Caree.":"📲 Ajoutée à ta liste : rentre-la dans Caree puis touche ✅.");});};
    var q=mienne?"Tu l'as bien rentrée dans Caree ?":"Tu la prends pour la rentrer dans Caree ?";
    try{if(tg.showConfirm){tg.showConfirm(q,function(oui){if(oui)faire();});return;}}catch(e){}
    if(confirm(q))faire();
  });
  d.appendChild(ba);return d;
}
function chargerCaree(info){
  $("msg-caree").textContent="Chargement…";$("liste-caree").innerHTML="";
  fetch("/api/caree",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData})})
    .then(function(r){return r.json();}).then(function(j){
      if(!j.ok){$("msg-caree").textContent=j.erreur||"Erreur, réessaie.";return;}
      $("msg-caree").textContent=(typeof info==="string"?info+"\\n\\n":"")+((j.miennes.length||j.libres.length)?"⧉ copier · ✅ fait dans Caree · 📲 je la prends pour Caree":"Rien à rentrer dans Caree 👍");
      var z=$("liste-caree");
      if(j.miennes.length){var h=document.createElement("div");h.className="ch";h.textContent="À RENTRER PAR MOI";z.appendChild(h);
        j.miennes.forEach(function(c){z.appendChild(ligneCaree(c,true));});}
      if(j.libres.length){var h2=document.createElement("div");h2.className="ch";h2.textContent="PERSONNE NE L'A PRISE";z.appendChild(h2);
        j.libres.forEach(function(c){z.appendChild(ligneCaree(c,false));});}
      if((j.faites||[]).length){var h3=document.createElement("div");h3.className="ch";h3.textContent="DÉJÀ RENTRÉES (24 H)";z.appendChild(h3);
        j.faites.forEach(function(c){z.appendChild(ligneCaree(c,"faite"));});}
    }).catch(function(){$("msg-caree").textContent="Pas de connexion, réessaie.";});
}
function court(a){return String(a||"").split(",")[0];}
function chargerRetours(){
  $("msg-ret").textContent="Chargement…";$("liste-ret").innerHTML="";
  fetch("/api/mes_courses",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData})})
    .then(function(r){return r.json();}).then(function(j){
      if(!j.ok){$("msg-ret").textContent=j.erreur||"Erreur, réessaie.";return;}
      $("msg-ret").textContent=j.courses.length?"":"Aucune course donnée aujourd'hui.";
      j.courses.forEach(function(c){
        var d=document.createElement("div");d.className="ret";
        var s=document.createElement("span");
        var b0=document.createElement("b");b0.textContent=c.heure+" ";s.appendChild(b0);
        s.appendChild(document.createTextNode(court(c.depart)+" → "+court(c.arrivee)));
        var sm=document.createElement("small");sm.textContent=c.envoye?"retour déjà envoyé":c.etat;s.appendChild(sm);
        var bts=document.createElement("div");bts.className="bts";
        var b=document.createElement("button");b.type="button";b.textContent=c.envoye?"Retour envoyé":"↩️ Retour";b.disabled=c.envoye||c.ouverte;
        var bl=document.createElement("button");bl.type="button";bl.className="lien";bl.textContent="📲 Lien patient";bl.disabled=!c.pris;
        bl.addEventListener("click",function(){
          tap();bl.disabled=true;
          fetch("/api/lien",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData,id:c.id})})
            .then(function(r){return r.json();}).then(function(k){
              bl.disabled=false;
              if(!k.ok){$("msg-ret").textContent=k.erreur||"Erreur, réessaie.";return;}
              var u=d.querySelector(".url");if(!u){u=document.createElement("div");u.className="url";d.appendChild(u);}
              u.innerHTML="";var t=document.createElement("span");t.textContent="🔗 "+k.url+" · valable 2 h";
              var cp=document.createElement("button");cp.type="button";cp.textContent="Copier";
              cp.addEventListener("click",function(){
                var fait=function(){cp.textContent="Copié ✅";};
                if(navigator.clipboard){navigator.clipboard.writeText(k.url).then(fait,function(){prompt("Copie le lien :",k.url);});}
                else{prompt("Copie le lien :",k.url);}
              });
              u.appendChild(t);u.appendChild(cp);
            }).catch(function(){bl.disabled=false;$("msg-ret").textContent="Pas de connexion, réessaie.";});
        });
        b.addEventListener("click",function(){
          tap();b.disabled=true;b.textContent="Envoi…";
          fetch("/api/retour",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData,id:c.id})})
            .then(function(r){return r.json();}).then(function(k){
              if(k.ok){try{tg.HapticFeedback.notificationOccurred("success");}catch(e){}b.textContent="Retour envoyé";sm.textContent="retour envoyé au groupe ✅";}
              else{b.disabled=false;b.textContent="↩️ Retour";$("msg-ret").textContent=k.erreur||"Erreur, réessaie.";}
            }).catch(function(){b.disabled=false;b.textContent="↩️ Retour";$("msg-ret").textContent="Pas de connexion, réessaie.";});
        });
        bts.appendChild(b);bts.appendChild(bl);d.appendChild(s);d.appendChild(bts);$("liste-ret").appendChild(d);
      });
    }).catch(function(){$("msg-ret").textContent="Pas de connexion, réessaie.";});
}
/* Fermeture automatique après 2 min d'inactivité (évite la barre « Dispatch » oubliée en bas) */
var idleT=null;
function armerIdle(){clearTimeout(idleT);idleT=setTimeout(function(){tg.close();},120000);}
["touchstart","click","input","keydown","scroll"].forEach(function(e){document.addEventListener(e,armerIdle,{passive:true});});
armerIdle();
/* Formulaire laissé en arrière-plan (barre « Dispatch » réduite) : fermé au bout de 45 s,
   pour que « Ouvrir le formulaire » l'ouvre du premier coup la fois suivante. */
var cacheT=null;
document.addEventListener("visibilitychange",function(){
  clearTimeout(cacheT);
  if(document.hidden){cacheT=setTimeout(function(){tg.close();},45000);}
});
</script></body></html>"""


PAGE_LIBRE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>Je suis libre</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:var(--tg-theme-bg-color,#fff);--fg:var(--tg-theme-text-color,#111);--hint:var(--tg-theme-hint-color,#7d8590);--card:var(--tg-theme-secondary-bg-color,#f1f3f5);--btn:var(--tg-theme-button-color,#2481cc);--btnfg:var(--tg-theme-button-text-color,#fff)}
html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);font:16px/1.4 -apple-system,Roboto,"Segoe UI",sans-serif}
.c{min-height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:24px;box-sizing:border-box}
.i{font-size:56px}h1{font-size:21px;margin:12px 0 6px}p{color:var(--hint);margin:0 0 18px}
button{border:0;border-radius:14px;padding:14px 22px;background:var(--btn);color:var(--btnfg);font:600 16px -apple-system,Roboto,sans-serif;display:none}
</style></head><body><div class="c"><div class="i" id="i">📍</div><h1 id="t">Position en cours…</h1><p id="p">Autorise la position si le téléphone la demande.</p><button id="b" type="button">Réessayer</button></div>
<script>
var tg=(window.Telegram&&window.Telegram.WebApp)||{ready:function(){},expand:function(){},close:function(){},initData:""};
try{tg.ready();}catch(e){}
function $(id){return document.getElementById(id);}
function fin(ok,titre,texte){$("i").textContent=ok?"✅":"⚠️";$("t").textContent=titre;$("p").textContent=texte;$("b").style.display=ok?"none":"inline-block";
  if(ok){try{tg.HapticFeedback.notificationOccurred("success");}catch(e){}setTimeout(function(){tg.close();},1500);}}
function envoyer(lat,lon){
  fetch("/api/libre",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData,lat:lat,lon:lon})})
    .then(function(r){return r.json();}).then(function(j){
      if(j.ok)fin(true,"Tu es libre, c'est noté !","Position gardée 30 min. La page se ferme toute seule.");
      else fin(false,"Pas enregistré",j.erreur||"Réessaie.");
    }).catch(function(){fin(false,"Pas de connexion","Réessaie dans un instant.");});
}
function lancer(){
  $("i").textContent="📍";$("t").textContent="Position en cours…";$("b").style.display="none";
  if(!navigator.geolocation){fin(false,"Position indisponible","Ton téléphone ne donne pas la position ici.");return;}
  navigator.geolocation.getCurrentPosition(function(p){envoyer(p.coords.latitude,p.coords.longitude);},
    function(){fin(false,"Position refusée","Tu restes « libre », mais sans le temps de trajet. Autorise la position pour l'afficher.");},
    {enableHighAccuracy:true,timeout:15000,maximumAge:60000});
}
$("b").addEventListener("click",lancer);
lancer();
</script></body></html>"""


PAGE_SUIVI = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Votre taxi</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
html,body{margin:0;height:100%;font:16px/1.4 -apple-system,Roboto,"Segoe UI",sans-serif;background:#fff;color:#111}
#app{display:flex;flex-direction:column;height:100%}
#haut{padding:12px 18px;font-weight:800;border-bottom:1px solid #eee}#haut span{color:#e5484d}
#map{flex:1;min-height:240px;background:#e8eef3}
#bas{padding:16px 18px 22px;box-shadow:0 -6px 18px rgba(0,0,0,.08)}
#eta{font-size:26px;font-weight:800}#eta b{color:#16a34a}
#sub{color:#555;font-size:15px;margin-top:4px}
#ch{display:flex;align-items:center;gap:12px;margin-top:14px;padding-top:14px;border-top:1px solid #eee}
#ch div:first-child{width:44px;height:44px;border-radius:50%;background:#111;color:#fff;display:flex;align-items:center;justify-content:center;font-size:22px}
#ch small{display:block;color:#666}
.t{font-size:30px;line-height:30px}
</style></head><body><div id="app">
<div id="haut">Easy<span>Taxi</span> · suivi de votre taxi</div>
<div id="map"></div>
<div id="bas"><div id="eta">Chargement…</div><div id="sub"></div>
<div id="ch" style="display:none"><div>🚕</div><div><b id="nom"></b><small>Taxi conventionné</small></div></div></div></div>
<script>
var jeton=location.pathname.split("/").pop();
var map=null;
try{map=L.map("map",{zoomControl:false}).setView([43.70,7.26],12);
L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:18,attribution:"© OpenStreetMap"}).addTo(map);}catch(e){map=null;}
var mTaxi=null,mPrise=null,cadre=false;
function icone(t){return L.divIcon({className:"",html:'<div class="t">'+t+'</div>',iconSize:[30,30],iconAnchor:[15,28]});}
function maj(){
  fetch("/api/suivi/"+jeton,{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){
    if(!d.ok){document.getElementById("eta").textContent="Ce lien a expiré";document.getElementById("sub").textContent="Le suivi n'est plus disponible.";return;}
    if(d.chauffeur){document.getElementById("ch").style.display="flex";document.getElementById("nom").textContent=d.chauffeur;}
    document.getElementById("sub").textContent="Prise en charge : "+d.depart;
    if(d.eta!=null&&d.taxi){document.getElementById("eta").innerHTML=d.eta<=1?"Votre taxi <b>arrive</b>":"Arrivée dans <b>"+d.eta+" min</b>";}
    else{document.getElementById("eta").textContent=d.pris?"Votre taxi est en route":"Recherche d'un taxi…";}
    if(!map)return;   /* carte indisponible : le texte suffit */
    if(d.prise){var p=[d.prise.lat,d.prise.lon];if(!mPrise)mPrise=L.marker(p,{icon:icone("📍")}).addTo(map);else mPrise.setLatLng(p);}
    if(d.taxi){var t=[d.taxi.lat,d.taxi.lon];if(!mTaxi)mTaxi=L.marker(t,{icon:icone("🚕")}).addTo(map);else mTaxi.setLatLng(t);}
    if(!cadre&&(mTaxi||mPrise)){cadre=true;var g=[];if(mTaxi)g.push(mTaxi.getLatLng());if(mPrise)g.push(mPrise.getLatLng());
      if(g.length>1)map.fitBounds(L.latLngBounds(g),{padding:[50,50]});else map.setView(g[0],15);}
  }).catch(function(){});
}
maj();setInterval(maj,15000);
</script></body></html>"""


PAGE_CARTE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>Carte</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
:root{--bg:var(--tg-theme-bg-color,#fff);--fg:var(--tg-theme-text-color,#111);--hint:var(--tg-theme-hint-color,#7d8590);--card:var(--tg-theme-secondary-bg-color,#f1f3f5);--btn:var(--tg-theme-button-color,#2481cc)}
html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);font:15px/1.3 -apple-system,Roboto,"Segoe UI",sans-serif}
#app{display:flex;flex-direction:column;height:100%}
#map{flex:1;min-height:200px}
#haut{padding:12px 16px;font-weight:600;font-size:17px;display:flex;justify-content:space-between;background:var(--card)}
#haut span{color:var(--hint);font-weight:500;font-size:13px;align-self:center}
#liste{max-height:30%;overflow:auto;background:var(--card);padding:6px 16px 12px}
.l{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid rgba(127,127,127,.2)}
.l small{color:var(--hint)}
.pin{width:30px;height:30px;border-radius:50%;background:#2ea6ff;border:2px solid #fff;color:#fff;font-weight:700;font-size:14px;display:flex;align-items:center;justify-content:center;box-shadow:0 1px 4px rgba(0,0,0,.5)}
.pin.gris{background:#6b7a89}
.pin.moi{background:#2fbf71}
.lab{position:absolute;top:32px;left:50%;transform:translateX(-50%);background:rgba(14,22,33,.85);color:#fff;border-radius:10px;padding:1px 8px;font-size:12px;white-space:nowrap}
#vide{position:absolute;z-index:999;top:90px;left:20px;right:20px;text-align:center;background:var(--card);border-radius:12px;padding:12px;color:var(--hint);display:none}
</style></head><body>
<div id="app"><div id="haut">Carte des collègues<span id="nb"></span></div>
<div style="position:relative;flex:1;display:flex"><div id="map"></div><div id="vide">Personne ne partage sa position pour l'instant.</div></div>
<div id="liste"></div></div>
<script>
var tg=(window.Telegram&&window.Telegram.WebApp)||{ready:function(){},expand:function(){},initData:""};
try{tg.ready();tg.expand();}catch(e){}
var map=L.map("map",{zoomControl:false}).setView([43.70,7.26],12);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:19,attribution:"© OpenStreetMap"}).addTo(map);
var marqueurs={},premier=true;
function age(s){return s<45?"à l'instant":s<3600?"il y a "+Math.max(1,Math.round(s/60))+" min":"il y a "+Math.round(s/3600)+" h";}
function esc(t){var d=document.createElement("div");d.textContent=t;return d.innerHTML;}
function rendre(j){
  var ps=j.positions||[],vus={},liste=document.getElementById("liste");liste.innerHTML="";
  ps.forEach(function(p,i){
    var cle=p.id;vus[cle]=1;
    var html='<div class="pin '+(p.actif?"":"gris")+'">'+esc(p.nom.charAt(0).toUpperCase())+'</div><div class="lab">'+esc(p.nom)+'</div>';
    var m=marqueurs[cle];
    if(m){m.setLatLng([p.lat,p.lon]);m.setIcon(L.divIcon({html:html,className:"",iconSize:[30,30],iconAnchor:[15,15]}));}
    else{marqueurs[cle]=L.marker([p.lat,p.lon],{icon:L.divIcon({html:html,className:"",iconSize:[30,30],iconAnchor:[15,15]})}).addTo(map);}
    var l=document.createElement("div");l.className="l";
    l.innerHTML="<span>"+(p.actif?"🟢 ":"⚪ ")+esc(p.nom)+"</span><small>"+age(p.age)+"</small>";
    l.onclick=function(){map.setView([p.lat,p.lon],15);};
    liste.appendChild(l);
  });
  Object.keys(marqueurs).forEach(function(c){if(!vus[c]){map.removeLayer(marqueurs[c]);delete marqueurs[c];}});
  document.getElementById("nb").textContent=ps.filter(function(p){return p.actif;}).length+" en ligne";
  document.getElementById("vide").style.display=ps.length?"none":"block";
  if(premier&&ps.length){premier=false;var b=L.latLngBounds(ps.map(function(p){return [p.lat,p.lon];}));map.fitBounds(b,{padding:[50,50],maxZoom:15});}
}
function charger(){
  fetch("/api/positions",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData})})
   .then(function(r){return r.json();}).then(function(j){if(j.ok)rendre(j);else document.getElementById("vide").textContent="Ouvre la carte depuis le groupe.",document.getElementById("vide").style.display="block";})
   .catch(function(){});
}
charger();setInterval(charger,10000);
</script></body></html>"""


def valider_init_data(init_data):
    """Vérifie la signature Telegram du formulaire et retourne l'utilisateur, ou None."""
    try:
        d = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        recu = d.pop("hash", None)
        if not recu:
            return None
        controle = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calcule = hmac.new(secret, controle.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calcule, recu):
            return None
        if time.time() - int(d.get("auth_date", "0")) > 86400:
            return None
        user = json.loads(d.get("user", "{}"))
        if user.get("id"):
            user["_start"] = d.get("start_param", "")
        return user if user.get("id") else None
    except Exception:
        return None


def creer_course_depuis_formulaire(corps):
    """Retourne (code HTTP, réponse JSON)."""
    user = valider_init_data(str(corps.get("initData", "")))
    if not user:
        return 403, {"ok": False, "erreur": "Formulaire non reconnu. Rouvre-le depuis le groupe."}
    # Ouvert depuis Easy Web (startapp=web) : la course est publiée dans Easy Web.
    chat = WEB_CHAT_ID if (str(user.get("_start") or "").startswith("web") and WEB_CHAT_ID) else CHAT_ID
    if not membre_de(user["id"], chat):
        return 403, {"ok": False, "erreur": "Réservé aux membres du groupe."}
    # Plusieurs courses d'un coup (formulaire Easy Web) : « courses » = liste ; sinon une seule.
    lot = corps.get("courses") if isinstance(corps.get("courses"), list) else [corps]
    if not lot or len(lot) > 10:
        return 400, {"ok": False, "erreur": "Entre 1 et 10 courses par envoi."}
    a_publier = []
    for i, x in enumerate(lot, 1):
        x = x if isinstance(x, dict) else {}
        n = f"Course {i} : " if len(lot) > 1 else ""
        err = lambda t: (400, {"ok": False, "erreur": (n + t) if n else t[0].upper() + t[1:]})
        heure = nettoyer_champ(str(x.get("heure", "")))
        depart = nettoyer_champ(str(x.get("depart", "")))
        arrivee = nettoyer_champ(str(x.get("arrivee", "")))
        commentaire = nettoyer_champ(str(x.get("commentaire", "")))
        if not (heure and depart and arrivee):
            return err("remplis l'heure, le départ et l'arrivée.")
        demain = bool(x.get("demain"))
        if demain and heure.lower() == "maintenant":
            return err("choisis l'heure de demain.")
        heure = normaliser_heure(heure)
        if demain:
            heure = f"demain {heure}"
        a_publier.append({"uid": user["id"], "nom": nom_affiche(user), "heure": heure, "demain": demain,
                          "depart": depart, "arrivee": arrivee, "commentaire": commentaire, "chat": chat,
                          "urgent": bool(x.get("urgent")), "tirage": bool(x.get("tirage")),
                          "sans_tableau": True})
    with LOCK, dans(chat):
        # Une petite bulle par course, l'une après l'autre ; seule la 1re fait sonner.
        for i, w in enumerate(a_publier):
            w["sans_tableau"] = False
            w["silencieux"] = i > 0
            publier_course(w)
        retirer_invitation(user["id"])
        retirer_libre(user["id"])
        sauver_etat()
    return 200, {"ok": True}


class FormulaireHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _repondre(self, code, contenu, type_="application/json; charset=utf-8"):
        octets = contenu.encode("utf-8") if isinstance(contenu, str) else contenu
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(octets)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(octets)

    def do_GET(self):
        if self.path.split("?")[0] == "/carte":
            self._repondre(200, PAGE_CARTE, "text/html; charset=utf-8")
        elif self.path.split("?")[0] == "/libre":
            self._repondre(200, PAGE_LIBRE, "text/html; charset=utf-8")
        elif self.path.startswith("/suivi/"):
            self._repondre(200, PAGE_SUIVI, "text/html; charset=utf-8")
        elif self.path.startswith("/api/suivi/"):
            jeton = re.sub(r"[^A-Za-z0-9_\-]", "", self.path.split("/api/suivi/", 1)[1].split("?")[0])[:40]
            self._repondre(200, json.dumps(etat_suivi(jeton), ensure_ascii=False))
        elif self.path.split("?")[0] in ("/", "/index.html"):
            self._repondre(200, PAGE_FORMULAIRE, "text/html; charset=utf-8")
        else:
            self._repondre(200, "ok", "text/plain; charset=utf-8")

    def do_POST(self):
        if self.path == "/api/positions":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                corps = json.loads(self.rfile.read(n).decode("utf-8")) if 0 < n <= 10000 else {}
                user = valider_init_data(str(corps.get("initData", "")))
                if not user or not membre_du_groupe(user["id"]):
                    self._repondre(403, json.dumps({"ok": False}))
                    return
                with LOCK:
                    res = liste_positions()
                self._repondre(200, json.dumps({"ok": True, "positions": res, "moi": user["id"]}, ensure_ascii=False))
            except Exception:
                logger.exception("Positions")
                self._repondre(400, json.dumps({"ok": False}))
            return
        if self.path == "/api/site":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                corps = json.loads(self.rfile.read(n).decode("utf-8")) if 0 < n <= 10000 else {}
                code, rep_ = recevoir_site(corps)
            except Exception:
                logger.exception("Réservation du site")
                code, rep_ = 400, {"ok": False}
            self._repondre(code, json.dumps(rep_))
            return
        if self.path == "/api/libre":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                corps = json.loads(self.rfile.read(n).decode("utf-8")) if 0 < n <= 10000 else {}
                user = valider_init_data(str(corps.get("initData", "")))
                chat = WEB_CHAT_ID if (user and user.get("_start") == "librew" and WEB_CHAT_ID) else CHAT_ID
                lat, lon = float(corps.get("lat")), float(corps.get("lon"))
                if not user or not membre_de(user["id"], chat) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    self._repondre(403, json.dumps({"ok": False, "erreur": "Réservé aux membres du groupe."}))
                    return
                with LOCK:
                    now = time.time()
                    ancienne = state["positions"].get(str(user["id"]))
                    fin = max(now + LIBRE_POSITION_SECONDES, ancienne["fin"] if ancienne else 0)
                    state["positions"][str(user["id"])] = {"nom": nom_affiche(user), "lat": lat, "lon": lon,
                                                           "ts": now, "fin": fin}
                    with dans(chat):
                        if cle_u(user["id"]) not in state["libres"]:
                            declarer_libre(user)
                        confirmer_libre(user)
                    # Courses libres du moment : on recalcule qui est le plus près.
                    for c in list(state["courses"].values()):
                        if str(c.get("chat")) == str(chat) and c["statut"] == "open" and not c.get("demain") \
                                and now - c["cree_ts"] < 2 * 3600:
                            lancer_proches(c["id"])
                    sauver_etat()
                self._repondre(200, json.dumps({"ok": True}))
            except Exception:
                logger.exception("Position libre")
                self._repondre(400, json.dumps({"ok": False, "erreur": "Position illisible."}))
            return
        if self.path in ("/api/caree", "/api/caree_fait", "/api/caree_prendre"):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                corps = json.loads(self.rfile.read(n).decode("utf-8")) if 0 < n <= 10000 else {}
                user = valider_init_data(str(corps.get("initData", "")))
                if not user or not WEB_CHAT_ID or not membre_de(user["id"], WEB_CHAT_ID):
                    self._repondre(403, json.dumps({"ok": False, "erreur": "Réservé aux membres d'Easy Web."}))
                    return
                with LOCK:
                    if self.path == "/api/caree":
                        a_rentrer, libres = courses_caree(WEB_CHAT_ID)
                        def vue(c, perso=False):
                            p = (c.get("patient") or {}) if perso else {}
                            return {"id": c["id"], "heure": c["heure"], "depart": c["depart"], "arrivee": c["arrivee"],
                                    "infos": c.get("commentaire", ""), "copie": texte_copie(c, avec_patient=perso),
                                    "patient": {"nom": p.get("nom"), "tel": p.get("telephone"), "tel2": p.get("telephone2")} if p else None}
                        faites = [c for c in state["courses"].values() if c.get("caree") and c["statut"] == "caree"
                                  and c.get("caree_fait") and c.get("caree_par_id") == user["id"]
                                  and str(c.get("chat")) == str(WEB_CHAT_ID) and time.time() - c.get("caree_ts", 0) < 86400]
                        rep_ = {"ok": True, "miennes": [vue(c, True) for c in a_rentrer if c.get("caree_par_id") == user["id"]],
                                "libres": [vue(c, True) for c in libres], "faites": [vue(c, True) for c in faites]}
                    else:
                        c = state["courses"].get(str(corps.get("id", "")))
                        if not c or str(c.get("chat")) != str(WEB_CHAT_ID) or not c.get("caree"):
                            rep_ = {"ok": False, "erreur": "Course introuvable."}
                        elif self.path == "/api/caree_fait":
                            with dans(WEB_CHAT_ID):
                                ok, msg = caree_fait(c, user["id"])
                            rep_ = {"ok": ok, "erreur": msg}
                        elif c["statut"] != "open":
                            rep_ = {"ok": False, "erreur": "Déjà prise par quelqu'un."}
                        else:
                            with dans(WEB_CHAT_ID):
                                prendre_caree(c, user["id"], nom_affiche(user))
                            rep_ = {"ok": True}
                        sauver_etat()
                self._repondre(200, json.dumps(rep_, ensure_ascii=False))
            except Exception:
                logger.exception("Caree")
                self._repondre(400, json.dumps({"ok": False, "erreur": "Requête invalide."}))
            return
        if self.path in ("/api/mes_courses", "/api/retour", "/api/lien"):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                corps = json.loads(self.rfile.read(n).decode("utf-8")) if 0 < n <= 10000 else {}
                user = valider_init_data(str(corps.get("initData", "")))
                chat = WEB_CHAT_ID if (user and str(user.get("_start") or "").startswith("web") and WEB_CHAT_ID) else CHAT_ID
                if not user or not membre_de(user["id"], chat):
                    self._repondre(403, json.dumps({"ok": False, "erreur": "Réservé aux membres du groupe."}))
                    return
                with LOCK:
                    if self.path == "/api/mes_courses":
                        rep_ = {"ok": True, "courses": courses_pour_retour(user)}
                    elif self.path == "/api/lien":
                        c = state["courses"].get(str(corps.get("id", "")))
                        if not c or str(c.get("chat")) != str(chat):
                            rep_ = {"ok": False, "erreur": "Course introuvable."}
                        else:
                            ok, val = creer_suivi(c, user)
                            hote = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
                            rep_ = {"ok": True, "url": f"https://{hote}/suivi/{val}"} if ok else {"ok": False, "erreur": val}
                            sauver_etat()
                    else:
                        c = state["courses"].get(str(corps.get("id", "")))
                        if not c or str(c.get("chat")) != str(chat):
                            rep_ = {"ok": False, "erreur": "Course introuvable."}
                        else:
                            with dans(chat):
                                ok, msg = faire_retour(c, user)
                            rep_ = {"ok": ok, "erreur": msg} if not ok else {"ok": True}
                            sauver_etat()
                self._repondre(200, json.dumps(rep_, ensure_ascii=False))
            except Exception:
                logger.exception("Retour")
                self._repondre(400, json.dumps({"ok": False, "erreur": "Requête invalide."}))
            return
        if self.path != "/api/course":
            self._repondre(404, json.dumps({"ok": False}))
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > 20000:
                raise ValueError
            corps = json.loads(self.rfile.read(n).decode("utf-8"))
            code, rep_ = creer_course_depuis_formulaire(corps)
        except Exception:
            logger.exception("Formulaire invalide")
            code, rep_ = 400, {"ok": False, "erreur": "Requête invalide."}
        self._repondre(code, json.dumps(rep_, ensure_ascii=False))


def demarrer_serveur_web():
    if not PORT:
        return
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), FormulaireHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    logger.info(f"Formulaire web en écoute sur le port {PORT}.")


# --------------------------------------------------------------------------- événements

def traiter_position(m, edite=False):
    """Position (en direct ou non) partagée dans le groupe ou en privé avec le bot."""
    chat = m.get("chat", {})
    user = m.get("from") or {}
    if user.get("is_bot") or not user.get("id") or not m.get("location"):
        return
    if str(chat.get("id")) == str(CHAT_ID):
        enregistrer_position(user, m, edite)
    elif chat.get("type") == "private" and membre_du_groupe(user["id"]):
        enregistrer_position(user, m, edite)
        if not edite:
            api("sendMessage", chat_id=chat["id"], text="✅ Position reçue. Tu apparais sur la carte du groupe.")


def repondre_prix(chat_id, message_id, texte):
    """« prix A pour B hdj » : estimation du prix, calculée à part pour ne pas bloquer le bot."""
    def travail():
        try:
            demande = prix.analyser(texte)
            res = demande if isinstance(demande, str) else prix.calculer(demande)
            corps = res if isinstance(res, str) else prix.texte_resultat(res, echapper)
        except Exception:
            logger.exception("Calcul de prix")
            corps = "Calcul impossible pour le moment, réessaie dans un instant."
        api("sendMessage", chat_id=chat_id, text=corps, parse_mode="HTML",
            reply_to_message_id=message_id, allow_sending_without_reply=True,
            link_preview_options={"is_disabled": True})
    threading.Thread(target=travail, daemon=True).start()


def message_prive(m):
    chat = m.get("chat", {})
    texte = (m.get("text") or "").strip()
    if prix.est_demande(texte) and membre_du_groupe((m.get("from") or {}).get("id")):
        repondre_prix(chat["id"], m["message_id"], texte)
        return
    if texte.lower().startswith("/start"):
        boutons = []
        if lien_carte():
            boutons.append({"text": "🗺️ Voir la carte", "url": lien_carte()})
        api("sendMessage", chat_id=chat["id"], parse_mode="HTML",
            text="📍 Pour apparaître sur la carte du groupe : 📎 → <b>Position</b> → <b>Partager ma position en direct</b> (8 h).",
            **({"reply_markup": {"inline_keyboard": [boutons]}} if boutons else {}))


# --------------------------------------------------------------------------- anti-liens
# Protection contre les liens piégés (« rejoignez notre nouveau groupe » qui vole les comptes) :
# dans tout groupe où le bot est admin, un message d'un non-admin qui contient un lien est
# supprimé tout de suite. Seuls les liens Google Maps et Waze (adresses) sont autorisés.

RE_LIEN = re.compile(
    r"(?:https?://|tg://|www\.)\S+"
    r"|\b(?:t|telegram)\.(?:me|dog)/\S+"
    r"|\b[a-z0-9][a-z0-9-]{1,62}\.(?:com|fr|net|org|io|me|ly|xyz|link|app|site|online|info|ru|top|click|live|shop|cc|co|biz|club|pro|vip|icu|store|tk|gg|to|su|win|bio)\b(?:/\S*)?",
    re.I,
)
_ADMINS_CACHE = {}
_ALERTES_LIENS = {}


def _hote(lien):
    lien = lien.strip().strip("()[]<>\"'.,;!?")
    if not re.match(r"^[a-z][a-z0-9+.-]*://", lien, re.I):
        lien = "https://" + lien
    try:
        return (urllib.parse.urlsplit(lien).hostname or "").lower()
    except ValueError:
        return ""


def _lien_autorise(lien):
    """Google Maps (maps.google.*, google.*/maps, maps.app.goo.gl, goo.gl/maps) et Waze."""
    l = lien.strip()
    if l.lower().startswith("tg://"):
        return False
    h = _hote(l)
    if not h:
        return False
    if re.search(r"(?:^|\.)waze\.com$", h) or h == "maps.app.goo.gl" or h.startswith("maps.google."):
        return True
    chemin = l.lower().split(h, 1)[-1]
    if re.match(r"^(?:www\.)?google\.[a-z.]{2,6}$", h) and chemin.startswith("/maps"):
        return True
    if h == "goo.gl" and chemin.startswith("/maps"):
        return True
    return False


def liens_du_message(m):
    """Tous les liens d'un message : texte, légende, liens cachés derrière un mot, boutons."""
    liens = []
    for champ_txt, champ_ent in (("text", "entities"), ("caption", "caption_entities")):
        txt = m.get(champ_txt) or ""
        for e in m.get(champ_ent) or []:
            if e.get("type") == "text_link" and e.get("url"):
                liens.append(e["url"])
            elif e.get("type") == "url":
                # Les positions Telegram comptent en UTF-16.
                brut = txt.encode("utf-16-le")
                liens.append(brut[e["offset"] * 2:(e["offset"] + e["length"]) * 2].decode("utf-16-le", "ignore"))
        liens.extend(x.group(0) for x in RE_LIEN.finditer(txt))
    for ligne in (m.get("reply_markup") or {}).get("inline_keyboard") or []:
        for b in ligne:
            for u in (b.get("url"), (b.get("web_app") or {}).get("url"), (b.get("login_url") or {}).get("url")):
                if u:
                    liens.append(u)
            if b.get("callback_game") is not None:
                liens.append("tg://jeu")
    # Aperçu de lien « caché » (carte avec bouton « Lancer » d'une mini-appli, lien invisible dans le texte).
    apercu = (m.get("link_preview_options") or {}).get("url")
    if apercu:
        liens.append(apercu)
    # Messages envoyés « via » un bot (cartes de mini-applis, jeux) : traités comme des liens.
    if m.get("via_bot") and (m.get("reply_markup") or m.get("game")):
        liens.append("tg://via_bot")
    return liens


def admin_du_chat(uid, chat_id):
    cle = (str(chat_id), str(uid))
    v = _ADMINS_CACHE.get(cle)
    if v and time.time() - v[1] < 600:
        return v[0]
    ok = statut_membre(uid, chat_id).get("status") in ("creator", "administrator")
    _ADMINS_CACHE[cle] = (ok, time.time())
    return ok


def garde_liens(m):
    """Supprime un message à lien interdit. Retourne True si le message a été supprimé."""
    chat = m.get("chat") or {}
    chat_id = chat.get("id")
    user = m.get("from") or {}
    if not chat_id or chat.get("type") not in ("group", "supergroup"):
        return False
    # Message posté au nom du groupe (admin anonyme) : autorisé.
    if (m.get("sender_chat") or {}).get("id") == chat_id:
        return False
    liens = [l for l in liens_du_message(m) if not _lien_autorise(l)]
    if not liens:
        return False
    if user.get("id") and admin_du_chat(user["id"], chat_id):
        return False
    d = api("deleteMessage", chat_id=chat_id, message_id=m.get("message_id"))
    if not d.get("ok"):
        logger.warning(f"Lien interdit non supprimé dans {chat.get('title')} (le bot doit être admin avec « Supprimer des messages »)")
        return False
    nom = nom_affiche(user) if user else (m.get("sender_chat") or {}).get("title", "?")
    logger.info(f"Lien interdit supprimé dans {chat.get('title')} : {nom}")
    avert = api("sendMessage", chat_id=chat_id, parse_mode="HTML", disable_notification=True,
                text=f"🔒 {echapper(nom)}, les liens sont interdits dans ce groupe (sauf Google Maps et Waze). Message supprimé.")
    mid = (avert.get("result") or {}).get("message_id")
    if mid:
        threading.Timer(10, supprimer, args=(mid, chat_id)).start()
    # Alerte privée aux admins (une fois toutes les 5 minutes par personne et par groupe).
    cle = (str(chat_id), str(user.get("id")))
    if time.time() - _ALERTES_LIENS.get(cle, 0) > 300:
        _ALERTES_LIENS[cle] = time.time()
        texte = (f"⚠️ <b>Lien bloqué</b> dans « {echapper(chat.get('title') or '')} » : message de "
                 f"<b>{echapper(nom)}</b> supprimé.\nS'il s'agit d'un lien « nouveau groupe », ce compte est "
                 f"sûrement piraté : bannissez-le temporairement et prévenez la personne.")
        for a in (api("getChatAdministrators", chat_id=chat_id).get("result") or []):
            au = a.get("user") or {}
            if not au.get("is_bot") and au.get("id"):
                api("sendMessage", chat_id=au["id"], text=texte, parse_mode="HTML",
                    link_preview_options={"is_disabled": True})
    return True


def traiter_message(m):
    chat = m.get("chat", {})
    if garde_liens(m):
        return
    if m.get("location"):
        traiter_position(m)
        return
    if chat.get("type") == "private":
        message_prive(m)
        return
    if not est_groupe(chat.get("id")):
        if chat.get("type") in ("group", "supergroup"):
            logger.warning(f"Message ignoré d'un autre groupe : id={chat.get('id')} ({chat.get('title')})")
        return
    with dans(chat.get("id")):
        traiter_message_groupe(m)


def traiter_message_groupe(m):
    user = m.get("from") or {}
    texte = (m.get("text") or "").strip()
    if user.get("is_bot") or not user.get("id") or not texte:
        return
    cafe = RE_CAFE.match(texte)
    if cafe and str(user["id"]) not in state["wizards"]:
        proposer_cafe(user, m["message_id"], cafe.group(1))
        return
    if prix.est_demande(texte):
        repondre_prix(groupe(), m["message_id"], texte)
        return
    commande = texte.split()[0].split("@")[0].lower() if texte.startswith("/") else None
    if commande in ("/clavier", "/start"):
        supprimer(m["message_id"])
        envoyer_clavier()
    elif commande == "/clavierdiscret":
        # Essai : repose les boutons puis efface le message au bout de 5 s,
        # pour vérifier si les boutons restent affichés chez les chauffeurs.
        supprimer(m["message_id"])
        mid = envoyer(
            "Boutons actifs en bas de l'écran.",
            reply_markup={
                "keyboard": [[{"text": BOUTON_DONNER}, {"text": BOUTON_LIBRE}]],
                "resize_keyboard": True,
                "is_persistent": True,
            },
            silencieux=True,
        )
        if mid:
            chat = groupe()
            threading.Timer(5, supprimer, args=(mid, chat)).start()
    elif commande == "/epingle":
        supprimer(m["message_id"])
        state.setdefault("epingles", {}).pop(groupe(), None)
        epingler_formulaire()
    elif texte == BOUTON_LIBRE:
        supprimer(m["message_id"])
        declarer_libre(user)
    elif texte == BOUTON_DONNER or texte in ANCIENS_BOUTONS_DONNER:
        supprimer(m["message_id"])
        if APP_LINK:
            inviter_formulaire(user)
        else:
            demarrer_saisie(user)
    elif commande is None:
        w = state["wizards"].get(str(user["id"]))
        if w:
            supprimer(m["message_id"])
            avancer_saisie(w, texte)


def traiter_callback(cb):
    cb_id = cb["id"]
    user = cb.get("from") or {}
    uid = user.get("id")
    nom = nom_affiche(user)
    msg = cb.get("message") or {}
    action, _, ref = (cb.get("data") or "").partition(":")
    if action == "cf":
        # « C'est fait dans Caree » : depuis le groupe ou depuis le rappel en privé.
        c = state["courses"].get(ref)
        if not c:
            repondre_callback(cb_id, "Course introuvable.")
            return
        with dans(c.get("chat")):
            ok, texte = caree_fait(c, uid)
        repondre_callback(cb_id, texte)
        if ok and msg.get("chat", {}).get("type") == "private":
            api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                text=f"✅ Rentrée dans Caree : {echapper(c['heure'])} {echapper(adresse_courte(c['depart']))} → "
                     f"{echapper(adresse_courte(c['arrivee']))}", parse_mode="HTML")
        return
    if not est_groupe(msg.get("chat", {}).get("id")):
        repondre_callback(cb_id)
        return
    with dans(msg["chat"]["id"]):
        traiter_callback_groupe(cb, cb_id, user, uid, nom, msg)


def signaler_site(c, nom):
    """Course Google Ads prise ou mise dans Caree depuis Telegram : l'espace partenaires du site la marque aussi."""
    pid = (c.get("site") or {}).get("pid")
    if not (pid and SITE_CLE):
        return
    def envoi():
        try:
            requests.post(f"{SITE_URL}/api/partenaires/telegram", json={"cle": SITE_CLE, "id": pid, "nom": nom}, timeout=8)
        except Exception:
            logger.exception("Signalement au site")
    threading.Thread(target=envoi, daemon=True).start()


JOURS_COURTS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
CAREE_RAPPEL_PREMIER = 30 * 60
CAREE_RAPPEL_SUIVANTS = 2 * 3600


def prendre_caree(c, uid, nom):
    c["caree_par"], c["caree_par_id"], c["caree_ts"], c["caree_fait"] = nom, uid, time.time(), False
    cloturer(c, "caree")
    signaler_site(c, nom)
    maj_liste_caree(c.get("chat"), reposter=True)


def caree_fait(c, uid):
    """Retourne (ok, message)."""
    if c["statut"] != "caree":
        return False, "Cette course n'est pas à rentrer dans Caree."
    if c.get("caree_fait"):
        return False, "Déjà notée ✅"
    if uid != c.get("caree_par_id") and not est_admin(uid):
        return False, f"C'est la course de {prenom(c.get('caree_par'))}."
    c["caree_fait"] = True
    maj_carte(c)
    maj_liste_caree(c.get("chat"))
    return True, "✅ Notée : rentrée dans Caree."


def courses_caree(chat):
    """(à rentrer, pas encore prises) pour ce groupe."""
    toutes = sorted((c for c in state["courses"].values() if str(c.get("chat")) == str(chat) and c.get("caree")),
                    key=lambda c: (c.get("jour") or "", c["cree_ts"]))
    a_rentrer = [c for c in toutes if c["statut"] == "caree" and not c.get("caree_fait")]
    libres = [c for c in toutes if c["statut"] == "open"]
    return a_rentrer, libres


def heure_courte(c):
    return c["heure"].replace("demain ", "dem. ").replace("aujourd'hui ", "")


def maj_liste_caree(chat, reposter=False):
    """Plus de liste « À rentrer dans Caree » dans le groupe : elle est dans l'onglet « 📲 Caree »
    du formulaire (bouton du message épinglé). On efface seulement un ancien message de liste."""
    ancien = state.setdefault("caree_msg", {}).pop(str(chat), None) if chat else None
    if ancien:
        supprimer(ancien, chat)


def rappels_caree(now):
    """Rappel en privé 30 min après l'appui sur « Caree » si ce n'est pas fait, puis toutes les 2 h (8 h - 21 h)."""
    h = datetime.now(TZ).hour
    if not 8 <= h < 21:
        return False
    change = False
    for c in state["courses"].values():
        if c["statut"] != "caree" or c.get("caree_fait") or not c.get("caree_par_id"):
            continue
        dernier = c.get("caree_rappel_ts")
        if (not dernier and now - c["caree_ts"] < CAREE_RAPPEL_PREMIER) or (dernier and now - dernier < CAREE_RAPPEL_SUIVANTS):
            continue
        c["caree_rappel_ts"] = now
        change = True
        d = api("sendMessage", chat_id=c["caree_par_id"], parse_mode="HTML",
                text=(f"⏰ <b>Pense à Caree !</b>\n{echapper(c['heure'])} · {echapper(c['depart'])} → "
                      f"{echapper(c['arrivee'])}" + (f" · {echapper(c['commentaire'])}" if c.get("commentaire") else "")
                      + (f"\n{echapper(ligne_patient(c))}" if ligne_patient(c) else "")),
                reply_markup={"inline_keyboard": [[{"text": "Copier", "copy_text": {"text": texte_copie(c, avec_patient=True)}},
                                                   {"text": "✅ C'est fait", "callback_data": f"cf:{c['id']}"}]]},
                link_preview_options={"is_disabled": True})
        if not d.get("ok") and not c.get("caree_rappel_groupe"):
            # Pas de conversation privée avec le bot : un petit rappel dans le groupe, une seule fois.
            c["caree_rappel_groupe"] = True
            with dans(c.get("chat")):
                envoyer(f"⏰ {mention(c['caree_par_id'], c.get('caree_par') or '?')}, pense à rentrer la course de "
                        f"{echapper(c['heure'])} dans Caree (puis touche ta ligne ⏳).", silencieux=True)
    return change


def recevoir_site(corps):
    """Réservation du site (sans nom ni téléphone du patient) -> bulle dans Easy Web. Retourne (code, réponse)."""
    if not SITE_CLE or not hmac.compare_digest(str(corps.get("cle", "")), SITE_CLE):
        return 403, {"ok": False}
    if not WEB_CHAT_ID:
        return 503, {"ok": False}
    date = str(corps.get("date", ""))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return 400, {"ok": False}
    def h(x):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(x or ""))
        return f"{int(m.group(1))}h{m.group(2)}" if m else None
    pc, rdv = h(corps.get("heurePc")), h(corps.get("heureRdv"))
    jour = datetime.strptime(date, "%Y-%m-%d").date()
    auj = datetime.now(TZ).date()
    if jour == auj:
        quand = "aujourd'hui"
    elif (jour - auj).days == 1:
        quand = "demain"
    else:
        quand = f"{JOURS_COURTS[jour.weekday()]} {jour:%d/%m}"
    heure = f"{quand} {pc}" if pc else f"{quand} · PC à définir"
    origine = str(corps.get("origine", "site"))
    if origine not in TAGS_SITE:
        origine = "site"
    infos = ["🏥 médical" if corps.get("type") == "medical" else "🚕 privé"]
    if rdv:
        infos.append(f"RDV {rdv}")
    if corps.get("options"):
        infos.append(nettoyer_champ(str(corps["options"])))
    try:
        pid = int(corps.get("partenaireId")) if corps.get("partenaireId") else None
    except (TypeError, ValueError):
        pid = None
    pat = corps.get("patient") if isinstance(corps.get("patient"), dict) else {}
    def tel(x):
        t = re.sub(r"[^0-9+ ]", "", str(x or "")).strip()[:20]
        return t or None
    patient = {"nom": nettoyer_champ(str(pat.get("nom") or ""))[:60], "telephone": tel(pat.get("telephone")),
               "telephone2": tel(pat.get("telephone2"))}
    w = {"uid": 0, "nom": "", "heure": heure, "demain": jour != auj,
         "patient": patient if (patient["nom"] or patient["telephone"]) else None,
         "depart": nettoyer_champ(str(corps.get("depart", ""))), "arrivee": nettoyer_champ(str(corps.get("destination", ""))),
         "commentaire": " · ".join(infos), "chat": WEB_CHAT_ID,
         "site": {"origine": origine, "ref": nettoyer_champ(str(corps.get("reference", "")))[:20], "pid": pid},
         "caree": jour != auj, "jour": date, "deja_tony": origine == "client_tony"}
    if not (w["depart"] and w["arrivee"]):
        return 400, {"ok": False}
    with LOCK, dans(WEB_CHAT_ID):
        publier_course(w)
        sauver_etat()
    return 200, {"ok": True}


LIBRE_POSITION_SECONDES = 30 * 60


def candidats_proches(chat):
    """Chauffeurs « libres » de ce groupe dont la position a moins de 30 min : [(uid, nom, (lon, lat))]."""
    now = time.time()
    res = []
    for cle, l in state["libres"].items():
        if str(l.get("chat")) != str(chat):
            continue
        uid = cle.split("|")[-1]
        p = state["positions"].get(uid)
        if p and now - p["ts"] < LIBRE_POSITION_SECONDES and now < p["fin"] + 120:
            res.append((uid, l.get("nom") or p["nom"], (p["lon"], p["lat"])))
    return res


def calculer_proches(cid):
    """En arrière-plan : temps de route (IGN) de chaque chauffeur libre jusqu'au départ de la course."""
    with LOCK:
        c = state["courses"].get(cid)
        if not c or c["statut"] != "open" or c.get("demain"):
            return
        cands = candidats_proches(c.get("chat"))
        depart, dep = c["depart"], c.get("dep_pos")
    if not cands:
        res = []
    else:
        try:
            if not dep:
                loc = prix.localiser(depart)
                dep = (loc[2], loc[3]) if loc else None
            res = []
            for uid, nom, pos in cands[:8]:
                try:
                    res.append([prenom(nom), prix.itineraire(pos, dep)[1]])
                except Exception:
                    pass
            res.sort(key=lambda r: r[1])
        except Exception:
            logger.exception("Calcul des chauffeurs proches")
            return
    with LOCK:
        c = state["courses"].get(cid)
        if not c or c["statut"] != "open":
            return
        c["dep_pos"] = dep
        if res != (c.get("proches") or []):
            c["proches"] = res[:3]
            maj_carte(c)
            sauver_etat()


def lancer_proches(cid):
    threading.Thread(target=calculer_proches, args=(cid,), daemon=True).start()


TIRAGE_SECONDES = 120


def lancer_tirage(c, now):
    """Fin des inscriptions : 1 inscrit = il l'a ; sinon le dé animé de Telegram choisit."""
    ins = list(c.get("inscrits", {}).items())
    if not ins:
        c["tirage_fin"] = None
        return
    if len(ins) == 1:
        attribuer_tirage(c, ins[0])
        return
    n = len(ins)
    msgs = []
    if n <= 6:
        # Chacun sa part des 6 faces ; si 6 ne se partage pas (4, 5), une face par personne et on relance au-delà.
        part = 6 // n if 6 % n == 0 else 1
        noms = " · ".join(f"{i[1]['nom'].split()[0]} {k * part + 1}" + (f"-{(k + 1) * part}" if part > 1 else "")
                          for k, i in enumerate(ins))
        msgs.append(envoyer(f"🎲 <b>Tirage {echapper(c['heure'])}</b> : {echapper(noms)}", silencieux=True))
        gagnant = None
        for _ in range(6):
            d = api("sendDice", chat_id=groupe(), emoji="🎲", disable_notification=True)
            r = d.get("result") or {}
            msgs.append(r.get("message_id"))
            v = (r.get("dice") or {}).get("value")
            if not v:
                break
            if (v - 1) // part < n:
                gagnant = ins[(v - 1) // part]
                break
        c["tirage_valeur"] = v
    else:
        gagnant = None
    if not gagnant:
        gagnant = random.SystemRandom().choice(ins)
        c["tirage_valeur"] = None
    c["tirage_gagnant"] = gagnant[0]
    c["tirage_annonce"] = now + 4   # le temps que le dé finisse de rouler
    c["tirage_msgs"] = [m for m in msgs if m]


def attribuer_tirage(c, inscrit):
    uid, i = inscrit
    c["pris_par_id"], c["pris_par_nom"], c["pris_par_username"] = int(uid), i["nom"], i.get("username")
    cloturer(c, "prise")


def annoncer_tirage(c, now):
    uid = c["tirage_gagnant"]
    i = c["inscrits"].get(uid) or {"nom": "?"}
    v = c.get("tirage_valeur")
    autres = [x["nom"].split()[0] for k, x in c["inscrits"].items() if k != uid]
    texte = (f"🎲 {f'<b>{v}</b> → ' if v else ''}<b>{echapper(i['nom'])}</b> gagne la course de {echapper(c['heure'])} ! 🎉"
             + (f"\n<i>Désolé {echapper(', '.join(autres))}, la prochaine sera la bonne 😉</i>" if autres else ""))
    c["tirage_msgs"].append(envoyer(texte))
    c["tirage_suppr"] = now + 60
    c["tirage_annonce"] = None
    attribuer_tirage(c, (uid, i))


def faire_retour(c, user, admin_ok=False):
    """Publie tout de suite la course inverse, en « maintenant ». Retourne (ok, message)."""
    uid = user["id"]
    if uid != c["donneur_id"] and not (admin_ok and est_admin(uid)):
        return False, "Seul celui qui a donné la course peut demander le retour."
    if state["courses"].get(c.get("retour_id") or ""):
        return False, "↩️ Le retour a déjà été envoyé."
    w = {"uid": uid, "nom": nom_affiche(user), "heure": "maintenant", "demain": False,
         "depart": c["arrivee"], "arrivee": c["depart"], "commentaire": c.get("commentaire", ""),
         "chat": c.get("chat"), "retour_de": c["id"]}
    r = publier_course(w)
    if not r:
        return False, "Envoi impossible, réessaie."
    c["retour_id"] = r["id"]
    return True, "↩️ Retour envoyé au groupe."


def envoyer_retour(cb_id, user, uid, ref):
    """Bouton « ↩️ Retour » sous la bulle."""
    c = state["courses"].get(ref)
    if not c:
        repondre_callback(cb_id, "Course introuvable.")
        return
    with dans(c.get("chat")):
        _, msg = faire_retour(c, user, admin_ok=True)
    repondre_callback(cb_id, msg)


SUIVI_SECONDES = 2 * 3600
_eta_cache = {}   # jeton -> (horodatage, minutes)


def chauffeur_de(c):
    """La course (ou sa copie transférée) prise par un chauffeur, sinon None."""
    if c["statut"] == "prise":
        return c
    copie = copie_de(c)
    return copie if (c["statut"] == "transferee" and copie and copie["statut"] == "prise") else None


def creer_suivi(c, user):
    """Lien de suivi pour le patient (valable 2 h). Retourne (ok, jeton ou message)."""
    if c["donneur_id"] != user["id"]:
        return False, "Seul celui qui a donné la course peut créer le lien."
    if not chauffeur_de(c):
        return False, "Personne n'a encore pris cette course."
    now = time.time()
    for j, sv in list(state.setdefault("suivis", {}).items()):
        if now > sv["exp"]:
            del state["suivis"][j]
        elif sv["cid"] == c["id"]:
            return True, j
    jeton = secrets.token_urlsafe(8)
    state["suivis"][jeton] = {"cid": c["id"], "exp": now + SUIVI_SECONDES}
    return True, jeton


def etat_suivi(jeton):
    """Ce que voit le patient : prénom du chauffeur, position du taxi si connue, temps d'arrivée."""
    with LOCK:
        sv = state.get("suivis", {}).get(jeton)
        if not sv or time.time() > sv["exp"]:
            return {"ok": False}
        c = state["courses"].get(sv["cid"])
        if not c:
            return {"ok": False}
        ch = chauffeur_de(c)
        rep_ = {"ok": True, "depart": c["depart"], "heure": c["heure"], "pris": bool(ch),
                "chauffeur": prenom(ch.get("pris_par_nom")) if ch else None}
        p = state["positions"].get(str(ch["pris_par_id"])) if ch else None
        now = time.time()
        taxi = (p["lon"], p["lat"]) if (p and now - p["ts"] < LIBRE_POSITION_SECONDES and now < p["fin"] + 120) else None
        dep, depart = c.get("dep_pos"), c["depart"]
        if taxi:
            rep_["taxi"] = {"lat": taxi[1], "lon": taxi[0], "age": int(now - p["ts"])}
    try:
        if not dep:
            loc = prix.localiser(depart)
            dep = (loc[2], loc[3]) if loc else None
            if dep:
                with LOCK:
                    c["dep_pos"] = dep
        if dep:
            rep_["prise"] = {"lat": dep[1], "lon": dep[0]}
        if taxi and dep:
            t, m = _eta_cache.get(jeton, (0, None))
            if time.time() - t > 60:   # une demande d'itinéraire par minute au plus
                m = prix.itineraire(taxi, dep)[1]
                _eta_cache[jeton] = (time.time(), m)
            rep_["eta"] = m
    except Exception:
        logger.exception("Suivi patient")
    return rep_


def courses_pour_retour(user):
    """Onglet « Retour » du formulaire : les courses du jour données par cette personne, dans ce groupe."""
    chat = WEB_CHAT_ID if (str(user.get("_start") or "").startswith("web") and WEB_CHAT_ID) else CHAT_ID
    limite = time.time() - 20 * 3600
    res = []
    for c in sorted(state["courses"].values(), key=lambda c: -c["cree_ts"]):
        if (str(c.get("chat")) != str(chat) or c["donneur_id"] != user["id"] or c["cree_ts"] < limite
                or c.get("retour_de") or c.get("demain")):
            continue
        copie = copie_de(c)
        pris = c if c["statut"] == "prise" else copie if (copie and copie["statut"] == "prise") else None
        etat = (f"✅ {prenom(pris.get('pris_par_nom'))}" if pris else
                {"open": "🟢 libre", "trouvee": "🤝 ailleurs", "transferee": "↪️ sur ET"}.get(c["statut"], "fermée"))
        res.append({"id": c["id"], "heure": c["heure"], "depart": c["depart"], "arrivee": c["arrivee"],
                    "etat": etat, "envoye": bool(state["courses"].get(c.get("retour_id") or "")),
                    "ouverte": c["statut"] == "open", "pris": bool(pris)})
    return res[:15]


def transferer(c, user, sans_tableau=False, lot=None, silencieux=False):
    """Easy Web -> groupe principal : une course neuve, postée au nom de celui qui transfère,
    sans les refus ni rien qui montre qu'elle vient d'ailleurs."""
    w = {"uid": user["id"], "nom": nom_affiche(user), "heure": c["heure"], "demain": c.get("demain"),
         "depart": c["depart"], "arrivee": c["arrivee"], "commentaire": c.get("commentaire", ""),
         "chat": CHAT_ID, "source": c["id"], "sans_tableau": sans_tableau, "lot": lot, "silencieux": silencieux,
         "urgent": c.get("urgent"), "tirage": c.get("tirage")}
    copie = publier_course(w)
    if not copie:
        return False
    c["transfert_vers"], c["transfere_par"] = copie["id"], w["nom"]
    cloturer(c, "transferee")
    return True


def traiter_callback_groupe(cb, cb_id, user, uid, nom, msg):
    action, _, ref = (cb.get("data") or "").partition(":")

    if action == "ret":
        envoyer_retour(cb_id, user, uid, ref)
        return
    if action in ("t", "tall", "tann"):
        callback_tableau(cb_id, user, uid, nom, action, ref)
        return

    if action in ("cafo", "caft"):
        repondre_cafe(cb_id, uid, nom, action, ref)
        return

    if action == "posinfo":
        repondre_callback(cb_id, "Ouvre le bot en privé, puis 📎 → Position → Partager en direct (8 h). "
                                 "Tu peux aussi le faire dans le groupe.", alerte=True)
        return

    if action in ("wcancel", "wskip"):
        w = state["wizards"].get(str(uid))
        if str(uid) != ref:
            repondre_callback(cb_id, "Ce n'est pas ta saisie.")
        elif not w:
            repondre_callback(cb_id, "Saisie expirée.")
            supprimer(msg.get("message_id"))
        elif action == "wcancel":
            state["wizards"].pop(str(uid), None)
            supprimer(w.get("prompt_id"))
            repondre_callback(cb_id, "Saisie annulée.")
        else:
            supprimer(w.get("prompt_id"))
            repondre_callback(cb_id)
            terminer_saisie(w)
        return

    c = state["courses"].get(ref)
    if not c:
        repondre_callback(cb_id, "Course introuvable.")
        return
    if action == "tr":
        if c["statut"] != "open" or not est_web(c.get("chat")):
            repondre_callback(cb_id, "Cette course ne peut plus être envoyée.", alerte=True)
        elif uid != c["donneur_id"] and statut_membre(uid, groupe()).get("status") not in ("creator", "administrator"):
            repondre_callback(cb_id, "Seul le donneur ou un administrateur peut l'envoyer.", alerte=True)
        elif transferer(c, user):
            repondre_callback(cb_id, f"Envoyée sur {NOM_GROUPE} ✅")
        else:
            repondre_callback(cb_id, "Envoi impossible, réessaie.", alerte=True)
        return
    if c["statut"] != "open":
        if c["statut"] == "prise":
            repondre_callback(cb_id, f"Déjà prise par {c['pris_par_nom']}.", alerte=True)
        else:
            repondre_callback(cb_id, "Cette course est clôturée.", alerte=True)
        return

    if action == "acc":
        if uid == c["donneur_id"]:
            repondre_callback(cb_id, "C'est ta propre course.")
            return
        c["refus"].pop(str(uid), None)
        c["pris_par_id"], c["pris_par_nom"] = uid, nom
        c["pris_par_username"] = user.get("username")
        cloturer(c, "prise")
        retirer_libre(uid)
        repondre_callback(cb_id, "Course acceptée ✅")
        # La carte affiche déjà « Prise par … » : pas de message en plus.
    elif action == "ref":
        if uid == c["donneur_id"]:
            repondre_callback(cb_id, "Tu es le donneur : utilise Annuler.")
        elif str(uid) in c.setdefault("refus", {}):
            c["refus"].pop(str(uid), None)
            repondre_callback(cb_id, "Retiré : tu redeviens disponible pour cette course.")
            maj_carte(c)
        else:
            c["refus"][str(uid)] = nom
            repondre_callback(cb_id, "❌ Noté : pas disponible. Retouche ❌ pour annuler.")
            maj_carte(c)
    elif action in ("found", "cancel", "stop"):
        # Le donneur, ou un administrateur du groupe (course oubliée, donnée ailleurs…).
        admin = uid != c["donneur_id"] and statut_membre(uid, groupe()).get("status") in ("creator", "administrator")
        if uid != c["donneur_id"] and not admin:
            repondre_callback(cb_id, "Seul le donneur ou un administrateur peut faire ça.", alerte=True)
            return
        if action == "stop":
            c["arretee_par"] = nom
        cloturer(c, {"found": "trouvee", "cancel": "annulee", "stop": "arretee"}[action])
        repondre_callback(cb_id, "Course arrêtée, plus de rappels." if action == "stop" else "C'est noté.")
    else:
        repondre_callback(cb_id)


def traiter_update(u):
    if u.get("callback_query"):
        traiter_callback(u["callback_query"])
    elif u.get("message"):
        traiter_message(u["message"])
    elif u.get("edited_message"):
        em = u["edited_message"]
        if garde_liens(em):
            return
        if em.get("location"):
            traiter_position(em, edite=True)


# --------------------------------------------------------------------------- tâches de fond

def maintenance():
    """Saisies abandonnées, rappels, expiration, nettoyage. Retourne True si l'état a changé."""
    change = False
    now = time.time()
    # Plus de message « Boutons actifs » chaque matin : le clavier fixe reste affiché.
    # Si les boutons disparaissent chez quelqu'un, /clavier les repose.
    for uid, inv in list(state["invitations"].items()):
        if now - inv["ts"] > INVITATION_SECONDS:
            supprimer(inv["id"], inv.get("chat"))
            del state["invitations"][uid]
            change = True
    for uid, a in list(state["astuces"].items()):
        if now - a["ts"] > ASTUCE_SECONDS:
            supprimer(a["id"], a.get("chat"))
            del state["astuces"][uid]
            change = True
    for uid, p in list(state["positions"].items()):
        if now > p["fin"] + 120 or now - p["ts"] > POS_GARDE_SECONDS:
            del state["positions"][uid]
            change = True
    for uid, l in list(state["libres"].items()):
        if now - l["ts"] > LIBRE_SECONDS:
            supprimer(l["id"], l.get("chat"))
            del state["libres"][uid]
            change = True
    for cle, w in list(state["wizards"].items()):
        if now - w["debut"] > WIZARD_TIMEOUT_SECONDES:
            supprimer(w.get("prompt_id"), w.get("chat"))
            del state["wizards"][cle]
            change = True
    for cid, c in list(state["courses"].items()):
        with dans(c.get("chat")):
            change = entretenir_course(cid, c, now) or change
    change = relancer_lots(now) or change
    for k, cf in list(state.setdefault("cafes", {}).items()):
        if now > cf["fin"]:
            supprimer(cf.get("mid"), cf.get("chat"))
            del state["cafes"][k]
            change = True
    change = rappels_caree(now) or change
    return change


# --------------------------------------------------------------------------- café

# « café cal b », « café pasteur 1h », « café 12 avenue Jean Médecin 45 min »
RE_CAFE = re.compile(r"^(?:caf[eé]|☕)\s+(.+)$", re.IGNORECASE)
RE_DUREE = re.compile(r"\s+(\d{1,2})\s*(h|heures?|min|mn|minutes?)$", re.IGNORECASE)
CAFE_MINUTES = 30


def proposer_cafe(user, mid_origine, reste):
    """Le message « café <lieu> » est remplacé par une carte avec « J'arrive » / « Plus tard »."""
    reste = reste.strip()
    minutes = CAFE_MINUTES
    d = RE_DUREE.search(reste)
    if d:
        n = int(d.group(1))
        minutes = max(5, min(180, n * 60 if d.group(2).lower().startswith("h") else n))
        reste = reste[:d.start()].strip()
    if not re.search(r"[0-9a-zà-ÿ]{2}", reste, re.IGNORECASE) or reste.lower() in ("dans", "vers", "a", "à", "?"):
        return
    r = prix.raccourci(reste)
    nom_lieu, adresse = (r[0], r[1]) if r else (reste[:80], reste[:120])
    supprimer(mid_origine)
    k = str(state.get("next_cafe", 1))
    state["next_cafe"] = int(k) + 1
    cf = {"chat": groupe(), "mid": None, "par": nom_affiche(user), "lieu": nom_lieu, "adresse": adresse,
          "fin": time.time() + minutes * 60, "oui": {}, "tard": {}}
    state.setdefault("cafes", {})[k] = cf
    cf["mid"] = envoyer(texte_cafe(cf), reply_markup=clavier_cafe(k))


def texte_cafe(cf):
    url = "https://www.google.com/maps/search/?api=1&amp;query=" + urllib.parse.quote(cf["adresse"], safe="")
    fin = datetime.fromtimestamp(cf["fin"], TZ).strftime("%Hh%M")
    t = (f"☕ <b>{echapper(cf['par'])} propose un café</b>\n"
         f"📍 <a href=\"{url}\">{echapper(cf['lieu'])}</a>\n⏳ jusqu'à {fin}")
    if cf["oui"]:
        t += "\n☕ J'arrive : <b>" + ", ".join(echapper(prenom(n)) for n in cf["oui"].values()) + "</b>"
    if cf["tard"]:
        t += "\n🚕 Plus tard : " + ", ".join(echapper(prenom(n)) for n in cf["tard"].values())
    return t


def clavier_cafe(k):
    return {"inline_keyboard": [[{"text": "☕ J'arrive", "callback_data": f"cafo:{k}"},
                                 {"text": "🚕 Plus tard", "callback_data": f"caft:{k}"}]]}


def repondre_cafe(cb_id, uid, nom, action, k):
    cf = state.setdefault("cafes", {}).get(k)
    if not cf or time.time() > cf["fin"]:
        repondre_callback(cb_id, "Ce café est terminé ☕")
        return
    cle, autre = ("oui", "tard") if action == "cafo" else ("tard", "oui")
    if str(uid) in cf[cle]:
        cf[cle].pop(str(uid))
        repondre_callback(cb_id, "Retiré.")
    else:
        cf[cle][str(uid)] = nom
        cf[autre].pop(str(uid), None)
        repondre_callback(cb_id, "☕ À tout de suite !" if cle == "oui" else "Noté, une prochaine fois 🚕")
    api("editMessageText", chat_id=cf["chat"], message_id=cf["mid"], text=texte_cafe(cf), parse_mode="HTML",
        reply_markup=clavier_cafe(k), link_preview_options={"is_disabled": True})


def relancer_lots(now):
    """Envoi dont une course reste libre : la bulle est effacée puis reposée en bas du groupe."""
    change = False
    for lot, info in list(state.get("lots", {}).items()):
        ouvertes = [c for c in courses_lot(lot) if relancable(c)]
        n = info.get("relance", 0)
        if not ouvertes or n >= RELANCES_MAX:
            continue
        dernier = max(c["cree_ts"] for c in ouvertes)
        if now - dernier > (RELANCES_MAX + 2) * RELANCE_SECONDES:
            continue   # envoi ancien (ex. : avant une mise à jour du bot) : pas de relance tardive
        depuis = info.get("relance_ts") or dernier
        if now - depuis < RELANCE_SECONDES:
            continue
        info["relance"], info["relance_ts"] = n + 1, now
        with dans(info.get("chat")):
            supprimer(info.get("mid"), info.get("chat"))
            maj_lot(lot, nouveau=True)
        change = True
    return change


def entretenir_course(cid, c, now):
    change = False
    if not c.get("message_id"):
        # Tirage au sort : fin des inscriptions, annonce, puis on efface le dé.
        if c["statut"] == "open" and c.get("tirage") and c.get("tirage_fin") and not c.get("tirage_gagnant") \
                and now >= c["tirage_fin"]:
            lancer_tirage(c, now)
            return True
        if c.get("tirage_annonce") and now >= c["tirage_annonce"]:
            annoncer_tirage(c, now)
            return True
        if c.get("tirage_suppr") and now >= c["tirage_suppr"]:
            for m in c.get("tirage_msgs", []):
                supprimer(m)
            c["tirage_suppr"], c["tirage_msgs"] = None, []
            change = True
        # Message par envoi : pas de rappels ; on oublie les courses au bout de 7 jours.
        if c.get("patient") and c.get("jour") and c["jour"] < datetime.now(TZ).strftime("%Y-%m-%d"):
            c["patient"] = None   # données du patient effacées après le jour de la course
            change = True
        trop_vieille = (c["jour"] < datetime.now(TZ).strftime("%Y-%m-%d")) if c.get("jour") else \
            now - c["cree_ts"] > (36 * 3600 if c.get("demain") else EXPIRATION_MINUTES * 60)
        if c["statut"] == "open" and not c.get("tirage_gagnant") and trop_vieille:
            cloturer(c, "expiree")
            if c.get("caree"):
                maj_liste_caree(c.get("chat"))
            return True
        if c["statut"] != "open" and now - c["cree_ts"] > CONSERVATION_JOURS * 86400:
            del state["courses"][cid]
            if not courses_lot(c.get("lot")):
                state.setdefault("lots", {}).pop(c.get("lot"), None)
            change = True
        return change
    if True:
        if c["statut"] == "open" and c.get("demain"):
            # Course de demain : aucun rappel, c'est le donneur qui gère. Clôture silencieuse après 36 h.
            if now - c["cree_ts"] > 36 * 3600:
                cloturer(c, "expiree")
                change = True
        elif c["statut"] == "open":
            if now - c["cree_ts"] > EXPIRATION_MINUTES * 60:
                cloturer(c, "expiree")
                envoyer(
                    f"⌛ {mention(c['donneur_id'], c['donneur_nom'])}, personne n'a pris ta course de "
                    f"{echapper(c['heure'])} ({echapper(c['depart'])} → {echapper(c['arrivee'])}).",
                    reply_to=c["message_id"],
                )
                change = True
            elif now - c["dernier_rappel_ts"] >= RAPPEL_SECONDES:
                envoyer_rappel(c)
                change = True
        elif now - c["cree_ts"] > CONSERVATION_JOURS * 86400:
            del state["courses"][cid]
            change = True
    return change


def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("COURSES_TOKEN et COURSES_CHAT_ID sont obligatoires.")
    charger_etat()
    demarrer_serveur_web()
    logger.info("Bot de courses démarré.")
    try:
        # Le message « Boutons actifs » n'est posé que s'il n'existe pas encore dans le groupe
        # (première mise en route) ; ensuite, seulement à la demande avec /clavier.
        if not state.get("bouton_id"):
            envoyer_clavier()
        if WEB_CHAT_ID and not state.setdefault("boutons", {}).get(WEB_CHAT_ID):
            with dans(WEB_CHAT_ID):
                envoyer_clavier()
    except Exception:
        logger.exception("Envoi du clavier au démarrage impossible")
    threading.Thread(target=boucle_minuteurs, daemon=True).start()
    while True:
        try:
            d = api("getUpdates", _timeout=25, offset=state["offset"], timeout=10,
                    allowed_updates=["message", "edited_message", "callback_query"])
            if not d.get("ok"):
                time.sleep(3)
                continue
            updates = d.get("result", [])
            with LOCK:
                for u in updates:
                    state["offset"] = u["update_id"] + 1
                    try:
                        traiter_update(u)
                    except Exception:
                        logger.exception("Erreur de traitement d'un update")
                if maintenance() or updates:
                    sauver_etat()
        except Exception:
            logger.exception("Erreur dans la boucle principale")
            time.sleep(5)


if __name__ == "__main__":
    main()
