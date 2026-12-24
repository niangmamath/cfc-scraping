# -*- coding: utf-8 -*-
"""Point d'entrée pour l'exécution depuis GitHub Actions.

N'existe QUE pour le cloud : l'exécution locale continue de passer par
`python linkedin_sourcing_regie.py both` directement, sur les fichiers
locaux — rien ne change dans votre usage habituel.

Séquence :
  1. Télécharge l'état (Excel de travail + caches JSON) depuis Google Drive.
     Le fichier Excel est OBLIGATOIRE (cf. drive_sync.download,
     obligatoire=True) : s'il est introuvable pour une vraie raison (panne,
     permissions, mauvais dossier...), on ARRÊTE ici plutôt que de laisser
     le pipeline repartir de zéro et écraser le vrai fichier sur Drive
     (incident réel du 2026-08 : tous les onglets de référence et les
     remplissages manuels perdus après une panne de téléchargement avalée
     silencieusement).
  2. Lance le pipeline existant tel quel (mêmes fichiers locaux que
     d'habitude, `update_excel` ne touche jamais aux lignes déjà présentes).
  3. Renvoie l'état mis à jour vers Google Drive.
  4. Envoie le mail de notification (repli Python de run_daily.ps1).
"""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

# Sortie ligne par ligne : sous GitHub Actions stdout est un pipe (donc
# bufferise par blocs) et les messages n'apparaitraient qu'a la fin.
sys.stdout.reconfigure(line_buffering=True)

import drive_sync as DRIVE
import send_mail

XLSX = "Sourcing_regie_banque.xlsx"
# Caches JSON : régénérables, une absence n'est jamais destructive (juste du
# retraitement en plus) — contrairement à l'Excel, ils restent optionnels.
FICHIERS_CACHE = [
    "annonces_vues.json",
    "cache_gemini.json",
    "cache_annonces_maroc.json",
    "cache_annonces_france.json",
    "etat_cloud.json",
]

# Temps max laissé à la collecte. Le job GitHub est tué à 350 min
# (timeout-minutes, max 360 sur les runners GitHub) : on garde ~50 min pour
# le setup (~3 min), le reclassement de secours (RECLASS_MIN), le renvoi
# Drive et le mail. 2026-12-23 : la collecte France seule dépasse 145 min
# (recherche 35 min + passe fraîcheur 58 min + similaires 15 min + ~1 500
# fiches détaillées), d'où ce budget.
BUDGET_MIN = int(os.environ.get("PIPELINE_BUDGET_MIN", "300"))
RECLASS_MIN = int(os.environ.get("RECLASS_BUDGET_MIN", "15"))

# UN SEUL pays collecté par run (2026-12 : LinkedIn bride fort, Maroc seul
# ~2 h, les deux pays ~4-5 h, impossible dans un job de 3 h). L'autre pays est
# repris de son cache par le pipeline, donc l'Excel contient toujours les deux.
# Alternance stricte sur la dernière TENTATIVE (etat_cloud.json, synchronisé
# sur Drive) : un pays dont la collecte est coupée ne bloque pas l'autre (sur
# la dernière réussite, la France coupée aurait été rechoisie chaque jour et
# le Maroc jamais recollecté). À égalité / sans état : ordre de la liste —
# France d'abord, le Maroc ayant été collecté le 2026-12-23.
ETAT = "etat_cloud.json"
PAYS_ORDRE = ["france", "maroc"]


def lire_etat():
    try:
        with open(ETAT, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def choisir_pays(etat):
    return min(PAYS_ORDRE, key=lambda cc: etat.get("tentative_" + cc, ""))


def noter(etat, cle):
    """cle = 'tentative_<pays>' (au lancement) ou '<pays>' (collecte réussie)."""
    etat[cle] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    with open(ETAT, "w", encoding="utf-8") as f:
        json.dump(etat, f, indent=1)


def synchroniser_avant():
    """Télécharge l'état depuis Drive. Lève DriveSyncError si l'Excel de
    travail est introuvable ou inaccessible pour une vraie raison — appelant
    doit alors arrêter le run sans toucher à rien d'autre."""
    print("=== Synchronisation Drive (avant le run) ===")
    # obligatoire=True : voir le docstring du module. Ne PAS mettre False
    # "pour que ça marche au premier run" — le premier run, c'est vous qui
    # l'avez fait manuellement en uploadant le fichier sur Drive avant de
    # configurer ce workflow ; à partir de là, il doit toujours exister.
    DRIVE.download(XLSX, XLSX, obligatoire=True)
    for nom in FICHIERS_CACHE:
        try:
            DRIVE.download(nom, nom, obligatoire=False)
        except Exception as e:
            print(f"  [drive] {nom} : téléchargement échoué ({e}) — on continue "
                  f"sans (cache régénérable, pas de perte de travail humain).")


def lancer_pipeline(args, budget_s):
    """Lance le pipeline en affichant sa sortie EN DIRECT (avant : tout était
    capturé et n'apparaissait qu'à la fin, donc perdu si GitHub tuait le job
    au timeout — cas du 2026-12-23, 3 h sans une ligne de log).
    Au-delà de budget_s, le pipeline est arrêté proprement pour laisser le
    temps de renvoyer les caches vers Drive avant le timeout du job.
    Renvoie (sortie, code_retour, interrompu)."""
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, "-u", "linkedin_sourcing_regie.py", *args],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", env=env,
    )
    lignes = []

    def lire():
        for ligne in proc.stdout:
            lignes.append(ligne)
            print(ligne, end="", flush=True)

    lecteur = threading.Thread(target=lire, daemon=True)
    lecteur.start()
    debut = time.monotonic()
    interrompu = False
    try:
        proc.wait(timeout=budget_s)
    except subprocess.TimeoutExpired:
        interrompu = True
        duree = (time.monotonic() - debut) / 60
        print(f"\n!!! Budget de {duree:.0f} min atteint : arrêt du pipeline "
              f"pour sauvegarder les caches avant le timeout du job.", flush=True)
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    lecteur.join(timeout=10)
    return "".join(lignes), proc.returncode, interrompu


