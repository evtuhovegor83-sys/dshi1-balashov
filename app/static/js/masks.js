/* ==========================================================================
   Маски ввода и клиентская проверка полей (дублируют серверные правила из
   раздела 5 плана; сервер остаётся единственным источником истины).
   ========================================================================== */

(() => {
  'use strict';

  const setFieldError = (input, message) => {
    input.setCustomValidity(message || '');
    const errEl = input.dataset.error ? document.getElementById(input.dataset.error) : null;
    if (errEl) {
      if (message) {
        errEl.textContent = message;
        errEl.classList.add('is-visible');
      } else {
        errEl.classList.remove('is-visible');
      }
    }
    input.classList.toggle('is-invalid', Boolean(message));
  };

  // ------------------------------------------------------------------------
  // 1. Маска российского телефона +7 (___) ___-__-__
  //    Принимает вставку в любом формате: 8..., 7..., +7..., 927...
  //    Запрещает код оператора/города на 0, 1, 2
  // ------------------------------------------------------------------------
  const formatRuPhone = (raw) => {
    let digits = (raw || '').replace(/\D/g, '');
    if (!digits) return '';
    if (digits.length === 11 && digits[0] === '8') {
      digits = '7' + digits.slice(1);
    } else if (digits.length === 10 && /[3-9]/.test(digits[0])) {
      digits = '7' + digits;
    } else if (digits[0] === '8') {
      digits = '7' + digits.slice(1);
    } else if (digits[0] !== '7') {
      digits = '7' + digits;
    }
    digits = digits.slice(0, 11);

    const p = digits.slice(1);
    let out = '+7';
    if (p.length > 0) out += ' (' + p.slice(0, 3);
    if (p.length >= 3) out += ')';
    if (p.length > 3) out += ' ' + p.slice(3, 6);
    if (p.length > 6) out += '-' + p.slice(6, 8);
    if (p.length > 8) out += '-' + p.slice(8, 10);
    return out;
  };

  const validatePhoneInput = (input) => {
    const val = input.value.trim();
    if (!val && !input.required) {
      setFieldError(input, '');
      return;
    }
    const digits = val.replace(/\D/g, '');
    if (digits.length < 11) {
      setFieldError(input, 'Введите полный номер телефона: +7 (XXX) XXX-XX-XX.');
      return;
    }
    if ('012'.includes(digits[1])) {
      setFieldError(input, 'Некорректный код оператора/города: после +7 не может быть 0, 1 или 2.');
      return;
    }
    setFieldError(input, '');
  };

  const initPhoneMasks = () => {
    document.querySelectorAll('input[data-mask="phone"]').forEach((input) => {
      if (input.value) input.value = formatRuPhone(input.value);

      input.addEventListener('input', () => {
        input.value = formatRuPhone(input.value);
        if (input.classList.contains('is-invalid')) {
          validatePhoneInput(input);
        } else {
          input.setCustomValidity('');
        }
      });

      input.addEventListener('paste', (e) => {
        const pasted = (e.clipboardData || window.clipboardData)?.getData('text');
        if (pasted) {
          e.preventDefault();
          input.value = formatRuPhone(pasted);
          validatePhoneInput(input);
        }
      });

      input.addEventListener('blur', () => {
        if (input.value.trim() || input.required) {
          validatePhoneInput(input);
        }
      });
    });
  };

  // ------------------------------------------------------------------------
  // 2. Маска СНИЛС XXX-XXX-XXX YY + проверка контрольной суммы
  // ------------------------------------------------------------------------
  const formatSnils = (raw) => {
    const d = (raw || '').replace(/\D/g, '').slice(0, 11);
    let out = d.slice(0, 3);
    if (d.length > 3) out += '-' + d.slice(3, 6);
    if (d.length > 6) out += '-' + d.slice(6, 9);
    if (d.length > 9) out += ' ' + d.slice(9, 11);
    return out;
  };

  const checkSnilsChecksum = (digits) => {
    if (digits.length !== 11) return false;
    const base = parseInt(digits.slice(0, 9), 10);
    if (base <= 1001998) return false;
    let sum = 0;
    for (let i = 0; i < 9; i++) {
      sum += parseInt(digits[i], 10) * (9 - i);
    }
    let expected = 0;
    if (sum < 100) expected = sum;
    else if (sum === 100 || sum === 101) expected = 0;
    else {
      expected = sum % 101;
      if (expected === 100) expected = 0;
    }
    return expected === parseInt(digits.slice(9, 11), 10);
  };

  const initSnilsMasks = () => {
    document.querySelectorAll('input[data-mask="snils"]').forEach((input) => {
      if (input.value) input.value = formatSnils(input.value);
      input.addEventListener('input', () => {
        input.value = formatSnils(input.value);
        input.setCustomValidity('');
      });
      input.addEventListener('blur', () => {
        const d = input.value.replace(/\D/g, '');
        if (!d && !input.required) {
          setFieldError(input, '');
          return;
        }
        if (d.length !== 11) {
          setFieldError(input, 'СНИЛС должен содержать 11 цифр (XXX-XXX-XXX YY).');
        } else if (!checkSnilsChecksum(d)) {
          setFieldError(input, 'Неверная контрольная сумма СНИЛС. Проверьте цифры.');
        } else {
          setFieldError(input, '');
        }
      });
    });
  };

  // ------------------------------------------------------------------------
  // 3. Свидетельство о рождении: серия (IV-СД) и номер (6 цифр)
  // ------------------------------------------------------------------------
  const initBirthCertMasks = () => {
    const cyrToRoman = { 'І': 'I', 'Х': 'X', 'С': 'C', 'М': 'M' };
    document.querySelectorAll('input[data-mask="birth-cert-series"]').forEach((input) => {
      input.addEventListener('blur', () => {
        let v = input.value.trim().toUpperCase().replace(/\s+/g, '').replace(/[—–]/g, '-');
        if (v.includes('-')) {
          const [l, r] = v.split('-', 2);
          const roman = l.split('').map((c) => cyrToRoman[c] || c).join('');
          v = `${roman}-${r}`;
        }
        input.value = v;
        if (!v && !input.required) {
          setFieldError(input, '');
          return;
        }
        if (!/^[IVXLCM]{1,6}-[А-ЯЁ]{2}$/.test(v)) {
          setFieldError(input, 'Формат серии: римские цифры и 2 русские буквы, например IV-СД.');
        } else {
          setFieldError(input, '');
        }
      });
    });

    document.querySelectorAll('input[data-mask="birth-cert-number"]').forEach((input) => {
      input.addEventListener('input', () => {
        input.value = input.value.replace(/\D/g, '').slice(0, 6);
        input.setCustomValidity('');
      });
      input.addEventListener('blur', () => {
        if (!input.value && !input.required) {
          setFieldError(input, '');
          return;
        }
        if (!/^\d{6}$/.test(input.value)) {
          setFieldError(input, 'Номер свидетельства состоит ровно из 6 цифр.');
        } else {
          setFieldError(input, '');
        }
      });
    });
  };

  // ------------------------------------------------------------------------
  // 4. ФИО: кириллица + автозаглавная буква
  // ------------------------------------------------------------------------
  const capitalizeFio = (str) =>
    str
      .trim()
      .replace(/\s+/g, ' ')
      .split(' ')
      .map((w) =>
        w
          .split('-')
          .map((p) => (p ? p[0].toUpperCase() + p.slice(1).toLowerCase() : ''))
          .join('-')
      )
      .join(' ');

  const initFioValidation = () => {
    const fioRe = /^[А-Яа-яЁё][А-Яа-яЁё\s\-']*[А-Яа-яЁё]$/;
    document.querySelectorAll('input[data-validate="fio"]').forEach((input) => {
      input.addEventListener('blur', () => {
        const raw = input.value.trim();
        if (!raw && !input.required) {
          input.value = '';
          setFieldError(input, '');
          return;
        }
        const clean = capitalizeFio(raw);
        input.value = clean;
        if (clean.length < 2 || clean.length > 40) {
          setFieldError(input, 'Допустимая длина — от 2 до 40 символов.');
        } else if (!fioRe.test(clean) || clean.includes('--')) {
          setFieldError(input, 'Допустимы только русские буквы, пробел, дефис и апостроф.');
        } else {
          setFieldError(input, '');
        }
      });
    });
  };

  // ------------------------------------------------------------------------
  // 5. Индикатор силы пароля
  // ------------------------------------------------------------------------
  const initPasswordMeters = () => {
    document.querySelectorAll('input[data-password-meter]').forEach((input) => {
      const meter = document.getElementById(input.dataset.passwordMeter);
      if (!meter) return;
      const textEl = meter.querySelector('.pwd-meter__text');

      const evaluate = () => {
        const v = input.value;
        if (!v) {
          meter.dataset.level = '0';
          if (textEl) textEl.textContent = 'Минимум 8 символов, буква и цифра';
          return;
        }
        const hasLen = v.length >= 8;
        const hasLetter = /[A-Za-zА-Яа-яЁё]/.test(v);
        const hasDigit = /\d/.test(v);
        const hasExtra = v.length >= 11 || /[^A-Za-zА-Яа-яЁё0-9]/.test(v);

        if (!hasLen || !hasLetter || !hasDigit) {
          meter.dataset.level = '1';
          if (textEl) textEl.textContent = 'Слабый пароль — нужны 8+ символов, буква и цифра';
        } else if (hasExtra) {
          meter.dataset.level = '3';
          if (textEl) textEl.textContent = 'Надёжный пароль';
        } else {
          meter.dataset.level = '2';
          if (textEl) textEl.textContent = 'Подходит (можно усилить спецсимволом или длиной)';
        }
      };

      input.addEventListener('input', evaluate);
      evaluate();
    });
  };

  document.addEventListener('DOMContentLoaded', () => {
    initPhoneMasks();
    initSnilsMasks();
    initBirthCertMasks();
    initFioValidation();
    initPasswordMeters();
  });
})();
