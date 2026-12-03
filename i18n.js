(() => {
  'use strict';
  const root = document.documentElement;
  const key = 'igoracks.site.language';
  const buttons = [...document.querySelectorAll('[data-site-lang]')];
  const nodes = [...document.querySelectorAll('[data-i18n-ru],[data-i18n-en]')].map(el => ({
    el, en: el.dataset.i18nEn ?? el.innerHTML, ru: el.dataset.i18nRu ?? el.innerHTML
  }));
  const attrs = [...document.querySelectorAll('[data-aria-ru],[data-aria-en]')].map(el => ({
    el, en: el.dataset.ariaEn ?? el.getAttribute('aria-label'), ru: el.dataset.ariaRu ?? el.getAttribute('aria-label')
  }));
  const enBio = document.getElementById('bio-en');
  const ruBio = document.getElementById('bio-ru');
  const title = document.querySelector('title[data-title-ru]');
  const titleEn = document.title;
  let lang = 'en';
  const valid = x => x === 'ru' || x === 'en';
  function read() { try { return localStorage.getItem(key); } catch (_) { return null; } }
  function save(value) { try { localStorage.setItem(key, value); } catch (_) {} }
  function hashTarget() {
    try { return document.getElementById(decodeURIComponent(location.hash.slice(1))); } catch (_) { return null; }
  }
  function hashLanguage() {
    const target = hashTarget();
    return target && (target.closest('#bio-ru') ? 'ru' : target.closest('#bio-en') ? 'en' : null);
  }
  function setLanguage(value, persist = true) {
    if (!valid(value)) return;
    lang = value;
    root.lang = value;
    if (title) document.title = value === 'ru' ? title.dataset.titleRu : titleEn;
    nodes.forEach(({el,en,ru}) => { const content = value === 'ru' ? ru : en; if (el.innerHTML !== content) el.innerHTML = content; });
    attrs.forEach(({el,en,ru}) => el.setAttribute('aria-label', value === 'ru' ? ru : en));
    if (enBio && ruBio) { enBio.hidden = value !== 'en'; ruBio.hidden = value !== 'ru'; }
    buttons.forEach(btn => btn.setAttribute('aria-pressed', String(btn.dataset.siteLang === value)));
    if (persist) save(value);
  }
  buttons.forEach(btn => btn.addEventListener('click', () => {
    const value = btn.dataset.siteLang;
    const target = hashTarget();
    const sectionLang = hashLanguage();
    if (target && sectionLang && sectionLang !== value) {
      const translated = value === 'ru' ? target.id + '-ru' : target.id.replace(/-ru$/, '');
      if (document.getElementById(translated)) {
        history.replaceState(null, '', '#' + translated);
      }
    }
    setLanguage(value);
  }));
  window.addEventListener('hashchange', () => {
    const requested = hashLanguage();
    if (requested && requested !== lang) { setLanguage(requested); hashTarget()?.scrollIntoView(); }
  });
  window.addEventListener('storage', event => { if (event.key === key && valid(event.newValue)) setLanguage(event.newValue, false); });
  const preferred = hashLanguage() || read() || 'en';
  setLanguage(valid(preferred) ? preferred : 'en', false);
  if (hashLanguage()) requestAnimationFrame(() => hashTarget()?.scrollIntoView());
})();