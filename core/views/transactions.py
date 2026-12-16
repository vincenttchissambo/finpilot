"""Gestion des transactions et import CSV."""

import calendar
import csv
import io
import unicodedata
from core.templatetags.finpilot_format import montant as format_montant
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction as db_transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from .commun import journaliser_activite
from .rapprochement import signature_transaction
from ..acces import abonnement_requis, acces_refuse, objet_ou_404, peut_modifier_les_donnees, reponse_fichier
from ..forms import CSVImportForm, RecurringTransactionForm, TransactionForm
from ..models import BankStatementLine, InvoicePayment, RecurringTransaction, SupplierPayment, Transaction


@login_required
@abonnement_requis
def transactions(request):
    organisation = request.organisation

    if request.method == "POST":
        if not peut_modifier_les_donnees(request.user):
            return acces_refuse(request)
        form = TransactionForm(request.POST, request.FILES, organization=organisation)

        if form.is_valid():
            operation = form.save(commit=False)
            operation.organization = organisation
            operation.save()
            journaliser_activite(
                organisation,
                request.user,
                "transaction_creee",
                f"A ajouté {operation.get_type_display().lower()} « {operation.description} » de {format_montant(operation.montant)} FCFA.",
            )
            return redirect("transactions")
    else:
        form = TransactionForm(organization=organisation)

    base_transactions = Transaction.objects.filter(organization=organisation)
    filtre_periode_invalide = False
    date_debut = request.GET.get("date_debut", "").strip()
    date_fin = request.GET.get("date_fin", "").strip()
    type_filtre = request.GET.get("type", "").strip()
    mode_paiement_filtre = request.GET.get("mode_paiement", "").strip()
    categorie_filtre = request.GET.get("categorie", "").strip()
    recherche = request.GET.get("q", "").strip()

    if type_filtre in Transaction.Type.values:
        base_transactions = base_transactions.filter(type=type_filtre)
    else:
        type_filtre = ""

    if mode_paiement_filtre in Transaction.ModePaiement.values:
        base_transactions = base_transactions.filter(
            mode_paiement=mode_paiement_filtre
        )
    else:
        mode_paiement_filtre = ""

    categories = list(
        Transaction.objects.filter(organization=organisation)
        .values_list("categorie", flat=True)
        .distinct()
        .order_by("categorie")
    )
    if categorie_filtre not in categories:
        categorie_filtre = ""
    if categorie_filtre:
        base_transactions = base_transactions.filter(categorie=categorie_filtre)

    if date_debut:
        try:
            base_transactions = base_transactions.filter(
                date__gte=date.fromisoformat(date_debut)
            )
        except ValueError:
            filtre_periode_invalide = True
            date_debut = ""
    if date_fin:
        try:
            base_transactions = base_transactions.filter(
                date__lte=date.fromisoformat(date_fin)
            )
        except ValueError:
            filtre_periode_invalide = True
            date_fin = ""
    if date_debut and date_fin and date_debut > date_fin:
        filtre_periode_invalide = True
        date_debut = ""
        date_fin = ""
        base_transactions = Transaction.objects.filter(organization=organisation)
        if type_filtre:
            base_transactions = base_transactions.filter(type=type_filtre)
        if mode_paiement_filtre:
            base_transactions = base_transactions.filter(
                mode_paiement=mode_paiement_filtre
            )
        if categorie_filtre:
            base_transactions = base_transactions.filter(categorie=categorie_filtre)
    if recherche:
        base_transactions = base_transactions.filter(
            Q(description__icontains=recherche)
            | Q(categorie__icontains=recherche)
        )

    totaux_transactions = base_transactions.aggregate(
        recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
        depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
    )
    total_recettes_filtrees = totaux_transactions["recettes"] or Decimal("0")
    total_depenses_filtrees = totaux_transactions["depenses"] or Decimal("0")
    liste_transactions = base_transactions.order_by("-date", "-cree_le")
    nombre_transactions = liste_transactions.count()
    export_url_params = request.GET.copy()
    export_url_params.pop("page", None)
    export_url_params["export"] = "csv"
    export_url = f"{reverse('transactions')}?{export_url_params.urlencode()}"

    if request.GET.get("export") == "csv":
        reponse = HttpResponse(content_type="text/csv; charset=utf-8")
        reponse["Content-Disposition"] = 'attachment; filename="transactions-finpilot.csv"'
        reponse.write("\ufeff")
        writer = csv.writer(reponse)
        writer.writerow([
            "Date", "Type", "Mode de paiement", "Description", "Catégorie",
            "Montant (FCFA)", "Justificatif URL",
        ])
        for operation in liste_transactions:
            writer.writerow([
                operation.date.strftime("%d/%m/%Y"),
                operation.get_type_display(),
                operation.get_mode_paiement_display(),
                operation.description,
                operation.categorie,
                operation.montant,
                request.build_absolute_uri(
                    reverse("telecharger_justificatif", kwargs={"pk": operation.pk})
                ) if operation.justificatif else "",
            ])
        return reponse

    filtres_page = request.GET.copy()
    filtres_page.pop("page", None)
    filtres_page.pop("export", None)
    page_transactions = Paginator(liste_transactions, 50).get_page(
        request.GET.get("page")
    )

    return render(request, "core/transactions.html", {
        "form": form,
        "transactions": page_transactions,
        "peut_modifier": peut_modifier_les_donnees(request.user),
        "categories": categories,
        "categories_suggerees": categories,
        "date_debut": date_debut,
        "date_fin": date_fin,
        "type_filtre": type_filtre,
        "mode_paiement_filtre": mode_paiement_filtre,
        "modes_paiement": Transaction.ModePaiement.choices,
        "categorie_filtre": categorie_filtre,
        "recherche": recherche,
        "filtre_periode_invalide": filtre_periode_invalide,
        "nombre_transactions": nombre_transactions,
        "filtres_page": filtres_page.urlencode(),
        "total_recettes_filtrees": total_recettes_filtrees,
        "total_depenses_filtrees": total_depenses_filtrees,
        "resultat_filtre": total_recettes_filtrees - total_depenses_filtrees,
        "export_url": export_url,
    })


