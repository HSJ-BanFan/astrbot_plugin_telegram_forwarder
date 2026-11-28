// Run in the offline mock browser with a clean dirty-indicator checkpoint.
export function verifyTopologyDrafts() {
  const nav = section => document.querySelector(`.nav-item[data-section="${section}"]`).click();
  const drop = (node, payload) => {
    const dataTransfer = new DataTransfer();
    dataTransfer.setData('application/json', JSON.stringify(payload));
    node.dispatchEvent(new DragEvent('drop', { bubbles: true, dataTransfer }));
  };
  nav('targets');
  drop(document.querySelector('#targetTopology [data-topology-drop-stage]'), { type: 'tg', value: 'ux_topology_added' });
  if (document.querySelector('#configDirtyIndicator').hidden) throw new Error('Topology addition did not mark the draft dirty');
  const source = [...document.querySelectorAll('#targetTopology [data-topology-channel]')].find(node => node.textContent.includes('ux_topology_added'));
  if (!source) throw new Error('Added topology channel is missing');
  drop(source, { type: 'qq', value: '123456789' });
  nav('merge');
  if (![...document.querySelectorAll('#mergeSourceChannels option')].some(option => option.value === 'ux_topology_added')) {
    throw new Error('Navigation lost the topology channel');
  }
  nav('advanced');
  const config = JSON.parse(document.querySelector('#rawConfigInput').value);
  const channel = config.source_channels.find(channel => channel.channel_username === 'ux_topology_added');
  if (!channel?.target_qq_sessions.includes('123456789')) throw new Error('Navigation lost the topology connection');
  return { ok: true, channel: channel.channel_username, targets: channel.target_qq_sessions, dirty: !document.querySelector('#configDirtyIndicator').hidden };
}