def excel_lisible(chemin):
    try:
        import openpyxl
        openpyxl.load_workbook(chemin, read_only=True).close()
        return True
    except Exception as e:
        print(f"  [excel] {chemin} illisible après l'arrêt ({e}) — non renvoyé.")
        return False


def synchroniser_apres(fichiers):
    """Renvoie l'état vers Drive. Renvoie la liste des fichiers dont l'envoi
    a échoué (jamais avalé en silence — reflété dans le mail final)."""
    print("\n=== Synchronisation Drive (après le run) ===", flush=True)
    echecs = []
    for nom in fichiers:
        try:
            DRIVE.upload(nom, nom)
        except Exception as e:
            print(f"  [drive] ERREUR envoi de {nom} : {e}")
            echecs.append(nom)
    return echecs


def main():
    try:
        synchroniser_avant()
    except Exception as e:
        print(f"\n!!! ARRÊT AVANT LE SCRAPING : {e}")
        send_mail.envoyer_notification(
            None, "ÉCHOUÉE (synchronisation Drive)",
            f"Le run a été arrêté AVANT tout scraping pour éviter d'écraser "
            f"le fichier Drive : {e}\n\nAucune donnée n'a été modifiée, ni "
            f"localement ni sur Drive.")
        sys.exit(1)

    etat = lire_etat()
    pays = choisir_pays(etat)
    noter(etat, "tentative_" + pays)
    # Copie de l'Excel téléchargé : si la collecte est coupée en plein
    # wb.save(), le fichier peut être corrompu et update_excel le recréerait
    # alors DE ZÉRO (onglets de base + remplissages manuels perdus).
    sauvegarde = XLSX + ".avant_run"
    shutil.copyfile(XLSX, sauvegarde)

    print(f"\n=== Collecte {pays.upper()} (l'autre pays est repris du cache) "
          f"— budget {BUDGET_MIN} min ===  [état : {etat or 'aucun'}]")
    sortie, exit_code, interrompu = lancer_pipeline([pays], BUDGET_MIN * 60)
    collecte_ok = exit_code == 0 and not interrompu

    if collecte_ok:
        noter(etat, pays)
        bilan = f"Collecte {pays.upper()} complète."
    else:
        # L'Excel n'est écrit qu'à la toute fin du pipeline : sans ce
        # reclassement, une collecte coupée ne laisserait AUCUNE trace dans
        # l'Excel. On repart de la copie saine et on reclasse hors ligne à
        # partir des caches (dont celui du pays, s'il a été sauvé en route).
        raison = (f"interrompue après {BUDGET_MIN} min" if interrompu
                  else f"en échec (exit={exit_code})")
        print(f"\n=== Collecte {pays.upper()} {raison} : reclassement hors "
              f"ligne depuis les caches pour écrire quand même l'Excel ===")
        shutil.copyfile(sauvegarde, XLSX)
        sortie_r, code_r, interrompu_r = lancer_pipeline(
            ["reclass", "both"], RECLASS_MIN * 60)
        sortie += sortie_r
        if code_r != 0 or interrompu_r:
            print("  ! Reclassement en échec : on renvoie l'Excel d'origine.")
            shutil.copyfile(sauvegarde, XLSX)
            bilan = (f"Collecte {pays.upper()} {raison}, et reclassement de "
                     f"secours en échec : Excel INCHANGÉ.")
        else:
            bilan = (f"Collecte {pays.upper()} {raison} : Excel mis à jour "
                     f"depuis les caches. {pays.upper()} sera recollecté au "
                     f"prochain tour de l'alternance.")

    # Ne jamais renvoyer un Excel illisible : Drive garderait sinon un
    # fichier cassé à la place du fichier de travail.
    fichiers = FICHIERS_CACHE + ([XLSX] if excel_lisible(XLSX) else [])
    echecs_upload = synchroniser_apres(fichiers)

    matches = re.findall(r"===>[^\n]*", sortie)
    resume = bilan + ("\n" + matches[-1].strip() if matches else "")
    if XLSX not in fichiers:
        resume += ("\nL'Excel n'a PAS été renvoyé (illisible) : Drive garde "
                   "la version précédente.")
    if echecs_upload:
        resume += (f"\n\nATTENTION : échec de synchronisation Drive pour "
                    f"{', '.join(echecs_upload)} — leur contenu local a été "
                    f"mis à jour mais PAS renvoyé vers Drive.")
        statut = "échouée (sync Drive)"
    elif collecte_ok:
        statut = "réussie"
    else:
        statut = "partielle (collecte incomplète)"

    print("\n=== Envoi du mail ===")
    mail_ok = send_mail.envoyer_notification(XLSX, statut, resume)

    sys.exit(0 if (collecte_ok and not echecs_upload and mail_ok is not False)
             else 1)


if __name__ == "__main__":
    main()
