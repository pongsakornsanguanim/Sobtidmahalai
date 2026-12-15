if ('IntersectionObserver' in window && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) {
        entry.target.classList.remove('reveal-pending');
        entry.target.classList.add('reveal-visible');
        observer.unobserve(entry.target);
      }
    }
  }, { rootMargin: '0px 0px -24px 0px' });

  for (const section of document.querySelectorAll('[data-reveal]')) {
    if (section.getBoundingClientRect().top >= window.innerHeight) {
      section.classList.add('reveal-pending');
      observer.observe(section);
    }
  }
}

const mathToggleAll = document.querySelector('#math-toggle-all');
const mathCards = [...document.querySelectorAll('#math .math-card')];
if (mathToggleAll && mathCards.length) {
  const syncToggleLabel = () => {
    const allOpen = mathCards.every((card) => card.open);
    mathToggleAll.textContent = allOpen ? 'ปิดทั้งหมด' : 'เปิดทั้งหมด';
    mathToggleAll.setAttribute('aria-expanded', String(allOpen));
  };

  mathToggleAll.addEventListener('click', () => {
    const shouldOpen = !mathCards.every((card) => card.open);
    for (const card of mathCards) {
      card.open = shouldOpen;
    }
    syncToggleLabel();
  });

  for (const card of mathCards) {
    card.addEventListener('toggle', syncToggleLabel);
  }
}
