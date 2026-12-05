"""
📋 Fetch Notion - Profs hors TutorBird
Lit la base de données Notion "Profs hors Tutorbird" et retourne les données
dans un format compatible avec le reste du pipeline (familles/leçons).

Colonnes Notion attendues :
- Famille (title)
- Professeur (rich_text)
- Élève (rich_text)
- Devise client (rich_text) - "EUR" ou "CHF"
- Taux horaire client (number)
- Taux horaire prof (number)
- Devise prof (rich_text)
- Heures faites (number)
- email client (email)
"""

import re
import time as _time
import unicodedata
import requests
from datetime import datetime


# Pattern : "Ajouter 15 CHF de frais de déplacement", écrit à la main dans la
# colonne Notion "Détails heures" — donc volontairement tolérant :
#   - "ajouter" ou "rajouter"
#   - montant entier ou décimal, virgule ou point ("12,50")
#   - devise EUR / € / CHF / francs, collée ou espacée, ou absente (on retombe
#     alors sur la devise de la ligne Notion)
#   - "frais de déplacement" au singulier comme au pluriel, accentué ou non
# Groupe 1 = montant, groupe 2 = devise écrite (ou None).
#
# Historique : le motif n'acceptait que les euros et exigeait le singulier.
# "Ajouter 15 CHF de frais de déplacements" passait donc totalement inaperçu :
# ni payé au prof, ni facturé au client, et sans aucune alerte.
_FRAIS_DEP_PATTERN = re.compile(
    r"\br?ajouter\s+"
    r"(\d+(?:[.,]\d+)?)\s*"
    r"(eur(?:os?)?|€|chf|francs?)?\s*"
    r"(?:de\s+)?frais\s+de\s+d[ée]placements?",
    re.IGNORECASE,
)

# Pattern : "Doit payer le prof 211.50 euros pour cette élève" — montant TOTAL
# dû au prof pour la ligne (heures + déplacements). Variante acceptée :
# "payer 211.50 euros au prof". Groupe 1 = montant, groupe 2 = devise (ou None).
_TOTAL_PROF_PATTERNS = (
    re.compile(
        r"\bpayer\s+(?:le\s+|au\s+|à\s+|a\s+)?prof(?:esseur)?\s+"
        r"(\d+(?:[.,]\d+)?)\s*(eur(?:os?)?|€|chf|francs?)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bpayer\s+(\d+(?:[.,]\d+)?)\s*(eur(?:os?)?|€|chf|francs?)?\s+"
        r"(?:au|le|à|a)\s+prof",
        re.IGNORECASE,
    ),
)

