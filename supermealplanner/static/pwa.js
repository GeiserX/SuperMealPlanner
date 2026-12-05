(async () => {
  const toggle = document.querySelector('#task-push');
  const ios = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const standalone = navigator.standalone || matchMedia('(display-mode: standalone)').matches;
  const iosTab = ios && !standalone;
  if (toggle && iosTab) document.querySelector('#push-ios').hidden = false;

  if (!('serviceWorker' in navigator)) return;
  try {
    await navigator.serviceWorker.register('/sw.js');
  } catch {
    return;
  }
  if (!toggle || iosTab || !('PushManager' in window) || !('Notification' in window)) return;

  const registration = await navigator.serviceWorker.ready;
  const status = document.querySelector('#push-status');
  const storageKey = 'smp-push-subscription';
  let subscription;
  let enabled = false;
  try {
    subscription = await registration.pushManager.getSubscription();
  } catch {
    return;
  }

  function show(message = '') {
    toggle.setAttribute('aria-pressed', String(enabled));
    status.textContent = message;
    status.hidden = !message;
  }

  function remembered() {
    try { return JSON.parse(localStorage.getItem(storageKey)); }
    catch { return null; }
  }

  function remember(current) {
    try {
      if (current) localStorage.setItem(storageKey, JSON.stringify(current));
      else localStorage.removeItem(storageKey);
    } catch {
      // Push can operate when local storage is unavailable.
    }
  }

  async function save(action, current, previous) {
    const body = current.toJSON ? current.toJSON() : current;
    if (previous && (previous.endpoint !== body.endpoint || previous.keys.auth !== body.keys.auth ||
        previous.keys.p256dh !== body.keys.p256dh)) body.previous = previous;
    const response = await fetch('/push/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      redirect: 'error',
    });
    if (!response.ok) throw new Error('Subscription request failed');
  }

  async function enable(current) {
    await save('subscribe', current, remembered());
    remember(current);
    enabled = true;
  }

  const message = () => Notification.permission === 'denied' ? toggle.dataset.denied : toggle.dataset.error;
  try {
    const previous = remembered();
    if (subscription) await enable(subscription);
    else if (previous) {
      await save('unsubscribe', previous);
      remember(null);
    }
    show(Notification.permission === 'denied' ? toggle.dataset.denied : '');
  } catch {
    show(message());
  }
  toggle.hidden = false;

  toggle.addEventListener('click', async () => {
    toggle.disabled = true;
    try {
      if (enabled) {
        await save('unsubscribe', subscription);
        enabled = false;
        remember(null);
        await subscription.unsubscribe();
        subscription = null;
      } else {
        const key = toggle.dataset.key.replace(/-/g, '+').replace(/_/g, '/');
        const current = subscription || await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: Uint8Array.from(atob(key), (c) => c.charCodeAt(0)),
        });
        try {
          await enable(current);
        } catch (error) {
          if (!subscription) await current.unsubscribe();
          throw error;
        }
        subscription = current;
      }
      show();
    } catch {
      show(message());
    } finally {
      toggle.disabled = false;
    }
  });
})();
