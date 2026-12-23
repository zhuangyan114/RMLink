/**
 * RMLink Motion Engine
 * Open-source native Web Animations + analytic damped-spring choreography:
 * 1. Synchronized root palette transition (CSS.registerProperty + WAAPI 300ms)
 * 2. FLIP segmented lens geometry + analytic damped spring press lift (280ms)
 * 3. Directional sliding tab content with height interpolation (270ms)
 * 4. Continuous exponentially-damped pointer specular sheen
 * 5. Single-progress cubic-out spring toggle switches (240ms)
 */

const root = document.documentElement;
const reducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

/* ==================== 1. Synchronized Palette Theme Transition ==================== */
const registeredProps = new Set();
let stopThemeAnim = null;

function readColorPalette() {
  const style = getComputedStyle(root);
  const out = {};
  for (const name of style) {
    if (!name.startsWith('--')) continue;
    const val = style.getPropertyValue(name).trim();
    if (val && CSS.supports('color', val)) {
      out[name] = val;
    }
  }
  return out;
}

export function transitionTheme(commit) {
  if (reducedMotion() || document.hidden || matchMedia('(forced-colors: active)').matches) {
    if (stopThemeAnim) stopThemeAnim();
    commit();
    return;
  }
  const before = readColorPalette();
  const bgBefore = getComputedStyle(root).backgroundColor;
  if (stopThemeAnim) stopThemeAnim();
  root.dataset.themeTransition = 'true';
  commit();
  const after = readColorPalette();
  const bgAfter = getComputedStyle(root).backgroundColor;

  let anim = null;
  const finish = () => {
    if (stopThemeAnim !== finish) return;
    stopThemeAnim = null;
    if (anim) anim.cancel();
    delete root.dataset.themeTransition;
  };
  stopThemeAnim = finish;

  const names = Object.keys(before).filter((n) => n in after && before[n] !== after[n]);
  if (typeof CSS !== 'undefined' && typeof CSS.registerProperty === 'function' && names.length) {
    for (const name of names) {
      if (registeredProps.has(name)) continue;
      try {
        CSS.registerProperty({ name, syntax: '<color>', inherits: true, initialValue: 'transparent' });
      } catch {
        // Already registered
      }
      registeredProps.add(name);
    }
    const fromFrame = { backgroundColor: bgBefore };
    const toFrame = { backgroundColor: bgAfter };
    for (const name of names) {
      fromFrame[name] = before[name];
      toFrame[name] = after[name];
    }
    anim = root.animate([fromFrame, toFrame], {
      duration: 300,
      easing: 'cubic-bezier(0.4, 0, 0.2, 1)',
    });
    anim.finished.then(finish).catch(() => {});
  } else {
    finish();
  }
}

/* ==================== 2. Analytic Damped Spring & FLIP Segment Lens ==================== */
function advanceSpring(spring, target, dt, stiffness, damping) {
  const decay = damping / 2;
  const disc = Math.max(1e-4, stiffness - decay * decay);
  const freq = Math.sqrt(disc);
  const offset = spring.value - target;
  const sin = Math.sin(freq * dt);
  const cos = Math.cos(freq * dt);
  const env = Math.exp(-decay * dt);
  spring.value = target + env * (offset * cos + ((spring.velocity + decay * offset) / freq) * sin);
  spring.velocity = env * (spring.velocity * cos - ((decay * spring.velocity + stiffness * offset) / freq) * sin);
}

function createLensSpring(lensEl) {
  const lift = { value: 0, velocity: 0 };
  let held = false;
  let peakUntil = 0;
  let frame = 0;
  let last = 0;

  function paint() {
    const clamped = clamp(lift.value, -0.15, 1.3);
    lensEl.style.setProperty('--liquid-lift', String(clamped));
    lensEl.style.setProperty('--liquid-thickness', String(clamp(lift.value, 0, 1)));
  }

  function reset() {
    cancelAnimationFrame(frame);
    frame = 0;
    held = false;
    peakUntil = 0;
    lift.value = 0;
    lift.velocity = 0;
    paint();
  }

  function tick(now) {
    frame = 0;
    if (reducedMotion() || (now - last > 250 && !held)) {
      reset();
      return;
    }
    const dt = Math.min(0.1, Math.max(0.001, (now - last) / 1000));
    last = now;
    const target = held || now < peakUntil ? 1 : 0;
    advanceSpring(lift, target, dt, 850, target ? 30 : 52);
    const energy = Math.abs(lift.value - target) + Math.abs(lift.velocity);
    if (!held && !target && energy < 0.004) {
      reset();
      return;
    }
    paint();
    if (energy > 0.004 || (!held && target)) {
      frame = requestAnimationFrame(tick);
    }
  }

  function wake() {
    if (reducedMotion()) { reset(); return; }
    if (!frame) {
      last = performance.now();
      frame = requestAnimationFrame(tick);
    }
  }

  return {
    press() {
      held = true;
      peakUntil = performance.now() + 125;
      wake();
    },
    release(cancelled = false) {
      held = false;
      if (cancelled) peakUntil = 0;
      wake();
    },
    pulse() {
      held = false;
      peakUntil = performance.now() + 125;
      wake();
    },
    reset,
  };
}

