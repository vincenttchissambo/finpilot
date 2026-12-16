"""Rapprochement bancaire et analyse des relevés."""

import csv
import hashlib
import io
import unicodedata
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction as db_transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from .commun import journaliser_activite
from ..acces import abonnement_requis, acces_refuse, objet_ou_404, peut_modifier_les_donnees
from ..forms import StatementUploadForm
from ..models import BankStatement, BankStatementLine, Transaction


def signature_transaction(
    date_valeur, type_valeur, description, categorie, montant,
    mode_paiement=Transaction.ModePaiement.NON_PRECISE,
):
    date_iso = (
        date_valeur.isoformat()
        if hasattr(date_valeur, "isoformat")
        else str(date_valeur)
    )

    description_normalisee = " ".join(
        (description or "").casefold().split()
    )
    categorie_normalisee = " ".join(
        (categorie or "").casefold().split()
    )
    montant_normalise = Decimal(str(montant)).quantize(Decimal("0.01"))

    return (
        date_iso,
        type_valeur,
        description_normalisee,
        categorie_normalisee,
        montant_normalise,
        mode_paiement,
    )


def normaliser_entete_releve(valeur):
    cle = unicodedata.normalize("NFKD", (valeur or "").strip())
    cle = cle.encode("ascii", "ignore").decode("ascii").lower()
    return "_".join(cle.replace("(", " ").replace(")", " ").replace("-", " ").split())


def lire_montant_releve(valeur):
    texte = (valeur or "").strip().replace("\u00a0", "").replace(" ", "")
    texte = texte.replace("FCFA", "").replace("XOF", "").replace("CFA", "")
    negatif = texte.startswith("(") and texte.endswith(")")
    texte = texte.strip("()")
    if texte.upper().endswith(("D", "DR", "-")):
        negatif = True
        texte = texte[:-2] if texte.upper().endswith("DR") else texte[:-1]
    elif texte.upper().endswith(("C", "CR")):
        texte = texte[:-2] if texte.upper().endswith("CR") else texte[:-1]
    if texte.startswith("-"):
        negatif = True
        texte = texte[1:]
    texte = texte.replace("+", "")
    if not texte:
        raise ValueError("montant vide")
    if "," in texte and "." in texte:
        separateur_decimal = "," if texte.rfind(",") > texte.rfind(".") else "."
        separateur_milliers = "." if separateur_decimal == "," else ","
        texte = texte.replace(separateur_milliers, "").replace(separateur_decimal, ".")
    elif "," in texte:
        partie_apres = texte.rsplit(",", 1)[1]
        texte = texte.replace(",", "" if len(partie_apres) == 3 else ".")
    elif "." in texte:
        partie_apres = texte.rsplit(".", 1)[1]
        texte = texte.replace(".", "" if len(partie_apres) == 3 else ".")
    montant = Decimal(texte)
    if negatif:
        montant = -montant
    return montant.quantize(Decimal("0.01"))


def lire_date_releve(valeur):
    valeur = (valeur or "").strip()
    for format_date in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(valeur[:10], format_date).date()
        except ValueError:
            continue
    raise ValueError("date illisible")


