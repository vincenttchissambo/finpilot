/* Comportements partagés : impression et confirmation de soumission.
 * Remplace les gestionnaires en ligne, interdits par la CSP. */
(() => {
    "use strict";

    document.querySelectorAll("[data-imprimer]").forEach((element) => {
        element.addEventListener("click", () => window.print());
    });

    document.querySelectorAll("form[data-confirmer]").forEach((form) => {
        form.addEventListener("submit", (event) => {
            if (!window.confirm(form.dataset.confirmer)) {
                event.preventDefault();
            }
        });
    });
})();