@login_required
@abonnement_requis
def transactions_recurrentes(request):
    organisation = request.organisation
    peut_modifier = peut_modifier_les_donnees(request.user)
    form = RecurringTransactionForm(
        initial={"prochaine_date": timezone.localdate()}
    )
    regle_a_modifier = None

    if request.method == "GET" and request.GET.get("modifier"):
        if not peut_modifier:
            return acces_refuse(request)
        regle_a_modifier = objet_ou_404(
            RecurringTransaction,
            pk=request.GET.get("modifier"),
            organization=organisation,
        )
        form = RecurringTransactionForm(instance=regle_a_modifier)

    if request.method == "POST":
        if not peut_modifier:
            return acces_refuse(request)

        action = request.POST.get("action")
        if action == "creer":
            form = RecurringTransactionForm(request.POST)
            if form.is_valid():
                regle = form.save(commit=False)
                regle.organization = organisation
                regle.save()
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_creee",
                    f"A créé la récurrence « {regle.description} ».",
                )
                return redirect("transactions_recurrentes")

        elif action == "modifier":
            regle_a_modifier = objet_ou_404(
                RecurringTransaction,
                pk=request.POST.get("regle_id"),
                organization=organisation,
            )
            form = RecurringTransactionForm(
                request.POST,
                instance=regle_a_modifier,
            )
            if form.is_valid():
                regle = form.save()
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_modifiee",
                    f"A modifié la règle récurrente « {regle.description} ». Les transactions déjà créées n’ont pas été modifiées.",
                )
                return redirect(
                    f"{reverse('transactions_recurrentes')}?modifie=1"
                )

        elif action == "generer":
            aujourd_hui = timezone.localdate()
            nombre_cree = 0
            regles = RecurringTransaction.objects.filter(
                organization=organisation,
                active=True,
            )
            for regle in regles:
                with db_transaction.atomic():
                    while regle.prochaine_date <= aujourd_hui:
                        echeance = regle.prochaine_date
                        if regle.date_fin and echeance > regle.date_fin:
                            regle.active = False
                            break
                        _, cree = Transaction.objects.get_or_create(
                            recurring_rule=regle,
                            recurrence_date=echeance,
                            defaults={
                                "organization": organisation,
                                "type": regle.type,
                                "description": regle.description,
                                "categorie": regle.categorie,
                                "montant": regle.montant,
                                "date": echeance,
                            },
                        )
                        nombre_cree += int(cree)
                        index_mois = echeance.year * 12 + echeance.month
                        annee, mois_zero = divmod(index_mois, 12)
                        mois = mois_zero + 1
                        jour = min(
                            regle.jour_du_mois,
                            calendar.monthrange(annee, mois)[1],
                        )
                        regle.prochaine_date = date(annee, mois, jour)

                    if regle.date_fin and regle.prochaine_date > regle.date_fin:
                        regle.active = False
                    regle.save(update_fields=["prochaine_date", "active"])

            if nombre_cree:
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrences_generees",
                    f"A généré {nombre_cree} transaction(s) récurrente(s).",
                )
            return redirect(
                f"{reverse('transactions_recurrentes')}?genere={nombre_cree}"
            )

        elif action in {"basculer", "supprimer"}:
            regle = objet_ou_404(
                RecurringTransaction,
                pk=request.POST.get("regle_id"),
                organization=organisation,
            )
            description = regle.description
            if action == "basculer":
                regle.active = not regle.active
                regle.save(update_fields=["active"])
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_modifiee",
                    f"A {'réactivé' if regle.active else 'mis en pause'} la récurrence « {description} ».",
                )
            else:
                regle.delete()
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_supprimee",
                    f"A supprimé la règle récurrente « {description} ». Les transactions déjà créées sont conservées.",
                )
            return redirect("transactions_recurrentes")

    regles = RecurringTransaction.objects.filter(
        organization=organisation,
    )
    return render(request, "core/transactions_recurrentes.html", {
        "form": form,
        "regle_a_modifier": regle_a_modifier,
        "regles": regles,
        "peut_modifier": peut_modifier,
        "nombre_genere": request.GET.get("genere"),
        "regle_modifiee": request.GET.get("modifie") == "1",
        "regles_actives": regles.filter(active=True).exists(),
    })