def parser_lignes_releve(contenu):
    try:
        delimiteur = csv.Sniffer().sniff(contenu[:4096], delimiters=",;\t|").delimiter
    except csv.Error:
        delimiteur = ";" if contenu.count(";") > contenu.count(",") else ","

    lecteur = csv.DictReader(io.StringIO(contenu), delimiter=delimiteur)
    entetes = {normaliser_entete_releve(entete): entete for entete in (lecteur.fieldnames or [])}
    aliases = {
        "date": ("date", "date_operation", "date_valeur", "operation_date", "date_comptabilisation"),
        "description": ("description", "libelle", "libelle_operation", "operation", "motif", "detail", "transaction"),
        "reference": ("reference", "ref", "numero_reference", "reference_operation"),
        "amount": ("montant", "amount", "montant_fcfa", "amount_xof", "valeur"),
        "debit": ("debit", "debits", "montant_debit", "debit_fcfa", "montant_debit_fcfa"),
        "credit": ("credit", "credits", "montant_credit", "credit_fcfa", "montant_credit_fcfa"),
        "direction": ("sens", "type", "nature", "debit_credit"),
    }
    colonnes = {
        cle: next((entetes[nom] for nom in noms if nom in entetes), None)
        for cle, noms in aliases.items()
    }
    if not colonnes["date"] or not colonnes["description"]:
        raise ValueError("Le CSV doit comporter une colonne date et une colonne description ou libellé.")
    if not colonnes["amount"] and not (colonnes["debit"] or colonnes["credit"]):
        raise ValueError("Le CSV doit comporter un montant, ou des colonnes débit et crédit.")

    resultat, erreurs = [], []
    for numero, ligne in enumerate(lecteur, start=2):
        if not any((valeur or "").strip() for valeur in ligne.values() if valeur is not None):
            continue
        try:
            operation_date = lire_date_releve(ligne.get(colonnes["date"]))
            description = (ligne.get(colonnes["description"]) or "").strip()
            if not description:
                raise ValueError("libellé vide")
            if colonnes["debit"] or colonnes["credit"]:
                debit = lire_montant_releve(ligne.get(colonnes["debit"])) if colonnes["debit"] and (ligne.get(colonnes["debit"]) or "").strip() else Decimal("0")
                credit = lire_montant_releve(ligne.get(colonnes["credit"])) if colonnes["credit"] and (ligne.get(colonnes["credit"]) or "").strip() else Decimal("0")
                if debit and credit:
                    raise ValueError("débit et crédit sont tous les deux renseignés")
                montant = -abs(debit) if debit else abs(credit)
            else:
                montant = lire_montant_releve(ligne.get(colonnes["amount"]))
                direction = normaliser_entete_releve(ligne.get(colonnes["direction"], "")) if colonnes["direction"] else ""
                if montant > 0 and direction in {"debit", "sortie", "depense", "d"}:
                    montant = -montant
                elif montant < 0 and direction in {"credit", "entree", "recette", "c"}:
                    montant = abs(montant)
            if montant == 0:
                raise ValueError("le montant est nul")
            reference = (ligne.get(colonnes["reference"]) or "").strip() if colonnes["reference"] else ""
            resultat.append({
                "row_number": numero,
                "operation_date": operation_date,
                "description": description[:255],
                "reference": reference[:120],
                "amount_signed": montant,
            })
            if len(resultat) > 5000:
                raise ValueError("Le relevé dépasse la limite de 5 000 opérations par import.")
        except (ValueError, InvalidOperation) as erreur:
            erreurs.append(f"Ligne {numero} : {erreur}.")
            if len(erreurs) >= 10:
                break
    if erreurs:
        raise ValueError(" ".join(erreurs))
    if not resultat:
        raise ValueError("Aucune opération exploitable n’a été trouvée dans le fichier.")
    return resultat