export function initSegmentedControl(container, onSelect) {
  const lens = container.querySelector('.seg-lens');
  const spring = lens ? createLensSpring(lens) : null;
  let currentAnim = null;
  let currentValue = null;

  function getOptions() {
    return Array.from(container.querySelectorAll('.seg-opt'));
  }

  function readVisibleBox() {
    if (!lens) return { left: 0, top: 0, width: 0, height: 0 };
    const hostBox = container.getBoundingClientRect();
    const box = lens.getBoundingClientRect();
    return {
      left: box.left - hostBox.left,
      top: box.top - hostBox.top,
      width: box.width,
      height: box.height,
    };
  }

  function moveLens(activeBtn, animate = true) {
    if (!lens || !activeBtn) return;
    const hostBox = container.getBoundingClientRect();
    const btnBox = activeBtn.getBoundingClientRect();
    if (btnBox.width < 1 || btnBox.height < 1) return;

    const target = {
      left: btnBox.left - hostBox.left,
      top: btnBox.top - hostBox.top,
      width: btnBox.width,
      height: btnBox.height,
    };
    const from = readVisibleBox();
    if (currentAnim) {
      currentAnim.cancel();
      currentAnim = null;
    }

    const destination = `translate3d(${target.left}px, ${target.top}px, 0)`;
    lens.style.width = `${target.width}px`;
    lens.style.height = `${target.height}px`;
    lens.style.transform = destination;

    const positioned = container.dataset.positioned === 'true';
    container.dataset.positioned = 'true';

    if (!animate || !positioned || from.width < 1 || from.height < 1 || reducedMotion() || document.hidden) {
      return;
    }
    const delta = Math.abs(from.left - target.left) + Math.abs(from.top - target.top)
      + Math.abs(from.width - target.width) + Math.abs(from.height - target.height);
    if (delta < 0.25) return;

    currentAnim = lens.animate(
      [
        {
          transform: `translate3d(${from.left}px, ${from.top}px, 0) scale(${from.width / target.width}, ${from.height / target.height})`,
        },
        { transform: destination },
      ],
      { duration: 280, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }
    );
    currentAnim.finished.then(() => { currentAnim = null; }).catch(() => {});
  }

  function setValue(value, animate = true) {
    currentValue = value;
    let activeBtn = null;
    for (const btn of getOptions()) {
      const isMatch = btn.dataset.value === value;
      btn.classList.toggle('active', isMatch);
      if (btn.getAttribute('role') === 'tab') {
        btn.setAttribute('aria-selected', String(isMatch));
      } else {
        btn.setAttribute('aria-checked', String(isMatch));
      }
      if (isMatch) activeBtn = btn;
    }
    if (activeBtn) {
      moveLens(activeBtn, animate);
    }
  }

  function syncLayout() {
    const activeBtn = container.querySelector('.seg-opt.active');
    if (activeBtn) moveLens(activeBtn, false);
  }

  container.addEventListener('pointerdown', (e) => {
    const btn = e.target.closest('.seg-opt');
    if (!btn || btn.disabled || e.button !== 0) return;
    if (spring) spring.press();
  });
  const release = () => { if (spring) spring.release(false); };
  container.addEventListener('pointerup', release);
  container.addEventListener('pointercancel', () => { if (spring) spring.release(true); });
  container.addEventListener('pointerleave', release);

  container.addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-opt');
    if (!btn || btn.disabled) return;
    const nextVal = btn.dataset.value;
    if (nextVal === currentValue) return;
    if (spring) spring.pulse();
    if (onSelect) onSelect(nextVal, currentValue);
  });

  const ro = new ResizeObserver(() => syncLayout());
  ro.observe(container);

  return { setValue, syncLayout, getValue: () => currentValue };
}

