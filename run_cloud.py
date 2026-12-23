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
import os
import re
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
]

# Temps max laissé au pipeline. Le job GitHub est tué à 180 min
# (timeout-minutes) : on garde ~20 min pour le setup (~3 min), le renvoi
# Drive et le mail.
BUDGET_MIN = int(os.environ.get("PIPELINE_BUDGET_MIN", "155"))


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


def lancer_pipeline(budget_s):
    """Lance le pipeline en affichant sa sortie EN DIRECT (avant : tout était
    capturé et n'apparaissait qu'à la fin, donc perdu si GitHub tuait le job
    au timeout — cas du 2026-12-23, 3 h sans une ligne de log).
    Au-delà de budget_s, le pipeline est arrêté proprement pour laisser le
    temps de renvoyer les caches vers Drive avant le timeout du job.
    Renvoie (sortie, code_retour, interrompu)."""
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, "-u", "linkedin_sourcing_regie.py", "both"],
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

    print(f"\n=== Lancement du pipeline (budget {BUDGET_MIN} min) ===", flush=True)
    sortie, exit_code, interrompu = lancer_pipeline(BUDGET_MIN * 60)

    if interrompu:
        # L'Excel a pu être coupé en plein wb.save() : on ne le renvoie que
        # s'il se relit correctement, sinon Drive garde la version d'avant.
        fichiers = FICHIERS_CACHE + ([XLSX] if excel_lisible(XLSX) else [])
    else:
        fichiers = [XLSX] + FICHIERS_CACHE
    echecs_upload = synchroniser_apres(fichiers)

    matches = re.findall(r"===>[^\n]*", sortie)
    if interrompu:
        resume = (f"Run INTERROMPU après {BUDGET_MIN} min (limite de temps). "
                  f"Les caches ont été renvoyés sur Drive : le prochain run "
                  f"reprendra là où celui-ci s'est arrêté au lieu de repartir "
                  f"de zéro."
                  + ("" if XLSX in fichiers else
                     "\nL'Excel n'a PAS été renvoyé (illisible après la "
                     "coupure) : Drive garde la version précédente."))
    else:
        resume = matches[-1].strip() if matches else (
            "Scraping OK (voir les logs GitHub Actions)." if exit_code == 0
            else f"ÉCHEC du scraping (exit={exit_code}) — voir les logs GitHub Actions.")
    if interrompu and not echecs_upload:
        statut = "interrompue (temps dépassé)"
    elif echecs_upload:
        resume += (f"\n\nATTENTION : échec de synchronisation Drive pour "
                    f"{', '.join(echecs_upload)} — leur contenu local a été "
                    f"mis à jour mais PAS renvoyé vers Drive.")
        statut = "échouée (sync Drive)"
    else:
        statut = "réussie" if exit_code == 0 else "échouée"

    print("\n=== Envoi du mail ===")
    send_mail.envoyer_notification(XLSX, statut, resume)

    sys.exit(1 if (interrompu or echecs_upload) else exit_code)


if __name__ == "__main__":
    main()
