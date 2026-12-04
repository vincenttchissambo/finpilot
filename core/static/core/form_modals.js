/*
 * Formulaires en fenêtre modale.
 *
 * Mode « en-tête » (par défaut) : <details|section data-modal data-modal-button="Libellé">
 *   Le bloc disparaît ; un bouton est ajouté dans l'en-tête de la page et ouvre une <dialog>
 *   contenant le contenu du bloc (son titre h3 / surtitre .eyebrow deviennent celui de la modale).
 *
 * Mode « sur place » : <form data-modal data-modal-inline data-modal-title="…" data-modal-button="…">
 *   Le formulaire est remplacé, à sa place, par un bouton qui l'ouvre dans une modale.
 *
 * Option data-modal-target="sélecteur" (mode sur place) : le bouton est placé dans cet élément plutôt qu'avant le formulaire.
 * Options : data-modal-primary (bouton principal), data-modal-compact (petit bouton de ligne de tableau), data-modal-open (ouvrir au chargement,
 * ex. formulaire renvoyé avec erreurs), data-modal-close-url (page à recharger à la fermeture).
 * Un lien <a href="#id-du-bloc"> ouvre aussi la modale. Sans JavaScript, rien ne change.
 */
(() => {
    const blocs = [...document.querySelectorAll('[data-modal]')];
    if (!blocs.length || typeof HTMLDialogElement !== 'function') return;

    const header = document.querySelector('.content > header');
    const hote = document.querySelector('main.content') || document.body;
    const PLUS = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>';
    const CRAYON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg>';
    const CROIX = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';

    // Conteneur des actions de l'en-tête (créé à la demande).
    let actions = null;
    const actionsEnTete = () => {
        if (actions || !header) return actions;
        actions = header.querySelector('.page-actions');
        if (!actions) {
            const dernier = header.lastElementChild;
            if (dernier && dernier !== header.firstElementChild && dernier.matches('div')) {
                actions = dernier; // conteneur d'actions déjà présent dans la page
            } else {
                actions = document.createElement('div');
                [...header.children].filter((el) => el.matches('a, button')).forEach((el) => {
                    el.classList.add('page-button', 'page-button-secondary');
                    actions.appendChild(el);
                });
                header.appendChild(actions);
            }
            actions.classList.add('page-actions');
        }
        return actions;
    };

    const boutonsEnTete = [];
    let aOuvrir = null;

    blocs.forEach((bloc, index) => {
        const enLigne = bloc.hasAttribute('data-modal-inline');
        const summary = bloc.matches('details') ? bloc.querySelector(':scope > summary') : null;
        const h3 = enLigne ? null : (summary || bloc).querySelector('h3');
        const eyebrow = enLigne ? null : (summary || bloc).querySelector('.eyebrow');
        const titre = bloc.dataset.modalTitle || h3?.textContent.trim() || 'Formulaire';
        const surtitre = bloc.dataset.modalEyebrow || eyebrow?.textContent.trim() || '';
        const idTitre = `form-modal-title-${index}`;

        const dialog = document.createElement('dialog');
        dialog.className = 'form-modal';
        dialog.setAttribute('aria-labelledby', idTitre);
        dialog.innerHTML = `
            <div class="form-modal-head">
                <div>${surtitre ? '<p class="eyebrow"></p>' : ''}<h3 id="${idTitre}"></h3></div>
                <button class="form-modal-close" type="button" aria-label="Fermer">${CROIX}</button>
            </div>
            <div class="form-modal-body"></div>`;
        dialog.querySelector('h3').textContent = titre;
        if (surtitre) dialog.querySelector('.eyebrow').textContent = surtitre;
        const corps = dialog.querySelector('.form-modal-body');

        const bouton = document.createElement('button');
        bouton.type = 'button';
        bouton.className = `page-button ${bloc.hasAttribute('data-modal-primary') ? 'page-button-primary' : 'page-button-secondary'}`;
        bouton.setAttribute('aria-haspopup', 'dialog');
        bouton.innerHTML = `${enLigne ? CRAYON : PLUS}<span></span>`;
        bouton.querySelector('span').textContent = bloc.dataset.modalButton || titre;

        if (bloc.hasAttribute('data-modal-compact')) {
            bouton.className = 'row-action row-action-accent'; // bouton discret dans une ligne de tableau
            bouton.textContent = bloc.dataset.modalButton || titre;
        }
        if (enLigne) {
            if (!bloc.hasAttribute('data-modal-compact')) bouton.classList.add('page-button-inline');
            const cible = bloc.dataset.modalTarget ? document.querySelector(bloc.dataset.modalTarget) : null;
            if (cible) cible.appendChild(bouton); else bloc.before(bouton);
            corps.appendChild(bloc);
        } else {
            // Le titre du bloc devient celui de la modale : on retire son en-tête.
            if (summary) summary.remove();
            if (h3) {
                let tete = h3;
                while (tete.parentElement && tete.parentElement !== bloc) tete = tete.parentElement;
                const reste = tete.textContent.replace(h3.textContent, '').replace(eyebrow?.textContent || '', '').trim();
                if (tete !== h3 && reste.length <= 30) tete.remove(); else { h3.remove(); eyebrow?.remove(); }
            }
            [...bloc.childNodes].forEach((n) => corps.appendChild(n));
            bloc.hidden = true;
            const parent = bloc.parentElement;
            if (parent && parent !== hote && [...parent.children].every((el) => el.hidden)) parent.hidden = true;
            boutonsEnTete.push(bouton);
        }
        hote.appendChild(dialog);

        const ouvrir = () => {
            dialog.showModal();
            corps.querySelector(':is(input:not([type=hidden]), select, textarea)')?.focus();
        };
        bouton.addEventListener('click', ouvrir);
        dialog.querySelector('.form-modal-close').addEventListener('click', () => dialog.close());
        // Clic sur le fond assombri (en dehors de la boîte) : fermeture.
        dialog.addEventListener('click', (event) => { if (event.target === dialog) dialog.close(); });
        dialog.addEventListener('close', () => {
            if (bloc.dataset.modalCloseUrl) window.location.assign(bloc.dataset.modalCloseUrl);
            else bouton.focus({ preventScroll: true });
        });

        // Les liens vers l'ancre du bloc ouvrent la modale (celui de l'en-tête devient inutile).
        if (bloc.id) {
            document.querySelectorAll(`a[href="#${CSS.escape(bloc.id)}"]`).forEach((lien) => {
                if (!enLigne && header?.contains(lien)) { lien.remove(); return; }
                lien.addEventListener('click', (event) => { event.preventDefault(); ouvrir(); });
            });
        }

        if ((bloc.matches('details') && bloc.open) || bloc.hasAttribute('data-modal-open')) aOuvrir = dialog;
    });

    // Boutons secondaires d'abord, action principale à droite.
    if (boutonsEnTete.length && actionsEnTete()) {
        boutonsEnTete
            .sort((a, b) => a.classList.contains('page-button-primary') - b.classList.contains('page-button-primary'))
            .forEach((b) => actions.appendChild(b));
    }

    if (aOuvrir) aOuvrir.showModal();
})();