/* ==================== 3. Directional Sliding Content (270ms) ==================== */
export function createSlidingContainer(wrapperEl, liveEl) {
  let activeOutgoing = null;
  let liveAnim = null;
  let outAnim = null;
  let heightAnim = null;

  function cleanup() {
    if (liveAnim) { liveAnim.cancel(); liveAnim = null; }
    if (outAnim) { outAnim.cancel(); outAnim = null; }
    if (heightAnim) { heightAnim.cancel(); heightAnim = null; }
    if (activeOutgoing) { activeOutgoing.remove(); activeOutgoing = null; }
    wrapperEl.style.height = '';
    delete wrapperEl.dataset.sliding;
  }

  function swap(direction, renderFn) {
    if (reducedMotion() || !direction || document.hidden || !liveEl.childElementCount) {
      cleanup();
      renderFn();
      return;
    }

    const fromHeight = wrapperEl.getBoundingClientRect().height;
    const outgoing = document.createElement('div');
    outgoing.className = 'slide-outgoing';
    outgoing.setAttribute('aria-hidden', 'true');
    outgoing.innerHTML = liveEl.innerHTML;

    cleanup();
    renderFn();

    const toHeight = liveEl.getBoundingClientRect().height;
    wrapperEl.dataset.sliding = 'true';
    wrapperEl.appendChild(outgoing);
    activeOutgoing = outgoing;

    const shift = direction > 0 ? 28 : -28;
    const timing = { duration: 270, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' };

    outAnim = outgoing.animate(
      [
        { transform: 'translate3d(0, 0, 0)', opacity: 1 },
        { transform: `translate3d(${-shift}px, 0, 0)`, opacity: 0 },
      ],
      timing
    );
    liveAnim = liveEl.animate(
      [
        { transform: `translate3d(${shift}px, 0, 0)`, opacity: 0 },
        { transform: 'translate3d(0, 0, 0)', opacity: 1 },
      ],
      timing
    );

    if (fromHeight > 20 && toHeight > 20 && Math.abs(fromHeight - toHeight) > 2) {
      heightAnim = wrapperEl.animate(
        [{ height: `${fromHeight}px` }, { height: `${toHeight}px` }],
        timing
      );
    }

    Promise.all([
      outAnim.finished.catch(() => {}),
      liveAnim.finished.catch(() => {}),
    ]).then(() => {
      if (activeOutgoing === outgoing) cleanup();
    });
  }

  return { swap, cleanup };
}

/* ==================== 4. Continuous Exponential Pointer Light ==================== */
const attachedLights = new WeakSet();

export function attachLightSurfaces(scope = document) {
  const fine = matchMedia('(hover: hover) and (pointer: fine)');
  const elements = scope.querySelectorAll('.light-surface');
  for (const el of elements) {
    if (attachedLights.has(el)) continue;
    attachedLights.add(el);

    let inside = false;
    let frame = 0;
    let last = 0;
    let pointer = { x: 0.5, y: 0 };
    let current = { x: el.offsetWidth / 2, y: 0 };

    function paint() {
      el.style.setProperty('--glass-light-x', `${current.x}px`);
      el.style.setProperty('--glass-light-y', `${current.y}px`);
      el.style.setProperty('--glass-light-alpha', inside ? '1' : '0');
    }

    function tick(now) {
      frame = 0;
      const w = el.offsetWidth || 100;
      const h = el.offsetHeight || 36;
      const wanted = inside ? { x: pointer.x * w, y: pointer.y * h } : { x: w * 0.5, y: 0 };
      const dt = Math.min(32, last ? now - last : 16);
      const amount = 1 - Math.exp(-dt / (inside ? 55 : 75));
      last = now;
      current.x += (wanted.x - current.x) * amount;
      current.y += (wanted.y - current.y) * amount;
      paint();
      if (Math.hypot(wanted.x - current.x, wanted.y - current.y) >= 0.2) {
        frame = requestAnimationFrame(tick);
      } else {
        current = wanted;
        last = 0;
        paint();
      }
    }

    function wake() {
      if (reducedMotion()) {
        el.style.setProperty('--glass-light-alpha', '0');
        return;
      }
      if (!frame) frame = requestAnimationFrame(tick);
    }

    el.addEventListener('pointermove', (e) => {
      if (reducedMotion() || el.disabled || !fine.matches || e.pointerType === 'touch') return;
      const box = el.getBoundingClientRect();
      if (!box.width || !box.height) return;
      inside = true;
      pointer = {
        x: clamp((e.clientX - box.left) / box.width, 0, 1),
        y: clamp((e.clientY - box.top) / box.height, 0, 1),
      };
      wake();
    });

    el.addEventListener('pointerleave', () => {
      inside = false;
      wake();
    });
    el.addEventListener('blur', () => {
      inside = false;
      wake();
    });
  }
}

/* ==================== 5. Spring Toggle Progress Animator (240ms cubic-out) ==================== */
export function setToggleProgress(buttonEl, checked, animate = true) {
  const target = checked ? 1 : 0;
  buttonEl.setAttribute('aria-checked', String(checked));
  if (!animate || reducedMotion() || document.hidden) {
    buttonEl.style.setProperty('--toggle-progress', String(target));
    return;
  }
  const from = parseFloat(buttonEl.style.getPropertyValue('--toggle-progress')) || (checked ? 0 : 1);
  if (Math.abs(from - target) < 0.001) {
    buttonEl.style.setProperty('--toggle-progress', String(target));
    return;
  }
  if (buttonEl._toggleFrame) cancelAnimationFrame(buttonEl._toggleFrame);
  const start = performance.now();
  function tick(now) {
    const t = clamp((now - start) / 240, 0, 1);
    const eased = 1 - (1 - t) ** 3;
    buttonEl.style.setProperty('--toggle-progress', String(from + (target - from) * eased));
    if (t < 1) {
      buttonEl._toggleFrame = requestAnimationFrame(tick);
    } else {
      buttonEl._toggleFrame = 0;
    }
  }
  buttonEl._toggleFrame = requestAnimationFrame(tick);
}
