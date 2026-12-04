/* Sur mobile, chaque ligne de tableau devient une carte : on étiquette chaque cellule avec son en-tête. */
(() => {
    document.querySelectorAll('.content table').forEach((table) => {
        const entetes = [...table.querySelectorAll('thead th')].map((th) => th.textContent.trim());
        if (!entetes.length) return;
        table.classList.add('is-stackable');
        table.querySelectorAll('tbody tr').forEach((ligne) => {
            [...ligne.children].forEach((cellule, index) => {
                if (entetes[index] && !cellule.hasAttribute('data-label')) cellule.setAttribute('data-label', entetes[index]);
            });
        });
    });
})();