@login_required
@abonnement_requis
def rapprochement(request):
    organisation = request.organisation
    peut_modifier = peut_modifier_les_donnees(request.user)
    formulaire = StatementUploadForm()
    erreurs = []
    ligne_action = None

    if request.method == "POST":
        if not peut_modifier:
            return acces_refuse(request)
        action = request.POST.get("action")
        if action == "importer":
            formulaire = StatementUploadForm(request.POST, request.FILES)
            if formulaire.is_valid():
                fichier = formulaire.cleaned_data["fichier"]
                contenu_bytes = fichier.read()
                file_hash = hashlib.sha256(contenu_bytes).hexdigest()
                try:
                    try:
                        contenu = contenu_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        contenu = contenu_bytes.decode("cp1252")
                    lignes = parser_lignes_releve(contenu)
                except (ValueError, UnicodeDecodeError) as erreur:
                    erreurs.append(str(erreur))
                else:
                    if BankStatement.objects.filter(organization=organisation, file_hash=file_hash).exists():
                        erreurs.append("Ce fichier a déjà été importé dans cet espace.")
                    else:
                        try:
                            with db_transaction.atomic():
                                releve = BankStatement.objects.create(
                                    organization=organisation,
                                    file_name=fichier.name[:255],
                                    file_hash=file_hash,
                                    line_count=len(lignes),
                                )
                                BankStatementLine.objects.bulk_create([
                                    BankStatementLine(statement=releve, **ligne)
                                    for ligne in lignes
                                ])
                                journaliser_activite(
                                    organisation, request.user, "releve_bancaire_importe",
                                    f"A importé le relevé « {fichier.name} » avec {len(lignes)} opération(s).",
                                )
                        except IntegrityError:
                            erreurs.append("Ce fichier a déjà été importé dans cet espace.")
                        else:
                            return redirect(f"{reverse('rapprochement')}?releve={releve.id}")
        elif action in {"rapprocher", "ignorer", "reactiver", "dissocier"}:
            ligne_action = objet_ou_404(
                BankStatementLine.objects.select_related("statement", "transaction"),
                pk=request.POST.get("ligne_id"),
                statement__organization=organisation,
            )
            if action == "rapprocher":
                transaction_id = request.POST.get("transaction_id")
                operation = objet_ou_404(
                    Transaction, pk=transaction_id, organization=organisation,
                )
                if operation.type != ligne_action.operation_type or operation.montant != ligne_action.absolute_amount:
                    erreurs.append("La transaction choisie n’a pas le même sens ou le même montant que la ligne du relevé.")
                elif BankStatementLine.objects.filter(transaction=operation).exclude(pk=ligne_action.pk).exists():
                    erreurs.append("Cette transaction est déjà rapprochée d’une autre ligne.")
                else:
                    ligne_action.transaction = operation
                    ligne_action.ignored = False
                    ligne_action.save(update_fields=["transaction", "ignored"])
                    journaliser_activite(
                        organisation, request.user, "transaction_rapprochee",
                        f"A rapproché « {ligne_action.description} » avec « {operation.description} ».",
                    )
                    return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            elif action == "ignorer" and not ligne_action.transaction_id:
                ligne_action.ignored = True
                ligne_action.save(update_fields=["ignored"])
                return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            elif action == "reactiver" and not ligne_action.transaction_id:
                ligne_action.ignored = False
                ligne_action.save(update_fields=["ignored"])
                return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            elif action == "dissocier" and ligne_action.transaction_id:
                operation_description = ligne_action.transaction.description
                ligne_action.transaction = None
                ligne_action.save(update_fields=["transaction"])
                journaliser_activite(
                    organisation, request.user, "transaction_dissociee",
                    f"A annulé le rapprochement entre « {ligne_action.description} » et « {operation_description} ».",
                )
                return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            else:
                erreurs.append("Cette action ne s’applique pas à l’état actuel de la ligne.")
        else:
            return HttpResponseForbidden("Action inconnue.")

    releves = BankStatement.objects.filter(organization=organisation)[:12]
    try:
        releve_id = int(request.GET.get("releve", ""))
    except (TypeError, ValueError):
        releve_id = None
    releve = get_object_or_404(BankStatement, pk=releve_id, organization=organisation) if releve_id else releves.first()
    lignes = []
    page_obj = None
    compteurs = {"total": 0, "rapprochees": 0, "a_rapprocher": 0, "ignorees": 0}
    if releve:
        lignes_qs = BankStatementLine.objects.filter(statement=releve).select_related("transaction")
        compteurs = {
            "total": lignes_qs.count(),
            "rapprochees": lignes_qs.filter(transaction__isnull=False).count(),
            "a_rapprocher": lignes_qs.filter(transaction__isnull=True, ignored=False).count(),
            "ignorees": lignes_qs.filter(transaction__isnull=True, ignored=True).count(),
        }
        page_obj = Paginator(lignes_qs, 40).get_page(request.GET.get("page"))
        lignes = list(page_obj.object_list)
        for ligne in lignes:
            if ligne.transaction_id or ligne.ignored:
                ligne.suggestions = []
                continue
            candidats = Transaction.objects.filter(
                organization=organisation,
                type=ligne.operation_type,
                montant=ligne.absolute_amount,
                date__gte=ligne.operation_date - timedelta(days=30),
                date__lte=ligne.operation_date + timedelta(days=30),
                reconciled_statement_line__isnull=True,
            )
            ligne.suggestions = sorted(
                candidats,
                key=lambda operation: (
                    abs((operation.date - ligne.operation_date).days),
                    operation.description.casefold(),
                ),
            )[:8]

    return render(request, "core/rapprochement.html", {
        "formulaire": formulaire,
        "erreurs": erreurs,
        "releves": releves,
        "releve": releve,
        "lignes": lignes,
        "page_obj": page_obj,
        "compteurs": compteurs,
        "peut_modifier": peut_modifier,
    })