@login_required
@abonnement_requis
def modifier_transaction(request, pk):
    if not peut_modifier_les_donnees(request.user):
        return acces_refuse(request)
    organisation = request.organisation
    operation = get_object_or_404(
        Transaction,
        pk=pk,
        organization=organisation,
    )
    if (InvoicePayment.objects.filter(transaction=operation).exists()
            or SupplierPayment.objects.filter(transaction=operation).exists()
            or BankStatementLine.objects.filter(transaction=operation).exists()):
        return redirect("ventes")
    categories_suggerees = list(
        Transaction.objects.filter(organization=organisation)
        .values_list("categorie", flat=True)
        .distinct()
        .order_by("categorie")
    )

    if request.method == "POST":
        ancien_justificatif = operation.justificatif.name if operation.justificatif else None
        form = TransactionForm(request.POST, request.FILES, instance=operation, organization=organisation)

        if form.is_valid():
            supprimer_justificatif = form.cleaned_data.get(
                "supprimer_justificatif",
                False,
            )
            form.save()
            nouveau_justificatif = operation.justificatif.name if operation.justificatif else None
            if ancien_justificatif and ancien_justificatif != nouveau_justificatif:
                operation.justificatif.storage.delete(ancien_justificatif)
            elif ancien_justificatif and supprimer_justificatif:
                operation.justificatif.delete(save=False)
                operation.save(update_fields=["justificatif"])
            journaliser_activite(
                organisation,
                request.user,
                "transaction_modifiee",
                f"A modifié la transaction « {operation.description} ».",
            )
            return redirect("transactions")
    else:
        form = TransactionForm(instance=operation, organization=organisation)

    return render(request, "core/transaction_edit.html", {
        "form": form,
        "operation": operation,
        "categories_suggerees": categories_suggerees,
    })


