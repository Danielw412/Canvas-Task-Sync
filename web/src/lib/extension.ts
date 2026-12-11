export function wakeExtensionCaptureQueue() {
  window.postMessage(
    { source: 'canvas-task-sync-web', type: 'capture-requested' },
    window.location.origin,
  )
}
