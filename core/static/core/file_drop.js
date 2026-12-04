/* Transforme chaque champ fichier en zone de dépôt : glisser-déposer ou clic pour parcourir. */
(() => {
    const ICON_UPLOAD = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12"/></svg>';
    const ICON_FILE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 14l2 2 4-4"/></svg>';

    // « .csv,text/csv » -> « CSV » ; « .pdf,.jpg,.jpeg,.png,… » -> « PDF, JPG, PNG »
    const formats = (accept) => [...new Set((accept || '').split(',')
        .map((type) => type.trim())
        .filter((type) => type.startsWith('.'))
        .map((type) => type.slice(1).toUpperCase().replace('JPEG', 'JPG')))].join(', ');

    const taille = (octets) => (octets < 1024 * 1024
        ? `${Math.max(1, Math.round(octets / 1024))} Ko`
        : `${(octets / (1024 * 1024)).toFixed(1).replace('.', ',')} Mo`);

    document.querySelectorAll('.content input[type="file"]').forEach((input) => {
        if (input.closest('.file-drop')) return;

        const zone = document.createElement('div');
        zone.className = 'file-drop';
        input.parentNode.insertBefore(zone, input);

        const visuel = document.createElement('div');
        visuel.className = 'file-drop-body';
        visuel.setAttribute('aria-hidden', 'true');
        const accepte = formats(input.accept);
        zone.append(input, visuel);

        const afficher = () => {
            const fichier = input.files && input.files[0];
            zone.classList.toggle('has-file', Boolean(fichier));
            if (fichier) {
                visuel.innerHTML = `<span class="file-drop-icon">${ICON_FILE}</span>`
                    + '<span class="file-drop-text"><strong></strong><small></small></span>'
                    + '<span class="file-drop-change">Changer</span>';
                visuel.querySelector('strong').textContent = fichier.name;
                visuel.querySelector('small').textContent = taille(fichier.size);
            } else {
                visuel.innerHTML = `<span class="file-drop-icon">${ICON_UPLOAD}</span>`
                    + '<span class="file-drop-text"><strong>Glissez votre fichier ici ou <u>parcourez</u></strong>'
                    + `<small>${accepte ? `Formats acceptés : ${accepte}` : 'Un seul fichier'}</small></span>`;
            }
        };

        input.addEventListener('change', afficher);
        ['dragenter', 'dragover'].forEach((type) => input.addEventListener(type, () => zone.classList.add('is-dragging')));
        ['dragleave', 'drop'].forEach((type) => input.addEventListener(type, () => zone.classList.remove('is-dragging')));
        input.form?.addEventListener('reset', () => setTimeout(afficher));
        afficher();
    });
})();