@login_required
@abonnement_requis
def supprimer_transaction(request, pk):
    if not peut_modifier_les_donnees(request.user):
        return acces_refuse(request)
    organisation = request.organisation
    operation = get_object_or_404(
        Transaction,
        pk=pk,
        organization=organisation,
    )
    if (InvoicePayment.objects.filter(transaction=operation).exists()
            or SupplierPayment.objects.filter(transaction=operation).exists()
            or BankStatementLine.objects.filter(transaction=operation).exists()):
        return redirect("ventes")

    if request.method == "POST":
        description = operation.description
        montant = operation.montant
        justificatif = operation.justificatif
        operation.delete()
        if justificatif:
            justificatif.delete(save=False)
        journaliser_activite(
            organisation,
            request.user,
            "transaction_supprimee",
            f"A supprimé la transaction « {description} » de {format_montant(montant)} FCFA.",
        )
        return redirect("transactions")

    return render(request, "core/transaction_delete.html", {
        "operation": operation,
    })


@login_required
@abonnement_requis
def telecharger_justificatif(request, pk):
    organisation = request.organisation
    operation = get_object_or_404(
        Transaction,
        pk=pk,
        organization=organisation,
    )
    return reponse_fichier(operation.justificatif)


@login_required
@abonnement_requis
def import_csv(request):
    organisation = request.organisation
    if request.GET.get("telecharger_modele") == "1":
        reponse = HttpResponse(content_type="text/csv; charset=utf-8")
        reponse["Content-Disposition"] = 'attachment; filename="modele-import-finpilot.csv"'
        reponse.write("\ufeff")
        writer = csv.writer(reponse, delimiter=";")
        writer.writerow([
            "date", "type", "description", "categorie", "montant",
            "mode_paiement",
        ])
        return reponse

    form = CSVImportForm()
    erreurs = []
    apercu = []
    import_count = None
    duplicate_count = 0
    import_done = False

    if request.method == "POST":
        if not peut_modifier_les_donnees(request.user):
            return acces_refuse(request)
        if request.POST.get("action") == "confirmer":
            lignes = request.session.pop("csv_import_preview", [])
            organisation_import_id = request.session.pop(
                "csv_import_organization_id", None
            )
            duplicate_count = request.session.pop(
                "csv_import_duplicate_count", 0
            )

            if not lignes or organisation_import_id != organisation.id:
                erreurs.append(
                    "Aucun aperçu disponible. Sélectionne à nouveau le fichier."
                )
            else:
                signatures_existantes = {
                    signature_transaction(
                        operation.date,
                        operation.type,
                        operation.description,
                        operation.categorie,
                        operation.montant,
                        operation.mode_paiement,
                    )
                    for operation in Transaction.objects.filter(organization=organisation)
                }

                operations_a_importer = []

                for ligne in lignes:
                    signature = signature_transaction(
                        ligne["date"],
                        ligne["type"],
                        ligne["description"],
                        ligne["categorie"],
                        ligne["montant"],
                        ligne.get(
                            "mode_paiement",
                            Transaction.ModePaiement.NON_PRECISE,
                        ),
                    )

                    if signature in signatures_existantes:
                        duplicate_count += 1
                        continue

                    operations_a_importer.append(
                        Transaction(
                            organization=organisation,
                            date=datetime.strptime(
                                ligne["date"], "%Y-%m-%d"
                            ).date(),
                            type=ligne["type"],
                            description=ligne["description"],
                            categorie=ligne["categorie"],
                            montant=Decimal(ligne["montant"]),
                            mode_paiement=ligne.get(
                                "mode_paiement",
                                Transaction.ModePaiement.NON_PRECISE,
                            ),
                        )
                    )
                    signatures_existantes.add(signature)

                if operations_a_importer:
                    Transaction.objects.bulk_create(operations_a_importer)
                    journaliser_activite(
                        organisation,
                        request.user,
                        "import_csv",
                        f"A importé {len(operations_a_importer)} transaction(s) depuis un fichier CSV.",
                    )

                import_count = len(operations_a_importer)
                import_done = True

        else:
            request.session.pop("csv_import_preview", None)
            request.session.pop("csv_import_duplicate_count", None)

            form = CSVImportForm(request.POST, request.FILES)

            if form.is_valid():
                fichier = form.cleaned_data["fichier"]

                try:
                    contenu = fichier.read().decode("utf-8-sig")
                except UnicodeDecodeError:
                    erreurs.append("Le fichier doit être enregistré en UTF-8.")
                else:
                    try:
                        delimiteur = csv.Sniffer().sniff(
                            contenu[:2048],
                            delimiters=",;",
                        ).delimiter
                    except csv.Error:
                        delimiteur = ","

                    lecteur = csv.DictReader(
                        io.StringIO(contenu),
                        delimiter=delimiteur,
                    )

                    entetes = {}
                    for entete in lecteur.fieldnames or []:
                        cle = unicodedata.normalize("NFKD", entete.strip())
                        cle = cle.encode("ascii", "ignore").decode("ascii").lower()
                        cle = "_".join(cle.replace("(", " ").replace(")", " ").split())
                        entetes[cle] = entete
                    if "montant" not in entetes and "montant_fcfa" in entetes:
                        entetes["montant"] = entetes["montant_fcfa"]
                    if "mode_paiement" not in entetes and "mode_de_paiement" in entetes:
                        entetes["mode_paiement"] = entetes["mode_de_paiement"]
                    obligatoires = {
                        "date", "type", "description", "categorie", "montant"
                    }
                    manquantes = obligatoires - entetes.keys()

                    if manquantes:
                        erreurs.append(
                            "Colonnes manquantes : "
                            + ", ".join(sorted(manquantes))
                        )
                    else:
                        signatures_existantes = {
                            signature_transaction(
                                operation.date,
                                operation.type,
                                operation.description,
                                operation.categorie,
                                operation.montant,
                                operation.mode_paiement,
                            )
                            for operation in Transaction.objects.filter(organization=organisation)
                        }
                        signatures_du_fichier = set()
                        lignes_valides = []

                        for numero, ligne in enumerate(lecteur, start=2):
                            erreurs_ligne = []

                            try:
                                valeur_date = ligne[entetes["date"]].strip()
                                date_ligne = None

                                for format_date in ("%Y-%m-%d", "%d/%m/%Y"):
                                    try:
                                        date_ligne = datetime.strptime(
                                            valeur_date,
                                            format_date,
                                        ).date()
                                        break
                                    except ValueError:
                                        pass

                                if date_ligne is None:
                                    erreurs_ligne.append("date invalide")

                                type_brut = ligne[entetes["type"]].strip()
                                type_normalise = (
                                    unicodedata.normalize("NFKD", type_brut)
                                    .encode("ascii", "ignore")
                                    .decode("ascii")
                                    .upper()
                                )

                                if type_normalise not in {
                                    "RECETTE",
                                    "DEPENSE",
                                }:
                                    erreurs_ligne.append(
                                        "type attendu : RECETTE ou DEPENSE"
                                    )

                                description = ligne[
                                    entetes["description"]
                                ].strip()
                                categorie = ligne[
                                    entetes["categorie"]
                                ].strip()
                                mode_brut = (
                                    ligne.get(entetes.get("mode_paiement", ""), "")
                                    or ""
                                ).strip()
                                mode_normalise = unicodedata.normalize(
                                    "NFKD", mode_brut
                                ).encode("ascii", "ignore").decode("ascii").upper()
                                mode_normalise = " ".join(
                                    mode_normalise.replace("_", " ").split()
                                )
                                modes_alias = {
                                    "": Transaction.ModePaiement.NON_PRECISE,
                                    "ESPECE": Transaction.ModePaiement.ESPECES,
                                    "ESPECES": Transaction.ModePaiement.ESPECES,
                                    "CASH": Transaction.ModePaiement.ESPECES,
                                    "VIREMENT": Transaction.ModePaiement.VIREMENT,
                                    "VIREMENT BANCAIRE": Transaction.ModePaiement.VIREMENT,
                                    "BANK TRANSFER": Transaction.ModePaiement.VIREMENT,
                                    "WAVE": Transaction.ModePaiement.WAVE,
                                    "ORANGE MONEY": Transaction.ModePaiement.ORANGE_MONEY,
                                    "ORANGEMONEY": Transaction.ModePaiement.ORANGE_MONEY,
                                    "CARTE": Transaction.ModePaiement.CARTE,
                                    "CARTE BANCAIRE": Transaction.ModePaiement.CARTE,
                                    "CARD": Transaction.ModePaiement.CARTE,
                                    "CHEQUE": Transaction.ModePaiement.CHEQUE,
                                    "AUTRE": Transaction.ModePaiement.AUTRE,
                                    "OTHER": Transaction.ModePaiement.AUTRE,
                                    "NON PRECISE": Transaction.ModePaiement.NON_PRECISE,
                                }
                                mode_paiement = modes_alias.get(mode_normalise)
                                if mode_paiement is None:
                                    erreurs_ligne.append("mode de paiement invalide")

                                montant_brut = (
                                    ligne[entetes["montant"]]
                                    .replace("\u00a0", "")
                                    .replace(" ", "")
                                    .replace(",", ".")
                                    .strip()
                                )
                                montant = Decimal(montant_brut)

                                if not description:
                                    erreurs_ligne.append("description vide")
                                if not categorie:
                                    erreurs_ligne.append("catégorie vide")
                                if montant <= 0:
                                    erreurs_ligne.append(
                                        "montant supérieur à zéro requis"
                                    )

                                if erreurs_ligne:
                                    erreurs.append(
                                        f"Ligne {numero} : "
                                        + ", ".join(erreurs_ligne)
                                    )
                                    continue

                                signature = signature_transaction(
                                    date_ligne,
                                    type_normalise,
                                    description,
                                    categorie,
                                    montant,
                                    mode_paiement,
                                )

                                if (
                                    signature in signatures_existantes
                                    or signature in signatures_du_fichier
                                ):
                                    duplicate_count += 1
                                    continue

                                signatures_du_fichier.add(signature)

                                lignes_valides.append({
                                    "date": date_ligne.isoformat(),
                                    "type": type_normalise,
                                    "type_libelle": type_brut,
                                    "description": description,
                                    "categorie": categorie,
                                    "montant": str(montant),
                                    "mode_paiement": mode_paiement,
                                    "mode_paiement_libelle": dict(Transaction.ModePaiement.choices).get(
                                        mode_paiement, mode_paiement
                                    ),
                                })

                            except (
                                AttributeError,
                                InvalidOperation,
                                TypeError,
                            ):
                                erreurs.append(
                                    f"Ligne {numero} : valeur manquante "
                                    "ou montant invalide."
                                )

                        if len(lignes_valides) + duplicate_count > 500:
                            erreurs.append(
                                "Limite de 500 lignes par import."
                            )

                        if (
                            not lignes_valides
                            and duplicate_count == 0
                            and not erreurs
                        ):
                            erreurs.append(
                                "Le fichier ne contient aucune transaction."
                            )

                        if not erreurs and lignes_valides:
                            request.session["csv_import_preview"] = lignes_valides
                            request.session["csv_import_duplicate_count"] = (
                                duplicate_count
                            )
                            apercu = lignes_valides
                            request.session["csv_import_organization_id"] = organisation.id

            if apercu or duplicate_count:
                form = CSVImportForm()

    return render(request, "core/import_csv.html", {
        "form": form,
        "erreurs": erreurs,
        "apercu": apercu,
        "import_count": import_count,
        "duplicate_count": duplicate_count,
        "import_done": import_done,
        "peut_modifier": peut_modifier_les_donnees(request.user),
    })
