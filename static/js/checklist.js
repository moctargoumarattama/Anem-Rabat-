/* Checklist interactive Carte de Séjour — Persistance localStorage, filtre Manquantes & Partage WhatsApp
   Expose window.ANEM.initChecklist() pour fonctionner sans rechargement lors de la navigation fluide. */
(() => {
  'use strict';

  const STORAGE_KEY = 'anem_rabat_carte_sejour_v1';

  function initChecklist() {
    const dataEl = document.getElementById('checklist-data');
    const metaEl = document.getElementById('checklist-meta');
    const listEl = document.getElementById('checklist-list');

    if (!dataEl || !listEl || listEl.dataset.initialized === '1') return;
    listEl.dataset.initialized = '1';

    let checklistData = { prive: [], public: [] };
    let meta = {
      homologation: 'Lundi et Mercredi : 09h30 – 12h30 | Vendredi : 09h30 – 12h00',
      url: window.location.href,
    };
    try {
      checklistData = JSON.parse(dataEl.textContent || '{}');
      if (metaEl) meta = JSON.parse(metaEl.textContent || '{}');
    } catch {
      return;
    }

    const profileRadios = document.querySelectorAll('input[name="cs_profile"]');
    const stepRadios = document.querySelectorAll('input[name="cs_step"]');
    const citeBox = document.getElementById('cite-toggle-box');
    const citeCheck = document.getElementById('cs-in-cite');
    const noticePrive = document.getElementById('notice-prive');
    const noticePublic = document.getElementById('notice-public');
    const progressLabel = document.getElementById('progress-label');
    const feeSummary = document.getElementById('fee-summary');
    const progressPercent = document.getElementById('progress-percent');
    const progressBar = document.getElementById('progress-bar');
    const printMetaEl = document.getElementById('print-sheet-meta');
    const completeBanner = document.getElementById('cs-complete-banner');
    const filterAllBtn = document.getElementById('cs-filter-all');
    const filterMissingBtn = document.getElementById('cs-filter-missing');
    const countAllEl = document.getElementById('cs-count-all');
    const countMissingEl = document.getElementById('cs-count-missing');
    const shareBtn = document.getElementById('btn-share-wa');
    const printBtn = document.getElementById('btn-print-checklist');
    const resetBtn = document.getElementById('btn-reset-checklist');

    let activeFilter = 'all'; // 'all' | 'missing'

    const loadState = () => {
      try {
        const raw = window.localStorage.getItem(STORAGE_KEY);
        if (raw) {
          const parsed = JSON.parse(raw);
          return {
            profile: parsed.profile === 'public' ? 'public' : 'prive',
            step: parsed.step === 'renewal' ? 'renewal' : 'first',
            inCite: Boolean(parsed.inCite),
            checked: parsed.checked && typeof parsed.checked === 'object' ? parsed.checked : {},
          };
        }
      } catch {
        // localStorage indisponible
      }
      return { profile: 'prive', step: 'first', inCite: false, checked: {} };
    };

    const state = loadState();

    const saveState = () => {
      try {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
      } catch {
        // Ignorer si quota dépassé
      }
    };

    const itemKey = (item) => `${state.profile}:${state.step}:${item.id}`;
    const getCurrentItems = () => checklistData[state.profile] || [];
    const isExempt = (item) => state.profile === 'public' && state.inCite && Boolean(item.replaceable_by_cite);

    const getStepNote = (item) => {
      if (state.step === 'first' && item.first_request_note) return item.first_request_note;
      if (state.step === 'renewal' && item.renewal_note) return item.renewal_note;
      return '';
    };

    const formatItemTitle = (item) =>
      item.is_fee
        ? (state.step === 'first'
            ? 'Frais de timbre : 100 DH (Première demande — 1 an)'
            : 'Frais de timbre : 300 DH (Renouvellement — 3 ans)')
        : item.title;

    const applyFilter = () => {
      const rows = listEl.querySelectorAll('.check-row');
      rows.forEach((row) => {
        if (activeFilter === 'missing') {
          const hideRow = row.classList.contains('is-done') || row.classList.contains('is-exempt');
          row.hidden = hideRow;
        } else {
          row.hidden = false;
        }
      });

      if (filterAllBtn) {
        const isAll = activeFilter === 'all';
        filterAllBtn.classList.toggle('is-active', isAll);
        filterAllBtn.setAttribute('aria-pressed', String(isAll));
      }
      if (filterMissingBtn) {
        const isMiss = activeFilter === 'missing';
        filterMissingBtn.classList.toggle('is-active', isMiss);
        filterMissingBtn.setAttribute('aria-pressed', String(isMiss));
      }
    };

    const updateProgress = () => {
      const items = getCurrentItems().filter((it) => !isExempt(it));
      const total = items.length;
      const ready = items.filter((it) => Boolean(state.checked[itemKey(it)])).length;
      const missing = Math.max(0, total - ready);
      const pct = total > 0 ? Math.round((ready / total) * 100) : 0;

      if (missing === 0 && total > 0) {
        progressLabel.textContent = `Dossier complet (${ready} / ${total} pièces prêtes)`;
      } else {
        progressLabel.textContent = `${ready} / ${total} prêtes — ${missing} pièce${missing > 1 ? 's' : ''} manquante${missing > 1 ? 's' : ''}`;
      }
      progressPercent.textContent = `${pct}%`;
      progressBar.value = pct;
      progressBar.textContent = `${pct}%`;

      if (countAllEl) countAllEl.textContent = String(total);
      if (countMissingEl) countMissingEl.textContent = String(missing);
      if (completeBanner) completeBanner.hidden = !(missing === 0 && total > 0);

      feeSummary.textContent =
        state.step === 'first'
          ? 'Frais de timbre : 100 DH (Première demande — carte valable 1 an)'
          : 'Frais de timbre : 300 DH (Renouvellement — carte valable 3 ans)';

      if (printMetaEl) {
        const pLabel = state.profile === 'prive'
          ? 'Étudiant Privé'
          : (state.inCite ? 'Étudiant Public / Boursier (en cité universitaire)' : 'Étudiant Public / Boursier');
        const sLabel = state.step === 'first' ? '1ère demande (100 DH — 1 an)' : 'Renouvellement (300 DH — 3 ans)';
        const statusLabel = missing === 0 ? `${ready}/${total} prêtes (complet)` : `${ready}/${total} prêtes — ${missing} manquante${missing > 1 ? 's' : ''}`;
        printMetaEl.textContent = `${pLabel} • ${sLabel} • ${statusLabel}`;
      }

      applyFilter();
    };

    const render = () => {
      profileRadios.forEach((r) => { r.checked = r.value === state.profile; });
      stepRadios.forEach((r) => { r.checked = r.value === state.step; });
      if (citeCheck) citeCheck.checked = state.inCite;

      const isPrive = state.profile === 'prive';
      if (noticePrive) noticePrive.hidden = !isPrive;
      if (noticePublic) noticePublic.hidden = isPrive;
      if (citeBox) citeBox.hidden = isPrive;

      listEl.textContent = '';
      const items = getCurrentItems();

      items.forEach((item) => {
        const exempt = isExempt(item);
        const checked = !exempt && Boolean(state.checked[itemKey(item)]);

        const li = document.createElement('li');
        li.className = 'check-row';
        if (checked) li.classList.add('is-done');
        if (exempt) li.classList.add('is-exempt');

        const label = document.createElement('label');
        label.className = 'check-label';

        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = checked;
        cb.disabled = exempt;
        cb.addEventListener('change', () => {
          state.checked[itemKey(item)] = cb.checked;
          li.classList.toggle('is-done', cb.checked);
          saveState();
          updateProgress();
        });

        const content = document.createElement('span');
        content.className = 'check-content';

        const title = document.createElement('strong');
        title.textContent = formatItemTitle(item);
        content.appendChild(title);

        if (exempt) {
          const exNote = document.createElement('span');
          exNote.className = 'check-note';
          exNote.textContent = 'Dispensé : remplacé par l’attestation d’hébergement en cité universitaire';
          content.appendChild(exNote);
        } else {
          if (item.details) {
            const small = document.createElement('small');
            small.textContent = item.details;
            content.appendChild(small);
          }
          const stepNote = getStepNote(item);
          if (stepNote && !item.is_fee) {
            const noteEl = document.createElement('span');
            noteEl.className = 'check-note';
            noteEl.textContent = stepNote;
            content.appendChild(noteEl);
          }
        }

        label.appendChild(cb);
        label.appendChild(content);
        li.appendChild(label);
        listEl.appendChild(li);
      });

      updateProgress();
    };

    profileRadios.forEach((r) => {
      r.addEventListener('change', () => {
        if (r.checked) {
          state.profile = r.value;
          saveState();
          render();
        }
      });
    });

    stepRadios.forEach((r) => {
      r.addEventListener('change', () => {
        if (r.checked) {
          state.step = r.value;
          saveState();
          render();
        }
      });
    });

    if (citeCheck) {
      citeCheck.addEventListener('change', () => {
        state.inCite = citeCheck.checked;
        saveState();
        render();
      });
    }

    if (filterAllBtn) {
      filterAllBtn.addEventListener('click', () => {
        activeFilter = 'all';
        applyFilter();
      });
    }

    if (filterMissingBtn) {
      filterMissingBtn.addEventListener('click', () => {
        activeFilter = 'missing';
        applyFilter();
      });
    }

    if (resetBtn) {
      resetBtn.addEventListener('click', () => {
        const items = getCurrentItems();
        items.forEach((it) => {
          delete state.checked[itemKey(it)];
        });
        activeFilter = 'all';
        saveState();
        render();
        if (window.ANEM && typeof window.ANEM.toast === 'function') {
          window.ANEM.toast('Toutes les cases ont été décochées.', 'info', { title: 'Liste réinitialisée', duration: 2800 });
        }
      });
    }

    if (printBtn) {
      printBtn.addEventListener('click', () => {
        let didPrint = false;
        const onBeforePrint = () => { didPrint = true; };
        window.addEventListener('beforeprint', onBeforePrint, { once: true });
        try {
          window.print();
        } catch {}
        window.setTimeout(() => {
          window.removeEventListener('beforeprint', onBeforePrint);
          if (!didPrint && window.ANEM && typeof window.ANEM.toast === 'function') {
            window.ANEM.toast(
              'Ouvrez le menu de votre navigateur (⋮ ou Partager) puis choisissez « Imprimer / PDF ».',
              'info',
              { title: 'Impression / PDF', duration: 6000 },
            );
          }
        }, 450);
      });
    }

    if (shareBtn) {
      shareBtn.addEventListener('click', () => {
        const profileLabel = state.profile === 'prive' ? 'Étudiant Privé' : 'Étudiant Public / Boursier';
        const stepLabel =
          state.step === 'first'
            ? 'Première demande (100 DH — 1 an)'
            : 'Renouvellement (300 DH — 3 ans)';
        const items = getCurrentItems().filter((it) => !isExempt(it));
        const missingItems = items.filter((it) => !state.checked[itemKey(it)]);
        const readyItems = items.filter((it) => Boolean(state.checked[itemKey(it)]));

        const lines = [
          '*ANEM Rabat — Pièces Carte de Séjour*',
          `Profil : ${profileLabel}`,
          `Démarche : ${stepLabel}`,
          `Avancement : ${readyItems.length} / ${items.length} prêtes (${missingItems.length} manquante${missingItems.length > 1 ? 's' : ''})`,
        ];

        if (missingItems.length) {
          lines.push('', `*⬜ À préparer / manquantes (${missingItems.length}) :*`);
          missingItems.forEach((it) => lines.push(`⬜ ${formatItemTitle(it)}`));
        }

        if (readyItems.length) {
          lines.push('', `*✅ Déjà prêtes (${readyItems.length}) :*`);
          readyItems.forEach((it) => lines.push(`✅ ${formatItemTitle(it)}`));
        }

        if (state.profile === 'prive') {
          lines.push('', `🕒 Guichet homologation privé : ${meta.homologation}`);
        } else if (state.inCite) {
          lines.push('', "ℹ️ Cité universitaire : l'attestation d'hébergement remplace bail, REDAL et quittance de loyer.");
        }

        lines.push('', `Fiche mémo : ${meta.url || window.location.href}`);
        const url = `https://wa.me/?text=${encodeURIComponent(lines.join('\n'))}`;
        window.open(url, '_blank', 'noopener,noreferrer');
      });
    }

    render();
  }

  window.ANEM = window.ANEM || {};
  window.ANEM.initChecklist = initChecklist;
  initChecklist();
})();
