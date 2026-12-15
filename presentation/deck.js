const stage = document.querySelector('#stage');
const deck = stage.closest('.deck');
const dialog = document.querySelector('#presentation-dialog');
const launch = document.querySelector('#open-presentation');
const slides = [...stage.querySelectorAll('.slide-copy')];
const topics = document.querySelector('#topics');
const indicator = document.querySelector('#nav-indicator');
const dotsWrap = document.querySelector('#deck-dots');
const prevBtn = document.querySelector('#prev-slide');
const nextBtn = document.querySelector('#next-slide');
const closeBtn = document.querySelector('#deck-close');
const counter = document.querySelector('#slide-counter');
const badgeText = document.querySelector('#badge-text');
const heroStart = document.querySelector('#hero-start');
const heroRestart = document.querySelector('#hero-restart');
const polaroids = [...stage.querySelectorAll('.polaroid')];

const total = slides.length;
let index = -1;
let wheelLock = false;

const topicButtons = slides.map((slide, target) => {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = slide.dataset.topic;
  button.addEventListener('click', () => showSlide(target));
  topics.insertBefore(button, indicator);
  return button;
});

const dotButtons = slides.map((slide, target) => {
  const dot = document.createElement('button');
  dot.type = 'button';
  dot.setAttribute('role', 'tab');
  dot.setAttribute('aria-label', `ไปที่สไลด์ ${target + 1}: ${slide.dataset.topic}`);
  dot.addEventListener('click', () => showSlide(target));
  dotsWrap.append(dot);
  return dot;
});

function updateIndicator() {
  const active = topicButtons[index];
  if (!active || !indicator) return;
  indicator.style.width = `${active.offsetWidth}px`;
  indicator.style.transform = `translateX(${active.offsetLeft}px)`;
  if (topics && topics.scrollWidth > topics.clientWidth) {
    active.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
  }
}

function clearSpotlight() {
  polaroids.forEach((card) => card.classList.remove('is-spotlight'));
}

function showSlide(target) {
  if (target === index || target < 0 || target >= total) return;
  const direction = target < index ? 'backward' : 'forward';
  stage.dataset.direction = direction;
  stage.dataset.slide = String(target);
  clearSpotlight();

  index = target;

  slides.forEach((slide, i) => {
    const state = i < index ? 'past' : i > index ? 'future' : 'active';
    slide.dataset.state = state;
    slide.setAttribute('aria-hidden', state === 'active' ? 'false' : 'true');
  });

  topicButtons.forEach((btn, i) => {
    if (i === index) btn.setAttribute('aria-current', 'step');
    else btn.removeAttribute('aria-current');
  });

  dotButtons.forEach((dot, i) => {
    dot.setAttribute('aria-selected', i === index ? 'true' : 'false');
  });

  if (prevBtn) prevBtn.disabled = index === 0;
  if (nextBtn) nextBtn.disabled = index === total - 1;
  if (counter) {
    counter.textContent = `${String(index + 1).padStart(2, '0')} / ${String(total).padStart(2, '0')}`;
  }
  if (badgeText && slides[index].dataset.badge) {
    badgeText.textContent = slides[index].dataset.badge;
  }

  requestAnimationFrame(updateIndicator);
}

deck.classList.add('deck-active');
showSlide(0);

window.addEventListener('resize', () => requestAnimationFrame(updateIndicator));
if (document.fonts && document.fonts.ready) {
  document.fonts.ready.then(() => requestAnimationFrame(updateIndicator));
}

if (prevBtn) prevBtn.addEventListener('click', () => showSlide(index - 1));
if (nextBtn) nextBtn.addEventListener('click', () => showSlide(index + 1));
if (heroStart) heroStart.addEventListener('click', () => showSlide(1));
if (heroRestart) heroRestart.addEventListener('click', () => showSlide(0));

if (closeBtn) {
  closeBtn.addEventListener('click', () => {
    if (dialog && dialog.open) dialog.close();
    else location.assign('/');
  });
}

polaroids.forEach((card) => {
  card.addEventListener('click', () => {
    const wasActive = card.classList.contains('is-spotlight');
    clearSpotlight();
    if (!wasActive) card.classList.add('is-spotlight');
  });
});

// Subtle mouse parallax for foreground/background depth
const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
let rafId = 0;
let targetMx = 0;
let targetMy = 0;

stage.addEventListener('pointermove', (event) => {
  if (reduceMotion.matches || event.pointerType !== 'mouse') return;
  const rect = stage.getBoundingClientRect();
  targetMx = ((event.clientX - rect.left) / rect.width - 0.5) * 2;
  targetMy = ((event.clientY - rect.top) / rect.height - 0.5) * 2;
  if (!rafId) {
    rafId = requestAnimationFrame(() => {
      stage.style.setProperty('--mx', targetMx.toFixed(3));
      stage.style.setProperty('--my', targetMy.toFixed(3));
      rafId = 0;
    });
  }
});

// Keyboard navigation
document.addEventListener('keydown', (event) => {
  if (dialog && !dialog.open) return;
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (event.key === 'Escape') {
    if (dialog) dialog.close();
    else location.assign('/');
    return;
  }
  const destinations = {
    ArrowLeft: index - 1,
    ArrowUp: index - 1,
    PageUp: index - 1,
    ArrowRight: index + 1,
    ArrowDown: index + 1,
    PageDown: index + 1,
    Home: 0,
    End: total - 1,
  };
  if (event.key === ' ' && !event.target.closest('button')) {
    event.preventDefault();
    showSlide(index + 1);
    return;
  }
  if (!Object.hasOwn(destinations, event.key)) return;
  event.preventDefault();
  showSlide(destinations[event.key]);
});

// Debounced wheel navigation
stage.addEventListener('wheel', (event) => {
  if (dialog && !dialog.open) return;
  const delta = Math.abs(event.deltaX) > Math.abs(event.deltaY) ? event.deltaX : event.deltaY;
  if (Math.abs(delta) < 28 || wheelLock) return;
  wheelLock = true;
  showSlide(delta > 0 ? index + 1 : index - 1);
  setTimeout(() => { wheelLock = false; }, 750);
}, { passive: true });

// Touch swipe navigation
let touchStartX = 0;
let touchStartY = 0;
stage.addEventListener('touchstart', (event) => {
  touchStartX = event.touches[0].clientX;
  touchStartY = event.touches[0].clientY;
}, { passive: true });

stage.addEventListener('touchend', (event) => {
  const dx = event.changedTouches[0].clientX - touchStartX;
  const dy = event.changedTouches[0].clientY - touchStartY;
  if (Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy)) {
    showSlide(dx < 0 ? index + 1 : index - 1);
  }
}, { passive: true });

// Fullscreen modal integration from index.html
if (dialog && typeof dialog.showModal === 'function' && launch) {
  launch.addEventListener('click', (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    showSlide(0);
    dialog.showModal();
    stage.focus();
    requestAnimationFrame(updateIndicator);
    if (document.fullscreenEnabled && deck.requestFullscreen) {
      deck.requestFullscreen().catch(() => {});
    }
  });

  document.addEventListener('fullscreenchange', () => {
    if (dialog.open && !document.fullscreenElement) dialog.close();
  });

  dialog.addEventListener('close', () => {
    if (document.fullscreenElement === deck) document.exitFullscreen().catch(() => {});
    launch.focus({ preventScroll: true });
  });
}
