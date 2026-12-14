export function initBillingIntervalToggle() {
    const toggle = document.getElementById('plan-interval-toggle');
    if (!toggle) return;

    const buttons = Array.from(toggle.querySelectorAll('[data-interval-option]'));
    const cards = Array.from(document.querySelectorAll('.plan-tier-card, [data-plan-tier]'));
    if (!buttons.length || !cards.length) return;

    function selectInterval(interval) {
        buttons.forEach((btn) => {
            const active = btn.dataset.intervalOption === interval;
            btn.classList.toggle('is-active', active);
            btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        });
        cards.forEach((card) => {
            const prices = Array.from(card.querySelectorAll('[data-billing-interval]'));
            const hasMatch = prices.some((price) => price.dataset.billingInterval === interval);
            prices.forEach((price) => {
                price.hidden = hasMatch && price.dataset.billingInterval !== interval;
            });
        });
    }

    buttons.forEach((btn) => {
        btn.addEventListener('click', () => {
            selectInterval(btn.dataset.intervalOption);
        });
    });

    const initial = toggle.dataset.defaultInterval || buttons[0].dataset.intervalOption;
    selectInterval(initial);
}

function initOrganizerChoices() {
    const choices = document.querySelectorAll('.pricing-organizer-choice');
    if (!choices.length) return;

    function closeOutside(event) {
        for (const choice of choices) {
            if (choice.open && !choice.contains(event.target)) {
                choice.open = false;
            }
        }
    }

    document.addEventListener('click', closeOutside);
    document.addEventListener('focusin', closeOutside);
    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        const choice = document.querySelector('.pricing-organizer-choice[open]');
        if (!choice) return;
        choice.open = false;
        choice.querySelector('summary').focus();
    });
}

initBillingIntervalToggle();
initOrganizerChoices();
