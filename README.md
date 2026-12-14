# Scan FR

Application **locale** : vous collez le lien d'un manga, elle reprend la structure (chapitres, pages),
télécharge les images **telles quelles** (aucune recompression, dossier `orig/`) et produit une version
française en PNG sans perte (dossier `fr/`). Un lecteur intégré permet de basculer VF / VO.

## Installation

```bash
python -m venv .venv
source .venv/bin/activate        # Windows : .venv\Scripts\activate
pip install -r requirements.txt
```

## Lancement

```bash
python -m uvicorn app.main:app --port 8000
```

Ouvrez http://127.0.0.1:8000, collez le lien, cliquez **Analyser**, choisissez les chapitres,
puis **Importer**. Les chapitres sont lisibles en VO dès le téléchargement ; la VF arrive page par page.

La première traduction télécharge les modèles OCR et de traduction (une seule fois, connexion requise).

## Changer un lien sans redémarrer

Sur la page d'un manga, le bouton **🔗** d'un chapitre permet de changer son lien (test du lien, puis
enregistrement ; **« Rétablir l'ancien lien »** remet le lien d'origine). **🔗 Lien du manga** change le lien
utilisé par « Ajouter des chapitres ». Les scripts de lancement rechargent aussi le serveur tout seuls
quand un fichier de `app/` change (les tâches en cours sont alors interrompues : « Télécharger les manquants »
les relance).

## Où sont les chapitres ?

Tout est dans le dossier **`library/`**, créé à côté de `app/` :

```
library/
  scanfr.db                                    <- base SQLite : mangas, chapitres, glossaire, progression
  firefly-wedding/
    cover.jpg, banner.jpg
    0001/
           orig/  001.webp, 002.webp ...   <- scans d'origine, intacts
           fr/    001.png,  002.png ...    <- pages traduites
```

## Méthode d'analyse : OCR classique ou IA

Bouton **⚙ Analyse** en haut de la page. Deux modes :
- **OCR classique** (par défaut) : EasyOCR + Argos Translate, gratuit et hors-ligne.
- **IA (Claude)** : l'OCR repère toujours les bulles, puis Claude regarde la page, corrige le texte mal lu
  (lettrage stylisé…) et traduit avec le contexte, en respectant les noms protégés et le glossaire.

Il faut une **clé API Anthropic** (console.anthropic.com, crédit prépayé) : l'abonnement Pro n'en fournit pas.
Si l'IA devient indisponible (clé refusée, crédit épuisé, réseau coupé), le site retombe tout seul sur l'OCR classique
et l'indique dans la fenêtre. La clé est stockée dans `scanfr.db` (ou variable d'environnement `ANTHROPIC_API_KEY`).
Le modèle est modifiable (par défaut `claude-haiku-5-5`, le moins cher). Le réglage s'applique aux prochaines pages traduites.

## Comptes

Le site demande une connexion. Le **premier compte créé** récupère la progression de lecture existante.
Tous les comptes voient les mêmes mangas ; seule la progression (chapitres lus, « Continuer la lecture »,
position dans le chapitre) est propre à chaque compte, et se retrouve sur tous vos appareils.
Les mots de passe sont stockés hachés (scrypt) dans `scanfr.db`. Pour fermer les inscriptions une fois
les comptes créés : lancer avec la variable `SCANFR_SIGNUP=0`. Après 5 mauvais essais, la connexion est bloquée 1 minute.

## Sur téléphone

Le site s'adapte aux petits écrans. Lancez le serveur avec `--host 0.0.0.0` (dans PyCharm : Script parameters)
ou `HOST=0.0.0.0`, puis ouvrez `http://IP-DU-PC:8000` sur le téléphone (même Wi-Fi ; IP via `ipconfig`).
Windows demandera d'autoriser Python dans le pare-feu (réseau privé). Dans le navigateur du téléphone :
menu → « Ajouter à l'écran d'accueil » pour l'ouvrir comme une application.

## Passer sur un Raspberry Pi

Copiez le dossier `library/` tel quel sur le Pi (dans le dossier du projet, ou ailleurs avec
`SCANFR_LIBRARY=/chemin/library`) : les chapitres, les traductions, les couvertures et la
progression de lecture (stockée dans `scanfr.db`, partagée entre appareils) sont conservés, rien n'est à re-télécharger.
Arrêtez le serveur avant de copier `library/` (la base SQLite est en mode WAL).
Les anciennes données `series.json`/`chapter.json` sont importées automatiquement au premier lancement
dans `scanfr.db` (les anciens fichiers sont renommés en `*.migrated`).
Pour y accéder depuis un autre appareil du réseau : `HOST=0.0.0.0 ./start.sh`, puis `http://ip-du-pi:8000`.

Conseil : sur un Pi, ne traduisez pas (EasyOCR/PyTorch est très lent) ; traduisez sur le PC puis copiez
`library/`. Pour un Pi « lecture seule », il suffit d'installer fastapi, uvicorn, requests, beautifulsoup4,
pillow, numpy et opencv-python-headless (sans easyocr ni argostranslate).

## Couvertures

La couverture, la bannière, le synopsis et les genres viennent d'AniList (gratuit, sans clé), récupérés
une seule fois à l'import et stockés dans `library/`. Si le mauvais manga est trouvé : « Corriger la couverture ».

## Noms propres

Les prénoms/noms de personnages ne sont pas traduits : la liste vient d'AniList (automatique), et la page
du manga contient une zone « Noms à ne pas traduire » pour en ajouter. `Terme=Traduction` impose une
traduction précise (ex. `Hotaru Wedding=Noces de Luciole`). Pour un chapitre déjà traduit : « ↻ Retraduire ».

## Notes

- Traduction 100 % hors-ligne et gratuite (EasyOCR + Argos Translate). La qualité reste inférieure à une
  traduction humaine : les onomatopées et textes sur fond complexe peuvent rester imparfaits.
  La VO est toujours conservée.
- Pour une police plus « BD », déposez un fichier `comic.ttf` dans `app/fonts/`.
- Sites en JavaScript : `pip install playwright && playwright install chromium`, puis cochez l'option.
- Bibliothèque stockée dans `library/` (variable `SCANFR_LIBRARY` pour changer).
- Usage personnel uniquement : ne republiez pas les pages téléchargées ou traduites.

## Polices

Les polices (Dela Gothic One, Zen Maru Gothic, Bangers — licence SIL OFL) sont incluses dans `app/static/fonts/` :
le site reste 100 % hors-ligne.
