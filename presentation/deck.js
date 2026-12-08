const stage = document.querySelector('#stage');
const deck = stage.closest('.deck');
const dialog = document.querySelector('#presentation-dialog');
const launch = document.querySelector('#open-presentation');
const slides = [...stage.querySelectorAll('.slide')];
const topics = document.querySelector('#topics');
const topicButtons = slides.map((slide, target) => {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = slide.dataset.topic;
  button.addEventListener('click', () => showSlide(target));
  topics.append(button);
  return button;
});
let index = -1;

function showSlide(target) {
  if (target === index || target < 0 || target >= slides.length) return;
  stage.dataset.direction = target < index ? 'backward' : 'forward';
  if (index >= 0) {
    slides[index].hidden = true;
    topicButtons[index].removeAttribute('aria-current');
  }
  index = target;
  slides[index].hidden = false;
  topicButtons[index].setAttribute('aria-current', 'step');
  document.querySelector('.deck-slides').scrollTop = 0;
}

deck.classList.add('deck-active');
slides.forEach((slide) => { slide.hidden = true; });
showSlide(0);
topics.hidden = false;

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
    ArrowRight: index + 1,
    PageUp: index - 1,
    PageDown: index + 1,
    Home: 0,
    End: slides.length - 1,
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

if (dialog && typeof dialog.showModal === 'function') {
  launch.addEventListener('click', (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    showSlide(0);
    dialog.showModal();
    stage.focus();
    if (document.fullscreenEnabled && deck.requestFullscreen) {
      deck.requestFullscreen().catch(() => {
        // Keep the viewport-sized dialog open if the browser denies fullscreen.
      });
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
