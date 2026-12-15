import { compareTexts, type CompareMode } from './diffModel';

// Purely local work: the comparison never touches the engine, so a large or
// very different pair cannot stall the proxy.
self.onmessage = (event: MessageEvent<{ left: string; right: string; mode: CompareMode }>) => {
  const { left, right, mode } = event.data;
  self.postMessage(compareTexts(left, right, mode));
};