# Détail des séances, une par ligne ou séparées par des virgules, date et durée
# dans n'importe quel ordre : "06/11 (2h), 18/11 (1h30)" ou "* 21 nov - 1h30".
# Si la somme correspond à "Heures faites", la facture montre une ligne par date.
_SEANCE_SEPARATEURS = re.compile(r"[\n,;]+")
_DATE_CHIFFRES = re.compile(r"\b(\d{1,2})\s*/\s*(\d{1,2})(?:\s*/\s*(\d{2,4}))?\b")
_DATE_LETTRES = re.compile(r"\b(\d{1,2})\s*([A-Za-zÀ-ÿ]{3,})\.?")
_DUREE = re.compile(r"(\d+(?:[.,]\d+)?)\s*h(?:eures?)?\s*(\d{1,2})?|(\d+)\s*min", re.IGNORECASE)
# 3 premières lettres sans accent -> mois ("jui" est tranché à part : juin / juillet)
_MOIS_ABR = {"jan": 1, "fev": 2, "feb": 2, "mar": 3, "avr": 4, "apr": 4, "mai": 5,
             "may": 5, "aou": 8, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
# Montant écrit ("7.5 euros", "20 CHF") : sert à signaler un montant non compris
_MONTANT_ECRIT = re.compile(r"\d+(?:[.,]\d+)?\s*(?:eur(?:os?)?\b|€|chf\b|francs?\b)", re.IGNORECASE)

# Devises gérées de bout en bout (facture, lien Stripe, totaux de l'accueil).
DEVISES_CLIENT = ("EUR", "CHF", "AED", "GBP")
# La paie des profs ne sait verser qu'en euros ou en francs (recap_profs).
DEVISES_PROF = ("EUR", "CHF")


def _normalize_devise(raw, fallback):
    """Devise écrite dans "Détails heures" -> 'EUR' / 'CHF'.

    Si rien n'est écrit (ou mot inconnu), on garde la devise de la ligne Notion.
    """
    token = (raw or "").strip().lower().rstrip(".")
    if token in {"eur", "euro", "euros", "€"}:
        return "EUR"
    if token in {"chf", "franc", "francs"}:
        return "CHF"
    return (fallback or "EUR").upper()


def _parse_amount(match, fallback_devise):
    """(montant, devise) d'un match montant/devise ; (0.0, None) si invalide."""
    try:
        amount = float(match.group(1).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0, None
    if amount <= 0:
        return 0.0, None
    return amount, _normalize_devise(match.group(2), fallback_devise)


def parse_frais_deplacement(text, fallback_devise="EUR"):
    """Extrait (montant, devise) des frais de déplacement d'un texte libre.

    Retourne (0.0, None) si aucun frais n'est mentionné.
    """
    m = _FRAIS_DEP_PATTERN.search(text or "")
    if not m:
        return 0.0, None
    return _parse_amount(m, fallback_devise)


def parse_total_prof(text, fallback_devise="EUR"):
    """Extrait (montant, devise) de "Doit payer le prof X" : total dû au prof
    pour la ligne. Retourne (0.0, None) si rien n'est mentionné.
    """
    for pattern in _TOTAL_PROF_PATTERNS:
        m = pattern.search(text or "")
        if m:
            return _parse_amount(m, fallback_devise)
    return 0.0, None


def _mois_depuis_mot(mot):
    """'nov', 'Novembre', 'déc.' -> 11, 12 ; None si ce n'est pas un mois."""
    m = "".join(c for c in unicodedata.normalize("NFD", mot.lower())
                if unicodedata.category(c) != "Mn")
    if m.startswith(("juin", "jun")):
        return 6
    if m.startswith(("juil", "jul")):
        return 7
    return _MOIS_ABR.get(m[:3])


def _lire_date(morceau, ref):
    """(date, reste du texte sans la date) ; (None, morceau) si aucune date."""
    m = _DATE_CHIFFRES.search(morceau)
    if m:
        jour, mois, annee = int(m.group(1)), int(m.group(2)), m.group(3)
    else:
        m = next((x for x in _DATE_LETTRES.finditer(morceau) if _mois_depuis_mot(x.group(2))), None)
        if not m:
            return None, morceau
        jour, mois, annee = int(m.group(1)), _mois_depuis_mot(m.group(2)), None
    if annee:
        annee = int(annee) + (2000 if len(annee) == 2 else 0)
    else:
        # Cours passés : décembre facturé en janvier = année précédente
        annee = ref.year if mois <= ref.month else ref.year - 1
    try:
        date = datetime(annee, mois, jour)
    except ValueError:
        return None, morceau
    return date, morceau[:m.start()] + " " + morceau[m.end():]


def _lire_duree(texte):
    """'2h' -> 120, '1h30' -> 90, '1.5h' -> 90, '45 min' -> 45 ; 0 si aucune durée."""
    m = _DUREE.search(texte)
    if not m:
        return 0
    if m.group(3):
        return int(m.group(3))
    return int(round(float(m.group(1).replace(",", ".")) * 60)) + int(m.group(2) or 0)


def parse_seances(text, ref=None):
    """Séances datées d'un détail de cours -> [(date, minutes), ...].

    Une séance = une date ("06/11", "21 nov") et une durée ("2h", "1h30") dans
    le même morceau (ligne ou entre virgules). Sans année écrite : année de la
    date de référence (aujourd'hui), ou la précédente si le mois est plus tard.
    """
    ref = ref or datetime.today()
    seances = []
    for morceau in _SEANCE_SEPARATEURS.split(text or ""):
        date, reste = _lire_date(morceau, ref)
        minutes = _lire_duree(reste) if date else 0
        if minutes:
            seances.append((date, minutes))
    return seances


def seances_facturables(entry, ref=None):
    """Séances à facturer une par une : seulement si leur somme = "Heures faites"
    (sinon [] et la ligne reste facturée en un seul bloc)."""
    seances = parse_seances(entry.get("details_heures", ""), ref)
    heures = float(entry.get("heures_faites") or 0)
    if seances and abs(sum(m for _, m in seances) / 60 - heures) < 0.01:
        return seances
    return []


def lire_details_heures(entry):
    """Ce que le calcul retient de la colonne "Détails heures" d'une ligne Notion.

    Supplément versé au prof en plus de heures × taux prof, jamais facturé à
    la famille :
      - "Doit payer le prof X" : X est le total de la ligne -> supplément
        X − heures × taux (les déplacements, ex Romain Queille) ;
      - sinon "Ajouter X de frais de déplacement" -> supplément X.
    Une ligne à 0h ne donne rien (pas de cours = ni paie ni frais).

    Retourne {"supplement", "devise", "libelle", "note", "alerte"} ; "note"
    résume la lecture pour l'aperçu Notion de l'app, "alerte" signale une
    incohérence à corriger dans Notion.
    """
    texte = entry.get("details_heures", "") or ""
    heures = float(entry.get("heures_faites") or 0)
    devise_prof = (entry.get("devise_prof") or "EUR").upper()
    lecture = {"supplement": 0.0, "devise": devise_prof,
               "libelle": "Frais de déplacement", "note": "", "alerte": False}
    notes = []

    if heures <= 0:
        lecture["note"] = "0 h : ligne ignorée (ni paie ni frais)" if texte else ""
        return lecture

    montant_heures = round(float(entry.get("taux_horaire_prof") or 0) * heures, 2)
    total, devise_total = parse_total_prof(texte, devise_prof)
    frais, devise_frais = parse_frais_deplacement(texte, devise_prof)

    if total > 0:
        if devise_total != devise_prof:
            lecture["alerte"] = True
            notes.append(f"⚠️ « payer le prof {total:.2f} {devise_total} » non appliqué : "
                         f"ce prof est payé en {devise_prof}")
        else:
            supplement = round(total - montant_heures, 2)
            lecture["supplement"] = supplement
            if supplement < 0:
                lecture["libelle"] = "Ajustement"
                lecture["alerte"] = True
                notes.append(f"⚠️ Prof payé {total:.2f} {devise_prof}, moins que "
                             f"heures × taux ({montant_heures:.2f})")
            else:
                notes.append(f"Prof payé {total:.2f} {devise_prof} = {montant_heures:.2f} "
                             f"d'heures + {supplement:.2f} de déplacement")
        if frais > 0:
            notes.append("« Ajouter … de frais » ignoré : déjà compris dans le total")
    elif frais > 0:
        lecture["supplement"], lecture["devise"] = frais, devise_frais
        notes.append(f"+ {frais:.2f} {devise_frais} de déplacement pour le prof")
    elif _MONTANT_ECRIT.search(texte):
        lecture["alerte"] = True
        notes.append("⚠️ Montant non compris : pour le verser au prof, écris « Ajouter X euros "
                     "de frais de déplacement » ou « Doit payer le prof X euros »")

    seances = parse_seances(texte)
    if seances:
        heures_detail = round(sum(m for _, m in seances) / 60, 4)
        if abs(heures_detail - heures) < 0.01:
            notes.append(f"Détail : {len(seances)} cours = {heures_detail:g} h ✓ "
                         f"(une ligne par date sur la facture)")
        else:
            lecture["alerte"] = True
            notes.append(f"⚠️ Détail : {len(seances)} cours = {heures_detail:g} h, "
                         f"mais Heures faites = {heures:g} h (facture sur une seule ligne)")

    if texte and not notes:
        notes.append("Note libre, non utilisée dans le calcul")
    lecture["note"] = " · ".join(notes)
    return lecture


def strip_infos_prof(text):
    """Retire de "Détails heures" ce qui ne concerne que la paie du prof
    ("Ajouter X de frais de déplacement...", "Doit payer le prof X...").

    Ces montants ne doivent jamais apparaître dans ce qu'on envoie à la
    famille (mail, facture).
    """
    cleaned = text or ""
    for pattern in (_FRAIS_DEP_PATTERN, *_TOTAL_PROF_PATTERNS):
        cleaned = re.sub(
            r"(?:\b(?:doit|il\s+faut|à)\s+)?" + pattern.pattern + r"[^.;\n]*[.;]?",
            "", cleaned, flags=re.IGNORECASE,
        )
    return re.sub(r"\s{2,}", " ", cleaned).strip(" ,;-\n")


def _parse_french_amount(text):
    """Parse un montant au format français (ex '2 321,28 €') ou anglais.

    Tolère : espace insécable, virgule décimale, point milliers, suffixes ('€',
    'disponible au 1er mai'). Retourne 0.0 si rien trouvé.
    """
    if not text:
        return 0.0
    s = str(text)
    m = re.search(r"\d[\d\s .,]*", s)
    if not m:
        return 0.0
    raw = m.group(0).strip(" .,")
    cleaned = raw.replace(" ", "").replace(" ", "")
    # Décide quel séparateur est décimal
    if "," in cleaned and "." in cleaned:
        last_comma = cleaned.rfind(",")
        last_dot = cleaned.rfind(".")
        if last_comma > last_dot:
            # ex '2.321,28' -> virgule décimale, points milliers
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            # ex '2,321.28' -> point décimal, virgules milliers
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        # ex '2321,28' -> virgule décimale
        cleaned = cleaned.replace(",", ".")
    # sinon : que des points ou rien -> déjà bon
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


REQUEST_DELAY = 0.25


def _notion_query(token, database_id):
    """Query toutes les lignes d'une database Notion."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Notion-Version": "2022-06-28",
    }
    
    all_rows = []
    cursor = None
    
    while True:
        payload = {}
        if cursor:
            payload["start_cursor"] = cursor
        
        _time.sleep(REQUEST_DELAY)
        r = requests.post(
            f"https://api.notion.com/v1/databases/{database_id}/query",
            headers=headers,
            json=payload,
            timeout=30,
        )
        
        if r.status_code != 200:
            raise RuntimeError(f"Erreur Notion API {r.status_code}: {r.text[:200]}")
        
        data = r.json()
        all_rows.extend(data.get("results", []))
        
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    
    return all_rows


def _get_text(prop, prop_type="rich_text"):
    """Extrait le texte d'une propriété Notion."""
    if prop_type == "title":
        items = prop.get("title", [])
    elif prop_type == "rich_text":
        items = prop.get("rich_text", [])
    else:
        return ""
    
    if items:
        return items[0].get("plain_text", "").strip()
    return ""


def _get_number(prop):
    """Extrait un nombre d'une propriété Notion."""
    val = prop.get("number")
    return float(val) if val is not None else 0.0


def _get_email(prop):
    """Extrait un email d'une propriété Notion."""
    return prop.get("email") or ""


def fetch_notion_profs(secrets):
    """
    Lit la base Notion "Profs hors Tutorbird" et retourne la liste des entrées.
    
    Args:
        secrets: dict config (avec notion.token et notion.profs_hors_tutorbird_database_id)
    
    Returns:
        dict: {
            "success": bool,
            "entries": [
                {
                    "page_id": str,
                    "famille": str,
                    "professeur": str,
                    "eleve": str,
                    "devise_client": str,
                    "taux_horaire_client": float,
                    "taux_horaire_prof": float,
                    "devise_prof": str,
                    "heures_faites": float,
                    "email_client": str,
                }
            ],
            "error": str
        }
    """
    try:
        notion_cfg = secrets.get("notion", {})
        token = notion_cfg.get("token")
        db_id = notion_cfg.get("profs_hors_tutorbird_database_id")
        
        if not token:
            return {"success": False, "entries": [], "error": "Token Notion manquant"}
        if not db_id:
            return {"success": False, "entries": [], "error": "profs_hors_tutorbird_database_id manquant dans secrets.yaml"}
        
        rows = _notion_query(token, db_id)
        
        entries = []
        for row in rows:
            p = row.get("properties", {})
            
            famille = _get_text(p.get("Famille", {}), "title")
            professeur = _get_text(p.get("Professeur", {}), "rich_text")
            eleve = _get_text(p.get("Élève", {}), "rich_text")
            devise_client = _get_text(p.get("Devise client", {}), "rich_text") or "EUR"
            taux_horaire_client = _get_number(p.get("Taux horaire client", {}))
            taux_horaire_prof = _get_number(p.get("Taux horaire prof", {}))
            devise_prof = _get_text(p.get("Devise prof", {}), "rich_text") or "EUR"
            heures_faites = _get_number(p.get("Heures faites", {}))
            email_client = _get_email(p.get("email client", {}))
            email_prof = _get_email(p.get("email prof", {}))
            details_heures = _get_text(p.get("Détails heures", {}), "rich_text")
            langue = _get_text(p.get("Langue", {}), "rich_text") or _get_text(p.get("Langue", {}), "select") or ""
            language = "en" if str(langue).strip().lower() in {"anglais", "english", "en"} else "fr"
            # Colonne 'Mois' (texte ou select) : nom du mois durant lequel les cours
            # ont été effectués, ex 'Mai'. Utilisée sur la fiche de paie pour afficher
            # 'Mai 2026' au lieu de la date de fetch (qui n'a aucun sens pour Notion).
            mois_label = (
                _get_text(p.get("Mois", {}), "rich_text")
                or _get_text(p.get("Mois", {}), "select")
                or ""
            )
            # Colonne 'Credit' (texte) : crédit disponible pour cette famille
            # (ex pour Carole : '2 321,28 € disponible au 1er mai'). Le montant
            # parsé est appliqué au total facturé pour réduire ce que doit la
            # famille. Persiste mois en mois jusqu'à mise à jour manuelle dans Notion.
            credit_text = _get_text(p.get("Credit", {}), "rich_text")
            credit_amount = _parse_french_amount(credit_text)

            if not famille and not professeur:
                continue

            entries.append({
                "page_id": row["id"],
                "famille": famille,
                "professeur": professeur,
                "eleve": eleve or famille,
                "devise_client": devise_client.upper(),
                "taux_horaire_client": taux_horaire_client,
                "taux_horaire_prof": taux_horaire_prof,
                "devise_prof": devise_prof.upper(),
                "heures_faites": heures_faites,
                "email_client": email_client,
                "email_prof": email_prof,
                "details_heures": details_heures,
                "language": language,
                "mois_label": mois_label,
                "credit_text": credit_text,
                "credit_amount": credit_amount,
            })
        
        return {"success": True, "entries": entries, "error": None}
    
    except Exception as e:
        return {"success": False, "entries": [], "error": str(e)}


def convert_notion_profs_to_families(entries, selected_profs=None):
    """
    Convertit les entrées Notion en format compatible full_output_tb_SIMPLE.json.
    
    FUSIONNE les entrées de même famille (ex: Carole avec 2 profs → 1 famille, 2 leçons).
    
    Args:
        entries: liste d'entrées (depuis fetch_notion_profs)
        selected_profs: set de noms de profs sélectionnés (None = tous)
    
    Returns:
        dict: {family_id: family_data} au même format que TutorBird
    """
    families = {}
    
    for entry in entries:
        prof = entry["professeur"]
        
        # Filtrer par profs sélectionnés
        if selected_profs is not None and prof not in selected_profs:
            continue
        
        heures = entry["heures_faites"]
        # 0h = pas de cours ce mois-ci : ni paie prof, ni frais de déplacement.
        if heures <= 0:
            continue

        taux_client = entry["taux_horaire_client"]
        montant_total = round(taux_client * heures, 2)

        famille = entry["famille"]
        # ID basé sur la famille uniquement (pour fusionner les entrées multi-profs)
        safe_id = f"notion_{famille}".replace(" ", "_").lower()

        lesson = {
            "date": datetime.today().strftime("%d.%m.%Y"),
            "time": "00:00",
            "student": entry["eleve"],
            "teacher": prof,
            "duration_min": int(heures * 60),
            "amount": montant_total,
            "attendance_status": "Present",
            "source": "notion_hors_tb",
            "notion_taux_prof": entry["taux_horaire_prof"],
            "notion_devise_prof": entry["devise_prof"],
            "notion_devise_client": entry["devise_client"],
            "notion_taux_client": taux_client,
            "notion_details_heures": entry.get("details_heures", ""),
            "notion_mois_label": entry.get("mois_label", ""),
        }

        # Détail daté dans "Détails heures" (ex "* 21 nov - 2h") dont la somme
        # = Heures faites : une leçon par date, pour que la facture (et la fiche
        # de paie) montre les dates. Leçon datée = pas de libellé "Mois".
        # Montants arrondis au centime, la dernière séance absorbe l'arrondi :
        # le total de la ligne (donc le lien Stripe) ne change pas d'un centime.
        seances = seances_facturables(entry)
        if seances:
            montants = [round(taux_client * minutes / 60, 2) for _, minutes in seances]
            montants[-1] = round(montants[-1] + montant_total - sum(montants), 2)
            lessons = [
                dict(lesson, date=date.strftime("%d.%m.%Y"), duration_min=minutes,
                     amount=montant, notion_mois_label="")
                for (date, minutes), montant in zip(seances, montants)
            ]
        else:
            lessons = [lesson]

        if safe_id in families:
            # Famille déjà existante → ajouter la ou les leçons
            families[safe_id]["lessons"].extend(lessons)
            families[safe_id]["total_courses"] += montant_total
            # Une seule ligne "Anglais" suffit : facture et mail en anglais
            if entry.get("language") == "en":
                families[safe_id]["language"] = "en"
        else:
            families[safe_id] = {
                "family_id": safe_id,
                "family_name": famille,
                "parent_name": famille,
                "parent_email": entry["email_client"],
                "lessons": lessons,
                "total_courses": montant_total,
                "source": "notion_hors_tb",
                "currency": entry["devise_client"].lower(),
                "language": entry.get("language", "fr"),
            }

        # Crédit famille : on prend le max sur toutes les lignes de la famille
        # (si la cliente a plusieurs profs en Notion, le crédit est dupliqué sur
        # chaque ligne — max évite le double comptage).
        _entry_credit = float(entry.get("credit_amount") or 0)
        if _entry_credit > 0:
            families[safe_id]["notion_credit_available"] = max(
                float(families[safe_id].get("notion_credit_available") or 0),
                _entry_credit,
            )
            # Aussi conserver le libellé brut pour transparence (ex 'disponible au 1er mai')
            _ct = entry.get("credit_text", "")
            if _ct and not families[safe_id].get("notion_credit_text"):
                families[safe_id]["notion_credit_text"] = _ct

        # Supplément prof lu dans "Détails heures" ("Ajouter X de frais de
        # déplacement" ou "Doit payer le prof X", cf lire_details_heures).
        # Leçon-supplément destinée UNIQUEMENT à la paie du prof (récap +
        # fiche de paie PDF). Jamais facturée à la famille : "amount" reste à 0
        # (ni facture, ni lien Stripe, ni total famille) et le montant à verser
        # au prof est porté par "fee_amount".
        lecture = lire_details_heures(entry)
        if lecture["supplement"]:
            frais_lesson = {
                "date": datetime.today().strftime("%d.%m.%Y"),
                "time": "00:00",
                "student": entry["eleve"],
                "teacher": prof,
                "duration_min": 0,
                "amount": 0.0,
                "fee_amount": lecture["supplement"],
                "fee_label": lecture["libelle"],
                "attendance_status": "Present",
                "source": "notion_hors_tb",
                "is_fee": True,
                "notion_taux_prof": 0,
                # La devise écrite fait foi pour ce qu'on verse au prof : si tu
                # notes "15 CHF", le prof touche 15 CHF même si sa ligne Notion
                # est en EUR. La conversion vers l'EUR est faite par
                # recap_profs, seul endroit qui dispose du taux de change.
                "notion_devise_prof": lecture["devise"],
                "notion_devise_client": entry["devise_client"],
                "notion_taux_client": 0,
                "notion_details_heures": entry.get("details_heures", "") or "",
                "notion_mois_label": entry.get("mois_label", ""),
            }
            families[safe_id]["lessons"].append(frais_lesson)

    return families