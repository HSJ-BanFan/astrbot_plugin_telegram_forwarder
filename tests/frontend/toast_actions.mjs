// Run in a browser against launch_mock_web.py after an invalid merge save.
// This check needs real layout and hit-testing; a Node DOM stub cannot prove it.
export async function verifyToastActions(toast = document.querySelector('#toast')) {
  if (!toast?.classList.contains('show')) throw new Error('Validation toast is not visible');
  const actions = [...document.querySelectorAll('.merge-rule-actions button:not(:disabled)')];
  if (!actions.length) throw new Error('No enabled merge actions to verify');
  const evidence = [];
  const intersects = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
  for (const button of actions) {
    button.scrollIntoView({ block: 'end' });
    const notification = toast.getBoundingClientRect();
    const bounds = button.getBoundingClientRect();
    const inViewport = notification.width > 0 && notification.height > 0 &&
      notification.left >= 0 && notification.top >= 0 && notification.right <= innerWidth && notification.bottom <= innerHeight;
    const menu = document.querySelector('#mobileMenu');
    const menuBounds = menu?.getBoundingClientRect();
    const menuIntersects = Boolean(menuBounds?.width && menuBounds?.height && intersects(notification, menuBounds));
    const actionIntersects = intersects(bounds, notification);
    const hit = document.elementFromPoint(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2);
    const hittable = hit === button || button.contains(hit);
    const result = {
      action: button.textContent.trim(),
      rule: button.closest('[data-merge-index]').dataset.mergeIndex,
      intersects: actionIntersects,
      inViewport,
      menuIntersects,
      hittable,
      toast: notification.toJSON(),
      bounds: bounds.toJSON(),
    };
    evidence.push(result);
    if (!inViewport || menuIntersects || actionIntersects || !hittable) throw new Error('Toast or merge action obstructed: ' + JSON.stringify(result));
  }
  return { viewport: [innerWidth, innerHeight], actions: evidence, ok: true };
}
