/* ANEM Rabat — Preloader (2,5s 1ère visite puis rapide) + Navigation fluide sans rechargement */
(() => {
  'use strict';

  const CACHE_FRESH_MS = 60_000;   // 60s : servi en 0 ms sans requête réseau
  const CACHE_STALE_MS = 300_000;  // 5 min : servi en 0 ms + rafraîchissement silencieux (SWR)
  const pageCache = new Map();
  let navAbortController = null;
  let activeViewTransition = null;

  // =========================================================================
  // 1. Splash Preloader ANEM Rabat (2,5s au 1er chargement, rapide ensuite)
  // =========================================================================
  const preloader = document.getElementById('anem-preloader');
  if (preloader) {
    const targetDuration = Number(preloader.dataset.duration || 2500);
    const elapsed = typeof performance !== 'undefined' ? performance.now() : 0;
    const remaining = Math.max(80, Math.round(targetDuration - elapsed));

    window.setTimeout(() => {
      preloader.classList.add('is-leaving');
      window.setTimeout(() => preloader.remove(), 420);
    }, remaining);
  }

  // =========================================================================
  // 2. Micro-barre de progression (navigation interne instantanée)
  // =========================================================================
  const topProgress = document.getElementById('anem-top-progress');
  let progressDelayTimer = null;

  const startTopBar = () => {
    if (!topProgress) return;
    window.clearTimeout(progressDelayTimer);
    progressDelayTimer = window.setTimeout(() => {
      topProgress.classList.remove('is-done');
      topProgress.classList.add('is-loading');
    }, 25);
  };

  const finishTopBar = () => {
    if (!topProgress) return;
    window.clearTimeout(progressDelayTimer);
    if (topProgress.classList.contains('is-loading')) {
      topProgress.classList.remove('is-loading');
      topProgress.classList.add('is-done');
      window.setTimeout(() => topProgress.classList.remove('is-done'), 240);
    }
  };

  // =========================================================================
  // 2bis. Gestion intelligente du réseau (hors-ligne, 4G lente, reconnexion)
  // =========================================================================
  const netBanner = document.getElementById('anem-net-banner');
  const netBannerText = document.getElementById('anem-net-text');
  const getNetInfo = () => navigator.connection || navigator.mozConnection || navigator.webkitConnection || null;
  const isSaveDataOr2g = () => {
    const c = getNetInfo();
    return Boolean(c && (c.saveData || c.effectiveType === '2g' || c.effectiveType === 'slow-2g'));
  };

  const syncNetworkBanner = (announce = false) => {
    const offline = navigator.onLine === false;
    document.documentElement.classList.toggle('is-offline', offline);
    if (netBanner) {
      netBanner.hidden = !offline;
      netBanner.classList.remove('net-banner--slow');
      if (offline && netBannerText) {
        netBannerText.textContent = document.body?.dataset.spaScope === 'admin'
          ? 'Connexion perdue — reconnexion automatique dès que le réseau revient.'
          : 'Sans Internet — les pages déjà ouvertes et votre liste Carte de séjour restent accessibles.';
      }
    }
    if (announce && window.ANEM && typeof window.ANEM.toast === 'function') {
      if (offline) {
        window.ANEM.toast(
          'Connexion coupée. Les pages déjà ouvertes et votre liste de pièces restent accessibles.',
          'warning',
          { title: 'Sans Internet', forceImmediate: true },
        );
      } else {
        window.ANEM.toast('Connexion Internet rétablie ✓', 'success', { title: 'En ligne' });
      }
    }
  };

  const readSwCachedHtml = async (href) => {
    if (!('caches' in window)) return null;
    try {
      const match = await window.caches.match(href);
      if (!match || !match.ok) return null;
      const ct = (match.headers.get('content-type') || '').toLowerCase();
      if (!ct.includes('text/html')) return null;
      return await match.text();
    } catch {
      return null;
    }
  };

  const VISITED_PAGES_KEY = 'anem_visited_pages_v1';
  const DRAFT_PREFIX = 'anem_draft_v1:';
  const DRAFT_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
  const FRIENDLY_PAGE_TITLES = {
    '/': 'Accueil — ANEM Rabat',
    '/guide': 'Guide du nouvel arrivant',
    '/carte-sejour': 'Pièces Carte de Séjour',
    '/logement': 'Logement & Colocation',
    '/colis': 'Colis, Kilos & Valises',
    '/services': 'Services de la communauté',
    '/evenements': 'Événements & Agenda',
    '/galerie': 'Galerie Photos & Vidéos',
    '/bureau': 'Bureau Exécutif ANEM Rabat',
    '/contact': 'Contacts & Boîte à idées',
  };

  const readVisitedPages = () => {
    try {
      const parsed = JSON.parse(localStorage.getItem(VISITED_PAGES_KEY) || '[]');
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  };

  const recordVisitedPage = () => {
    const scope = document.body?.dataset.spaScope || '';
    if (scope === 'admin' || scope === 'finance') return;
    const p = window.location.pathname || '/';
    if (
      p === '/offline' ||
      p.startsWith('/admin') ||
      p.startsWith('/tresorerie') ||
      p.startsWith('/annonce/') ||
      p.startsWith('/api/')
    ) return;
    const h1 = (document.querySelector('main h1')?.textContent || '').replace(/\s+/g, ' ').trim();
    const fallback = (document.title || '').split('—')[0].trim();
    const title = FRIENDLY_PAGE_TITLES[p] || h1 || fallback || p;
    const list = readVisitedPages().filter((item) => item && item.path !== p);
    list.unshift({ path: p, title: title.slice(0, 80), ts: Date.now() });
    try {
      localStorage.setItem(VISITED_PAGES_KEY, JSON.stringify(list.slice(0, 20)));
    } catch {}
  };

  const getDraftStorageKey = (form) => {
    if (!(form instanceof HTMLFormElement)) return '';
    if (form.hasAttribute('data-no-draft')) return '';
    const method = (form.getAttribute('method') || 'GET').toUpperCase();
    const isPosterStudioForm = form.id === 'poster-form';
    if (method !== 'POST' && !isPosterStudioForm) return '';
    const rawAction = form.getAttribute('action') || window.location.pathname;
    let actionPath = window.location.pathname;
    try {
      actionPath = new URL(rawAction, window.location.origin).pathname;
    } catch {}
    // Jamais de brouillon sur login, mots de passe, trésorerie, déconnexion ou boutons de modération/suppression
    if (
      actionPath === '/admin/login' ||
      actionPath === '/admin/logout' ||
      actionPath.startsWith('/tresorerie') ||
      actionPath.startsWith('/admin/tresorerie-comptes') ||
      actionPath.includes('/password') ||
      /\/(delete|reject|approve|activate|toggle|extend|purge-expired|read)$/.test(actionPath)
    ) {
      return '';
    }
    const idTag = form.id ? `#${form.id}` : '';
    return `${DRAFT_PREFIX}${window.location.pathname}|${actionPath}${idTag}`;
  };

  const isDraftableField = (el) => {
    if (!el || el.disabled) return false;
    const tag = el.tagName;
    if (tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT') return false;
    const key = el.name || el.id;
    if (!key) return false;
    if (key === 'csrf_token' || key === 'website' || key === 'token' || key === 'remove_media_ids') return false;
    if (tag === 'INPUT') {
      const t = (el.type || 'text').toLowerCase();
      if (t === 'hidden' || t === 'password' || t === 'file' || t === 'submit' || t === 'button' || t === 'reset') {
        return false;
      }
    }
    return true;
  };

  const clearFormDraft = (form) => {
    const key = getDraftStorageKey(form);
    if (!key) return;
    try {
      localStorage.removeItem(key);
    } catch {}
    const banner = form.querySelector('.draft-banner');
    if (banner) banner.remove();
  };

  const countActiveDrafts = () => {
    let n = 0;
    try {
      for (let i = 0; i < localStorage.length; i += 1) {
        const k = localStorage.key(i);
        if (k && k.startsWith(DRAFT_PREFIX)) n += 1;
      }
    } catch {}
    return n;
  };

  window.addEventListener('offline', () => syncNetworkBanner(true));
  window.addEventListener('online', () => {
    syncNetworkBanner(true);
    if (document.querySelector('[data-offline-page]')) {
      window.setTimeout(() => window.location.reload(), 600);
      return;
    }
    if (document.body?.dataset.spaScope !== 'admin') {
      prefetchUrl(window.location.href, { force: true });
    }
  });
  syncNetworkBanner(false);

  // =========================================================================
  // 3. Tiroir mobile moderne (<dialog> + swipe natif) & délégation flash
  // =========================================================================
  const navToggle = document.getElementById('nav-toggle');
  const navDrawer = document.getElementById('mobile-nav-drawer');
  const drawerScroller = navDrawer ? navDrawer.querySelector('.nav-drawer-scroller') : null;
  const drawerSheet = navDrawer ? navDrawer.querySelector('.nav-drawer-sheet') : null;
  const drawerCloseBtn = document.getElementById('drawer-close');
  const drawerAiBtn = document.getElementById('drawer-ai-btn');
  let drawerHasBeenVisible = false;
  let drawerCloseFallbackTimer = null;

  const finalizeDrawerClose = () => {
    window.clearTimeout(drawerCloseFallbackTimer);
    drawerHasBeenVisible = false;
    if (navDrawer && navDrawer.open) navDrawer.close();
    if (navToggle) navToggle.setAttribute('aria-expanded', 'false');
  };

  const closeMobileMenu = ({ instant = false } = {}) => {
    if (!navDrawer || !navDrawer.open) return;
    if (instant || !drawerScroller) {
      finalizeDrawerClose();
      return;
    }
    const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduced) {
      finalizeDrawerClose();
      return;
    }
    drawerScroller.scrollTo({ left: 0, behavior: 'auto' });
    window.clearTimeout(drawerCloseFallbackTimer);
    drawerCloseFallbackTimer = window.setTimeout(finalizeDrawerClose, 420);
  };

  const openMobileMenu = async () => {
    if (!navDrawer || !drawerScroller || !drawerSheet) return;
    window.clearTimeout(drawerCloseFallbackTimer);
    drawerHasBeenVisible = false;
    if (!navDrawer.open) navDrawer.showModal();
    if (navToggle) navToggle.setAttribute('aria-expanded', 'true');

    // Démarre toujours sur le stop fermé (left: 0) puis glisse proprement vers la feuille à droite
    drawerScroller.scrollTo({ left: 0, behavior: 'instant' });
    await new Promise((r) => window.requestAnimationFrame(() => window.requestAnimationFrame(r)));
    if (!navDrawer.open) return;
    const maxScroll = Math.max(0, drawerScroller.scrollWidth - drawerScroller.clientWidth);
    drawerScroller.scrollTo({ left: maxScroll, behavior: 'auto' });
  };

  if (navToggle && navDrawer && drawerScroller && drawerSheet) {
    navToggle.addEventListener('click', () => {
      if (navDrawer.open) closeMobileMenu();
      else openMobileMenu();
    });

    if (drawerCloseBtn) {
      drawerCloseBtn.addEventListener('click', () => closeMobileMenu());
    }

    // Ferme au tap sur la zone assombrie hors de la feuille
    navDrawer.addEventListener('click', (e) => {
      if (!drawerSheet.contains(e.target)) closeMobileMenu();
    });

    // Touche Échap : ferme avec glissement doux
    navDrawer.addEventListener('cancel', (e) => {
      if (e.cancelable) {
        e.preventDefault();
        closeMobileMenu();
      }
    });

    // Détection native d'ouverture/fermeture (inclut le swipe tactile au doigt)
    if ('IntersectionObserver' in window) {
      const visibleThreshold = 1 / Math.max(320, window.innerWidth);
      const drawerObserver = new IntersectionObserver(
        (entries) => {
          const entry = entries[entries.length - 1];
          if (!entry || !navDrawer.open) return;
          if (entry.intersectionRatio >= visibleThreshold) {
            drawerHasBeenVisible = true;
          } else if (drawerHasBeenVisible) {
            finalizeDrawerClose();
          }
        },
        { root: navDrawer, threshold: [visibleThreshold, 1] },
      );
      drawerObserver.observe(drawerSheet);
    }

    // Repli JS pour le fondu du fond flouté sur les navigateurs sans scroll-driven animations
    if (!window.CSS || !CSS.supports('animation-timeline: scroll()')) {
      drawerScroller.addEventListener(
        'scroll',
        () => {
          const max = Math.max(1, drawerScroller.scrollWidth - drawerScroller.clientWidth);
          const ratio = Math.min(1, Math.max(0, drawerScroller.scrollLeft / max));
          navDrawer.style.setProperty('--drawer-backdrop', ratio.toFixed(3));
        },
        { passive: true },
      );
    }

    // Fermeture immédiate quand un lien du tiroir est cliqué
    navDrawer.querySelectorAll('a[href]').forEach((a) => {
      a.addEventListener('click', () => closeMobileMenu({ instant: true }));
    });
  }

  // =========================================================================
  // 3bis. Notifications Toast modernes (Top Layer), Confirmation & Upload XHR
  // =========================================================================
  const toastRegion = document.getElementById('toast-region');
  const liveRegion = document.getElementById('anem-live-region');
  const supportsPopover = typeof HTMLElement !== 'undefined' && Object.hasOwn(HTMLElement.prototype, 'popover');
  const pendingToasts = [];
  let toastPriorFocus = null;

  if (toastRegion) {
    document.documentElement.classList.add('js-toasts-ready');
  }

  const TOAST_META = {
    success: {
      title: 'Enregistré',
      duration: 4600,
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"/></svg>',
    },
    error: {
      title: 'Erreur',
      duration: 6800,
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" d="M7 7l10 10M17 7L7 17"/></svg>',
    },
    warning: {
      title: 'Attention',
      duration: 6000,
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" d="M12 9v4m0 4h.01M10.3 3.8 2.6 17a2 2 0 0 0 1.7 3h15.4a2 2 0 0 0 1.7-3L13.7 3.8a2 2 0 0 0-3.4 0Z"/></svg>',
    },
    info: {
      title: 'Information',
      duration: 4200,
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M12 11v5m0-8h.01"/></svg>',
    },
  };

  const inferToastTitle = (cat, msg) => {
    if (cat === 'success') {
      if (/bienvenue/i.test(msg)) return 'Connexion réussie';
      if (/publi|en ligne/i.test(msg)) return 'Publié';
      if (/ajout/i.test(msg)) return 'Ajouté';
      if (/copi/i.test(msg)) return 'Copié';
      if (/télécharg/i.test(msg)) return 'Téléchargé';
      if (/confirm/i.test(msg)) return 'Confirmé';
      if (/retir|supprim/i.test(msg)) return 'Effectué';
      return 'Enregistré';
    }
    return TOAST_META[cat].title;
  };

  const announceAccessible = (text) => {
    if (!text) return;
    if (typeof document.ariaNotify === 'function') {
      try {
        document.ariaNotify(text);
        return;
      } catch {}
    }
    if (liveRegion) {
      liveRegion.textContent = '';
      window.requestAnimationFrame(() => {
        liveRegion.textContent = text;
      });
    }
  };

  const openToastLayer = () => {
    if (!toastRegion) return;
    if (supportsPopover) {
      try {
        if (!toastRegion.matches(':popover-open')) toastRegion.showPopover();
      } catch {
        toastRegion.classList.add('is-open');
      }
    } else {
      toastRegion.classList.add('is-open');
    }
  };

  const closeToastLayerIfEmpty = () => {
    if (!toastRegion || toastRegion.children.length > 0) return;
    if (supportsPopover) {
      try {
        if (toastRegion.matches(':popover-open')) toastRegion.hidePopover();
      } catch {}
    }
    toastRegion.classList.remove('is-open');
  };

  const dismissToastCard = (card, { restoreFocus = false, immediate = false } = {}) => {
    if (!card || card.dataset.closing === '1') return;
    card.dataset.closing = '1';
    const hadFocus = card.contains(document.activeElement);
    const nextToast = card.nextElementSibling || card.previousElementSibling;
    if (card._timerId) {
      window.clearTimeout(card._timerId);
      card._timerId = null;
    }

    const finalize = () => {
      card.remove();
      closeToastLayerIfEmpty();
      if (restoreFocus && hadFocus) {
        const nextBtn = nextToast && nextToast.querySelector('.toast-close');
        if (nextBtn) {
          nextBtn.focus({ preventScroll: true });
        } else if (toastPriorFocus && toastPriorFocus.isConnected) {
          try { toastPriorFocus.focus({ preventScroll: true }); } catch {}
        }
      }
    };

    card.classList.add('is-leaving');
    const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (immediate || reduced) {
      finalize();
    } else {
      window.setTimeout(finalize, 220);
    }
  };

  const showToast = (message, category = 'info', { title = '', duration = 0, forceImmediate = false } = {}) => {
    const cleanMsg = String(message || '').trim();
    if (!cleanMsg || !toastRegion) return;

    const cat = TOAST_META[category] ? category : 'info';
    // Ne pas afficher derrière une modale bloquante ouverte : met en file jusqu'à sa fermeture
    const openDialog = document.querySelector('dialog[open]');
    if (openDialog && !forceImmediate) {
      pendingToasts.push({ message: cleanMsg, category: cat, opts: { title, duration } });
      if (openDialog.dataset.toastFlushBound !== '1') {
        openDialog.dataset.toastFlushBound = '1';
        openDialog.addEventListener('close', () => {
          window.setTimeout(flushPendingToasts, 120);
        });
      }
      return;
    }

    const meta = TOAST_META[cat];
    const ttl = Math.max(2200, Number(duration || meta.duration));

    // Limite à 3 toasts visibles maximum pour ne jamais encombrer l'écran
    const activeCards = Array.from(toastRegion.querySelectorAll('.toast-card:not([data-closing="1"])'));
    while (activeCards.length >= 3) {
      dismissToastCard(activeCards.shift(), { immediate: true });
    }

    if (document.activeElement && !toastRegion.contains(document.activeElement)) {
      toastPriorFocus = document.activeElement;
    }

    const card = document.createElement('div');
    card.className = `toast-card toast-card--${cat}`;
    card.setAttribute('role', cat === 'error' ? 'alert' : 'status');
    card.style.setProperty('--toast-duration', `${ttl}ms`);

    const ico = document.createElement('span');
    ico.className = 'toast-ico';
    ico.innerHTML = meta.svg;

    const body = document.createElement('div');
    body.className = 'toast-body';

    const titleEl = document.createElement('strong');
    titleEl.className = 'toast-title';
    titleEl.textContent = title || inferToastTitle(cat, cleanMsg);

    const msgEl = document.createElement('p');
    msgEl.className = 'toast-msg';
    msgEl.textContent = cleanMsg;
    body.append(titleEl, msgEl);

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'toast-close';
    closeBtn.setAttribute('aria-label', 'Fermer cette notification');
    closeBtn.innerHTML = '&times;';
    closeBtn.addEventListener('click', () => dismissToastCard(card, { restoreFocus: true }));

    const timerBar = document.createElement('span');
    timerBar.className = 'toast-timer';
    timerBar.setAttribute('aria-hidden', 'true');

    card.append(ico, body, closeBtn, timerBar);
    toastRegion.appendChild(card);
    openToastLayer();
    announceAccessible(cleanMsg);

    // Pause automatique du minuteur au survol ou au focus clavier
    let remaining = ttl;
    let startedAt = Date.now();
    const startTimer = () => {
      if (card.dataset.closing === '1') return;
      startedAt = Date.now();
      window.clearTimeout(card._timerId);
      card._timerId = window.setTimeout(() => dismissToastCard(card), remaining);
    };
    const pauseTimer = () => {
      if (!card._timerId) return;
      window.clearTimeout(card._timerId);
      card._timerId = null;
      remaining = Math.max(900, remaining - (Date.now() - startedAt));
    };

    card.addEventListener('mouseenter', pauseTimer);
    card.addEventListener('focusin', pauseTimer);
    card.addEventListener('mouseleave', () => {
      if (!card.contains(document.activeElement)) startTimer();
    });
    card.addEventListener('focusout', () => {
      window.setTimeout(() => {
        if (!card.matches(':hover') && !card.contains(document.activeElement)) startTimer();
      }, 20);
    });

    // Glisser vers la droite pour fermer sur tactile
    let swipeX = 0;
    card.addEventListener('touchstart', (ev) => {
      if (ev.touches.length === 1) swipeX = ev.touches[0].clientX;
    }, { passive: true });
    card.addEventListener('touchend', (ev) => {
      if (ev.changedTouches.length === 1 && ev.changedTouches[0].clientX - swipeX > 65) {
        dismissToastCard(card);
      }
    }, { passive: true });

    startTimer();
  };

  function flushPendingToasts() {
    if (document.querySelector('dialog[open]')) return;
    while (pendingToasts.length) {
      const next = pendingToasts.shift();
      showToast(next.message, next.category, next.opts);
    }
  }

  const extractFlashesFromRoot = (root = document) => {
    const container = root === document ? document.getElementById('flash-container') : root.querySelector('#flash-container');
    if (!container) return [];
    const items = [];
    container.querySelectorAll('.flash').forEach((el) => {
      const span = el.querySelector('span');
      const message = (span ? span.textContent : el.textContent || '').trim();
      let category = 'info';
      if (el.classList.contains('flash--success')) category = 'success';
      else if (el.classList.contains('flash--error')) category = 'error';
      else if (el.classList.contains('flash--warning')) category = 'warning';
      if (message) items.push({ message, category });
    });
    return items;
  };

  const consumeFlashes = (root = document, { skipFirstSuccess = false } = {}) => {
    if (!toastRegion) return;
    const container = root === document ? document.getElementById('flash-container') : root.querySelector('#flash-container');
    if (!container) return;
    const items = extractFlashesFromRoot(root);
    container.querySelectorAll('.flash-stack').forEach((st) => st.remove());
    let skipped = false;
    items.forEach(({ message, category }) => {
      if (skipFirstSuccess && !skipped && category === 'success') {
        skipped = true;
        return;
      }
      showToast(message, category);
    });
  };

  // Fallback si un flash statique reste cliqué
  document.addEventListener('click', (e) => {
    const closeBtn = e.target.closest('.flash-close');
    if (closeBtn) {
      const box = closeBtn.closest('.flash');
      if (box) box.remove();
    }
  });

  // Modale de confirmation moderne (remplace window.confirm)
  const confirmDialog = document.getElementById('anem-confirm-dialog');
  const confirmTitleEl = document.getElementById('anem-confirm-title');
  const confirmMsgEl = document.getElementById('anem-confirm-message');
  const confirmCancelBtn = document.getElementById('anem-confirm-cancel');
  const confirmOkBtn = document.getElementById('anem-confirm-ok');

  const askConfirm = (message) => {
    const cleanMsg = String(message || 'Confirmer cette action ?').trim();
    if (!confirmDialog || typeof confirmDialog.showModal !== 'function') {
      return Promise.resolve(window.confirm(cleanMsg));
    }
    return new Promise((resolve) => {
      let settled = false;
      const done = (value) => {
        if (settled) return;
        settled = true;
        if (confirmDialog.open) confirmDialog.close();
        resolve(value);
      };

      const isDelete = /supprim|retir/i.test(cleanMsg);
      if (confirmTitleEl) {
        confirmTitleEl.textContent = isDelete ? 'Confirmer la suppression' : 'Confirmer cette action';
      }
      if (confirmMsgEl) confirmMsgEl.textContent = cleanMsg;
      if (confirmOkBtn) {
        confirmOkBtn.textContent = /supprim/i.test(cleanMsg) ? 'Supprimer' : (/retir/i.test(cleanMsg) ? 'Retirer' : 'Confirmer');
        confirmOkBtn.className = isDelete ? 'btn btn-danger btn-sm' : 'btn btn-primary btn-sm';
      }

      const onOk = () => done(true);
      const onCancel = () => done(false);
      const onBackdrop = (ev) => {
        if (ev.target === confirmDialog) done(false);
      };
      const onClose = () => {
        confirmOkBtn?.removeEventListener('click', onOk);
        confirmCancelBtn?.removeEventListener('click', onCancel);
        confirmDialog.removeEventListener('click', onBackdrop);
        done(false);
      };

      confirmOkBtn?.addEventListener('click', onOk, { once: true });
      confirmCancelBtn?.addEventListener('click', onCancel, { once: true });
      confirmDialog.addEventListener('click', onBackdrop);
      confirmDialog.addEventListener('close', onClose, { once: true });
      confirmDialog.showModal();
      confirmCancelBtn?.focus();
    });
  };

  // Modale de progression réelle d'upload photo/vidéo (XHR upload.onprogress)
  const uploadDialog = document.getElementById('upload-progress-dialog');
  const uploadTitleEl = document.getElementById('upload-progress-title');
  const uploadPctEl = document.getElementById('upload-progress-pct');
  const uploadBarEl = document.getElementById('upload-progress-bar');
  const uploadSubEl = document.getElementById('upload-progress-sub');
  let uploadLocked = false;

  if (uploadDialog) {
    uploadDialog.addEventListener('cancel', (e) => {
      if (uploadLocked) e.preventDefault();
    });
    uploadDialog.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && uploadLocked) e.preventDefault();
    });
  }

  const formatBytesFr = (bytes) => {
    const n = Number(bytes || 0);
    if (n < 1024 * 1024) return `${Math.max(1, Math.round(n / 1024))} Ko`;
    return `${(n / (1024 * 1024)).toFixed(1).replace('.', ',')} Mo`;
  };

  const inspectFormFiles = (form) => {
    let count = 0;
    let photoCount = 0;
    let videoCount = 0;
    let totalBytes = 0;
    form.querySelectorAll('input[type="file"]').forEach((input) => {
      Array.from(input.files || []).forEach((file) => {
        if (!file || !file.name) return;
        count += 1;
        totalBytes += Number(file.size || 0);
        if ((file.type || '').startsWith('video/') || /\.(mp4|m4v|mov|webm|mkv|avi|3gp|3g2|ogv|ogg|mpeg|mpg|wmv|flv|ts|mts|m2ts)$/i.test(file.name)) {
          videoCount += 1;
        } else {
          photoCount += 1;
        }
      });
    });
    return { count, photoCount, videoCount, totalBytes };
  };

  const uploadUi = {
    open(fileInfo) {
      if (!uploadDialog || typeof uploadDialog.showModal !== 'function') return;
      uploadLocked = true;
      uploadDialog.dataset.state = 'uploading';
      let label = 'Envoi du fichier…';
      if (fileInfo.videoCount > 0 && fileInfo.photoCount > 0) {
        label = 'Envoi des photos et de la vidéo…';
      } else if (fileInfo.videoCount > 0) {
        label = fileInfo.videoCount > 1 ? `Envoi de ${fileInfo.videoCount} vidéos…` : 'Envoi de la vidéo…';
      } else if (fileInfo.photoCount > 1) {
        label = `Envoi de ${fileInfo.photoCount} photos…`;
      } else if (fileInfo.photoCount === 1) {
        label = 'Envoi de la photo…';
      }
      if (uploadTitleEl) uploadTitleEl.textContent = label;
      if (uploadPctEl) uploadPctEl.textContent = '0 %';
      if (uploadBarEl) {
        uploadBarEl.max = 100;
        uploadBarEl.value = 0;
      }
      if (uploadSubEl) {
        uploadSubEl.textContent = fileInfo.totalBytes > 0
          ? `Transfert de ${formatBytesFr(fileInfo.totalBytes)} en cours…`
          : 'Préparation des fichiers…';
      }
      if (!uploadDialog.open) uploadDialog.showModal();
    },
    setProgress(loaded, total) {
      if (!uploadDialog || !uploadDialog.open) return;
      const pct = total > 0 ? Math.min(99, Math.max(1, Math.round((loaded / total) * 100))) : 50;
      if (uploadBarEl) uploadBarEl.value = pct;
      if (uploadPctEl) uploadPctEl.textContent = `${pct} %`;
      if (uploadSubEl && total > 0) {
        uploadSubEl.textContent = `${formatBytesFr(loaded)} sur ${formatBytesFr(total)} envoyés`;
      }
    },
    setProcessing(fileInfo) {
      if (!uploadDialog || !uploadDialog.open) return;
      uploadDialog.dataset.state = 'processing';
      if (uploadBarEl) uploadBarEl.removeAttribute('value');
      if (uploadPctEl) uploadPctEl.textContent = 'Traitement…';
      if (uploadTitleEl) {
        uploadTitleEl.textContent = fileInfo.videoCount > 0
          ? 'Optimisation de la vidéo…'
          : 'Optimisation et enregistrement…';
      }
      if (uploadSubEl) {
        uploadSubEl.textContent = fileInfo.videoCount > 0
          ? 'Traitement de la vidéo et sauvegarde en cours…'
          : 'Compression des photos et sauvegarde en cours…';
      }
    },
    async showSuccess(message) {
      if (!uploadDialog || !uploadDialog.open) return;
      uploadLocked = false;
      uploadDialog.dataset.state = 'success';
      if (uploadBarEl) {
        uploadBarEl.max = 100;
        uploadBarEl.value = 100;
      }
      if (uploadPctEl) uploadPctEl.textContent = '100 %';
      if (uploadTitleEl) uploadTitleEl.textContent = 'Ajouté et enregistré !';
      if (uploadSubEl) uploadSubEl.textContent = message || 'Vos fichiers ont bien été enregistrés.';
      const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      await new Promise((r) => window.setTimeout(r, reduced ? 420 : 850));
      if (uploadDialog.open) uploadDialog.close();
    },
    close() {
      uploadLocked = false;
      if (uploadDialog && uploadDialog.open) uploadDialog.close();
    },
  };

  const postFormWithProgress = (url, formData, { onProgress, onUploadComplete } = {}) =>
    new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', url, true);
      xhr.timeout = 120_000;
      xhr.withCredentials = true;
      xhr.setRequestHeader('X-Requested-With', 'ANEM-SPA');
      xhr.upload.addEventListener('progress', (ev) => {
        if (ev.lengthComputable && typeof onProgress === 'function') {
          onProgress(ev.loaded, ev.total);
        }
      });
      xhr.upload.addEventListener('load', () => {
        if (typeof onUploadComplete === 'function') onUploadComplete();
      });
      xhr.addEventListener('load', () => {
        resolve({
          ok: xhr.status >= 200 && xhr.status < 400,
          status: xhr.status,
          url: xhr.responseURL || url,
          html: xhr.responseText || '',
        });
      });
      xhr.addEventListener('error', () => reject(new Error('network')));
      xhr.addEventListener('timeout', () => reject(new Error('timeout')));
      xhr.addEventListener('abort', () => reject(new Error('abort')));
      xhr.send(formData);
    });

  // =========================================================================
  // 4. Routeur fluide sans rechargement (Site public + Back-office /admin)
  // =========================================================================
  const isAdminScope = document.body && document.body.dataset.spaScope === 'admin';
  const isPublicScope = Boolean(!isAdminScope && document.getElementById('contenu-principal') && document.getElementById('site-header'));
  const spaEnabled = isPublicScope || isAdminScope;

  const isEligibleUrl = (rawHref) => {
    if (!rawHref) return false;
    let url;
    try {
      url = new URL(rawHref, window.location.origin);
    } catch {
      return false;
    }
    if (url.origin !== window.location.origin) return false;
    if (url.pathname.startsWith('/static/') || url.pathname.startsWith('/api/') || url.pathname.startsWith('/tresorerie')) return false;
    if (/\.(ics|csv|xlsx|db|pdf|webp|jpg|jpeg|png|mp4|m4v|mov|webm|mkv|avi|3gp|ogv)$/i.test(url.pathname)) return false;

    if (isAdminScope) {
      if (!url.pathname.startsWith('/admin')) return false;
      if (url.pathname === '/admin/login' || url.pathname === '/admin/logout') return false;
      if (url.pathname.startsWith('/admin/tresorerie-comptes')) return false;
      return true;
    }
    if (url.pathname.startsWith('/admin')) return false;
    return true;
  };

  const cacheKey = (urlObj) => `${urlObj.pathname}${urlObj.search}`;

  // Ne jamais mettre en cache (ni servir depuis le cache) les pages de confirmation (?ok=, ?sent=, ?registered=)
  const isNonCacheableUrl = (urlObj) =>
    Boolean(
      urlObj &&
        (urlObj.searchParams.has('ok') ||
          urlObj.searchParams.has('sent') ||
          urlObj.searchParams.has('registered')),
    );

  const getCacheEntry = (urlObj) => {
    if (isNonCacheableUrl(urlObj)) return null;
    const key = cacheKey(urlObj);
    const entry = pageCache.get(key);
    if (!entry) return null;
    const age = Date.now() - entry.ts;
    const maxFresh = isAdminScope ? 6_000 : CACHE_FRESH_MS;
    const maxStale = isAdminScope ? 10_000 : CACHE_STALE_MS;
    if (age > maxStale) {
      pageCache.delete(key);
      return null;
    }
    return { html: entry.html, stale: age > maxFresh };
  };

  function prefetchUrl(rawHref, { force = false } = {}) {
    if (!spaEnabled || !isEligibleUrl(rawHref)) return;
    if (navigator.onLine === false) return;
    const conn = navigator.connection;
    if (conn && (conn.saveData || conn.effectiveType === 'slow-2g' || conn.effectiveType === '2g')) return;
    if (!force && isSaveDataOr2g()) return;
    const url = new URL(rawHref, window.location.origin);
    if (isNonCacheableUrl(url)) return;
    const key = cacheKey(url);
    const existing = getCacheEntry(url);
    if (!force && existing && !existing.stale) return;
    if (pageCache.has(`pending:${key}`)) return;

    pageCache.set(`pending:${key}`, true);
    fetch(url.href, {
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'ANEM-Prefetch' },
    })
      .then((res) => (res.ok && (res.headers.get('content-type') || '').includes('text/html') ? res.text() : null))
      .then((html) => {
        if (html) pageCache.set(key, { html, ts: Date.now() });
      })
      .catch(() => {})
      .finally(() => pageCache.delete(`pending:${key}`));
  }

  // Met en cache la page d'arrivée initiale pour un retour en 0 ms
  if (isPublicScope) {
    const seedInitialPage = () => {
      const initialUrl = new URL(window.location.href);
      if (isNonCacheableUrl(initialUrl)) return;
      const key = cacheKey(initialUrl);
      if (!pageCache.has(key) && document.documentElement) {
        pageCache.set(key, { html: document.documentElement.outerHTML, ts: Date.now() });
      }
    };
    if (document.readyState === 'complete') {
      seedInitialPage();
    } else {
      window.addEventListener('DOMContentLoaded', seedInitialPage, { once: true });
    }
  }

  const syncActiveNav = (pathname) => {
    document.querySelectorAll('#primary-menu a[href], #mobile-nav-drawer .nav-drawer-links a[href], #admin-nav a[href]').forEach((a) => {
      const linkPath = new URL(a.href, window.location.origin).pathname;
      const isRoot = linkPath === '/' || linkPath === '/admin';
      const isMatch = isRoot ? pathname === linkPath : pathname === linkPath || pathname.startsWith(`${linkPath}/`);
      if (isMatch) {
        a.setAttribute('aria-current', 'page');
      } else {
        a.removeAttribute('aria-current');
      }
    });
  };

  const applyHtmlSwap = (
    html,
    targetUrl,
    { pushHistory = true, scrollTop = true, preserveInputId = '', useTransition = true } = {},
  ) => {
    const parsed = new DOMParser().parseFromString(html, 'text/html');
    const nextMain = parsed.getElementById('contenu-principal');
    const currentMain = document.getElementById('contenu-principal');
    if (!nextMain || !currentMain) {
      window.location.href = targetUrl.href;
      return;
    }

    // Mémorise la position du curseur si recherche en direct à la saisie
    let savedCursor = null;
    if (preserveInputId) {
      const activeEl = document.getElementById(preserveInputId);
      if (activeEl && document.activeElement === activeEl) {
        savedCursor = {
          start: activeEl.selectionStart,
          end: activeEl.selectionEnd,
        };
      }
    }

    const nextFlash = parsed.getElementById('flash-container');
    const currentFlash = document.getElementById('flash-container');
    const nextAdminNav = parsed.getElementById('admin-nav');
    const currentAdminNav = document.getElementById('admin-nav');

    const updateDom = () => {
      // Ferme toute modale ouverte (sauf progression d'upload verrouillée) lors d'un changement de page
      document.querySelectorAll('dialog[open]').forEach((dlg) => {
        if (dlg.id === 'upload-progress-dialog' && uploadLocked) return;
        try { dlg.close(); } catch {}
      });
      document.title = parsed.title || document.title;
      currentMain.innerHTML = nextMain.innerHTML;
      if (currentFlash && nextFlash) {
        currentFlash.innerHTML = nextFlash.innerHTML;
      }
      if (currentAdminNav && nextAdminNav) {
        currentAdminNav.innerHTML = nextAdminNav.innerHTML;
      }
      if (isPublicScope) {
        syncActiveNav(targetUrl.pathname);
        closeMobileMenu();
      }
      if (scrollTop && !preserveInputId && !targetUrl.hash) {
        window.scrollTo({ top: 0, behavior: 'instant' });
      }
      initPage(currentMain);
      if (window.ANEM && typeof window.ANEM.initChecklist === 'function') {
        window.ANEM.initChecklist();
      }
    };

    const afterTransition = () => {
      if (preserveInputId && savedCursor) {
        const restored = document.getElementById(preserveInputId);
        if (restored) {
          restored.focus({ preventScroll: true });
          try {
            restored.setSelectionRange(savedCursor.start, savedCursor.end);
          } catch {}
          return;
        }
      }
      if (targetUrl.hash) {
        const anchorEl = document.getElementById(targetUrl.hash.slice(1));
        if (anchorEl) {
          anchorEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
        } else if (scrollTop) {
          window.scrollTo({ top: 0, behavior: 'instant' });
        }
      }
      currentMain.focus({ preventScroll: true });
      consumeManageNotice();
      consumeFlashes(document);
    };

    if (pushHistory && targetUrl.href !== window.location.href) {
      window.history.pushState({ anemUrl: targetUrl.href }, '', targetUrl.href);
    }

    const reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (useTransition && document.startViewTransition && !reducedMotion) {
      if (activeViewTransition && typeof activeViewTransition.skipTransition === 'function') {
        try { activeViewTransition.skipTransition(); } catch {}
      }
      const vt = document.startViewTransition(updateDom);
      activeViewTransition = vt;
      vt.updateCallbackDone.then(afterTransition).catch(() => {});
      vt.finished.finally(() => {
        if (activeViewTransition === vt) activeViewTransition = null;
      });
    } else {
      updateDom();
      afterTransition();
    }
  };

  async function navigateTo(
    rawHref,
    { pushHistory = true, scrollTop = true, bypassCache = false, preserveInputId = '', useTransition = true } = {},
  ) {
    const targetUrl = new URL(rawHref, window.location.origin);

    if (
      targetUrl.pathname === window.location.pathname &&
      targetUrl.search === window.location.search &&
      targetUrl.hash
    ) {
      const el = document.getElementById(targetUrl.hash.slice(1));
      if (el) {
        closeMobileMenu();
        el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        if (pushHistory) window.history.pushState({ anemUrl: targetUrl.href }, '', targetUrl.href);
        return;
      }
    }

    if (!bypassCache) {
      const cached = getCacheEntry(targetUrl);
      if (cached) {
        applyHtmlSwap(cached.html, targetUrl, { pushHistory, scrollTop, preserveInputId, useTransition });
        // Stale-While-Revalidate : rafraîchit le cache en arrière-plan sans bloquer l'utilisateur
        if (cached.stale && !isAdminScope) prefetchUrl(targetUrl.href, { force: true });
        return;
      }
    }

    if (navAbortController) navAbortController.abort();
    const myController = new AbortController();
    navAbortController = myController;
    // Surlignage optimiste immédiat du lien cliqué (réaction visuelle en 0 ms avant la réponse réseau)
    syncActiveNav(targetUrl.pathname);

    const noCacheTarget = isNonCacheableUrl(targetUrl);

    // Si hors connexion : sert immédiatement depuis le cache Service Worker (0 ms, zéro écran blanc)
    if (navigator.onLine === false) {
      const swHtml = !isAdminScope && !noCacheTarget ? await readSwCachedHtml(targetUrl.href) : null;
      if (swHtml) {
        pageCache.set(cacheKey(targetUrl), { html: swHtml, ts: Date.now() });
        applyHtmlSwap(swHtml, targetUrl, { pushHistory, scrollTop, preserveInputId, useTransition });
        return;
      }
      syncActiveNav(window.location.pathname);
      showToast(
        "Connexion coupée : cette page n'a pas encore été ouverte sur cet appareil.",
        'warning',
        { title: 'Sans Internet', forceImmediate: true },
      );
      return;
    }

    startTopBar();
    const fetchTimeoutId = window.setTimeout(() => myController.abort('timeout'), 9500);
    let swFallbackTimer = null;
    let swappedFromSw = false;

    // Course anti-écran-figé : si le réseau dépasse 500 ms sur une page publique déjà en cache SW, on l'affiche tout de suite
    if (!isAdminScope && !bypassCache && !noCacheTarget) {
      swFallbackTimer = window.setTimeout(async () => {
        if (myController.signal.aborted || swappedFromSw) return;
        const swHtml = await readSwCachedHtml(targetUrl.href);
        if (swHtml && !myController.signal.aborted && !swappedFromSw) {
          swappedFromSw = true;
          pageCache.set(cacheKey(targetUrl), { html: swHtml, ts: Date.now() });
          applyHtmlSwap(swHtml, targetUrl, { pushHistory, scrollTop, preserveInputId, useTransition });
        }
      }, 500);
    }

    try {
      const res = await fetch(targetUrl.href, {
        credentials: 'same-origin',
        signal: myController.signal,
        headers: { 'X-Requested-With': 'ANEM-SPA' },
      });
      window.clearTimeout(fetchTimeoutId);
      window.clearTimeout(swFallbackTimer);
      // Si session admin expirée -> redirection login normale
      const finalUrl = new URL(res.url || targetUrl.href, window.location.origin);
      if (isAdminScope && finalUrl.pathname === '/admin/login') {
        window.location.href = finalUrl.href;
        return;
      }
      const contentType = res.headers.get('content-type') || '';
      if (!contentType.includes('text/html')) {
        window.location.href = targetUrl.href;
        return;
      }
      const html = await res.text();
      if (targetUrl.hash && !finalUrl.hash) finalUrl.hash = targetUrl.hash;
      if (!isAdminScope && !isNonCacheableUrl(finalUrl)) {
        pageCache.set(cacheKey(finalUrl), { html, ts: Date.now() });
      }
      // Si on avait déjà affiché la version SW pendant la 4G lente, on met simplement à jour en douceur sans re-scroller
      if (swappedFromSw) {
        applyHtmlSwap(html, finalUrl, {
          pushHistory: false,
          scrollTop: false,
          preserveInputId,
          useTransition: false,
        });
      } else {
        applyHtmlSwap(html, finalUrl, { pushHistory, scrollTop, preserveInputId, useTransition });
      }
    } catch (err) {
      window.clearTimeout(fetchTimeoutId);
      window.clearTimeout(swFallbackTimer);
      const isTimeout = myController.signal.reason === 'timeout';
      if (err && err.name === 'AbortError' && !isTimeout) return;
      if (swappedFromSw) return;

      // Secours silencieux sur le cache Service Worker : zéro écran blanc, zéro erreur navigateur
      const swHtml = !isAdminScope ? await readSwCachedHtml(targetUrl.href) : null;
      if (swHtml) {
        applyHtmlSwap(swHtml, targetUrl, { pushHistory, scrollTop, preserveInputId, useTransition });
        showToast('Affiché depuis la mémoire locale (réseau lent ou coupé).', 'info', { title: 'Réseau' });
        return;
      }
      syncActiveNav(window.location.pathname);
      showToast(
        isTimeout
          ? 'Le réseau met trop de temps à répondre. Réessayez dans un instant.'
          : 'Connexion coupée. Vérifiez votre réseau puis réessayez.',
        'warning',
        { title: 'Réseau', forceImmediate: true },
      );
    } finally {
      window.clearTimeout(fetchTimeoutId);
      window.clearTimeout(swFallbackTimer);
      finishTopBar();
    }
  }

  if (spaEnabled) {
    // Prefetch dès le survol (PC), le focus clavier ou le toucher (mobile) — Public & Admin (6s en mémoire)
    const handlePrefetchHint = (e) => {
      const link = e.target && e.target.closest ? e.target.closest('a[href]') : null;
      if (!link || link.target === '_blank' || link.hasAttribute('download') || link.hasAttribute('data-no-spa')) return;
      prefetchUrl(link.href);
    };
    document.addEventListener('pointerenter', handlePrefetchHint, true);
    document.addEventListener('focusin', handlePrefetchHint, true);
    document.addEventListener('touchstart', handlePrefetchHint, { passive: true });
    document.addEventListener('pointerdown', handlePrefetchHint, { passive: true });

    // Interception des clics sur liens internes (zéro rechargement)
    document.addEventListener('click', (e) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const link = e.target.closest('a[href]');
      if (!link) return;
      if (link.target === '_blank' || link.hasAttribute('download') || link.hasAttribute('data-no-spa')) return;
      if (!isEligibleUrl(link.href)) return;

      e.preventDefault();
      navigateTo(link.href);
    });

    // Interception des formulaires (GET filtres/recherche + POST sans rechargement blanc)
    document.addEventListener('submit', async (e) => {
      const form = e.target;
      if (!(form instanceof HTMLFormElement)) return;
      if (form.method.toLowerCase() === 'dialog') return;
      if (form.hasAttribute('data-no-spa')) return;

      const actionUrl = new URL(form.getAttribute('action') || window.location.href, window.location.origin);
      if (!isEligibleUrl(actionUrl.href)) return;

      const method = (form.getAttribute('method') || 'GET').toUpperCase();
      e.preventDefault();

      if (form.dataset.submitting === '1') return;

      if (method === 'GET') {
        navigateTo(buildFilterUrl(form), { scrollTop: false, bypassCache: true });
        return;
      }

      if (navigator.onLine === false) {
        showToast(
          'Connexion coupée. Vos informations restent saisies : réessayez dès que le réseau revient.',
          'warning',
          { title: 'Sans Internet', forceImmediate: true },
        );
        return;
      }

      // Demande confirmation moderne (modale native) si data-confirm est défini
      if (form.dataset.confirm) {
        form.dataset.submitting = '1';
        const confirmed = await askConfirm(form.dataset.confirm);
        if (!confirmed) {
          delete form.dataset.submitting;
          return;
        }
      }

      form.dataset.submitting = '1';
      const fileInfo = inspectFormFiles(form);
      const hasFiles = fileInfo.count > 0;
      const submitBtn = form.querySelector('button[type="submit"], input[type="submit"]');
      const originalLabel = submitBtn ? submitBtn.textContent : '';
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.classList.add('is-busy');
        submitBtn.textContent = hasFiles ? 'Envoi des fichiers…' : 'Envoi en cours…';
      }
      startTopBar();
      if (hasFiles) {
        uploadUi.open(fileInfo);
      }

      try {
        let html = '';
        let status = 200;
        let finalHref = window.location.href;
        const formData = new FormData(form);

        if (hasFiles) {
          const xhrRes = await postFormWithProgress(actionUrl.href, formData, {
            onProgress: (loaded, total) => uploadUi.setProgress(loaded, total),
            onUploadComplete: () => uploadUi.setProcessing(fileInfo),
          });
          status = xhrRes.status || 200;
          finalHref = xhrRes.url || window.location.href;
          html = xhrRes.html;
        } else {
          const postCtrl = new AbortController();
          const postTimer = window.setTimeout(() => postCtrl.abort('timeout'), 20_000);
          try {
            const res = await fetch(actionUrl.href, {
              method: 'POST',
              body: formData,
              credentials: 'same-origin',
              signal: postCtrl.signal,
              headers: { 'X-Requested-With': 'ANEM-SPA' },
            });
            status = res.status || 200;
            finalHref = res.url || window.location.href;
            html = await res.text();
          } finally {
            window.clearTimeout(postTimer);
          }
        }

        const finalUrl = new URL(finalHref, window.location.origin);
        if (isAdminScope && finalUrl.pathname === '/admin/login') {
          uploadUi.close();
          window.location.href = finalUrl.href;
          return;
        }

        // Gestion propre des erreurs HTTP 403 (CSRF expiré), 413 (fichier trop gros) ou 5xx
        if (status === 403 && isAdminScope) {
          uploadUi.close();
          showToast('Session expirée. Actualisation de la page…', 'warning', { forceImmediate: true });
          window.setTimeout(() => window.location.reload(), 1100);
          return;
        }
        if (status === 413) {
          uploadUi.close();
          showToast('Ce fichier est trop lourd. Choisissez un fichier plus léger puis réessayez.', 'error', { forceImmediate: true });
          return;
        }
        if (status === 429) {
          uploadUi.close();
          showToast(
            'Trop de demandes rapides. Patientez quelques secondes puis réessayez — vos informations restent saisies.',
            'warning',
            { title: 'Patientez', forceImmediate: true },
          );
          return;
        }
        if (status >= 400) {
          uploadUi.close();
          let errMsg = "L'envoi n'a pas abouti. Vérifiez vos champs et réessayez.";
          try {
            const j = JSON.parse(html);
            if (j && j.detail) errMsg = String(j.detail);
          } catch {}
          showToast(errMsg, 'error', { forceImmediate: true });
          return;
        }

        const parsedCheck = new DOMParser().parseFromString(html, 'text/html');
        const respFlashes = extractFlashesFromRoot(parsedCheck);
        const hasErrorFlash = respFlashes.some((f) => f.category === 'error');
        const successFlash = respFlashes.find((f) => f.category === 'success');

        if (!hasErrorFlash) {
          clearFormDraft(form);
        }

        if (hasFiles) {
          if (!hasErrorFlash) {
            await uploadUi.showSuccess(successFlash ? successFlash.message : 'Enregistré avec succès !');
          } else {
            uploadUi.close();
          }
        }

        const parentDialog = form.closest('dialog');
        if (parentDialog && parentDialog.open) parentDialog.close();

        pageCache.clear();
        aiClientCache.clear();
        applyHtmlSwap(html, finalUrl, { pushHistory: true, scrollTop: !isAdminScope });
      } catch {
        uploadUi.close();
        showToast(
          "Connexion interrompue pendant l'envoi. Vos informations restent saisies : vérifiez votre réseau puis réessayez.",
          'error',
          { title: 'Réseau', forceImmediate: true },
        );
      } finally {
        delete form.dataset.submitting;
        finishTopBar();
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.classList.remove('is-busy');
          submitBtn.textContent = originalLabel;
        }
      }
    });

    // Filtres instantanés à la sélection (<select> ou <input type="checkbox"> dans .filter-form)
    document.addEventListener('change', (e) => {
      const control = e.target;
      const isSelect = control instanceof HTMLSelectElement;
      const isCheck = control instanceof HTMLInputElement && control.type === 'checkbox';
      if (!isSelect && !isCheck) return;
      const filterForm = control.closest('form.filter-form');
      if (!filterForm) return;
      navigateTo(buildFilterUrl(filterForm), { scrollTop: false, bypassCache: true });
    });

    // Recherche instantanée à la saisie dans /admin/members (debounced 220ms, garde le focus)
    let liveSearchTimer = null;
    document.addEventListener('input', (e) => {
      const input = e.target;
      if (!(input instanceof HTMLInputElement)) return;
      const form = input.closest('form[data-live-search="1"]');
      if (!form) return;
      window.clearTimeout(liveSearchTimer);
      liveSearchTimer = window.setTimeout(() => {
        navigateTo(buildFilterUrl(form), {
          pushHistory: true,
          scrollTop: false,
          bypassCache: true,
          preserveInputId: input.id,
          useTransition: false,
        });
      }, 220);
    });

    // Boutons Précédent / Suivant du navigateur
    window.addEventListener('popstate', () => {
      navigateTo(window.location.href, { pushHistory: false, scrollTop: false, bypassCache: isAdminScope });
    });
  }

  // Helpers partagés (zéro duplication)
  const buildFilterUrl = (form) => {
    const actionUrl = new URL(form.getAttribute('action') || window.location.pathname, window.location.origin);
    const params = new URLSearchParams(new FormData(form));
    for (const [k, v] of Array.from(params.entries())) {
      if (!String(v).trim() || (k === 'sort' && v === 'recent')) params.delete(k);
    }
    const qs = params.toString();
    return qs ? `${actionUrl.pathname}?${qs}` : actionUrl.pathname;
  };

  const openWhatsAppText = (lines) => {
    const clean = lines.filter((line, idx, arr) => line !== '' || (idx > 0 && arr[idx - 1] !== ''));
    window.open(`https://wa.me/?text=${encodeURIComponent(clean.join('\n'))}`, '_blank', 'noopener,noreferrer');
  };

  const buildWhatsAppShareUrl = (lines) => {
    const clean = lines.filter((line, idx, arr) => line !== '' || (idx > 0 && arr[idx - 1] !== ''));
    return `https://wa.me/?text=${encodeURIComponent(clean.join('\n'))}`;
  };

  const shareDialog = document.getElementById('share-ad-modal');
  const shareSubEl = document.getElementById('share-modal-sub');
  const shareInputEl = document.getElementById('share-link-input');
  const shareWaEl = document.getElementById('share-wa-btn');
  const shareCopyEl = document.getElementById('share-copy-btn');
  const shareNativeEl = document.getElementById('share-native-btn');
  let activeSharePayload = null;

  if (shareDialog) {
    if (shareInputEl) {
      shareInputEl.addEventListener('focus', () => shareInputEl.select());
      shareInputEl.addEventListener('click', () => shareInputEl.select());
    }
    if (shareCopyEl) {
      shareCopyEl.addEventListener('click', async () => {
        const url = shareInputEl ? shareInputEl.value : '';
        if (!url) return;
        await copyTextReliable(url);
        shareCopyEl.textContent = 'Lien copié ✓';
        window.setTimeout(() => { shareCopyEl.textContent = 'Copier le lien'; }, 2000);
      });
    }
    if (shareNativeEl) {
      shareNativeEl.addEventListener('click', async () => {
        if (!activeSharePayload || !navigator.share) return;
        try {
          await navigator.share({
            title: activeSharePayload.title,
            text: activeSharePayload.text,
            url: activeSharePayload.url,
          });
          if (shareDialog.open) shareDialog.close();
        } catch {}
      });
    }
  }

  const shareItem = async ({ title, subtitle = '', text = '', url, waLines }) => {
    const isTouchPhone = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
    if (isTouchPhone && navigator.share) {
      try {
        await navigator.share({ title, text, url });
        return;
      } catch (err) {
        if (err && err.name === 'AbortError') return;
      }
    }
    if (shareDialog) {
      activeSharePayload = { title, text, url };
      if (shareSubEl) shareSubEl.textContent = subtitle || title;
      if (shareInputEl) shareInputEl.value = url;
      if (shareWaEl) shareWaEl.href = buildWhatsAppShareUrl(waLines);
      if (shareCopyEl) shareCopyEl.textContent = 'Copier le lien';
      if (shareNativeEl) shareNativeEl.hidden = !navigator.share;
      if (!shareDialog.open) shareDialog.showModal();
      return;
    }
    openWhatsAppText(waLines);
  };

  const copyTextReliable = async (text) => {
    if (!text) return false;
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      const tmp = document.createElement('textarea');
      tmp.value = text;
      tmp.style.position = 'fixed';
      tmp.style.opacity = '0';
      document.body.appendChild(tmp);
      tmp.select();
      let ok = false;
      try { ok = document.execCommand('copy'); } catch {}
      tmp.remove();
      return ok;
    }
  };

  // =========================================================================
  // 4bis. Lien privé de suppression + sauvegarde locale (« Mes annonces »)
  // =========================================================================
  const MY_ADS_KEY = 'anem_my_ads_v1';

  const loadMyAds = () => {
    try {
      const raw = JSON.parse(window.localStorage.getItem(MY_ADS_KEY) || '[]');
      return Array.isArray(raw) ? raw.filter((x) => x && x.module && x.id && x.url) : [];
    } catch {
      return [];
    }
  };

  const saveMyAds = (list) => {
    try {
      window.localStorage.setItem(MY_ADS_KEY, JSON.stringify(list.slice(0, 30)));
    } catch {}
  };

  const upsertMyAd = (entry) => {
    if (!entry || !entry.module || !entry.id || !entry.url) return;
    const list = loadMyAds().filter(
      (x) => !(String(x.module) === String(entry.module) && String(x.id) === String(entry.id)),
    );
    list.unshift({
      module: String(entry.module),
      module_label: String(entry.module_label || entry.module),
      id: String(entry.id),
      title: String(entry.title || 'Mon annonce'),
      url: String(entry.url),
      savedAt: Date.now(),
    });
    saveMyAds(list);
  };

  const removeMyAd = (module, id) => {
    const next = loadMyAds().filter(
      (x) => !(String(x.module) === String(module) && String(x.id) === String(id)),
    );
    saveMyAds(next);
  };

  const syncRemovedFromUrl = () => {
    try {
      const url = new URL(window.location.href);
      const removed = url.searchParams.get('removed');
      if (!removed) return;
      const [mod, adId] = removed.split(':');
      if (mod && adId) removeMyAd(mod, adId);
      url.searchParams.delete('removed');
      const cleanHref = `${url.pathname}${url.search}${url.hash}`;
      window.history.replaceState(window.history.state, '', cleanHref);
    } catch {}
  };

  const renderMyAdsBars = (root = document) => {
    const bars = root.querySelectorAll('[data-my-ads-bar]');
    if (!bars.length) return;
    const allSaved = loadMyAds();

    bars.forEach((bar) => {
      const mod = bar.dataset.myAdsBar || '';
      const items = allSaved.filter((x) => !mod || x.module === mod);
      bar.textContent = '';
      if (!items.length) {
        bar.hidden = true;
        return;
      }

      const details = document.createElement('details');
      details.className = 'my-ads-details';

      const summary = document.createElement('summary');
      summary.className = 'my-ads-summary';

      const sumLeft = document.createElement('span');
      sumLeft.className = 'my-ads-summary-title';
      sumLeft.textContent = `Mes annonces publiées ici (${items.length})`;

      const sumAction = document.createElement('span');
      sumAction.className = 'my-ads-summary-cta';
      sumAction.textContent = 'Gérer / Retirer';

      summary.append(sumLeft, sumAction);
      details.appendChild(summary);

      const body = document.createElement('div');
      body.className = 'my-ads-body';

      const ul = document.createElement('ul');
      ul.className = 'my-ads-list';

      items.forEach((item) => {
        const li = document.createElement('li');
        li.className = 'my-ads-item';

        const titleEl = document.createElement('strong');
        titleEl.className = 'my-ads-item-title';
        titleEl.textContent = item.title;

        const actions = document.createElement('div');
        actions.className = 'my-ads-item-actions';

        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'btn btn-outline btn-xs';
        copyBtn.textContent = 'Copier le lien';
        copyBtn.addEventListener('click', async () => {
          await copyTextReliable(item.url);
          copyBtn.textContent = 'Lien copié ✓';
          window.setTimeout(() => { copyBtn.textContent = 'Copier le lien'; }, 1800);
        });

        const delLink = document.createElement('a');
        delLink.className = 'btn btn-outline btn-xs';
        delLink.href = item.url;
        delLink.textContent = 'Modifier / Retirer';

        actions.append(copyBtn, delLink);
        li.append(titleEl, actions);
        ul.appendChild(li);
      });

      const foot = document.createElement('div');
      foot.className = 'my-ads-foot';

      const hint = document.createElement('span');
      hint.className = 'muted-small';
      hint.textContent = 'Ordinateur partagé ? Effacez cette liste.';

      const clearBtn = document.createElement('button');
      clearBtn.type = 'button';
      clearBtn.className = 'btn btn-ghost-dark btn-xs';
      clearBtn.textContent = 'Effacer';
      clearBtn.addEventListener('click', () => {
        try { window.localStorage.removeItem(MY_ADS_KEY); } catch {}
        renderMyAdsBars(document);
      });

      foot.append(hint, clearBtn);
      body.append(ul, foot);
      details.appendChild(body);
      bar.appendChild(details);
      bar.hidden = false;
    });
  };

  // Singleton modale post-publication (#manage-link-modal) : bloquée (Échap + clic extérieur) jusqu'à copie/WhatsApp
  const manageDialog = document.getElementById('manage-link-modal');
  const manageSub = document.getElementById('manage-modal-sub');
  const manageInput = document.getElementById('manage-link-input');
  const manageCopyBtn = document.getElementById('manage-copy-btn');
  const manageWaBtn = document.getElementById('manage-wa-btn');
  const manageHint = document.getElementById('manage-saved-hint');
  const manageDoneBtn = document.getElementById('manage-done-btn');
  const manageSkipBtn = document.getElementById('manage-skip-btn');
  let manageModalLocked = true;

  const unlockManageModal = (message) => {
    manageModalLocked = false;
    if (manageDoneBtn) manageDoneBtn.disabled = false;
    if (manageHint && message) {
      manageHint.textContent = message;
      manageHint.classList.add('is-confirmed');
    }
  };

  if (manageDialog) {
    manageDialog.addEventListener('cancel', (e) => {
      if (manageModalLocked) e.preventDefault();
    });
    manageDialog.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && manageModalLocked) e.preventDefault();
    });
    if (manageInput) {
      manageInput.addEventListener('focus', () => manageInput.select());
      manageInput.addEventListener('click', () => manageInput.select());
    }
    if (manageCopyBtn) {
      manageCopyBtn.addEventListener('click', async () => {
        const link = manageInput ? manageInput.value : '';
        if (!link) return;
        await copyTextReliable(link);
        manageCopyBtn.textContent = 'Lien copié ✓';
        unlockManageModal('Lien copié ✓ — vous pouvez maintenant terminer.');
      });
    }
    if (manageWaBtn) {
      manageWaBtn.addEventListener('click', () => {
        unlockManageModal('Lien ouvert dans WhatsApp ✓ — vous pouvez maintenant terminer.');
      });
    }
    if (manageDoneBtn) {
      manageDoneBtn.addEventListener('click', () => {
        if (!manageModalLocked && manageDialog.open) manageDialog.close();
      });
    }
    if (manageSkipBtn) {
      manageSkipBtn.addEventListener('click', () => {
        manageModalLocked = false;
        if (manageDialog.open) manageDialog.close();
      });
    }
  }

  function consumeManageNotice() {
    const dataEl = document.getElementById('manage-notice-data');
    if (!dataEl) return;
    let notice = null;
    try {
      notice = JSON.parse(dataEl.textContent || 'null');
    } catch {
      notice = null;
    }
    dataEl.remove();
    if (!notice || !notice.url) return;

    upsertMyAd(notice);
    renderMyAdsBars(document);

    if (!manageDialog) return;
    manageModalLocked = true;
    if (manageSub) {
      manageSub.textContent = `${notice.module_label || 'Annonce'} — ${notice.title || ''}`;
    }
    if (manageInput) manageInput.value = notice.url;
    if (manageCopyBtn) manageCopyBtn.textContent = 'Copier le lien';
    if (manageDoneBtn) manageDoneBtn.disabled = true;
    if (manageHint) {
      manageHint.classList.remove('is-confirmed');
      manageHint.textContent = 'Astuce : le lien est aussi gardé sur cet appareil dans « Mes annonces ».';
    }
    if (manageWaBtn) {
      const waText = [
        `Lien privé pour modifier ou retirer mon annonce ANEM Rabat :`,
        `${notice.title || ''}`,
        notice.url,
      ].join('\n');
      manageWaBtn.href = `https://wa.me/?text=${encodeURIComponent(waText)}`;
    }
    if (!manageDialog.open) manageDialog.showModal();
  }

  // =========================================================================
  // 4ter. Assistant IA partagé (cache client 0ms, clavier ↑↓/Entrée, modale globale)
  // =========================================================================
  const AI_CLIENT_CACHE_TTL_MS = 180_000;
  const aiClientCache = new Map();
  const normalizeAiKey = (q) =>
    (q || '')
      .toLowerCase()
      .normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '')
      .replace(/\s+/g, ' ')
      .trim();

  const mountAiSearchWidget = (box, { onNavigate, onClose, isModal = false } = {}) => {
    if (!box || box.dataset.aiBound === '1') return;
    box.dataset.aiBound = '1';

    const aiForm = box.querySelector('[data-ai-form]');
    const aiInput = box.querySelector('[data-ai-input]');
    const aiSubmit = box.querySelector('[data-ai-submit]');
    const aiResults = box.querySelector('[data-ai-results]');
    const aiThinking = box.querySelector('[data-ai-thinking]');
    const aiStepEl = box.querySelector('[data-ai-step]');
    const aiAnswerBar = box.querySelector('[data-ai-answer-bar]');
    const aiReadyPill = box.querySelector('[data-ai-ready]');
    const aiAnswer = box.querySelector('[data-ai-answer]');
    const aiCards = box.querySelector('[data-ai-cards]');
    const aiClear = box.querySelector('[data-ai-clear]');
    const aiChips = Array.from(box.querySelectorAll('[data-ai-query]'));
    const defaultSubmitLabel = aiSubmit ? aiSubmit.textContent : 'Demander';
    let aiAbort = null;
    let selectedCardIdx = -1;
    let thinkingTimers = [];

    const buildThinkingSteps = (queryStr) => {
      const low = normalizeAiKey(queryStr);
      let first = 'Lecture de votre question…';
      if (/(logement|coloc|chambre|studio|appart|loyer|agdal|irfane|hassan|sale|bail)/.test(low)) {
        first = 'Consultation des logements disponibles à Rabat…';
      } else if (/(sejour|carte|papier|dossier|homolog|timbre|bourse|cite|moqataa|prefecture)/.test(low)) {
        first = 'Vérification de la liste officielle carte de séjour…';
      } else if (/(colis|kilo|valise|niamey|avion|vol|voyage|bagage)/.test(low)) {
        first = 'Recherche dans les trajets colis & kilos à venir…';
      } else if (/(coiff|couture|plat|cuisine|repar|pc|cours|service|tresse)/.test(low)) {
        first = 'Parcours des services de la communauté…';
      } else if (/(urgence|police|pompier|ambassade|sim|banque|tram|guide|bureau|sg)/.test(low)) {
        first = 'Ouverture des repères pratiques et contacts officiels…';
      }
      return [
        { delay: 0, text: first },
        { delay: 850, text: 'Sélection des informations les plus récentes…' },
        { delay: 2050, text: 'Préparation d’une réponse claire avec contacts directs…' },
        { delay: 3600, text: 'Encore un instant, finalisation de vos résultats…' },
      ];
    };

    const stopThinking = () => {
      thinkingTimers.forEach((t) => window.clearTimeout(t));
      thinkingTimers = [];
      if (aiThinking) aiThinking.hidden = true;
      if (aiAnswerBar) aiAnswerBar.hidden = false;
      if (aiSubmit) {
        aiSubmit.classList.remove('is-loading');
        aiSubmit.disabled = false;
        aiSubmit.textContent = defaultSubmitLabel;
      }
    };

    const startThinking = (queryStr) => {
      stopThinking();
      if (aiResults) aiResults.hidden = false;
      if (aiAnswerBar) aiAnswerBar.hidden = true;
      if (aiReadyPill) aiReadyPill.hidden = true;
      if (aiThinking) aiThinking.hidden = false;
      if (aiSubmit) {
        aiSubmit.disabled = true;
        aiSubmit.classList.add('is-loading');
        aiSubmit.textContent = 'Recherche…';
      }
      const steps = buildThinkingSteps(queryStr);
      steps.forEach((step) => {
        const id = window.setTimeout(() => {
          if (aiStepEl) {
            aiStepEl.textContent = step.text;
          }
        }, step.delay);
        thinkingTimers.push(id);
      });
    };

    const getResultCards = () => (aiCards ? Array.from(aiCards.querySelectorAll('.ai-result-card')) : []);

    const updateKbdSelection = (nextIdx) => {
      const cards = getResultCards();
      if (!cards.length) {
        selectedCardIdx = -1;
        return;
      }
      if (nextIdx < 0) selectedCardIdx = cards.length - 1;
      else if (nextIdx >= cards.length) selectedCardIdx = 0;
      else selectedCardIdx = nextIdx;

      cards.forEach((card, idx) => {
        const active = idx === selectedCardIdx;
        card.classList.toggle('is-kbd-selected', active);
        if (active) card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      });
    };

    const clearKbdSelection = () => {
      selectedCardIdx = -1;
      getResultCards().forEach((c) => c.classList.remove('is-kbd-selected'));
    };

    const setActiveChip = (queryStr) => {
      const norm = normalizeAiKey(queryStr);
      aiChips.forEach((chip) => {
        const active = normalizeAiKey(chip.dataset.aiQuery || '') === norm;
        chip.classList.toggle('is-active', active);
      });
    };

    const renderSkeletons = (count = 3) => {
      if (!aiCards) return;
      aiCards.textContent = '';
      for (let i = 0; i < count; i += 1) {
        const sk = document.createElement('div');
        sk.className = 'ai-skeleton-card';
        sk.setAttribute('aria-hidden', 'true');
        sk.innerHTML = '<span class="sk-pill"></span><span class="sk-line sk-line--lg"></span><span class="sk-line"></span><span class="sk-line sk-line--sm"></span>';
        aiCards.appendChild(sk);
      }
      aiCards.hidden = false;
    };

    const buildResultCard = (card) => {
      const article = document.createElement('article');
      article.className = 'ai-result-card';

      const badge = document.createElement('span');
      badge.className = 'chip chip--soft';
      badge.textContent = card.badge || 'ANEM Rabat';

      const heading = document.createElement('h3');
      const titleLink = document.createElement('a');
      titleLink.href = card.url || '/';
      titleLink.textContent = card.title || '';
      if (typeof onNavigate === 'function') {
        titleLink.addEventListener('click', onNavigate);
      }
      heading.appendChild(titleLink);

      article.append(badge, heading);

      if (card.meta) {
        const meta = document.createElement('p');
        meta.className = 'ai-result-meta';
        meta.textContent = card.meta;
        article.appendChild(meta);
      }

      if (card.excerpt) {
        const excerpt = document.createElement('p');
        excerpt.className = 'ai-result-excerpt';
        excerpt.textContent = card.excerpt;
        article.appendChild(excerpt);
      }

      const actions = document.createElement('div');
      actions.className = 'ai-result-actions';

      const openLink = document.createElement('a');
      openLink.className = 'btn btn-outline btn-xs';
      openLink.href = card.url || '/';
      openLink.textContent = card.url_label || 'Consulter';
      if (typeof onNavigate === 'function') {
        openLink.addEventListener('click', onNavigate);
      }
      actions.appendChild(openLink);

      if (card.whatsapp_url) {
        const waLink = document.createElement('a');
        waLink.className = 'btn btn-wa btn-xs';
        waLink.href = card.whatsapp_url;
        waLink.target = '_blank';
        waLink.rel = 'noopener noreferrer';
        waLink.textContent = card.whatsapp_label || 'WhatsApp';
        actions.appendChild(waLink);
      }

      article.appendChild(actions);
      return article;
    };

    const renderAiPayload = (data, { animate = true } = {}) => {
      stopThinking();
      selectedCardIdx = -1;
      if (aiResults) aiResults.hidden = false;
      if (aiAnswerBar) aiAnswerBar.hidden = false;
      if (aiAnswer) aiAnswer.textContent = data.answer || '';
      const list = Array.isArray(data.cards) ? data.cards : [];
      if (aiReadyPill) {
        if (list.length > 0) {
          aiReadyPill.textContent = list.length === 1 ? '✓ 1 résultat pertinent' : `✓ ${list.length} résultats pertinents`;
          aiReadyPill.hidden = false;
        } else if (data.answer) {
          aiReadyPill.textContent = '✓ Réponse prête';
          aiReadyPill.hidden = false;
        } else {
          aiReadyPill.hidden = true;
        }
      }
      if (aiCards) {
        aiCards.textContent = '';
        if (list.length) {
          const frag = document.createDocumentFragment();
          list.forEach((c, idx) => {
            const cardEl = buildResultCard(c);
            if (animate) {
              cardEl.classList.add('is-entering');
              cardEl.style.setProperty('--ai-stagger', `${Math.min(idx, 5) * 45}ms`);
            }
            frag.appendChild(cardEl);
          });
          aiCards.appendChild(frag);
          aiCards.hidden = false;
        } else {
          aiCards.hidden = true;
        }
      }
    };

    const resetSearch = ({ refocus = true } = {}) => {
      if (aiAbort) aiAbort.abort();
      stopThinking();
      selectedCardIdx = -1;
      if (aiResults) aiResults.hidden = true;
      if (aiReadyPill) aiReadyPill.hidden = true;
      if (aiCards) aiCards.textContent = '';
      if (aiInput) {
        aiInput.value = '';
        if (refocus) aiInput.focus();
      }
      setActiveChip('');
    };

    const runSearch = async (rawQuery) => {
      const q = (rawQuery || '').trim();
      setActiveChip(q);
      selectedCardIdx = -1;
      if (q.length < 2) {
        stopThinking();
        if (aiResults) aiResults.hidden = false;
        if (aiReadyPill) aiReadyPill.hidden = true;
        if (aiAnswer) aiAnswer.textContent = 'Tapez au moins 2 caractères pour poser votre question.';
        if (aiCards) {
          aiCards.textContent = '';
          aiCards.hidden = true;
        }
        if (aiInput) aiInput.focus();
        return;
      }

      const key = normalizeAiKey(q);
      const cached = aiClientCache.get(key);
      if (cached && Date.now() - cached.ts < AI_CLIENT_CACHE_TTL_MS) {
        renderAiPayload(cached.data, { animate: true });
        return;
      }

      if (navigator.onLine === false) {
        stopThinking();
        if (aiResults) aiResults.hidden = false;
        if (aiReadyPill) aiReadyPill.hidden = true;
        if (aiAnswer) {
          aiAnswer.textContent =
            "Pas de connexion Internet pour l'assistant IA, mais les pages déjà ouvertes et votre liste Carte de séjour restent accessibles.";
        }
        if (aiCards) {
          aiCards.textContent = '';
          aiCards.hidden = true;
        }
        return;
      }

      if (aiAbort) aiAbort.abort();
      const myAiAbort = new AbortController();
      aiAbort = myAiAbort;
      const aiTimeoutId = window.setTimeout(() => myAiAbort.abort('timeout'), 12_000);

      startThinking(q);
      renderSkeletons(isModal ? 2 : 3);

      try {
        const res = await fetch(`/api/recherche?q=${encodeURIComponent(q)}`, {
          credentials: 'same-origin',
          signal: myAiAbort.signal,
          headers: { Accept: 'application/json' },
        });
        window.clearTimeout(aiTimeoutId);
        if (!res.ok) throw new Error('HTTP error');
        const data = await res.json();
        if (aiClientCache.size >= 40) {
          const firstKey = aiClientCache.keys().next().value;
          if (firstKey !== undefined) aiClientCache.delete(firstKey);
        }
        aiClientCache.set(key, { ts: Date.now(), data });
        renderAiPayload(data, { animate: true });
      } catch (err) {
        window.clearTimeout(aiTimeoutId);
        const isTimeout = myAiAbort.signal.reason === 'timeout';
        if (err && err.name === 'AbortError' && !isTimeout) return;
        stopThinking();
        if (aiReadyPill) aiReadyPill.hidden = true;
        if (aiAnswer) {
          aiAnswer.textContent = isTimeout
            ? 'Le réseau est un peu lent. Réessayez votre question dans un instant.'
            : 'La recherche est momentanément indisponible. Vérifiez votre connexion et réessayez.';
        }
        if (aiCards) {
          aiCards.textContent = '';
          aiCards.hidden = true;
        }
      } finally {
        window.clearTimeout(aiTimeoutId);
        if (aiSubmit && (!aiThinking || aiThinking.hidden)) {
          aiSubmit.classList.remove('is-loading');
          aiSubmit.disabled = false;
          aiSubmit.textContent = defaultSubmitLabel;
        }
      }
    };

    if (aiForm && aiInput) {
      aiForm.addEventListener('submit', (e) => {
        e.preventDefault();
        const cards = getResultCards();
        if (selectedCardIdx >= 0 && cards[selectedCardIdx]) {
          const link = cards[selectedCardIdx].querySelector('h3 a');
          if (link) {
            link.click();
            return;
          }
        }
        runSearch(aiInput.value);
      });

      aiInput.addEventListener('input', clearKbdSelection);

      aiInput.addEventListener('keydown', (e) => {
        const cards = getResultCards();
        if (e.key === 'ArrowDown' && cards.length) {
          e.preventDefault();
          updateKbdSelection(selectedCardIdx + 1);
        } else if (e.key === 'ArrowUp' && cards.length) {
          e.preventDefault();
          updateKbdSelection(selectedCardIdx <= 0 ? cards.length - 1 : selectedCardIdx - 1);
        } else if (e.key === 'Enter' && selectedCardIdx >= 0 && cards[selectedCardIdx]) {
          e.preventDefault();
          const link = cards[selectedCardIdx].querySelector('h3 a');
          if (link) {
            if (typeof onNavigate === 'function') onNavigate();
            if (spaEnabled && isEligibleUrl(link.href)) {
              navigateTo(link.href);
            } else {
              link.click();
            }
          }
        } else if (e.key === 'Escape') {
          if (isModal && typeof onClose === 'function') {
            e.preventDefault();
            onClose();
          } else if (!isModal && aiResults && !aiResults.hidden) {
            e.preventDefault();
            resetSearch({ refocus: true });
          }
        }
      });
    }

    aiChips.forEach((chip) => {
      chip.addEventListener('click', () => {
        const q = chip.dataset.aiQuery || '';
        if (aiInput) aiInput.value = q;
        runSearch(q);
      });
    });

    if (aiClear) {
      aiClear.addEventListener('click', () => resetSearch({ refocus: true }));
    }
  };

  const bindDialogLightDismiss = (dlg) => {
    if (!dlg || 'closedBy' in HTMLDialogElement.prototype || dlg.dataset.ldBound === '1') return;
    dlg.dataset.ldBound = '1';
    const isOut = (e) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let downOut = false;
    dlg.addEventListener('pointerdown', (e) => { downOut = isOut(e); });
    dlg.addEventListener('pointerup', (e) => { if (downOut && isOut(e)) dlg.close(); });
  };

  // Bouton « Assistant IA » dans le header + raccourcis clavier (Ctrl+K / Cmd+K / touche /)
  const aiModal = document.getElementById('ai-assistant-modal');
  const openAiBtn = document.getElementById('open-ai-assistant');
  const globalAiBox = document.getElementById('global-ai-search');
  if (aiModal) {
    bindDialogLightDismiss(aiModal);
    let lastFocusBeforeAi = null;
    let closingForNav = false;

    const openAiModal = () => {
      closeMobileMenu({ instant: true });
      lastFocusBeforeAi = document.activeElement instanceof HTMLElement ? document.activeElement : openAiBtn;
      closingForNav = false;
      if (!aiModal.open) aiModal.showModal();
      const inp = aiModal.querySelector('[data-ai-input]');
      if (inp) {
        window.requestAnimationFrame(() => {
          inp.focus();
          if (inp.value) inp.select();
        });
      }
    };

    if (drawerAiBtn) {
      drawerAiBtn.addEventListener('click', openAiModal);
    }

    aiModal.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        if (aiModal.open) aiModal.close();
      }
    });

    aiModal.addEventListener('close', () => {
      if (!closingForNav && lastFocusBeforeAi && lastFocusBeforeAi.isConnected) {
        lastFocusBeforeAi.focus({ preventScroll: true });
      }
      closingForNav = false;
    });

    if (openAiBtn) openAiBtn.addEventListener('click', openAiModal);

    document.addEventListener('keydown', (e) => {
      if (e.defaultPrevented) return;
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        openAiModal();
        return;
      }
      if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        const tag = (document.activeElement?.tagName || '').toLowerCase();
        const editable =
          tag === 'input' ||
          tag === 'textarea' ||
          tag === 'select' ||
          Boolean(document.activeElement?.isContentEditable);
        const anyModalOpen = Boolean(document.querySelector('dialog[open]'));
        if (!editable && !anyModalOpen) {
          e.preventDefault();
          openAiModal();
        }
      }
    });

    if (globalAiBox) {
      mountAiSearchWidget(globalAiBox, {
        isModal: true,
        onNavigate: () => {
          closingForNav = true;
          if (aiModal.open) aiModal.close();
        },
        onClose: () => {
          if (aiModal.open) aiModal.close();
        },
      });
    }
  }

  // Auto-réparation des images : si un ancien cache HTTP ou une coupure réseau bloque une photo, retente proprement
  const retryBrokenImage = (img) => {
    if (!(img instanceof HTMLImageElement)) return;
    const rawSrc = img.getAttribute('src') || '';
    if (!rawSrc || rawSrc.startsWith('blob:') || rawSrc.startsWith('data:')) return;
    if (!rawSrc.startsWith('/static/') && !rawSrc.startsWith(window.location.origin + '/static/')) return;
    const attempts = Number(img.dataset.imgRetry || 0);
    if (attempts >= 2) return;
    img.dataset.imgRetry = String(attempts + 1);
    const delay = attempts === 0 ? 120 : 600;
    window.setTimeout(() => {
      if (!img.isConnected) return;
      try {
        const u = new URL(img.src, window.location.origin);
        u.searchParams.set('_r', String(attempts + 1));
        img.loading = 'eager';
        img.src = u.pathname + u.search;
      } catch {}
    }, delay);
  };

  document.addEventListener(
    'error',
    (e) => {
      if (e.target instanceof HTMLImageElement) retryBrokenImage(e.target);
    },
    true,
  );

  const ensureVisibleImagesLoad = (container) => {
    if (!container) return;
    container.querySelectorAll('img').forEach((img) => {
      if (img.closest('[hidden], dialog:not([open])')) return;
      if (img.loading === 'lazy') {
        const rect = img.getBoundingClientRect();
        if (rect.top < window.innerHeight * 1.8) {
          img.loading = 'eager';
        }
      }
      if (img.complete && img.naturalWidth === 0 && img.getAttribute('src')) {
        retryBrokenImage(img);
      }
    });
  };

  // =========================================================================
  // 5. Initialisation modulaire des composants de page (ré-appelée après chaque swap)
  // =========================================================================
  function initPage(root = document) {
    ensureVisibleImagesLoad(root);
    initDrivePreviewGrid(root);

    // 5a. Fallback light-dismiss pour <dialog closedby="any"> sur Safari
    root.querySelectorAll('dialog[closedby="any"]').forEach(bindDialogLightDismiss);

    // 5b. Ouverture générique de modales (<button data-open-dialog="id">)
    root.querySelectorAll('[data-open-dialog]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const dlg = document.getElementById(btn.dataset.openDialog);
        if (dlg && typeof dlg.showModal === 'function') dlg.showModal();
      });
    });

    // 5b-bis. Pré-remplissage doux (nom + WhatsApp) sur les formulaires d'annonces (/logement, /colis, /services)
    root.querySelectorAll('#housing-modal form[method="POST"], #colis-modal form[method="POST"], #service-modal form[method="POST"]').forEach((adForm) => {
      const nameInput = adForm.querySelector('input[name="contact_name"]');
      const waInput = adForm.querySelector('input[name="whatsapp"]');
      try {
        const saved = JSON.parse(localStorage.getItem('anem_student_profile_v1') || '{}');
        if (nameInput && !nameInput.value && saved.full_name) nameInput.value = saved.full_name;
        if (waInput && !waInput.value && saved.whatsapp) waInput.value = saved.whatsapp;
      } catch {}
      adForm.addEventListener('submit', () => {
        try {
          const prev = JSON.parse(localStorage.getItem('anem_student_profile_v1') || '{}');
          const next = {
            ...prev,
            ...(nameInput && nameInput.value.trim() ? { full_name: nameInput.value.trim() } : {}),
            ...(waInput && waInput.value.trim() ? { whatsapp: waInput.value.trim() } : {}),
          };
          localStorage.setItem('anem_student_profile_v1', JSON.stringify(next));
        } catch {}
      });
    });

    // 5c. Modale Détails, Inscription pré-remplie, Badge "Inscrit ✓" & Partage Événements
    const eventsDataEl = root.querySelector('#events-data');
    const eventModal = root.querySelector('#event-modal');
    if (eventsDataEl && eventModal) {
      const STUDENT_PROFILE_KEY = 'anem_student_profile_v1';
      const REGISTERED_EVENTS_KEY = 'anem_registered_events_v1';

      let eventsList = [];
      try { eventsList = JSON.parse(eventsDataEl.textContent || '[]'); } catch { eventsList = []; }
      const eventsMap = new Map(eventsList.map((ev) => [String(ev.id), ev]));

      const loadProfile = () => {
        try { return JSON.parse(window.localStorage.getItem(STUDENT_PROFILE_KEY) || 'null'); } catch { return null; }
      };
      const loadRegistered = () => {
        try {
          const arr = JSON.parse(window.localStorage.getItem(REGISTERED_EVENTS_KEY) || '[]');
          return Array.isArray(arr) ? arr.map(String) : [];
        } catch { return []; }
      };
      const markRegisteredUI = () => {
        const regIds = new Set(loadRegistered());
        root.querySelectorAll('[data-registered-badge]').forEach((badge) => {
          badge.hidden = !regIds.has(String(badge.dataset.registeredBadge));
        });
        root.querySelectorAll('[data-register-cta]').forEach((btn) => {
          if (regIds.has(String(btn.dataset.registerCta))) {
            btn.textContent = 'Inscrit ✓ — Détails';
          }
        });
      };

      markRegisteredUI();

      let activeEventId = '';
      const regForm = document.getElementById('event-register-form');
      const prefillForm = () => {
        const p = loadProfile();
        if (!p || !regForm) return;
        const fields = {
          'ev-fullname': p.full_name,
          'ev-school': p.school,
          'ev-field': p.field_of_study,
          'ev-wa': p.whatsapp,
        };
        let filled = 0;
        Object.entries(fields).forEach(([id, val]) => {
          const el = document.getElementById(id);
          if (el && val && !el.value) {
            el.value = val;
            filled += 1;
          }
        });
        const hint = document.getElementById('event-modal-reg-hint');
        if (hint && filled > 0) {
          hint.textContent = 'Vos coordonnées ont été pré-remplies automatiquement : validez en 1 clic.';
        }
      };

      const openEventModal = (eventId, canRegister) => {
        const ev = eventsMap.get(String(eventId));
        if (!ev) return;
        activeEventId = String(ev.id);

        document.getElementById('event-modal-title').textContent = ev.title;
        document.getElementById('event-modal-date').textContent =
          `${ev.date_fr} • ${ev.start_time || '10:00'} – ${ev.end_time || '13:00'}`;

        const mapsLink = document.getElementById('event-modal-maps');
        mapsLink.textContent = `${ev.location} (Google Maps)`;
        mapsLink.href = ev.maps_url;

        document.getElementById('event-modal-desc').textContent = ev.description;

        const imgWrap = document.getElementById('event-modal-img-wrap');
        const imgEl = document.getElementById('event-modal-img');
        const imgBtn = document.getElementById('event-modal-img-btn');
        if (ev.image_path) {
          imgEl.src = ev.image_path;
          imgEl.alt = ev.title;
          if (imgBtn) {
            imgBtn.dataset.lightboxSrc = ev.image_path;
            imgBtn.dataset.lightboxCaption = `${ev.title} — ${ev.date_fr}`;
          }
          imgWrap.hidden = false;
        } else {
          imgEl.removeAttribute('src');
          imgEl.alt = '';
          imgWrap.hidden = true;
        }

        document.getElementById('event-modal-gcal').href = ev.google_cal_url;
        document.getElementById('event-modal-ics').href = `/evenements/${ev.id}/calendar.ics`;
        const modalShare = document.getElementById('event-modal-share');
        if (modalShare) modalShare.dataset.shareEvent = String(ev.id);

        const regWrap = document.getElementById('event-modal-register-wrap');
        if (canRegister) {
          regForm.action = `/evenements/${ev.id}/inscrire`;
          regWrap.hidden = false;
          prefillForm();
        } else {
          regWrap.hidden = true;
        }
        eventModal.showModal();
      };

      if (eventModal.dataset.closeImgBound !== '1') {
        eventModal.dataset.closeImgBound = '1';
        eventModal.addEventListener('close', () => {
          const modalImg = document.getElementById('event-modal-img');
          if (modalImg) {
            modalImg.removeAttribute('src');
            modalImg.alt = '';
          }
        });
      }

      if (regForm) {
        regForm.addEventListener('submit', () => {
          const profile = {
            full_name: (document.getElementById('ev-fullname')?.value || '').trim(),
            school: (document.getElementById('ev-school')?.value || '').trim(),
            field_of_study: (document.getElementById('ev-field')?.value || '').trim(),
            whatsapp: (document.getElementById('ev-wa')?.value || '').trim(),
          };
          if (profile.full_name && profile.whatsapp) {
            try { window.localStorage.setItem(STUDENT_PROFILE_KEY, JSON.stringify(profile)); } catch {}
          }
          if (activeEventId) {
            const list = loadRegistered();
            if (!list.includes(activeEventId)) {
              list.push(activeEventId);
              try { window.localStorage.setItem(REGISTERED_EVENTS_KEY, JSON.stringify(list.slice(-40))); } catch {}
            }
          }
        });
      }

      root.querySelectorAll('[data-open-event]').forEach((btn) => {
        btn.addEventListener('click', () => {
          openEventModal(btn.dataset.openEvent, btn.dataset.canRegister === '1');
        });
      });

      const hashMatch = window.location.hash.match(/^#event-(\d+)$/);
      if (hashMatch) {
        const trigger = root.querySelector(`[data-open-event="${hashMatch[1]}"]`);
        if (trigger) openEventModal(hashMatch[1], trigger.dataset.canRegister === '1');
      }
    }

    // 5d. Onglets accessibles (Accueil, Guide, Bureau)
    root.querySelectorAll('[role="tablist"]').forEach((tablist) => {
      const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
      if (!tabs.length) return;

      const activateTab = (tab) => {
        tabs.forEach((t) => {
          const selected = t === tab;
          t.setAttribute('aria-selected', String(selected));
          t.classList.toggle('is-active', selected);
          const panel = document.getElementById(t.getAttribute('aria-controls'));
          if (panel) {
            panel.hidden = !selected;
            if (selected) {
              panel.querySelectorAll('img[loading="lazy"]').forEach((img) => {
                img.loading = 'eager';
              });
              ensureVisibleImagesLoad(panel);
            }
          }
        });
        if (tab.dataset.moreTarget) {
          const moreLink = document.getElementById(tab.dataset.moreTarget);
          if (moreLink) {
            if (tab.dataset.moreHref) moreLink.setAttribute('href', tab.dataset.moreHref);
            const span = moreLink.querySelector('span');
            if (span && tab.dataset.moreLabel) span.textContent = tab.dataset.moreLabel;
          }
        }
      };

      tabs.forEach((tab, idx) => {
        tab.addEventListener('click', () => activateTab(tab));
        tab.addEventListener('keydown', (e) => {
          if (e.key === 'ArrowRight') {
            const next = tabs[(idx + 1) % tabs.length];
            activateTab(next);
            next.focus();
          } else if (e.key === 'ArrowLeft') {
            const prev = tabs[(idx - 1 + tabs.length) % tabs.length];
            activateTab(prev);
            prev.focus();
          }
        });
      });
    });

    // 5f. Afficher/Masquer le mot de passe (/admin/login & /admin/settings#securite) + bouton Réessayer (/offline)
    const bindPwdToggle = (btn, input) => {
      if (!btn || !input || btn.dataset.pwdBound === '1') return;
      btn.dataset.pwdBound = '1';
      btn.addEventListener('click', () => {
        const showing = input.type === 'text';
        input.type = showing ? 'password' : 'text';
        btn.setAttribute('aria-pressed', String(!showing));
        btn.textContent = showing ? 'Afficher' : 'Masquer';
      });
    };
    bindPwdToggle(root.querySelector('#toggle-password'), root.querySelector('#login-pass'));
    root.querySelectorAll('[data-toggle-password]').forEach((btn) => {
      const targetId = btn.dataset.togglePassword;
      if (targetId) bindPwdToggle(btn, document.getElementById(targetId));
    });
    root.querySelectorAll('[data-reload-page]').forEach((btn) => {
      if (btn.dataset.reloadBound === '1') return;
      btn.dataset.reloadBound = '1';
      btn.addEventListener('click', () => window.location.reload());
    });

    // 5g. Confirmation des suppressions hors SPA (modale moderne)
    if (!spaEnabled) {
      root.querySelectorAll('form[data-confirm]').forEach((form) => {
        form.addEventListener('submit', async (e) => {
          if (form.dataset.confirmedOnce === '1') return;
          e.preventDefault();
          const ok = await askConfirm(form.dataset.confirm || 'Confirmer cette action ?');
          if (ok) {
            form.dataset.confirmedOnce = '1';
            form.submit();
          }
        });
      });
    }

    // 5h. Aperçu instantané des photos & état des zones d'upload (Logement)
    root.querySelectorAll('input[type="file"][data-upload-status]').forEach((input) => {
      const zone = input.closest('.upload-dropzone');
      const statusEl = document.getElementById(input.dataset.uploadStatus);
      const kind = input.dataset.uploadKind || '';
      const defaultMsg = statusEl ? statusEl.textContent : '';

      input.addEventListener('change', () => {
        const files = Array.from(input.files || []);
        if (zone) {
          zone.classList.remove('has-files', 'has-error');
        }
        if (!files.length) {
          if (statusEl) statusEl.textContent = defaultMsg;
          return;
        }
        if (kind === 'video') {
          const f = files[0];
          const mb = (f.size / (1024 * 1024)).toFixed(1).replace('.', ',');
          if (f.size > 20 * 1024 * 1024) {
            if (zone) zone.classList.add('has-error');
            if (statusEl) {
              statusEl.textContent = `Trop lourde (${mb} Mo > 20 Mo max)`;
              statusEl.title = f.name;
            }
          } else {
            if (zone) zone.classList.add('has-files');
            if (statusEl) {
              statusEl.textContent = `Vidéo prête (${mb} Mo) ✓`;
              statusEl.title = f.name;
            }
          }
        } else {
          const count = Math.min(files.length, 5);
          if (zone) zone.classList.add('has-files');
          if (statusEl) {
            statusEl.textContent =
              files.length > 5
                ? `5 premières photos retenues (sur ${files.length}) ✓`
                : `${count} photo${count > 1 ? 's' : ''} sélectionnée${count > 1 ? 's' : ''} ✓`;
          }
        }
      });
    });

    // 5h-bis. Aperçu instantané universel (photos & vidéos, ajout cumulatif, zoom + retrait 1 clic) avant envoi
    let previewGroupSeq = 0;
    const isImageFile = (f) =>
      Boolean(f && ((f.type || '').startsWith('image/') || /\.(jpe?g|png|webp|gif|bmp|avif)$/i.test(f.name || '')));
    const isVideoFile = (f) =>
      Boolean(f && ((f.type || '').startsWith('video/') || /\.(mp4|m4v|mov|webm|mkv|avi|3gp|3g2|ogv|ogg|mpeg|mpg|wmv|flv|ts|mts|m2ts)$/i.test(f.name || '')));

    root.querySelectorAll('input[type="file"]:not([data-no-auto-preview])').forEach((input) => {
      if (input.dataset.previewBound === '1') return;
      input.dataset.previewBound = '1';

      const uid = `up-prev-${++previewGroupSeq}`;
      let target = input.dataset.previewTarget ? document.getElementById(input.dataset.previewTarget) : null;
      if (!target) {
        target = document.createElement('div');
        target.className = 'photo-preview-strip photo-preview-strip--auto';
        target.hidden = true;
        const dropzone = input.closest('.upload-dropzone');
        const anchor = dropzone || input;
        anchor.insertAdjacentElement('afterend', target);
      }

      const maxPreview = input.dataset.uploadKind === 'photos' ? 5 : (input.multiple ? 12 : 1);
      let previewUrls = [];
      let keptFiles = [];
      let internalChange = false;

      const clearUrls = () => {
        previewUrls.forEach((u) => URL.revokeObjectURL(u));
        previewUrls = [];
      };

      const fileSig = (f) => `${f.name}:${f.size}:${f.lastModified}`;

      const syncInputFiles = (fileList) => {
        keptFiles = fileList.slice();
        internalChange = true;
        if (typeof DataTransfer !== 'undefined') {
          const dt = new DataTransfer();
          keptFiles.forEach((file) => dt.items.add(file));
          input.files = dt.files;
        } else if (!keptFiles.length) {
          input.value = '';
        }
        input.dispatchEvent(new Event('change', { bubbles: true }));
        internalChange = false;
      };

      const removeFileAt = (removeIdx) => {
        const next = Array.from(input.files || []).filter((_, idx) => idx !== removeIdx);
        syncInputFiles(next);
      };

      const clearAllFiles = () => {
        syncInputFiles([]);
      };

      const renderPreview = () => {
        clearUrls();
        target.textContent = '';
        const allFiles = Array.from(input.files || []);
        const shown = allFiles.slice(0, maxPreview);
        const single = shown.length === 1 && !input.multiple;
        target.classList.toggle('photo-preview-strip--single', single);

        if (!shown.length) {
          target.hidden = true;
          return;
        }

        // Si un fichier de remplacement est choisi dans un formulaire d'édition, décoche « Retirer la photo actuelle »
        const ownerForm = input.closest('form');
        if (ownerForm && !input.multiple && allFiles.length > 0) {
          const rmBox = ownerForm.querySelector('input[data-remove-existing-single]');
          if (rmBox && rmBox.checked) {
            rmBox.checked = false;
            rmBox.dispatchEvent(new Event('change', { bubbles: true }));
          }
        }

        shown.forEach((file, idx) => {
          const isImg = isImageFile(file);
          const isVid = isVideoFile(file);
          if (!isImg && !isVid) return;

          const blobUrl = URL.createObjectURL(file);
          previewUrls.push(blobUrl);

          const card = document.createElement('div');
          card.className = 'upload-preview-card';

          const thumbBtn = document.createElement('button');
          thumbBtn.type = 'button';
          thumbBtn.className = 'upload-preview-thumb';
          thumbBtn.dataset.lightboxSrc = blobUrl;
          thumbBtn.dataset.lightboxType = isVid ? 'video' : 'image';
          thumbBtn.dataset.lightboxCaption = `Aperçu avant envoi — ${file.name}`;
          thumbBtn.dataset.lightboxGroup = uid;
          thumbBtn.setAttribute('aria-label', `Voir l'aperçu de ${file.name}`);

          if (isVid) {
            const vid = document.createElement('video');
            vid.src = blobUrl;
            vid.muted = true;
            vid.playsInline = true;
            vid.preload = 'metadata';
            thumbBtn.appendChild(vid);

            const play = document.createElement('span');
            play.className = 'upload-preview-play';
            play.setAttribute('aria-hidden', 'true');
            const circle = document.createElement('span');
            circle.textContent = '▶';
            play.appendChild(circle);
            thumbBtn.appendChild(play);
          } else {
            const img = document.createElement('img');
            img.src = blobUrl;
            img.alt = `Aperçu : ${file.name}`;
            thumbBtn.appendChild(img);
          }

          const tag = document.createElement('span');
          tag.className = 'upload-preview-tag';
          tag.textContent = isVid ? `Vidéo • ${formatBytesFr(file.size)}` : 'Voir';
          thumbBtn.appendChild(tag);

          const remBtn = document.createElement('button');
          remBtn.type = 'button';
          remBtn.className = 'upload-preview-remove';
          remBtn.setAttribute('aria-label', `Retirer ${file.name}`);
          remBtn.title = 'Retirer ce fichier';
          remBtn.innerHTML = '&times;';
          remBtn.addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            removeFileAt(idx);
          });

          card.append(thumbBtn, remBtn);
          target.appendChild(card);
        });

        const extra = allFiles.length - shown.length;
        if (extra > 0) {
          const more = document.createElement('div');
          more.className = 'upload-preview-more';
          more.textContent = `+${extra}`;
          target.appendChild(more);
        }

        if (target.children.length > 0) {
          const bar = document.createElement('div');
          bar.className = 'upload-preview-bar';

          const info = document.createElement('span');
          const strong = document.createElement('strong');
          const hasVid = allFiles.some(isVideoFile);
          const hasImg = allFiles.some(isImageFile);
          if (allFiles.length === 1) {
            strong.textContent = hasVid ? '1 vidéo prête' : '1 photo prête';
          } else if (hasVid && hasImg) {
            strong.textContent = `${allFiles.length} fichiers prêts`;
          } else {
            strong.textContent = `${allFiles.length} photos prêtes`;
          }
          info.append(strong, document.createTextNode(' — cliquez pour agrandir ou × pour retirer'));

          const clearBtn = document.createElement('button');
          clearBtn.type = 'button';
          clearBtn.className = 'btn btn-danger-ghost btn-xs';
          clearBtn.textContent = allFiles.length > 1 ? 'Tout retirer' : 'Retirer';
          clearBtn.addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            clearAllFiles();
          });

          bar.append(info, clearBtn);
          target.appendChild(bar);
        }

        target.hidden = target.children.length === 0;
      };

      input.addEventListener('change', () => {
        if (!internalChange) {
          const picked = Array.from(input.files || []);
          if (input.multiple && keptFiles.length > 0 && picked.length > 0 && typeof DataTransfer !== 'undefined') {
            const seen = new Set(keptFiles.map(fileSig));
            const merged = keptFiles.slice();
            picked.forEach((f) => {
              const s = fileSig(f);
              if (!seen.has(s) && merged.length < maxPreview) {
                seen.add(s);
                merged.push(f);
              }
            });
            keptFiles = merged;
            internalChange = true;
            const dt = new DataTransfer();
            keptFiles.forEach((f) => dt.items.add(f));
            input.files = dt.files;
            input.dispatchEvent(new Event('change', { bubbles: true }));
            internalChange = false;
            return;
          } else {
            keptFiles = picked.slice(0, maxPreview);
          }
        }
        renderPreview();
      });

      const ownerForm = input.closest('form');
      if (ownerForm) {
        ownerForm.addEventListener('reset', () => {
          keptFiles = [];
          window.setTimeout(renderPreview, 0);
        });
      }
    });

    // 5h-ter. Bascule « Retirer / Annuler » sur les médias existants dans les formulaires d'édition
    root.querySelectorAll('input[data-remove-existing]').forEach((cb) => {
      if (cb.dataset.removeBound === '1') return;
      cb.dataset.removeBound = '1';
      const syncCard = () => {
        const card = cb.closest('.existing-media-card');
        if (card) card.classList.toggle('is-marked-remove', cb.checked);
        const labelSpan = cb.closest('.existing-media-toggle')?.querySelector('[data-toggle-label]');
        if (labelSpan) {
          labelSpan.textContent = cb.checked ? 'Annuler' : 'Retirer';
        }
      };
      cb.addEventListener('change', syncCard);
      syncCard();
    });

    // Synchronise le titre local de « Mes annonces » après une modification via lien privé
    const manageSync = root.querySelector('[data-manage-sync]');
    if (manageSync) {
      const mod = manageSync.dataset.adModule || '';
      const id = manageSync.dataset.adId || '';
      const title = manageSync.dataset.adTitle || '';
      if (mod && id && title) {
        const saved = loadMyAds();
        let changed = false;
        saved.forEach((entry) => {
          if (String(entry.module) === String(mod) && String(entry.id) === String(id) && entry.title !== title) {
            entry.title = title;
            changed = true;
          }
        });
        if (changed) saveMyAds(saved);
      }
    }

    // Modale d'édition rapide d'un membre (/admin/members)
    const editMemberDialog = root.querySelector('#edit-member-modal');
    if (editMemberDialog) {
      bindDialogLightDismiss(editMemberDialog);
      const editForm = editMemberDialog.querySelector('#edit-member-form');
      root.querySelectorAll('[data-edit-member]').forEach((btn) => {
        btn.addEventListener('click', () => {
          if (!editForm) return;
          editForm.action = `/admin/members/${btn.dataset.editMember}/update`;
          const titleEl = editMemberDialog.querySelector('#edit-member-title');
          if (titleEl) {
            const code = btn.dataset.memberCode || '';
            titleEl.textContent = code ? `Modifier la fiche · ${code}` : 'Modifier la fiche';
          }
          const setVal = (sel, val) => {
            const el = editForm.querySelector(sel);
            if (el) el.value = val || '';
          };
          setVal('#em-name', btn.dataset.memberName);
          setVal('#em-status', btn.dataset.memberStatus || 'Étudiant');
          setVal('#em-housing', btn.dataset.memberHousing || '');
          setVal('#em-district', btn.dataset.memberDistrict);
          setVal('#em-email', btn.dataset.memberEmail);
          setVal('#em-school', btn.dataset.memberSchool);
          setVal('#em-field', btn.dataset.memberField);
          setVal('#em-wa', btn.dataset.memberWa);
          editMemberDialog.showModal();
          editForm.querySelector('#em-name')?.focus();
        });
      });
    }

    // 5i. Validation légère du numéro WhatsApp (+212, 06/07, +227) avant envoi
    root.querySelectorAll('input[data-validate-wa]').forEach((input) => {
      const errId = input.getAttribute('aria-describedby');
      const errEl = errId ? document.getElementById(errId) : null;
      let touched = false;

      const checkWa = (showError) => {
        const raw = (input.value || '').trim();
        const digits = raw.replace(/\D+/g, '');
        const valid =
          digits.length >= 8 &&
          digits.length <= 15 &&
          !/[a-zA-Z]/.test(raw);
        if (!raw) {
          input.setCustomValidity('');
          input.classList.remove('is-invalid');
          if (errEl) errEl.hidden = true;
          return true;
        }
        if (!valid) {
          const msg = 'Numéro WhatsApp incomplet (ex. +212 6XX XXX XXX ou +227 XX XX XX XX).';
          input.setCustomValidity(msg);
          if (showError) {
            input.classList.add('is-invalid');
            if (errEl) {
              errEl.textContent = msg;
              errEl.hidden = false;
            }
          }
          return false;
        }
        input.setCustomValidity('');
        input.classList.remove('is-invalid');
        if (errEl) errEl.hidden = true;
        return true;
      };

      input.addEventListener('blur', () => {
        touched = true;
        checkWa(true);
      });
      input.addEventListener('input', () => {
        if (touched || input.classList.contains('is-invalid')) checkWa(true);
        else checkWa(false);
      });
      const parentForm = input.closest('form');
      if (parentForm) {
        parentForm.addEventListener('submit', (e) => {
          touched = true;
          if (!checkWa(true)) {
            e.preventDefault();
            e.stopImmediatePropagation();
            input.focus();
          }
        }, true);
      }
    });

    // 5j. Filtre rapide Bureau (Tout le bureau / Contact WhatsApp direct)
    const bureauFilterBtns = Array.from(root.querySelectorAll('[data-bureau-filter]'));
    if (bureauFilterBtns.length) {
      const members = Array.from(root.querySelectorAll('[data-bureau-member]'));
      bureauFilterBtns.forEach((btn) => {
        btn.addEventListener('click', () => {
          const mode = btn.dataset.bureauFilter;
          bureauFilterBtns.forEach((b) => {
            const active = b === btn;
            b.classList.toggle('is-active', active);
            b.setAttribute('aria-pressed', String(active));
          });
          members.forEach((card) => {
            card.hidden = mode === 'wa' && card.dataset.hasWa !== '1';
          });
        });
      });
    }

    // 5k. Boîte à idées : compteur de caractères & placeholder dynamique selon catégorie
    const fbMsg = root.querySelector('#fb-msg');
    const fbCount = root.querySelector('#fb-msg-count');
    if (fbMsg) {
      const updateCount = () => {
        if (fbCount) fbCount.textContent = `${fbMsg.value.length} / ${fbMsg.maxLength || 1500}`;
      };
      fbMsg.addEventListener('input', updateCount);
      updateCount();

      root.querySelectorAll('input[name="category"]').forEach((radio) => {
        radio.addEventListener('change', () => {
          if (!radio.checked) return;
          fbMsg.placeholder =
            radio.value === 'signalement'
              ? 'Décrivez la situation ou la difficulté rencontrée afin que le bureau puisse vous aider...'
              : "Partagez votre idée d'activité, d'atelier ou d'amélioration pour la communauté...";
        });
      });
    }

    // 5l. Bouton "Copier" en 1 clic
    root.querySelectorAll('[data-copy]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const raw = btn.dataset.copy || '';
        const text = raw === '__CURRENT_URL__' ? window.location.href : raw;
        if (!text) return;
        const label = btn.querySelector('span');
        const original = label ? label.textContent : btn.textContent;
        const ok = await copyTextReliable(text);
        if (label) {
          label.textContent = 'Copié ✓';
          window.setTimeout(() => { label.textContent = original; }, 1800);
        } else if (ok) {
          btn.textContent = 'Copié ✓';
          window.setTimeout(() => { btn.textContent = original; }, 1800);
        }
        if (ok) {
          showToast('Copié dans le presse-papiers.', 'success', { title: 'Copié', duration: 2600 });
        }
      });
    });

    // 5m. Synchronisation « Mes annonces » locales (/logement, /colis, /services)
    syncRemovedFromUrl();
    renderMyAdsBars(root);

    // 5n. Carrousels horizontaux auto-défilants sur mobile (Événements, Logements, Photos)
    root.querySelectorAll('[data-mobile-carousel]').forEach((track) => {
      if (track.dataset.carouselBound === '1') return;
      track.dataset.carouselBound = '1';

      const slides = Array.from(track.children);
      if (slides.length < 2) return;

      const intervalMs = Math.max(2500, Number(track.dataset.mobileCarousel || 4500));
      const dotsWrap = track.nextElementSibling && track.nextElementSibling.hasAttribute('data-carousel-dots')
        ? track.nextElementSibling
        : null;
      const dots = [];
      let activeIdx = 0;
      let pausedUntil = 0;
      let isInView = true;

      const setActiveDot = (idx) => {
        activeIdx = Math.max(0, Math.min(slides.length - 1, idx));
        dots.forEach((dot, i) => {
          if (i === activeIdx) dot.setAttribute('aria-current', 'true');
          else dot.removeAttribute('aria-current');
        });
      };

      const scrollToSlide = (idx, behavior = 'smooth') => {
        const target = slides[idx];
        if (!target) return;
        const targetLeft = Math.max(0, target.offsetLeft - track.offsetLeft);
        track.scrollTo({ left: targetLeft, behavior });
        setActiveDot(idx);
      };

      if (dotsWrap) {
        dotsWrap.textContent = '';
        slides.forEach((_, idx) => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'carousel-dot';
          btn.setAttribute('aria-label', `Élément ${idx + 1} sur ${slides.length}`);
          if (idx === 0) btn.setAttribute('aria-current', 'true');
          btn.addEventListener('click', () => {
            pausedUntil = Date.now() + 7000;
            scrollToSlide(idx, 'smooth');
          });
          dotsWrap.appendChild(btn);
          dots.push(btn);
        });
      }

      // Synchronisation native via scrollsnapchange (Chrome/Edge) + repli IntersectionObserver (Safari/Firefox)
      if ('onscrollsnapchange' in HTMLElement.prototype) {
        track.addEventListener('scrollsnapchange', (ev) => {
          const idx = slides.indexOf(ev.snapTargetInline);
          if (idx >= 0) setActiveDot(idx);
        });
      } else if ('IntersectionObserver' in window) {
        const snapObs = new IntersectionObserver(
          (entries) => {
            entries.forEach((en) => {
              if (en.isIntersecting && en.intersectionRatio >= 0.6) {
                const idx = slides.indexOf(en.target);
                if (idx >= 0) setActiveDot(idx);
              }
            });
          },
          { root: track, threshold: [0.6] },
        );
        slides.forEach((s) => snapObs.observe(s));
      }

      // Pause automatique au toucher / survol / focus clavier
      const pauseInteraction = (ms = 6500) => {
        pausedUntil = Date.now() + ms;
      };
      track.addEventListener('touchstart', () => pauseInteraction(7000), { passive: true });
      track.addEventListener('pointerdown', () => pauseInteraction(7000), { passive: true });
      track.addEventListener('pointerenter', () => pauseInteraction(5000), { passive: true });
      track.addEventListener('focusin', () => pauseInteraction(8000));

      // Pause si le carrousel est hors de l'écran
      let viewObs = null;
      if ('IntersectionObserver' in window) {
        viewObs = new IntersectionObserver(
          (entries) => {
            const en = entries[entries.length - 1];
            if (en) isInView = en.isIntersecting;
          },
          { threshold: 0.25 },
        );
        viewObs.observe(track);
      }

      // Auto-défilement doux uniquement sur mobile (quand la piste déborde horizontalement) et hors mouvement réduit
      const reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (!reducedMotion) {
        const timerId = window.setInterval(() => {
          if (!track.isConnected) {
            window.clearInterval(timerId);
            if (viewObs) viewObs.disconnect();
            return;
          }
          if (document.visibilityState !== 'visible' || !isInView || Date.now() < pausedUntil) return;
          if (track.closest('[hidden]')) return;
          if (track.scrollWidth <= track.clientWidth + 12) return;
          const nextIdx = (activeIdx + 1) % slides.length;
          scrollToSlide(nextIdx, 'smooth');
        }, intervalMs);
      }
    });

    // 5p. Historique des pages visitées & rendu de la page hors-ligne (/offline)
    recordVisitedPage();
    const offlinePage = root.querySelector('[data-offline-page]');
    if (offlinePage) {
      const listEl = offlinePage.querySelector('#offline-visited-list');
      const badgeEl = offlinePage.querySelector('#offline-visited-badge');
      const draftNote = offlinePage.querySelector('#offline-draft-note');
      const draftCountEl = offlinePage.querySelector('#offline-draft-count');
      const draftsN = countActiveDrafts();
      if (draftNote && draftCountEl && draftsN > 0) {
        draftCountEl.textContent =
          draftsN === 1
            ? '1 brouillon de formulaire est sauvegardé sur cet appareil.'
            : `${draftsN} brouillons de formulaires sont sauvegardés sur cet appareil.`;
        draftNote.hidden = false;
      }

      if (listEl) {
        (async () => {
          const visited = readVisitedPages();
          const visitedMap = new Map(visited.map((v) => [v.path, v]));
          const cachedPaths = new Set();

          if ('caches' in window) {
            try {
              const keys = await window.caches.keys();
              for (const k of keys) {
                const cache = await window.caches.open(k);
                const reqs = await cache.keys();
                for (const r of reqs) {
                  const u = new URL(r.url);
                  if (u.origin !== window.location.origin) continue;
                  const p = u.pathname;
                  if (
                    p === '/offline' ||
                    p.startsWith('/static/') ||
                    p.startsWith('/api/') ||
                    p.startsWith('/admin') ||
                    p.startsWith('/annonce/') ||
                    u.search
                  ) {
                    continue;
                  }
                  cachedPaths.add(p);
                }
              }
            } catch {}
          }

          // Ordonne d'abord les pages effectivement visitées par l'utilisateur (plus récentes en premier), puis les pages pré-cachées
          const ordered = [];
          for (const v of visited) {
            if (cachedPaths.size === 0 || cachedPaths.has(v.path)) {
              ordered.push({ path: v.path, title: v.title, recent: true });
            }
          }
          for (const p of cachedPaths) {
            if (!visitedMap.has(p)) {
              ordered.push({ path: p, title: FRIENDLY_PAGE_TITLES[p] || p, recent: false });
            }
          }

          if (!ordered.length) return;
          listEl.textContent = '';
          const frag = document.createDocumentFragment();
          ordered.slice(0, 12).forEach((item) => {
            const a = document.createElement('a');
            a.href = item.path;
            a.className = 'offline-page-link';
            const st = document.createElement('strong');
            st.textContent = item.title;
            const sp = document.createElement('span');
            sp.textContent = item.recent ? 'Déjà ouverte ✓' : 'Toujours accessible ✓';
            a.append(st, sp);
            frag.appendChild(a);
          });
          listEl.appendChild(frag);
          if (badgeEl) {
            badgeEl.textContent = `${ordered.length} page${ordered.length > 1 ? 's' : ''} prête${ordered.length > 1 ? 's' : ''}`;
          }
        })();
      }
    }

    // 5q. Mémoire automatique des formulaires (brouillons localStorage, 0 perte si coupure ou F5)
    root.querySelectorAll('form').forEach((form) => {
      if (form.dataset.draftBound === '1') return;
      const draftKey = getDraftStorageKey(form);
      if (!draftKey) return;
      const draftFields = Array.from(form.elements || []).filter(isDraftableField);
      if (!draftFields.some((el) => el.tagName === 'TEXTAREA' || (el.tagName === 'INPUT' && !['checkbox', 'radio'].includes((el.type || '').toLowerCase())))) {
        return;
      }
      form.dataset.draftBound = '1';

      const readDraft = () => {
        try {
          const raw = localStorage.getItem(draftKey);
          if (!raw) return null;
          const parsed = JSON.parse(raw);
          if (!parsed || typeof parsed !== 'object' || !parsed.fields) return null;
          if (parsed.ts && Date.now() - Number(parsed.ts) > DRAFT_MAX_AGE_MS) {
            localStorage.removeItem(draftKey);
            return null;
          }
          return parsed;
        } catch {
          return null;
        }
      };

      const saveDraft = () => {
        const fields = {};
        let hasUserContent = false;
        const radioGroups = new Set();
        for (const el of draftFields) {
          const key = el.name || el.id;
          const type = el.tagName === 'INPUT' ? (el.type || 'text').toLowerCase() : el.tagName.toLowerCase();
          if (type === 'radio') {
            if (radioGroups.has(key)) continue;
            radioGroups.add(key);
            const checked = form.querySelector(`input[type="radio"][name="${CSS.escape(el.name)}"]:checked`);
            if (checked) {
              fields[`radio:${key}`] = checked.value;
              if (!checked.defaultChecked) hasUserContent = true;
            }
          } else if (type === 'checkbox') {
            fields[`check:${key}`] = Boolean(el.checked);
            if (el.checked !== el.defaultChecked) hasUserContent = true;
          } else {
            const val = el.value || '';
            fields[`val:${key}`] = val;
            const defVal = el.tagName === 'SELECT'
              ? (Array.from(el.options).find((o) => o.defaultSelected)?.value ?? el.options[0]?.value ?? '')
              : (el.defaultValue || '');
            if (val.trim() !== '' && val !== defVal) {
              hasUserContent = true;
            }
          }
        }
        try {
          if (hasUserContent) {
            localStorage.setItem(draftKey, JSON.stringify({ ts: Date.now(), fields }));
          } else {
            localStorage.removeItem(draftKey);
          }
        } catch {}
      };

      // Restauration automatique si un brouillon existe
      const saved = readDraft();
      if (saved && saved.fields) {
        let restoredAny = false;
        for (const el of draftFields) {
          const key = el.name || el.id;
          const type = el.tagName === 'INPUT' ? (el.type || 'text').toLowerCase() : el.tagName.toLowerCase();
          if (type === 'radio') {
            const targetVal = saved.fields[`radio:${key}`];
            if (typeof targetVal === 'string' && el.value === targetVal && !el.checked) {
              el.checked = true;
              restoredAny = true;
            }
          } else if (type === 'checkbox') {
            const targetChk = saved.fields[`check:${key}`];
            if (typeof targetChk === 'boolean' && el.checked !== targetChk) {
              el.checked = targetChk;
              restoredAny = true;
            }
          } else {
            const targetVal = saved.fields[`val:${key}`];
            if (typeof targetVal === 'string' && targetVal !== el.value) {
              el.value = targetVal;
              restoredAny = true;
            }
          }
        }

        if (restoredAny) {
          // Met à jour compteurs, aperçu Studio Affiches, etc.
          draftFields.forEach((el) => {
            if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
              el.dispatchEvent(new Event('input', { bubbles: true }));
            }
          });
          form.dispatchEvent(new Event('input', { bubbles: true }));
          if (!form.querySelector('.draft-banner')) {
            const banner = document.createElement('div');
            banner.className = 'draft-banner';
            banner.setAttribute('role', 'status');
            banner.innerHTML = '<span>📝 Brouillon mémorisé restauré automatiquement.</span>';
            const clearBtn = document.createElement('button');
            clearBtn.type = 'button';
            clearBtn.className = 'btn btn-ghost-dark btn-xs';
            clearBtn.textContent = 'Effacer';
            clearBtn.addEventListener('click', () => {
              clearFormDraft(form);
              form.reset();
              form.dispatchEvent(new Event('input', { bubbles: true }));
              showToast('Brouillon effacé.', 'info', { title: 'Formulaire' });
            });
            banner.appendChild(clearBtn);
            form.prepend(banner);
          }
        }
      }

      let draftTimer = null;
      const scheduleSave = () => {
        window.clearTimeout(draftTimer);
        draftTimer = window.setTimeout(saveDraft, 220);
      };
      form.addEventListener('input', scheduleSave);
      form.addEventListener('change', scheduleSave);
      form.addEventListener('reset', () => {
        window.clearTimeout(draftTimer);
        clearFormDraft(form);
      });
    });

    // 5o. Studio Affiches Hybride HD (/admin/affiches — chargé à la demande, 0 Ko ailleurs)
    const posterStudio = root.querySelector('#poster-studio');
    if (posterStudio) {
      if (!document.getElementById('poster-studio-fonts')) {
        const fl = document.createElement('link');
        fl.id = 'poster-studio-fonts';
        fl.rel = 'stylesheet';
        fl.href = 'https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,700;9..144,800&family=Plus+Jakarta+Sans:wght@500;600;700;800&display=swap';
        document.head.appendChild(fl);
      }
      if (window.ANEMPosterStudio && typeof window.ANEMPosterStudio.mount === 'function') {
        window.ANEMPosterStudio.mount(posterStudio);
      } else {
        let sc = document.getElementById('poster-studio-script');
        if (!sc) {
          sc = document.createElement('script');
          sc.id = 'poster-studio-script';
          sc.src = '/static/js/poster_studio.js?v=3';
          sc.defer = true;
          document.head.appendChild(sc);
        }
        sc.addEventListener(
          'load',
          () => {
            const liveStudio = document.getElementById('poster-studio');
            if (liveStudio && window.ANEMPosterStudio) {
              window.ANEMPosterStudio.mount(liveStudio);
            }
          },
          { once: true },
        );
      }
    }

    // 5r. Onglets compacts de /admin/settings (sans casser la sauvegarde globale)
    const settingsTabsBar = root.querySelector('[data-settings-tabs]');
    if (settingsTabsBar && settingsTabsBar.dataset.bound !== '1') {
      settingsTabsBar.dataset.bound = '1';
      const tabs = Array.from(settingsTabsBar.querySelectorAll('[data-settings-tab]'));
      const panels = Array.from(root.querySelectorAll('[data-settings-panel]'));
      const saveBar = root.querySelector('[data-settings-save-bar]');
      const activateSettingsTab = (tabName) => {
        tabs.forEach((btn) => {
          const on = btn.dataset.settingsTab === tabName;
          btn.classList.toggle('is-active', on);
          btn.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        panels.forEach((panel) => {
          panel.hidden = panel.dataset.settingsPanel !== tabName;
        });
        if (saveBar) {
          saveBar.hidden = tabName === 'securite';
        }
      };
      tabs.forEach((btn) => {
        btn.addEventListener('click', () => activateSettingsTab(btn.dataset.settingsTab));
      });
      const mainForm = root.querySelector('#settings-main-form');
      if (mainForm) {
        mainForm.addEventListener('invalid', (ev) => {
          const panel = ev.target?.closest?.('[data-settings-panel]');
          if (panel && panel.hidden) {
            activateSettingsTab(panel.dataset.settingsPanel);
          }
        }, true);
      }
      const hash = (window.location.hash || '').replace('#', '');
      if (hash === 'securite' || hash === 'maintenance') {
        activateSettingsTab('securite');
      }
    }

    // 5s. Sélection et actions par lot sur les listes d'annonces admin (Logement, Colis, Services)
    root.querySelectorAll('[data-bulk-scope]').forEach((scope) => {
      if (scope.dataset.bulkBound === '1') return;
      scope.dataset.bulkBound = '1';
      const allBox = scope.querySelector('[data-bulk-all]');
      const itemBoxes = Array.from(scope.querySelectorAll('[data-bulk-item]'));
      const actionsBar = scope.querySelector('[data-bulk-actions]');
      const countEl = scope.querySelector('[data-bulk-count]');
      const bulkForm = scope.querySelector('[data-bulk-form]');
      const actionInput = scope.querySelector('[data-bulk-action-input]');
      const idsHolder = scope.querySelector('[data-bulk-ids-holder]');
      if (!allBox || !itemBoxes.length || !bulkForm || !actionInput || !idsHolder) return;

      const syncBulk = () => {
        const checked = itemBoxes.filter((cb) => cb.checked);
        const n = checked.length;
        if (actionsBar) actionsBar.hidden = n === 0;
        if (countEl) countEl.textContent = `${n} sélectionnée${n > 1 ? 's' : ''}`;
        allBox.checked = n > 0 && n === itemBoxes.length;
        allBox.indeterminate = n > 0 && n < itemBoxes.length;
      };

      allBox.addEventListener('change', () => {
        itemBoxes.forEach((cb) => { cb.checked = allBox.checked; });
        syncBulk();
      });
      itemBoxes.forEach((cb) => cb.addEventListener('change', syncBulk));

      bulkForm.querySelectorAll('[data-bulk-submit]').forEach((btn) => {
        btn.addEventListener('click', () => {
          actionInput.value = btn.dataset.bulkSubmit || '';
          if (btn.dataset.bulkConfirm) {
            bulkForm.dataset.confirm = btn.dataset.bulkConfirm;
          } else {
            delete bulkForm.dataset.confirm;
          }
          idsHolder.textContent = '';
          itemBoxes.filter((cb) => cb.checked).forEach((cb) => {
            const inp = document.createElement('input');
            inp.type = 'hidden';
            inp.name = 'ids';
            inp.value = cb.value;
            idsHolder.appendChild(inp);
          });
        });
      });
    });

    // 5t. Adaptation dynamique des champs sur /recensement selon le statut choisi
    const recForm = root.querySelector('[data-recensement-form]');
    if (recForm && recForm.dataset.statusBound !== '1') {
      recForm.dataset.statusBound = '1';
      const schoolLabel = recForm.querySelector('[data-rec-school-label]');
      const schoolReq = recForm.querySelector('[data-rec-school-req]');
      const schoolInput = recForm.querySelector('#rec-school');
      const fieldLabel = recForm.querySelector('[data-rec-field-label]');
      const fieldReq = recForm.querySelector('[data-rec-field-req]');
      const fieldInput = recForm.querySelector('#rec-field');
      const labelsByStatus = {
        'Étudiant': {
          school: 'École / Faculté',
          schoolPh: 'Ex : FSR, ENSIAS, Sup MTI…',
          field: 'Filière',
          fieldPh: 'Ex : Informatique, Médecine, Droit, Gestion…',
          required: true,
        },
        'Stagiaire': {
          school: "Structure d'accueil / École",
          schoolPh: 'Ex : ONCF, OCP, Cabinet, ENSIAS…',
          field: 'Domaine de stage',
          fieldPh: 'Ex : Développement web, Finance, Génie civil…',
          required: false,
        },
        'Travailleur': {
          school: 'Entreprise / Organisation',
          schoolPh: 'Ex : Bank of Africa, Cabinet, Indépendant…',
          field: 'Métier / Domaine',
          fieldPh: 'Ex : Ingénieur, Comptable, Commerce, Santé…',
          required: false,
        },
        'Autre': {
          school: 'Établissement / Organisation',
          schoolPh: 'Ex : Association, Entreprise…',
          field: 'Activité / Domaine',
          fieldPh: 'Ex : Entrepreneuriat, Recherche…',
          required: false,
        },
      };
      const progressBox = recForm.querySelector('[data-rec-progress]');
      const progressLabel = recForm.querySelector('[data-rec-progress-label]');
      const progressPct = recForm.querySelector('[data-rec-progress-pct]');
      const progressFill = recForm.querySelector('[data-rec-progress-fill]');

      const updateRecProgress = () => {
        if (!progressBox) return;
        const firstVal = (recForm.querySelector('#rec-first')?.value || '').trim();
        const lastVal = (recForm.querySelector('#rec-last')?.value || '').trim();
        const waVal = (recForm.querySelector('#rec-wa')?.value || '').replace(/\D+/g, '');
        const emailEl = recForm.querySelector('#rec-email');
        const emailVal = (emailEl?.value || '').trim();
        const emailOk = Boolean(emailVal && emailEl && emailEl.checkValidity() && emailVal.includes('@') && emailVal.split('@')[1]?.includes('.'));
        const statusChecked = Boolean(recForm.querySelector('input[name="profile_status"]:checked'));
        const housingChecked = Boolean(recForm.querySelector('input[name="housing_type"]:checked'));
        const districtVal = (recForm.querySelector('#rec-district')?.value || '').trim();

        const checks = [
          firstVal.length >= 2,
          lastVal.length >= 2,
          waVal.length >= 8,
          emailOk,
          statusChecked,
          housingChecked,
          districtVal.length >= 2,
        ];
        if (schoolInput && schoolInput.required) {
          checks.push((schoolInput.value || '').trim().length >= 2);
        }
        if (fieldInput && fieldInput.required) {
          checks.push((fieldInput.value || '').trim().length >= 2);
        }

        const total = checks.length;
        const done = checks.filter(Boolean).length;
        const pct = total ? Math.round((done / total) * 100) : 0;
        const complete = done === total && total > 0;

        progressBox.classList.toggle('is-complete', complete);
        if (progressLabel) {
          progressLabel.textContent = complete
            ? `✓ ${done} / ${total} complétés — prêt à valider`
            : `${done} / ${total} complétés`;
        }
        if (progressPct) progressPct.textContent = `${pct} %`;
        if (progressFill) progressFill.style.width = `${pct}%`;
      };

      const syncStatusFields = (status) => {
        const cfg = labelsByStatus[status] || {
          school: 'École / Faculté',
          schoolPh: 'Ex : FSR, ENSIAS, Sup MTI…',
          field: 'Filière',
          fieldPh: 'Ex : Informatique, Médecine, Droit, Gestion…',
          required: false,
        };
        const isReq = Boolean(cfg.required);
        if (schoolLabel) schoolLabel.textContent = cfg.school;
        if (schoolInput) {
          schoolInput.placeholder = cfg.schoolPh;
          schoolInput.required = isReq;
          if (isReq) schoolInput.setAttribute('minlength', '2');
          else schoolInput.removeAttribute('minlength');
        }
        if (schoolReq) {
          schoolReq.textContent = isReq ? '*' : '(optionnel)';
          schoolReq.classList.toggle('muted-small', !isReq);
          schoolReq.setAttribute('aria-hidden', isReq ? 'true' : 'false');
        }
        if (fieldLabel) fieldLabel.textContent = cfg.field;
        if (fieldInput) {
          fieldInput.placeholder = cfg.fieldPh;
          fieldInput.required = isReq;
          if (isReq) fieldInput.setAttribute('minlength', '2');
          else fieldInput.removeAttribute('minlength');
        }
        if (fieldReq) {
          fieldReq.textContent = isReq ? '*' : '(optionnel)';
          fieldReq.classList.toggle('muted-small', !isReq);
          fieldReq.setAttribute('aria-hidden', isReq ? 'true' : 'false');
        }
        updateRecProgress();
      };
      let checkedStatus = '';
      recForm.querySelectorAll('input[name="profile_status"]').forEach((radio) => {
        radio.addEventListener('change', () => {
          if (radio.checked) syncStatusFields(radio.value);
        });
        if (radio.checked) checkedStatus = radio.value;
      });
      syncStatusFields(checkedStatus);

      recForm.addEventListener('input', (e) => {
        const wrap = e.target && e.target.closest ? e.target.closest('.is-missing-focus') : null;
        if (wrap) wrap.classList.remove('is-missing-focus');
        updateRecProgress();
      });
      recForm.addEventListener('change', (e) => {
        const wrap = e.target && e.target.closest ? e.target.closest('.is-missing-focus') : null;
        if (wrap) wrap.classList.remove('is-missing-focus');
        updateRecProgress();
      });
      // Met à jour la jauge si un brouillon local vient d'être restauré
      window.setTimeout(updateRecProgress, 80);

      // Défilement doux automatique vers le premier champ obligatoire manquant
      let invalidCycle = false;
      recForm.addEventListener('invalid', (e) => {
        e.preventDefault();
        if (invalidCycle) return;
        invalidCycle = true;
        window.requestAnimationFrame(() => { invalidCycle = false; });

        const field = e.target;
        const wrap = (field && field.closest) ? (field.closest('.field, .cs-fieldset') || field) : null;
        if (wrap) {
          wrap.scrollIntoView({ behavior: 'smooth', block: 'center' });
          wrap.classList.remove('is-missing-focus');
          void wrap.offsetWidth;
          wrap.classList.add('is-missing-focus');
          window.setTimeout(() => wrap.classList.remove('is-missing-focus'), 2400);
          const lbl = wrap.querySelector('label, legend');
          const cleanName = lbl
            ? lbl.textContent.replace('*', '').replace('(optionnel)', '').trim()
            : 'obligatoire';
          showToast(`Veuillez compléter le champ « ${cleanName} ».`, 'warning', { forceImmediate: true });
        }
        if (field && typeof field.focus === 'function') {
          try { field.focus({ preventScroll: true }); } catch {}
        }
      }, true);
    }

    // 5u. Défilement doux optimisé des photos de la galerie en arrière-plan du hero d'accueil (chargement à la demande)
    const heroSlideBox = root.querySelector('[data-hero-slides]');
    if (heroSlideBox && heroSlideBox.dataset.slidesBound !== '1') {
      heroSlideBox.dataset.slidesBound = '1';
      const slides = Array.from(heroSlideBox.querySelectorAll('.hero-bg-slide'));
      slides.forEach((img) => {
        img.addEventListener('error', () => { img.dataset.broken = '1'; img.classList.remove('is-active'); });
      });
      const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      const saveData = Boolean(navigator.connection && navigator.connection.saveData);
      if (slides.length > 1 && !reduceMotion && !saveData) {
        let curIdx = 0;
        const stepHeroSlide = () => {
          if (!document.body.contains(heroSlideBox)) {
            window.clearInterval(heroTimer);
            return;
          }
          if (document.hidden) return;
          const valid = slides.filter((s) => s.dataset.broken !== '1');
          if (valid.length < 2) return;
          const curPos = valid.indexOf(slides[curIdx]);
          const nextSlide = valid[(curPos + 1) % valid.length];
          const activate = () => {
            if (!document.body.contains(heroSlideBox) || document.hidden || nextSlide.dataset.broken === '1') return;
            slides.forEach((s) => s.classList.remove('is-active'));
            nextSlide.classList.add('is-active');
            curIdx = slides.indexOf(nextSlide);
          };
          if (!nextSlide.getAttribute('src') && nextSlide.dataset.src) {
            nextSlide.src = nextSlide.dataset.src;
            if (typeof nextSlide.decode === 'function') {
              nextSlide.decode().then(activate).catch(activate);
            } else {
              nextSlide.addEventListener('load', activate, { once: true });
            }
          } else {
            activate();
          }
        };
        const heroTimer = window.setInterval(stepHeroSlide, 4800);
      }
    }

    // 5v. Carte membre 3D Recto / Verso + mini-confettis légers sur /recensement?ok=1
    const flipCard = root.querySelector('[data-rec-flip-card]');
    if (flipCard && flipCard.dataset.flipBound !== '1') {
      flipCard.dataset.flipBound = '1';
      const frontFace = flipCard.querySelector('.rec-flip-front');
      const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      let flipTimer = null;
      const toggleFlip = () => {
        if (frontFace) frontFace.style.transform = '';
        if (reduceMotion) {
          const flipped = flipCard.classList.toggle('is-flipped');
          flipCard.setAttribute('aria-pressed', String(flipped));
          return;
        }
        clearTimeout(flipTimer);
        flipCard.classList.add('is-flipping');
        void flipCard.offsetWidth;
        const flipped = flipCard.classList.toggle('is-flipped');
        flipCard.setAttribute('aria-pressed', String(flipped));
        flipTimer = setTimeout(() => {
          flipCard.classList.remove('is-flipping');
        }, 620);
      };
      flipCard.addEventListener('click', (e) => {
        if (e.target && e.target.closest && e.target.closest('button, a')) return;
        toggleFlip();
      });
      flipCard.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          if (e.target && e.target.closest && e.target.closest('button, a')) return;
          e.preventDefault();
          toggleFlip();
        }
      });
      if (frontFace && !reduceMotion && window.matchMedia && window.matchMedia('(hover: hover) and (pointer: fine)').matches) {
        flipCard.addEventListener('pointermove', (e) => {
          if (flipCard.classList.contains('is-flipped') || flipCard.classList.contains('is-flipping')) return;
          const r = flipCard.getBoundingClientRect();
          const px = (e.clientX - r.left) / r.width;
          const py = (e.clientY - r.top) / r.height;
          const rx = (0.5 - py) * 7;
          const ry = (px - 0.5) * 9;
          frontFace.style.transform = `perspective(1100px) rotateX(${rx.toFixed(2)}deg) rotateY(${ry.toFixed(2)}deg)`;
          flipCard.style.setProperty('--mx', `${Math.round(px * 100)}%`);
          flipCard.style.setProperty('--my', `${Math.round(py * 100)}%`);
        });
        flipCard.addEventListener('pointerleave', () => {
          frontFace.style.transform = '';
        });
      }
    }

    const confettiAnchor = root.querySelector('[data-rec-confetti]');
    if (confettiAnchor && confettiAnchor.dataset.burstDone !== '1') {
      confettiAnchor.dataset.burstDone = '1';
      const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (!reduceMotion) {
        const colors = ['#E05206', '#15803D', '#F59E0B', '#34D399', '#FFFFFF'];
        for (let i = 0; i < 14; i += 1) {
          const dot = document.createElement('span');
          dot.className = 'rec-confetti-dot';
          const angle = (Math.PI * 2 * i) / 14 + (i % 2 ? 0.14 : -0.1);
          const dist = 36 + (i % 4) * 12;
          dot.style.setProperty('--tx', `${Math.round(Math.cos(angle) * dist)}px`);
          dot.style.setProperty('--ty', `${Math.round(Math.sin(angle) * dist - 6)}px`);
          dot.style.setProperty('--rot', `${(i % 2 ? 1 : -1) * (90 + i * 15)}deg`);
          dot.style.background = colors[i % colors.length];
          confettiAnchor.appendChild(dot);
          window.setTimeout(() => dot.remove(), 1050);
        }
      }
    }
  }

  // =========================================================================
  // 5bis. Visionneuse universelle Photos & Vidéos (toutes pages + admin)
  // =========================================================================
  const mvDialog = document.getElementById('media-viewer-dialog');
  if (mvDialog) {
    const mvTitle = mvDialog.querySelector('#mv-title');
    const mvCaptionFull = mvDialog.querySelector('#mv-caption-full');
    const mvCounter = mvDialog.querySelector('#mv-counter');
    const mvWa = mvDialog.querySelector('#mv-wa');
    const mvWaLabel = mvDialog.querySelector('#mv-wa-label');
    const mvZoomBtn = mvDialog.querySelector('#mv-zoom');
    const mvZoomLabel = mvDialog.querySelector('#mv-zoom-label');
    const mvRotateBtn = mvDialog.querySelector('#mv-rotate');
    const mvFsBtn = mvDialog.querySelector('#mv-fullscreen');
    const mvShareBtn = mvDialog.querySelector('#mv-share');
    const mvDownload = mvDialog.querySelector('#mv-download');
    const mvStage = mvDialog.querySelector('#mv-stage');
    const mvAmbient = mvDialog.querySelector('#mv-ambient');
    const mvImg = mvDialog.querySelector('#mv-img');
    const mvVideo = mvDialog.querySelector('#mv-video');
    const mvPrev = mvDialog.querySelector('#mv-prev');
    const mvNext = mvDialog.querySelector('#mv-next');

    let mvItems = [];
    let mvIndex = 0;
    let isZoomed = false;
    let videoRotation = 0;

    const applyVideoRotation = () => {
      if (!mvVideo) return;
      const deg = ((videoRotation % 360) + 360) % 360;
      if (deg === 0) {
        mvVideo.style.transform = '';
        return;
      }
      let scale = 1;
      if ((deg === 90 || deg === 270) && mvStage) {
        const vw = mvVideo.offsetWidth || 1;
        const vh = mvVideo.offsetHeight || 1;
        const availW = Math.max(160, mvStage.clientWidth - 28);
        const availH = Math.max(160, mvStage.clientHeight - 28);
        scale = Math.min(availW / vh, availH / vw, 1);
      }
      mvVideo.style.transform = scale < 0.99 ? `rotate(${deg}deg) scale(${scale.toFixed(3)})` : `rotate(${deg}deg)`;
    };

    const resetVideoRotation = () => {
      videoRotation = 0;
      if (mvVideo) mvVideo.style.transform = '';
    };

    const setAmbientBackdrop = (posterUrl) => {
      if (!mvAmbient) return;
      if (posterUrl) {
        mvAmbient.style.backgroundImage = `url("${posterUrl.replace(/"/g, '\\"')}")`;
        mvAmbient.classList.remove('is-fallback');
        mvAmbient.hidden = false;
      } else {
        mvAmbient.style.backgroundImage = '';
        mvAmbient.classList.add('is-fallback');
        mvAmbient.hidden = false;
      }
    };

    const clearAmbientBackdrop = () => {
      if (!mvAmbient) return;
      mvAmbient.hidden = true;
      mvAmbient.style.backgroundImage = '';
      mvAmbient.classList.remove('is-fallback');
    };

    const resetZoom = () => {
      isZoomed = false;
      if (mvStage) {
        mvStage.classList.remove('is-zoomed');
        mvStage.scrollTop = 0;
        mvStage.scrollLeft = 0;
      }
      if (mvZoomBtn) mvZoomBtn.setAttribute('aria-pressed', 'false');
      if (mvZoomLabel) mvZoomLabel.textContent = 'Zoom';
    };

    const toggleZoom = () => {
      if (!mvImg || mvImg.hidden || !mvStage) return;
      isZoomed = !isZoomed;
      mvStage.classList.toggle('is-zoomed', isZoomed);
      if (mvZoomBtn) mvZoomBtn.setAttribute('aria-pressed', String(isZoomed));
      if (mvZoomLabel) mvZoomLabel.textContent = isZoomed ? 'Réduire' : 'Zoom';
      if (isZoomed) {
        window.requestAnimationFrame(() => {
          mvStage.scrollLeft = Math.max(0, (mvStage.scrollWidth - mvStage.clientWidth) / 2);
          mvStage.scrollTop = Math.max(0, (mvStage.scrollHeight - mvStage.clientHeight) / 2);
        });
      }
    };

    const stopVideo = () => {
      resetVideoRotation();
      if (mvVideo) {
        mvVideo.pause();
        mvVideo.removeAttribute('src');
        mvVideo.removeAttribute('poster');
        mvVideo.load();
      }
    };

    const pausePageVideos = () => {
      document.querySelectorAll('video').forEach((v) => {
        if (v !== mvVideo && !v.paused) {
          try { v.pause(); } catch {}
        }
      });
    };

    const renderMediaSlide = (idx) => {
      if (!mvItems.length) return;
      stopVideo();
      resetZoom();
      mvIndex = (idx + mvItems.length) % mvItems.length;
      const item = mvItems[mvIndex];
      const isVideo = item.type === 'video';

      if (mvTitle) mvTitle.textContent = item.caption || '';
      if (mvCaptionFull) {
        mvCaptionFull.textContent = item.caption || '';
        mvCaptionFull.hidden = !item.caption;
      }
      if (mvCounter) {
        if (mvItems.length > 1 || isVideo) {
          mvCounter.textContent = `${mvIndex + 1} / ${mvItems.length} • ${isVideo ? 'Vidéo' : 'Photo'}`;
          mvCounter.hidden = false;
        } else {
          mvCounter.hidden = true;
        }
      }
      const isLocalBlob = String(item.src || '').startsWith('blob:');
      if (mvDownload) {
        mvDownload.href = item.src;
        mvDownload.hidden = isLocalBlob;
      }
      if (mvShareBtn) {
        mvShareBtn.dataset.shareMedia = item.caption || 'Souvenir ANEM Rabat';
        mvShareBtn.hidden = isLocalBlob;
      }

      if (isVideo) {
        mvImg.hidden = true;
        mvImg.removeAttribute('src');
        if (item.poster) {
          mvVideo.poster = item.poster;
        } else {
          mvVideo.removeAttribute('poster');
        }
        mvVideo.src = item.src;
        mvVideo.hidden = false;
        setAmbientBackdrop(item.poster || '');
        if (mvZoomBtn) mvZoomBtn.hidden = true;
        if (mvRotateBtn) mvRotateBtn.hidden = false;
        mvVideo.play().catch(() => {});
      } else {
        mvVideo.hidden = true;
        clearAmbientBackdrop();
        mvImg.src = item.src;
        mvImg.alt = item.caption || 'Photo agrandie';
        mvImg.hidden = false;
        if (mvZoomBtn) mvZoomBtn.hidden = false;
        if (mvRotateBtn) mvRotateBtn.hidden = true;
      }

      const multi = mvItems.length > 1;
      if (mvPrev) mvPrev.hidden = !multi;
      if (mvNext) mvNext.hidden = !multi;
    };

    const openMediaViewer = (items, startIndex = 0, options = {}) => {
      if (!items || !items.length) return;
      pausePageVideos();
      mvItems = items;
      if (mvWa) {
        if (options.waUrl) {
          mvWa.href = options.waUrl;
          if (mvWaLabel) mvWaLabel.textContent = options.waLabel || "Contacter l'annonceur";
          mvWa.hidden = false;
        } else {
          mvWa.hidden = true;
        }
      }
      renderMediaSlide(startIndex);
      if (!mvDialog.open) mvDialog.showModal();
    };

    // Modale légère de signalement (Logement, Colis, Services)
    const reportDialog = document.getElementById('report-ad-modal');
    const reportForm = document.getElementById('report-ad-form');
    const reportSub = document.getElementById('report-modal-sub');
    const reportReason = document.getElementById('report-reason');
    const reportCancel = document.getElementById('report-cancel-btn');
    if (reportDialog) bindDialogLightDismiss(reportDialog);
    if (reportCancel && reportDialog) {
      reportCancel.addEventListener('click', () => reportDialog.close());
    }
    if (reportDialog && reportReason) {
      reportDialog.querySelectorAll('[data-report-preset]').forEach((chip) => {
        chip.addEventListener('click', () => {
          const preset = chip.dataset.reportPreset || '';
          reportReason.value = preset;
          reportDialog.querySelectorAll('[data-report-preset]').forEach((c) => {
            c.classList.toggle('is-active', c === chip);
          });
        });
      });
    }

    // Délégation globale unique : partages WhatsApp, signalement & ouverture visionneuse (toutes pages + SPA)
    document.addEventListener('click', (e) => {
      const reportBtn = e.target.closest('[data-report-action]');
      if (reportBtn && reportDialog && reportForm) {
        reportForm.setAttribute('action', reportBtn.dataset.reportAction || '');
        if (reportSub) reportSub.textContent = reportBtn.dataset.reportTitle || '';
        if (reportReason) {
          reportReason.value = '';
          reportReason.placeholder =
            reportBtn.dataset.reportHint || 'Ajoutez un détail si nécessaire...';
        }
        reportDialog.querySelectorAll('[data-report-preset]').forEach((c) => c.classList.remove('is-active'));
        reportDialog.showModal();
        return;
      }

      const colisShare = e.target.closest('[data-share-colis]');
      if (colisShare) {
        const { shareColis: id, shareTitle = 'Annonce Colis', shareRoute = '', shareDate = '', sharePrice = '' } =
          colisShare.dataset;
        const shareUrl = `${window.location.origin}/colis?id=${encodeURIComponent(id)}#colis-${id}`;
        const meta = `${shareRoute}${shareDate ? ' • ' + shareDate : ''}${sharePrice ? ' • ' + sharePrice : ''}`;
        shareItem({
          title: `Colis / Kilos ANEM Rabat — ${shareTitle}`,
          subtitle: meta || shareTitle,
          text: `${shareTitle} (${meta})`,
          url: shareUrl,
          waLines: [
            `*Colis / Kilos ANEM Rabat*`,
            shareTitle,
            meta,
            '',
            `Voir l'annonce : ${shareUrl}`,
          ],
        });
        return;
      }

      const svcShare = e.target.closest('[data-share-service]');
      if (svcShare) {
        const { shareService: id, shareTitle = 'Service étudiant', shareCat = '', shareDistrict = '', sharePrice = '' } =
          svcShare.dataset;
        const shareUrl = `${window.location.origin}/services?id=${encodeURIComponent(id)}#service-${id}`;
        const meta = `${shareDistrict}${sharePrice ? ' • ' + sharePrice : ''}`;
        shareItem({
          title: `${shareTitle} — Service ANEM Rabat`,
          subtitle: `${shareCat || 'Service'} · ${meta}`,
          text: `${shareTitle} (${shareCat || 'Service'} — ${meta})`,
          url: shareUrl,
          waLines: [
            `*Service ANEM Rabat — ${shareCat || 'Communauté'}*`,
            shareTitle,
            meta,
            '',
            `Contacter via ANEM Rabat : ${shareUrl}`,
          ],
        });
        return;
      }

      const mediaShare = e.target.closest('[data-share-media]');
      if (mediaShare) {
        const caption = (mediaShare.dataset.shareMedia || 'ANEM Rabat').trim();
        const url = `${window.location.origin}${mediaShare.dataset.shareUrl || '/galerie'}`;
        shareItem({
          title: `ANEM Rabat — ${caption}`,
          subtitle: caption,
          text: caption,
          url,
          waLines: ['*ANEM Rabat*', caption, '', `Consulter sur le site : ${url}`],
        });
        return;
      }

      const evShareBtn = e.target.closest('[data-share-event]');
      if (evShareBtn) {
        const evId = evShareBtn.dataset.shareEvent;
        const dataEl = document.getElementById('events-data');
        if (!evId || !dataEl) return;
        let list = [];
        try { list = JSON.parse(dataEl.textContent || '[]'); } catch { list = []; }
        const ev = list.find((x) => String(x.id) === String(evId));
        if (!ev) return;
        const shareUrl = `${window.location.origin}/evenements?id=${encodeURIComponent(ev.id)}#event-${ev.id}`;
        shareItem({
          title: `ANEM Rabat — ${ev.title}`,
          subtitle: `${ev.date_fr} · ${ev.location}`,
          text: `${ev.title} — ${ev.date_fr} à ${ev.location}`,
          url: shareUrl,
          waLines: [
            `*ANEM Rabat — ${ev.title}*`,
            `📅 ${ev.date_fr} • ${ev.start_time || '10:00'} – ${ev.end_time || '13:00'}`,
            `📍 ${ev.location}`,
            ev.maps_url ? `🗺️ Itinéraire : ${ev.maps_url}` : '',
            '',
            `Détails & inscription rapide : ${shareUrl}`,
          ],
        });
        return;
      }

      const shareBtn = e.target.closest('[data-share-housing]');
      if (shareBtn) {
        const { shareHousing: id, shareTitle = 'Logement étudiant', shareDistrict = 'Rabat', sharePrice = '', shareType = '', shareCible = '', shareBail } = shareBtn.dataset;
        const bail = shareBail === '1' ? ' • Bail légalisable' : '';
        const shareUrl = `${window.location.origin}/logement?id=${encodeURIComponent(id)}#logement-${id}`;
        const meta = `${shareType}${shareCible ? ' (' + shareCible + ')' : ''} • ${sharePrice} DH/mois${bail}`;
        shareItem({
          title: `${shareTitle} — ${sharePrice} DH/mois (${shareDistrict})`,
          subtitle: `${shareDistrict} · ${sharePrice} DH/mois`,
          text: `${shareTitle} (${shareDistrict} — ${meta})`,
          url: shareUrl,
          waLines: [
            `*Logement ANEM Rabat — ${shareDistrict}*`,
            shareTitle,
            meta,
            '',
            `Voir l'annonce et contacter l'annonceur : ${shareUrl}`,
          ],
        });
        return;
      }

      const housingBtn = e.target.closest('[data-open-housing-media]');
      if (housingBtn) {
        const dataEl = document.getElementById('housing-listings-data');
        if (!dataEl) return;
        let listings = [];
        try { listings = JSON.parse(dataEl.textContent || '[]'); } catch { listings = []; }
        const item = listings.find((x) => String(x.id) === String(housingBtn.dataset.openHousingMedia));
        if (!item || !item.media || !item.media.length) return;
        const slides = item.media.map((m) => ({
          src: m.file_path,
          type: m.media_type === 'video' ? 'video' : 'image',
          poster: m.poster_path || '',
          caption: `${item.title} — ${item.price_dh} DH/mois (${item.district})`,
        }));
        openMediaViewer(slides, 0, {
          waUrl: item.whatsapp_url,
          waLabel: item.contact_name ? `Contacter ${item.contact_name}` : "Contacter l'annonceur",
        });
        return;
      }

      const trigger = e.target.closest('[data-lightbox-src]');
      if (!trigger) return;
      const src = trigger.dataset.lightboxSrc;
      if (!src) return;
      const group = trigger.dataset.lightboxGroup || '';
      let groupEls = [trigger];
      if (group) {
        const seenSrc = new Set();
        groupEls = Array.from(document.querySelectorAll(`[data-lightbox-group="${CSS.escape(group)}"]`)).filter(
          (el) => {
            const s = el.dataset.lightboxSrc;
            if (!s || seenSrc.has(s)) return false;
            seenSrc.add(s);
            return true;
          },
        );
      }
      const slides = groupEls.map((el) => ({
        src: el.dataset.lightboxSrc,
        type: el.dataset.lightboxType === 'video' ? 'video' : 'image',
        poster: el.dataset.lightboxPoster || '',
        caption: el.dataset.lightboxCaption || '',
      }));
      const startIdx = Math.max(0, slides.findIndex((s) => s.src === src));
      openMediaViewer(slides, startIdx);
    });

    if (mvPrev) mvPrev.addEventListener('click', () => renderMediaSlide(mvIndex - 1));
    if (mvNext) mvNext.addEventListener('click', () => renderMediaSlide(mvIndex + 1));
    if (mvZoomBtn) mvZoomBtn.addEventListener('click', toggleZoom);
    if (mvImg) {
      mvImg.referrerPolicy = 'no-referrer';
      mvImg.addEventListener('click', toggleZoom);
    }
    if (mvRotateBtn) {
      mvRotateBtn.addEventListener('click', () => {
        if (!mvVideo || mvVideo.hidden) return;
        videoRotation = (videoRotation + 90) % 360;
        applyVideoRotation();
      });
    }
    window.addEventListener('resize', () => {
      if (mvDialog.open && videoRotation !== 0) applyVideoRotation();
    });

    if (mvFsBtn) {
      mvFsBtn.addEventListener('click', () => {
        const activeIsVideo = mvVideo && !mvVideo.hidden;
        if (document.fullscreenElement || document.webkitFullscreenElement) {
          const exit = document.exitFullscreen || document.webkitExitFullscreen;
          if (exit) exit.call(document).catch?.(() => {});
          return;
        }
        // iPhone Safari supporte webkitEnterFullscreen sur <video>
        if (activeIsVideo && typeof mvVideo.webkitEnterFullscreen === 'function' && !mvDialog.requestFullscreen) {
          mvVideo.webkitEnterFullscreen();
          return;
        }
        const req = mvDialog.requestFullscreen || mvDialog.webkitRequestFullscreen;
        if (req) {
          try { req.call(mvDialog); } catch {}
        } else if (!activeIsVideo) {
          toggleZoom();
        }
      });
    }

    mvDialog.addEventListener('close', () => {
      stopVideo();
      resetZoom();
      if (mvImg) {
        mvImg.hidden = true;
        mvImg.removeAttribute('src');
      }
      if (document.fullscreenElement === mvDialog) {
        document.exitFullscreen?.().catch(() => {});
      }
    });

    mvDialog.addEventListener('keydown', (e) => {
      if (mvItems.length > 1) {
        if (e.key === 'ArrowLeft') renderMediaSlide(mvIndex - 1);
        if (e.key === 'ArrowRight') renderMediaSlide(mvIndex + 1);
      }
      if (e.key === '+' || e.key === '=') toggleZoom();
    });

    // Swipe tactile gauche/droite sur mobile (lorsque non zoomé)
    let touchStartX = 0;
    let touchStartY = 0;
    if (mvStage) {
      mvStage.addEventListener('touchstart', (e) => {
        if (e.touches.length !== 1) return;
        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
      }, { passive: true });
      mvStage.addEventListener('touchend', (e) => {
        if (isZoomed || mvItems.length < 2 || e.changedTouches.length !== 1) return;
        const dx = e.changedTouches[0].clientX - touchStartX;
        const dy = e.changedTouches[0].clientY - touchStartY;
        if (Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy) * 1.4) {
          renderMediaSlide(dx < 0 ? mvIndex + 1 : mvIndex - 1);
        }
      }, { passive: true });
    }

    bindDialogLightDismiss(mvDialog);
  }

  // =========================================================================
  // 6. PWA — Service Worker, détection appareil & affiche d'installation
  // =========================================================================
  if ('serviceWorker' in navigator && !isAdminScope) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
    });
  }

  const isStandalone =
    window.matchMedia('(display-mode: standalone)').matches ||
    window.matchMedia('(display-mode: window-controls-overlay)').matches ||
    window.navigator.standalone === true;

  if (isStandalone) {
    document.documentElement.classList.add('is-pwa-installed');
  }

  const detectPlatform = () => {
    const ua = (navigator.userAgent || '').toLowerCase();
    const uadPlatform = (navigator.userAgentData && navigator.userAgentData.platform || '').toLowerCase();
    const isIOS =
      /iphone|ipad|ipod/.test(ua) ||
      uadPlatform === 'ios' ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    if (isIOS) return 'ios';
    if (/android/.test(ua) || uadPlatform === 'android') return 'android';
    return 'desktop';
  };

  const currentPlatform = detectPlatform();
  document.documentElement.dataset.platform = currentPlatform;

  // Récupère l'événement natif même s'il a été émis avant le chargement différé de app.js
  let deferredInstallPrompt = window.__anemDeferredInstallPrompt || null;
  const pwaModal = document.getElementById('pwa-install-modal');
  const pwaGuideIos = document.getElementById('pwa-guide-ios');
  const pwaGuideFallback = document.getElementById('pwa-guide-fallback');
  const pwaFallbackText = document.getElementById('pwa-fallback-text');
  const pwaBanner = document.getElementById('pwa-banner');
  const pwaBannerSub = document.getElementById('pwa-banner-sub');
  const pwaBannerAction = document.getElementById('pwa-banner-action');
  const pwaBannerClose = document.getElementById('pwa-banner-close');

  const openPwaModalForDevice = (platform) => {
    if (!pwaModal) return;
    closeMobileMenu();
    if (platform === 'ios') {
      if (pwaGuideIos) pwaGuideIos.hidden = false;
      if (pwaGuideFallback) pwaGuideFallback.hidden = true;
    } else {
      if (pwaGuideIos) pwaGuideIos.hidden = true;
      if (pwaGuideFallback) pwaGuideFallback.hidden = false;
      if (pwaFallbackText) {
        pwaFallbackText.textContent =
          platform === 'android'
            ? "Ouvrez le menu ⋮ de votre navigateur puis touchez « Installer l'application » ou « Ajouter à l'écran d'accueil »."
            : "Cliquez sur l'icône d'installation dans la barre d'adresse en haut à droite de Chrome ou Edge.";
      }
    }
    pwaModal.showModal();
  };

  // Sur Android & PC : installation native DIRECTE au clic (sans modale intermédiaire).
  // Sur iPhone / iPad uniquement : ouvre la jolie affiche 3 étapes Safari (Apple bloque l'installation auto).
  const handleInstallClick = async () => {
    const platform = detectPlatform();
    closeMobileMenu();

    const promptEvent = deferredInstallPrompt || window.__anemDeferredInstallPrompt;
    if (promptEvent) {
      deferredInstallPrompt = null;
      window.__anemDeferredInstallPrompt = null;
      if (pwaBannerAction) pwaBannerAction.disabled = true;
      try {
        await promptEvent.prompt();
        const choice = await promptEvent.userChoice;
        bannerDismissed = true;
        if (pwaBanner) pwaBanner.hidden = true;
        if (choice && choice.outcome === 'accepted') {
          document.documentElement.classList.add('is-pwa-installed');
          showToast("L'application ANEM Rabat s'ajoute sur votre appareil.", 'success', {
            title: 'Installation lancée',
            forceImmediate: true,
          });
        }
      } catch {
        openPwaModalForDevice(platform);
      } finally {
        if (pwaBannerAction) pwaBannerAction.disabled = false;
      }
      return;
    }

    if (platform === 'ios') {
      openPwaModalForDevice('ios');
      return;
    }

    openPwaModalForDevice(platform);
  };

  bindDialogLightDismiss(pwaModal);

  // Proposé à chaque connexion/visite (non mémorisé en localStorage) sans bloquer la navigation.
  // Si l'utilisateur clique sur ×, le popup se ferme pour la navigation en cours et reviendra à la prochaine visite.
  let splashReady = false;
  let bannerDismissed = false;
  let alreadyInstalledRelated = false;

  if (typeof navigator.getInstalledRelatedApps === 'function' && !isStandalone) {
    navigator.getInstalledRelatedApps().then((apps) => {
      if (Array.isArray(apps) && apps.length > 0) {
        alreadyInstalledRelated = true;
        document.documentElement.classList.add('is-pwa-installed');
        if (pwaBanner) pwaBanner.hidden = true;
      }
    }).catch(() => {});
  }

  const syncBannerCopyForPlatform = (platform) => {
    if (!pwaBannerSub) return;
    if (platform === 'ios') {
      pwaBannerSub.textContent = "Partager → Sur l'écran d'accueil";
    } else {
      pwaBannerSub.textContent = 'Accès direct en 1 clic';
    }
  };

  const maybeShowBanner = () => {
    if (!pwaBanner || !splashReady || bannerDismissed || isStandalone || alreadyInstalledRelated || !isPublicScope) return;
    if (document.documentElement.classList.contains('is-pwa-installed')) return;
    const platform = detectPlatform();
    const hasNativePrompt = Boolean(deferredInstallPrompt || window.__anemDeferredInstallPrompt);
    // Sur Android & PC : afficher uniquement quand l'installation native 1 clic est prête
    // Sur iPhone / iPad : proposer le guide Safari (Apple ne déclenche jamais beforeinstallprompt)
    if (hasNativePrompt || platform === 'ios') {
      syncBannerCopyForPlatform(hasNativePrompt && platform === 'ios' ? 'desktop' : platform);
      pwaBanner.hidden = false;
    }
  };

  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    deferredInstallPrompt = e;
    window.__anemDeferredInstallPrompt = e;
    maybeShowBanner();
  });

  window.addEventListener('appinstalled', () => {
    deferredInstallPrompt = null;
    window.__anemDeferredInstallPrompt = null;
    document.documentElement.classList.add('is-pwa-installed');
    if (pwaBanner) pwaBanner.hidden = true;
    if (pwaModal && pwaModal.open) pwaModal.close();
  });

  if (pwaBanner && !isStandalone && isPublicScope) {
    const splashDelay = preloader ? Number(preloader.dataset.duration || 2500) + 700 : 1000;
    window.setTimeout(() => {
      splashReady = true;
      maybeShowBanner();
    }, splashDelay);

    if (pwaBannerAction) {
      pwaBannerAction.addEventListener('click', handleInstallClick);
    }

    if (pwaBannerClose) {
      pwaBannerClose.addEventListener('click', () => {
        bannerDismissed = true;
        pwaBanner.hidden = true;
      });
    }
  }

  // Grille native de 10 aperçus Google Drive sur /galerie (chargée automatiquement sans bloquer la page)
  function initDrivePreviewGrid(root = document) {
    const grid = (root || document).querySelector('[data-drive-grid]');
    if (!grid || grid.dataset.driveLoaded === '1' || grid.dataset.driveLoading === '1') return;
    grid.dataset.driveLoading = '1';

    fetch('/api/galerie/drive-preview', { headers: { Accept: 'application/json' } })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        const items = data && Array.isArray(data.items) ? data.items : [];
        if (!items.length) {
          const body = grid.closest('.drive-preview-body');
          if (body) body.hidden = true;
          return;
        }
        const frag = document.createDocumentFragment();
        items.forEach((item, idx) => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'drive-photo-tile';
          btn.dataset.lightboxSrc = item.full;
          btn.dataset.lightboxType = 'image';
          btn.dataset.lightboxCaption = `${item.title || 'Souvenir ANEM Rabat'} — Album Google Drive ANEM Rabat`;
          btn.dataset.lightboxGroup = 'drive-preview';
          btn.setAttribute('aria-label', `Agrandir la photo ${idx + 1} : ${item.title || 'Souvenir ANEM Rabat'}`);

          const img = document.createElement('img');
          img.src = item.thumb;
          img.alt = item.title || 'Souvenir ANEM Rabat';
          img.loading = 'lazy';
          img.decoding = 'async';
          img.referrerPolicy = 'no-referrer';

          const badge = document.createElement('span');
          badge.className = 'drive-photo-zoom';
          badge.setAttribute('aria-hidden', 'true');
          badge.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>';

          btn.appendChild(img);
          btn.appendChild(badge);
          frag.appendChild(btn);
        });
        grid.innerHTML = '';
        grid.appendChild(frag);
        grid.dataset.driveLoaded = '1';
      })
      .catch(() => {
        const body = grid.closest('.drive-preview-body');
        if (body) body.hidden = true;
      })
      .finally(() => {
        delete grid.dataset.driveLoading;
      });
  }

  // Menus déroulants PC (clic, clavier Échap et fermeture au clic extérieur)
  const closeNavDropdowns = (except = null) => {
    document.querySelectorAll('.nav-dropdown.is-open').forEach((dd) => {
      if (dd === except) return;
      dd.classList.remove('is-open');
      dd.querySelector('.nav-dropdown-trigger')?.setAttribute('aria-expanded', 'false');
    });
  };

  document.addEventListener('click', (e) => {
    const trigger = e.target.closest('.nav-dropdown-trigger');
    if (trigger) {
      const dd = trigger.closest('.nav-dropdown');
      if (!dd) return;
      const willOpen = !dd.classList.contains('is-open');
      closeNavDropdowns(dd);
      dd.classList.toggle('is-open', willOpen);
      trigger.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
      return;
    }
    if (!e.target.closest('.nav-dropdown')) {
      closeNavDropdowns();
    } else if (e.target.closest('.nav-dropdown-menu a')) {
      closeNavDropdowns();
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeNavDropdowns();
  });

  window.ANEM = window.ANEM || {};
  window.ANEM.initPage = initPage;
  window.ANEM.navigateTo = navigateTo;
  window.ANEM.installApp = handleInstallClick;
  window.ANEM.toast = showToast;
  window.ANEM.confirm = askConfirm;

  initPage(document);
  consumeManageNotice();
  consumeFlashes(document);
})();
