/* ==========================================================================
   UI-логика: адаптивная шапка (ResizeObserver + Popover), версия для
   слабовидящих, нативный <dialog>, синхронизация :user-invalid с ARIA,
   защита от двойной отправки форм и фокус на первую ошибку.
   ========================================================================== */

(() => {
  'use strict';

  // ------------------------------------------------------------------------
  // 1. Версия для слабовидящих (сохраняется в localStorage)
  // ------------------------------------------------------------------------
  const A11Y_KEY = 'dshi1_a11y_prefs';
  const html = document.documentElement;

  const readA11y = () => {
    try {
      return JSON.parse(localStorage.getItem(A11Y_KEY) || '{}');
    } catch {
      return {};
    }
  };

  const applyA11y = (prefs) => {
    if (prefs.font && prefs.font !== 'base') html.setAttribute('data-a11y-font', prefs.font);
    else html.removeAttribute('data-a11y-font');

    if (prefs.contrast && prefs.contrast !== 'normal') html.setAttribute('data-a11y-contrast', prefs.contrast);
    else html.removeAttribute('data-a11y-contrast');

    if (prefs.images === 'off') html.setAttribute('data-a11y-images', 'off');
    else html.removeAttribute('data-a11y-images');

    document.querySelectorAll('[data-a11y-set]').forEach((btn) => {
      const [key, val] = btn.dataset.a11ySet.split(':');
      const cur = prefs[key] || (key === 'font' ? 'base' : key === 'contrast' ? 'normal' : 'on');
      btn.setAttribute('aria-pressed', String(cur === val));
    });
  };

  const initA11y = () => {
    const prefs = readA11y();
    applyA11y(prefs);

    const toggleBtn = document.getElementById('a11y-toggle-btn');
    const panel = document.getElementById('a11y-panel');
    if (toggleBtn && panel) {
      if (prefs.panelOpen) {
        panel.classList.add('is-open');
        toggleBtn.setAttribute('aria-expanded', 'true');
      }
      toggleBtn.addEventListener('click', () => {
        const nextOpen = !panel.classList.contains('is-open');
        panel.classList.toggle('is-open', nextOpen);
        toggleBtn.setAttribute('aria-expanded', String(nextOpen));
        const cur = readA11y();
        cur.panelOpen = nextOpen;
        localStorage.setItem(A11Y_KEY, JSON.stringify(cur));
      });
    }

    document.querySelectorAll('[data-a11y-set]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const [key, val] = btn.dataset.a11ySet.split(':');
        const cur = readA11y();
        cur[key] = val;
        localStorage.setItem(A11Y_KEY, JSON.stringify(cur));
        applyA11y(cur);
      });
    });

    const resetBtn = document.getElementById('a11y-reset-btn');
    if (resetBtn) {
      resetBtn.addEventListener('click', () => {
        const cur = { panelOpen: true };
        localStorage.setItem(A11Y_KEY, JSON.stringify(cur));
        applyA11y(cur);
      });
    }
  };

  // ------------------------------------------------------------------------
  // 2. Адаптивная шапка (modern-web-guidance: ResizeObserver + native popover)
  // ------------------------------------------------------------------------
  const initNavbar = () => {
    const header = document.querySelector('.site-header');
    if (!header) return;
    const inner = header.querySelector('.site-header__inner');
    const menu = document.getElementById('site-menu');
    const menuBtn = header.querySelector('.menu-button');
    if (!inner || !menu || !menuBtn) return;

    const supportsPopover = Object.hasOwn(HTMLElement.prototype, 'popover');
    let lastCollapsedWidth = 0;

    const measure = () => {
      const wasWide = header.classList.contains('is-wide');
      const currentWidth = header.clientWidth;

      if (!wasWide && currentWidth <= lastCollapsedWidth && lastCollapsedWidth > 0) {
        return;
      }

      const wasOpen = supportsPopover && menu.matches(':popover-open');
      header.classList.add('is-measuring');
      header.classList.add('is-wide');
      menu.removeAttribute('popover');

      const fits = inner.scrollWidth <= inner.clientWidth + 1;

      if (fits) {
        lastCollapsedWidth = 0;
        menu.hidden = false;
      } else {
        header.classList.remove('is-wide');
        lastCollapsedWidth = currentWidth;
        if (supportsPopover) {
          menu.setAttribute('popover', 'auto');
          if (wasOpen) {
            try { menu.showPopover(); } catch { /* noop */ }
          }
        } else {
          menu.hidden = true;
        }
      }

      requestAnimationFrame(() => header.classList.remove('is-measuring'));
    };

    // Fallback для старых браузеров без Popover API
    if (!supportsPopover) {
      menuBtn.addEventListener('click', () => {
        const next = menu.hidden;
        menu.hidden = !next;
        menuBtn.setAttribute('aria-expanded', String(next));
      });
    }

    const ro = new ResizeObserver(measure);
    ro.observe(header);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(measure);
    }
    measure();
  };

  // ------------------------------------------------------------------------
  // 3. Нативные <dialog> (modern-web-guidance: returnValue reset + light-dismiss fallback)
  // ------------------------------------------------------------------------
  const initDialogs = () => {
    document.querySelectorAll('[data-open-dialog]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const dlg = document.getElementById(btn.dataset.openDialog);
        if (dlg && typeof dlg.showModal === 'function') {
          dlg.showModal();
        }
      });
    });

    document.querySelectorAll('dialog.modal').forEach((dlg) => {
      dlg.addEventListener('close', () => {
        dlg.returnValue = '';
      });

      if (!('closedBy' in HTMLDialogElement.prototype) && dlg.getAttribute('closedby') === 'any') {
        const outside = (e) => {
          const r = dlg.getBoundingClientRect();
          return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
        };
        let pressedOutside = false;
        dlg.addEventListener('pointerdown', (e) => { pressedOutside = outside(e); });
        dlg.addEventListener('pointerup', (e) => { if (pressedOutside && outside(e)) dlg.close(); });
      }
    });
  };

  // ------------------------------------------------------------------------
  // 4. Доступная валидация: синхронизация :user-invalid с aria-invalid и aria-describedby
  // ------------------------------------------------------------------------
  const initAccessibleValidation = () => {
    const announcer = document.createElement('div');
    announcer.setAttribute('aria-live', 'polite');
    announcer.classList.add('visually-hidden');
    document.body.append(announcer);

    let announceTimer;
    let announcedField;
    const flagged = new WeakSet();
    const announced = new WeakSet();

    const linkError = (el, shown) => {
      const errorId = el.dataset.error;
      if (!errorId) return;
      const ids = (el.getAttribute('aria-describedby') || '')
        .split(/\s+/)
        .filter((id) => id && id !== errorId);
      if (shown) ids.push(errorId);
      if (ids.length) el.setAttribute('aria-describedby', ids.join(' '));
      else el.removeAttribute('aria-describedby');
    };

    const announceError = (el) => {
      const error = el.dataset.error ? document.getElementById(el.dataset.error) : null;
      if (!error) return;
      const label = el.labels && el.labels[0] ? `${el.labels[0].textContent.trim()}: ` : '';
      clearTimeout(announceTimer);
      announcer.textContent = '';
      announcedField = el;
      announceTimer = setTimeout(() => {
        announcer.textContent = label + error.textContent.replace(/\s+/g, ' ').trim();
      }, 450);
    };

    const syncAria = (el, shouldAnnounce = false) => {
      if (!el || !el.matches || !el.matches('input, select, textarea')) return;
      const isInvalid = el.matches(':user-invalid') || el.classList.contains('is-invalid');
      if (isInvalid) {
        if (shouldAnnounce && !announced.has(el)) {
          announceError(el);
          announced.add(el);
        }
        el.setAttribute('aria-invalid', 'true');
        linkError(el, true);
        flagged.add(el);
      } else if (flagged.has(el) || el.getAttribute('aria-invalid') !== 'true') {
        el.setAttribute('aria-invalid', 'false');
        linkError(el, false);
        flagged.delete(el);
        announced.delete(el);
        if (announcedField === el) {
          clearTimeout(announceTimer);
          announcer.textContent = '';
        }
      }
    };

    document.querySelectorAll('input, select, textarea').forEach((el) => {
      if (!el.classList.contains('is-invalid')) {
        el.setAttribute('aria-invalid', 'false');
      } else {
        linkError(el, true);
      }
    });

    document.addEventListener('blur', (e) => syncAria(e.target, true), true);
    document.addEventListener('input', (e) => {
      if (e.target && e.target.classList) {
        e.target.classList.remove('is-invalid');
        const err = e.target.dataset && e.target.dataset.error ? document.getElementById(e.target.dataset.error) : null;
        if (err) err.classList.remove('is-visible');
      }
      if (e.target && e.target.hasAttribute && e.target.hasAttribute('aria-invalid')) {
        syncAria(e.target, false);
      }
    });
    document.addEventListener('change', (e) => syncAria(e.target, true), true);
    document.addEventListener('invalid', (e) => {
      announced.add(e.target);
      syncAria(e.target, false);
    }, true);

    // Фокус на сводку серверных ошибок или на первое ошибочное поле при загрузке страницы
    const summary = document.querySelector('.error-summary[data-autofocus]');
    if (summary) {
      summary.focus();
    } else {
      const firstInvalid = document.querySelector('.is-invalid');
      if (firstInvalid && typeof firstInvalid.focus === 'function') {
        firstInvalid.focus();
      }
    }
  };

  // ------------------------------------------------------------------------
  // 5. Защита от двойной отправки формы (с индикатором загрузки)
  // ------------------------------------------------------------------------
  const initSubmitGuard = () => {
    document.querySelectorAll('form[data-guard-submit]').forEach((form) => {
      form.addEventListener('submit', (e) => {
        if (form.dataset.submitting === '1') {
          e.preventDefault();
          return;
        }
        if (!form.checkValidity()) {
          const firstBad = form.querySelector(':invalid');
          if (firstBad) firstBad.focus();
          return;
        }
        form.dataset.submitting = '1';
        const btn = form.querySelector('button[type="submit"]:not([disabled])');
        if (btn) {
          btn.setAttribute('aria-busy', 'true');
          btn.disabled = true;
          const busyText = btn.dataset.busyText || 'Отправляем…';
          btn.textContent = busyText;
        }
      });
    });
  };

  // ------------------------------------------------------------------------
  // 6. Массовый выбор строк в таблицах (прогрессивное улучшение)
  // ------------------------------------------------------------------------
  const initSelectAll = () => {
    document.querySelectorAll('[data-select-all]').forEach((master) => {
      const selector = master.dataset.selectAll;
      if (!selector) return;
      const getTargets = () => Array.from(document.querySelectorAll(selector));
      const syncMaster = () => {
        const targets = getTargets();
        if (!targets.length) return;
        const checkedCount = targets.filter((el) => el.checked).length;
        master.checked = checkedCount === targets.length;
        master.indeterminate = checkedCount > 0 && checkedCount < targets.length;
      };
      master.addEventListener('change', () => {
        getTargets().forEach((el) => { el.checked = master.checked; });
      });
      getTargets().forEach((el) => el.addEventListener('change', syncMaster));
    });
  };

  document.addEventListener('DOMContentLoaded', () => {
    initA11y();
    initNavbar();
    initDialogs();
    initAccessibleValidation();
    initSubmitGuard();
    initSelectAll();
  });
})();
