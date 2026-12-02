# E-mails transactionnels FINPILOT

FINPILOT utilise les mêmes paramètres e-mail pour les invitations, les liens de réinitialisation du mot de passe et les rappels de factures clients.

## En développement local

Sans configuration supplémentaire, Django utilise sa console. Les messages sont imprimés dans le terminal où `runserver` fonctionne ; aucun e-mail n'est remis à son destinataire. FINPILOT l'indique dans l'interface et conserve le lien d'invitation comme solution de secours.

## Activer un serveur SMTP

Quand un fournisseur e-mail aura été choisi, définir ces variables dans l'environnement du serveur (ou dans un fichier local non versionné) :

```text
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=nom-du-serveur-smtp
EMAIL_PORT=587
EMAIL_HOST_USER=identifiant-smtp
EMAIL_HOST_PASSWORD=secret-smtp
EMAIL_USE_TLS=True
EMAIL_USE_SSL=False
DEFAULT_FROM_EMAIL=FINPILOT <adresse-expediteur-du-domaine>
```

Les valeurs ci-dessus sont des exemples de configuration ; les noms d'hôte, port, identifiant et mode TLS doivent être ceux fournis par le service choisi. Ne pas enregistrer de mot de passe SMTP dans Git ni dans les fichiers de configuration partagés.

Après configuration, redémarrer le serveur. Tester d'abord avec une adresse maîtrisée : une invitation, un lien de récupération et un rappel de facture. Vérifier la boîte de réception et les courriers indésirables avant d'utiliser l'envoi pour les clients.

## Comportement des rappels

- Le mode « E-mail » envoie le message au courriel enregistré sur la fiche client. Si l'adresse est absente ou si l'envoi échoue, aucune relance n'est enregistrée.
- En mode local, un rappel e-mail est marqué comme généré en console et non transmis.
- WhatsApp, téléphone et autre enregistrent dans FINPILOT une relance faite à l'extérieur de la plateforme ; ils ne contactent pas le client.
