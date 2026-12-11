export function initBillingIntervalToggle() {
    const toggle = document.getElementById('plan-interval-toggle');
    if (!toggle) return;

    const buttons = Array.from(toggle.querySelectorAll('[data-interval-option]'));
    const cards = Array.from(document.querySelectorAll('.plan-tier-card'));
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

initBillingIntervalToggle();

function initQuantityDisplay() {
    const select = document.getElementById('plan-quantity-display');
    const grid = document.getElementById('plan-tier-grid');
    const options = document.querySelector('[data-quantity-options]');
    if (!select || !grid || !options) return;

    const applyDisplay = () => {
        grid.dataset.quantityDisplay = select.value;
    };
    select.addEventListener('change', applyDisplay);
    applyDisplay();
    options.hidden = false;
}

initQuantityDisplay();
