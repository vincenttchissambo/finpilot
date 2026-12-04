/* Ajoute un bouton « œil » à chaque champ mot de passe pour afficher / masquer la saisie. */
(() => {
    const EYE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
    const EYE_OFF = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10.6 5.1A10.4 10.4 0 0 1 12 5c6.4 0 10 7 10 7a17.6 17.6 0 0 1-2.9 3.9M6.6 6.6C3.7 8.4 2 12 2 12s3.6 7 10 7a9.7 9.7 0 0 0 5.4-1.6"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2M3 3l18 18"/></svg>';

    const style = document.createElement('style');
    style.textContent = `
        .password-field { position: relative; display: block; }
        .password-field > input { width: 100%; padding-right: 46px !important; }
        .password-toggle { position: absolute; top: 50%; right: 6px; display: grid; width: 34px !important; height: 34px; min-height: 0 !important; margin: 0 !important; padding: 0 !important; place-items: center; border: 0 !important; border-radius: 8px; background: transparent !important; color: #6f8096; cursor: pointer; transform: translateY(-50%); box-shadow: none !important; }
        .password-toggle:hover { background: #eef3f8 !important; color: #163858; }
        .password-toggle:focus-visible { outline: 2px solid #3575a2; outline-offset: 1px; }
        .password-toggle svg { width: 19px; height: 19px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
    `;
    document.head.appendChild(style);

    document.querySelectorAll('input[type="password"]').forEach((input) => {
        if (input.closest('.password-field')) return;

        // L'enveloppe reprend les marges du champ pour que l'œil reste centré verticalement.
        const wrapper = document.createElement('span');
        wrapper.className = 'password-field';
        wrapper.style.margin = getComputedStyle(input).margin;
        input.parentNode.insertBefore(wrapper, input);
        wrapper.appendChild(input);
        input.style.margin = '0';

        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'password-toggle';
        button.setAttribute('aria-label', 'Afficher le mot de passe');
        button.setAttribute('aria-pressed', 'false');
        if (input.id) button.setAttribute('aria-controls', input.id);
        button.innerHTML = EYE;
        wrapper.appendChild(button);

        button.addEventListener('click', () => {
            const visible = input.type === 'password';
            input.type = visible ? 'text' : 'password';
            button.innerHTML = visible ? EYE_OFF : EYE;
            button.setAttribute('aria-label', visible ? 'Masquer le mot de passe' : 'Afficher le mot de passe');
            button.setAttribute('aria-pressed', String(visible));
            input.focus();
        });

        // Par sécurité, on remasque le mot de passe avant l'envoi du formulaire.
        input.form?.addEventListener('submit', () => { input.type = 'password'; });
    });
})();
