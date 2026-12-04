// Delete-tournament forms (Manage Tournaments list and the tournament page).
// The confirm names the tournament and what is deleted with it. A running
// tournament also needs its name typed; the server checks that name too.
(function () {
    'use strict';

    function deleteMessage(d) {
        return 'Delete "' + d.name + '"? This permanently deletes its ' + d.matches +
            ' matches and its ' + d.teams + ' registered teams, disables API tokens scoped to it and ' +
            'disconnects its TVs. This cannot be undone.';
    }

    function onSubmit(e) {
        const form = e.currentTarget;
        const d = form.dataset;
        const what = deleteMessage(d);
        if (d.live) {
            const typed = window.prompt(what + '\n\nThis tournament is RUNNING. Type its name to delete it:');
            if (typed === null || typed.trim() !== d.name.trim()) {
                if (typed !== null) window.alert('The name did not match. Nothing was deleted.');
                e.preventDefault();
                return;
            }
            const field = form.querySelector('input[name="confirm_name"]');
            if (field) field.value = typed.trim();
        } else if (!window.confirm(what)) {
            e.preventDefault();
        }
    }

    function init() {
        document.querySelectorAll('form.js-delete-tournament').forEach(function (form) {
            form.addEventListener('submit', onSubmit);
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
