// Run in a browser against launch_mock_web.py after an invalid merge save.
// This check needs real layout and hit-testing; a Node DOM stub cannot prove it.
export async function verifyToastActions(toast = document.querySelector('#toast')) {
  if (!toast?.classList.contains('show')) throw new Error('Validation toast is not visible');
  const actions = [...document.querySelectorAll('.merge-rule-actions button:not(:disabled)')];
  if (!actions.length) throw new Error('No enabled merge actions to verify');
  const evidence = [];
  for (const button of actions) {
    button.scrollIntoView({ block: 'end' });
    const notification = toast.getBoundingClientRect();
    const bounds = button.getBoundingClientRect();
    const intersects = bounds.left < notification.right && bounds.right > notification.left &&
      bounds.top < notification.bottom && bounds.bottom > notification.top;
    const hit = document.elementFromPoint(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2);
    const hittable = hit === button || button.contains(hit);
    const result = {
      action: button.textContent.trim(),
      rule: button.closest('[data-merge-index]').dataset.mergeIndex,
      intersects,
      hittable,
      toast: notification.toJSON(),
      bounds: bounds.toJSON(),
    };
    evidence.push(result);
    if (intersects || !hittable) throw new Error('Merge action occluded: ' + JSON.stringify(result));
  }
  return { viewport: [innerWidth, innerHeight], actions: evidence, ok: true };
}
