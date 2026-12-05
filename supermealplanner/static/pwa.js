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
  let subscription;
  try {
    subscription = await registration.pushManager.getSubscription();
  } catch {
    return;
  }

  function show(message = '') {
    toggle.setAttribute('aria-pressed', String(Boolean(subscription)));
    status.textContent = message;
    status.hidden = !message;
  }

  async function save(action, current) {
    const response = await fetch('/push/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(current),
      redirect: 'error',
    });
    if (!response.ok) throw new Error('Subscription request failed');
  }

  toggle.hidden = false;
  show(Notification.permission === 'denied' ? toggle.dataset.denied : '');
  toggle.addEventListener('click', async () => {
    toggle.disabled = true;
    try {
      if (subscription) {
        await save('unsubscribe', subscription);
        await subscription.unsubscribe();
        subscription = null;
      } else {
        const key = toggle.dataset.key.replace(/-/g, '+').replace(/_/g, '/');
        const current = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: Uint8Array.from(atob(key), (c) => c.charCodeAt(0)),
        });
        try {
          await save('subscribe', current);
        } catch (error) {
          await current.unsubscribe();
          throw error;
        }
        subscription = current;
      }
      show();
    } catch {
      show(Notification.permission === 'denied' ? toggle.dataset.denied : toggle.dataset.error);
    } finally {
      toggle.disabled = false;
    }
  });
})();
